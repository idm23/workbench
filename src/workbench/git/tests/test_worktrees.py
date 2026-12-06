"""Branch naming and the git commands built on it.

Branch names are derived from user-typed task titles, which arrive with
punctuation, emoji, and arbitrary length. git rejects a good deal of that, and
the failure would surface as a run that dies immediately with a git error
rather than as anything a person could act on.
"""

import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest

from workbench.config import agent_database, agent_database_dir
from workbench.git.worktrees import (
    Discarded,
    GitFailed,
    GitOk,
    NothingToDiscard,
    Synced,
    SyncRefused,
    WorktreeReady,
    _explain_refusal,
    branch_name,
    clone_path_for,
    diffstat,
    discard_changes,
    ensure_push_remote,
    ensure_worktree,
    fetch_checkout,
    has_commits,
    local_checkout,
    network_environment,
    remove_worktree,
    run_setup_command,
    slugify,
    sync_worktree,
)


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Add route tests", "add-route-tests"),
        ("Fix the /users/{id} route", "fix-the-users-id-route"),
        ("  padded  ", "padded"),
        ("Trailing punctuation!!!", "trailing-punctuation"),
        ("multiple   spaces", "multiple-spaces"),
        ("MiXeD CaSe", "mixed-case"),
    ],
)
def test_slugify(title: str, expected: str) -> None:
    assert slugify(title) == expected


def test_slugify_falls_back_when_nothing_survives() -> None:
    """A title of pure punctuation still has to produce a usable branch."""
    assert slugify("!!!") == "task"
    assert slugify("") == "task"


def test_slugify_does_not_end_in_a_hyphen_after_truncation() -> None:
    """git accepts it, but `task-12-add-support-for-` reads like a bug."""
    slug = slugify("add support for a really long thing that keeps going", limit=20)

    assert not slug.endswith("-")
    assert len(slug) <= 20


def test_branch_name_is_namespaced_and_includes_the_id() -> None:
    assert branch_name(12, "Add route tests") == "workbench/task-12-add-route-tests"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A real git repository with one commit, and worktrees pointed at tmp."""
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "data" / "workbench.db"))

    path = tmp_path / "repo"
    path.mkdir()

    def run(*args: str) -> None:
        subprocess.run(args, cwd=path, check=True, capture_output=True)

    run("git", "init", "-b", "main")
    run("git", "config", "user.email", "test@example.com")
    run("git", "config", "user.name", "Test")
    (path / "README.md").write_text("hello\n")
    run("git", "add", ".")
    run("git", "commit", "-m", "first")
    return path


def test_ensure_worktree_creates_a_branch_and_checkout(repo: Path) -> None:
    result = ensure_worktree(repo, task_id=1, title="Add route tests", base_branch="main")

    assert isinstance(result, WorktreeReady)
    assert result.branch == "workbench/task-1-add-route-tests"
    assert (result.path / "README.md").exists()


def test_ensure_worktree_is_idempotent(repo: Path) -> None:
    first = ensure_worktree(repo, task_id=1, title="Same task", base_branch="main")
    second = ensure_worktree(repo, task_id=1, title="Same task", base_branch="main")

    assert first == second


def test_a_setup_command_gets_the_scratch_database(repo: Path, tmp_path: Path) -> None:
    """It runs the task branch's code, so it must not migrate production (#87)."""
    ready = ensure_worktree(repo, task_id=1, title="Setup", base_branch="main")
    assert isinstance(ready, WorktreeReady)

    result = run_setup_command(ready.path, 'echo "$WORKBENCH_DB"')

    assert isinstance(result, GitOk)
    assert result.stdout == str(agent_database(ready.path))
    assert result.stdout != str(tmp_path / "data" / "workbench.db")


def test_removing_a_worktree_removes_its_scratch_database(repo: Path) -> None:
    ready = ensure_worktree(repo, task_id=1, title="Doomed", base_branch="main")
    assert isinstance(ready, WorktreeReady)
    agent_database(ready.path).write_text("", encoding="utf-8")

    remove_worktree(repo, ready.path)

    assert not agent_database_dir(ready.path).exists()


def test_has_commits_is_false_before_any_work(repo: Path) -> None:
    result = ensure_worktree(repo, task_id=1, title="Nothing yet", base_branch="main")

    assert isinstance(result, WorktreeReady)
    assert has_commits(result.path, "main") is False


