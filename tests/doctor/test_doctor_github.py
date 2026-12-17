"""The doctor's checks of GitHub: the deploy key, the tokens and whether they still work."""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from doctor_support import account, answer

from workbench import doctor
from workbench.health import github, probes
from workbench.health.records import CheckState

# --- The deploy key ------------------------------------------------------------


def test_github_authenticating_is_a_pass_despite_exiting_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`ssh -T git@github.com` exits 1 on success, because GitHub refuses shell
    access. Reading the code rather than the message inverts this check."""
    key = tmp_path / ".ssh" / "id_ed25519"
    key.parent.mkdir()
    key.touch()
    monkeypatch.setattr(probes, "running_account", lambda: account(tmp_path))
    monkeypatch.setattr(
        probes,
        "run_probe",
        answer(stdout="Hi idm23/workbench! You've successfully authenticated.", returncode=1),
    )

    assert github.check_deploy_key().state is CheckState.OK


def test_a_rejected_key_hands_over_the_public_half_to_paste(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The key itself, not a command that prints it.

    Whoever reads this is about to paste it into a browser, and one of the two
    machines involved is reached over ssh — so telling them to go and run
    something else first, in another window, is a step for no reason.
    """
    key = tmp_path / ".ssh" / "id_ed25519"
    key.parent.mkdir()
    key.touch()
    key.with_name("id_ed25519.pub").write_text("ssh-ed25519 AAAAC3Nz-the-public-half workbench\n")
    monkeypatch.setattr(probes, "running_account", lambda: account(tmp_path))
    monkeypatch.setattr(
        probes, "run_probe", answer(stdout="Permission denied (publickey).", returncode=255)
    )

    check = github.check_deploy_key()

    assert check.state is CheckState.FAIL
    assert "ssh-ed25519 AAAAC3Nz-the-public-half" in check.detail


def test_the_public_key_survives_a_missing_pub_file(tmp_path: Path) -> None:
    """Reported rather than raised: a doctor that crashes tells you less than
    one that says it could not tell."""
    assert "could not read" in github.public_key(tmp_path / "id_ed25519")


@pytest.mark.parametrize(
    ("remote", "expected"),
    [
        ("git@github.com:idm23/workbench.git", "idm23/workbench"),
        ("https://github.com/idm23/workbench.git", "idm23/workbench"),
        ("https://github.com/idm23/workbench", "idm23/workbench"),
    ],
)
def test_the_paste_link_names_this_repository(
    monkeypatch: pytest.MonkeyPatch, remote: str, expected: str
) -> None:
    """Both remote spellings, because which one a checkout has depends on how
    it was cloned and this only ever builds a URL."""
    monkeypatch.setattr(probes, "run_probe", answer(stdout=remote))

    assert github.repository_slug() == expected


def test_no_remote_still_produces_a_usable_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no remote, the deploy key's message is still usable."""
    monkeypatch.setattr(probes, "run_probe", answer(returncode=128))

    assert github.repository_slug() == "<owner>/<repo>"


def test_a_missing_key_names_the_command_that_makes_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A missing deploy key names the command that makes one."""
    monkeypatch.setattr(probes, "running_account", lambda: account(tmp_path))

    check = github.check_deploy_key()

    assert check.state is CheckState.FAIL
    assert check.fix is not None and check.fix.startswith("ssh-keygen")


def env_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: str | None) -> Path:
    """Point the checks at a throwaway /etc/workbench/env."""
    path = tmp_path / "env"
    if content is not None:
        path.write_text(content)
    monkeypatch.setattr(probes, "ENV_FILE", path)
    monkeypatch.delenv("WORKBENCH_GITHUB_TOKEN", raising=False)
    return path


# --- The token that opens pull requests ----------------------------------------


def test_a_token_only_in_the_env_file_is_found(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The regression this check exists to avoid being useless.

    A person runs the doctor as themselves; the token lives in a *unit's*
    environment. Reading only os.environ would report it missing on a machine
    where it is installed perfectly, which is worse than not checking at all.
    """
    env_file(monkeypatch, tmp_path, "WORKBENCH_GITHUB_TOKEN=github_pat_abc\n")

    assert github.check_github_token().state is CheckState.OK


