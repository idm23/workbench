"""Starting, stopping, and reaping runs.

The web tier calls these and then goes back to reading. Everything here is
about the *row* — deciding whether a run may start, recording how it was
started, and noticing when one has stopped without saying so. What happens
during a run belongs to `runner.py`, in another process entirely.

Results rather than exceptions throughout, as elsewhere: "you already have two
agents going" and "this task is already being worked" are ordinary answers to a
button press, not failures.
"""

from dataclasses import dataclass

from sqlalchemy.orm import Session

from workbench.agents.registry import available_backends
from workbench.config.runs import max_concurrent_runs
from workbench.database.models import Project, Run, Task
from workbench.database.states import RunEventKind, RunPhase, RunStatus
from workbench.runs.active import (
    active_run_for_project,
    active_run_for_task,
    reap,
    runs_holding_a_slot,
)
from workbench.runs.choosing import Chosen, agent_allowed, agent_choice, choose_backend
from workbench.runs.executors import Started, UnknownExecutor, get_executor
from workbench.runs.store import (
    append_event,
    create_conversation,
    create_run,
    create_task_conversation,
    finish_run,
    record_launch,
)
from workbench.tasks.origin import InvalidOrigin, resolve_origin


@dataclass(frozen=True)
class TooManyRuns:
    """The concurrency cap refused this one."""

    active: int
    limit: int

    @property
    def message(self) -> str:
        """What to tell a person."""
        return (
            f"{self.active} runs are already going and the limit is {self.limit}. "
            "Wait for one to finish, or cancel it."
        )


@dataclass(frozen=True)
class AlreadyRunning:
    """This task already has a run in flight.

    Refused because a task has one worktree, and two agents in one checkout
    would overwrite each other's work while both believed they were alone.
    """

    run_id: int

    @property
    def message(self) -> str:
        """What to tell a person."""
        return f"Run {self.run_id} is already working this task."


@dataclass(frozen=True)
class NotStarted:
    """The executor would not start it, and the run is recorded as failed.

    The row is kept rather than deleted: "we tried and the unit would not
    start" is worth seeing, and it is the only trace of a polkit rule that
    never got installed.
    """

    run_id: int
    message: str


type StartResult = Run | TooManyRuns | AlreadyRunning | NotStarted


def _launch(db: Session, run: Run, executor: str | None) -> StartResult:
    """Hand an already-created run to an executor, or explain why not.

    The part of starting a run that is identical whichever kind it is —
    task-scoped or a project's own conversation — once the row itself
    exists and has passed the concurrency check.
    """
    implementation = get_executor(executor)
    if isinstance(implementation, UnknownExecutor):
        finish_run(db, run, RunStatus.FAILED, error=implementation.message)
        return NotStarted(run.id, implementation.message)

    # Recorded before the job exists, so there is never a moment where
    # something is running and nothing knows how to stop it.
    record_launch(db, run, implementation.name, implementation.planned_handle(run.id))
    append_event(
        db,
        run.id,
        RunEventKind.STATUS,
        {"status": RunStatus.QUEUED.value, "executor": implementation.name},
    )

    outcome = implementation.start(run.id)
    if not isinstance(outcome, Started):
        finish_run(db, run, RunStatus.FAILED, error=outcome.message)
        return NotStarted(run.id, outcome.message)

    # The executor is the authority on its own handle; the pre-recorded one is
    # a prediction so that a crash between here and there is still reachable.
    if outcome.handle != run.handle:
        record_launch(db, run, implementation.name, outcome.handle)
    return run


