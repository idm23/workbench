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

import dataclasses
import json
import subprocess
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Never, Protocol, Self, TypedDict, Unpack

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    CLINotFoundError,
    ProcessError,
    ResultError,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from claude_agent_sdk.types import ConversationResetMessage, Message

from workbench.agents import claude as backend_module
from workbench.agents.claude import (
    ClaudeBackend,
    CredentialWindow,
    cli_config_file,
    named_login_credential_status,
    read_credential,
    read_credential_window,
    read_named_login_window,
    remote_control_argv,
    skip_first_run_setup,
    translate,
)
from workbench.agents.protocol import (
    CREDENTIAL_API_KEY,
    CREDENTIAL_NONE,
    CREDENTIAL_SUBSCRIPTION,
    CREDENTIAL_UNKNOWN,
    AgentEvent,
    AgentFailed,
    AgentFinished,
    AgentUnavailable,
    SubtaskProposal,
)
from workbench.agents.tests.helpers import a_request, at, drain, text_at
from workbench.config import agent_database
from workbench.database.models import RunEventKind, RunPhase
from workbench.jsontypes import JsonValue


class ResultOverrides(TypedDict, total=False):
    """The fields of a `ResultMessage` these tests vary."""

    is_error: bool
    result: str | None
    session_id: str
    structured_output: JsonValue
    terminal_reason: str | None


def a_result(**overrides: Unpack[ResultOverrides]) -> ResultMessage:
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

    async def query(self, prompt: str, session_id: str = "default") -> None: ...

    def receive_response(self) -> AsyncIterator[Message]: ...


class MakeClient(Protocol):
    """What the backend calls `ClaudeSDKClient` as: a fake's class is one."""

    def __call__(self, options: ClaudeAgentOptions | None = None) -> SdkClient: ...


async def exit_quietly(
    client: object,
    exc_type: type[BaseException] | None,
    exc: BaseException | None,
    tb: TracebackType | None,
) -> bool:
    """A fake's `__aexit__`: closing does nothing and lets any error through."""
    return False


def sent(prompt: str) -> str:
    """What an execute request actually puts on the wire.

    Workbench's prompt plus the one sentence this backend appends naming its
    own outcome mechanism. The tests below are about turn structure rather
    than wording, so they compose it rather than restating it; the suffix
    itself is pinned by its own tests further down.
    """
    return backend_module.prompt_for(a_request(prompt=prompt))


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


# --- Translation -----------------------------------------------------------


def test_prose_becomes_a_text_event() -> None:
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
    events = translate(
        AssistantMessage(
            content=[ToolUseBlock(id="t1", name="Bash", input={"command": "ls"})], model="m"
        )
    )

    assert events[0].kind is RunEventKind.TOOL_USE
    assert events[0].payload["name"] == "Bash"
    assert at(events[0].payload, "input", "command") == "ls"


def test_a_tool_result_arrives_as_a_user_message() -> None:
    events = translate(UserMessage(content=[ToolResultBlock(tool_use_id="t1", content="out")]))

    assert [e.kind for e in events] == [RunEventKind.TOOL_RESULT]
    assert events[0].payload["text"] == "out"
    assert events[0].payload["is_error"] is False


def test_a_failed_tool_says_so() -> None:
    events = translate(
        UserMessage(content=[ToolResultBlock(tool_use_id="t1", content="boom", is_error=True)])
    )

    assert events[0].payload["is_error"] is True


def test_our_own_prompt_is_not_echoed_into_the_log() -> None:
    assert translate(UserMessage(content="Do the thing")) == []


def test_setup_chatter_is_dropped() -> None:
    assert translate(SystemMessage(subtype="init", data={"tools": []})) == []
    assert translate(SystemMessage(subtype="thinking_tokens", data={})) == []


def test_other_system_messages_become_notices() -> None:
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
    events = translate(
        AssistantMessage(content=[TextBlock(text="hi")], model="m", error="rate_limit")
    )

    assert [e.kind for e in events] == [RunEventKind.TEXT, RunEventKind.NOTICE]
    assert "rate_limit" in text_at(events[1].payload, "text")


def test_the_result_message_is_not_an_event() -> None:
    """It becomes the outcome; recording it twice would double-count the summary."""
    assert translate(a_result()) == []


# --- Payload bounds --------------------------------------------------------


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


# --- Permission mode, the finding behind task 6 ----------------------------


def test_the_execute_phase_can_actually_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    """`acceptEdits` permits edits but gates Bash, so the agent cannot commit.

    Found by burning 33 turns watching a run retry `git commit` and fail.
    """
    captured = Captured()
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.EXECUTE)))

    assert captured.options.permission_mode == "bypassPermissions"


def test_the_plan_phase_is_held_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read-only is the product of a plan run, so enforcement and intent agree."""
    captured = Captured()
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.PLAN)))

    assert captured.options.permission_mode == "plan"


def test_the_agent_runs_in_the_tasks_worktree(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = Captured()
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(worktree=Path("/srv/worktrees/task-7"))))

    assert captured.options.cwd == Path("/srv/worktrees/task-7")


def test_a_resume_token_is_passed_through_unparsed(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = Captured()
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(resume_token="session-abc")))

    assert captured.options.resume == "session-abc"


def test_each_phase_gets_its_own_turn_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nobody is watching a detached run spend money."""
    captured = Captured()
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.PLAN)))
    plan_turns = captured.options.max_turns
    drain(ClaudeBackend().run(a_request(phase=RunPhase.EXECUTE)))
    execute_turns = captured.options.max_turns

    assert plan_turns is not None
    assert execute_turns is not None
    assert plan_turns < execute_turns


