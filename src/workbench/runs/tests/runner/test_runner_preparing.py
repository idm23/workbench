"""What a run starts from: its worktree, its branch, its model and the run it continues."""

import subprocess
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from workbench.agents.protocol import AgentFinished
from workbench.agents.tests.fake import FakeBackend
from workbench.agents.tests.helpers import text_at
from workbench.database.models import Run, Task
from workbench.database.states import RunEventKind, RunPhase, RunStatus, TaskStatus
from workbench.git.worktrees import fetch_checkout
from workbench.nodes import Endpoint
from workbench.runs import preparing
from workbench.runs.history import resume_token_for
from workbench.runs.preparing import NotPrepared, model_for, prepare
from workbench.runs.runner import execute
from workbench.runs.store import create_run, finish_run
from workbench.runs.tests.runner.runner_support import events_for, task_of


def worktree_of(run: Run) -> Path:
    """Where a run's task is checked out, once the runner has made the worktree."""
    path = task_of(run).worktree_path
    assert path is not None
    return Path(path)


# --- Resuming ------------------------------------------------------------------


def test_an_execute_run_resumes_the_plan_that_preceded_it(
    db: Session, task: Task, checkout: Path, backend: FakeBackend
) -> None:
    """An execute run resumes the plan that preceded it."""
    plan = create_run(db, task, RunPhase.PLAN, backend="fake")
    finish_run(
        db,
        plan,
        RunStatus.AWAITING_REVIEW,
        plan="p",
        usage=AgentFinished("", resume_token="session-from-plan"),
    )
    execute_run = create_run(db, task, RunPhase.EXECUTE, backend="fake")

    execute(db, execute_run)

    assert backend.requests[0].resume_token == "session-from-plan"


def test_a_token_from_another_backend_is_never_reused(db: Session, task: Task) -> None:
    """It is opaque, and means nothing to the backend that did not issue it."""
    other = create_run(db, task, RunPhase.PLAN, backend="something-else")
    finish_run(
        db, other, RunStatus.AWAITING_REVIEW, usage=AgentFinished("", resume_token="not-ours")
    )

    assert resume_token_for(db, task, "fake") is None


def test_the_most_recent_token_wins(db: Session, task: Task) -> None:
    """The most recent token wins."""
    first = create_run(db, task, RunPhase.PLAN, backend="fake")
    finish_run(db, first, RunStatus.FAILED, usage=AgentFinished("", resume_token="older"))
    second = create_run(db, task, RunPhase.PLAN, backend="fake")
    finish_run(db, second, RunStatus.AWAITING_REVIEW, usage=AgentFinished("", resume_token="newer"))

    assert resume_token_for(db, task, "fake") == "newer"


def test_a_first_run_starts_cold(
    db: Session, task: Task, checkout: Path, backend: FakeBackend
) -> None:
    """A task's first run has no session to resume."""
    run = create_run(db, task, RunPhase.PLAN, backend="fake")

    execute(db, run)

    assert backend.requests[0].resume_token is None


# --- prepare() in isolation ----------------------------------------------------


def test_prepare_reports_the_project_that_is_missing(db: Session, run: Run) -> None:
    """Preparing a run names the project that has not been cloned."""
    result = prepare(db, run)

    assert isinstance(result, NotPrepared)
    assert "idm23/workbench" in result.message


