"""A JSON API over projects and tasks.

Exists so tasks can be created by something other than a person with a phone —
an agent, a script, or a terminal. It performs exactly the same writes as the
HTML forms, through `workbench.tasks.store`, so the two cannot drift.

**There is no authentication, and that is not an oversight here.** These routes
are exactly as exposed as the forms they mirror: both are reachable by anything
that can reach the app, which is a two-device personal tailnet. Adding a token
to the JSON half while leaving the HTML half open would be theatre. If the app
ever gains auth it belongs in front of both.

FastAPI publishes an OpenAPI schema for these at `/docs`, which is the fastest
way to see what the shapes actually are.
"""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from workbench.database.db import get_db
from workbench.database.models import Node, Project, Run, Task
from workbench.database.states import RunOutcome, RunPhase, RunStatus, TaskStatus
from workbench.git.worktrees import local_checkout
from workbench.nodes import Registration, register
from workbench.runs.lifecycle import InvalidRunRequest, request_run
from workbench.runs.store import report_outcome
from workbench.tasks import (
    TaskNode,
    WrongProject,
    build_tree,
    create_subtask,
    create_task,
    delete_task,
    set_status,
)

router = APIRouter(prefix="/api", tags=["api"])


class ProjectSummary(BaseModel):
    id: int
    owner: str
    repo: str
    description: str | None
    default_branch: str | None
    #: Derived from the filesystem, never stored — see git.worktrees.
    cloned: bool
    open_tasks: int


class RunSummary(BaseModel):
    """Just enough of a task's most recent run for a reader to tell what it
    reported without a second lookup — the same question the task's own
    `status` half-answers, filled in with the detail `status` cannot carry.

    Useful chiefly to whoever just called `POST /tasks/{task_id}/runs`: that
    call answers whether a run *started*; what it eventually reported is
    only visible by reading the tree again later, and this is what that
    re-read shows.
    """

    id: int
    phase: RunPhase
    status: RunStatus
    summary: str | None
    pr_url: str | None


class TaskOut(BaseModel):
    id: int
    title: str
    body: str | None
    status: TaskStatus
    parent_id: int | None
    #: None when the task has never had a run at all.
    latest_run: RunSummary | None
    #: Nested rather than flat: it mirrors what the page renders, and reading a
    #: tree back as a tree is the point of asking for one.
    children: list[TaskOut]


class TaskIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    body: str | None = None
    parent_id: int | None = None


class TaskPatch(BaseModel):
    """Every field optional — a patch says what changes, not what the task is."""

    title: str | None = Field(default=None, min_length=1, max_length=300)
    body: str | None = None
    status: TaskStatus | None = None


class SubtaskIn(BaseModel):
    """A piece of a decomposition — from a plan's approval, or a live
    execute-run spin-off. `ready_to_execute` is the caller's own judgement
    that this piece is fully specified, skipping its own planning pass."""

    title: str = Field(min_length=1, max_length=300)
    body: str | None = None
    ready_to_execute: bool = False


class NodeIn(BaseModel):
    """What a worker node says about itself when it registers.

    Sent by the node at the end of its install and on every deploy, which is
    what makes adding a machine a matter of running the installer on that
    machine and nothing at all here.

    `addresses` is ordered and the order is meaningful: LAN first, tailnet
    after. The head probes down the list rather than trusting any of it —
    which route works is a property of where the asking happens.
    """

    name: str = Field(min_length=1, max_length=100)
    addresses: list[str] = Field(min_length=1)
    #: May be empty, and that is a statement rather than a malformed request:
    #: this node is up, reachable, and can do nothing for you at the moment.
    #: Refusing it would be strictly worse — the registration would 422, the
    #: heartbeat would stop, and a head would conclude the node was *gone*
    #: rather than *busy*, which is the one wrong answer available.
    capabilities: list[str]
    model: str | None = None
    gpu: str | None = None


class NodeOut(BaseModel):
    id: int
    name: str
    addresses: list[str]
    last_good_address: str | None
    capabilities: list[str]
    model: str | None
    gpu: str | None
    last_seen_at: datetime | None


class OutcomeIn(BaseModel):
    """What an execute run's agent reports happened, via the live outcome API."""

    outcome: RunOutcome
    detail: str | None = None


class RunStartIn(BaseModel):
    """A fresh run request — the same thing the task tree's Plan and Execute
    buttons post as a form, in JSON so a caller that is not a browser can
    parse the answer. See `workbench.runs.lifecycle.request_run`."""

    phase: RunPhase = RunPhase.PLAN
    #: Which branch to start the task's worktree from. Only consulted the
    #: first time a task is run — see `resolve_origin` — so almost always
    #: left unset once a task has one.
    origin: str | None = None
    #: `backend`, or `backend:login`. A fresh choice, not the project's
    #: default: an unknown one is refused rather than silently falling back
    #: to it. Left unset, a task with a previous run picks up its backend and
    #: login rather than reverting to the project's default, exactly as
    #: Retry and re-plan do from the task tree.
    agent: str | None = None


