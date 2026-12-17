"""Typing into a run while it goes, reading one back, and talking to a project."""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from run_routes_support import FakeExecutor, a_finished_run, a_task
from sqlalchemy.orm import Session

from workbench.database.models import Project, Run, RunEvent, RunInput
from workbench.database.states import RunEventKind, RunPhase


def _running_run(session: Session) -> Run:
    from workbench.database.states import RunPhase
    from workbench.runs.store import create_run, mark_running

    run = create_run(session, a_task(session), RunPhase.EXECUTE, backend="claude")
    mark_running(session, run)
    return run


# --- Typing into a run while it goes -------------------------------------------


def test_sending_a_message_queues_it_and_logs_it(client: TestClient, session: Session) -> None:
    """Sending a message queues it and logs it."""
    from workbench.database.models import RunEvent, RunInput
    from workbench.database.states import RunEventKind

    run = _running_run(session)

    response = client.post(f"/runs/{run.id}/message", data={"body": "also check the tests"})

    assert response.status_code == 303
    queued = session.query(RunInput).filter_by(run_id=run.id).one()
    assert queued.body == "also check the tests"
    logged = session.query(RunEvent).filter_by(run_id=run.id, kind=RunEventKind.INPUT).one()
    assert logged.payload == {"text": "also check the tests"}


def test_sending_an_empty_message_is_refused(client: TestClient, session: Session) -> None:
    """Sending an empty message is refused."""
    run = _running_run(session)

    response = client.post(f"/runs/{run.id}/message", data={"body": "   "})

    assert "Type+something" in response.headers["location"]


def test_sending_a_message_to_a_run_that_is_not_running_is_refused(
    client: TestClient, session: Session
) -> None:
    """Sending a message to a run that is not running is refused."""
    run = a_finished_run(session)

    response = client.post(f"/runs/{run.id}/message", data={"body": "hello"})

    assert "not+active" in response.headers["location"]


def test_sending_a_message_to_a_missing_run_is_404(client: TestClient, session: Session) -> None:
    """Sending a message to a missing run is a 404."""
    assert client.post("/runs/999/message", data={"body": "hello"}).status_code == 404


def test_a_running_conversation_offers_to_send_a_message(
    client: TestClient, session: Session
) -> None:
    """A running conversation offers to send a message."""
    run = _conversation(session)

    page = client.get(f"/runs/{run.id}").text

    assert f'action="/runs/{run.id}/message"' in page
    assert ">Send<" in page


def test_a_finished_run_does_not_offer_to_send_a_message(
    client: TestClient, session: Session
) -> None:
    """A finished run does not offer to send a message."""
    run = a_finished_run(session)

    page = client.get(f"/runs/{run.id}").text

    assert "/message" not in page


def _conversation(session: Session, *, running: bool = True) -> Run:
    """A task conversation — now the only kind of run that takes messages."""
    from workbench.runs.store import create_task_conversation, mark_running

    run = create_task_conversation(session, a_task(session), backend="claude")
    if running:
        mark_running(session, run)
    return run


def _reply_form(page: str) -> str:
    """The reply form's opening tag, or "" when the page has none."""
    match = re.search(r'<form[^>]*id="reply"[^>]*>', page)
    return match.group(0) if match else ""


def test_a_queued_conversation_renders_the_message_box_hidden_rather_than_not_at_all(
    client: TestClient, session: Session
) -> None:
    """The bug this fixes, and the reason it was invisible.

    Starting a conversation redirects here the instant the row exists, while
    the run is still queued and the runner is a process systemd has only just
    been asked to start. A form that is only *rendered* once the run is
    running is therefore a form nobody ever sees: the stream appends events
    and never re-renders the page, so the box arrived only for whoever
    happened to reload mid-run.
    """
    run = _conversation(session, running=False)

    page = client.get(f"/runs/{run.id}").text

    assert f'action="/runs/{run.id}/message"' in page
    assert "hidden" in _reply_form(page)


def test_a_running_conversation_shows_the_message_box_straight_away(
    client: TestClient, session: Session
) -> None:
    """Rendered hidden only while there is nothing listening yet."""
    run = _conversation(session)

    form = _reply_form(client.get(f"/runs/{run.id}").text)

    assert form, "the run page rendered no reply form at all"
    assert "hidden" not in form


