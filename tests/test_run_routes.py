"""Starting and stopping a run from the page.

The refusals matter more than the happy path here. Every one of them is an
ordinary answer to a button press — the machine is busy, that task is already
being worked, the unit would not start — and each has to come back as something
readable on a phone rather than as a 500 or a silent redirect.
"""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from workbench.app import app
from workbench.database.db import get_db, make_engine, reset_engine
from workbench.database.models import (
    Base,
    Project,
    Run,
    RunEvent,
    RunEventKind,
    RunInput,
    RunPhase,
    RunStatus,
    Task,
    TaskStatus,
    User,
)
from workbench.jsontypes import JsonObject
from workbench.runs import lifecycle
from workbench.runs import stream as stream_module
from workbench.runs.executors import Started, StartRefused


class FakeExecutor:
    """Starts nothing, records everything."""

    name = "fake"

    def __init__(self, refuses: str | None = None, alive: bool = True) -> None:
        self.refuses = refuses
        self.alive = alive
        self.started: list[int] = []
        self.cancelled: list[str] = []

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
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    """The app's database, and the process-wide engine, pointed at one file.

    Both, and at the *same* path, which matters here in a way it does not for
    the other route tests. The event stream cannot use the request's session —
    it outlives the request that opened it — so it reaches the database through
    `session_scope`, which builds its own engine from `WORKBENCH_DB`. Point
    those two at different files and the page renders from one while the stream
    reads from the other.
    """
    db_path = tmp_path / "data" / "test.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("WORKBENCH_DB", str(db_path))
    monkeypatch.setenv("WORKBENCH_MAX_CONCURRENT_RUNS", "2")
    reset_engine()
    engine = make_engine(f"sqlite+pysqlite:///{db_path}")
    Base.metadata.create_all(engine)

    def override() -> Iterator[Session]:
        db = Session(engine)
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override
    with Session(engine) as db:
        project = Project(
            user=User(name="ian"),
            owner="idm23",
            repo="workbench",
            github_url="https://github.com/idm23/workbench",
            default_branch="main",
        )
        db.add(Task(project=project, title="Write the runner"))
        db.add(Task(project=project, title="Something else"))
        db.commit()
        yield db
    app.dependency_overrides.clear()
    reset_engine()
    engine.dispose()


