"""Publishing a run's work, and handing it to a reviewer."""

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from sqlalchemy.orm import Session

from workbench.agents.protocol import AgentFinished, SubtaskProposal
from workbench.agents.tests.fake import FakeBackend
from workbench.agents.tests.helpers import text_at
from workbench.database.models import Run, Task
from workbench.database.states import RunEventKind, RunOutcome, RunPhase, RunStatus, TaskStatus
from workbench.git.commands import GitFailed, GitOk, GitResult
from workbench.git.github import PullRequestOpened, PullRequestResult, RepoRef
from workbench.jsontypes import json_str
from workbench.runs import active, lifecycle, publishing, recording
from workbench.runs.history import resume_token_for
from workbench.runs.preparing import NotPrepared, prepare
from workbench.runs.runner import execute
from workbench.runs.store import create_run
from workbench.runs.tests.runner.runner_support import (
    events_for,
    report_from_another_process,
    task_of,
    use_backend,
)

if TYPE_CHECKING:
    from workbench.runs.tests.lifecycle.fake_executor import FakeExecutor

# `execute_prompt` tells the agent not to push and not to open a pull request,
# because Workbench does both. Until this existed that was a promise nothing
# kept: the agent obeyed, committed, and the work sat in a worktree.


def _finished(db: Session, run: Run) -> None:
    """A run the agent reported as finished, the way the outcome API does."""
    report_from_another_process(run.id, RunOutcome.FINISHED)


@dataclass
class _Published:
    """What `_publish` asked its collaborators to do."""

    pushed: str | None = None
    pr: dict[str, str] = field(default_factory=dict)


def _publishes(
    monkeypatch: pytest.MonkeyPatch,
    *,
    commits: bool | GitFailed = True,
    push: GitResult | None = None,
    opened: PullRequestResult | None = None,
    token: str | None = "pat",
) -> _Published:
    """Stand in for the three collaborators `_publish` orchestrates."""
    calls = _Published()

    def push_branch(worktree: Path, branch: str) -> GitResult:
        calls.pushed = branch
        return push if push is not None else GitOk("")

    def open_pull_request(
        ref: RepoRef, *, head: str, base: str, title: str, body: str, token: str
    ) -> PullRequestResult:
        calls.pr = {"head": head, "base": base, "title": title, "body": body}
        return opened if opened is not None else PullRequestOpened(url="https://gh/pr/1")

    monkeypatch.setattr(publishing, "has_commits", lambda *_: commits)
    monkeypatch.setattr(recording, "has_commits", lambda *_: commits)
    monkeypatch.setattr(publishing, "push_branch", push_branch)
    monkeypatch.setattr(publishing, "open_pull_request", open_pull_request)
    monkeypatch.setattr(publishing, "github_token", lambda owner=None: token)
    return calls


# --- Publishing the work -------------------------------------------------------


