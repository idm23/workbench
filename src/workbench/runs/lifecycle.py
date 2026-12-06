"""Starting, stopping, and reaping runs.

The web tier calls these and then goes back to reading. Everything here is
about the *row* — deciding whether a run may start, recording how it was
started, and noticing when one has stopped without saying so. What happens
during a run belongs to `runner.py`, in another process entirely.

Results rather than exceptions throughout, as elsewhere: "you already have two
agents going" and "this task is already being worked" are ordinary answers to a
button press, not failures.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from workbench.agents.registry import UnknownBackend, available_backends, get_backend
from workbench.config import claude_login_names, default_agent_backend, max_concurrent_runs
from workbench.database.models import Project, Run, RunEventKind, RunPhase, RunStatus, Task
from workbench.runs.executors import Executor, Started, UnknownExecutor, get_executor
from workbench.runs.rate_limits import exhausted_windows
from workbench.runs.store import (
    append_event,
    create_conversation,
    create_run,
    create_task_conversation,
    finish_run,
    record_launch,
)
from workbench.tasks.origin import InvalidOrigin, resolve_origin

logger = logging.getLogger(__name__)

#: How long a run is left alone before reaping will believe its executor.
#:
#: There is a window between recording a handle and the job actually existing —
#: systemd has accepted `start --no-block` but has not reached ExecStart — and
#: during it the executor honestly answers "not running". Reaping inside that
#: window would kill every run at the moment it was started.
REAP_GRACE_SECONDS = 30


@dataclass(frozen=True)
class TooManyRuns:
    """The concurrency cap refused this one."""

    active: int
    limit: int

    @property
    def message(self) -> str:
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


def active_runs(db: Session) -> list[Run]:
    """Every run holding a concurrency slot, across all projects."""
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
    """
    return [run for run in active_runs(db) if run.project_id is None]


def active_run_for_task(db: Session, task_id: int) -> Run | None:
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
    """
    return db.scalars(
        select(Run)
        .where(Run.project_id == project_id, Run.status.in_([RunStatus.QUEUED, RunStatus.RUNNING]))
        .order_by(Run.id.desc())
        .limit(1)
    ).first()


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
    record_launch(db, run, implementation.name, _handle_for(implementation, run.id))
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


@dataclass(frozen=True)
class Chosen:
    """Which backend a run will actually use, and why if it moved."""

    backend: str
    #: None when nothing moved. A sentence for the run's own event log when
    #: something did — because a run that quietly went somewhere else is a
    #: result someone will later try to explain from the wrong premise.
    reason: str | None = None


def agent_choice(backend: str, login: str | None) -> str:
    """How a backend and login are written in a project's allowed list."""
    return f"{backend}:{login}" if login else backend


def agent_allowed(project: Project, backend: str, login: str | None) -> bool:
    """Whether this project lets a run use this backend as this login.

    No list means anything is allowed. Otherwise the exact pair must be listed:
    `claude` alone is the default login only, and a named login must be named.
    """
    if not project.allowed_agents:
        return True
    return agent_choice(backend, login) in project.allowed_agents


def parse_agent_choice(choice: str) -> tuple[str, str | None]:
    """A choice as a backend and a login — the inverse of `agent_choice`."""
    backend, _, login = choice.partition(":")
    return backend, (login or None)


@dataclass(frozen=True)
class ClaudeLogin:
    """Which Claude login is a project's own: `None` is the default login."""

    name: str | None


def project_claude_login(project: Project) -> ClaudeLogin | None:
    """The Claude login a project's standing session signs in as, or None if
    the project may not use Claude at all.

    The project's `agent_backend` when it names a Claude login. Otherwise the
    default login, unless `allowed_agents` excludes it, in which case the first
    named Claude login it lists — that is how a project in an organisation
    (`Pivot-Robots/pivot`) says "the work account" today, and a session under
    any other login is one `agent_allowed` would refuse a run for.
    """
    if project.agent_backend:
        backend, login = parse_agent_choice(project.agent_backend)
        if backend == "claude" and agent_allowed(project, backend, login):
            return ClaudeLogin(login)
    if agent_allowed(project, "claude", None):
        return ClaudeLogin(None)
    for choice in project.allowed_agents or []:
        backend, login = parse_agent_choice(choice)
        if backend == "claude":
            return ClaudeLogin(login)
    return None


