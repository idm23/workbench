"""A run's page, and what a person can do to a run."""

from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from sqlalchemy.orm import Session

from workbench.agents.prompts import (
    APPROVED_PLAN_HEADER,
    CHECK_CI_SHORTCUT,
    REVIEW_FEEDBACK_HEADER,
    SPLIT_SHORTCUT,
)
from workbench.database.models import Run, Task
from workbench.database.states import RunEventKind, RunPhase, RunStatus
from workbench.jsontypes import json_list, json_object, json_str
from workbench.runs.active import NotCancellable, cancel_run
from workbench.runs.choosing import parse_agent_choice
from workbench.runs.lifecycle import continue_run, start_run
from workbench.runs.store import append_event, append_input, finish_run
from workbench.runs.stream import fetch_events, parse_last_event_id, stream
from workbench.tasks import create_subtask
from workbench.web.pages import DbSession, redirect, shared_context, templates

router = APIRouter()


#: A run with more events than this is read in pages by the stream rather
#: than rendered in one response. A long agent run is thousands of rows.
MAX_RENDERED_EVENTS = 500


def _review_awaiting_a_person(db: Session, run_id: int) -> tuple[Run, Task] | str:
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No run with id {run_id}.")
    if (
        run.task is None
        or run.phase is not RunPhase.REVIEW
        or run.status is not RunStatus.AWAITING_REVIEW
    ):
        return f"Run {run_id} is not a review waiting on a decision."
    return run, run.task


@router.post("/runs/{run_id}/send-back")
def send_back_after_review(db: DbSession, run_id: int) -> RedirectResponse:
    """Hand a review's findings to an executor, on top of the work so far.

    The executor is the project's `execute_agent` when it has one, otherwise
    whoever did the work being reviewed. Its prompt carries the findings,
    because nothing else would: the reviewer's session is not the executor's.
    The review is marked done once its findings are handed on, so the buttons
    go with it — the lesson of #50.

    Parameters
    ----------
    db : DbSession
        The database session.
    run_id : int
        The run.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    found = _review_awaiting_a_person(db, run_id)
    if isinstance(found, str):
        raise HTTPException(status.HTTP_409_CONFLICT, found)
    review, task = found
    target = f"/projects/{task.project_id}"
    if task.project.execute_agent:
        backend, login = parse_agent_choice(task.project.execute_agent)
    else:
        work = next((r for r in reversed(task.runs) if r.phase is RunPhase.EXECUTE), None)
        backend, login = (work.backend, work.login) if work else (None, None)
    seed = f"{REVIEW_FEEDBACK_HEADER}\n\n{review.summary or ''}".strip()
    finish_run(db, review, RunStatus.SUCCEEDED)
    result = start_run(db, task, RunPhase.EXECUTE, backend=backend, login=login, seed_message=seed)
    if isinstance(result, Run):
        return redirect(target, notice=f"Sent back: run {result.id} is addressing the review.")
    return redirect(target, error=result.message)


@router.post("/runs/{run_id}/publish")
def publish_over_review(db: DbSession, run_id: int) -> RedirectResponse:
    """Publish work its review did not approve, because a person decided to.

    The pull request says so in its body. Runs in the request, like Sync does:
    a push and one API call, and the person pressing it is waiting to see the
    link.

    Parameters
    ----------
    db : DbSession
        The database session.
    run_id : int
        The run.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    from workbench.runs.publishing import publish_despite_review

    found = _review_awaiting_a_person(db, run_id)
    if isinstance(found, str):
        raise HTTPException(status.HTTP_409_CONFLICT, found)
    review, task = found
    target = f"/projects/{task.project_id}"
    url = publish_despite_review(db, review)
    if url:
        return redirect(target, notice=f"Published over the review: {url}")
    return redirect(target, error="Nothing was published — the review run's log says why.")