def test_a_finished_run_pushes_and_records_the_pull_request(
    db: Session, run: Run, checkout: Path, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A finished run pushes and records the pull request."""
    calls = _publishes(monkeypatch)
    _finished(db, run)

    execute(db, run)

    assert calls.pushed == task_of(run).branch
    assert run.pr_url == "https://gh/pr/1"


def test_the_pull_request_targets_what_the_worktree_was_cut_from(
    db: Session, run: Run, checkout: Path, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not the repository's default branch. This is what sends work into
    staging on a project that promotes through it."""

    calls = _publishes(monkeypatch)
    subprocess.run(("git", "branch", "staging"), cwd=checkout, check=True, capture_output=True)
    task_of(run).origin_ref = "staging"
    db.commit()
    _finished(db, run)

    execute(db, run)

    assert calls.pr["base"] == "staging"
    assert calls.pr["head"] == task_of(run).branch


def test_a_run_with_no_commits_is_not_pushed(
    db: Session, run: Run, checkout: Path, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An agent that correctly concluded nothing needed changing. An empty
    pull request would be the worst possible answer to that."""
    calls = _publishes(monkeypatch, commits=False)
    _finished(db, run)

    execute(db, run)

    assert calls.pushed is None
    assert run.pr_url is None
    assert _notices(db, run, "nothing was pushed")


def test_a_check_that_could_not_run_is_not_reported_as_nothing_to_push(
    db: Session, run: Run, checkout: Path, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What actually happened on the server, and why it was invisible.

    The base ref would not resolve, `has_commits` turned that into False, and
    a run that had made a commit announced that it had not. Nobody had a
    reason to look, and the work sat unpushed a second time.
    """
    from workbench.git.commands import GitFailed

    calls = _publishes(
        monkeypatch,
        commits=GitFailed("git rev-list failed (exit 128).", stderr="unknown revision"),
    )
    _finished(db, run)

    execute(db, run)

    assert calls.pushed is None
    assert _notices(db, run, "Could not tell")
    assert not _notices(db, run, "No commits on this branch")


def test_a_failed_push_says_so_without_failing_the_run(
    db: Session, run: Run, checkout: Path, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The work is committed by this point. Recording the run as a failure
    would make those commits look suspect over an SSH key."""
    from workbench.git.commands import GitFailed

    _publishes(monkeypatch, push=GitFailed("git push failed (exit 128).", stderr="denied"))
    _finished(db, run)

    execute(db, run)

    assert run.status is RunStatus.SUCCEEDED
    assert task_of(run).status is TaskStatus.DONE
    assert run.pr_url is None
    assert _notices(db, run, "could not be pushed")
    # The doctor is where the deploy key is diagnosed, so it is named here.
    assert _notices(db, run, "workbench.doctor")


def test_without_a_token_the_branch_is_still_pushed(
    db: Session, run: Run, checkout: Path, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pushing uses the deploy key; opening a pull request needs the API. Only
    the second one is missing, so only the second one is given up on."""
    calls = _publishes(monkeypatch, token=None)
    _finished(db, run)

    execute(db, run)

    assert calls.pushed == task_of(run).branch
    assert run.pr_url is None
    assert _notices(db, run, "WORKBENCH_GITHUB_TOKEN")


def test_an_unreported_run_is_not_published(
    db: Session, run: Run, checkout: Path, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same standard that closes a task opens a pull request. A run that
    never said how it went leaves its commits for a person to look at."""
    calls = _publishes(monkeypatch)

    execute(db, run)

    assert calls.pushed is None
    assert run.pr_url is None


def _notices(db: Session, run: Run, needle: str) -> bool:
    return any(
        needle in json_str(e.payload.get("text"))
        for e in events_for(db, run)
        if e.kind is RunEventKind.NOTICE
    )


def test_a_reported_finished_outcome_is_distrusted_if_the_run_was_cut_short(
    db: Session, run: Run, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hitting the turn limit still yields AgentFinished, so self-reported
    success alone is not enough to trust — see `stopped_early`."""
    run.agent_outcome = RunOutcome.FINISHED
    db.commit()
    use_backend(
        monkeypatch, lambda _n: FakeBackend(outcome=AgentFinished(text="done", stopped_early=True))
    )

    execute(db, run)

    assert run.status is RunStatus.SUCCEEDED
    assert task_of(run).status is TaskStatus.OPEN
    notices = [
        text_at(e.payload, "text") for e in events_for(db, run) if e.kind is RunEventKind.NOTICE
    ]
    assert any("cut off" in text for text in notices)


def test_needs_replanning_pauses_for_a_person_and_blocks_the_task(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """A run that asks for a new plan waits for a person, and blocks its task."""
    run.agent_outcome = RunOutcome.NEEDS_REPLANNING
    run.outcome_detail = "The instructions assumed a config file that doesn't exist."
    db.commit()

    execute(db, run)

    assert run.status is RunStatus.AWAITING_REVIEW
    assert task_of(run).status is TaskStatus.BLOCKED
    assert run.error is None


def test_a_question_pauses_the_run_and_holds_no_slot(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """The whole design: a run that asks stops rather than waits. Waiting was
    tried — `input_idle_seconds` — and cost a concurrency slot for five minutes
    on the chance somebody typed."""
    run.agent_outcome = RunOutcome.NEEDS_ANSWER
    run.outcome_detail = "Should this replace the old endpoint, or sit beside it?"
    db.commit()

    execute(db, run)

    assert run.status is RunStatus.AWAITING_ANSWER
    assert task_of(run).status is TaskStatus.BLOCKED
    assert not run.status.is_terminal
    assert run.status.is_continuable
    assert run.error is None


def test_a_question_opens_no_pull_request(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """A pause, not a finish. Nobody has said the work is right, and the
    question is usually about whether it is."""
    run.agent_outcome = RunOutcome.NEEDS_ANSWER
    run.outcome_detail = "Which of these two shapes did you want?"
    db.commit()

    execute(db, run)

    assert run.pr_url is None


def test_a_reported_failure_fails_the_run_and_blocks_the_task(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """A reported failure fails the run and blocks the task."""
    run.agent_outcome = RunOutcome.FAILED
    run.outcome_detail = "Tests fail and I could not find why."
    db.commit()

    execute(db, run)

    assert run.status is RunStatus.FAILED
    assert task_of(run).status is TaskStatus.BLOCKED
    assert run.error == "Tests fail and I could not find why."


def test_a_plans_proposed_subtasks_are_stored(
    db: Session, task: Task, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plan's proposed subtasks are stored."""
    fake = FakeBackend(
        outcome=AgentFinished(
            text="Plan text",
            proposed_subtasks=[
                SubtaskProposal(title="Do part A", body="details", ready_to_execute=True),
                SubtaskProposal(title="Investigate B", body="details"),
            ],
        )
    )
    use_backend(monkeypatch, lambda _n: fake)
    run = create_run(db, task, RunPhase.PLAN, backend="fake")

    execute(db, run)

    assert run.proposed_subtasks == {
        "subtasks": [
            {"title": "Do part A", "body": "details", "ready_to_execute": True},
            {"title": "Investigate B", "body": "details", "ready_to_execute": False},
        ]
    }


def test_a_plan_with_no_subtasks_stores_none(
    db: Session, task: Task, checkout: Path, backend: FakeBackend
) -> None:
    """A plan with no subtasks stores none."""
    run = create_run(db, task, RunPhase.PLAN, backend="fake")

    execute(db, run)

    assert run.proposed_subtasks is None


# Off unless a project names a reviewer — `projects.review_agent` — and then
# nothing is published until the reviewer approves.


def _reviewer_starts(
    db: Session, run: Run, monkeypatch: pytest.MonkeyPatch, *, refuses: str | None = None
) -> FakeExecutor:
    from workbench.runs.tests.lifecycle.fake_executor import FakeExecutor

    task_of(run).project.review_agent = "claude"
    db.commit()
    fake = FakeExecutor(refuses=refuses)
    monkeypatch.setattr(active, "get_executor", lambda _name=None: fake)
    monkeypatch.setattr(lifecycle, "get_executor", lambda _name=None: fake)
    return fake


def _reviewing(
    monkeypatch: pytest.MonkeyPatch, verdict: str | None, text: str = "Findings."
) -> FakeBackend:
    fake = FakeBackend(outcome=AgentFinished(text=text, verdict=verdict, resume_token="rev"))
    use_backend(monkeypatch, lambda _name: fake)
    return fake


# --- Handing off to a reviewer -------------------------------------------------


def test_finished_work_on_a_reviewed_project_goes_to_review_not_a_pull_request(
    db: Session, run: Run, checkout: Path, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a reviewer, finished work goes to review rather than to a pull request."""
    calls = _publishes(monkeypatch)
    started = _reviewer_starts(db, run, monkeypatch)
    _finished(db, run)

    execute(db, run)

    assert calls.pushed is None
    assert run.pr_url is None
    assert run.status is RunStatus.SUCCEEDED
    assert task_of(run).status is not TaskStatus.DONE
    review = db.query(Run).filter_by(task_id=run.task_id, phase=RunPhase.REVIEW).one()
    assert review.backend == "claude"
    assert started.started == [review.id]
    assert _notices(db, run, "Nothing is published until it approves")


def test_with_no_reviewer_finished_work_is_published_as_before(
    db: Session, run: Run, checkout: Path, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no reviewer finished work is published as before."""
    calls = _publishes(monkeypatch)
    _finished(db, run)

    execute(db, run)

    assert calls.pushed == task_of(run).branch
    assert db.query(Run).filter_by(phase=RunPhase.REVIEW).count() == 0


def test_a_review_that_cannot_start_publishes_rather_than_stranding_the_work(
    db: Session, run: Run, checkout: Path, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A review that cannot start publishes rather than stranding the work."""
    calls = _publishes(monkeypatch)
    _reviewer_starts(db, run, monkeypatch, refuses="no slot")
    _finished(db, run)

    execute(db, run)

    assert calls.pushed == task_of(run).branch
    assert run.pr_url == "https://gh/pr/1"
    assert _notices(db, run, "published without one")


def test_an_approving_review_publishes_and_the_pull_request_carries_it(
    db: Session, task: Task, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An approving review publishes and the pull request carries it."""
    calls = _publishes(monkeypatch)
    _reviewing(monkeypatch, "approve", "Correct and complete.")
    review = create_run(db, task, RunPhase.REVIEW, backend="claude")

    execute(db, review)

    assert calls.pushed == task.branch
    assert "## Review (Claude (default login))" in calls.pr["body"]
    assert "Correct and complete." in calls.pr["body"]
    assert review.status is RunStatus.SUCCEEDED
    assert review.pr_url == "https://gh/pr/1"
    assert task.status is TaskStatus.DONE


def test_a_review_asking_for_changes_publishes_nothing(
    db: Session, task: Task, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A review asking for changes publishes nothing."""
    calls = _publishes(monkeypatch)
    _reviewing(monkeypatch, "changes", "- lifecycle.py: the task run gets no login")
    review = create_run(db, task, RunPhase.REVIEW, backend="claude")

    execute(db, review)

    assert calls.pushed is None
    assert review.status is RunStatus.AWAITING_REVIEW
    assert review.summary == "- lifecycle.py: the task run gets no login"
    assert task.status is TaskStatus.BLOCKED


def test_a_review_with_no_verdict_is_never_taken_as_approval(
    db: Session, task: Task, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A review with no verdict is never taken as approval."""
    calls = _publishes(monkeypatch)
    _reviewing(monkeypatch, None, "I looked at it.")
    review = create_run(db, task, RunPhase.REVIEW, backend="claude")

    execute(db, review)

    assert calls.pushed is None
    assert review.status is RunStatus.AWAITING_REVIEW
    assert _notices(db, review, "no clear verdict")


def test_a_review_sees_the_diff_and_resumes_nobody(
    db: Session, task: Task, checkout: Path, backend: FakeBackend
) -> None:
    """A review is given the diff, in a session of its own."""
    earlier = create_run(db, task, RunPhase.EXECUTE, backend="fake")
    earlier.resume_token = "the-executors-session"
    earlier.summary = "Added the login to every AgentRequest."
    db.commit()
    review = create_run(db, task, RunPhase.REVIEW, backend="fake")

    prepared = prepare(db, review)

    assert not isinstance(prepared, NotPrepared)
    assert prepared.request.resume_token is None
    assert "```diff" in prepared.request.prompt
    assert "Added the login to every AgentRequest." in prepared.request.prompt


def test_an_execute_run_is_handed_its_seed(
    db: Session, task: Task, checkout: Path, backend: FakeBackend
) -> None:
    """An execute run is handed its seed."""
    run = create_run(
        db, task, RunPhase.EXECUTE, backend="fake", seed_message="The approved plan: do X."
    )

    prepared = prepare(db, run)

    assert not isinstance(prepared, NotPrepared)
    assert "The approved plan: do X." in prepared.request.prompt


def test_work_sent_back_resumes_the_executor_not_the_reviewer(db: Session, task: Task) -> None:
    """Work sent back resumes the executor not the reviewer."""
    work = create_run(db, task, RunPhase.EXECUTE, backend="claude")
    work.resume_token = "executor"
    review = create_run(db, task, RunPhase.REVIEW, backend="claude")
    review.resume_token = "reviewer"
    db.commit()

    assert resume_token_for(db, task, "claude") == "executor"
