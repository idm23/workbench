"""Markers for the role tests: what this machine was installed as, and what it offers."""

from pathlib import Path

import pytest

from workbench.config.machine import capabilities_marker


@pytest.fixture
def offering(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A `data/capabilities` of this test's own. See `marker` above."""
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "data" / "workbench.db"))
    monkeypatch.delenv("WORKBENCH_CAPABILITIES", raising=False)
    path = capabilities_marker()
    path.parent.mkdir(parents=True, exist_ok=True)
    return path
