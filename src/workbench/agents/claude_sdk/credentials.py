"""The login: whether it is there, when it expires, and who it belongs to."""

import json
import logging
import shutil
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import claude_agent_sdk

from workbench.agents.protocol import (
    CREDENTIAL_API_KEY,
    CREDENTIAL_NONE,
    CREDENTIAL_SUBSCRIPTION,
    CREDENTIAL_UNKNOWN,
    CredentialStatus,
)
from workbench.config.agent import agent_environment, bills_subscription
from workbench.jsontypes import JsonObject, JsonValue

logger = logging.getLogger(__name__)


BACKEND_NAME = "claude"
#: How long to wait for the credential probe. It is an offline read of a file
#: in a home directory — measured at well under a second — so anything near
#: this bound means the CLI is wedged, and a health check must not hang on it.
AUTH_PROBE_TIMEOUT_SECONDS = 20


def cli_path() -> str | None:
    """Where the CLI this backend would actually run lives.

    The SDK bundles a binary and prefers it over anything on `PATH`, so asking
    `PATH` first would happily report a different Claude to the one a run uses
    — which is the one way this check could be worse than no check. Derived
    from the package's own location rather than by constructing a transport,
    because building one needs a live connection's worth of arguments.

    This is the only SDK-internal knowledge in the file, and it is here for the
    same reason everything else vendor-shaped is: nothing above the seam may
    know that a bundled binary exists.
    """
    bundled = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
    if bundled.is_file():
        return str(bundled)
    return shutil.which("claude")


def _unknown_credential(detail: str) -> CredentialStatus:
    """A probe that could not be made. Deliberately not a failure — see the
    note on `CREDENTIAL_UNKNOWN` in `protocol.py`."""
    return CredentialStatus(
        backend=BACKEND_NAME,
        logged_in=False,
        method=CREDENTIAL_UNKNOWN,
        detail=detail,
    )


#: The subscription credential, relative to the home directory of whoever the
#: probe runs as. Read directly because `auth status` does not report it: that
#: command answers "which account, by what method", which stays true for weeks
#: after the credential itself has stopped working.
CREDENTIAL_PATH = (".claude", ".credentials.json")
#: The key the OAuth pair lives under. Anything else in that file — an API key
#: entry, a future scheme — is not a subscription window and is left alone.
OAUTH_KEY = "claudeAiOauth"


@dataclass(frozen=True)
class CredentialWindow:
    """How long the credential on disk has left, as far as it can be read.

    Both fields default to None, and that is the important state rather than a
    tidy default: "the window could not be read" must never be mistaken for
    "the window is fine". Every caller treats None as no opinion, so a file
    that moves, gains a format, or is unreadable under a tighter sandbox
    degrades this check to silence rather than to a false alarm.
    """

    expires_at: datetime | None = None
    renewable_until: datetime | None = None

    def renewal_lapsed(self) -> bool:
        """Whether unattended renewal is already impossible.

        False when nothing could be read, for the reason above.
        """
        return self.renewable_until is not None and self.renewable_until <= datetime.now(UTC)


def _moment(value: JsonValue) -> datetime | None:
    """One of the file's timestamps as a datetime, or None if it is not one.

    Milliseconds, unlike the seconds the SDK hands to `runs.rate_limits` — the
    two sources disagree, which is exactly why neither guesses.
    """
    if not isinstance(value, int | float) or isinstance(value, bool):
        return None
    try:
        return datetime.fromtimestamp(value / 1000, tz=UTC)
    except OverflowError, OSError, ValueError:
        logger.warning("Uninterpretable credential expiry: %r", value)
        return None


def _credential_window_at(path: Path) -> CredentialWindow:
    """Shared by the default login and a named one — see the two callers.

    Never raises and never guesses. The file belongs to the vendor, so it may
    be absent (an API key, a long-lived token, a machine nobody has signed in
    on) or shaped differently tomorrow, and either way an empty window is the
    honest answer.
    """
    try:
        payload = json.loads(path.read_text())
    except OSError, json.JSONDecodeError, UnicodeDecodeError:
        # Debug rather than warning: not having one of these is an ordinary
        # state, and the doctor reports the silence itself where it matters.
        logger.debug("no readable credential window at %s", path)
        return CredentialWindow()

    oauth = payload.get(OAUTH_KEY) if isinstance(payload, dict) else None
    if not isinstance(oauth, dict):
        return CredentialWindow()

    return CredentialWindow(
        expires_at=_moment(oauth.get("expiresAt")),
        renewable_until=_moment(oauth.get("refreshTokenExpiresAt")),
    )


