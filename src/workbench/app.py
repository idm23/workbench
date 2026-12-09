"""The web application: users, their projects, and the forms to add both.

Route handlers are sync `def` rather than `async def` deliberately. FastAPI runs
sync handlers in a threadpool, so the blocking SQLAlchemy and httpx calls here
cannot stall the event loop. When streaming agent output arrives it will be one
`async def` endpoint reading a durable log, not a rewrite of these.

Messages are passed between requests as query parameters rather than flash
state, which keeps the app free of session middleware and a signing secret.
"""

import socket
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, Form, HTTPException, Request, status
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from workbench.agents import available_backends
from workbench.agents.prompts import (
    APPROVED_PLAN_HEADER,
    CHECK_CI_SHORTCUT,
    REVIEW_FEEDBACK_HEADER,
    SPLIT_SHORTCUT,
)
from workbench.agents.registry import can_review
from workbench.api import router as api_router
from workbench.config import (
    default_agent_backend,
    github_token,
    instance,
    systemd_available,
    vapid_public_key,
)
from workbench.database.db import get_db
from workbench.database.models import (
    DeviceSubscription,
    Node,
    Project,
    Run,
    RunEvent,
    RunEventKind,
    RunPhase,
    RunStatus,
    Task,
    TaskStatus,
    User,
)
from workbench.doctor import PageWarning, page_warnings
from workbench.git.github import (
    InvalidReference,
    RepoMetadata,
    RepoNotFound,
    fetch_repo_metadata,
    parse_repo_reference,
)
from workbench.git.revision import head_revision
from workbench.git.worktrees import (
    Cloned,
    Discarded,
    NothingToDiscard,
    Synced,
    SyncRefused,
    clone_project,
    discard_changes,
    local_checkout,
    sync_worktree,
)
from workbench.jsontypes import json_list, json_object, json_str
from workbench.nodes import is_screen, known_nodes, play_on, stop_on, streaming_states
from workbench.notifications import devices_for, forget, send_test, set_enabled, subscribe
from workbench.rendering import render_markdown
from workbench.runs.activity import (
    activity_by_task,
    discussable_by_task,
    pr_url_by_task,
    project_activity_fingerprint,
)
from workbench.runs.chat import chat_history, failed_without_a_word
from workbench.runs.lifecycle import (
    NotCancellable,
    active_run_for_project,
    active_run_for_task,
    agent_allowed,
    agent_choice,
    agent_choices,
    agent_label,
    cancel_run,
    continue_run,
    parse_agent_choice,
    request_run,
    start_conversation,
    start_run,
)
from workbench.runs.rate_limits import RateLimitReading, latest_readings
from workbench.runs.store import append_event, append_input, finish_run
from workbench.runs.stream import fetch_events, parse_last_event_id, stream
from workbench.services import active_shells, running_services
from workbench.tasks import (
    WrongProject,
    archive_task,
    build_tree,
    create_subtask,
    create_task,
    flatten,
    ready_for_review,
    ready_to_execute,
    set_status,
    unarchive_task,
)
from workbench.tasks import (
    delete_task as delete_task_and_children,
)
from workbench.tasks.origin import DEFAULT as DEFAULT_ORIGIN
from workbench.tasks.origin import origin_branch_for, origin_choices

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
# A plan, a summary, and a run's own `text`/`thinking` events are Markdown —
# see rendering.py for why — so templates reach for `| markdown` wherever
# they show one of those *in full*. Never applied to a character-truncated
# preview; see that module's docstring for why not.
templates.env.filters["markdown"] = render_markdown

app = FastAPI(title="Workbench")

# Mounted rather than defined here: the JSON routes are a second face on the
# same operations, not a second implementation of them.
app.include_router(api_router)

# The site icon (favicons, apple-touch-icon, manifest icons) and its
# manifest — everything else is inline in base.html, so this is the app's
# only static asset directory. Read straight from the checkout via
# `__file__`, same as `templates` above, so it works under the editable
# install `uv sync` produces without any packaging step.
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")


