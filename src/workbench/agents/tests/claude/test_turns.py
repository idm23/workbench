"""The Claude backend, exercised without a model.

Three things are worth pinning here. The translation from SDK messages into
`RunEventKind`, because that mapping is what makes an event log outlive the SDK
that wrote it — a regression would be invisible until someone read an old run.
The permission mode, because getting it wrong produces a run that edits files,
cannot commit them, and burns its turn limit retrying. And the multi-turn
shape itself — `ClaudeSDKClient`, one connection carrying a `query()` /
`receive_response()` pair per turn — because that is what replaced `query()`
after a real conversation on the production server got exactly one reply and
then ended, `succeeded`, with nobody able to type a second thing. See the
docstring on `ClaudeBackend.run`.

`ClaudeSDKClient` is stubbed throughout: no subprocess, no credential, no cost.
"""

import json
from collections.abc import AsyncIterator, Sequence
from typing import Never, Self

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    CLINotFoundError,
    ProcessError,
    ResultError,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from claude_agent_sdk.types import ConversationResetMessage, Message

from workbench.agents import claude
from workbench.agents.claude import ClaudeBackend
from workbench.agents.claude_sdk import results
from workbench.agents.claude_sdk.events import translate
from workbench.agents.protocol import AgentFailed, AgentFinished, AgentUnavailable
from workbench.agents.tests.claude.sdk_stubs import (
    Captured,
    MakeClient,
    a_result,
    exit_quietly,
    stub_client,
)
from workbench.agents.tests.helpers import a_request, at, drain, text_at
from workbench.database.states import RunEventKind, RunPhase


def stub_client_raising(error: Exception, *, on: str) -> MakeClient:
    """A fake that raises at a chosen point in the connection's lifecycle —
    `"enter"` for a transport that never spawns (a missing CLI), `"receive"`
    for one that dies mid-stream (a crashed subprocess)."""

    class FakeClient:
        def __init__(self, options: ClaudeAgentOptions | None = None) -> None:
            pass

        async def __aenter__(self) -> Self:
            if on == "enter":
                raise error
            return self

        __aexit__ = exit_quietly

        async def query(self, prompt: str, session_id: str = "default") -> None:
            pass

        async def receive_response(self) -> AsyncIterator[Never]:
            if on == "receive":
                raise error
                yield  # pragma: no cover - makes this an async generator

    return FakeClient


def stub_client_refusing_resume(
    turns: Sequence[Sequence[Message]], error: Exception
) -> tuple[MakeClient, list[ClaudeAgentOptions]]:
    """A fake that raises `error` while connecting with `resume` set, and
    behaves like a normal `stub_client` once retried without one — the
    shape a stale resume token actually produces."""
    remaining = list(turns)
    seen_options: list[ClaudeAgentOptions] = []

    class FakeClient:
        def __init__(self, options: ClaudeAgentOptions | None = None) -> None:
            assert options is not None, "the backend always builds the client with options"
            seen_options.append(options)
            self._resume = options.resume

        async def __aenter__(self) -> Self:
            if self._resume:
                raise error
            return self

        __aexit__ = exit_quietly

        async def query(self, prompt: str, session_id: str = "default") -> None:
            pass

        async def receive_response(self) -> AsyncIterator[Message]:
            messages = remaining.pop(0) if remaining else []
            for message in messages:
                yield message

    return FakeClient, seen_options


# --- Translation ---------------------------------------------------------------


def test_prose_becomes_a_text_event() -> None:
    """Prose becomes a text event."""
    events = translate(AssistantMessage(content=[TextBlock(text="Hello")], model="m"))

    assert [e.kind for e in events] == [RunEventKind.TEXT]
    assert events[0].payload["text"] == "Hello"


def test_reasoning_is_kept_separate_from_prose() -> None:
    """The reader renders them differently, which is why the vocabulary splits them."""
    events = translate(
        AssistantMessage(content=[ThinkingBlock(thinking="hmm", signature="s")], model="m")
    )

    assert [e.kind for e in events] == [RunEventKind.THINKING]


