"""A local model's tool calls: assembled from fragments, recovered from text, or refused."""

import json
from pathlib import Path

import pytest

from workbench.agents import local
from workbench.agents.local import LocalBackend
from workbench.agents.protocol import AgentFailed, AgentFinished
from workbench.agents.tests.helpers import a_request, drain, text_at
from workbench.agents.tests.local.completions import Captured, chunk, events, sse, stub, tool_call
from workbench.database.states import RunEventKind


def test_a_tool_call_runs_and_its_result_goes_back_to_the_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A tool call runs and its result goes back to the model."""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "app.py").write_text("x = 1\n")
    captured = Captured()
    monkeypatch.setattr(
        local,
        "http_client",
        stub(
            sse(tool_call("read_file", {"path": "app.py"})),
            sse(chunk(content="It sets x.")),
            captured=captured,
        ),
    )

    items = drain(LocalBackend().run(a_request(worktree=worktree)))

    assert events(items, RunEventKind.TOOL_USE)[0]["name"] == "read_file"
    assert "x = 1" in text_at(events(items, RunEventKind.TOOL_RESULT)[0], "text")
    # The second request carries the assistant's call and the tool's answer,
    # which is what makes it a conversation rather than two disconnected asks.
    second = captured.payloads[1]["messages"]
    asked = second[-2]
    assert "tool_calls" in asked
    assert asked["tool_calls"][0]["function"]["name"] == "read_file"
    assert second[-1]["role"] == "tool"
    assert isinstance(items[-1], AgentFinished)


def test_tool_call_fragments_are_assembled_by_index(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Streaming splits one call across chunks — the name in one, the
    arguments a few characters at a time. Assembling by arrival order instead
    produces a call whose arguments are two calls concatenated."""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "app.py").write_text("x = 1\n")
    monkeypatch.setattr(
        local,
        "http_client",
        stub(
            sse(
                chunk(
                    tool_calls=[
                        {"index": 0, "id": "c1", "function": {"name": "read_file", "arguments": ""}}
                    ]
                ),
                chunk(tool_calls=[{"index": 0, "function": {"arguments": '{"path": '}}]),
                chunk(tool_calls=[{"index": 0, "function": {"arguments": '"app.py"}'}}]),
            ),
            sse(chunk(content="done")),
        ),
    )

    items = drain(LocalBackend().run(a_request(worktree=worktree)))

    assert events(items, RunEventKind.TOOL_USE)[0]["input"] == {"path": "app.py"}
    assert not events(items, RunEventKind.TOOL_RESULT)[0]["is_error"]


def test_malformed_arguments_are_fed_back_before_giving_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """Small models send unparseable arguments; they usually recover when
    told, and when they do not they do it forever."""
    monkeypatch.setattr(local, "http_client", stub(sse(tool_call("read_file", "{not json"))))

    items = drain(LocalBackend().run(a_request()))
    results = events(items, RunEventKind.TOOL_RESULT)

    assert "not valid JSON" in text_at(results[0], "text")
    assert isinstance(items[-1], AgentFailed)
    assert "consecutive failed calls" in items[-1].message


def test_a_tool_call_written_as_text_is_recovered(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """What the first real 7B run did on turn one. Ollama's parser only knows
    Qwen's tagged form, so an untagged call arrives as prose — and a loop that
    reads "no tool calls" as "finished" records the JSON as a summary and calls
    the run a success."""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "app.py").write_text("x = 1\n")
    monkeypatch.setattr(
        local,
        "http_client",
        stub(
            sse(chunk(content='{"name": "read_file", "arguments": {"path": "app.py"}}')),
            sse(chunk(content="It sets x to 1.")),
        ),
    )

    items = drain(LocalBackend().run(a_request(worktree=worktree)))

    assert events(items, RunEventKind.TOOL_USE)[0]["name"] == "read_file"
    assert "x = 1" in text_at(events(items, RunEventKind.TOOL_RESULT)[0], "text")
    assert any("as text" in text_at(one, "text") for one in events(items, RunEventKind.NOTICE))
    assert isinstance(items[-1], AgentFinished)
    assert items[-1].text == "It sets x to 1."


def test_the_tagged_form_is_recovered_too(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Qwen's own spelling, which reaches us untagged only when the server's
    parser has already had a go at it."""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "app.py").write_text("x = 1\n")
    monkeypatch.setattr(
        local,
        "http_client",
        stub(
            sse(
                chunk(
                    content=(
                        '<tool_call>{"name": "read_file", "parameters": '
                        '{"path": "app.py"}}</tool_call>'
                    )
                )
            ),
            sse(chunk(content="done")),
        ),
    )

    items = drain(LocalBackend().run(a_request(worktree=worktree)))

    assert events(items, RunEventKind.TOOL_USE)[0]["input"] == {"path": "app.py"}


def test_a_summary_that_merely_contains_json_is_still_a_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard against over-recovering, and the reason it keys on the tool
    name: a run that explains a JSON payload it wrote must be allowed to end."""
    monkeypatch.setattr(
        local,
        "http_client",
        stub(sse(chunk(content='I added a fixture: {"name": "widget", "arguments": 3}.'))),
    )

    outcome = drain(LocalBackend().run(a_request()))[-1]

    assert isinstance(outcome, AgentFinished)
    assert outcome.text.startswith("I added a fixture")


def test_a_batch_stops_at_its_first_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A small model composes whole scripts — read, edit, commit, report — in
    one message, before any of them has run. The second real 7B run did that,
    and its edit was written against a file it had not read yet. Everything
    queued behind a failure is reasoning from a result that never happened."""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "app.py").write_text("x = 1\n")
    monkeypatch.setattr(
        local,
        "http_client",
        stub(
            sse(
                chunk(
                    tool_calls=[
                        {
                            "index": 0,
                            "id": "c1",
                            "function": {
                                "name": "edit_file",
                                "arguments": json.dumps(
                                    {"path": "app.py", "old_text": "y = 2", "new_text": "y = 3"}
                                ),
                            },
                        },
                        {
                            "index": 1,
                            "id": "c2",
                            "function": {
                                "name": "write_file",
                                "arguments": json.dumps(
                                    {"path": "never.py", "content": "should not happen"}
                                ),
                            },
                        },
                    ]
                )
            ),
            sse(chunk(content="I will look first.")),
        ),
    )

    items = drain(LocalBackend().run(a_request(worktree=worktree)))
    results = events(items, RunEventKind.TOOL_RESULT)

    assert "quote it exactly" in text_at(results[0], "text")
    assert "queued behind a call that failed" in text_at(results[1], "text")
    assert not (worktree / "never.py").exists()
