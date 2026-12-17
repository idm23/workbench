"""The render surface a gaming node gives Steam and Sunshine to capture from.

Everything here is a step that talks to the machine — Xorg, a systemd system
unit — so what can be tested is the shape of what it would do and what it does
when the machine cannot oblige, the same discipline `tests/install_node`
already holds itself to for the model server.
"""

import os
import pwd
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Never

import pytest

from workbench import render
from workbench.config.machine import GAMESCOPE, X11_DUMMY
from workbench.setup import system
from workbench.setup.system import InstallError


def test_install_dispatches_on_the_declared_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """Installing sets up the render backend the node declares."""
    monkeypatch.setattr(render, "render_backend", lambda: GAMESCOPE)
    monkeypatch.setattr(render, "_install_gamescope", lambda: "gamescope-called")
    monkeypatch.setattr(
        render, "_install_x11_dummy", lambda: pytest.fail("wrong backend dispatched")
    )

    assert render.install() == "gamescope-called"


def test_the_default_backend_dispatches_to_x11_dummy(monkeypatch: pytest.MonkeyPatch) -> None:
    """A node that declares no render backend gets the X11 one."""
    monkeypatch.setattr(render, "render_backend", lambda: X11_DUMMY)
    monkeypatch.setattr(render, "_install_x11_dummy", lambda: "x11-called")
    monkeypatch.setattr(
        render, "_install_gamescope", lambda: pytest.fail("wrong backend dispatched")
    )

    assert render.install() == "x11-called"


def test_gamescope_is_not_implemented_yet(caplog: pytest.LogCaptureFixture) -> None:
    """Stubbed on purpose — see the module docstring for why x11-dummy is the
    default rather than this."""
    with caplog.at_level("WARNING"):
        assert render._install_gamescope() is False

    assert "not implemented" in caplog.text


def test_no_systemd_skips_x11_rather_than_failing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The container path, mirroring the model server's and the gaming
    switch's — the install still has to finish and say what a real gaming
    node would have got."""
    monkeypatch.setattr(system, "systemd_is_running", lambda: False)

    with caplog.at_level("INFO"):
        assert render._install_x11_dummy() is False

    assert "no render surface" in caplog.text.lower()


def test_xorg_conf_is_written_only_when_it_changed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Xorg's configuration is written only when it changed."""
    target = tmp_path / "xorg-dummy.conf"
    monkeypatch.setattr(render, "X11_CONF_PATH", target)
    monkeypatch.setattr(render, "render_unit", lambda name: "rendered content\n")

    written = []
    monkeypatch.setattr(
        system, "write_privileged", lambda path, content, *, staged_as: written.append(path)
    )

    render._write_xorg_conf()
    assert written == [target]

    target.write_text("rendered content\n")
    render._write_xorg_conf()
    assert written == [target]  # unchanged: no second write


