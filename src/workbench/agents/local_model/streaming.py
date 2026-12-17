"""One turn of the conversation, streamed: assembling the reply and flushing it as events."""

import json
import logging
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx

from workbench.agents.local_model.messages import ChatMessage, ChatRequest, ToolCall
from workbench.agents.protocol import AgentEvent
from workbench.agents.toolset.records import clip
from workbench.database.states import RunEventKind
from workbench.jsontypes import JsonObject, json_object, json_str

logger = logging.getLogger(__name__)


#: Text is buffered into events rather than emitted per delta: every event is
#: a row, and a row per token would be tens of thousands of them for one run.
#: Flushed on either bound so a slow model still shows something moving.
TEXT_FLUSH_CHARS = 400
TEXT_FLUSH_SECONDS = 2.0
#: Thinking is buffered far harder, and that is not a tidiness preference. A
#: reasoning model talks to itself at length — one qwen3 run here produced over
#: a hundred rows of it while making three tool calls — and those rows are kept
#: forever, scrolled past by a person looking for what the agent actually did.
#: A reader needs to see that it is thinking and roughly about what; they do not
#: need the transcript at the granularity of the answer.
THINKING_FLUSH_CHARS = 2_000
THINKING_FLUSH_SECONDS = 15.0


@dataclass
class AssistantReply:
    """One assembled reply, whatever order the deltas arrived in."""

    text: str = ""
    reasoning: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    model: str | None = None
    #: How many tokens the server says it actually read, when it says. What
    #: `ContextWindow` compares against what was sent.
    prompt_tokens: int | None = None

    def as_message(self) -> ChatMessage:
        """The reply as it goes back into the conversation — reasoning included.

        Leaving the reasoning out was the quieter of the two things that made
        a reasoning model lose its own task. A model that thinks, calls a tool,
        and is then shown the result *without* the thought that asked for it
        has to reconstruct its intent from tool output alone, every turn.

        `reasoning` is the spelling that matters, and that was measured rather
        than guessed. With a fact placed only in the prior turn's reasoning,
        inside a tool-call chain, both `gpt-oss:20b` and `qwen3:8b` on Ollama's
        `/v1` recalled it under `reasoning` and neither did under
        `reasoning_content` or `thinking`. Reading accepts all three spellings
        (`_apply_delta`); writing needs only the one a server will read back.

        Sent whenever there is any, and the server decides what to keep. The
        chat templates drop reasoning from before the latest user message and
        keep it within a tool-call chain — which is exactly gpt-oss's own rule,
        and why the same probe placed *before* a user message recalled nothing.
        """
        message: ChatMessage = {"role": "assistant", "content": self.text}
        if self.reasoning:
            message["reasoning"] = self.reasoning
        if self.tool_calls:
            message["tool_calls"] = self.tool_calls
        return message