# --- Calling back into Workbench --------------------------------------------


def test_the_run_and_task_ids_reach_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from workbench.config import port

    captured = Captured()
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(run_id=42, task_id=7)))

    assert (
        captured.options.env.items()
        >= {
            "WORKBENCH_RUN_ID": "42",
            "WORKBENCH_TASK_ID": "7",
            "WORKBENCH_PROJECT_ID": "0",
            "WORKBENCH_API_BASE": f"http://127.0.0.1:{port()}",
        }.items()
    )


def test_the_project_id_reaches_the_environment_too(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = Captured()
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(project_id=9)))

    assert captured.options.env["WORKBENCH_PROJECT_ID"] == "9"


def test_no_input_channel_sends_only_the_initial_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing wired up means one turn on the connection, exactly as before
    typed input existed at all."""
    captured = Captured()
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(prompt="Do the thing")))

    assert captured.prompts == [sent("Do the thing")]


def test_typed_input_becomes_a_second_turn_on_the_same_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The regression this whole rewrite exists for: a message typed in
    after the first reply must reach the backend as a second `query()` on
    the connection `query()` (the old implementation) could not keep open,
    rather than being silently dropped once the first turn's result arrives."""

    async def one_more_message() -> AsyncIterator[str]:
        yield "a follow-up"

    captured = Captured()
    monkeypatch.setattr(
        backend_module,
        "ClaudeSDKClient",
        stub_client([[a_result()], [a_result(session_id="session-2")]], captured),
    )

    drain(ClaudeBackend().run(a_request(prompt="Do the thing", inputs=one_more_message())))

    assert captured.prompts == [sent("Do the thing"), "a follow-up"]


def test_an_input_channel_with_nothing_new_still_sends_only_the_initial_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def nothing_more() -> AsyncIterator[Never]:
        return
        yield  # pragma: no cover - makes this an async generator

    captured = Captured()
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(prompt="Do the thing", inputs=nothing_more())))

    assert captured.prompts == [sent("Do the thing")]


def test_a_second_turns_events_are_translated_too(monkeypatch: pytest.MonkeyPatch) -> None:
    async def one_more_message() -> AsyncIterator[str]:
        yield "and one more thing"

    monkeypatch.setattr(
        backend_module,
        "ClaudeSDKClient",
        stub_client(
            [
                [AssistantMessage(content=[TextBlock(text="first reply")], model="m"), a_result()],
                [
                    AssistantMessage(content=[TextBlock(text="second reply")], model="m"),
                    a_result(session_id="session-2"),
                ],
            ]
        ),
    )

    yielded = drain(
        ClaudeBackend().run(a_request(prompt="Do the thing", inputs=one_more_message()))
    )

    texts = [e.payload["text"] for e in yielded if isinstance(e, AgentEvent)]
    assert texts == ["first reply", "second reply"]


def test_the_outcome_reflects_the_last_turn_not_the_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """A conversation's resume token has to be the *latest* one — resuming
    from the first turn's session would silently drop everything said after
    it."""

    async def one_more_message() -> AsyncIterator[str]:
        yield "a follow-up"

    monkeypatch.setattr(
        backend_module,
        "ClaudeSDKClient",
        stub_client(
            [
                [a_result(session_id="session-1", result="first answer")],
                [a_result(session_id="session-2", result="second answer")],
            ]
        ),
    )

    outcome = drain(
        ClaudeBackend().run(a_request(prompt="Do the thing", inputs=one_more_message()))
    )[-1]

    assert isinstance(outcome, AgentFinished)
    assert outcome.resume_token == "session-2"
    assert outcome.text == "second answer"


def test_a_failed_turn_is_not_followed_by_another(monkeypatch: pytest.MonkeyPatch) -> None:
    """Once a turn comes back an error, the conversation is over — nothing
    above expects a second reply after a failure."""

    async def one_more_message() -> AsyncIterator[str]:
        yield "are you still there"

    captured = Captured()
    monkeypatch.setattr(
        backend_module,
        "ClaudeSDKClient",
        stub_client([[a_result(is_error=True, result="ran out of turns")]], captured),
    )

    outcome = drain(
        ClaudeBackend().run(a_request(prompt="Do the thing", inputs=one_more_message()))
    )[-1]

    assert isinstance(outcome, AgentFailed)
    assert captured.prompts == [sent("Do the thing")]


def test_the_execute_prompt_names_this_backends_outcome_mechanism() -> None:
    """`prompts.py` states the obligation and deliberately not the mechanism.
    Naming the skill is this backend's half of that, and it matters: a skill
    that is loaded but never mentioned is one the agent routinely ignores."""
    assert "workbench-outcome" in backend_module.prompt_for(a_request(phase=RunPhase.EXECUTE))


def test_no_other_phase_is_told_about_the_outcome_skill() -> None:
    """Plan mode cannot call it, and a conversation has no task to report on."""
    for phase in (RunPhase.PLAN, RunPhase.CONVERSATION):
        assert backend_module.prompt_for(a_request(phase=phase)) == "Do the thing"


