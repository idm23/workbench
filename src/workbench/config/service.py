"""The names this deployment goes by: its instance, its account, its units and its address."""

import os
from pathlib import Path

from workbench.config.paths import data_dir


def deploy_branch() -> str:
    """The branch the automatic deployer follows.

    A checkout sitting on anything else is left alone, so working on the server
    by hand does not get interrupted by a deploy.
    """
    return os.environ.get("WORKBENCH_DEPLOY_BRANCH", "main")


def instance() -> str:
    """Which install this is: empty for production, `staging` for staging.

    Two installs coexist on one machine, and almost everything that separates
    them is already free — a second checkout gets its own `data/` and venv
    because those are repo-relative, and the port is configurable. Unit names
    are the exception: without a suffix the second install would overwrite the
    first's systemd units and then restart it on every deploy.
    """
    return os.environ.get("WORKBENCH_INSTANCE", "").strip().strip("-")


def service_name() -> str:
    """The systemd unit name for this instance, without the `.service`."""
    suffix = instance()
    return f"workbench-{suffix}" if suffix else "workbench"


def service_account() -> str:
    """The dedicated unprivileged account this instance's units run as.

    Deliberately the same string as `service_name()`, rather than a name of
    its own. The unit name, the directory under `/srv`, and the account are
    one rule with one spelling, so the polkit rule's `subject.user` and the
    unit's `User=` cannot drift apart — and that pair drifting is not a
    visible bug, it is every run failing to start with an authorisation error
    that names neither of them.
    """
    return service_name()


