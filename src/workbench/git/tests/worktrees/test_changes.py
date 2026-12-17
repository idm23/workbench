"""Syncing a worktree with its origin, and discarding what blocks that."""

import subprocess
from pathlib import Path

from workbench.git.changes import Discarded, NothingToDiscard, discard_changes
from workbench.git.tests.worktrees.remotes import commit_more
from workbench.git.worktrees import (
    Synced,
    SyncRefused,
    WorktreeReady,
    ensure_worktree,
    sync_worktree,
)

# --- Syncing a worktree with its origin ----------------------------------------


# A branch is set once, when `ensure_worktree` first creates it, and nothing
# brings it forward after that. Left sitting between planning and approving,
# it drifts behind whatever its origin has since gained — the same problem
# the fetch fix above solves for a *new* worktree, but for one that already
# exists. `sync_worktree` is a fast-forward-only merge: it must never lose
# work, so every refusal case here matters as much as the happy path.


def test_sync_fast_forwards_a_clean_worktree(cloned_repo: tuple[Path, Path]) -> None:
    """Syncing fast-forwards a clean worktree."""
    origin, checkout = cloned_repo
    worktree = ensure_worktree(checkout, task_id=1, title="x", base_branch="main")
    assert isinstance(worktree, WorktreeReady)
    commit_more(origin, "new.txt")

    result = sync_worktree(checkout, worktree.path, "main")

    assert isinstance(result, Synced)
    assert (worktree.path / "new.txt").exists()


def test_sync_fetches_first(cloned_repo: tuple[Path, Path]) -> None:
    """Otherwise it would only ever catch up to whatever the last fetch saw."""
    origin, checkout = cloned_repo
    worktree = ensure_worktree(checkout, task_id=1, title="x", base_branch="main")
    assert isinstance(worktree, WorktreeReady)
    commit_more(origin, "new.txt")

    result = sync_worktree(checkout, worktree.path, "main")

    assert isinstance(result, Synced)


def test_sync_is_a_harmless_no_op_when_already_current(cloned_repo: tuple[Path, Path]) -> None:
    """Syncing a worktree that is up to date changes nothing."""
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
    commit_more(origin, "new.txt")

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
    commit_more(origin, "new.txt")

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


# --- Discarding what blocks a sync ---------------------------------------------


# The point of this is to be reversible. A test that only checked the worktree
# came back clean would pass just as happily on `reset --hard`, which is the
# implementation this deliberately is not.


def test_discard_clears_a_dirty_worktree(cloned_repo: tuple[Path, Path]) -> None:
    """Discarding leaves a dirty worktree clean."""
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