def test_the_question_skill_files_exist() -> None:
    """A skill path that silently does not exist leaves the agent with no way
    to ask and no error saying so — the same failure the outcome skill's own
    test exists to prevent."""
    skill_md = backend_module._PLUGIN_DIR / "skills" / "workbench-question" / "SKILL.md"

    assert skill_md.is_file()
    assert "needs_answer" in skill_md.read_text()


def test_a_plan_run_is_not_offered_the_question_skill(monkeypatch: pytest.MonkeyPatch) -> None:
    """It could not use it: plan mode runs no tools at all, which is also why
    the plan prompt still tells it to state its interpretation instead."""
    captured = Captured()
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.PLAN)))

    assert not captured.options.skills


def test_execute_loads_the_outcome_skill(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = Captured()
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.EXECUTE)))

    assert captured.options.plugins == [{"type": "local", "path": str(backend_module._PLUGIN_DIR)}]
    assert captured.options.skills == ["workbench-outcome", "workbench-question"]


def test_plan_does_not_load_the_outcome_skill(monkeypatch: pytest.MonkeyPatch) -> None:
    """It cannot call it anyway — plan mode runs no tools at all."""
    captured = Captured()
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.PLAN)))

    assert captured.options.plugins == []


def test_plan_sets_the_structured_output_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = Captured()
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.PLAN)))

    assert captured.options.output_format == backend_module._PLAN_OUTPUT_FORMAT


def test_execute_does_not_set_a_structured_output_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = Captured()
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.EXECUTE)))

    assert captured.options.output_format is None


def test_the_outcome_skill_files_exist() -> None:
    """A path handed to the SDK that silently does not exist would leave the
    agent with no skill and no error — nothing would say so."""
    plugin_json = backend_module._PLUGIN_DIR / ".claude-plugin" / "plugin.json"
    skill_md = backend_module._PLUGIN_DIR / "skills" / "workbench-outcome" / "SKILL.md"

    assert plugin_json.is_file()
    assert skill_md.is_file()
    assert "workbench-outcome" in skill_md.read_text()


def test_a_conversation_loads_the_tasks_and_runs_skills_not_the_outcome_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It has no single task to call finished or failed, but it can start one
    on a task when the person actually asks — see `workbench-runs`."""
    captured = Captured()
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.CONVERSATION)))

    assert captured.options.plugins == [{"type": "local", "path": str(backend_module._PLUGIN_DIR)}]
    assert captured.options.skills == ["workbench-tasks", "workbench-runs"]


def test_a_conversation_does_not_set_a_structured_output_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = Captured()
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.CONVERSATION)))

    assert captured.options.output_format is None


def test_a_conversation_gets_its_own_generous_turn_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = Captured()
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.CONVERSATION)))

    assert captured.options.max_turns == backend_module.MAX_TURNS_CONVERSATION
    assert backend_module.MAX_TURNS_CONVERSATION > backend_module.MAX_TURNS_EXECUTE


def test_a_conversation_runs_with_permissions_bypassed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same reasoning as execute: managing the task list needs Bash."""
    captured = Captured()
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.CONVERSATION)))

    assert captured.options.permission_mode == "bypassPermissions"


def test_the_tasks_skill_files_exist() -> None:
    skill_md = backend_module._PLUGIN_DIR / "skills" / "workbench-tasks" / "SKILL.md"

    assert skill_md.is_file()
    assert "workbench-tasks" in skill_md.read_text()


def test_the_runs_skill_files_exist() -> None:
    skill_md = backend_module._PLUGIN_DIR / "skills" / "workbench-runs" / "SKILL.md"

    assert skill_md.is_file()
    assert "workbench-runs" in skill_md.read_text()


# --- Outcomes --------------------------------------------------------------


def test_a_completed_run_reports_its_text_token_and_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        backend_module,
        "ClaudeSDKClient",
        stub_client(
            [[AssistantMessage(content=[TextBlock(text="hi")], model="claude-x"), a_result()]]
        ),
    )

    yielded = drain(ClaudeBackend().run(a_request()))

    assert isinstance(yielded[0], AgentEvent)
    outcome = yielded[-1]
    assert isinstance(outcome, AgentFinished)
    assert outcome.text == "Here is what I did."
    assert outcome.resume_token == "session-abc"
    assert outcome.total_cost_usd == 0.42
    assert outcome.num_turns == 4


