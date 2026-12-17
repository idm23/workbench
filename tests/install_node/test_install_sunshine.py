"""Installing Sunshine and keeping its settings as Workbench wants them."""

import json
import os
import pwd
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Never

import pytest

from workbench.config.service import gaming_unit_name
from workbench.node import packages, sunshine
from workbench.setup import system
from workbench.setup.system import InstallError


def test_sunshine_install_adds_the_cloudsmith_repo_then_the_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Installing Sunshine adds its repository, then the package."""

    class Ok:
        returncode = 0
        stdout = ""
        stderr = ""

    calls = []
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(sunshine, "gaming_user", lambda: None)
    monkeypatch.setattr(system, "run", lambda argv, **k: calls.append(argv) or Ok())

    assert sunshine.install_sunshine() is True
    assert calls[0] == [
        "sh",
        "-c",
        f"curl -1sLf {sunshine.SUNSHINE_CLOUDSMITH_SETUP} | sudo -E bash",
    ]
    assert calls[1] == ["apt-get", "install", "-y", "sunshine"]


def test_a_raising_sunshine_repo_add_is_a_warning_not_a_crash(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failure adding Sunshine's repository is a warning, not a crash."""

    def fake_run(argv: Sequence[str], **kwargs: object) -> Never:
        raise InstallError("could not resolve host")

    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(system, "run", fake_run)

    with caplog.at_level("WARNING"):
        assert sunshine.install_sunshine() is False

    assert "LizardByte" in caplog.text


def test_sunshine_already_installed_skips_the_download(monkeypatch: pytest.MonkeyPatch) -> None:
    """An installed Sunshine is not downloaded again."""
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/sunshine")
    monkeypatch.setattr(system, "run", lambda *a, **k: pytest.fail("should not download anything"))
    monkeypatch.setattr(sunshine, "gaming_user", lambda: None)

    assert sunshine.install_sunshine() is True


def test_sunshine_install_grants_only_the_groups_not_already_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Installing Sunshine adds the player only to the groups they lack."""

    class Ok:
        returncode = 0
        stdout = ""
        stderr = ""

    granted = []
    restarted = []
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/sunshine")
    monkeypatch.setattr(sunshine, "gaming_user", lambda: "ian")
    monkeypatch.setattr(packages, "in_group", lambda player, group: group == "video")
    monkeypatch.setattr(system, "run", lambda argv, **k: granted.append(argv) or Ok())
    monkeypatch.setattr(pwd, "getpwnam", lambda name: pwd.getpwuid(os.getuid()))
    monkeypatch.setattr(system, "restart_user_manager", lambda account: restarted.append(account))

    assert sunshine.install_sunshine() is True
    assert ["usermod", "-aG", "input", "ian"] in granted
    assert ["usermod", "-aG", "video", "ian"] not in granted
    # A group was actually granted, so the account's already-running user
    # manager (from an earlier `loginctl enable-linger`) needs a restart to
    # ever see it — found the hard way, when it silently did not.
    assert len(restarted) == 1


def test_sunshine_install_skips_the_restart_when_nothing_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Installing Sunshine restarts nothing if nothing changed."""

    class Ok:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/sunshine")
    monkeypatch.setattr(sunshine, "gaming_user", lambda: "ian")
    monkeypatch.setattr(packages, "in_group", lambda player, group: True)
    monkeypatch.setattr(system, "run", lambda argv, **k: Ok())
    monkeypatch.setattr(
        system,
        "restart_user_manager",
        lambda account: pytest.fail("nothing changed to restart"),
    )

    assert sunshine.install_sunshine() is True