class RunStartOut(BaseModel):
    id: int
    task_id: int | None
    phase: RunPhase
    status: RunStatus
    backend: str
    login: str | None


DbSession = Annotated[Session, Depends(get_db)]


def _latest_run(task: Task) -> RunSummary | None:
    if not task.runs:
        return None
    last = task.runs[-1]
    return RunSummary(
        id=last.id, phase=last.phase, status=last.status, summary=last.summary, pr_url=last.pr_url
    )


def _as_out(node: TaskNode) -> TaskOut:
    return TaskOut(
        id=node.task.id,
        title=node.task.title,
        body=node.task.body,
        status=node.task.status,
        parent_id=node.task.parent_id,
        latest_run=_latest_run(node.task),
        children=[_as_out(child) for child in node.children],
    )


def _project_or_404(db: Session, project_id: int) -> Project:
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No project with id {project_id}.")
    return project


def _task_or_404(db: Session, task_id: int) -> Task:
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No task with id {task_id}.")
    return task


def _run_or_404(db: Session, run_id: int) -> Run:
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No run with id {run_id}.")
    return run


@router.get("/projects", response_model=list[ProjectSummary])
def list_projects(db: DbSession) -> list[ProjectSummary]:
    """Every project, with enough to pick one and see if it needs cloning.

    Parameters
    ----------
    db : DbSession
        The database session.

    Returns
    -------
    list[ProjectSummary]
        The projects.
    """
    projects = db.scalars(select(Project).order_by(Project.id)).all()
    return [
        ProjectSummary(
            id=project.id,
            owner=project.owner,
            repo=project.repo,
            description=project.description,
            default_branch=project.default_branch,
            cloned=local_checkout(project.owner, project.repo) is not None,
            open_tasks=sum(1 for task in project.tasks if task.status is not TaskStatus.DONE),
        )
        for project in projects
    ]


@router.get("/projects/{project_id}/tasks", response_model=list[TaskOut])
def list_tasks(db: DbSession, project_id: int) -> list[TaskOut]:
    """The project's tasks, as a tree of roots.

    Parameters
    ----------
    db : DbSession
        The database session.
    project_id : int
        The project.

    Returns
    -------
    list[TaskOut]
        The roots, each with its subtasks.
    """
    project = _project_or_404(db, project_id)
    tasks = db.scalars(
        select(Task).where(Task.project_id == project.id).order_by(Task.position, Task.id)
    ).all()
    return [_as_out(node) for node in build_tree(list(tasks))]


@router.post(
    "/projects/{project_id}/tasks",
    response_model=TaskOut,
    status_code=status.HTTP_201_CREATED,
)
def add_task(db: DbSession, project_id: int, incoming: TaskIn) -> TaskOut:
    """Add a task to a project.

    Parameters
    ----------
    db : DbSession
        The database session.
    project_id : int
        The project.
    incoming : TaskIn
        What was posted.

    Returns
    -------
    TaskOut
        The task, with its subtasks.
    """
    project = _project_or_404(db, project_id)
    created = create_task(
        db,
        project,
        title=incoming.title,
        body=incoming.body,
        parent_id=incoming.parent_id,
    )
    if isinstance(created, WrongProject):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, created.message)

    # Freshly created, so it has no children yet — build_tree would be a query
    # for an answer already known.
    return TaskOut(
        id=created.id,
        title=created.title,
        body=created.body,
        status=created.status,
        parent_id=created.parent_id,
        latest_run=None,
        children=[],
    )


@router.post(
    "/tasks/{task_id}/subtasks",
    response_model=TaskOut,
    status_code=status.HTTP_201_CREATED,
)
def add_subtask(db: DbSession, task_id: int, incoming: SubtaskIn) -> TaskOut:
    """A child of `task_id`, from a plan's decomposition or a live spin-off.

    The second caller — an execute run deciding mid-task that a piece needs
    its own investigation — is exactly why this is reachable over HTTP at
    all rather than only from the approve route: it is called from inside a
    run, on the same machine, by the `workbench-outcome` skill.

    Parameters
    ----------
    db : DbSession
        The database session.
    task_id : int
        The task.
    incoming : SubtaskIn
        What was posted.

    Returns
    -------
    TaskOut
        The task, with its subtasks.
    """
    task = _task_or_404(db, task_id)
    created = create_subtask(
        db,
        task,
        title=incoming.title,
        body=incoming.body,
        ready_to_execute=incoming.ready_to_execute,
    )
    if isinstance(created, WrongProject):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, created.message)

    return TaskOut(
        id=created.id,
        title=created.title,
        body=created.body,
        status=created.status,
        parent_id=created.parent_id,
        latest_run=None,
        children=[],
    )


