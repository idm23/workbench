"""What the deployer's tests share: a real git remote to advance."""

import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path


def git(path: Path, *args: str) -> str:
    """Run git in a directory, and return what it printed."""
    return subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True
    ).stdout.strip()


# Staging copies production's database over its own before running migrations,
# so a revision meets real rows before it meets the machine you depend on.
# Production must never do this: it would be overwriting live data every deploy.


def make_database(path: Path, rows: int = 3) -> None:
    """A WAL-mode database with content, like the one on the server."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
        connection.executemany(
            "INSERT INTO users (name) VALUES (?)", [(f"user-{n}",) for n in range(rows)]
        )
