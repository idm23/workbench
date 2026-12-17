"""Running the tool calls of one reply."""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Protocol

from workbench.agents.local_model.conversation import Conversation
from workbench.agents.local_model.messages import ToolCall
from workbench.agents.local_model.tool_calls import tool_arguments
from workbench.agents.protocol import AgentEvent
from workbench.agents.tools import dispatch, tool_names_for, tools_for
from workbench.agents.toolset.records import (
    PlanSubmitted,
    ToolContext,
    ToolOutcome,
    ToolResult,
    ToolSchema,
)
from workbench.database.states import RunEventKind, RunPhase
from workbench.jsontypes import JsonObject


class Tools(Protocol):
    """What a run lets its model do."""

    @property
    def names(self) -> Sequence[str]:
        """Every tool's name."""
        ...

    @property
    def schemas(self) -> list[ToolSchema]:
        """The tools as a model is told of them."""
        ...

    def call(self, name: str, arguments: JsonObject) -> ToolOutcome:
        """Run one."""
        ...


@dataclass(frozen=True)
class PhaseTools:
    """The tools one phase is offered, run in one worktree.

    The plan phase is read-only because the tools that write are not here.
    """

    phase: RunPhase
    context: ToolContext

    @property
    def names(self) -> Sequence[str]:
        """Every tool's name."""
        return tool_names_for(self.phase)

    @property
    def schemas(self) -> list[ToolSchema]:
        """The tools as a model is told of them."""
        return tools_for(self.phase)

    def call(self, name: str, arguments: JsonObject) -> ToolOutcome:
        """Run one tool, or explain why it did not happen.

        Parameters
        ----------
        name : str
            The tool's name.
        arguments : JsonObject
            The arguments the model gave.

        Returns
        -------
        ToolOutcome
            What to tell the model, or the plan that ends the run.
        """
        return dispatch(self.phase, name, arguments, self.context)


@dataclass(frozen=True)
class BatchDone:
    """How one reply's calls went."""

    #: Failed calls in a row, counting those before this reply.
    failures: int
    #: The plan, when one of the calls submitted it.
    plan: PlanSubmitted | None = None


def _result(call_id: str, result: ToolResult) -> AgentEvent:
    return AgentEvent(
        RunEventKind.TOOL_RESULT,
        {"id": call_id, "text": result.text, "is_error": result.is_error},
    )


def run_calls(
    calls: Sequence[ToolCall],
    tools: Tools,
    conversation: Conversation,
    *,
    turn: int,
    failures: int,
) -> Iterator[AgentEvent | BatchDone]:
    """Run a reply's calls in order, up to the first that fails.

    A small model composes whole scripts: read, edit, commit, report, all in
    one message, before any of them has run. The second real run did exactly
    that, and its edit was authored against a file it had not read yet. So the
    batch stops at the first failure — every call after one is reasoning from
    a result that never happened.

    Parameters
    ----------
    calls : Sequence[ToolCall]
        The calls.
    tools : Tools
        What they may call.
    conversation : Conversation
        Where the results go.
    turn : int
        The turn, which names a call the model left without an id.
    failures : int
        Failed calls in a row before this reply.

    Yields
    ------
    AgentEvent | BatchDone
        Each call and result, then how the batch went.
    """
    failed = False
    for call in calls:
        name = call["function"]["name"]
        call_id = call.get("id") or f"call_{turn}"
        if failed:
            # Still answered, because a tool call with no matching result is a
            # malformed conversation to a strict server.
            skipped = ToolResult(
                f"Not run: {name} was queued behind a call that failed. "
                "Look at that result and decide again.",
                is_error=True,
            )
            yield _result(call_id, skipped)
            conversation.answer(call_id, skipped.text)
            continue

        # Logged even when the arguments are unusable: a run that went nowhere
        # because the model kept sending broken JSON should show what it kept
        # sending.
        arguments = tool_arguments(call)
        shown: JsonObject = arguments if isinstance(arguments, dict) else {"raw": arguments}
        yield AgentEvent(RunEventKind.TOOL_USE, {"id": call_id, "name": name, "input": shown})
        outcome: ToolOutcome
        if isinstance(arguments, str):
            outcome = ToolResult(
                "Those arguments were not valid JSON. Send the tool call "
                "again with a JSON object matching the schema.",
                is_error=True,
            )
        else:
            outcome = tools.call(name, arguments)

        if isinstance(outcome, PlanSubmitted):
            yield _result(call_id, ToolResult("Plan submitted."))
            yield BatchDone(failures=0, plan=outcome)
            return
        failed = outcome.is_error
        failures = failures + 1 if failed else 0
        yield _result(call_id, outcome)
        conversation.answer(call_id, outcome.text)
    yield BatchDone(failures)