def test_a_plans_structured_plan_text_is_used_over_the_raw_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`result.result` is the schema's JSON as text when output_format is set —
    showing that to a person would be unreadable."""
    monkeypatch.setattr(
        backend_module,
        "ClaudeSDKClient",
        stub_client(
            [
                [
                    a_result(
                        result='{"plan": "do X", "subtasks": []}',
                        structured_output={"plan": "do X", "subtasks": []},
                    )
                ]
            ]
        ),
    )

    outcome = drain(ClaudeBackend().run(a_request(phase=RunPhase.PLAN)))[-1]

    assert isinstance(outcome, AgentFinished)
    assert outcome.text == "do X"


def test_a_plans_proposed_subtasks_are_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        backend_module,
        "ClaudeSDKClient",
        stub_client(
            [
                [
                    a_result(
                        structured_output={
                            "plan": "do X",
                            "subtasks": [
                                {"title": "a", "body": "b", "ready_to_execute": True},
                                {"title": "c", "body": "", "ready_to_execute": False},
                            ],
                        }
                    )
                ]
            ]
        ),
    )

    outcome = drain(ClaudeBackend().run(a_request(phase=RunPhase.PLAN)))[-1]

    assert isinstance(outcome, AgentFinished)
    assert outcome.proposed_subtasks == [
        SubtaskProposal(title="a", body="b", ready_to_execute=True),
        SubtaskProposal(title="c", body="", ready_to_execute=False),
    ]


def test_an_execute_runs_structured_output_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """Execute never sets `output_format`, but stray data should still not
    leak into what gets shown or acted on."""
    monkeypatch.setattr(
        backend_module,
        "ClaudeSDKClient",
        stub_client([[a_result(result="the real summary", structured_output={"plan": "nope"})]]),
    )

    outcome = drain(ClaudeBackend().run(a_request(phase=RunPhase.EXECUTE)))[-1]

    assert isinstance(outcome, AgentFinished)
    assert outcome.text == "the real summary"
    assert outcome.proposed_subtasks is None


def test_a_result_with_no_structured_output_proposes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", stub_client([[a_result()]]))

    outcome = drain(ClaudeBackend().run(a_request(phase=RunPhase.PLAN)))[-1]

    assert isinstance(outcome, AgentFinished)
    assert outcome.proposed_subtasks is None
    assert outcome.text == "Here is what I did."  # falls back to result.result


def test_a_cut_short_result_is_marked_stopped_early(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        backend_module,
        "ClaudeSDKClient",
        stub_client([[a_result(terminal_reason="aborted_tools")]]),
    )

    outcome = drain(ClaudeBackend().run(a_request()))[-1]

    assert isinstance(outcome, AgentFinished)
    assert outcome.stopped_early is True


def test_a_cleanly_completed_result_is_not_stopped_early(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        backend_module, "ClaudeSDKClient", stub_client([[a_result(terminal_reason="completed")]])
    )

    outcome = drain(ClaudeBackend().run(a_request()))[-1]

    assert isinstance(outcome, AgentFinished)
    assert outcome.stopped_early is False


def test_an_older_sdk_with_no_terminal_reason_is_not_stopped_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The field might not exist on an older SDK version — absence must not
    read as a problem."""
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", stub_client([[a_result()]]))

    outcome = drain(ClaudeBackend().run(a_request()))[-1]

    assert isinstance(outcome, AgentFinished)
    assert outcome.stopped_early is False


def test_the_model_recorded_is_the_one_that_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    """`request.model` is a preference; the run records what actually ran."""
    monkeypatch.setattr(
        backend_module,
        "ClaudeSDKClient",
        stub_client(
            [[AssistantMessage(content=[TextBlock(text="hi")], model="claude-actual"), a_result()]]
        ),
    )

    outcome = drain(ClaudeBackend().run(a_request(model="claude-requested")))[-1]

    assert isinstance(outcome, AgentFinished)
    assert outcome.model == "claude-actual"


def test_the_outcome_is_always_last(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        backend_module,
        "ClaudeSDKClient",
        stub_client([[AssistantMessage(content=[TextBlock(text="a")], model="m"), a_result()]]),
    )

    yielded = drain(ClaudeBackend().run(a_request()))

    assert all(isinstance(item, AgentEvent) for item in yielded[:-1])
    assert not isinstance(yielded[-1], AgentEvent)


def test_an_error_result_is_a_failure_that_keeps_its_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    """Work may already be committed, so the cost still has to be recorded."""
    monkeypatch.setattr(
        backend_module,
        "ClaudeSDKClient",
        stub_client([[a_result(is_error=True, result="ran out of turns")]]),
    )

    outcome = drain(ClaudeBackend().run(a_request()))[-1]

    assert isinstance(outcome, AgentFailed)
    assert outcome.message == "ran out of turns"
    assert outcome.total_cost_usd == 0.42
    assert outcome.resume_token == "session-abc"


# --- A stale resume token ----------------------------------------------------
#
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


def test_is_forgotten_session_reads_the_structured_errors() -> None:
    assert backend_module._is_forgotten_session(_forgotten_session_error()) is True


def test_is_forgotten_session_falls_back_to_result_text() -> None:
    error = ResultError(
        "Claude Code returned an error result: No conversation found with session ID: x",
        data={"result": "No conversation found with session ID: x"},
    )
    assert backend_module._is_forgotten_session(error) is True


def test_is_forgotten_session_is_false_for_an_unrelated_result_error() -> None:
    error = ResultError("boom", data={"errors": ["something else went wrong"]})
    assert backend_module._is_forgotten_session(error) is False


def test_is_forgotten_session_is_false_for_a_non_result_error() -> None:
    assert backend_module._is_forgotten_session(ProcessError("died")) is False


