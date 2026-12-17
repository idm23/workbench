"""An executor that starts nothing, for tests of everything above it."""

from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from workbench.database.models import Task
from workbench.runs.executors import Started, StartRefused


@dataclass
class FakeExecutor:
    """An executor that starts nothing and remembers being asked."""

    name: str = "fake"
    alive: bool = True
    refuses: str | None = None
    started: list[int] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)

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


def a_task(db: Session, sibling: Task, title: str) -> Task:
    """Another task in the same project."""
    from workbench.database.models import Task

    task = Task(project_id=sibling.project_id, title=title)
    db.add(task)
    db.commit()
    return task
