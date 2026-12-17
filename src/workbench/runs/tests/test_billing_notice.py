"""The first line of every run says what it spends, and that is the backend's answer.

It used to quote `config.agent.billing_mode` for every backend, so a run on a GPU in
the next room announced that it was billing a subscription.
"""

from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from workbench.agents.claude import ClaudeBackend
from workbench.agents.local import LocalBackend
from workbench.agents.registry import UnknownBackend
from workbench.agents.tests.fake import FakeBackend
from workbench.agents.tests.helpers import text_at
from workbench.database.models import Run, RunEvent
from workbench.database.states import RunEventKind
from workbench.runs.runner import execute
from workbench.runs.tests.runner.runner_support import use_backend


def first_notice(db: Session, run: Run) -> str:
    """The first thing Workbench said in a run's log."""
    event = (
        db.query(RunEvent)
        .filter_by(run_id=run.id, kind=RunEventKind.NOTICE)
        .order_by(RunEvent.seq)
        .first()
    )
    assert event is not None
    return text_at(event.payload, "text")


def test_the_runner_quotes_the_backend(
    db: Session, run: Run, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runner quotes the backend."""
    fake = FakeBackend(billing_notice="spending a GPU and a wall clock, billing nothing")
    use_backend(monkeypatch, lambda _name: fake)

    execute(db, run)

    assert first_notice(db, run) == (
        f"Backend {run.backend}, spending a GPU and a wall clock, billing nothing."
    )


def test_an_unknown_backend_claims_to_spend_nothing(
    db: Session, run: Run, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`prepare` is what explains an unknown backend; the notice only names it."""
    unknown = UnknownBackend("nonesuch", ("claude", "local"))
    use_backend(monkeypatch, lambda _name: unknown)

    execute(db, run)

    assert first_notice(db, run) == f"Backend {run.backend}."


def test_a_local_run_mentions_no_subscription() -> None:
    """A local run mentions no subscription."""
    assert "subscription" not in LocalBackend().billing_notice


def test_a_claude_run_follows_the_billing_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Claude run follows the billing mode."""
    monkeypatch.delenv("WORKBENCH_BILLING", raising=False)
    assert ClaudeBackend().billing_notice == "billing a Claude subscription"

    monkeypatch.setenv("WORKBENCH_BILLING", "api")
    assert ClaudeBackend().billing_notice == "billing the metered API"
