"""What a person still has to do by hand, and whether they have done it.

Workbench's reproducibility rule says a fresh machine, a clone, and
`./install.sh` produce a running service — and that anything which genuinely
cannot be automated belongs in that script's output rather than in a document.
Two things qualify. Joining a tailnet needs a browser login against an account
no script can know, and so does minting the agent's subscription credential.

This module is the other half of that bargain. The installer names those steps;
this says whether they are done, and it is re-runnable, because the answer
changes long after the install — a credential expires, a `tailscale serve`
mapping is reset, a deploy key is revoked. The failure it exists to prevent is
the one that already happened here: a server that installed and deployed
perfectly, then failed every run at authentication, with nothing anywhere
saying why.

Three rules shape what is below.

**A check that cannot be made is not a failure.** `UNKNOWN` is a distinct state
from `FAIL` and it never sets the exit code, because a warning that fires when
the checker itself breaks is one people learn to ignore — and then miss the
real one.

**Nothing returns early.** A doctor that stopped at the first problem would
hide the second, and these problems arrive together: a machine that has not
been authenticated has usually not had its deploy key added either.

**Every failure carries a command.** `fix` is argv a person can run, not prose
about what they should arrange. That is the difference between this and the
documentation it replaces.
"""

import fnmatch
import grp
import json
import logging
import os
import pwd
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import cache
from pathlib import Path
from typing import TypedDict

import httpx

from workbench import tailnet
from workbench.config import (
    GITHUB_TOKEN_SETTING,
    default_agent_backend,
    deployment_root,
    fan_gpio,
    gaming_user,
    head_url,
    instance,
    is_client_node,
    is_external,
    is_gaming_node,
    is_inference_node,
    is_node,
    port,
    remote_control_login_dir,
    remote_control_unit_name,
    repo_root,
    restore_from,
    service_account,
    ssh_hosts,
    stream_host,
)
from workbench.jsontypes import JsonObject, JsonValue
from workbench.logs import BOLD, GREEN, RED, YELLOW, configure_console_logging, paint

logger = logging.getLogger(__name__)

#: Short enough that a wedged binary cannot hold a page load or an install
#: open, long enough that a cold start on a loaded box is not a false alarm.
PROBE_TIMEOUT_SECONDS = 20

#: The network probe is a TCP connection to github.com, so it gets its own,
#: larger bound and is skipped entirely by `--offline`.
NETWORK_TIMEOUT_SECONDS = 30

#: Groups that would give the service account root by another name. The whole
#: security claim of a dedicated account is that it has no sudo.
PRIVILEGED_GROUPS = ("sudo", "admin", "wheel", "root")

#: Where systemd reads the units' secrets from. Named here rather than taken
#: from the environment because that is the point: the token is in a *unit's*
#: environment, and a person running the doctor by hand has no such thing.
ENV_FILE = Path("/etc/workbench/env")

#: How long before a fine-grained PAT expires this starts saying so. Longer
#: than RENEWAL_WARNING because the remedy is different in kind: the agent's
#: credential is renewed by one browser login, a token has to be minted, scoped,
#: and installed on the server, and it is the sort of thing that gets noticed on
#: a phone and actioned a week later at a desk.
TOKEN_EXPIRY_WARNING = timedelta(days=14)

#: How long before a credential's renewal window closes this starts saying so.
#: The window measured on this machine is about a fortnight, so three days is
#: several chances to notice it on a phone while still being rare enough that
#: the banner does not become wallpaper.
#:
#: A warning rather than a failure on purpose: nothing is broken yet, runs
#: still work, and the only cost of ignoring it is that it becomes a failure.
RENEWAL_WARNING = timedelta(days=3)

#: How long before a tailnet device key expires this starts saying so. Long,
#: because the remedy is a person at an admin console, and the cost of missing
#: it is a machine that silently drops off the network everything reaches it by.
TAILNET_KEY_WARNING = timedelta(days=30)


class CheckState(StrEnum):
    OK = "ok"
    WARN = "warn"
    FAIL = "fail"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Check:
    """One question, its answer, and what to do about it."""

    #: Stable across releases and phrasings, because this is what the web
    #: banner selects on and what a person greps a journal for. The title may
    #: be reworded freely; this may not.
    key: str

    title: str
    state: CheckState
    detail: str

    #: Argv a person can run, joined for display. None when there is nothing
    #: to run — either because the check passed, or because the fix is a
    #: decision rather than a command.
    fix: str | None = None

    @property
    def failed(self) -> bool:
        """Only `FAIL` sets the exit code. See the module docstring."""
        return self.state is CheckState.FAIL


def _run(
    argv: Sequence[str], *, timeout: float = PROBE_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[str] | None:
    """Run a probe. Returns None when it could not be run at all.

    Never raises, and never checks the return code — several of the commands
    here answer non-zero while still saying something useful, so the caller
    decides what a failure means.
    """
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        logger.debug("probe %s could not be run: %s", argv[0], error)
        return None


def running_account() -> pwd.struct_passwd:
    """The account this process actually runs as.

    From the effective uid rather than `$USER` or `$HOME`, both of which
    survive a `sudo -u` that did not reset them and would then have this
    reporting confidently on the wrong account's credential.
    """
    return pwd.getpwuid(os.geteuid())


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
    account = running_account()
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


def check_agent_credential() -> Check:
    """Whether an agent could authenticate right now, and on whose account.

    The backend answers this about itself — see `agents/protocol.py`. Nothing
    here knows which vendor is configured, including the command it prints to
    fix it.
    """
    # Imported inside the function so that importing this module never pulls a
    # vendor SDK into whatever process did the importing. The web tier reaches
    # this over a process boundary for the same reason.
    from workbench.agents.registry import UnknownBackend, get_backend

    title = "The agent has a credential"
    backend = get_backend()
    if isinstance(backend, UnknownBackend):
        return Check(
            key="agent-credential",
            title=title,
            state=CheckState.FAIL,
            detail=backend.message,
        )

    status = backend.credential_status()
    fix = " ".join(status.login_command) or None

    if status.logged_in:
        closing = _renewal_closing(status.renewable_until)
        if closing is not None:
            return Check(
                key="agent-credential",
                title=title,
                state=CheckState.WARN,
                detail=(
                    f"{status.detail} That login stops being renewable in {closing}, and "
                    "renewing does not extend it — after that every run fails to "
                    "authenticate until someone signs in again."
                ),
                fix=fix,
            )
        return Check(
            key="agent-credential",
            title=title,
            state=CheckState.OK,
            detail=status.detail,
        )

    state = CheckState.UNKNOWN if status.method == "unknown" else CheckState.FAIL
    return Check(
        key="agent-credential",
        title=title,
        state=state,
        detail=status.detail,
        fix=fix,
    )


def _renewal_closing(renewable_until: datetime | None) -> str | None:
    """How long is left to renew unattended, once that is worth saying.

    None both when there is nothing to report and when the backend had no
    opinion — an API key has no window, and neither does a probe that could
    not read one. Silence is the right answer to both: this check already has
    a way to say "signed out", and inventing a deadline nobody told us about
    would be worse than saying nothing.
    """
    if renewable_until is None:
        return None
    remaining = renewable_until - datetime.now(UTC)
    if remaining > RENEWAL_WARNING:
        return None
    return _remaining(remaining)


def _remaining(delta: timedelta) -> str:
    """A duration in the roughest unit that is still useful.

    Hours are rounded before the unit is chosen rather than after, so a
    deadline two days out reads "2 days" instead of "47 hours" — the boundary
    is otherwise decided by the microseconds between reading the credential
    and phrasing the sentence.
    """
    hours = round(delta.total_seconds() / 3600)
    if hours <= 0:
        return "under an hour"
    if hours < 48:
        return f"{hours} hours"
    return f"{hours // 24} days"


def _remote_control_login_fix(login_dir: Path) -> str:
    """The one-time command that signs the standing session's own login in.

    Run by hand, as the service account, exactly like any other named login —
    see `claude_login_dir` and CLAUDE.md's "A named login is signed in exactly
    like the default one". `sys.executable` rather than a hardcoded venv path,
    matching `_login`'s own fix message below for the same reason: this is
    the interpreter that is actually answering right now.
    """
    return (
        f"sudo -iu {service_account()} env CLAUDE_CONFIG_DIR={login_dir} "
        f"{sys.executable} -m workbench.doctor --login"
    )


def check_remote_control_unit() -> Check:
    """Whether the standing remote-control session's unit is installed and running.

    "Running", not "reachable". `is-active` only ever knows the process has
    not crashed — which is equally true of a healthy session and of one stuck
    forever at the CLI's own first-run setup screen because nobody has signed
    its login in yet. That is deliberately a different question, asked by
    `check_remote_control_login` below: the two can disagree, and the whole
    reason both exist is that a process being alive must never be read as a
    session being usable. See `check_client_unit` below, which is the same
    split for the same reason on a different unit.
    """
    key = "remote-control-unit"
    title = "The standing remote-control session is running"
    unit = f"{remote_control_unit_name()}.service"

    enabled = _run(["systemctl", "is-enabled", unit])
    if enabled is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="systemctl could not be run here.",
        )
    if enabled.returncode != 0:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=f"{unit} is not installed, so nothing is reachable over Remote Control yet.",
            fix="sudo ./install.sh",
        )

    active = _run(["systemctl", "is-active", unit])
    running = active is not None and active.stdout.strip() == "active"
    if running:
        return Check(key=key, title=title, state=CheckState.OK, detail="Enabled and running.")
    return Check(
        key=key,
        title=title,
        state=CheckState.FAIL,
        detail=(
            f"{unit} is enabled but not running right now, so nothing is reachable over "
            "Remote Control. Restart=always should already be retrying this — check:"
        ),
        fix=f"journalctl -u {unit} -n 50 --no-pager",
    )


