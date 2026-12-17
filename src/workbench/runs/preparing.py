"""Getting a run ready: its worktree, its backend, its model and the session it resumes."""

from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.orm import Session

from workbench.agents.prompts import (
    continuation_prompt,
    conversation_prompt,
    execute_prompt,
    prompt_for,
    review_prompt,
    seeded_continuation_prompt,
    seeded_conversation_prompt,
)
from workbench.agents.protocol import AgentRequest, Backend
from workbench.agents.registry import UnknownBackend, get_backend
from workbench.config.inference import local_model_override
from workbench.database.models import Run, Task
from workbench.database.states import RunEventKind, RunPhase
from workbench.git.changes import branch_diff, commits_behind
from workbench.git.commands import GitFailed
from workbench.git.worktrees import (
    Synced,
    SyncRefused,
    ensure_worktree,
    fetch_checkout,
    local_checkout,
    run_setup_command,
    sync_worktree,
)
from workbench.jsontypes import JsonObject
from workbench.nodes import Endpoint, inference_endpoint, known_nodes
from workbench.runs.history import latest_execute_run, resume_token_for, resume_token_for_project
from workbench.runs.store import append_event
from workbench.tasks.origin import InvalidOrigin, origin_branch_for, resolve_origin


@dataclass(frozen=True)
class Prepared:
    """Everything the agent needs, once the checkout is ready for it."""

    backend: Backend
    request: AgentRequest


@dataclass(frozen=True)
class NotPrepared:
    """The run could not be started, and nothing was attempted.

    Separate from a failed agent for the same reason `AgentUnavailable` is: no
    model ran, so there is no summary to write, no cost to record, and the
    worktree is exactly as it was.
    """

    message: str


def _prepare_conversation(db: Session, run: Run) -> Prepared | NotPrepared:
    """A project conversation's version of `prepare`: no worktree, no
    fetch, no setup command — there is no task-scoped work to isolate, and
    skipping all three is what makes its first message faster than a task
    run's, on top of never needing them again after that.
    """
    task = run.task
    project = run.project or (task.project if task is not None else None)
    if project is None:
        return NotPrepared(f"Run {run.id} has no project to talk to.")

    checkout = local_checkout(project.owner, project.repo)
    if checkout is None:
        return NotPrepared(
            f"{project.owner}/{project.repo} has not been cloned onto this machine yet."
        )

    backend = get_backend(run.backend)
    if isinstance(backend, UnknownBackend):
        return NotPrepared(backend.message)

    # A conversation runs on the same backend as anything else, so it gets the
    # same node. Left out, a project conversation on the local backend would be
    # the one path that ignored the machine holding the weights.
    node = _endpoint(db, run) if backend.wants_endpoint else None

    if task is not None:
        # Continuing one task's finished run. It must run in *that* worktree:
        # a session token is keyed to the directory it was issued in, so
        # resuming anywhere else silently starts cold instead.
        if task.worktree_path is None:
            return NotPrepared(f"{task.title!r} has no worktree to continue in.")
        worktree = Path(task.worktree_path)
        if not worktree.is_dir():
            return NotPrepared(f"{task.title!r} no longer has a worktree at {worktree}.")

        return Prepared(
            backend=backend,
            request=AgentRequest(
                worktree=worktree,
                phase=RunPhase.CONVERSATION,
                prompt=(
                    seeded_continuation_prompt(task.title, run.seed_message)
                    if run.seed_message
                    else continuation_prompt(task.title)
                ),
                resume_token=resume_token_for(db, task, run.backend),
                model=model_for(run, node),
                endpoint=node.url if node else None,
                login=run.login,
                run_id=run.id,
                task_id=task.id,
                project_id=project.id,
            ),
        )

    return Prepared(
        backend=backend,
        request=AgentRequest(
            worktree=checkout,
            phase=RunPhase.CONVERSATION,
            prompt=(
                seeded_conversation_prompt(project.owner, project.repo, run.seed_message)
                if run.seed_message
                else conversation_prompt(project.owner, project.repo)
            ),
            resume_token=resume_token_for_project(db, project.id, run.backend),
            model=model_for(run, node),
            endpoint=node.url if node else None,
            login=run.login,
            run_id=run.id,
            project_id=project.id,
        ),
    )


