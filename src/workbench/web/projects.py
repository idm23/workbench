"""A project's page and its settings."""

from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from workbench.agents import available_backends
from workbench.agents.registry import can_review
from workbench.config.runs import default_agent_backend
from workbench.config.secrets import github_token
from workbench.database.models import Project, RunEvent, Task
from workbench.git.github import (
    InvalidReference,
    RepoMetadata,
    RepoNotFound,
    fetch_repo_metadata,
    parse_repo_reference,
)
from workbench.git.worktrees import Cloned, clone_project, local_checkout
from workbench.runs.active import active_run_for_project
from workbench.runs.activity import (
    activity_by_task,
    discussable_by_task,
    pr_url_by_task,
    project_activity_fingerprint,
)
from workbench.runs.chat import chat_history, failed_without_a_word
from workbench.runs.choosing import (
    agent_allowed,
    agent_choice,
    agent_choices,
    agent_label,
    parse_agent_choice,
)
from workbench.tasks import build_tree, flatten, ready_for_review, ready_to_execute
from workbench.tasks.origin import DEFAULT as DEFAULT_ORIGIN
from workbench.tasks.origin import origin_choices
from workbench.web.pages import (
    DbSession,
    project_or_404,
    redirect,
    shared_context,
    templates,
    user_or_404,
)

router = APIRouter()


