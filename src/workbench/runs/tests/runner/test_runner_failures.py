"""Every way a run can go wrong, and being interrupted."""

import asyncio
import os
import signal
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Never

import pytest
from sqlalchemy.orm import Session

from workbench.agents.protocol import (
    AgentEvent,
    AgentFailed,
    AgentFinished,
    AgentRequest,
    AgentUnavailable,
)
from workbench.agents.registry import UnknownBackend
from workbench.agents.tests.fake import FakeBackend
from workbench.database.models import Run, Task
from workbench.database.states import RunEventKind, RunPhase, RunStatus
from workbench.runs.runner import execute
from workbench.runs.store import create_run
from workbench.runs.tests.runner.runner_support import events_for, task_of, use_backend

# --- Every way it can go wrong -------------------------------------------------


def test_an_uncloned_project_fails_before_anything_is_attempted(
    db: Session, run: Run, backend: FakeBackend
) -> None:
    """An uncloned project fails before anything is attempted."""
    execute(db, run)

    assert run.status is RunStatus.FAILED
    assert "cloned" in (run.error or "")
    assert backend.requests == []


def test_an_unknown_backend_name_fails_with_the_names_that_exist(
    db: Session, run: Run, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unknown backend name fails with the names that exist."""
    use_backend(monkeypatch, lambda name: UnknownBackend(name, ("claude",)))

    execute(db, run)

    assert run.status is RunStatus.FAILED
    assert "claude" in (run.error or "")


def test_a_failing_setup_command_stops_the_run(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """A failing setup command stops the run."""
    task_of(run).project.setup_command = "exit 3"
    db.commit()

    execute(db, run)

    assert run.status is RunStatus.FAILED
    assert "Setup command failed" in (run.error or "")
    assert backend.requests == []


def test_an_agent_failure_keeps_the_usage_it_reported(
    db: Session, run: Run, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An agent failure keeps the usage it reported."""
    use_backend(
        monkeypatch,
        lambda _n: FakeBackend(
            outcome=AgentFailed("ran out of turns", resume_token="s1", total_cost_usd=0.9)
        ),
    )

    execute(db, run)

    assert run.status is RunStatus.FAILED
    assert run.error == "ran out of turns"
    assert run.total_cost_usd == 0.9
    assert run.resume_token == "s1"


def test_an_unavailable_agent_is_a_failure_with_no_diffstat(
    db: Session, run: Run, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing ran, so there is nothing to diff and nothing to summarise."""
    use_backend(monkeypatch, lambda _n: FakeBackend(outcome=AgentUnavailable("no CLI")))

    execute(db, run)

    assert run.status is RunStatus.FAILED
    assert run.error == "no CLI"
    assert run.diffstat is None


def test_a_backend_that_yields_no_outcome_still_ends_the_run(
    db: Session, run: Run, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backend that yields no outcome still ends the run."""

    class Silent:
        wants_endpoint = False
        billing_notice = "billing nothing"

        name = "silent"

        async def run(self, request: AgentRequest) -> AsyncIterator[AgentEvent]:
            yield AgentEvent(RunEventKind.TEXT, {"text": "hi"})

    use_backend(monkeypatch, lambda _n: Silent())

    execute(db, run)

    assert run.status is RunStatus.FAILED
    assert "no outcome" in (run.error or "")


def test_a_backend_that_raises_does_not_leave_the_run_running(
    db: Session, run: Run, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The protocol says it should not. The runner cannot rely on that."""

    class Exploding:
        wants_endpoint = False
        billing_notice = "billing nothing"

        name = "exploding"

        async def run(self, request: AgentRequest) -> AsyncIterator[Never]:
            raise RuntimeError("unexpected")
            yield  # pragma: no cover - makes this an async generator

    use_backend(monkeypatch, lambda _n: Exploding())

    execute(db, run)

    assert run.status is RunStatus.FAILED
    assert "crashed" in (run.error or "")
    assert run.finished_at is not None


def test_a_run_is_never_left_running_whatever_happens(
    db: Session, task: Task, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The property the individual cases above are each an instance of."""
    outcomes = [
        AgentFinished(text="ok"),
        AgentFailed("nope"),
        AgentUnavailable("gone"),
    ]
    for outcome in outcomes:
        use_backend(monkeypatch, lambda _n, o=outcome: FakeBackend(outcome=o))
        run = create_run(db, task, RunPhase.EXECUTE, backend="fake")

        execute(db, run)

        assert run.status is not RunStatus.RUNNING
        assert run.handle is None
        assert run.finished_at is not None


# --- Interruption --------------------------------------------------------------


def test_a_signalled_run_is_cancelled_rather_than_lost(
    db: Session, run: Run, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deploy restarting the service is the ordinary cause of this."""

    class Slow:
        wants_endpoint = False
        billing_notice = "billing nothing"

        name = "slow"

        async def run(self, request: AgentRequest) -> AsyncIterator[AgentEvent | AgentFinished]:
            yield AgentEvent(RunEventKind.TEXT, {"text": "starting"})
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(5)
            yield AgentFinished(text="never reached")

    use_backend(monkeypatch, lambda _n: Slow())

    execute(db, run)

    assert run.status is RunStatus.CANCELLED
    assert "SIGTERM" in (run.error or "")


def test_work_done_before_the_signal_is_still_in_the_log(
    db: Session, run: Run, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Work done before the signal is still in the log."""

    class Slow:
        wants_endpoint = False
        billing_notice = "billing nothing"

        name = "slow"

        async def run(self, request: AgentRequest) -> AsyncIterator[AgentEvent | AgentFinished]:
            yield AgentEvent(RunEventKind.TEXT, {"text": "starting"})
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(5)
            yield AgentFinished(text="never reached")

    use_backend(monkeypatch, lambda _n: Slow())

    execute(db, run)

    texts = [e.payload.get("text") for e in events_for(db, run)]
    assert "starting" in texts


def test_the_default_signal_disposition_is_restored(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """A handler left installed would outlive the run inside a test session."""
    before = signal.getsignal(signal.SIGTERM)

    execute(db, run)

    assert signal.getsignal(signal.SIGTERM) == before
