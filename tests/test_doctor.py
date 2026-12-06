"""The checks that stand in for a document nobody reads.

Two things are pinned harder than the rest. That `UNKNOWN` never becomes
`FAIL` — a warning which fires when the checker itself breaks is one people
learn to ignore, and then miss the real one. And that every failure carries
argv rather than advice, because that is the entire difference between this and
the README paragraph it replaces.
"""

import json
import pwd
import subprocess
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Never

import httpx
import pytest

from workbench import doctor
from workbench.agents.protocol import (
    CREDENTIAL_NONE,
    CREDENTIAL_SUBSCRIPTION,
    CREDENTIAL_UNKNOWN,
    CredentialStatus,
)
from workbench.agents.tests.fake import FakeBackend
from workbench.doctor import CheckState
from workbench.jsontypes import JsonObject
from workbench.nodes import Endpoint


def answer(
    stdout: str = "", returncode: int = 0
) -> Callable[..., subprocess.CompletedProcess[str]]:
    """A stand-in for one probe's completed process."""

    def run(argv: Sequence[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, returncode, stdout, "")

    return run


# --- The agent's credential ---------------------------------------------------


def signed_out(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> CredentialStatus:
    fields = {
        "backend": "fake",
        "logged_in": False,
        "method": CREDENTIAL_NONE,
        "detail": "Not signed in.",
        "login_command": ("/opt/claude", "auth", "login", "--claudeai"),
    }
    status = CredentialStatus(**{**fields, **overrides})
    monkeypatch.setattr(
        "workbench.agents.registry.get_backend",
        lambda *_a, **_k: FakeBackend(credential=status),
    )
    return status


def test_an_unauthenticated_agent_fails_with_something_you_can_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signed_out(monkeypatch)

    check = doctor.check_agent_credential()

    assert check.state is CheckState.FAIL
    # argv, not advice. Someone reading this has to be able to paste it.
    assert check.fix == "/opt/claude auth login --claudeai"


def test_an_authenticated_agent_passes_and_offers_no_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("workbench.agents.registry.get_backend", lambda *_a, **_k: FakeBackend())

    check = doctor.check_agent_credential()

    assert check.state is CheckState.OK
    assert check.fix is None


def test_a_credential_that_could_not_be_probed_is_unknown_not_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing CLI is not the same as a missing login, and only one of them
    is a problem with this machine."""
    signed_out(monkeypatch, method=CREDENTIAL_UNKNOWN)

    check = doctor.check_agent_credential()

    assert check.state is CheckState.UNKNOWN
    assert not check.failed


def signed_in(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> CredentialStatus:
    fields = {
        "backend": "fake",
        "logged_in": True,
        "method": CREDENTIAL_SUBSCRIPTION,
        "account": "someone@example.com",
        "detail": "Signed in as someone@example.com, billing a Claude subscription.",
        "login_command": ("/opt/claude", "auth", "login", "--claudeai"),
    }
    status = CredentialStatus(**{**fields, **overrides})
    monkeypatch.setattr(
        "workbench.agents.registry.get_backend",
        lambda *_a, **_k: FakeBackend(credential=status),
    )
    return status


def test_a_login_about_to_stop_renewing_warns_while_runs_still_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The whole point of the check: said days early, on a machine where
    nothing is broken yet and every run still succeeds."""
    signed_in(monkeypatch, renewable_until=datetime.now(UTC) + timedelta(days=2))

    check = doctor.check_agent_credential()

    assert check.state is CheckState.WARN
    # A warning must not set the exit code, or `install.sh` starts failing on a
    # machine that installed perfectly.
    assert not check.failed
    assert "2 days" in check.detail
    # Renewing is what someone would try first, and it is the one thing that
    # does not help — so the detail has to say so where the deadline is said.
    assert "does not extend" in check.detail
    assert check.fix == "/opt/claude auth login --claudeai"


def test_a_login_with_room_left_says_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A banner that is always up is a banner nobody reads."""
    signed_in(monkeypatch, renewable_until=datetime.now(UTC) + timedelta(days=9))

    check = doctor.check_agent_credential()

    assert check.state is CheckState.OK
    assert check.fix is None


def test_a_backend_that_reports_no_window_is_given_no_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An API key has no renewal window, and neither does a probe that could
    not read one. Inventing one would be a false alarm on a working machine."""
    signed_in(monkeypatch, renewable_until=None)

    assert doctor.check_agent_credential().state is CheckState.OK


def test_a_login_past_renewing_fails_rather_than_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    """The backend decides this, not the doctor — a credential that cannot
    renew reports itself signed out, and this is where that lands."""
    signed_out(
        monkeypatch,
        method=CREDENTIAL_SUBSCRIPTION,
        detail="The subscription login expired and can no longer renew itself.",
        renewable_until=datetime.now(UTC) - timedelta(hours=1),
    )

    check = doctor.check_agent_credential()

    assert check.state is CheckState.FAIL
    assert check.fix == "/opt/claude auth login --claudeai"


# --- The standing remote-control session --------------------------------------
#
# Two checks, not one, because the two questions genuinely disagree: a unit
# can be `active` while sitting at the CLI's own first-run setup screen with
# no login behind it, which is "alive" by every measure systemd has and
# useless by the one that matters.


def test_the_remote_control_unit_check_says_running(monkeypatch: pytest.MonkeyPatch) -> None:
    class Result:
        returncode = 0
        stderr = ""

        def __init__(self, out: str) -> None:
            self.stdout = out

    monkeypatch.setattr(
        doctor,
        "_run",
        lambda argv, *a, **k: Result("active\n" if "is-active" in argv else "enabled\n"),
    )

    check = doctor.check_remote_control_unit()

    assert check.state is CheckState.OK
    assert "running" in check.detail


def test_an_uninstalled_remote_control_unit_is_a_warning_with_a_fix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Missing:
        returncode = 1
        stdout = ""
        stderr = ""

    monkeypatch.setattr(doctor, "_run", lambda *a, **k: Missing())

    check = doctor.check_remote_control_unit()

    assert check.state is CheckState.WARN
    assert check.fix is not None


def test_an_enabled_but_not_running_remote_control_unit_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unlike the client unit, which is only ever active while someone is
    streaming, this one's entire point is to already be running — so "enabled
    but not active" is a real problem, not an ordinary idle state."""

    class Result:
        returncode = 0
        stderr = ""

        def __init__(self, out: str) -> None:
            self.stdout = out

    monkeypatch.setattr(
        doctor,
        "_run",
        lambda argv, *a, **k: Result("inactive\n" if "is-active" in argv else "enabled\n"),
    )

    check = doctor.check_remote_control_unit()

    assert check.state is CheckState.FAIL
    assert check.fix is not None


def test_no_named_login_yet_fails_the_remote_control_login_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(doctor, "remote_control_login_dir", lambda: tmp_path / "nonexistent")

    check = doctor.check_remote_control_login()

    assert check.state is CheckState.FAIL
    assert check.fix is not None
    assert "doctor --login" in check.fix


def test_a_working_remote_control_login_passes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(doctor, "remote_control_login_dir", lambda: tmp_path)
    monkeypatch.setattr(
        "workbench.agents.claude.named_login_credential_status",
        lambda _dir: CredentialStatus(
            backend="claude",
            logged_in=True,
            method=CREDENTIAL_SUBSCRIPTION,
            account="someone@example.com",
            detail="Signed in as someone@example.com, billing a Claude subscription.",
        ),
    )

    check = doctor.check_remote_control_login()

    assert check.state is CheckState.OK
    assert check.fix is None


def test_a_remote_control_login_about_to_stop_renewing_warns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(doctor, "remote_control_login_dir", lambda: tmp_path)
    monkeypatch.setattr(
        "workbench.agents.claude.named_login_credential_status",
        lambda _dir: CredentialStatus(
            backend="claude",
            logged_in=True,
            method=CREDENTIAL_SUBSCRIPTION,
            account="someone@example.com",
            detail="Signed in as someone@example.com, billing a Claude subscription.",
            renewable_until=datetime.now(UTC) + timedelta(days=2),
        ),
    )

    check = doctor.check_remote_control_login()

    assert check.state is CheckState.WARN
    assert "2 days" in check.detail
    assert check.fix is not None


def test_a_lapsed_remote_control_login_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(doctor, "remote_control_login_dir", lambda: tmp_path)
    monkeypatch.setattr(
        "workbench.agents.claude.named_login_credential_status",
        lambda _dir: CredentialStatus(
            backend="claude",
            logged_in=False,
            method=CREDENTIAL_SUBSCRIPTION,
            account="someone@example.com",
            detail="The subscription login expired and can no longer renew itself.",
        ),
    )

    check = doctor.check_remote_control_login()

    assert check.state is CheckState.FAIL
    assert check.fix is not None


# --- Tailscale ----------------------------------------------------------------


def test_nothing_published_is_a_warning_even_though_the_probe_succeeded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`tailscale serve status` answers `{}` and exits 0 with nothing served.

    Reading the exit code instead of the output is the obvious mistake here,
    and it would report a silent machine as healthy.
    """
    monkeypatch.setattr(doctor.shutil, "which", lambda _name: "/usr/bin/tailscale")
    monkeypatch.setattr(doctor, "_run", answer(stdout="{}"))

    check = doctor.check_tailscale_serve()

    assert check.state is CheckState.WARN
    assert check.fix == "tailscale serve --bg 8787"


def test_this_instances_port_being_published_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor.shutil, "which", lambda _name: "/usr/bin/tailscale")
    served = {"Web": {"host:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8787"}}}}}
    monkeypatch.setattr(doctor, "_run", answer(stdout=json.dumps(served)))

    assert doctor.check_tailscale_serve().state is CheckState.OK


def test_the_other_instances_port_does_not_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """Production and staging share a tailnet and a machine. "Something is
    served" would report staging as published because production is."""
    monkeypatch.setattr(doctor.shutil, "which", lambda _name: "/usr/bin/tailscale")
    served = {"Web": {"host:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8788"}}}}}
    monkeypatch.setattr(doctor, "_run", answer(stdout=json.dumps(served)))

    assert doctor.check_tailscale_serve().state is CheckState.WARN


