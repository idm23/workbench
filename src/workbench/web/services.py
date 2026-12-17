"""What this machine is running, and the buttons that start a node's stream."""

from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from workbench.config.runs import systemd_available
from workbench.database.models import Node
from workbench.nodes import is_screen, play_on, stop_on
from workbench.services import active_shells, running_services
from workbench.web.pages import DbSession, redirect, shared_context, templates

router = APIRouter()


@router.get("/services", response_class=HTMLResponse)
def show_services(
    request: Request,
    db: DbSession,
    error: str | None = None,
    notice: str | None = None,
) -> HTMLResponse:
    """What this instance of Workbench is actually running right now.

    Scoped to this instance on purpose — production and staging share a
    machine, and `running_services` reads through the same instance-scoped
    unit names the installer itself writes, so a page opened on one never
    lists the other's units.

    Parameters
    ----------
    request : Request
        The page request.
    db : DbSession
        The database session.
    error : str | None, default None
        What went wrong, to show on the page.
    notice : str | None, default None
        What just happened, to show on the page.

    Returns
    -------
    HTMLResponse
        The page.
    """
    shared = shared_context(db)
    return templates.TemplateResponse(
        request,
        "services.html",
        {
            "rate_limits": shared.rate_limits,
            "warnings": shared.warnings,
            "services": running_services(db),
            "shells": active_shells(db),
            "systemd_available": systemd_available(),
            "error": error,
            "notice": notice,
        },
    )


@router.post("/nodes/{node_id}/stream")
def press_stream(db: DbSession, node_id: int, action: Annotated[str, Form()]) -> RedirectResponse:
    """The Play and Stop buttons on a client node's row.

    Synchronous on purpose: starting Steam takes a few seconds, and a person
    who pressed Play wants to be told whether it worked rather than sent back
    to a page that cannot know yet.

    Parameters
    ----------
    db : DbSession
        The database session.
    node_id : int
        The client node.
    action : Annotated[str, Form()]
        Which button it was.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    node = db.get(Node, node_id)
    if node is None or not is_screen(node):
        raise HTTPException(status_code=404, detail="No such screen.")
    if action == "start":
        problems = play_on(db, node)
        done = f"Playing on {node.name}."
    elif action == "stop":
        problems = stop_on(node)
        done = f"Stopped the stream on {node.name}."
    else:
        raise HTTPException(status_code=400, detail="Unknown action.")
    if problems:
        return redirect("/", error=" ".join(problems))
    return redirect("/", notice=done)