@pytest.fixture(autouse=True)
def brisk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real streaming, minus the waiting.

    A finished run's stream sweeps a few more times before closing, to be
    correct whatever order the writer committed in. At the real interval that
    is three seconds per test, which is three seconds CI spends watching a
    clock rather than checking anything.
    """
    monkeypatch.setattr(stream_module, "POLL_SECONDS", 0.001)


@pytest.fixture
def client(session: Session) -> TestClient:
    return TestClient(app, follow_redirects=False)


@pytest.fixture
def executor(monkeypatch: pytest.MonkeyPatch) -> FakeExecutor:
    fake = FakeExecutor()
    monkeypatch.setattr(lifecycle, "get_executor", lambda _name=None: fake)
    return fake


@pytest.fixture
def cloned(session: Session, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Pretend the project is checked out, so the page offers the button."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.setattr("workbench.app.local_checkout", lambda *_: checkout)
    return checkout


def a_task(session: Session, title: str = "Write the runner") -> Task:
    return session.query(Task).filter_by(title=title).one()


def test_starting_a_run_redirects_with_a_notice(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    task = a_task(session)

    response = client.post(f"/tasks/{task.id}/runs", data={"phase": "plan"})

    assert response.status_code == 303
    assert "Run+1+started" in response.headers["location"]
    assert executor.started == [1]


def test_the_run_is_recorded_against_the_task(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    task = a_task(session)

    client.post(f"/tasks/{task.id}/runs", data={"phase": "plan"})

    run = session.query(Run).one()
    assert run.task_id == task.id
    assert run.executor == "fake"
    assert run.status is RunStatus.QUEUED


def test_a_second_run_on_the_same_task_is_refused(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """One task, one worktree."""
    task = a_task(session)
    client.post(f"/tasks/{task.id}/runs", data={"phase": "plan"})

    response = client.post(f"/tasks/{task.id}/runs", data={"phase": "plan"})

    assert "already+working" in response.headers["location"]


def test_the_concurrency_cap_is_reported_not_enforced_silently(
    client: TestClient, session: Session, executor: FakeExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WORKBENCH_MAX_CONCURRENT_RUNS", "1")
    client.post(f"/tasks/{a_task(session).id}/runs", data={"phase": "plan"})

    response = client.post(f"/tasks/{a_task(session, 'Something else').id}/runs")

    assert "error=" in response.headers["location"]
    assert "limit+is+1" in response.headers["location"]


def test_a_parent_task_cannot_be_run(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """It describes work rather than being work."""
    parent = a_task(session)
    child = Task(project_id=parent.project_id, parent_id=parent.id, title="A child")
    session.add(child)
    session.commit()

    response = client.post(f"/tasks/{parent.id}/runs", data={"phase": "plan"})

    assert "sub-task" in response.headers["location"]
    assert executor.started == []


def test_an_executor_that_refuses_leaves_a_readable_reason(
    client: TestClient, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        lifecycle, "get_executor", lambda _name=None: FakeExecutor(refuses="Access denied")
    )

    response = client.post(f"/tasks/{a_task(session).id}/runs", data={"phase": "plan"})

    assert "Access+denied" in response.headers["location"]
    assert session.query(Run).one().status is RunStatus.FAILED


def test_an_unknown_phase_is_rejected_readably(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """The form never sends this, so it is a hand-made request."""
    response = client.post(f"/tasks/{a_task(session).id}/runs", data={"phase": "sideways"})

    assert "not+a+run+phase" in response.headers["location"]


# --- Choosing where to branch from ------------------------------------------


def test_the_default_origin_is_recorded_as_prod(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    task = a_task(session)

    client.post(f"/tasks/{task.id}/runs", data={"phase": "plan"})

    session.refresh(task)
    assert task.origin_ref is None


def test_choosing_staging_is_recorded_on_the_task(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    task = a_task(session)

    client.post(f"/tasks/{task.id}/runs", data={"phase": "plan", "origin": "staging"})

    session.refresh(task)
    assert task.origin_ref == "staging"


def test_an_invalid_origin_is_rejected_before_a_run_is_queued(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    task = a_task(session)

    response = client.post(
        f"/tasks/{task.id}/runs", data={"phase": "plan", "origin": "not-a-real-choice"}
    )

    assert "not+a+valid+origin" in response.headers["location"]
    assert session.query(Run).count() == 0


def test_a_branched_sibling_is_a_valid_origin(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    parent = a_task(session)
    sibling = Task(project_id=parent.project_id, parent_id=parent.id, title="sibling")
    task = Task(project_id=parent.project_id, parent_id=parent.id, title="task", branch=None)
    session.add_all([sibling, task])
    session.commit()
    sibling.branch = "workbench/task-3-sibling"
    session.commit()

    response = client.post(
        f"/tasks/{task.id}/runs", data={"phase": "plan", "origin": f"task:{sibling.id}"}
    )

    assert response.status_code == 303
    session.refresh(task)
    assert task.origin_ref == f"task:{sibling.id}"


def test_the_origin_is_not_re_asked_once_a_worktree_exists(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """Its branch is already fixed, so a later run has nothing to choose."""
    task = a_task(session)
    task.worktree_path = "/somewhere"
    task.branch = "workbench/task-1-write-the-runner"
    task.origin_ref = "staging"
    session.commit()

    response = client.post(
        f"/tasks/{task.id}/runs", data={"phase": "plan", "origin": "not-a-real-choice"}
    )

    assert response.status_code == 303
    session.refresh(task)
    assert task.origin_ref == "staging"


# --- Choosing the agent ------------------------------------------------------


def test_choosing_an_agent_is_recorded(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    task = a_task(session)

    client.post(f"/tasks/{task.id}/runs", data={"phase": "plan", "agent": "local"})

    run = session.query(Run).one()
    assert run.backend == "local"
    assert run.login is None


def test_choosing_a_named_claude_login_is_recorded(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    task = a_task(session)

    client.post(
        f"/tasks/{task.id}/runs",
        data={"phase": "plan", "agent": "claude:ian@example.com"},
    )

    run = session.query(Run).one()
    assert run.backend == "claude"
    assert run.login == "ian@example.com"


def test_an_unknown_agent_backend_is_refused_readably(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    task = a_task(session)

    response = client.post(f"/tasks/{task.id}/runs", data={"phase": "plan", "agent": "gpt"})

    assert "no+agent+backend+called" in response.headers["location"]
    assert session.query(Run).count() == 0


def test_an_agent_this_project_does_not_allow_is_refused(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    task = a_task(session)
    task.project.allowed_agents = ["claude"]
    session.commit()

    response = client.post(f"/tasks/{task.id}/runs", data={"phase": "plan", "agent": "local"})

    assert "does+not+allow+local" in response.headers["location"]
    assert session.query(Run).filter_by(status=RunStatus.QUEUED).count() == 0


def test_an_agent_this_project_allows_is_accepted(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    task = a_task(session)
    task.project.allowed_agents = ["local"]
    session.commit()

    response = client.post(f"/tasks/{task.id}/runs", data={"phase": "plan", "agent": "local"})

    assert response.status_code == 303
    run = session.query(Run).one()
    assert run.backend == "local"


# --- Retrying a failed run ---------------------------------------------------


def test_retrying_starts_a_new_run_of_the_same_phase(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """Not "plan" by default — the Retry button posts the failed run's own
    phase, so a failed execute run resumes execute rather than replanning."""
    task = a_task(session)
    task.worktree_path = "/somewhere"
    session.commit()
    session.add(
        Run(task_id=task.id, phase=RunPhase.EXECUTE, backend="fake", status=RunStatus.FAILED)
    )
    session.commit()

    response = client.post(f"/tasks/{task.id}/runs", data={"phase": "execute"})

    assert response.status_code == 303
    new_run = session.query(Run).filter_by(status=RunStatus.QUEUED).one()
    assert new_run.phase is RunPhase.EXECUTE
    assert executor.started == [new_run.id]


def test_retrying_reuses_the_last_runs_agent(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """The Retry form posts no `agent` at all — it is not a fresh choice, it
    is resuming a task already underway, and the only account its resume
    token or its worktree's Claude session actually exists for is the one the
    failed attempt used."""
    task = a_task(session)
    task.worktree_path = "/somewhere"
    session.commit()
    session.add(
        Run(
            task_id=task.id,
            phase=RunPhase.EXECUTE,
            backend="local",
            login="ian@example.com",
            status=RunStatus.FAILED,
        )
    )
    session.commit()

    response = client.post(f"/tasks/{task.id}/runs", data={"phase": "execute"})

    assert response.status_code == 303
    new_run = session.query(Run).filter_by(status=RunStatus.QUEUED).one()
    assert new_run.backend == "local"
    assert new_run.login == "ian@example.com"


def test_cancelling_asks_the_executor_to_stop(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    client.post(f"/tasks/{a_task(session).id}/runs", data={"phase": "plan"})

    response = client.post("/runs/1/cancel")

    assert response.status_code == 303
    assert executor.cancelled == ["fake-1"]


def test_cancelling_a_finished_run_says_so(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    client.post(f"/tasks/{a_task(session).id}/runs", data={"phase": "plan"})
    run = session.query(Run).one()
    run.status = RunStatus.SUCCEEDED
    session.commit()

    response = client.post(f"/runs/{run.id}/cancel")

    assert "already+succeeded" in response.headers["location"]


def test_cancelling_a_run_that_does_not_exist_is_a_404(
    client: TestClient, session: Session
) -> None:
    assert client.post("/runs/999/cancel").status_code == 404


# --- Approving a plan --------------------------------------------------------


def _plan_awaiting_review(
    session: Session,
    task: Task | None = None,
    proposed_subtasks: JsonObject | None = None,
    backend: str = "claude",
    login: str | None = None,
) -> Run:
    from workbench.database.models import RunPhase
    from workbench.runs.store import create_run, finish_run

    run = create_run(session, task or a_task(session), RunPhase.PLAN, backend=backend, login=login)
    finish_run(
        session,
        run,
        RunStatus.AWAITING_REVIEW,
        plan="Here is the plan.",
        proposed_subtasks=proposed_subtasks,
    )
    return run


def test_approving_a_plan_with_no_subtasks_starts_execute(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    from workbench.database.models import RunPhase

    run = _plan_awaiting_review(session)

    response = client.post(f"/runs/{run.id}/approve")

    assert response.status_code == 303
    assert "execute" in response.headers["location"]
    assert len(executor.started) == 1
    new_run = session.get(Run, executor.started[0])
    assert new_run is not None
    assert new_run.phase is RunPhase.EXECUTE
    assert new_run.task_id == run.task_id


def test_approving_a_plan_carries_its_own_backend_and_login(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """Not the project's current default — approving a plan starts execution
    in the same worktree the plan ran in, under the same login, since a
    restricted project may not even allow the default and a Claude session
    opened under a named login exists nowhere else."""
    run = _plan_awaiting_review(session, backend="local", login="ian@example.com")

    response = client.post(f"/runs/{run.id}/approve")

    assert response.status_code == 303
    new_run = session.get(Run, executor.started[0])
    assert new_run is not None
    assert new_run.backend == "local"
    assert new_run.login == "ian@example.com"


def test_approving_a_decomposed_plan_creates_its_subtasks_instead(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    task = a_task(session)
    run = _plan_awaiting_review(
        session,
        task=task,
        proposed_subtasks={
            "subtasks": [
                {"title": "Do part A", "body": "details", "ready_to_execute": True},
                {"title": "Investigate B", "body": None, "ready_to_execute": False},
            ]
        },
    )

    response = client.post(f"/runs/{run.id}/approve")

    assert response.status_code == 303
    assert "Created+2+subtask" in response.headers["location"]
    assert executor.started == []  # nothing was run — only tasks were created
    children = session.query(Task).filter_by(parent_id=task.id).order_by(Task.id).all()
    assert [c.title for c in children] == ["Do part A", "Investigate B"]
    from workbench.database.models import RunPhase

    assert children[0].entry_phase is RunPhase.EXECUTE
    assert children[1].entry_phase is None


def test_approving_a_decomposed_plan_again_does_not_create_subtasks(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    task = a_task(session)
    run = _plan_awaiting_review(
        session,
        task=task,
        proposed_subtasks={"subtasks": [{"title": "A"}, {"title": "B"}]},
    )
    client.post(f"/runs/{run.id}/approve")
    client.post(f"/runs/{run.id}/approve")
    children = session.query(Task).filter_by(parent_id=task.id).order_by(Task.id).all()
    assert [c.title for c in children] == ["A", "B"]
    # The route committed through its own session; re-read rather than trust
    # this session's cached copy, which still says awaiting_review.
    session.refresh(run)
    assert run.status is RunStatus.SUCCEEDED
    assert executor.started == []


def test_a_decomposed_subtask_defaults_its_origin_to_staging(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """Not the parent's own branch: the usual reason to decompose is a
    handful of independent pieces that should each land in staging on their
    own, and the parent's branch may never even be pushed (a plan that only
    decomposes never publishes)."""
    task = a_task(session)
    task.branch = "workbench/task-1-write-the-runner"
    session.commit()
    run = _plan_awaiting_review(
        session, task=task, proposed_subtasks={"subtasks": [{"title": "x", "body": None}]}
    )

    client.post(f"/runs/{run.id}/approve")

    child = session.query(Task).filter_by(title="x").one()
    assert child.origin_ref == "staging"


def test_approving_a_run_that_is_not_awaiting_review_is_refused(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    run = _plan_awaiting_review(session)
    run.status = RunStatus.SUCCEEDED
    session.commit()

    response = client.post(f"/runs/{run.id}/approve")

    assert "no+plan+awaiting+approval" in response.headers["location"]


def test_approving_a_non_plan_run_is_refused(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    from workbench.database.models import RunPhase
    from workbench.runs.store import create_run, finish_run

    run = create_run(session, a_task(session), RunPhase.EXECUTE, backend="claude")
    finish_run(session, run, RunStatus.AWAITING_REVIEW)

    response = client.post(f"/runs/{run.id}/approve")

    assert "no+plan+awaiting+approval" in response.headers["location"]


def test_approving_a_missing_run_is_a_404(client: TestClient, session: Session) -> None:
    assert client.post("/runs/999/approve").status_code == 404


# --- Syncing a worktree with its origin -------------------------------------


def test_syncing_a_task_with_no_worktree_is_refused(client: TestClient, session: Session) -> None:
    response = client.post(f"/tasks/{a_task(session).id}/sync")

    assert "no+worktree" in response.headers["location"]


def test_syncing_while_a_run_is_active_is_refused(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    task = a_task(session)
    task.worktree_path = "/somewhere"
    session.commit()
    client.post(f"/tasks/{task.id}/runs", data={"phase": "plan"})

    response = client.post(f"/tasks/{task.id}/sync")

    assert "in+progress" in response.headers["location"]


def test_syncing_an_uncloned_project_is_refused(client: TestClient, session: Session) -> None:
    task = a_task(session)
    task.worktree_path = "/somewhere"
    session.commit()

    response = client.post(f"/tasks/{task.id}/sync")

    assert "not+cloned" in response.headers["location"]


def test_a_successful_sync_says_so(
    client: TestClient, session: Session, monkeypatch: pytest.MonkeyPatch, cloned: Path
) -> None:
    from workbench.git.worktrees import Synced

    task = a_task(session)
    task.worktree_path = "/somewhere"
    session.commit()
    monkeypatch.setattr(
        "workbench.app.sync_worktree", lambda *a, **k: Synced("Already up to date.")
    )

    response = client.post(f"/tasks/{task.id}/sync")

    assert "Synced+with+main" in response.headers["location"]


def test_a_refused_sync_shows_the_reason(
    client: TestClient, session: Session, monkeypatch: pytest.MonkeyPatch, cloned: Path
) -> None:
    from workbench.git.worktrees import SyncRefused

    task = a_task(session)
    task.worktree_path = "/somewhere"
    session.commit()
    monkeypatch.setattr(
        "workbench.app.sync_worktree",
        lambda *a, **k: SyncRefused("has commits of its own"),
    )

    response = client.post(f"/tasks/{task.id}/sync")

    assert "commits+of+its+own" in response.headers["location"]


def test_syncing_a_missing_task_is_a_404(client: TestClient, session: Session) -> None:
    assert client.post("/tasks/9999/sync").status_code == 404


# --- Discarding what blocks a sync ------------------------------------------


def test_discarding_with_no_worktree_is_refused(client: TestClient, session: Session) -> None:
    response = client.post(f"/tasks/{a_task(session).id}/discard-changes")

    assert "no+worktree" in response.headers["location"]


def test_discarding_while_a_run_is_active_is_refused(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """An agent is writing into that directory right now."""
    task = a_task(session)
    task.worktree_path = "/somewhere"
    session.commit()
    client.post(f"/tasks/{task.id}/runs", data={"phase": "plan"})

    response = client.post(f"/tasks/{task.id}/discard-changes")

    assert "in+progress" in response.headers["location"]


def test_a_discard_says_where_the_work_went(
    client: TestClient, session: Session, monkeypatch: pytest.MonkeyPatch, cloned: Path
) -> None:
    """The whole argument for stashing is that it is recoverable, which is
    worth nothing if the notice does not say how."""
    from workbench.git.worktrees import Discarded

    task = a_task(session)
    task.worktree_path = "/somewhere"
    session.commit()
    monkeypatch.setattr(
        "workbench.app.discard_changes",
        lambda *a, **k: Discarded(stash="stash@{0}", summary="app.py | 2 +-"),
    )

    response = client.post(f"/tasks/{task.id}/discard-changes")

    assert "stash" in response.headers["location"]
    assert "pop" in response.headers["location"]


def test_discarding_a_clean_worktree_is_not_an_error(
    client: TestClient, session: Session, monkeypatch: pytest.MonkeyPatch, cloned: Path
) -> None:
    from workbench.git.worktrees import NothingToDiscard

    task = a_task(session)
    task.worktree_path = "/somewhere"
    session.commit()
    monkeypatch.setattr("workbench.app.discard_changes", lambda *a, **k: NothingToDiscard())

    response = client.post(f"/tasks/{task.id}/discard-changes")

    assert "notice=" in response.headers["location"]
    assert "error=" not in response.headers["location"]


def test_discarding_a_missing_task_is_a_404(client: TestClient, session: Session) -> None:
    assert client.post("/tasks/9999/discard-changes").status_code == 404


def test_a_task_with_a_worktree_is_offered_a_discard(
    client: TestClient, session: Session, cloned: Path
) -> None:
    task = a_task(session)
    task.worktree_path = "/somewhere"
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert f"/tasks/{task.id}/discard-changes" in page


# --- What the page offers --------------------------------------------------


def test_a_runnable_task_offers_to_plan(client: TestClient, session: Session, cloned: Path) -> None:
    page = client.get(f"/projects/{a_task(session).project_id}").text

    assert "/runs" in page
    assert ">Plan<" in page


def test_nothing_is_offered_before_the_project_is_cloned(
    client: TestClient, session: Session
) -> None:
    """There is nowhere for an agent to work yet."""
    page = client.get(f"/projects/{a_task(session).project_id}").text

    assert ">Plan<" not in page


def test_a_parent_task_is_not_offered_a_run(
    client: TestClient, session: Session, cloned: Path
) -> None:
    parent = a_task(session)
    session.add(Task(project_id=parent.project_id, parent_id=parent.id, title="A child"))
    session.commit()

    page = client.get(f"/projects/{parent.project_id}").text

    assert page.count(">Plan<") == 2


def test_a_parent_task_offers_to_collapse_its_subtasks(
    client: TestClient, session: Session, cloned: Path
) -> None:
    parent = a_task(session)
    session.add(Task(project_id=parent.project_id, parent_id=parent.id, title="A child"))
    session.commit()

    page = client.get(f"/projects/{parent.project_id}").text

    assert 'class="twist"' in page
    assert 'data-depth="0"' in page
    assert 'data-depth="1"' in page


def test_a_leaf_task_offers_no_collapse_toggle(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """Nothing to collapse — there is no subtree under a leaf."""
    page = client.get(f"/projects/{a_task(session).project_id}").text

    assert 'class="twist"' not in page


def test_a_parent_task_shows_a_progress_meter(
    client: TestClient, session: Session, cloned: Path
) -> None:
    parent = a_task(session)
    child = Task(project_id=parent.project_id, parent_id=parent.id, title="A child")
    session.add(child)
    session.commit()
    child.status = TaskStatus.DONE
    session.commit()

    page = client.get(f"/projects/{parent.project_id}").text

    assert "1/1 done" in page
    assert 'aria-valuenow="100"' in page


def test_a_task_body_is_rendered_as_markdown(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """The tree shows the same rendered Markdown a run's own page does —
    it used to show the raw `##` because the preview it displayed was a
    character-truncated fragment that could not safely be rendered."""
    task = a_task(session)
    task.body = "## A heading\n\nWith `code` in it."
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert "<h2>A heading</h2>" in page
    assert "<code>code</code>" in page
    assert "## A heading" not in page


def test_a_task_body_is_rendered_whole_rather_than_split(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """Folding is CSS clipping over the entire rendered document, so even a
    long body arrives complete — nothing is cut at a character offset, which
    is what used to hand the renderer two invalid halves."""
    task = a_task(session)
    task.body = "word " * 100  # 500 characters, far past the old 220 cut
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert '<details class="task-note foldable">' in page
    assert page.count("word") >= 100


def test_a_runnable_task_offers_an_origin_picker(
    client: TestClient, session: Session, cloned: Path
) -> None:
    page = client.get(f"/projects/{a_task(session).project_id}").text

    assert 'name="origin"' in page
    assert "main (prod)" in page
    assert "staging (dev)" in page


def test_a_task_with_an_existing_worktree_is_not_offered_a_picker(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """Its branch is already fixed, so there is nothing left to choose.

    The project's other seeded task has no worktree, so the picker still
    appears once on the page — just not for this one.
    """
    task = a_task(session)
    task.worktree_path = "/somewhere"
    task.branch = "workbench/task-1-write-the-runner"
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert page.count('name="origin"') == 1


def test_a_runnable_task_offers_an_agent_picker(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """Every backend this machine knows about, with no allowed list to
    narrow it — the real registry, not a fake one, since this is what a
    freshly installed machine actually offers."""
    page = client.get(f"/projects/{a_task(session).project_id}").text

    assert 'select name="agent"' in page
    assert "Claude (default login)" in page
    assert ">local<" in page


def test_a_restricted_project_sends_its_one_choice_as_a_hidden_field(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """Omitting `agent` would fall back to the project's default login, which
    a project allowed only one named login refuses outright — so even a
    single choice must still be sent, not left for the button to imply."""
    task = a_task(session)
    task.project.allowed_agents = ["claude:ian@example.com"]
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert 'select name="agent"' not in page
    assert '<input type="hidden" name="agent" value="claude:ian@example.com">' in page


def test_the_agent_picker_preselects_the_projects_backend(
    client: TestClient, session: Session, cloned: Path
) -> None:
    task = a_task(session)
    task.project.agent_backend = "local"
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert 'value="local" selected' in page


def test_the_ready_to_execute_panel_also_offers_an_agent_picker(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """The Ready-to-execute summary's Execute form is a second place a fresh
    run starts, distinct from the row further down — both need the choice,
    not just the one in the tree.

    The project's other seeded task has its own tree row too, with no worktree
    of its own — that is the third occurrence, not a sign this task got two.
    """
    task = a_task(session)
    task.entry_phase = RunPhase.EXECUTE
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert page.count('select name="agent"') == 3


def test_a_running_task_offers_to_stop_instead(
    client: TestClient, session: Session, cloned: Path, executor: FakeExecutor
) -> None:
    task = a_task(session)
    client.post(f"/tasks/{task.id}/runs", data={"phase": "plan"})

    page = client.get(f"/projects/{task.project_id}").text

    assert "/runs/1/cancel" in page
    assert "Stop run" in page


def test_a_task_with_a_worktree_offers_to_sync(
    client: TestClient, session: Session, cloned: Path
) -> None:
    task = a_task(session)
    task.worktree_path = "/somewhere"
    task.branch = "workbench/task-1-write-the-runner"
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert f"/tasks/{task.id}/sync" in page
    assert ">Sync<" in page


def test_a_task_with_no_worktree_yet_is_not_offered_a_sync(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """Its other seeded task has one, so the page should still show one Sync."""
    task = a_task(session)
    task.worktree_path = "/somewhere"
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert page.count(">Sync<") == 1


def test_a_task_actively_running_is_not_offered_a_sync(
    client: TestClient, session: Session, cloned: Path, executor: FakeExecutor
) -> None:
    """Nothing should touch a worktree a process is writing to right now."""
    task = a_task(session)
    task.worktree_path = "/somewhere"
    session.commit()
    client.post(f"/tasks/{task.id}/runs", data={"phase": "plan"})

    page = client.get(f"/projects/{task.project_id}").text

    assert ">Sync<" not in page


def test_a_plan_awaiting_review_still_offers_to_sync(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """The exact situation this exists for: nothing is actively running."""
    task = a_task(session)
    task.worktree_path = "/somewhere"
    session.commit()
    _plan_awaiting_review(session, task=task)

    page = client.get(f"/projects/{task.project_id}").text

    assert ">Sync<" in page


def test_a_plan_awaiting_review_offers_to_approve(
    client: TestClient, session: Session, cloned: Path
) -> None:
    task = a_task(session)
    run = _plan_awaiting_review(session, task=task)

    page = client.get(f"/projects/{task.project_id}").text

    assert f"/runs/{run.id}/approve" in page
    assert ">Execute<" in page
    assert "Discard" in page


def test_a_plan_already_carried_out_stops_offering_to_be_approved(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """The symptom of a superseded run still driving the row: the tree went
    on showing a plan's Execute button after a later run had done the work,
    so pressing it started another agent against finished work and nothing
    on the page ever changed."""
    from workbench.database.models import RunPhase
    from workbench.runs.store import create_run, finish_run

    task = a_task(session)
    run = _plan_awaiting_review(session, task=task)
    finish_run(
        session,
        create_run(session, task, RunPhase.EXECUTE, backend="claude"),
        RunStatus.SUCCEEDED,
        summary="Did the work.",
    )

    page = client.get(f"/projects/{task.project_id}").text

    assert f"/runs/{run.id}/approve" not in page
    assert ">Discard<" not in page


def test_a_decomposing_plan_says_how_many_subtasks(
    client: TestClient, session: Session, cloned: Path
) -> None:
    task = a_task(session)
    run = _plan_awaiting_review(
        session, task=task, proposed_subtasks={"subtasks": [{"title": "a"}, {"title": "b"}]}
    )

    page = client.get(f"/projects/{task.project_id}").text

    assert f"/runs/{run.id}/approve" in page
    assert "Approve (2 subtasks)" in page


def test_a_needs_replanning_execute_run_offers_to_plan_again(
    client: TestClient, session: Session, cloned: Path
) -> None:
    from workbench.database.models import RunOutcome, RunPhase, TaskStatus
    from workbench.runs.store import create_run, finish_run

    task = a_task(session)
    run = create_run(session, task, RunPhase.EXECUTE, backend="claude")
    run.agent_outcome = RunOutcome.NEEDS_REPLANNING
    task.status = TaskStatus.BLOCKED
    session.commit()
    finish_run(session, run, RunStatus.AWAITING_REVIEW, summary="stuck")

    page = client.get(f"/projects/{task.project_id}").text

    assert f"/tasks/{task.id}/runs" in page
    assert ">Plan<" in page
    # Re-planning resumes the same task, not a fresh origin choice.
    assert f"/runs/{run.id}/approve" not in page


def test_a_task_with_an_opened_pull_request_links_to_it(
    client: TestClient, session: Session, cloned: Path
) -> None:
    from workbench.runs.store import create_run, finish_run

    task = a_task(session)
    run = create_run(session, task, RunPhase.EXECUTE, backend="claude")
    finish_run(session, run, RunStatus.SUCCEEDED, summary="done")
    run.pr_url = "https://github.com/idm23/workbench/pull/7"
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert 'href="https://github.com/idm23/workbench/pull/7"' in page
    assert ">View PR<" in page


def test_a_task_with_no_pull_request_offers_no_link(
    client: TestClient, session: Session, cloned: Path
) -> None:
    page = client.get(f"/projects/{a_task(session).project_id}").text

    assert ">View PR<" not in page


def test_the_most_recent_pull_request_wins_over_an_earlier_run(
    client: TestClient, session: Session, cloned: Path
) -> None:
    from workbench.runs.store import create_run, finish_run

    task = a_task(session)
    first = create_run(session, task, RunPhase.EXECUTE, backend="claude")
    finish_run(session, first, RunStatus.SUCCEEDED, summary="done")
    first.pr_url = "https://github.com/idm23/workbench/pull/1"
    session.commit()
    second = create_run(session, task, RunPhase.EXECUTE, backend="claude")
    finish_run(session, second, RunStatus.SUCCEEDED, summary="done again")
    second.pr_url = "https://github.com/idm23/workbench/pull/2"
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert 'href="https://github.com/idm23/workbench/pull/2"' in page
    assert 'href="https://github.com/idm23/workbench/pull/1"' not in page


def test_a_task_with_an_open_pull_request_offers_no_new_run(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """The button `test_a_task_with_an_opened_pull_request_links_to_it` doesn't
    check: once a run has opened a PR, the branch is out for review and a
    fresh run against it would be redundant, not helpful."""
    from workbench.runs.store import create_run, finish_run

    task = a_task(session)
    run = create_run(session, task, RunPhase.EXECUTE, backend="claude")
    finish_run(session, run, RunStatus.SUCCEEDED, summary="done")
    run.pr_url = "https://github.com/idm23/workbench/pull/9"
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert ">View PR<" in page
    assert f'action="/tasks/{task.id}/runs"' not in page


def test_reopening_a_task_with_a_pull_request_still_offers_no_new_run(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """The status tick toggles `open`<->`done`, but `pr_url` is never cleared
    by that — so the `done`/`cancelled` guard alone would let the button
    reappear next to a branch that already has an open PR. This is the actual
    bug the `pr_url` check on the button closes off."""
    from workbench.runs.store import create_run, finish_run

    task = a_task(session)
    run = create_run(session, task, RunPhase.EXECUTE, backend="claude")
    finish_run(session, run, RunStatus.SUCCEEDED, summary="done")
    run.pr_url = "https://github.com/idm23/workbench/pull/9"
    task.status = TaskStatus.DONE
    session.commit()
    task.status = TaskStatus.OPEN
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert ">View PR<" in page
    assert f'action="/tasks/{task.id}/runs"' not in page


def test_a_done_task_is_not_offered_another_run(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """The project's other seeded task is still open, so a Plan button
    remains on the page — just not on this one."""
    task = a_task(session)
    task.status = TaskStatus.DONE
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert page.count(">Plan<") == 1
    assert ">Execute<" not in page


def test_an_execute_ready_task_offers_to_execute_first(
    client: TestClient, session: Session, cloned: Path
) -> None:
    from workbench.database.models import RunPhase

    task = a_task(session)
    task.entry_phase = RunPhase.EXECUTE
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    # Once in the "Ready to execute" summary at the top of the page, and once
    # more in its own row further down — see the `ready_to_execute` tests
    # below for the summary in isolation.
    assert page.count(">Execute<") == 2
    assert page.count(">Plan<") == 1  # the project's other, unplanned task


# --- The "Ready to execute" summary at the top of the page ------------------


def test_ready_to_execute_shows_a_plan_awaiting_review(
    client: TestClient, session: Session, cloned: Path
) -> None:
    task = a_task(session)
    run = _plan_awaiting_review(session, task=task)

    page = client.get(f"/projects/{task.project_id}").text

    assert "Ready to execute" in page
    assert "Here is the plan." in page
    # Once in the summary, and once more in the task's own row further down.
    assert page.count(f'action="/runs/{run.id}/approve"') == 2


def test_ready_to_execute_shows_a_decomposing_plans_subtask_count(
    client: TestClient, session: Session, cloned: Path
) -> None:
    task = a_task(session)
    _plan_awaiting_review(
        session, task=task, proposed_subtasks={"subtasks": [{"title": "a"}, {"title": "b"}]}
    )

    page = client.get(f"/projects/{task.project_id}").text

    assert "Ready to execute" in page
    assert page.count("Approve (2 subtasks)") == 2  # summary, and the task's own row


def test_ready_to_execute_includes_an_execute_ready_task(
    client: TestClient, session: Session, cloned: Path
) -> None:
    task = a_task(session)
    task.entry_phase = RunPhase.EXECUTE
    task.body = "Rename the field and update its callers."
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert "Ready to execute" in page
    assert "Rename the field and update its callers." in page
    assert page.count(f'action="/tasks/{task.id}/runs"') == 2  # summary, and its own row


def test_a_plan_on_the_tree_is_rendered_as_markdown(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """The actual bug this fixed: the Ready-to-execute panel is where a plan
    is most often read, and it was the one place still printing raw `##`
    while the run's own page rendered it."""
    task = a_task(session)
    run = _plan_awaiting_review(session, task=task)
    run.plan = "## Context\n\nSomething with `code`."
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert "<h2>Context</h2>" in page
    assert "<code>code</code>" in page
    assert "## Context" not in page


