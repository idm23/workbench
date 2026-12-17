"""Steam: the package, its session unit and the dialogs it would wait on."""

import os
import pwd
import shutil
import subprocess
from pathlib import Path

from workbench.config.machine import gaming_user
from workbench.config.service import STEAM_UNIT_NAME
from workbench.setup import system
from workbench.setup.system import InstallError, info, step, warn

#: Ubuntu's own metapackage, which pulls in the i386 runtime Steam itself still
#: needs. Installing the actual client rather than reimplementing a launcher is
#: the same call already made for Ollama: the vendor's own package knows things
#: about its own dependencies that a hand-rolled unpack would get wrong.
STEAM_PACKAGE = "steam-installer"
#: Where that package puts the `steam` command. Asked by path, never by
#: `shutil.which`: `/usr/games` is on a login shell's PATH and on neither a
#: systemd service's default PATH nor sudo's `secure_path`, so the deployer and
#: the installer - the only two callers - both concluded Steam was missing on a
#: machine it was installed on, and skipped its unit without a word.
STEAM_BINARY = Path("/usr/games/steam")


def steam_installed() -> bool:
    """Whether Steam is on this machine."""
    return STEAM_BINARY.exists() or shutil.which("steam") is not None


def _nvidia_i386_gl_package() -> str | None:
    """The i386 package Steam actually needs to match this machine's driver.

    `dpkg --add-architecture i386` enables the architecture but does not pull
    in the 32-bit counterpart of a driver already installed in 64-bit, and
    Steam needs that counterpart to render anything hardware accelerated —
    without it, `apt-get install steam-installer` blocks on an interactive
    debconf prompt, which an unattended install must never hit.

    A first guess here, `nvidia-driver-libs:i386`, was never a real package —
    Ubuntu versions this per driver series instead: `libnvidia-gl-<series>`,
    where `<series>` is `nvidia-smi`'s own driver version up to its first dot
    (`595.91.07` -> `595`), the same series already installed in 64-bit.
    `None` when there is no driver at all to match, which the caller already
    checks for before ever reaching this.
    """
    probe = subprocess.run(
        ["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0 or not probe.stdout.strip():
        return None
    series = probe.stdout.strip().split(".")[0]
    return f"libnvidia-gl-{series}:i386"


def install_steam() -> bool:
    """Put Steam on the machine.

    `dpkg --add-architecture i386` and enabling `multiverse` are real, standing
    changes to the package universe — not scoped to a venv or an account. Done
    only here, inside `is_gaming_node()`, and logged rather than silent: this
    is not something every node pays for, only ones that asked to play.
    """
    if steam_installed():
        info("Steam already installed")
        return True

    architectures = subprocess.run(
        ["dpkg", "--print-foreign-architectures"], capture_output=True, text=True, check=False
    ).stdout.split()
    if "i386" not in architectures:
        info("enabling the i386 architecture for Steam")
        system.run(["dpkg", "--add-architecture", "i386"], privileged=True)
        system.run(["apt-get", "update"], privileged=True)

    if shutil.which("nvidia-smi") is not None:
        package = _nvidia_i386_gl_package()
        if package is None:
            warn("nvidia-smi did not report a driver version; skipped the i386 GL libs.")
        else:
            step(f"Installing {package}")
            try:
                system.run(["apt-get", "install", "-y", package], privileged=True, stream=True)
            except InstallError as error:
                # Best-effort: Steam's own postinst will ask for whatever it
                # actually needs if this guess was somehow still wrong.
                warn(f"could not install {package}: {error}")

    step(f"Installing {STEAM_PACKAGE}")
    try:
        result = system.run(
            ["apt-get", "install", "-y", STEAM_PACKAGE], privileged=True, stream=True
        )
    except InstallError as error:
        warn(f"could not install {STEAM_PACKAGE}: {error}")
        return False
    if result.returncode != 0:
        warn(f"could not install {STEAM_PACKAGE}.")
        return False
    return True


#: Steam as a unit of the gaming account's own, because nothing else started
#: it. A gaming node installed Steam and then never once ran it, so the first
#: person to open a stream found no Steam at all - and running it by hand found
#: the two things below, neither of which any page reported.

#: Big Picture, because the only screen a gaming node has is a television and
#: the only input is a controller. `-cef-disable-gpu` because Big Picture on
#: this project's node drew a full-screen window of solid black: the laptop has
#: Intel graphics with no screen attached beside the NVIDIA card the render
#: surface runs on, and Steam's embedded browser drew with the wrong one.
#: Drawing its menus on the CPU is invisible at a menu's workload, and games
#: are separate processes that still get the NVIDIA card.
STEAM_ARGS = ("-gamepadui", "-cef-disable-gpu")
#: Where the first-run answer lives, under the gaming account's home.
STEAM_ANSWER_DIR = Path(".local/lib/workbench/steam-first-run")
#: Ubuntu's `steam` wrapper asks one question before Steam exists at all - a
#: zenity "Install / Cancel" dialog acknowledging that Steam is proprietary -
#: and has no flag to skip it. On a machine with no screen that dialog is not a
#: step, it is a wall: Steam never ran, and nothing said why. So the unit puts
#: this first on its PATH. It answers exactly that question, by its title, and
#: hands every other zenity call to the real one - a node that asked to play
#: has already said yes to Steam, and nothing else should be answered for it.
STEAM_ANSWER_SCRIPT = """\
#!/bin/sh
# Written by Workbench's node installer. Answers the Steam wrapper's first-run
# acceptance on a machine nobody can click on; everything else goes to zenity.
case "$*" in
  *"--title=Steam installer"*) exit 0 ;;
esac
exec /usr/bin/zenity "$@"
"""


def _steam_unit(account: pwd.struct_passwd) -> str:
    answers = Path(account.pw_dir) / STEAM_ANSWER_DIR
    return f"""\
# Rendered by install.sh — do not edit; re-run the installer instead.
[Unit]
Description=Workbench: Steam in Big Picture, on the render surface

[Service]
Type=simple
# DISPLAY comes from environment.d, written by the render backend.
Environment=PATH={answers}:/usr/local/bin:/usr/bin:/bin:/usr/games
ExecStart={STEAM_BINARY} {" ".join(STEAM_ARGS)}
# on-failure: quitting Steam from its own menu exits cleanly and is a choice.
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
"""


def _write_owned(target: Path, content: str, account: pwd.struct_passwd, mode: int) -> bool:
    """Write a file under an account's home, as that account's. Returns whether it changed."""
    if target.is_file() and target.read_text() == content:
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    target.chmod(mode)
    path = target
    home = Path(account.pw_dir)
    while path != home and home in path.parents:
        os.chown(path, account.pw_uid, account.pw_gid)
        path = path.parent
    return True


def converge_steam_session(*, start: bool = False) -> bool:
    """Keep the gaming account's Steam unit as the repo says. Returns whether it changed.

    Called by the installer with `start=True`, and by every deploy tick without:
    a deploy rewrites and enables the unit so the next boot runs the right
    thing, and never restarts it. Restarting Steam ends whatever game it is
    running, and the gaming switch cannot be trusted to say whether one is -
    a resumed Sunshine session never fires its prep command, and the first real
    stream here ran a game with the switch off.

    Parameters
    ----------
    start : bool, default False
        Whether to start it now as well.

    Returns
    -------
    bool
        Whether it changed.
    """
    player = gaming_user()
    if not player or not steam_installed():
        return False
    try:
        account = pwd.getpwnam(player)
    except KeyError:
        warn(f"'{player}' is not a real account; Steam's unit was not written.")
        return False

    home = Path(account.pw_dir)
    answered = _write_owned(home / STEAM_ANSWER_DIR / "zenity", STEAM_ANSWER_SCRIPT, account, 0o755)
    unit = home / ".config/systemd/user" / STEAM_UNIT_NAME
    changed = _write_owned(unit, _steam_unit(account), account, 0o644) or answered
    if changed:
        info(f"wrote {unit}")

    env = {"XDG_RUNTIME_DIR": f"/run/user/{account.pw_uid}"}
    system.run_as_account(["systemctl", "--user", "daemon-reload"], account, extra_env=env)
    verb = ["enable", "--now"] if start else ["enable"]
    result = system.run_as_account(
        ["systemctl", "--user", *verb, STEAM_UNIT_NAME], account, extra_env=env
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        warn(f"could not enable {STEAM_UNIT_NAME} for '{player}': {detail}")
    elif start and changed:
        system.run_as_account(
            ["systemctl", "--user", "try-restart", STEAM_UNIT_NAME], account, extra_env=env
        )
    return changed