#: A run with more events than this is read in pages by the stream rather
#: than rendered in one response. A long agent run is thousands of rows.
MAX_RENDERED_EVENTS = 500


DbSession = Annotated[Session, Depends(get_db)]


@dataclass(frozen=True)
class PageContext:
    """What every page's template is given, whatever else it shows."""

    rate_limits: list[RateLimitReading]
    warnings: tuple[PageWarning, ...]


def _shared(db: Session) -> PageContext:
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
    """
    return PageContext(rate_limits=latest_readings(db), warnings=page_warnings())


def _redirect(path: str, **messages: str | None) -> RedirectResponse:
    query = urlencode({key: value for key, value in messages.items() if value})
    target = f"{path}?{query}" if query else path
    # 303 so the browser follows up with a GET and a refresh does not re-post.
    return RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)


def _get_user_or_404(db: Session, user_id: int) -> User:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No user with id {user_id}.")
    return user


def _get_project_or_404(db: Session, project_id: int) -> Project:
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No project with id {project_id}.")
    return project


def _get_task_or_404(db: Session, task_id: int) -> Task:
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No task with id {task_id}.")
    return task


@cache
def deployed_revision() -> str:
    """The commit this process is serving.

    Cached, unlike the underlying helper: a running process cannot change
    revision, and a deploy always restarts the service. So this is fixed for
    the life of the process by construction, and shelling out per request would
    be paying for an answer that cannot differ.
    """
    return head_revision()


@app.get("/healthz")
def healthz() -> dict[str, str]:
    """Liveness, plus what is actually running.

    The revision is here because until now nothing could tell you which commit
    an instance was serving. A deploy moves the checkout and restarts the
    service, and confirming the second half had happened meant reasoning about
    the first — comparing this against `git rev-parse` in the checkout answers
    it directly, and answers it from a phone.

    The instance name is here for the same reason: production and staging
    differ only by port, which is easy to lose track of.
    """
    return {
        "status": "ok",
        "revision": deployed_revision(),
        "instance": instance() or "production",
    }


@app.get("/", response_class=HTMLResponse)
def list_users(
    request: Request,
    db: DbSession,
    error: str | None = None,
    notice: str | None = None,
) -> HTMLResponse:
    """The first screen: who has projects here, and the machines doing the work.

    The machines are here rather than on the services page because pressing
    Play is the thing someone opens this app on a phone to do, and it should
    not be two taps away. This head is listed first, as the machine the page
    itself is coming from.
    """
    users = db.scalars(
        # selectinload so rendering each user's project count is one extra
        # query rather than one per user.
        select(User).options(selectinload(User.projects)).order_by(User.name)
    ).all()
    nodes = known_nodes(db)
    shared = _shared(db)
    return templates.TemplateResponse(
        request,
        "users.html",
        {
            "rate_limits": shared.rate_limits,
            "warnings": shared.warnings,
            "users": users,
            "head": {
                "name": socket.gethostname(),
                "instance": instance() or "production",
                "revision": deployed_revision(),
            },
            "nodes": nodes,
            "streaming": streaming_states(nodes),
            "error": error,
            "notice": notice,
        },
    )


@app.post("/users")
def create_user(db: DbSession, name: Annotated[str, Form()]) -> RedirectResponse:
    cleaned = name.strip()
    if not cleaned:
        return _redirect("/", error="Enter a name.")

    db.add(User(name=cleaned))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return _redirect("/", error=f"There is already a user called {cleaned}.")
    return _redirect("/")


@app.get("/sw.js", include_in_schema=False)
def service_worker() -> FileResponse:
    """The push service worker, served from the root rather than `/static`.

    A service worker's scope defaults to the directory it was served from, so
    `/static/sw.js` can only ever control `/static/…`. That is not a detail:
    `navigator.serviceWorker.ready` waits for a worker controlling *this page*,
    so subscribing from `/users/1` against a `/static`-scoped worker waits
    forever — the button stays disabled, nothing is added, and no error is
    raised anywhere. Which is exactly what it did.

    Served at the root so its scope is the whole app, which is also what makes
    tapping a notification focus a tab that is already open rather than
    opening a second one.
    """
    return FileResponse(
        Path(__file__).parent / "static" / "sw.js",
        media_type="text/javascript",
        # The browser re-checks the worker on every registration; a cached copy
        # is how a fixed worker stays broken.
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/services", response_class=HTMLResponse)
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
    """
    shared = _shared(db)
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