def test_has_commits_and_diffstat_see_committed_work(repo: Path) -> None:
    result = ensure_worktree(repo, task_id=1, title="Do work", base_branch="main")
    assert isinstance(result, WorktreeReady)
    worktree = result.path

    (worktree / "new.txt").write_text("content\n")
    for args in (
        ("git", "add", "."),
        ("git", "-c", "user.email=t@e.com", "-c", "user.name=T", "commit", "-m", "work"),
    ):
        subprocess.run(args, cwd=worktree, check=True, capture_output=True)

    assert has_commits(worktree, "main") is True
    assert "new.txt" in diffstat(worktree, "main")


def test_diffstat_of_a_missing_worktree_is_empty_not_an_error(tmp_path: Path) -> None:
    """Callers render this straight into a page; it must never raise."""
    assert diffstat(tmp_path / "gone", "main") == ""


def test_git_failure_is_returned_not_raised(repo: Path) -> None:
    """The result-type contract: a bad ref is data, not an exception."""
    result = ensure_worktree(repo, task_id=1, title="x", base_branch="no-such-branch")

    assert isinstance(result, GitFailed)
    assert result.stderr  # git's own explanation, for the page


def test_worktree_survives_its_directory_being_deleted(repo: Path) -> None:
    """The branch outlives the checkout, so a wiped worktree can re-attach.

    `data/` is disposable in a way the branch is not — losing the directory
    must not strand the work that was committed to it.
    """
    first = ensure_worktree(repo, task_id=7, title="Recoverable", base_branch="main")
    assert isinstance(first, WorktreeReady)

    subprocess.run(
        ["git", "worktree", "remove", "--force", str(first.path)],
        cwd=repo,
        check=True,
        capture_output=True,
    )

    second = ensure_worktree(repo, task_id=7, title="Recoverable", base_branch="main")

    assert isinstance(second, WorktreeReady)
    assert second.branch == first.branch


# --- Fetching before branching ----------------------------------------------
#
# `ensure_worktree` branches from `origin/<base>`, which is only as fresh as
# the checkout's last fetch. A clone made once and never fetched again is
# exactly the trap this fixes: a task started days after the clone would
# otherwise branch from whatever `origin/main` happened to be back then.


