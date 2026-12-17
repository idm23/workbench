"""What a deploy does to the machine: the database snapshot and dropped privileges."""

import importlib.util
import sqlite3
import subprocess
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

import pytest
from deploy_support import make_database

from workbench.rollout.acceptance import ACCEPTANCE_EXIT_NOT_REPORTED, run_acceptance
from workbench.rollout.commands import DeployFailed, owner_environment, repo_owner, run_step
from workbench.rollout.rebuild import restore_snapshot


def count_users(path: Path) -> int:
    """How many users a database file holds."""
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute("SELECT count(*) FROM users").fetchone()[0]


# --- Restoring a snapshot before migrating -------------------------------------


def test_no_restore_configured_is_a_no_op(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no database to restore from, nothing is restored."""
    monkeypatch.delenv("WORKBENCH_RESTORE_FROM", raising=False)

    assert restore_snapshot() is None


def test_a_snapshot_replaces_this_instances_database(
    checkout: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A snapshot replaces this instance's database."""
    work, _ = checkout
    source = tmp_path / "prod" / "workbench.db"
    make_database(source, rows=5)
    monkeypatch.setenv("WORKBENCH_RESTORE_FROM", str(source))
    monkeypatch.setenv("WORKBENCH_DB", str(work / "data" / "workbench.db"))

    assert restore_snapshot() is None
    assert count_users(work / "data" / "workbench.db") == 5


def test_a_snapshot_overwrites_what_staging_already_had(
    checkout: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Staging is disposable; each deploy starts from production's rows again."""
    work, _ = checkout
    source = tmp_path / "prod" / "workbench.db"
    target = work / "data" / "workbench.db"
    make_database(source, rows=5)
    make_database(target, rows=99)
    monkeypatch.setenv("WORKBENCH_RESTORE_FROM", str(source))
    monkeypatch.setenv("WORKBENCH_DB", str(target))

    assert restore_snapshot() is None
    assert count_users(target) == 5


def test_restoring_from_a_live_wal_database_captures_committed_rows(
    checkout: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reason this uses sqlite3's backup API rather than copying the file.

    With WAL, committed data lives partly in the write-ahead log, so a plain
    copy of the .db can miss rows that are definitely committed.
    """
    work, _ = checkout
    source = tmp_path / "prod" / "workbench.db"
    make_database(source, rows=2)

    held_open = sqlite3.connect(source)
    held_open.execute("INSERT INTO users (name) VALUES ('written-into-the-wal')")
    held_open.commit()

    monkeypatch.setenv("WORKBENCH_RESTORE_FROM", str(source))
    monkeypatch.setenv("WORKBENCH_DB", str(work / "data" / "workbench.db"))
    try:
        assert restore_snapshot() is None
        assert count_users(work / "data" / "workbench.db") == 3
    finally:
        held_open.close()


def test_a_missing_snapshot_is_reported_not_ignored(
    checkout: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Silently skipping would make staging quietly stop testing what it exists for."""
    monkeypatch.setenv("WORKBENCH_RESTORE_FROM", str(tmp_path / "nope.db"))

    result = restore_snapshot()

    assert isinstance(result, DeployFailed)
    assert result.step == "restoring the database snapshot"


def test_acceptance_only_runs_where_data_is_disposable(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance creates records, so it must not touch data anyone relies on.

    Gated on restoring a snapshot rather than on "is not production": any
    second install — a CI instance, a scratch one — would otherwise have its
    rows quietly rewritten by a deploy.
    """
    monkeypatch.delenv("WORKBENCH_RESTORE_FROM", raising=False)
    monkeypatch.setenv("WORKBENCH_INSTANCE", "citest")
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "workbench.rollout.commands.run_step",
        lambda argv, **_: calls.append(argv),
    )

    run_acceptance()

    assert calls == []


def test_acceptance_runs_when_a_snapshot_is_restored(
    checkout: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance runs when a snapshot is restored."""
    work, _ = checkout
    source = tmp_path / "prod" / "workbench.db"
    make_database(source)
    monkeypatch.setenv("WORKBENCH_RESTORE_FROM", str(source))
    monkeypatch.setenv("WORKBENCH_INSTANCE", "staging")
    (work / "scripts").mkdir(parents=True, exist_ok=True)
    (work / "scripts" / "staging_acceptance.py").write_text("")

    calls: list[list[str]] = []

    def fake_run(argv: Sequence[str], **_: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("workbench.rollout.commands.run_step", fake_run)

    run_acceptance()

    assert any("staging_acceptance.py" in " ".join(argv) for argv in calls)


# --- Dropping privileges -------------------------------------------------------


# The deployer runs as root so it can restart the unit, and drops to the
# checkout's owner for anything touching git, the virtualenv, or the database.
# The setuid branch itself needs root, so it is exercised by the deploy-cycle
# test on CI rather than here; what is checkable unprivileged is that the
# environment handed to the child is right, and that nothing is attempted when
# there are no privileges to drop.


def test_the_owner_environment_points_home_at_the_owner(checkout: tuple[Path, Path]) -> None:
    """setuid does not relocate HOME the way a login would.

    uv resolves its cache from HOME and git looks there for configuration, so
    leaving root's would send both to the wrong place — the one thing runuser
    was doing for us that subprocess's user= does not.
    """
    environment = owner_environment()
    owner = repo_owner()

    assert environment["HOME"] == owner.pw_dir
    assert environment["USER"] == owner.pw_name
    assert environment["LOGNAME"] == owner.pw_name


def test_the_owner_environment_keeps_the_rest_of_the_environment(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the identity changes; WORKBENCH_* and PATH still have to arrive."""
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "somewhere")

    environment = owner_environment()

    assert environment["WORKBENCH_DEPLOY_BRANCH"] == "somewhere"
    assert "PATH" in environment


def test_repo_owner_is_the_account_owning_the_checkout(checkout: tuple[Path, Path]) -> None:
    """The checkout's owner is read from the checkout."""
    work, _ = checkout

    assert repo_owner().pw_uid == work.stat().st_uid


def test_commands_still_run_when_there_is_nothing_to_drop(checkout: tuple[Path, Path]) -> None:
    """Unprivileged is the normal case for a developer running this by hand."""
    result = run_step(["git", "rev-parse", "--abbrev-ref", "HEAD"], as_owner=True, timeout=30)

    assert result.returncode == 0
    assert result.stdout.strip() == "main"


def test_the_not_reported_exit_code_agrees_across_the_two_files() -> None:
    """deploy.py reads an exit code that staging_acceptance.py defines.

    Nothing imports one from the other — the script is not a package — so this
    is the only thing stopping the two drifting apart and turning "the token
    expired" back into a generic failure message.
    """
    spec = importlib.util.spec_from_file_location(
        "staging_acceptance",
        Path(__file__).resolve().parent.parent.parent / "scripts" / "staging_acceptance.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.EXIT_NOT_REPORTED == ACCEPTANCE_EXIT_NOT_REPORTED


def test_production_never_runs_acceptance(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production never runs acceptance."""
    monkeypatch.delenv("WORKBENCH_RESTORE_FROM", raising=False)
    monkeypatch.delenv("WORKBENCH_INSTANCE", raising=False)
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "workbench.rollout.commands.run_step",
        lambda argv, **_: calls.append(argv),
    )

    run_acceptance()

    assert calls == []


def test_an_instance_refuses_to_restore_over_itself(
    checkout: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Misconfiguring production this way would wipe it on every deploy."""
    source = tmp_path / "prod" / "workbench.db"
    make_database(source)
    monkeypatch.setenv("WORKBENCH_RESTORE_FROM", str(source))
    monkeypatch.setenv("WORKBENCH_DB", str(source))

    result = restore_snapshot()

    assert isinstance(result, DeployFailed)
    assert "own database" in result.message
    assert count_users(source) == 3
