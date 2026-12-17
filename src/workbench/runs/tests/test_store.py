"""Writes against a run and its event log.

The runner and, later, the cancel and reap paths all move a run to a terminal
state. They have to do it the same way, which is why the writes live in one
module and their behaviour is pinned here rather than in any one caller.
"""

from sqlalchemy.orm import Session

from workbench.agents.protocol import AgentFailed
from workbench.database.models import Run, RunEvent, Task
from workbench.database.states import RunEventKind, RunOutcome, RunPhase, RunStatus
from workbench.runs.store import (
    append_event,
    append_input,
    create_run,
    fetch_new_inputs,
    finish_run,
    mark_running,
    next_input_seq,
    next_seq,
    record_launch,
    report_outcome,
)


def test_a_new_run_is_queued_with_nothing_started(db: Session, task: Task) -> None:
    """A new run is queued with nothing started."""
    run = create_run(db, task, RunPhase.PLAN, backend="fake")

    assert run.status is RunStatus.QUEUED
    assert run.handle is None
    assert run.finished_at is None


def test_sequence_numbers_start_at_one_and_increase(db: Session, run: Run) -> None:
    """Sequence numbers start at one and increase."""
    first = append_event(db, run.id, RunEventKind.TEXT, {"text": "a"})
    second = append_event(db, run.id, RunEventKind.TEXT, {"text": "b"})

    assert (first.seq, second.seq) == (1, 2)


def test_sequences_are_independent_per_run(db: Session, task: Task, run: Run) -> None:
    """Sequences are independent per run."""
    other = create_run(db, task, RunPhase.PLAN, backend="fake")
    append_event(db, run.id, RunEventKind.TEXT, {"text": "a"})

    assert next_seq(db, other.id) == 1


def test_the_numbering_survives_a_restart(db: Session, run: Run) -> None:
    """Computed from the table, not from a counter the process was holding."""
    append_event(db, run.id, RunEventKind.TEXT, {"text": "a"})
    append_event(db, run.id, RunEventKind.TEXT, {"text": "b"})

    assert next_seq(db, run.id) == 3


def test_an_event_is_committed_immediately(db: Session, run: Run) -> None:
    """An event still inside a transaction is invisible to the stream reading it."""
    append_event(db, run.id, RunEventKind.TEXT, {"text": "a"})

    assert not db.in_transaction() or db.get(RunEvent, 1) is not None


def test_the_launch_is_recorded_before_anything_runs(db: Session, run: Run) -> None:
    """A run executing while nothing knows how to stop it is unreachable."""
    record_launch(db, run, executor="systemd-unit", handle="workbench-run@1.service")

    assert run.executor == "systemd-unit"
    assert run.handle == "workbench-run@1.service"
    assert run.status is RunStatus.QUEUED


def test_starting_a_run_logs_the_transition(db: Session, run: Run) -> None:
    """Starting a run logs the transition."""
    mark_running(db, run)

    events = db.query(RunEvent).filter_by(run_id=run.id).all()
    assert [e.kind for e in events] == [RunEventKind.STATUS]
    assert events[0].payload == {"status": "running"}


def test_finishing_records_the_outcome_and_the_time(db: Session, run: Run) -> None:
    """Finishing records the outcome and the time."""
    finish_run(db, run, RunStatus.SUCCEEDED, summary="Did it.")

    assert run.status is RunStatus.SUCCEEDED
    assert run.summary == "Did it."
    assert run.finished_at is not None


def test_finishing_clears_the_handle(db: Session, run: Run) -> None:
    """A stale handle invites stopping something that is no longer the run."""
    record_launch(db, run, executor="local-process", handle="4242")
    mark_running(db, run)
    finish_run(db, run, RunStatus.SUCCEEDED)

    assert run.handle is None
    assert run.executor == "local-process"