def _endpoint(db: Session, run: Run) -> Endpoint | None:
    """A worker node that will serve this run, if one answers.

    Asked here rather than inside the backend because a backend may not touch
    the database, and choosing between nodes means reading a table and probing
    an address. None when no node is registered or none answers, which is the
    ordinary case on a single machine: the backend then uses its own
    configuration, and a machine with no nodes behaves exactly as it did before
    there were any.

    A notice goes on the run whenever there was a choice to make, so "which
    machine actually did this" is answerable from the event log a year later
    rather than from whatever `/etc/workbench/env` says today — and so is "why
    did this one have no machine at all", which used to be recorded nowhere.

    A head with no nodes registered says nothing, because that is not a choice
    and a notice on every run would be noise.
    """
    chosen = inference_endpoint(db)
    if chosen is not None:
        serving = f" serving {chosen.model}" if chosen.model else ""
        append_event(
            db,
            run.id,
            RunEventKind.NOTICE,
            {"text": f"Serving this run from {chosen.node} at {chosen.url}{serving}."},
        )
        return chosen

    # Nodes exist and none of them could take this. Worth a notice precisely
    # because the failure lands somewhere else entirely: the backend falls back
    # to WORKBENCH_INFERENCE_URL and dies at its first request, and without this
    # the event log offers nothing to connect that to a node being busy.
    if registered := known_nodes(db):
        listed = "; ".join(
            f"{node.name} offering {', '.join(node.capabilities or []) or 'nothing'}"
            for node in registered
        )
        append_event(
            db,
            run.id,
            RunEventKind.NOTICE,
            {
                "text": (
                    f"No worker node is offering inference ({listed}). Falling back "
                    "to this machine's own configuration."
                )
            },
        )
    return None


def model_for(run: Run, node: Endpoint | None) -> str | None:
    """Which model to ask for, in order of who is most likely to be right.

    An explicit choice on the run wins, then an operator's explicit
    `WORKBENCH_LOCAL_MODEL` on this machine, then whatever the node reports it
    is actually holding. Only when none of those says anything does the
    backend's own default apply, by being handed None.

    The node outranks a *default* rather than a decision, and that ordering is
    the whole point: a head configured for nothing in particular was asking
    every node for its own default and failing on any node that had pulled
    something else — which is exactly what happens the first time someone gives
    a node more memory and a bigger model.

    Parameters
    ----------
    run : Run
        The run.
    node : Endpoint | None
        The node that will serve the model, if one will.

    Returns
    -------
    str | None
        The model, or `None` for the backend's own default.
    """
    if run.model:
        return run.model
    return local_model_override() or (node.model if node else None)


def _bring_forward(worktree: Path, checkout: Path, task: Task) -> JsonObject:
    """Fast-forward an existing worktree onto its origin, and say what happened.

    The second and every later run on a task used to skip this entirely.
    `prepare` fetched only on the branch that *creates* a worktree, reasoning
    that an existing one already has its branch fixed — true of the branch, and
    false of everything the branch was cut from. So a task planned one week and
    executed the next handed its agent a checkout frozen at the first run, with
    nothing but "Reusing the existing worktree." to say so.

    Found on task 50, whose worktree sat 27 commits behind `staging` while the
    agent planned confidently against an `app.py` that had since moved by 200
    lines. The plan it produced was coherent, well argued, and addressed to code
    that no longer existed — which is the expensive kind of wrong, because
    nothing about it looks wrong.

    Never fatal, and that is the constraint that shapes the rest. A branch that
    carries its own commits cannot fast-forward, and that is the *normal* state
    of a task between its execute run and the conversation after it — so a
    refusal here must not be able to block the run, or fixing staleness would
    break every second run on every task. It is reported instead, with the size
    of the gap attached, because "could not be brought forward" and "could not
    be brought forward, and you are 27 commits back" call for different actions
    from whoever reads the run.
    """
    origin = origin_branch_for(task)
    synced = sync_worktree(checkout, worktree, origin)
    if isinstance(synced, Synced):
        return {"text": f"Worktree is up to date with {origin}."}

    reason = (
        synced.message
        if isinstance(synced, SyncRefused)
        else f"{synced.message} {synced.stderr}".strip()
    )
    behind = commits_behind(worktree, origin)
    gap = (
        f" It is {behind} commit(s) behind {origin}." if isinstance(behind, int) and behind else ""
    )
    return {"text": f"Could not bring the worktree forward. {reason}{gap}"}