def deployment_root() -> Path:
    """Where this instance's checkout lives once it is a deployment.

    Not a human's home, and that is forced rather than chosen. The service
    account is a different account to whoever installed it, and Ubuntu creates
    home directories mode 0750 — so a checkout under `/home/someone` is one
    the service cannot traverse at all, never mind execute a virtualenv out
    of. `/srv` is the conventional place for data a service serves, it is
    outside every user's home, and it is on the same volume as everything
    else here.

    Overridable because a laptop and the test harnesses are not deployments:
    they run the code from wherever it happens to be checked out.
    """
    override = os.environ.get("WORKBENCH_DEPLOYMENT_ROOT", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path("/srv") / service_name()


def agent_home() -> Path:
    """The service account's home directory, used when creating the account.

    Kept separate from the checkout on purpose. The checkout is deployment
    state that a deploy rewrites and a relocation re-copies; this holds the
    backend's credential and its session transcripts, which are the two things
    on this machine that are on neither GitHub nor the database, and have to
    survive both.
    """
    return Path("/home") / service_account()


def claude_logins_dir() -> Path:
    """Where named Claude logins live: one CLI config directory per login."""
    return agent_home() / ".claude-logins"


def claude_login_names() -> list[str]:
    """The named logins on this machine, sorted. Empty when there are none."""
    try:
        return sorted(entry.name for entry in claude_logins_dir().iterdir() if entry.is_dir())
    except OSError:
        return []


def claude_login_dir(name: str) -> Path | None:
    """The directory for a named login, or None if there is no such login.

    Parameters
    ----------
    name : str
        The login's name.

    Returns
    -------
    Path | None
        The directory, or `None`.
    """
    if not name or "/" in name or name in (".", ".."):
        return None
    path = claude_logins_dir() / name
    return path if path.is_dir() else None


def remote_control_login_name() -> str:
    """Which named login the standing remote-control session signs in as.

    Deliberately never the default login runs bill against. The default
    identifies *what a run bills to*; this identifies *who answers when a
    person remote-controls into this machine directly* — conflating the two
    would mean every run and every direct session show up as the same
    account, which is exactly the split named logins already exist to avoid
    for project runs.
    """
    return os.environ.get("WORKBENCH_REMOTE_CONTROL_LOGIN", "").strip() or "remote-control"


def remote_control_login_dir() -> Path:
    """Where the standing session's own login lives, whether or not it has
    been signed in yet.

    Unlike `claude_login_dir`, this does not return `None` for a login that
    does not exist: a unit template and a doctor fix command both need this
    path *before* anyone has signed in, to say where the sign-in should go.
    """
    return claude_logins_dir() / remote_control_login_name()


def remote_control_unit_name() -> str:
    """The standing remote-control session's unit, without `.service`."""
    return f"{service_name()}-remote-control"


def remote_control_workspace() -> Path:
    """Where the standing session works, and the only thing besides its own
    login it may write to.

    Deliberately not `repo_root()` or any task's worktree. This session is not
    scoped to one project the way a run is, and giving it the live checkout's
    `data/` — which is where the real database lives — would be exactly the
    mistake `agent_database` exists to prevent for runs, just reached a
    different way. A directory of its own, beside `.claude` and
    `.claude-logins` rather than inside the checkout, keeps it in the one
    place on this machine that already holds agent state rather than
    deployment state.
    """
    return agent_home() / "remote-control"


def project_session_prefix() -> str:
    """The template unit a project's standing session runs from, without `@`.

    One instance per project, `<prefix>@<project id>.service`, instance-scoped
    like the run template so staging could never start production's.
    """
    return f"{service_name()}-project-session"


def project_sessions_dir() -> Path:
    """Where the deployer leaves each project session's spec, one file per id.

    A file rather than a database read in the session itself: the unit can
    read `data/` but not write it, and a SQLite reader in WAL mode wants to.
    """
    return data_dir() / "project-sessions"


def deploy_unit_name() -> str:
    """The deployer's unit name, without the `.service` or `.timer`."""
    return f"{service_name()}-deploy"


#: Where a node's control listener answers. Fixed rather than configured, like
#: the model server's port, so a node advertises addresses rather than URLs and
#: the head that presses a button and the node that hears it cannot disagree.
CONTROL_PORT = 8790
#: The client node's stream, and the gaming account's Steam. Not instance
#: scoped: each is one screen or one person's session on one machine, and the
#: control listener, its polkit grant and the installer all have to name the
#: same unit — which is why the names live here rather than in `install_node`.
CLIENT_UNIT_NAME = "workbench-client.service"
STEAM_UNIT_NAME = "workbench-steam.service"


def node_control_unit_name() -> str:
    """The listener a head presses a node's buttons through."""
    return f"{service_name()}-node"


def steam_up_unit_name() -> str:
    """The system unit that starts the gaming account's Steam.

    A system unit because Steam is a *user* unit of a person's account, and the
    listener runs as the service account, which cannot reach another user's
    manager. Root can (`systemctl --user -M <user>@`), so the listener is
    granted this one unit by polkit and the unit does the reaching.
    """
    return f"{service_name()}-steam-up"


def gaming_unit_name() -> str:
    """The switch that takes this node's GPU away from Workbench.

    Instance-scoped like every other unit here, though the contention it guards
    is not: one card, one game. Two installs on one machine would each get their
    own switch and could disagree about who holds the GPU — a problem worth
    having only if anyone ever runs staging on a node.
    """
    return f"{service_name()}-gaming"


def run_unit_prefix() -> str:
    """The systemd template unit runs are started from, without `@`.

    Instance-scoped like `service_name()`, and for the same reason: production
    and staging share a machine, and `workbench-run@42` started by one of them
    would otherwise be the same unit as the other's run 42 — different rows,
    different worktrees, one unit name.
    """
    suffix = instance()
    return f"workbench-{suffix}-run" if suffix else "workbench-run"


def run_unit_name(run_id: int) -> str:
    """The unit for one run. This is the handle stored on the row.

    Parameters
    ----------
    run_id : int
        The run.

    Returns
    -------
    str
        The unit's name.
    """
    return f"{run_unit_prefix()}@{run_id}.service"


def host() -> str:
    """The address the app listens on."""
    return os.environ.get("WORKBENCH_HOST", "127.0.0.1")


def port() -> int:
    """The port the app listens on."""
    return int(os.environ.get("WORKBENCH_PORT", "8787"))
