"""Asking a model for its next turn, and what a failed request means for the run."""

from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass
from typing import Protocol

import httpx

from workbench.agents.local_model.messages import ChatRequest
from workbench.agents.local_model.streaming import AssistantReply, stream_turn
from workbench.agents.local_model.wording import UNPARSED_TOOL_CALL
from workbench.agents.protocol import AgentEvent


@dataclass(frozen=True)
class TurnFailed:
    """A turn the server did not answer."""

    #: What it means when nothing had been attempted yet: there is no summary
    #: to write and no diff to take, so all there is to record is the reason.
    at_first: str
    #: What it means once the run was under way.
    mid_run: str


@dataclass(frozen=True)
class UnparsedCall(TurnFailed):
    """The *server* could not parse the model's tool call, reported as its own 500.

    Ollama does this when a model's call is cut off or malformed — seen when a
    4k window ran out mid-call — and it is the same mistake as arguments that
    will not parse here, so a run says so, counts it and tries again rather
    than ending over one turn.
    """


class Model(Protocol):
    """Whatever answers the conversation. A test's scripted one is as good as a server."""

    def ask(self, request: ChatRequest) -> AsyncGenerator[AgentEvent | AssistantReply | TurnFailed]:
        """One turn: events as they arrive, then the reply or why there is none."""
        ...


@dataclass(frozen=True)
class ServedModel:
    """A model behind an OpenAI-compatible endpoint."""

    client: httpx.AsyncClient
    #: Where it is, for the message when nothing answers.
    base_url: str

    async def ask(
        self, request: ChatRequest
    ) -> AsyncGenerator[AgentEvent | AssistantReply | TurnFailed]:
        """Stream one turn, with a failed request as a value rather than an exception.

        Parameters
        ----------
        request : ChatRequest
            The request.

        Yields
        ------
        AgentEvent | AssistantReply | TurnFailed
            Each event, then the reply or the failure.
        """
        try:
            async with aclosing(stream_turn(self.client, request)) as turn:
                async for item in turn:
                    yield item
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            yield TurnFailed(
                at_first=f"No model server answered at {self.base_url}: {exc}",
                mid_run=f"The model server stopped answering: {exc}",
            )
        except httpx.HTTPError as exc:
            unparsed = isinstance(exc, httpx.HTTPStatusError) and UNPARSED_TOOL_CALL in str(exc)
            yield (UnparsedCall if unparsed else TurnFailed)(
                at_first=f"The model server refused the request: {exc}",
                mid_run=f"The model server failed mid-run: {exc}",
            )