def _merge_tool_call_delta(calls: list[ToolCall], delta: JsonObject) -> None:
    """Fold one streamed tool-call fragment into what has arrived so far.

    Streaming splits a single call across many chunks — the name in one, the
    arguments a few characters at a time — keyed by `index`. Assembling by
    index rather than by arrival order is the whole of it, and getting it
    wrong produces a call whose arguments are the concatenation of two.
    """
    raw_index = delta.get("index")
    index = raw_index if isinstance(raw_index, int) else 0
    while len(calls) <= index:
        calls.append({"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
    call = calls[index]
    if call_id := json_str(delta.get("id")):
        call["id"] = call_id
    fragment = json_object(delta.get("function"))
    if name := json_str(fragment.get("name")):
        call["function"]["name"] = name
    call["function"]["arguments"] += json_str(fragment.get("arguments"))


def _apply_delta(delta: JsonObject, reply: AssistantReply) -> tuple[str, str]:
    """Add one delta to the reply, returning the new (text, reasoning) fragments.

    Three spellings of the same field, because there is no standard: Ollama
    sends `thinking`, vLLM and friends send `reasoning_content`, some send
    `reasoning`. Accepting all three is cheaper than a per-server branch.
    """
    text = json_str(delta.get("content"))
    reasoning = (
        json_str(delta.get("reasoning_content"))
        or json_str(delta.get("reasoning"))
        or json_str(delta.get("thinking"))
    )
    reply.text += text
    reply.reasoning += reasoning
    fragments = delta.get("tool_calls")
    for fragment in fragments if isinstance(fragments, list) else []:
        _merge_tool_call_delta(reply.tool_calls, json_object(fragment))
    return text, reasoning


class TextBuffer:
    """Coalesces streamed text into events worth storing as rows.

    Two instances with different bounds, because the two kinds are read
    differently: a person follows the reply as it arrives, and skims the
    reasoning to see whether it is going anywhere.
    """

    def __init__(self, kind: RunEventKind, chars: int, seconds: float) -> None:
        self._kind = kind
        self._chars = chars
        self._seconds = seconds
        self._text = ""
        self._since = datetime.now(UTC)

    def add(self, fragment: str) -> AgentEvent | None:
        """Collect some text.

        Parameters
        ----------
        fragment : str
            The text.

        Returns
        -------
        AgentEvent | None
            An event, once there is enough text or enough time has passed.
        """
        self._text += fragment
        elapsed = (datetime.now(UTC) - self._since).total_seconds()
        if len(self._text) >= self._chars or elapsed >= self._seconds:
            return self.flush()
        return None

    def flush(self) -> AgentEvent | None:
        """What has been collected so far, as an event, or `None` if that is only whitespace."""
        text, self._text = self._text, ""
        self._since = datetime.now(UTC)
        if not text.strip():
            return None
        return AgentEvent(self._kind, {"text": clip(text)})


async def stream_turn(
    client: httpx.AsyncClient, payload: ChatRequest
) -> AsyncGenerator[AgentEvent | AssistantReply]:
    """One request to the model: events as they arrive, then the assembled reply.

    Shaped like the backend protocol itself — any number of events, then
    exactly one terminal object — so the caller reads it the same way the
    runner reads a backend, and cannot see the reply before the events that
    led to it.

    Parameters
    ----------
    client : httpx.AsyncClient
        The connection to the server.
    payload : ChatRequest
        The request.

    Yields
    ------
    AgentEvent | AssistantReply
        Each event, then the reply.
    """
    reply = AssistantReply()
    text = TextBuffer(RunEventKind.TEXT, TEXT_FLUSH_CHARS, TEXT_FLUSH_SECONDS)
    thinking = TextBuffer(RunEventKind.THINKING, THINKING_FLUSH_CHARS, THINKING_FLUSH_SECONDS)

    async with client.stream("POST", "/chat/completions", json=payload) as response:
        if response.status_code >= 400:
            body = (await response.aread()).decode("utf-8", errors="replace")
            raise httpx.HTTPStatusError(
                f"{response.status_code}: {clip(body)}",
                request=response.request,
                response=response,
            )
        async for line in response.aiter_lines():
            line = line.strip()
            if not line or line.startswith(":"):
                continue
            if line.startswith("data:"):
                line = line[len("data:") :].strip()
            if line == "[DONE]":
                break
            try:
                chunk = json.loads(line)
            except json.JSONDecodeError:
                logger.warning("Unreadable chunk from the model server: %r", line[:200])
                continue

            reply.model = chunk.get("model") or reply.model
            usage = chunk.get("usage") or {}
            if isinstance(usage.get("prompt_tokens"), int):
                reply.prompt_tokens = usage["prompt_tokens"]
            for choice in chunk.get("choices") or []:
                # `delta` when streaming, `message` when a server answered in
                # one piece despite being asked to stream. Both appear in the
                # wild; handling the second here is cheaper than detecting it.
                fragment, reasoned = _apply_delta(
                    choice.get("delta") or choice.get("message") or {}, reply
                )
                if fragment and (event := text.add(fragment)):
                    yield event
                if reasoned and (event := thinking.add(reasoned)):
                    yield event

    for buffer in (thinking, text):
        if event := buffer.flush():
            yield event
    yield reply