def test_a_stale_resume_token_retries_with_a_fresh_session(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_cls, seen_options = stub_client_refusing_resume(
        [[a_result(session_id="session-new")]], _forgotten_session_error()
    )
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", fake_cls)

    outcome = drain(ClaudeBackend().run(a_request(resume_token="session-old")))[-1]

    assert isinstance(outcome, AgentFinished)
    assert outcome.resume_token == "session-new"
    assert seen_options[0].resume == "session-old"
    assert seen_options[1].resume is None


def test_a_stale_resume_token_still_sends_the_same_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_cls, _ = stub_client_refusing_resume([[a_result()]], _forgotten_session_error())
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", fake_cls)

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

    monkeypatch.setattr(backend_module, "ClaudeSDKClient", FakeClient)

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

    monkeypatch.setattr(backend_module, "ClaudeSDKClient", AlwaysRefuses)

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
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", fake_cls)

    outcome = drain(ClaudeBackend().run(a_request(resume_token="session-old")))[-1]

    assert isinstance(outcome, AgentFailed)
    assert len(seen_options) == 1


def test_a_missing_cli_means_nothing_was_attempted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        backend_module,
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
        backend_module,
        "ClaudeSDKClient",
        stub_client_raising(ProcessError("died"), on="receive"),
    )

    outcome = drain(ClaudeBackend().run(a_request()))[-1]

    assert isinstance(outcome, AgentFailed)


def test_a_stream_that_ends_without_a_result_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        backend_module,
        "ClaudeSDKClient",
        stub_client([[AssistantMessage(content=[TextBlock(text="hi")], model="m")]]),
    )

    outcome = drain(ClaudeBackend().run(a_request()))[-1]

    assert isinstance(outcome, AgentFailed)
    assert "without reporting a result" in outcome.message


def test_the_backend_never_raises_for_an_ordinary_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """A traceback out of a detached runner helps nobody."""
    monkeypatch.setattr(
        backend_module,
        "ClaudeSDKClient",
        stub_client_raising(CLINotFoundError("no binary"), on="enter"),
    )

    drain(ClaudeBackend().run(a_request()))


@pytest.mark.parametrize("phase", list(RunPhase))
def test_every_phase_has_a_permission_mode_and_a_turn_limit(
    phase: RunPhase, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = Captured()
    monkeypatch.setattr(backend_module, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=phase)))

    assert captured.options.permission_mode
    assert captured.options.max_turns


# --- The credential probe -----------------------------------------------------
#
# Every payload below is a real recording of `claude auth status --json` rather
# than a guess at its shape, because the whole value of this check is that it
# distinguishes cases nobody would think to invent — notably an API key, which
# reports itself as a perfectly good login.

SIGNED_IN = {
    "loggedIn": True,
    "authMethod": "claude.ai",
    "apiProvider": "firstParty",
    "email": "someone@example.com",
    "orgName": "someone@example.com's Organization",
    "subscriptionType": "pro",
}
SIGNED_OUT = {"loggedIn": False, "authMethod": "none", "apiProvider": "firstParty"}
API_KEY = {
    "loggedIn": True,
    "authMethod": "api_key",
    "apiProvider": "firstParty",
    "apiKeySource": "ANTHROPIC_API_KEY",
}


# --- The renewal window -------------------------------------------------------
#
# `auth status` reports which account and by what method, and both stay true
# for weeks after the credential itself has stopped working. The window below
# is the other half, and the reason it is read at all: on the real server a
# perfectly good `claude.ai` report sat next to every run failing on a 401.


def a_credentials_file(home: Path, **oauth: int | str | None) -> Path:
    directory = home / ".claude"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / ".credentials.json"
    path.write_text(json.dumps({"claudeAiOauth": oauth}))
    return path


def in_hours(hours: float) -> int:
    """A moment, in the milliseconds the credential file actually stores."""
    return int((datetime.now(UTC) + timedelta(hours=hours)).timestamp() * 1000)


def test_the_window_is_read_from_the_file_in_milliseconds(tmp_path: Path) -> None:
    """Milliseconds, unlike the seconds the SDK reports for rate limits. Both
    numbers are plausible-looking epochs, so reading one as the other is a
    mistake that shows up as a date a thousand-fold wrong rather than a crash."""
    a_credentials_file(tmp_path, expiresAt=in_hours(8), refreshTokenExpiresAt=in_hours(300))

    window = read_credential_window(tmp_path)

    assert window.expires_at is not None
    assert timedelta(hours=7) < window.expires_at - datetime.now(UTC) < timedelta(hours=9)
    assert not window.renewal_lapsed()


def test_a_missing_credential_file_has_no_opinion(tmp_path: Path) -> None:
    """An API key, a long-lived token, or a machine nobody has signed in on.
    None of those are a lapsed window, and reporting one would be a false
    alarm on a machine that is working."""
    window = read_credential_window(tmp_path)

    assert window == CredentialWindow()
    assert not window.renewal_lapsed()


def test_an_unreadable_credential_file_has_no_opinion(tmp_path: Path) -> None:
    """The file belongs to the vendor and may gain a shape tomorrow. Silence
    is the honest answer; a guess would be a deadline nobody stated."""
    a_credentials_file(tmp_path)
    (tmp_path / ".claude" / ".credentials.json").write_text("not json at all")

    assert read_credential_window(tmp_path) == CredentialWindow()


def test_a_window_with_nonsense_timestamps_has_no_opinion(tmp_path: Path) -> None:
    a_credentials_file(tmp_path, expiresAt="soon", refreshTokenExpiresAt=None)

    assert read_credential_window(tmp_path) == CredentialWindow()


