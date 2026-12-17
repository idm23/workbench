"""Tool calls as a small model writes them: in the protocol, or as prose."""

import json
import subprocess
from collections.abc import Set as AbstractSet
from pathlib import Path

from workbench.agents.local_model.messages import ToolCall
from workbench.jsontypes import JsonObject

#: How a model writes a tool call when it does not use the tool-call channel.
#: Qwen wraps them in these; Ollama's parser only recognises the tagged form,
#: so an untagged one arrives as ordinary prose and this is what finds it.
_TOOL_CALL_TAGS = ("<tool_call>", "</tool_call>", "```json", "```")


def tool_calls_from_text(text: str, allowed: AbstractSet[str]) -> list[ToolCall]:
    """Tool calls a model wrote out as text instead of calling.

    Small models do this constantly, and the first real run against one did it
    on its first turn: a perfectly well-formed `report_outcome` call, in the
    message content, which the loop then read as "no tool calls, so it must be
    finished" and recorded as a summary. The reply was JSON; the run said
    succeeded.

    Recovering is cheap and the guard against over-recovering is `allowed`: the
    object has to name a tool that actually exists in this phase. A summary
    that happens to contain a JSON example is therefore still a summary, which
    is the case that would otherwise turn a finished run into an endless one.

    Parameters
    ----------
    text : str
        What the model wrote.
    allowed : AbstractSet[str]
        The tools this run may call.

    Returns
    -------
    list[ToolCall]
        The calls, if the text held any.
    """
    if not text or "{" not in text:
        return []

    stripped = text
    for tag in _TOOL_CALL_TAGS:
        stripped = stripped.replace(tag, " ")

    decoder = json.JSONDecoder()
    found: list[ToolCall] = []
    index = 0
    while (start := stripped.find("{", index)) != -1:
        try:
            value, end = decoder.raw_decode(stripped, start)
        except json.JSONDecodeError:
            index = start + 1
            continue
        index = end
        if not isinstance(value, dict):
            continue
        name = value.get("name")
        if not isinstance(name, str) or name not in allowed:
            continue
        # `parameters` is the other spelling in the wild; both mean the same.
        arguments = value.get("arguments")
        if arguments is None:
            arguments = value.get("parameters")
        found.append(
            {
                "id": f"recovered_{len(found)}",
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": arguments
                    if isinstance(arguments, str)
                    else json.dumps(arguments if isinstance(arguments, dict) else {}),
                },
            }
        )
    return found


def head_of(worktree: Path) -> str | None:
    """The worktree's current commit, so a run can be asked afterwards whether
    it did anything. None when it cannot be read — an unborn branch, a
    directory that is not a checkout — which reads as "cannot say".

    Parameters
    ----------
    worktree : Path
        The run's worktree.

    Returns
    -------
    str | None
        The commit, or `None` if git cannot say.
    """
    try:
        found = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=worktree,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    return found.stdout.strip() if found.returncode == 0 else None


def tool_arguments(call: ToolCall) -> JsonObject | str:
    """A call's arguments, or the raw text when they will not parse.

    Parameters
    ----------
    call : ToolCall
        The call.

    Returns
    -------
    JsonObject | str
        The arguments, or what was written instead.
    """
    raw = call["function"]["arguments"] or "{}"
    try:
        parsed = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return raw
    return parsed if isinstance(parsed, dict) else raw
