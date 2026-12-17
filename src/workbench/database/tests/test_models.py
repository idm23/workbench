"""Schema behaviour that is easy to get silently wrong.

SQLite ignores foreign keys unless a pragma turns them on, so the cascade in
the model definition is not self-evidently in force. These tests check the
constraints actually bite at runtime rather than just existing in the DDL.
"""

from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from workbench.agents.tests.helpers import at
from workbench.config.runs import DEFAULT_BACKEND
from workbench.database.base import Base
from workbench.database.db import make_engine
from workbench.database.models import Project, Run, RunEvent, Task, User
from workbench.database.states import RunEventKind, RunPhase, RunStatus, TaskStatus


@pytest.fixture
def session(tmp_path: Path) -> Iterator[Session]:
    """A session on an empty database."""
    engine = make_engine(f"sqlite+pysqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _project(user: User, url: str = "https://github.com/idm23/workbench") -> Project:
    return Project(user=user, owner="idm23", repo="workbench", github_url=url)


def test_user_owns_projects(session: Session) -> None:
    """A user's projects are reached from the user."""
    user = User(name="ian")
    session.add(_project(user))
    session.commit()

    owner = session.get(User, user.id)
    assert owner is not None
    assert owner.projects[0].repo == "workbench"


def test_created_at_is_populated_automatically(session: Session) -> None:
    """A new row records when it was made."""
    user = User(name="ian")
    session.add(user)
    session.commit()

    assert user.created_at is not None


def test_same_repo_twice_for_one_user_is_rejected(session: Session) -> None:
    """One user cannot add the same repository twice."""
    user = User(name="ian")
    session.add_all([_project(user), _project(user)])

    with pytest.raises(IntegrityError):
        session.commit()


def test_two_users_may_each_add_the_same_repo(session: Session) -> None:
    """Two users may each add the same repository."""
    session.add_all([_project(User(name="ian")), _project(User(name="jake"))])
    session.commit()

    assert session.query(Project).count() == 2


def test_duplicate_user_name_is_rejected(session: Session) -> None:
    """Two users cannot have the same name."""
    session.add_all([User(name="ian"), User(name="ian")])

    with pytest.raises(IntegrityError):
        session.commit()


def test_deleting_a_user_deletes_their_projects(session: Session) -> None:
    """Deleting a user deletes their projects."""
    user = User(name="ian")
    session.add(_project(user))
    session.commit()

    session.delete(user)
    session.commit()

    assert session.query(Project).count() == 0


def test_foreign_keys_are_enforced(session: Session) -> None:
    """Guards the PRAGMA in db.py — without it SQLite accepts this silently."""
    session.add(
        Project(
            user_id=9999,
            owner="idm23",
            repo="workbench",
            github_url="https://github.com/idm23/workbench",
        )
    )

    with pytest.raises(IntegrityError):
        session.commit()


# --- Tasks, runs, and events -------------------------------------------------
#
# The chain is projects -> tasks -> runs -> run_events, cascading at every link.
# Deleting a project has to take a whole tree of tasks and their entire run
# history with it; getting that wrong leaves orphaned rows no page will show
# again, which is invisible until the database is opened by hand.


def _task(project: Project, title: str = "Do the thing", **kwargs: object) -> Task:
    return Task(project=project, title=title, **kwargs)


@pytest.fixture
def project(session: Session) -> Project:
    """A project, with its user."""
    project = _project(User(name="ian"))
    session.add(project)
    session.commit()
    return project


def test_task_defaults_to_open_at_the_top_level(session: Session, project: Project) -> None:
    """A new task is open, with no parent."""
    task = _task(project)
    session.add(task)
    session.commit()

    assert task.status == TaskStatus.OPEN
    assert task.position == 0
    assert task.parent_id is None


def test_status_is_stored_as_its_value_not_its_member_name(
    session: Session, project: Project
) -> None:
    """The database, the rendered HTML, and the CSS class all read `done`."""
    task = _task(project, status=TaskStatus.DONE)
    session.add(task)
    session.commit()

    stored = session.execute(
        text("SELECT status FROM tasks WHERE id = :id"), {"id": task.id}
    ).scalar_one()

    assert stored == "done"


def test_status_comes_back_as_an_enum(session: Session, project: Project) -> None:
    """A status read from the database is an enum member."""
    task = _task(project, status=TaskStatus.BLOCKED)
    session.add(task)
    session.commit()
    session.expire_all()

    reloaded = session.get(Task, task.id)
    assert reloaded is not None
    assert reloaded.status is TaskStatus.BLOCKED
    # And still equal to the plain string, which the templates rely on.
    assert reloaded.status == "blocked"


def test_deleting_a_task_deletes_its_children(session: Session, project: Project) -> None:
    """Deleting a task deletes its children."""
    parent = _task(project, "parent")
    session.add(parent)
    session.commit()
    session.add(Task(project=project, parent_id=parent.id, title="child"))
    session.commit()

    session.delete(parent)
    session.commit()

    assert session.query(Task).count() == 0


def test_deleting_a_project_deletes_its_whole_task_tree(session: Session, project: Project) -> None:
    """Deleting a project deletes its whole task tree."""
    parent = _task(project, "parent")
    session.add(parent)
    session.commit()
    session.add(Task(project=project, parent_id=parent.id, title="child"))
    session.commit()

    session.delete(project)
    session.commit()

    assert session.query(Task).count() == 0


def test_deleting_a_task_deletes_its_runs_and_their_events(
    session: Session, project: Project
) -> None:
    """Deleting a task deletes its runs and their events."""
    task = _task(project)
    session.add(task)
    session.commit()
    run = Run(task_id=task.id, phase=RunPhase.PLAN)
    session.add(run)
    session.commit()
    session.add(RunEvent(run_id=run.id, seq=1, kind="text", payload={"text": "hi"}))
    session.commit()

    session.delete(task)
    session.commit()

    assert session.query(Run).count() == 0
    assert session.query(RunEvent).count() == 0


def test_run_starts_queued_and_unfinished(session: Session, project: Project) -> None:
    """A new run is queued, with no finish time."""
    task = _task(project)
    session.add(task)
    session.commit()

    run = Run(task_id=task.id, phase=RunPhase.EXECUTE)
    session.add(run)
    session.commit()

    assert run.status == RunStatus.QUEUED
    assert run.finished_at is None
    assert run.created_at is not None


def test_event_payload_round_trips_as_a_dict(session: Session, project: Project) -> None:
    """The JSON column owns the encoding, so no call site should be parsing."""
    task = _task(project)
    session.add(task)
    session.commit()
    run = Run(task_id=task.id, phase=RunPhase.PLAN)
    session.add(run)
    session.commit()

    payload = {"name": "Bash", "input": {"command": "ls -la"}, "nested": [1, 2, {"a": True}]}
    session.add(RunEvent(run_id=run.id, seq=1, kind="tool_use", payload=payload))
    session.commit()
    session.expire_all()

    stored = session.query(RunEvent).one()
    assert stored.payload == payload
    assert at(stored.payload, "input", "command") == "ls -la"


def test_one_sequence_number_per_run(session: Session, project: Project) -> None:
    """Two events sharing a seq would make SSE replay skip or repeat one."""
    task = _task(project)
    session.add(task)
    session.commit()
    run = Run(task_id=task.id, phase=RunPhase.PLAN)
    session.add(run)
    session.commit()

    session.add_all(
        [
            RunEvent(run_id=run.id, seq=1, kind="text", payload={}),
            RunEvent(run_id=run.id, seq=1, kind="text", payload={}),
        ]
    )

    with pytest.raises(IntegrityError):
        session.commit()


def test_two_runs_may_reuse_the_same_sequence_numbers(session: Session, project: Project) -> None:
    """Two runs may reuse the same sequence numbers."""
    task = _task(project)
    session.add(task)
    session.commit()
    first = Run(task_id=task.id, phase=RunPhase.PLAN)
    second = Run(task_id=task.id, phase=RunPhase.EXECUTE)
    session.add_all([first, second])
    session.commit()

    session.add_all(
        [
            RunEvent(run_id=first.id, seq=1, kind="text", payload={}),
            RunEvent(run_id=second.id, seq=1, kind="text", payload={}),
        ]
    )
    session.commit()

    assert session.query(RunEvent).count() == 2


def test_a_task_cannot_belong_to_a_missing_project(session: Session) -> None:
    """A task cannot belong to a missing project."""
    session.add(Task(project_id=9999, title="orphan"))

    with pytest.raises(IntegrityError):
        session.commit()


# --- Run state ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "terminal"),
    [
        (RunStatus.QUEUED, False),
        (RunStatus.RUNNING, False),
        (RunStatus.AWAITING_REVIEW, False),
        (RunStatus.SUCCEEDED, True),
        (RunStatus.FAILED, True),
        (RunStatus.CANCELLED, True),
    ],
)
def test_terminal_states(status: RunStatus, terminal: bool) -> None:
    """awaiting_review is paused, not finished — approving it starts the next phase."""
    assert status.is_terminal is terminal