@router.post("/users/{user_id}/projects")
def add_project(db: DbSession, user_id: int, reference: Annotated[str, Form()]) -> RedirectResponse:
    """Add a GitHub repository as one of a user's projects.

    Parameters
    ----------
    db : DbSession
        The database session.
    user_id : int
        The user.
    reference : Annotated[str, Form()]
        The repository, as typed.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    user = user_or_404(db, user_id)
    target = f"/users/{user.id}"

    ref = parse_repo_reference(reference)
    if isinstance(ref, InvalidReference):
        return redirect(target, error=ref.message)

    lookup = fetch_repo_metadata(ref, github_token(ref.owner))
    if isinstance(lookup, RepoNotFound):
        return redirect(target, error=lookup.message)

    # Anything short of a definitive "not found" still saves. A blank
    # description is better than refusing the add because GitHub was busy.
    metadata: RepoMetadata | None = None
    notice: str | None = None
    if isinstance(lookup, RepoMetadata):
        metadata = lookup
    else:
        notice = f"Added {ref.slug} without details. {lookup.message}"

    db.add(
        Project(
            user_id=user.id,
            owner=ref.owner,
            repo=ref.repo,
            github_url=ref.url,
            description=metadata.description if metadata else None,
            default_branch=metadata.default_branch if metadata else None,
        )
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return redirect(target, error=f"{user.name} already has {ref.slug}.")

    return redirect(target, notice=notice)


@router.get("/projects/{project_id}", response_class=HTMLResponse)
def show_project(
    request: Request,
    db: DbSession,
    project_id: int,
    error: str | None = None,
    notice: str | None = None,
) -> HTMLResponse:
    """A project's page: its task tree, its chat and its settings.

    Parameters
    ----------
    request : Request
        The page request.
    db : DbSession
        The database session.
    project_id : int
        The project.
    error : str | None, default None
        What went wrong, to show on the page.
    notice : str | None, default None
        What just happened, to show on the page.

    Returns
    -------
    HTMLResponse
        The page.
    """
    project = project_or_404(db, project_id)

    tasks = db.scalars(
        select(Task)
        .where(Task.project_id == project.id, Task.archived_at.is_(None))
        .order_by(Task.position, Task.id)
    ).all()
    archived_count = db.scalar(
        select(func.count())
        .select_from(Task)
        .where(Task.project_id == project.id, Task.archived_at.is_not(None))
    )

    nodes = flatten(build_tree(list(tasks)))
    # One query for the whole tree. Asking per node is how a page that felt
    # instant stops being one.
    activity = activity_by_task(db, project.id)
    # A finished task's pull request, if one was opened — surfaced directly on
    # the tree rather than only on the run that opened it.
    pr_urls = pr_url_by_task(db, project.id)
    # Which run each task's Discuss button would reopen. A separate question
    # from `activity`: that one is about runs worth marking, and the run worth
    # talking to is usually one that has finished, which is never marked.
    discussable = discussable_by_task(db, project.id)
    # What the page started with, so the poll script below can tell "nothing
    # has changed" from "something has" without re-rendering anything itself.
    activity_version = project_activity_fingerprint(db, project.id)
    # Derived, not stored. This database is copied between instances — staging
    # restores production's snapshot on every deploy — so a stored path would
    # arrive pointing at the other machine's disk.
    checkout = local_checkout(project.owner, project.repo)

    # What a fresh Plan/Execute may be started as, and the label each choice
    # reads as in the picker — computed once here rather than in the template,
    # so the same list a run is actually checked against (`agent_allowed`) is
    # what the page offers, and a project restricted to one login never shows
    # a choice nothing but that login would satisfy.
    choices = agent_choices(project)
    agent_options = [(choice, agent_label(choice)) for choice in choices]
    conversation = active_run_for_project(db, project.id)
    preferred_agent = agent_choice(project.agent_backend or default_agent_backend(), None)
    agent_default = preferred_agent if preferred_agent in choices else None

    shared = shared_context(db)
    return templates.TemplateResponse(
        request,
        "project_detail.html",
        {
            "rate_limits": shared.rate_limits,
            "warnings": shared.warnings,
            "project": project,
            "nodes": nodes,
            "archived_count": archived_count,
            "activity": activity,
            "pr_urls": pr_urls,
            "discussable": discussable,
            # Which agent this project's runs go to, and what else it could be.
            # Read from the registry rather than hard-coded: a machine with a
            # backend this one has never heard of should still be able to pick
            # it, and a list that drifts from what `get_backend` accepts is a
            # dropdown that offers a run which cannot start.
            "backends": available_backends(),
            "backend_default": default_agent_backend(),
            # What a fresh run on this project may be started as — see above.
            "agent_options": agent_options,
            "agent_default": agent_default,
            # Who carries out approved plans, and who rechecks finished work:
            # both empty by default, which is how every project behaved before.
            "reviewer_options": [
                (value, label)
                for value, label in agent_options
                if can_review(parse_agent_choice(value)[0])
            ],
            "execute_default": project.execute_agent if project.execute_agent in choices else None,
            "activity_version": activity_version,
            # Tasks one click away from starting or continuing execution —
            # promoted above the tree so the thing most worth doing on the
            # page is the first thing it offers, not something to scroll for.
            "ready": ready_to_execute(nodes, activity, pr_urls, checkout=bool(checkout)),
            # Tasks whose most recent run opened a pull request that's still
            # open — the complement of `ready`'s own exclusion of tasks with a
            # `pr_url`, promoted the same way for the same reason: the PR link
            # and the buttons to close the loop shouldn't be something to
            # scroll for either.
            "for_review": ready_for_review(nodes, activity, pr_urls),
            # The project's own standing conversation, if one is in flight —
            # what lets the page offer "Continue" instead of "Talk to this
            # project" without a second click to find out.
            "conversation": conversation,
            # The chat beside the tree: the thread so far, and where its live
            # stream should pick up if a session is running.
            "chat": chat_history(db, project.id),
            "chat_failed": failed_without_a_word(db, project.id),
            "chat_after": (
                db.scalar(select(func.max(RunEvent.seq)).where(RunEvent.run_id == conversation.id))
                or 0
                if conversation
                else 0
            ),
            "checkout": checkout,
            # Only worth computing for a task that would actually show the
            # picker: one with no worktree yet has nothing to choose between.
            # The option the picker preselects for a task that has never been
            # started. Passed in rather than spelled in the template, so the
            # reasoning lives beside the constant.
            "default_origin": DEFAULT_ORIGIN,
            "origin_choices": {
                task.id: origin_choices(task)
                for task in tasks
                if not task.children and task.worktree_path is None
            },
            "error": error,
            "notice": notice,
        },
    )


@router.get("/projects/{project_id}/activity-version")
def project_activity_version(db: DbSession, project_id: int) -> dict[str, str]:
    """What `project_detail.html` polls to notice the tree has gone stale.

    Cheap on purpose: two aggregate queries, no template render, no join to
    anything the page itself needs. The client only ever compares this
    against the value it started with — see `project_activity_fingerprint`
    for what actually goes into it.

    Parameters
    ----------
    db : DbSession
        The database session.
    project_id : int
        The project.

    Returns
    -------
    dict[str, str]
        The version, under `version`.
    """
    project = project_or_404(db, project_id)
    return {"version": project_activity_fingerprint(db, project.id)}


@router.post("/projects/{project_id}/backend")
def set_project_backend(
    db: DbSession,
    project_id: int,
    backend: Annotated[str, Form()] = "",
    fallback: Annotated[str, Form()] = "",
) -> RedirectResponse:
    """Choose which agent works this project's tasks.

    The schema has always said a project may override the machine's default —
    it is why `projects.agent_backend` is nullable rather than absent — and
    until now nothing could set it. So a worker node could be installed,
    registered, reachable and serving, and there was no way to send it any
    work short of editing `/etc/workbench/env` on the head and restarting.

    Empty means "whatever this machine is configured for", which is a real
    choice rather than an unset field: it follows the default if that ever
    changes, where naming a backend explicitly does not.

    Parameters
    ----------
    db : DbSession
        The database session.
    project_id : int
        The project.
    backend : Annotated[str, Form()], default ''
        The backend's name.
    fallback : Annotated[str, Form()], default ''
        The backend to use when the first has run out.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    project = project_or_404(db, project_id)
    target = f"/projects/{project.id}"

    chosen, second = backend.strip(), fallback.strip()
    for named in (chosen, second):
        if named and named not in available_backends():
            return redirect(target, error=f"There is no agent backend called {named!r}.")
    if second and second == (chosen or default_agent_backend()):
        return redirect(target, error="A backend cannot fall back to itself.")

    project.agent_backend = chosen or None
    project.fallback_backend = second or None
    db.commit()
    # Only runs started from now on. Every run records the backend that ran it,
    # so the ones already finished keep saying what actually worked them.
    settled = f"New runs will use {chosen or 'the default for this machine'}"
    return redirect(
        target, notice=f"{settled}, falling back to {second}." if second else f"{settled}."
    )


