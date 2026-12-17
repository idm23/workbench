"""The "Ready to execute" summary, and the buttons that talk to a finished run."""

from pathlib import Path

from fastapi.testclient import TestClient
from run_routes_support import FakeExecutor, a_finished_run, a_task, plan_awaiting_review
from sqlalchemy.orm import Session

from workbench.agents.protocol import AgentFinished
from workbench.database.models import Run
from workbench.database.states import RunPhase, RunStatus, TaskStatus

# --- The "Ready to execute" summary at the top of the page ---------------------


def test_ready_to_execute_shows_a_plan_awaiting_review(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """The summary shows a plan that is awaiting review."""
    task = a_task(session)
    run = plan_awaiting_review(session, task=task)

    page = client.get(f"/projects/{task.project_id}").text

    assert "Ready to execute" in page
    assert "Here is the plan." in page
    # Once in the summary, and once more in the task's own row further down.
    assert page.count(f'action="/runs/{run.id}/approve"') == 2


def test_ready_to_execute_shows_a_decomposing_plans_subtask_count(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """The summary says how many subtasks a plan would add."""
    task = a_task(session)
    plan_awaiting_review(
        session, task=task, proposed_subtasks={"subtasks": [{"title": "a"}, {"title": "b"}]}
    )

    page = client.get(f"/projects/{task.project_id}").text

    assert "Ready to execute" in page
    assert page.count("Approve (2 subtasks)") == 2  # summary, and the task's own row


def test_ready_to_execute_includes_an_execute_ready_task(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """The summary includes a task that can skip planning."""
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
    run = plan_awaiting_review(session, task=task)
    run.plan = "## Context\n\nSomething with `code`."
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert "<h2>Context</h2>" in page
    assert "<code>code</code>" in page
    assert "## Context" not in page


def test_a_long_plan_is_folded_whole_rather_than_split(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """A long plan is folded whole rather than split."""
    task = a_task(session)
    run = plan_awaiting_review(session, task=task)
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
    """The summary leaves out a task that is already running."""
    task = a_task(session)
    client.post(f"/tasks/{task.id}/runs", data={"phase": "plan"})

    page = client.get(f"/projects/{task.project_id}").text

    assert "Ready to execute" not in page


def test_ready_to_execute_omits_a_task_with_an_open_pull_request(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """The summary leaves out a task with an open pull request."""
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
    """The summary leaves out a task that is done."""
    task = a_task(session)
    task.entry_phase = RunPhase.EXECUTE
    task.status = TaskStatus.DONE
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert "Ready to execute" not in page


def _awaiting_review_plan(session: Session, *, resume_token: str = "session-abc") -> Run:
    from workbench.database.states import RunPhase
    from workbench.runs.store import create_run, finish_run

    run = create_run(session, a_task(session), RunPhase.PLAN, backend="claude")
    finish_run(
        session,
        run,
        RunStatus.AWAITING_REVIEW,
        plan="## Plan\n\nDo the thing.",
        usage=AgentFinished("", resume_token=resume_token),
    )
    return run


# --- The Discuss / Split / Check CI buttons ------------------------------------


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
    """A finished execute run with a pull request offers Check CI."""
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
