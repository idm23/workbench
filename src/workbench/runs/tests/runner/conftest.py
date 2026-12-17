"""The backend the runner's tests hand it."""

import pytest

from workbench.agents.protocol import AgentEvent, AgentFinished
from workbench.agents.tests.fake import FakeBackend
from workbench.database.states import RunEventKind
from workbench.runs.tests.runner.runner_support import use_backend


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> FakeBackend:
    """Install a scripted backend in place of whatever the registry would give."""
    fake = FakeBackend(
        events=[
            AgentEvent(RunEventKind.TEXT, {"text": "Looking at the code."}),
            AgentEvent(RunEventKind.TOOL_USE, {"name": "Bash", "input": {"command": "ls"}}),
        ],
        outcome=AgentFinished(
            text="Added the tests.",
            resume_token="session-abc",
            model="claude-x",
            total_cost_usd=0.31,
            num_turns=7,
        ),
    )
    use_backend(monkeypatch, lambda _name: fake)
    return fake