@app.post("/nodes/{node_id}/stream")
def press_stream(db: DbSession, node_id: int, action: Annotated[str, Form()]) -> RedirectResponse:
    """The Play and Stop buttons on a client node's row.

    Synchronous on purpose: starting Steam takes a few seconds, and a person
    who pressed Play wants to be told whether it worked rather than sent back
    to a page that cannot know yet.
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
        return _redirect("/", error=" ".join(problems))
    return _redirect("/", notice=done)


@app.get("/users/{user_id}", response_class=HTMLResponse)
def show_user(
    request: Request,
    db: DbSession,
    user_id: int,
    error: str | None = None,
    notice: str | None = None,
) -> HTMLResponse:
    user = _get_user_or_404(db, user_id)
    shared = _shared(db)
    return templates.TemplateResponse(
        request,
        "user_detail.html",
        {
            "rate_limits": shared.rate_limits,
            "warnings": shared.warnings,
            "user": user,
            "error": error,
            "notice": notice,
            # The closest thing this app has to a settings page, which is why
            # the device list lives here rather than behind a new one.
            "devices": devices_for(db, user.id),
            # None when this machine never generated keys, which is what the
            # template checks to decide whether to offer the button at all.
            "vapid_public_key": vapid_public_key(),
        },
    )


@app.post("/users/{user_id}/devices")
def subscribe_device(
    request: Request,
    db: DbSession,
    user_id: int,
    endpoint: Annotated[str, Form()],
    p256dh: Annotated[str, Form()],
    auth: Annotated[str, Form()],
    label: Annotated[str, Form()] = "This device",
) -> RedirectResponse:
    """Record a subscription the browser just minted.

    Posted by `static/notifications.js` rather than by a form a person fills
    in: only the browser can create a subscription, so this route exists to
    receive one rather than to make one.
    """
    user = _get_user_or_404(db, user_id)
    subscribe(
        db,
        user,
        endpoint=endpoint,
        p256dh=p256dh,
        auth=auth,
        label=label,
        # Where this app actually answers, which only the browser knows: the
        # server binds loopback and is published by something it was never
        # told about. Used as the push token's contact claim.
        site_url=str(request.base_url),
    )
    return _redirect(f"/users/{user.id}", notice="This device will be notified.")


@app.post("/devices/{device_id}/toggle")
def toggle_device(db: DbSession, device_id: int) -> RedirectResponse:
    """Silence a device, or start telling it things again.

    Toggling rather than deleting is the point: a device can be silenced from
    anywhere, and re-subscribed only from itself.
    """
    device = db.get(DeviceSubscription, device_id)
    if device is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No device with id {device_id}.")
    set_enabled(db, device, not device.enabled)
    return _redirect(f"/users/{device.user_id}")


@app.post("/devices/{device_id}/test")
def test_device(request: Request, db: DbSession, device_id: int) -> RedirectResponse:
    """Send one notification to this device, now.

    The alternative way to find out whether notifications work is to start an
    agent and wait for it to finish — which, when they do not work, tells you
    nothing about why. The result lands on the device row either way.
    """
    device = db.get(DeviceSubscription, device_id)
    if device is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No device with id {device_id}.")

    if not device.site_url:
        # A device that subscribed before this was recorded learns it here
        # rather than having to subscribe again — which, on a phone, means
        # finding the setting that revokes permission first.
        device.site_url = str(request.base_url).rstrip("/")
        db.commit()

    target = f"/users/{device.user_id}"
    if send_test(db, device):
        return _redirect(target, notice=f"Sent a test notification to {device.label}.")
    return _redirect(target, error=device.last_error or "That push could not be sent.")


@app.post("/devices/{device_id}/delete")
def delete_device(db: DbSession, device_id: int) -> RedirectResponse:
    device = db.get(DeviceSubscription, device_id)
    if device is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No device with id {device_id}.")
    user_id = device.user_id
    forget(db, device)
    return _redirect(f"/users/{user_id}", notice="That device was forgotten.")


@app.post("/users/{user_id}/projects")
def add_project(db: DbSession, user_id: int, reference: Annotated[str, Form()]) -> RedirectResponse:
    user = _get_user_or_404(db, user_id)
    target = f"/users/{user.id}"

    ref = parse_repo_reference(reference)
    if isinstance(ref, InvalidReference):
        return _redirect(target, error=ref.message)

    lookup = fetch_repo_metadata(ref, github_token(ref.owner))
    if isinstance(lookup, RepoNotFound):
        return _redirect(target, error=lookup.message)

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
        return _redirect(target, error=f"{user.name} already has {ref.slug}.")

    return _redirect(target, notice=notice)


@app.get("/projects/{project_id}", response_class=HTMLResponse)
def show_project(
    request: Request,
    db: DbSession,
    project_id: int,
    error: str | None = None,
    notice: str | None = None,
) -> HTMLResponse:
    project = _get_project_or_404(db, project_id)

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

    shared = _shared(db)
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


@app.get("/projects/{project_id}/activity-version")
def project_activity_version(db: DbSession, project_id: int) -> dict[str, str]:
    """What `project_detail.html` polls to notice the tree has gone stale.

    Cheap on purpose: two aggregate queries, no template render, no join to
    anything the page itself needs. The client only ever compares this
    against the value it started with — see `project_activity_fingerprint`
    for what actually goes into it.
    """
    project = _get_project_or_404(db, project_id)
    return {"version": project_activity_fingerprint(db, project.id)}


@app.post("/projects/{project_id}/backend")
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
    """
    project = _get_project_or_404(db, project_id)
    target = f"/projects/{project.id}"

    chosen, second = backend.strip(), fallback.strip()
    for named in (chosen, second):
        if named and named not in available_backends():
            return _redirect(target, error=f"There is no agent backend called {named!r}.")
    if second and second == (chosen or default_agent_backend()):
        return _redirect(target, error="A backend cannot fall back to itself.")

    project.agent_backend = chosen or None
    project.fallback_backend = second or None
    db.commit()
    # Only runs started from now on. Every run records the backend that ran it,
    # so the ones already finished keep saying what actually worked them.
    settled = f"New runs will use {chosen or 'the default for this machine'}"
    return _redirect(
        target, notice=f"{settled}, falling back to {second}." if second else f"{settled}."
    )


