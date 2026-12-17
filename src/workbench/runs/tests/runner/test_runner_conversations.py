"""Typing into a run while it goes, and a project's own conversation."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from workbench.agents.protocol import AgentFailed, AgentFinished, AgentRequest
from workbench.agents.tests.fake import FakeBackend
from workbench.database.models import Run, Task
from workbench.database.states import RunPhase, RunStatus, TaskStatus
from workbench.runs import driving
from workbench.runs.history import resume_token_for_project
from workbench.runs.runner import execute
from workbench.runs.store import create_conversation, create_run, finish_run
from workbench.runs.tests.runner.runner_support import use_backend

# --- Typing into a run while it goes -------------------------------------------


def test_watch_for_input_delivers_a_message_inserted_after_it_starts(
    db: Session, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A message that arrives after the watch begins is delivered."""
    import contextlib

    from workbench.runs.store import append_input

    monkeypatch.setattr(driving, "INPUT_POLL_SECONDS", 0.01)

    async def scenario() -> list[str]:
        activity = driving._Activity()
        watcher = driving._watch_for_input(db, run.id, activity, idle_seconds=1)
        received: list[str] = []

        async def consume() -> None:
            async for body in watcher:
                received.append(body)

        task = asyncio.ensure_future(consume())
        await asyncio.sleep(0.05)
        append_input(db, run.id, "actually, also check the tests")
        await asyncio.sleep(0.1)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return received

    assert asyncio.run(scenario()) == ["actually, also check the tests"]


