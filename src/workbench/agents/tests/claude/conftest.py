"""Fixtures for the Claude backend's tests: a stand-in for asking the agent about its login."""

import subprocess
from collections.abc import Callable

import pytest

from workbench.agents.claude_sdk import credentials
from workbench.agents.tests.claude.credential_files import FakeProbe


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> Callable[..., FakeProbe]:
    """A located CLI whose answer the test chooses."""

    def install(
        stdout: str = "", returncode: int = 0, raises: Exception | None = None
    ) -> FakeProbe:
        fake = FakeProbe(stdout, returncode, raises)
        monkeypatch.setattr(credentials, "cli_path", lambda: "/nonexistent/claude")
        monkeypatch.setattr(subprocess, "run", fake)
        return fake

    return install
