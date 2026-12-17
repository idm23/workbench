"""Checks of the deployment itself: its account, its directories and its disk."""

import grp
import json
import os
import pwd
from collections.abc import Iterator
from pathlib import Path
from typing import TypedDict

from workbench.config.paths import repo_root
from workbench.config.service import deployment_root, service_account
from workbench.health import probes
from workbench.health.records import Check, CheckState

#: Groups that would give the service account root by another name. The whole
#: security claim of a dedicated account is that it has no sudo.
PRIVILEGED_GROUPS = ("sudo", "admin", "wheel", "root")


# --- The checks ---------------------------------------------------------------


def check_deployment() -> Check:
    """Whether this checkout is the deployment, owned by the service account.

    Not a failure on a laptop: a developer's checkout is not a deployment and
    never will be. But on the machine that serves it, an owner that is not the
    service account means the units are running as a person.
    """
    title = "The deployment is owned by its own account"
    expected = service_account()
    owner = pwd.getpwuid(repo_root().stat().st_uid).pw_name

    if repo_root() != deployment_root():
        return Check(
            key="deployment",
            title=title,
            state=CheckState.WARN,
            detail=(
                f"Running from {repo_root()}, which is not the deployment at "
                f"{deployment_root()}. Units rendered from here would run as {owner!r}."
            ),
            fix="./install.sh",
        )

    if owner != expected:
        return Check(
            key="deployment",
            title=title,
            state=CheckState.FAIL,
            detail=f"{deployment_root()} is owned by {owner!r}, not by {expected!r}.",
            fix="sudo ./install.sh",
        )

    privileged = sorted(
        group.gr_name
        for group in grp.getgrall()
        if group.gr_name in PRIVILEGED_GROUPS and expected in group.gr_mem
    )
    if privileged:
        return Check(
            key="deployment",
            title=title,
            state=CheckState.FAIL,
            detail=(
                f"{expected!r} is in {', '.join(privileged)}. The account exists to bound what "
                "an agent's shell commands can reach, and membership of any of those undoes it."
            ),
            fix=f"sudo deluser {expected} {privileged[0]}",
        )

    return Check(
        key="deployment",
        title=title,
        state=CheckState.OK,
        detail=f"{deployment_root()} is owned by {expected!r}, which has no sudo.",
    )


def check_home_directory() -> Check:
    """Whether `$HOME` agrees with the account this process runs as.

    Load-bearing rather than pedantic: the backend's credential and its session
    transcripts are found through `$HOME`, so a mismatch makes every answer
    below this one describe some other account. It is also easy to cause —
    `sudo -u workbench` keeps the caller's `$HOME`, while `sudo -iu workbench`
    does not.
    """
    account = probes.running_account()
    title = "$HOME belongs to the account running this"
    home = os.environ.get("HOME")

    if home is None:
        return Check(
            key="home-directory",
            title=title,
            state=CheckState.WARN,
            detail=f"$HOME is unset; {account.pw_dir} would be used.",
            fix=f"sudo -iu {account.pw_name} ...",
        )

    if Path(home) != Path(account.pw_dir):
        return Check(
            key="home-directory",
            title=title,
            state=CheckState.FAIL,
            detail=(
                f"$HOME is {home}, but this runs as {account.pw_name!r} whose home is "
                f"{account.pw_dir}. Everything below would describe the wrong account."
            ),
            fix=f"sudo -iu {account.pw_name} ...",
        )

    return Check(
        key="home-directory",
        title=title,
        state=CheckState.OK,
        detail=f"{account.pw_name!r} at {account.pw_dir}.",
    )


def check_agent_state() -> Check:
    """Whether the backend can write the things it has to write.

    This is the failure that arrives late and reads as unrelated. An OAuth
    token is refreshed periodically, so a home the agent can read but not write
    works for days and then stops. `ProtectSystem=strict` makes the whole
    filesystem read-only except an explicit allowlist, so each of these needs a
    `ReadWritePaths` entry in the unit — and `.claude.json` sits *beside* the
    `.claude` directory rather than inside it, which is exactly the sort of
    thing an allowlist misses.
    """
    home = Path(probes.running_account().pw_dir)
    title = "The agent can write its credential and its transcripts"
    unwritable = [
        path
        for path in (home / ".claude", home / ".claude.json", home / ".ssh")
        if not writable(path)
    ]

    if unwritable:
        return Check(
            key="agent-state",
            title=title,
            state=CheckState.FAIL,
            detail=(
                f"Not writable: {', '.join(str(path) for path in unwritable)}. A refreshed token "
                "that cannot be saved works until the old one expires, then stops."
            ),
            fix="sudo ./install.sh",
        )

    return Check(
        key="agent-state",
        title=title,
        state=CheckState.OK,
        detail=f"{home}/.claude, .claude.json and .ssh are writable.",
    )