@app.post("/projects/{project_id}/setup")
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
    """
    project = _get_project_or_404(db, project_id)
    command = setup_command.strip()
    project.setup_command = command or None
    db.commit()
    notice = (
        "Every run on this project now starts by running its setup command."
        if command
        else "Runs on this project no longer run a setup command."
    )
    return _redirect(f"/projects/{project.id}", notice=notice)


@app.post("/projects/{project_id}/agents")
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
    """
    project = _get_project_or_404(db, project_id)
    entries = [line.strip() for line in allowed_agents.splitlines()]
    entries = [entry for entry in entries if entry]
    project.allowed_agents = entries or None
    db.commit()
    notice = (
        f"Only these agents may now work this project: {', '.join(entries)}."
        if entries
        else "Any agent may now work this project."
    )
    return _redirect(f"/projects/{project.id}", notice=notice)


@app.post("/projects/{project_id}/handoff")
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
    """
    project = _get_project_or_404(db, project_id)
    target = f"/projects/{project.id}"
    executor, reviewer = execute_agent.strip(), review_agent.strip()
    for choice in (executor, reviewer):
        if not choice:
            continue
        backend, login = parse_agent_choice(choice)
        if backend not in available_backends():
            return _redirect(target, error=f"There is no agent backend called {backend!r}.")
        if not agent_allowed(project, backend, login):
            return _redirect(target, error=f"This project does not allow {choice}.")
    if reviewer and not can_review(parse_agent_choice(reviewer)[0]):
        return _redirect(target, error=f"{reviewer} cannot review work.")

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
    return _redirect(target, notice=f"{said[0].capitalize()}; {said[1]}.")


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


@app.post("/runs/{run_id}/send-back")
def send_back_after_review(db: DbSession, run_id: int) -> RedirectResponse:
    """Hand a review's findings to an executor, on top of the work so far.

    The executor is the project's `execute_agent` when it has one, otherwise
    whoever did the work being reviewed. Its prompt carries the findings,
    because nothing else would: the reviewer's session is not the executor's.
    The review is marked done once its findings are handed on, so the buttons
    go with it — the lesson of #50.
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
        return _redirect(target, notice=f"Sent back: run {result.id} is addressing the review.")
    return _redirect(target, error=result.message)


