"""What a run is started with: its permissions, and how it calls back into Workbench."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Never

import pytest
from claude_agent_sdk import AssistantMessage, TextBlock

from workbench.agents import claude
from workbench.agents.claude import ClaudeBackend
from workbench.agents.claude_sdk import options
from workbench.agents.protocol import AgentEvent, AgentFailed, AgentFinished
from workbench.agents.tests.claude.sdk_stubs import Captured, a_result, stub_client
from workbench.agents.tests.helpers import a_request, drain
from workbench.database.states import RunPhase


def sent(prompt: str) -> str:
    """What an execute request actually puts on the wire.

    Workbench's prompt plus the one sentence this backend appends naming its
    own outcome mechanism. The tests below are about turn structure rather
    than wording, so they compose it rather than restating it; the suffix
    itself is pinned by its own tests further down.
    """
    return options.prompt_for(a_request(prompt=prompt))


# --- Permission mode, the finding behind task 6 --------------------------------


def test_the_execute_phase_can_actually_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    """`acceptEdits` permits edits but gates Bash, so the agent cannot commit.

    Found by burning 33 turns watching a run retry `git commit` and fail.
    """
    captured = Captured()
    monkeypatch.setattr(claude, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.EXECUTE)))

    assert captured.options.permission_mode == "bypassPermissions"


def test_the_plan_phase_is_held_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read-only is the product of a plan run, so enforcement and intent agree."""
    captured = Captured()
    monkeypatch.setattr(claude, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.PLAN)))

    assert captured.options.permission_mode == "plan"


def test_the_agent_runs_in_the_tasks_worktree(monkeypatch: pytest.MonkeyPatch) -> None:
    """The agent runs in the task's worktree."""
    captured = Captured()
    monkeypatch.setattr(claude, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(worktree=Path("/srv/worktrees/task-7"))))

    assert captured.options.cwd == Path("/srv/worktrees/task-7")


def test_a_resume_token_is_passed_through_unparsed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A resume token is passed through unparsed."""
    captured = Captured()
    monkeypatch.setattr(claude, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(resume_token="session-abc")))

    assert captured.options.resume == "session-abc"


def test_each_phase_gets_its_own_turn_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nobody is watching a detached run spend money."""
    captured = Captured()
    monkeypatch.setattr(claude, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.PLAN)))
    plan_turns = captured.options.max_turns
    drain(ClaudeBackend().run(a_request(phase=RunPhase.EXECUTE)))
    execute_turns = captured.options.max_turns

    assert plan_turns is not None
    assert execute_turns is not None
    assert plan_turns < execute_turns


# --- Calling back into Workbench -----------------------------------------------


def test_the_run_and_task_ids_reach_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run and task ids reach the environment."""
    from workbench.config.service import port

    captured = Captured()
    monkeypatch.setattr(claude, "ClaudeSDKClient", stub_client([[a_result()]], captured))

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
    """The project id reaches the environment too."""
    captured = Captured()
    monkeypatch.setattr(claude, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(project_id=9)))

    assert captured.options.env["WORKBENCH_PROJECT_ID"] == "9"


def test_no_input_channel_sends_only_the_initial_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing wired up means one turn on the connection, exactly as before
    typed input existed at all."""
    captured = Captured()
    monkeypatch.setattr(claude, "ClaudeSDKClient", stub_client([[a_result()]], captured))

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
        claude,
        "ClaudeSDKClient",
        stub_client([[a_result()], [a_result(session_id="session-2")]], captured),
    )

    drain(ClaudeBackend().run(a_request(prompt="Do the thing", inputs=one_more_message())))

    assert captured.prompts == [sent("Do the thing"), "a follow-up"]


def test_an_input_channel_with_nothing_new_still_sends_only_the_initial_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An input channel with nothing new still sends only the initial prompt."""

    async def nothing_more() -> AsyncIterator[Never]:
        return
        yield  # pragma: no cover - makes this an async generator

    captured = Captured()
    monkeypatch.setattr(claude, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(prompt="Do the thing", inputs=nothing_more())))

    assert captured.prompts == [sent("Do the thing")]


def test_a_second_turns_events_are_translated_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """A second turn's events are translated too."""

    async def one_more_message() -> AsyncIterator[str]:
        yield "and one more thing"

    monkeypatch.setattr(
        claude,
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
        claude,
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
        claude,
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
    assert "workbench-outcome" in options.prompt_for(a_request(phase=RunPhase.EXECUTE))


def test_no_other_phase_is_told_about_the_outcome_skill() -> None:
    """Plan mode cannot call it, and a conversation has no task to report on."""
    for phase in (RunPhase.PLAN, RunPhase.CONVERSATION):
        assert options.prompt_for(a_request(phase=phase)) == "Do the thing"


def test_the_question_skill_files_exist() -> None:
    """A skill path that silently does not exist leaves the agent with no way
    to ask and no error saying so — the same failure the outcome skill's own
    test exists to prevent."""
    skill_md = options._PLUGIN_DIR / "skills" / "workbench-question" / "SKILL.md"

    assert skill_md.is_file()
    assert "needs_answer" in skill_md.read_text()


def test_a_plan_run_is_not_offered_the_question_skill(monkeypatch: pytest.MonkeyPatch) -> None:
    """It could not use it: plan mode runs no tools at all, which is also why
    the plan prompt still tells it to state its interpretation instead."""
    captured = Captured()
    monkeypatch.setattr(claude, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.PLAN)))

    assert not captured.options.skills


