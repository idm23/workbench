"""Starting, cancelling, and reaping runs.

Three properties matter here and each is easy to lose quietly. A run may not
start if the machine is already busy, because what two extra agents waste is a
rate-limit window shared with everything else on the account. A run that is
executing must always be reachable, or it cannot be stopped. And a run whose
job has died must eventually stop looking active, or it holds a slot against
the cap forever and the cap becomes a way to lock yourself out.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from workbench.config import run_unit_name
from workbench.database.models import Run, RunEvent, RunPhase, RunStatus, Task
from workbench.runs import lifecycle
from workbench.runs.executors import (
    Started,
    StartRefused,
    SystemdUnitExecutor,
    UnknownExecutor,
)
from workbench.runs.lifecycle import (
    AlreadyRunning,
    NotCancellable,
    NotStarted,
    TooManyRuns,
    agent_choices,
    agent_label,
    cancel_run,
    continue_run,
    reap,
    start_conversation,
    start_run,
)
from workbench.runs.store import create_run, finish_run, record_launch


@dataclass
class FakeExecutor:
    """An executor that starts nothing and remembers being asked."""

    name: str = "fake"
    alive: bool = True
    refuses: str | None = None
    started: list[int] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)

    def planned_handle(self, run_id: int) -> str:
        return ""

    def start(self, run_id: int) -> StartRefused | Started:
        if self.refuses:
            return StartRefused(self.refuses)
        self.started.append(run_id)
        return Started(f"fake-{run_id}")

    def cancel(self, handle: str) -> bool:
        self.cancelled.append(handle)
        return self.alive

    def is_running(self, handle: str) -> bool:
        return self.alive


@pytest.fixture
def executor(monkeypatch: pytest.MonkeyPatch) -> FakeExecutor:
    fake = FakeExecutor()
    monkeypatch.setattr(lifecycle, "get_executor", lambda _name=None: fake)
    return fake


@pytest.fixture(autouse=True)
def generous_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKBENCH_MAX_CONCURRENT_RUNS", "2")


def age(db: Session, run: Run, seconds: int) -> Run:
    """Backdate a run so reaping is willing to judge it."""
    run.created_at = datetime.now(UTC) - timedelta(seconds=seconds)
    db.commit()
    return run


# --- Starting --------------------------------------------------------------


def test_starting_a_run_records_how_it_was_started(
    db: Session, task: Task, executor: FakeExecutor
) -> None:
    run = start_run(db, task, RunPhase.PLAN)

    assert isinstance(run, Run)
    assert run.executor == "fake"
    assert run.handle == "fake-1"
    assert executor.started == [run.id]


def test_starting_a_run_with_login(db: Session, task: Task, executor: FakeExecutor) -> None:
    run = start_run(db, task, RunPhase.EXECUTE, login="ian@example.com")

    assert isinstance(run, Run)
    assert run.login == "ian@example.com"
    assert executor.started == [run.id]


def test_no_allowed_list_means_any_agent(db: Session, task: Task, executor: FakeExecutor) -> None:
    run = start_run(db, task, RunPhase.EXECUTE, backend="fake")

    assert isinstance(run, Run)


def test_a_disallowed_agent_is_refused_and_says_who_is_allowed(
    db: Session, task: Task, executor: FakeExecutor
) -> None:
    task.project.allowed_agents = ["claude:ian@example.com"]
    db.commit()

    result = start_run(db, task, RunPhase.EXECUTE, backend="fake")

    assert isinstance(result, NotStarted)
    assert "claude:ian@example.com" in result.message


def test_a_named_login_must_be_named_in_the_list(
    db: Session, task: Task, executor: FakeExecutor
) -> None:
    task.project.allowed_agents = ["fake:x"]
    db.commit()

    allowed = start_run(db, task, RunPhase.EXECUTE, backend="fake", login="x")
    assert isinstance(allowed, Run)


def test_the_default_login_is_not_covered_by_a_bare_backend_entry(
    db: Session, task: Task, executor: FakeExecutor
) -> None:
    task.project.allowed_agents = ["fake"]
    db.commit()

    refused = start_run(db, task, RunPhase.EXECUTE, backend="fake", login="x")
    assert isinstance(refused, NotStarted)


def test_the_handle_is_recorded_before_the_job_is_asked_to_run(
    db: Session, task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise a crash in between leaves something running and unreachable.

    Checked against the systemd executor specifically, because it is the one
    whose handle is knowable in advance — the unit name comes from the run id,
    so it can be written before the unit exists. A pid cannot be, which is one
    more reason units are the better answer.
    """
    seen: list[str | None] = []

    @dataclass
    class WatchfulSystemd:
        """The systemd executor, watching the handle each run has when it starts."""

        inner: SystemdUnitExecutor = field(default_factory=SystemdUnitExecutor)

        @property
        def name(self) -> str:
            return self.inner.name

        def planned_handle(self, run_id: int) -> str:
            return self.inner.planned_handle(run_id)

        def start(self, run_id: int) -> Started:
            launched = db.get(Run, run_id)
            assert launched is not None
            seen.append(launched.handle)
            return Started(run_unit_name(run_id))

        def cancel(self, handle: str) -> bool:
            return self.inner.cancel(handle)

        def is_running(self, handle: str) -> bool:
            return self.inner.is_running(handle)

    monkeypatch.setattr(lifecycle, "get_executor", lambda _name=None: WatchfulSystemd())

    run = start_run(db, task, RunPhase.PLAN)

    assert isinstance(run, Run)
    assert seen == [run_unit_name(run.id)]
    assert run.executor == "systemd-unit"


