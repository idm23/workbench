"""Every write against a run and its event log, in one place.

The runner writes these while a run is in flight; the API and the event stream
read them. Keeping the writes here rather than inline in the runner is what
lets PR-3's cancel and reap paths move a run to a terminal state the same way
the runner does, instead of inventing a second spelling of "finished".

The transactions are deliberately small. A run lasts minutes, and holding one
SQLite write transaction open for its duration would block every other writer
on the machine for that long. More importantly the event log has to be
*readable while the run is still going* — that is the entire point of storing
it — and an uncommitted event is invisible to the reader tailing the stream.
So each event is its own committed transaction.
"""

import logging
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from workbench.database.models import Project, Run, RunEvent, RunInput, Task
from workbench.database.states import RunEventKind, RunOutcome, RunPhase, RunStatus
from workbench.jsontypes import JsonObject

logger = logging.getLogger(__name__)


def create_run(
    db: Session,
    task: Task,
    phase: RunPhase,
    backend: str,
    login: str | None = None,
    seed_message: str | None = None,
) -> Run:
    """Record the intent to run, before anything is spawned.

    The row exists in `queued` so that the thing which starts the process has
    an id to hand it, and so a run that never starts is still visible rather
    than lost.

    `seed_message` is what an execute run is handed beyond its task: an
    approved plan written by a different agent, or a review's findings when
    work is sent back. See `preparing.prepare`.

    Parameters
    ----------
    db : Session
        The database session.
    task : Task
        The task.
    phase : RunPhase
        What the run is for.
    backend : str
        The backend's name.
    login : str | None, default None
        Which named login to use; the default one when omitted.
    seed_message : str | None, default None
        What a person typed to start it.

    Returns
    -------
    Run
        The run.
    """
    run = Run(
        task_id=task.id,
        phase=phase,
        backend=backend,
        status=RunStatus.QUEUED,
        login=login,
        seed_message=seed_message,
    )
    db.add(run)
    db.commit()
    return run


def create_conversation(
    db: Session, project: Project, backend: str, seed_message: str | None = None
) -> Run:
    """Record the intent to talk to a project directly — the conversation
    counterpart to `create_run`, with a project instead of a task and no
    phase to choose (`RunPhase.CONVERSATION` is the only one there is).

    `seed_message` is what someone typed to start it, from the chat beside
    the task tree; see `prompts.seeded_conversation_prompt`.

    Parameters
    ----------
    db : Session
        The database session.
    project : Project
        The project.
    backend : str
        The backend's name.
    seed_message : str | None, default None
        What a person typed to start it.

    Returns
    -------
    Run
        The run.
    """
    run = Run(
        project_id=project.id,
        phase=RunPhase.CONVERSATION,
        backend=backend,
        status=RunStatus.QUEUED,
        seed_message=seed_message,
    )
    db.add(run)
    db.commit()
    if seed_message:
        # Recorded as the chat's own message now, before anything starts the
        # runner: this is the only moment the web process is certainly the
        # run's one writer, which is what `next_seq` relies on.
        append_event(db, run.id, RunEventKind.INPUT, {"text": seed_message})
    return run


def create_task_conversation(
    db: Session,
    task: Task,
    backend: str,
    login: str | None = None,
    seed_message: str | None = None,
) -> Run:
    """Talk to the agent that just worked a task, in the worktree it worked in.

    A conversation like `create_conversation`, but scoped to a task rather
    than a project, because that is what makes resuming possible at all: a
    backend's session token is keyed to the directory it ran in, so
    continuing a plan means running in that plan's worktree.

    `login` matters for the same reason: a Claude session opened under one
    named login lives in that login's own config directory, so resuming it
    under a different one — including the default — would find no session at
    all. Callers pass the source run's own login rather than letting this
    default to none.

    Deliberately leaves `project_id` unset even though the project is
    reachable through the task. `active_run_for_project` selects on that
    column to find "the project's standing conversation", and this is not
    one — it belongs to a single task, and offering it as the project's
    would send someone talking about one task into a worktree for another.

    `seed_message` is optional: free text a person typed, or one of the
    canned shortcuts, to open with instead of the generic check-in. Left
    `None`, the run gets today's plain "someone wants to talk to you" prompt.

    Parameters
    ----------
    db : Session
        The database session.
    task : Task
        The task.
    backend : str
        The backend's name.
    login : str | None, default None
        Which named login to use; the default one when omitted.
    seed_message : str | None, default None
        What a person typed to start it.

    Returns
    -------
    Run
        The run.
    """
    run = Run(
        task_id=task.id,
        phase=RunPhase.CONVERSATION,
        backend=backend,
        login=login,
        status=RunStatus.QUEUED,
        seed_message=seed_message,
    )
    db.add(run)
    db.commit()
    return run


