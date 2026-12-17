"""Whether the agent's login works, and how long it has left."""

import json
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from workbench.agents.claude import ClaudeBackend
from workbench.agents.claude_sdk import credentials
from workbench.agents.claude_sdk.credentials import (
    CredentialWindow,
    read_credential,
    read_credential_window,
)
from workbench.agents.protocol import (
    CREDENTIAL_API_KEY,
    CREDENTIAL_NONE,
    CREDENTIAL_SUBSCRIPTION,
    CREDENTIAL_UNKNOWN,
)
from workbench.agents.tests.claude.credential_files import (
    SIGNED_IN,
    FakeProbe,
    a_credentials_file,
    in_hours,
)

SIGNED_OUT = {"loggedIn": False, "authMethod": "none", "apiProvider": "firstParty"}


API_KEY = {
    "loggedIn": True,
    "authMethod": "api_key",
    "apiProvider": "firstParty",
    "apiKeySource": "ANTHROPIC_API_KEY",
}


def test_the_window_is_read_from_the_file_in_milliseconds(tmp_path: Path) -> None:
    """Milliseconds, unlike the seconds the SDK reports for rate limits. Both
    numbers are plausible-looking epochs, so reading one as the other is a
    mistake that shows up as a date a thousand-fold wrong rather than a crash."""
    a_credentials_file(tmp_path, expiresAt=in_hours(8), refreshTokenExpiresAt=in_hours(300))

    window = read_credential_window(tmp_path)

    assert window.expires_at is not None
    assert timedelta(hours=7) < window.expires_at - datetime.now(UTC) < timedelta(hours=9)
    assert not window.renewal_lapsed()


def test_a_missing_credential_file_has_no_opinion(tmp_path: Path) -> None:
    """An API key, a long-lived token, or a machine nobody has signed in on.
    None of those are a lapsed window, and reporting one would be a false
    alarm on a machine that is working."""
    window = read_credential_window(tmp_path)

    assert window == CredentialWindow()
    assert not window.renewal_lapsed()


def test_an_unreadable_credential_file_has_no_opinion(tmp_path: Path) -> None:
    """The file belongs to the vendor and may gain a shape tomorrow. Silence
    is the honest answer; a guess would be a deadline nobody stated."""
    a_credentials_file(tmp_path)
    (tmp_path / ".claude" / ".credentials.json").write_text("not json at all")

    assert read_credential_window(tmp_path) == CredentialWindow()


def test_a_window_with_nonsense_timestamps_has_no_opinion(tmp_path: Path) -> None:
    """A window with nonsense timestamps has no opinion."""
    a_credentials_file(tmp_path, expiresAt="soon", refreshTokenExpiresAt=None)

    assert read_credential_window(tmp_path) == CredentialWindow()


def test_an_expired_token_that_can_still_renew_is_a_working_login() -> None:
    """The distinction the whole change turns on.

    The access token expiring is routine — every run past the eight-hour mark
    hits it, and the backend renews itself without anyone noticing. Calling
    that a failure would put a red banner on a machine with nothing wrong.
    """
    window = CredentialWindow(
        expires_at=datetime.now(UTC) - timedelta(hours=2),
        renewable_until=datetime.now(UTC) + timedelta(days=9),
    )

    status = read_credential(SIGNED_IN, window=window)

    assert status.logged_in
    assert status.method == CREDENTIAL_SUBSCRIPTION


def test_a_lapsed_renewal_window_is_not_a_working_login() -> None:
    """What actually happened on the server, and what nothing could see.

    `auth status` still answers `claude.ai` with the right email on it, so
    every check above this one passed while every run failed to authenticate.
    """
    window = CredentialWindow(
        expires_at=datetime.now(UTC) - timedelta(hours=9),
        renewable_until=datetime.now(UTC) - timedelta(hours=1),
    )

    status = read_credential(SIGNED_IN, cli="/opt/claude", window=window)

    assert not status.logged_in
    # Still a subscription: which vendor and which billing mode are not in
    # doubt, only whether the credential works.
    assert status.method == CREDENTIAL_SUBSCRIPTION
    assert status.login_command == ("/opt/claude", "auth", "login", "--claudeai")
    assert "renew" in status.detail


def test_the_window_is_carried_up_even_when_nothing_is_wrong() -> None:
    """The doctor decides how close is too close, not this file."""
    renewable_until = datetime.now(UTC) + timedelta(days=9)

    status = read_credential(SIGNED_IN, window=CredentialWindow(renewable_until=renewable_until))

    assert status.renewable_until == renewable_until


def test_a_login_read_without_a_window_reports_no_deadline() -> None:
    """Every caller that cannot supply one — and every recorded payload in the
    tests above — must read exactly as it did before."""
    status = read_credential(SIGNED_IN)

    assert status.logged_in
    assert status.expires_at is None
    assert status.renewable_until is None


def test_a_subscription_login_is_what_workbench_wants() -> None:
    """A subscription login is what Workbench wants."""
    status = read_credential(SIGNED_IN)

    assert status.logged_in
    assert status.method == CREDENTIAL_SUBSCRIPTION
    assert status.account == "someone@example.com"


