"""Writing down how a run ended, and what that means for its task."""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from sqlalchemy.orm import Session

from workbench.agents.protocol import AgentFailed, AgentFinished, AgentUnavailable, SubtaskProposal
from workbench.database.models import Run, Task
from workbench.database.states import RunOutcome, RunPhase, RunStatus, TaskStatus
from workbench.git.changes import has_commits
from workbench.jsontypes import JsonObject
from workbench.runs.choosing import agent_label, parse_agent_choice
from workbench.runs.driving import Ending, Interrupted
from workbench.runs.history import latest_execute_run, notice
from workbench.runs.lifecycle import start_run
from workbench.runs.publishing import _reviewed_summary, publish, worktree_diffstat
from workbench.runs.store import finish_run
from workbench.tasks.origin import origin_branch_for


@dataclass(frozen=True)
class Work:
    """Where a task's work is: its worktree, if it has one, and what it branched from."""

    worktree: Path | None
    base_branch: str

    def diffstat(self) -> str | None:
        """What has changed there, or None with nowhere to look."""
        return worktree_diffstat(self.worktree, self.base_branch) if self.worktree else None


def _serialize_subtasks(proposals: Sequence[SubtaskProposal] | None) -> JsonObject | None:
    """A plan's proposed decomposition, in the shape the `proposed_subtasks`
    JSON column stores and the approve route later reads back."""
    if not proposals:
        return None
    return {
        "subtasks": [
            {"title": p.title, "body": p.body, "ready_to_execute": p.ready_to_execute}
            for p in proposals
        ]
    }


def _record_conversation(db: Session, run: Run, ending: Ending) -> Run:
    """A project conversation's version of `record`.

    No task means no status to set and nothing to diff — a conversation
    ending is just that: the person stopped typing for a while (or hit
    Stop), not a success or failure of *doing* anything in particular.
    """
    match ending:
        case AgentFinished():
            return finish_run(
                db,
                run,
                RunStatus.SUCCEEDED,
                summary=ending.text,
                usage=ending,
            )
        case AgentFailed():
            return finish_run(
                db,
                run,
                RunStatus.FAILED,
                error=ending.message,
                usage=ending,
            )
        case AgentUnavailable():
            return finish_run(db, run, RunStatus.FAILED, error=ending.message)
        case Interrupted():
            return finish_run(
                db,
                run,
                RunStatus.CANCELLED,
                error=f"Stopped by {ending.signal_name} before the agent finished.",
            )


def _hand_to_reviewer(
    db: Session,
    run: Run,
    task: Task,
    reviewer: str,
    work: Work,
    summary: str,
) -> None:
    """Start the review of finished work, or publish without one and say so.

    Publishing unreviewed when the review cannot start — the concurrency cap,
    usually — is the lesser failure. The alternative strands finished work on
    a branch with nothing on the page offering to move it, which is how work
    got lost here before pull requests were opened automatically at all.
    """
    backend, login = parse_agent_choice(reviewer)
    started = start_run(db, task, RunPhase.REVIEW, backend=backend, login=login)
    if isinstance(started, Run):
        notice(
            db,
            run,
            f"Handed to {agent_label(reviewer)} for review (run {started.id}). Nothing is "
            "published until it approves.",
        )
        return
    notice(
        db,
        run,
        f"The review could not start ({started.message}), so the work was published without one.",
    )
    task.status = TaskStatus.DONE
    url = publish(db, run, task, work.worktree, work.base_branch, summary)
    if url:
        run.pr_url = url
        db.commit()


def _record_review(
    db: Session,
    run: Run,
    task: Task,
    work: Work,
    ending: AgentFinished,
) -> Run:
    """Act on a review's verdict: publish on approval, otherwise wait for a person.

    Only an explicit "approve" publishes. A review that asked for changes, or
    reached no verdict, or was cut short, leaves the work on its branch and the
    task blocked, with Send back and Publish anyway offered on the tree — a
    missing verdict is treated as "somebody should look", never as consent.
    """
    # Without its session: the work's own is the one a later run continues.
    usage = replace(ending, resume_token=None)
    if ending.verdict == "approve" and not ending.stopped_early:
        worked = latest_execute_run(db, task)
        published = publish(
            db,
            run,
            task,
            work.worktree,
            work.base_branch,
            _reviewed_summary(worked, run, ending.text, overridden=False),
        )
        task.status = TaskStatus.DONE
        return finish_run(
            db,
            run,
            RunStatus.SUCCEEDED,
            summary=ending.text,
            pr_url=published,
            usage=usage,
        )
    if ending.verdict == "changes":
        notice(db, run, "The review asked for changes, so nothing was published.")
    else:
        notice(
            db,
            run,
            "The review reached no clear verdict, so nothing was published — "
            "treated as needing a person rather than as approval.",
        )
    task.status = TaskStatus.BLOCKED
    return finish_run(
        db,
        run,
        RunStatus.AWAITING_REVIEW,
        summary=ending.text,
        usage=usage,
    )