def start_run(
    db: Session,
    task: Task,
    phase: RunPhase,
    *,
    backend: str | None = None,
    executor: str | None = None,
    login: str | None = None,
    seed_message: str | None = None,
) -> StartResult:
    """Begin a run, or explain why not.

    Reaping first is deliberate. A run whose process died without recording an
    outcome still looks active, and would hold a slot against the cap forever —
    so the cheapest moment to notice is when someone is asking for a slot.

    Parameters
    ----------
    db : Session
        The database session.
    task : Task
        The task.
    phase : RunPhase
        What the run is for.
    backend : str | None, default None
        The backend's name.
    executor : str | None, default None
        The executor's name.
    login : str | None, default None
        Which named login to use; the default one when omitted.
    seed_message : str | None, default None
        What a person typed to start it.

    Returns
    -------
    StartResult
        The run, or why it did not start.
    """
    reap(db)

    existing = active_run_for_task(db, task.id)
    if existing is not None:
        return AlreadyRunning(existing.id)

    limit = max_concurrent_runs()
    running = runs_holding_a_slot(db)
    if limit > 0 and len(running) >= limit:
        return TooManyRuns(len(running), limit)

    # An explicit choice is a choice: never second-guessed by failover.
    picked = Chosen(backend) if backend else choose_backend(db, task.project)
    run = create_run(
        db, task, phase, backend=picked.backend, login=login, seed_message=seed_message
    )
    if not agent_allowed(task.project, picked.backend, login):
        allowed = ", ".join(task.project.allowed_agents or [])
        message = (
            f"This project does not allow {agent_choice(picked.backend, login)}. "
            f"Allowed: {allowed}."
        )
        finish_run(db, run, RunStatus.FAILED, error=message)
        return NotStarted(run.id, message)
    if picked.reason:
        append_event(db, run.id, RunEventKind.NOTICE, {"text": picked.reason})
    return _launch(db, run, executor)


@dataclass(frozen=True)
class InvalidRunRequest:
    """The request itself was not one `start_run` could even attempt.

    Distinct from `StartResult`'s other refusals, which are about the state of
    the world right now (too many runs, one already going) rather than about
    whether this particular request made sense at all — a parent task, an
    origin that names nothing, an agent nobody has heard of.
    """

    message: str


def request_run(
    db: Session,
    task: Task,
    phase: RunPhase,
    *,
    origin: str | None = None,
    agent: str | None = None,
) -> StartResult | InvalidRunRequest:
    """Resolve a fresh run request exactly as the task tree's own Plan and
    Execute buttons do, then hand off to `start_run`.

    Shared by the HTML form (`web.tasks.start_task_run`) and the JSON API — and
    through that, by the project chat's own way of starting one — so a
    refusal reads identically whichever door a request came through, and the
    two cannot quietly drift into checking different things.

    `agent` is a fresh choice (`backend` or `backend:login`), not the
    project's own default, so an unknown backend is refused here rather than
    silently falling back to it — exactly as the HTML form's own picker
    works. Passing no agent at all picks up wherever the task's last attempt
    left off, the same way Retry and re-plan do from the task tree, rather
    than reverting to the project's default.

    Parameters
    ----------
    db : Session
        The database session.
    task : Task
        The task.
    phase : RunPhase
        What the run is for.
    origin : str | None, default None
        The branch to start from.
    agent : str | None, default None
        The backend and login to use.

    Returns
    -------
    StartResult | InvalidRunRequest
        The run, or why it did not start.
    """
    if task.children:
        # A task with children describes work rather than being work, so an
        # agent pointed at one has no single thing to do.
        return InvalidRunRequest("Break this into a sub-task and run that instead.")

    if task.worktree_path is None:
        # Nothing to choose once a worktree already exists — its branch is
        # fixed, and every run after the first only ever resumes it.
        resolved = resolve_origin(task, origin)
        if isinstance(resolved, InvalidOrigin):
            return InvalidRunRequest(resolved.message)
        task.origin_ref = origin or None
        db.commit()

    backend: str | None
    login: str | None
    seed: str | None = None
    if agent:
        backend, _, login = agent.partition(":")
        if backend not in available_backends():
            return InvalidRunRequest(f"There is no agent backend called {backend!r}.")
        login = login or None
    elif task.runs:
        last = task.runs[-1]
        backend, login = last.backend, last.login
        if last.phase is phase:
            # And with what it was handed. For a run executing another
            # agent's approved plan, the seed *is* the plan, and a retry that
            # starts a fresh session would otherwise be left with the task and
            # no plan.
            seed = last.seed_message
    else:
        backend, login = None, None

    return start_run(db, task, phase, backend=backend, login=login, seed_message=seed)


