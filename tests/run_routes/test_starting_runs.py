"""Starting and stopping a run from the page.

The refusals matter more than the happy path here. Every one of them is an
ordinary answer to a button press — the machine is busy, that task is already
being worked, the unit would not start — and each has to come back as something
readable on a phone rather than as a 500 or a silent redirect.
"""

import pytest
from fastapi.testclient import TestClient
from run_routes_support import FakeExecutor, a_task
from sqlalchemy.orm import Session

from workbench.database.models import Run, Task
from workbench.database.states import RunPhase, RunStatus
from workbench.runs import active, lifecycle


def test_starting_a_run_redirects_with_a_notice(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """Starting a run redirects with a notice."""
    task = a_task(session)

    response = client.post(f"/tasks/{task.id}/runs", data={"phase": "plan"})

    assert response.status_code == 303
    assert "Run+1+started" in response.headers["location"]
    assert executor.started == [1]


def test_the_run_is_recorded_against_the_task(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """The run is recorded against the task."""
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
    """The concurrency cap is reported not enforced silently."""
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
    """An executor that refuses leaves a readable reason."""
    monkeypatch.setattr(
        active, "get_executor", lambda _name=None: FakeExecutor(refuses="Access denied")
    )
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


# --- Choosing where to branch from ---------------------------------------------


def test_the_default_origin_is_recorded_as_prod(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """The default origin is recorded as prod."""
    task = a_task(session)

    client.post(f"/tasks/{task.id}/runs", data={"phase": "plan"})

    session.refresh(task)
    assert task.origin_ref is None


def test_choosing_staging_is_recorded_on_the_task(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """Choosing staging is recorded on the task."""
    task = a_task(session)

    client.post(f"/tasks/{task.id}/runs", data={"phase": "plan", "origin": "staging"})

    session.refresh(task)
    assert task.origin_ref == "staging"


def test_an_invalid_origin_is_rejected_before_a_run_is_queued(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """An invalid origin is rejected before a run is queued."""
    task = a_task(session)

    response = client.post(
        f"/tasks/{task.id}/runs", data={"phase": "plan", "origin": "not-a-real-choice"}
    )

    assert "not+a+valid+origin" in response.headers["location"]
    assert session.query(Run).count() == 0


def test_a_branched_sibling_is_a_valid_origin(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """A branched sibling is a valid origin."""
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


# --- Choosing the agent --------------------------------------------------------


def test_choosing_an_agent_is_recorded(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """Choosing an agent is recorded."""
    task = a_task(session)

    client.post(f"/tasks/{task.id}/runs", data={"phase": "plan", "agent": "local"})

    run = session.query(Run).one()
    assert run.backend == "local"
    assert run.login is None


def test_choosing_a_named_claude_login_is_recorded(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """Choosing a named Claude login is recorded."""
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
    """An unknown agent backend is refused readably."""
    task = a_task(session)

    response = client.post(f"/tasks/{task.id}/runs", data={"phase": "plan", "agent": "gpt"})

    assert "no+agent+backend+called" in response.headers["location"]
    assert session.query(Run).count() == 0


def test_an_agent_this_project_does_not_allow_is_refused(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """An agent this project does not allow is refused."""
    task = a_task(session)
    task.project.allowed_agents = ["claude"]
    session.commit()

    response = client.post(f"/tasks/{task.id}/runs", data={"phase": "plan", "agent": "local"})

    assert "does+not+allow+local" in response.headers["location"]
    assert session.query(Run).filter_by(status=RunStatus.QUEUED).count() == 0


def test_an_agent_this_project_allows_is_accepted(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """An agent this project allows is accepted."""
    task = a_task(session)
    task.project.allowed_agents = ["local"]
    session.commit()

    response = client.post(f"/tasks/{task.id}/runs", data={"phase": "plan", "agent": "local"})

    assert response.status_code == 303
    run = session.query(Run).one()
    assert run.backend == "local"


# --- Retrying a failed run -----------------------------------------------------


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
    """Cancelling asks the executor to stop."""
    client.post(f"/tasks/{a_task(session).id}/runs", data={"phase": "plan"})

    response = client.post("/runs/1/cancel")

    assert response.status_code == 303
    assert executor.cancelled == ["fake-1"]


def test_cancelling_a_finished_run_says_so(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """Cancelling a finished run says so."""
    client.post(f"/tasks/{a_task(session).id}/runs", data={"phase": "plan"})
    run = session.query(Run).one()
    run.status = RunStatus.SUCCEEDED
    session.commit()

    response = client.post(f"/runs/{run.id}/cancel")

    assert "already+succeeded" in response.headers["location"]


def test_cancelling_a_run_that_does_not_exist_is_a_404(
    client: TestClient, session: Session
) -> None:
    """Cancelling a run that does not exist is a 404."""
    assert client.post("/runs/999/cancel").status_code == 404
