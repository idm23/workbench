"""Reading a private repository, and pushing over SSH rather than HTTPS."""

import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest

from workbench.git.commands import GitFailed, GitOk, network_environment
from workbench.git.pushing import ensure_push_remote
from workbench.git.worktrees import _explain_refusal, fetch_checkout

# A private repository is cloned over HTTPS with WORKBENCH_GITHUB_TOKEN, given
# to git through a credential helper that exists only in the environment of
# the one command that needs it. These ask git itself what it would send,
# with `git credential fill` — the same lookup a clone makes after GitHub says
# 401 — so the helper's quoting is proven against a real git rather than read.


def _credential_for(url: str, env: Mapping[str, str]) -> str:
    """What git would hand GitHub for `url`, or its complaint if nothing."""
    answered = subprocess.run(
        ["git", "credential", "fill"],
        input=f"url={url}\n\n",
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    return answered.stdout + answered.stderr


# --- Reading a private repository ----------------------------------------------


def test_a_configured_token_is_what_git_sends_to_github(monkeypatch: pytest.MonkeyPatch) -> None:
    """A configured token is what git sends to GitHub."""
    monkeypatch.setenv("WORKBENCH_GITHUB_TOKEN", "github_pat_abc")

    answered = _credential_for("https://github.com/idm23/private", network_environment())

    assert "username=x-access-token" in answered
    assert "password=github_pat_abc" in answered


def test_the_token_is_never_offered_to_anywhere_but_github(monkeypatch: pytest.MonkeyPatch) -> None:
    """The token is never offered to anywhere but GitHub."""
    monkeypatch.setenv("WORKBENCH_GITHUB_TOKEN", "github_pat_abc")

    answered = _credential_for("https://example.com/someone/repo", network_environment())

    assert "github_pat_abc" not in answered


def test_without_a_token_git_refuses_rather_than_prompting(monkeypatch: pytest.MonkeyPatch) -> None:
    """A clone from a web request has nobody to type a password; a prompt is
    a hang until the timeout."""
    monkeypatch.delenv("WORKBENCH_GITHUB_TOKEN", raising=False)
    env = network_environment()

    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert "GIT_CONFIG_COUNT" not in env


def test_the_token_stays_out_of_the_clones_own_config(
    monkeypatch: pytest.MonkeyPatch, cloned_repo: tuple[Path, Path]
) -> None:
    """An agent works beside the clone, and must not inherit the credential
    just by running `git fetch` there."""
    monkeypatch.setenv("WORKBENCH_GITHUB_TOKEN", "github_pat_abc")
    _, checkout = cloned_repo

    assert isinstance(fetch_checkout(checkout), GitOk)

    config = (checkout / ".git" / "config").read_text()
    assert "github_pat_abc" not in config
    assert "credential" not in config


def test_a_private_clone_without_a_token_names_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    """A private clone without a token names the setting."""
    monkeypatch.delenv("WORKBENCH_GITHUB_TOKEN", raising=False)
    refused = GitFailed(
        "git clone failed (exit 128).",
        stderr="fatal: could not read Username for 'https://github.com': terminal prompts disabled",
    )

    explained = _explain_refusal(refused, "Pivot-Robots")

    assert "private" in explained.message
    assert "WORKBENCH_GITHUB_TOKEN_PIVOT_ROBOTS" in explained.message


def test_a_shared_token_refused_by_another_owner_names_that_owners_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The likeliest reason the shared token cannot read an organisation's
    repository is that it was minted for a different owner, and no amount of
    re-granting fixes that."""
    monkeypatch.setenv("WORKBENCH_GITHUB_TOKEN", "github_pat_abc")
    monkeypatch.delenv("WORKBENCH_GITHUB_TOKEN_PIVOT_ROBOTS", raising=False)
    refused = GitFailed("git clone failed (exit 128).", stderr="fatal: Authentication failed")

    explained = _explain_refusal(refused, "Pivot-Robots")

    assert "WORKBENCH_GITHUB_TOKEN_PIVOT_ROBOTS" in explained.message


def test_a_clone_that_failed_for_another_reason_is_left_alone() -> None:
    """A clone that failed for another reason is left alone."""
    refused = GitFailed("git clone failed (exit 128).", stderr="fatal: No space left on device")

    assert _explain_refusal(refused, "idm23") == refused


def test_an_owner_with_its_own_token_is_read_with_that_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An owner with its own token is read with that token."""
    monkeypatch.setenv("WORKBENCH_GITHUB_TOKEN", "github_pat_shared")
    monkeypatch.setenv("WORKBENCH_GITHUB_TOKEN_PIVOT_ROBOTS", "github_pat_pivot")

    pivot = _credential_for(
        "https://github.com/Pivot-Robots/pivot", network_environment("Pivot-Robots")
    )
    other = _credential_for("https://github.com/idm23/workbench", network_environment("idm23"))

    assert "password=github_pat_pivot" in pivot
    assert "password=github_pat_shared" in other


def test_a_fetch_finds_the_owner_from_the_clones_origin(
    monkeypatch: pytest.MonkeyPatch, cloned_repo: tuple[Path, Path]
) -> None:
    """Nothing passes an owner to a fetch; the clone already knows whose it is."""
    from workbench.git import commands

    _, checkout = cloned_repo
    subprocess.run(
        ("git", "remote", "set-url", "origin", "https://github.com/Pivot-Robots/pivot"),
        cwd=checkout,
        check=True,
        capture_output=True,
    )

    assert commands.origin_owner(checkout) == "Pivot-Robots"


# Every clone is made from `RepoRef.url`, which is always HTTPS, so `origin`
# is HTTPS and a push asks for a password GitHub stopped accepting. Nothing
# noticed because fetching a public repository needs no credentials at all —
# push is the first operation in a run that authenticates.


def _remote(path: Path, which: str) -> str:
    args = ["git", "remote", "get-url"] + (["--push"] if which == "push" else []) + ["origin"]
    return subprocess.run(args, cwd=path, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def https_checkout(cloned_repo: tuple[Path, Path]) -> Path:
    """A checkout whose `origin` is a GitHub HTTPS URL, as every real one is."""
    _, checkout = cloned_repo
    subprocess.run(
        ("git", "remote", "set-url", "origin", "https://github.com/idm23/workbench"),
        cwd=checkout,
        check=True,
        capture_output=True,
    )
    return checkout


# --- Pushing over SSH rather than HTTPS ----------------------------------------


def test_an_https_remote_gains_an_ssh_push_url(https_checkout: Path) -> None:
    """An HTTPS remote gains an SSH push url."""
    assert isinstance(ensure_push_remote(https_checkout), GitOk)

    assert _remote(https_checkout, "push") == "git@github.com:idm23/workbench.git"


def test_the_fetch_url_is_left_alone(https_checkout: Path) -> None:
    """The whole point of splitting them. Making fetch SSH too would mean a
    key is needed just to add a public project, which is a worse trade than
    the bug it fixes."""
    ensure_push_remote(https_checkout)

    assert _remote(https_checkout, "fetch") == "https://github.com/idm23/workbench"


def test_repairing_is_idempotent(https_checkout: Path) -> None:
    """It runs on the way into every push, not once at clone time — because
    the clones that need it already exist and nothing re-clones them."""
    ensure_push_remote(https_checkout)
    ensure_push_remote(https_checkout)

    assert _remote(https_checkout, "push") == "git@github.com:idm23/workbench.git"


def test_an_ssh_remote_is_left_exactly_as_it_is(cloned_repo: tuple[Path, Path]) -> None:
    """An SSH remote is left exactly as it is."""
    _, checkout = cloned_repo
    subprocess.run(
        ("git", "remote", "set-url", "origin", "git@github.com:someone/other.git"),
        cwd=checkout,
        check=True,
        capture_output=True,
    )

    assert isinstance(ensure_push_remote(checkout), GitOk)
    assert _remote(checkout, "push") == "git@github.com:someone/other.git"


def test_an_owner_with_its_own_token_pushes_over_https(
    monkeypatch: pytest.MonkeyPatch, https_checkout: Path
) -> None:
    """The machine's SSH key belongs to one owner's repositories. An owner
    with its own token is reached entirely through it, push included."""
    monkeypatch.setenv("WORKBENCH_GITHUB_TOKEN_IDM23", "github_pat_abc")
    subprocess.run(
        ("git", "remote", "set-url", "--push", "origin", "git@github.com:idm23/workbench.git"),
        cwd=https_checkout,
        check=True,
        capture_output=True,
    )

    assert isinstance(ensure_push_remote(https_checkout), GitOk)

    assert _remote(https_checkout, "push") == "https://github.com/idm23/workbench"
    assert "github_pat_abc" not in (https_checkout / ".git" / "config").read_text()


def test_the_shared_token_alone_leaves_pushing_on_ssh(
    monkeypatch: pytest.MonkeyPatch, https_checkout: Path
) -> None:
    """Unchanged for every project that worked before per-owner tokens."""
    monkeypatch.setenv("WORKBENCH_GITHUB_TOKEN", "github_pat_abc")
    monkeypatch.delenv("WORKBENCH_GITHUB_TOKEN_IDM23", raising=False)

    ensure_push_remote(https_checkout)

    assert _remote(https_checkout, "push") == "git@github.com:idm23/workbench.git"


def test_a_remote_that_is_not_github_is_refused_rather_than_guessed_at(
    cloned_repo: tuple[Path, Path],
) -> None:
    """A local path, a self-hosted forge, anything else. Guessing at a push
    URL is how a run pushes somewhere nobody meant it to — and the fixture's
    own `origin` is a directory, so this is the ordinary case in tests."""
    _, checkout = cloned_repo

    result = ensure_push_remote(checkout)

    assert isinstance(result, GitFailed)
    assert "not a GitHub remote" in result.message
