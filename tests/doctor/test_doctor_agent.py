"""The doctor's checks of the agent: its credential, the standing session and what it may write."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from doctor_support import account

from workbench.agents.protocol import (
    CREDENTIAL_NONE,
    CREDENTIAL_SUBSCRIPTION,
    CREDENTIAL_UNKNOWN,
    CredentialStatus,
)
from workbench.agents.tests.fake import FakeBackend
from workbench.health import agent, machine, probes
from workbench.health.records import CheckState


def signed_out(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> CredentialStatus:
    """Have the backend say nobody is signed in."""
    fields = {
        "backend": "fake",
        "logged_in": False,
        "method": CREDENTIAL_NONE,
        "detail": "Not signed in.",
        "login_command": ("/opt/claude", "auth", "login", "--claudeai"),
    }
    status = CredentialStatus(**{**fields, **overrides})
    monkeypatch.setattr(
        "workbench.agents.registry.get_backend",
        lambda *_a, **_k: FakeBackend(credential=status),
    )
    return status


# --- The agent's credential ----------------------------------------------------


def test_an_unauthenticated_agent_fails_with_something_you_can_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unauthenticated agent fails with something you can run."""
    signed_out(monkeypatch)

    check = agent.check_agent_credential()

    assert check.state is CheckState.FAIL
    # argv, not advice. Someone reading this has to be able to paste it.
    assert check.fix == "/opt/claude auth login --claudeai"


def test_an_authenticated_agent_passes_and_offers_no_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    """An authenticated agent passes and offers no fix."""
    monkeypatch.setattr("workbench.agents.registry.get_backend", lambda *_a, **_k: FakeBackend())

    check = agent.check_agent_credential()

    assert check.state is CheckState.OK
    assert check.fix is None


def test_a_credential_that_could_not_be_probed_is_unknown_not_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing CLI is not the same as a missing login, and only one of them
    is a problem with this machine."""
    signed_out(monkeypatch, method=CREDENTIAL_UNKNOWN)

    check = agent.check_agent_credential()

    assert check.state is CheckState.UNKNOWN
    assert not check.failed


def signed_in(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> CredentialStatus:
    """Have the backend say somebody is signed in."""
    fields = {
        "backend": "fake",
        "logged_in": True,
        "method": CREDENTIAL_SUBSCRIPTION,
        "account": "someone@example.com",
        "detail": "Signed in as someone@example.com, billing a Claude subscription.",
        "login_command": ("/opt/claude", "auth", "login", "--claudeai"),
    }
    status = CredentialStatus(**{**fields, **overrides})
    monkeypatch.setattr(
        "workbench.agents.registry.get_backend",
        lambda *_a, **_k: FakeBackend(credential=status),
    )
    return status


def test_a_login_about_to_stop_renewing_warns_while_runs_still_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The whole point of the check: said days early, on a machine where
    nothing is broken yet and every run still succeeds."""
    signed_in(monkeypatch, renewable_until=datetime.now(UTC) + timedelta(days=2))

    check = agent.check_agent_credential()

    assert check.state is CheckState.WARN
    # A warning must not set the exit code, or `install.sh` starts failing on a
    # machine that installed perfectly.
    assert not check.failed
    assert "2 days" in check.detail
    # Renewing is what someone would try first, and it is the one thing that
    # does not help — so the detail has to say so where the deadline is said.
    assert "does not extend" in check.detail
    assert check.fix == "/opt/claude auth login --claudeai"


def test_a_login_with_room_left_says_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A banner that is always up is a banner nobody reads."""
    signed_in(monkeypatch, renewable_until=datetime.now(UTC) + timedelta(days=9))

    check = agent.check_agent_credential()

    assert check.state is CheckState.OK
    assert check.fix is None


def test_a_backend_that_reports_no_window_is_given_no_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An API key has no renewal window, and neither does a probe that could
    not read one. Inventing one would be a false alarm on a working machine."""
    signed_in(monkeypatch, renewable_until=None)

    assert agent.check_agent_credential().state is CheckState.OK


def test_a_login_past_renewing_fails_rather_than_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    """The backend decides this, not the doctor — a credential that cannot
    renew reports itself signed out, and this is where that lands."""
    signed_out(
        monkeypatch,
        method=CREDENTIAL_SUBSCRIPTION,
        detail="The subscription login expired and can no longer renew itself.",
        renewable_until=datetime.now(UTC) - timedelta(hours=1),
    )

    check = agent.check_agent_credential()

    assert check.state is CheckState.FAIL
    assert check.fix == "/opt/claude auth login --claudeai"


# --- The standing remote-control session ---------------------------------------


# Two checks, not one, because the two questions genuinely disagree: a unit
# can be `active` while sitting at the CLI's own first-run setup screen with
# no login behind it, which is "alive" by every measure systemd has and
# useless by the one that matters.


def test_the_remote_control_unit_check_says_running(monkeypatch: pytest.MonkeyPatch) -> None:
    """The check says when the standing session is running."""

    class Result:
        returncode = 0
        stderr = ""

        def __init__(self, out: str) -> None:
            self.stdout = out

    monkeypatch.setattr(
        probes,
        "run_probe",
        lambda argv, *a, **k: Result("active\n" if "is-active" in argv else "enabled\n"),
    )

    check = agent.check_remote_control_unit()

    assert check.state is CheckState.OK
    assert "running" in check.detail