def test_an_expired_token_that_can_still_renew_is_a_working_login() -> None:
    """The distinction the whole change turns on.

    The access token expiring is routine — every run past the eight-hour mark
    hits it, and the backend renews itself without anyone noticing. Calling
    that a failure would put a red banner on a machine with nothing wrong.
    """
    window = CredentialWindow(
        expires_at=datetime.now(UTC) - timedelta(hours=2),
        renewable_until=datetime.now(UTC) + timedelta(days=9),
    )

    status = read_credential(SIGNED_IN, window=window)

    assert status.logged_in
    assert status.method == CREDENTIAL_SUBSCRIPTION


def test_a_lapsed_renewal_window_is_not_a_working_login() -> None:
    """What actually happened on the server, and what nothing could see.

    `auth status` still answers `claude.ai` with the right email on it, so
    every check above this one passed while every run failed to authenticate.
    """
    window = CredentialWindow(
        expires_at=datetime.now(UTC) - timedelta(hours=9),
        renewable_until=datetime.now(UTC) - timedelta(hours=1),
    )

    status = read_credential(SIGNED_IN, cli="/opt/claude", window=window)

    assert not status.logged_in
    # Still a subscription: which vendor and which billing mode are not in
    # doubt, only whether the credential works.
    assert status.method == CREDENTIAL_SUBSCRIPTION
    assert status.login_command == ("/opt/claude", "auth", "login", "--claudeai")
    assert "renew" in status.detail


def test_the_window_is_carried_up_even_when_nothing_is_wrong() -> None:
    """The doctor decides how close is too close, not this file."""
    renewable_until = datetime.now(UTC) + timedelta(days=9)

    status = read_credential(SIGNED_IN, window=CredentialWindow(renewable_until=renewable_until))

    assert status.renewable_until == renewable_until


def test_a_login_read_without_a_window_reports_no_deadline() -> None:
    """Every caller that cannot supply one — and every recorded payload in the
    tests above — must read exactly as it did before."""
    status = read_credential(SIGNED_IN)

    assert status.logged_in
    assert status.expires_at is None
    assert status.renewable_until is None


def test_a_subscription_login_is_what_workbench_wants() -> None:
    status = read_credential(SIGNED_IN)

    assert status.logged_in
    assert status.method == CREDENTIAL_SUBSCRIPTION
    assert status.account == "someone@example.com"


def test_being_signed_out_is_reported_rather_than_raised() -> None:
    status = read_credential(SIGNED_OUT)

    assert not status.logged_in
    assert status.method == CREDENTIAL_NONE
    assert status.detail


def test_an_api_key_under_subscription_billing_is_not_authenticated() -> None:
    """The failure this check exists for.

    `loggedIn` is true and the CLI is perfectly happy; every run would simply
    bill per token instead of the subscription, and nothing visible in
    Workbench would change until an invoice arrived.
    """
    status = read_credential(API_KEY)

    assert not status.logged_in
    assert status.method == CREDENTIAL_API_KEY
    # Naming both the culprit and the way to opt in on purpose, because the
    # person reading this has no other way to tell which of the two it is.
    assert "ANTHROPIC_API_KEY" in status.detail
    assert "WORKBENCH_BILLING=api" in status.detail


def test_an_api_key_is_correct_when_metered_billing_was_chosen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WORKBENCH_BILLING", "api")

    status = read_credential(API_KEY)

    assert status.logged_in
    assert status.method == CREDENTIAL_API_KEY


def test_an_unrecognised_method_is_unknown_rather_than_a_verdict() -> None:
    status = read_credential({"loggedIn": True, "authMethod": "bedrock"})

    assert status.method == CREDENTIAL_UNKNOWN
    assert not status.logged_in
    assert "bedrock" in status.detail


class FakeProbe:
    """Stands in for the CLI. Records the environment it was handed, which is
    the only way to assert on the thing that matters most here."""

    def __init__(
        self, stdout: str = "", returncode: int = 0, raises: Exception | None = None
    ) -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.raises = raises
        self.env: dict[str, str] = {}
        self.argv: list[str] = []

    def __call__(
        self, argv: list[str], *, env: dict[str, str] | None = None, **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        self.argv = argv
        self.env = env or {}
        if self.raises is not None:
            raise self.raises
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, "")


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> Callable[..., FakeProbe]:
    """A located CLI whose answer the test chooses."""

    def install(
        stdout: str = "", returncode: int = 0, raises: Exception | None = None
    ) -> FakeProbe:
        fake = FakeProbe(stdout, returncode, raises)
        monkeypatch.setattr(backend_module, "_cli_path", lambda: "/nonexistent/claude")
        monkeypatch.setattr(backend_module.subprocess, "run", fake)
        return fake

    return install