def test_the_page_reveals_the_message_box_from_the_stream(
    client: TestClient, session: Session
) -> None:
    """The other half: without this listener the form stays hidden forever,
    because the only reload this page does is the one when the run ends."""
    run = _conversation(session, running=False)

    page = client.get(f"/runs/{run.id}").text

    assert 'source.addEventListener("status"' in page
    assert "reply.hidden" in page


def test_a_running_plan_or_execute_run_offers_no_message_box(
    client: TestClient, session: Session
) -> None:
    """It ends the moment the agent is done rather than listening, so a box
    here would take a message nothing would ever read."""
    run = _running_run(session)

    page = client.get(f"/runs/{run.id}").text

    assert _reply_form(page) == ""
    assert "/message" not in page


def test_a_finished_run_offers_to_be_continued(client: TestClient, session: Session) -> None:
    """The other half of ending promptly: a dialog is a deliberate act."""
    run = a_finished_run(session)
    run.resume_token = "session-abc"
    session.commit()

    page = client.get(f"/runs/{run.id}").text

    assert f'action="/runs/{run.id}/continue"' in page


def test_a_finished_run_with_no_session_offers_nothing_to_continue(
    client: TestClient, session: Session
) -> None:
    """Resuming nothing answers from no context at all, which looks identical
    from the outside and is much worse than saying there is nothing there."""
    run = a_finished_run(session)

    page = client.get(f"/runs/{run.id}").text

    assert "/continue" not in page