def _record_work(db: Session, run: Run, task: Task, work: Work, ending: AgentFinished) -> Run:
    """An execute run whose agent had the last word: believe what it reported.

    Three of the outcomes it can report leave the task waiting for a person, with
    the work so far on its branch. Finishing is `_record_finished`; saying
    nothing leaves the task as it was.
    """
    match run.agent_outcome:
        case RunOutcome.NEEDS_REPLANNING:
            return _record_blocked(db, run, task, work, ending, RunStatus.AWAITING_REVIEW)
        case RunOutcome.NEEDS_ANSWER:
            # The agent asked something and stopped rather than guessing. This
            # is a pause, not a failure, and answering resumes the same session
            # from the task tree. Deliberately no pull request: nobody has said
            # the work is right, and the question is usually about whether it is.
            return _record_blocked(db, run, task, work, ending, RunStatus.AWAITING_ANSWER)
        case RunOutcome.FAILED:
            error = run.outcome_detail or "The agent reported that this task failed."
            return _record_blocked(db, run, task, work, ending, RunStatus.FAILED, error=error)
        case RunOutcome.FINISHED if not ending.stopped_early:
            return _record_finished(db, run, task, work, ending)
        case RunOutcome.FINISHED:
            notice(
                db,
                run,
                "The agent reported finishing, but the run was cut off "
                "first (e.g. it ran out of turns) — the task's status was "
                "left unchanged.",
            )
        case None:
            notice(
                db,
                run,
                "The agent did not report an outcome — the task's status was left unchanged.",
            )
    return finish_run(
        db,
        run,
        RunStatus.SUCCEEDED,
        summary=ending.text,
        diffstat=work.diffstat(),
        usage=ending,
    )


def _record_blocked(
    db: Session,
    run: Run,
    task: Task,
    work: Work,
    ending: AgentFinished,
    status: RunStatus,
    *,
    error: str | None = None,
) -> Run:
    """Work that stopped for a person to decide something, kept on its branch."""
    task.status = TaskStatus.BLOCKED
    return finish_run(
        db,
        run,
        status,
        summary=ending.text,
        error=error,
        diffstat=work.diffstat(),
        usage=ending,
    )


def _record_finished(db: Session, run: Run, task: Task, work: Work, ending: AgentFinished) -> Run:
    """Work the agent said is finished, in a run that was not cut short.

    The only ending that closes a task or opens a pull request. Treating every
    clean process exit as success would auto-close a task the agent silently
    left unfinished — hitting the turn limit still yields `AgentFinished` — so
    both require an explicit report. A run that was cut off, or never said how
    it went, leaves its commits on the branch for a person to look at.
    """
    reviewer = task.project.review_agent
    if (
        reviewer
        and run.phase is RunPhase.EXECUTE
        and work.worktree is not None
        and has_commits(work.worktree, work.base_branch) is True
    ):
        # The project wants it rechecked before anything is published — so this
        # run ends without a pull request, and the reviewer's verdict decides
        # whether one opens.
        finished = finish_run(
            db,
            run,
            RunStatus.SUCCEEDED,
            summary=ending.text,
            diffstat=work.diffstat(),
            usage=ending,
        )
        _hand_to_reviewer(db, finished, task, reviewer, work, ending.text)
        return finished
    task.status = TaskStatus.DONE
    published = publish(db, run, task, work.worktree, work.base_branch, ending.text)
    return finish_run(
        db,
        run,
        RunStatus.SUCCEEDED,
        summary=ending.text,
        pr_url=published,
        diffstat=work.diffstat(),
        usage=ending,
    )


def record(db: Session, run: Run, ending: Ending) -> Run:
    """Translate how the agent ended into how the run ended.

    The plan phase stopping at `awaiting_review` rather than `succeeded` is the
    plan/execute split doing its job: the run is over, the task is not, and a
    person decides which.

    An execute run's *task*-level outcome comes from `run.agent_outcome`
    (written live, mid-run, through the outcome API) rather than from whether
    the backend process merely exited without crashing — see the module
    docstring on `runs.store.report_outcome`.

    A conversation is handled entirely separately, before any of the above:
    it has no task, and every branch below reads one.

    Parameters
    ----------
    db : Session
        The database session.
    run : Run
        The run.
    ending : Ending
        How the agent ended.

    Returns
    -------
    Run
        The run.
    """
    if run.phase is RunPhase.CONVERSATION:
        return _record_conversation(db, run, ending)

    # Both fields are written by a *different* process — the web tier, through
    # the outcome API, while this one was streaming events — and the session
    # factory sets `expire_on_commit=False`. So this object still holds what
    # they were when the run started, which is None, and every guard below
    # would read that instead of what the agent actually reported. Expired
    # rather than refreshed: these two are the only attributes here that
    # anything outside this process writes, and the rest are ours.
    db.expire(run, ["agent_outcome", "outcome_detail"])

    task = run.task
    if task is None:
        # Should not happen — only a conversation lacks a task, and that
        # case is handled above — but this function must never raise.
        return finish_run(db, run, RunStatus.FAILED, error=f"Run {run.id} has no task.")
    work = Work(Path(task.worktree_path) if task.worktree_path else None, origin_branch_for(task))
    match ending:
        case AgentFinished() if run.phase is RunPhase.PLAN:
            return finish_run(
                db,
                run,
                RunStatus.AWAITING_REVIEW,
                plan=ending.text,
                usage=ending,
                proposed_subtasks=_serialize_subtasks(ending.proposed_subtasks),
            )
        case AgentFinished() if run.phase is RunPhase.REVIEW:
            return _record_review(db, run, task, work, ending)
        case AgentFinished():
            return _record_work(db, run, task, work, ending)
        case AgentFailed():
            return finish_run(
                db,
                run,
                RunStatus.FAILED,
                error=ending.message,
                diffstat=work.diffstat(),
                usage=ending,
            )
        case AgentUnavailable():
            return finish_run(db, run, RunStatus.FAILED, error=ending.message)
        case Interrupted():
            return finish_run(
                db,
                run,
                RunStatus.CANCELLED,
                error=f"Stopped by {ending.signal_name} before the agent finished.",
                diffstat=work.diffstat(),
            )
