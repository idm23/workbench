"""Where things are: the checkout, the database and the directories runs write to."""

import os
from pathlib import Path


def repo_root() -> Path:
    """The project root, found by walking up for pyproject.toml.

    Walking up rather than counting `parents[n]` keeps this correct whether the
    package is imported from the source tree or from an editable install.
    """
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file():
            return parent
    return Path.cwd()


def database_path() -> Path:
    """Where the SQLite file lives.

    Defaults inside the repo rather than somewhere like /var/lib so that a clone
    is self-contained: no directory to create out of band, nothing to remember.
    `data/` is gitignored, so pulling never touches it.
    """
    override = os.environ.get("WORKBENCH_DB")
    if override:
        return Path(override).expanduser().resolve()
    return repo_root() / "data" / "workbench.db"


def database_url() -> str:
    """The database, as SQLAlchemy addresses it."""
    return f"sqlite+pysqlite:///{database_path()}"


def ensure_data_dir() -> Path:
    """Create the database's parent directory. Safe to call repeatedly."""
    path = database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def data_dir() -> Path:
    """Everything this machine generates, as opposed to everything it clones.

    Derived from the database path rather than from the repository root, so
    pointing WORKBENCH_DB elsewhere takes the clones and worktrees with it
    instead of leaving them beside a database that has moved.
    """
    return database_path().parent


def repos_dir() -> Path:
    """Where a project's repository is cloned.

    Inside `data/` for the same reason the database is: it is generated, it is
    gitignored, and a fresh clone of Workbench onto another machine should not
    inherit a path that has to be created and remembered.
    """
    return data_dir() / "repos"


def worktrees_dir() -> Path:
    """Where each task's worktree is created.

    Disposable by design — a worktree can be deleted and remade from the branch
    it points at, which is why nothing irreplaceable is ever kept here.
    """
    return data_dir() / "worktrees"


def sessions_dir() -> Path:
    """Where a backend keeps a conversation it has to remember itself.

    Under `data/` with everything else this machine generates, and pointedly
    *not* inside a worktree: a worktree is disposable, and a transcript stored
    in one would take the conversation with it when the task's checkout is
    removed. That is the whole difference between this and a backend whose
    sessions are keyed to the directory they ran in.
    """
    return data_dir() / "sessions"


def restore_from() -> Path | None:
    """Another instance's database to copy over this one before migrating.

    Set on staging and never on production. This is what makes staging a real
    test of a migration rather than a rehearsal against empty tables.
    """
    configured = os.environ.get("WORKBENCH_RESTORE_FROM", "").strip()
    if not configured:
        return None
    return Path(configured).expanduser().resolve()
