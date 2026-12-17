"""The detached runner.

What matters here is not that a happy run works, but that every way a run can
end still ends in a recorded outcome. A run left in `running` with a dead pid
holds a concurrency slot forever and explains nothing to whoever finds it, so
each failure path gets its own test.
"""

import os
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from workbench.agents.tests.fake import FakeBackend
from workbench.agents.tests.helpers import text_at
from workbench.database.models import Run, Task
from workbench.database.states import RunEventKind, RunOutcome, RunPhase, RunStatus, TaskStatus
from workbench.runs import recording
from workbench.runs.driving import Interrupted
from workbench.runs.runner import execute, main
from workbench.runs.store import create_run
from workbench.runs.tests.runner.runner_support import (
    events_for,
    report_from_another_process,
    task_of,
)

# --- The happy path ------------------------------------------------------------


def test_a_finished_execute_run_succeeds_with_its_summary(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """A finished execute run succeeds with its summary."""
    execute(db, run)

    assert run.status is RunStatus.SUCCEEDED
    assert run.summary == "Added the tests."


def test_usage_and_the_resume_token_are_recorded(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """Usage and the resume token are recorded."""
    execute(db, run)

    assert run.resume_token == "session-abc"
    assert run.model == "claude-x"
    assert run.total_cost_usd == 0.31
    assert run.num_turns == 7


def test_every_agent_event_reaches_the_log_in_order(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """Every agent event reaches the log in order."""
    execute(db, run)

    kinds = [e.kind for e in events_for(db, run)]
    assert RunEventKind.TEXT in kinds
    assert RunEventKind.TOOL_USE in kinds
    assert kinds.index(RunEventKind.TEXT) < kinds.index(RunEventKind.TOOL_USE)


def test_the_log_opens_and_closes_with_a_status(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """So a reader can tell a run that never started from one still going."""
    execute(db, run)

    events = events_for(db, run)
    assert events[0].kind is RunEventKind.STATUS
    assert events[0].payload == {"status": "running"}
    assert events[-1].payload == {"status": "succeeded"}


def test_sequence_numbers_are_dense_and_ordered(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """Replay from Last-Event-ID depends on this, so it is worth pinning."""
    execute(db, run)

    seqs = [e.seq for e in events_for(db, run)]
    assert seqs == list(range(1, len(seqs) + 1))


def test_the_worktree_is_recorded_on_the_task(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """On the task, because the execute run after a plan run reuses it."""
    execute(db, run)

    assert task_of(run).branch == "workbench/task-1-add-route-tests"
    assert task_of(run).worktree_path is not None


def test_the_agent_is_pointed_at_that_worktree(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """The agent is pointed at that worktree."""
    execute(db, run)

    assert str(backend.requests[0].worktree) == task_of(run).worktree_path


def test_the_handle_is_cleared_once_the_run_is_over(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """The handle is cleared once the run is over."""
    execute(db, run)

    assert run.handle is None
    statuses = [e for e in events_for(db, run) if e.kind is RunEventKind.STATUS]
    assert statuses[0].payload["status"] == "running"


# --- Agent-reported outcomes ---------------------------------------------------


def test_an_explicit_finished_outcome_marks_the_task_done(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """An explicit finished outcome marks the task done."""
    run.agent_outcome = RunOutcome.FINISHED
    db.commit()

    execute(db, run)

    assert run.status is RunStatus.SUCCEEDED
    assert task_of(run).status is TaskStatus.DONE


def test_no_reported_outcome_leaves_the_tasks_status_untouched(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """A correctly-behaving agent always reports; this is the degenerate path."""
    execute(db, run)

    assert run.status is RunStatus.SUCCEEDED
    assert task_of(run).status is TaskStatus.OPEN
    notices = [
        text_at(e.payload, "text") for e in events_for(db, run) if e.kind is RunEventKind.NOTICE
    ]
    assert any("did not report an outcome" in text for text in notices)


def test_an_outcome_reported_by_the_web_process_is_not_missed(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """The gap every test around this one steps over.

    They all set `run.agent_outcome` on the runner's own session, where it is
    trivially visible. In production nothing does that: the agent reports
    through the HTTP API, so the write lands in the web process's session,
    and the factory sets `expire_on_commit=False` — so the runner's cached
    Run keeps the None it loaded at startup and every outcome is missed.

    Observed on the real server: a run whose agent reported `finished`, whose
    page showed `Outcome: finished`, and whose task was left open under a
    notice saying no outcome was reported.
    """
    report_from_another_process(run.id, RunOutcome.FINISHED)

    execute(db, run)

    assert task_of(run).status is TaskStatus.DONE
    notices = [
        text_at(e.payload, "text") for e in events_for(db, run) if e.kind is RunEventKind.NOTICE
    ]
    assert not any("did not report an outcome" in text for text in notices)


def test_a_failure_reported_by_the_web_process_still_fails_the_run(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """The same staleness, on the branch where it costs most.

    A missed `failed` did not merely leave a task open — it recorded the run
    as succeeded, because the guards fell through to the default.
    """
    report_from_another_process(run.id, RunOutcome.FAILED, "Tests fail and I could not find why.")

    execute(db, run)

    assert run.status is RunStatus.FAILED
    assert task_of(run).status is TaskStatus.BLOCKED
    assert run.error == "Tests fail and I could not find why."


# --- The plan phase ------------------------------------------------------------


def test_a_plan_run_stops_for_a_person(
    db: Session, task: Task, checkout: Path, backend: FakeBackend
) -> None:
    """A plan run stops for a person."""
    run = create_run(db, task, RunPhase.PLAN, backend="fake")

    execute(db, run)

    assert run.status is RunStatus.AWAITING_REVIEW
    assert run.plan == "Added the tests."
    assert run.summary is None


def test_the_plan_phase_asks_the_agent_not_to_change_anything(
    db: Session, task: Task, checkout: Path, backend: FakeBackend
) -> None:
    """The plan phase asks the agent not to change anything."""
    run = create_run(db, task, RunPhase.PLAN, backend="fake")

    execute(db, run)

    assert "Do not make any changes yet" in backend.requests[0].prompt.replace("\n", " ")


# --- The entry point -----------------------------------------------------------


def test_main_refuses_a_run_that_is_already_going(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """Two processes on one run would interleave events and both write an outcome."""
    run.status = RunStatus.RUNNING
    db.commit()

    assert main([str(run.id)]) == 1


def test_main_refuses_an_id_that_does_not_exist(data_dir: Path, db: Session) -> None:
    """The runner refuses a run that does not exist."""
    assert main(["9999"]) == 1


def test_main_rejects_a_missing_or_malformed_argument(data_dir: Path) -> None:
    """The runner refuses a missing or malformed run id."""
    assert main([]) == 2
    assert main(["not-a-number"]) == 2


def test_main_strips_metered_api_credentials(
    db: Session, run: Run, checkout: Path, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The subscription decision, enforced at the one point every backend inherits."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-survive")

    main([str(run.id)])

    assert "ANTHROPIC_API_KEY" not in os.environ


def test_main_keeps_the_key_when_api_billing_is_asked_for(
    db: Session, run: Run, checkout: Path, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opting into metered billing has to be possible, just never accidental."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-deliberate")
    monkeypatch.setenv("WORKBENCH_BILLING", "api")

    main([str(run.id)])

    assert os.environ.get("ANTHROPIC_API_KEY") == "sk-deliberate"


def test_main_runs_a_queued_run_to_completion(
    db: Session, run: Run, checkout: Path, backend: FakeBackend
) -> None:
    """The runner takes a queued run to its end."""
    assert main([str(run.id)]) == 0

    db.refresh(run)
    assert run.status is RunStatus.SUCCEEDED


def test_record_translates_an_interruption_without_a_worktree(db: Session, run: Run) -> None:
    """A run signalled before `prepare` finished has no diff to take."""
    recording.record(db, run, Interrupted("SIGTERM"))

    assert run.status is RunStatus.CANCELLED
    assert run.diffstat is None


def test_main_leaves_the_rest_of_the_environment_intact(
    db: Session, run: Run, checkout: Path, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stripping credentials must not become sanitising everything.

    Under a subscription the credential is found through HOME, so a runner that
    cleared its own environment would authenticate as nobody — and would fail
    in a way that looks like a missing login rather than a bug in Workbench.
    """
    monkeypatch.setenv("HOME", "/home/someone")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    main([str(run.id)])

    assert os.environ["HOME"] == "/home/someone"
    assert os.environ["PATH"] == "/usr/bin:/bin"
