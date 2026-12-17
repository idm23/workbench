"""The tools that end or extend a run: asking, reporting, planning and starting another."""

import logging
import subprocess

import httpx

from workbench.agents.protocol import SubtaskProposal
from workbench.agents.toolset.records import (
    PlanSubmitted,
    ToolContext,
    ToolOutcome,
    ToolResult,
    integer,
)
from workbench.jsontypes import JsonObject

logger = logging.getLogger(__name__)


#: How long the outcome report may take. Local, unauthenticated, and on the
#: happy path a few milliseconds.
OUTCOME_TIMEOUT_SECONDS = 10
#: How long starting a run may take. The endpoint only writes a row and
#: hands off to an executor, so this is generous rather than tuned.
START_RUN_TIMEOUT_SECONDS = 10


def _git(context: ToolContext, *args: str) -> str | None:
    """One read-only git command in the worktree, or None if it could not run."""
    try:
        done = subprocess.run(
            ["git", *args],
            cwd=context.worktree,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def nothing_happened(context: ToolContext) -> bool:
    """Whether this run has left the worktree exactly as it found it.

    Both halves matter. A commit moves HEAD; work in progress shows in
    `status`. Only when neither has changed is "finished" a claim about
    nothing, and only then is it worth refusing.

    Answers False whenever it cannot tell. A tool that blocks an outcome on a
    git command that did not run would turn a broken probe into a run that can
    never report anything.

    Parameters
    ----------
    context : ToolContext
        The run the tool is called from.

    Returns
    -------
    bool
        Whether it has.
    """
    if context.head_at_start is None:
        return False
    head = _git(context, "rev-parse", "HEAD")
    if head is None or head != context.head_at_start:
        return False
    return _git(context, "status", "--porcelain") == ""


def uncommitted_work(context: ToolContext) -> bool:
    """Whether the worktree holds changes nobody has committed yet.

    False when it cannot tell, for the same reason as `nothing_happened`: a
    probe that failed must not be what keeps a run from ending.

    Parameters
    ----------
    context : ToolContext
        The run the tool is called from.

    Returns
    -------
    bool
        Whether it does.
    """
    status = _git(context, "status", "--porcelain")
    return bool(status)


def _nothing_looked_at(context: ToolContext, tool: str) -> ToolResult | None:
    """Refuse a verdict from a run that has not looked at anything yet.

    The first real run against a 7B ended on turn one: it reported
    `needs_replanning` — "the specification is too vague" — having read no
    file, listed no directory, and run no command. That is not a judgement, it
    is a reflex, and the run recorded it as an outcome.

    So the two tools that end a run refuse to be the first thing it does. The
    message says what to do instead, which is what a small model needs; a task
    that genuinely cannot be done can still be reported after one look.
    """
    if context.used - {tool}:
        return None
    return ToolResult(
        "Not yet — this run has not looked at anything. Read the files the task "
        "mentions first, then decide. If it still cannot be done, call this again "
        "and say what you found.",
        is_error=True,
    )


def ask_user(context: ToolContext, args: JsonObject) -> ToolOutcome:
    """Ask the person a question, and end the run waiting for the answer.

    Reported through the same endpoint as any other outcome, because that is
    what it is: the agent saying how the run went. Recorded live, so the
    question survives the process that asked it.

    The refusal below is the same one `report_outcome` gets, and matters more
    here: a question asked before reading anything is not a question, it is a
    reflex, and every one of them costs a person their attention.

    Parameters
    ----------
    context : ToolContext
        The run the tool is called from.
    args : JsonObject
        The arguments the model gave.

    Returns
    -------
    ToolOutcome
        What to tell the model, or how the run ends.
    """
    if (refusal := _nothing_looked_at(context, "ask_user")) is not None:
        return refusal

    question = str(args.get("question") or "").strip()
    if not question:
        return ToolResult("`question` must not be empty.", is_error=True)

    result = _report(context, {"outcome": "needs_answer", "detail": question})
    if result.is_error:
        return result
    return ToolResult(
        "Asked. Stop now: say briefly what you were doing and what you need to "
        "know, and make no further tool calls. The run ends here and resumes "
        "with the answer."
    )


def report_outcome(context: ToolContext, args: JsonObject) -> ToolOutcome:
    """Tell Workbench how the task went, through its own API.

    The same endpoint the Claude backend's skill curls, called the same way,
    so the two backends converge on one code path above the seam rather than
    on two ways of recording the same decision.

    A failure to reach it is reported to the model and nothing more. The run
    still has its work and its summary, and an unreported run is already
    defined as "not assumed to have succeeded" — turning a lost HTTP call into
    a failed run would throw away the commits with it.

    Parameters
    ----------
    context : ToolContext
        The run the tool is called from.
    args : JsonObject
        The arguments the model gave.

    Returns
    -------
    ToolOutcome
        What to tell the model, or how the run ends.
    """
    if (refusal := _nothing_looked_at(context, "report_outcome")) is not None:
        return refusal

    outcome = str(args.get("outcome") or "").strip()
    if outcome not in {"finished", "failed", "needs_replanning"}:
        return ToolResult(
            "`outcome` must be one of finished, failed, needs_replanning.", is_error=True
        )

    if outcome == "finished" and nothing_happened(context):
        # Observed on the second real run: a batch of tool calls composed
        # before any of them had run, an edit that failed because the file had
        # not been read yet, a commit with nothing staged — and then
        # `finished`, which marked the task done. Workbench noticed there were
        # no commits and declined to push; nothing declined the claim itself.
        return ToolResult(
            "The worktree is exactly as you found it: nothing committed, nothing "
            "changed. Do the work first, or report failed or needs_replanning and "
            "say what stopped you.",
            is_error=True,
        )
    return _report(context, {"outcome": outcome, "detail": str(args.get("detail") or "") or None})


def _report(context: ToolContext, payload: JsonObject) -> ToolResult:
    """POST one outcome to Workbench's own API. Shared by both tools that
    report one, so there is a single place that knows the route and a single
    behaviour when it cannot be reached."""
    try:
        response = httpx.post(
            f"{context.api_base}/api/runs/{context.run_id}/outcome",
            json=payload,
            timeout=OUTCOME_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        logger.warning("Could not report outcome for run %s: %s", context.run_id, exc)
        return ToolResult(
            f"Workbench did not accept the outcome ({exc}). Carry on and say so in "
            "your summary; do not retry more than once.",
            is_error=True,
        )
    return ToolResult(f"Recorded outcome: {payload['outcome']}.")


def start_run(context: ToolContext, args: JsonObject) -> ToolOutcome:
    """Press Plan or Execute on a task, through the same API the task tree's
    own buttons post to.

    Only ever call this when the person in *this* conversation has just
    asked for it, for *this* task — never as a batch decision to work
    through several tasks unattended. That bound lives in the tool's own
    description, which is what the model actually reads; it is restated here
    because the consequence of ignoring it (a concurrency slot spent, maybe
    a pull request opened) is real enough to say twice.

    Reached through Workbench's own JSON API rather than by importing
    `runs.lifecycle` directly, for the same reason `_report` is: this module
    runs in the runner's process, and the API is the one seam already proven
    to carry a decision like this one durably across a crash.

    Parameters
    ----------
    context : ToolContext
        The run the tool is called from.
    args : JsonObject
        The arguments the model gave.

    Returns
    -------
    ToolOutcome
        What to tell the model, or how the run ends.
    """
    raw_task_id = args.get("task_id")
    if raw_task_id is None:
        return ToolResult("`task_id` must be the task's id, a number.", is_error=True)
    try:
        task_id = integer(raw_task_id)
    except TypeError, ValueError:
        return ToolResult("`task_id` must be the task's id, a number.", is_error=True)

    phase = str(args.get("phase") or "").strip()
    if phase not in ("plan", "execute"):
        return ToolResult("`phase` must be 'plan' or 'execute'.", is_error=True)

    payload: JsonObject = {"phase": phase}
    if origin := args.get("origin"):
        payload["origin"] = str(origin)
    if agent := args.get("agent"):
        payload["agent"] = str(agent)

    try:
        response = httpx.post(
            f"{context.api_base}/api/tasks/{task_id}/runs",
            json=payload,
            timeout=START_RUN_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        return ToolResult(f"Could not reach Workbench to start the run: {exc}", is_error=True)

    if response.status_code >= 400:
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = None
        return ToolResult(
            str(detail or f"Could not start the run ({response.status_code})."), is_error=True
        )

    started = response.json()
    return ToolResult(
        f"Started run {started['id']} ({started['phase']}) on task {task_id}; "
        f"status {started['status']}. It runs on its own; nothing here will show "
        "what it reports — check back by reading the task later if asked."
    )


def submit_plan(context: ToolContext, args: JsonObject) -> ToolOutcome:
    """Take the model's plan, and end the planning run with it.

    Parameters
    ----------
    context : ToolContext
        The run the tool is called from.
    args : JsonObject
        The arguments the model gave.

    Returns
    -------
    ToolOutcome
        What to tell the model, or how the run ends.
    """
    if (refusal := _nothing_looked_at(context, "submit_plan")) is not None:
        return refusal

    plan = str(args.get("plan") or "").strip()
    if not plan:
        return ToolResult("`plan` must not be empty.", is_error=True)

    raw = args.get("subtasks")
    proposals: list[SubtaskProposal] = []
    # Defensive despite the schema, for the same reason the Claude adapter is:
    # a model can deviate from what it was told to send, and a small one will.
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or not str(item.get("title") or "").strip():
            continue
        proposals.append(
            SubtaskProposal(
                title=str(item["title"]).strip(),
                body=str(item.get("body") or "").strip(),
                ready_to_execute=bool(item.get("ready_to_execute", False)),
            )
        )
    return PlanSubmitted(plan=plan, subtasks=proposals)