def check_remote_control_login() -> Check:
    """Whether the standing session's own login could actually authenticate.

    Deliberately a separate login from the one runs bill against — see
    CLAUDE.md's "Its own named login, never the one runs bill against" — so
    this asks `agents.claude` about one specific named login directly rather
    than going through `get_backend().credential_status()`, which only ever
    knows about the machine's configured backend and its default login.

    Mirrors `check_agent_credential` exactly otherwise, including the renewal
    window: the credential-expiry problem that check exists to catch —
    `claude auth status` reporting a healthy login for weeks after it quietly
    stopped renewing — applies just as much to a login nobody is watching
    because no run ever authenticates with it to notice.
    """
    from workbench.agents.claude import named_login_credential_status

    key = "remote-control-login"
    title = "The remote-control session's login works"
    login_dir = remote_control_login_dir()

    if not login_dir.is_dir():
        return Check(
            key=key,
            title=title,
            state=CheckState.FAIL,
            detail="No named login has been created for the remote-control session yet.",
            fix=_remote_control_login_fix(login_dir),
        )

    status = named_login_credential_status(login_dir)
    fix = _remote_control_login_fix(login_dir)

    if status.logged_in:
        closing = _renewal_closing(status.renewable_until)
        if closing is not None:
            return Check(
                key=key,
                title=title,
                state=CheckState.WARN,
                detail=(
                    f"{status.detail} That login stops being renewable in {closing}, and "
                    "renewing does not extend it — after that the standing session can no "
                    "longer authenticate until someone signs in again."
                ),
                fix=fix,
            )
        return Check(key=key, title=title, state=CheckState.OK, detail=status.detail)

    state = CheckState.UNKNOWN if status.method == "unknown" else CheckState.FAIL
    return Check(key=key, title=title, state=state, detail=status.detail, fix=fix)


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
    home = Path(running_account().pw_dir)
    title = "The agent can write its credential and its transcripts"
    unwritable = [
        path
        for path in (home / ".claude", home / ".claude.json", home / ".ssh")
        if not _writable(path)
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


def _writable(path: Path) -> bool:
    """Whether this process could write `path`, creating it if absent.

    A missing file is writable if its directory is, which is the case that
    matters: `.claude.json` does not exist until the first login.
    """
    if path.exists():
        return os.access(path, os.W_OK)
    return path.parent.is_dir() and os.access(path.parent, os.W_OK)


def check_git_identity() -> Check:
    """Whether commits this account makes would have an author.

    Agents commit, and the deployer pushes. Neither is interactive, so an unset
    identity is not a prompt — it is a failed run several minutes in.
    """
    title = "The account can author a commit"
    missing = []
    for setting in ("user.name", "user.email"):
        probe = _run(["git", "config", "--global", "--get", setting])
        if probe is None:
            return Check(
                key="git-identity",
                title=title,
                state=CheckState.UNKNOWN,
                detail="git could not be run.",
            )
        if not probe.stdout.strip():
            missing.append(setting)

    if missing:
        return Check(
            key="git-identity",
            title=title,
            state=CheckState.FAIL,
            detail=f"Unset for {running_account().pw_name!r}: {', '.join(missing)}.",
            # The installer sets these, so an account missing them has either
            # never been through one or had them cleared by hand.
            fix="sudo ./install.sh",
        )

    return Check(key="git-identity", title=title, state=CheckState.OK, detail="Set.")


def check_deploy_key() -> Check:
    """Whether this account can actually push to GitHub.

    Two traps encoded here. `ssh -T git@github.com` exits **1** on success,
    because GitHub refuses shell access — so this matches the message and
    ignores the code. And an unreachable network is `UNKNOWN`, never `FAIL`:
    being offline is not a misconfiguration.
    """
    home = Path(running_account().pw_dir)
    title = "The account can push to GitHub"
    key = home / ".ssh" / "id_ed25519"

    if not key.exists():
        return Check(
            key="deploy-key",
            title=title,
            state=CheckState.FAIL,
            detail=f"No SSH key at {key}.",
            fix=f'ssh-keygen -t ed25519 -N "" -f {key}',
        )

    public_half = _public_key(key)

    probe = _run(
        [
            "ssh",
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "git@github.com",
        ],
        timeout=NETWORK_TIMEOUT_SECONDS,
    )
    if probe is None:
        return Check(
            key="deploy-key", title=title, state=CheckState.UNKNOWN, detail="ssh could not be run."
        )

    answer = f"{probe.stdout}{probe.stderr}".strip()
    first_line = answer.splitlines()[0] if answer else "no answer"
    if "successfully authenticated" in answer or answer.startswith("Hi "):
        return Check(key="deploy-key", title=title, state=CheckState.OK, detail=first_line)

    # The public key itself, not a command that prints it. The person reading
    # this is about to paste it into a browser, and one of the two machines
    # involved is reached over ssh — so making them run something else first,
    # in another window, is a step for no reason.
    return Check(
        key="deploy-key",
        title=title,
        state=CheckState.FAIL,
        detail=(
            f"GitHub did not recognise the key: {first_line}\n"
            f"          Add this as a deploy key with write access, at\n"
            f"          https://github.com/{_repository_slug()}/settings/keys/new\n"
            f"          {public_half}"
        ),
    )


def _public_key(private: Path) -> str:
    """The public half, as a single line ready to paste."""
    public = (
        private.with_suffix(private.suffix + ".pub") if private.suffix else Path(f"{private}.pub")
    )
    try:
        return public.read_text().strip()
    except OSError:
        return f"(could not read {public})"


def _repository_slug() -> str:
    """owner/repo for this checkout, for the link in the message above.

    Best effort: it only builds a URL. A wrong or missing remote costs a
    slightly less helpful message, never a wrong verdict.
    """
    probe = _run(["git", "-C", str(repo_root()), "remote", "get-url", "origin"])
    if probe is None or probe.returncode != 0:
        return "<owner>/<repo>"

    remote = probe.stdout.strip().removesuffix(".git")
    if ":" in remote and "//" not in remote:  # git@github.com:owner/repo
        return remote.rsplit(":", 1)[-1]
    return "/".join(remote.rsplit("/", 2)[-2:])


def check_snapshot_source() -> Check:
    """Whether the database this instance restores from is where it says.

    Only staging sets one. It is checked because the path is baked into a unit
    at install time, so it survives the thing it points at moving — and the
    symptom is a deploy that looks fine while quietly restoring nothing.
    """
    title = "The snapshot this instance restores from exists"
    source = restore_from()

    if source is None:
        return Check(
            key="snapshot-source",
            title=title,
            state=CheckState.OK,
            detail="This instance restores from nothing, which is correct for production.",
        )

    if not source.is_file():
        return Check(
            key="snapshot-source",
            title=title,
            state=CheckState.FAIL,
            detail=f"{source} does not exist, so every deploy restores nothing.",
            fix="sudo ./install.sh   # with WORKBENCH_RESTORE_FROM set to the live database",
        )

    if not os.access(source, os.R_OK):
        return Check(
            key="snapshot-source",
            title=title,
            state=CheckState.FAIL,
            detail=f"{source} is not readable by {running_account().pw_name!r}.",
        )

    return Check(
        key="snapshot-source", title=title, state=CheckState.OK, detail=f"Restores from {source}."
    )


@dataclass(frozen=True)
class TokenUnreadable:
    """The env file exists but this account cannot read it.

    Distinct from absent, and the distinction is the whole value of this type:
    mode 0600 owned by the service account is the *correct* state, so a person
    running the doctor as themselves gets this and must not be told their token
    is missing.
    """

    message: str


type ConfiguredToken = str | TokenUnreadable | None


def configured_github_token() -> ConfiguredToken:
    """The token as a *unit* would see it, not as this process happens to.

    Reads the environment first and the file second, in that order, because
    those are two different questions and only one of them is answerable from
    both places. Inside a run unit the variable is set and the file may not even
    be readable; run by hand it is the other way round. Checking only
    `os.environ` — which is what `config.github_token()` does, correctly, for
    its own purpose — would report a missing token on a machine where it is
    configured perfectly, which is a worse failure than the one being checked.

    Parsed rather than sourced. systemd reads this file itself; it does not run
    a shell over it, so neither does this.
    """
    return configured_setting("WORKBENCH_GITHUB_TOKEN")


def configured_setting(name: str) -> ConfiguredToken:
    """One setting as a *unit* would see it. See `configured_github_token`.

    Shared by every check that asks about `/etc/workbench/env`, so the reading
    rule — environment first, file second, unreadable is its own answer — is
    stated once rather than per setting.
    """
    from_environment = os.environ.get(name, "").strip()
    if from_environment:
        return from_environment

    if not ENV_FILE.exists():
        return None

    try:
        content = ENV_FILE.read_text()
    except OSError as error:
        return TokenUnreadable(f"{ENV_FILE} could not be read: {error.strerror}.")

    for line in content.splitlines():
        found, separator, value = line.strip().partition("=")
        if separator and found.strip() == name:
            return value.strip().strip("\"'") or None

    return None


def check_github_token() -> Check:
    """Whether the credential that opens pull requests is installed.

    The second half of publishing, and the only half that is a secret. A run
    pushes with the service account's deploy key and then opens the pull
    request over the API, so a machine with a key and no token pushes every
    branch and opens nothing.

    That failure is silent by construction: `runner._publish` is documented
    never to turn a successful run into a failed one, because by then the agent
    has done the work and committed it. So the run says it succeeded, the
    branch is on GitHub, and the explanation is a notice partway down a page
    nobody opens. This check is the thing that says it out loud instead.
    """
    key = "github-token"
    title = "Pull requests can be opened"
    token = configured_github_token()

    if isinstance(token, TokenUnreadable):
        return Check(key=key, title=title, state=CheckState.UNKNOWN, detail=token.message)

    if token is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.FAIL,
            detail=(
                f"No WORKBENCH_GITHUB_TOKEN in {ENV_FILE}. Runs will commit and push, "
                "then stop without opening a pull request.\n"
                "          Mint a fine-grained token for "
                f"{_repository_slug()} and every private project, with Contents: Read and "
                "write,\n"
                "          Pull requests: Read and write, and Commit statuses: Read and "
                "write, at\n"
                "          https://github.com/settings/personal-access-tokens/new"
            ),
            fix=f"sudo install -m 600 -o {service_account()} -g {service_account()} "
            f"/dev/null {ENV_FILE}",
        )

    return Check(
        key=key,
        title=title,
        state=CheckState.OK,
        detail=f"WORKBENCH_GITHUB_TOKEN is set ({len(token)} characters).",
    )


