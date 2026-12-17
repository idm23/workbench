"""The turn loop on its own: a scripted model and made-up tools, no server and no worktree."""

import asyncio
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from workbench.agents.local_model.asking import TurnFailed, UnparsedCall
from workbench.agents.local_model.attempt import MAX_CONSECUTIVE_TOOL_FAILURES, Attempt
from workbench.agents.local_model.conversation import Conversation
from workbench.agents.local_model.messages import ChatRequest
from workbench.agents.local_model.streaming import AssistantReply
from workbench.agents.protocol import (
    AgentEvent,
    AgentFailed,
    AgentFinished,
    AgentOutcome,
    AgentRequest,
    AgentUnavailable,
)
from workbench.agents.toolset.records import ToolContext, ToolOutcome, ToolResult, ToolSchema
from workbench.database.states import RunPhase
from workbench.jsontypes import JsonObject


@dataclass
class Scripted:
    """A model that says what it was given to say, then nothing."""

    turns: list[AssistantReply | TurnFailed]
    asked: list[ChatRequest] = field(default_factory=list)

    async def ask(
        self, request: ChatRequest
    ) -> AsyncGenerator[AgentEvent | AssistantReply | TurnFailed]:
        """The next line of the script."""
        self.asked.append(request)
        yield self.turns.pop(0) if self.turns else AssistantReply(text="Done.")


@dataclass
class Tools:
    """One tool, `poke`, that always answers the same."""

    result: ToolOutcome = field(default_factory=lambda: ToolResult("poked"))
    names: Sequence[str] = ("poke",)
    schemas: list[ToolSchema] = field(default_factory=list)
    called: list[JsonObject] = field(default_factory=list)

    def call(self, name: str, arguments: JsonObject) -> ToolOutcome:
        """Remember the arguments and answer."""
        self.called.append(arguments)
        return self.result


def poke(arguments: str = "{}") -> AssistantReply:
    """A reply that calls the tool."""
    return AssistantReply(
        tool_calls=[
            {"id": "", "type": "function", "function": {"name": "poke", "arguments": arguments}}
        ]
    )


def outcome_of(model: Scripted, tools: Tools, *, cap: int = 10) -> AgentEvent | AgentOutcome:
    """The last thing an attempt with these parts yields."""
    worktree = Path("/nowhere")
    attempt = Attempt(
        request=AgentRequest(worktree=worktree, phase=RunPhase.CONVERSATION, prompt="Poke it."),
        model=model,
        model_name="scripted",
        tools=tools,
        context=ToolContext(worktree=worktree, api_base=""),
        conversation=Conversation([{"role": "user", "content": "Poke it."}], "token"),
        cap=cap,
    )

    async def last() -> AgentEvent | AgentOutcome:
        return [item async for item in attempt.run()][-1]

    return asyncio.run(last())


def test_it_runs_what_is_asked_for_and_ends_when_nothing_is() -> None:
    """A call is answered, and a reply with no call ends the run."""
    model, tools = Scripted([poke('{"how": "gently"}')]), Tools()
    ended = outcome_of(model, tools)
    assert isinstance(ended, AgentFinished) and not ended.stopped_early
    assert (ended.text, ended.num_turns, tools.called) == ("Done.", 2, [{"how": "gently"}])
    assert model.asked[-1]["messages"][2]["content"] == "poked"


def test_a_failure_before_anything_happened_is_not_a_failed_run() -> None:
    """Nothing was attempted, so the backend was unavailable; later, the run failed."""
    gone = TurnFailed(at_first="nobody home", mid_run="went away")
    assert outcome_of(Scripted([gone]), Tools()) == AgentUnavailable("nobody home")
    later = outcome_of(Scripted([poke(), gone]), Tools())
    assert isinstance(later, AgentFailed) and later.message == "went away"


def test_a_call_the_server_could_not_parse_is_asked_for_again() -> None:
    """One is worth another try; several in a row are not."""
    garbled = UnparsedCall(at_first="refused", mid_run="failed")
    assert isinstance(outcome_of(Scripted([poke(), garbled]), Tools()), AgentFinished)
    again = outcome_of(Scripted([poke(), *[garbled] * MAX_CONSECUTIVE_TOOL_FAILURES]), Tools())
    assert isinstance(again, AgentFailed) and "could not form a tool call" in again.message


def test_tools_that_keep_failing_end_the_run() -> None:
    """The count runs across replies, and the cap on turns is not what stops it."""
    broken = Tools(result=ToolResult("no", is_error=True))
    ended = outcome_of(Scripted([poke() for _ in range(9)]), broken)
    assert isinstance(ended, AgentFailed) and ended.num_turns == MAX_CONSECUTIVE_TOOL_FAILURES


def test_running_out_of_turns_is_told_apart_from_stopping() -> None:
    """An attempt that reaches its cap says it was cut short."""
    ended = outcome_of(Scripted([poke() for _ in range(9)]), Tools(), cap=3)
    assert isinstance(ended, AgentFinished) and ended.stopped_early and ended.num_turns == 3