@app.post("/runs/{run_id}/publish")
def publish_over_review(db: DbSession, run_id: int) -> RedirectResponse:
    """Publish work its review did not approve, because a person decided to.

    The pull request says so in its body. Runs in the request, like Sync does:
    a push and one API call, and the person pressing it is waiting to see the
    link.
    """
    from workbench.runs.runner import publish_despite_review

    found = _review_awaiting_a_person(db, run_id)
    if isinstance(found, str):
        raise HTTPException(status.HTTP_409_CONFLICT, found)
    review, task = found
    target = f"/projects/{task.project_id}"
    url = publish_despite_review(db, review)
    if url:
        return _redirect(target, notice=f"Published over the review: {url}")
    return _redirect(target, error="Nothing was published — the review run's log says why.")


@app.post("/projects/{project_id}/conversation")
def start_project_conversation(db: DbSession, project_id: int) -> RedirectResponse:
    """Talk directly to a project, not any one task within it.

    Redirects into an already-running conversation rather than starting a
    second one — this is what makes clicking the project resume the standing
    conversation instead of duplicating it.
    """
    project = _get_project_or_404(db, project_id)

    existing = active_run_for_project(db, project.id)
    if existing is not None:
        return _redirect(f"/runs/{existing.id}")

    result = start_conversation(db, project)
    if isinstance(result, Run):
        return _redirect(f"/runs/{result.id}")
    return _redirect(f"/projects/{project.id}", error=result.message)