@router.post("/runs/{run_id}/approve")
def approve_plan(db: DbSession, run_id: int) -> RedirectResponse:
    """Act on a reviewed plan: create what it proposed, or carry it out.

    The one button a plan run's `awaiting_review` state has been missing —
    without it, approving a plan and starting the execute phase was never
    actually reachable from the page. What it does depends on what the plan
    itself decided: a decomposition creates the subtasks it proposed, and
    nothing else — either happens once you have a chance to see it, the
    same "look before it runs" a plan run's whole existence is for.

    Parameters
    ----------
    db : DbSession
        The database session.
    run_id : int
        The run.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No run with id {run_id}.")

    task = run.task
    if task is None:
        # A plan run always belongs to a task — only a conversation does
        # not, and a conversation is never phase PLAN — but this is the
        # data this route needs, so ask for it explicitly rather than
        # crash on the assumption.
        target = f"/projects/{run.project_id}" if run.project_id else "/"
        return redirect(target, error=f"Run {run_id} has no plan awaiting approval.")
    target = f"/projects/{task.project_id}"

    if run.phase is not RunPhase.PLAN or run.status is not RunStatus.AWAITING_REVIEW:
        return redirect(target, error=f"Run {run_id} has no plan awaiting approval.")

    subtasks = json_object(run.proposed_subtasks).get("subtasks")
    proposed = [json_object(subtask) for subtask in json_list(subtasks)]
    if proposed:
        for subtask in proposed:
            create_subtask(
                db,
                task,
                title=json_str(subtask.get("title")),
                body=json_str(subtask.get("body")) or None,
                ready_to_execute=bool(subtask.get("ready_to_execute")),
            )
        finish_run(db, run, RunStatus.SUCCEEDED)
        return redirect(target, notice=f"Created {len(proposed)} subtask(s) from the plan.")

    # The plan's own backend and login, not the project's current default:
    # approving it starts execution in the same worktree the plan ran in, and
    # on a restricted project the default may not even be one it allows —
    # unless the project hands execution to someone else ("plan with Claude,
    # execute with local"). That agent cannot resume the planner's session, so
    # the approved plan travels in its prompt instead.
    if task.project.execute_agent:
        backend, login = parse_agent_choice(task.project.execute_agent)
        seed = f"{APPROVED_PLAN_HEADER}\n\n{run.plan}" if run.plan else None
    else:
        backend, login, seed = run.backend, run.login, None
    result = start_run(db, task, RunPhase.EXECUTE, backend=backend, login=login, seed_message=seed)
    if isinstance(result, Run):
        return redirect(target, notice=f"Run {result.id} started (execute).")
    return redirect(target, error=result.message)


#: Canned shortcuts a person can pick instead of typing something, keyed by
#: the value their button submits. The actual wording lives in
#: `agents.prompts` — the one place prompt text belongs — so this is only a
#: lookup from a form value to it.
_CONTINUE_SHORTCUTS = {"split": SPLIT_SHORTCUT, "check_ci": CHECK_CI_SHORTCUT}


@router.post("/runs/{run_id}/continue")
def continue_finished_run(
    db: DbSession,
    run_id: int,
    message: Annotated[str, Form()] = "",
    shortcut: Annotated[str, Form()] = "",
) -> RedirectResponse:
    """Reopen a finished run as a conversation.

    A plan or execute run ends the moment the agent is done rather than
    waiting five minutes on the chance somebody types — so this is how a
    dialog gets started, deliberately, when one is actually wanted.

    `message` and `shortcut` are both optional, and both seed the same way:
    typed feedback takes priority when both are somehow present, a canned
    shortcut is next, and a bare click — today's only path — falls back to
    `continue_run`'s own generic check-in prompt.

    Redirects to the *new* run, because that is where the conversation is.
    The old one keeps its own page and its own record.

    Parameters
    ----------
    db : DbSession
        The database session.
    run_id : int
        The run.
    message : Annotated[str, Form()], default ''
        What was typed.
    shortcut : Annotated[str, Form()], default ''
        The button that was pressed instead of typing, if one was.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    source = db.get(Run, run_id)
    if source is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No run with id {run_id}.")

    target = f"/runs/{run_id}"
    seed = message.strip() or _CONTINUE_SHORTCUTS.get(shortcut) or None
    result = continue_run(db, source, message=seed)
    if isinstance(result, Run):
        return redirect(f"/runs/{result.id}")
    # Every refusal — the cap, a run already in flight on this task, a run
    # that left no session — is an ordinary answer to a button press, and
    # says so where the button was.
    return redirect(target, error=result.message)


