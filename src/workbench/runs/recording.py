"""Writing down how a run ended, and what that means for its task."""

from collections.abc import Sequence
from pathlib import Path

from sqlalchemy.orm import Session

from workbench.agents.protocol import AgentFailed, AgentFinished, AgentUnavailable, SubtaskProposal
from workbench.database.models import Run, Task
from workbench.database.states import RunEventKind, RunOutcome, RunPhase, RunStatus, TaskStatus
from workbench.git.changes import has_commits
from workbench.jsontypes import JsonObject
from workbench.runs.choosing import agent_label, parse_agent_choice
from workbench.runs.driving import Ending, Interrupted
from workbench.runs.history import latest_execute_run, notice
from workbench.runs.lifecycle import start_run
from workbench.runs.publishing import _reviewed_summary, publish, worktree_diffstat
from workbench.runs.store import append_event, finish_run
from workbench.tasks.origin import origin_branch_for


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
                resume_token=ending.resume_token,
                model=ending.model,
                total_cost_usd=ending.total_cost_usd,
                num_turns=ending.num_turns,
            )
        case AgentFailed():
            return finish_run(
                db,
                run,
                RunStatus.FAILED,
                error=ending.message,
                resume_token=ending.resume_token,
                model=ending.model,
                total_cost_usd=ending.total_cost_usd,
                num_turns=ending.num_turns,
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
    worktree: Path,
    base_branch: str,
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
    url = publish(db, run, task, worktree, base_branch, summary)
    if url:
        run.pr_url = url
        db.commit()


def _record_review(
    db: Session,
    run: Run,
    task: Task,
    worktree: Path | None,
    base_branch: str,
    ending: AgentFinished,
) -> Run:
    """Act on a review's verdict: publish on approval, otherwise wait for a person.

    Only an explicit "approve" publishes. A review that asked for changes, or
    reached no verdict, or was cut short, leaves the work on its branch and the
    task blocked, with Send back and Publish anyway offered on the tree — a
    missing verdict is treated as "somebody should look", never as consent.
    """
    if ending.verdict == "approve" and not ending.stopped_early:
        work = latest_execute_run(db, task)
        published = publish(
            db,
            run,
            task,
            worktree,
            base_branch,
            _reviewed_summary(work, run, ending.text, overridden=False),
        )
        task.status = TaskStatus.DONE
        return finish_run(
            db,
            run,
            RunStatus.SUCCEEDED,
            summary=ending.text,
            pr_url=published,
            model=ending.model,
            total_cost_usd=ending.total_cost_usd,
            num_turns=ending.num_turns,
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
        model=ending.model,
        total_cost_usd=ending.total_cost_usd,
        num_turns=ending.num_turns,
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
    base_branch = origin_branch_for(task)
    worktree = Path(task.worktree_path) if task.worktree_path else None

    match ending:
        case AgentFinished() if run.phase is RunPhase.PLAN:
            return finish_run(
                db,
                run,
                RunStatus.AWAITING_REVIEW,
                plan=ending.text,
                resume_token=ending.resume_token,
                model=ending.model,
                total_cost_usd=ending.total_cost_usd,
                num_turns=ending.num_turns,
                proposed_subtasks=_serialize_subtasks(ending.proposed_subtasks),
            )

        case AgentFinished() if run.phase is RunPhase.REVIEW:
            return _record_review(db, run, task, worktree, base_branch, ending)

        case AgentFinished() if run.agent_outcome is RunOutcome.NEEDS_REPLANNING:
            task.status = TaskStatus.BLOCKED
            return finish_run(
                db,
                run,
                RunStatus.AWAITING_REVIEW,
                summary=ending.text,
                diffstat=worktree_diffstat(worktree, base_branch) if worktree else None,
                resume_token=ending.resume_token,
                model=ending.model,
                total_cost_usd=ending.total_cost_usd,
                num_turns=ending.num_turns,
            )

        case AgentFinished() if run.agent_outcome is RunOutcome.NEEDS_ANSWER:
            # The agent asked something and stopped rather than guessing. The
            # work so far stays on the branch — this is a pause, not a
            # failure, and answering resumes the same session from the task
            # tree. Deliberately no pull request: nobody has said the work is
            # right, and the question is usually about whether it is.
            task.status = TaskStatus.BLOCKED
            return finish_run(
                db,
                run,
                RunStatus.AWAITING_ANSWER,
                summary=ending.text,
                diffstat=worktree_diffstat(worktree, base_branch) if worktree else None,
                resume_token=ending.resume_token,
                model=ending.model,
                total_cost_usd=ending.total_cost_usd,
                num_turns=ending.num_turns,
            )

        case AgentFinished() if run.agent_outcome is RunOutcome.FAILED:
            task.status = TaskStatus.BLOCKED
            return finish_run(
                db,
                run,
                RunStatus.FAILED,
                summary=ending.text,
                error=run.outcome_detail or "The agent reported that this task failed.",
                diffstat=worktree_diffstat(worktree, base_branch) if worktree else None,
                resume_token=ending.resume_token,
                model=ending.model,
                total_cost_usd=ending.total_cost_usd,
                num_turns=ending.num_turns,
            )

        case AgentFinished():
            # Either explicitly "finished", or the agent never called the
            # outcome API at all. Treating every clean process exit as
            # success would auto-close a task the agent silently left
            # unfinished — hitting the turn limit still yields AgentFinished
            # — so DONE requires an explicit report, and a stopped-early
            # report is distrusted even when it says "finished".
            published: str | None = None
            reviewer = task.project.review_agent
            if (
                run.agent_outcome is RunOutcome.FINISHED
                and not ending.stopped_early
                and reviewer
                and run.phase is RunPhase.EXECUTE
                and worktree is not None
                and has_commits(worktree, base_branch) is True
            ):
                # Finished, and the project wants it rechecked before anything
                # is published — so this run ends without a pull request, and
                # the reviewer's verdict decides whether one opens.
                finished = finish_run(
                    db,
                    run,
                    RunStatus.SUCCEEDED,
                    summary=ending.text,
                    diffstat=worktree_diffstat(worktree, base_branch),
                    resume_token=ending.resume_token,
                    model=ending.model,
                    total_cost_usd=ending.total_cost_usd,
                    num_turns=ending.num_turns,
                )
                _hand_to_reviewer(db, finished, task, reviewer, worktree, base_branch, ending.text)
                return finished
            if run.agent_outcome is RunOutcome.FINISHED and not ending.stopped_early:
                task.status = TaskStatus.DONE
                # Only here. The same standard that is trusted enough to close
                # a task is the one trusted enough to open a pull request —
                # a run that was cut off, or never said how it went, leaves
                # its commits on the branch for a person to look at.
                published = publish(db, run, task, worktree, base_branch, ending.text)
            elif run.agent_outcome is RunOutcome.FINISHED:
                append_event(
                    db,
                    run.id,
                    RunEventKind.NOTICE,
                    {
                        "text": "The agent reported finishing, but the run was cut off "
                        "first (e.g. it ran out of turns) — the task's status was "
                        "left unchanged."
                    },
                )
            elif run.agent_outcome is None:
                append_event(
                    db,
                    run.id,
                    RunEventKind.NOTICE,
                    {
                        "text": "The agent did not report an outcome — the task's "
                        "status was left unchanged."
                    },
                )
            return finish_run(
                db,
                run,
                RunStatus.SUCCEEDED,
                summary=ending.text,
                pr_url=published,
                diffstat=worktree_diffstat(worktree, base_branch) if worktree else None,
                resume_token=ending.resume_token,
                model=ending.model,
                total_cost_usd=ending.total_cost_usd,
                num_turns=ending.num_turns,
            )

        case AgentFailed():
            return finish_run(
                db,
                run,
                RunStatus.FAILED,
                error=ending.message,
                diffstat=worktree_diffstat(worktree, base_branch) if worktree else None,
                resume_token=ending.resume_token,
                model=ending.model,
                total_cost_usd=ending.total_cost_usd,
                num_turns=ending.num_turns,
            )

        case AgentUnavailable():
            return finish_run(db, run, RunStatus.FAILED, error=ending.message)

        case Interrupted():
            return finish_run(
                db,
                run,
                RunStatus.CANCELLED,
                error=f"Stopped by {ending.signal_name} before the agent finished.",
                diffstat=worktree_diffstat(worktree, base_branch) if worktree else None,
            )
