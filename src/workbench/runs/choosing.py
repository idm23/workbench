"""Which agent works a run: a project's allowances, its login and the default."""

import logging
from dataclasses import dataclass

from sqlalchemy.orm import Session

from workbench.agents.registry import UnknownBackend, available_backends, get_backend
from workbench.config.runs import default_agent_backend
from workbench.config.service import claude_login_names
from workbench.database.models import Project
from workbench.runs.rate_limits import exhausted_windows

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Chosen:
    """Which backend a run will actually use, and why if it moved."""

    backend: str
    #: None when nothing moved. A sentence for the run's own event log when
    #: something did — because a run that quietly went somewhere else is a
    #: result someone will later try to explain from the wrong premise.
    reason: str | None = None


def agent_choice(backend: str, login: str | None) -> str:
    """How a backend and login are written in a project's allowed list.

    Parameters
    ----------
    backend : str
        The backend's name.
    login : str | None
        Which named login to use; the default one when omitted.

    Returns
    -------
    str
        The choice.
    """
    return f"{backend}:{login}" if login else backend


def agent_allowed(project: Project, backend: str, login: str | None) -> bool:
    """Whether this project lets a run use this backend as this login.

    No list means anything is allowed. Otherwise the exact pair must be listed:
    `claude` alone is the default login only, and a named login must be named.

    Parameters
    ----------
    project : Project
        The project.
    backend : str
        The backend's name.
    login : str | None
        Which named login to use; the default one when omitted.

    Returns
    -------
    bool
        Whether it does.
    """
    if not project.allowed_agents:
        return True
    return agent_choice(backend, login) in project.allowed_agents


def parse_agent_choice(choice: str) -> tuple[str, str | None]:
    """A choice as a backend and a login — the inverse of `agent_choice`.

    Parameters
    ----------
    choice : str
        The choice, as written in the allowed list.

    Returns
    -------
    tuple[str, str | None]
        The backend and the login.
    """
    backend, _, login = choice.partition(":")
    return backend, (login or None)


@dataclass(frozen=True)
class ClaudeLogin:
    """Which Claude login is a project's own: `None` is the default login."""

    name: str | None


def project_claude_login(project: Project) -> ClaudeLogin | None:
    """The Claude login a project's standing session signs in as, or None if
    the project may not use Claude at all.

    The project's `agent_backend` when it names a Claude login. Otherwise the
    default login, unless `allowed_agents` excludes it, in which case the first
    named Claude login it lists — that is how a project in an organisation
    (`Pivot-Robots/pivot`) says "the work account" today, and a session under
    any other login is one `agent_allowed` would refuse a run for.

    Parameters
    ----------
    project : Project
        The project.

    Returns
    -------
    ClaudeLogin | None
        The login, or `None`.
    """
    if project.agent_backend:
        backend, login = parse_agent_choice(project.agent_backend)
        if backend == "claude" and agent_allowed(project, backend, login):
            return ClaudeLogin(login)
    if agent_allowed(project, "claude", None):
        return ClaudeLogin(None)
    for choice in project.allowed_agents or []:
        backend, login = parse_agent_choice(choice)
        if backend == "claude":
            return ClaudeLogin(login)
    return None


def agent_choices(project: Project) -> list[str]:
    """What may be picked to start a fresh run on this project, in order.

    A restricted project offers exactly what `allowed_agents` lists — nothing
    more, since that is what `agent_allowed` will check the pick against
    anyway. An unrestricted one offers every backend this machine knows about
    at its default login, plus a named Claude login for each one signed in
    here: the same universe a run may already land on when nothing is chosen.

    Parameters
    ----------
    project : Project
        The project.

    Returns
    -------
    list[str]
        The choices.
    """
    if project.allowed_agents:
        return list(project.allowed_agents)
    return list(available_backends()) + [
        agent_choice("claude", name) for name in claude_login_names()
    ]


def agent_label(choice: str) -> str:
    """How a choice reads in a picker.

    `Claude (default login)` and `Claude [name]` for the one backend with more
    than one login on this machine; anything else shows as its own name, since
    it has no second identity to distinguish it from.

    Parameters
    ----------
    choice : str
        The choice, as written in the allowed list.

    Returns
    -------
    str
        The label.
    """
    backend, _, login = choice.partition(":")
    if backend != "claude":
        return backend
    return f"Claude [{login}]" if login else "Claude (default login)"


def choose_backend(db: Session, project: Project) -> Chosen:
    """The project's backend, or its fallback if the first has run out.

    Only for runs that start fresh. A continuation must never move: a resume
    token is opaque and means nothing to any backend but the one that issued
    it, so failing over mid-conversation would start cold in the same worktree
    and look, from outside, exactly like the agent forgetting everything.

    Conservative in both directions. With no fallback named it does nothing,
    because the backends are not interchangeable and waiting for a window is a
    perfectly reasonable thing to want. And it only moves on the backend's own
    word that a window is *rejected* — not on a utilisation figure of ours,
    which would move work on a guess.

    Parameters
    ----------
    db : Session
        The database session.
    project : Project
        The project.

    Returns
    -------
    Chosen
        The backend, and why it is not the first choice if it is not.
    """
    preferred = project.agent_backend or default_agent_backend()
    fallback = project.fallback_backend
    if not fallback or fallback == preferred:
        return Chosen(preferred)

    if isinstance(get_backend(fallback), UnknownBackend):
        logger.warning("Project %s falls back to unknown backend %r.", project.id, fallback)
        return Chosen(preferred)

    exhausted = exhausted_windows(db, preferred)
    if not exhausted:
        return Chosen(preferred)

    window = exhausted[0]
    resets = f", back in {window.resets_in}" if window.resets_in else ""

    # Only fail over to a fallback the project actually allows — otherwise a
    # window running out would move work somewhere nobody agreed to.
    if not agent_allowed(project, fallback, None):
        return Chosen(preferred)
    return Chosen(
        fallback,
        f"{preferred} has reached its {window.label} limit{resets}. Running on {fallback}.",
    )