def test_being_signed_out_is_reported_rather_than_raised() -> None:
    """Being signed out is reported rather than raised."""
    status = read_credential(SIGNED_OUT)

    assert not status.logged_in
    assert status.method == CREDENTIAL_NONE
    assert status.detail


def test_an_api_key_under_subscription_billing_is_not_authenticated() -> None:
    """The failure this check exists for.

    `loggedIn` is true and the CLI is perfectly happy; every run would simply
    bill per token instead of the subscription, and nothing visible in
    Workbench would change until an invoice arrived.
    """
    status = read_credential(API_KEY)

    assert not status.logged_in
    assert status.method == CREDENTIAL_API_KEY
    # Naming both the culprit and the way to opt in on purpose, because the
    # person reading this has no other way to tell which of the two it is.
    assert "ANTHROPIC_API_KEY" in status.detail
    assert "WORKBENCH_BILLING=api" in status.detail


def test_an_api_key_is_correct_when_metered_billing_was_chosen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An API key is correct when metered billing was chosen."""
    monkeypatch.setenv("WORKBENCH_BILLING", "api")

    status = read_credential(API_KEY)

    assert status.logged_in
    assert status.method == CREDENTIAL_API_KEY


def test_an_unrecognised_method_is_unknown_rather_than_a_verdict() -> None:
    """An unrecognised method is unknown rather than a verdict."""
    status = read_credential({"loggedIn": True, "authMethod": "bedrock"})

    assert status.method == CREDENTIAL_UNKNOWN
    assert not status.logged_in
    assert "bedrock" in status.detail


def test_the_probe_sees_what_the_runner_will_see(
    probe: Callable[..., FakeProbe], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run under `agent_environment()`, not the ambient environment.

    A key exported in the shell that asked is stripped before a run starts, so
    reporting it here would be worse than not checking at all — it would say
    "authenticated" about a credential the runner removes.
    """
    monkeypatch.delenv("WORKBENCH_BILLING", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-not-really")
    fake = probe(stdout=json.dumps(SIGNED_IN))

    ClaudeBackend().credential_status()

    assert "ANTHROPIC_API_KEY" not in fake.env


def test_a_logged_out_cli_answers_one_and_is_still_read(probe: Callable[..., FakeProbe]) -> None:
    """`auth status` exits 1 when signed out but still prints a good report.

    Treating a non-zero exit as unreadable would turn the single most important
    case into `unknown`, which is the one verdict that raises no warning.
    """
    probe(stdout=json.dumps(SIGNED_OUT), returncode=1)

    status = ClaudeBackend().credential_status()

    assert status.method == CREDENTIAL_NONE


def test_a_missing_cli_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing CLI is unknown."""
    monkeypatch.setattr(credentials, "cli_path", lambda: None)

    status = ClaudeBackend().credential_status()

    assert status.method == CREDENTIAL_UNKNOWN
    assert not status.logged_in


def test_a_wedged_cli_is_unknown_rather_than_a_hang(probe: Callable[..., FakeProbe]) -> None:
    """A wedged CLI is unknown rather than a hang."""
    probe(raises=subprocess.TimeoutExpired(cmd="claude", timeout=20))

    status = ClaudeBackend().credential_status()

    assert status.method == CREDENTIAL_UNKNOWN


def test_an_unrunnable_cli_is_unknown(probe: Callable[..., FakeProbe]) -> None:
    """An unrunnable CLI is unknown."""
    probe(raises=OSError("Permission denied"))

    status = ClaudeBackend().credential_status()

    assert status.method == CREDENTIAL_UNKNOWN


@pytest.mark.parametrize("output", ["", "not json at all", "[1, 2, 3]", "null"])
def test_unreadable_output_is_unknown_and_never_raises(
    probe: Callable[..., FakeProbe], output: str
) -> None:
    """Unreadable output is unknown and never raises."""
    probe(stdout=output)

    status = ClaudeBackend().credential_status()

    assert status.method == CREDENTIAL_UNKNOWN


def test_the_probe_asks_for_json(probe: Callable[..., FakeProbe]) -> None:
    """--json happens to be the CLI's default. Passing it anyway, because a
    default that changes turns this into the unreadable-output case above."""
    fake = probe(stdout=json.dumps(SIGNED_IN))

    ClaudeBackend().credential_status()

    assert fake.argv[1:] == ["auth", "status", "--json"]


def test_a_backend_says_how_to_sign_itself_in() -> None:
    """The fix is carried by the backend, not composed by whoever reports it.

    A doctor that spelled out `claude auth login` would be a second place that
    knows which vendor answered, which is the decay the seam exists to stop.
    """
    status = read_credential(SIGNED_OUT, cli="/opt/claude")

    assert status.login_command == ("/opt/claude", "auth", "login", "--claudeai")


def test_the_login_command_never_offers_the_metered_branch() -> None:
    """`--console` authenticates perfectly and bills per token. An instruction
    someone could follow into it is the failure this check exists to catch."""
    status = read_credential(SIGNED_OUT, cli="/opt/claude")

    assert "--console" not in status.login_command


def test_there_is_no_login_command_when_there_is_no_cli() -> None:
    """There is no login command when there is no CLI."""
    status = read_credential(SIGNED_OUT)

    assert status.login_command == ()