def check_github_token_works() -> Check:
    """Whether GitHub still accepts that token, and for how much longer.

    Two failures, one probe. A token can be present and wrong — scoped without
    Pull requests, pointed at the wrong repository, revoked — and a token can be
    right and about to expire, which is the same trap the agent credential
    already taught this project: a clock nothing was watching, everything
    reporting healthy until the day it stopped.

    A fine-grained PAT expires within a year and 90 days is the usual choice, so
    this is not a hypothetical. GitHub reports the date in a response header;
    when it does not, that is silence about the expiry rather than evidence of
    the absence of one, so the check stays OK and says so.
    """
    key = "github-token-works"
    title = "GitHub accepts the pull request token"
    token = configured_github_token()

    if isinstance(token, TokenUnreadable):
        return Check(key=key, title=title, state=CheckState.UNKNOWN, detail=token.message)

    if token is None:
        # Already reported by check_github_token, and reporting it twice would
        # be two failures for one cause. Nothing is wrong with this token.
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="There is no token to check.",
        )

    slug = _repository_slug()
    try:
        response = httpx.get(
            f"https://api.github.com/repos/{slug}/pulls",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "User-Agent": "workbench",
            },
            timeout=NETWORK_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as error:
        # Being offline is not a misconfiguration. Same rule as the deploy key.
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail=f"Could not reach GitHub: {error}",
        )

    if response.status_code in (401, 403, 404):
        return Check(
            key=key,
            title=title,
            state=CheckState.FAIL,
            detail=(
                f"GitHub returned {response.status_code} for {slug}. The token is expired, "
                "revoked, or not scoped to this repository.\n"
                "          Runs will push and then fail to open a pull request.\n"
                "          https://github.com/settings/personal-access-tokens"
            ),
        )

    if response.status_code != 200:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail=f"GitHub returned {response.status_code} for {slug}.",
        )

    return _token_expiry(key, title, response.headers.get("github-authentication-token-expiration"))


def _token_expiry(key: str, title: str, header: str | None) -> Check:
    """Turn GitHub's expiry header into a check, tolerating its absence.

    The header is only sent for a token that has an expiry, and its format is
    documented loosely enough to be worth parsing defensively — an unreadable
    date must not become a failure, because the token it describes is working.
    """
    accepted = "GitHub accepts the token."
    if not header:
        return Check(key=key, title=title, state=CheckState.OK, detail=accepted)

    # Seen as "2026-11-30 15:22:33 UTC". Normalised rather than matched exactly,
    # so a trailing zone name or an ISO spelling both land.
    text = header.strip().removesuffix(" UTC").replace(" ", "T", 1)
    try:
        expires = datetime.fromisoformat(text).replace(tzinfo=UTC)
    except ValueError:
        return Check(
            key=key,
            title=title,
            state=CheckState.OK,
            detail=f"{accepted} It reports an expiry of {header!r}, which could not be read.",
        )

    remaining = expires - datetime.now(UTC)
    when = expires.date().isoformat()

    if remaining <= timedelta(0):
        return Check(
            key=key,
            title=title,
            state=CheckState.FAIL,
            detail=f"The token expired on {when}.",
        )

    days = remaining.days
    if remaining <= TOKEN_EXPIRY_WARNING:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=(
                f"{accepted} It expires on {when}, in {days} day{'s' * (days != 1)}.\n"
                "          Mint a replacement before then — pull requests stop the day it "
                "goes.\n"
                "          https://github.com/settings/personal-access-tokens"
            ),
        )

    return Check(
        key=key, title=title, state=CheckState.OK, detail=f"{accepted} It expires on {when}."
    )


def configured_owner_tokens() -> dict[str, str] | TokenUnreadable:
    """Every `WORKBENCH_GITHUB_TOKEN_<OWNER>`, by setting name, as a unit
    would see them. The same reading rule as `configured_setting`, for
    settings whose names are not known in advance."""
    prefix = f"{GITHUB_TOKEN_SETTING}_"
    found = {
        name: value.strip()
        for name, value in os.environ.items()
        if name.startswith(prefix) and value.strip()
    }
    if not ENV_FILE.exists():
        return found

    try:
        content = ENV_FILE.read_text()
    except OSError as error:
        if found:
            return found
        return TokenUnreadable(f"{ENV_FILE} could not be read: {error.strerror}.")

    for line in content.splitlines():
        name, separator, value = line.strip().partition("=")
        name = name.strip()
        value = value.strip().strip("\"'")
        if separator and name.startswith(prefix) and value:
            found.setdefault(name, value)
    return found


