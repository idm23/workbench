"""Staging's acceptance run, which converges rather than firing once."""

import subprocess
from pathlib import Path

import pytest

from workbench.deploy import deploy
from workbench.rollout.acceptance import (
    acceptance_is_outstanding,
    record_acceptance_reported,
    run_acceptance,
)
from workbench.rollout.commands import AlreadyCurrent


def test_a_revision_nobody_has_reported_on_is_outstanding(staging: Path) -> None:
    """A revision nobody has reported on is outstanding."""
    assert acceptance_is_outstanding()


def test_a_revision_already_reported_on_is_not(
    staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revision already reported on is not."""
    monkeypatch.setattr("workbench.rollout.commands.current_revision", lambda: "abc1234")
    record_acceptance_reported("abc1234")

    assert not acceptance_is_outstanding()


def test_a_new_revision_makes_it_outstanding_again(
    staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new revision makes it outstanding again."""
    record_acceptance_reported("abc1234")
    monkeypatch.setattr("workbench.rollout.commands.current_revision", lambda: "def5678")

    assert acceptance_is_outstanding()


def test_production_is_never_outstanding(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance mutates data as it goes, so it may only ever run where losing
    that data is fine. Nothing about this marker changes which places those are."""
    monkeypatch.delenv("WORKBENCH_RESTORE_FROM", raising=False)

    assert not acceptance_is_outstanding()


def test_a_verdict_that_never_reached_github_is_retried(
    staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one outcome worth retrying: the checks ran and the answer exists, it
    just did not arrive. A restored token then fixes it with no other action —
    whereas recording it would strand the commit exactly as the bug did."""
    monkeypatch.setattr(
        "workbench.rollout.commands.run_step",
        lambda argv, **_: subprocess.CompletedProcess(argv, 3, "", ""),
    )

    run_acceptance()

    assert acceptance_is_outstanding()


@pytest.mark.parametrize("verdict", [0, 1])
def test_a_verdict_that_arrived_is_not_repeated(
    staging: Path, monkeypatch: pytest.MonkeyPatch, verdict: int
) -> None:
    """Red counts as reported. Re-running a failing acceptance every five
    minutes would post the same red status forever and burn a rate-limit window
    doing it — the commit is blocked either way, which is the point."""
    monkeypatch.setattr(
        "workbench.rollout.commands.run_step",
        lambda argv, **_: subprocess.CompletedProcess(argv, verdict, "", ""),
    )

    run_acceptance()

    assert not acceptance_is_outstanding()


def test_an_unrecordable_marker_does_not_break_the_deploy(
    staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failing to record costs a repeated acceptance run, which is wasteful
    rather than wrong — and a deploy must not die on it."""
    monkeypatch.setattr(
        "workbench.rollout.acceptance.acceptance_marker",
        lambda: staging / "nonexistent" / "marker",
    )

    record_acceptance_reported("abc1234")


def test_a_tick_after_a_failed_deploy_still_reports(
    staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole bug, end to end.

    The checkout is already at the new revision — a previous deploy pulled it
    and then died — so this tick is AlreadyCurrent and does not rebuild
    anything. It must still notice that nobody has reported on this revision.
    """
    monkeypatch.setattr(
        "workbench.deploy.advance_checkout", lambda: AlreadyCurrent(revision="ad68962")
    )
    monkeypatch.setattr("workbench.rollout.web_service.refresh_units", lambda: None)
    ran: list[str] = []
    monkeypatch.setattr("workbench.deploy.run_acceptance", lambda: ran.append("acceptance"))

    result = deploy()

    assert isinstance(result, AlreadyCurrent)
    assert ran == ["acceptance"]


def test_an_idle_tick_does_not_re_run_acceptance(
    staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The common case is a machine with nothing to do, every five minutes,
    forever. Acceptance drives the app and rewrites the database — running it
    on every idle tick would be far worse than the bug it fixes."""
    monkeypatch.setattr("workbench.rollout.commands.current_revision", lambda: "ad68962")
    record_acceptance_reported("ad68962")
    monkeypatch.setattr(
        "workbench.deploy.advance_checkout", lambda: AlreadyCurrent(revision="ad68962")
    )
    monkeypatch.setattr("workbench.rollout.web_service.refresh_units", lambda: None)
    ran: list[str] = []
    monkeypatch.setattr("workbench.deploy.run_acceptance", lambda: ran.append("acceptance"))

    deploy()

    assert ran == []