def writable(path: Path) -> bool:
    """Whether this process could write `path`, creating it if absent.

    A missing file is writable if its directory is, which is the case that
    matters: `.claude.json` does not exist until the first login.

    Parameters
    ----------
    path : Path
        The path.

    Returns
    -------
    bool
        Whether it could.
    """
    if path.exists():
        return os.access(path, os.W_OK)
    return path.parent.is_dir() and os.access(path.parent, os.W_OK)


#: Every check, in the order a person reads them: what this machine is, then
#: whether the agent can work, then whether the outside world can be reached.
#: How much disk may sit unallocated beneath `/` before it is worth a line.
#: Enough to ignore the few gigabytes an installer rounds away, far below what
#: Ubuntu Server's default leaves: it gives the root volume 100 GB and holds
#: the rest back, which on a 1 TB node was 850 GB that Steam reported as
#: "46 GB free" and that nothing anywhere mentioned.
UNALLOCATED_WARN_BYTES = 20 * 1024**3


class _BlockDevice(TypedDict, total=False):
    """One device in `lsblk --json --bytes`'s tree; only the fields read here."""

    name: str
    path: str | None
    type: str
    size: int | str | None
    mountpoint: str | None
    children: list[_BlockDevice]


class _BlockDevices(TypedDict, total=False):
    blockdevices: list[_BlockDevice]


def _unallocated_beneath_root(tree: _BlockDevices) -> tuple[str, int, int] | None:
    """(root volume, its partition's size, bytes no volume uses), or None.

    None when `/` is not a logical volume, which is the common answer on a
    plain partition and never a problem. Read from `lsblk`'s tree rather than
    `vgs`, because `vgs` needs root and the doctor usually is not.
    """

    def walk(node: _BlockDevice) -> Iterator[tuple[_BlockDevice, _BlockDevice]]:
        for child in node.get("children", []):
            yield node, child
            yield from walk(child)

    for device in tree.get("blockdevices", []):
        for parent, child in walk(device):
            if child.get("mountpoint") == "/" and child.get("type") == "lvm":
                used = sum(
                    int(c.get("size") or 0)
                    for c in parent.get("children", [])
                    if c.get("type") == "lvm"
                )
                size = int(parent.get("size") or 0)
                return child.get("path") or child.get("name", ""), size, max(0, size - used)
    return None


def check_disk_allocated() -> Check:
    """Whether `/` was given the disk it sits on.

    Reported rather than fixed, like the GPU driver: growing a filesystem is
    safe online but cannot be undone for ext4, so it is a decision with the
    exact command attached rather than something a deploy tick does.
    """
    key = "disk-allocated"
    title = "The root filesystem has the disk"

    probe = probes.run_probe(["lsblk", "-b", "-J", "-o", "NAME,PATH,SIZE,TYPE,MOUNTPOINT"])
    try:
        tree = json.loads(probe.stdout) if probe is not None and probe.returncode == 0 else None
    except ValueError:
        tree = None
    if tree is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="lsblk could not describe the disks here.",
        )

    found = _unallocated_beneath_root(tree)
    if found is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.OK,
            detail="/ is not on LVM; nothing is held back.",
        )
    volume, size, unallocated = found
    if unallocated < UNALLOCATED_WARN_BYTES:
        return Check(
            key=key,
            title=title,
            state=CheckState.OK,
            detail=f"{volume} uses its {size / 1024**3:.0f} GB partition.",
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.WARN,
        detail=(
            f"{unallocated / 1024**3:.0f} GB of a {size / 1024**3:.0f} GB partition is "
            f"unallocated beneath /, so it is unusable until {volume} is grown."
        ),
        fix=f"sudo lvextend -r -l +100%FREE {volume}",
    )