def check_owner_github_tokens() -> Check:
    """Whether GitHub accepts each owner's own token, and for how long.

    A project in an organisation is reached entirely through its owner's
    token — cloned, pushed and opened as a pull request — so one that lapses
    stops that project's runs at the first fetch. The same clock the shared
    token has, and the same reason to watch it: nothing else will.

    Asked of `/user`, which any valid token may read whatever it was scoped
    to, because this check does not know which repositories each was minted
    for. Whether a token reaches a given repository is answered, by name, the
    first time a project tries.
    """
    key = "github-owner-tokens"
    title = "GitHub accepts each owner's token"
    tokens = configured_owner_tokens()

    if isinstance(tokens, TokenUnreadable):
        return Check(key=key, title=title, state=CheckState.UNKNOWN, detail=tokens.message)
    if not tokens:
        return Check(
            key=key,
            title=title,
            state=CheckState.OK,
            detail="None configured: every project uses WORKBENCH_GITHUB_TOKEN.",
        )

    results: list[tuple[str, Check]] = []
    for name, token in sorted(tokens.items()):
        try:
            response = httpx.get(
                "https://api.github.com/user",
                headers={
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {token}",
                    "User-Agent": "workbench",
                },
                timeout=NETWORK_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as error:
            results.append(
                (name, Check(key, title, CheckState.UNKNOWN, f"Could not reach GitHub: {error}"))
            )
            continue
        if response.status_code == 401:
            results.append(
                (
                    name,
                    Check(
                        key,
                        title,
                        CheckState.FAIL,
                        "GitHub refused it: expired or revoked. "
                        "https://github.com/settings/personal-access-tokens",
                    ),
                )
            )
            continue
        if response.status_code != 200:
            results.append(
                (
                    name,
                    Check(
                        key, title, CheckState.UNKNOWN, f"GitHub returned {response.status_code}."
                    ),
                )
            )
            continue
        results.append(
            (
                name,
                _token_expiry(
                    key, title, response.headers.get("github-authentication-token-expiration")
                ),
            )
        )

    order = (CheckState.OK, CheckState.UNKNOWN, CheckState.WARN, CheckState.FAIL)
    worst = max((check.state for _, check in results), key=order.index)
    detail = "\n          ".join(f"{name}: {check.detail}" for name, check in results)
    return Check(key=key, title=title, state=worst, detail=detail)


def check_tailscale_serve() -> Check:
    """Whether this instance is actually published on the tailnet.

    Valid HTTPS from `tailscale serve` is what makes the phone treat this like
    an app, and it is the second thing the installer cannot do for you. Note
    the empty case answers `{}` and exits **0**, so the verdict comes from the
    output and never from the return code.
    """
    title = "The app is published on the tailnet"
    if shutil.which("tailscale") is None:
        return Check(
            key="tailscale-serve",
            title=title,
            state=CheckState.UNKNOWN,
            detail="tailscale is not installed.",
        )

    probe = _run(["tailscale", "serve", "status", "--json"])
    if probe is None or probe.returncode != 0:
        return Check(
            key="tailscale-serve",
            title=title,
            state=CheckState.UNKNOWN,
            detail="tailscale would not report its serve configuration.",
        )

    try:
        config = json.loads(probe.stdout or "{}")
    except json.JSONDecodeError:
        return Check(
            key="tailscale-serve",
            title=title,
            state=CheckState.UNKNOWN,
            detail="tailscale did not report a readable serve configuration.",
        )

    if _serves_port(config, port()):
        return Check(
            key="tailscale-serve",
            title=title,
            state=CheckState.OK,
            detail=f"Port {port()} is published.",
        )

    return Check(
        key="tailscale-serve",
        title=title,
        state=CheckState.WARN,
        detail=(
            f"Nothing publishes port {port()}, so this is reachable only from the machine itself."
        ),
        fix=f"tailscale serve --bg {port()}",
    )


def _serves_port(config: JsonValue, wanted: int) -> bool:
    """Whether any proxy target in the serve config names this instance's port.

    Walks the whole document rather than indexing into it: the shape has
    changed between Tailscale releases, and the question — "does any string in
    here point at localhost:8787" — survives that where a path would not. It
    also keeps production and staging apart, which a bare "is anything served"
    would not.
    """
    needle = f":{wanted}"
    if isinstance(config, str):
        return config.startswith(
            ("http://", "https://", "127.0.0.1", "localhost")
        ) and config.endswith(needle)
    if isinstance(config, dict):
        return any(_serves_port(value, wanted) for value in config.values())
    if isinstance(config, list):
        return any(_serves_port(value, wanted) for value in config)
    return False


def _tailnet_check(
    key: str, title: str, *, socket: Path | None, login: str, missing_daemon_fix: str | None
) -> Check:
    """Whether a daemon is logged in, and whether it will stay that way.

    One check rather than two, because the second question only exists once
    the first is answered yes, and a key-expiry line under a daemon that is not
    running is noise.

    Expiry is the part that was missing. A device logged in as a person expires
    after 180 days and asks for a browser again; a tagged one, or one whose
    expiry was disabled in the admin console, never does. Nothing on the device
    says which it is until the day it drops off, so this does.
    """
    status = tailnet.read_status(socket)
    if isinstance(status, str):
        installed = shutil.which("tailscale") is not None
        return Check(
            key=key,
            title=title,
            state=CheckState.FAIL if installed and socket is not None else CheckState.UNKNOWN,
            detail=status,
            fix=missing_daemon_fix if installed else None,
        )

    if not status.running:
        return Check(
            key=key,
            title=title,
            state=CheckState.FAIL if socket is not None else CheckState.WARN,
            detail=(
                f"tailscale says {status.backend_state or 'nothing'}, "
                "so this machine is off the tailnet."
            ),
            fix=login,
        )

    where = f"as {status.hostname}"
    if status.tailnet:
        where = f"on '{status.tailnet}' {where}"
    if status.key_expiry is None:
        why = f"tagged {', '.join(status.tags)}" if status.tags else "expiry disabled"
        return Check(
            key=key,
            title=title,
            state=CheckState.OK,
            detail=f"Logged in {where}; its key never expires ({why}).",
        )

    left = status.key_expiry - datetime.now(UTC)
    when = status.key_expiry.astimezone().strftime("%Y-%m-%d")
    remedy = (
        f"In the admin console, Machines → {status.hostname} → Disable key expiry "
        f"(or tag it {tailnet.DEFAULT_TAG}) and this never comes back."
    )
    if left <= timedelta(0):
        return Check(
            key=key,
            title=title,
            state=CheckState.FAIL,
            detail=f"Its key expired on {when}. {remedy}",
            fix=login,
        )
    if left <= TAILNET_KEY_WARNING:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=f"Logged in {where}, but its key expires on {when}. {remedy}",
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.OK,
        detail=f"Logged in {where}; key expires {when}. {remedy}",
    )


def check_tailnet() -> Check:
    """This machine's own place on the home tailnet. Asked of heads and nodes."""
    return _tailnet_check(
        "tailnet",
        "This machine is on the tailnet",
        socket=None,
        login="./install.sh --tailscale-auth-key <key>   # or: sudo tailscale up --ssh",
        missing_daemon_fix="sudo systemctl enable --now tailscaled",
    )


def check_home_tailnet() -> Check:
    """The external machine's second daemon, the one logged in to home."""
    socket = tailnet.external_socket()
    return _tailnet_check(
        "home-tailnet",
        "This machine can reach the home tailnet",
        socket=socket,
        login=tailnet.login_command(socket=socket, hostname=tailnet.external_hostname(), ssh=False),
        missing_daemon_fix=f"systemctl --user enable --now {tailnet.EXTERNAL_UNIT}",
    )


def check_home_ssh_route() -> Check:
    """Whether `ssh <home machine>` from here actually goes through that daemon.

    Reads the person's own `~/.ssh/config` for the block the installer owns,
    and the home tailnet for which machines it would reach. A pattern that
    matches nothing online is a warning rather than a failure: the machines may
    simply be off.
    """
    key = "home-ssh-route"
    title = "ssh routes home through that daemon"
    hosts = ssh_hosts()
    if not hosts:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail="No ssh host patterns are recorded, so nothing is routed home.",
            fix="./install.sh --role=external --ssh-hosts 'homebox-*'",
        )

    from workbench.install_external import SSH_BLOCK_START, ssh_config_path

    try:
        config = ssh_config_path().read_text(encoding="utf-8")
    except OSError:
        config = ""
    if SSH_BLOCK_START not in config:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=f"{ssh_config_path()} has no managed block for {' '.join(hosts)}.",
            fix="./install.sh --role=external",
        )

    status = tailnet.read_status(tailnet.external_socket())
    if isinstance(status, str) or not status.running:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail=f"Routing {' '.join(hosts)}; the home daemon is not up to say where to.",
        )
    matched = sorted(
        name for name in status.peers if any(fnmatch.fnmatch(name, pattern) for pattern in hosts)
    )
    online = [name for name in matched if status.peers[name]]
    if not online:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=(
                f"{' '.join(hosts)} matches no machine online on the home tailnet"
                + (f" ({', '.join(matched)} are offline)." if matched else ".")
            ),
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.OK,
        detail=f"Reaches {', '.join(online)}.",
    )


#: The registry name of the backend that knows how to talk to a model served
#: here. A node's whole job is to answer for it, so the check below asks that
#: backend rather than reimplementing a probe — the same reason
#: `check_agent_credential` asks whichever backend is configured.
INFERENCE_BACKEND = "local"


def check_head() -> Check:
    """Whether this node knows which head to report to.

    Not a failure when it does not: a node with no head still serves models
    perfectly well, it is simply invisible until someone points a head at it by
    hand. Saying so is the whole job — an unregistered node is otherwise a
    machine that works and that nothing uses.
    """
    key = "head"
    title = "This node reports to a head"

    configured = head_url()
    if configured is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail="No head configured, so nothing knows this node exists.",
            fix="./install.sh --role=node --head <the URL you open Workbench on>",
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.OK,
        detail=f"Registering with {configured} on every deploy.",
    )


