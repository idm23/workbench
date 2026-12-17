"""What the project page offers for a task, whatever state its run is in."""

from pathlib import Path

from fastapi.testclient import TestClient
from run_routes_support import FakeExecutor, a_task, plan_awaiting_review
from sqlalchemy.orm import Session

from workbench.database.models import Task
from workbench.database.states import RunPhase, RunStatus, TaskStatus


def test_a_runnable_task_offers_to_plan(client: TestClient, session: Session, cloned: Path) -> None:
    """A runnable task offers to plan."""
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
    """A parent task is not offered a run."""
    parent = a_task(session)
    session.add(Task(project_id=parent.project_id, parent_id=parent.id, title="A child"))
    session.commit()

    page = client.get(f"/projects/{parent.project_id}").text

    assert page.count(">Plan<") == 2


def test_a_parent_task_offers_to_collapse_its_subtasks(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """A parent task offers to collapse its subtasks."""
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
    """A parent task shows a progress meter."""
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
    """A runnable task offers an origin picker."""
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
    """The agent picker preselects the project's backend."""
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
    """A running task offers to stop instead."""
    task = a_task(session)
    client.post(f"/tasks/{task.id}/runs", data={"phase": "plan"})

    page = client.get(f"/projects/{task.project_id}").text

    assert "/runs/1/cancel" in page
    assert "Stop run" in page


def test_a_task_with_a_worktree_offers_to_sync(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """A task with a worktree offers to sync."""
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
    plan_awaiting_review(session, task=task)

    page = client.get(f"/projects/{task.project_id}").text

    assert ">Sync<" in page


def test_a_plan_awaiting_review_offers_to_approve(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """A plan awaiting review offers to approve."""
    task = a_task(session)
    run = plan_awaiting_review(session, task=task)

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
    from workbench.database.states import RunPhase
    from workbench.runs.store import create_run, finish_run

    task = a_task(session)
    run = plan_awaiting_review(session, task=task)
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
    """A decomposing plan says how many subtasks."""
    task = a_task(session)
    run = plan_awaiting_review(
        session, task=task, proposed_subtasks={"subtasks": [{"title": "a"}, {"title": "b"}]}
    )

    page = client.get(f"/projects/{task.project_id}").text

    assert f"/runs/{run.id}/approve" in page
    assert "Approve (2 subtasks)" in page


def test_a_needs_replanning_execute_run_offers_to_plan_again(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """A needs replanning execute run offers to plan again."""
    from workbench.database.states import RunOutcome, RunPhase, TaskStatus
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
    """A task with an opened pull request links to it."""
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
    """A task with no pull request offers no link."""
    page = client.get(f"/projects/{a_task(session).project_id}").text

    assert ">View PR<" not in page


def test_the_most_recent_pull_request_wins_over_an_earlier_run(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """The most recent pull request wins over an earlier run."""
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
    """An execute ready task offers to execute first."""
    from workbench.database.states import RunPhase

    task = a_task(session)
    task.entry_phase = RunPhase.EXECUTE
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    # Once in the "Ready to execute" summary at the top of the page, and once
    # more in its own row further down — see the `ready_to_execute` tests
    # below for the summary in isolation.
    assert page.count(">Execute<") == 2
    assert page.count(">Plan<") == 1  # the project's other, unplanned task
