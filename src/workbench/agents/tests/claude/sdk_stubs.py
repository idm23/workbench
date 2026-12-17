"""Stand-ins for the agent SDK's client: scripted turns, refusals and failures."""

import dataclasses
from collections.abc import AsyncIterator, Sequence
from types import TracebackType
from typing import Protocol, Self, TypedDict, Unpack

from claude_agent_sdk import ClaudeAgentOptions, ResultMessage
from claude_agent_sdk.types import Message

from workbench.jsontypes import JsonValue


class ResultOverrides(TypedDict, total=False):
    """The fields of a `ResultMessage` these tests vary."""

    is_error: bool
    result: str | None
    session_id: str
    structured_output: JsonValue
    terminal_reason: str | None


def a_result(**overrides: Unpack[ResultOverrides]) -> ResultMessage:
    """A turn's result from the SDK, successful unless told otherwise."""
    result = ResultMessage(
        subtype="success",
        duration_ms=1000,
        duration_api_ms=900,
        is_error=False,
        num_turns=4,
        session_id="session-abc",
        stop_reason=None,
        total_cost_usd=0.42,
        usage=None,
        result="Here is what I did.",
    )
    return dataclasses.replace(result, **overrides)


@dataclasses.dataclass
class Captured:
    """What a fake client saw: the options it was built with and every prompt sent."""

    built_with: list[ClaudeAgentOptions] = dataclasses.field(default_factory=list)
    prompts: list[str] = dataclasses.field(default_factory=list)

    @property
    def options(self) -> ClaudeAgentOptions:
        """The options the most recent client was built with."""
        assert self.built_with, "no client was ever built"
        return self.built_with[-1]


class SdkClient(Protocol):
    """The surface of `ClaudeSDKClient` the backend drives: connect, send, receive.

    Each test's fake is a class of its own with this shape.
    """

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool: ...

    async def query(self, prompt: str, session_id: str = "default") -> None:
        """Send a prompt."""
        ...

    def receive_response(self) -> AsyncIterator[Message]:
        """The messages answering the last prompt."""
        ...


class MakeClient(Protocol):
    """What the backend calls `ClaudeSDKClient` as: a fake's class is one."""

    def __call__(self, options: ClaudeAgentOptions | None = None) -> SdkClient:
        """Make the client for these options."""
        ...


async def exit_quietly(
    client: object,
    exc_type: type[BaseException] | None,
    exc: BaseException | None,
    tb: TracebackType | None,
) -> bool:
    """A fake's `__aexit__`: closing does nothing and lets any error through."""
    return False


def stub_client(turns: Sequence[Sequence[Message]], captured: Captured | None = None) -> MakeClient:
    """Replace `ClaudeSDKClient` with a fake that stays connected across
    turns, answering each `query()` with the next canned list of messages —
    the shape the real backend now drives, one connection for the whole
    run rather than one `query()` call per attempt."""
    remaining = list(turns)

    class FakeClient:
        def __init__(self, options: ClaudeAgentOptions | None = None) -> None:
            if captured is not None and options is not None:
                captured.built_with.append(options)

        async def __aenter__(self) -> Self:
            return self

        __aexit__ = exit_quietly

        async def query(self, prompt: str, session_id: str = "default") -> None:
            if captured is not None:
                captured.prompts.append(prompt)

        async def receive_response(self) -> AsyncIterator[Message]:
            messages = remaining.pop(0) if remaining else []
            for message in messages:
                yield message

    return FakeClient
