"""Fixtures for the lifecycle tests: a fake executor, and a cap that stays out of the way."""

import pytest

from workbench.runs import active, lifecycle
from workbench.runs.tests.lifecycle.fake_executor import FakeExecutor


@pytest.fixture
def executor(monkeypatch: pytest.MonkeyPatch) -> FakeExecutor:
    """An executor that starts nothing, in place of the machine's own."""
    fake = FakeExecutor()
    monkeypatch.setattr(active, "get_executor", lambda _name=None: fake)
    monkeypatch.setattr(lifecycle, "get_executor", lambda _name=None: fake)
    return fake


@pytest.fixture(autouse=True)
def generous_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow two runs at once, whatever the machine is set to."""
    monkeypatch.setenv("WORKBENCH_MAX_CONCURRENT_RUNS", "2")
