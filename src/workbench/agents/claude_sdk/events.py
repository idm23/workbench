"""The SDK's messages translated into Workbench's events."""

from collections.abc import Sequence

from claude_agent_sdk import (
    AssistantMessage,
    ContentBlock,
    Message,
    RateLimitEvent,
    ResultMessage,
    ServerToolResultBlock,
    ServerToolUseBlock,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from workbench.agents.protocol import AgentEvent
from workbench.database.states import RunEventKind
from workbench.jsontypes import JsonObject, JsonValue

#: Longest string kept in an event payload. A single Write tool call can carry
#: an entire file, and every event is a row that is kept forever — truncating
#: at the point of translation is the cheapest place to bound the table. The
#: full content is on disk in the worktree either way.
MAX_PAYLOAD_CHARS = 10_000
#: System messages that tell a reader nothing. `init` is setup chatter, and
#: `thinking_tokens` fires constantly to report only that the model thought,
#: which the thinking events already say.
_UNINTERESTING_SYSTEM_SUBTYPES = frozenset({"init", "thinking_tokens"})


def _clip(text: str) -> str:
    """Bound a payload string, saying so when it is cut."""
    if len(text) <= MAX_PAYLOAD_CHARS:
        return text
    dropped = len(text) - MAX_PAYLOAD_CHARS
    return f"{text[:MAX_PAYLOAD_CHARS]}\n… truncated, {dropped} more characters"


def _clip_value(value: JsonValue) -> JsonValue:
    """Bound the strings inside a tool's input, keeping its shape.

    Tool inputs are dictionaries whose values are mostly small — a path, a
    pattern — with one occasionally enormous one. Clipping per value keeps the
    small keys readable instead of truncating the whole JSON blob mid-object.
    """
    if isinstance(value, str):
        return _clip(value)
    if isinstance(value, dict):
        return {key: _clip_value(inner) for key, inner in value.items()}
    if isinstance(value, list):
        return [_clip_value(inner) for inner in value]
    return value


def _tool_result_text(content: str | Sequence[JsonObject] | None) -> str:
    """Flatten a tool result into something a browser can render.

    The SDK hands back either a string or a list of content blocks. The blocks
    that are not text — images, mostly — are named rather than dropped, so a
    reader can tell that something came back and it was not prose.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return _clip(content)

    parts: list[str] = []
    for block in content:
        if block.get("type") == "text":
            parts.append(str(block.get("text", "")))
        else:
            parts.append(f"[{block.get('type', 'unknown')}]")
    return _clip("\n".join(parts))


def _blocks_to_events(content: Sequence[ContentBlock]) -> list[AgentEvent]:
    """Translate one message's content blocks into Workbench's vocabulary.

    A block type with no equivalent becomes a `notice` rather than a new
    `RunEventKind` — the vocabulary grows when a *reader* needs the
    distinction, not whenever an SDK adds a class.
    """
    events: list[AgentEvent] = []
    for block in content:
        match block:
            case TextBlock():
                if block.text.strip():
                    events.append(AgentEvent(RunEventKind.TEXT, {"text": _clip(block.text)}))
            case ThinkingBlock():
                if block.thinking.strip():
                    events.append(
                        AgentEvent(RunEventKind.THINKING, {"text": _clip(block.thinking)})
                    )
            case ToolUseBlock() | ServerToolUseBlock():
                events.append(
                    AgentEvent(
                        RunEventKind.TOOL_USE,
                        {
                            "id": block.id,
                            "name": block.name,
                            "input": _clip_value(block.input),
                        },
                    )
                )
            case ToolResultBlock() | ServerToolResultBlock():
                events.append(
                    AgentEvent(
                        RunEventKind.TOOL_RESULT,
                        {
                            "id": getattr(block, "tool_use_id", None),
                            "text": _tool_result_text(getattr(block, "content", None)),
                            "is_error": bool(getattr(block, "is_error", False)),
                        },
                    )
                )
            case _:
                events.append(
                    AgentEvent(
                        RunEventKind.NOTICE,
                        {"text": f"Unrecognised block: {type(block).__name__}"},
                    )
                )
    return events


def translate(message: Message) -> list[AgentEvent]:
    """One SDK message to zero or more events.

    Split out from the streaming loop so the mapping can be tested against
    constructed messages, with no subprocess, no credential, and no model.

    Parameters
    ----------
    message : Message
        The SDK's message.

    Returns
    -------
    list[AgentEvent]
        The events, in order.
    """
    match message:
        case AssistantMessage():
            events = _blocks_to_events(message.content)
            if message.error:
                events.append(
                    AgentEvent(RunEventKind.NOTICE, {"text": f"Backend error: {message.error}"})
                )
            return events

        case UserMessage():
            # A string here is Workbench's own prompt echoed back; the list
            # form is how tool results arrive.
            if isinstance(message.content, str):
                return []
            return _blocks_to_events(message.content)

        case SystemMessage():
            if message.subtype in _UNINTERESTING_SYSTEM_SUBTYPES:
                return []
            return [
                AgentEvent(
                    RunEventKind.NOTICE,
                    {"text": f"System: {message.subtype}", "data": _clip_value(message.data)},
                )
            ]

        case RateLimitEvent():
            # The signal that actually matters when runs bill a subscription.
            # Money is not the scarce resource there — the five-hour and weekly
            # windows are — and this is the only place the backend says how
            # much of one is left. Recorded structured rather than as prose so
            # a reader can find the run that exhausted a window without
            # rereading every notice.
            info = message.rate_limit_info
            return [
                AgentEvent(
                    RunEventKind.NOTICE,
                    {
                        "text": f"Rate limit {info.status} ({info.rate_limit_type}).",
                        "rate_limit": {
                            "status": info.status,
                            "type": info.rate_limit_type,
                            "utilization": info.utilization,
                            "resets_at": info.resets_at,
                        },
                    },
                )
            ]

        case ResultMessage():
            # Becomes the outcome, not an event.
            return []

        case _:
            return [
                AgentEvent(
                    RunEventKind.NOTICE,
                    {"text": f"Unrecognised message: {type(message).__name__}"},
                )
            ]
