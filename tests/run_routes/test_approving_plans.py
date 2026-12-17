"""Approving a plan, and choosing who plans, carries out and reviews."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from run_routes_support import FakeExecutor, a_task, plan_awaiting_review
from sqlalchemy.orm import Session

from workbench.database.models import Run, Task
from workbench.database.states import RunPhase, RunStatus

# --- Approving a plan ----------------------------------------------------------


def test_approving_a_plan_with_no_subtasks_starts_execute(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """Approving a plan with no subtasks starts execute."""
    from workbench.database.states import RunPhase

    run = plan_awaiting_review(session)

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
    run = plan_awaiting_review(session, backend="local", login="ian@example.com")

    response = client.post(f"/runs/{run.id}/approve")

    assert response.status_code == 303
    new_run = session.get(Run, executor.started[0])
    assert new_run is not None
    assert new_run.backend == "local"
    assert new_run.login == "ian@example.com"


def test_approving_a_decomposed_plan_creates_its_subtasks_instead(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """Approving a decomposed plan creates its subtasks instead."""
    task = a_task(session)
    run = plan_awaiting_review(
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
    from workbench.database.states import RunPhase

    assert children[0].entry_phase is RunPhase.EXECUTE
    assert children[1].entry_phase is None


def test_approving_a_decomposed_plan_again_does_not_create_subtasks(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """Approving a decomposed plan again does not create subtasks."""
    task = a_task(session)
    run = plan_awaiting_review(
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
    run = plan_awaiting_review(
        session, task=task, proposed_subtasks={"subtasks": [{"title": "x", "body": None}]}
    )

    client.post(f"/runs/{run.id}/approve")

    child = session.query(Task).filter_by(title="x").one()
    assert child.origin_ref == "staging"


def test_approving_a_run_that_is_not_awaiting_review_is_refused(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """Approving a run that is not awaiting review is refused."""
    run = plan_awaiting_review(session)
    run.status = RunStatus.SUCCEEDED
    session.commit()

    response = client.post(f"/runs/{run.id}/approve")

    assert "no+plan+awaiting+approval" in response.headers["location"]


def test_approving_a_non_plan_run_is_refused(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """Approving a non-plan run is refused."""
    from workbench.database.states import RunPhase
    from workbench.runs.store import create_run, finish_run

    run = create_run(session, a_task(session), RunPhase.EXECUTE, backend="claude")
    finish_run(session, run, RunStatus.AWAITING_REVIEW)

    response = client.post(f"/runs/{run.id}/approve")

    assert "no+plan+awaiting+approval" in response.headers["location"]


def test_approving_a_missing_run_is_a_404(client: TestClient, session: Session) -> None:
    """Approving a missing run is a 404."""
    assert client.post("/runs/999/approve").status_code == 404


def _review_awaiting(
    session: Session, task: Task, summary: str = "- missing the task run's login"
) -> Run:
    from workbench.runs.store import create_run, finish_run

    work = create_run(session, task, RunPhase.EXECUTE, backend="local")
    finish_run(session, work, RunStatus.SUCCEEDED, summary="Did the work.")
    review = create_run(session, task, RunPhase.REVIEW, backend="claude")
    finish_run(session, review, RunStatus.AWAITING_REVIEW, summary=summary)
    return review


# --- Plan with one agent, execute with another, review with a third ------------


def test_handoff_settings_are_stored_and_cleared(client: TestClient, session: Session) -> None:
    """Handoff settings are stored and cleared."""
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
    """A backend that cannot review is refused as reviewer."""
    project = a_task(session).project

    response = client.post(f"/projects/{project.id}/handoff", data={"review_agent": "local"})

    assert "cannot+review" in response.headers["location"]
    session.refresh(project)
    assert project.review_agent is None


def test_a_handoff_the_project_does_not_allow_is_refused(
    client: TestClient, session: Session
) -> None:
    """A handoff to an agent the project does not allow is refused."""
    project = a_task(session).project
    project.allowed_agents = ["claude"]
    session.commit()

    response = client.post(f"/projects/{project.id}/handoff", data={"execute_agent": "local"})

    assert "does+not+allow" in response.headers["location"]


def test_an_approved_plan_is_executed_by_the_projects_executor_with_the_plan(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """An approved plan is executed by the project's executor with the plan."""
    task = a_task(session)
    task.project.execute_agent = "local"
    session.commit()
    plan = plan_awaiting_review(session, task=task, backend="claude")

    client.post(f"/runs/{plan.id}/approve")

    work = session.query(Run).filter_by(task_id=task.id, phase=RunPhase.EXECUTE).one()
    assert work.backend == "local"
    assert "Here is the plan." in (work.seed_message or "")


def test_without_an_executor_the_planner_carries_out_its_own_plan(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """Without an executor the planner carries out its own plan."""
    task = a_task(session)
    plan = plan_awaiting_review(session, task=task, backend="claude")

    client.post(f"/runs/{plan.id}/approve")

    work = session.query(Run).filter_by(task_id=task.id, phase=RunPhase.EXECUTE).one()
    assert work.backend == "claude"
    assert work.seed_message is None


def test_sending_back_hands_the_findings_to_the_executor(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """Sending back hands the findings to the executor."""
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
    """Publishing over a review says so."""
    task = a_task(session)
    review = _review_awaiting(session, task)
    monkeypatch.setattr(
        "workbench.runs.publishing.publish_despite_review", lambda db, run: "https://gh/pr/9"
    )

    response = client.post(f"/runs/{review.id}/publish")

    from urllib.parse import unquote_plus

    location = unquote_plus(response.headers["location"])
    assert "Published over the review: https://gh/pr/9" in location


def test_only_a_review_waiting_on_a_person_can_be_sent_back(
    client: TestClient, session: Session
) -> None:
    """Only a review waiting on a person can be sent back."""
    plan = plan_awaiting_review(session, task=a_task(session))

    assert client.post(f"/runs/{plan.id}/send-back").status_code == 409


def test_the_page_offers_the_handoff_settings_and_the_review_buttons(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """The page offers the handoff settings and the review buttons."""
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
    """A choice made afresh does not carry an old message along."""
    from workbench.runs.store import create_run, finish_run

    task = a_task(session)
    old = create_run(session, task, RunPhase.EXECUTE, backend="local", seed_message="Old plan.")
    finish_run(session, old, RunStatus.FAILED)

    client.post(f"/tasks/{task.id}/runs", data={"phase": "execute", "agent": "claude"})

    fresh = session.query(Run).filter_by(task_id=task.id).order_by(Run.id.desc()).first()
    assert fresh is not None
    assert fresh.seed_message is None
