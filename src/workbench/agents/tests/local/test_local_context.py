"""Keeping a local model on its task: reasoning, budgets, nudges and long transcripts."""

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from workbench.agents import local
from workbench.agents.local import LocalBackend
from workbench.agents.local_model import context, streaming
from workbench.agents.local_model.messages import ChatMessage
from workbench.agents.protocol import AgentFinished
from workbench.agents.tests.helpers import a_request, drain, text_at
from workbench.agents.tests.local.completions import (
    Captured,
    a_repository,
    chunk,
    events,
    sse,
    stub,
    tool_call,
)
from workbench.database.states import RunEventKind, RunPhase

# --- What made local models lose their task ------------------------------------


# Found on task 50, and none of it looked like what it was. With a 4,096-token
# window and no reasoning carried between turns, gpt-oss read the right files
# and then answered a different question, asked whether there had been a user
# query yet, or replied with nothing at all. The window lives on the node (see
# `node.inference._drop_in`); these are the loop's half.


def test_reasoning_goes_back_to_the_model_with_the_reply(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Without it a model is shown each tool result minus the thought that
    asked for it, and has to reconstruct its own intent every turn."""
    worktree = a_repository(tmp_path)
    captured = Captured()
    monkeypatch.setattr(
        local,
        "http_client",
        stub(
            sse(
                chunk(reasoning="I should read app.py before deciding."),
                tool_call("read_file", {"path": "app.py"}),
            ),
            sse(chunk(content="Done.")),
            captured=captured,
        ),
    )

    drain(LocalBackend().run(a_request(phase=RunPhase.PLAN, worktree=worktree)))

    replayed = [m for m in captured.payloads[1]["messages"] if m["role"] == "assistant"]
    assert replayed[0].get("reasoning") == "I should read app.py before deciding."


def test_a_reply_without_reasoning_sends_none() -> None:
    """A reply with no reasoning sends none back."""
    reply = streaming.AssistantReply(text="All done.")

    assert "reasoning" not in reply.as_message()


def test_an_empty_plan_turn_is_nudged_rather_than_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """One turn with neither a tool call nor any text used to fail a plan run
    outright — the plan phase was the only one with no nudge at all."""
    worktree = a_repository(tmp_path)
    monkeypatch.setattr(
        local,
        "http_client",
        stub(
            sse(tool_call("read_file", {"path": "app.py"})),
            sse(chunk(reasoning="Hmm.")),
            sse(tool_call("submit_plan", {"plan": "Change x.", "subtasks": []}, call_id="c2")),
        ),
    )

    items = drain(LocalBackend().run(a_request(phase=RunPhase.PLAN, worktree=worktree)))

    assert isinstance(items[-1], AgentFinished)
    assert items[-1].text == "Change x."
    assert any(
        "asking it to continue" in text_at(n, "text") for n in events(items, RunEventKind.NOTICE)
    )


def test_a_plan_run_is_told_its_budget_inside_the_tool_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A capable model does not stop reading on its own; gpt-oss read the right
    files and ran into the cap twice with no plan. The note rides on the latest
    tool result rather than arriving as a user turn, because templates drop the
    reasoning from before the most recent user message."""
    worktree = a_repository(tmp_path)
    monkeypatch.setattr(local, "MAX_TURNS_PLAN", 6)
    captured = Captured()
    monkeypatch.setattr(
        local,
        "http_client",
        stub(sse(tool_call("read_file", {"path": "app.py"})), captured=captured),
    )

    drain(LocalBackend().run(a_request(phase=RunPhase.PLAN, worktree=worktree)))

    told = captured.payloads[2]["messages"]  # the third turn: 6 * 0.5
    assert told[-1]["role"] == "tool"
    assert "4 turns remain" in told[-1]["content"]
    assert [m["role"] for m in told].count("user") == 1  # still only the task


def test_the_last_plan_turn_offers_only_submit_plan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A model given one option and told to use it does. A plan written from a
    whole run's reading is worth more than "produced no plan"."""
    worktree = a_repository(tmp_path)
    monkeypatch.setattr(local, "MAX_TURNS_PLAN", 3)
    captured = Captured()
    monkeypatch.setattr(
        local,
        "http_client",
        stub(
            sse(tool_call("read_file", {"path": "app.py"})),
            sse(tool_call("read_file", {"path": "app.py"}, call_id="c2")),
            sse(tool_call("submit_plan", {"plan": "Do it.", "subtasks": []}, call_id="c3")),
            captured=captured,
        ),
    )

    items = drain(LocalBackend().run(a_request(phase=RunPhase.PLAN, worktree=worktree)))

    last = captured.payloads[-1]
    assert [t["function"]["name"] for t in last["tools"]] == ["submit_plan"]
    assert "last turn" in last["messages"][-1]["content"]
    assert isinstance(items[-1], AgentFinished)
    assert items[-1].text == "Do it."


def test_an_execute_run_is_told_its_budget_but_keeps_its_tools(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An execute run is told its budget but keeps its tools."""
    worktree = a_repository(tmp_path)
    monkeypatch.setattr(local, "MAX_TURNS_EXECUTE", 4)
    captured = Captured()
    monkeypatch.setattr(
        local,
        "http_client",
        stub(sse(tool_call("read_file", {"path": "app.py"})), captured=captured),
    )

    drain(LocalBackend().run(a_request(worktree=worktree)))

    assert "report_outcome" in captured.payloads[1]["messages"][-1]["content"]
    assert len(captured.payloads[-1]["tools"]) > 1


def test_the_task_is_pinned_where_truncation_cannot_reach(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ollama keeps system messages when it truncates and drops the oldest
    other message first — which is where the task used to be."""
    captured = Captured()
    monkeypatch.setattr(local, "http_client", stub(sse(chunk(content="ok")), captured=captured))

    drain(LocalBackend().run(a_request(prompt="Fix the approve button")))

    sent = captured.payloads[0]["messages"]
    assert sent[0]["role"] == "system"
    assert "Fix the approve button" in sent[0]["content"]
    assert "Fix the approve button" not in sent[1]["content"]


def test_an_execute_run_left_with_uncommitted_work_is_asked_to_finish(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Run 66 ended with edits made, nothing committed, and no outcome — so
    nothing was published and nobody was told."""
    worktree = a_repository(tmp_path)
    monkeypatch.setattr(
        local,
        "http_client",
        stub(
            sse(tool_call("read_file", {"path": "app.py"})),
            sse(tool_call("write_file", {"path": "new.py", "content": "x = 2\n"}, "c2")),
            sse(chunk(content="I have made the change.")),
        ),
    )

    items = drain(LocalBackend().run(a_request(worktree=worktree)))

    notices = [text_at(n, "text") for n in events(items, RunEventKind.NOTICE)]
    assert any("uncommitted changes" in n for n in notices)


def _store_transcript(token: str, messages: Sequence[ChatMessage]) -> None:
    path = context.session_path(token)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(messages), encoding="utf-8")


# --- #82: a retry that would inherit a transcript too long to work in ----------


def test_an_oversized_transcript_is_not_resumed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run 73 resumed a session already at the window's limit, and could do
    nothing in it. A fresh start in the same worktree is worth more."""
    monkeypatch.setenv("WORKBENCH_INFERENCE_CONTEXT_TOKENS", "1000")
    _store_transcript(
        "old-session",
        [
            {"role": "system", "content": "s"},
            {"role": "tool", "content": "x" * 10_000, "tool_call_id": "c"},
        ],
    )
    captured = Captured()
    monkeypatch.setattr(local, "http_client", stub(sse(chunk(content="Done.")), captured=captured))

    items = drain(LocalBackend().run(a_request(prompt="Do the thing", resume_token="old-session")))

    sent = captured.payloads[0]["messages"]
    assert all("x" * 100 not in (m.get("content") or "") for m in sent)
    assert "Do the thing" in sent[0]["content"]
    assert "git status" in sent[1]["content"]
    notices = [text_at(n, "text") for n in events(items, RunEventKind.NOTICE)]
    assert any("too long to continue" in n for n in notices)
    assert isinstance(items[-1], AgentFinished)
    assert items[-1].resume_token != "old-session"


def test_a_transcript_that_fits_is_still_resumed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A transcript that fits is still resumed."""
    monkeypatch.setenv("WORKBENCH_INFERENCE_CONTEXT_TOKENS", "32768")
    _store_transcript("small-session", [{"role": "system", "content": "s"}])
    captured = Captured()
    monkeypatch.setattr(local, "http_client", stub(sse(chunk(content="Done.")), captured=captured))

    items = drain(LocalBackend().run(a_request(prompt="And now", resume_token="small-session")))

    assert captured.payloads[0]["messages"][-1]["content"] == "And now"
    assert isinstance(items[-1], AgentFinished)
    assert items[-1].resume_token == "small-session"