def test_a_token_in_the_environment_is_found_without_the_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Inside a run unit systemd has already loaded it, and the file itself may
    not even be readable by then."""
    env_file(monkeypatch, tmp_path, None)
    monkeypatch.setenv("WORKBENCH_GITHUB_TOKEN", "github_pat_abc")

    assert github.check_github_token().state is CheckState.OK


def test_the_token_value_never_reaches_the_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The doctor prints to a terminal and to the journal, and its JSON is
    served to every page. A secret has no business in any of them."""
    env_file(monkeypatch, tmp_path, "WORKBENCH_GITHUB_TOKEN=github_pat_supersecret\n")

    check = github.check_github_token()

    assert "github_pat_supersecret" not in f"{check.detail}{check.fix}"


@pytest.mark.parametrize(
    "content",
    [
        "",
        "WORKBENCH_OTHER=1\n",
        "WORKBENCH_GITHUB_TOKEN=\n",
        "  WORKBENCH_GITHUB_TOKEN=   \n",
    ],
    ids=["empty", "unrelated", "assigned-nothing", "assigned-whitespace"],
)
def test_a_file_without_a_usable_token_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: str
) -> None:
    """An environment file with no usable token fails the check."""
    env_file(monkeypatch, tmp_path, content)

    assert github.check_github_token().state is CheckState.FAIL


def test_a_missing_file_fails_with_something_to_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A missing environment file fails the check, with a command to run."""
    env_file(monkeypatch, tmp_path, None)

    check = github.check_github_token()

    assert check.state is CheckState.FAIL
    assert check.fix
    assert "personal-access-tokens" in check.detail


def test_leading_whitespace_does_not_hide_the_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Written from an indented heredoc, which is how it actually happened."""
    env_file(monkeypatch, tmp_path, "  WORKBENCH_GITHUB_TOKEN=github_pat_abc\n")

    assert github.check_github_token().state is CheckState.OK


def test_a_quoted_value_is_unwrapped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A token in quotes is read without them."""
    env_file(monkeypatch, tmp_path, 'WORKBENCH_GITHUB_TOKEN="github_pat_abc"\n')

    assert probes.configured_github_token() == "github_pat_abc"


def test_a_file_this_account_cannot_read_is_unknown_not_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Mode 0600 owned by the service account is the *correct* state. Telling a
    person running as themselves that their token is missing would be wrong,
    and would train them to ignore the check that is right."""
    path = env_file(monkeypatch, tmp_path, "WORKBENCH_GITHUB_TOKEN=github_pat_abc\n")
    path.chmod(0o000)

    try:
        state = github.check_github_token().state
    finally:
        path.chmod(0o600)

    assert state is CheckState.UNKNOWN


class FakeResponse:
    def __init__(self, status_code: int, headers: Mapping[str, str] | None = None) -> None:
        self.status_code = status_code
        self.headers = headers or {}


def github_answers(
    monkeypatch: pytest.MonkeyPatch, response: FakeResponse | httpx.HTTPError
) -> None:
    """Have GitHub answer with this, or fail with it."""

    def get(*_args: object, **_kwargs: object) -> FakeResponse:
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(httpx, "get", get)


def usable_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """An environment file with a token in it."""
    env_file(monkeypatch, tmp_path, "WORKBENCH_GITHUB_TOKEN=github_pat_abc\n")


# --- Whether GitHub still accepts it -------------------------------------------


@pytest.mark.parametrize("status", [401, 403, 404])
def test_a_rejected_token_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int
) -> None:
    """A rejected token fails."""
    usable_token(monkeypatch, tmp_path)
    github_answers(monkeypatch, FakeResponse(status))

    assert github.check_github_token_works().state is CheckState.FAIL