def check_inference_node() -> Check:
    """Whether any registered node will actually answer right now.

    A head's version of the question a node asks about itself, and it exists
    because of where the failure lands otherwise: the head is configured
    perfectly, the node is registered, and every run fails at the first request
    because the machine is asleep or has moved network. Probing here says so
    before a run needs it.
    """
    from workbench.database.db import session_scope
    from workbench.nodes import INFERENCE, inference_endpoint, known_nodes

    key = "inference-node"
    title = "A worker node is answering"

    try:
        with session_scope() as db:
            registered = known_nodes(db)
            known = len(registered)
            # Read before probing: a node that is up and simply not offering
            # inference is a different answer from one that did not answer, and
            # `inference_endpoint` cannot tell them apart because it skips the
            # first without ever making a request.
            offering = [node for node in registered if INFERENCE in (node.capabilities or [])]
            elsewhere = {
                node.name: ", ".join(node.capabilities or []) or "nothing"
                for node in registered
                if node not in offering
            }
            chosen = inference_endpoint(db) if offering else None
    except Exception as error:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail=f"The node list could not be read: {error}",
        )

    if not known:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=(
                "No worker nodes are registered, so runs use whatever "
                "WORKBENCH_INFERENCE_URL points at on this machine."
            ),
            fix="./install.sh --role=node --head <this Workbench's URL>   # on the node",
        )
    if not offering:
        # Registered, seen recently, and busy with something else — which is
        # what a node streaming a game looks like. A warning rather than a
        # failure: nothing is broken, and telling someone their node is down
        # while it is mid-game is how a report earns being skimmed.
        listed = "; ".join(f"{name} is offering {what}" for name, what in elsewhere.items())
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=(
                f"{known} node(s) are registered and none is offering inference "
                f"right now ({listed}). Runs on the local backend will fail "
                "until one does."
            ),
        )
    if chosen is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.FAIL,
            detail=(
                f"{len(offering)} node(s) offer inference and none answered. Runs on "
                "the local backend will fail until one does."
            ),
        )
    serving = f" serving {chosen.model}" if chosen.model else ""
    return Check(
        key=key,
        title=title,
        state=CheckState.OK,
        detail=f"{chosen.node} answers at {chosen.url}{serving}.",
    )


def _keys_match(private: str, public: str) -> bool | None:
    """Whether these two are halves of one keypair, or None if it cannot tell.

    Derived rather than trusted: the two are written together and could only
    disagree if something wrote them separately, which is exactly the sort of
    thing worth finding out from a check rather than from a push service.
    """
    try:
        import base64

        from cryptography.hazmat.primitives import serialization
        from py_vapid import Vapid01

        signer = Vapid01.from_string(private_key=private)
        if signer.public_key is None:
            return None
        derived = signer.public_key.public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        encoded = base64.urlsafe_b64encode(derived).decode().rstrip("=")
    except Exception:
        # A key this cannot parse is a separate problem, and one the push
        # itself will report far better than a guess here would.
        return None
    return encoded == public.strip().rstrip("=")


def check_notification_keys() -> Check:
    """Whether this machine can send a push notification at all.

    Nothing about this needs a person — unlike the tailnet and the agent's
    login, a VAPID keypair is generated locally by the installer — so a missing
    one is a re-run rather than a browser trip, and the fix says so.

    A warning rather than a failure: an install with no keys sends nothing and
    is otherwise completely fine. Reads the env file for the same reason the
    token check does — the keys live in a *unit's* environment, and a person
    running this by hand has no such thing.
    """
    key = "notification-keys"
    title = "This machine can send notifications"

    private = configured_setting("WORKBENCH_VAPID_PRIVATE_KEY")
    public = configured_setting("WORKBENCH_VAPID_PUBLIC_KEY")
    if isinstance(private, TokenUnreadable):
        return Check(key=key, title=title, state=CheckState.UNKNOWN, detail=private.message)

    if isinstance(public, TokenUnreadable):
        return Check(key=key, title=title, state=CheckState.UNKNOWN, detail=public.message)

    if private and public:
        matched = _keys_match(private, public)
        if matched is False:
            # Worth its own state because the symptom is otherwise a mystery:
            # subscribing works, the device appears, and every push is refused
            # by a service that will only say the token was bad.
            return Check(
                key=key,
                title=title,
                state=CheckState.FAIL,
                detail=(
                    "The push keys are not a pair — devices subscribe with one key and "
                    "this machine signs with another, so every notification is refused."
                ),
            )
        return Check(
            key=key,
            title=title,
            state=CheckState.OK,
            detail="Push keys are configured and match; devices can subscribe.",
        )
    if private or public:
        # Half a keypair is worse than none: a browser can subscribe against a
        # public key nothing can sign for, and every push it then waits for
        # silently never arrives.
        return Check(
            key=key,
            title=title,
            state=CheckState.FAIL,
            detail="Only half the push keypair is set, so subscriptions cannot be sent to.",
            fix="./install.sh",
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.WARN,
        detail="No push keys, so notifications are off. Nothing else is affected.",
        fix="./install.sh",
    )


def check_gpu() -> Check:
    """Whether this node has the thing it exists to lend, and what it is.

    A warning rather than a failure when there is no GPU: a node without one
    still serves, on the CPU, and is merely slow. What it must not be is
    silent, because "why does every run take twenty minutes" is a question
    nobody should have to answer from first principles.
    """
    key = "gpu"
    title = "This node has a GPU to lend"

    if shutil.which("nvidia-smi") is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail="No nvidia-smi here, so a model on this node runs on the CPU.",
            fix="sudo ubuntu-drivers install",
        )

    probe = _run(
        ["nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"]
    )
    if probe is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="nvidia-smi is installed but could not be run.",
        )
    if probe.returncode != 0:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=(
                "nvidia-smi did not answer. A driver installed since the last boot "
                "needs one before the card is usable."
            ),
        )

    first = probe.stdout.strip().splitlines()
    return Check(
        key=key,
        title=title,
        state=CheckState.OK,
        detail=first[0].strip() if first else "A GPU is present.",
    )


def check_inference_endpoint() -> Check:
    """Whether a model server answers here, and has the model configured.

    Asked of the backend rather than with a probe of its own, so the wording a
    node prints and the wording a head prints about that node come from one
    place — and so that swapping Ollama for llama-server changes neither.
    """
    from workbench.agents.registry import UnknownBackend, get_backend

    key = "inference-endpoint"
    title = "A model server is answering"

    backend = get_backend(INFERENCE_BACKEND)
    if isinstance(backend, UnknownBackend):
        return Check(key=key, title=title, state=CheckState.FAIL, detail=backend.message)

    status = backend.credential_status()
    if status.logged_in:
        return Check(key=key, title=title, state=CheckState.OK, detail=status.detail)
    state = CheckState.UNKNOWN if status.method == "unknown" else CheckState.FAIL
    return Check(key=key, title=title, state=state, detail=status.detail)


def _gaming_install_fix() -> str:
    """The command that installs whatever a gaming node's checks find missing.

    One place rather than two, since `check_steam` and `check_sunshine` both
    point at exactly this.
    """
    player = gaming_user() or "<the person>"
    return f"sudo ./install.sh --role=node --capabilities=inference,gaming --gaming-user={player}"


#: What Steam's own bootstrap leaves behind once it has actually run, relative
#: to the gaming account's home. Ubuntu's wrapper installs into
#: `debian-installation` and links `~/.steam/steam` to it.
STEAM_BOOTSTRAPPED = Path(".steam/steam/ubuntu12_32/steam")

#: Where Ubuntu's package puts `steam`. Named here rather than imported from
#: the node installer, so the doctor stays importable where it never ran.
STEAM_WRAPPER = Path("/usr/games/steam")

#: Written by Steam when somebody signs in, naming each account it remembers.
STEAM_LOGINS = Path(".steam/steam/config/loginusers.vdf")


def check_steam() -> Check:
    """Whether Steam is ready to play on: installed, has run, and is signed in.

    "Installed" alone was the whole check once, and it was green for the entire
    time Steam had never run at all - the package was there, and its first
    launch was a dialog on a screen nobody could see. The three states after
    installation are different problems with different fixes, so they are told
    apart.

    A warning at worst, matching `check_gpu`'s reasoning: a gaming node without
    a working Steam still lends its GPU to inference perfectly well.
    """
    key = "steam"
    title = "Steam is ready"

    # By path as well as PATH: see `install_node.STEAM_BINARY` for why.
    if shutil.which("steam") is None and not STEAM_WRAPPER.exists():
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail="Steam is not installed, so there is nothing here for Sunshine to stream.",
            fix=_gaming_install_fix(),
        )

    player = gaming_user()
    ran = False
    try:
        home = Path(pwd.getpwnam(player).pw_dir) if player else None
        ran = home is not None and (home / STEAM_BOOTSTRAPPED).exists()
        logins = (home / STEAM_LOGINS).read_text(errors="replace") if ran and home else ""
    except KeyError, PermissionError:
        # Mode 0750 homes are Ubuntu's default, and the doctor often runs as
        # the service account: not being able to look is not a missing Steam.
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="Steam is installed; the gaming account's home could not be read from here.",
        )
    except OSError:
        logins = ""

    if not ran:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail="Steam is installed but has never run, so there is nothing to stream yet.",
            fix=f"sudo -iu {player or '<the person>'} systemctl --user start workbench-steam",
        )

    names = re.findall(r'"PersonaName"\s+"([^"]*)"', logins)
    if not names:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail="Steam is running but nobody has signed in.",
            fix="Open a stream and scan Steam's sign-in QR code with the Steam app's Guard tab.",
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.OK,
        detail=f"Signed in as {', '.join(names)}.",
    )


def check_sunshine() -> Check:
    """Whether Sunshine is installed on a gaming node."""
    key = "sunshine"
    title = "Sunshine is installed"

    if shutil.which("sunshine") is not None:
        return Check(
            key=key, title=title, state=CheckState.OK, detail="Sunshine is on this machine."
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.WARN,
        detail="Sunshine is not installed, so this node cannot stream to anything.",
        fix=_gaming_install_fix(),
    )