def next_seq(db: Session, run_id: int) -> int:
    """The next sequence number for a run's log, starting at 1.

    Computed rather than counted from the caller's own bookkeeping, so a runner
    that resumes or retries cannot restart the numbering and collide. Only one
    process ever writes a given run's events, which is what makes read-then-
    insert safe here; the unique constraint on `(run_id, seq)` is the backstop
    if that assumption ever stops holding.

    Parameters
    ----------
    db : Session
        The database session.
    run_id : int
        The run.

    Returns
    -------
    int
        The number.
    """
    highest = db.scalar(select(func.max(RunEvent.seq)).where(RunEvent.run_id == run_id))
    return (highest or 0) + 1


def append_event(
    db: Session, run_id: int, kind: RunEventKind, payload: JsonObject | None = None
) -> RunEvent:
    """Add one event to a run's log and commit it immediately.

    Committed rather than batched because this table is how a run survives a
    restart and how the stream replays. An event still sitting in a transaction
    when the process dies never happened.

    Parameters
    ----------
    db : Session
        The database session.
    run_id : int
        The run.
    kind : RunEventKind
        What kind of event it is.
    payload : JsonObject | None, default None
        What it carries.

    Returns
    -------
    RunEvent
        The event.
    """
    event = RunEvent(
        run_id=run_id,
        seq=next_seq(db, run_id),
        kind=kind,
        payload=payload or {},
    )
    db.add(event)
    db.commit()
    return event


def next_input_seq(db: Session, run_id: int) -> int:
    """The next sequence number for a run's typed-input queue.

    A separate counter from `next_seq`: `run_inputs` and `run_events` are
    different tables with different readers, and numbering them together
    would make neither sequence dense — the runner's poll and the browser's
    replay each need their own gapless count.

    Parameters
    ----------
    db : Session
        The database session.
    run_id : int
        The run.

    Returns
    -------
    int
        The number.
    """
    highest = db.scalar(select(func.max(RunInput.seq)).where(RunInput.run_id == run_id))
    return (highest or 0) + 1


def append_input(db: Session, run_id: int, body: str) -> RunInput:
    """Queue a message for the runner to deliver, committed immediately.

    Committed for the same reason `append_event` is: the runner polls this
    table from an entirely different process, and an uncommitted row is
    invisible to it.

    Parameters
    ----------
    db : Session
        The database session.
    run_id : int
        The run.
    body : str
        The message.

    Returns
    -------
    RunInput
        The message as queued.
    """
    row = RunInput(run_id=run_id, seq=next_input_seq(db, run_id), body=body)
    db.add(row)
    db.commit()
    return row


def fetch_new_inputs(db: Session, run_id: int, after_seq: int) -> list[RunInput]:
    """Everything typed into this run after `after_seq`, in order.

    The runner's poll loop calls this with the last sequence number it has
    already delivered, exactly how the browser's SSE replay resumes from
    `Last-Event-ID` against `run_events`.

    Parameters
    ----------
    db : Session
        The database session.
    run_id : int
        The run.
    after_seq : int
        The last event already seen.

    Returns
    -------
    list[RunInput]
        The messages.
    """
    return list(
        db.scalars(
            select(RunInput)
            .where(RunInput.run_id == run_id, RunInput.seq > after_seq)
            .order_by(RunInput.seq)
        ).all()
    )


def record_launch(db: Session, run: Run, executor: str, handle: str) -> Run:
    """Record how a run was started, and what to ask about it later.

    Written by whoever starts the run rather than by the runner itself, and
    before the process exists. The ordering matters: a run that is executing
    while nothing knows how to stop it is unreachable, so the handle is stored
    first and the process started second. The worst case is then a handle
    pointing at something that never started, which reaping notices.

    Parameters
    ----------
    db : Session
        The database session.
    run : Run
        The run.
    executor : str
        The executor's name.
    handle : str
        What the executor called the run's job.

    Returns
    -------
    Run
        The run.
    """
    run.executor = executor
    run.handle = handle
    db.commit()
    return run


def mark_running(db: Session, run: Run) -> Run:
    """The runner announcing that it has actually begun.

    Separate from `record_launch` because they are different facts told by
    different processes: one says how it was started, this says it is under
    way. Between them a run is `queued` with a handle, which is exactly what a
    unit that has been asked to start but has not reached ExecStart is.

    Parameters
    ----------
    db : Session
        The database session.
    run : Run
        The run.

    Returns
    -------
    Run
        The run.
    """
    run.status = RunStatus.RUNNING
    db.commit()
    append_event(db, run.id, RunEventKind.STATUS, {"status": RunStatus.RUNNING.value})
    return run


