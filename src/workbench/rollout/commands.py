"""Running git, uv and systemctl for a deploy, as the checkout's owner, and its answers."""

import logging
import pwd
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from workbench.config.paths import data_dir, ensure_data_dir, repo_root
from workbench.setup import system

logger = logging.getLogger(__name__)


#: Long enough for a cold `uv sync` that has to fetch the SDK's ~310MB bundled
#: binary over a home connection.
SYNC_TIMEOUT_SECONDS = 900
GIT_TIMEOUT_SECONDS = 300
RESTART_TIMEOUT_SECONDS = 120


@dataclass(frozen=True)
class Deployed:
    """The install moved to a new commit."""

    revision: str


@dataclass(frozen=True)
class AlreadyCurrent:
    """Nothing to do. The overwhelmingly common outcome."""

    revision: str


@dataclass(frozen=True)
class DeployFailed:
    """Named so the journal says which step, not just that something broke."""

    step: str
    message: str


type DeployResult = Deployed | AlreadyCurrent | DeployFailed


def repo_owner() -> pwd.struct_passwd:
    """The account that owns the checkout, and therefore owns its files."""
    return pwd.getpwuid(repo_root().stat().st_uid)


def owner_environment() -> dict[str, str]:
    """The environment a command sees when run as the checkout's owner.

    The installer owns the implementation, because it needs exactly the same
    thing and two copies of "become the service account" is two places for it
    to drift — one of which would then be creating root-owned files in a
    directory the service has to write.

    Returns
    -------
    dict[str, str]
        The environment.
    """
    return system.owner_environment()


def run_step(
    argv: Sequence[str], *, as_owner: bool, timeout: int
) -> subprocess.CompletedProcess[str]:
    """Run a command, dropping to the checkout's owner when asked.

    This process runs as root so it can restart the unit, but anything touching
    the repository or the database has to run as the owner. Doing git or uv
    work as root would leave root-owned files in `.git`, `.venv`, and the WAL
    beside the database — and the service, which runs unprivileged, could then
    no longer write its own data directory.

    The drop itself lives in `setup.system.service_run`, because the installer needs
    exactly the same thing and two copies of "become the service account" is
    two places for it to drift — one of which would then be creating root-owned
    files in a directory the service has to write.

    Parameters
    ----------
    argv : Sequence[str]
        The command.
    as_owner : bool
        Whether to run it as the checkout's owner.
    timeout : int
        How long to wait, in seconds.

    Returns
    -------
    subprocess.CompletedProcess[str]
        The finished command.
    """
    if as_owner:
        return system.service_run(argv, timeout=timeout)

    return subprocess.run(
        argv,
        cwd=repo_root(),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def fail_step(step: str, completed: subprocess.CompletedProcess[str]) -> DeployFailed:
    """A failed command, as the reason a deploy stopped.

    Parameters
    ----------
    step : str
        What was being done.
    completed : subprocess.CompletedProcess[str]
        The command that failed.

    Returns
    -------
    DeployFailed
        The reason.
    """
    detail = (completed.stderr or completed.stdout).strip()
    return DeployFailed(step, detail or f"exit status {completed.returncode}")


def uv() -> str | None:
    """Find uv, which lives in the owner's home rather than on root's PATH."""
    home = Path(repo_owner().pw_dir)
    candidate = home / ".local" / "bin" / "uv"
    if candidate.is_file():
        return str(candidate)
    return shutil.which("uv")


def python() -> Path:
    """The deployment's own interpreter."""
    return repo_root() / ".venv" / "bin" / "python"


def alembic() -> Path:
    """The deployment's own Alembic."""
    return repo_root() / ".venv" / "bin" / "alembic"


def current_revision() -> str:
    """The commit the checkout is on, shortened."""
    result = run_step(["git", "rev-parse", "--short", "HEAD"], as_owner=True, timeout=30)
    return result.stdout.strip() or "unknown"


def read_marker(name: str) -> str | None:
    """A revision this machine recorded reaching, or None if it never has.

    In `data/` because these describe this machine's install rather than the
    repository — per-instance, generated, and a clone onto another box must not
    inherit one.

    Parameters
    ----------
    name : str
        The marker's file name.

    Returns
    -------
    str | None
        The revision, or `None`.
    """
    try:
        return (data_dir() / name).read_text().strip() or None
    except OSError:
        return None


def write_marker(name: str, revision: str) -> None:
    """Write down that this machine reached a revision.

    Parameters
    ----------
    name : str
        The marker's file name.
    revision : str
        The commit.
    """
    try:
        ensure_data_dir()
        (data_dir() / name).write_text(f"{revision}\n")
    except OSError as error:
        # Not fatal, in either direction. Failing to record costs a repeated
        # restart or acceptance run on the next tick — wasteful rather than
        # wrong, and a deploy must never die on bookkeeping.
        logger.warning("Could not record %s: %s", name, error)