@pytest.mark.parametrize(
    ("status", "active"),
    [
        (RunStatus.QUEUED, True),
        (RunStatus.RUNNING, True),
        (RunStatus.AWAITING_REVIEW, False),
        (RunStatus.SUCCEEDED, False),
    ],
)
def test_active_states_hold_a_concurrency_slot(status: RunStatus, active: bool) -> None:
    """A run waiting on a person must not occupy a slot while it waits."""
    assert status.is_active is active


# --- Backend independence ----------------------------------------------------
#
# Workbench is not tied to one agent. These pin the properties that make
# switching possible without rewriting history: every run says which backend
# produced it, resume handles are opaque, and the event vocabulary is
# Workbench's rather than any SDK's.


def test_a_run_records_which_backend_produced_it(session: Session, project: Project) -> None:
    """A run records which backend produced it."""
    task = _task(project)
    session.add(task)
    session.commit()

    run = Run(task_id=task.id, phase=RunPhase.PLAN)
    session.add(run)
    session.commit()

    assert run.backend == DEFAULT_BACKEND


def test_runs_from_different_backends_coexist(session: Session, project: Project) -> None:
    """Switching backends must not relabel or invalidate earlier runs."""
    task = _task(project)
    session.add(task)
    session.commit()

    session.add_all(
        [
            Run(task_id=task.id, phase=RunPhase.PLAN, backend="claude", model="claude-opus-5"),
            Run(task_id=task.id, phase=RunPhase.PLAN, backend="something-else", model="m-1"),
        ]
    )
    session.commit()
    session.expire_all()

    backends = {run.backend for run in session.query(Run).all()}
    assert backends == {"claude", "something-else"}