def test_no_tailscale_at_all_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """A machine that is not on a tailnet is not a machine that is broken."""
    monkeypatch.setattr(doctor.shutil, "which", lambda _name: None)

    check = doctor.check_tailscale_serve()

    assert check.state is CheckState.UNKNOWN
    assert not check.failed


def test_unreadable_serve_output_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor.shutil, "which", lambda _name: "/usr/bin/tailscale")
    monkeypatch.setattr(doctor, "_run", answer(stdout="not json"))

    assert doctor.check_tailscale_serve().state is CheckState.UNKNOWN


# --- The deploy key -----------------------------------------------------------


def test_github_authenticating_is_a_pass_despite_exiting_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`ssh -T git@github.com` exits 1 on success, because GitHub refuses shell
    access. Reading the code rather than the message inverts this check."""
    key = tmp_path / ".ssh" / "id_ed25519"
    key.parent.mkdir()
    key.touch()
    monkeypatch.setattr(doctor, "running_account", lambda: _account(tmp_path))
    monkeypatch.setattr(
        doctor,
        "_run",
        answer(stdout="Hi idm23/workbench! You've successfully authenticated.", returncode=1),
    )

    assert doctor.check_deploy_key().state is CheckState.OK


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
    monkeypatch.setattr(doctor, "running_account", lambda: _account(tmp_path))
    monkeypatch.setattr(
        doctor, "_run", answer(stdout="Permission denied (publickey).", returncode=255)
    )

    check = doctor.check_deploy_key()

    assert check.state is CheckState.FAIL
    assert "ssh-ed25519 AAAAC3Nz-the-public-half" in check.detail


def test_the_public_key_survives_a_missing_pub_file(tmp_path: Path) -> None:
    """Reported rather than raised: a doctor that crashes tells you less than
    one that says it could not tell."""
    assert "could not read" in doctor._public_key(tmp_path / "id_ed25519")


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
    monkeypatch.setattr(doctor, "_run", answer(stdout=remote))

    assert doctor._repository_slug() == expected


def test_no_remote_still_produces_a_usable_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "_run", answer(returncode=128))

    assert doctor._repository_slug() == "<owner>/<repo>"


def test_a_missing_key_names_the_command_that_makes_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(doctor, "running_account", lambda: _account(tmp_path))

    check = doctor.check_deploy_key()

    assert check.state is CheckState.FAIL
    assert check.fix is not None and check.fix.startswith("ssh-keygen")


# --- The token that opens pull requests ---------------------------------------


def env_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: str | None) -> Path:
    """Point the checks at a throwaway /etc/workbench/env."""
    path = tmp_path / "env"
    if content is not None:
        path.write_text(content)
    monkeypatch.setattr(doctor, "ENV_FILE", path)
    monkeypatch.delenv("WORKBENCH_GITHUB_TOKEN", raising=False)
    return path


def test_a_token_only_in_the_env_file_is_found(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The regression this check exists to avoid being useless.

    A person runs the doctor as themselves; the token lives in a *unit's*
    environment. Reading only os.environ would report it missing on a machine
    where it is installed perfectly, which is worse than not checking at all.
    """
    env_file(monkeypatch, tmp_path, "WORKBENCH_GITHUB_TOKEN=github_pat_abc\n")

    assert doctor.check_github_token().state is CheckState.OK