@router.post("/projects/{project_id}/setup")
def set_project_setup(
    db: DbSession,
    project_id: int,
    setup_command: Annotated[str, Form()] = "",
) -> RedirectResponse:
    """Set what runs in a task's worktree before an agent starts on it.

    `projects.setup_command` has existed since the schema did, and nothing
    could set it — so on this project an agent could never run the test suite.
    The deployed virtualenv has no test dependencies, a worktree has no
    virtualenv at all, and run 67 reported "All tests pass" over the exit
    status of a pytest that was not installed.

    Stored as typed, and run with the worktree as its working directory. Write
    it relative to that — `../../` is this instance's `data/` — rather than as
    an absolute path: staging restores production's rows on every deploy, and
    an absolute path would arrive there pointing at production.

    Parameters
    ----------
    db : DbSession
        The database session.
    project_id : int
        The project.
    setup_command : Annotated[str, Form()], default ''
        The command, or nothing for none.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    project = project_or_404(db, project_id)
    command = setup_command.strip()
    project.setup_command = command or None
    db.commit()
    notice = (
        "Every run on this project now starts by running its setup command."
        if command
        else "Runs on this project no longer run a setup command."
    )
    return redirect(f"/projects/{project.id}", notice=notice)


@router.post("/projects/{project_id}/agents")
def set_project_agents(
    db: DbSession,
    project_id: int,
    allowed_agents: Annotated[str, Form()] = "",
) -> RedirectResponse:
    """Restrict which agents may work this project, one per line.

    An entry is `backend`, meaning that backend's default login, or
    `backend:login`, a specific named one. A run is allowed only if its exact
    pair is in the list — `claude` alone does not also allow a named Claude
    login. Empty means any agent may run it, which is how every project
    behaved before this existed.

    Parameters
    ----------
    db : DbSession
        The database session.
    project_id : int
        The project.
    allowed_agents : Annotated[str, Form()], default ''
        The agents, one per line; none for no restriction.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    project = project_or_404(db, project_id)
    entries = [line.strip() for line in allowed_agents.splitlines()]
    entries = [entry for entry in entries if entry]
    project.allowed_agents = entries or None
    db.commit()
    notice = (
        f"Only these agents may now work this project: {', '.join(entries)}."
        if entries
        else "Any agent may now work this project."
    )
    return redirect(f"/projects/{project.id}", notice=notice)