@app.post("/projects/{project_id}/chat", response_model=None)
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
    """
    project = _get_project_or_404(db, project_id)
    wants_json = "application/json" in request.headers.get("accept", "")

    def answer(run: Run | None, error: str | None = None) -> JSONResponse | RedirectResponse:
        if wants_json:
            code = status.HTTP_200_OK if error is None else status.HTTP_409_CONFLICT
            return JSONResponse({"run": run.id if run else None, "error": error}, code)
        return _redirect(f"/projects/{project.id}", error=error)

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


@app.post("/projects/{project_id}/clone")
def clone_repository(db: DbSession, project_id: int) -> RedirectResponse:
    """Clone the project to this machine, so tasks have somewhere to run.

    Nothing needs the clone yet — worktrees arrive with runs. It is here now
    because it is the slow, network-bound half, and finding out that a
    repository is private or misspelled is much better done from a button than
    from the first agent run.
    """
    project = _get_project_or_404(db, project_id)
    target = f"/projects/{project.id}"

    result = clone_project(project.github_url, project.owner, project.repo)
    if not isinstance(result, Cloned):
        return _redirect(target, error=f"{result.message} {result.stderr}".strip())

    # Nothing to write down: the clone's location is derivable, and the next
    # page load asks the filesystem.
    return _redirect(target, notice=f"Cloned to {result.path}.")


@app.post("/projects/{project_id}/tasks")
def add_task(
    db: DbSession,
    project_id: int,
    title: Annotated[str, Form()],
    body: Annotated[str, Form()] = "",
    # A string, not an int: the "Top level" option submits an empty value, and
    # an int-typed field would reject that as a validation error rather than
    # reading it as "no parent".
    parent_id: Annotated[str, Form()] = "",
) -> RedirectResponse:
    project = _get_project_or_404(db, project_id)
    target = f"/projects/{project.id}"

    if not title.strip():
        return _redirect(target, error="Enter a title for the task.")

    parent_key = int(parent_id) if parent_id.strip().isdigit() else None
    created = create_task(db, project, title=title, body=body, parent_id=parent_key)
    if isinstance(created, WrongProject):
        return _redirect(target, error=created.message)
    return _redirect(target)


@app.post("/tasks/{task_id}/status")
def set_task_status(
    db: DbSession, task_id: int, new_status: Annotated[str, Form()]
) -> RedirectResponse:
    task = _get_task_or_404(db, task_id)
    target = f"/projects/{task.project_id}"

    try:
        status = TaskStatus(new_status)
    except ValueError:
        # The form only ever submits valid values, so this is a hand-crafted
        # request. Say what happened rather than returning a bare 422.
        return _redirect(target, error=f"{new_status!r} is not a task status.")

    set_status(db, task, status)
    return _redirect(target)


@app.post("/tasks/{task_id}/runs")
def start_task_run(
    db: DbSession,
    task_id: int,
    phase: Annotated[str, Form()] = "plan",
    origin: Annotated[str, Form()] = "",
    agent: Annotated[str, Form()] = "",
) -> RedirectResponse:
    """Hand a task to an agent.

    The refusals — the concurrency cap, a task already being worked, an
    executor that would not start — come back as messages rather than errors,
    because every one of them is an ordinary answer to a button press and the
    person reading it is on a phone.

    `agent` is `backend` or `backend:login`, as offered by `agent_options` on
    the project page — sent as a fresh choice, not the project's own default,
    which is why an unknown backend is refused here rather than silently
    falling back to it. The Retry and re-plan buttons carry no `agent` at
    all, because they are resuming a task already underway: they get the
    backend and login of its most recent run instead, since that is the only
    account a resume token or a Claude session under a named login actually
    exists for.
    """
    task = _get_task_or_404(db, task_id)
    target = f"/projects/{task.project_id}"

    try:
        chosen = RunPhase(phase)
    except ValueError:
        return _redirect(target, error=f"{phase!r} is not a run phase.")

    # Everything past "which phase" — the children check, the origin, the
    # agent, the concurrency cap — is shared with the JSON API and the
    # project chat's own way of starting a run, so a refusal reads
    # identically whichever door it came through. See `request_run`.
    result = request_run(db, task, chosen, origin=origin or None, agent=agent or None)
    if isinstance(result, Run):
        return _redirect(target, notice=f"Run {result.id} started ({chosen.value}).")
    return _redirect(target, error=result.message)


@app.post("/runs/{run_id}/approve")
def approve_plan(db: DbSession, run_id: int) -> RedirectResponse:
    """Act on a reviewed plan: create what it proposed, or carry it out.

    The one button a plan run's `awaiting_review` state has been missing —
    without it, approving a plan and starting the execute phase was never
    actually reachable from the page. What it does depends on what the plan
    itself decided: a decomposition creates the subtasks it proposed, and
    nothing else — either happens once you have a chance to see it, the
    same "look before it runs" a plan run's whole existence is for.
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
        return _redirect(target, error=f"Run {run_id} has no plan awaiting approval.")
    target = f"/projects/{task.project_id}"

    if run.phase is not RunPhase.PLAN or run.status is not RunStatus.AWAITING_REVIEW:
        return _redirect(target, error=f"Run {run_id} has no plan awaiting approval.")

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
        return _redirect(target, notice=f"Created {len(proposed)} subtask(s) from the plan.")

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
        return _redirect(target, notice=f"Run {result.id} started (execute).")
    return _redirect(target, error=result.message)