def test_an_unreachable_github_is_unknown_not_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Being offline is not a misconfiguration. Same rule as the deploy key."""
    usable_token(monkeypatch, tmp_path)
    github_answers(monkeypatch, httpx.ConnectError("no route"))

    assert github.check_github_token_works().state is CheckState.UNKNOWN


def test_no_token_at_all_is_unknown_here_rather_than_a_second_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """check_github_token already reported it. Two failures for one cause reads
    as two problems."""
    env_file(monkeypatch, tmp_path, None)

    assert github.check_github_token_works().state is CheckState.UNKNOWN


def expiring_in(days: int) -> FakeResponse:
    """GitHub's answer to a token with this many days left."""
    when = datetime.now(UTC) + timedelta(days=days)
    return FakeResponse(
        200, {"github-authentication-token-expiration": when.strftime("%Y-%m-%d %H:%M:%S UTC")}
    )


def test_a_token_with_months_left_says_so_without_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A token with months left says so without warning."""
    usable_token(monkeypatch, tmp_path)
    github_answers(monkeypatch, expiring_in(60))

    assert github.check_github_token_works().state is CheckState.OK


def test_a_token_about_to_expire_warns_while_it_still_works(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The trap the agent credential already taught this project: a clock
    nothing was watching, everything reporting healthy until it stopped."""
    usable_token(monkeypatch, tmp_path)
    github_answers(monkeypatch, expiring_in(3))

    check = github.check_github_token_works()

    assert check.state is CheckState.WARN
    assert "expires on" in check.detail


def test_an_expired_token_fails_rather_than_warns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An expired token fails rather than warns."""
    usable_token(monkeypatch, tmp_path)
    github_answers(monkeypatch, expiring_in(-1))

    assert github.check_github_token_works().state is CheckState.FAIL


def test_a_token_reporting_no_expiry_is_not_treated_as_expiring(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The header is only sent for a token that has one. Silence about an expiry
    is not evidence of an imminent one."""
    usable_token(monkeypatch, tmp_path)
    github_answers(monkeypatch, FakeResponse(200))

    assert github.check_github_token_works().state is CheckState.OK


def test_an_unreadable_expiry_does_not_condemn_a_working_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An unreadable expiry does not condemn a working token."""
    usable_token(monkeypatch, tmp_path)
    github_answers(
        monkeypatch, FakeResponse(200, {"github-authentication-token-expiration": "next Tuesday"})
    )

    assert github.check_github_token_works().state is CheckState.OK


# --- Per-owner tokens ----------------------------------------------------------


# A project in an organisation is reached entirely through its owner's token,
# so a lapsed one stops that project at its first fetch. The same clock as the
# shared token, watched the same way.


def test_no_owner_tokens_is_not_a_problem(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No owner tokens is not a problem."""
    env_file(monkeypatch, tmp_path, "WORKBENCH_GITHUB_TOKEN=github_pat_abc\n")

    assert github.check_owner_github_tokens().state is CheckState.OK


def test_an_owner_token_only_in_the_env_file_is_checked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An owner token only in the environment file is checked."""
    env_file(monkeypatch, tmp_path, "WORKBENCH_GITHUB_TOKEN_PIVOT_ROBOTS=github_pat_pivot\n")
    github_answers(monkeypatch, FakeResponse(401))

    check = github.check_owner_github_tokens()

    assert check.state is CheckState.FAIL
    assert "WORKBENCH_GITHUB_TOKEN_PIVOT_ROBOTS" in check.detail
    assert "github_pat_pivot" not in check.detail


def test_an_owner_token_close_to_expiry_warns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An owner token close to expiry warns."""
    env_file(monkeypatch, tmp_path, "WORKBENCH_GITHUB_TOKEN_PIVOT_ROBOTS=github_pat_pivot\n")
    soon = (datetime.now(UTC) + timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S UTC")
    github_answers(monkeypatch, FakeResponse(200, {"github-authentication-token-expiration": soon}))

    assert github.check_owner_github_tokens().state is CheckState.WARN


def test_owner_tokens_are_skipped_offline() -> None:
    """The page banner probes offline, and this one needs GitHub."""
    assert "github-owner-tokens" in doctor.NETWORK_CHECKS