@router.patch("/tasks/{task_id}", response_model=TaskOut)
def update_task(db: DbSession, task_id: int, patch: TaskPatch) -> TaskOut:
    """Change a task's title, its body, its status or any of them together.

    Parameters
    ----------
    db : DbSession
        The database session.
    task_id : int
        The task.
    patch : TaskPatch
        What to change.

    Returns
    -------
    TaskOut
        The task, with its subtasks.
    """
    task = _task_or_404(db, task_id)

    if patch.title is not None:
        task.title = patch.title.strip()
    if patch.body is not None:
        task.body = patch.body.strip() or None
    if patch.status is not None:
        set_status(db, task, patch.status)
    db.commit()

    return _as_out(build_tree([task])[0])


@router.delete("/tasks/{task_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_task(db: DbSession, task_id: int) -> None:
    """Delete a task and everything under it, worktrees included.

    Parameters
    ----------
    db : DbSession
        The database session.
    task_id : int
        The task.
    """
    delete_task(db, _task_or_404(db, task_id))


@router.post(
    "/tasks/{task_id}/runs",
    response_model=RunStartOut,
    status_code=status.HTTP_201_CREATED,
)
def start_task_run(db: DbSession, task_id: int, incoming: RunStartIn) -> RunStartOut:
    """Press Plan or Execute on a task — the JSON twin of the task tree's own
    form at `POST /tasks/{task_id}/runs`, and the door the project chat's
    `workbench-runs` skill and the local backend's `start_run` tool both
    reach this through.

    Both go through `request_run`/`start_run`, so the concurrency cap, the
    project's `allowed_agents`, and the "a task with children has no single
    thing to do" refusal all apply exactly as they do to a button press —
    this is a new way in, not new behaviour. A refusal comes back as a 422
    with `detail` saying why, in the refusal's own words, rather than as a
    silent no-op: unlike the form, nothing here can fall back to a redirect
    with a notice on the next page, so the reason has to travel in the
    response itself.

    Parameters
    ----------
    db : DbSession
        The database session.
    task_id : int
        The task.
    incoming : RunStartIn
        What was posted.

    Returns
    -------
    RunStartOut
        The run that was started.
    """
    task = _task_or_404(db, task_id)
    result = request_run(db, task, incoming.phase, origin=incoming.origin, agent=incoming.agent)
    if isinstance(result, InvalidRunRequest):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, result.message)
    if not isinstance(result, Run):
        # TooManyRuns, AlreadyRunning, NotStarted — refusals about the state
        # of the world right now rather than about this request, but still
        # ordinary answers to "start a run", not server errors.
        raise HTTPException(status.HTTP_409_CONFLICT, result.message)
    return RunStartOut(
        id=result.id,
        task_id=result.task_id,
        phase=result.phase,
        status=result.status,
        backend=result.backend,
        login=result.login,
    )


@router.get("/nodes", response_model=list[NodeOut])
def list_nodes(db: DbSession) -> list[Node]:
    """Every machine that has told this one it exists.

    Parameters
    ----------
    db : DbSession
        The database session.

    Returns
    -------
    list[Node]
        The nodes.
    """
    return list(db.execute(select(Node).order_by(Node.name)).scalars().all())


@router.post("/nodes", response_model=NodeOut, status_code=status.HTTP_200_OK)
def register_node(db: DbSession, incoming: NodeIn) -> Node:
    """A node registering, or re-registering, itself.

    Idempotent and keyed on the name, so the node's own deploy timer keeps this
    fresh: an address that changed arrives on the next tick rather than the next
    time somebody remembers. `200` rather than `201` for the same reason — the
    common call is the tenth one, not the first.

    Parameters
    ----------
    db : DbSession
        The database session.
    incoming : NodeIn
        What was posted.

    Returns
    -------
    Node
        The node.
    """
    return register(
        db,
        Registration(
            name=incoming.name,
            addresses=incoming.addresses,
            capabilities=incoming.capabilities,
            model=incoming.model,
            gpu=incoming.gpu,
        ),
    )


@router.post("/runs/{run_id}/outcome", status_code=status.HTTP_204_NO_CONTENT)
def report_run_outcome(db: DbSession, run_id: int, incoming: OutcomeIn) -> None:
    """The agent itself reporting what happened, called live from inside the run.

    Written immediately rather than deferred to when the run finishes, so the
    decision survives a crash or a deploy restart that kills the process
    first — the same reasoning `runs.store.report_outcome` states.

    Only an execute run reports here: the plan phase runs under real
    read-only plan mode, which cannot call this at all, and decomposes
    through structured output instead.

    `needs_answer` arrives the same way, carrying the question in `detail`.
    That it shares this route rather than getting one of its own is the point:
    a question is a thing the agent reports about how the run went, recorded
    live so it survives the process, and `record()` turns it into a status the
    same way it turns the others into theirs.

    Parameters
    ----------
    db : DbSession
        The database session.
    run_id : int
        The run.
    incoming : OutcomeIn
        What was posted.
    """
    run = _run_or_404(db, run_id)
    if run.status is not RunStatus.RUNNING:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"Run {run_id} is {run.status.value}, not running.",
        )
    if run.phase is not RunPhase.EXECUTE:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Only an execute-phase run reports an outcome this way.",
        )

    report_outcome(db, run, incoming.outcome, incoming.detail)