@dataclass(frozen=True)
class NotContinuable:
    """This run cannot be reopened, and the reason is worth showing."""

    message: str


def continue_run(
    db: Session,
    source: Run,
    *,
    message: str | None = None,
    executor: str | None = None,
) -> StartResult | NotContinuable:
    """Reopen a finished run as a conversation, because someone asked to.

    The counterpart to plan and execute runs ending the moment the agent is
    done. Ending promptly is only reasonable if picking the thread back up is
    possible, and making that a button rather than a five-minute window is
    the point: a dialog is now something a person chooses, not something
    every run waits around for on the chance that one is wanted.

    A new run rather than a resurrection of this one. The old run is a record
    of what happened and stays that way — its events, its cost, its outcome —
    and continuing it would rewrite history that something else may already
    have reported on.

    `message` seeds the new run's first turn — free text, or one of the
    canned shortcuts — instead of the generic check-in prompt. Left `None`,
    the conversation opens exactly as it always has.

    Parameters
    ----------
    db : Session
        The database session.
    source : Run
        The finished run.
    message : str | None, default None
        What the person typed to open it with.
    executor : str | None, default None
        The executor's name.

    Returns
    -------
    StartResult | NotContinuable
        The conversation, or why it did not start.
    """
    reap(db)

    task = source.task
    if task is None:
        return NotContinuable("Only a run that belongs to a task can be continued.")
    if not source.status.is_continuable:
        return NotContinuable("That run has not finished yet.")
    if source.resume_token is None:
        # Nothing to resume into. Starting cold would look identical from
        # the outside and answer from no context at all, which is worse than
        # saying so.
        return NotContinuable("That run left no session to continue.")

    existing = active_run_for_task(db, task.id)
    if existing is not None:
        return AlreadyRunning(existing.id)

    limit = max_concurrent_runs()
    running = runs_holding_a_slot(db)
    if limit > 0 and len(running) >= limit:
        return TooManyRuns(len(running), limit)

    # The source run's backend and login, never the project's current default:
    # the token is opaque and means nothing to any backend but the one that
    # issued it, running as whichever login that was — a Claude session opened
    # under one named login does not exist under another.
    run = create_task_conversation(
        db, task, backend=source.backend, login=source.login, seed_message=message
    )
    return _launch(db, run, executor)


def start_conversation(
    db: Session,
    project: Project,
    *,
    backend: str | None = None,
    executor: str | None = None,
    seed_message: str | None = None,
) -> StartResult:
    """Begin (or report) the project's own conversation.

    Not checked against `max_concurrent_runs`: the project's chat has a slot
    of its own, and the one-per-project refusal below is what bounds it. See
    `runs_holding_a_slot`.

    Parameters
    ----------
    db : Session
        The database session.
    project : Project
        The project.
    backend : str | None, default None
        The backend's name.
    executor : str | None, default None
        The executor's name.
    seed_message : str | None, default None
        What a person typed to start it.

    Returns
    -------
    StartResult
        The conversation, or why it did not start.
    """
    reap(db)

    existing = active_run_for_project(db, project.id)
    if existing is not None:
        return AlreadyRunning(existing.id)

    # A project conversation starts fresh, so it may move like any other new
    # run. Continuing a *task's* run may not — see `choose_backend`.
    chosen = backend or choose_backend(db, project).backend
    run = create_conversation(db, project, backend=chosen, seed_message=seed_message)
    return _launch(db, run, executor)
