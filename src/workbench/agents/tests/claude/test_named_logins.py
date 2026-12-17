"""A named login's own window and status, not the default login's."""

import json
import socket
from collections.abc import Callable
from pathlib import Path

import pytest

from workbench.agents.claude_sdk import credentials, options, results
from workbench.agents.claude_sdk.credentials import (
    CredentialWindow,
    named_login_credential_status,
    read_named_login_window,
)
from workbench.agents.claude_sdk.standing_session import (
    cli_config_file,
    remote_control_argv,
    skip_first_run_setup,
)
from workbench.agents.protocol import CREDENTIAL_UNKNOWN, AgentRequest
from workbench.agents.tests.claude.credential_files import (
    SIGNED_IN,
    FakeProbe,
    a_credentials_file,
    in_hours,
)
from workbench.agents.tests.claude.sdk_stubs import a_result
from workbench.config.agent import agent_database
from workbench.database.states import RunPhase

# Nothing before this point ever asked about a login other than the default
# one. A named login's directory *is* `CLAUDE_CONFIG_DIR` directly — there is
# no nested `.claude` beneath it the way there is under `$HOME` — so the
# default login's path-building would silently look in the wrong place.


def test_a_named_logins_window_is_read_from_its_directory_directly(tmp_path: Path) -> None:
    """Not `tmp_path / ".claude" / ...` — that is the default login's shape."""
    (tmp_path / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"refreshTokenExpiresAt": in_hours(300)}})
    )

    window = read_named_login_window(tmp_path)

    assert not window.renewal_lapsed()
    assert window.renewable_until is not None


def test_a_named_logins_window_ignores_a_nested_claude_directory(tmp_path: Path) -> None:
    """The default-login shape, written by mistake at this path, must not be
    picked up as if it were the named login's own — that would report a
    different login's window under this one's name."""
    a_credentials_file(tmp_path, refreshTokenExpiresAt=in_hours(300))

    assert read_named_login_window(tmp_path) == CredentialWindow()


def test_named_login_credential_status_points_the_cli_at_its_directory(
    probe: Callable[..., FakeProbe], tmp_path: Path
) -> None:
    """The whole reason this exists separately from `credential_status`: a
    named login is never the ambient `CLAUDE_CONFIG_DIR`."""
    fake = probe(stdout=json.dumps(SIGNED_IN))

    named_login_credential_status(tmp_path)

    assert fake.env["CLAUDE_CONFIG_DIR"] == str(tmp_path)


def test_named_login_credential_status_reads_that_logins_own_window(
    probe: Callable[..., FakeProbe], tmp_path: Path
) -> None:
    """A named login's status comes from that login's own renewal window."""
    (tmp_path / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"refreshTokenExpiresAt": in_hours(-1)}})
    )
    probe(stdout=json.dumps(SIGNED_IN))

    status = named_login_credential_status(tmp_path)

    assert not status.logged_in
    assert "renew" in status.detail


def test_a_missing_cli_leaves_named_login_status_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With no CLI to ask, a named login's status is unknown."""
    monkeypatch.setattr(credentials, "cli_path", lambda: None)

    status = named_login_credential_status(tmp_path)

    assert status.method == CREDENTIAL_UNKNOWN


def test_remote_control_argv_is_none_without_a_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a CLI there is no command for a standing session."""
    monkeypatch.setattr(credentials, "cli_path", lambda: None)

    assert remote_control_argv() is None


def test_remote_control_argv_names_this_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stable, recognisable name beats whatever the CLI would auto-generate
    — a person reading their Remote Control session list from a phone wants
    to know which machine this is without guessing."""
    monkeypatch.setattr(credentials, "cli_path", lambda: "/opt/claude")
    monkeypatch.setattr(socket, "gethostname", lambda: "homebox-core")

    assert remote_control_argv() == [
        "/opt/claude",
        "--remote-control",
        "homebox-core",
        "--model",
        "opus",
    ]


def test_remote_control_argv_takes_a_projects_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """A standing session can be named after its project."""
    monkeypatch.setattr(credentials, "cli_path", lambda: "/opt/claude")

    argv = remote_control_argv("pivot on homebox-core")
    assert argv is not None
    assert argv[2] == "pivot on homebox-core"


def test_the_default_logins_settings_sit_beside_its_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The default login keeps its settings beside `.claude` rather than in it."""
    monkeypatch.setenv("HOME", str(tmp_path))

    assert cli_config_file(None) == tmp_path / ".claude.json"
    assert cli_config_file(tmp_path / "work") == tmp_path / "work" / ".claude.json"


def test_the_agent_is_handed_a_scratch_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The SDK lays `env` over the runner's own, which names the real one (#87)."""
    production = tmp_path / "data" / "workbench.db"
    monkeypatch.setenv("WORKBENCH_DB", str(production))
    worktree = tmp_path / "data" / "worktrees" / "task-3-x"
    request = AgentRequest(worktree=worktree, phase=RunPhase.EXECUTE, prompt="x")

    env = options.env_for(request)

    assert env["WORKBENCH_DB"] == str(agent_database(worktree))
    assert env["WORKBENCH_DB"] != str(production)