def test_execute_loads_the_outcome_skill(monkeypatch: pytest.MonkeyPatch) -> None:
    """An execute run is given the outcome skill."""
    captured = Captured()
    monkeypatch.setattr(claude, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.EXECUTE)))

    assert captured.options.plugins == [{"type": "local", "path": str(options._PLUGIN_DIR)}]
    assert captured.options.skills == ["workbench-outcome", "workbench-question"]


def test_plan_does_not_load_the_outcome_skill(monkeypatch: pytest.MonkeyPatch) -> None:
    """It cannot call it anyway — plan mode runs no tools at all."""
    captured = Captured()
    monkeypatch.setattr(claude, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.PLAN)))

    assert captured.options.plugins == []


def test_plan_sets_the_structured_output_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    """A plan run asks for structured output."""
    captured = Captured()
    monkeypatch.setattr(claude, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.PLAN)))

    assert captured.options.output_format == options._PLAN_OUTPUT_FORMAT


def test_execute_does_not_set_a_structured_output_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    """An execute run does not ask for structured output."""
    captured = Captured()
    monkeypatch.setattr(claude, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.EXECUTE)))

    assert captured.options.output_format is None


def test_the_outcome_skill_files_exist() -> None:
    """A path handed to the SDK that silently does not exist would leave the
    agent with no skill and no error — nothing would say so."""
    plugin_json = options._PLUGIN_DIR / ".claude-plugin" / "plugin.json"
    skill_md = options._PLUGIN_DIR / "skills" / "workbench-outcome" / "SKILL.md"

    assert plugin_json.is_file()
    assert skill_md.is_file()
    assert "workbench-outcome" in skill_md.read_text()


def test_a_conversation_loads_the_tasks_and_runs_skills_not_the_outcome_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It has no single task to call finished or failed, but it can start one
    on a task when the person actually asks — see `workbench-runs`."""
    captured = Captured()
    monkeypatch.setattr(claude, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.CONVERSATION)))

    assert captured.options.plugins == [{"type": "local", "path": str(options._PLUGIN_DIR)}]
    assert captured.options.skills == ["workbench-tasks", "workbench-runs"]


def test_a_conversation_does_not_set_a_structured_output_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A conversation does not ask for structured output."""
    captured = Captured()
    monkeypatch.setattr(claude, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.CONVERSATION)))

    assert captured.options.output_format is None


def test_a_conversation_gets_its_own_generous_turn_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """A conversation gets its own generous turn limit."""
    captured = Captured()
    monkeypatch.setattr(claude, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.CONVERSATION)))

    assert captured.options.max_turns == options.MAX_TURNS_CONVERSATION
    assert options.MAX_TURNS_CONVERSATION > options.MAX_TURNS_EXECUTE


def test_a_conversation_runs_with_permissions_bypassed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same reasoning as execute: managing the task list needs Bash."""
    captured = Captured()
    monkeypatch.setattr(claude, "ClaudeSDKClient", stub_client([[a_result()]], captured))

    drain(ClaudeBackend().run(a_request(phase=RunPhase.CONVERSATION)))

    assert captured.options.permission_mode == "bypassPermissions"


def test_the_tasks_skill_files_exist() -> None:
    """The skill for adding tasks is where the options say it is."""
    skill_md = options._PLUGIN_DIR / "skills" / "workbench-tasks" / "SKILL.md"

    assert skill_md.is_file()
    assert "workbench-tasks" in skill_md.read_text()


def test_the_runs_skill_files_exist() -> None:
    """The skill for starting runs is where the options say it is."""
    skill_md = options._PLUGIN_DIR / "skills" / "workbench-runs" / "SKILL.md"

    assert skill_md.is_file()
    assert "workbench-runs" in skill_md.read_text()
