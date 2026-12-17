"""What an agent is given: its credential, its environment and its name in git."""

import os
import socket
from collections.abc import Mapping
from pathlib import Path

from workbench.config.paths import data_dir

#: Credential variables that switch a backend from a subscription to
#: metered API billing. Named here rather than inside a backend because the
#: choice is Workbench's, and the next backend will have its own spelling of
#: the same idea to add to this list.
API_CREDENTIAL_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def billing_mode() -> str:
    """Whether runs bill a subscription or a metered API key.

    Defaults to `subscription`, which is a decision rather than a fallback.
    The failure it prevents is silent: an `ANTHROPIC_API_KEY` exported into a
    shell, inherited by a service, or added to `/etc/workbench/env` for some
    unrelated tool would switch every run onto per-token billing without
    changing anything visible in Workbench. Nobody would notice until a bill
    arrived.

    So the runner strips those variables rather than merely declining to set
    them, and someone who genuinely wants metered billing says so out loud with
    `WORKBENCH_BILLING=api`.
    """
    return os.environ.get("WORKBENCH_BILLING", "subscription").strip().lower() or "subscription"


def bills_subscription() -> bool:
    """Whether runs bill a subscription rather than a metered API key."""
    return billing_mode() != "api"


def agent_database_dir(worktree: Path) -> Path:
    """Where `agent_database` keeps the scratch database for `worktree`.

    Parameters
    ----------
    worktree : Path
        The run's worktree.

    Returns
    -------
    Path
        The directory.
    """
    return data_dir() / "agent-databases" / worktree.name


def agent_database(worktree: Path) -> Path:
    """The database an agent working in `worktree` sees as `WORKBENCH_DB`.

    Never this instance's own. The runner has to write events into the real
    database, so the run unit points `WORKBENCH_DB` at it and grants the
    directory, and every command the agent runs used to inherit both. An
    `alembic upgrade head` typed in a worktree then applied that branch's
    unreviewed migration to production (#87). The database is the one file on
    the machine that GitHub cannot give back.

    Overridden rather than removed. With the variable unset, anything imported
    from this deployment's own virtualenv falls back to `repo_root()`, and that
    is production's database again.

    One per worktree rather than one per run, so a conversation continuing a
    run finds whatever the run before it migrated. It sits outside the worktree
    so it can never show up in `git status` or a commit, and `remove_worktree`
    deletes it along with the worktree. The directory is created here, because
    `sqlite3` refuses to create a file in a directory that does not exist yet.

    Parameters
    ----------
    worktree : Path
        The run's worktree.

    Returns
    -------
    Path
        The database file.
    """
    directory = agent_database_dir(worktree)
    directory.mkdir(parents=True, exist_ok=True)
    return directory / "workbench.db"


def agent_environment(
    base: Mapping[str, str] | None = None, *, worktree: Path | None = None
) -> dict[str, str]:
    """The environment an agent process should run with.

    A copy, and pure apart from creating the scratch database's directory, so
    the decision above can be tested without a subprocess or a mutated
    interpreter. The runner applies it to itself once at startup,
    which is the single place where every backend inherits from.

    Note what is *not* removed: the agent still needs a credential, and under a
    subscription that is the OAuth token in the service user's home directory.
    This makes the account concrete rather than ambient — the home directory of
    the user the unit runs as is the thing that decides who pays.

    Given the `worktree` an agent is working in, `WORKBENCH_DB` points at that
    worktree's scratch database, not this instance's own. See `agent_database`.
    The runner calls this without a worktree when it prunes its own
    environment, because the runner itself still needs the real database.

    Parameters
    ----------
    base : Mapping[str, str] | None, default None
        The environment to start from; this process's own when omitted.
    worktree : Path | None, default None
        The run's worktree.

    Returns
    -------
    dict[str, str]
        The environment.
    """
    env = dict(os.environ if base is None else base)
    if bills_subscription():
        for name in API_CREDENTIAL_VARS:
            env.pop(name, None)
    if worktree is not None:
        env["WORKBENCH_DB"] = str(agent_database(worktree))
    return env


def agent_git_identity() -> tuple[str, str]:
    """The name and email commits by this instance are authored with.

    The service account is not a person and has no identity of its own, but git
    refuses to commit without one — and the failure is not a prompt, because
    nothing here is interactive. It is an agent run dying several minutes in,
    having done the work.

    The default email is deliberately non-routable rather than a real address:
    it identifies the machine that made the commit, which is the useful thing,
    without inventing a mailbox. Override either half when commits should be
    attributed to a GitHub account instead.
    """
    name = os.environ.get("WORKBENCH_GIT_NAME", "").strip() or "Workbench"
    default_email = f"workbench@{socket.gethostname()}"
    email = os.environ.get("WORKBENCH_GIT_EMAIL", "").strip() or default_email
    return name, email