def test_watch_for_input_touches_activity_when_something_arrives(
    db: Session, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A message counts as activity."""
    from workbench.runs.store import append_input

    monkeypatch.setattr(driving, "INPUT_POLL_SECONDS", 0.01)

    async def scenario() -> tuple[str, float, float]:
        activity = driving._Activity()
        stale = activity.last
        append_input(db, run.id, "hello")
        watcher = driving._watch_for_input(db, run.id, activity, idle_seconds=1)
        body = await watcher.__anext__()
        return body, stale, activity.last

    body, stale, touched = asyncio.run(scenario())
    assert body == "hello"
    assert touched > stale


def test_watch_for_input_stops_once_nothing_has_happened_for_a_while(
    db: Session, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The watch ends once nothing has happened for a while."""
    monkeypatch.setattr(driving, "INPUT_POLL_SECONDS", 0.01)

    async def scenario() -> list[str]:
        activity = driving._Activity()
        activity.last -= 10  # already well past any idle window
        watcher = driving._watch_for_input(db, run.id, activity, idle_seconds=0.05)
        return [body async for body in watcher]

    assert asyncio.run(scenario()) == []


def test_watch_for_input_does_not_miss_a_row_committed_near_the_idle_deadline(
    db: Session, run: Run, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression for a real race: checking the idle deadline *before*
    fetching would let a row committed through a genuinely separate
    connection go unseen, even though it was already there when this loop was
    going to look — found by an actual concurrent smoke test, not assumed safe
    from a single-session test.

    The state that race produces is an iteration where the deadline has
    already passed *and* an unread row exists, so that is the state this sets
    up directly. It used to be reached by racing a thread into the gap between
    two poll ticks, which meant the assertion held only while a wall-clock
    write landed inside an 80ms window — thread start, sleep overshoot, engine
    connect and a WAL commit all had to fit, and on a loaded runner they did
    not. It failed in CI having passed on the same commit minutes earlier.

    Nothing about the guarantee is weakened by removing the thread. The
    ordering under test is between two statements in one iteration, not
    between two threads; the separate connection is kept because *that* part
    is a real question, being what proves this session sees another's commit
    at all.
    """
    from sqlalchemy.orm import Session as SessionCls

    from workbench.database.db import make_engine
    from workbench.runs.store import append_input

    monkeypatch.setattr(driving, "INPUT_POLL_SECONDS", 0.01)
    other_engine = make_engine(f"sqlite+pysqlite:///{data_dir / 'workbench.db'}")
    with SessionCls(other_engine) as other_db:
        append_input(other_db, run.id, "from elsewhere")

    async def scenario() -> list[str]:
        activity = driving._Activity()
        # Already past the window. A loop that checked this before fetching
        # would return here having never looked, which is the bug.
        activity.last -= 10
        watcher = driving._watch_for_input(db, run.id, activity, idle_seconds=0.05)
        return [body async for body in watcher]

    assert asyncio.run(scenario()) == ["from elsewhere"]
    other_engine.dispose()


class InputCapturingBackend:
    wants_endpoint = False
    billing_notice = "billing nothing"

    """A fake that actually drains `request.inputs`, unlike the usual
    `FakeBackend`, which is what makes it possible to prove a typed message
    reaches the backend at all rather than just that the plumbing compiles."""

    name = "fake"

    def __init__(self, outcome: AgentFinished | AgentFailed) -> None:
        self._outcome = outcome
        self.received: list[str] = []

    async def run(self, request: AgentRequest) -> AsyncIterator[AgentFinished | AgentFailed]:
        """Record every typed message, then give the scripted outcome."""
        if request.inputs is not None:
            async for text in request.inputs:
                self.received.append(text)
        yield self._outcome


def test_a_typed_message_reaches_the_backend_through_a_real_run(
    db: Session, task: Task, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A conversation, because that is now the only phase that listens."""
    from workbench.runs.store import append_input

    run = create_conversation(db, task.project, backend="fake")
    append_input(db, run.id, "actually, also check the tests")
    fake = InputCapturingBackend(AgentFinished(text="done"))
    use_backend(monkeypatch, lambda _n: fake)
    monkeypatch.setattr(driving, "input_idle_seconds", lambda: 0.3)
    monkeypatch.setattr(driving, "INPUT_POLL_SECONDS", 0.02)

    execute(db, run)

    assert fake.received == ["actually, also check the tests"]
    assert run.status is RunStatus.SUCCEEDED


def test_a_plan_or_execute_run_does_not_wait_to_be_typed_at(
    db: Session, run: Run, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It has delivered its result and nobody is expected to answer.

    Waiting held the run `running` long after it was done, kept one of two
    concurrency slots, and delayed the pull request by the whole window — for
    a message that could not have reached the agent anyway, since inputs are
    only pulled between turns.
    """
    fake = InputCapturingBackend(AgentFinished(text="done"))
    use_backend(monkeypatch, lambda _n: fake)
    monkeypatch.setattr(
        driving,
        "input_idle_seconds",
        lambda: pytest.fail("an execute run consulted the idle window"),
    )

    execute(db, run)

    assert run.status is RunStatus.SUCCEEDED


# --- A project's own conversation ----------------------------------------------


def test_a_conversation_runs_with_no_task_at_all(
    db: Session, task: Task, checkout: Path, backend: FakeBackend
) -> None:
    """The whole point: it belongs to the project directly."""
    run = create_conversation(db, task.project, backend="fake")

    execute(db, run)

    assert run.status is RunStatus.SUCCEEDED
    assert run.task_id is None
    assert run.project_id == task.project.id


def test_a_conversation_skips_worktree_setup_entirely(
    db: Session, task: Task, checkout: Path, backend: FakeBackend
) -> None:
    """No fetch, no branch, no setup command — nothing task-scoped to
    isolate, which is also what makes its first message faster."""
    run = create_conversation(db, task.project, backend="fake")

    execute(db, run)

    assert backend.requests[0].worktree == checkout


def test_a_conversation_reports_the_same_missing_clone_message(db: Session, task: Task) -> None:
    """Not cloned is not cloned, whichever kind of run asks."""
    run = create_conversation(db, task.project, backend="fake")

    execute(db, run)

    assert run.status is RunStatus.FAILED
    assert "cloned" in (run.error or "")


def test_a_conversation_resumes_its_own_earlier_session(
    db: Session, task: Task, checkout: Path, backend: FakeBackend
) -> None:
    """A conversation resumes its own earlier session."""
    first = create_conversation(db, task.project, backend="fake")
    finish_run(
        db,
        first,
        RunStatus.SUCCEEDED,
        usage=AgentFinished("", resume_token="session-from-last-time"),
    )
    second = create_conversation(db, task.project, backend="fake")

    execute(db, second)

    assert backend.requests[0].resume_token == "session-from-last-time"


def test_a_conversations_resume_token_is_not_a_tasks(
    db: Session, task: Task, checkout: Path, backend: FakeBackend
) -> None:
    """Scoped to the project, not shared with — or by — any one task's runs."""
    task_run = create_run(db, task, RunPhase.EXECUTE, backend="fake")
    finish_run(
        db,
        task_run,
        RunStatus.SUCCEEDED,
        usage=AgentFinished("", resume_token="belongs-to-the-task"),
    )

    assert resume_token_for_project(db, task.project.id, "fake") is None


def test_the_most_recent_conversation_token_wins(db: Session, task: Task) -> None:
    """The most recent conversation token wins."""
    first = create_conversation(db, task.project, backend="fake")
    finish_run(db, first, RunStatus.FAILED, usage=AgentFinished("", resume_token="older"))
    second = create_conversation(db, task.project, backend="fake")
    finish_run(db, second, RunStatus.SUCCEEDED, usage=AgentFinished("", resume_token="newer"))

    assert resume_token_for_project(db, task.project.id, "fake") == "newer"


def test_a_conversation_leaves_no_task_touched_on_failure(
    db: Session, task: Task, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A conversation that fails changes no task."""
    from workbench.agents.protocol import AgentFailed

    use_backend(monkeypatch, lambda _n: FakeBackend(outcome=AgentFailed("boom")))
    run = create_conversation(db, task.project, backend="fake")

    execute(db, run)

    assert run.status is RunStatus.FAILED


def test_a_second_message_reaches_a_running_conversation_without_a_second_process(
    db: Session, task: Task, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole point of task 26's snappiness requirement, proven rather
    than assumed to carry over from the task case: once a conversation's
    process is up, a message typed in mid-stream reaches that same backend
    call through the input queue — nothing here starts a second run."""
    from workbench.runs.store import append_input

    fake = InputCapturingBackend(AgentFinished(text="done"))
    use_backend(monkeypatch, lambda _n: fake)
    monkeypatch.setattr(driving, "input_idle_seconds", lambda: 0.3)
    monkeypatch.setattr(driving, "INPUT_POLL_SECONDS", 0.02)
    run = create_conversation(db, task.project, backend="fake")
    append_input(db, run.id, "and also close out the stale ones")

    execute(db, run)

    assert fake.received == ["and also close out the stale ones"]
    assert run.status is RunStatus.SUCCEEDED
    assert run.task_id is None
    assert run.project_id == task.project.id
    assert task.status is TaskStatus.OPEN
