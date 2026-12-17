"""Installing Steam and its session, and the order a gaming node is set up in."""

import os
import pwd
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Never

import pytest

from workbench import install_node, render
from workbench.config.service import STEAM_UNIT_NAME
from workbench.node import audio, steam, sunshine
from workbench.setup import system
from workbench.setup.system import InstallError


def test_the_gaming_user_flag_is_read_in_either_spelling(monkeypatch: pytest.MonkeyPatch) -> None:
    """The player can be given with or without an equals sign."""
    for argv in (
        ["--role=node", "--gaming-user", "ian"],
        ["--gaming-user=ian", "--role=node"],
    ):
        monkeypatch.setattr(sys, "argv", ["install", *argv])
        assert install_node._gaming_user_argument() == "ian"


def test_the_gaming_user_defaults_to_whoever_ran_sudo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Right almost always: the person running the installer on their own
    laptop is the person who will play on it."""
    monkeypatch.setattr(sys, "argv", ["install", "--role=node"])
    monkeypatch.setenv("SUDO_USER", "ian")

    assert install_node._gaming_user_argument() == "ian"


def test_no_sudo_user_and_no_flag_means_nobody(monkeypatch: pytest.MonkeyPatch) -> None:
    """Already root, or a container. Returning None is what makes the polkit
    step skip with a warning — guessing uid 1000 would write a Sunshine config
    into the wrong home, and the symptom is a stream that connects and captures
    nothing, which looks like a Sunshine bug for an afternoon."""
    monkeypatch.setattr(sys, "argv", ["install", "--role=node"])
    monkeypatch.delenv("SUDO_USER", raising=False)

    assert install_node._gaming_user_argument() is None


def test_no_systemd_skips_the_switch_rather_than_failing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The container path, mirroring the model server's. It must finish the
    install and say what a real node would have got."""
    monkeypatch.setattr(system, "systemd_is_running", lambda: False)

    with caplog.at_level("INFO"):
        assert install_node.install_gaming() is False

    assert "hands its GPU to a game" in caplog.text


def test_steam_already_installed_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Steam already installed is left alone."""
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/steam")
    monkeypatch.setattr(system, "run", lambda *a, **k: pytest.fail("should not touch apt at all"))

    assert steam.install_steam() is True


def test_steam_install_enables_i386_only_when_not_already_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Installing Steam turns on 32-bit packages if they are off."""

    class Ok:
        returncode = 0
        stdout = ""
        stderr = ""

    class Architectures:
        stdout = "amd64\n"

    calls = []
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Architectures())
    monkeypatch.setattr(system, "run", lambda argv, **k: calls.append(argv) or Ok())

    assert steam.install_steam() is True
    assert ["dpkg", "--add-architecture", "i386"] in calls
    assert ["apt-get", "install", "-y", steam.STEAM_PACKAGE] in calls


def test_steam_install_skips_i386_when_already_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Installing Steam leaves 32-bit packages alone if they are already on."""

    class Ok:
        returncode = 0
        stdout = ""
        stderr = ""

    class Architectures:
        stdout = "i386\n"

    calls = []
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Architectures())
    monkeypatch.setattr(system, "run", lambda argv, **k: calls.append(argv) or Ok())

    steam.install_steam()

    assert ["dpkg", "--add-architecture", "i386"] not in calls


def test_a_failed_steam_install_is_a_warning_not_a_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed Steam install is a warning not a failure."""

    class Failed:
        returncode = 1
        stdout = ""
        stderr = "no space left on device"

    class Architectures:
        stdout = "i386\n"

    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Architectures())
    monkeypatch.setattr(system, "run", lambda *a, **k: Failed())

    with caplog.at_level("WARNING"):
        assert steam.install_steam() is False

    assert steam.STEAM_PACKAGE in caplog.text


class _Completed:
    """What `install_steam()` reads of a completed process."""

    def __init__(self, stdout: str, returncode: int = 0) -> None:
        self.stdout = stdout
        self.returncode = returncode


def _subprocess_stub(
    architectures: str = "i386\n", driver_version: str = "595.91.07\n", driver_returncode: int = 0
) -> Callable[..., _Completed]:
    """A fake `subprocess.run` that answers both calls `install_steam()` makes
    directly: the architecture probe and (inside `_nvidia_i386_gl_package()`)
    the driver-version query. Distinguished by argv, the same way the real
    two commands are distinguished by a real machine."""

    def fake_run(argv: Sequence[str], **_kwargs: object) -> _Completed:
        if argv[0] == "nvidia-smi":
            return _Completed(driver_version, driver_returncode)
        return _Completed(architectures)

    return fake_run