@app.post("/tasks/{task_id}/sync")
def sync_task(db: DbSession, task_id: int) -> RedirectResponse:
    """Fast-forward a task's branch onto its origin, from a phone.

    A task's branch is set once, when its worktree is first created, and
    nothing brings it forward after that — so a task left sitting between
    planning and approval quietly falls behind whatever its origin has since
    gained. This is the fix that does not need a terminal: refuses rather
    than reconciling, exactly like the checks a deploy already makes.
    """
    task = _get_task_or_404(db, task_id)
    target = f"/projects/{task.project_id}"

    if task.worktree_path is None:
        return _redirect(target, error="This task has no worktree yet.")

    if active_run_for_task(db, task.id) is not None:
        return _redirect(target, error="Wait for the run in progress to finish first.")

    checkout = local_checkout(task.project.owner, task.project.repo)
    if checkout is None:
        return _redirect(
            target, error=f"{task.project.owner}/{task.project.repo} is not cloned here."
        )

    base_branch = origin_branch_for(task)
    result = sync_worktree(checkout, Path(task.worktree_path), base_branch)
    if isinstance(result, Synced):
        return _redirect(target, notice=f"Synced with {base_branch}.")
    if isinstance(result, SyncRefused):
        return _redirect(target, error=result.message)
    return _redirect(target, error=f"{result.message} {result.stderr}".strip())


@app.post("/tasks/{task_id}/discard-changes")
def discard_task_changes(db: DbSession, task_id: int) -> RedirectResponse:
    """Stash whatever is uncommitted in a task's worktree, so Sync can run.

    `Sync` refuses a worktree with uncommitted changes — correctly, since that
    is someone's in-progress work — but until now nothing could resolve that
    refusal from the app, on any device. A worktree left dirty by an abandoned
    run was therefore stuck permanently: it could not be brought forward, and
    the only way to clear it was a shell on the server. Task 50's sat that way
    while its runs planned against code 27 commits old.

    Named `discard-changes` rather than `discard`, because the tree already has
    a Discard that cancels a *run*. Two buttons a press apart should not share
    a word when one ends an agent and the other touches a filesystem.

    Nothing is destroyed — see `discard_changes`, which stashes — so this needs
    no confirmation step, which matters because the thing it unblocks is most
    often reached from a phone.
    """
    task = _get_task_or_404(db, task_id)
    target = f"/projects/{task.project_id}"

    if task.worktree_path is None:
        return _redirect(target, error="This task has no worktree yet.")

    if active_run_for_task(db, task.id) is not None:
        # The same guard `sync_task` uses, for a stronger reason: an agent is
        # writing into this directory right now.
        return _redirect(target, error="Wait for the run in progress to finish first.")

    result = discard_changes(Path(task.worktree_path))
    if isinstance(result, NothingToDiscard):
        return _redirect(target, notice="Nothing to discard — the worktree is already clean.")
    if isinstance(result, Discarded):
        # The reference, not just the fact: this is recoverable, and a notice
        # that does not say how is no better than having destroyed it.
        return _redirect(
            target,
            notice=(
                f"Stashed the worktree's changes as {result.stash}; "
                f"`git stash pop` in the worktree restores them."
            ),
        )
    return _redirect(target, error=f"{result.message} {result.stderr}".strip())


#: Canned shortcuts a person can pick instead of typing something, keyed by
#: the value their button submits. The actual wording lives in
#: `agents.prompts` — the one place prompt text belongs — so this is only a
#: lookup from a form value to it.
_CONTINUE_SHORTCUTS = {"split": SPLIT_SHORTCUT, "check_ci": CHECK_CI_SHORTCUT}