def read_credential_window(home: Path | None = None) -> CredentialWindow:
    """When the default login's credential expires, and how long it can renew
    itself. See `read_named_login_window` for the same question about a named
    login, which is not rooted at `home` the same way.

    Parameters
    ----------
    home : Path | None, default None
        Where `.claude` is; this account's home when omitted.

    Returns
    -------
    CredentialWindow
        When it expires, with the gaps left empty when nothing could be read.
    """
    return _credential_window_at((home or Path.home()).joinpath(*CREDENTIAL_PATH))


def read_named_login_window(config_dir: Path) -> CredentialWindow:
    """The same question as `read_credential_window`, for one named login.

    A named login's directory *is* its `CLAUDE_CONFIG_DIR` directly — unlike
    the default login, there is no nested `.claude` beneath it, because
    nothing ever points `CLAUDE_CONFIG_DIR` at `~`. See `config.service.claude_login_dir`.

    Parameters
    ----------
    config_dir : Path
        The login's configuration directory.

    Returns
    -------
    CredentialWindow
        When it expires, with the gaps left empty when nothing could be read.
    """
    return _credential_window_at(config_dir / CREDENTIAL_PATH[-1])


def _login_command(cli: str | None) -> tuple[str, ...]:
    """How a person signs this backend in.

    `--claudeai` is spelled out rather than left to the default: the other
    branch is `--console`, which authenticates perfectly and bills the metered
    API, and an instruction that lets someone pick it by accident is the same
    silent failure this whole check exists to catch.
    """
    return () if cli is None else (cli, "auth", "login", "--claudeai")


def read_credential(
    payload: JsonObject,
    cli: str | None = None,
    window: CredentialWindow | None = None,
) -> CredentialStatus:
    """Translate the CLI's `auth status` report into Workbench's vocabulary.

    Split out from the subprocess call so the mapping can be tested against
    real recorded payloads without a binary, which matters because the
    interesting cases here are the ones that are awkward to reproduce on
    demand.

    `window` is the second half of the answer and comes from a different
    source — see `read_credential_window`. It is optional so that the many
    cases where it says nothing (an API key, a signed-out machine) read the
    same as they did before.

    Parameters
    ----------
    payload : JsonObject
        The CLI's report.
    cli : str | None, default None
        The CLI it came from.
    window : CredentialWindow | None, default None
        When the login expires, if that is known.

    Returns
    -------
    CredentialStatus
        Whether the login works, and whose it is.
    """
    method = str(payload.get("authMethod") or "").strip()
    email, org = payload.get("email"), payload.get("orgName")
    account = (
        (email if isinstance(email, str) else "") or (org if isinstance(org, str) else "") or None
    )

    if method == "claude.ai":
        who = account or "this account"
        window = window or CredentialWindow()

        if window.renewal_lapsed():
            # The case this file could not see before, and the one that
            # actually happened: `auth status` still reports a perfectly good
            # claude.ai login, every run fails at authentication, and nothing
            # on the machine says the two are the same fact.
            return CredentialStatus(
                backend=BACKEND_NAME,
                logged_in=False,
                method=CREDENTIAL_SUBSCRIPTION,
                account=account,
                detail=(
                    f"The subscription login for {who} expired and can no longer renew "
                    "itself, so every run now fails to authenticate. Signing in again is "
                    "the only fix."
                ),
                login_command=_login_command(cli),
                expires_at=window.expires_at,
                renewable_until=window.renewable_until,
            )

        return CredentialStatus(
            backend=BACKEND_NAME,
            logged_in=True,
            method=CREDENTIAL_SUBSCRIPTION,
            account=account,
            detail=f"Signed in as {who}, billing a Claude subscription.",
            login_command=_login_command(cli),
            expires_at=window.expires_at,
            renewable_until=window.renewable_until,
        )

    if method == "api_key":
        source = str(payload.get("apiKeySource") or "an API key")
        if bills_subscription():
            # Reachable despite `agent_environment()` having stripped the
            # variables it knows about: a key can also arrive from a settings
            # file or an `apiKeyHelper`, which no amount of environment
            # scrubbing reaches. That is precisely the case worth shouting
            # about, because nothing visible in Workbench would change.
            return CredentialStatus(
                backend=BACKEND_NAME,
                logged_in=False,
                method=CREDENTIAL_API_KEY,
                account=account,
                detail=(
                    f"Authenticated by {source}, which bills the metered API rather than "
                    "the subscription this instance is configured for. Remove it, or set "
                    "WORKBENCH_BILLING=api to choose metered billing on purpose."
                ),
                login_command=_login_command(cli),
            )
        return CredentialStatus(
            backend=BACKEND_NAME,
            logged_in=True,
            method=CREDENTIAL_API_KEY,
            account=account,
            detail=f"Billing the metered API, authenticated by {source}.",
        )

    if not payload.get("loggedIn"):
        return CredentialStatus(
            backend=BACKEND_NAME,
            logged_in=False,
            method=CREDENTIAL_NONE,
            detail="Not signed in — no agent can run as this account yet.",
            login_command=_login_command(cli),
        )

    return _unknown_credential(
        f"The CLI reported an authentication method Workbench does not know: {method!r}."
    )


