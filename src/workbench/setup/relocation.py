"""Moving the deployment out of a person's home and building its environment."""

import os
import pwd
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from workbench.config.paths import repo_root
from workbench.config.service import deploy_unit_name, deployment_root, service_name
from workbench.setup import system
from workbench.setup.system import info, service_run_or_fail, step, uv_binary

#: Never copied into a deployment. `.venv` bakes absolute paths into its
#: scripts, so a copied one would point back at the checkout it came from;
#: the caches are build products the new location makes for itself.
RELOCATION_SKIPS = frozenset(
    {".venv", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"}
)


def _is_database(name: str) -> bool:
    """A SQLite database or one of its sidecars."""
    return name.endswith(".db") or ".db-" in name


def _relocation_ignore(source: Path) -> Callable[[str, list[str]], set[str]]:
    """What `copytree` skips, beyond the build products above.

    `data/worktrees` is disposable by design and its git metadata names the old
    path, so copying it would carry a broken reference into the new tree. The
    databases are skipped here and copied separately, because a live database
    in WAL mode cannot safely be copied as a file.
    """

    def ignore(directory: str, names: Sequence[str]) -> set[str]:
        skipped = {name for name in names if name in RELOCATION_SKIPS}
        if Path(directory).resolve() == (source / "data").resolve():
            skipped.add("worktrees")
            skipped.update(name for name in names if _is_database(name))
        return skipped

    return ignore


def copy_database(source: Path, target: Path) -> None:
    """Copy a SQLite database through its own backup API, never as a file.

    The database being copied is usually live and in WAL mode, which means
    committed data is split between the file and its write-ahead log. `cp`
    produces something either stale or torn; this is the only way to get a
    consistent snapshot of a database another process has open.

    Parameters
    ----------
    source : Path
        The database.
    target : Path
        Where the copy goes.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    origin = sqlite3.connect(source)
    copy = sqlite3.connect(target)
    try:
        origin.backup(copy)
    finally:
        copy.close()
        origin.close()


def _chown_tree(root: Path, account: pwd.struct_passwd) -> None:
    os.chown(root, account.pw_uid, account.pw_gid)
    for path in root.rglob("*"):
        os.chown(path, account.pw_uid, account.pw_gid, follow_symlinks=False)


def needs_relocation() -> bool:
    """Whether this checkout is somewhere other than where the deployment lives."""
    return repo_root() != deployment_root()


def relocate(account: pwd.struct_passwd) -> Path:
    """Copy this checkout to where the deployment lives, owned by the account.

    **Copies rather than moves, and that is deliberate.** The checkout someone
    cloned is left exactly as it was, so this needs no confirmation, breaks
    nothing if it goes wrong, and leaves the pre-existing database sitting
    there as a free point-in-time backup. Rolling back is re-running the old
    checkout's installer with WORKBENCH_DEPLOYMENT_ROOT pointing at itself.

    A deployment that is already there and already owned by the account is left
    alone and handed off to, which is what makes re-running the *abandoned*
    checkout's `install.sh` harmless rather than destructive.

    Parameters
    ----------
    account : pwd.struct_passwd
        The account the deployment runs as.

    Returns
    -------
    Path
        The deployment's checkout.
    """
    source = repo_root()
    target = deployment_root()

    # Recognised by `pyproject.toml`, which is exactly what `repo_root()` keys
    # on — so "already a deployment" means the same thing here as it does to
    # every other path in the codebase. Keying on `.git` instead looked
    # equivalent and was not: a tree delivered by anything other than a clone
    # has no `.git`, the guard silently never fires, and the install copies a
    # stale checkout over the live deployment. Found by the container harness,
    # which delivers exactly such a tree.
    if (target / "pyproject.toml").is_file() and target.stat().st_uid == account.pw_uid:
        info(f"deployment already exists at {target}")
        return target

    # Stopped first, so nothing is writing the database while it is copied.
    # Best effort: on a first install there is nothing to stop.
    if system.systemd_is_running():
        for unit in (f"{service_name()}.service", f"{deploy_unit_name()}.timer"):
            subprocess.run(["systemctl", "stop", unit], capture_output=True, text=True)

    info(f"copying {source} to {target}")
    shutil.copytree(source, target, ignore=_relocation_ignore(source), dirs_exist_ok=True)

    for database in sorted((source / "data").glob("*.db")):
        copy_database(database, target / "data" / database.name)
        info(f"copied {database.name} through SQLite's backup API")

    (target / "data").mkdir(parents=True, exist_ok=True)
    _chown_tree(target, account)
    info(f"{target} now belongs to {account.pw_name}")

    _forget_stale_worktrees(target, source)
    return target


def _forget_stale_worktrees(target: Path, source: Path) -> None:
    """Drop worktree paths that point back at the checkout we came from.

    Worktrees are disposable by design and were not copied, so the rows naming
    them are now pointing at directories outside the deployment which the
    service account cannot write. Clearing the path means the next run makes a
    fresh worktree; the branch is untouched, so no work is lost.

    Done here rather than in a migration because it is a property of *this
    machine's* relocation, not of the schema — the same database restored onto
    another instance would need different paths, or none.
    """
    database = target / "data" / "workbench.db"
    if not database.is_file():
        return

    connection = sqlite3.connect(database)
    try:
        cleared = connection.execute(
            "UPDATE tasks SET worktree_path = NULL WHERE worktree_path LIKE ?",
            (f"{source}%",),
        ).rowcount
        connection.commit()
    finally:
        connection.close()

    if cleared:
        info(f"cleared {cleared} worktree path(s) that pointed at {source}")


def hand_off_to(target: Path, entry: str) -> None:
    """Re-exec the installer from the deployment, and never come back.

    `repo_root()` is derived from this module's own location, so simply
    changing directory would leave every later step operating on the checkout
    we just left. The code at the new path is byte-identical, but it is the
    code that belongs to the deployment, and running it is what makes every
    path below resolve there.

    Parameters
    ----------
    target : Path
        The deployment's checkout.
    entry : str
        The script to run again as root.
    """
    environment = {
        **os.environ,
        "PYTHONPATH": str(target / "src"),
        # A loop guard. If the copy silently landed somewhere else, this stops
        # the second pass from relocating again, and again.
        "WORKBENCH_RELOCATED": "1",
    }
    step(f"Continuing the install at {target}")
    os.chdir(target)
    # Same module that got us here, for the same reason `become_root` takes
    # one: a node that relocated and came back as a head would install the
    # wrong units on the machine it had just moved to.
    argv = [sys.executable, "-m", entry, *sys.argv[1:]]
    os.execve(sys.executable, argv, environment)


def ensure_uv_for_owner(account: pwd.struct_passwd) -> Path:
    """Put uv where the service account can reach it, and return that path.

    Two things need this and both are easy to miss. `rollout.commands.uv()` looks in the
    owner's `~/.local/bin` before PATH, so without it every automatic deploy
    fails at `uv sync` on a machine where the install worked. And the install
    itself builds the virtualenv *as this account*, which cannot read the uv
    that got us here — it lives in the invoking user's home, and after a
    `sudo` that is `/root`, mode 0700.

    Copied rather than re-downloaded: it needs no network, and it guarantees
    the uv the deployer uses is the one that built this virtualenv.

    Parameters
    ----------
    account : pwd.struct_passwd
        The account the deployment runs as.

    Returns
    -------
    Path
        Where uv is.
    """
    home = Path(account.pw_dir)
    target = home / ".local" / "bin" / "uv"
    if target.is_file():
        return target

    # The parent directories are created explicitly and owned by the account.
    # `install -D` would make them too, but as *root* — and uv then cannot
    # create its own `~/.local/share/uv` cache beside the binary, which fails
    # as a permission error naming a directory nobody asked for.
    for directory in (target.parent.parent, target.parent):
        system.run(
            [
                "install",
                "-d",
                "-o",
                str(account.pw_uid),
                "-g",
                str(account.pw_gid),
                "-m",
                "0755",
                str(directory),
            ],
            privileged=True,
        )
    system.run(
        [
            "install",
            "-o",
            str(account.pw_uid),
            "-g",
            str(account.pw_gid),
            "-m",
            "0755",
            uv_binary(),
            str(target),
        ],
        privileged=True,
    )
    info(f"uv installed at {target}")
    return target


def build_environment(uv: Path) -> None:
    """Create the virtualenv, as the account that will run out of it.

    Takes the account's own copy of uv rather than resolving one, because the
    one this process used is in a home directory the account cannot read.

    Streamed rather than captured: this downloads a few hundred megabytes on a
    first install, and a silent five minutes is indistinguishable from a hang.

    Parameters
    ----------
    uv : Path
        The uv to build it with.
    """
    service_run_or_fail(
        [str(uv), "sync", "--frozen", "--no-dev"],
        "installing dependencies",
        stream=True,
    )