def test_continuing_a_finished_run_starts_a_conversation_on_its_task(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """Continuing a finished run starts a conversation on its task."""
    run = a_finished_run(session)
    run.resume_token = "session-abc"
    session.commit()

    response = client.post(f"/runs/{run.id}/continue")

    started = session.query(Run).order_by(Run.id.desc()).first()
    assert started is not None and started.id != run.id
    assert started.phase is RunPhase.CONVERSATION
    assert started.task_id == run.task_id
    # Scoped to the task, never offered as the project's own conversation.
    assert started.project_id is None
    assert response.headers["location"] == f"/runs/{started.id}"


def test_continuing_a_run_that_never_finished_is_refused(
    client: TestClient, session: Session
) -> None:
    """Continuing a run that never finished is refused."""
    run = _running_run(session)
    run.resume_token = "session-abc"
    session.commit()

    response = client.post(f"/runs/{run.id}/continue")

    assert "not+finished" in response.headers["location"]


def test_continuing_with_a_typed_message_seeds_the_new_run(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """Continuing with a typed message seeds the new run."""
    run = a_finished_run(session)
    run.resume_token = "session-abc"
    session.commit()

    response = client.post(
        f"/runs/{run.id}/continue", data={"message": "Please check CI on this branch."}
    )

    started = session.query(Run).order_by(Run.id.desc()).first()
    assert started is not None
    assert started.seed_message == "Please check CI on this branch."
    assert response.headers["location"] == f"/runs/{started.id}"


def test_continuing_with_the_split_shortcut_seeds_the_canned_message(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """Continuing with the split shortcut seeds the canned message."""
    from workbench.agents.prompts import SPLIT_SHORTCUT

    run = a_finished_run(session)
    run.resume_token = "session-abc"
    session.commit()

    client.post(f"/runs/{run.id}/continue", data={"shortcut": "split"})

    started = session.query(Run).order_by(Run.id.desc()).first()
    assert started is not None
    assert started.seed_message == SPLIT_SHORTCUT


def test_continuing_with_the_check_ci_shortcut_seeds_the_canned_message(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """Continuing with the Check CI shortcut seeds the canned message."""
    from workbench.agents.prompts import CHECK_CI_SHORTCUT

    run = a_finished_run(session)
    run.resume_token = "session-abc"
    session.commit()

    client.post(f"/runs/{run.id}/continue", data={"shortcut": "check_ci"})

    started = session.query(Run).order_by(Run.id.desc()).first()
    assert started is not None
    assert started.seed_message == CHECK_CI_SHORTCUT


def test_continuing_with_neither_field_still_seeds_nothing(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """The bare-click path that already existed must keep working unchanged."""
    run = a_finished_run(session)
    run.resume_token = "session-abc"
    session.commit()

    client.post(f"/runs/{run.id}/continue")

    started = session.query(Run).order_by(Run.id.desc()).first()
    assert started is not None
    assert started.seed_message is None


# --- Reading a run back --------------------------------------------------------


def test_a_run_page_renders_what_happened(client: TestClient, session: Session) -> None:
    """A run page renders what happened."""
    run = a_finished_run(session)

    page = client.get(f"/runs/{run.id}").text

    assert "Looking at the code." in page
    assert "Added the tests." in page
    assert "a.py" in page


def test_the_page_renders_without_the_stream(client: TestClient, session: Session) -> None:
    """A run read back a week later has no stream to open."""
    run = a_finished_run(session)

    page = client.get(f"/runs/{run.id}").text

    assert "EventSource" not in page


def test_a_live_run_page_opens_a_stream_from_where_it_got_to(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """A live run page opens a stream from where it got to."""
    client.post(f"/tasks/{a_task(session).id}/runs", data={"phase": "plan"})
    run = session.query(Run).one()

    page = client.get(f"/runs/{run.id}").text

    assert "EventSource" in page
    assert f"/runs/{run.id}/events?after=" in page


def test_the_reported_cost_is_labelled_as_not_a_bill(client: TestClient, session: Session) -> None:
    """Under a subscription it is a token valuation, not money charged."""
    run = a_finished_run(session)
    run.total_cost_usd = 0.42
    session.commit()

    assert "not an amount charged" in client.get(f"/runs/{run.id}").text


def test_a_missing_run_is_a_404(client: TestClient, session: Session) -> None:
    """A missing run is a 404."""
    assert client.get("/runs/999").status_code == 404


def test_the_stream_is_served_as_server_sent_events(client: TestClient, session: Session) -> None:
    """The stream is served as server-sent events."""
    run = a_finished_run(session)

    response = client.get(f"/runs/{run.id}/events")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    # Without this a buffering proxy waits for the whole response, which is
    # the one thing streaming cannot survive.
    assert response.headers["x-accel-buffering"] == "no"


def test_the_stream_replays_the_whole_log(client: TestClient, session: Session) -> None:
    """The stream replays the whole log."""
    run = a_finished_run(session)

    body = client.get(f"/runs/{run.id}/events").text

    assert "Looking at the code." in body
    assert body.count("\nevent: ") >= 3
    assert "event: end" in body


def test_the_stream_resumes_from_the_last_event_id_header(
    client: TestClient, session: Session
) -> None:
    """What a browser sends by itself on reconnect."""
    run = a_finished_run(session)

    body = client.get(f"/runs/{run.id}/events", headers={"Last-Event-ID": "2"}).text

    assert "Looking at the code." not in body
    assert "id: 3" in body


def test_the_after_parameter_resumes_too(client: TestClient, session: Session) -> None:
    """What the page uses on first load, having already rendered the past."""
    run = a_finished_run(session)

    body = client.get(f"/runs/{run.id}/events?after=2").text

    assert "Looking at the code." not in body


def a_project(session: Session) -> Project:
    """The one project there is."""
    return session.query(Project).one()


# --- Talking directly to a project ---------------------------------------------


def test_talking_to_a_project_starts_a_conversation(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """Talking to a project starts a conversation."""
    project = a_project(session)

    response = client.post(f"/projects/{project.id}/conversation")

    assert response.status_code == 303
    run = session.query(Run).one()
    assert response.headers["location"] == f"/runs/{run.id}"
    assert run.project_id == project.id
    assert run.task_id is None
    assert run.phase is RunPhase.CONVERSATION
    assert executor.started == [run.id]


def test_a_second_click_resumes_the_first_conversation_rather_than_duplicating(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """A second click resumes the first conversation rather than duplicating."""
    project = a_project(session)
    client.post(f"/projects/{project.id}/conversation")

    response = client.post(f"/projects/{project.id}/conversation")

    assert response.status_code == 303
    assert response.headers["location"] == "/runs/1"
    assert session.query(Run).count() == 1


def test_a_full_task_cap_still_lets_the_project_talk(
    client: TestClient, session: Session, executor: FakeExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The project's chat has a slot of its own."""
    monkeypatch.setenv("WORKBENCH_MAX_CONCURRENT_RUNS", "1")
    project = a_project(session)
    client.post(f"/tasks/{a_task(session).id}/runs", data={"phase": "plan"})

    response = client.post(f"/projects/{project.id}/conversation")

    assert "error=" not in response.headers["location"]


def test_talking_to_a_missing_project_is_a_404(client: TestClient, session: Session) -> None:
    """Talking to a missing project is a 404."""
    assert client.post("/projects/9999/conversation").status_code == 404


def test_nothing_offers_to_chat_before_the_project_is_cloned(
    client: TestClient, session: Session
) -> None:
    """There is nowhere for the conversation to run yet."""
    project = a_project(session)

    page = client.get(f"/projects/{project.id}").text

    assert f'action="/projects/{project.id}/chat"' not in page
    assert "Clone the repository first" in page


def test_a_cloned_project_has_a_chat_to_type_into(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """A cloned project has a chat to type into."""
    project = a_project(session)

    page = client.get(f"/projects/{project.id}").text

    assert f'action="/projects/{project.id}/chat"' in page


def test_the_first_message_starts_a_session_that_opens_with_it(
    client: TestClient, session: Session, cloned: Path, executor: FakeExecutor
) -> None:
    """No generic check-in turn: the agent sees what was typed as the opening."""
    project = a_project(session)

    response = client.post(
        f"/projects/{project.id}/chat",
        data={"message": "What is left to do?"},
        headers={"Accept": "application/json"},
    )

    assert response.status_code == 200
    run = session.get(Run, response.json()["run"])
    assert run is not None
    assert run.project_id == project.id
    assert run.phase is RunPhase.CONVERSATION
    assert run.seed_message == "What is left to do?"
    # First, and written before the runner was launched: the web process is
    # only certainly the run's one writer until then.
    first = session.query(RunEvent).filter_by(run_id=run.id).order_by(RunEvent.seq).first()
    assert first is not None
    assert first.seq == 1
    assert first.kind is RunEventKind.INPUT
    assert first.payload == {"text": "What is left to do?"}


def test_a_message_goes_into_the_session_already_running(
    client: TestClient, session: Session, cloned: Path, executor: FakeExecutor
) -> None:
    """A message goes into the session already running."""
    from workbench.runs.store import mark_running

    project = a_project(session)
    first = client.post(
        f"/projects/{project.id}/chat",
        data={"message": "Hello"},
        headers={"Accept": "application/json"},
    ).json()["run"]
    started = session.get(Run, first)
    assert started is not None
    mark_running(session, started)

    second = client.post(
        f"/projects/{project.id}/chat",
        data={"message": "And another thing"},
        headers={"Accept": "application/json"},
    ).json()["run"]

    assert second == first
    assert [row.body for row in session.query(RunInput).filter_by(run_id=first)] == [
        "And another thing"
    ]


def test_an_empty_message_is_refused(
    client: TestClient, session: Session, cloned: Path, executor: FakeExecutor
) -> None:
    """An empty message is refused."""
    project = a_project(session)

    response = client.post(
        f"/projects/{project.id}/chat",
        data={"message": "   "},
        headers={"Accept": "application/json"},
    )

    assert response.status_code == 409
    assert session.query(Run).count() == 0


def test_the_chat_form_works_without_script(
    client: TestClient, session: Session, cloned: Path, executor: FakeExecutor
) -> None:
    """The chat form works without script."""
    project = a_project(session)

    response = client.post(f"/projects/{project.id}/chat", data={"message": "Hello"})

    assert response.status_code == 303
    assert response.headers["location"] == f"/projects/{project.id}"


def test_the_page_streams_a_running_session_from_where_it_rendered(
    client: TestClient, session: Session, cloned: Path, executor: FakeExecutor
) -> None:
    """The page streams a running session from where it rendered."""
    project = a_project(session)
    run = client.post(
        f"/projects/{project.id}/chat",
        data={"message": "Hello"},
        headers={"Accept": "application/json"},
    ).json()["run"]

    page = client.get(f"/projects/{project.id}").text
    last = max(e.seq for e in session.query(RunEvent).filter_by(run_id=run))

    assert f'data-run="{run}"' in page
    assert f'data-after="{last}"' in page
    assert "Hello" in page


def test_a_project_scoped_run_page_renders_without_a_task(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """A project-scoped run page renders without a task."""
    from workbench.runs.store import mark_running

    project = a_project(session)
    client.post(f"/projects/{project.id}/conversation")
    run = session.query(Run).one()
    mark_running(session, run)

    page = client.get(f"/runs/{run.id}").text

    assert f"{project.owner}/{project.repo}" in page
    assert f"/projects/{project.id}" in page
    assert ">Send<" in page
