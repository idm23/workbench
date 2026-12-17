"""The local backend: the loop, and where it decides a run is over.

No model and no server here — a `MockTransport` answers with scripted
completions, which is the whole point of a backend that talks HTTP rather than
an SDK: the wire format is the seam, and it can be written down.

What is worth testing is not the happy path so much as the endings. A run
finishes when a model stops asking for tools, gives up when it cannot form a
tool call, and comes back as *unavailable* rather than *failed* when nothing
answered at all — because that distinction is what tells someone whether to
look at their task or at their GPU.
"""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from workbench.agents import local
from workbench.agents.local import LocalBackend
from workbench.agents.local_model import context, streaming
from workbench.agents.protocol import AgentFailed, AgentFinished, AgentUnavailable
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


def test_a_reply_with_no_tool_calls_ends_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """The natural shape of "I am done", and the one that needs no
    cooperation from a small model beyond stopping."""
    monkeypatch.setattr(local, "http_client", stub(sse(chunk(content="I changed app.py."))))

    items = drain(LocalBackend().run(a_request()))

    assert isinstance(items[-1], AgentFinished)
    assert items[-1].text == "I changed app.py."
    assert items[-1].model == "test-model"
    assert items[-1].num_turns == 1


def test_text_arrives_as_events_before_the_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run page is fed from these, and a model at 15 tokens a second is
    exactly the case where nothing appearing until the end is unbearable."""
    monkeypatch.setattr(
        local,
        "http_client",
        stub(sse(chunk(content="Looking"), chunk(content=" at it."))),
    )

    items = drain(LocalBackend().run(a_request()))

    assert "".join(text_at(payload, "text") for payload in events(items, RunEventKind.TEXT)) == (
        "Looking at it."
    )
    assert isinstance(items[-1], AgentFinished)


def test_reasoning_is_coalesced_harder_than_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reasoning model talks to itself at length: one qwen3 run here made
    three tool calls and over a hundred rows of monologue, all of them kept
    forever and scrolled past by whoever wanted to see what it did."""
    assert streaming.THINKING_FLUSH_CHARS > streaming.TEXT_FLUSH_CHARS
    assert streaming.THINKING_FLUSH_SECONDS > streaming.TEXT_FLUSH_SECONDS


def test_a_long_monologue_is_not_one_row_per_thought(monkeypatch: pytest.MonkeyPatch) -> None:
    """A long monologue is not one row per thought."""
    monkeypatch.setattr(
        local,
        "http_client",
        stub(
            sse(
                *[chunk(thinking="Let me think about this. " * 4) for _ in range(20)],
                chunk(content="done"),
            )
        ),
    )

    items = drain(LocalBackend().run(a_request()))
    thoughts = events(items, RunEventKind.THINKING)

    # Twenty chunks of reasoning, a handful of rows.
    assert 0 < len(thoughts) <= 4


def test_reasoning_is_recorded_as_thinking(monkeypatch: pytest.MonkeyPatch) -> None:
    """Three servers spell this field three ways; all three mean thinking."""
    monkeypatch.setattr(
        local,
        "http_client",
        stub(
            sse(
                chunk(thinking="ollama says this"),
                chunk(reasoning_content="vllm says this"),
                chunk(content="done"),
            )
        ),
    )

    items = drain(LocalBackend().run(a_request()))
    thought = "".join(text_at(payload, "text") for payload in events(items, RunEventKind.THINKING))

    assert "ollama says this" in thought
    assert "vllm says this" in thought


def test_the_plan_phase_is_sent_no_tool_that_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The plan phase is sent no tool that writes."""
    captured = Captured()
    monkeypatch.setattr(
        local,
        "http_client",
        stub(sse(tool_call("submit_plan", {"plan": "Do it"})), captured=captured),
    )

    drain(LocalBackend().run(a_request(phase=RunPhase.PLAN)))
    offered = {schema["function"]["name"] for schema in captured.payloads[0]["tools"]}

    assert "run_command" not in offered
    assert "write_file" not in offered


def test_submitting_a_plan_ends_the_planning_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Submitting a plan ends the planning run."""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "app.py").write_text("x = 1\n")
    monkeypatch.setattr(
        local,
        "http_client",
        stub(
            # A look first: `submit_plan` refuses to be the first thing a run
            # does, because a plan written from the task title alone is not one.
            sse(tool_call("read_file", {"path": "app.py"})),
            sse(
                tool_call(
                    "submit_plan",
                    {
                        "plan": "Add the endpoint.",
                        "subtasks": [
                            {"title": "Add it", "body": "In app.py", "ready_to_execute": True}
                        ],
                    },
                )
            ),
        ),
    )

    outcome = drain(LocalBackend().run(a_request(phase=RunPhase.PLAN, worktree=worktree)))[-1]

    assert isinstance(outcome, AgentFinished)
    assert outcome.text == "Add the endpoint."
    assert outcome.proposed_subtasks is not None
    assert outcome.proposed_subtasks[0].title == "Add it"