def check_render_session() -> Check:
    """Whether this gaming node currently has something for Sunshine to
    capture.

    `UNKNOWN` rather than a guess when it cannot be answered at all (nobody
    playing, or the `gamescope` backend, still unimplemented) — see
    `render.render_session_is_up()`'s own docstring for the real probe this
    now runs for the default `x11-dummy` backend.
    """
    from workbench import render

    key = "render-session"
    title = "A render surface is up"

    up = render.render_session_is_up()
    if up is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="Whether a render surface is running could not be determined.",
        )
    if up:
        return Check(
            key=key, title=title, state=CheckState.OK, detail="A render surface is running."
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.WARN,
        detail="No render surface is running, so a stream would have nothing to show.",
    )


def check_display_never_blanks() -> Check:
    """Whether the render surface will go black on its own.

    Asked of the running server, not read from its configuration: the two
    disagree for exactly as long as a server that predates the configuration
    keeps running. Xorg's defaults blank after ten idle minutes and then power
    the "monitor" off, and a stream carries no local input - so a node went
    black ten minutes into a session that was only being watched, and the
    black frame looked exactly like a broken client.
    """
    from workbench import render

    key = "display-never-blanks"
    title = "The render surface never blanks"

    blanks = render.display_blanks()
    if blanks is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="The X server could not be asked (not running, or no xset).",
        )
    if not blanks:
        return Check(
            key=key,
            title=title,
            state=CheckState.OK,
            detail="Screen saver and DPMS are off.",
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.WARN,
        detail="The X server will blank after idling, and a stream of it will show black.",
        fix="DISPLAY=:0 " + " ".join(render.XSET_NEVER_BLANK),
    )


def _sunshine_config_dir() -> Path | None:
    """Where the gaming user's Sunshine state lives, or None if there is no
    gaming user to ask about."""
    player = gaming_user()
    if not player:
        return None
    try:
        account = pwd.getpwnam(player)
    except KeyError:
        return None
    return Path(account.pw_dir) / ".config" / "sunshine"


def check_sunshine_paired() -> Check:
    """Whether anything has paired with Sunshine yet.

    Pairing is a one-time browser action against Sunshine's own web UI, the
    same shape as the tailnet login and the agent credential — so `WARN` with
    no `fix` command, exactly as those report, rather than a command nobody
    can run for someone else.

    This used to be a permanent `UNKNOWN` with a TODO, because Sunshine's
    paired-client state had not been found on a real install. It is
    `sunshine_state.json`, beside `apps.json`, and the clients are
    `root.named_devices` — each with the name the person typed into Moonlight,
    which is worth reporting rather than just counting: "paired with roth"
    answers a question "1 client paired" only half answers.
    """
    key = "sunshine-paired"
    title = "Sunshine has a paired client"

    if shutil.which("sunshine") is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="Sunshine is not installed, so there is nothing to pair with yet.",
        )

    config_dir = _sunshine_config_dir()
    state = config_dir / "sunshine_state.json" if config_dir else None
    if state is None or not state.is_file():
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=(
                "Nothing has paired with Sunshine yet, so no client can stream from here. "
                "Pair one at https://<this node>:47990."
            ),
        )

    try:
        devices = json.loads(state.read_text()).get("root", {}).get("named_devices", [])
    except OSError, ValueError:
        # Mode 0600 in the gaming user's home, so a person running the doctor
        # as themselves cannot read it. `unknown`, never `fail` — the same
        # reasoning as the pull request token's check: the unreadable state is
        # the correct one, and telling someone their pairing is gone when it
        # is fine is worse than saying nothing.
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="Sunshine's paired-client state could not be read from this account.",
        )

    names = [device.get("name", "?") for device in devices if device.get("enabled") != "false"]
    if not names:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=(
                "Nothing has paired with Sunshine yet, so no client can stream from here. "
                "Pair one at https://<this node>:47990."
            ),
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.OK,
        detail=f"Paired with {', '.join(sorted(names))}.",
    )


#: What Sunshine writes when it has picked an encoder, one line per codec.
#: `[nvenc]`, `[vaapi]`, `[software]` — the bracketed name is the encoder
#: family, and `software` is the one that means the GPU is not being used.
_ENCODER_LINE = re.compile(r"Found (\S+) encoder: (\S+) \[(\S+)\]")


def check_stream_encoder() -> Check:
    """Whether the last stream actually used the GPU this node exists for.

    This is the check that would have caught the real thing. Sunshine probes
    every encoder at stream time, logs each failure under its own "you can
    safely ignore those errors" banner, and falls through to `libx264` on the
    CPU. The stream *works* — it is smooth, it is the right resolution, and
    nothing anywhere is red — so a gaming node can spend months software-
    encoding on a machine bought for its graphics card.

    What made it silent was that the fallback is a feature: it is exactly what
    you want on a node with no GPU. The only way to tell the two apart is to
    ask what was chosen, which nothing did.

    Here it cost an entire driver series. Sunshine's ffmpeg wanted NVENC API
    13.1 and the installed driver offered 13.0, which is one `apt install`
    away and completely invisible from `nvidia-smi`, whose output is happy and
    correct in both cases.
    """
    key = "stream-encoder"
    title = "Streams are encoded on the GPU"

    if shutil.which("sunshine") is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="Sunshine is not installed, so nothing has chosen an encoder here.",
        )

    config_dir = _sunshine_config_dir()
    log = config_dir / "sunshine.log" if config_dir else None
    if log is None or not log.is_file():
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="Sunshine has no log here yet, so no stream has chosen an encoder.",
        )

    try:
        found = _ENCODER_LINE.findall(log.read_text(errors="replace"))
    except OSError:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="Sunshine's log could not be read from this account.",
        )

    if not found:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="No stream has started since Sunshine last started, so nothing has been chosen.",
        )

    # The last one wins: the log is append-only across restarts, and what
    # matters is what this machine is doing now, not what it did in August.
    codec, encoder, family = found[-1]
    if family == "software":
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=(
                f"The last stream encoded {codec} with {encoder} on the CPU, not the GPU. "
                "Sunshine falls back silently, so streaming still works and looks fine."
            ),
            fix="sudo ubuntu-drivers install",
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.OK,
        detail=f"{codec} is encoded by {encoder} [{family}].",
    )


#: The unit `install_node.install_client()` writes. Named here rather than
#: imported, because the doctor must stay importable on a machine where the
#: installer never ran.
CLIENT_UNIT = "workbench-client.service"


def check_client_installed() -> Check:
    """Whether this client node has the thing it exists to run."""
    key = "client-installed"
    title = "The streaming client is installed"

    if shutil.which("moonlight") is not None:
        return Check(
            key=key,
            title=title,
            state=CheckState.OK,
            detail="Moonlight Embedded is on this machine.",
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.WARN,
        detail="Moonlight Embedded is not installed, so this node cannot show anything.",
        fix="sudo ./install.sh --role=node --capabilities=client",
    )


def check_stream_host() -> Check:
    """Whether this client knows which machine to put on its screen."""
    key = "stream-host"
    title = "This client knows what to stream"

    host = stream_host()
    if host:
        return Check(key=key, title=title, state=CheckState.OK, detail=f"Streaming from {host}.")
    return Check(
        key=key,
        title=title,
        state=CheckState.WARN,
        detail="No stream host recorded, so the client unit was never written.",
        fix="sudo ./install.sh --role=node --capabilities=client --stream-host <machine>",
    )


def check_client_unit() -> Check:
    """Whether the client unit is installed and what it is doing.

    Replaced an earlier check that read back which decoder the last stream
    chose. That worked for `moonlight-qt` and matches nothing here: Moonlight
    Embedded writes nothing to its journal while streaming, so the check could
    only ever report `unknown`. A check that cannot match is a decoration -
    which is the same criticism this file already makes of a permanent TODO.
    """
    key = "client-unit"
    title = "The client unit is installed"

    probe = _run(["systemctl", "is-enabled", CLIENT_UNIT])
    if probe is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="systemctl could not be run here.",
        )
    if probe.returncode != 0:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=f"{CLIENT_UNIT} is not installed, so nothing streams at boot.",
            fix="sudo ./install.sh --role=node --capabilities=client",
        )

    # "Running", never "streaming": `is-active` knows the process is alive and
    # nothing about whether a picture is leaving it. This said "streaming now"
    # for twelve days about a client that had never connected.
    active = _run(["systemctl", "is-active", CLIENT_UNIT])
    running = active is not None and active.stdout.strip() == "active"
    return Check(
        key=key,
        title=title,
        state=CheckState.OK,
        detail=("Enabled and running." if running else "Enabled, not running right now."),
    )