@router.post("/runs/{run_id}/cancel")
def cancel_task_run(db: DbSession, run_id: int) -> RedirectResponse:
    """Stop a run.

    Parameters
    ----------
    db : DbSession
        The database session.
    run_id : int
        The run.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No run with id {run_id}.")

    target = f"/projects/{run.task.project_id if run.task else run.project_id}"
    result = cancel_run(db, run)
    if isinstance(result, NotCancellable):
        return redirect(target, error=result.message)
    return redirect(target, notice=f"Run {run_id} asked to stop.")


@router.post("/runs/{run_id}/message")
def send_run_message(db: DbSession, run_id: int, body: Annotated[str, Form()]) -> RedirectResponse:
    """Type something into a run that is still going.

    Written to two places: `run_inputs`, which is all the runner itself ever
    reads (polled the same way `stream.py` already polls `run_events`), and
    immediately as a `run_events` row too, so it shows up on this page and in
    the live stream the instant it's sent rather than only once the runner
    notices it.

    Parameters
    ----------
    db : DbSession
        The database session.
    run_id : int
        The run.
    body : Annotated[str, Form()]
        What was typed.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No run with id {run_id}.")

    target = f"/runs/{run_id}"
    cleaned = body.strip()
    if not cleaned:
        return redirect(target, error="Type something first.")
    if run.status is not RunStatus.RUNNING:
        return redirect(target, error="This run is not active.")

    append_input(db, run.id, cleaned)
    append_event(db, run.id, RunEventKind.INPUT, {"text": cleaned})
    return redirect(target)


@router.get("/runs/{run_id}", response_class=HTMLResponse)
def show_run(
    request: Request,
    db: DbSession,
    run_id: int,
    error: str | None = None,
    notice: str | None = None,
) -> HTMLResponse:
    """One run, with everything it has said so far.

    Rendered server-side rather than left to the stream to fill in. A run read
    back a week later has no stream to open, and a page that is blank until
    JavaScript connects is a page that is blank when JavaScript fails.

    Parameters
    ----------
    request : Request
        The page request.
    db : DbSession
        The database session.
    run_id : int
        The run.
    error : str | None, default None
        What went wrong, to show on the page.
    notice : str | None, default None
        What just happened, to show on the page.

    Returns
    -------
    HTMLResponse
        The page.
    """
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No run with id {run_id}.")

    events = fetch_events(db, run_id, after_seq=0, limit=MAX_RENDERED_EVENTS)
    shared = shared_context(db)
    return templates.TemplateResponse(
        request,
        "run_detail.html",
        {
            "rate_limits": shared.rate_limits,
            "warnings": shared.warnings,
            "run": run,
            "task": run.task,
            "project": run.task.project if run.task else run.project,
            "events": events,
            # Where the browser should resume from, so the stream continues the
            # page rather than repeating it.
            "last_seq": events[-1].seq if events else 0,
            "live": not run.status.is_terminal,
            "error": error,
            "notice": notice,
        },
    )


@router.get("/runs/{run_id}/events")
async def stream_run_events(request: Request, run_id: int) -> StreamingResponse:
    """The run's event log, as server-sent events.

    The app's one `async def` route, which is why every database read inside it
    goes through `asyncio.to_thread`: the events being streamed are written by
    a different process, so there is nothing to await on but the table.

    Resumable by construction. A browser reconnecting sends `Last-Event-ID`,
    which is the sequence number it last saw, and gets everything after it —
    so a phone that slept through half a run misses nothing.

    Parameters
    ----------
    request : Request
        The page request.
    run_id : int
        The run.

    Returns
    -------
    StreamingResponse
        The stream.
    """
    resume = request.query_params.get("after") or request.headers.get("last-event-id")

    return StreamingResponse(
        stream(run_id, parse_last_event_id(resume)),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # Tells a buffering reverse proxy not to. Without it the whole
            # point of streaming is lost to a proxy waiting for a full
            # response before sending anything.
            "X-Accel-Buffering": "no",
        },
    )
