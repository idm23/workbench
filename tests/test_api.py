"""The JSON API.

Driven in-process through FastAPI's TestClient rather than against a running
server, so these are ordinary unit tests: no port, no process, no waiting.

This is also the first route-level coverage in the project. The HTML routes are
still only exercised end to end by `scripts/smoke_test.py`, which needs a live
install — worth closing later, and the harness here is the thing that would do
it.
"""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from workbench.app import app
from workbench.database.base import Base
from workbench.database.db import get_db, make_engine
from workbench.database.models import Project, Run, Task, User
from workbench.database.states import RunOutcome, RunPhase, RunStatus
from workbench.runs import active, lifecycle
from workbench.runs.executors import Started, StartRefused
from workbench.runs.store import create_run, finish_run, mark_running


def _task(db: Session, task_id: int) -> Task:
    task = db.get(Task, task_id)
    assert task is not None
    return task


def _run(db: Session, run_id: int) -> Run:
    run = db.get(Run, run_id)
    assert run is not None
    return run


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    """A temporary database holding one project, for the app and for tests that set up a run.

    `data/` is pointed at tmp too: the API reports whether a project is cloned,
    and that answer comes from the filesystem, so a stray clone in the real
    data directory would otherwise leak into these results. A test takes this
    fixture as well as `client` only to create a `Run` directly, which no HTTP
    route does.
    """
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "data" / "test.db"))
    engine = make_engine(f"sqlite+pysqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)

    with Session(engine) as setup:
        setup.add(
            Project(
                user=User(name="ian"),
                owner="idm23",
                repo="workbench",
                github_url="https://github.com/idm23/workbench",
            )
        )
        setup.commit()

    yield engine
    engine.dispose()


@pytest.fixture
def client(engine: Engine) -> Iterator[TestClient]:
    """The app, wired to the temporary database."""

    def override() -> Iterator[Session]:
        session = Session(engine)
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


def test_projects_are_listed(client: TestClient) -> None:
    """Projects are listed."""
    response = client.get("/api/projects")

    assert response.status_code == 200
    assert [(p["owner"], p["repo"]) for p in response.json()] == [("idm23", "workbench")]


def test_a_project_reports_whether_it_is_cloned(client: TestClient) -> None:
    """Derived from the filesystem, so a fresh instance says no."""
    assert client.get("/api/projects").json()[0]["cloned"] is False


def test_open_task_count_excludes_done(client: TestClient) -> None:
    """The count of open tasks leaves out the done ones."""
    client.post("/api/projects/1/tasks", json={"title": "open one"})
    done = client.post("/api/projects/1/tasks", json={"title": "finished"}).json()
    client.patch(f"/api/tasks/{done['id']}", json={"status": "done"})

    assert client.get("/api/projects").json()[0]["open_tasks"] == 1


def test_a_task_can_be_created(client: TestClient) -> None:
    """A task can be created."""
    response = client.post(
        "/api/projects/1/tasks", json={"title": "Ship the API", "body": "detail"}
    )

    assert response.status_code == 201
    body = response.json()
    assert body["title"] == "Ship the API"
    assert body["body"] == "detail"
    assert body["status"] == "open"
    assert body["children"] == []


def test_tasks_come_back_as_a_tree(client: TestClient) -> None:
    """Tasks come back as a tree."""
    parent = client.post("/api/projects/1/tasks", json={"title": "parent"}).json()
    client.post("/api/projects/1/tasks", json={"title": "child", "parent_id": parent["id"]})

    roots = client.get("/api/projects/1/tasks").json()

    assert len(roots) == 1
    assert roots[0]["title"] == "parent"
    assert [c["title"] for c in roots[0]["children"]] == ["child"]


def test_nesting_goes_deeper_than_one_level(client: TestClient) -> None:
    """Nesting goes deeper than one level."""
    parent = client.post("/api/projects/1/tasks", json={"title": "a"}).json()
    child = client.post(
        "/api/projects/1/tasks", json={"title": "b", "parent_id": parent["id"]}
    ).json()
    client.post("/api/projects/1/tasks", json={"title": "c", "parent_id": child["id"]})

    roots = client.get("/api/projects/1/tasks").json()

    assert roots[0]["children"][0]["children"][0]["title"] == "c"


def test_an_empty_title_is_rejected(client: TestClient) -> None:
    """An empty title is rejected."""
    assert client.post("/api/projects/1/tasks", json={"title": ""}).status_code == 422


def test_a_parent_in_another_project_is_rejected(client: TestClient) -> None:
    """422 rather than 404: the request was coherent, just wrong."""
    response = client.post("/api/projects/1/tasks", json={"title": "x", "parent_id": 9999})

    assert response.status_code == 422
    assert "does not belong" in response.json()["detail"]


def test_status_can_be_patched(client: TestClient) -> None:
    """Status can be patched."""
    task = client.post("/api/projects/1/tasks", json={"title": "x"}).json()

    response = client.patch(f"/api/tasks/{task['id']}", json={"status": "done"})

    assert response.status_code == 200
    assert response.json()["status"] == "done"


def test_a_patch_only_changes_what_it_names(client: TestClient) -> None:
    """A patch only changes what it names."""
    task = client.post("/api/projects/1/tasks", json={"title": "keep", "body": "me"}).json()

    client.patch(f"/api/tasks/{task['id']}", json={"status": "blocked"})

    after = client.get("/api/projects/1/tasks").json()[0]
    assert (after["title"], after["body"], after["status"]) == ("keep", "me", "blocked")


def test_an_invalid_status_is_rejected(client: TestClient) -> None:
    """An invalid status is rejected."""
    task = client.post("/api/projects/1/tasks", json={"title": "x"}).json()

    assert client.patch(f"/api/tasks/{task['id']}", json={"status": "nonsense"}).status_code == 422


def test_a_task_can_be_deleted_with_its_children(client: TestClient) -> None:
    """A task can be deleted with its children."""
    parent = client.post("/api/projects/1/tasks", json={"title": "parent"}).json()
    client.post("/api/projects/1/tasks", json={"title": "child", "parent_id": parent["id"]})

    assert client.delete(f"/api/tasks/{parent['id']}").status_code == 204
    assert client.get("/api/projects/1/tasks").json() == []


def test_unknown_ids_are_404(client: TestClient) -> None:
    """An id that does not exist is a 404."""
    assert client.get("/api/projects/9999/tasks").status_code == 404
    assert client.post("/api/projects/9999/tasks", json={"title": "x"}).status_code == 404
    assert client.patch("/api/tasks/9999", json={"status": "done"}).status_code == 404
    assert client.delete("/api/tasks/9999").status_code == 404


def test_the_api_and_the_forms_agree(client: TestClient) -> None:
    """Both write through the same store, so a task made either way reads back
    identically. This is the property that stops them drifting."""
    client.post("/api/projects/1/tasks", json={"title": "via the API"})
    client.post(
        "/projects/1/tasks",
        data={"title": "via the form", "body": "", "parent_id": ""},
        follow_redirects=True,
    )

    titles = [task["title"] for task in client.get("/api/projects/1/tasks").json()]
    assert titles == ["via the API", "via the form"]


# --- Subtasks: a plan's decomposition, or a live execute-run spin-off ------


def test_a_subtask_is_created_under_its_parent(client: TestClient) -> None:
    """A subtask is created under its parent."""
    parent = client.post("/api/projects/1/tasks", json={"title": "parent"}).json()

    response = client.post(f"/api/tasks/{parent['id']}/subtasks", json={"title": "child"})

    assert response.status_code == 201
    body = response.json()
    assert body["title"] == "child"
    assert body["parent_id"] == parent["id"]


def test_a_ready_subtask_sets_entry_phase_to_execute(client: TestClient, engine: Engine) -> None:
    """A ready subtask sets entry phase to execute."""
    parent = client.post("/api/projects/1/tasks", json={"title": "parent"}).json()

    client.post(
        f"/api/tasks/{parent['id']}/subtasks",
        json={"title": "child", "ready_to_execute": True},
    )

    with Session(engine) as db:
        child = db.query(Task).filter_by(title="child").one()
        assert child.entry_phase is RunPhase.EXECUTE


def test_a_subtask_defaults_its_origin_to_staging(client: TestClient, engine: Engine) -> None:
    """Not the parent's own branch — see `create_subtask`'s docstring: the
    usual reason to spin off a subtask is independent work that should land
    in staging on its own, not a continuation of the parent's branch."""
    parent = client.post("/api/projects/1/tasks", json={"title": "parent"}).json()
    with Session(engine) as db:
        _task(db, parent["id"]).branch = "workbench/task-1-parent"
        db.commit()

    client.post(f"/api/tasks/{parent['id']}/subtasks", json={"title": "child"})

    with Session(engine) as db:
        child = db.query(Task).filter_by(title="child").one()
        assert child.origin_ref == "staging"


def test_a_subtask_under_an_unbranched_parent_still_defaults_to_staging(
    client: TestClient, engine: Engine
) -> None:
    """A subtask under an unbranched parent still defaults to staging."""
    parent = client.post("/api/projects/1/tasks", json={"title": "parent"}).json()

    client.post(f"/api/tasks/{parent['id']}/subtasks", json={"title": "child"})

    with Session(engine) as db:
        child = db.query(Task).filter_by(title="child").one()
        assert child.origin_ref == "staging"


def test_a_subtask_of_a_missing_task_is_404(client: TestClient) -> None:
    """Adding a subtask to a missing task is a 404."""
    assert client.post("/api/tasks/9999/subtasks", json={"title": "x"}).status_code == 404


# --- Starting a run: the JSON twin of the task tree's own buttons ----------


class _FakeExecutor:
    """Starts nothing, records what it was asked to start — see
    `tests/run_routes`'s `FakeExecutor`, which this mirrors."""

    name = "fake"

    def __init__(self, refuses: str | None = None) -> None:
        self.refuses = refuses
        self.started: list[int] = []

    def planned_handle(self, run_id: int) -> str:
        return ""

    def start(self, run_id: int) -> StartRefused | Started:
        if self.refuses:
            return StartRefused(self.refuses)
        self.started.append(run_id)
        return Started(f"fake-{run_id}")

    def cancel(self, handle: str) -> bool:
        return True

    def is_running(self, handle: str) -> bool:
        return True


@pytest.fixture
def executor(monkeypatch: pytest.MonkeyPatch) -> _FakeExecutor:
    """An executor that starts nothing, in place of the machine's own."""
    fake = _FakeExecutor()
    monkeypatch.setattr(active, "get_executor", lambda _name=None: fake)
    monkeypatch.setattr(lifecycle, "get_executor", lambda _name=None: fake)
    return fake


def test_a_run_is_started(client: TestClient, executor: _FakeExecutor) -> None:
    """A run is started."""
    task = client.post("/api/projects/1/tasks", json={"title": "x"}).json()

    response = client.post(f"/api/tasks/{task['id']}/runs", json={"phase": "plan"})

    assert response.status_code == 201
    body = response.json()
    assert body["task_id"] == task["id"]
    assert body["phase"] == "plan"
    assert body["status"] == "queued"
    assert executor.started == [body["id"]]


def test_a_run_defaults_to_the_plan_phase(client: TestClient, executor: _FakeExecutor) -> None:
    """A run defaults to the plan phase."""
    task = client.post("/api/projects/1/tasks", json={"title": "x"}).json()

    response = client.post(f"/api/tasks/{task['id']}/runs", json={})

    assert response.json()["phase"] == "plan"


def test_a_parent_task_cannot_be_run(client: TestClient, executor: _FakeExecutor) -> None:
    """It describes work rather than being work — the same refusal the
    task tree's own button gets, reached through `request_run`."""
    parent = client.post("/api/projects/1/tasks", json={"title": "parent"}).json()
    client.post("/api/projects/1/tasks", json={"title": "child", "parent_id": parent["id"]})

    response = client.post(f"/api/tasks/{parent['id']}/runs", json={"phase": "plan"})

    assert response.status_code == 422
    assert "sub-task" in response.json()["detail"]
    assert executor.started == []


def test_an_unknown_agent_is_refused(client: TestClient, executor: _FakeExecutor) -> None:
    """An unknown agent is refused."""
    task = client.post("/api/projects/1/tasks", json={"title": "x"}).json()

    response = client.post(f"/api/tasks/{task['id']}/runs", json={"phase": "plan", "agent": "gpt"})

    assert response.status_code == 422
    assert "no agent backend called" in response.json()["detail"]
    assert executor.started == []


def test_a_second_run_on_the_same_task_is_refused(
    client: TestClient, executor: _FakeExecutor
) -> None:
    """A second run on the same task is refused."""
    task = client.post("/api/projects/1/tasks", json={"title": "x"}).json()
    client.post(f"/api/tasks/{task['id']}/runs", json={"phase": "plan"})

    response = client.post(f"/api/tasks/{task['id']}/runs", json={"phase": "plan"})

    assert response.status_code == 409
    assert "already working" in response.json()["detail"]


def test_the_concurrency_cap_is_reported_as_a_conflict(
    client: TestClient, executor: _FakeExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The concurrency cap is reported as a conflict."""
    monkeypatch.setenv("WORKBENCH_MAX_CONCURRENT_RUNS", "1")
    first = client.post("/api/projects/1/tasks", json={"title": "a"}).json()
    second = client.post("/api/projects/1/tasks", json={"title": "b"}).json()
    client.post(f"/api/tasks/{first['id']}/runs", json={"phase": "plan"})

    response = client.post(f"/api/tasks/{second['id']}/runs", json={"phase": "plan"})

    assert response.status_code == 409
    assert "limit is 1" in response.json()["detail"]


def test_starting_a_run_for_a_missing_task_is_404(client: TestClient) -> None:
    """Starting a run on a missing task is a 404."""
    assert client.post("/api/tasks/9999/runs", json={"phase": "plan"}).status_code == 404


def test_a_fresh_task_has_no_latest_run(client: TestClient) -> None:
    """A fresh task has no latest run."""
    task = client.post("/api/projects/1/tasks", json={"title": "x"}).json()

    assert task["latest_run"] is None


def test_the_tree_shows_a_tasks_latest_run(
    client: TestClient, engine: Engine, executor: _FakeExecutor
) -> None:
    """The tree shows a task's latest run."""
    task = client.post("/api/projects/1/tasks", json={"title": "x"}).json()
    started = client.post(f"/api/tasks/{task['id']}/runs", json={"phase": "plan"}).json()
    with Session(engine) as db:
        finish_run(db, _run(db, started["id"]), RunStatus.SUCCEEDED, summary="done")

    roots = client.get("/api/projects/1/tasks").json()

    assert roots[0]["latest_run"]["id"] == started["id"]
    assert roots[0]["latest_run"]["phase"] == "plan"
    assert roots[0]["latest_run"]["status"] == "succeeded"
    assert roots[0]["latest_run"]["summary"] == "done"


# --- Outcomes: what the agent itself reports, live -------------------------


def _running_execute_run(engine: Engine, task_id: int) -> int:
    """A run this test can report an outcome against.

    Set up directly rather than over HTTP: starting a real run needs an
    executor, which is out of scope here — these tests are about the
    outcome endpoint's own validation, not the run lifecycle.
    """
    with Session(engine) as db:
        run = create_run(db, _task(db, task_id), RunPhase.EXECUTE, backend="fake")
        mark_running(db, run)
        return run.id


def test_an_outcome_is_recorded_on_the_run(client: TestClient, engine: Engine) -> None:
    """An outcome is recorded on the run."""
    task = client.post("/api/projects/1/tasks", json={"title": "x"}).json()
    run_id = _running_execute_run(engine, task["id"])

    response = client.post(
        f"/api/runs/{run_id}/outcome",
        json={"outcome": "needs_replanning", "detail": "stuck"},
    )

    assert response.status_code == 204
    with Session(engine) as db:
        run = _run(db, run_id)
        assert run.agent_outcome is RunOutcome.NEEDS_REPLANNING
        assert run.outcome_detail == "stuck"


def test_an_invalid_outcome_value_is_rejected(client: TestClient, engine: Engine) -> None:
    """An invalid outcome value is rejected."""
    task = client.post("/api/projects/1/tasks", json={"title": "x"}).json()
    run_id = _running_execute_run(engine, task["id"])

    response = client.post(f"/api/runs/{run_id}/outcome", json={"outcome": "nonsense"})

    assert response.status_code == 422


def test_an_outcome_for_a_non_running_run_is_rejected(client: TestClient, engine: Engine) -> None:
    """An outcome for a non-running run is rejected."""
    task = client.post("/api/projects/1/tasks", json={"title": "x"}).json()
    with Session(engine) as db:
        run = create_run(db, _task(db, task["id"]), RunPhase.EXECUTE, backend="fake")
        run_id = run.id

    response = client.post(f"/api/runs/{run_id}/outcome", json={"outcome": "finished"})

    assert response.status_code == 422
    assert "not running" in response.json()["detail"]


def test_an_outcome_for_a_plan_run_is_rejected(client: TestClient, engine: Engine) -> None:
    """An outcome for a plan run is rejected."""
    task = client.post("/api/projects/1/tasks", json={"title": "x"}).json()
    with Session(engine) as db:
        run = create_run(db, _task(db, task["id"]), RunPhase.PLAN, backend="fake")
        mark_running(db, run)
        run_id = run.id

    response = client.post(f"/api/runs/{run_id}/outcome", json={"outcome": "finished"})

    assert response.status_code == 422
    assert "execute-phase" in response.json()["detail"]


def test_an_outcome_for_a_missing_run_is_404(client: TestClient) -> None:
    """An outcome for a missing run is a 404."""
    response = client.post("/api/runs/9999/outcome", json={"outcome": "finished"})
    assert response.status_code == 404