def test_an_uninstalled_remote_control_unit_is_a_warning_with_a_fix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An uninstalled remote-control unit is a warning with a fix."""

    class Missing:
        returncode = 1
        stdout = ""
        stderr = ""

    monkeypatch.setattr(probes, "run_probe", lambda *a, **k: Missing())

    check = agent.check_remote_control_unit()

    assert check.state is CheckState.WARN
    assert check.fix is not None


def test_an_enabled_but_not_running_remote_control_unit_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unlike the client unit, which is only ever active while someone is
    streaming, this one's entire point is to already be running — so "enabled
    but not active" is a real problem, not an ordinary idle state."""

    class Result:
        returncode = 0
        stderr = ""

        def __init__(self, out: str) -> None:
            self.stdout = out

    monkeypatch.setattr(
        probes,
        "run_probe",
        lambda argv, *a, **k: Result("inactive\n" if "is-active" in argv else "enabled\n"),
    )

    check = agent.check_remote_control_unit()

    assert check.state is CheckState.FAIL
    assert check.fix is not None


def test_no_named_login_yet_fails_the_remote_control_login_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Before its login is made, the standing session fails the login check."""
    monkeypatch.setattr(agent, "remote_control_login_dir", lambda: tmp_path / "nonexistent")

    check = agent.check_remote_control_login()

    assert check.state is CheckState.FAIL
    assert check.fix is not None
    assert "doctor --login" in check.fix


def test_a_working_remote_control_login_passes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A standing session whose login works passes."""
    monkeypatch.setattr(agent, "remote_control_login_dir", lambda: tmp_path)
    monkeypatch.setattr(
        "workbench.agents.claude_sdk.credentials.named_login_credential_status",
        lambda _dir: CredentialStatus(
            backend="claude",
            logged_in=True,
            method=CREDENTIAL_SUBSCRIPTION,
            account="someone@example.com",
            detail="Signed in as someone@example.com, billing a Claude subscription.",
        ),
    )

    check = agent.check_remote_control_login()

    assert check.state is CheckState.OK
    assert check.fix is None


def test_a_remote_control_login_about_to_stop_renewing_warns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A standing session's login that will soon stop renewing is a warning."""
    monkeypatch.setattr(agent, "remote_control_login_dir", lambda: tmp_path)
    monkeypatch.setattr(
        "workbench.agents.claude_sdk.credentials.named_login_credential_status",
        lambda _dir: CredentialStatus(
            backend="claude",
            logged_in=True,
            method=CREDENTIAL_SUBSCRIPTION,
            account="someone@example.com",
            detail="Signed in as someone@example.com, billing a Claude subscription.",
            renewable_until=datetime.now(UTC) + timedelta(days=2),
        ),
    )

    check = agent.check_remote_control_login()

    assert check.state is CheckState.WARN
    assert "2 days" in check.detail
    assert check.fix is not None


def test_a_lapsed_remote_control_login_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A standing session's login that has lapsed fails."""
    monkeypatch.setattr(agent, "remote_control_login_dir", lambda: tmp_path)
    monkeypatch.setattr(
        "workbench.agents.claude_sdk.credentials.named_login_credential_status",
        lambda _dir: CredentialStatus(
            backend="claude",
            logged_in=False,
            method=CREDENTIAL_SUBSCRIPTION,
            account="someone@example.com",
            detail="The subscription login expired and can no longer renew itself.",
        ),
    )

    check = agent.check_remote_control_login()

    assert check.state is CheckState.FAIL
    assert check.fix is not None


# --- What the agent has to be able to write ------------------------------------


def test_a_home_the_agent_cannot_write_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The late failure: an OAuth token is refreshed periodically, so a home
    that can be read but not written works for days and then stops."""
    monkeypatch.setattr(probes, "running_account", lambda: account(tmp_path))
    monkeypatch.setattr(machine, "writable", lambda _path: False)

    check = machine.check_agent_state()

    assert check.state is CheckState.FAIL
    assert ".claude.json" in check.detail


def test_a_credential_file_that_does_not_exist_yet_is_writable(tmp_path: Path) -> None:
    """`.claude.json` is created by the first login, so "missing" must mean
    "writable if the directory is" rather than "broken"."""
    assert machine.writable(tmp_path / ".claude.json")
    assert not machine.writable(tmp_path / "nowhere" / ".claude.json")


# --- $HOME ---------------------------------------------------------------------


def test_a_borrowed_home_fails_loudly(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`sudo -u workbench` keeps the caller's $HOME while `sudo -iu` does not,
    and every answer below this one is read out of $HOME."""
    monkeypatch.setattr(probes, "running_account", lambda: account(tmp_path))
    monkeypatch.setenv("HOME", "/root")

    check = machine.check_home_directory()

    assert check.state is CheckState.FAIL
    assert check.fix is not None and "sudo -iu" in check.fix


def test_a_matching_home_passes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A `$HOME` that matches the account passes."""
    monkeypatch.setattr(probes, "running_account", lambda: account(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))

    assert machine.check_home_directory().state is CheckState.OK
