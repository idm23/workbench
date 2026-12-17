"""Everything both installs are made of: an account, a deployment, units.

There are two entry points, not one — `install_core` for the machine that runs
Workbench, `install_node` for a machine that lends it a GPU — and this module
is what they share. It has no `main()` of its own on purpose: a single
installer with a role flag threaded through it was the alternative, and the
half a reader has to hold in their head while reading the other half is
exactly what that costs.

Run via ./install.sh, which installs uv, picks the entry point from `--role`,
and hands off. Written in Python rather than shell so that it can import
workbench.config — the port and database path come from the same place the
running app reads them, rather than being repeated in a second language where
they can drift.

Idempotent: every step checks before acting, so re-running is a no-op.

**Nothing here imports anything but the standard library, and that is load
bearing.** This module runs before a virtualenv exists, because one of the
first things it may decide is that this checkout is not where the deployment
belongs — and building a ~310MB environment in a directory it is about to
abandon is the one cost worth going out of the way to avoid. `install.sh`
therefore starts it with `uv run --no-project`, and the environment is built
later, at the deployment, by the account that will own it.

**Two identities, and the distinction is the whole design.** The install runs
as root, because it creates an account and writes to /etc. Everything touching
the checkout, the virtualenv, the database, or the service account's home runs
as *that account*, through `service_run`. Doing any of it as root would leave
root-owned files that the unprivileged service could no longer write — a
failure that arrives later, as a service that starts and then cannot save
anything.
"""

import logging
import os
import pwd
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from workbench.config.paths import repo_root
from workbench.logs import BOLD, YELLOW, paint

logger = logging.getLogger(__name__)


SYSTEMD_DIR = Path("/etc/systemd/system")
#: Secrets and machine-wide settings, read by every unit that spends one.
ENV_FILE = Path("/etc/workbench/env")


def step(message: str) -> None:
    """Announce the next step.

    Parameters
    ----------
    message : str
        What to say.
    """
    logger.info("\n%s", paint(BOLD, f"==> {message}"))


def info(message: str) -> None:
    """Say something about the step in hand.

    Parameters
    ----------
    message : str
        What to say.
    """
    logger.info("    %s", message)


def warn(message: str) -> None:
    """Say that something needs attention but does not stop the install.

    Parameters
    ----------
    message : str
        What to say.
    """
    logger.warning("    %s %s", paint(YELLOW, "warning:"), message)


class InstallError(Exception):
    """Something went wrong that the user needs to act on."""


def run(
    argv: Sequence[str], *, privileged: bool = False, stream: bool = False
) -> subprocess.CompletedProcess[str]:
    """Run a command, escalating with sudo only when asked and only if needed.

    `stream` lets a slow command narrate. Output is captured by default so that
    a failure can be folded into an `InstallError`, but a five-minute download
    behind a captured pipe looks exactly like a hang.

    Parameters
    ----------
    argv : Sequence[str]
        The command.
    privileged : bool, default False
        Whether it needs root.
    stream : bool, default False
        Whether its output goes straight to the console.

    Returns
    -------
    subprocess.CompletedProcess[str]
        The finished command.
    """
    if privileged and os.geteuid() != 0:
        if shutil.which("sudo") is None:
            raise InstallError(f"need root to run {' '.join(argv)}, and sudo is not installed")
        argv = ["sudo", *argv]

    result = subprocess.run(argv, capture_output=not stream, text=True)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise InstallError(f"`{' '.join(argv)}` failed:\n       {detail}")
    return result


def account_environment(account: pwd.struct_passwd) -> dict[str, str]:
    """The environment a command should see when run as the given account.

    Dropping privileges with setuid does not change the environment the way a
    login would, so HOME would still point at root's. That matters: uv resolves
    its cache from HOME, git looks there for user configuration, and under a
    subscription the agent's credential lives there — so a wrong HOME is not an
    inconvenience, it is the install writing another account's files.

    Parameters
    ----------
    account : pwd.struct_passwd
        The account the deployment runs as.

    Returns
    -------
    dict[str, str]
        The environment.
    """
    return {
        **os.environ,
        "HOME": account.pw_dir,
        "USER": account.pw_name,
        "LOGNAME": account.pw_name,
    }


