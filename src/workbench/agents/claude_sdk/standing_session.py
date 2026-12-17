"""The command line of a standing remote-control session, and the CLI's own first-run state."""

import json
import socket
from pathlib import Path

from workbench.agents.claude_sdk import credentials

#: The model a standing session asks for. The CLI's alias rather than a model
#: id, so it means "the newest Opus this CLI knows" and moves with the SDK pin:
#: 2.1.239 knew no Opus 5.5, 2.1.301 does.
REMOTE_CONTROL_MODEL = "opus"


def remote_control_argv(name: str | None = None) -> list[str] | None:
    """The command that starts a standing, remote-controllable session.

    `None` when no CLI can be found — the same condition `credential_status`
    already reports through the doctor, except nothing here has a `Check` to
    hand it to, so the caller (`workbench.remote_control`) logs and exits.

    Named with this machine's hostname unless given a name, rather than left
    to the CLI's own default (which is the hostname too, per
    `--remote-control-session-name-prefix`, just suffixed to stay unique
    across concurrent sessions) — a person reading their Remote Control
    session list from a phone wants to recognise *this* one without having to
    guess which auto-generated name was it. A project's session passes its own.

    Parameters
    ----------
    name : str | None, default None
        What the session is called, where one is named.

    Returns
    -------
    list[str] | None
        The command, or `None` if there is no CLI to run.
    """
    cli = credentials.cli_path()
    if cli is None:
        return None
    return [cli, "--remote-control", name or socket.gethostname(), "--model", REMOTE_CONTROL_MODEL]


def cli_config_file(config_dir: Path | None) -> Path:
    """The CLI's own settings file for a login.

    Inside a named login's directory, but *beside* `~/.claude` for the default
    login, not in it — the same two-paths-not-one split the run unit's
    `ReadWritePaths` already had to learn.

    Parameters
    ----------
    config_dir : Path | None
        The login's configuration directory.

    Returns
    -------
    Path
        The file.
    """
    if config_dir is None:
        return Path.home() / ".claude.json"
    return config_dir / ".claude.json"


def skip_first_run_setup(path: Path, workspace: Path) -> None:
    """Answer the CLI's first-run questions for a session nobody is sitting at.

    A login made with `auth login` leaves onboarding unfinished, so the first
    start under a unit sat at the theme picker: `active`, waiting for a key no
    terminal could send. Measured against 2.1.239: with these three keys in the
    login's `.claude.json` (`path`, from `cli_config_file`) it opens straight
    to its prompt. Merged into whatever the login already wrote, never
    replacing it, and the folder trusted is only the one the session works in:
    its own empty workspace, or a project's clone, which runs already work in.

    Parameters
    ----------
    path : Path
        The file.
    workspace : Path
        The directory the session works in.
    """
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError:
        state = {}
    if not isinstance(state, dict):
        return
    projects = state.setdefault("projects", {})
    project = projects.setdefault(str(workspace), {})
    wanted = (
        state.get("hasCompletedOnboarding") is True
        and "theme" in state
        and project.get("hasTrustDialogAccepted") is True
    )
    if wanted:
        return
    state["hasCompletedOnboarding"] = True
    state.setdefault("theme", "dark")
    project["hasTrustDialogAccepted"] = True
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f"{path.name}.workbench-tmp")
    staged.write_text(json.dumps(state, indent=2))
    staged.chmod(0o600)
    staged.replace(path)
