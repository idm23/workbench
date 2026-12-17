"""Which agent works a project, and where its work goes when the window runs out.

The failover is the part worth pinning. It moves real work between machines
that are not equally good at it, so what matters is that it moves only on the
backend's own word, says so where the run records it, and never moves a
conversation — a resume token means nothing to a backend that did not issue it,
and continuing somewhere else would look exactly like the agent forgetting
everything.
"""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from workbench.agents.protocol import AgentFinished
from workbench.database.base import Base
from workbench.database.db import make_engine
from workbench.database.models import Project, Run, RunEvent, Task, User
from workbench.database.states import RunEventKind, RunPhase, RunStatus
from workbench.jsontypes import json_str
from workbench.runs import lifecycle
from workbench.runs.choosing import Chosen, choose_backend
from workbench.runs.store import append_event, create_run, finish_run


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    """A session on an empty database, with no default backend set."""
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "data" / "test.db"))
    monkeypatch.delenv("WORKBENCH_AGENT_BACKEND", raising=False)
    engine = make_engine(f"sqlite+pysqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.fixture
def project(db: Session) -> Project:
    """A project with one task."""
    item = Project(user=User(name="ian"), owner="idm23", repo="workbench", github_url="u")
    db.add(Task(project=item, title="Add a healthz endpoint"))
    db.commit()
    return item


def a_limit(
    db: Session,
    project: Project,
    *,
    backend: str,
    status: str = "rejected",
    resets_in_hours: int = 3,
) -> Run:
    """A window reading, reported by a run of `backend` as one really is."""
    task = db.query(Task).filter_by(project_id=project.id).first()
    assert task is not None
    run = create_run(db, task, RunPhase.EXECUTE, backend=backend)
    finish_run(db, run, RunStatus.SUCCEEDED)
    resets_at = (datetime.now(UTC) + timedelta(hours=resets_in_hours)).timestamp()
    append_event(
        db,
        run.id,
        RunEventKind.NOTICE,
        {
            "text": "Rate limit",
            "rate_limit": {
                "status": status,
                "type": "five_hour",
                "utilization": 1.0,
                "resets_at": resets_at,
            },
        },
    )
    return run


def test_with_no_fallback_nothing_moves(db: Session, project: Project) -> None:
    """Waiting for a window is a perfectly reasonable thing to want, and the
    two backends are not interchangeable."""
    project.agent_backend = "claude"
    a_limit(db, project, backend="claude")

    assert choose_backend(db, project) == Chosen("claude")


def test_a_spent_window_sends_the_run_to_the_fallback(db: Session, project: Project) -> None:
    """A run goes to the fallback when the first backend's window is spent."""
    project.agent_backend = "claude"
    project.fallback_backend = "local"
    a_limit(db, project, backend="claude")

    picked = choose_backend(db, project)

    assert picked.backend == "local"
    assert picked.reason is not None
    assert "5-hour limit" in picked.reason
    assert "Running on local" in picked.reason


def test_the_reason_says_when_the_window_comes_back(db: Session, project: Project) -> None:
    """The reason says when the window comes back."""
    project.agent_backend = "claude"
    project.fallback_backend = "local"
    a_limit(db, project, backend="claude", resets_in_hours=3)

    reason = choose_backend(db, project).reason

    assert reason is not None
    assert "back in" in reason


def test_an_unspent_window_stays_where_it_was(db: Session, project: Project) -> None:
    """An unspent window stays where it was."""
    project.agent_backend = "claude"
    project.fallback_backend = "local"
    a_limit(db, project, backend="claude", status="allowed")

    assert choose_backend(db, project).backend == "claude"


def test_only_the_backends_own_word_moves_work(db: Session, project: Project) -> None:
    """`allowed_warning` is the backend saying it is close, not that it is
    done. Moving on a threshold of ours would move work on a guess."""
    project.agent_backend = "claude"
    project.fallback_backend = "local"
    a_limit(db, project, backend="claude", status="allowed_warning")

    assert choose_backend(db, project).backend == "claude"


def test_a_window_that_has_since_reset_does_not_move_anything(
    db: Session, project: Project
) -> None:
    """A window that has reset since does not move the run."""
    project.agent_backend = "claude"
    project.fallback_backend = "local"
    a_limit(db, project, backend="claude", resets_in_hours=-2)

    assert choose_backend(db, project).backend == "claude"


def test_another_backends_limit_is_not_this_ones(db: Session, project: Project) -> None:
    """A Claude window says nothing about a GPU. Treating one machine's limit
    as another's would move work for no reason at all."""
    project.agent_backend = "claude"
    project.fallback_backend = "local"
    a_limit(db, project, backend="local")

    assert choose_backend(db, project).backend == "claude"


def test_a_fallback_this_machine_does_not_have_is_ignored(
    db: Session, project: Project, caplog: pytest.LogCaptureFixture
) -> None:
    """A fallback this machine does not have is ignored."""
    project.agent_backend = "claude"
    project.fallback_backend = "gpt-9"
    a_limit(db, project, backend="claude")

    with caplog.at_level("WARNING"):
        assert choose_backend(db, project).backend == "claude"

    assert "gpt-9" in caplog.text


def test_a_backend_cannot_fall_back_to_itself(db: Session, project: Project) -> None:
    """A backend cannot fall back to itself."""
    project.agent_backend = "claude"
    project.fallback_backend = "claude"
    a_limit(db, project, backend="claude")

    assert choose_backend(db, project) == Chosen("claude")


def test_the_machine_default_is_what_gets_moved_when_nothing_is_chosen(
    db: Session, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The machine default is what gets moved when nothing is chosen."""
    monkeypatch.setenv("WORKBENCH_AGENT_BACKEND", "claude")
    project.fallback_backend = "local"
    a_limit(db, project, backend="claude")

    assert choose_backend(db, project).backend == "local"


# --- What the page and the run record ---------------------------------------


def test_a_moved_run_says_so_in_its_own_events(
    db: Session, project: Project, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A run that quietly went somewhere else is a result someone will later
    try to explain from the wrong premise."""
    from workbench.runs.lifecycle import start_run

    project.agent_backend = "claude"
    project.fallback_backend = "local"
    a_limit(db, project, backend="claude")
    task = db.query(Task).filter_by(project_id=project.id).first()
    assert task is not None

    monkeypatch.setattr(lifecycle, "_launch", lambda db, run, executor: run)
    started = start_run(db, task, RunPhase.EXECUTE)

    assert isinstance(started, Run)
    assert started.backend == "local"
    notices = [
        json_str(event.payload.get("text"))
        for event in db.query(RunEvent).filter_by(run_id=started.id).all()
    ]
    assert any("Running on local" in text for text in notices)


def test_an_explicitly_chosen_backend_is_never_second_guessed(
    db: Session, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asking for one is a decision, not a preference to be improved on."""
    from workbench.runs.lifecycle import start_run

    project.agent_backend = "claude"
    project.fallback_backend = "local"
    a_limit(db, project, backend="claude")
    task = db.query(Task).filter_by(project_id=project.id).first()
    assert task is not None

    monkeypatch.setattr(lifecycle, "_launch", lambda db, run, executor: run)
    started = start_run(db, task, RunPhase.EXECUTE, backend="claude")

    assert isinstance(started, Run)
    assert started.backend == "claude"


def test_continuing_a_run_never_moves_it(
    db: Session, project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resume token means nothing to a backend that did not issue it, so
    failing over mid-conversation would start cold in the same worktree and
    look, from outside, exactly like the agent forgetting everything."""
    from workbench.runs.lifecycle import continue_run

    project.agent_backend = "claude"
    project.fallback_backend = "local"
    a_limit(db, project, backend="claude")
    task = db.query(Task).filter_by(project_id=project.id).first()
    assert task is not None
    source = create_run(db, task, RunPhase.EXECUTE, backend="claude")
    finish_run(db, source, RunStatus.SUCCEEDED, usage=AgentFinished("", resume_token="session-abc"))

    monkeypatch.setattr(lifecycle, "_launch", lambda db, run, executor: run)
    continued = continue_run(db, source, message="carry on")

    assert isinstance(continued, Run)
    assert continued.backend == "claude"


def test_a_hosted_backend_wants_no_worker_node() -> None:
    """The bug this pins down killed every Claude run on a machine that had a
    worker node registered.

    The runner chose a node for *every* run and passed its URL and model into
    the request, so a Claude run was handed `http://<node>:11434/v1` and
    `qwen3:8b` and died on `model_not_found` before its first turn. The run's
    own event log carried both halves of the contradiction one line apart:
    "Backend claude, billing subscription" directly above "Serving this run
    from homebox-node-1 ... serving qwen3:8b".

    `AgentRequest.endpoint` already documented the right answer - "None means
    you decide, which is what every backend that talks to a hosted service will
    always get" - so the code disagreed with its own stated contract.
    """
    from workbench.agents.registry import UnknownBackend, get_backend

    backend = get_backend("claude")
    assert not isinstance(backend, UnknownBackend)
    assert backend.wants_endpoint is False


def test_the_local_backend_wants_one() -> None:
    """The whole point of that backend: it talks to whichever
    OpenAI-compatible server the runner picked, possibly on another machine."""
    from workbench.agents.registry import UnknownBackend, get_backend

    backend = get_backend("local")
    assert not isinstance(backend, UnknownBackend)
    assert backend.wants_endpoint is True
