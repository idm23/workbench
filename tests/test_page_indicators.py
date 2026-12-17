"""The two things the task page says about work in progress.

Both answer a question someone asks from a phone without touching anything: is
an agent working on this right now, and how much of the account's rate-limit
window is left. Neither is derivable from the task rows, and both are the kind
of thing that quietly stops rendering when the data shape underneath it moves.
"""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from workbench.app import app
from workbench.database.base import Base
from workbench.database.db import get_db, make_engine
from workbench.database.models import Project, Run, RunEvent, Task, User
from workbench.database.states import RunEventKind, RunPhase, RunStatus


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    """A session on the database the app is reading."""
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "data" / "test.db"))
    engine = make_engine(f"sqlite+pysqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)

    def override() -> Iterator[Session]:
        db = Session(engine)
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override
    with Session(engine) as db:
        project = Project(
            user=User(name="ian"),
            owner="idm23",
            repo="workbench",
            github_url="https://github.com/idm23/workbench",
            default_branch="main",
        )
        db.add(Task(project=project, title="Write the runner"))
        db.add(Task(project=project, title="Something else"))
        db.commit()
        yield db
    app.dependency_overrides.clear()
    engine.dispose()


@pytest.fixture
def client(session: Session) -> TestClient:
    """The app, over the temporary database."""
    return TestClient(app)


def a_rate_limit_event(
    db: Session,
    *,
    window: str = "five_hour",
    status: str = "allowed",
    utilization: float | None = 0.4,
    hours: int = 2,
) -> Run:
    """A notice shaped the way the Claude adapter writes one.

    `utilization` is passed as None to model a real reading that omits it —
    which the one recorded on this machine does.
    """
    task = db.query(Task).first()
    assert task is not None
    run = Run(task_id=task.id, phase=RunPhase.EXECUTE, backend="claude", status=RunStatus.SUCCEEDED)
    db.add(run)
    db.commit()
    db.add(
        RunEvent(
            run_id=run.id,
            seq=1,
            kind=RunEventKind.NOTICE,
            payload={
                "text": f"Rate limit {status} ({window}).",
                "rate_limit": {
                    "status": status,
                    "type": window,
                    "utilization": utilization,
                    "resets_at": int((datetime.now(UTC) + timedelta(hours=hours)).timestamp()),
                },
            },
        )
    )
    db.commit()
    return run


def a_run(
    db: Session,
    *,
    title: str = "Write the runner",
    status: RunStatus = RunStatus.RUNNING,
    phase: RunPhase = RunPhase.EXECUTE,
) -> Run:
    """A run on the task with this title."""
    task = db.query(Task).filter_by(title=title).one()
    run = Run(task_id=task.id, phase=phase, backend="claude", status=status)
    db.add(run)
    db.commit()
    return run


def _squashed(page: str) -> str:
    """Collapse whitespace, so an assertion is not about template indentation."""
    return " ".join(page.split())


def project_page(client: TestClient, session: Session) -> str:
    """The one project's page."""
    project = session.query(Project).one()
    response = client.get(f"/projects/{project.id}")
    assert response.status_code == 200
    return response.text


# --- Rate limits -----------------------------------------------------------


def test_the_panel_is_there_before_any_run_has_reported(
    client: TestClient, session: Session
) -> None:
    """Someone checks this *before* starting a run, so it cannot appear only after."""
    page = project_page(client, session)

    assert "Rate limits" in page
    assert "No reading yet" in page


def test_a_reading_is_shown_as_a_percentage(client: TestClient, session: Session) -> None:
    """A reading is shown as a percentage."""
    a_rate_limit_event(session, utilization=0.42)

    page = project_page(client, session)

    assert "42% used" in page
    assert "5-hour" in page


def test_the_reset_time_is_shown(client: TestClient, session: Session) -> None:
    """The reset time is shown."""
    a_rate_limit_event(session, hours=2)

    assert "resets in" in project_page(client, session)


def test_a_window_near_its_limit_is_marked(client: TestClient, session: Session) -> None:
    """A window near its limit is marked."""
    a_rate_limit_event(session, utilization=0.9)

    assert 'class="limit warning"' in project_page(client, session)


def test_a_rejected_window_is_marked_more_strongly(client: TestClient, session: Session) -> None:
    """The backend saying `rejected` beats any threshold of ours."""
    a_rate_limit_event(session, status="rejected", utilization=1.0)

    assert 'class="limit exhausted"' in project_page(client, session)


def test_only_the_newest_reading_for_a_window_is_shown(
    client: TestClient, session: Session
) -> None:
    """Only the newest reading for a window is shown."""
    a_rate_limit_event(session, utilization=0.2)
    a_rate_limit_event(session, utilization=0.8)

    page = project_page(client, session)

    assert "80% used" in page
    assert "20% used" not in page


def test_separate_windows_are_shown_separately(client: TestClient, session: Session) -> None:
    """Separate windows are shown separately."""
    a_rate_limit_event(session, window="five_hour", utilization=0.3)
    a_rate_limit_event(session, window="seven_day", utilization=0.6)

    page = project_page(client, session)

    assert "5-hour" in page
    assert "7-day" in page


def test_the_panel_appears_on_the_other_pages_too(client: TestClient, session: Session) -> None:
    """The window belongs to the account, so it is not a property of one project."""
    a_rate_limit_event(session, utilization=0.5)

    assert "Rate limits" in client.get("/").text
    assert "Rate limits" in client.get(f"/users/{session.query(User).one().id}").text


def test_an_ordinary_notice_is_not_mistaken_for_a_reading(
    client: TestClient, session: Session
) -> None:
    """An ordinary notice is not mistaken for a reading."""
    task = session.query(Task).first()
    assert task is not None
    run = Run(task_id=task.id, phase=RunPhase.PLAN, backend="claude", status=RunStatus.SUCCEEDED)
    session.add(run)
    session.commit()
    session.add(
        RunEvent(run_id=run.id, seq=1, kind=RunEventKind.NOTICE, payload={"text": "Just a notice."})
    )
    session.commit()

    assert "No reading yet" in project_page(client, session)


# --- Tasks being worked ----------------------------------------------------


def test_a_task_with_no_run_carries_no_marker(client: TestClient, session: Session) -> None:
    """A task with no run has no marker."""
    page = project_page(client, session)

    assert 'class="pip"' not in page
    assert "</span>" in page  # the page did render badges, just not an activity one


def test_a_running_execute_run_marks_its_task(client: TestClient, session: Session) -> None:
    """A running execute run marks its task."""
    a_run(session, status=RunStatus.RUNNING, phase=RunPhase.EXECUTE)

    page = project_page(client, session)

    assert "working</a>" in _squashed(page)
    assert 'class="pip"' in page


def test_a_running_plan_run_says_planning_instead(client: TestClient, session: Session) -> None:
    """The phase is the part a person cares about."""
    a_run(session, status=RunStatus.RUNNING, phase=RunPhase.PLAN)

    assert "planning</a>" in _squashed(project_page(client, session))


def test_a_queued_run_is_marked_but_not_as_live(client: TestClient, session: Session) -> None:
    """A queued run is marked but not as live."""
    a_run(session, status=RunStatus.QUEUED)

    page = project_page(client, session)

    assert "queued</a>" in _squashed(page)
    assert 'class="status live"' not in page


def test_a_plan_waiting_on_a_person_is_marked(client: TestClient, session: Session) -> None:
    """The state most easily forgotten: nothing else on the page says so."""
    a_run(session, status=RunStatus.AWAITING_REVIEW, phase=RunPhase.PLAN)

    assert "review</a>" in _squashed(project_page(client, session))


def test_a_finished_run_leaves_no_marker(client: TestClient, session: Session) -> None:
    """A finished run leaves no marker."""
    a_run(session, status=RunStatus.SUCCEEDED)

    assert 'class="pip"' not in project_page(client, session)


def test_a_failed_run_is_marked_and_offers_a_retry(client: TestClient, session: Session) -> None:
    """A run that failed for a reason unrelated to the work — a rate limit,
    a dropped connection — still has a resume token worth not losing."""
    a_run(session, status=RunStatus.FAILED, phase=RunPhase.EXECUTE)

    page = project_page(client, session)

    assert "failed</a>" in _squashed(page)
    assert 'class="status failed"' in page
    assert ">Retry<" in page


def test_retrying_a_failed_run_uses_its_own_phase(client: TestClient, session: Session) -> None:
    """Not "plan" by default — a failed execute run should retry execute."""
    a_run(session, status=RunStatus.FAILED, phase=RunPhase.EXECUTE)

    page = project_page(client, session)

    i = page.find(">Retry<")
    assert 'value="execute"' in page[max(0, i - 300) : i]


def test_only_the_task_being_worked_is_marked(client: TestClient, session: Session) -> None:
    """Only the task being worked is marked."""
    a_run(session, title="Write the runner", status=RunStatus.RUNNING)

    page = project_page(client, session)

    assert page.count('class="pip"') == 1


def test_the_newest_run_decides_what_is_shown(client: TestClient, session: Session) -> None:
    """The newest run decides what is shown."""
    a_run(session, status=RunStatus.AWAITING_REVIEW, phase=RunPhase.PLAN)
    a_run(session, status=RunStatus.RUNNING, phase=RunPhase.EXECUTE)

    assert "working</a>" in _squashed(project_page(client, session))


def test_the_marker_carries_a_word_and_not_only_a_colour(
    client: TestClient, session: Session
) -> None:
    """Colour alone is not an indicator someone can necessarily read."""
    a_run(session, status=RunStatus.RUNNING)

    assert "working</a>" in _squashed(project_page(client, session))


def test_a_reading_with_no_percentage_still_says_something(
    client: TestClient, session: Session
) -> None:
    """`utilization` is optional in the protocol, and really is absent sometimes.

    The one rate-limit record on this machine carries a status, a window, and a
    reset time with no number at all. Showing the raw `allowed` there would be
    worse than useless.
    """
    a_rate_limit_event(session, utilization=None, status="rejected")

    page = project_page(client, session)

    assert "limit reached" in page
    assert 'role="meter"' not in page


def test_a_reading_with_no_percentage_still_marks_the_level(
    client: TestClient, session: Session
) -> None:
    """The backend's own status is enough to colour it, with or without a number."""
    a_rate_limit_event(session, utilization=None, status="allowed_warning")

    assert 'class="limit warning"' in project_page(client, session)


def test_the_panel_says_how_old_the_reading_is(client: TestClient, session: Session) -> None:
    """These refresh only when something talks to the backend, so age is the point."""
    a_rate_limit_event(session)

    assert "as of" in project_page(client, session)


# --- Discuss / Split / Check CI on the tree ---------------------------------


def a_finished_run(
    db: Session,
    *,
    plan: str | None = None,
    pr_url: str | None = None,
    resume_token: str | None = "session-abc",
    title: str = "Write the runner",
) -> Run:
    """A run someone could reopen: it has stopped, and it left a session."""
    run = a_run(db, status=RunStatus.SUCCEEDED, title=title)
    run.resume_token = resume_token
    run.plan = plan
    run.pr_url = pr_url
    db.commit()
    return run


def test_a_finished_run_can_be_discussed_from_the_tree(
    client: TestClient, session: Session
) -> None:
    """The gap this closes: a succeeded run is not marked on the tree, so
    until now a task whose work was done offered no way back to the agent
    that did it."""
    run = a_finished_run(session)

    page = _squashed(project_page(client, session))

    assert f'data-open-discuss data-run="{run.id}"' in page
    assert ">Discuss<" in page


def test_a_plan_can_be_split_from_the_tree(client: TestClient, session: Session) -> None:
    """A plan can be split from the tree."""
    run = a_finished_run(session, plan="## Plan\n\nDo the thing.")

    page = _squashed(project_page(client, session))

    assert f'action="/runs/{run.id}/continue"' in page
    assert 'name="shortcut" value="split"' in page
    assert ">Split<" in page


def test_a_run_with_no_plan_offers_no_split(client: TestClient, session: Session) -> None:
    """There is nothing to split."""
    a_finished_run(session)

    assert ">Split<" not in _squashed(project_page(client, session))


def test_check_ci_appears_once_there_is_a_pull_request(
    client: TestClient, session: Session
) -> None:
    """Check CI appears once there is a pull request."""
    a_finished_run(session, pr_url="https://github.com/idm23/workbench/pull/1")

    page = _squashed(project_page(client, session))

    assert ">Check CI<" in page
    assert 'name="shortcut" value="check_ci"' in page


def test_no_pull_request_means_no_check_ci(client: TestClient, session: Session) -> None:
    """Without a pull request, Check CI is not offered."""
    a_finished_run(session)

    assert ">Check CI<" not in _squashed(project_page(client, session))


def test_a_run_that_left_no_session_offers_nothing_to_talk_to(
    client: TestClient, session: Session
) -> None:
    """A conversation with no session answers from no context at all, which
    looks identical from the outside and is much worse."""
    a_finished_run(session, resume_token=None)

    page = _squashed(project_page(client, session))

    # The attribute pair, not the bare word: the page's scripts name
    # `data-open-discuss` too.
    assert "data-open-discuss data-run=" not in page


def test_the_dialog_is_rendered_once_for_the_whole_page(
    client: TestClient, session: Session
) -> None:
    """One dialog pointed at whichever run opened it — a dialog per row would
    be dozens of identical forms in the markup."""
    a_finished_run(session)
    a_finished_run(session, title="Something else")

    page = _squashed(project_page(client, session))

    assert page.count('<dialog id="discuss-dialog">') == 1
    assert page.count("data-open-discuss data-run=") == 2


def test_the_dialog_is_there_before_anything_is_discussable(
    client: TestClient, session: Session
) -> None:
    """The poll swaps a fresh tree in without reloading, and that tree can
    bring the first Discuss button with it. The dialog it opens has to be on
    the page already."""
    page = _squashed(project_page(client, session))

    assert "data-open-discuss data-run=" not in page
    assert '<dialog id="discuss-dialog">' in page


def test_a_question_is_shown_on_the_tree_with_an_answer_button(
    client: TestClient, session: Session
) -> None:
    """The row shows what was asked, next to the button that answers it —
    rather than a badge you have to open a run page to understand."""
    run = a_run(session, status=RunStatus.AWAITING_ANSWER)
    run.resume_token = "session-abc"
    run.outcome_detail = "Should this replace the old endpoint, or sit beside it?"
    session.commit()

    page = _squashed(project_page(client, session))

    assert "Should this replace the old endpoint, or sit beside it?" in page
    assert ">Answer<" in page
    assert f'data-open-discuss data-run="{run.id}"' in page


def test_a_question_does_not_offer_approve(client: TestClient, session: Session) -> None:
    """A plan wants approving; a question wants answering. Sharing a status
    would have meant sharing a button."""
    run = a_run(session, status=RunStatus.AWAITING_ANSWER, phase=RunPhase.PLAN)
    run.outcome_detail = "Which shape did you want?"
    session.commit()

    page = _squashed(project_page(client, session))

    assert ">Approve" not in page
    assert ">Answer<" in page


# --- Finished tasks -----------------------------------------------------------


def test_finished_tasks_are_marked_and_counted(client: TestClient, session: Session) -> None:
    """Hidden by CSS until asked for, so the page carries them and says how many."""
    from workbench.database.states import TaskStatus

    session.query(Task).filter_by(title="Something else").one().status = TaskStatus.DONE
    session.commit()

    page = _squashed(project_page(client, session))

    assert page.count('class="finished"') == 1
    assert "Show 1 finished" in page


def test_nothing_finished_offers_no_toggle(client: TestClient, session: Session) -> None:
    """With nothing finished, there is no toggle to show it."""
    assert "data-toggle-finished>" not in project_page(client, session)
