"""Repositories for the worktree tests: one alone, and one cloned from a remote."""

import subprocess
from pathlib import Path

import pytest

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
