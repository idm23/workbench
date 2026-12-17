"""What the runner's tests share: a run's task, worktree and events, and commits to find in it."""

from collections.abc import Callable

import pytest
from sqlalchemy.orm import Session

from workbench.database.models import Run, RunEvent, Task
from workbench.database.states import RunOutcome
from workbench.runs import preparing, runner


def use_backend(monkeypatch: pytest.MonkeyPatch, choose: Callable[[str], object]) -> None:
    """Have preparing a run and driving it both get their backend from `choose`."""
    monkeypatch.setattr(preparing, "get_backend", choose)
    monkeypatch.setattr(runner, "get_backend", choose)


def task_of(run: Run) -> Task:
    """The task a run works on; every run these tests make has one."""
    assert run.task is not None
    return run.task


def events_for(db: Session, run: Run) -> list[RunEvent]:
    """A run's log, in order."""
    return db.query(RunEvent).filter_by(run_id=run.id).order_by(RunEvent.seq).all()


def report_from_another_process(
    run_id: int, outcome: RunOutcome, detail: str | None = None
) -> None:
    """Report an outcome the way the outcome API actually does: from a
    different session, as the web process, while the runner holds its own."""
    from workbench.database.db import get_session_factory
    from workbench.database.models import Run
    from workbench.runs.store import report_outcome

    with get_session_factory()() as elsewhere:
        elsewhere_run = elsewhere.get(Run, run_id)
        assert elsewhere_run is not None
        report_outcome(elsewhere, elsewhere_run, outcome, detail)