def test_the_run_takes_the_projects_backend(
    db: Session, task: Task, executor: FakeExecutor
) -> None:
    task.project.agent_backend = "something-else"
    db.commit()

    run = start_run(db, task, RunPhase.PLAN)

    assert isinstance(run, Run)
    assert run.backend == "something-else"


def test_the_queue_transition_is_in_the_log(
    db: Session, task: Task, executor: FakeExecutor
) -> None:
    run = start_run(db, task, RunPhase.PLAN)

    assert isinstance(run, Run)
    events = db.query(RunEvent).filter_by(run_id=run.id).all()
    assert events[0].payload["executor"] == "fake"


# --- Choosing an agent ------------------------------------------------------


def test_agent_choices_are_every_backend_plus_named_claude_logins(
    monkeypatch: pytest.MonkeyPatch, task: Task
) -> None:
    """With no allowed list, the universe is everything `agent_allowed` would
    accept: every backend at its default login, plus a named Claude login for
    each one signed in on this machine."""
    from workbench.runs import lifecycle

    monkeypatch.setattr(lifecycle, "available_backends", lambda: ("claude", "local"))
    monkeypatch.setattr(lifecycle, "claude_login_names", lambda: ["ian@example.com"])

    assert agent_choices(task.project) == ["claude", "local", "claude:ian@example.com"]


def test_agent_choices_with_no_named_logins(monkeypatch: pytest.MonkeyPatch, task: Task) -> None:
    from workbench.runs import lifecycle

    monkeypatch.setattr(lifecycle, "available_backends", lambda: ("claude", "local"))
    monkeypatch.setattr(lifecycle, "claude_login_names", lambda: [])

    assert agent_choices(task.project) == ["claude", "local"]


def test_agent_choices_are_the_allowed_list_when_one_exists(
    monkeypatch: pytest.MonkeyPatch, task: Task
) -> None:
    """The allowed list wins outright — a project restricted to one named
    login must never also offer every other backend and login on the
    machine, which is why this does not merge with the default universe."""
    from workbench.runs import lifecycle

    monkeypatch.setattr(lifecycle, "available_backends", lambda: ("claude", "local"))
    monkeypatch.setattr(lifecycle, "claude_login_names", lambda: ["someone-else@example.com"])
    task.project.allowed_agents = ["claude:ian@example.com"]

    assert agent_choices(task.project) == ["claude:ian@example.com"]


def test_agent_label_for_the_default_claude_login() -> None:
    assert agent_label("claude") == "Claude (default login)"


def test_agent_label_for_a_named_claude_login() -> None:
    assert agent_label("claude:ian@example.com") == "Claude [ian@example.com]"


def test_agent_label_for_any_other_backend_is_its_own_name() -> None:
    assert agent_label("local") == "local"


# --- Starting a conversation -------------------------------------------------


