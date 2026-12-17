"""The runs going now: finding them, stopping one, and clearing away the dead."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from workbench.database.models import Run
from workbench.database.states import RunEventKind, RunStatus
from workbench.runs.executors import UnknownExecutor, get_executor
from workbench.runs.store import (
    append_event,
    finish_run,
)

logger = logging.getLogger(__name__)


#: How long a run is left alone before reaping will believe its executor.
#:
#: There is a window between recording a handle and the job actually existing —
#: systemd has accepted `start --no-block` but has not reached ExecStart — and
#: during it the executor honestly answers "not running". Reaping inside that
#: window would kill every run at the moment it was started.
REAP_GRACE_SECONDS = 30


def active_runs(db: Session) -> list[Run]:
    """Every run holding a concurrency slot, across all projects.

    Parameters
    ----------
    db : Session
        The database session.

    Returns
    -------
    list[Run]
        The runs.
    """
    return list(
        db.scalars(
            select(Run)
            .where(Run.status.in_([RunStatus.QUEUED, RunStatus.RUNNING]))
            .order_by(Run.id)
        ).all()
    )


def runs_holding_a_slot(db: Session) -> list[Run]:
    """The active runs counted against `max_concurrent_runs`.

    Every active run except a project's own conversation. That one has a slot
    of its own: it is the chat beside the task tree, one per project at most
    (`start_conversation` refuses a second), and a chat that had to queue
    behind task runs, or that stopped tasks starting while someone was
    reading it, would be no use as a place to talk about them. A task's
    conversation (Discuss) is still counted, because it is work on that task.

    Parameters
    ----------
    db : Session
        The database session.

    Returns
    -------
    list[Run]
        The runs.
    """
    return [run for run in active_runs(db) if run.project_id is None]


def active_run_for_task(db: Session, task_id: int) -> Run | None:
    """The newest run queued or running on a task.

    Parameters
    ----------
    db : Session
        The database session.
    task_id : int
        The task.

    Returns
    -------
    Run | None
        The run, or `None`.
    """
    return db.scalars(
        select(Run)
        .where(Run.task_id == task_id, Run.status.in_([RunStatus.QUEUED, RunStatus.RUNNING]))
        .order_by(Run.id.desc())
        .limit(1)
    ).first()


def active_run_for_project(db: Session, project_id: int) -> Run | None:
    """The project's own in-flight conversation, if it has one.

    Mirrors `active_run_for_task` exactly — a project's conversation is a
    run like any other, just scoped to `project_id` instead of `task_id`.

    Parameters
    ----------
    db : Session
        The database session.
    project_id : int
        The project.

    Returns
    -------
    Run | None
        The run, or `None`.
    """
    return db.scalars(
        select(Run)
        .where(Run.project_id == project_id, Run.status.in_([RunStatus.QUEUED, RunStatus.RUNNING]))
        .order_by(Run.id.desc())
        .limit(1)
    ).first()


@dataclass(frozen=True)
class NotCancellable:
    """The run has already stopped."""

    message: str


def cancel_run(db: Session, run: Run) -> Run | NotCancellable:
    """Ask a run to stop.

    Asking rather than killing: a stop request reaches the runner as SIGTERM,
    which it catches to record `cancelled` and let the agent's own child wind
    up. The row is only written by this function when there was nothing to ask
    — a queued run that never started has no process to be polite to.

    Parameters
    ----------
    db : Session
        The database session.
    run : Run
        The run.

    Returns
    -------
    Run | NotCancellable
        The run, or why it cannot be stopped.
    """
    if run.status.is_terminal:
        return NotCancellable(f"Run {run.id} already {run.status.value}.")

    if not run.handle:
        return finish_run(db, run, RunStatus.CANCELLED, error="Cancelled before it started.")

    implementation = get_executor(run.executor)
    if isinstance(implementation, UnknownExecutor):
        # The executor that started it is gone from this machine, so nothing
        # can stop it politely. Recording the truth beats leaving it `running`.
        return finish_run(db, run, RunStatus.CANCELLED, error=implementation.message)

    append_event(db, run.id, RunEventKind.NOTICE, {"text": "Cancellation requested."})
    if not implementation.cancel(run.handle):
        # The job is already gone. Reaping would catch this eventually; saying
        # so now is the same answer sooner.
        return finish_run(
            db, run, RunStatus.CANCELLED, error="The run was no longer running when cancelled."
        )

    # Deliberately not marked here. The runner writes `cancelled` itself when
    # the signal arrives, which records what it managed to do first — and if it
    # never does, reaping notices.
    return run


def reap(db: Session, grace_seconds: int = REAP_GRACE_SECONDS) -> list[Run]:
    """Finish runs whose job is gone but whose row still says otherwise.

    This is what keeps the concurrency cap honest. A killed process, an OOM, a
    machine rebooted mid-run — none of them get to write an outcome, and
    without this the row says `running` forever with a handle pointing at
    nothing.

    Returns what it reaped, so a caller can log it.

    Parameters
    ----------
    db : Session
        The database session.
    grace_seconds : int, default REAP_GRACE_SECONDS
        How long a new run may go without a process.

    Returns
    -------
    list[Run]
        The runs that were finished.
    """
    cutoff = datetime.now(UTC) - timedelta(seconds=grace_seconds)
    reaped: list[Run] = []

    for run in active_runs(db):
        created = run.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        if created > cutoff:
            # Too young to judge: it may not have reached ExecStart yet.
            continue
        if not run.handle:
            continue

        implementation = get_executor(run.executor)
        if isinstance(implementation, UnknownExecutor) or implementation.is_running(run.handle):
            continue

        logger.warning("Reaping run %s: %s is gone.", run.id, run.handle)
        finish_run(
            db,
            run,
            RunStatus.FAILED,
            error=(
                f"The run stopped without recording an outcome ({run.handle} is no longer "
                "running). It was most likely killed."
            ),
        )
        reaped.append(run)

    return reaped