def test_needrestart_is_told_to_leave_the_x_server_alone_only_where_it_exists(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An unattended upgrade restarted the X server under a running game on
    homebox-node-1: the game kept playing sound with nowhere to draw."""
    directory = tmp_path / "conf.d"
    target = directory / "50-workbench.conf"
    monkeypatch.setattr(render, "NEEDRESTART_DIR", directory)
    monkeypatch.setattr(render, "NEEDRESTART_CONF_PATH", target)
    monkeypatch.setattr(render, "render_unit", lambda name: "rendered content\n")
    written = []
    monkeypatch.setattr(
        system, "write_privileged", lambda path, content, *, staged_as: written.append(path)
    )

    assert render._write_needrestart_conf() is False
    assert written == []  # no needrestart on this machine: nothing to configure

    directory.mkdir()
    assert render._write_needrestart_conf() is True
    assert written == [target]

    target.write_text("rendered content\n")
    assert render._write_needrestart_conf() is False
    assert written == [target]


@pytest.mark.skipif(shutil.which("perl") is None, reason="needrestart's config is Perl")
def test_the_needrestart_template_exempts_exactly_the_render_surface() -> None:
    """The needrestart template exempts exactly the render surface."""
    template = Path(__file__).parent.parent / "deploy" / "needrestart-workbench.conf.template"
    script = (
        "our %nrconf; do $ARGV[0]; die $@ if $@;"
        " for my $unit (qw(workbench-x11.service ollama.service)) {"
        "  my $kept = grep { $unit =~ $_ && !$nrconf{override_rc}{$_} }"
        "   keys %{$nrconf{override_rc}};"
        '  print "$unit=", ($kept ? "kept" : "restartable"), "\\n" }'
    )
    finished = subprocess.run(
        ["perl", "-e", script, str(template.resolve())],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert finished.stdout.split() == ["workbench-x11.service=kept", "ollama.service=restartable"]


def test_x11_unit_is_written_to_the_system_dir_only_when_changed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Found the hard way: a `systemd --user` unit can never run as root, and
    opening the VT this needs is root-only on a machine with no setuid
    `Xorg.wrap`. See the module docstring for why this is `SYSTEMD_DIR`, the
    same directory `workbench-gaming.service` itself lands in, not a
    per-account user-unit directory."""
    target_dir = tmp_path / "system"
    monkeypatch.setattr(render, "SYSTEMD_DIR", target_dir)
    monkeypatch.setattr(render, "render_unit", lambda name: "rendered unit\n")

    written = []
    monkeypatch.setattr(
        system, "write_privileged", lambda path, content, *, staged_as: written.append(path)
    )

    expected = target_dir / render.X11_UNIT_NAME
    assert render._write_x11_unit() is True
    assert written == [expected]

    expected.write_text("rendered unit\n")
    assert render._write_x11_unit() is False
    assert written == [expected]  # unchanged: no second write


def test_enable_system_unit_needs_no_account_impersonation(monkeypatch: pytest.MonkeyPatch) -> None:
    """The X11 unit is enabled as root, not as the player."""
    calls = []
    monkeypatch.setattr(system, "run", lambda argv, **k: calls.append(argv) or None)

    assert render._enable_system_unit() is True
    assert calls == [["systemctl", "enable", "--now", render.X11_UNIT_NAME]]


def test_a_raising_enable_is_a_warning_not_a_crash(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failure enabling the unit is a warning, not a crash."""

    def fake_run(argv: Sequence[str], **kwargs: object) -> Never:
        raise InstallError("unit not found")

    monkeypatch.setattr(system, "run", fake_run)

    with caplog.at_level("WARNING"):
        assert render._enable_system_unit() is False

    assert render.X11_UNIT_NAME in caplog.text


def test_a_raising_xorg_install_is_a_warning_not_a_crash(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failure installing Xorg is a warning, not a crash."""

    def fake_run(argv: Sequence[str], **kwargs: object) -> Never:
        raise InstallError("no space left on device")

    monkeypatch.setattr(render.shutil, "which", lambda name: None)
    monkeypatch.setattr(system, "run", fake_run)

    with caplog.at_level("WARNING"):
        assert render._ensure_xorg_installed() is False

    assert "xserver-xorg-core" in caplog.text


def test_render_session_is_unknown_with_no_gaming_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """With nobody named to play, whether a surface is up is unknown."""
    monkeypatch.setattr(render, "gaming_user", lambda: None)
    assert render.render_session_is_up() is None


def test_render_session_is_false_for_the_unimplemented_gamescope_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gamescope backend, not yet written, never has a surface up."""
    monkeypatch.setattr(render, "gaming_user", lambda: "ian")
    monkeypatch.setattr(render, "render_backend", lambda: GAMESCOPE)
    assert render.render_session_is_up() is False


def test_render_session_probes_the_system_unit_for_x11_dummy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real probe now that the unit is system-level — no per-account
    impersonation needed, unlike the `systemd --user` shape this was first
    tried against."""

    class Active:
        stdout = "active\n"

    class Inactive:
        stdout = "inactive\n"

    monkeypatch.setattr(render, "gaming_user", lambda: "ian")
    monkeypatch.setattr(render, "render_backend", lambda: X11_DUMMY)

    monkeypatch.setattr(render.subprocess, "run", lambda *a, **k: Active())
    assert render.render_session_is_up() is True

    monkeypatch.setattr(render.subprocess, "run", lambda *a, **k: Inactive())
    assert render.render_session_is_up() is False


def test_display_environment_is_written_only_when_changed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Display environment is written only when changed."""
    real = pwd.getpwuid(os.getuid())
    fake_account = pwd.struct_passwd(
        (
            real.pw_name,
            real.pw_passwd,
            real.pw_uid,
            real.pw_gid,
            real.pw_gecos,
            str(tmp_path),
            real.pw_shell,
        )
    )
    monkeypatch.setattr(render.os, "chown", lambda *a, **k: None)

    assert render._write_display_environment(fake_account) is True
    target = tmp_path / render.DISPLAY_ENV_PATH
    assert target.read_text() == "DISPLAY=:0\n"

    assert render._write_display_environment(fake_account) is False


def test_install_x11_dummy_sets_display_for_the_gaming_user(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Nothing about the X server itself needs the gaming account, but
    Sunshine — a client of it, running as that account — has no other way to
    learn where the display is."""
    real = pwd.getpwuid(os.getuid())
    fake_account = pwd.struct_passwd(
        (
            real.pw_name,
            real.pw_passwd,
            real.pw_uid,
            real.pw_gid,
            real.pw_gecos,
            str(tmp_path),
            real.pw_shell,
        )
    )

    monkeypatch.setattr(system, "systemd_is_running", lambda: True)
    monkeypatch.setattr(render, "_ensure_xorg_installed", lambda: True)
    monkeypatch.setattr(render, "_write_xorg_conf", lambda: None)
    monkeypatch.setattr(render, "_write_needrestart_conf", lambda: False)
    monkeypatch.setattr(render, "_write_x11_unit", lambda: False)
    monkeypatch.setattr(render, "_enable_system_unit", lambda: True)
    monkeypatch.setattr(render, "stop_blanking", lambda: True)
    monkeypatch.setattr(render, "gaming_user", lambda: real.pw_name)
    monkeypatch.setattr(render.pwd, "getpwnam", lambda name: fake_account)
    monkeypatch.setattr(render.os, "chown", lambda *a, **k: None)

    restarted = []
    monkeypatch.setattr(system, "restart_user_manager", lambda account: restarted.append(account))

    assert render._install_x11_dummy() is True
    assert (tmp_path / render.DISPLAY_ENV_PATH).read_text() == "DISPLAY=:0\n"
    assert restarted == [fake_account]


def test_install_x11_dummy_skips_display_setup_with_no_gaming_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With nobody named to play, the display is not set up."""
    monkeypatch.setattr(system, "systemd_is_running", lambda: True)
    monkeypatch.setattr(render, "_ensure_xorg_installed", lambda: True)
    monkeypatch.setattr(render, "_write_xorg_conf", lambda: None)
    monkeypatch.setattr(render, "_write_needrestart_conf", lambda: False)
    monkeypatch.setattr(render, "_write_x11_unit", lambda: False)
    monkeypatch.setattr(render, "_enable_system_unit", lambda: True)
    monkeypatch.setattr(render, "gaming_user", lambda: None)
    monkeypatch.setattr(
        system, "restart_user_manager", lambda account: pytest.fail("no account to restart for")
    )

    assert render._install_x11_dummy() is True


def test_the_xorg_conf_never_blanks_the_display() -> None:
    """Xorg's defaults blank after ten idle minutes and then power the monitor
    down, and a stream carries no local input - so the node went black ten
    minutes into every session somebody was only watching."""
    conf = render.render_unit("xorg-dummy.conf.template")

    for flag in ("BlankTime", "StandbyTime", "SuspendTime", "OffTime"):
        assert f'Option "{flag}" "0"' in conf
    assert 'Option "DPMS" "false"' in conf


class _Xset:
    def __init__(self, stdout: str, returncode: int = 0) -> None:
        self.stdout = stdout
        self.returncode = returncode


XSET_BLANKING = """Screen Saver:
  prefer blanking:  yes    allow exposures:  yes
  timeout:  600    cycle:  600
DPMS (Display Power Management Signaling):
  Standby: 600    Suspend: 600    Off: 600
  DPMS is Enabled
  Monitor is Off
"""

XSET_NEVER = """Screen Saver:
  prefer blanking:  no    allow exposures:  yes
  timeout:  0    cycle:  600
DPMS (Display Power Management Signaling):
  Server does not have the DPMS Extension
"""


def test_a_server_with_its_defaults_is_reported_as_blanking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What homebox-node-1 answered while its stream was solid black."""
    monkeypatch.setattr(render, "_xset", lambda *args: _Xset(XSET_BLANKING))
    assert render.display_blanks() is True


def test_a_server_told_never_to_blank_is_reported_as_such(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server told never to blank is reported as such."""
    monkeypatch.setattr(render, "_xset", lambda *args: _Xset(XSET_NEVER))
    assert render.display_blanks() is False


def test_dpms_alone_still_counts_as_blanking(monkeypatch: pytest.MonkeyPatch) -> None:
    """The screen saver off is not enough: DPMS powering the monitor down
    captures as the same black frame."""
    monkeypatch.setattr(
        render,
        "_xset",
        lambda *args: _Xset("timeout:  0    cycle:  600\n  DPMS is Enabled\n"),
    )
    assert render.display_blanks() is True


def test_a_server_that_cannot_be_asked_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server that cannot be asked is unknown."""
    monkeypatch.setattr(render, "_xset", lambda *args: None)
    assert render.display_blanks() is None


def test_converging_applies_no_blanking_to_a_running_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live, and on every tick: the configuration only takes effect at the
    server's next start, and restarting it would end whatever is on screen."""
    applied = []
    monkeypatch.setattr(render, "render_backend", lambda: X11_DUMMY)
    monkeypatch.setattr(system, "systemd_is_running", lambda: True)
    monkeypatch.setattr(render, "_write_xorg_conf", lambda: False)
    monkeypatch.setattr(render, "_write_needrestart_conf", lambda: False)
    monkeypatch.setattr(render, "render_session_is_up", lambda: True)
    monkeypatch.setattr(render, "_xset", lambda *args: applied.append(args) or _Xset(""))
    monkeypatch.setattr(
        system, "run", lambda *a, **k: pytest.fail("converging must never restart the server")
    )

    render.converge()

    assert applied == [render.XSET_NEVER_BLANK]


def test_converging_leaves_a_stopped_server_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Converging leaves a stopped server alone."""
    monkeypatch.setattr(render, "render_backend", lambda: X11_DUMMY)
    monkeypatch.setattr(system, "systemd_is_running", lambda: True)
    monkeypatch.setattr(render, "_write_xorg_conf", lambda: False)
    monkeypatch.setattr(render, "_write_needrestart_conf", lambda: False)
    monkeypatch.setattr(render, "render_session_is_up", lambda: False)
    monkeypatch.setattr(render, "_xset", lambda *args: pytest.fail("nobody to tell"))

    render.converge()


def test_a_node_without_xset_is_given_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The doctor's question and the live fix both need `xset`, which a
    minimal server image does not have even when Xorg is installed."""
    installed = []
    monkeypatch.setattr(
        render.shutil, "which", lambda name: "/usr/bin/Xorg" if name == "Xorg" else None
    )
    monkeypatch.setattr(system, "run", lambda argv, **k: installed.append(argv))

    assert render._ensure_xorg_installed() is True
    assert installed == [["apt-get", "install", "-y", "x11-xserver-utils"]]


def test_the_window_manager_is_kept_running_for_the_player(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without one, a game that opens over Big Picture never gets focus, and
    Steam sends the controller to the focused window."""
    import pwd as _pwd

    account = _pwd.struct_passwd(("ian", "x", 1000, 1000, "", str(tmp_path), "/bin/sh"))
    calls = []
    monkeypatch.setattr(render, "gaming_user", lambda: "ian")
    monkeypatch.setattr(system, "systemd_is_running", lambda: True)
    monkeypatch.setattr(render.pwd, "getpwnam", lambda name: account)
    monkeypatch.setattr(render.os, "chown", lambda *a: None)
    monkeypatch.setattr(render, "WINDOW_MANAGER_BINARY", tmp_path / "matchbox")
    (tmp_path / "matchbox").touch()
    monkeypatch.setattr(
        system,
        "run_as_account",
        lambda argv, *a, **k: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""),
    )
    monkeypatch.setattr(system, "run", lambda *a, **k: pytest.fail("already installed"))

    assert render.converge_window_manager() is True
    unit = tmp_path / ".config/systemd/user" / render.WINDOW_MANAGER_UNIT_NAME
    assert "-use_titlebar no" in unit.read_text()
    assert ["systemctl", "--user", "enable", "--now", render.WINDOW_MANAGER_UNIT_NAME] in calls

    # Unchanged on the next tick: started again (a no-op), never restarted.
    calls.clear()
    assert render.converge_window_manager() is False
    assert not any("try-restart" in argv for argv in calls)


class _Finished:
    returncode = 0
    stdout = ""
    stderr = ""


def test_the_old_user_level_x_unit_is_stopped_and_removed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The first version ran X as a user unit, which cannot work here, and left
    it crash-looping beside the system unit that replaced it."""
    stale = tmp_path / "workbench-x11.service"
    stale.write_text("[Unit]\n")
    monkeypatch.setattr(render, "STALE_USER_X11_UNIT", stale)
    monkeypatch.setattr(system, "systemd_is_running", lambda: True)
    monkeypatch.setattr(render, "gaming_user", lambda: "ian")
    monkeypatch.setattr(render.pwd, "getpwnam", lambda name: pwd.getpwuid(os.getuid()))
    as_account = []
    monkeypatch.setattr(
        system,
        "run_as_account",
        lambda argv, account, **k: as_account.append(argv) or _Finished(),
    )
    privileged = []
    monkeypatch.setattr(system, "run", lambda argv, **k: privileged.append(argv) or None)

    assert render.remove_stale_user_x11_unit() is True
    assert as_account[0] == ["systemctl", "--user", "disable", "--now", render.X11_UNIT_NAME]
    assert privileged == [["rm", "-f", str(stale)]]
    assert as_account[-1] == ["systemctl", "--user", "daemon-reload"]


def test_with_no_old_user_level_x_unit_nothing_happens(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Where there is no old user-level X unit, nothing is removed."""
    monkeypatch.setattr(render, "STALE_USER_X11_UNIT", tmp_path / "absent.service")
    monkeypatch.setattr(system, "systemd_is_running", lambda: True)
    monkeypatch.setattr(system, "run", lambda *a, **k: pytest.fail("touched the machine"))
    monkeypatch.setattr(
        system, "run_as_account", lambda *a, **k: pytest.fail("touched the machine")
    )

    assert render.remove_stale_user_x11_unit() is False


def test_a_failed_removal_is_a_warning_not_a_crash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed removal is a warning not a crash."""
    stale = tmp_path / "workbench-x11.service"
    stale.write_text("[Unit]\n")
    monkeypatch.setattr(render, "STALE_USER_X11_UNIT", stale)
    monkeypatch.setattr(system, "systemd_is_running", lambda: True)
    monkeypatch.setattr(render, "gaming_user", lambda: None)

    def refuse(argv: Sequence[str], **k: object) -> Never:
        raise InstallError("sudo said no")

    monkeypatch.setattr(system, "run", refuse)

    assert render.remove_stale_user_x11_unit() is False
    assert "could not remove" in caplog.text
