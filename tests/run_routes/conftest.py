"""Fixtures for the run route tests: a client over a temporary database, and a fake executor."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from run_routes_support import FakeExecutor
from sqlalchemy.orm import Session

from workbench.app import app
from workbench.database.base import Base
from workbench.database.db import get_db, make_engine, reset_engine
from workbench.database.models import Project, Task, User
from workbench.runs import active, lifecycle
from workbench.runs import stream as stream_module


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    """The app's database, and the process-wide engine, pointed at one file.

    Both, and at the *same* path, which matters here in a way it does not for
    the other route tests. The event stream cannot use the request's session —
    it outlives the request that opened it — so it reaches the database through
    `session_scope`, which builds its own engine from `WORKBENCH_DB`. Point
    those two at different files and the page renders from one while the stream
    reads from the other.
    """
    db_path = tmp_path / "data" / "test.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("WORKBENCH_DB", str(db_path))
    monkeypatch.setenv("WORKBENCH_MAX_CONCURRENT_RUNS", "2")
    reset_engine()
    engine = make_engine(f"sqlite+pysqlite:///{db_path}")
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
    reset_engine()
    engine.dispose()


@pytest.fixture(autouse=True)
def brisk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real streaming, minus the waiting.

    A finished run's stream sweeps a few more times before closing, to be
    correct whatever order the writer committed in. At the real interval that
    is three seconds per test, which is three seconds CI spends watching a
    clock rather than checking anything.
    """
    monkeypatch.setattr(stream_module, "POLL_SECONDS", 0.001)


@pytest.fixture
def client(session: Session) -> TestClient:
    """The app, over the temporary database, without following redirects."""
    return TestClient(app, follow_redirects=False)


@pytest.fixture
def executor(monkeypatch: pytest.MonkeyPatch) -> FakeExecutor:
    """An executor that starts nothing, in place of the machine's own."""
    fake = FakeExecutor()
    monkeypatch.setattr(active, "get_executor", lambda _name=None: fake)
    monkeypatch.setattr(lifecycle, "get_executor", lambda _name=None: fake)
    return fake


@pytest.fixture
def cloned(session: Session, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Pretend the project is checked out, so the page offers the button."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.setattr("workbench.web.projects.local_checkout", lambda *_: checkout)
    monkeypatch.setattr("workbench.web.tasks.local_checkout", lambda *_: checkout)
    return checkout
