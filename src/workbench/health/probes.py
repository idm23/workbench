"""How the checks look at the machine: commands, the running account and the units' settings."""

import logging
import os
import pwd
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from workbench.config.secrets import GITHUB_TOKEN_SETTING

logger = logging.getLogger(__name__)


#: Short enough that a wedged binary cannot hold a page load or an install
#: open, long enough that a cold start on a loaded box is not a false alarm.
PROBE_TIMEOUT_SECONDS = 20
#: The network probe is a TCP connection to github.com, so it gets its own,
#: larger bound and is skipped entirely by `--offline`.
NETWORK_TIMEOUT_SECONDS = 30
#: Where systemd reads the units' secrets from. Named here rather than taken
#: from the environment because that is the point: the token is in a *unit's*
#: environment, and a person running the doctor by hand has no such thing.
ENV_FILE = Path("/etc/workbench/env")


def run_probe(
    argv: Sequence[str], *, timeout: float = PROBE_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[str] | None:
    """Run a probe. Returns None when it could not be run at all.

    Never raises, and never checks the return code — several of the commands
    here answer non-zero while still saying something useful, so the caller
    decides what a failure means.

    Parameters
    ----------
    argv : Sequence[str]
        The command.
    timeout : float, default PROBE_TIMEOUT_SECONDS
        How long to wait, in seconds.

    Returns
    -------
    subprocess.CompletedProcess[str] | None
        The finished command, or `None` if it could not be run.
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
    `os.environ` — which is what `config.secrets.github_token()` does, correctly, for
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

    Parameters
    ----------
    name : str
        The setting.

    Returns
    -------
    ConfiguredToken
        Its value, that it is not set, or that it could not be read.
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