@app.post("/runs/{run_id}/continue")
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
    """
    source = db.get(Run, run_id)
    if source is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No run with id {run_id}.")

    target = f"/runs/{run_id}"
    seed = message.strip() or _CONTINUE_SHORTCUTS.get(shortcut) or None
    result = continue_run(db, source, message=seed)
    if isinstance(result, Run):
        return _redirect(f"/runs/{result.id}")
    # Every refusal — the cap, a run already in flight on this task, a run
    # that left no session — is an ordinary answer to a button press, and
    # says so where the button was.
    return _redirect(target, error=result.message)


@app.post("/runs/{run_id}/cancel")
def cancel_task_run(db: DbSession, run_id: int) -> RedirectResponse:
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No run with id {run_id}.")

    target = f"/projects/{run.task.project_id if run.task else run.project_id}"
    result = cancel_run(db, run)
    if isinstance(result, NotCancellable):
        return _redirect(target, error=result.message)
    return _redirect(target, notice=f"Run {run_id} asked to stop.")


@app.post("/runs/{run_id}/message")
def send_run_message(db: DbSession, run_id: int, body: Annotated[str, Form()]) -> RedirectResponse:
    """Type something into a run that is still going.

    Written to two places: `run_inputs`, which is all the runner itself ever
    reads (polled the same way `stream.py` already polls `run_events`), and
    immediately as a `run_events` row too, so it shows up on this page and in
    the live stream the instant it's sent rather than only once the runner
    notices it.
    """
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No run with id {run_id}.")

    target = f"/runs/{run_id}"
    cleaned = body.strip()
    if not cleaned:
        return _redirect(target, error="Type something first.")
    if run.status is not RunStatus.RUNNING:
        return _redirect(target, error="This run is not active.")

    append_input(db, run.id, cleaned)
    append_event(db, run.id, RunEventKind.INPUT, {"text": cleaned})
    return _redirect(target)


@app.get("/runs/{run_id}", response_class=HTMLResponse)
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
    """
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No run with id {run_id}.")

    events = fetch_events(db, run_id, after_seq=0, limit=MAX_RENDERED_EVENTS)
    shared = _shared(db)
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


@app.get("/runs/{run_id}/events")
async def stream_run_events(request: Request, run_id: int) -> StreamingResponse:
    """The run's event log, as server-sent events.

    The app's one `async def` route, which is why every database read inside it
    goes through `asyncio.to_thread`: the events being streamed are written by
    a different process, so there is nothing to await on but the table.

    Resumable by construction. A browser reconnecting sends `Last-Event-ID`,
    which is the sequence number it last saw, and gets everything after it —
    so a phone that slept through half a run misses nothing.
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


@app.post("/tasks/{task_id}/delete")
def delete_task(db: DbSession, task_id: int) -> RedirectResponse:
    """Delete a task and everything under it.

    Children, runs, and events go by database cascade. The worktree does not —
    it is a directory on disk that only this row knows the path of, so it has
    to be removed before the row that names it.
    """
    task = _get_task_or_404(db, task_id)
    target = f"/projects/{task.project_id}"

    title = delete_task_and_children(db, task)
    return _redirect(target, notice=f"Deleted {title!r}.")


@app.post("/tasks/{task_id}/archive")
def archive_task_route(db: DbSession, task_id: int) -> RedirectResponse:
    """Take a finished task off the tree without deleting it.

    Nothing here checks that the task is actually finished — the button
    offering this only renders for one that is, and a task archived by
    mistake is one `Unarchive` away from back exactly where it was.
    """
    task = _get_task_or_404(db, task_id)
    target = f"/projects/{task.project_id}"

    title = archive_task(db, task)
    return _redirect(target, notice=f"Archived {title!r}.")


@app.post("/tasks/{task_id}/unarchive")
def unarchive_task_route(db: DbSession, task_id: int) -> RedirectResponse:
    task = _get_task_or_404(db, task_id)
    target = f"/projects/{task.project_id}/archive"

    title = unarchive_task(db, task)
    return _redirect(target, notice=f"Restored {title!r}.")


@app.get("/projects/{project_id}/archive", response_class=HTMLResponse)
def show_archive(request: Request, db: DbSession, project_id: int) -> HTMLResponse:
    """Everything archived out of this project's tree, so putting a task away
    is never the same thing as losing track of it."""
    project = _get_project_or_404(db, project_id)

    tasks = db.scalars(
        select(Task)
        .where(Task.project_id == project.id, Task.archived_at.is_not(None))
        .order_by(Task.position, Task.id)
    ).all()

    shared = _shared(db)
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