def test_a_long_plan_is_folded_whole_rather_than_split(
    client: TestClient, session: Session, cloned: Path
) -> None:
    task = a_task(session)
    run = _plan_awaiting_review(session, task=task)
    run.plan = "word " * 100
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert '<details class="task-note foldable">' in page
    assert page.count("word") >= 100


def test_ready_to_execute_omits_a_task_still_needing_its_first_plan(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """An ordinary, never-run task is ready to be *planned*, not executed —
    it keeps its "Plan" button in the tree but does not jump the queue."""
    page = client.get(f"/projects/{a_task(session).project_id}").text

    assert "Ready to execute" not in page


def test_ready_to_execute_omits_a_task_that_is_already_running(
    client: TestClient, session: Session, cloned: Path, executor: FakeExecutor
) -> None:
    task = a_task(session)
    client.post(f"/tasks/{task.id}/runs", data={"phase": "plan"})

    page = client.get(f"/projects/{task.project_id}").text

    assert "Ready to execute" not in page


def test_ready_to_execute_omits_a_task_with_an_open_pull_request(
    client: TestClient, session: Session, cloned: Path
) -> None:
    from workbench.runs.store import create_run, finish_run

    task = a_task(session)
    task.entry_phase = RunPhase.EXECUTE
    run = create_run(session, task, RunPhase.EXECUTE, backend="claude")
    finish_run(session, run, RunStatus.SUCCEEDED, summary="done")
    run.pr_url = "https://github.com/idm23/workbench/pull/3"
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert "Ready to execute" not in page


def test_ready_to_execute_omits_a_done_task(
    client: TestClient, session: Session, cloned: Path
) -> None:
    task = a_task(session)
    task.entry_phase = RunPhase.EXECUTE
    task.status = TaskStatus.DONE
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert "Ready to execute" not in page


# --- Typing into a run while it goes ----------------------------------------


def _running_run(session: Session) -> Run:
    from workbench.database.models import RunPhase
    from workbench.runs.store import create_run, mark_running

    run = create_run(session, a_task(session), RunPhase.EXECUTE, backend="claude")
    mark_running(session, run)
    return run


def test_sending_a_message_queues_it_and_logs_it(client: TestClient, session: Session) -> None:
    from workbench.database.models import RunEvent, RunEventKind, RunInput

    run = _running_run(session)

    response = client.post(f"/runs/{run.id}/message", data={"body": "also check the tests"})

    assert response.status_code == 303
    queued = session.query(RunInput).filter_by(run_id=run.id).one()
    assert queued.body == "also check the tests"
    logged = session.query(RunEvent).filter_by(run_id=run.id, kind=RunEventKind.INPUT).one()
    assert logged.payload == {"text": "also check the tests"}


def test_sending_an_empty_message_is_refused(client: TestClient, session: Session) -> None:
    run = _running_run(session)

    response = client.post(f"/runs/{run.id}/message", data={"body": "   "})

    assert "Type+something" in response.headers["location"]


def test_sending_a_message_to_a_run_that_is_not_running_is_refused(
    client: TestClient, session: Session
) -> None:
    run = a_finished_run(session)

    response = client.post(f"/runs/{run.id}/message", data={"body": "hello"})

    assert "not+active" in response.headers["location"]


def test_sending_a_message_to_a_missing_run_is_404(client: TestClient, session: Session) -> None:
    assert client.post("/runs/999/message", data={"body": "hello"}).status_code == 404


def test_a_running_conversation_offers_to_send_a_message(
    client: TestClient, session: Session
) -> None:
    run = _conversation(session)

    page = client.get(f"/runs/{run.id}").text

    assert f'action="/runs/{run.id}/message"' in page
    assert ">Send<" in page


def test_a_finished_run_does_not_offer_to_send_a_message(
    client: TestClient, session: Session
) -> None:
    run = a_finished_run(session)

    page = client.get(f"/runs/{run.id}").text

    assert "/message" not in page


def _conversation(session: Session, *, running: bool = True) -> Run:
    """A task conversation — now the only kind of run that takes messages."""
    from workbench.runs.store import create_task_conversation, mark_running

    run = create_task_conversation(session, a_task(session), backend="claude")
    if running:
        mark_running(session, run)
    return run


def _queued_run(session: Session) -> Run:
    """A run that exists but whose runner has not started yet.

    Not a contrived state: it is what every conversation looks like at the
    moment the page is first rendered.
    """
    from workbench.database.models import RunPhase
    from workbench.runs.store import create_run

    return create_run(session, a_task(session), RunPhase.EXECUTE, backend="claude")


def _reply_form(page: str) -> str:
    """The reply form's opening tag, or "" when the page has none."""
    match = re.search(r'<form[^>]*id="reply"[^>]*>', page)
    return match.group(0) if match else ""


def test_a_queued_conversation_renders_the_message_box_hidden_rather_than_not_at_all(
    client: TestClient, session: Session
) -> None:
    """The bug this fixes, and the reason it was invisible.

    Starting a conversation redirects here the instant the row exists, while
    the run is still queued and the runner is a process systemd has only just
    been asked to start. A form that is only *rendered* once the run is
    running is therefore a form nobody ever sees: the stream appends events
    and never re-renders the page, so the box arrived only for whoever
    happened to reload mid-run.
    """
    run = _conversation(session, running=False)

    page = client.get(f"/runs/{run.id}").text

    assert f'action="/runs/{run.id}/message"' in page
    assert "hidden" in _reply_form(page)


def test_a_running_conversation_shows_the_message_box_straight_away(
    client: TestClient, session: Session
) -> None:
    """Rendered hidden only while there is nothing listening yet."""
    run = _conversation(session)

    form = _reply_form(client.get(f"/runs/{run.id}").text)

    assert form, "the run page rendered no reply form at all"
    assert "hidden" not in form


def test_the_page_reveals_the_message_box_from_the_stream(
    client: TestClient, session: Session
) -> None:
    """The other half: without this listener the form stays hidden forever,
    because the only reload this page does is the one when the run ends."""
    run = _conversation(session, running=False)

    page = client.get(f"/runs/{run.id}").text

    assert 'source.addEventListener("status"' in page
    assert "reply.hidden" in page


def test_a_running_plan_or_execute_run_offers_no_message_box(
    client: TestClient, session: Session
) -> None:
    """It ends the moment the agent is done rather than listening, so a box
    here would take a message nothing would ever read."""
    run = _running_run(session)

    page = client.get(f"/runs/{run.id}").text

    assert _reply_form(page) == ""
    assert "/message" not in page


def test_a_finished_run_offers_to_be_continued(client: TestClient, session: Session) -> None:
    """The other half of ending promptly: a dialog is a deliberate act."""
    run = a_finished_run(session)
    run.resume_token = "session-abc"
    session.commit()

    page = client.get(f"/runs/{run.id}").text

    assert f'action="/runs/{run.id}/continue"' in page


def test_a_finished_run_with_no_session_offers_nothing_to_continue(
    client: TestClient, session: Session
) -> None:
    """Resuming nothing answers from no context at all, which looks identical
    from the outside and is much worse than saying there is nothing there."""
    run = a_finished_run(session)

    page = client.get(f"/runs/{run.id}").text

    assert "/continue" not in page


def test_continuing_a_finished_run_starts_a_conversation_on_its_task(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    run = a_finished_run(session)
    run.resume_token = "session-abc"
    session.commit()

    response = client.post(f"/runs/{run.id}/continue")

    started = session.query(Run).order_by(Run.id.desc()).first()
    assert started is not None and started.id != run.id
    assert started.phase is RunPhase.CONVERSATION
    assert started.task_id == run.task_id
    # Scoped to the task, never offered as the project's own conversation.
    assert started.project_id is None
    assert response.headers["location"] == f"/runs/{started.id}"


def test_continuing_a_run_that_never_finished_is_refused(
    client: TestClient, session: Session
) -> None:
    run = _running_run(session)
    run.resume_token = "session-abc"
    session.commit()

    response = client.post(f"/runs/{run.id}/continue")

    assert "not+finished" in response.headers["location"]


def test_continuing_with_a_typed_message_seeds_the_new_run(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    run = a_finished_run(session)
    run.resume_token = "session-abc"
    session.commit()

    response = client.post(
        f"/runs/{run.id}/continue", data={"message": "Please check CI on this branch."}
    )

    started = session.query(Run).order_by(Run.id.desc()).first()
    assert started is not None
    assert started.seed_message == "Please check CI on this branch."
    assert response.headers["location"] == f"/runs/{started.id}"


def test_continuing_with_the_split_shortcut_seeds_the_canned_message(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    from workbench.agents.prompts import SPLIT_SHORTCUT

    run = a_finished_run(session)
    run.resume_token = "session-abc"
    session.commit()

    client.post(f"/runs/{run.id}/continue", data={"shortcut": "split"})

    started = session.query(Run).order_by(Run.id.desc()).first()
    assert started is not None
    assert started.seed_message == SPLIT_SHORTCUT


def test_continuing_with_the_check_ci_shortcut_seeds_the_canned_message(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    from workbench.agents.prompts import CHECK_CI_SHORTCUT

    run = a_finished_run(session)
    run.resume_token = "session-abc"
    session.commit()

    client.post(f"/runs/{run.id}/continue", data={"shortcut": "check_ci"})

    started = session.query(Run).order_by(Run.id.desc()).first()
    assert started is not None
    assert started.seed_message == CHECK_CI_SHORTCUT


def test_continuing_with_neither_field_still_seeds_nothing(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """The bare-click path that already existed must keep working unchanged."""
    run = a_finished_run(session)
    run.resume_token = "session-abc"
    session.commit()

    client.post(f"/runs/{run.id}/continue")

    started = session.query(Run).order_by(Run.id.desc()).first()
    assert started is not None
    assert started.seed_message is None


# --- Reading a run back ----------------------------------------------------


def a_finished_run(session: Session, *, status: RunStatus = RunStatus.SUCCEEDED) -> Run:
    from workbench.database.models import RunEventKind, RunPhase
    from workbench.runs.store import append_event, create_run, finish_run, mark_running

    run = create_run(session, a_task(session), RunPhase.EXECUTE, backend="claude")
    mark_running(session, run)
    append_event(session, run.id, RunEventKind.TEXT, {"text": "Looking at the code."})
    append_event(session, run.id, RunEventKind.TOOL_USE, {"name": "Bash"})
    finish_run(session, run, status, summary="Added the tests.", diffstat=" a.py | 2 +-")
    return run


def test_a_run_page_renders_what_happened(client: TestClient, session: Session) -> None:
    run = a_finished_run(session)

    page = client.get(f"/runs/{run.id}").text

    assert "Looking at the code." in page
    assert "Added the tests." in page
    assert "a.py" in page


def test_the_page_renders_without_the_stream(client: TestClient, session: Session) -> None:
    """A run read back a week later has no stream to open."""
    run = a_finished_run(session)

    page = client.get(f"/runs/{run.id}").text

    assert "EventSource" not in page


def test_a_live_run_page_opens_a_stream_from_where_it_got_to(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    client.post(f"/tasks/{a_task(session).id}/runs", data={"phase": "plan"})
    run = session.query(Run).one()

    page = client.get(f"/runs/{run.id}").text

    assert "EventSource" in page
    assert f"/runs/{run.id}/events?after=" in page


def test_the_reported_cost_is_labelled_as_not_a_bill(client: TestClient, session: Session) -> None:
    """Under a subscription it is a token valuation, not money charged."""
    run = a_finished_run(session)
    run.total_cost_usd = 0.42
    session.commit()

    assert "not an amount charged" in client.get(f"/runs/{run.id}").text


def test_a_missing_run_is_a_404(client: TestClient, session: Session) -> None:
    assert client.get("/runs/999").status_code == 404


def test_the_stream_is_served_as_server_sent_events(client: TestClient, session: Session) -> None:
    run = a_finished_run(session)

    response = client.get(f"/runs/{run.id}/events")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    # Without this a buffering proxy waits for the whole response, which is
    # the one thing streaming cannot survive.
    assert response.headers["x-accel-buffering"] == "no"


def test_the_stream_replays_the_whole_log(client: TestClient, session: Session) -> None:
    run = a_finished_run(session)

    body = client.get(f"/runs/{run.id}/events").text

    assert "Looking at the code." in body
    assert body.count("\nevent: ") >= 3
    assert "event: end" in body


def test_the_stream_resumes_from_the_last_event_id_header(
    client: TestClient, session: Session
) -> None:
    """What a browser sends by itself on reconnect."""
    run = a_finished_run(session)

    body = client.get(f"/runs/{run.id}/events", headers={"Last-Event-ID": "2"}).text

    assert "Looking at the code." not in body
    assert "id: 3" in body


def test_the_after_parameter_resumes_too(client: TestClient, session: Session) -> None:
    """What the page uses on first load, having already rendered the past."""
    run = a_finished_run(session)

    body = client.get(f"/runs/{run.id}/events?after=2").text

    assert "Looking at the code." not in body


# --- Talking directly to a project ------------------------------------------


def a_project(session: Session) -> Project:
    return session.query(Project).one()


def test_talking_to_a_project_starts_a_conversation(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    project = a_project(session)

    response = client.post(f"/projects/{project.id}/conversation")

    assert response.status_code == 303
    run = session.query(Run).one()
    assert response.headers["location"] == f"/runs/{run.id}"
    assert run.project_id == project.id
    assert run.task_id is None
    assert run.phase is RunPhase.CONVERSATION
    assert executor.started == [run.id]


def test_a_second_click_resumes_the_first_conversation_rather_than_duplicating(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    project = a_project(session)
    client.post(f"/projects/{project.id}/conversation")

    response = client.post(f"/projects/{project.id}/conversation")

    assert response.status_code == 303
    assert response.headers["location"] == "/runs/1"
    assert session.query(Run).count() == 1


def test_a_full_task_cap_still_lets_the_project_talk(
    client: TestClient, session: Session, executor: FakeExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The project's chat has a slot of its own."""
    monkeypatch.setenv("WORKBENCH_MAX_CONCURRENT_RUNS", "1")
    project = a_project(session)
    client.post(f"/tasks/{a_task(session).id}/runs", data={"phase": "plan"})

    response = client.post(f"/projects/{project.id}/conversation")

    assert "error=" not in response.headers["location"]


def test_talking_to_a_missing_project_is_a_404(client: TestClient, session: Session) -> None:
    assert client.post("/projects/9999/conversation").status_code == 404


def test_nothing_offers_to_chat_before_the_project_is_cloned(
    client: TestClient, session: Session
) -> None:
    """There is nowhere for the conversation to run yet."""
    project = a_project(session)

    page = client.get(f"/projects/{project.id}").text

    assert f'action="/projects/{project.id}/chat"' not in page
    assert "Clone the repository first" in page


def test_a_cloned_project_has_a_chat_to_type_into(
    client: TestClient, session: Session, cloned: Path
) -> None:
    project = a_project(session)

    page = client.get(f"/projects/{project.id}").text

    assert f'action="/projects/{project.id}/chat"' in page


def test_the_first_message_starts_a_session_that_opens_with_it(
    client: TestClient, session: Session, cloned: Path, executor: FakeExecutor
) -> None:
    """No generic check-in turn: the agent sees what was typed as the opening."""
    project = a_project(session)

    response = client.post(
        f"/projects/{project.id}/chat",
        data={"message": "What is left to do?"},
        headers={"Accept": "application/json"},
    )

    assert response.status_code == 200
    run = session.get(Run, response.json()["run"])
    assert run is not None
    assert run.project_id == project.id
    assert run.phase is RunPhase.CONVERSATION
    assert run.seed_message == "What is left to do?"
    # First, and written before the runner was launched: the web process is
    # only certainly the run's one writer until then.
    first = session.query(RunEvent).filter_by(run_id=run.id).order_by(RunEvent.seq).first()
    assert first is not None
    assert first.seq == 1
    assert first.kind is RunEventKind.INPUT
    assert first.payload == {"text": "What is left to do?"}


def test_a_message_goes_into_the_session_already_running(
    client: TestClient, session: Session, cloned: Path, executor: FakeExecutor
) -> None:
    from workbench.runs.store import mark_running

    project = a_project(session)
    first = client.post(
        f"/projects/{project.id}/chat",
        data={"message": "Hello"},
        headers={"Accept": "application/json"},
    ).json()["run"]
    started = session.get(Run, first)
    assert started is not None
    mark_running(session, started)

    second = client.post(
        f"/projects/{project.id}/chat",
        data={"message": "And another thing"},
        headers={"Accept": "application/json"},
    ).json()["run"]

    assert second == first
    assert [row.body for row in session.query(RunInput).filter_by(run_id=first)] == [
        "And another thing"
    ]


def test_an_empty_message_is_refused(
    client: TestClient, session: Session, cloned: Path, executor: FakeExecutor
) -> None:
    project = a_project(session)

    response = client.post(
        f"/projects/{project.id}/chat",
        data={"message": "   "},
        headers={"Accept": "application/json"},
    )

    assert response.status_code == 409
    assert session.query(Run).count() == 0


def test_the_chat_form_works_without_script(
    client: TestClient, session: Session, cloned: Path, executor: FakeExecutor
) -> None:
    project = a_project(session)

    response = client.post(f"/projects/{project.id}/chat", data={"message": "Hello"})

    assert response.status_code == 303
    assert response.headers["location"] == f"/projects/{project.id}"


def test_the_page_streams_a_running_session_from_where_it_rendered(
    client: TestClient, session: Session, cloned: Path, executor: FakeExecutor
) -> None:
    project = a_project(session)
    run = client.post(
        f"/projects/{project.id}/chat",
        data={"message": "Hello"},
        headers={"Accept": "application/json"},
    ).json()["run"]

    page = client.get(f"/projects/{project.id}").text
    last = max(e.seq for e in session.query(RunEvent).filter_by(run_id=run))

    assert f'data-run="{run}"' in page
    assert f'data-after="{last}"' in page
    assert "Hello" in page


def test_a_project_scoped_run_page_renders_without_a_task(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    from workbench.runs.store import mark_running

    project = a_project(session)
    client.post(f"/projects/{project.id}/conversation")
    run = session.query(Run).one()
    mark_running(session, run)

    page = client.get(f"/runs/{run.id}").text

    assert f"{project.owner}/{project.repo}" in page
    assert f"/projects/{project.id}" in page
    assert ">Send<" in page


# --- Archiving finished tasks -------------------------------------------------


def test_a_done_task_offers_to_archive(client: TestClient, session: Session, cloned: Path) -> None:
    task = a_task(session)
    task.status = TaskStatus.DONE
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert f'action="/tasks/{task.id}/archive"' in page
    assert ">Archive<" in page


def test_an_open_task_does_not_offer_to_archive(
    client: TestClient, session: Session, cloned: Path
) -> None:
    page = client.get(f"/projects/{a_task(session).project_id}").text

    assert ">Archive<" not in page


def test_archiving_takes_a_task_off_the_tree(
    client: TestClient, session: Session, cloned: Path
) -> None:
    task = a_task(session)
    task.status = TaskStatus.DONE
    session.commit()

    client.post(f"/tasks/{task.id}/archive")
    page = client.get(f"/projects/{task.project_id}").text

    assert task.title not in page


def test_archiving_shows_a_count_and_a_link_on_the_project_page(
    client: TestClient, session: Session, cloned: Path
) -> None:
    task = a_task(session)
    task.status = TaskStatus.DONE
    session.commit()
    client.post(f"/tasks/{task.id}/archive")

    page = client.get(f"/projects/{task.project_id}").text

    assert "1 task archived" in page
    assert f'href="/projects/{task.project_id}/archive"' in page


def test_the_archive_page_shows_what_was_put_away(
    client: TestClient, session: Session, cloned: Path
) -> None:
    task = a_task(session)
    task.status = TaskStatus.DONE
    session.commit()
    client.post(f"/tasks/{task.id}/archive")

    page = client.get(f"/projects/{task.project_id}/archive").text

    assert task.title in page
    assert f'action="/tasks/{task.id}/unarchive"' in page


def test_an_empty_archive_says_so(client: TestClient, session: Session, cloned: Path) -> None:
    page = client.get(f"/projects/{a_task(session).project_id}/archive").text

    assert "Nothing archived yet." in page


def test_unarchiving_returns_a_task_to_the_tree(
    client: TestClient, session: Session, cloned: Path
) -> None:
    task = a_task(session)
    task.status = TaskStatus.DONE
    session.commit()
    client.post(f"/tasks/{task.id}/archive")

    client.post(f"/tasks/{task.id}/unarchive")

    page = client.get(f"/projects/{task.project_id}").text
    assert task.title in page


def test_archiving_a_parent_takes_its_children_too(
    client: TestClient, session: Session, cloned: Path
) -> None:
    parent = a_task(session)
    parent.status = TaskStatus.DONE
    session.commit()
    child = Task(
        project_id=parent.project_id, parent_id=parent.id, title="child", status=TaskStatus.DONE
    )
    session.add(child)
    session.commit()

    client.post(f"/tasks/{parent.id}/archive")

    page = client.get(f"/projects/{parent.project_id}").text
    assert parent.title not in page
    assert ">child<" not in page


def test_archiving_a_missing_task_is_a_404(client: TestClient, session: Session) -> None:
    assert client.post("/tasks/9999/archive").status_code == 404


def test_the_archive_page_of_a_missing_project_is_a_404(
    client: TestClient, session: Session
) -> None:
    assert client.get("/projects/9999/archive").status_code == 404


# --- The Discuss / Split / Check CI buttons ---------------------------------


def _awaiting_review_plan(session: Session, *, resume_token: str = "session-abc") -> Run:
    from workbench.database.models import RunPhase
    from workbench.runs.store import create_run, finish_run

    run = create_run(session, a_task(session), RunPhase.PLAN, backend="claude")
    finish_run(
        session,
        run,
        RunStatus.AWAITING_REVIEW,
        plan="## Plan\n\nDo the thing.",
        resume_token=resume_token,
    )
    return run


def test_an_awaiting_review_plan_offers_discuss_and_split(
    client: TestClient, session: Session
) -> None:
    """A plan nobody has approved yet is exactly when Split is wanted, so the
    buttons are not gated on the run being terminal."""
    run = _awaiting_review_plan(session)

    page = client.get(f"/runs/{run.id}").text

    assert f'action="/runs/{run.id}/continue"' in page
    assert "Discuss" in page
    assert ">Split<" in page
    assert 'name="shortcut" value="split"' in page


def test_the_shortcut_wording_never_reaches_the_browser(
    client: TestClient, session: Session
) -> None:
    """The button submits a name; the sentence behind it lives in
    `agents.prompts`. Shipping the text to the page and back would be a second
    copy of prompt wording, in the one place nobody would think to look."""
    from workbench.agents.prompts import SPLIT_SHORTCUT

    page = client.get(f"/runs/{_awaiting_review_plan(session).id}").text

    assert SPLIT_SHORTCUT not in page


def test_a_finished_execute_run_with_a_pr_offers_check_ci(
    client: TestClient, session: Session
) -> None:
    from workbench.runs.store import finish_run

    run = a_finished_run(session)
    run.resume_token = "session-abc"
    finish_run(
        session, run, RunStatus.SUCCEEDED, pr_url="https://github.com/idm23/workbench/pull/1"
    )

    page = client.get(f"/runs/{run.id}").text

    assert ">Check CI<" in page
    assert 'name="shortcut" value="check_ci"' in page


def test_a_finished_execute_run_with_no_pr_offers_no_check_ci(
    client: TestClient, session: Session
) -> None:
    """Discuss is still worth offering — Check CI is not, because there is no
    pull request to check."""
    run = a_finished_run(session)
    run.resume_token = "session-abc"
    session.commit()

    page = client.get(f"/runs/{run.id}").text

    assert ">Discuss<" in page
    assert "Check CI" not in page


def test_a_run_with_no_session_offers_no_discuss_buttons(
    client: TestClient, session: Session
) -> None:
    """Without a session to resume there is nothing to say anything *to*."""
    run = a_finished_run(session)

    page = client.get(f"/runs/{run.id}").text

    assert "discuss-dialog" not in page
    assert ">Split<" not in page


# --- Plan with one agent, execute with another, review with a third ----------


def _review_awaiting(
    session: Session, task: Task, summary: str = "- missing the task run's login"
) -> Run:
    from workbench.runs.store import create_run, finish_run

    work = create_run(session, task, RunPhase.EXECUTE, backend="local")
    finish_run(session, work, RunStatus.SUCCEEDED, summary="Did the work.")
    review = create_run(session, task, RunPhase.REVIEW, backend="claude")
    finish_run(session, review, RunStatus.AWAITING_REVIEW, summary=summary)
    return review


def test_handoff_settings_are_stored_and_cleared(client: TestClient, session: Session) -> None:
    project = a_task(session).project

    client.post(
        f"/projects/{project.id}/handoff", data={"execute_agent": "local", "review_agent": "claude"}
    )
    session.refresh(project)
    assert (project.execute_agent, project.review_agent) == ("local", "claude")

    client.post(f"/projects/{project.id}/handoff", data={"execute_agent": "", "review_agent": ""})
    session.refresh(project)
    assert (project.execute_agent, project.review_agent) == (None, None)


def test_a_backend_that_cannot_review_is_refused_as_reviewer(
    client: TestClient, session: Session
) -> None:
    project = a_task(session).project

    response = client.post(f"/projects/{project.id}/handoff", data={"review_agent": "local"})

    assert "cannot+review" in response.headers["location"]
    session.refresh(project)
    assert project.review_agent is None


def test_a_handoff_the_project_does_not_allow_is_refused(
    client: TestClient, session: Session
) -> None:
    project = a_task(session).project
    project.allowed_agents = ["claude"]
    session.commit()

    response = client.post(f"/projects/{project.id}/handoff", data={"execute_agent": "local"})

    assert "does+not+allow" in response.headers["location"]


def test_an_approved_plan_is_executed_by_the_projects_executor_with_the_plan(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    task = a_task(session)
    task.project.execute_agent = "local"
    session.commit()
    plan = _plan_awaiting_review(session, task=task, backend="claude")

    client.post(f"/runs/{plan.id}/approve")

    work = session.query(Run).filter_by(task_id=task.id, phase=RunPhase.EXECUTE).one()
    assert work.backend == "local"
    assert "Here is the plan." in (work.seed_message or "")


def test_without_an_executor_the_planner_carries_out_its_own_plan(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    task = a_task(session)
    plan = _plan_awaiting_review(session, task=task, backend="claude")

    client.post(f"/runs/{plan.id}/approve")

    work = session.query(Run).filter_by(task_id=task.id, phase=RunPhase.EXECUTE).one()
    assert work.backend == "claude"
    assert work.seed_message is None


def test_sending_back_hands_the_findings_to_the_executor(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    task = a_task(session)
    review = _review_awaiting(session, task)

    response = client.post(f"/runs/{review.id}/send-back")

    assert "Sent+back" in response.headers["location"]
    again = (
        session.query(Run)
        .filter_by(task_id=task.id, phase=RunPhase.EXECUTE)
        .order_by(Run.id.desc())
        .first()
    )
    assert again is not None
    assert again.backend == "local"  # whoever did the work, with no executor set
    assert again.seed_message is not None
    assert "missing the task run's login" in again.seed_message
    session.refresh(review)
    assert review.status is RunStatus.SUCCEEDED  # the buttons go with it


def test_publishing_over_a_review_says_so(
    client: TestClient, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = a_task(session)
    review = _review_awaiting(session, task)
    monkeypatch.setattr(
        "workbench.runs.runner.publish_despite_review", lambda db, run: "https://gh/pr/9"
    )

    response = client.post(f"/runs/{review.id}/publish")

    from urllib.parse import unquote_plus

    location = unquote_plus(response.headers["location"])
    assert "Published over the review: https://gh/pr/9" in location


def test_only_a_review_waiting_on_a_person_can_be_sent_back(
    client: TestClient, session: Session
) -> None:
    plan = _plan_awaiting_review(session, task=a_task(session))

    assert client.post(f"/runs/{plan.id}/send-back").status_code == 409


def test_the_page_offers_the_handoff_settings_and_the_review_buttons(
    client: TestClient, session: Session, cloned: Path
) -> None:
    task = a_task(session)
    review = _review_awaiting(session, task)

    page = client.get(f"/projects/{task.project_id}").text

    assert f"/projects/{task.project_id}/handoff" in page
    assert f"/runs/{review.id}/send-back" in page
    assert f"/runs/{review.id}/publish" in page


def test_a_retry_keeps_the_plan_it_was_executing(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """A handed-off execute run's seed is the approved plan. A retry that
    starts fresh — as one with a too-long old conversation now does — would
    otherwise get the task and no plan."""
    from workbench.runs.store import create_run, finish_run

    task = a_task(session)
    failed = create_run(
        session, task, RunPhase.EXECUTE, backend="local", seed_message="The approved plan."
    )
    finish_run(session, failed, RunStatus.FAILED, error="4 tool calls failed")

    client.post(f"/tasks/{task.id}/runs", data={"phase": "execute"})

    retry = session.query(Run).filter_by(task_id=task.id).order_by(Run.id.desc()).first()
    assert retry is not None
    assert retry.id != failed.id
    assert (retry.backend, retry.seed_message) == ("local", "The approved plan.")


def test_a_fresh_choice_carries_no_old_seed(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    from workbench.runs.store import create_run, finish_run

    task = a_task(session)
    old = create_run(session, task, RunPhase.EXECUTE, backend="local", seed_message="Old plan.")
    finish_run(session, old, RunStatus.FAILED)

    client.post(f"/tasks/{task.id}/runs", data={"phase": "execute", "agent": "claude"})

    fresh = session.query(Run).filter_by(task_id=task.id).order_by(Run.id.desc()).first()
    assert fresh is not None
    assert fresh.seed_message is None