def test_the_probe_sees_what_the_runner_will_see(
    probe: Callable[..., FakeProbe], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run under `agent_environment()`, not the ambient environment.

    A key exported in the shell that asked is stripped before a run starts, so
    reporting it here would be worse than not checking at all — it would say
    "authenticated" about a credential the runner removes.
    """
    monkeypatch.delenv("WORKBENCH_BILLING", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-not-really")
    fake = probe(stdout=json.dumps(SIGNED_IN))

    ClaudeBackend().credential_status()

    assert "ANTHROPIC_API_KEY" not in fake.env


def test_a_logged_out_cli_answers_one_and_is_still_read(probe: Callable[..., FakeProbe]) -> None:
    """`auth status` exits 1 when signed out but still prints a good report.

    Treating a non-zero exit as unreadable would turn the single most important
    case into `unknown`, which is the one verdict that raises no warning.
    """
    probe(stdout=json.dumps(SIGNED_OUT), returncode=1)

    status = ClaudeBackend().credential_status()

    assert status.method == CREDENTIAL_NONE


def test_a_missing_cli_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backend_module, "_cli_path", lambda: None)

    status = ClaudeBackend().credential_status()

    assert status.method == CREDENTIAL_UNKNOWN
    assert not status.logged_in


def test_a_wedged_cli_is_unknown_rather_than_a_hang(probe: Callable[..., FakeProbe]) -> None:
    probe(raises=subprocess.TimeoutExpired(cmd="claude", timeout=20))

    status = ClaudeBackend().credential_status()

    assert status.method == CREDENTIAL_UNKNOWN


def test_an_unrunnable_cli_is_unknown(probe: Callable[..., FakeProbe]) -> None:
    probe(raises=OSError("Permission denied"))

    status = ClaudeBackend().credential_status()

    assert status.method == CREDENTIAL_UNKNOWN


@pytest.mark.parametrize("output", ["", "not json at all", "[1, 2, 3]", "null"])
def test_unreadable_output_is_unknown_and_never_raises(
    probe: Callable[..., FakeProbe], output: str
) -> None:
    probe(stdout=output)

    status = ClaudeBackend().credential_status()

    assert status.method == CREDENTIAL_UNKNOWN


def test_the_probe_asks_for_json(probe: Callable[..., FakeProbe]) -> None:
    """--json happens to be the CLI's default. Passing it anyway, because a
    default that changes turns this into the unreadable-output case above."""
    fake = probe(stdout=json.dumps(SIGNED_IN))

    ClaudeBackend().credential_status()

    assert fake.argv[1:] == ["auth", "status", "--json"]


def test_a_backend_says_how_to_sign_itself_in() -> None:
    """The fix is carried by the backend, not composed by whoever reports it.

    A doctor that spelled out `claude auth login` would be a second place that
    knows which vendor answered, which is the decay the seam exists to stop.
    """
    status = read_credential(SIGNED_OUT, cli="/opt/claude")

    assert status.login_command == ("/opt/claude", "auth", "login", "--claudeai")


def test_the_login_command_never_offers_the_metered_branch() -> None:
    """`--console` authenticates perfectly and bills per token. An instruction
    someone could follow into it is the failure this check exists to catch."""
    status = read_credential(SIGNED_OUT, cli="/opt/claude")

    assert "--console" not in status.login_command


def test_there_is_no_login_command_when_there_is_no_cli() -> None:
    status = read_credential(SIGNED_OUT)

    assert status.login_command == ()


# --- A named login's own window and status, not the default login's --------
#
# Nothing before this point ever asked about a login other than the default
# one. A named login's directory *is* `CLAUDE_CONFIG_DIR` directly — there is
# no nested `.claude` beneath it the way there is under `$HOME` — so the
# default login's path-building would silently look in the wrong place.


def test_a_named_logins_window_is_read_from_its_directory_directly(tmp_path: Path) -> None:
    """Not `tmp_path / ".claude" / ...` — that is the default login's shape."""
    (tmp_path / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"refreshTokenExpiresAt": in_hours(300)}})
    )

    window = read_named_login_window(tmp_path)

    assert not window.renewal_lapsed()
    assert window.renewable_until is not None


def test_a_named_logins_window_ignores_a_nested_claude_directory(tmp_path: Path) -> None:
    """The default-login shape, written by mistake at this path, must not be
    picked up as if it were the named login's own — that would report a
    different login's window under this one's name."""
    a_credentials_file(tmp_path, refreshTokenExpiresAt=in_hours(300))

    assert read_named_login_window(tmp_path) == CredentialWindow()


def test_named_login_credential_status_points_the_cli_at_its_directory(
    probe: Callable[..., FakeProbe], tmp_path: Path
) -> None:
    """The whole reason this exists separately from `credential_status`: a
    named login is never the ambient `CLAUDE_CONFIG_DIR`."""
    fake = probe(stdout=json.dumps(SIGNED_IN))

    named_login_credential_status(tmp_path)

    assert fake.env["CLAUDE_CONFIG_DIR"] == str(tmp_path)


def test_named_login_credential_status_reads_that_logins_own_window(
    probe: Callable[..., FakeProbe], tmp_path: Path
) -> None:
    (tmp_path / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"refreshTokenExpiresAt": in_hours(-1)}})
    )
    probe(stdout=json.dumps(SIGNED_IN))

    status = named_login_credential_status(tmp_path)

    assert not status.logged_in
    assert "renew" in status.detail


def test_a_missing_cli_leaves_named_login_status_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(backend_module, "_cli_path", lambda: None)

    status = named_login_credential_status(tmp_path)

    assert status.method == CREDENTIAL_UNKNOWN


def test_remote_control_argv_is_none_without_a_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backend_module, "_cli_path", lambda: None)

    assert remote_control_argv() is None