def test_no_gaming_user_skips_granting_groups(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With nobody named to play, no groups are granted."""
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/sunshine")
    monkeypatch.setattr(sunshine, "gaming_user", lambda: None)
    monkeypatch.setattr(system, "run", lambda *a, **k: pytest.fail("no account to grant groups to"))

    with caplog.at_level("WARNING"):
        assert sunshine.install_sunshine() is True

    assert "no gaming user recorded" in caplog.text


def test_linger_is_only_enabled_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Linger is enabled for a player who does not have it."""
    calls = []
    monkeypatch.setattr(packages, "_linger_enabled", lambda player: False)
    monkeypatch.setattr(system, "run", lambda argv, **k: calls.append(argv))

    packages.ensure_linger("ian")

    assert calls == [["loginctl", "enable-linger", "ian"]]


def test_linger_already_enabled_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Linger that is already on is left alone."""
    monkeypatch.setattr(packages, "_linger_enabled", lambda player: True)
    monkeypatch.setattr(
        system,
        "run",
        lambda *a, **k: pytest.fail("enable-linger should not have been called"),
    )

    packages.ensure_linger("ian")  # must not raise


def test_a_failed_sunshine_enable_is_a_warning_not_a_crash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A Sunshine that will not be enabled is a warning, not a crash."""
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

    class Failed:
        returncode = 1
        stdout = ""
        stderr = "Unit app-dev.lizardbyte.app.Sunshine.service not found."

    monkeypatch.setattr(sunshine, "gaming_user", lambda: real.pw_name)
    monkeypatch.setattr(pwd, "getpwnam", lambda name: fake_account)
    monkeypatch.setattr(os, "chown", lambda *a, **k: None)
    monkeypatch.setattr(packages, "ensure_linger", lambda player: None)
    monkeypatch.setattr(system, "run_as_account", lambda *a, **k: Failed())

    with caplog.at_level("WARNING"):
        assert sunshine.configure_sunshine_prep_command() is False

    assert sunshine.SUNSHINE_UNIT_NAME in caplog.text


def test_no_gaming_user_skips_configuring_the_prep_command(monkeypatch: pytest.MonkeyPatch) -> None:
    """With nobody named to play, the prep command is not configured."""
    monkeypatch.setattr(sunshine, "gaming_user", lambda: None)
    assert sunshine.configure_sunshine_prep_command() is False


def test_the_prep_command_starts_and_stops_the_switch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Wired to the same two commands the polkit rule already lets the gaming
    user run without sudo — hence `elevated: False`, not a password Sunshine
    has no way to supply."""
    real = pwd.getpwuid(os.getuid())
    # A fake account pointing at a throwaway home, so this writes into
    # tmp_path rather than the real account's ~/.config.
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

    class Ok:
        returncode = 0
        stdout = ""
        stderr = ""

    enabled = []
    monkeypatch.setattr(sunshine, "gaming_user", lambda: real.pw_name)
    monkeypatch.setattr(pwd, "getpwnam", lambda name: fake_account)
    monkeypatch.setattr(os, "chown", lambda *a, **k: None)
    monkeypatch.setattr(packages, "ensure_linger", lambda player: None)
    monkeypatch.setattr(
        system, "run_as_account", lambda argv, *a, **k: enabled.append(argv) or Ok()
    )

    assert sunshine.configure_sunshine_prep_command() is True

    written = json.loads((tmp_path / ".config" / "sunshine" / "apps.json").read_text())
    [app] = written["apps"]
    assert app["name"] == "Desktop"

    # The prep commands belong in sunshine.conf, NOT in apps.json: this
    # version of Sunshine reads them from there and silently ignores the key
    # in apps.json, which is how the switch spent its whole life never firing
    # while every stream looked perfect. Asserted from both sides.
    assert "global_prep_cmd" not in written
    conf = (tmp_path / ".config" / "sunshine" / "sunshine.conf").read_text()
    [line] = [n for n in conf.splitlines() if n.startswith("global_prep_cmd")]
    [prep] = json.loads(line.split("=", 1)[1].strip())
    assert prep["do"] == f"systemctl start {gaming_unit_name()}"
    assert prep["undo"] == f"systemctl stop {gaming_unit_name()}"
    # `elevated` is a Windows-only field in Sunshine's own UI; on Linux the
    # authorisation is the polkit rule.
    assert "elevated" not in prep

    assert ["systemctl", "--user", "enable", "--now", sunshine.SUNSHINE_UNIT_NAME] in enabled


def test_an_unchanged_prep_command_still_ensures_sunshine_is_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Found the hard way: skipping `enable --now` on an unchanged file left
    Sunshine enabled-but-stopped whenever something else in the same install
    (a group grant's `restart_user_manager`) stopped it in between. The
    config file's idempotency and the unit's running state are two different
    questions, and only the first one used to gate this call."""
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

    class Ok:
        returncode = 0
        stdout = ""
        stderr = ""

    enabled = []
    monkeypatch.setattr(sunshine, "gaming_user", lambda: real.pw_name)
    monkeypatch.setattr(pwd, "getpwnam", lambda name: fake_account)
    monkeypatch.setattr(os, "chown", lambda *a, **k: None)
    monkeypatch.setattr(packages, "ensure_linger", lambda player: None)
    monkeypatch.setattr(
        system, "run_as_account", lambda argv, *a, **k: enabled.append(argv) or Ok()
    )

    # Written once already, byte-for-byte what this call would produce.
    config_dir = tmp_path / ".config" / "sunshine"
    config_dir.mkdir(parents=True)
    (config_dir / "apps.json").write_text(
        json.dumps(sunshine._sunshine_apps_json(), indent=4) + "\n"
    )
    (config_dir / "sunshine.conf").write_text(
        sunshine._sunshine_conf_with_prep("", gaming_unit_name())
    )

    assert sunshine.configure_sunshine_prep_command() is True
    assert ["systemctl", "--user", "enable", "--now", sunshine.SUNSHINE_UNIT_NAME] in enabled


def test_sunshine_is_wanted_by_a_target_a_headless_node_actually_reaches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The bug this pins down was invisible until a reboot.

    Sunshine ships `WantedBy=graphical-session.target`. A gaming node never
    reaches that target — its X server is a system unit and nobody logs in —
    so `systemctl --user enable` linked it somewhere that is never activated,
    reported `enabled`, and the unit could not start at boot. `enable --now`
    hid it completely: the `--now` half started Sunshine during the install,
    so it was always streaming by the time anyone looked.
    """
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

    class Ok:
        returncode = 0
        stdout = ""
        stderr = ""

    calls = []
    monkeypatch.setattr(os, "chown", lambda *a, **k: None)
    monkeypatch.setattr(system, "run_as_account", lambda argv, *a, **k: calls.append(argv) or Ok())

    assert sunshine._ensure_headless_autostart(fake_account) is True

    assert [
        "systemctl",
        "--user",
        "add-wants",
        "default.target",
        sunshine.SUNSHINE_UNIT_NAME,
    ] in calls

    dropin = tmp_path / sunshine.HEADLESS_DROPIN
    body = dropin.read_text()
    # Clearing After= drops the ordering against a target this machine never
    # reaches; the ExecStartPre replaces Sunshine's packaged `sleep 5` guess
    # with a wait for the display it actually needs.
    assert "After=\n" in body
    assert "/tmp/.X11-unix/X0" in body


def test_the_autostart_link_is_made_even_when_the_dropin_is_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Same lesson as `enable --now`, one level up: the drop-in's content and
    whether the symlink exists are two different questions, and only the
    second one keeps a node streaming after a reboot."""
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

    class Ok:
        returncode = 0
        stdout = ""
        stderr = ""

    calls = []
    monkeypatch.setattr(os, "chown", lambda *a, **k: None)
    monkeypatch.setattr(system, "run_as_account", lambda argv, *a, **k: calls.append(argv) or Ok())

    dropin = tmp_path / sunshine.HEADLESS_DROPIN
    dropin.parent.mkdir(parents=True)
    dropin.write_text(sunshine.HEADLESS_DROPIN_BODY)

    assert sunshine._ensure_headless_autostart(fake_account) is False
    assert [
        "systemctl",
        "--user",
        "add-wants",
        "default.target",
        sunshine.SUNSHINE_UNIT_NAME,
    ] in calls


def test_sunshine_presents_a_pro_controller_whatever_was_set_by_hand() -> None:
    """Found set to `x360` by hand, which made Steam see an Xbox pad while a
    Pro Controller was in someone's hands."""
    conf = sunshine._sunshine_conf_with_prep(
        "gamepad = x360\nmin_log_level = 2\n", "workbench-gaming.service"
    )
    assert [line for line in conf.splitlines() if line.startswith("gamepad")] == [
        "gamepad = switch"
    ]
    assert "min_log_level = 2" in conf


def test_a_deploy_converges_sunshine_conf_without_restarting_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A deploy converges `sunshine.conf` without restarting it."""
    import pwd as _pwd

    real = _pwd.getpwuid(os.getuid())
    account = _pwd.struct_passwd(
        (real.pw_name, "x", real.pw_uid, real.pw_gid, "", str(tmp_path), "/bin/sh")
    )
    monkeypatch.setattr(sunshine, "gaming_user", lambda: real.pw_name)
    monkeypatch.setattr(pwd, "getpwnam", lambda name: account)
    monkeypatch.setattr(system, "run_as_account", lambda *a, **k: pytest.fail("restarted Sunshine"))
    conf = tmp_path / ".config" / "sunshine" / "sunshine.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text("gamepad = x360\n")

    assert sunshine.converge_sunshine_conf() is True
    assert "gamepad = switch" in conf.read_text()
    assert sunshine.converge_sunshine_conf() is False


def test_an_existing_sunshine_conf_keeps_its_other_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sunshine rewrites this whole file itself whenever anyone saves from its
    web UI, so this has to converge rather than stack up a duplicate key per
    install — and it must not eat the settings a person put there."""
    existing = "csrf_allowed_origins = https://node:47990\nmin_log_level = 2\n"

    once = sunshine._sunshine_conf_with_prep(existing, "workbench-gaming.service")
    assert "csrf_allowed_origins = https://node:47990" in once
    assert "min_log_level = 2" in once
    assert once.count("global_prep_cmd") == 1

    # Run again over its own output: same file, not a second key.
    twice = sunshine._sunshine_conf_with_prep(once, "workbench-gaming.service")
    assert twice == once

    # And a stale command is replaced rather than appended beside.
    moved = sunshine._sunshine_conf_with_prep(once, "some-other.service")
    assert moved.count("global_prep_cmd") == 1
    assert "some-other.service" in moved
    assert "workbench-gaming.service" not in moved