def credential_status_in(config_dir: Path | None) -> CredentialStatus:
    """What `ClaudeBackend.credential_status` asks, parameterised by login.

    `config_dir` is `None` for the default login — `agent_environment()`'s own
    `CLAUDE_CONFIG_DIR`, usually unset, resolving to `~/.claude` — and a named
    login's own directory otherwise. Split out so the doctor can ask this
    about the standing remote-control session's login without going through a
    `Backend`, which has no notion of "which login" beyond the one the rest of
    Workbench is configured to use.

    The exit code is ignored on purpose — a logged-out CLI answers 1 and still
    prints a perfectly good report on stdout, so treating non-zero as
    unreadable would turn the most important case into `unknown`.

    Parameters
    ----------
    config_dir : Path | None
        The login's directory, or `None` for the default login.

    Returns
    -------
    CredentialStatus
        Whether the login works, and whose it is.
    """
    cli = cli_path()
    if cli is None:
        return _unknown_credential(
            "The Claude CLI could not be found, so the credential was not checked."
        )

    env = agent_environment()
    if config_dir is not None:
        env["CLAUDE_CONFIG_DIR"] = str(config_dir)

    try:
        probe = subprocess.run(
            [cli, "auth", "status", "--json"],
            capture_output=True,
            text=True,
            timeout=AUTH_PROBE_TIMEOUT_SECONDS,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return _unknown_credential(
            f"The Claude CLI did not answer within {AUTH_PROBE_TIMEOUT_SECONDS}s."
        )
    except OSError as exc:
        return _unknown_credential(f"The Claude CLI could not be run: {exc}.")

    try:
        payload = json.loads(probe.stdout)
    except json.JSONDecodeError:
        logger.warning("Unreadable auth status from %s: %r", cli, probe.stdout[:200])
        return _unknown_credential("The Claude CLI did not report a readable status.")

    if not isinstance(payload, dict):
        return _unknown_credential("The Claude CLI did not report a readable status.")

    window = read_credential_window() if config_dir is None else read_named_login_window(config_dir)
    return read_credential(payload, cli, window)


def named_login_credential_status(config_dir: Path) -> CredentialStatus:
    """Whether one named login could authenticate right now, and on whose
    account — the question `check_agent_credential` already asks of the
    default login, asked instead of the standing remote-control session's own.

    Nothing today asks this of a login used for project runs; it did not need
    asking there because a run that cannot authenticate simply fails, loudly,
    on its own. A standing session has no such moment — it either answers to
    Remote Control or it sits there looking alive — which is exactly why this
    exists.

    Parameters
    ----------
    config_dir : Path
        The login's configuration directory.

    Returns
    -------
    CredentialStatus
        Whether the login works, and whose it is.
    """
    return credential_status_in(config_dir)
