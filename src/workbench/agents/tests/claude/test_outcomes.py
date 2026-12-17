"""How a run's ending is read: finished, stopped, failed or unavailable."""

import pytest
from claude_agent_sdk import AssistantMessage, TextBlock

from workbench.agents import claude
from workbench.agents.claude import ClaudeBackend
from workbench.agents.protocol import AgentEvent, AgentFailed, AgentFinished, SubtaskProposal
from workbench.agents.tests.claude.sdk_stubs import a_result, stub_client
from workbench.agents.tests.helpers import a_request, drain
from workbench.database.states import RunPhase


def test_a_completed_run_reports_its_text_token_and_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    """A completed run reports its text token and usage."""
    monkeypatch.setattr(
        claude,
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
        claude,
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
    """A plan's proposed subtasks are parsed."""
    monkeypatch.setattr(
        claude,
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
        claude,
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
    """A result with no structured output proposes nothing."""
    monkeypatch.setattr(claude, "ClaudeSDKClient", stub_client([[a_result()]]))

    outcome = drain(ClaudeBackend().run(a_request(phase=RunPhase.PLAN)))[-1]

    assert isinstance(outcome, AgentFinished)
    assert outcome.proposed_subtasks is None
    assert outcome.text == "Here is what I did."  # falls back to result.result


def test_a_cut_short_result_is_marked_stopped_early(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cut-short result is marked stopped early."""
    monkeypatch.setattr(
        claude,
        "ClaudeSDKClient",
        stub_client([[a_result(terminal_reason="aborted_tools")]]),
    )

    outcome = drain(ClaudeBackend().run(a_request()))[-1]

    assert isinstance(outcome, AgentFinished)
    assert outcome.stopped_early is True


def test_a_cleanly_completed_result_is_not_stopped_early(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cleanly completed result is not stopped early."""
    monkeypatch.setattr(
        claude, "ClaudeSDKClient", stub_client([[a_result(terminal_reason="completed")]])
    )

    outcome = drain(ClaudeBackend().run(a_request()))[-1]

    assert isinstance(outcome, AgentFinished)
    assert outcome.stopped_early is False


def test_an_older_sdk_with_no_terminal_reason_is_not_stopped_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The field might not exist on an older SDK version — absence must not
    read as a problem."""
    monkeypatch.setattr(claude, "ClaudeSDKClient", stub_client([[a_result()]]))

    outcome = drain(ClaudeBackend().run(a_request()))[-1]

    assert isinstance(outcome, AgentFinished)
    assert outcome.stopped_early is False


def test_the_model_recorded_is_the_one_that_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    """`request.model` is a preference; the run records what actually ran."""
    monkeypatch.setattr(
        claude,
        "ClaudeSDKClient",
        stub_client(
            [[AssistantMessage(content=[TextBlock(text="hi")], model="claude-actual"), a_result()]]
        ),
    )

    outcome = drain(ClaudeBackend().run(a_request(model="claude-requested")))[-1]

    assert isinstance(outcome, AgentFinished)
    assert outcome.model == "claude-actual"


def test_the_outcome_is_always_last(monkeypatch: pytest.MonkeyPatch) -> None:
    """The outcome is always last."""
    monkeypatch.setattr(
        claude,
        "ClaudeSDKClient",
        stub_client([[AssistantMessage(content=[TextBlock(text="a")], model="m"), a_result()]]),
    )

    yielded = drain(ClaudeBackend().run(a_request()))

    assert all(isinstance(item, AgentEvent) for item in yielded[:-1])
    assert not isinstance(yielded[-1], AgentEvent)


def test_an_error_result_is_a_failure_that_keeps_its_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    """Work may already be committed, so the cost still has to be recorded."""
    monkeypatch.setattr(
        claude,
        "ClaudeSDKClient",
        stub_client([[a_result(is_error=True, result="ran out of turns")]]),
    )

    outcome = drain(ClaudeBackend().run(a_request()))[-1]

    assert isinstance(outcome, AgentFailed)
    assert outcome.message == "ran out of turns"
    assert outcome.total_cost_usd == 0.42
    assert outcome.resume_token == "session-abc"
