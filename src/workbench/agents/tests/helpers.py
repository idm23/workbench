"""Driving an async stream from a synchronous test, and building what a backend is given.

`asyncio.run` rather than pytest-asyncio: one helper is cheaper than a plugin,
and every test here wants the same thing — the whole stream, as a list.
"""

import asyncio
import dataclasses
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TypedDict, Unpack

from workbench.agents.protocol import AgentEvent, AgentOutcome, AgentRequest, AgentStream
from workbench.database.models import RunPhase
from workbench.jsontypes import JsonValue


def drain(stream: AgentStream) -> list[AgentEvent | AgentOutcome]:
    """Everything a backend yields, in order."""

    async def collect() -> list[AgentEvent | AgentOutcome]:
        return [item async for item in stream]

    return asyncio.run(collect())


class RequestOverrides(TypedDict, total=False):
    """The fields of an `AgentRequest` the tests vary."""

    worktree: Path
    phase: RunPhase
    prompt: str
    resume_token: str | None
    model: str | None
    endpoint: str | None
    login: str | None
    run_id: int
    task_id: int
    project_id: int
    inputs: AsyncIterator[str] | None


def a_request(**overrides: Unpack[RequestOverrides]) -> AgentRequest:
    """An execute request for a throwaway worktree, with the given fields changed."""
    request = AgentRequest(
        worktree=Path("/tmp/worktree"), phase=RunPhase.EXECUTE, prompt="Do the thing"
    )
    return dataclasses.replace(request, **overrides)


def at(value: JsonValue, *path: str | int) -> JsonValue:
    """What sits at `path` inside decoded JSON, failing the test if the shape is wrong."""
    for step in path:
        if isinstance(step, str):
            assert isinstance(value, dict), f"expected an object at {step!r}, got {value!r}"
            value = value[step]
        else:
            assert isinstance(value, list), f"expected a list at {step}, got {value!r}"
            value = value[step]
    return value


def text_at(value: JsonValue, *path: str | int) -> str:
    """The string at `path` inside decoded JSON."""
    found = at(value, *path)
    assert isinstance(found, str), f"expected a string, got {found!r}"
    return found
