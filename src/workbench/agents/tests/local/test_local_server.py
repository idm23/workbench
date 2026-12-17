"""What the local backend makes of its server: the model it serves, its limits and its errors."""

from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from workbench.agents import local
from workbench.agents.local import LocalBackend
from workbench.agents.local_model import context, server, streaming
from workbench.agents.local_model.messages import ChatMessage
from workbench.agents.protocol import (
    CREDENTIAL_LOCAL,
    CREDENTIAL_UNKNOWN,
    AgentFailed,
    AgentFinished,
    AgentUnavailable,
)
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
from workbench.jsontypes import JsonObject


def probing(payload: JsonObject | Exception, status: int = 200) -> Callable[[], httpx.Client]:
    """A replacement for `_probe`, the credential check's connection."""

    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(payload, Exception):
            raise payload
        return httpx.Response(status, json=payload)

    def factory() -> httpx.Client:
        return httpx.Client(base_url="http://model.test/v1", transport=httpx.MockTransport(handler))

    return factory


def test_the_credential_check_finds_the_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """The credential check passes when the server has the model."""
    monkeypatch.setenv("WORKBENCH_LOCAL_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setattr(server, "probe_client", probing({"data": [{"id": "qwen2.5-coder:7b"}]}))

    status = LocalBackend().credential_status()

    assert status.logged_in
    assert status.method == CREDENTIAL_LOCAL
    assert status.login_command == ()


def test_a_served_tag_still_counts_as_the_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """`qwen2.5-coder:7b` configured, `qwen2.5-coder:7b:q4_K_M` served."""
    monkeypatch.setenv("WORKBENCH_LOCAL_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setattr(
        server, "probe_client", probing({"data": [{"id": "qwen2.5-coder:7b:q4_K_M"}]})
    )

    assert LocalBackend().credential_status().logged_in


def test_a_missing_model_says_how_to_pull_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing model says how to pull it."""
    monkeypatch.setenv("WORKBENCH_LOCAL_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setattr(server, "probe_client", probing({"data": [{"id": "llama3:8b"}]}))

    status = LocalBackend().credential_status()

    assert not status.logged_in
    assert status.method == CREDENTIAL_LOCAL
    assert "ollama pull qwen2.5-coder:7b" in status.detail
    assert "llama3:8b" in status.detail


def test_nothing_listening_reads_as_not_logged_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server that is not there reads as not logged in."""
    monkeypatch.setattr(server, "probe_client", probing(httpx.ConnectError("refused")))

    status = LocalBackend().credential_status()

    assert not status.logged_in
    assert status.method == CREDENTIAL_LOCAL
    assert "No model server answered" in status.detail


def test_a_probe_that_cannot_answer_is_unknown_rather_than_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A warning that fires when the checker itself breaks is one people learn
    to ignore, and then they miss the real one."""
    monkeypatch.setattr(server, "probe_client", probing({"data": []}, status=500))

    status = LocalBackend().credential_status()

    assert status.method == CREDENTIAL_UNKNOWN
    assert not status.logged_in


def usage(prompt_tokens: int) -> JsonObject:
    """The last chunk of a stream, when a server was asked to report usage."""
    return {"model": "test-model", "choices": [], "usage": {"prompt_tokens": prompt_tokens}}


# --- What made local models lose their task ------------------------------------


def test_usage_is_asked_for(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request asks the server to report its token counts."""
    captured = Captured()
    monkeypatch.setattr(local, "http_client", stub(sse(chunk(content="ok")), captured=captured))

    drain(LocalBackend().run(a_request()))

    assert captured.payloads[0]["stream_options"] == {"include_usage": True}


def test_a_shrinking_prompt_inside_a_tool_chain_is_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The server read fewer tokens than it did a turn ago, although a file's
    worth of text was added in between: it dropped the start to fit."""
    worktree = a_repository(tmp_path)
    (worktree / "big.py").write_text("x = 1\n" * 800)
    monkeypatch.setattr(
        local,
        "http_client",
        stub(
            sse(tool_call("read_file", {"path": "big.py"}), usage(3900)),
            sse(tool_call("read_file", {"path": "app.py"}, call_id="c2"), usage(3100)),
            sse(chunk(content="done"), usage(3150)),
        ),
    )

    items = drain(LocalBackend().run(a_request(phase=RunPhase.PLAN, worktree=worktree)))

    dropped = [n for n in events(items, RunEventKind.NOTICE) if "dropping" in text_at(n, "text")]
    assert len(dropped) == 1  # said once, not every turn after
    assert "WORKBENCH_INFERENCE_CONTEXT_TOKENS" in text_at(dropped[0], "text")


def test_a_prompt_that_grows_as_expected_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A prompt that grows as expected is left alone."""
    worktree = a_repository(tmp_path)
    monkeypatch.setattr(
        local,
        "http_client",
        stub(
            sse(tool_call("read_file", {"path": "app.py"}), usage(1000)),
            sse(chunk(content="done"), usage(1100)),
        ),
    )

    items = drain(LocalBackend().run(a_request(phase=RunPhase.PLAN, worktree=worktree)))

    assert not [n for n in events(items, RunEventKind.NOTICE) if "dropping" in text_at(n, "text")]


def test_a_user_turn_in_between_is_not_mistaken_for_truncation() -> None:
    """Templates drop earlier reasoning at each new user turn, so the prompt
    legitimately shrinks across a nudge. Comparing across one would cry wolf
    at exactly the moment someone is reading the run."""
    window = context.ContextWindow()
    messages: list[ChatMessage] = [{"role": "system", "content": "s"}]
    window.check(messages, streaming.AssistantReply(prompt_tokens=5000))
    window.sent = len(messages)
    messages.extend(
        [
            {"role": "assistant", "content": "", "reasoning": "long thoughts " * 200},
            {"role": "user", "content": "keep going"},
        ]
    )

    assert window.check(messages, streaming.AssistantReply(prompt_tokens=2000)) is None


def test_a_server_that_reports_no_usage_is_never_accused() -> None:
    """A server that reports no usage is never accused."""
    window = context.ContextWindow()
    window.check([], streaming.AssistantReply(prompt_tokens=None))

    assert (
        window.check([{"role": "tool", "content": "x" * 10_000}], streaming.AssistantReply())
        is None
    )


def test_a_tool_call_the_server_could_not_parse_is_retried(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Ollama reports a cut-off tool call as its own 500. One bad turn is the
    model's mistake to correct, not a reason to end the run."""
    worktree = a_repository(tmp_path)
    refused = httpx.Response(
        500,
        content=b'{"error":{"message":"error parsing tool call: unexpected end of JSON"}}',
    )
    replies = iter(
        [
            httpx.Response(200, content=sse(tool_call("read_file", {"path": "app.py"}))),
            refused,
            httpx.Response(
                200, content=sse(tool_call("submit_plan", {"plan": "P.", "subtasks": []}, "c2"))
            ),
        ]
    )

    def factory(base_url: str | None = None) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url="http://model.test/v1",
            transport=httpx.MockTransport(lambda request: next(replies)),
        )

    monkeypatch.setattr(local, "http_client", factory)

    items = drain(LocalBackend().run(a_request(phase=RunPhase.PLAN, worktree=worktree)))

    assert isinstance(items[-1], AgentFinished)
    assert items[-1].text == "P."
    assert any("could not parse" in text_at(n, "text") for n in events(items, RunEventKind.NOTICE))


def test_any_other_server_error_mid_run_still_fails_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Any other server error mid-run still fails it."""
    worktree = a_repository(tmp_path)
    replies = iter(
        [
            httpx.Response(200, content=sse(tool_call("read_file", {"path": "app.py"}))),
            httpx.Response(500, content=b'{"error":{"message":"out of memory"}}'),
        ]
    )

    def factory(base_url: str | None = None) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url="http://model.test/v1",
            transport=httpx.MockTransport(lambda request: next(replies)),
        )

    monkeypatch.setattr(local, "http_client", factory)

    outcome = drain(LocalBackend().run(a_request(phase=RunPhase.PLAN, worktree=worktree)))[-1]

    assert isinstance(outcome, AgentFailed)
    assert "failed mid-run" in outcome.message


def test_a_prompt_a_few_tokens_under_the_floor_is_not_truncation() -> None:
    """Run 75: 16,754 read against a floor of 16,756, after a wall of pytest's
    dots — which tokenise far better than eight characters a token."""
    window = context.ContextWindow()
    window.check([], streaming.AssistantReply(prompt_tokens=16_000))
    window.sent = 0
    added: list[ChatMessage] = [{"role": "tool", "content": "." * 6_048}]  # floor: 16,000 + 756

    assert window.check(added, streaming.AssistantReply(prompt_tokens=16_754)) is None


# --- #82: a retry that would inherit a transcript too long to work in ----------


def test_the_local_backend_refuses_to_review(monkeypatch: pytest.MonkeyPatch) -> None:
    """The local backend refuses to review."""
    items = drain(LocalBackend().run(a_request(phase=RunPhase.REVIEW)))

    assert isinstance(items[-1], AgentUnavailable)
    assert "does not review" in items[-1].message
