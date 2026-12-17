"""The task tree: adding, starting, syncing, archiving and deleting tasks."""

from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Form
from fastapi.responses import RedirectResponse

from workbench.database.models import Run
from workbench.database.states import RunPhase, TaskStatus
from workbench.git.changes import Discarded, NothingToDiscard, discard_changes
from workbench.git.worktrees import Synced, SyncRefused, local_checkout, sync_worktree
from workbench.runs.active import active_run_for_task
from workbench.runs.lifecycle import request_run
from workbench.tasks import WrongProject, archive_task, create_task, set_status, unarchive_task
from workbench.tasks import delete_task as delete_task_and_children
from workbench.tasks.origin import origin_branch_for
from workbench.web.pages import DbSession, project_or_404, redirect, task_or_404

router = APIRouter()


@router.post("/projects/{project_id}/tasks")
def add_task(
    db: DbSession,
    project_id: int,
    title: Annotated[str, Form()],
    body: Annotated[str, Form()] = "",
    # A string, not an int: the "Top level" option submits an empty value, and
    # an int-typed field would reject that as a validation error rather than
    # reading it as "no parent".
    parent_id: Annotated[str, Form()] = "",
) -> RedirectResponse:
    """Add a task from the project page's form.

    Parameters
    ----------
    db : DbSession
        The database session.
    project_id : int
        The project.
    title : Annotated[str, Form()]
        The task's title.
    body : Annotated[str, Form()], default ''
        What was typed.
    parent_id : Annotated[str, Form()], default ''
        The task it goes under, if any.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    project = project_or_404(db, project_id)
    target = f"/projects/{project.id}"

    if not title.strip():
        return redirect(target, error="Enter a title for the task.")

    parent_key = int(parent_id) if parent_id.strip().isdigit() else None
    created = create_task(db, project, title=title, body=body, parent_id=parent_key)
    if isinstance(created, WrongProject):
        return redirect(target, error=created.message)
    return redirect(target)


@router.post("/tasks/{task_id}/status")
def set_task_status(
    db: DbSession, task_id: int, new_status: Annotated[str, Form()]
) -> RedirectResponse:
    """Change a task's status from the page.

    Parameters
    ----------
    db : DbSession
        The database session.
    task_id : int
        The task.
    new_status : Annotated[str, Form()]
        The status.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    task = task_or_404(db, task_id)
    target = f"/projects/{task.project_id}"

    try:
        status = TaskStatus(new_status)
    except ValueError:
        # The form only ever submits valid values, so this is a hand-crafted
        # request. Say what happened rather than returning a bare 422.
        return redirect(target, error=f"{new_status!r} is not a task status.")

    set_status(db, task, status)
    return redirect(target)


@router.post("/tasks/{task_id}/runs")
def start_task_run(
    db: DbSession,
    task_id: int,
    phase: Annotated[str, Form()] = "plan",
    origin: Annotated[str, Form()] = "",
    agent: Annotated[str, Form()] = "",
) -> RedirectResponse:
    """Hand a task to an agent.

    The refusals — the concurrency cap, a task already being worked, an
    executor that would not start — come back as messages rather than errors,
    because every one of them is an ordinary answer to a button press and the
    person reading it is on a phone.

    `agent` is `backend` or `backend:login`, as offered by `agent_options` on
    the project page — sent as a fresh choice, not the project's own default,
    which is why an unknown backend is refused here rather than silently
    falling back to it. The Retry and re-plan buttons carry no `agent` at
    all, because they are resuming a task already underway: they get the
    backend and login of its most recent run instead, since that is the only
    account a resume token or a Claude session under a named login actually
    exists for.

    Parameters
    ----------
    db : DbSession
        The database session.
    task_id : int
        The task.
    phase : Annotated[str, Form()], default 'plan'
        What the run is for.
    origin : Annotated[str, Form()], default ''
        The branch to start from.
    agent : Annotated[str, Form()], default ''
        The backend and login to use.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    task = task_or_404(db, task_id)
    target = f"/projects/{task.project_id}"

    try:
        chosen = RunPhase(phase)
    except ValueError:
        return redirect(target, error=f"{phase!r} is not a run phase.")

    # Everything past "which phase" — the children check, the origin, the
    # agent, the concurrency cap — is shared with the JSON API and the
    # project chat's own way of starting a run, so a refusal reads
    # identically whichever door it came through. See `request_run`.
    result = request_run(db, task, chosen, origin=origin or None, agent=agent or None)
    if isinstance(result, Run):
        return redirect(target, notice=f"Run {result.id} started ({chosen.value}).")
    return redirect(target, error=result.message)


@router.post("/tasks/{task_id}/sync")
def sync_task(db: DbSession, task_id: int) -> RedirectResponse:
    """Fast-forward a task's branch onto its origin, from a phone.

    A task's branch is set once, when its worktree is first created, and
    nothing brings it forward after that — so a task left sitting between
    planning and approval quietly falls behind whatever its origin has since
    gained. This is the fix that does not need a terminal: refuses rather
    than reconciling, exactly like the checks a deploy already makes.

    Parameters
    ----------
    db : DbSession
        The database session.
    task_id : int
        The task.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    task = task_or_404(db, task_id)
    target = f"/projects/{task.project_id}"

    if task.worktree_path is None:
        return redirect(target, error="This task has no worktree yet.")

    if active_run_for_task(db, task.id) is not None:
        return redirect(target, error="Wait for the run in progress to finish first.")

    checkout = local_checkout(task.project.owner, task.project.repo)
    if checkout is None:
        return redirect(
            target, error=f"{task.project.owner}/{task.project.repo} is not cloned here."
        )

    base_branch = origin_branch_for(task)
    result = sync_worktree(checkout, Path(task.worktree_path), base_branch)
    if isinstance(result, Synced):
        return redirect(target, notice=f"Synced with {base_branch}.")
    if isinstance(result, SyncRefused):
        return redirect(target, error=result.message)
    return redirect(target, error=f"{result.message} {result.stderr}".strip())


