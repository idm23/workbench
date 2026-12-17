"""Cancelling and reaping runs.

A run that is executing must always be reachable, or it cannot be stopped. And a
run whose job has died must eventually stop looking active, or it holds a slot
against the cap forever and the cap becomes a way to lock yourself out.
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from workbench.database.models import Run, Task
from workbench.database.states import RunPhase, RunStatus
from workbench.runs import active, lifecycle
from workbench.runs.active import NotCancellable, cancel_run, reap
from workbench.runs.lifecycle import TooManyRuns, start_run
from workbench.runs.store import create_run, finish_run, record_launch
from workbench.runs.tests.lifecycle.fake_executor import FakeExecutor, a_task


def age(db: Session, run: Run, seconds: int) -> Run:
    """Backdate a run so reaping is willing to judge it."""
    run.created_at = datetime.now(UTC) - timedelta(seconds=seconds)
    db.commit()
    return run


# --- Cancelling ----------------------------------------------------------------


def test_cancelling_asks_the_executor_to_stop(
    db: Session, task: Task, executor: FakeExecutor
) -> None:
    """Cancelling asks the executor to stop."""
    run = start_run(db, task, RunPhase.PLAN)
    assert isinstance(run, Run)

    cancel_run(db, run)

    assert executor.cancelled == ["fake-1"]


def test_cancelling_does_not_write_the_outcome_itself(
    db: Session, task: Task, executor: FakeExecutor
) -> None:
    """The runner records `cancelled` when the signal arrives, having seen more."""
    run = start_run(db, task, RunPhase.PLAN)
    assert isinstance(run, Run)

    cancel_run(db, run)

    assert run.status is not RunStatus.CANCELLED


def test_a_run_that_never_started_is_cancelled_directly(db: Session, task: Task) -> None:
    """Nothing to be polite to, so the row is written here."""
    run = create_run(db, task, RunPhase.PLAN, backend="fake")

    result = cancel_run(db, run)

    assert isinstance(result, Run)
    assert result.status is RunStatus.CANCELLED


def test_cancelling_something_already_gone_records_it(
    db: Session, task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling a run whose job is already gone still records it as cancelled."""
    monkeypatch.setattr(active, "get_executor", lambda _name=None: FakeExecutor(alive=False))
    monkeypatch.setattr(lifecycle, "get_executor", lambda _name=None: FakeExecutor(alive=False))
    run = create_run(db, task, RunPhase.PLAN, backend="fake")
    record_launch(db, run, "fake", "fake-1")

    result = cancel_run(db, run)

    assert isinstance(result, Run)
    assert result.status is RunStatus.CANCELLED


def test_a_finished_run_cannot_be_cancelled(db: Session, task: Task) -> None:
    """A finished run cannot be cancelled."""
    run = create_run(db, task, RunPhase.PLAN, backend="fake")
    finish_run(db, run, RunStatus.SUCCEEDED)

    assert isinstance(cancel_run(db, run), NotCancellable)


# --- Reaping -------------------------------------------------------------------


def test_a_run_whose_job_is_gone_is_failed(
    db: Session, task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run whose job is gone is failed."""
    monkeypatch.setattr(active, "get_executor", lambda _name=None: FakeExecutor(alive=False))
    monkeypatch.setattr(lifecycle, "get_executor", lambda _name=None: FakeExecutor(alive=False))
    run = create_run(db, task, RunPhase.PLAN, backend="fake")
    record_launch(db, run, "fake", "fake-1")
    age(db, run, 120)

    reaped = reap(db)

    assert [r.id for r in reaped] == [run.id]
    assert run.status is RunStatus.FAILED
    assert "without recording an outcome" in (run.error or "")


def test_a_live_run_is_left_alone(db: Session, task: Task, executor: FakeExecutor) -> None:
    """A live run is left alone."""
    run = start_run(db, task, RunPhase.PLAN)
    assert isinstance(run, Run)
    age(db, run, 120)

    assert reap(db) == []
    assert run.status is not RunStatus.FAILED


def test_a_run_younger_than_the_grace_period_is_not_judged(
    db: Session, task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`start --no-block` returns before the unit exists; reaping then would kill it."""
    monkeypatch.setattr(active, "get_executor", lambda _name=None: FakeExecutor(alive=False))
    monkeypatch.setattr(lifecycle, "get_executor", lambda _name=None: FakeExecutor(alive=False))
    run = create_run(db, task, RunPhase.PLAN, backend="fake")
    record_launch(db, run, "fake", "fake-1")

    assert reap(db) == []
    assert run.status is RunStatus.QUEUED


def test_reaping_frees_the_slot_it_was_holding(
    db: Session, task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise a killed run locks the machine out of starting any more."""
    monkeypatch.setenv("WORKBENCH_MAX_CONCURRENT_RUNS", "1")
    dead = create_run(db, task, RunPhase.PLAN, backend="fake")
    record_launch(db, dead, "fake", "fake-1")
    age(db, dead, 120)
    monkeypatch.setattr(active, "get_executor", lambda _name=None: FakeExecutor(alive=False))
    monkeypatch.setattr(lifecycle, "get_executor", lambda _name=None: FakeExecutor(alive=False))

    other = a_task(db, task, "another")
    result = start_run(db, other, RunPhase.PLAN)

    assert not isinstance(result, TooManyRuns)
    assert dead.status is RunStatus.FAILED


def test_a_run_with_no_handle_is_not_reaped(
    db: Session, task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It never started, so there is nothing to have died."""
    monkeypatch.setattr(active, "get_executor", lambda _name=None: FakeExecutor(alive=False))
    monkeypatch.setattr(lifecycle, "get_executor", lambda _name=None: FakeExecutor(alive=False))
    run = create_run(db, task, RunPhase.PLAN, backend="fake")
    age(db, run, 120)

    assert reap(db) == []
