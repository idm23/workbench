# Tests for named Claude logins functionality.


from pathlib import Path

import pytest

from workbench.config.service import claude_login_dir, claude_login_names


@pytest.fixture
def tmp_workbench(tmp_path: Path) -> Path:
    """A directory to keep logins in."""
    return tmp_path


def test_login_names_empty_when_no_directory(
    tmp_workbench: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no directory of logins there are no named logins."""
    monkeypatch.setattr("workbench.config.service.agent_home", lambda: tmp_workbench)
    assert claude_login_names() == []


def test_login_names_lists_and_sorts_directories(
    tmp_workbench: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each directory is a named login, listed in order."""
    monkeypatch.setattr("workbench.config.service.agent_home", lambda: tmp_workbench)
    logs_dir = tmp_workbench / ".claude-logins"
    logs_dir.mkdir()
    (logs_dir / "z@example.com").mkdir()
    (logs_dir / "a@example.com").mkdir()
    assert claude_login_names() == ["a@example.com", "z@example.com"]


def test_login_dir_shows_existing_and_missing(
    tmp_workbench: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A login's directory is found if it exists, and is `None` if not."""
    monkeypatch.setattr("workbench.config.service.agent_home", lambda: tmp_workbench)
    logs_dir = tmp_workbench / ".claude-logins"
    logs_dir.mkdir()
    existing = logs_dir / "a@example.com"
    existing.mkdir()
    assert claude_login_dir("a@example.com") == existing
    assert claude_login_dir("nope@here.com") is None
    assert claude_login_dir("../x") is None