@router.post("/tasks/{task_id}/discard-changes")
def discard_task_changes(db: DbSession, task_id: int) -> RedirectResponse:
    """Stash whatever is uncommitted in a task's worktree, so Sync can run.

    `Sync` refuses a worktree with uncommitted changes — correctly, since that
    is someone's in-progress work — but until now nothing could resolve that
    refusal from the app, on any device. A worktree left dirty by an abandoned
    run was therefore stuck permanently: it could not be brought forward, and
    the only way to clear it was a shell on the server. Task 50's sat that way
    while its runs planned against code 27 commits old.

    Named `discard-changes` rather than `discard`, because the tree already has
    a Discard that cancels a *run*. Two buttons a press apart should not share
    a word when one ends an agent and the other touches a filesystem.

    Nothing is destroyed — see `discard_changes`, which stashes — so this needs
    no confirmation step, which matters because the thing it unblocks is most
    often reached from a phone.

    Parameters
    ----------
    db : DbSession
        The database session.
    task_id : int
        The task.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    task = task_or_404(db, task_id)
    target = f"/projects/{task.project_id}"

    if task.worktree_path is None:
        return redirect(target, error="This task has no worktree yet.")

    if active_run_for_task(db, task.id) is not None:
        # The same guard `sync_task` uses, for a stronger reason: an agent is
        # writing into this directory right now.
        return redirect(target, error="Wait for the run in progress to finish first.")

    result = discard_changes(Path(task.worktree_path))
    if isinstance(result, NothingToDiscard):
        return redirect(target, notice="Nothing to discard — the worktree is already clean.")
    if isinstance(result, Discarded):
        # The reference, not just the fact: this is recoverable, and a notice
        # that does not say how is no better than having destroyed it.
        return redirect(
            target,
            notice=(
                f"Stashed the worktree's changes as {result.stash}; "
                f"`git stash pop` in the worktree restores them."
            ),
        )
    return redirect(target, error=f"{result.message} {result.stderr}".strip())


@router.post("/tasks/{task_id}/delete")
def delete_task(db: DbSession, task_id: int) -> RedirectResponse:
    """Delete a task and everything under it.

    Children, runs, and events go by database cascade. The worktree does not —
    it is a directory on disk that only this row knows the path of, so it has
    to be removed before the row that names it.

    Parameters
    ----------
    db : DbSession
        The database session.
    task_id : int
        The task.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    task = task_or_404(db, task_id)
    target = f"/projects/{task.project_id}"

    title = delete_task_and_children(db, task)
    return redirect(target, notice=f"Deleted {title!r}.")


@router.post("/tasks/{task_id}/archive")
def archive_task_route(db: DbSession, task_id: int) -> RedirectResponse:
    """Take a finished task off the tree without deleting it.

    Nothing here checks that the task is actually finished — the button
    offering this only renders for one that is, and a task archived by
    mistake is one `Unarchive` away from back exactly where it was.

    Parameters
    ----------
    db : DbSession
        The database session.
    task_id : int
        The task.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    task = task_or_404(db, task_id)
    target = f"/projects/{task.project_id}"

    title = archive_task(db, task)
    return redirect(target, notice=f"Archived {title!r}.")


@router.post("/tasks/{task_id}/unarchive")
def unarchive_task_route(db: DbSession, task_id: int) -> RedirectResponse:
    """Put an archived task back on the tree.

    Parameters
    ----------
    db : DbSession
        The database session.
    task_id : int
        The task.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    task = task_or_404(db, task_id)
    target = f"/projects/{task.project_id}/archive"

    title = unarchive_task(db, task)
    return redirect(target, notice=f"Restored {title!r}.")
