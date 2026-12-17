"""The tools that end a run or start one: plans, verdicts, outcomes and questions."""

from typing import Never

import httpx
import pytest

from workbench.agents.tests.tools.calling import call
from workbench.agents.tools import dispatch
from workbench.agents.toolset.records import PlanSubmitted, ToolContext, ToolResult
from workbench.database.states import RunPhase
from workbench.jsontypes import JsonObject


def test_submitting_a_plan_ends_the_planning_run(context: ToolContext) -> None:
    """Submitting a plan ends the planning run."""
    call(context, "read_file", RunPhase.PLAN, path="src/app.py")

    result = dispatch(
        RunPhase.PLAN,
        "submit_plan",
        {
            "plan": "Add the endpoint, then a test.",
            "subtasks": [{"title": "Add it", "body": "In app.py", "ready_to_execute": True}],
        },
        context,
    )

    assert isinstance(result, PlanSubmitted)
    assert result.plan == "Add the endpoint, then a test."
    assert result.subtasks[0].title == "Add it"
    assert result.subtasks[0].ready_to_execute


def test_a_malformed_subtask_is_dropped_rather_than_crashing(context: ToolContext) -> None:
    """Defensive despite the schema, for the same reason the Claude adapter
    is: a small model deviates from what it was told to send."""
    call(context, "read_file", RunPhase.PLAN, path="src/app.py")

    result = dispatch(
        RunPhase.PLAN,
        "submit_plan",
        {"plan": "Do it", "subtasks": ["not an object", {"body": "no title"}]},
        context,
    )

    assert isinstance(result, PlanSubmitted)
    assert result.subtasks == []


def test_a_verdict_before_looking_at_anything_is_refused(context: ToolContext) -> None:
    """What the first real run against a 7B did on turn one: reported
    needs_replanning — "the specification is too vague" — having read no file,
    listed no directory and run no command. That is a reflex, not a
    judgement."""
    result = call(context, "report_outcome", outcome="needs_replanning", detail="too vague")

    assert result.is_error
    assert "has not looked at anything" in result.text


