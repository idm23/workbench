"""The chat API's messages, as dictionaries of known shape."""

from typing import NotRequired, TypedDict

from workbench.agents.toolset.records import ToolSchema


class FunctionCall(TypedDict):
    """Which tool a call names, and its arguments as the JSON text the model wrote."""

    name: str
    arguments: str


class ToolCall(TypedDict):
    """One tool call in an assistant message."""

    id: str
    type: str
    function: FunctionCall


class ChatMessage(TypedDict):
    """One message of a chat-completions conversation, as sent and as stored.

    `reasoning` and `tool_calls` only on the assistant's replies, `tool_call_id`
    only on tool results.
    """

    role: str
    content: str
    reasoning: NotRequired[str]
    tool_calls: NotRequired[list[ToolCall]]
    tool_call_id: NotRequired[str]


class StreamOptions(TypedDict):
    include_usage: bool


class ChatRequest(TypedDict):
    """The body of one `/chat/completions` request."""

    model: str
    messages: list[ChatMessage]
    tools: list[ToolSchema]
    stream: bool
    stream_options: StreamOptions


def tell(messages: list[ChatMessage], note: str) -> None:
    """Put a note from the loop in front of the model without ending its chain.

    Appended to the latest tool result when there is one, rather than sent as
    a user message, and that is the whole point of this function. Chat
    templates drop reasoning from before the most recent user message — the
    same rule that makes carrying reasoning forward work at all — so a note
    delivered as a user turn mid-run would silently wipe everything the model
    had thought so far, in exchange for telling it the time.

    Parameters
    ----------
    messages : list[ChatMessage]
        The conversation so far.
    note : str
        What to tell the model.
    """
    if messages and messages[-1]["role"] == "tool":
        last = messages[-1]
        last["content"] = f"{last['content']}\n\n[Workbench] {note}"
    else:
        messages.append({"role": "user", "content": note})