def test_a_token_in_the_environment_is_found_without_the_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Inside a run unit systemd has already loaded it, and the file itself may
    not even be readable by then."""
    env_file(monkeypatch, tmp_path, None)
    monkeypatch.setenv("WORKBENCH_GITHUB_TOKEN", "github_pat_abc")

    assert doctor.check_github_token().state is CheckState.OK


def test_the_token_value_never_reaches_the_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The doctor prints to a terminal and to the journal, and its JSON is
    served to every page. A secret has no business in any of them."""
    env_file(monkeypatch, tmp_path, "WORKBENCH_GITHUB_TOKEN=github_pat_supersecret\n")

    check = doctor.check_github_token()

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
    env_file(monkeypatch, tmp_path, content)

    assert doctor.check_github_token().state is CheckState.FAIL


def test_a_missing_file_fails_with_something_to_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env_file(monkeypatch, tmp_path, None)

    check = doctor.check_github_token()

    assert check.state is CheckState.FAIL
    assert check.fix
    assert "personal-access-tokens" in check.detail


def test_leading_whitespace_does_not_hide_the_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Written from an indented heredoc, which is how it actually happened."""
    env_file(monkeypatch, tmp_path, "  WORKBENCH_GITHUB_TOKEN=github_pat_abc\n")

    assert doctor.check_github_token().state is CheckState.OK


def test_a_quoted_value_is_unwrapped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env_file(monkeypatch, tmp_path, 'WORKBENCH_GITHUB_TOKEN="github_pat_abc"\n')

    assert doctor.configured_github_token() == "github_pat_abc"


def test_a_file_this_account_cannot_read_is_unknown_not_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Mode 0600 owned by the service account is the *correct* state. Telling a
    person running as themselves that their token is missing would be wrong,
    and would train them to ignore the check that is right."""
    path = env_file(monkeypatch, tmp_path, "WORKBENCH_GITHUB_TOKEN=github_pat_abc\n")
    path.chmod(0o000)

    try:
        state = doctor.check_github_token().state
    finally:
        path.chmod(0o600)

    assert state is CheckState.UNKNOWN


# --- Whether GitHub still accepts it ------------------------------------------


class FakeResponse:
    def __init__(self, status_code: int, headers: Mapping[str, str] | None = None) -> None:
        self.status_code = status_code
        self.headers = headers or {}


def github_answers(
    monkeypatch: pytest.MonkeyPatch, response: FakeResponse | httpx.HTTPError
) -> None:
    def get(*_args: object, **_kwargs: object) -> FakeResponse:
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(doctor.httpx, "get", get)


def usable_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env_file(monkeypatch, tmp_path, "WORKBENCH_GITHUB_TOKEN=github_pat_abc\n")


@pytest.mark.parametrize("status", [401, 403, 404])
def test_a_rejected_token_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int
) -> None:
    usable_token(monkeypatch, tmp_path)
    github_answers(monkeypatch, FakeResponse(status))

    assert doctor.check_github_token_works().state is CheckState.FAIL


def test_an_unreachable_github_is_unknown_not_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Being offline is not a misconfiguration. Same rule as the deploy key."""
    usable_token(monkeypatch, tmp_path)
    github_answers(monkeypatch, doctor.httpx.ConnectError("no route"))

    assert doctor.check_github_token_works().state is CheckState.UNKNOWN


def test_no_token_at_all_is_unknown_here_rather_than_a_second_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """check_github_token already reported it. Two failures for one cause reads
    as two problems."""
    env_file(monkeypatch, tmp_path, None)

    assert doctor.check_github_token_works().state is CheckState.UNKNOWN


def expiring_in(days: int) -> FakeResponse:
    when = datetime.now(UTC) + timedelta(days=days)
    return FakeResponse(
        200, {"github-authentication-token-expiration": when.strftime("%Y-%m-%d %H:%M:%S UTC")}
    )


def test_a_token_with_months_left_says_so_without_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    usable_token(monkeypatch, tmp_path)
    github_answers(monkeypatch, expiring_in(60))

    assert doctor.check_github_token_works().state is CheckState.OK


def test_a_token_about_to_expire_warns_while_it_still_works(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The trap the agent credential already taught this project: a clock
    nothing was watching, everything reporting healthy until it stopped."""
    usable_token(monkeypatch, tmp_path)
    github_answers(monkeypatch, expiring_in(3))

    check = doctor.check_github_token_works()

    assert check.state is CheckState.WARN
    assert "expires on" in check.detail


