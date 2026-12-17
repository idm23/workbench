"""What the run route tests share: an executor that starts nothing, and tasks and runs to act on."""

from sqlalchemy.orm import Session

from workbench.database.models import Run, Task
from workbench.database.states import RunEventKind, RunPhase, RunStatus
from workbench.jsontypes import JsonObject
from workbench.runs.executors import Started, StartRefused


class FakeExecutor:
    """Starts nothing, records everything."""

    name = "fake"

    def __init__(self, refuses: str | None = None, alive: bool = True) -> None:
        self.refuses = refuses
        self.alive = alive
        self.started: list[int] = []
        self.cancelled: list[str] = []

    def planned_handle(self, run_id: int) -> str:
        """No handle in advance."""
        return ""

    def start(self, run_id: int) -> StartRefused | Started:
        """Record the run, or refuse if told to."""
        if self.refuses:
            return StartRefused(self.refuses)
        self.started.append(run_id)
        return Started(f"fake-{run_id}")

    def cancel(self, handle: str) -> bool:
        """Record the handle."""
        self.cancelled.append(handle)
        return self.alive

    def is_running(self, handle: str) -> bool:
        """Whether the test says its jobs are alive."""
        return self.alive


def a_task(session: Session, title: str = "Write the runner") -> Task:
    """The task with this title."""
    return session.query(Task).filter_by(title=title).one()


def plan_awaiting_review(
    session: Session,
    task: Task | None = None,
    proposed_subtasks: JsonObject | None = None,
    backend: str = "claude",
    login: str | None = None,
) -> Run:
    """A finished plan run, waiting for a person."""
    from workbench.runs.store import create_run, finish_run

    run = create_run(session, task or a_task(session), RunPhase.PLAN, backend=backend, login=login)
    finish_run(
        session,
        run,
        RunStatus.AWAITING_REVIEW,
        plan="Here is the plan.",
        proposed_subtasks=proposed_subtasks,
    )
    return run


def queued_run(session: Session) -> Run:
    """A run that exists but whose runner has not started yet.

    Not a contrived state: it is what every conversation looks like at the
    moment the page is first rendered.
    """
    from workbench.runs.store import create_run

    return create_run(session, a_task(session), RunPhase.EXECUTE, backend="claude")


def a_finished_run(session: Session, *, status: RunStatus = RunStatus.SUCCEEDED) -> Run:
    """An execute run that has ended, with something in its log."""
    from workbench.runs.store import append_event, create_run, finish_run, mark_running

    run = create_run(session, a_task(session), RunPhase.EXECUTE, backend="claude")
    mark_running(session, run)
    append_event(session, run.id, RunEventKind.TEXT, {"text": "Looking at the code."})
    append_event(session, run.id, RunEventKind.TOOL_USE, {"name": "Bash"})
    finish_run(session, run, status, summary="Added the tests.", diffstat=" a.py | 2 +-")
    return run