#: A television is reached by one cable, and the sound has to go down it.
#: PipeWire's own default on a Raspberry Pi is the 3.5mm analogue jack, which
#: on a client node is always wrong - and silently so: the stream carries
#: perfect audio to a socket with nothing plugged into it. Hit twice on real
#: hardware, once per Pi, because nothing anywhere reported it.
def check_client_audio() -> Check:
    """Whether sound will leave by the same cable as the picture."""
    key = "client-audio"
    title = "Sound leaves by HDMI"

    probe = _run(["wpctl", "status"])
    if probe is None or probe.returncode != 0:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="The audio devices could not be read from this account.",
        )

    for line in probe.stdout.splitlines():
        # The default sink is the one wpctl marks with an asterisk.
        if "*" not in line or "." not in line:
            continue
        if "hdmi" in line.lower():
            return Check(
                key=key, title=title, state=CheckState.OK, detail="The default sink is HDMI."
            )
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=(
                f"The default sink is not HDMI ({line.strip().lstrip('│ *')}), so the stream "
                "plays video in silence."
            ),
        )

    return Check(
        key=key,
        title=title,
        state=CheckState.UNKNOWN,
        detail="No default audio sink was reported.",
    )


#: Additional questions asked only of a node declared for gaming, on top of
#: everything every other node already answers. A node that never said
#: `--capabilities=inference,gaming` gets none of these — the same reasoning
#: that keeps `check_inference_node` off a head that never asked for one.
GAMING_CHECKS = (
    check_steam,
    check_sunshine,
    check_render_session,
    check_display_never_blanks,
    check_sunshine_paired,
    check_stream_encoder,
)


def check_fan_control() -> Check:
    """Whether this machine's fan runs on temperature or runs constantly.

    Reports rather than fixes, and says `unknown` rather than `ok` when no fan
    was declared — a node with no fan, or one wired straight to 5V with no
    control line, has nothing to manage and should not be told it is missing
    something.

    The failure worth catching is the *configured but wrong* one: an overlay
    naming a pin that controls nothing looks exactly like working thermal
    management. So this asks the kernel whether a cooling device actually
    registered, not whether the line is in `config.txt`.
    """
    key = "fan-control"
    title = "The fan runs only when it is needed"

    pin = fan_gpio()
    if pin is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="No fan GPIO recorded, so nothing here manages a fan.",
        )

    devices = sorted(Path("/sys/class/thermal").glob("cooling_device*"))
    for device in devices:
        try:
            kind = (device / "type").read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if kind != "gpio-fan":
            continue
        try:
            current = (device / "cur_state").read_text(encoding="utf-8").strip()
        except OSError:
            current = "?"
        spinning = "spinning now" if current not in {"0", "?"} else "idle"
        return Check(
            key=key,
            title=title,
            state=CheckState.OK,
            detail=f"Thermal governor owns GPIO{pin}; the fan is {spinning}.",
        )

    return Check(
        key=key,
        title=title,
        state=CheckState.WARN,
        detail=(
            f"GPIO{pin} is recorded but no gpio-fan cooling device registered, so the fan "
            "is not under thermal control. A reboot is needed after the overlay is written."
        ),
    )


#: Asked only of a node declared for `client` - the television's end of the
#: link `GAMING_CHECKS` describes from the other side.
#: Where the kernel reports each radio's block state. See `enable_bluetooth`
#: in the node installer for why a client node's radio arrives blocked.
RFKILL_DIR = Path("/sys/class/rfkill")


def check_bluetooth() -> Check:
    """Whether a controller could pair with this client at all.

    Read from sysfs rather than `rfkill` or `bluetoothctl`, so it answers the
    same whoever runs it. Raspberry Pi OS soft-blocks the radio by default and
    restores the block at every boot, which surfaced only as `bluetoothctl
    power on` failing with a generic error while a controller waited.
    """
    key = "bluetooth"
    title = "Bluetooth is on, for a controller"

    try:
        radios = [
            radio
            for radio in RFKILL_DIR.iterdir()
            if (radio / "type").read_text().strip() == "bluetooth"
        ]
    except OSError:
        radios = []
    if not radios:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="No Bluetooth radio is visible here.",
        )

    blocked = [
        radio.name
        for radio in radios
        if (radio / "soft").read_text().strip() != "0"
        or (radio / "hard").read_text().strip() != "0"
    ]
    if blocked:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail="The Bluetooth radio is blocked, so no controller can pair with this client.",
            fix="sudo rfkill unblock bluetooth && bluetoothctl power on",
        )
    return Check(key=key, title=title, state=CheckState.OK, detail="The radio is unblocked.")


CLIENT_CHECKS = (
    check_client_installed,
    check_stream_host,
    check_client_unit,
    check_client_audio,
    check_bluetooth,
    check_fan_control,
)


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

    probe = _run(["lsblk", "-b", "-J", "-o", "NAME,PATH,SIZE,TYPE,MOUNTPOINT"])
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


HEAD_CHECKS = (
    check_deployment,
    check_home_directory,
    check_agent_credential,
    check_agent_state,
    check_remote_control_unit,
    check_remote_control_login,
    check_git_identity,
    check_snapshot_source,
    check_deploy_key,
    check_github_token,
    check_github_token_works,
    check_owner_github_tokens,
    check_notification_keys,
    check_tailnet,
    check_tailscale_serve,
    check_disk_allocated,
)

#: What a node is asked instead. Most of the list above is about work a node
#: does not do: it holds no credential because it runs no agent, makes no
#: commits, opens no pull requests, and publishes no web app. Answering those
#: anyway would fill a node's report with failures that are all correct and
#: none actionable, which is the fastest way to teach someone to skim it.
#: What every node answers, whatever it was installed to do. Deliberately
#: small: a node is a machine that can be reached, kept up to date and asked
#: what it is. Everything else is a capability and has its own list.
NODE_CHECKS = (
    check_deployment,
    check_home_directory,
    check_tailnet,
    check_head,
    check_disk_allocated,
)

#: What an external machine is asked. No deployment, no account, no head to
#: report to: only whether it can get home, which is the one thing it is for.
EXTERNAL_CHECKS = (
    check_home_tailnet,
    check_home_ssh_route,
)

#: Asked only of a node declared for `inference`. These used to be in
#: `NODE_CHECKS`, which meant a client node with no GPU and no model server
#: reported a missing card and a dead endpoint - both correct, neither
#: actionable, which is the fastest way to teach someone to skim the one
#: report that matters.
INFERENCE_CHECKS = (
    check_gpu,
    check_inference_endpoint,
)


def checks_for_this_machine() -> tuple[Callable[[], Check], ...]:
    """Which list applies here. See `config.role()` for how that is decided.

    The head gains one question only when it is configured to use a local
    model: whether a node will answer. Asking it unconditionally would put a
    warning about worker nodes on every machine that has never wanted one.
    """
    if is_external():
        return EXTERNAL_CHECKS
    if is_node():
        checks = NODE_CHECKS
        if is_inference_node():
            checks = (*checks, *INFERENCE_CHECKS)
        if is_gaming_node():
            checks = (*checks, *GAMING_CHECKS)
        if is_client_node():
            checks = (*checks, *CLIENT_CHECKS)
        return checks
    if default_agent_backend() == INFERENCE_BACKEND:
        return (*HEAD_CHECKS, check_inference_node)
    return HEAD_CHECKS


#: The checks that need to reach the network, skipped by `--offline`.
#:
#: `github-token` is deliberately not here. Whether the token is installed at
#: all is answerable from the filesystem, and it needs to be, because the page
#: banner probes with `--offline` — a machine that cannot open pull requests
#: should say so on every page, not only to whoever thinks to run the doctor.
NETWORK_CHECKS = frozenset(
    {"deploy-key", "github-token-works", "github-owner-tokens", "inference-node"}
)


def run_checks(*, network: bool = True) -> list[Check]:
    """Every check, in order. Never raises; a broken check is `UNKNOWN`."""
    results = []
    for check in checks_for_this_machine():
        try:
            result = check()
        except Exception:
            # A doctor that crashes tells you less than one that says it could
            # not tell. The traceback still reaches the journal.
            logger.exception("check %s could not be completed", check.__name__)
            results.append(
                Check(
                    key=check.__name__.removeprefix("check_").replace("_", "-"),
                    title=check.__name__,
                    state=CheckState.UNKNOWN,
                    detail="This check could not be completed.",
                )
            )
            continue
        if not network and result.key in NETWORK_CHECKS:
            continue
        results.append(result)
    return results


# --- Reporting ----------------------------------------------------------------

#: How each state is painted and labelled. The label is padded to one width so
#: the details line up down the page, which is what makes a list of eight
#: checks scannable rather than something to read.
_PRESENTATION = {
    CheckState.OK: (GREEN, "ok  "),
    CheckState.WARN: (YELLOW, "warn"),
    CheckState.FAIL: (RED, "FAIL"),
    CheckState.UNKNOWN: (YELLOW, "?   "),
}


