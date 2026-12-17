"""Branch naming and the git commands built on it.

Branch names are derived from user-typed task titles, which arrive with
punctuation, emoji, and arbitrary length. git rejects a good deal of that, and
the failure would surface as a run that dies immediately with a git error
rather than as anything a person could act on.
"""

import subprocess
from pathlib import Path

import pytest

from workbench.config.agent import agent_database, agent_database_dir
from workbench.git.changes import diffstat, has_commits
from workbench.git.commands import GitFailed, GitOk
from workbench.git.tests.worktrees.remotes import commit_more
from workbench.git.worktrees import (
    WorktreeReady,
    branch_name,
    clone_path_for,
    ensure_worktree,
    fetch_checkout,
    local_checkout,
    remove_worktree,
    run_setup_command,
    slugify,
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
    """A title becomes a fragment that is safe in a branch's name."""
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
    """A branch's name has Workbench's prefix and the task's id."""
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
    """`ensure_worktree` makes the branch and its checkout."""
    result = ensure_worktree(repo, task_id=1, title="Add route tests", base_branch="main")

    assert isinstance(result, WorktreeReady)
    assert result.branch == "workbench/task-1-add-route-tests"
    assert (result.path / "README.md").exists()


def test_ensure_worktree_is_idempotent(repo: Path) -> None:
    """Asking for a worktree twice gives the same one."""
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
    """Removing a worktree removes its scratch database."""
    ready = ensure_worktree(repo, task_id=1, title="Doomed", base_branch="main")
    assert isinstance(ready, WorktreeReady)
    agent_database(ready.path).write_text("", encoding="utf-8")

    remove_worktree(repo, ready.path)

    assert not agent_database_dir(ready.path).exists()


def test_has_commits_is_false_before_any_work(repo: Path) -> None:
    """A new branch has no commits of its own."""
    result = ensure_worktree(repo, task_id=1, title="Nothing yet", base_branch="main")

    assert isinstance(result, WorktreeReady)
    assert has_commits(result.path, "main") is False


def test_has_commits_and_diffstat_see_committed_work(repo: Path) -> None:
    """Committed work shows in `has_commits` and in the diffstat."""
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


# --- Fetching before branching -------------------------------------------------


def test_a_worktree_branches_from_a_stale_origin_without_a_fetch(
    cloned_repo: tuple[Path, Path],
) -> None:
    """Pinning the trap itself, before pinning its fix."""
    origin, checkout = cloned_repo
    commit_more(origin, "new.txt")

    result = ensure_worktree(checkout, task_id=1, title="x", base_branch="main")

    assert isinstance(result, WorktreeReady)
    assert not (result.path / "new.txt").exists()


def test_fetching_first_picks_up_what_origin_has_now(cloned_repo: tuple[Path, Path]) -> None:
    """Fetching first picks up what origin has now."""
    origin, checkout = cloned_repo
    commit_more(origin, "new.txt")

    assert isinstance(fetch_checkout(checkout), GitOk)
    result = ensure_worktree(checkout, task_id=1, title="x", base_branch="main")

    assert isinstance(result, WorktreeReady)
    assert (result.path / "new.txt").exists()


def test_fetch_checkout_is_a_no_op_without_a_remote(repo: Path) -> None:
    """`clone_project` calls this even for a from-scratch repository in tests."""
    assert isinstance(fetch_checkout(repo), GitOk)


# --- Deriving the checkout -----------------------------------------------------


# The clone's location used to be stored on the project row. It is derived now
# because this database is copied between instances: staging restores a
# snapshot of production on every deploy, so a stored absolute path arrived in
# staging still pointing at production's checkout — and once runs exist, that
# means staging creating worktrees inside production's repository.


def test_an_uncloned_project_has_no_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An uncloned project has no checkout."""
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
    """A real clone is found."""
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


# --- A base that exists only on the remote -------------------------------------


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
    """Commits are counted against the remote's base branch."""
    _, worktree = branched_from_staging
    (worktree / "new.py").write_text("x = 1\n")
    subprocess.run(("git", "add", "."), cwd=worktree, check=True, capture_output=True)
    subprocess.run(("git", "commit", "-m", "work"), cwd=worktree, check=True, capture_output=True)

    assert has_commits(worktree, "staging") is True


def test_diffstat_measures_against_the_remote_base(
    branched_from_staging: tuple[Path, Path],
) -> None:
    """The diffstat is taken against the remote's base branch."""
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