@router.post("/projects/{project_id}/handoff")
def set_project_handoff(
    db: DbSession,
    project_id: int,
    execute_agent: Annotated[str, Form()] = "",
    review_agent: Annotated[str, Form()] = "",
) -> RedirectResponse:
    """Choose who carries out approved plans, and who rechecks finished work.

    Both default to empty, and empty is the off switch: the planner executes
    its own plan and nothing is reviewed, exactly as before this existed. So
    turning either off is choosing the first option in its list again.

    Checked against the project's allowed agents here, not only when a run
    starts, so a setting that could never be used is refused when it is made
    rather than discovered as a failed run later.

    Parameters
    ----------
    db : DbSession
        The database session.
    project_id : int
        The project.
    execute_agent : Annotated[str, Form()], default ''
        Who carries out approved plans.
    review_agent : Annotated[str, Form()], default ''
        Who rechecks finished work.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    project = project_or_404(db, project_id)
    target = f"/projects/{project.id}"
    executor, reviewer = execute_agent.strip(), review_agent.strip()
    for choice in (executor, reviewer):
        if not choice:
            continue
        backend, login = parse_agent_choice(choice)
        if backend not in available_backends():
            return redirect(target, error=f"There is no agent backend called {backend!r}.")
        if not agent_allowed(project, backend, login):
            return redirect(target, error=f"This project does not allow {choice}.")
    if reviewer and not can_review(parse_agent_choice(reviewer)[0]):
        return redirect(target, error=f"{reviewer} cannot review work.")

    project.execute_agent = executor or None
    project.review_agent = reviewer or None
    db.commit()
    said = [
        f"approved plans run on {agent_label(executor)}"
        if executor
        else "approved plans run on whoever planned them",
        f"finished work is rechecked by {agent_label(reviewer)} before it is published"
        if reviewer
        else "finished work is published without a review",
    ]
    return redirect(target, notice=f"{said[0].capitalize()}; {said[1]}.")


@router.post("/projects/{project_id}/clone")
def clone_repository(db: DbSession, project_id: int) -> RedirectResponse:
    """Clone the project to this machine, so tasks have somewhere to run.

    Nothing needs the clone yet — worktrees arrive with runs. It is here now
    because it is the slow, network-bound half, and finding out that a
    repository is private or misspelled is much better done from a button than
    from the first agent run.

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
    target = f"/projects/{project.id}"

    result = clone_project(project.github_url, project.owner, project.repo)
    if not isinstance(result, Cloned):
        return redirect(target, error=f"{result.message} {result.stderr}".strip())

    # Nothing to write down: the clone's location is derivable, and the next
    # page load asks the filesystem.
    return redirect(target, notice=f"Cloned to {result.path}.")


@router.get("/projects/{project_id}/archive", response_class=HTMLResponse)
def show_archive(request: Request, db: DbSession, project_id: int) -> HTMLResponse:
    """Everything archived out of this project's tree, so putting a task away
    is never the same thing as losing track of it.

    Parameters
    ----------
    request : Request
        The page request.
    db : DbSession
        The database session.
    project_id : int
        The project.

    Returns
    -------
    HTMLResponse
        The page.
    """
    project = project_or_404(db, project_id)

    tasks = db.scalars(
        select(Task)
        .where(Task.project_id == project.id, Task.archived_at.is_not(None))
        .order_by(Task.position, Task.id)
    ).all()

    shared = shared_context(db)
    return templates.TemplateResponse(
        request,
        "project_archive.html",
        {
            "rate_limits": shared.rate_limits,
            "warnings": shared.warnings,
            "project": project,
            "nodes": flatten(build_tree(list(tasks))),
            "pr_urls": pr_url_by_task(db, project.id),
        },
    )