def test_a_verdict_after_looking_goes_through(
    context: ToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task that genuinely cannot be done is still reportable — after one
    look. The refusal is about order, not about the answer."""
    sent: JsonObject = {}
    monkeypatch.setattr(
        httpx,
        "post",
        lambda url, json, timeout: (
            sent.update(json) or httpx.Response(204, request=httpx.Request("POST", url))
        ),
    )
    call(context, "read_file", path="src/app.py")

    result = call(context, "report_outcome", outcome="needs_replanning", detail="still vague")

    assert not result.is_error
    assert sent["outcome"] == "needs_replanning"


def test_a_plan_submitted_before_looking_at_anything_is_refused(context: ToolContext) -> None:
    """The same reflex in the other phase: a plan written from the task title
    alone is not a plan."""
    result = dispatch(RunPhase.PLAN, "submit_plan", {"plan": "Looks easy enough"}, context)

    assert isinstance(result, ToolResult)
    assert result.is_error


def test_an_empty_plan_is_refused(context: ToolContext) -> None:
    """An empty plan is refused."""
    call(context, "read_file", RunPhase.PLAN, path="src/app.py")

    result = dispatch(RunPhase.PLAN, "submit_plan", {"plan": "  "}, context)

    assert isinstance(result, ToolResult)
    assert result.is_error


def test_reporting_an_outcome_posts_to_workbenchs_own_api(
    context: ToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same endpoint the Claude backend's skill curls, so the two backends
    converge on one code path above the seam."""
    seen: JsonObject = {}

    def fake_post(url: str, json: JsonObject, timeout: float) -> httpx.Response:
        seen["url"] = url
        seen["json"] = json
        return httpx.Response(204, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    call(context, "read_file", path="src/app.py")

    result = call(context, "report_outcome", outcome="finished", detail="all done")

    assert not result.is_error
    assert seen["url"] == "http://127.0.0.1:8787/api/runs/7/outcome"
    assert seen["json"] == {"outcome": "finished", "detail": "all done"}


def test_an_unknown_outcome_is_refused_before_it_is_sent(
    context: ToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unknown outcome is refused before it is sent."""
    monkeypatch.setattr(
        httpx, "post", lambda *a, **k: pytest.fail("an invalid outcome was sent anyway")
    )

    result = call(context, "report_outcome", outcome="probably_fine")

    assert result.is_error


def test_an_unreachable_workbench_does_not_end_the_run(
    context: ToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run still has its commits and its summary. Losing an HTTP call must
    not throw those away — an unreported run is already defined as one nobody
    assumes succeeded."""

    def refuse(*args: object, **kwargs: object) -> Never:
        raise httpx.ConnectError("nothing listening")

    monkeypatch.setattr(httpx, "post", refuse)
    call(context, "read_file", path="src/app.py")

    result = call(context, "report_outcome", outcome="finished")

    assert result.is_error
    assert "do not retry more than once" in result.text


def test_asking_a_question_reports_it_as_an_outcome(
    context: ToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It rides the outcome API rather than a route of its own: a question is
    the agent saying how the run went, recorded live so it survives the
    process that asked it."""
    sent: JsonObject = {}

    def fake_post(url: str, json: JsonObject, timeout: float) -> httpx.Response:
        sent.update(url=url, **json)
        return httpx.Response(204, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    call(context, "read_file", path="src/app.py")

    result = call(context, "ask_user", question="Should this replace the old endpoint?")

    assert not result.is_error
    assert sent["outcome"] == "needs_answer"
    assert sent["detail"] == "Should this replace the old endpoint?"
    assert "Stop now" in result.text


def test_a_question_before_looking_at_anything_is_refused(
    context: ToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asking before reading is not a question, it is a reflex — and every one
    of them costs a person their attention."""
    monkeypatch.setattr(httpx, "post", lambda *a, **k: pytest.fail("it asked anyway"))

    result = call(context, "ask_user", question="What do you want?")

    assert result.is_error
    assert "has not looked at anything" in result.text


def test_an_empty_question_is_refused(
    context: ToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty question is refused."""
    monkeypatch.setattr(httpx, "post", lambda *a, **k: pytest.fail("it asked anyway"))
    call(context, "read_file", path="src/app.py")

    assert call(context, "ask_user", question="   ").is_error


def test_a_plan_run_cannot_ask(context: ToolContext) -> None:
    """It could not act on the answer if it got one: the phase is read-only,
    and the plan's job is to name the fork clearly enough that the execute run
    knows what to ask about."""
    result = dispatch(RunPhase.PLAN, "ask_user", {"question": "Which one?"}, context)

    assert isinstance(result, ToolResult)
    assert result.is_error
    assert "not available in this phase" in result.text


# --- Starting a run from a conversation ----------------------------------------


# `start_run`'s own argument is named `phase` too, the same name `call()` uses
# for which phase to dispatch *in* — so these go through `dispatch` directly
# rather than through the `call()` helper, to keep the two apart.


def test_start_run_posts_to_workbenchs_own_api(
    context: ToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`start_run` posts to Workbench's own API."""
    seen: JsonObject = {}

    def fake_post(url: str, json: JsonObject, timeout: float) -> httpx.Response:
        seen["url"] = url
        seen["json"] = json
        return httpx.Response(
            201,
            json={
                "id": 42,
                "task_id": 9,
                "phase": "plan",
                "status": "queued",
                "backend": "claude",
                "login": None,
            },
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", fake_post)

    result = dispatch(RunPhase.CONVERSATION, "start_run", {"task_id": 9, "phase": "plan"}, context)

    assert isinstance(result, ToolResult)
    assert not result.is_error
    assert seen["url"] == "http://127.0.0.1:8787/api/tasks/9/runs"
    assert seen["json"] == {"phase": "plan"}
    assert "Started run 42" in result.text


def test_start_run_forwards_an_explicit_agent_and_origin(
    context: ToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`start_run` forwards an explicit agent and origin."""
    seen: JsonObject = {}

    def fake_post(url: str, json: JsonObject, timeout: float) -> httpx.Response:
        seen["json"] = json
        return httpx.Response(
            201,
            json={
                "id": 1,
                "task_id": 9,
                "phase": "execute",
                "status": "queued",
                "backend": "local",
                "login": None,
            },
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", fake_post)

    dispatch(
        RunPhase.CONVERSATION,
        "start_run",
        {"task_id": 9, "phase": "execute", "origin": "staging", "agent": "local"},
        context,
    )

    assert seen["json"] == {"phase": "execute", "origin": "staging", "agent": "local"}


def test_start_run_rejects_a_bad_phase_before_sending_anything(
    context: ToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`start_run` rejects a bad phase before sending anything."""
    monkeypatch.setattr(httpx, "post", lambda *a, **k: pytest.fail("it asked anyway"))

    result = dispatch(
        RunPhase.CONVERSATION, "start_run", {"task_id": 9, "phase": "sideways"}, context
    )

    assert isinstance(result, ToolResult)
    assert result.is_error
    assert "'plan' or 'execute'" in result.text


def test_start_run_rejects_a_missing_task_id(
    context: ToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`start_run` rejects a missing task id."""
    monkeypatch.setattr(httpx, "post", lambda *a, **k: pytest.fail("it asked anyway"))

    result = dispatch(RunPhase.CONVERSATION, "start_run", {"phase": "plan"}, context)

    assert isinstance(result, ToolResult)
    assert result.is_error
    assert "task_id" in result.text


def test_start_run_relays_a_refusal_from_the_api(
    context: ToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The API's own reason — a parent task, the concurrency cap, an unknown
    agent — reaches the model verbatim rather than a generic failure."""

    def fake_post(url: str, json: JsonObject, timeout: float) -> httpx.Response:
        return httpx.Response(
            422,
            json={"detail": "Break this into a sub-task and run that instead."},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", fake_post)

    result = dispatch(RunPhase.CONVERSATION, "start_run", {"task_id": 9, "phase": "plan"}, context)

    assert isinstance(result, ToolResult)
    assert result.is_error
    assert "sub-task" in result.text


def test_start_run_reports_an_unreachable_workbench(
    context: ToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`start_run` reports an unreachable Workbench."""

    def refuse(*args: object, **kwargs: object) -> Never:
        raise httpx.ConnectError("nothing listening")

    monkeypatch.setattr(httpx, "post", refuse)

    result = dispatch(RunPhase.CONVERSATION, "start_run", {"task_id": 9, "phase": "plan"}, context)

    assert isinstance(result, ToolResult)
    assert result.is_error
    assert "Could not reach Workbench" in result.text


def test_start_run_is_not_available_while_executing(context: ToolContext) -> None:
    """A run that is itself carrying out work has no business starting
    another one unasked — and execute mode gets the writing tools plus
    report_outcome/ask_user, not this."""
    result = dispatch(RunPhase.EXECUTE, "start_run", {"task_id": 9, "phase": "plan"}, context)

    assert isinstance(result, ToolResult)
    assert result.is_error
    assert "not available in this phase" in result.text


def test_start_run_is_not_available_while_planning(context: ToolContext) -> None:
    """`start_run` is not available while planning."""
    result = dispatch(RunPhase.PLAN, "start_run", {"task_id": 9, "phase": "plan"}, context)

    assert isinstance(result, ToolResult)
    assert result.is_error
    assert "not available in this phase" in result.text