def test_a_plan_written_in_prose_is_kept_with_a_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    """A person reads the plan either way. Throwing it away because the model
    did not reach for the tool would waste a run that did the thinking."""
    monkeypatch.setattr(local, "http_client", stub(sse(chunk(content="First, read config.py."))))

    items = drain(LocalBackend().run(a_request(phase=RunPhase.PLAN)))

    assert isinstance(items[-1], AgentFinished)
    assert items[-1].text == "First, read config.py."
    assert items[-1].proposed_subtasks == []
    notices = events(items, RunEventKind.NOTICE)
    assert any("without calling submit_plan" in text_at(one, "text") for one in notices)


def test_a_planning_run_that_produced_nothing_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """A planning run that produced nothing is a failure."""
    monkeypatch.setattr(local, "http_client", stub(sse(chunk(content="   "))))

    outcome = drain(LocalBackend().run(a_request(phase=RunPhase.PLAN)))[-1]

    assert isinstance(outcome, AgentFailed)
    assert "no plan" in outcome.message


def test_nothing_listening_is_unavailable_not_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing was attempted: no summary to write, no diff to take. The
    distinction is what tells someone to look at their GPU rather than at
    their task."""
    monkeypatch.setattr(local, "http_client", stub(httpx.ConnectError("refused")))

    outcome = drain(LocalBackend().run(a_request()))[-1]

    assert isinstance(outcome, AgentUnavailable)
    assert "No model server answered" in outcome.message


def test_a_server_that_dies_mid_run_is_a_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Work may already have happened — there can be commits in the worktree."""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "app.py").write_text("x = 1\n")
    monkeypatch.setattr(
        local,
        "http_client",
        stub(sse(tool_call("read_file", {"path": "app.py"})), httpx.ConnectError("gone")),
    )

    outcome = drain(LocalBackend().run(a_request(worktree=worktree)))[-1]

    assert isinstance(outcome, AgentFailed)
    assert outcome.resume_token is not None


def test_a_refused_request_before_anything_ran_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A model name the server does not have looks like this, and it is an
    install problem rather than a run that went wrong."""
    monkeypatch.setattr(
        local,
        "http_client",
        stub(
            httpx.HTTPStatusError(
                "404",
                request=httpx.Request("POST", "http://model.test/v1/chat/completions"),
                response=httpx.Response(404),
            )
        ),
    )

    outcome = drain(LocalBackend().run(a_request()))[-1]

    assert isinstance(outcome, AgentUnavailable)


def test_the_turn_limit_ends_a_run_that_will_not_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The turn limit ends a run that will not stop."""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "app.py").write_text("x = 1\n")
    monkeypatch.setattr(local, "MAX_TURNS_EXECUTE", 3)
    monkeypatch.setattr(local, "http_client", stub(sse(tool_call("read_file", {"path": "app.py"}))))

    items = drain(LocalBackend().run(a_request(worktree=worktree)))

    assert isinstance(items[-1], AgentFinished)
    assert items[-1].stopped_early
    assert items[-1].num_turns == 3
    assert any("turn limit" in text_at(one, "text") for one in events(items, RunEventKind.NOTICE))


def test_the_transcript_is_written_and_resumed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A local endpoint keeps no session, so this backend has to — which is
    also why deleting a worktree cannot orphan the conversation."""
    captured = Captured()
    monkeypatch.setattr(local, "http_client", stub(sse(chunk(content="first")), captured=captured))

    first = drain(LocalBackend().run(a_request()))[-1]

    assert isinstance(first, AgentFinished)
    assert first.resume_token is not None
    assert context.session_path(first.resume_token).is_file()

    monkeypatch.setattr(local, "http_client", stub(sse(chunk(content="second")), captured=captured))
    drain(LocalBackend().run(a_request(prompt="And now this", resume_token=first.resume_token)))

    resumed = captured.payloads[1]["messages"]
    # The original task is still pinned in the system message; the new message
    # arrives as a user turn after everything that was said.
    assert "Do the thing" in resumed[0]["content"]
    assert [message["content"] for message in resumed[-2:]] == ["first", "And now this"]


def test_a_transcript_that_is_gone_starts_fresh_rather_than_failing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The token is read back from the same row on every future attempt, so
    failing on it would brick the task for good — the trap the Claude adapter
    had to be taught to climb out of."""
    monkeypatch.setattr(local, "http_client", stub(sse(chunk(content="fresh"))))

    items = drain(LocalBackend().run(a_request(resume_token="nothing-here")))

    assert isinstance(items[-1], AgentFinished)
    assert items[-1].resume_token != "nothing-here"
    assert any(
        "starting fresh" in text_at(one, "text") for one in events(items, RunEventKind.NOTICE)
    )