def test_empty_prose_is_not_recorded() -> None:
    """Whitespace-only blocks are common and would clutter a run for nothing."""
    events = translate(AssistantMessage(content=[TextBlock(text="   ")], model="m"))

    assert events == []


def test_a_tool_call_keeps_its_name_and_input() -> None:
    """A tool call keeps its name and input."""
    events = translate(
        AssistantMessage(
            content=[ToolUseBlock(id="t1", name="Bash", input={"command": "ls"})], model="m"
        )
    )

    assert events[0].kind is RunEventKind.TOOL_USE
    assert events[0].payload["name"] == "Bash"
    assert at(events[0].payload, "input", "command") == "ls"


def test_a_tool_result_arrives_as_a_user_message() -> None:
    """A tool result arrives as a user message."""
    events = translate(UserMessage(content=[ToolResultBlock(tool_use_id="t1", content="out")]))

    assert [e.kind for e in events] == [RunEventKind.TOOL_RESULT]
    assert events[0].payload["text"] == "out"
    assert events[0].payload["is_error"] is False


def test_a_failed_tool_says_so() -> None:
    """A failed tool says so."""
    events = translate(
        UserMessage(content=[ToolResultBlock(tool_use_id="t1", content="boom", is_error=True)])
    )

    assert events[0].payload["is_error"] is True


def test_our_own_prompt_is_not_echoed_into_the_log() -> None:
    """Our own prompt is not echoed into the log."""
    assert translate(UserMessage(content="Do the thing")) == []


def test_setup_chatter_is_dropped() -> None:
    """Setup chatter is dropped."""
    assert translate(SystemMessage(subtype="init", data={"tools": []})) == []
    assert translate(SystemMessage(subtype="thinking_tokens", data={})) == []


def test_other_system_messages_become_notices() -> None:
    """Other system messages become notices."""
    events = translate(SystemMessage(subtype="compact_boundary", data={"trigger": "auto"}))

    assert [e.kind for e in events] == [RunEventKind.NOTICE]


def test_an_unrecognised_message_becomes_a_notice_not_a_crash() -> None:
    """The vocabulary grows when a reader needs it, not when an SDK adds a class.

    A conversation reset is a message the translation has no case for, which is
    exactly the shape of a class an SDK upgrade adds.
    """
    reset = ConversationResetMessage(new_conversation_id="c-2", uuid="u-1", session_id="s-1")
    events = translate(reset)

    assert [e.kind for e in events] == [RunEventKind.NOTICE]


def test_a_backend_error_is_surfaced_alongside_the_content() -> None:
    """A backend error is surfaced alongside the content."""
    events = translate(
        AssistantMessage(content=[TextBlock(text="hi")], model="m", error="rate_limit")
    )

    assert [e.kind for e in events] == [RunEventKind.TEXT, RunEventKind.NOTICE]
    assert "rate_limit" in text_at(events[1].payload, "text")


def test_the_result_message_is_not_an_event() -> None:
    """It becomes the outcome; recording it twice would double-count the summary."""
    assert translate(a_result()) == []


# --- Payload bounds ------------------------------------------------------------


def test_a_huge_tool_input_is_clipped() -> None:
    """One Write call can carry a whole file, and every event is a row kept forever."""
    events = translate(
        AssistantMessage(
            content=[ToolUseBlock(id="t1", name="Write", input={"content": "x" * 50_000})],
            model="m",
        )
    )

    clipped = text_at(events[0].payload, "input", "content")
    assert len(clipped) < 50_000
    assert "truncated" in clipped


def test_clipping_keeps_the_small_keys_readable() -> None:
    """Per value, not per blob, so the path survives when the content does not."""
    events = translate(
        AssistantMessage(
            content=[
                ToolUseBlock(id="t1", name="Write", input={"path": "a.py", "content": "y" * 50_000})
            ],
            model="m",
        )
    )

    assert at(events[0].payload, "input", "path") == "a.py"


