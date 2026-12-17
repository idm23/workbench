"""What every page shares: the templates, the panels, and how a form sends someone back."""

from dataclasses import dataclass
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode

from fastapi import Depends, HTTPException, status
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from workbench.database.db import get_db
from workbench.database.models import Project, Task, User
from workbench.health.page import PageWarning, page_warnings
from workbench.rendering import render_markdown
from workbench.runs.rate_limits import RateLimitReading, latest_readings

templates = Jinja2Templates(directory=Path(__file__).parent.parent / "templates")
# A plan, a summary, and a run's own `text`/`thinking` events are Markdown —
# see rendering.py for why — so templates reach for `| markdown` wherever
# they show one of those *in full*. Never applied to a character-truncated
# preview; see that module's docstring for why not.
templates.env.filters["markdown"] = render_markdown
DbSession = Annotated[Session, Depends(get_db)]


@dataclass(frozen=True)
class PageContext:
    """What every page's template is given, whatever else it shows."""

    rate_limits: list[RateLimitReading]
    warnings: tuple[PageWarning, ...]


def shared_context(db: Session) -> PageContext:
    """Context every page gets.

    The rate-limit panel is on every page rather than on a run's own because
    the window it describes belongs to the account, not to a run — it is spent
    by whatever else uses the same subscription, and the moment it is worth
    reading is before starting something, which is any page at all.

    Setup warnings are here for a stronger version of the same reason. The
    install says them once, into a terminal nobody re-reads, and the state they
    describe changes long afterwards. A tree offering to start an agent that
    cannot authenticate is misleading on every page it appears on.

    There is deliberately no way for a page to switch either of them off. A
    warning some page could suppress is one you cannot trust the absence of.

    Parameters
    ----------
    db : Session
        The database session.

    Returns
    -------
    PageContext
        The context.
    """
    return PageContext(rate_limits=latest_readings(db), warnings=page_warnings())


def redirect(path: str, **messages: str | None) -> RedirectResponse:
    """Send the browser back to a page, with something to say there.

    Parameters
    ----------
    path : str
        The page.
    **messages : str | None
        What to show, by name; empty ones are dropped.

    Returns
    -------
    RedirectResponse
        The redirect.
    """
    query = urlencode({key: value for key, value in messages.items() if value})
    target = f"{path}?{query}" if query else path
    # 303 so the browser follows up with a GET and a refresh does not re-post.
    return RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)


def user_or_404(db: Session, user_id: int) -> User:
    """A user, or a 404 if there is none.

    Parameters
    ----------
    db : Session
        The database session.
    user_id : int
        The user.

    Returns
    -------
    User
        The user.

    Raises
    ------
    HTTPException
        If there is no such user.
    """
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No user with id {user_id}.")
    return user


def project_or_404(db: Session, project_id: int) -> Project:
    """A project, or a 404 if there is none.

    Parameters
    ----------
    db : Session
        The database session.
    project_id : int
        The project.

    Returns
    -------
    Project
        The project.

    Raises
    ------
    HTTPException
        If there is no such project.
    """
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No project with id {project_id}.")
    return project


def task_or_404(db: Session, task_id: int) -> Task:
    """A task, or a 404 if there is none.

    Parameters
    ----------
    db : Session
        The database session.
    task_id : int
        The task.

    Returns
    -------
    Task
        The task.

    Raises
    ------
    HTTPException
        If there is no such task.
    """
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No task with id {task_id}.")
    return task