@pytest.fixture
def cloned_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """A checkout with an `origin` it can actually fetch from.

    A second local repository rather than a mock, so `git fetch` and
    `origin/main` behave exactly as they would against GitHub.
    """
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "data" / "workbench.db"))

    origin = tmp_path / "origin"
    origin.mkdir()

    def git(*args: str, cwd: Path = origin) -> None:
        subprocess.run(("git", *args), cwd=cwd, check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (origin / "README.md").write_text("hello\n")
    git("add", ".")
    git("commit", "-m", "first")

    checkout = tmp_path / "checkout"
    git("clone", str(origin), str(checkout), cwd=tmp_path)
    return origin, checkout


def _commit_more(origin: Path, name: str) -> None:
    (origin / name).write_text("later\n")
    subprocess.run(("git", "add", "."), cwd=origin, check=True, capture_output=True)
    subprocess.run(
        ("git", "-c", "user.email=t@e.com", "-c", "user.name=T", "commit", "-m", name),
        cwd=origin,
        check=True,
        capture_output=True,
    )


def test_a_worktree_branches_from_a_stale_origin_without_a_fetch(
    cloned_repo: tuple[Path, Path],
) -> None:
    """Pinning the trap itself, before pinning its fix."""
    origin, checkout = cloned_repo
    _commit_more(origin, "new.txt")

    result = ensure_worktree(checkout, task_id=1, title="x", base_branch="main")

    assert isinstance(result, WorktreeReady)
    assert not (result.path / "new.txt").exists()


def test_fetching_first_picks_up_what_origin_has_now(cloned_repo: tuple[Path, Path]) -> None:
    origin, checkout = cloned_repo
    _commit_more(origin, "new.txt")

    assert isinstance(fetch_checkout(checkout), GitOk)
    result = ensure_worktree(checkout, task_id=1, title="x", base_branch="main")

    assert isinstance(result, WorktreeReady)
    assert (result.path / "new.txt").exists()


def test_fetch_checkout_is_a_no_op_without_a_remote(repo: Path) -> None:
    """`clone_project` calls this even for a from-scratch repository in tests."""
    assert isinstance(fetch_checkout(repo), GitOk)


# --- Reading a private repository ------------------------------------------
#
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


def test_a_configured_token_is_what_git_sends_to_github(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKBENCH_GITHUB_TOKEN", "github_pat_abc")

    answered = _credential_for("https://github.com/idm23/private", network_environment())

    assert "username=x-access-token" in answered
    assert "password=github_pat_abc" in answered


def test_the_token_is_never_offered_to_anywhere_but_github(monkeypatch: pytest.MonkeyPatch) -> None:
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
    refused = GitFailed("git clone failed (exit 128).", stderr="fatal: No space left on device")

    assert _explain_refusal(refused, "idm23") == refused


def test_an_owner_with_its_own_token_is_read_with_that_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
    from workbench.git import worktrees

    _, checkout = cloned_repo
    subprocess.run(
        ("git", "remote", "set-url", "origin", "https://github.com/Pivot-Robots/pivot"),
        cwd=checkout,
        check=True,
        capture_output=True,
    )

    assert worktrees._origin_owner(checkout) == "Pivot-Robots"


# --- Syncing a worktree with its origin -------------------------------------
#
# A branch is set once, when `ensure_worktree` first creates it, and nothing
# brings it forward after that. Left sitting between planning and approving,
# it drifts behind whatever its origin has since gained — the same problem
# the fetch fix above solves for a *new* worktree, but for one that already
# exists. `sync_worktree` is a fast-forward-only merge: it must never lose
# work, so every refusal case here matters as much as the happy path.


def test_sync_fast_forwards_a_clean_worktree(cloned_repo: tuple[Path, Path]) -> None:
    origin, checkout = cloned_repo
    worktree = ensure_worktree(checkout, task_id=1, title="x", base_branch="main")
    assert isinstance(worktree, WorktreeReady)
    _commit_more(origin, "new.txt")

    result = sync_worktree(checkout, worktree.path, "main")

    assert isinstance(result, Synced)
    assert (worktree.path / "new.txt").exists()


def test_sync_fetches_first(cloned_repo: tuple[Path, Path]) -> None:
    """Otherwise it would only ever catch up to whatever the last fetch saw."""
    origin, checkout = cloned_repo
    worktree = ensure_worktree(checkout, task_id=1, title="x", base_branch="main")
    assert isinstance(worktree, WorktreeReady)
    _commit_more(origin, "new.txt")

    result = sync_worktree(checkout, worktree.path, "main")

    assert isinstance(result, Synced)


def test_sync_is_a_harmless_no_op_when_already_current(cloned_repo: tuple[Path, Path]) -> None:
    _, checkout = cloned_repo
    worktree = ensure_worktree(checkout, task_id=1, title="x", base_branch="main")
    assert isinstance(worktree, WorktreeReady)

    assert isinstance(sync_worktree(checkout, worktree.path, "main"), Synced)


def test_sync_refuses_a_dirty_worktree(cloned_repo: tuple[Path, Path]) -> None:
    """Someone's in-progress work — a button press must never touch it."""
    origin, checkout = cloned_repo
    worktree = ensure_worktree(checkout, task_id=1, title="x", base_branch="main")
    assert isinstance(worktree, WorktreeReady)
    (worktree.path / "scratch.txt").write_text("not committed\n")
    _commit_more(origin, "new.txt")

    result = sync_worktree(checkout, worktree.path, "main")

    assert isinstance(result, SyncRefused)
    assert "uncommitted" in result.message
    assert (worktree.path / "scratch.txt").exists()
    assert not (worktree.path / "new.txt").exists()


def test_sync_refuses_a_branch_with_its_own_commits(cloned_repo: tuple[Path, Path]) -> None:
    """Not a fast-forward, and forcing it through would risk losing work."""
    origin, checkout = cloned_repo
    worktree = ensure_worktree(checkout, task_id=1, title="x", base_branch="main")
    assert isinstance(worktree, WorktreeReady)
    (worktree.path / "own_work.txt").write_text("mine\n")
    subprocess.run(("git", "add", "."), cwd=worktree.path, check=True, capture_output=True)
    subprocess.run(
        ("git", "-c", "user.email=t@e.com", "-c", "user.name=T", "commit", "-m", "own work"),
        cwd=worktree.path,
        check=True,
        capture_output=True,
    )
    _commit_more(origin, "new.txt")

    result = sync_worktree(checkout, worktree.path, "main")

    assert isinstance(result, SyncRefused)
    assert "commits of its own" in result.message
    assert (worktree.path / "own_work.txt").exists()


def test_sync_falls_back_to_a_local_only_base(cloned_repo: tuple[Path, Path]) -> None:
    """A base that names another task's own branch, never pushed to origin."""
    _, checkout = cloned_repo
    first = ensure_worktree(checkout, task_id=1, title="x", base_branch="main")
    assert isinstance(first, WorktreeReady)
    (first.path / "shared.txt").write_text("v1\n")
    subprocess.run(("git", "add", "."), cwd=first.path, check=True, capture_output=True)
    subprocess.run(
        ("git", "-c", "user.email=t@e.com", "-c", "user.name=T", "commit", "-m", "v1"),
        cwd=first.path,
        check=True,
        capture_output=True,
    )

    second = ensure_worktree(checkout, task_id=2, title="y", base_branch=first.branch)
    assert isinstance(second, WorktreeReady)

    (first.path / "shared.txt").write_text("v2\n")
    subprocess.run(("git", "add", "."), cwd=first.path, check=True, capture_output=True)
    subprocess.run(
        ("git", "-c", "user.email=t@e.com", "-c", "user.name=T", "commit", "-m", "v2"),
        cwd=first.path,
        check=True,
        capture_output=True,
    )

    result = sync_worktree(checkout, second.path, first.branch)

    assert isinstance(result, Synced)
    assert (second.path / "shared.txt").read_text() == "v2\n"


# --- Deriving the checkout ---------------------------------------------------
#
# The clone's location used to be stored on the project row. It is derived now
# because this database is copied between instances: staging restores a
# snapshot of production on every deploy, so a stored absolute path arrived in
# staging still pointing at production's checkout — and once runs exist, that
# means staging creating worktrees inside production's repository.


def test_an_uncloned_project_has_no_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "data" / "workbench.db"))

    assert local_checkout("idm23", "workbench") is None


