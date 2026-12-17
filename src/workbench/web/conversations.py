"""Talking to a project's agent outside any task."""

from typing import Annotated

from fastapi import APIRouter, Form, Request, status
from fastapi.responses import JSONResponse, RedirectResponse

from workbench.database.models import Run
from workbench.database.states import RunEventKind
from workbench.runs.active import active_run_for_project
from workbench.runs.lifecycle import start_conversation
from workbench.runs.store import append_event, append_input
from workbench.web.pages import DbSession, project_or_404, redirect

router = APIRouter()


@router.post("/projects/{project_id}/conversation")
def start_project_conversation(db: DbSession, project_id: int) -> RedirectResponse:
    """Talk directly to a project, not any one task within it.

    Redirects into an already-running conversation rather than starting a
    second one — this is what makes clicking the project resume the standing
    conversation instead of duplicating it.

    Parameters
    ----------
    db : DbSession
        The database session.
    project_id : int
        The project.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    project = project_or_404(db, project_id)

    existing = active_run_for_project(db, project.id)
    if existing is not None:
        return redirect(f"/runs/{existing.id}")

    result = start_conversation(db, project)
    if isinstance(result, Run):
        return redirect(f"/runs/{result.id}")
    return redirect(f"/projects/{project.id}", error=result.message)


@router.post("/projects/{project_id}/chat", response_model=None)
def send_to_project_chat(
    request: Request, db: DbSession, project_id: int, message: Annotated[str, Form()]
) -> JSONResponse | RedirectResponse:
    """Say something in the chat beside the task tree.

    Typed into the project's conversation if one is running, and otherwise
    the opening of a new one that resumes the same session. So the chat is
    always there to type into, and an agent is only running while it has
    something to answer.

    Answers the page's script in JSON with the run to stream, and anything
    else with the usual redirect, so the form still works without script.

    Parameters
    ----------
    request : Request
        The page request.
    db : DbSession
        The database session.
    project_id : int
        The project.
    message : Annotated[str, Form()]
        What was typed.

    Returns
    -------
    JSONResponse | RedirectResponse
        A redirect back to the page.
    """
    project = project_or_404(db, project_id)
    wants_json = "application/json" in request.headers.get("accept", "")

    def answer(run: Run | None, error: str | None = None) -> JSONResponse | RedirectResponse:
        if wants_json:
            code = status.HTTP_200_OK if error is None else status.HTTP_409_CONFLICT
            return JSONResponse({"run": run.id if run else None, "error": error}, code)
        return redirect(f"/projects/{project.id}", error=error)

    cleaned = message.strip()
    if not cleaned:
        return answer(None, "Type something first.")

    run = active_run_for_project(db, project.id)
    if run is None:
        result = start_conversation(db, project, seed_message=cleaned)
        if not isinstance(result, Run):
            return answer(None, result.message)
        return answer(result)

    append_input(db, run.id, cleaned)
    append_event(db, run.id, RunEventKind.INPUT, {"text": cleaned})
    return answer(run)
