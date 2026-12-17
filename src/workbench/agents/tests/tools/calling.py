"""Calling a tool the way the local backend does."""

from workbench.agents.tools import dispatch
from workbench.agents.toolset.records import ToolContext, ToolResult
from workbench.database.states import RunPhase
from workbench.jsontypes import JsonValue


def call(
    context: ToolContext, name: str, phase: RunPhase = RunPhase.EXECUTE, **args: JsonValue
) -> ToolResult:
    """Dispatch one call that is expected to answer, rather than end the run.

    `submit_plan` is the only tool that does not, and the tests for it call
    `dispatch` directly — so narrowing here keeps every other test reading as
    one line instead of two.
    """
    result = dispatch(phase, name, args, context)
    assert isinstance(result, ToolResult), f"{name} ended the run: {result!r}"
    return result
