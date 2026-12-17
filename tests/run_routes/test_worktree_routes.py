"""Syncing a task's worktree, discarding what blocks it, and archiving finished tasks."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from run_routes_support import FakeExecutor, a_task
from sqlalchemy.orm import Session

from workbench.database.models import Task
from workbench.database.states import TaskStatus

# --- Syncing a worktree with its origin ----------------------------------------


def test_syncing_a_task_with_no_worktree_is_refused(client: TestClient, session: Session) -> None:
    """Syncing a task with no worktree is refused."""
    response = client.post(f"/tasks/{a_task(session).id}/sync")

    assert "no+worktree" in response.headers["location"]


def test_syncing_while_a_run_is_active_is_refused(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """Syncing while a run is active is refused."""
    task = a_task(session)
    task.worktree_path = "/somewhere"
    session.commit()
    client.post(f"/tasks/{task.id}/runs", data={"phase": "plan"})

    response = client.post(f"/tasks/{task.id}/sync")

    assert "in+progress" in response.headers["location"]


def test_syncing_an_uncloned_project_is_refused(client: TestClient, session: Session) -> None:
    """Syncing an uncloned project is refused."""
    task = a_task(session)
    task.worktree_path = "/somewhere"
    session.commit()

    response = client.post(f"/tasks/{task.id}/sync")

    assert "not+cloned" in response.headers["location"]


def test_a_successful_sync_says_so(
    client: TestClient, session: Session, monkeypatch: pytest.MonkeyPatch, cloned: Path
) -> None:
    """A successful sync says so."""
    from workbench.git.worktrees import Synced

    task = a_task(session)
    task.worktree_path = "/somewhere"
    session.commit()
    monkeypatch.setattr(
        "workbench.web.tasks.sync_worktree", lambda *a, **k: Synced("Already up to date.")
    )

    response = client.post(f"/tasks/{task.id}/sync")

    assert "Synced+with+main" in response.headers["location"]


def test_a_refused_sync_shows_the_reason(
    client: TestClient, session: Session, monkeypatch: pytest.MonkeyPatch, cloned: Path
) -> None:
    """A refused sync shows the reason."""
    from workbench.git.worktrees import SyncRefused

    task = a_task(session)
    task.worktree_path = "/somewhere"
    session.commit()
    monkeypatch.setattr(
        "workbench.web.tasks.sync_worktree",
        lambda *a, **k: SyncRefused("has commits of its own"),
    )

    response = client.post(f"/tasks/{task.id}/sync")

    assert "commits+of+its+own" in response.headers["location"]


def test_syncing_a_missing_task_is_a_404(client: TestClient, session: Session) -> None:
    """Syncing a missing task is a 404."""
    assert client.post("/tasks/9999/sync").status_code == 404


# --- Discarding what blocks a sync ---------------------------------------------


def test_discarding_with_no_worktree_is_refused(client: TestClient, session: Session) -> None:
    """Discarding with no worktree is refused."""
    response = client.post(f"/tasks/{a_task(session).id}/discard-changes")

    assert "no+worktree" in response.headers["location"]


def test_discarding_while_a_run_is_active_is_refused(
    client: TestClient, session: Session, executor: FakeExecutor
) -> None:
    """An agent is writing into that directory right now."""
    task = a_task(session)
    task.worktree_path = "/somewhere"
    session.commit()
    client.post(f"/tasks/{task.id}/runs", data={"phase": "plan"})

    response = client.post(f"/tasks/{task.id}/discard-changes")

    assert "in+progress" in response.headers["location"]


def test_a_discard_says_where_the_work_went(
    client: TestClient, session: Session, monkeypatch: pytest.MonkeyPatch, cloned: Path
) -> None:
    """The whole argument for stashing is that it is recoverable, which is
    worth nothing if the notice does not say how."""
    from workbench.git.changes import Discarded

    task = a_task(session)
    task.worktree_path = "/somewhere"
    session.commit()
    monkeypatch.setattr(
        "workbench.web.tasks.discard_changes",
        lambda *a, **k: Discarded(stash="stash@{0}", summary="app.py | 2 +-"),
    )

    response = client.post(f"/tasks/{task.id}/discard-changes")

    assert "stash" in response.headers["location"]
    assert "pop" in response.headers["location"]


def test_discarding_a_clean_worktree_is_not_an_error(
    client: TestClient, session: Session, monkeypatch: pytest.MonkeyPatch, cloned: Path
) -> None:
    """Discarding a clean worktree is not an error."""
    from workbench.git.changes import NothingToDiscard

    task = a_task(session)
    task.worktree_path = "/somewhere"
    session.commit()
    monkeypatch.setattr("workbench.web.tasks.discard_changes", lambda *a, **k: NothingToDiscard())

    response = client.post(f"/tasks/{task.id}/discard-changes")

    assert "notice=" in response.headers["location"]
    assert "error=" not in response.headers["location"]


def test_discarding_a_missing_task_is_a_404(client: TestClient, session: Session) -> None:
    """Discarding a missing task is a 404."""
    assert client.post("/tasks/9999/discard-changes").status_code == 404


def test_a_task_with_a_worktree_is_offered_a_discard(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """A task with a worktree is offered a discard."""
    task = a_task(session)
    task.worktree_path = "/somewhere"
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert f"/tasks/{task.id}/discard-changes" in page


# --- Archiving finished tasks --------------------------------------------------


def test_a_done_task_offers_to_archive(client: TestClient, session: Session, cloned: Path) -> None:
    """A done task offers to archive."""
    task = a_task(session)
    task.status = TaskStatus.DONE
    session.commit()

    page = client.get(f"/projects/{task.project_id}").text

    assert f'action="/tasks/{task.id}/archive"' in page
    assert ">Archive<" in page


def test_an_open_task_does_not_offer_to_archive(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """An open task does not offer to archive."""
    page = client.get(f"/projects/{a_task(session).project_id}").text

    assert ">Archive<" not in page


def test_archiving_takes_a_task_off_the_tree(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """Archiving takes a task off the tree."""
    task = a_task(session)
    task.status = TaskStatus.DONE
    session.commit()

    client.post(f"/tasks/{task.id}/archive")
    page = client.get(f"/projects/{task.project_id}").text

    assert task.title not in page


def test_archiving_shows_a_count_and_a_link_on_the_project_page(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """Archiving shows a count and a link on the project page."""
    task = a_task(session)
    task.status = TaskStatus.DONE
    session.commit()
    client.post(f"/tasks/{task.id}/archive")

    page = client.get(f"/projects/{task.project_id}").text

    assert "1 task archived" in page
    assert f'href="/projects/{task.project_id}/archive"' in page


def test_the_archive_page_shows_what_was_put_away(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """The archive page shows what was put away."""
    task = a_task(session)
    task.status = TaskStatus.DONE
    session.commit()
    client.post(f"/tasks/{task.id}/archive")

    page = client.get(f"/projects/{task.project_id}/archive").text

    assert task.title in page
    assert f'action="/tasks/{task.id}/unarchive"' in page


def test_an_empty_archive_says_so(client: TestClient, session: Session, cloned: Path) -> None:
    """An empty archive says so."""
    page = client.get(f"/projects/{a_task(session).project_id}/archive").text

    assert "Nothing archived yet." in page


def test_unarchiving_returns_a_task_to_the_tree(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """Unarchiving returns a task to the tree."""
    task = a_task(session)
    task.status = TaskStatus.DONE
    session.commit()
    client.post(f"/tasks/{task.id}/archive")

    client.post(f"/tasks/{task.id}/unarchive")

    page = client.get(f"/projects/{task.project_id}").text
    assert task.title in page


def test_archiving_a_parent_takes_its_children_too(
    client: TestClient, session: Session, cloned: Path
) -> None:
    """Archiving a parent takes its children too."""
    parent = a_task(session)
    parent.status = TaskStatus.DONE
    session.commit()
    child = Task(
        project_id=parent.project_id, parent_id=parent.id, title="child", status=TaskStatus.DONE
    )
    session.add(child)
    session.commit()

    client.post(f"/tasks/{parent.id}/archive")

    page = client.get(f"/projects/{parent.project_id}").text
    assert parent.title not in page
    assert ">child<" not in page


def test_archiving_a_missing_task_is_a_404(client: TestClient, session: Session) -> None:
    """Archiving a missing task is a 404."""
    assert client.post("/tasks/9999/archive").status_code == 404


def test_the_archive_page_of_a_missing_project_is_a_404(
    client: TestClient, session: Session
) -> None:
    """The archive page of a missing project is a 404."""
    assert client.get("/projects/9999/archive").status_code == 404