def report(checks: Sequence[Check]) -> None:
    """Print every check, then repeat only the ones with something to do.

    The repetition is deliberate. The list above is the state of the machine;
    the list below is a to-do list someone can work through without picking
    the actionable lines back out of it.
    """
    account = running_account().pw_name
    where = instance() or "production"
    logger.info("\n%s", paint(BOLD, f"==> Workbench doctor ({where}, as {account})"))

    for check in checks:
        colour, label = _PRESENTATION[check.state]
        logger.info("    %s  %s", paint(colour, label), check.title)
        logger.info("          %s", check.detail)

    outstanding = [check for check in checks if check.state in (CheckState.FAIL, CheckState.WARN)]
    if not outstanding:
        return

    logger.info("\n%s", paint(BOLD, "==> What is left to do"))
    for check in outstanding:
        logger.info("    %s", check.title)
        # Not every outstanding thing is a single command — a deploy key is a
        # public half to paste into a browser, which lives in the detail. This
        # deliberately does not filter on `fix`: a FAIL silently missing from
        # the list of things to do is worse than a slightly longer list.
        logger.info("        %s", paint(BOLD, check.fix) if check.fix else check.detail)


def as_payload(checks: Sequence[Check]) -> JsonObject:
    """The machine-readable form, read by the web tier over a process boundary."""
    return {
        "instance": instance() or "production",
        "account": running_account().pw_name,
        "checks": [
            {
                "key": check.key,
                "title": check.title,
                "state": check.state.value,
                "detail": check.detail,
                "fix": check.fix,
            }
            for check in checks
        ],
    }


# --- Entry point --------------------------------------------------------------

FLAGS = ("--json", "--offline", "--login")


def _login() -> int:
    """Hand over to whatever signs the configured backend in.

    An `execv` rather than a subprocess: this is an interactive browser login,
    and putting a parent process between a person and a terminal that wants to
    draw a prompt has no upside.
    """
    from workbench.agents.registry import UnknownBackend, get_backend

    backend = get_backend()
    if isinstance(backend, UnknownBackend):
        logger.error("%s %s", paint(RED, "error:"), backend.message)
        return 1

    command = backend.credential_status().login_command
    if not command:
        logger.error(
            "%s The %s backend cannot be signed in from here.", paint(RED, "error:"), backend.name
        )
        return 1

    account = running_account()
    expected = service_account()
    if repo_root() == deployment_root() and account.pw_name != expected:
        # The credential lands in whichever home this runs from, and the unit
        # reads the service account's. Signing in as the wrong user produces a
        # credential nothing will ever use, and a doctor that still says FAIL.
        logger.error(
            "%s This is %s's deployment, but you are %s. Sign in as the account the units run as:\n"
            "       sudo -iu %s %s -m workbench.doctor --login",
            paint(RED, "error:"),
            expected,
            account.pw_name,
            expected,
            sys.executable,
        )
        return 1

    logger.info("Handing over to: %s\n", " ".join(command))
    try:
        os.execv(command[0], list(command))
    except OSError as error:
        logger.error("%s could not run %s: %s", paint(RED, "error:"), command[0], error)
        return 1


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    unknown = [argument for argument in arguments if argument not in FLAGS]
    if unknown:
        configure_console_logging()
        logger.error("%s unknown option %s", paint(RED, "error:"), unknown[0])
        logger.info("usage: python -m workbench.doctor [--json] [--offline] [--login]")
        return 2

    as_json = "--json" in arguments

    if as_json:
        # stdout is the interface in this mode, so logging goes to stderr. A
        # library warning on the wrong stream would corrupt the payload, and
        # the caller parsing it is a web request that cannot ask what happened.
        logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="%(message)s")
    else:
        configure_console_logging()

    if "--login" in arguments:
        return _login()

    checks = run_checks(network="--offline" not in arguments)

    if as_json:
        sys.stdout.write(json.dumps(as_payload(checks)))
    else:
        report(checks)

    return 1 if any(check.failed for check in checks) else 0


if __name__ == "__main__":
    raise SystemExit(main())


# --- The web-facing half ------------------------------------------------------
#
# The install says these things once. Nobody re-reads a terminal, and the state
# they describe changes long afterwards — a credential expires, a serve mapping
# is reset. So the app says them too, on every page, until they are fixed.


#: Which findings are worth interrupting a page for. Deliberately not all of
#: them: an unset git identity or an unauthorised deploy key breaks a *run*,
#: and a run says so where it happens. These two are the ones that make every
#: page misleading — a task tree offering to start an agent that cannot
#: authenticate, and an app that looks published and is reachable from nowhere.
BANNER_KEYS = ("agent-credential", "tailscale-serve")

#: Long enough that a page load never waits on a probe the last one just did,
#: short enough that fixing the problem clears the banner while the person who
#: fixed it is still looking at the page.
PAGE_STATUS_TTL_SECONDS = 60

#: Bounded well below any patience a browser has. On expiry the page renders
#: with no banner rather than late — see `_probe_page_warnings`.
PAGE_STATUS_TIMEOUT_SECONDS = 15


@dataclass(frozen=True)
class PageWarning:
    """One finding, in the shape a template wants."""

    key: str
    title: str
    detail: str
    fix: str | None

    #: A failure rather than a warning. Drives the styling, and nothing else.
    urgent: bool


def page_warnings() -> tuple[PageWarning, ...]:
    """What every page should be saying, at most `PAGE_STATUS_TTL_SECONDS` stale.

    Stale-while-revalidate: an expired answer is still served, and the probe
    that replaces it runs behind the request rather than in front of it. The
    probe is a subprocess that takes about 2.6 seconds on the server, so a TTL
    that made the unlucky request wait turned every page opened after a minute
    away into a 50x slower one. The warnings were always allowed to be a minute
    out of date; what was not acceptable is somebody waiting for the refresh.

    Only the very first request of a process waits, because there is nothing
    stale to serve yet.

    Contrast `app.deployed_revision`, which caches for the life of the process
    and argues it is safe *because* a running process cannot change revision.
    That reasoning does not transfer. The whole point of this is that someone
    goes and fixes the thing while the process keeps running, so the answer
    must go on changing.
    """
    return _page_warnings_cache().get()


class _PageWarningsCache:
    """The last answer, when it was asked, and whether a refresh is in flight.

    Guarded by a lock because FastAPI renders sync routes on a threadpool, and
    two requests finding the same expired answer must start one probe, not two.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._first_probe = threading.Lock()
        self._answer: tuple[PageWarning, ...] | None = None
        self._asked_at = 0.0
        self._refresh: threading.Thread | None = None

    def get(self) -> tuple[PageWarning, ...]:
        with self._lock:
            answer = self._answer
            if answer is not None:
                expired = time.monotonic() - self._asked_at >= PAGE_STATUS_TTL_SECONDS
                if expired and self._refresh is None:
                    self._refresh = threading.Thread(
                        target=self._ask, name="page-warnings", daemon=True
                    )
                    self._refresh.start()
                return answer

        # Nothing to serve yet. Concurrent first requests share one probe.
        with self._first_probe:
            with self._lock:
                if self._answer is not None:
                    return self._answer
            return self._ask()

    def _ask(self) -> tuple[PageWarning, ...]:
        answer = _probe_page_warnings()
        with self._lock:
            self._answer = answer
            self._asked_at = time.monotonic()
            self._refresh = None
        return answer

    def settle(self) -> None:
        """Wait for a refresh in flight. For tests, which need to see it land."""
        with self._lock:
            refresh = self._refresh
        if refresh is not None:
            refresh.join()


@cache
def _page_warnings_cache() -> _PageWarningsCache:
    return _PageWarningsCache()


def _probe_page_warnings() -> tuple[PageWarning, ...]:
    """Ask a subprocess, because the answer needs a backend and this is the web.

    The web process must never pull a vendor SDK into its import graph — see
    CLAUDE.md and `agents/tests/test_seam.py`. Importing the registry here is
    fine, but *calling* it would load ~100MB of vendor code into uvicorn to
    answer a question asked once a minute. A process boundary keeps that where
    it belongs, and matches what `git/revision.py` and `runs/executors.py`
    already do: subprocess, explicit timeout, never raises.
    """
    try:
        probe = subprocess.run(
            [sys.executable, "-m", "workbench.doctor", "--json", "--offline"],
            capture_output=True,
            text=True,
            timeout=PAGE_STATUS_TIMEOUT_SECONDS,
            cwd=repo_root(),
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        logger.warning("could not check setup state: %s", error)
        return ()

    # Note what is *not* checked: the return code. The doctor exits 1 whenever
    # anything failed, which is precisely when there is something to show —
    # treating non-zero as unreadable would blank the banner exactly when it
    # was needed.
    try:
        payload = json.loads(probe.stdout)
    except json.JSONDecodeError:
        logger.warning("setup check returned no readable status")
        return ()

    return tuple(
        PageWarning(
            key=check["key"],
            title=check["title"],
            detail=check["detail"],
            fix=check.get("fix"),
            urgent=check["state"] == CheckState.FAIL,
        )
        for check in payload.get("checks", [])
        if check["key"] in BANNER_KEYS and check["state"] in (CheckState.FAIL, CheckState.WARN)
    )