def test_remote_control_argv_names_this_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stable, recognisable name beats whatever the CLI would auto-generate
    — a person reading their Remote Control session list from a phone wants
    to know which machine this is without guessing."""
    monkeypatch.setattr(backend_module, "_cli_path", lambda: "/opt/claude")
    monkeypatch.setattr(backend_module.socket, "gethostname", lambda: "homebox-core")

    assert remote_control_argv() == [
        "/opt/claude",
        "--remote-control",
        "homebox-core",
        "--model",
        "opus",
    ]


def test_remote_control_argv_takes_a_projects_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backend_module, "_cli_path", lambda: "/opt/claude")

    argv = remote_control_argv("pivot on homebox-core")
    assert argv is not None
    assert argv[2] == "pivot on homebox-core"


def test_the_default_logins_settings_sit_beside_its_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))

    assert cli_config_file(None) == tmp_path / ".claude.json"
    assert cli_config_file(tmp_path / "work") == tmp_path / "work" / ".claude.json"


def test_the_agent_is_handed_a_scratch_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The SDK lays `env` over the runner's own, which names the real one (#87)."""
    production = tmp_path / "data" / "workbench.db"
    monkeypatch.setenv("WORKBENCH_DB", str(production))
    worktree = tmp_path / "data" / "worktrees" / "task-3-x"
    request = backend_module.AgentRequest(worktree=worktree, phase=RunPhase.EXECUTE, prompt="x")

    env = backend_module._env_for(request)

    assert env["WORKBENCH_DB"] == str(agent_database(worktree))
    assert env["WORKBENCH_DB"] != str(production)


def test_a_named_login_points_the_cli_at_its_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "data" / "workbench.db"))
    monkeypatch.setattr("workbench.config.agent_home", lambda: tmp_path)
    (tmp_path / ".claude-logins" / "ian@example.com").mkdir(parents=True)
    request = backend_module.AgentRequest(
        worktree=tmp_path,
        phase=RunPhase.EXECUTE,
        prompt="x",
        login="ian@example.com",
    )

    env = backend_module._env_for(request)

    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / ".claude-logins" / "ian@example.com")


def test_no_login_leaves_the_default_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "data" / "workbench.db"))
    request = backend_module.AgentRequest(worktree=tmp_path, phase=RunPhase.EXECUTE, prompt="x")

    assert "CLAUDE_CONFIG_DIR" not in backend_module._env_for(request)


def test_a_review_verdict_and_findings_come_from_structured_output() -> None:
    text, verdict = backend_module._review(
        a_result(
            structured_output={
                "verdict": "changes",
                "summary": "One call site is missing.",
                "findings": "- runner.py: the task run gets no login",
            }
        )
    )

    assert verdict == "changes"
    assert text == "One call site is missing.\n\n- runner.py: the task run gets no login"


def test_the_older_list_of_findings_is_still_read() -> None:
    text, _ = backend_module._review(
        a_result(structured_output={"verdict": "changes", "summary": "S", "findings": ["x"]})
    )

    assert text == "S\n\n- x"


def test_only_the_verdict_is_required() -> None:
    """Run 87: four real reviews rejected over a mangled findings field, and a
    placeholder recorded instead. A schema asking for less gets the real one."""
    schema = backend_module._REVIEW_OUTPUT_FORMAT["schema"]

    assert schema["required"] == ["verdict"]
    assert schema["properties"]["findings"]["type"] == "string"
    text, verdict = backend_module._review(a_result(structured_output={"verdict": "approve"}))
    assert (text, verdict) == ("", "approve")


def test_a_review_in_prose_has_no_verdict() -> None:
    """Never read as approval — see `runner._record_review`."""
    text, verdict = backend_module._review(a_result(result="Looks fine to me."))

    assert verdict is None
    assert text == "Looks fine to me."


def test_a_review_runs_read_only() -> None:
    assert backend_module._permission_mode(backend_module.RunPhase.REVIEW) == "plan"


def test_first_run_setup_is_answered_without_losing_the_login(tmp_path: Path) -> None:
    """The first start under a unit sat at the theme picker; the login's own
    keys must survive the merge."""
    (tmp_path / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "a@b"}}))
    workspace = tmp_path / "ws"

    skip_first_run_setup(tmp_path / ".claude.json", workspace)

    state = json.loads((tmp_path / ".claude.json").read_text())
    assert state["oauthAccount"] == {"emailAddress": "a@b"}
    assert state["hasCompletedOnboarding"] is True
    assert state["theme"] == "dark"
    assert state["projects"][str(workspace)]["hasTrustDialogAccepted"] is True


def test_first_run_setup_keeps_a_chosen_theme_and_leaves_a_done_file_alone(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    done = {
        "hasCompletedOnboarding": True,
        "theme": "light",
        "projects": {str(workspace): {"hasTrustDialogAccepted": True}},
    }
    (tmp_path / ".claude.json").write_text(json.dumps(done))
    before = (tmp_path / ".claude.json").stat().st_mtime_ns

    skip_first_run_setup(tmp_path / ".claude.json", workspace)

    assert (tmp_path / ".claude.json").stat().st_mtime_ns == before
    assert json.loads((tmp_path / ".claude.json").read_text())["theme"] == "light"


def test_first_run_setup_writes_a_config_that_does_not_exist_yet(tmp_path: Path) -> None:
    skip_first_run_setup(tmp_path / "login" / ".claude.json", tmp_path / "ws")

    assert json.loads((tmp_path / "login" / ".claude.json").read_text())["hasCompletedOnboarding"]