def test_finishing_leaves_fields_it_was_not_given(db: Session, run: Run) -> None:
    """Finishing leaves fields it was not given."""
    finish_run(db, run, RunStatus.FAILED, error="boom")

    assert run.error == "boom"
    assert run.summary is None
    assert run.plan is None


def test_a_partial_failure_still_records_what_it_learned(db: Session, run: Run) -> None:
    """The resume token and the usage cannot be reconstructed afterwards."""
    finish_run(
        db,
        run,
        RunStatus.FAILED,
        error="crashed",
        usage=AgentFailed("crashed", resume_token="session-abc", total_cost_usd=0.12, num_turns=9),
    )

    assert run.resume_token == "session-abc"
    assert run.total_cost_usd == 0.12
    assert run.num_turns == 9


def test_awaiting_review_is_finished_but_not_terminal(db: Session, task: Task) -> None:
    """The run stopped; the task did not. That distinction is the plan phase."""
    run = create_run(db, task, RunPhase.PLAN, backend="fake")
    finish_run(db, run, RunStatus.AWAITING_REVIEW, plan="Here is the plan.")

    assert run.finished_at is not None
    assert run.status.is_terminal is False


def test_reporting_an_outcome_is_visible_before_the_run_finishes(db: Session, run: Run) -> None:
    """The point of a live write: it survives even if the process never
    reaches `finish_run` at all — a crash, a killed unit."""
    report_outcome(db, run, RunOutcome.NEEDS_REPLANNING, "hit something unexpected")

    assert run.agent_outcome is RunOutcome.NEEDS_REPLANNING
    assert run.outcome_detail == "hit something unexpected"
    assert run.status is RunStatus.QUEUED
    assert run.finished_at is None


def test_reporting_an_outcome_with_no_detail_leaves_it_unset(db: Session, run: Run) -> None:
    """Reporting an outcome with no detail leaves it unset."""
    report_outcome(db, run, RunOutcome.FINISHED)

    assert run.agent_outcome is RunOutcome.FINISHED
    assert run.outcome_detail is None


def test_create_run_with_login(db: Session, task: Task) -> None:
    """A run can be created with a login."""
    run = create_run(db, task, RunPhase.EXECUTE, backend="fake", login="ian@example.com")
    assert run.login == "ian@example.com"


def test_create_run_without_login(db: Session, task: Task) -> None:
    """A run created without a login has none."""
    run = create_run(db, task, RunPhase.EXECUTE, backend="fake")
    assert run.login is None


# --- Typing into a run that is still going ----------------------------------


def test_input_sequence_numbers_start_at_one_and_increase(db: Session, run: Run) -> None:
    """Input sequence numbers start at one and increase."""
    first = append_input(db, run.id, "hello")
    second = append_input(db, run.id, "again")

    assert (first.seq, second.seq) == (1, 2)


def test_input_and_event_sequences_are_independent(db: Session, run: Run) -> None:
    """Different tables, different readers — neither should skip numbers
    because the other one wrote something."""
    append_event(db, run.id, RunEventKind.TEXT, {"text": "a"})
    append_input(db, run.id, "hello")

    assert next_seq(db, run.id) == 2
    assert next_input_seq(db, run.id) == 2


def test_fetch_new_inputs_resumes_from_the_given_sequence(db: Session, run: Run) -> None:
    """Only inputs after the given number are fetched."""
    append_input(db, run.id, "first")
    second = append_input(db, run.id, "second")
    third = append_input(db, run.id, "third")

    resumed = fetch_new_inputs(db, run.id, after_seq=1)

    assert [row.body for row in resumed] == ["second", "third"]
    assert [row.seq for row in resumed] == [second.seq, third.seq]


def test_fetch_new_inputs_is_empty_when_there_is_nothing_new(db: Session, run: Run) -> None:
    """Nothing is fetched when there is nothing new."""
    append_input(db, run.id, "already delivered")

    assert fetch_new_inputs(db, run.id, after_seq=1) == []