def test_a_directory_without_git_is_not_a_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A half-finished clone, or someone's mkdir. Not something to run in."""
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "data" / "workbench.db"))
    clone_path_for("idm23", "workbench").mkdir(parents=True)

    assert local_checkout("idm23", "workbench") is None


def test_a_real_clone_is_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "data" / "workbench.db"))
    path = clone_path_for("idm23", "workbench")
    (path / ".git").mkdir(parents=True)

    assert local_checkout("idm23", "workbench") == path


def test_each_instance_resolves_its_own_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole reason this is derived rather than stored.

    Two installs share a machine and a database, and must never resolve to each
    other's clone.
    """
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "production" / "workbench.db"))
    production = clone_path_for("idm23", "workbench")
    (production / ".git").mkdir(parents=True)
    assert local_checkout("idm23", "workbench") == production

    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "staging" / "workbench.db"))
    assert clone_path_for("idm23", "workbench") != production
    # Staging has restored production's database but has no clone of its own,
    # so it correctly reports having nothing to work in.
    assert local_checkout("idm23", "workbench") is None


# --- Pushing over SSH rather than HTTPS ---------------------------------------
#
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


def test_an_https_remote_gains_an_ssh_push_url(https_checkout: Path) -> None:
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


# --- A base that exists only on the remote ------------------------------------
#
# A clone has a local branch for the one it checked out and no other, so a task
# branched from `staging` has only `origin/staging` to measure against.
# `ensure_worktree` always knew that; `has_commits` and `diffstat` did not, and
# the first task ever branched from staging reported no commits for a run that
# had made one.


@pytest.fixture
def branched_from_staging(cloned_repo: tuple[Path, Path]) -> tuple[Path, Path]:
    """A worktree cut from a base the checkout has no local branch for."""
    origin, checkout = cloned_repo

    def git(*args: str, cwd: Path) -> None:
        subprocess.run(("git", *args), cwd=cwd, check=True, capture_output=True)

    git("branch", "staging", cwd=origin)
    git("fetch", "origin", cwd=checkout)
    # Config is not cloned, and CI runners have no global identity — without
    # this the commits below fail there while passing on a developer's box.
    git("config", "user.email", "test@example.com", cwd=checkout)
    git("config", "user.name", "Test", cwd=checkout)

    result = ensure_worktree(checkout, 34, "a task", "staging")
    assert isinstance(result, WorktreeReady)
    return checkout, result.path


def test_a_local_branch_for_the_base_does_not_exist(
    branched_from_staging: tuple[Path, Path],
) -> None:
    """The precondition. If this ever stops being true the tests below stop
    testing anything."""
    checkout, _ = branched_from_staging

    probe = subprocess.run(
        ("git", "rev-parse", "--verify", "staging"), cwd=checkout, capture_output=True
    )

    assert probe.returncode != 0


def test_has_commits_measures_against_the_remote_base(
    branched_from_staging: tuple[Path, Path],
) -> None:
    _, worktree = branched_from_staging
    (worktree / "new.py").write_text("x = 1\n")
    subprocess.run(("git", "add", "."), cwd=worktree, check=True, capture_output=True)
    subprocess.run(("git", "commit", "-m", "work"), cwd=worktree, check=True, capture_output=True)

    assert has_commits(worktree, "staging") is True


def test_diffstat_measures_against_the_remote_base(
    branched_from_staging: tuple[Path, Path],
) -> None:
    _, worktree = branched_from_staging
    (worktree / "new.py").write_text("x = 1\n")
    subprocess.run(("git", "add", "."), cwd=worktree, check=True, capture_output=True)
    subprocess.run(("git", "commit", "-m", "work"), cwd=worktree, check=True, capture_output=True)

    assert "new.py" in diffstat(worktree, "staging")


def test_a_base_that_resolves_to_nothing_is_reported_not_assumed_empty(
    branched_from_staging: tuple[Path, Path],
) -> None:
    """The failure that made this expensive: `no commits` and `could not ask`
    are different answers, and only one of them means there is no work."""
    _, worktree = branched_from_staging

    assert isinstance(has_commits(worktree, "no-such-branch"), GitFailed)


# --- Discarding what blocks a sync ------------------------------------------
#
# The point of this is to be reversible. A test that only checked the worktree
# came back clean would pass just as happily on `reset --hard`, which is the
# implementation this deliberately is not.


def test_discard_clears_a_dirty_worktree(cloned_repo: tuple[Path, Path]) -> None:
    _, checkout = cloned_repo
    worktree = ensure_worktree(checkout, task_id=1, title="x", base_branch="main")
    assert isinstance(worktree, WorktreeReady)
    (worktree.path / "README.md").write_text("edited\n")

    result = discard_changes(worktree.path)

    assert isinstance(result, Discarded)
    assert isinstance(sync_worktree(checkout, worktree.path, "main"), Synced)


def test_discard_keeps_the_work_it_took(cloned_repo: tuple[Path, Path]) -> None:
    """`git stash pop` has to bring it all back, or this is just deletion."""
    _, checkout = cloned_repo
    worktree = ensure_worktree(checkout, task_id=1, title="x", base_branch="main")
    assert isinstance(worktree, WorktreeReady)
    (worktree.path / "README.md").write_text("edited by hand\n")

    result = discard_changes(worktree.path)
    assert isinstance(result, Discarded)
    subprocess.run(("git", "stash", "pop"), cwd=worktree.path, check=True, capture_output=True)

    assert (worktree.path / "README.md").read_text() == "edited by hand\n"


def test_discard_takes_untracked_files_too(cloned_repo: tuple[Path, Path]) -> None:
    """An untracked file blocks a sync exactly as a modified one does."""
    _, checkout = cloned_repo
    worktree = ensure_worktree(checkout, task_id=1, title="x", base_branch="main")
    assert isinstance(worktree, WorktreeReady)
    (worktree.path / "scratch.txt").write_text("never added\n")

    assert isinstance(discard_changes(worktree.path), Discarded)
    assert not (worktree.path / "scratch.txt").exists()
    assert isinstance(sync_worktree(checkout, worktree.path, "main"), Synced)


def test_discard_on_a_clean_worktree_is_not_a_failure(cloned_repo: tuple[Path, Path]) -> None:
    """Pressing the button twice is an ordinary thing to do."""
    _, checkout = cloned_repo
    worktree = ensure_worktree(checkout, task_id=1, title="x", base_branch="main")
    assert isinstance(worktree, WorktreeReady)

    assert isinstance(discard_changes(worktree.path), NothingToDiscard)


def test_discard_names_the_stash_it_made(cloned_repo: tuple[Path, Path]) -> None:
    """The notice quotes this back, so it has to be a real reference."""
    _, checkout = cloned_repo
    worktree = ensure_worktree(checkout, task_id=1, title="x", base_branch="main")
    assert isinstance(worktree, WorktreeReady)
    (worktree.path / "first.txt").write_text("one\n")
    discard_changes(worktree.path)
    (worktree.path / "second.txt").write_text("two\n")

    result = discard_changes(worktree.path)

    assert isinstance(result, Discarded)
    listed = subprocess.run(
        ("git", "stash", "list", "--format=%gd"),
        cwd=worktree.path,
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stash in listed.stdout.split()