def test_a_named_login_points_the_cli_at_its_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A named login points the CLI at its directory."""
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "data" / "workbench.db"))
    monkeypatch.setattr("workbench.config.service.agent_home", lambda: tmp_path)
    (tmp_path / ".claude-logins" / "ian@example.com").mkdir(parents=True)
    request = AgentRequest(
        worktree=tmp_path,
        phase=RunPhase.EXECUTE,
        prompt="x",
        login="ian@example.com",
    )

    env = options.env_for(request)

    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / ".claude-logins" / "ian@example.com")


def test_no_login_leaves_the_default_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No login leaves the default config dir."""
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "data" / "workbench.db"))
    request = AgentRequest(worktree=tmp_path, phase=RunPhase.EXECUTE, prompt="x")

    assert "CLAUDE_CONFIG_DIR" not in options.env_for(request)


def test_a_review_verdict_and_findings_come_from_structured_output() -> None:
    """A review verdict and findings come from structured output."""
    text, verdict = results.review_verdict(
        a_result(
            structured_output={
                "verdict": "changes",
                "summary": "One call site is missing.",
                "findings": "- runner.py: the task run gets no login",
            }
        )
    )

    assert verdict == "changes"
    assert text == "One call site is missing.\n\n- runner.py: the task run gets no login"


def test_the_older_list_of_findings_is_still_read() -> None:
    """The older list of findings is still read."""
    text, _ = results.review_verdict(
        a_result(structured_output={"verdict": "changes", "summary": "S", "findings": ["x"]})
    )

    assert text == "S\n\n- x"


def test_only_the_verdict_is_required() -> None:
    """Run 87: four real reviews rejected over a mangled findings field, and a
    placeholder recorded instead. A schema asking for less gets the real one."""
    schema = options._REVIEW_OUTPUT_FORMAT["schema"]

    assert schema["required"] == ["verdict"]
    assert schema["properties"]["findings"]["type"] == "string"
    text, verdict = results.review_verdict(a_result(structured_output={"verdict": "approve"}))
    assert (text, verdict) == ("", "approve")


def test_a_review_in_prose_has_no_verdict() -> None:
    """Never read as approval — see `recording._record_review`."""
    text, verdict = results.review_verdict(a_result(result="Looks fine to me."))

    assert verdict is None
    assert text == "Looks fine to me."


def test_a_review_runs_read_only() -> None:
    """A review runs read only."""
    assert options.permission_mode(RunPhase.REVIEW) == "plan"


def test_first_run_setup_is_answered_without_losing_the_login(tmp_path: Path) -> None:
    """The first start under a unit sat at the theme picker; the login's own
    keys must survive the merge."""
    (tmp_path / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "a@b"}}))
    workspace = tmp_path / "ws"

    skip_first_run_setup(tmp_path / ".claude.json", workspace)

    state = json.loads((tmp_path / ".claude.json").read_text())
    assert state["oauthAccount"] == {"emailAddress": "a@b"}
    assert state["hasCompletedOnboarding"] is True
    assert state["theme"] == "dark"
    assert state["projects"][str(workspace)]["hasTrustDialogAccepted"] is True


def test_first_run_setup_keeps_a_chosen_theme_and_leaves_a_done_file_alone(tmp_path: Path) -> None:
    """First-run setup keeps a chosen theme, and leaves a finished file alone."""
    workspace = tmp_path / "ws"
    done = {
        "hasCompletedOnboarding": True,
        "theme": "light",
        "projects": {str(workspace): {"hasTrustDialogAccepted": True}},
    }
    (tmp_path / ".claude.json").write_text(json.dumps(done))
    before = (tmp_path / ".claude.json").stat().st_mtime_ns

    skip_first_run_setup(tmp_path / ".claude.json", workspace)

    assert (tmp_path / ".claude.json").stat().st_mtime_ns == before
    assert json.loads((tmp_path / ".claude.json").read_text())["theme"] == "light"


def test_first_run_setup_writes_a_config_that_does_not_exist_yet(tmp_path: Path) -> None:
    """First-run setup writes the settings file if there is none yet."""
    skip_first_run_setup(tmp_path / "login" / ".claude.json", tmp_path / "ws")

    assert json.loads((tmp_path / "login" / ".claude.json").read_text())["hasCompletedOnboarding"]