def test_prepare_notes_each_slow_step_in_the_log(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """A first clone or a setup command is slow enough to look like a hang."""
    prepare(db, run)

    notices = [
        text_at(e.payload, "text") for e in events_for(db, run) if e.kind is RunEventKind.NOTICE
    ]
    assert any("worktree" in text for text in notices)


# --- Choosing what to branch from ----------------------------------------------


def test_prepare_rejects_an_origin_that_no_longer_resolves(
    db: Session, run: Run, checkout: Path
) -> None:
    """Defense in depth: the web route already validates this at request time."""
    task_of(run).origin_ref = "task:9999"
    db.commit()

    result = prepare(db, run)

    assert isinstance(result, NotPrepared)
    assert "not a valid origin" in result.message


def test_prepare_branches_from_the_chosen_origin(db: Session, run: Run, checkout: Path) -> None:
    """Preparing a run branches from the origin that was chosen."""
    task_of(run).origin_ref = "staging"
    db.commit()

    prepare(db, run)

    notices = [
        text_at(e.payload, "text") for e in events_for(db, run) if e.kind is RunEventKind.NOTICE
    ]
    assert any("from staging" in text for text in notices)


def test_prepare_fetches_before_creating_a_new_worktree(
    db: Session, run: Run, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fix for the actual trap: a clone that is never fetched again."""
    real_fetch = fetch_checkout
    calls = []
    monkeypatch.setattr(
        preparing,
        "fetch_checkout",
        lambda repo: calls.append(repo) or real_fetch(repo),
    )

    prepare(db, run)

    assert calls == [checkout]


def _git(path: Path, *args: str) -> None:
    subprocess.run(("git", *args), cwd=path, check=True, capture_output=True)


def _land_a_commit(checkout: Path, name: str = "LANDED.md") -> None:
    """Something merged into the base branch after the worktree was cut."""
    (checkout / name).write_text("landed since\n")
    _git(checkout, "add", ".")
    _git(checkout, "commit", "-m", f"add {name}")


def test_prepare_brings_an_existing_worktree_forward(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """The bug this replaces: only the run that *created* a worktree ever
    fetched, so every later run on that task worked from whatever the branch
    was cut from. Task 50's sat 27 commits behind `staging` while its agent
    planned against an `app.py` that had moved 200 lines."""
    execute(db, run)
    worktree = worktree_of(run)
    _land_a_commit(checkout)

    second = create_run(db, task_of(run), RunPhase.EXECUTE, backend="fake")
    prepare(db, second)

    assert (worktree / "LANDED.md").exists()
    notices = [
        text_at(e.payload, "text") for e in events_for(db, second) if e.kind is RunEventKind.NOTICE
    ]
    assert any("up to date with main" in text for text in notices)


def test_prepare_says_how_far_behind_a_worktree_it_cannot_move_is(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """Uncommitted work is never touched — but silence about it is what let
    the staleness hide, so the gap is stated instead."""
    execute(db, run)
    worktree = worktree_of(run)
    (worktree / "README.md").write_text("someone was mid-edit\n")
    _land_a_commit(checkout)

    second = create_run(db, task_of(run), RunPhase.EXECUTE, backend="fake")
    result = prepare(db, second)

    assert not isinstance(result, NotPrepared)
    notices = [
        text_at(e.payload, "text") for e in events_for(db, second) if e.kind is RunEventKind.NOTICE
    ]
    assert any("Could not bring the worktree forward" in text for text in notices)
    assert any("1 commit(s) behind main" in text for text in notices)
    assert (worktree / "README.md").read_text() == "someone was mid-edit\n"


def test_a_branch_carrying_its_own_commits_still_prepares(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """The constraint that stops this fix breaking everything else: a branch
    with commits of its own cannot fast-forward, and that is the ordinary
    state of a task between its execute run and the conversation after it."""
    execute(db, run)
    worktree = worktree_of(run)
    (worktree / "work.md").write_text("what the agent committed\n")
    _git(worktree, "add", ".")
    _git(worktree, "commit", "-m", "agent work")
    _land_a_commit(checkout)

    second = create_run(db, task_of(run), RunPhase.EXECUTE, backend="fake")
    result = prepare(db, second)

    assert not isinstance(result, NotPrepared)
    assert (worktree / "work.md").exists()


# The counterpart to plan and execute ending the moment the agent is done.
# Ending promptly is only reasonable because the thread can be picked back up
# deliberately, and this is that path.


def _worked_task(db: Session, run: Run, checkout: Path, backend: FakeBackend) -> Task:
    """A task that has been run once, so it has a worktree and a session."""
    execute(db, run)
    return task_of(run)


# --- Continuing a task's finished run ------------------------------------------


def test_a_task_conversation_runs_in_that_tasks_worktree(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """Not the clone, the way a project conversation does. A session token is
    keyed to the directory it was issued in, so resuming anywhere else starts
    cold while looking identical."""
    from workbench.runs.store import create_task_conversation

    task = _worked_task(db, run, checkout, backend)
    followup = create_task_conversation(db, task, backend="fake")

    execute(db, followup)

    assert str(backend.requests[-1].worktree) == task.worktree_path
    assert backend.requests[-1].phase is RunPhase.CONVERSATION


def test_a_task_conversation_resumes_the_session_that_ran_the_task(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """A task conversation resumes the session that ran the task."""
    from workbench.runs.store import create_task_conversation

    task = _worked_task(db, run, checkout, backend)
    followup = create_task_conversation(db, task, backend="fake")

    execute(db, followup)

    assert backend.requests[-1].resume_token == run.resume_token


def test_a_task_conversation_says_it_is_a_follow_up_not_a_second_attempt(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """A resumed agent reads a new prompt as a new instruction and starts
    working again — the opposite of what the button offered."""
    from workbench.runs.store import create_task_conversation

    task = _worked_task(db, run, checkout, backend)
    followup = create_task_conversation(db, task, backend="fake")

    execute(db, followup)

    assert "not a new attempt" in backend.requests[-1].prompt


def test_a_task_conversation_without_a_worktree_is_refused(
    db: Session, task: Task, checkout: Path, backend: FakeBackend
) -> None:
    """Nothing has run this task, so there is no directory the session could
    be resumed in."""
    from workbench.runs.store import create_task_conversation

    followup = create_task_conversation(db, task, backend="fake")

    execute(db, followup)

    assert followup.status is RunStatus.FAILED
    assert "worktree" in (followup.error or "")


def test_a_task_conversation_leaves_the_tasks_status_alone(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """Talking about work is not doing it. `record` routes on phase before it
    reads a task at all, which is what keeps this true."""
    from workbench.runs.store import create_task_conversation

    task = _worked_task(db, run, checkout, backend)
    task.status = TaskStatus.OPEN
    db.commit()
    followup = create_task_conversation(db, task, backend="fake")

    execute(db, followup)

    assert followup.status is RunStatus.SUCCEEDED
    assert task.status is TaskStatus.OPEN


def test_a_seeded_conversation_opens_with_the_seed_message(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """The whole point of seeding one: skip the empty 'I'm here' round trip
    and let the agent see what was actually asked straight away."""
    from workbench.runs.store import create_task_conversation

    task = _worked_task(db, run, checkout, backend)
    followup = create_task_conversation(
        db, task, backend="fake", seed_message="Please check CI on this branch."
    )

    execute(db, followup)

    assert "Please check CI on this branch." in backend.requests[-1].prompt


def test_an_unseeded_conversation_still_gets_the_generic_check_in(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """`seed_message` is optional — leaving it unset must not change today's
    behavior for a bare 'continue this conversation' click."""
    from workbench.runs.store import create_task_conversation

    task = _worked_task(db, run, checkout, backend)
    followup = create_task_conversation(db, task, backend="fake")

    execute(db, followup)

    assert "not a new attempt" in backend.requests[-1].prompt


def _endpoint_serving(model: str | None) -> Endpoint:
    return Endpoint(url="http://192.168.1.155:11434/v1", model=model, node="homebox-node-1")


# --- Which model a run asks a node for -----------------------------------------


def test_a_node_decides_the_model_when_nobody_else_has(monkeypatch: pytest.MonkeyPatch) -> None:
    """The failure this replaced: a head configured for nothing in particular
    asked every node for its own default, so a node holding anything else
    failed at the first request. The node knows which weights it pulled."""
    monkeypatch.delenv("WORKBENCH_LOCAL_MODEL", raising=False)
    run = Run(phase=RunPhase.EXECUTE, backend="local")

    assert model_for(run, _endpoint_serving("gpt-oss:20b")) == "gpt-oss:20b"


def test_an_explicit_setting_on_this_machine_outranks_the_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A default is not a decision, but `WORKBENCH_LOCAL_MODEL` is: someone
    typed it, and a node reporting otherwise does not overrule them."""
    monkeypatch.setenv("WORKBENCH_LOCAL_MODEL", "qwen3:8b")
    run = Run(phase=RunPhase.EXECUTE, backend="local")

    assert model_for(run, _endpoint_serving("gpt-oss:20b")) == "qwen3:8b"


def test_the_run_itself_outranks_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    """A model named on the run beats any other choice."""
    monkeypatch.setenv("WORKBENCH_LOCAL_MODEL", "qwen3:8b")
    run = Run(phase=RunPhase.EXECUTE, backend="local", model="something:else")

    assert model_for(run, _endpoint_serving("gpt-oss:20b")) == "something:else"


def test_with_no_node_and_no_setting_the_backend_decides(monkeypatch: pytest.MonkeyPatch) -> None:
    """None rather than this machine's default, so the choice stays in one
    place — `config.inference.local_model()`, inside the backend."""
    monkeypatch.delenv("WORKBENCH_LOCAL_MODEL", raising=False)
    run = Run(phase=RunPhase.EXECUTE, backend="local")

    assert model_for(run, None) is None
