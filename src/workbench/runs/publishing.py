"""Opening a pull request for finished work."""

from pathlib import Path

from sqlalchemy.orm import Session

from workbench.config.secrets import github_token, github_token_setting
from workbench.database.models import Run, Task
from workbench.database.states import RunStatus, TaskStatus
from workbench.git.changes import diffstat, has_commits, uncommitted_diffstat
from workbench.git.commands import GitFailed
from workbench.git.github import PullRequestFailed, RepoRef, open_pull_request
from workbench.git.pushing import push_branch
from workbench.runs.choosing import agent_choice, agent_label
from workbench.runs.history import latest_execute_run, notice
from workbench.runs.store import finish_run
from workbench.tasks.origin import origin_branch_for


def worktree_diffstat(worktree: Path, base_branch: str) -> str:
    """What changed, committed and not.

    Uncommitted work is included because an interrupted run still has something
    worth reporting — and because a run that edited files but never committed
    is a specific, recognisable failure that an empty diffstat would hide.

    Parameters
    ----------
    worktree : Path
        The run's worktree.
    base_branch : str
        The branch the work starts from.

    Returns
    -------
    str
        The summary.
    """
    committed = diffstat(worktree, base_branch)
    pending = uncommitted_diffstat(worktree)
    if not pending.strip():
        return committed
    return f"{committed}\nUncommitted:\n{pending}".strip()


def publish(
    db: Session,
    run: Run,
    task: Task,
    worktree: Path | None,
    base_branch: str,
    summary: str,
) -> str | None:
    """Push the branch and open the pull request, or say why not.

    This is the half of the execute phase the agent is explicitly told not to
    do — `execute_prompt` says "do not push, and do not open a pull request,
    Workbench does both once you finish". Until this existed that instruction
    was a promise nothing kept: the agent obeyed, committed, and stopped, and
    the work sat on a branch in a worktree nobody would look in.

    Never raises, and never turns a successful run into a failed one. By the
    time this is called the agent has done the work and committed it, so the
    worst case is a branch that has to be pushed by hand — which is strictly
    better than the run being recorded as a failure and the commits being
    treated as suspect. Every giving-up path leaves a notice on the run
    saying what stopped it and, where there is one, the command that fixes it.

    Parameters
    ----------
    db : Session
        The database session.
    run : Run
        The run.
    task : Task
        The task.
    worktree : Path | None
        The run's worktree.
    base_branch : str
        The branch the work starts from.
    summary : str
        What the agent said it did.

    Returns
    -------
    str | None
        The pull request's address, or `None`.
    """
    if worktree is None:
        return None

    committed = has_commits(worktree, base_branch)
    if isinstance(committed, GitFailed):
        # Not the same as "nothing to push", and saying so is the whole point.
        # This branch reported no commits for a run that had made one, because
        # the base ref would not resolve — so the work existed, the message
        # said it did not, and nobody had a reason to look.
        notice(
            db,
            run,
            f"Could not tell whether there is anything to push, so nothing was: "
            f"{committed.message} {committed.stderr}".strip(),
        )
        return None

    if not committed:
        # Not a failure: an agent that correctly concluded nothing needed
        # changing is the open question in CLAUDE.md, and an empty pull
        # request would be the worst possible answer to it.
        notice(db, run, "No commits on this branch, so nothing was pushed.")
        return None

    branch = task.branch
    if branch is None:
        notice(db, run, "This task has no branch recorded, so nothing could be pushed.")
        return None

    pushed = push_branch(worktree, branch)
    if isinstance(pushed, GitFailed):
        notice(
            db,
            run,
            f"The work is committed but could not be pushed: {pushed.message} "
            f"{pushed.stderr}".strip()
            + " Run `python -m workbench.doctor` — this is usually the deploy key.",
        )
        return None

    token = github_token(task.project.owner)
    if token is None:
        notice(
            db,
            run,
            f"Pushed {branch}, but no pull request was opened: neither "
            f"{github_token_setting(task.project.owner)} nor WORKBENCH_GITHUB_TOKEN is set "
            "in /etc/workbench/env, and opening one needs the API rather than the deploy key.",
        )
        return None

    opened = open_pull_request(
        RepoRef(owner=task.project.owner, repo=task.project.repo),
        head=branch,
        base=base_branch,
        title=task.title,
        body=_pull_request_body(run, summary),
        token=token,
    )
    if isinstance(opened, PullRequestFailed):
        notice(db, run, f"Pushed {branch}, but no pull request: {opened.message}")
        return None

    notice(
        db,
        run,
        f"{'Opened' if opened.created else 'Updated the open'} pull request: {opened.url}",
    )
    return opened.url


def _pull_request_body(run: Run, summary: str) -> str:
    """What the pull request says, for someone who did not watch the run.

    The agent's own summary, written while it still had the context — the
    reason there is no separate summarising pass. Passed in rather than read
    off the run: `finish_run` has not written it yet when this is called.

    The trailer is what makes a pull request traceable back to the run that
    produced it, which matters most for the ones that turn out to be wrong.
    """
    text = summary.strip() or "The agent recorded no summary for this run."
    return f"{text}\n\n---\nWorkbench run {run.id} ({run.phase.value}), task {run.task_id}."


def _reviewed_summary(work: Run | None, review: Run, text: str, *, overridden: bool) -> str:
    """The pull request's body: what the work says it did, then the review."""
    said = work.summary.strip() if work and work.summary else ""
    heading = (
        "Review — published by a person despite it asking for changes" if overridden else "Review"
    )
    return (
        f"{said or 'The agent recorded no summary for this run.'}\n\n"
        f"## {heading} ({agent_label(agent_choice(review.backend, review.login))})\n\n"
        f"{text.strip() or 'The reviewer recorded no findings.'}"
    )


def publish_despite_review(db: Session, review: Run) -> str | None:
    """Publish work its review did not approve, because a person decided to.

    Public because the web process calls it, from the review's Publish anyway
    button. The pull request says in its body that it went out over the
    review's objections, so nobody reading it later mistakes it for approved.

    Parameters
    ----------
    db : Session
        The database session.
    review : Run
        The review that did not approve it.

    Returns
    -------
    str | None
        The pull request's address, or `None`.
    """
    task = review.task
    if task is None:
        return None
    worktree = Path(task.worktree_path) if task.worktree_path else None
    base_branch = origin_branch_for(task)
    work = latest_execute_run(db, task)
    url = publish(
        db,
        review,
        task,
        worktree,
        base_branch,
        _reviewed_summary(work, review, review.summary or "", overridden=True),
    )
    if url:
        task.status = TaskStatus.DONE
    finish_run(db, review, RunStatus.SUCCEEDED, pr_url=url)
    return url
