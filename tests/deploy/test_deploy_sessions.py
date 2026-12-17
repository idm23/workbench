"""What a deploy brings into line: node listeners and the remote-control session."""

from pathlib import Path

import pytest

from workbench.rollout import acceptance, commands, node_state, rebuild, sessions, web_service
from workbench.rollout.web_service import refresh_units


class _Ran:
    def __init__(self, returncode: int = 0, stderr: str = "", stdout: str = "") -> None:
        self.returncode = returncode
        self.stderr = stderr
        self.stdout = stdout


def _a_node_at(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, revision: str | None
) -> list[list[str]]:
    monkeypatch.setattr(commands, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(acceptance, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(commands, "ensure_data_dir", lambda: None)
    monkeypatch.setattr(rebuild, "ensure_data_dir", lambda: None)
    monkeypatch.setattr(commands, "current_revision", lambda: revision)
    ran: list[list[str]] = []
    monkeypatch.setattr(commands, "run_step", lambda argv, **k: ran.append(argv) or _Ran())
    return ran


def test_a_node_listener_with_no_record_is_restarted_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Every node that predates the marker is running the listener it loaded
    at boot, so absent means stale here."""
    ran = _a_node_at(monkeypatch, tmp_path, "9ad1122")

    assert node_state.converge_node_listener() is True
    assert ran == [["systemctl", "try-restart", "workbench-node.service"]]

    assert node_state.converge_node_listener() is False
    assert len(ran) == 1


def test_a_node_listener_is_restarted_when_the_code_moves(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A node listener is restarted when the code moves."""
    (tmp_path / node_state.NODE_LISTENER_MARKER).write_text("506d867\n")
    ran = _a_node_at(monkeypatch, tmp_path, "9ad1122")

    assert node_state.converge_node_listener() is True
    assert (tmp_path / node_state.NODE_LISTENER_MARKER).read_text().strip() == "9ad1122"
    assert len(ran) == 1


def test_a_failed_listener_restart_is_retried_next_tick(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failed listener restart is retried next tick."""
    _a_node_at(monkeypatch, tmp_path, "9ad1122")
    monkeypatch.setattr(
        commands, "run_step", lambda argv, **k: _Ran(returncode=1, stderr="Access denied")
    )

    assert node_state.converge_node_listener() is False
    assert not (tmp_path / node_state.NODE_LISTENER_MARKER).exists()


@pytest.fixture
def real_remote_control_enable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Put back the real enabling of the standing session."""
    monkeypatch.setattr(
        web_service, "converge_remote_control_enabled", _real_converge_remote_control_enabled
    )


_real_converge_remote_control_enabled = sessions.converge_remote_control_enabled


def test_a_head_deploy_makes_the_workspace_before_enabling(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first start a deploy caused failed at NAMESPACE, every two seconds,
    because only the installer ever created the session's directory."""
    calls: list[str] = []
    monkeypatch.setattr("workbench.setup.system.systemd_is_running", lambda: True)
    monkeypatch.setattr("workbench.setup.unit_files.install_units", lambda: set())
    monkeypatch.setattr("workbench.setup.grants.install_polkit_rule", lambda: False)
    monkeypatch.setattr("workbench.setup.records.ensure_notification_keys", lambda account: None)
    monkeypatch.setattr("workbench.rollout.commands.repo_owner", lambda: None)
    monkeypatch.setattr(
        "workbench.setup.account.ensure_remote_control_workspace",
        lambda account: calls.append("workspace"),
    )
    monkeypatch.setattr(
        web_service, "converge_remote_control_enabled", lambda: calls.append("enable")
    )

    assert refresh_units() is None
    assert calls == ["workspace", "enable"]


def test_the_remote_control_session_is_enabled_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, real_remote_control_enable: None
) -> None:
    """The timer delivered the unit and never enabled it, so it never ran."""
    ran = _a_node_at(monkeypatch, tmp_path, "9ad1122")

    assert sessions.converge_remote_control_enabled() is True
    assert ran == [["systemctl", "enable", "--now", "workbench-remote-control.service"]]

    assert sessions.converge_remote_control_enabled() is False
    assert len(ran) == 1


def test_a_failed_remote_control_enable_is_retried_next_tick(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, real_remote_control_enable: None
) -> None:
    """A standing session that could not be enabled is tried again next tick."""
    _a_node_at(monkeypatch, tmp_path, "9ad1122")
    monkeypatch.setattr(
        commands, "run_step", lambda argv, **k: _Ran(returncode=1, stderr="Access denied")
    )

    assert sessions.converge_remote_control_enabled() is False
    assert not (tmp_path / sessions.REMOTE_CONTROL_ENABLED_MARKER).exists()


_real_revive_failed_remote_control = sessions.revive_failed_remote_control


def _remote_control_showing(monkeypatch: pytest.MonkeyPatch, shown: str) -> list[list[str]]:
    monkeypatch.setattr(
        web_service, "revive_failed_remote_control", _real_revive_failed_remote_control
    )
    ran: list[list[str]] = []

    def run(argv: list[str], **kwargs: object) -> _Ran:
        ran.append(argv)
        return _Ran(stdout=shown if argv[1] == "show" else "")

    monkeypatch.setattr(commands, "run_step", run)
    return ran


def test_a_session_systemd_gave_up_on_is_started_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """It hit the start limit on a missing directory and stayed down after
    the directory arrived."""
    ran = _remote_control_showing(monkeypatch, "ActiveState=failed\nUnitFileState=enabled\n")

    assert sessions.revive_failed_remote_control() is True
    assert ran[1:] == [
        ["systemctl", "reset-failed", "workbench-remote-control.service"],
        ["systemctl", "start", "workbench-remote-control.service"],
    ]


@pytest.mark.parametrize(
    "shown",
    [
        "ActiveState=inactive\nUnitFileState=enabled\n",
        "ActiveState=failed\nUnitFileState=disabled\n",
        "ActiveState=active\nUnitFileState=enabled\n",
    ],
)
def test_a_session_someone_stopped_or_disabled_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, shown: str
) -> None:
    """A session someone stopped or disabled is left alone."""
    ran = _remote_control_showing(monkeypatch, shown)

    assert sessions.revive_failed_remote_control() is False
    assert len(ran) == 1
