"""A scripted chat-completions server, and the pieces of its replies."""

import dataclasses
import json
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

import httpx

from workbench.agents.local_model.messages import ChatRequest
from workbench.agents.protocol import AgentEvent, AgentOutcome
from workbench.database.states import RunEventKind
from workbench.jsontypes import JsonObject, JsonValue


@dataclasses.dataclass
class Captured:
    """Every request body the scripted model server received, in order."""

    payloads: list[ChatRequest] = dataclasses.field(default_factory=list)


def a_repository(tmp_path: Path) -> Path:
    """A worktree that is a real checkout.

    Two of the guards below decide from git — whether the run changed anything
    — and both answer "cannot tell" outside a repository, which is correct and
    makes for a test that passes without exercising them.
    """
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "app.py").write_text("x = 1\n")
    for argv in (["init", "-q", "-b", "main"], ["add", "-A"]):
        subprocess.run(["git", *argv], cwd=worktree, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.email=t@e.com", "-c", "user.name=T", "commit", "-qm", "first"],
        cwd=worktree,
        check=True,
        capture_output=True,
    )
    return worktree


def chunk(**delta: JsonValue) -> JsonObject:
    """One piece of a streamed reply."""
    return {"model": "test-model", "choices": [{"delta": delta}]}


def tool_call(
    name: str, arguments: JsonValue, call_id: str = "call-1", index: int = 0
) -> JsonObject:
    """A piece of a reply that calls a tool."""
    raw = arguments if isinstance(arguments, str) else json.dumps(arguments)
    return chunk(
        tool_calls=[{"index": index, "id": call_id, "function": {"name": name, "arguments": raw}}]
    )


def sse(*chunks: JsonObject) -> bytes:
    """Pieces of a reply as the server sends them."""
    body = "".join(f"data: {json.dumps(one)}\n\n" for one in chunks) + "data: [DONE]\n\n"
    return body.encode()


def stub(
    *responses: bytes | Exception, captured: Captured | None = None
) -> Callable[..., httpx.AsyncClient]:
    """A scripted model server, as a replacement for `_client`.

    A script that runs out keeps answering with its last response rather than
    stopping. That is deliberate: it is exactly what a model that will not
    stop asking for tools looks like, which is the case the turn limit exists
    for.
    """
    remaining = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        if captured is not None:
            captured.payloads.append(json.loads(request.content))
        body = remaining[0] if len(remaining) == 1 else remaining.pop(0)
        if isinstance(body, Exception):
            raise body
        return httpx.Response(200, content=body)

    def factory(base_url: str | None = None) -> httpx.AsyncClient:
        # The signature mirrors `_client`, which now takes the endpoint the
        # runner picked. The scripted server ignores it: what is under test is
        # the loop, not the address.
        return httpx.AsyncClient(
            base_url=base_url or "http://model.test/v1", transport=httpx.MockTransport(handler)
        )

    return factory


def events(items: Sequence[AgentEvent | AgentOutcome], kind: RunEventKind) -> list[JsonObject]:
    """What the events of one kind carried."""
    return [item.payload for item in items if isinstance(item, AgentEvent) and item.kind is kind]