def owner_environment() -> dict[str, str]:
    """`account_environment`, for the account that owns the checkout."""
    return account_environment(service_passwd())


def run_as_account(
    argv: Sequence[str],
    account: pwd.struct_passwd,
    *,
    timeout: int | None = None,
    stream: bool = False,
    extra_env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a command as a given, named account — any account, not only the one
    that owns the checkout.

    `service_run` below is this, pinned to the service account, and stays the
    right call for anything touching the checkout, the virtualenv, the
    database, or that account's home. This more general form exists for the
    gaming user: Steam and Sunshine have to run as the *human* who plays, a
    different account entirely, and root cannot toggle another account's
    `systemctl --user` units without first becoming that account for the call.

    `extra_env` is layered over the account's own environment rather than
    replacing it — `systemctl --user` needs `XDG_RUNTIME_DIR` pointed at that
    account's user-manager socket, which setuid alone does not provide the way
    an actual login's `pam_systemd` would, and that is the only caller that
    needs anything beyond the account's ordinary environment.

    Uses subprocess's own `user=` rather than shelling out to `runuser`. Both
    end up calling setuid, but runuser opens a PAM session to get there and PAM
    logs every one — three lines per command into the journal that is the only
    place a bad deploy explains itself. This also spawns one process, not two.

    Returns the result rather than raising, because the deployer shares this
    and reports failures into the journal instead of dying on them.

    Parameters
    ----------
    argv : Sequence[str]
        The command.
    account : pwd.struct_passwd
        The account the deployment runs as.
    timeout : int | None, default None
        How long to wait, in seconds.
    stream : bool, default False
        Whether its output goes straight to the console.
    extra_env : Mapping[str, str] | None, default None
        Variables to add to the account's own.

    Returns
    -------
    subprocess.CompletedProcess[str]
        The finished command.
    """
    privileged_kwargs = {}
    if os.geteuid() == 0:
        privileged_kwargs = {
            "user": account.pw_uid,
            "group": account.pw_gid,
            # Supplementary groups are not inherited across setuid, and leaving
            # root's would hand the child more access than the account has.
            "extra_groups": [],
            "env": {**account_environment(account), **(extra_env or {})},
        }

    return subprocess.run(
        argv,
        cwd=repo_root(),
        capture_output=not stream,
        text=True,
        timeout=timeout,
        check=False,
        **privileged_kwargs,
    )


def restart_user_manager(account: pwd.struct_passwd) -> None:
    """Restart `account`'s `systemd --user` instance.

    Found the hard way: a process does not pick up a supplementary group
    added by `usermod`, or an `environment.d` file added after it started —
    both are read once, at startup. `user@<uid>.service` was already running
    (via `loginctl enable-linger`, from an earlier install) before either
    change reached this account tonight, so the group and the `DISPLAY` it
    needed were both silently stale until this ran by hand. A fresh install
    has no such staleness to fix, so this is only worth calling when
    something the manager reads at startup actually changed.

    Parameters
    ----------
    account : pwd.struct_passwd
        The account the deployment runs as.
    """
    run(["systemctl", "restart", f"user@{account.pw_uid}.service"], privileged=True)
    info(f"restarted user@{account.pw_uid}.service so it sees what just changed")


def service_run(
    argv: Sequence[str],
    *,
    timeout: int | None = None,
    stream: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run a command as the account that owns the checkout.

    The install runs as root so it can create an account and write to /etc.
    Anything touching the checkout, the virtualenv, the database, or that
    account's home has to run as the account instead: root-owned files there
    are ones the unprivileged service can no longer write, and that failure
    arrives later, as a service which starts and then cannot save anything.

    A thin wrapper over `run_as_account`, pinned to `service_passwd()` — every
    existing caller keeps meaning exactly what it always did.

    Parameters
    ----------
    argv : Sequence[str]
        The command.
    timeout : int | None, default None
        How long to wait, in seconds.
    stream : bool, default False
        Whether its output goes straight to the console.

    Returns
    -------
    subprocess.CompletedProcess[str]
        The finished command.
    """
    return run_as_account(argv, service_passwd(), timeout=timeout, stream=stream)


def service_run_or_fail(argv: Sequence[str], what: str, *, stream: bool = False) -> None:
    """`service_run`, but for the installer, which does raise.

    Parameters
    ----------
    argv : Sequence[str]
        The command.
    what : str
        What it was for, if it fails.
    stream : bool, default False
        Whether its output goes straight to the console.
    """
    result = service_run(argv, stream=stream)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise InstallError(f"{what} failed:\n       {detail}")


def service_passwd() -> pwd.struct_passwd:
    """The passwd entry of whoever owns the checkout.

    Derived from the repo's owner rather than from `os.geteuid()`, because this
    is also called by the automatic deployer, which runs as root in order to
    restart the unit. Reading the effective uid there would silently re-render
    the unit with `User=root` and hand an agent a root shell on the next
    deploy. The checkout's owner is the same answer in the interactive case and
    the right one in both.
    """
    return pwd.getpwuid(repo_root().stat().st_uid)


def service_user() -> str:
    """Who the service runs as."""
    return service_passwd().pw_name


def service_home() -> Path:
    """The service user's home directory.

    Rendered into the unit rather than left to systemd's `%h`, which resolves
    to the home of the *manager* — `/root` for a system service — no matter
    what `User=` says. Under an agent workload that would point the credential
    path at root's home, where the service cannot read it.
    """
    return Path(service_passwd().pw_dir)


def agent_state_dir() -> Path:
    """Where a backend keeps credentials and session transcripts.

    The subscription credential lives here rather than in `/etc/workbench/env`,
    which is what "runs bill a subscription" concretely means on disk: the home
    directory of the user the unit runs as is the thing that decides who pays.

    It has to be writable, not merely readable, and that is easy to get wrong
    because it fails *late* — an OAuth token is refreshed periodically, so a
    read-only path works for days and then stops. Both this directory and the
    `ReadWritePaths` entry in the unit exist for that one reason.
    """
    return service_home() / ".claude"


def venv_bin(name: str) -> Path:
    """A program inside the deployment's virtualenv.

    Parameters
    ----------
    name : str
        The program.

    Returns
    -------
    Path
        Its path.
    """
    return repo_root() / ".venv" / "bin" / name


def uv_binary() -> str:
    """Where uv is, surviving the escalation that loses it.

    sudo resets PATH to `secure_path`, and uv installs itself into the invoking
    user's home — so by the time this runs as root, `which uv` finds nothing.
    `become_root` therefore resolves it beforehand and forwards it.
    """
    forwarded = os.environ.get("WORKBENCH_UV", "").strip()
    if forwarded and Path(forwarded).is_file():
        return forwarded

    found = shutil.which("uv")
    if found is None:
        raise InstallError("uv is not on PATH; run ./install.sh rather than this module")
    return found


def systemd_is_running() -> bool:
    """Whether this machine is running systemd."""
    return shutil.which("systemctl") is not None and Path("/run/systemd/system").is_dir()


def write_privileged(target: Path, content: str, *, staged_as: str) -> None:
    """Write a file under /etc, whichever identity this is running as.

    As root — which is the normal path now — the write is direct. Otherwise it
    goes through `data/` and a privileged `cp`, so an unprivileged caller never
    needs write access to /etc. The indirection is kept rather than deleted
    because the deployer is not the only caller, and a re-run by hand from a
    checkout that has not been relocated is still a supported thing to do.

    Parameters
    ----------
    target : Path
        The file.
    content : str
        What to put in it.
    staged_as : str
        What to call the copy made on the way.
    """
    if os.geteuid() == 0:
        target.write_text(content)
        return

    staged = repo_root() / "data" / staged_as
    staged.write_text(content)
    try:
        run(["cp", str(staged), str(target)], privileged=True)
    finally:
        staged.unlink(missing_ok=True)