def agent_choices(project: Project) -> list[str]:
    """What may be picked to start a fresh run on this project, in order.

    A restricted project offers exactly what `allowed_agents` lists — nothing
    more, since that is what `agent_allowed` will check the pick against
    anyway. An unrestricted one offers every backend this machine knows about
    at its default login, plus a named Claude login for each one signed in
    here: the same universe a run may already land on when nothing is chosen.
    """
    if project.allowed_agents:
        return list(project.allowed_agents)
    return list(available_backends()) + [
        agent_choice("claude", name) for name in claude_login_names()
    ]


def agent_label(choice: str) -> str:
    """How a choice reads in a picker.

    `Claude (default login)` and `Claude [name]` for the one backend with more
    than one login on this machine; anything else shows as its own name, since
    it has no second identity to distinguish it from.
    """
    backend, _, login = choice.partition(":")
    if backend != "claude":
        return backend
    return f"Claude [{login}]" if login else "Claude (default login)"


def choose_backend(db: Session, project: Project) -> Chosen:
    """The project's backend, or its fallback if the first has run out.

    Only for runs that start fresh. A continuation must never move: a resume
    token is opaque and means nothing to any backend but the one that issued
    it, so failing over mid-conversation would start cold in the same worktree
    and look, from outside, exactly like the agent forgetting everything.

    Conservative in both directions. With no fallback named it does nothing,
    because the backends are not interchangeable and waiting for a window is a
    perfectly reasonable thing to want. And it only moves on the backend's own
    word that a window is *rejected* — not on a utilisation figure of ours,
    which would move work on a guess.
    """
    preferred = project.agent_backend or default_agent_backend()
    fallback = project.fallback_backend
    if not fallback or fallback == preferred:
        return Chosen(preferred)

    if isinstance(get_backend(fallback), UnknownBackend):
        logger.warning("Project %s falls back to unknown backend %r.", project.id, fallback)
        return Chosen(preferred)

    exhausted = exhausted_windows(db, preferred)
    if not exhausted:
        return Chosen(preferred)

    window = exhausted[0]
    resets = f", back in {window.resets_in}" if window.resets_in else ""

    # Only fail over to a fallback the project actually allows — otherwise a
    # window running out would move work somewhere nobody agreed to.
    if not agent_allowed(project, fallback, None):
        return Chosen(preferred)
    return Chosen(
        fallback,
        f"{preferred} has reached its {window.label} limit{resets}. Running on {fallback}.",
    )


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

    Shared by the HTML form (`app.start_task_run`) and the JSON API — and
    through that, by the project chat's own way of starting one — so a
    refusal reads identically whichever door a request came through, and the
    two cannot quietly drift into checking different things.

    `agent` is a fresh choice (`backend` or `backend:login`), not the
    project's own default, so an unknown backend is refused here rather than
    silently falling back to it — exactly as the HTML form's own picker
    works. Passing no agent at all picks up wherever the task's last attempt
    left off, the same way Retry and re-plan do from the task tree, rather
    than reverting to the project's default.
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


def _handle_for(implementation: Executor, run_id: int) -> str:
    """The handle a run will have, where that is knowable in advance.

    A systemd unit's name is derived from the run id, so it can be written
    before the unit exists. A pid cannot be, so the local executor gets a
    placeholder that its own `start` immediately replaces.
    """
    from workbench.config import run_unit_name
    from workbench.runs.executors import SystemdUnitExecutor

    if isinstance(implementation, SystemdUnitExecutor):
        return run_unit_name(run_id)
    return ""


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