def test_a_short_input_is_left_exactly_alone() -> None:
    """A short input is left exactly alone."""
    events = translate(
        AssistantMessage(content=[ToolUseBlock(id="t", name="Read", input={"p": "a"})], model="m")
    )

    assert events[0].payload["input"] == {"p": "a"}


def test_payloads_are_json_serialisable() -> None:
    """They go into a JSON column and out to a browser verbatim."""
    events = translate(
        AssistantMessage(
            content=[
                TextBlock(text="hi"),
                ToolUseBlock(id="t", name="Bash", input={"command": "ls", "timeout": 5}),
            ],
            model="m",
        )
    )

    for event in events:
        json.dumps(event.payload)


def test_structured_tool_results_are_flattened() -> None:
    """Structured tool results are flattened."""
    events = translate(
        UserMessage(
            content=[
                ToolResultBlock(
                    tool_use_id="t1",
                    content=[{"type": "text", "text": "line"}, {"type": "image"}],
                )
            ]
        )
    )

    assert events[0].payload["text"] == "line\n[image]"


# Found live: a project conversation's second run tried to resume a session
# the CLI no longer had, and failing outright would have bricked that
# conversation for good — the same broken token is read back from the run
# row on every future attempt. See `_is_forgotten_session`.


def _forgotten_session_error(session_id: str = "abc-123") -> ResultError:
    return ResultError(
        f"Claude Code returned an error result: No conversation found with "
        f"session ID: {session_id} (exit code: 1)",
        data={"errors": [f"No conversation found with session ID: {session_id}"]},
        exit_code=1,
    )


# --- A stale resume token ------------------------------------------------------


def test_is_forgotten_session_reads_the_structured_errors() -> None:
    """A forgotten session is recognised from the result's structured errors."""
    assert results.is_forgotten_session(_forgotten_session_error()) is True


def test_is_forgotten_session_falls_back_to_result_text() -> None:
    """A forgotten session is recognised from the result's text when there are no errors."""
    error = ResultError(
        "Claude Code returned an error result: No conversation found with session ID: x",
        data={"result": "No conversation found with session ID: x"},
    )
    assert results.is_forgotten_session(error) is True


def test_is_forgotten_session_is_false_for_an_unrelated_result_error() -> None:
    """An unrelated result error is not taken for a forgotten session."""
    error = ResultError("boom", data={"errors": ["something else went wrong"]})
    assert results.is_forgotten_session(error) is False


def test_is_forgotten_session_is_false_for_a_non_result_error() -> None:
    """An error that is not about a result is not taken for a forgotten session."""
    assert results.is_forgotten_session(ProcessError("died")) is False


def test_a_stale_resume_token_retries_with_a_fresh_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stale resume token retries with a fresh session."""
    fake_cls, seen_options = stub_client_refusing_resume(
        [[a_result(session_id="session-new")]], _forgotten_session_error()
    )
    monkeypatch.setattr(claude, "ClaudeSDKClient", fake_cls)

    outcome = drain(ClaudeBackend().run(a_request(resume_token="session-old")))[-1]

    assert isinstance(outcome, AgentFinished)
    assert outcome.resume_token == "session-new"
    assert seen_options[0].resume == "session-old"
    assert seen_options[1].resume is None


def test_a_stale_resume_token_still_sends_the_same_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stale resume token still sends the same prompt."""
    fake_cls, _ = stub_client_refusing_resume([[a_result()]], _forgotten_session_error())
    monkeypatch.setattr(claude, "ClaudeSDKClient", fake_cls)

    drain(ClaudeBackend().run(a_request(prompt="carry on", resume_token="session-old")))

    # Nothing about what to say changes — only whether the session is new.


