"""Fixtures for the tool tests: a worktree, and the context a tool is called with."""

from pathlib import Path

import pytest

from workbench.agents.toolset.records import ToolContext


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    """A small worktree to work in."""
    tree = tmp_path / "worktree"
    (tree / "src").mkdir(parents=True)
    (tree / "src" / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    (tree / "README.md").write_text("# Project\n", encoding="utf-8")
    (tree / ".git").mkdir()
    (tree / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    return tree


@pytest.fixture
def context(worktree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ToolContext:
    """A run in that worktree, calling its tools."""
    # Where the scratch database lands, rather than this checkout's own data/.
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "data" / "workbench.db"))
    return ToolContext(worktree=worktree, api_base="http://127.0.0.1:8787", run_id=7, task_id=3)
