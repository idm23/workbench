"""What is already true of this machine: packages, groups and lingering."""

import subprocess

from workbench.setup import system
from workbench.setup.system import info


def package_installed(name: str) -> bool:
    """Whether apt considers `name` installed.

    `dpkg-query` rather than `shutil.which`, because two of these packages
    (`pipewire-pulse`, `wireplumber`) are asked for by what they provide to
    other services rather than by a command anyone runs, and a `which` probe
    for them is a guess at a binary name.

    Parameters
    ----------
    name : str
        The package.

    Returns
    -------
    bool
        Whether it is.
    """
    probe = subprocess.run(
        ["dpkg-query", "-W", "-f=${Status}", name],
        capture_output=True,
        text=True,
        check=False,
    )
    return probe.returncode == 0 and "install ok installed" in probe.stdout


def in_group(player: str, group: str) -> bool:
    """Whether a person is in a group.

    Parameters
    ----------
    player : str
        The person who plays on this node.
    group : str
        The group.

    Returns
    -------
    bool
        Whether they are.
    """
    probe = subprocess.run(["id", "-nG", player], capture_output=True, text=True, check=False)
    return group in probe.stdout.split()


def _linger_enabled(player: str) -> bool:
    probe = subprocess.run(
        ["loginctl", "show-user", player, "--property=Linger", "--value"],
        capture_output=True,
        text=True,
        check=False,
    )
    return probe.stdout.strip() == "yes"


def ensure_linger(player: str) -> None:
    """Let `player`'s `systemd --user` instance run with nobody logged in.

    Sunshine is a real `--user` unit (unlike the render surface, which moved
    to a system unit for reasons that have nothing to do with this one): its
    manager has to exist before anyone has ever logged in as this account, and
    linger is the only thing that makes systemd start it anyway.

    Parameters
    ----------
    player : str
        The person who plays on this node.
    """
    if _linger_enabled(player):
        return
    system.run(["loginctl", "enable-linger", player], privileged=True)
    info(f"enabled linger for '{player}', so Sunshine's session survives nobody logging in")
