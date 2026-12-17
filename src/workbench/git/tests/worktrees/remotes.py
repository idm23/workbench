"""Commits on the remote for the worktree tests to find."""

import subprocess
from pathlib import Path


def commit_more(origin: Path, name: str) -> None:
    """Add a commit to the remote."""
    (origin / name).write_text("later\n")
    subprocess.run(("git", "add", "."), cwd=origin, check=True, capture_output=True)
    subprocess.run(
        ("git", "-c", "user.email=t@e.com", "-c", "user.name=T", "commit", "-m", name),
        cwd=origin,
        check=True,
        capture_output=True,
    )