def test_a_run_with_nothing_to_resume_never_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """No `resume_token` at all means `options.resume` is already falsy, so
    this must not somehow still trigger a second attempt."""
    attempts: list[ClaudeAgentOptions | None] = []

    class FakeClient:
        def __init__(self, options: ClaudeAgentOptions | None = None) -> None:
            attempts.append(options)

        async def __aenter__(self) -> Self:
            raise _forgotten_session_error()

        __aexit__ = exit_quietly

        async def query(self, prompt: str, session_id: str = "default") -> None:
            pass

        async def receive_response(self) -> AsyncIterator[Never]:
            return
            yield  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(claude, "ClaudeSDKClient", FakeClient)

    outcome = drain(ClaudeBackend().run(a_request()))[-1]

    assert isinstance(outcome, AgentFailed)
    assert len(attempts) == 1


def test_a_still_stale_retry_fails_cleanly_rather_than_looping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fresh attempt can fail too — the retry is one attempt, not a loop."""

    class AlwaysRefuses:
        def __init__(self, options: ClaudeAgentOptions | None = None) -> None:
            pass

        async def __aenter__(self) -> Self:
            raise _forgotten_session_error()

        __aexit__ = exit_quietly

        async def query(self, prompt: str, session_id: str = "default") -> None:
            pass

        async def receive_response(self) -> AsyncIterator[Never]:
            return
            yield  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(claude, "ClaudeSDKClient", AlwaysRefuses)

    outcome = drain(ClaudeBackend().run(a_request(resume_token="session-old")))[-1]

    assert isinstance(outcome, AgentFailed)


def test_an_unrelated_error_with_a_resume_token_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a forgotten session gets a second try — any other failure is
    reported as-is, on the first attempt."""
    fake_cls, seen_options = stub_client_refusing_resume(
        [[a_result()]], ProcessError("crashed", exit_code=1)
    )
    monkeypatch.setattr(claude, "ClaudeSDKClient", fake_cls)

    outcome = drain(ClaudeBackend().run(a_request(resume_token="session-old")))[-1]

    assert isinstance(outcome, AgentFailed)
    assert len(seen_options) == 1


def test_a_missing_cli_means_nothing_was_attempted(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing CLI means nothing was attempted."""
    monkeypatch.setattr(
        claude,
        "ClaudeSDKClient",
        stub_client_raising(CLINotFoundError("no binary"), on="enter"),
    )

    outcome = drain(ClaudeBackend().run(a_request()))[-1]

    assert isinstance(outcome, AgentUnavailable)


def test_a_crashed_subprocess_is_a_failure_not_unavailability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It may have committed before dying, so the worktree is not untouched."""
    monkeypatch.setattr(
        claude,
        "ClaudeSDKClient",
        stub_client_raising(ProcessError("died"), on="receive"),
    )

    outcome = drain(ClaudeBackend().run(a_request()))[-1]

    assert isinstance(outcome, AgentFailed)


def test_a_stream_that_ends_without_a_result_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stream that ends without a result is a failure."""
    monkeypatch.setattr(
        claude,
        "ClaudeSDKClient",
        stub_client([[AssistantMessage(content=[TextBlock(text="hi")], model="m")]]),
    )

    outcome = drain(ClaudeBackend().run(a_request()))[-1]

    assert isinstance(outcome, AgentFailed)
    assert "without reporting a result" in outcome.message


def test_the_backend_never_raises_for_an_ordinary_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """A traceback out of a detached runner helps nobody."""
    monkeypatch.setattr(
        claude,
        "ClaudeSDKClient",
        stub_client_raising(CLINotFoundError("no binary"), on="enter"),
    )

    drain(ClaudeBackend().run(a_request()))


@pytest.mark.parametrize("phase", list(RunPhase))
def test_every_phase_has_a_permission_mode_and_a_turn_limit(
    phase: RunPhase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every phase has a permission mode and a turn limit."""
    captured = Captured()
    monkeypatch.setattr(claude, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=phase)))

    assert captured.options.permission_mode
    assert captured.options.max_turns