def test_backend_is_not_constrained_to_a_known_set(session: Session, project: Project) -> None:
    """Adding a backend must not require a migration."""
    task = _task(project)
    session.add(task)
    session.commit()

    session.add(Run(task_id=task.id, phase=RunPhase.PLAN, backend="a-backend-nobody-wrote-yet"))
    session.commit()

    assert session.query(Run).one().backend == "a-backend-nobody-wrote-yet"


def test_resume_token_is_stored_opaquely(session: Session, project: Project) -> None:
    """It means nothing except to the backend that issued it, so it is never parsed."""
    task = _task(project)
    session.add(task)
    session.commit()

    token = "whatever::the-backend/wants|1234-5678"
    session.add(Run(task_id=task.id, phase=RunPhase.PLAN, resume_token=token))
    session.commit()
    session.expire_all()

    assert session.query(Run).one().resume_token == token


def test_a_run_without_a_model_or_cost_is_valid(session: Session, project: Project) -> None:
    """A locally hosted backend may report neither."""
    task = _task(project)
    session.add(task)
    session.commit()

    session.add(Run(task_id=task.id, phase=RunPhase.PLAN, backend="local"))
    session.commit()
    session.expire_all()

    run = session.query(Run).one()
    assert run.model is None
    assert run.total_cost_usd is None


def test_project_backend_defaults_to_unset(session: Session, project: Project) -> None:
    """Null means "use the configured default", not "claude"."""
    assert project.agent_backend is None


def test_project_can_override_the_backend(session: Session, project: Project) -> None:
    """A project can name its own backend."""
    project.agent_backend = "something-else"
    session.commit()
    session.expire_all()

    assert session.query(Project).one().agent_backend == "something-else"


def test_event_kinds_are_workbenchs_vocabulary_not_an_sdks(
    session: Session, project: Project
) -> None:
    """Backends translate into these, so old runs stay readable after a switch."""
    task = _task(project)
    session.add(task)
    session.commit()
    run = Run(task_id=task.id, phase=RunPhase.PLAN)
    session.add(run)
    session.commit()

    session.add_all(
        [
            RunEvent(run_id=run.id, seq=index, kind=kind, payload={})
            for index, kind in enumerate(RunEventKind, start=1)
        ]
    )
    session.commit()
    session.expire_all()

    stored = {event.kind for event in session.query(RunEvent).all()}
    assert stored == set(RunEventKind)


def test_event_kind_is_stored_as_its_value(session: Session, project: Project) -> None:
    """An event's kind is stored by its value rather than its name."""
    task = _task(project)
    session.add(task)
    session.commit()
    run = Run(task_id=task.id, phase=RunPhase.PLAN)
    session.add(run)
    session.commit()
    session.add(RunEvent(run_id=run.id, seq=1, kind=RunEventKind.TOOL_USE, payload={}))
    session.commit()

    stored = session.execute(text("SELECT kind FROM run_events")).scalar_one()
    assert stored == "tool_use"


def test_no_column_or_table_is_named_for_a_vendor() -> None:
    """A schema that names one backend is a schema that assumes it."""
    named = [
        f"{table.name}.{column.name}"
        for table in Base.metadata.tables.values()
        for column in table.columns
        if "claude" in column.name.lower() or "anthropic" in column.name.lower()
    ]

    assert named == []
    assert not any("claude" in name.lower() for name in Base.metadata.tables)
