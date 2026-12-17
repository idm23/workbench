"""What earlier runs left to continue from, and the notices a run leaves in its log."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from workbench.database.models import Run, Task
from workbench.database.states import RunEventKind, RunPhase
from workbench.runs.store import append_event


def resume_token_for(db: Session, task: Task, backend: str) -> str | None:
    """The token that continues this task's earlier conversation, if any.

    Filtered by backend, never merely by recency: the token is opaque and means
    nothing to a backend other than the one that issued it, so handing a
    Claude token to some future backend would be worse than starting cold.

    Scoped to the task rather than the run because a plan run and the execute
    run that follows it are two attempts at one piece of work sharing one
    worktree — which is exactly why `branch` and `worktree_path` live on tasks.

    Parameters
    ----------
    db : Session
        The database session.
    task : Task
        The task.
    backend : str
        The backend's name.

    Returns
    -------
    str | None
        The token, or `None`.
    """
    return db.scalar(
        select(Run.resume_token)
        .where(
            Run.task_id == task.id,
            Run.backend == backend,
            Run.resume_token.is_not(None),
            # A review is a separate look, not a turn in the work's own
            # conversation: an execute run sent back after one must continue
            # the executor's session, not the reviewer's.
            Run.phase != RunPhase.REVIEW,
        )
        .order_by(Run.id.desc())
        .limit(1)
    )


def latest_execute_run(db: Session, task: Task) -> Run | None:
    """The newest execute run of a task — the work a review is looking at.

    Parameters
    ----------
    db : Session
        The database session.
    task : Task
        The task.

    Returns
    -------
    Run | None
        The run, or `None`.
    """
    return db.scalar(
        select(Run)
        .where(Run.task_id == task.id, Run.phase == RunPhase.EXECUTE)
        .order_by(Run.id.desc())
        .limit(1)
    )


def resume_token_for_project(db: Session, project_id: int, backend: str) -> str | None:
    """The token that continues this project's own conversation, if any.

    Same reasoning as `resume_token_for`, scoped to `project_id` instead of
    a task — this is what makes clicking back into "the project's
    conversation" continue it rather than starting cold.

    Parameters
    ----------
    db : Session
        The database session.
    project_id : int
        The project.
    backend : str
        The backend's name.

    Returns
    -------
    str | None
        The token, or `None`.
    """
    return db.scalar(
        select(Run.resume_token)
        .where(
            Run.project_id == project_id,
            Run.backend == backend,
            Run.resume_token.is_not(None),
        )
        .order_by(Run.id.desc())
        .limit(1)
    )


def notice(db: Session, run: Run, text: str) -> None:
    """Add a message from Workbench itself to a run's log.

    Parameters
    ----------
    db : Session
        The database session.
    run : Run
        The run.
    text : str
        The text.
    """
    append_event(db, run.id, RunEventKind.NOTICE, {"text": text})