def test_steam_install_installs_the_i386_nvidia_libs_when_there_is_a_gpu(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Found the hard way: without this, Steam's postinst blocks on an
    interactive debconf prompt asking for exactly this package."""

    class Ok:
        returncode = 0
        stdout = ""
        stderr = ""

    calls = []
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: "/usr/bin/nvidia-smi" if name == "nvidia-smi" else None,
    )
    monkeypatch.setattr(subprocess, "run", _subprocess_stub())
    monkeypatch.setattr(system, "run", lambda argv, **k: calls.append(argv) or Ok())

    assert steam.install_steam() is True
    assert ["apt-get", "install", "-y", "libnvidia-gl-595:i386"] in calls
    # Before Steam itself, so Steam's own postinst never gets a chance to ask.
    assert calls.index(["apt-get", "install", "-y", "libnvidia-gl-595:i386"]) < calls.index(
        ["apt-get", "install", "-y", steam.STEAM_PACKAGE]
    )


def test_steam_install_skips_the_nvidia_libs_with_no_gpu(monkeypatch: pytest.MonkeyPatch) -> None:
    """Installing Steam skips NVIDIA's libraries where there is no GPU."""

    class Ok:
        returncode = 0
        stdout = ""
        stderr = ""

    calls = []
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(subprocess, "run", _subprocess_stub())
    monkeypatch.setattr(system, "run", lambda argv, **k: calls.append(argv) or Ok())

    steam.install_steam()

    assert not any(argv[0] == "apt-get" and "libnvidia-gl" in argv[-1] for argv in calls)


def test_a_failed_nvidia_i386_install_does_not_block_steam(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The exact package name is a property of the driver series, which
    changes — a wrong guess must not cost the rest of the install."""

    class Ok:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(argv: Sequence[str], **kwargs: object) -> Ok:
        if argv == ["apt-get", "install", "-y", "libnvidia-gl-595:i386"]:
            raise InstallError("no such package")
        return Ok()

    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: "/usr/bin/nvidia-smi" if name == "nvidia-smi" else None,
    )
    monkeypatch.setattr(subprocess, "run", _subprocess_stub())
    monkeypatch.setattr(system, "run", fake_run)

    with caplog.at_level("WARNING"):
        assert steam.install_steam() is True

    assert "libnvidia-gl-595:i386" in caplog.text


def test_nvidia_i386_package_tracks_the_installed_driver_series(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`595.91.07` -> `595` -> `libnvidia-gl-595:i386` — matching the same
    series already installed in 64-bit, not a name fixed at write time."""
    monkeypatch.setattr(subprocess, "run", _subprocess_stub(driver_version="610.14.02\n"))
    assert steam._nvidia_i386_gl_package() == "libnvidia-gl-610:i386"


def test_no_driver_version_reported_skips_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no driver version to match, the 32-bit libraries are skipped."""
    monkeypatch.setattr(subprocess, "run", _subprocess_stub(driver_returncode=1))
    assert steam._nvidia_i386_gl_package() is None


def test_a_raising_steam_install_is_a_warning_not_a_crash(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """`setup.system.run()` raises `InstallError` rather than returning a nonzero
    result, so this must be caught, not left to abort the whole installer."""

    class Architectures:
        stdout = "i386\n"

    def fake_run(argv: Sequence[str], **kwargs: object) -> Never:
        raise InstallError("no space left on device")

    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Architectures())
    monkeypatch.setattr(system, "run", fake_run)

    with caplog.at_level("WARNING"):
        assert steam.install_steam() is False

    assert steam.STEAM_PACKAGE in caplog.text


def test_install_gaming_runs_every_step_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """The switch's authorisation, a render surface, Steam, Sunshine, audio,
    then wiring Sunshine into the switch — in that order, because Sunshine's
    config names a unit that has to already be installable by the time it is
    written, and because Sunshine picks its capture device at startup, so the
    step that leaves it running has to come after the one that creates a sink
    for it to find."""
    order = []
    monkeypatch.setattr(system, "systemd_is_running", lambda: True)
    monkeypatch.setattr(install_node, "install_gaming_rule", lambda: order.append("rule"))
    monkeypatch.setattr(render, "install", lambda: order.append("render") or True)
    monkeypatch.setattr(install_node, "install_steam", lambda: order.append("steam") or True)
    monkeypatch.setattr(install_node, "install_sunshine", lambda: order.append("sunshine") or True)
    monkeypatch.setattr(install_node, "install_audio", lambda: order.append("audio") or True)
    monkeypatch.setattr(
        install_node,
        "configure_sunshine_prep_command",
        lambda: order.append("prep-cmd") or True,
    )
    monkeypatch.setattr(
        steam,
        "converge_steam_session",
        lambda *, start=False: order.append(f"steam-session start={start}") or True,
    )

    assert install_node.install_gaming() is True
    assert order == [
        "rule",
        "render",
        "steam",
        "sunshine",
        "audio",
        "prep-cmd",
        "steam-session start=True",
    ]


@pytest.fixture
def steam_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, list[list[str]]]:
    """A gaming account whose home is this test's own, and a record of every
    `systemctl --user` call made on its behalf."""
    real = pwd.getpwuid(os.getuid())
    account = pwd.struct_passwd(
        (real.pw_name, real.pw_passwd, real.pw_uid, real.pw_gid, "", str(tmp_path), "/bin/sh")
    )
    monkeypatch.setattr(steam, "gaming_user", lambda: real.pw_name)
    monkeypatch.setattr(sunshine, "gaming_user", lambda: real.pw_name)
    monkeypatch.setattr(audio, "gaming_user", lambda: real.pw_name)
    monkeypatch.setattr(pwd, "getpwnam", lambda name: account)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/games/{name}")
    calls: list[list[str]] = []

    class Ok:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(system, "run_as_account", lambda argv, *a, **k: calls.append(argv) or Ok())
    return tmp_path, calls


def test_steam_runs_in_big_picture_with_its_menus_on_the_cpu(
    steam_session: tuple[Path, Sequence[Sequence[str]]],
) -> None:
    """Big Picture drew a full-screen black window on a laptop with Intel
    graphics beside the NVIDIA card: Steam's browser picked the one with no
    screen. `-cef-disable-gpu` is what made it draw."""
    home, _ = steam_session

    steam.converge_steam_session()

    unit = (home / ".config/systemd/user" / STEAM_UNIT_NAME).read_text()
    assert f"ExecStart={steam.STEAM_BINARY} -gamepadui -cef-disable-gpu" in unit
    assert "WantedBy=default.target" in unit
    # The first-run answer is first on the PATH, or it answers nothing.
    assert f"Environment=PATH={home / steam.STEAM_ANSWER_DIR}:" in unit


def test_the_first_run_answer_says_yes_to_steam_and_nothing_else(
    steam_session: tuple[Path, Sequence[Sequence[str]]],
) -> None:
    """Run for real. It must accept the wrapper's "Steam installer" question -
    the wall that stopped Steam ever running on a machine nobody can click on -
    and must hand every other question to the real zenity."""
    import subprocess

    home, _ = steam_session
    steam.converge_steam_session()
    script = home / steam.STEAM_ANSWER_DIR / "zenity"

    accepted = subprocess.run(
        ["sh", str(script), "--question", "--title=Steam installer", "--ok-label=Install"],
        check=False,
    )
    assert accepted.returncode == 0
    assert "exec /usr/bin/zenity" in script.read_text()
    assert os.access(script, os.X_OK)


def test_a_deploy_enables_steam_and_never_restarts_it(
    steam_session: tuple[Path, Sequence[Sequence[str]]],
) -> None:
    """Restarting Steam ends whatever game it is running, and the gaming
    switch cannot say whether one is: the first real game here ran with it
    off. A deploy converges the unit for the next boot and touches nothing
    running."""
    _, calls = steam_session

    assert steam.converge_steam_session() is True

    verbs = [argv[2] for argv in calls]
    assert "enable" in verbs
    assert not any(v in ("start", "restart", "try-restart") for v in verbs)
    assert ["systemctl", "--user", "enable", STEAM_UNIT_NAME] in calls


def test_the_installer_starts_steam(steam_session: tuple[Path, Sequence[Sequence[str]]]) -> None:
    """The installer starts Steam."""
    _, calls = steam_session

    steam.converge_steam_session(start=True)

    assert ["systemctl", "--user", "enable", "--now", STEAM_UNIT_NAME] in calls


@pytest.mark.usefixtures("steam_session")
def test_an_unchanged_steam_unit_is_not_rewritten() -> None:
    """An unchanged Steam unit is not rewritten."""
    steam.converge_steam_session()

    assert steam.converge_steam_session() is False


def test_no_steam_means_no_steam_unit(
    steam_session: tuple[Path, Sequence[Sequence[str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without Steam, no unit is written for it."""
    home, calls = steam_session
    monkeypatch.setattr(shutil, "which", lambda name: None)

    assert steam.converge_steam_session() is False
    assert calls == []
    assert not (home / ".config").exists()


def test_steam_is_found_where_the_deployer_cannot_see_it(
    steam_session: tuple[Path, Sequence[Sequence[str]]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What happened on homebox-node-1: `/usr/games` is on neither a systemd
    service's PATH nor sudo's, so the deploy looked for `steam`, did not find
    it, and skipped the unit without a word on a machine where it was
    installed."""
    home, _ = steam_session
    wrapper = tmp_path / "games" / "steam"
    wrapper.parent.mkdir()
    wrapper.write_text("#!/bin/sh\n")
    monkeypatch.setattr(steam, "STEAM_BINARY", wrapper)
    monkeypatch.setattr(shutil, "which", lambda name: None)

    assert steam.converge_steam_session() is True

    unit = (home / ".config/systemd/user" / STEAM_UNIT_NAME).read_text()
    assert f"ExecStart={wrapper} -gamepadui -cef-disable-gpu" in unit