def test_starting_a_conversation_records_how_it_was_started(
    db: Session, task: Task, executor: FakeExecutor
) -> None:
    run = start_conversation(db, task.project)

    assert isinstance(run, Run)
    assert run.phase is RunPhase.CONVERSATION
    assert run.task_id is None
    assert run.project_id == task.project.id
    assert run.executor == "fake"
    assert executor.started == [run.id]


def test_a_second_conversation_reports_the_first_rather_than_duplicating(
    db: Session, task: Task, executor: FakeExecutor
) -> None:
    """Clicking the project again should resume it, not start a rival one."""
    first = start_conversation(db, task.project)
    assert isinstance(first, Run)

    second = start_conversation(db, task.project)

    assert isinstance(second, AlreadyRunning)
    assert second.run_id == first.id
    assert executor.started == [first.id]


def test_a_conversation_takes_the_projects_backend(
    db: Session, task: Task, executor: FakeExecutor
) -> None:
    task.project.agent_backend = "something-else"
    db.commit()

    run = start_conversation(db, task.project)

    assert isinstance(run, Run)
    assert run.backend == "something-else"


def test_a_project_conversation_holds_no_task_slot(
    db: Session, task: Task, executor: FakeExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chat beside the tree has a slot of its own. Talking must not stop
    a task starting."""
    monkeypatch.setenv("WORKBENCH_MAX_CONCURRENT_RUNS", "1")
    conversation = start_conversation(db, task.project)
    assert isinstance(conversation, Run)

    result = start_run(db, task, RunPhase.PLAN)

    assert isinstance(result, Run)


def test_a_full_cap_does_not_keep_the_chat_waiting(
    db: Session, task: Task, executor: FakeExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WORKBENCH_MAX_CONCURRENT_RUNS", "1")
    assert isinstance(start_run(db, task, RunPhase.PLAN), Run)

    assert isinstance(start_conversation(db, task.project), Run)


def test_the_cap_defaults_to_five(
    db: Session, task: Task, executor: FakeExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("WORKBENCH_MAX_CONCURRENT_RUNS", raising=False)
    others = [_a_task(db, task, f"other {n}") for n in range(6)]

    results = [start_run(db, t, RunPhase.PLAN) for t in others]

    assert all(isinstance(r, Run) for r in results[:5])
    assert isinstance(results[5], TooManyRuns)


# --- The concurrency cap ---------------------------------------------------


def test_the_cap_refuses_the_third_run(
    db: Session, task: Task, executor: FakeExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three taps on a phone should not start three agents."""
    monkeypatch.setenv("WORKBENCH_MAX_CONCURRENT_RUNS", "2")
    other = [_a_task(db, task, f"other {n}") for n in range(3)]

    first = start_run(db, other[0], RunPhase.PLAN)
    second = start_run(db, other[1], RunPhase.PLAN)
    third = start_run(db, other[2], RunPhase.PLAN)

    assert isinstance(first, Run)
    assert isinstance(second, Run)
    assert isinstance(third, TooManyRuns)
    assert "limit is 2" in third.message


def test_the_cap_can_be_lifted(
    db: Session, task: Task, executor: FakeExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WORKBENCH_MAX_CONCURRENT_RUNS", "0")
    others = [_a_task(db, task, f"other {n}") for n in range(3)]

    results = [start_run(db, t, RunPhase.PLAN) for t in others]

    assert all(isinstance(r, Run) for r in results)


def test_a_finished_run_frees_its_slot(
    db: Session, task: Task, executor: FakeExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WORKBENCH_MAX_CONCURRENT_RUNS", "1")
    first_task = _a_task(db, task, "first")
    second_task = _a_task(db, task, "second")
    first = start_run(db, first_task, RunPhase.PLAN)
    assert isinstance(first, Run)

    finish_run(db, first, RunStatus.SUCCEEDED)

    assert isinstance(start_run(db, second_task, RunPhase.PLAN), Run)


def test_one_task_cannot_be_worked_twice_at_once(
    db: Session, task: Task, executor: FakeExecutor
) -> None:
    """One task, one worktree — two agents in it would overwrite each other."""
    first = start_run(db, task, RunPhase.PLAN)
    assert isinstance(first, Run)

    second = start_run(db, task, RunPhase.EXECUTE)

    assert isinstance(second, AlreadyRunning)
    assert second.run_id == first.id


# --- When the executor refuses ---------------------------------------------


def test_a_refused_start_leaves_a_failed_run_saying_why(
    db: Session, task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The only trace of a polkit rule that never got installed."""
    monkeypatch.setattr(
        lifecycle,
        "get_executor",
        lambda _name=None: FakeExecutor(refuses="Could not start unit: access denied"),
    )

    result = start_run(db, task, RunPhase.PLAN)

    assert isinstance(result, NotStarted)
    run = db.get(Run, result.run_id)
    assert run is not None
    assert run.status is RunStatus.FAILED
    assert "access denied" in (run.error or "")


def test_an_unknown_executor_fails_the_run_rather_than_the_request(
    db: Session, task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        lifecycle, "get_executor", lambda _name=None: UnknownExecutor("gpu-node", ("systemd-unit",))
    )

    result = start_run(db, task, RunPhase.PLAN)

    assert isinstance(result, NotStarted)
    assert "gpu-node" in result.message


def test_a_refused_start_does_not_hold_a_slot(
    db: Session, task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WORKBENCH_MAX_CONCURRENT_RUNS", "1")
    monkeypatch.setattr(lifecycle, "get_executor", lambda _name=None: FakeExecutor(refuses="nope"))
    first = _a_task(db, task, "first")
    second = _a_task(db, task, "second")

    start_run(db, first, RunPhase.PLAN)

    assert not isinstance(start_run(db, second, RunPhase.PLAN), TooManyRuns)


# --- Cancelling ------------------------------------------------------------


def test_cancelling_asks_the_executor_to_stop(
    db: Session, task: Task, executor: FakeExecutor
) -> None:
    run = start_run(db, task, RunPhase.PLAN)
    assert isinstance(run, Run)

    cancel_run(db, run)

    assert executor.cancelled == ["fake-1"]


def test_cancelling_does_not_write_the_outcome_itself(
    db: Session, task: Task, executor: FakeExecutor
) -> None:
    """The runner records `cancelled` when the signal arrives, having seen more."""
    run = start_run(db, task, RunPhase.PLAN)
    assert isinstance(run, Run)

    cancel_run(db, run)

    assert run.status is not RunStatus.CANCELLED


def test_a_run_that_never_started_is_cancelled_directly(db: Session, task: Task) -> None:
    """Nothing to be polite to, so the row is written here."""
    run = create_run(db, task, RunPhase.PLAN, backend="fake")

    result = cancel_run(db, run)

    assert isinstance(result, Run)
    assert result.status is RunStatus.CANCELLED


def test_cancelling_something_already_gone_records_it(
    db: Session, task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lifecycle, "get_executor", lambda _name=None: FakeExecutor(alive=False))
    run = create_run(db, task, RunPhase.PLAN, backend="fake")
    record_launch(db, run, "fake", "fake-1")

    result = cancel_run(db, run)

    assert isinstance(result, Run)
    assert result.status is RunStatus.CANCELLED


def test_a_finished_run_cannot_be_cancelled(db: Session, task: Task) -> None:
    run = create_run(db, task, RunPhase.PLAN, backend="fake")
    finish_run(db, run, RunStatus.SUCCEEDED)

    assert isinstance(cancel_run(db, run), NotCancellable)


# --- Reaping ---------------------------------------------------------------


def test_a_run_whose_job_is_gone_is_failed(
    db: Session, task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lifecycle, "get_executor", lambda _name=None: FakeExecutor(alive=False))
    run = create_run(db, task, RunPhase.PLAN, backend="fake")
    record_launch(db, run, "fake", "fake-1")
    age(db, run, 120)

    reaped = reap(db)

    assert [r.id for r in reaped] == [run.id]
    assert run.status is RunStatus.FAILED
    assert "without recording an outcome" in (run.error or "")


def test_a_live_run_is_left_alone(db: Session, task: Task, executor: FakeExecutor) -> None:
    run = start_run(db, task, RunPhase.PLAN)
    assert isinstance(run, Run)
    age(db, run, 120)

    assert reap(db) == []
    assert run.status is not RunStatus.FAILED


def test_a_run_younger_than_the_grace_period_is_not_judged(
    db: Session, task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`start --no-block` returns before the unit exists; reaping then would kill it."""
    monkeypatch.setattr(lifecycle, "get_executor", lambda _name=None: FakeExecutor(alive=False))
    run = create_run(db, task, RunPhase.PLAN, backend="fake")
    record_launch(db, run, "fake", "fake-1")

    assert reap(db) == []
    assert run.status is RunStatus.QUEUED


def test_reaping_frees_the_slot_it_was_holding(
    db: Session, task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise a killed run locks the machine out of starting any more."""
    monkeypatch.setenv("WORKBENCH_MAX_CONCURRENT_RUNS", "1")
    dead = create_run(db, task, RunPhase.PLAN, backend="fake")
    record_launch(db, dead, "fake", "fake-1")
    age(db, dead, 120)
    monkeypatch.setattr(lifecycle, "get_executor", lambda _name=None: FakeExecutor(alive=False))

    other = _a_task(db, task, "another")
    result = start_run(db, other, RunPhase.PLAN)

    assert not isinstance(result, TooManyRuns)
    assert dead.status is RunStatus.FAILED


def test_a_run_with_no_handle_is_not_reaped(
    db: Session, task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It never started, so there is nothing to have died."""
    monkeypatch.setattr(lifecycle, "get_executor", lambda _name=None: FakeExecutor(alive=False))
    run = create_run(db, task, RunPhase.PLAN, backend="fake")
    age(db, run, 120)

    assert reap(db) == []


def _a_task(db: Session, sibling: Task, title: str) -> Task:
    from workbench.database.models import Task

    task = Task(project_id=sibling.project_id, title=title)
    db.add(task)
    db.commit()
    return task


# --- Continuing a finished run with a seed message --------------------------


def test_continuing_with_a_message_stores_it_as_the_seed(
    db: Session, run: Run, executor: FakeExecutor
) -> None:
    run.status = RunStatus.SUCCEEDED
    run.resume_token = "session-abc"
    db.commit()

    result = continue_run(db, run, message="Please check CI on this branch.")

    assert isinstance(result, Run)
    assert result.seed_message == "Please check CI on this branch."
    assert result.phase is RunPhase.CONVERSATION


def test_continuing_with_no_message_leaves_the_seed_unset(
    db: Session, run: Run, executor: FakeExecutor
) -> None:
    """The bare-click path that already existed must not change."""
    run.status = RunStatus.SUCCEEDED
    run.resume_token = "session-abc"
    db.commit()

    result = continue_run(db, run)

    assert isinstance(result, Run)
    assert result.seed_message is None


def test_continuing_carries_the_sources_login(
    db: Session, run: Run, executor: FakeExecutor
) -> None:
    """A Claude session opened under a named login lives in that login's own
    config directory, so a continuation running as anything else — including
    the default — would find no session at all."""
    run.status = RunStatus.SUCCEEDED
    run.resume_token = "session-abc"
    run.login = "ian@example.com"
    db.commit()

    result = continue_run(db, run)

    assert isinstance(result, Run)
    assert result.login == "ian@example.com"
    assert result.backend == run.backend


def test_a_plan_awaiting_review_can_be_discussed(
    db: Session, run: Run, executor: FakeExecutor
) -> None:
    """The case the button is actually for, and the one that refused. A plan a
    person has read and disagrees with is paused, not finished — asking
    `is_terminal` here made the most useful case answer "that run has not
    finished yet", while the page offered the button anyway."""
    run.status = RunStatus.AWAITING_REVIEW
    run.resume_token = "session-abc"
    db.commit()

    result = continue_run(db, run, message="I disagree with step 2")

    assert isinstance(result, Run)
    assert result.seed_message == "I disagree with step 2"


def test_a_run_still_going_still_cannot_be_discussed(
    db: Session, run: Run, executor: FakeExecutor
) -> None:
    """Widened, not opened: there is nothing to reopen mid-run."""
    run.status = RunStatus.RUNNING
    run.resume_token = "session-abc"
    db.commit()

    result = continue_run(db, run, message="hello")

    assert not isinstance(result, Run)
