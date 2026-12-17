"""What a tool is given, what it answers, and how it is described to a model."""

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypedDict

from workbench.agents.protocol import SubtaskProposal
from workbench.jsontypes import JsonObject, JsonValue

#: Longest tool output handed back. The cap earns its keep twice: every result
#: is an event row kept forever, and every result is also spent out of a
#: context window that on this hardware is measured in tens of thousands of
#: tokens rather than hundreds. The window is the tighter of the two, which is
#: why this is smaller than the equivalent in the Claude adapter.
MAX_OUTPUT_CHARS = 6_000


@dataclass(frozen=True)
class ToolContext:
    """Everything a tool needs that is not one of its own arguments."""

    worktree: Path
    #: Workbench's own API, so `report_outcome` reaches the same endpoint the
    #: Claude backend's skill curls. One endpoint, one code path above it.
    api_base: str
    run_id: int = 0
    task_id: int = 0
    project_id: int = 0

    #: Which tools have been called in this run so far. Mutable inside a frozen
    #: container on purpose: it is the run's history rather than its
    #: configuration, and two tools below refuse to be the *first* thing a run
    #: does — see `_nothing_looked_at`.
    used: set[str] = field(default_factory=set)

    #: The worktree's HEAD when the run started, so `report_outcome` can tell
    #: whether anything actually happened. None when the backend could not read
    #: it, which reads as "cannot say" rather than as "nothing changed".
    head_at_start: str | None = None


@dataclass(frozen=True)
class ToolResult:
    """What a tool hands back to the model, and to the event log."""

    text: str
    is_error: bool = False


@dataclass(frozen=True)
class PlanSubmitted:
    """The plan phase's product, which ends the run rather than continuing it.

    A result type rather than a `ToolResult` with a magic string, so the loop
    branches on a type and cannot mistake a plan for an ordinary tool call.
    """

    plan: str
    subtasks: list[SubtaskProposal]


type ToolOutcome = ToolResult | PlanSubmitted


class FunctionSchema(TypedDict):
    """A tool as a chat-completions server is told about it."""

    name: str
    description: str
    parameters: JsonObject


class ToolSchema(TypedDict):
    """One entry of a request's `tools` list."""

    type: str
    function: FunctionSchema


@dataclass(frozen=True)
class Tool:
    """One callable, in the shape `/chat/completions` expects to be told about."""

    name: str
    description: str
    parameters: JsonObject
    handler: Callable[[ToolContext, JsonObject], ToolOutcome]

    def schema(self) -> ToolSchema:
        """The tool as a chat-completions request describes it."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


def clip(text: str) -> str:
    """Bound a string, saying so when it is cut.

    Saying so matters more here than in a log: the model reads this, and text
    that stops mid-sentence with no marker is text it will treat as the whole
    answer.

    Parameters
    ----------
    text : str
        The text.

    Returns
    -------
    str
        The string, cut if it was too long.
    """
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    dropped = len(text) - MAX_OUTPUT_CHARS
    return f"{text[:MAX_OUTPUT_CHARS]}\n… truncated, {dropped} more characters"


#: How much of a long command's output survives, and from which end. Most of
#: it from the end, because that is where a command says how it went.
_COMMAND_HEAD_CHARS = 1_500
_COMMAND_TAIL_CHARS = MAX_OUTPUT_CHARS - _COMMAND_HEAD_CHARS


def clip_output(text: str) -> str:
    """Bound a command's output, keeping its beginning *and* its end.

    `clip` keeps the start, which is right for a file and wrong for a command:
    pytest prints its verdict last. Run 69 ran the suite three times and saw
    the opening of a traceback each time, then "… truncated, 124287 more
    characters" — never the one line saying which test failed and why. Shown
    the last forty-five lines instead, it diagnosed its own bug in one turn.

    Parameters
    ----------
    text : str
        The text.

    Returns
    -------
    str
        The output, cut in the middle if it was too long.
    """
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    dropped = len(text) - _COMMAND_HEAD_CHARS - _COMMAND_TAIL_CHARS
    return (
        f"{text[:_COMMAND_HEAD_CHARS]}\n… {dropped} characters from the middle omitted …\n"
        f"{text[-_COMMAND_TAIL_CHARS:]}"
    )


def resolve(context: ToolContext, raw: str) -> Path | ToolResult:
    """A path inside the worktree, or the refusal to use one outside it.

    `resolve()` before comparing, so `..` and a symlink pointing out of the
    tree are the same case and both are caught.

    Parameters
    ----------
    context : ToolContext
        The run the tool is called from.
    raw : str
        The path the model gave.

    Returns
    -------
    Path | ToolResult
        The path, or the refusal.
    """
    root = context.worktree.resolve()
    candidate = (root / raw).resolve() if not Path(raw).is_absolute() else Path(raw).resolve()
    if candidate != root and root not in candidate.parents:
        return ToolResult(
            f"Refused: {raw} is outside the worktree. Every path must be inside {root}.",
            is_error=True,
        )
    return candidate


def integer(value: JsonValue) -> int:
    """A tool argument the model meant as a whole number.

    Models send `"40"` as often as `40`, so a numeric string counts. Anything
    else raises `TypeError`, which `dispatch` reports to the model like any
    other bad call.

    Parameters
    ----------
    value : JsonValue
        The argument.

    Returns
    -------
    int
        The number.
    """
    if isinstance(value, int | float | str):
        return int(value)
    raise TypeError(f"expected a number, got {type(value).__name__}")