def test_a_conversation_waits_for_what_is_typed_next(monkeypatch: pytest.MonkeyPatch) -> None:
    """A conversation waits for what is typed next."""

    async def typed() -> AsyncIterator[str]:
        yield "and what about tests?"

    captured = Captured()
    monkeypatch.setattr(
        local,
        "http_client",
        stub(sse(chunk(content="here")), sse(chunk(content="covered")), captured=captured),
    )

    outcome = drain(LocalBackend().run(a_request(phase=RunPhase.CONVERSATION, inputs=typed())))[-1]

    assert isinstance(outcome, AgentFinished)
    assert outcome.text == "covered"
    assert captured.payloads[1]["messages"][-1]["content"] == "and what about tests?"


def test_a_finished_claim_that_changed_nothing_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The run that prompted this reported finished with an empty worktree:
    Workbench noticed there were no commits and declined to push, and nothing
    declined the claim itself — the task went to done."""
    worktree = a_repository(tmp_path)
    monkeypatch.setattr(
        local,
        "http_client",
        stub(
            sse(tool_call("read_file", {"path": "app.py"}, call_id="c1")),
            sse(tool_call("report_outcome", {"outcome": "finished"}, call_id="c2")),
            sse(chunk(content="Nothing needed doing.")),
        ),
    )

    items = drain(LocalBackend().run(a_request(worktree=worktree)))
    results = events(items, RunEventKind.TOOL_RESULT)

    assert "exactly as you found it" in text_at(results[1], "text")
    assert results[1]["is_error"]


def test_a_run_that_stalled_and_then_ran_out_of_turns_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The trap in inferring `stopped_early` from what was said last: a run
    that stalled, was nudged, and then ground on to the turn limit has a
    perfectly good final message from the stall. Reporting that as a clean
    ending would hand the runner a self-reported outcome it has no reason to
    distrust — which is the one thing this flag is for."""
    worktree = a_repository(tmp_path)
    monkeypatch.setattr(local, "MAX_TURNS_EXECUTE", 4)
    monkeypatch.setattr(
        local,
        "http_client",
        stub(
            sse(chunk(content="I will get to it shortly.")),
            sse(tool_call("read_file", {"path": "app.py"})),
        ),
    )

    outcome = drain(LocalBackend().run(a_request(worktree=worktree)))[-1]

    assert isinstance(outcome, AgentFinished)
    assert outcome.stopped_early


def test_a_run_that_finished_on_its_own_is_not_stopped_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that finished on its own is not stopped early."""
    monkeypatch.setattr(local, "http_client", stub(sse(chunk(content="All done."))))

    outcome = drain(LocalBackend().run(a_request()))[-1]

    assert isinstance(outcome, AgentFinished)
    assert not outcome.stopped_early


def test_a_run_costs_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """`total_cost_usd` is read as money. A local run spends a GPU, and
    inventing a figure for that would put a number in the wrong column."""
    monkeypatch.setattr(local, "http_client", stub(sse(chunk(content="done"))))

    outcome = drain(LocalBackend().run(a_request()))[-1]

    assert isinstance(outcome, AgentFinished)
    assert outcome.total_cost_usd is None


def test_a_run_that_asked_a_question_is_not_nudged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Found on a real run: the agent asked, stopped as instructed, and the
    loop spent its next two turns telling it to carry on. A run that reported
    an outcome stopped on purpose — and after a question the thing it waits
    for is a person, not a reminder."""
    worktree = a_repository(tmp_path)
    monkeypatch.setattr(
        local,
        "http_client",
        stub(
            sse(tool_call("read_file", {"path": "app.py"}, call_id="c1")),
            sse(tool_call("ask_user", {"question": "Which shape did you want?"}, call_id="c2")),
            sse(chunk(content="Waiting to hear which you want.")),
        ),
    )
    monkeypatch.setattr(
        "httpx.post", lambda *a, **k: httpx.Response(204, request=httpx.Request("POST", "http://x"))
    )

    items = drain(LocalBackend().run(a_request(worktree=worktree)))
    notices = [text_at(one, "text") for one in events(items, RunEventKind.NOTICE)]

    assert not any("asking it to continue" in text for text in notices)
    assert isinstance(items[-1], AgentFinished)
    assert items[-1].text == "Waiting to hear which you want."