def prepare(db: Session, run: Run) -> Prepared | NotPrepared:
    """Get the worktree and the backend ready, or explain why not.

    Each step reports into the event log before it runs. A first clone or a
    project's setup command can take minutes, and without this the stream would
    sit blank long enough to look broken.

    Parameters
    ----------
    db : Session
        The database session.
    run : Run
        The run.

    Returns
    -------
    Prepared | NotPrepared
        What the agent needs, or why it cannot start.
    """
    if run.phase is RunPhase.CONVERSATION:
        return _prepare_conversation(db, run)

    task = run.task
    if task is None:
        return NotPrepared(f"Run {run.id} has no task to work.")
    project = task.project

    checkout = local_checkout(project.owner, project.repo)
    if checkout is None:
        return NotPrepared(
            f"{project.owner}/{project.repo} has not been cloned onto this machine yet."
        )

    if task.worktree_path is None:
        # Only resolved and only fetched here: once a worktree exists its
        # branch is fixed, `ensure_worktree` below returns it without even
        # looking at `base_branch`, and re-fetching a large repository on
        # every subsequent execute run would cost time for no benefit.
        resolved = resolve_origin(task, task.origin_ref)
        if isinstance(resolved, InvalidOrigin):
            return NotPrepared(resolved.message)
        base_branch = resolved

        fetched = fetch_checkout(checkout)
        if isinstance(fetched, GitFailed):
            return NotPrepared(f"{fetched.message} {fetched.stderr}".strip())

        notice = {"text": f"Preparing worktree from {base_branch}."}
    else:
        # `ensure_worktree` returns the existing worktree without consulting
        # `base_branch` at all once its path is already there, so this is a
        # placeholder rather than a real choice — the branch was fixed the
        # first time this task was prepared.
        base_branch = task.branch or (project.default_branch or "main")
        notice = _bring_forward(Path(task.worktree_path), checkout, task)

    append_event(db, run.id, RunEventKind.NOTICE, notice)

    worktree = ensure_worktree(checkout, task.id, task.title, base_branch)
    if isinstance(worktree, GitFailed):
        return NotPrepared(f"{worktree.message} {worktree.stderr}".strip())

    # Recorded on the task, not the run: the execute run reuses this checkout,
    # and deleting the task is what cleans it up.
    task.branch = worktree.branch
    task.worktree_path = str(worktree.path)
    db.commit()

    if project.setup_command:
        notice: JsonObject = {"text": "Running the project setup command."}
        append_event(db, run.id, RunEventKind.NOTICE, notice)
        setup = run_setup_command(worktree.path, project.setup_command)
        if isinstance(setup, GitFailed):
            return NotPrepared(f"{setup.message} {setup.stderr}".strip())

    backend = get_backend(run.backend)
    if isinstance(backend, UnknownBackend):
        return NotPrepared(backend.message)

    # Only when the backend has any use for one — see `Backend.wants_endpoint`.
    # Asking unconditionally is what handed a Claude run a worker node's Ollama
    # URL and its model name, and killed it on `model_not_found`.
    node = _endpoint(db, run) if backend.wants_endpoint else None
    resume = resume_token_for(db, task, run.backend)
    if run.phase is RunPhase.REVIEW:
        # A fresh look, never a resumed one, with the change in front of it
        # from the start rather than left for the reviewer to go and find.
        work = latest_execute_run(db, task)
        prompt = review_prompt(
            task.title,
            task.body,
            branch_diff(worktree.path, origin_branch_for(task)),
            work.summary if work else None,
        )
        resume = None
    elif run.phase is RunPhase.EXECUTE and run.seed_message:
        # What a resumed session would otherwise have carried: an approved plan
        # from a different agent, or what a review asked for.
        prompt = execute_prompt(task.title, task.body, context=run.seed_message)
    else:
        prompt = prompt_for(run.phase, task.title, task.body)
    return Prepared(
        backend=backend,
        request=AgentRequest(
            worktree=worktree.path,
            phase=run.phase,
            prompt=prompt,
            resume_token=resume,
            model=model_for(run, node),
            endpoint=node.url if node else None,
            login=run.login,
            run_id=run.id,
            task_id=task.id,
        ),
    )