def report_outcome(db: Session, run: Run, outcome: RunOutcome, detail: str | None = None) -> Run:
    """Record what the agent itself says happened, while the run is still going.

    Written live, through the outcome API, rather than only at the end: the
    whole point is that this decision survives a crash or a deploy restart
    that kills the process before it would otherwise report anything, the
    same reasoning that makes every other run event its own committed
    transaction rather than something batched.

    Parameters
    ----------
    db : Session
        The database session.
    run : Run
        The run.
    outcome : RunOutcome
        What the agent reported.
    detail : str | None, default None
        What it said about it.

    Returns
    -------
    Run
        The run.
    """
    run.agent_outcome = outcome
    if detail is not None:
        run.outcome_detail = detail
    db.commit()
    return run


class Usage(Protocol):
    """What an attempt that ran can say about itself, however it ended.

    `AgentFinished` and `AgentFailed` both are one: the fields that cannot be
    reconstructed afterwards, so they are recorded on every ending alike.
    """

    @property
    def resume_token(self) -> str | None:
        """The session to carry on."""
        ...

    @property
    def model(self) -> str | None:
        """The model that did the work."""
        ...

    @property
    def total_cost_usd(self) -> float | None:
        """What it cost, in dollars."""
        ...

    @property
    def num_turns(self) -> int | None:
        """How many turns it took."""
        ...


def _record_usage(run: Run, usage: Usage) -> None:
    """Write down what the attempt learned, leaving alone what it did not."""
    if usage.resume_token is not None:
        run.resume_token = usage.resume_token
    if usage.model is not None:
        run.model = usage.model
    if usage.total_cost_usd is not None:
        run.total_cost_usd = usage.total_cost_usd
    if usage.num_turns is not None:
        run.num_turns = usage.num_turns


def finish_run(
    db: Session,
    run: Run,
    status: RunStatus,
    *,
    usage: Usage | None = None,
    plan: str | None = None,
    summary: str | None = None,
    diffstat: str | None = None,
    error: str | None = None,
    proposed_subtasks: JsonObject | None = None,
    pr_url: str | None = None,
) -> Run:
    """Record how a run ended, whatever the ending was.

    Every field is optional and only written when given, so a failure partway
    through still records the resume token and usage it did learn — those are
    the two things that genuinely cannot be reconstructed afterwards.

    `finished_at` is set for `awaiting_review` too. The run really has stopped;
    the *task* is what is unfinished, and `RunStatus.is_terminal` already draws
    that distinction for anyone who needs it.

    Parameters
    ----------
    db : Session
        The database session.
    run : Run
        The run.
    status : RunStatus
        How it ended.
    usage : Usage | None, default None
        What the attempt spent and the session it leaves: the agent's own
        outcome, when there is one.
    plan : str | None, default None
        The plan it wrote.
    summary : str | None, default None
        What it said it did.
    diffstat : str | None, default None
        What it changed.
    error : str | None, default None
        What went wrong.
    proposed_subtasks : JsonObject | None, default None
        The subtasks its plan proposes.
    pr_url : str | None, default None
        The pull request it opened.

    Returns
    -------
    Run
        The run.
    """
    run.status = status
    if usage is not None:
        _record_usage(run, usage)
    if plan is not None:
        run.plan = plan
    if summary is not None:
        run.summary = summary
    if diffstat is not None:
        run.diffstat = diffstat
    if error is not None:
        run.error = error
    if proposed_subtasks is not None:
        run.proposed_subtasks = proposed_subtasks
    if pr_url is not None:
        run.pr_url = pr_url
    run.finished_at = datetime.now(UTC)
    # The job is over either way, and a stale handle is worse than none: a pid
    # will eventually belong to something else entirely, and a unit name will
    # be reused by nothing but still invites a pointless stop.
    run.handle = None
    db.commit()
    append_event(db, run.id, RunEventKind.STATUS, {"status": status.value})
    logger.info("Run %s finished: %s", run.id, status.value)
    _tell_someone(db, run)
    return run


def _tell_someone(db: Session, run: Run) -> None:
    """Push a notification about this ending, if anyone asked to hear about it.

    Here rather than in the runner because this is the one place every terminal
    transition passes through — the runner has a dozen call sites and the web
    process has its own, and a hook per site is a hook that gets missed.

    Never allowed to affect the run. A notification that cannot be sent is a
    person not being told, which is worth a log line and nothing more; the
    import is local for the same reason it is in `notifications` itself, so
    that recording a status does not pull a push library into every process.
    """
    try:
        from workbench.notifications import about_run_and_notify

        about_run_and_notify(db, run)
    except Exception:
        logger.exception("Could not notify about run %s.", run.id)