def test_an_expired_token_fails_rather_than_warns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    usable_token(monkeypatch, tmp_path)
    github_answers(monkeypatch, expiring_in(-1))

    assert doctor.check_github_token_works().state is CheckState.FAIL


def test_a_token_reporting_no_expiry_is_not_treated_as_expiring(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The header is only sent for a token that has one. Silence about an expiry
    is not evidence of an imminent one."""
    usable_token(monkeypatch, tmp_path)
    github_answers(monkeypatch, FakeResponse(200))

    assert doctor.check_github_token_works().state is CheckState.OK


def test_an_unreadable_expiry_does_not_condemn_a_working_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    usable_token(monkeypatch, tmp_path)
    github_answers(
        monkeypatch, FakeResponse(200, {"github-authentication-token-expiration": "next Tuesday"})
    )

    assert doctor.check_github_token_works().state is CheckState.OK


# --- What the agent has to be able to write -----------------------------------


def test_a_home_the_agent_cannot_write_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The late failure: an OAuth token is refreshed periodically, so a home
    that can be read but not written works for days and then stops."""
    monkeypatch.setattr(doctor, "running_account", lambda: _account(tmp_path))
    monkeypatch.setattr(doctor, "_writable", lambda _path: False)

    check = doctor.check_agent_state()

    assert check.state is CheckState.FAIL
    assert ".claude.json" in check.detail


def test_a_credential_file_that_does_not_exist_yet_is_writable(tmp_path: Path) -> None:
    """`.claude.json` is created by the first login, so "missing" must mean
    "writable if the directory is" rather than "broken"."""
    assert doctor._writable(tmp_path / ".claude.json")
    assert not doctor._writable(tmp_path / "nowhere" / ".claude.json")


# --- $HOME --------------------------------------------------------------------


def test_a_borrowed_home_fails_loudly(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`sudo -u workbench` keeps the caller's $HOME while `sudo -iu` does not,
    and every answer below this one is read out of $HOME."""
    monkeypatch.setattr(doctor, "running_account", lambda: _account(tmp_path))
    monkeypatch.setenv("HOME", "/root")

    check = doctor.check_home_directory()

    assert check.state is CheckState.FAIL
    assert check.fix is not None and "sudo -iu" in check.fix


def test_a_matching_home_passes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(doctor, "running_account", lambda: _account(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))

    assert doctor.check_home_directory().state is CheckState.OK


# --- Running them all ---------------------------------------------------------


def test_a_check_that_crashes_becomes_unknown_rather_than_a_traceback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A doctor that dies tells you less than one that says it could not tell."""

    def explode() -> Never:
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(doctor, "HEAD_CHECKS", (explode,))

    results = doctor.run_checks(network=False)

    assert [check.state for check in results] == [CheckState.UNKNOWN]
    assert not results[0].failed


def test_offline_skips_the_checks_that_need_a_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "check_deploy_key", lambda: pytest.fail("the network was reached"))
    monkeypatch.setattr(
        doctor, "check_github_token_works", lambda: pytest.fail("the network was reached")
    )
    monkeypatch.setattr(doctor, "HEAD_CHECKS", (doctor.check_snapshot_source,))

    assert doctor.run_checks(network=False)


def test_offline_drops_the_network_checks_from_the_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(doctor, "running_account", lambda: _account(tmp_path))

    keys = {check.key for check in doctor.run_checks(network=False)}

    assert "deploy-key" not in keys
    assert "github-token-works" not in keys


def test_whether_the_token_exists_survives_offline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The page banner probes with --offline. A machine that cannot open pull
    requests has to say so there, not only to whoever runs the doctor by hand —
    which is the whole reason this check does no network I/O."""
    monkeypatch.setattr(doctor, "running_account", lambda: _account(tmp_path))

    keys = {check.key for check in doctor.run_checks(network=False)}

    assert "github-token" in keys


# --- The command line ---------------------------------------------------------


def all_states(*states: CheckState) -> list[doctor.Check]:
    return [
        doctor.Check(key=f"k{index}", title="t", state=state, detail="d")
        for index, state in enumerate(states)
    ]


def test_warnings_and_unknowns_do_not_fail_the_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        doctor, "run_checks", lambda **_k: all_states(CheckState.WARN, CheckState.UNKNOWN)
    )

    assert doctor.main([]) == 0


def test_one_failure_fails_the_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        doctor, "run_checks", lambda **_k: all_states(CheckState.OK, CheckState.FAIL)
    )

    assert doctor.main([]) == 1


def test_json_mode_writes_one_object_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """stdout is the interface here, and the caller parsing it is a web request
    that has no way to ask what went wrong with the stream."""
    monkeypatch.setattr(doctor, "run_checks", lambda **_k: all_states(CheckState.OK))

    doctor.main(["--json"])

    payload = json.loads(capsys.readouterr().out)
    assert [check["state"] for check in payload["checks"]] == ["ok"]


def test_an_unknown_option_is_refused_rather_than_ignored() -> None:
    assert doctor.main(["--dry-run"]) == 2


def _account(home: Path) -> pwd.struct_passwd:
    """A passwd entry pointing at a temporary directory."""

    real = pwd.getpwuid(0)
    return pwd.struct_passwd(
        (
            real.pw_name,
            real.pw_passwd,
            real.pw_uid,
            real.pw_gid,
            real.pw_gecos,
            str(home),
            real.pw_shell,
        )
    )


def test_a_failure_with_no_single_command_still_reaches_the_to_do_list(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A deploy key is a public half to paste, not a command to run. Filtering
    the list on `fix` quietly dropped it — and a FAIL missing from the list of
    things to do is worse than a slightly longer list."""
    check = doctor.Check(
        key="deploy-key",
        title="The account can push to GitHub",
        state=CheckState.FAIL,
        detail="Add this key: ssh-ed25519 AAAA-paste-me",
    )

    with caplog.at_level("INFO"):
        doctor.report([check])

    assert "ssh-ed25519 AAAA-paste-me" in caplog.text
    assert caplog.text.count("The account can push to GitHub") == 2


class _Node:
    """Enough of a node row for the head's check to read."""

    def __init__(self, name: str, capabilities: Sequence[str]) -> None:
        self.name = name
        self.capabilities = capabilities


def _nodes_seen(
    monkeypatch: pytest.MonkeyPatch, registered: Sequence[_Node], chosen: Endpoint | None = None
) -> None:
    """Answer the head's two questions without a database behind them."""
    import contextlib

    from workbench import nodes

    monkeypatch.setattr("workbench.database.db.session_scope", lambda: contextlib.nullcontext(None))
    monkeypatch.setattr(nodes, "known_nodes", lambda _db: registered)
    monkeypatch.setattr(nodes, "inference_endpoint", lambda _db: chosen)


def test_a_node_that_is_busy_warns_rather_than_failing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Registered, seen a moment ago, and streaming a game. Nothing is broken,
    and reporting a healthy machine as down is how a report earns being
    skimmed."""
    _nodes_seen(monkeypatch, [_Node("homebox-node-1", ["gaming"])])

    check = doctor.check_inference_node()

    assert check.state is CheckState.WARN
    assert "homebox-node-1" in check.detail
    assert "gaming" in check.detail


def test_a_node_that_offers_inference_and_does_not_answer_still_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The original meaning, kept: it said it would and it did not."""
    _nodes_seen(monkeypatch, [_Node("homebox-node-1", ["inference"])], chosen=None)

    check = doctor.check_inference_node()

    assert check.state is CheckState.FAIL
    assert "none answered" in check.detail


@pytest.fixture
def steam_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Steam installed, for a gaming account whose home is this test's own."""
    monkeypatch.setattr(
        doctor.shutil, "which", lambda name: "/usr/games/steam" if name == "steam" else None
    )
    monkeypatch.setattr(doctor, "gaming_user", lambda: "ian")

    class Account:
        pw_dir = str(tmp_path)

    monkeypatch.setattr(doctor.pwd, "getpwnam", lambda name: Account())
    return tmp_path


def test_steam_off_the_path_is_still_found(
    steam_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A doctor run from a unit has no `/usr/games` on its PATH."""
    wrapper = steam_home / "steam"
    wrapper.write_text("")
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    monkeypatch.setattr(doctor, "STEAM_WRAPPER", wrapper)

    assert "not installed" not in doctor.check_steam().detail


def test_steam_that_has_never_run_is_not_ready(steam_home: Path) -> None:
    """Installed and green was the whole check once - for the entire time
    Steam had never run, its first launch a dialog nobody could see."""
    check = doctor.check_steam()

    assert check.state is CheckState.WARN
    assert "never run" in check.detail
    assert check.fix is not None and "workbench-steam" in check.fix


def test_steam_nobody_signed_in_to_says_how(steam_home: Path) -> None:
    (steam_home / doctor.STEAM_BOOTSTRAPPED).parent.mkdir(parents=True)
    (steam_home / doctor.STEAM_BOOTSTRAPPED).write_text("")

    check = doctor.check_steam()

    assert check.state is CheckState.WARN
    assert check.fix is not None and "QR" in check.fix


def test_steam_signed_in_is_ready_and_says_as_whom(steam_home: Path) -> None:
    (steam_home / doctor.STEAM_BOOTSTRAPPED).parent.mkdir(parents=True)
    (steam_home / doctor.STEAM_BOOTSTRAPPED).write_text("")
    (steam_home / doctor.STEAM_LOGINS).parent.mkdir(parents=True)
    (steam_home / doctor.STEAM_LOGINS).write_text(
        '"users"\n{\n\t"76561198085660128"\n\t{\n\t\t"AccountName"\t\t"cmac433"\n'
        '\t\t"PersonaName"\t\t"newf"\n\t}\n}\n'
    )

    check = doctor.check_steam()

    assert check.state is CheckState.OK
    assert "newf" in check.detail


def test_a_home_the_doctor_cannot_read_is_unknown_not_missing(
    steam_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0750 homes are Ubuntu's default, and the doctor often runs as the
    service account. Not being able to look is not the same as not there."""

    def denied(self: Path) -> Never:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(doctor.Path, "exists", denied)

    assert doctor.check_steam().state is CheckState.UNKNOWN


def test_steam_missing_warns_with_the_install_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    monkeypatch.setattr(doctor, "STEAM_WRAPPER", tmp_path / "no-steam-here")
    monkeypatch.setattr(doctor, "gaming_user", lambda: "ian")

    check = doctor.check_steam()

    assert check.state is CheckState.WARN
    assert check.fix is not None and "--gaming-user=ian" in check.fix


def test_sunshine_installed_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        doctor.shutil, "which", lambda name: "/usr/bin/sunshine" if name == "sunshine" else None
    )
    assert doctor.check_sunshine().state is CheckState.OK


def test_sunshine_missing_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    monkeypatch.setattr(doctor, "gaming_user", lambda: None)

    check = doctor.check_sunshine()

    assert check.state is CheckState.WARN
    assert check.fix is not None and "<the person>" in check.fix


def test_render_session_unknown_is_reported_as_unknown_not_a_guess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """See render.render_session_is_up's own docstring: no real probe exists
    yet, so `UNKNOWN` is the honest answer, not `OK` or `FAIL`."""
    from workbench import render

    monkeypatch.setattr(render, "render_session_is_up", lambda: None)
    assert doctor.check_render_session().state is CheckState.UNKNOWN


def test_render_session_down_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    from workbench import render

    monkeypatch.setattr(render, "render_session_is_up", lambda: False)
    assert doctor.check_render_session().state is CheckState.WARN


def test_render_session_up_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    from workbench import render

    monkeypatch.setattr(render, "render_session_is_up", lambda: True)
    assert doctor.check_render_session().state is CheckState.OK


def test_sunshine_pairing_is_unknown_without_sunshine_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    assert doctor.check_sunshine_paired().state is CheckState.UNKNOWN


def test_sunshine_pairing_reads_the_real_state_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`sunshine_state.json`, beside `apps.json` — found on real hardware, and
    what retired this check's long-standing TODO. The client's own name is
    reported rather than a count, because "paired with roth" answers the
    question a person is actually asking."""
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/sunshine")
    monkeypatch.setattr(doctor, "_sunshine_config_dir", lambda: tmp_path)
    (tmp_path / "sunshine_state.json").write_text(
        json.dumps({"root": {"named_devices": [{"name": "roth", "enabled": "true"}]}})
    )

    check = doctor.check_sunshine_paired()
    assert check.state is CheckState.OK
    assert "roth" in check.detail


def test_sunshine_pairing_warns_when_nothing_has_paired(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/sunshine")
    monkeypatch.setattr(doctor, "_sunshine_config_dir", lambda: tmp_path)

    check = doctor.check_sunshine_paired()
    assert check.state is CheckState.WARN
    assert "47990" in check.detail


def test_sunshine_pairing_is_unknown_when_the_state_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Mode 0600 in the gaming user's home is the *correct* state, so a person
    running the doctor as themselves must not be told their pairing is gone —
    the same reasoning as the pull request token's check."""
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/sunshine")
    monkeypatch.setattr(doctor, "_sunshine_config_dir", lambda: tmp_path)
    (tmp_path / "sunshine_state.json").write_text("not json at all")

    check = doctor.check_sunshine_paired()
    assert check.state is CheckState.UNKNOWN


def test_the_encoder_check_catches_a_gpu_node_encoding_on_the_cpu(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The check that would have caught the real thing. Sunshine's fallback to
    libx264 is a feature on a node with no GPU and a silent failure on one
    bought for its graphics card, and the only way to tell them apart is to
    ask what was chosen."""
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/sunshine")
    monkeypatch.setattr(doctor, "_sunshine_config_dir", lambda: tmp_path)
    (tmp_path / "sunshine.log").write_text(
        "Error: [h264_nvenc] Driver does not support the required nvenc API version.\n"
        "Info: Found H.264 encoder: libx264 [software]\n"
    )

    check = doctor.check_stream_encoder()
    assert check.state is CheckState.WARN
    assert "CPU" in check.detail


def test_the_encoder_check_is_happy_about_nvenc(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/sunshine")
    monkeypatch.setattr(doctor, "_sunshine_config_dir", lambda: tmp_path)
    (tmp_path / "sunshine.log").write_text("Info: Found H.264 encoder: h264_nvenc [nvenc]\n")

    check = doctor.check_stream_encoder()
    assert check.state is CheckState.OK
    assert "h264_nvenc" in check.detail


def test_the_encoder_check_reads_the_most_recent_choice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Sunshine's log is append-only across restarts, so an old software
    fallback must not outvote the nvenc the machine is using today."""
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/sunshine")
    monkeypatch.setattr(doctor, "_sunshine_config_dir", lambda: tmp_path)
    (tmp_path / "sunshine.log").write_text(
        "Info: Found H.264 encoder: libx264 [software]\n"
        "Info: Found H.264 encoder: h264_nvenc [nvenc]\n"
    )

    assert doctor.check_stream_encoder().state is CheckState.OK


def test_the_encoder_check_says_nothing_before_a_first_stream(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An honest UNKNOWN rather than a warning: a node nobody has streamed
    from yet has not chosen badly, it has not chosen."""
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/sunshine")
    monkeypatch.setattr(doctor, "_sunshine_config_dir", lambda: tmp_path)
    (tmp_path / "sunshine.log").write_text("Info: Starting main loop\n")

    assert doctor.check_stream_encoder().state is CheckState.UNKNOWN


def _declare(
    monkeypatch: pytest.MonkeyPatch,
    *,
    inference: bool = False,
    gaming: bool = False,
    client: bool = False,
) -> None:
    """Say what this node was installed to do, for the selection tests below.

    All three are patched every time, deliberately. Patching only the one a
    test cares about leaves the others reading the real markers, which is how
    two of these tests used to pass for a reason that had nothing to do with
    what they claimed to assert.
    """
    monkeypatch.setattr(doctor, "is_node", lambda: True)
    monkeypatch.setattr(doctor, "is_inference_node", lambda: inference)
    monkeypatch.setattr(doctor, "is_gaming_node", lambda: gaming)
    monkeypatch.setattr(doctor, "is_client_node", lambda: client)


def test_a_gaming_node_gets_the_gaming_checks_too(monkeypatch: pytest.MonkeyPatch) -> None:
    _declare(monkeypatch, inference=True, gaming=True)

    checks = doctor.checks_for_this_machine()

    assert set(doctor.GAMING_CHECKS) <= set(checks)
    assert set(doctor.NODE_CHECKS) <= set(checks)


def test_a_plain_node_does_not_get_the_gaming_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    _declare(monkeypatch, inference=True)

    checks = doctor.checks_for_this_machine()

    assert set(doctor.GAMING_CHECKS).isdisjoint(checks)
    assert set(doctor.NODE_CHECKS) <= set(checks)


def test_a_node_that_declares_nothing_answers_only_the_base_questions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--role=node` on its own is the smallest machine that can be reached and
    kept up to date. It has no GPU to report on and no endpoint to probe."""
    _declare(monkeypatch)

    assert doctor.checks_for_this_machine() == doctor.NODE_CHECKS


def test_a_client_node_is_not_asked_about_a_gpu_or_a_model_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bug this pins down: these checks used to live in `NODE_CHECKS`, so a
    Raspberry Pi whose job is to display a stream reported a missing card and a
    dead inference endpoint. Both true, neither actionable, and noise is how a
    report stops being read."""
    _declare(monkeypatch, client=True)

    checks = doctor.checks_for_this_machine()

    assert set(doctor.CLIENT_CHECKS) <= set(checks)
    assert doctor.check_gpu not in checks
    assert doctor.check_inference_endpoint not in checks


def test_an_inference_node_is_asked_about_its_gpu(monkeypatch: pytest.MonkeyPatch) -> None:
    _declare(monkeypatch, inference=True)

    checks = doctor.checks_for_this_machine()

    assert set(doctor.INFERENCE_CHECKS) <= set(checks)


def test_one_machine_can_be_asked_every_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """Capabilities compose. A laptop that serves models, lends its GPU to a
    television and shows a stream is a legitimate, if unlikely, machine."""
    _declare(monkeypatch, inference=True, gaming=True, client=True)

    checks = doctor.checks_for_this_machine()

    for group in (
        doctor.NODE_CHECKS,
        doctor.INFERENCE_CHECKS,
        doctor.GAMING_CHECKS,
        doctor.CLIENT_CHECKS,
    ):
        assert set(group) <= set(checks)


def test_the_client_audio_check_catches_sound_going_to_the_wrong_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The failure it exists for is silent: PipeWire's default on a Pi is the
    3.5mm jack, so the stream carries perfect audio to a socket with nothing
    plugged into it. Hit twice on real hardware because nothing reported it."""

    class Listing:
        returncode = 0
        stdout = "   *   68. Built-in Audio Stereo   [vol: 0.40]\n"
        stderr = ""

    monkeypatch.setattr(doctor, "_run", lambda *a, **k: Listing())

    check = doctor.check_client_audio()
    assert check.state is CheckState.WARN
    assert "silence" in check.detail


def test_the_client_audio_check_is_happy_about_hdmi(monkeypatch: pytest.MonkeyPatch) -> None:
    class Listing:
        returncode = 0
        stdout = "   *   69. Built-in Audio Digital Stereo (HDMI)  [vol: 0.90]\n"
        stderr = ""

    monkeypatch.setattr(doctor, "_run", lambda *a, **k: Listing())

    assert doctor.check_client_audio().state is CheckState.OK


def test_the_client_unit_check_says_running_and_never_streaming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`is-active` knows the process is alive, not that a picture is leaving it.
    A client sat unpaired for twelve days while this said "streaming now"."""

    class Result:
        returncode = 0
        stderr = ""

        def __init__(self, out: str) -> None:
            self.stdout = out

    monkeypatch.setattr(
        doctor,
        "_run",
        lambda argv, *a, **k: Result("active\n" if "is-active" in argv else "enabled\n"),
    )

    check = doctor.check_client_unit()
    assert check.state is CheckState.OK
    assert "running" in check.detail
    assert "streaming" not in check.detail


def test_an_uninstalled_client_unit_is_a_warning_with_a_fix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Missing:
        returncode = 1
        stdout = ""
        stderr = ""

    monkeypatch.setattr(doctor, "_run", lambda *a, **k: Missing())

    check = doctor.check_client_unit()
    assert check.state is CheckState.WARN
    assert check.fix is not None


def test_no_fan_declared_is_unknown_not_a_complaint(monkeypatch: pytest.MonkeyPatch) -> None:
    """A node with no fan, or one wired straight to 5V with no control line,
    has nothing to manage and must not be told it is missing something."""
    monkeypatch.setattr(doctor, "fan_gpio", lambda: None)

    check = doctor.check_fan_control()
    assert check.state is CheckState.UNKNOWN


def test_a_recorded_pin_with_no_cooling_device_is_a_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The failure worth catching: configured but not actually in effect. An
    overlay that never registered looks exactly like working thermal
    management, which is why this asks the kernel rather than config.txt."""
    monkeypatch.setattr(doctor, "fan_gpio", lambda: 14)
    monkeypatch.setattr(doctor, "Path", lambda *a: tmp_path / "nothing-here")

    check = doctor.check_fan_control()
    assert check.state is CheckState.WARN
    assert "reboot" in check.detail.lower()


def test_a_registered_gpio_fan_is_reported_with_what_it_is_doing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    thermal = tmp_path / "thermal"
    device = thermal / "cooling_device0"
    device.mkdir(parents=True)
    (device / "type").write_text("gpio-fan")
    (device / "cur_state").write_text("0")
    monkeypatch.setattr(doctor, "fan_gpio", lambda: 14)
    monkeypatch.setattr(doctor, "Path", lambda *a: thermal)

    check = doctor.check_fan_control()
    assert check.state is CheckState.OK
    assert "idle" in check.detail

    (device / "cur_state").write_text("1")
    assert "spinning now" in doctor.check_fan_control().detail


def test_a_client_with_no_stream_host_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "stream_host", lambda: None)

    check = doctor.check_stream_host()
    assert check.state is CheckState.WARN
    assert check.fix is not None and "--stream-host" in check.fix


def test_a_blanking_display_is_a_warning_with_the_command_that_stops_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The failure it catches looked exactly like a broken client: a solid
    black stream, ten minutes into a session nobody was touching."""
    monkeypatch.setattr("workbench.render.display_blanks", lambda: True)

    check = doctor.check_display_never_blanks()

    assert check.state is CheckState.WARN
    assert check.fix is not None and "xset s off s noblank -dpms" in check.fix


def test_a_display_that_cannot_be_asked_is_unknown_not_a_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("workbench.render.display_blanks", lambda: None)

    assert doctor.check_display_never_blanks().state is CheckState.UNKNOWN


def _radio(root: Path, name: str, kind: str, soft: str = "0", hard: str = "0") -> None:
    radio = root / name
    radio.mkdir()
    (radio / "type").write_text(f"{kind}\n")
    (radio / "soft").write_text(f"{soft}\n")
    (radio / "hard").write_text(f"{hard}\n")


def test_a_soft_blocked_bluetooth_radio_warns_with_the_unblock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What homebox-node-2 reported, via `rfkill list`, with a controller in
    hand: Bluetooth and Wi-Fi both soft-blocked, as Raspberry Pi OS ships."""
    _radio(tmp_path, "rfkill0", "bluetooth", soft="1")
    _radio(tmp_path, "rfkill1", "wlan", soft="1")
    monkeypatch.setattr(doctor, "RFKILL_DIR", tmp_path)

    check = doctor.check_bluetooth()

    assert check.state is CheckState.WARN
    assert check.fix is not None and "rfkill unblock bluetooth" in check.fix


def test_an_unblocked_bluetooth_radio_passes_whatever_wifi_is_doing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wi-Fi blocked is fine on a client wired to the television's switch."""
    _radio(tmp_path, "rfkill0", "bluetooth")
    _radio(tmp_path, "rfkill1", "wlan", soft="1")
    monkeypatch.setattr(doctor, "RFKILL_DIR", tmp_path)

    assert doctor.check_bluetooth().state is CheckState.OK


def test_no_bluetooth_radio_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "RFKILL_DIR", tmp_path / "absent")

    assert doctor.check_bluetooth().state is CheckState.UNKNOWN


#: homebox-node-1's own `lsblk` tree: a 1 TB disk whose root volume Ubuntu
#: Server's installer made 100 GB, leaving ~850 GB that nothing could use.
NODE_1_LSBLK: JsonObject = {
    "blockdevices": [
        {
            "name": "nvme0n1",
            "path": "/dev/nvme0n1",
            "size": 1024209543168,
            "type": "disk",
            "mountpoint": None,
            "children": [
                {
                    "name": "nvme0n1p1",
                    "path": "/dev/nvme0n1p1",
                    "size": 1127219200,
                    "type": "part",
                    "mountpoint": "/boot/efi",
                },
                {
                    "name": "nvme0n1p2",
                    "path": "/dev/nvme0n1p2",
                    "size": 2147483648,
                    "type": "part",
                    "mountpoint": "/boot",
                },
                {
                    "name": "nvme0n1p3",
                    "path": "/dev/nvme0n1p3",
                    "size": 1020932390912,
                    "type": "part",
                    "mountpoint": None,
                    "children": [
                        {
                            "name": "ubuntu--vg-ubuntu--lv",
                            "path": "/dev/mapper/ubuntu--vg-ubuntu--lv",
                            "size": 107374182400,
                            "type": "lvm",
                            "mountpoint": "/",
                        }
                    ],
                },
            ],
        }
    ]
}


def _lsblk(monkeypatch: pytest.MonkeyPatch, tree: JsonObject | None, returncode: int = 0) -> None:
    stdout = json.dumps(tree) if tree is not None else ""
    result = subprocess.CompletedProcess(["lsblk"], returncode, stdout=stdout, stderr="")
    monkeypatch.setattr(doctor, "_run", lambda argv, **k: result)


def test_a_root_volume_given_a_tenth_of_its_disk_warns_with_the_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Steam said "46 GB free" on a 1 TB disk, and nothing said why."""
    _lsblk(monkeypatch, NODE_1_LSBLK)

    check = doctor.check_disk_allocated()

    assert check.state is CheckState.WARN
    assert "851 GB" in check.detail
    assert check.fix == "sudo lvextend -r -l +100%FREE /dev/mapper/ubuntu--vg-ubuntu--lv"


def test_a_root_volume_that_fills_its_partition_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    tree = json.loads(json.dumps(NODE_1_LSBLK))
    partition = tree["blockdevices"][0]["children"][2]
    partition["children"][0]["size"] = partition["size"] - 4 * 1024**2

    _lsblk(monkeypatch, tree)

    assert doctor.check_disk_allocated().state is CheckState.OK


def test_a_root_on_a_plain_partition_has_nothing_held_back(monkeypatch: pytest.MonkeyPatch) -> None:
    _lsblk(
        monkeypatch,
        {
            "blockdevices": [
                {
                    "name": "mmcblk0",
                    "size": 64 * 1024**3,
                    "type": "disk",
                    "mountpoint": None,
                    "children": [
                        {
                            "name": "mmcblk0p2",
                            "size": 63 * 1024**3,
                            "type": "part",
                            "mountpoint": "/",
                        }
                    ],
                }
            ]
        },
    )

    assert doctor.check_disk_allocated().state is CheckState.OK


def test_no_lsblk_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    _lsblk(monkeypatch, None, returncode=1)

    assert doctor.check_disk_allocated().state is CheckState.UNKNOWN


def test_every_machine_is_asked_about_its_disk() -> None:
    assert doctor.check_disk_allocated in doctor.HEAD_CHECKS
    assert doctor.check_disk_allocated in doctor.NODE_CHECKS


# --- Per-owner tokens ---------------------------------------------------------
#
# A project in an organisation is reached entirely through its owner's token,
# so a lapsed one stops that project at its first fetch. The same clock as the
# shared token, watched the same way.


def test_no_owner_tokens_is_not_a_problem(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env_file(monkeypatch, tmp_path, "WORKBENCH_GITHUB_TOKEN=github_pat_abc\n")

    assert doctor.check_owner_github_tokens().state is CheckState.OK


def test_an_owner_token_only_in_the_env_file_is_checked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env_file(monkeypatch, tmp_path, "WORKBENCH_GITHUB_TOKEN_PIVOT_ROBOTS=github_pat_pivot\n")
    github_answers(monkeypatch, FakeResponse(401))

    check = doctor.check_owner_github_tokens()

    assert check.state is CheckState.FAIL
    assert "WORKBENCH_GITHUB_TOKEN_PIVOT_ROBOTS" in check.detail
    assert "github_pat_pivot" not in check.detail


def test_an_owner_token_close_to_expiry_warns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env_file(monkeypatch, tmp_path, "WORKBENCH_GITHUB_TOKEN_PIVOT_ROBOTS=github_pat_pivot\n")
    soon = (datetime.now(UTC) + timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S UTC")
    github_answers(monkeypatch, FakeResponse(200, {"github-authentication-token-expiration": soon}))

    assert doctor.check_owner_github_tokens().state is CheckState.WARN


def test_owner_tokens_are_skipped_offline() -> None:
    """The page banner probes offline, and this one needs GitHub."""
    assert "github-owner-tokens" in doctor.NETWORK_CHECKS
