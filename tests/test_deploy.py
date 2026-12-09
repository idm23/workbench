"""The automatic deployer.

Split in two because the halves are testable to different depths.
`advance_checkout` decides whether to deploy and moves the checkout, and every
refusal lives there — wrong branch, dirty tree, diverged history. Those are the
cases that matter most: a deploy that wrongly proceeds discards someone's work
or restarts the service into a schema it does not match, and both are silent
until much later. All of it runs against a real git remote here.

`rebuild_and_restart` needs root, a virtualenv, and systemd, so it is exercised
on the server rather than in this file.
"""

import ast
import importlib.util
import sqlite3
import subprocess
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from typing import Never

import pytest

import workbench.deploy as deploy_module
from workbench.deploy import (
    ACCEPTANCE_EXIT_NOT_REPORTED,
    Advanced,
    AlreadyCurrent,
    Deployed,
    DeployFailed,
    _owner_environment,
    _run,
    acceptance_is_outstanding,
    advance_checkout,
    converge_service,
    deploy,
    record_acceptance_reported,
    record_serving,
    refresh_units,
    repo_owner,
    restart_service,
    restore_snapshot,
    run_acceptance,
    service_is_stale,
)


def git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture(autouse=True)
def no_privileged_installs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never let these tests touch /etc.

    `deploy()` now converges the units on an idle tick as well as a real one,
    and `install_units` writes to /etc/systemd/system with sudo. That is
    covered in `test_units.py` against rendered content; here it would be a
    test that asks for a password, or worse, gets one.
    """
    monkeypatch.setattr("workbench.deploy.refresh_units", lambda: None)
    # Same argument for the restart, which an idle tick now performs when the
    # running service is older than the checkout: here it would be a real
    # `systemctl restart` against whatever this machine happens to have
    # installed. Tests that mean to exercise it patch it back themselves.
    monkeypatch.setattr("workbench.deploy.restart_service", lambda: None)
    # And the standing session: a real `install -d` in a home directory and
    # a real `systemctl enable --now`. Tests that mean either patch them back.
    monkeypatch.setattr("workbench.install.ensure_remote_control_workspace", lambda account: None)
    monkeypatch.setattr("workbench.deploy.converge_remote_control_enabled", lambda: False)
    monkeypatch.setattr("workbench.deploy.revive_failed_remote_control", lambda: False)
    monkeypatch.setattr("workbench.deploy.converge_project_sessions", lambda: None)


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """A checkout with an `origin` it can actually fetch from.

    origin is a second local repository rather than a mock, so `git fetch` and
    `git merge --ff-only` behave exactly as they will on the server.
    """
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    git(origin, "config", "user.email", "test@example.com")
    git(origin, "config", "user.name", "Test")
    (origin / "README.md").write_text("one\n")
    git(origin, "add", ".")
    git(origin, "commit", "-qm", "first")

    work = tmp_path / "workbench"
    git(tmp_path, "clone", "-q", str(origin), str(work))
    git(work, "config", "user.email", "test@example.com")
    git(work, "config", "user.name", "Test")

    # repo_root() walks up for pyproject.toml, so the clone needs one to be
    # recognised as the checkout under management.
    (work / "pyproject.toml").write_text('[project]\nname = "workbench"\n')
    monkeypatch.setattr("workbench.deploy.repo_root", lambda: work)
    monkeypatch.setattr("workbench.config.repo_root", lambda: work)
    # install too, because the deployer's privilege drop lives there now — one
    # copy shared with the installer rather than two that can drift.
    monkeypatch.setattr("workbench.install.repo_root", lambda: work)
    return work, origin


def advance_origin(origin: Path) -> None:
    (origin / "README.md").write_text("two\n")
    git(origin, "add", ".")
    git(origin, "commit", "-qm", "second")


def test_no_new_commits_is_a_no_op(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")

    assert isinstance(deploy(), AlreadyCurrent)


def test_a_checkout_on_another_branch_is_left_alone(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Someone is working on the server by hand; do not yank the tree."""
    work, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    git(work, "checkout", "-q", "-b", "experiment")
    advance_origin(origin)

    result = deploy()

    assert isinstance(result, DeployFailed)
    assert "leaving it alone" in result.message
    assert git(work, "rev-parse", "--abbrev-ref", "HEAD") == "experiment"


def test_uncommitted_work_blocks_the_deploy(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dirty checkout is someone's work in progress, not something to discard."""
    work, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    (work / "README.md").write_text("edited by hand\n")
    advance_origin(origin)

    result = deploy()

    assert isinstance(result, DeployFailed)
    assert result.step == "checking for local changes"
    assert (work / "README.md").read_text() == "edited by hand\n"


def test_uncommitted_work_blocks_a_commit_that_touches_nothing_it_owns(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The case `git merge --ff-only` waves through, and the reason for the
    explicit check.

    Git only refuses a fast-forward that would overwrite a modified file. An
    incoming commit adding an unrelated path merges cleanly straight over
    someone's working state — so whether their work is respected would depend
    on what the commit happens to contain, which is not something anyone can
    reason about from the server.
    """
    work, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    (work / "README.md").write_text("edited by hand\n")

    # Touches only a path nobody has edited locally.
    (origin / "UNRELATED.md").write_text("new file\n")
    git(origin, "add", ".")
    git(origin, "commit", "-qm", "add an unrelated file")

    result = deploy()

    assert isinstance(result, DeployFailed)
    assert result.step == "checking for local changes"
    assert not (work / "UNRELATED.md").exists()
    assert (work / "README.md").read_text() == "edited by hand\n"


def test_a_staged_change_blocks_the_deploy(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Staged but uncommitted is still work in progress."""
    work, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    (work / "README.md").write_text("staged edit\n")
    git(work, "add", "README.md")
    advance_origin(origin)

    result = deploy()

    assert isinstance(result, DeployFailed)
    assert result.step == "checking for local changes"


def test_untracked_files_do_not_block_a_deploy(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scratch file or a stray log is not work in progress.

    Git still refuses on its own if an incoming commit would overwrite an
    untracked path, so nothing is lost by allowing this.
    """
    work, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    (work / "scratch.log").write_text("noise\n")
    advance_origin(origin)

    assert isinstance(advance_checkout(), Advanced)
    assert (work / "scratch.log").read_text() == "noise\n"


def test_a_diverged_checkout_is_never_rewritten(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """--ff-only, so a local commit is preserved rather than reset away."""
    work, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    (work / "local.txt").write_text("local only\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "local work")
    local_head = git(work, "rev-parse", "HEAD")
    advance_origin(origin)

    result = deploy()

    assert isinstance(result, DeployFailed)
    assert git(work, "rev-parse", "HEAD") == local_head


def test_a_missing_remote_fails_without_touching_the_checkout(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    work, _ = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    head = git(work, "rev-parse", "HEAD")
    git(work, "remote", "set-url", "origin", str(work.parent / "does-not-exist"))

    result = deploy()

    assert isinstance(result, DeployFailed)
    assert result.step == "fetching from origin"
    assert git(work, "rev-parse", "HEAD") == head


def test_deploy_branch_is_configurable(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A checkout following `release` must ignore commits landing on main."""
    _, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "release")
    advance_origin(origin)

    result = deploy()

    assert isinstance(result, DeployFailed)
    assert "not 'release'" in result.message


def test_results_are_distinguishable_without_catching_anything() -> None:
    """The contract the systemd unit depends on: outcomes are values."""
    assert not isinstance(AlreadyCurrent("abc123"), DeployFailed)
    assert not isinstance(Deployed("abc123"), DeployFailed)
    assert DeployFailed("step", "why").step == "step"


# --- Actually advancing ------------------------------------------------------
#
# The refusals above are only half the contract. These check the deployer does
# the thing it exists for, which nothing else in this file proves.


def test_new_commits_are_fast_forwarded_in(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    work, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    advance_origin(origin)

    result = advance_checkout()

    assert isinstance(result, Advanced)
    assert (work / "README.md").read_text() == "two\n"
    assert git(work, "rev-parse", "HEAD") == git(origin, "rev-parse", "HEAD")


def test_advancing_reports_the_revision_it_landed_on(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    work, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    advance_origin(origin)

    result = advance_checkout()

    assert isinstance(result, Advanced)
    assert result.revision == git(work, "rev-parse", "--short", "HEAD")


def test_several_commits_land_in_one_go(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A weekend of merges is one deploy, not one per commit."""
    work, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    for index in range(3):
        (origin / f"file{index}.txt").write_text("x\n")
        git(origin, "add", ".")
        git(origin, "commit", "-qm", f"change {index}")

    assert isinstance(advance_checkout(), Advanced)
    assert git(work, "rev-parse", "HEAD") == git(origin, "rev-parse", "HEAD")
    assert (work / "file2.txt").exists()


def test_advancing_twice_is_a_no_op_the_second_time(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The timer fires every few minutes; all but one tick must do nothing."""
    _, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    advance_origin(origin)

    assert isinstance(advance_checkout(), Advanced)
    assert isinstance(advance_checkout(), AlreadyCurrent)


def test_a_failed_rebuild_is_reported_not_raised(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """deploy() composes the halves: a rebuild failure surfaces as a result."""
    _, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    advance_origin(origin)
    monkeypatch.setattr(
        "workbench.deploy.rebuild_and_restart",
        lambda: DeployFailed("applying migrations", "boom"),
    )

    result = deploy()

    assert isinstance(result, DeployFailed)
    assert result.step == "applying migrations"


def test_a_successful_rebuild_reports_the_new_revision(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    work, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    advance_origin(origin)
    monkeypatch.setattr("workbench.deploy.rebuild_and_restart", lambda: None)

    result = deploy()

    assert isinstance(result, Deployed)
    assert result.revision == git(work, "rev-parse", "--short", "HEAD")


def test_nothing_is_rebuilt_when_there_is_nothing_to_deploy(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The common tick must not pay for a sync and a restart."""
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    calls: list[int] = []
    monkeypatch.setattr(
        "workbench.deploy.rebuild_and_restart",
        lambda: calls.append(1),
    )

    assert isinstance(deploy(), AlreadyCurrent)
    assert calls == []


# --- Restoring a snapshot before migrating -----------------------------------
#
# Staging copies production's database over its own before running migrations,
# so a revision meets real rows before it meets the machine you depend on.
# Production must never do this: it would be overwriting live data every deploy.


def make_database(path: Path, rows: int = 3) -> None:
    """A WAL-mode database with content, like the one on the server."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
        connection.executemany(
            "INSERT INTO users (name) VALUES (?)", [(f"user-{n}",) for n in range(rows)]
        )


def count_users(path: Path) -> int:
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute("SELECT count(*) FROM users").fetchone()[0]


def test_no_restore_configured_is_a_no_op(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("WORKBENCH_RESTORE_FROM", raising=False)

    assert restore_snapshot() is None


def test_a_snapshot_replaces_this_instances_database(
    checkout: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
        "workbench.deploy._run",
        lambda argv, **_: calls.append(argv),
    )

    run_acceptance()

    assert calls == []


def test_acceptance_runs_when_a_snapshot_is_restored(
    checkout: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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

    monkeypatch.setattr("workbench.deploy._run", fake_run)

    run_acceptance()

    assert any("staging_acceptance.py" in " ".join(argv) for argv in calls)


# --- Dropping privileges -----------------------------------------------------
#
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
    environment = _owner_environment()
    owner = repo_owner()

    assert environment["HOME"] == owner.pw_dir
    assert environment["USER"] == owner.pw_name
    assert environment["LOGNAME"] == owner.pw_name


def test_the_owner_environment_keeps_the_rest_of_the_environment(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the identity changes; WORKBENCH_* and PATH still have to arrive."""
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "somewhere")

    environment = _owner_environment()

    assert environment["WORKBENCH_DEPLOY_BRANCH"] == "somewhere"
    assert "PATH" in environment


def test_repo_owner_is_the_account_owning_the_checkout(checkout: tuple[Path, Path]) -> None:
    work, _ = checkout

    assert repo_owner().pw_uid == work.stat().st_uid


def test_commands_still_run_when_there_is_nothing_to_drop(checkout: tuple[Path, Path]) -> None:
    """Unprivileged is the normal case for a developer running this by hand."""
    result = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], as_owner=True, timeout=30)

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
        Path(__file__).resolve().parent.parent / "scripts" / "staging_acceptance.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.EXIT_NOT_REPORTED == ACCEPTANCE_EXIT_NOT_REPORTED


def test_production_never_runs_acceptance(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("WORKBENCH_RESTORE_FROM", raising=False)
    monkeypatch.delenv("WORKBENCH_INSTANCE", raising=False)
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "workbench.deploy._run",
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


# --- Acceptance converges, rather than firing once and never again ------------
#
# The gap these close was observed on the real server, which is the only reason
# it is written down this precisely. A deploy pulled a commit, crashed after the
# fast-forward, and left the checkout advanced. Every tick after that was
# AlreadyCurrent, so acceptance — which only ran on a tick that advanced — never
# ran for that commit at all. No status ever arrived, promotion waited forever,
# and nothing on the machine looked wrong: the service was healthy and serving
# the new code.


@pytest.fixture
def staging(checkout: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An instance that restores a snapshot, which is what makes it disposable."""
    work, _ = checkout
    source = tmp_path / "prod" / "workbench.db"
    make_database(source)
    monkeypatch.setenv("WORKBENCH_RESTORE_FROM", str(source))
    monkeypatch.setenv("WORKBENCH_INSTANCE", "staging")
    monkeypatch.setenv("WORKBENCH_DB", str(work / "data" / "workbench.db"))
    (work / "data").mkdir(parents=True, exist_ok=True)
    (work / "scripts").mkdir(parents=True, exist_ok=True)
    (work / "scripts" / "staging_acceptance.py").write_text("")
    return work


def test_a_revision_nobody_has_reported_on_is_outstanding(staging: Path) -> None:
    assert acceptance_is_outstanding()


def test_a_revision_already_reported_on_is_not(
    staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("workbench.deploy.current_revision", lambda: "abc1234")
    record_acceptance_reported("abc1234")

    assert not acceptance_is_outstanding()


def test_a_new_revision_makes_it_outstanding_again(
    staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_acceptance_reported("abc1234")
    monkeypatch.setattr("workbench.deploy.current_revision", lambda: "def5678")

    assert acceptance_is_outstanding()


def test_production_is_never_outstanding(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance mutates data as it goes, so it may only ever run where losing
    that data is fine. Nothing about this marker changes which places those are."""
    monkeypatch.delenv("WORKBENCH_RESTORE_FROM", raising=False)

    assert not acceptance_is_outstanding()


def test_a_verdict_that_never_reached_github_is_retried(
    staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one outcome worth retrying: the checks ran and the answer exists, it
    just did not arrive. A restored token then fixes it with no other action —
    whereas recording it would strand the commit exactly as the bug did."""
    monkeypatch.setattr(
        "workbench.deploy._run",
        lambda argv, **_: subprocess.CompletedProcess(argv, 3, "", ""),
    )

    run_acceptance()

    assert acceptance_is_outstanding()


@pytest.mark.parametrize("verdict", [0, 1])
def test_a_verdict_that_arrived_is_not_repeated(
    staging: Path, monkeypatch: pytest.MonkeyPatch, verdict: int
) -> None:
    """Red counts as reported. Re-running a failing acceptance every five
    minutes would post the same red status forever and burn a rate-limit window
    doing it — the commit is blocked either way, which is the point."""
    monkeypatch.setattr(
        "workbench.deploy._run",
        lambda argv, **_: subprocess.CompletedProcess(argv, verdict, "", ""),
    )

    run_acceptance()

    assert not acceptance_is_outstanding()


def test_an_unrecordable_marker_does_not_break_the_deploy(
    staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failing to record costs a repeated acceptance run, which is wasteful
    rather than wrong — and a deploy must not die on it."""
    monkeypatch.setattr(
        "workbench.deploy.acceptance_marker",
        lambda: staging / "nonexistent" / "marker",
    )

    record_acceptance_reported("abc1234")


def test_a_tick_after_a_failed_deploy_still_reports(
    staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole bug, end to end.

    The checkout is already at the new revision — a previous deploy pulled it
    and then died — so this tick is AlreadyCurrent and does not rebuild
    anything. It must still notice that nobody has reported on this revision.
    """
    monkeypatch.setattr(
        "workbench.deploy.advance_checkout", lambda: AlreadyCurrent(revision="ad68962")
    )
    monkeypatch.setattr("workbench.deploy.refresh_units", lambda: None)
    ran: list[str] = []
    monkeypatch.setattr("workbench.deploy.run_acceptance", lambda: ran.append("acceptance"))

    result = deploy()

    assert isinstance(result, AlreadyCurrent)
    assert ran == ["acceptance"]


def test_an_idle_tick_does_not_re_run_acceptance(
    staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The common case is a machine with nothing to do, every five minutes,
    forever. Acceptance drives the app and rewrites the database — running it
    on every idle tick would be far worse than the bug it fixes."""
    monkeypatch.setattr("workbench.deploy.current_revision", lambda: "ad68962")
    record_acceptance_reported("ad68962")
    monkeypatch.setattr(
        "workbench.deploy.advance_checkout", lambda: AlreadyCurrent(revision="ad68962")
    )
    monkeypatch.setattr("workbench.deploy.refresh_units", lambda: None)
    ran: list[str] = []
    monkeypatch.setattr("workbench.deploy.run_acceptance", lambda: ran.append("acceptance"))

    deploy()

    assert ran == []


# --- The service converges too ------------------------------------------------
#
# The third step found conditioned on "something changed this tick", and the one
# with the worst symptom. A deploy pulled a commit and died before the restart,
# so the checkout was new, the units were new, and an old process went on
# serving requests — with every later tick AlreadyCurrent and never restarting
# it. Production sat like that until somebody went and looked.


@pytest.fixture
def deployable(checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> Path:
    work, _ = checkout
    monkeypatch.setenv("WORKBENCH_DB", str(work / "data" / "workbench.db"))
    (work / "data").mkdir(parents=True, exist_ok=True)
    return work


def test_a_service_started_into_an_older_revision_is_stale(
    deployable: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_serving("aaaaaaa")
    monkeypatch.setattr("workbench.deploy.current_revision", lambda: "bbbbbbb")

    assert service_is_stale()


def test_a_service_on_the_current_revision_is_not(
    deployable: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("workbench.deploy.current_revision", lambda: "bbbbbbb")
    record_serving("bbbbbbb")

    assert not service_is_stale()


def test_a_machine_that_has_never_recorded_is_not_stale(deployable: Path) -> None:
    """Deliberate, and the opposite choice is worse. Treating an absent marker
    as stale would restart the service every five minutes forever on a machine
    where the marker cannot be written — a worse failure than the one this
    fixes."""
    assert not service_is_stale()


def test_an_idle_tick_seeds_the_marker(deployable: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seeding matters as much as restarting: the marker only tells stale from
    current once it exists, and the deploy that would have created it is
    exactly the one that crashed."""
    monkeypatch.setattr("workbench.deploy.current_revision", lambda: "bbbbbbb")

    converge_service()

    assert (deployable / "data" / "serving-revision").read_text().strip() == "bbbbbbb"


def test_a_stale_service_is_restarted_on_an_idle_tick(
    deployable: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bug, end to end. Nothing was pulled this tick — the previous deploy
    pulled it and then died — so only the marker can reveal it."""
    record_serving("aaaaaaa")
    monkeypatch.setattr("workbench.deploy.current_revision", lambda: "bbbbbbb")
    restarts: list[str] = []
    monkeypatch.setattr(
        "workbench.deploy.restart_service", lambda: restarts.append("restart") and None
    )

    converge_service()

    assert restarts == ["restart"]


def test_a_current_service_is_left_alone(deployable: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every five minutes, forever. Restarting a healthy service on an idle
    tick would be a far worse bug than the one being fixed."""
    monkeypatch.setattr("workbench.deploy.current_revision", lambda: "bbbbbbb")
    record_serving("bbbbbbb")
    restarts: list[str] = []
    monkeypatch.setattr(
        "workbench.deploy.restart_service", lambda: restarts.append("restart") and None
    )

    converge_service()

    assert restarts == []


def test_what_is_recorded_is_a_revision_that_answered(
    deployable: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recorded after the health check, not after the restart command returns.
    A service that was started and never came up is not one that is serving."""
    monkeypatch.setattr("workbench.deploy.current_revision", lambda: "bbbbbbb")
    monkeypatch.setattr(
        "workbench.deploy._run",
        lambda argv, **_: subprocess.CompletedProcess(argv, 0, "", ""),
    )
    monkeypatch.setattr("workbench.install.health_check", lambda: "it never answered")

    failure = restart_service()

    assert isinstance(failure, DeployFailed)
    assert not (deployable / "data" / "serving-revision").exists()


def test_a_deploy_generates_push_keys_that_are_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The third thing to arrive by deploy that only the installer used to
    create, after the units and the polkit rule — and it failed the same way
    both of those did: notifications reached production, the unit was
    re-rendered to read the env file, and the page still said there were no
    keys because nobody had a reason to re-run `install.sh`."""
    called: list[int] = []
    monkeypatch.setattr("workbench.install.systemd_is_running", lambda: True)
    monkeypatch.setattr("workbench.install.install_units", lambda: set())
    monkeypatch.setattr("workbench.install.install_polkit_rule", lambda: False)
    monkeypatch.setattr(
        "workbench.install.ensure_notification_keys", lambda account: called.append(1)
    )
    monkeypatch.setattr("workbench.deploy.repo_owner", lambda: None)

    assert refresh_units() is None
    assert called == [1]


def test_a_deploy_survives_push_keys_it_cannot_generate(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A machine without them sends no notifications and is otherwise fine,
    which is not worth leaving a checkout half-deployed over."""

    def explode(account: str) -> Never:
        raise RuntimeError("no /etc/workbench")

    monkeypatch.setattr("workbench.install.systemd_is_running", lambda: True)
    monkeypatch.setattr("workbench.install.install_units", lambda: set())
    monkeypatch.setattr("workbench.install.install_polkit_rule", lambda: False)
    monkeypatch.setattr("workbench.install.ensure_notification_keys", explode)
    monkeypatch.setattr("workbench.deploy.repo_owner", lambda: None)

    with caplog.at_level("WARNING"):
        assert refresh_units() is None

    assert "no /etc/workbench" in caplog.text


def test_the_deployer_imports_every_workbench_module_before_it_pulls() -> None:
    # A function-level import loads the *new* module off disk beside an *old*
    # `workbench.config` already in sys.modules, and dies on a name only the new
    # config has. Happened twice: once through `install`, once through
    # `install_node`. See "A process that pulls new code must not lazily import
    # it" in docs/learning-notes.md.
    tree = ast.parse(Path(deploy_module.__file__).read_text())
    late = [
        f"line {node.lineno}"
        for function in ast.walk(tree)
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef))
        for node in ast.walk(function)
        if (isinstance(node, ast.ImportFrom) and (node.module or "").startswith("workbench"))
        or (
            isinstance(node, ast.Import)
            and any(alias.name.startswith("workbench") for alias in node.names)
        )
    ]
    assert not late, f"deploy.py imports workbench code inside a function: {late}"


def test_a_gaming_node_deploy_converges_sunshine_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hand-set `gamepad = x360` went unnoticed because only the installer
    ever wrote sunshine.conf."""
    calls = []
    monkeypatch.setattr(deploy_module, "is_inference_node", lambda: False)
    monkeypatch.setattr(deploy_module, "is_client_node", lambda: False)
    monkeypatch.setattr(deploy_module, "is_gaming_node", lambda: True)
    monkeypatch.setattr(deploy_module.render, "converge", lambda: calls.append("render"))
    monkeypatch.setattr(deploy_module, "converge_node_listener", lambda: calls.append("listener"))
    for name in ("converge_steam_session", "converge_sunshine_conf", "register_with_head"):
        monkeypatch.setattr(deploy_module.install_node, name, lambda name=name: calls.append(name))

    assert deploy_module.converge_node() is None
    assert "converge_sunshine_conf" in calls


class _Ran:
    def __init__(self, returncode: int = 0, stderr: str = "", stdout: str = "") -> None:
        self.returncode = returncode
        self.stderr = stderr
        self.stdout = stdout


def _a_node_at(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, revision: str | None
) -> list[list[str]]:
    monkeypatch.setattr(deploy_module, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(deploy_module, "ensure_data_dir", lambda: None)
    monkeypatch.setattr(deploy_module, "current_revision", lambda: revision)
    ran: list[list[str]] = []
    monkeypatch.setattr(deploy_module, "_run", lambda argv, **k: ran.append(argv) or _Ran())
    return ran


def test_a_node_listener_with_no_record_is_restarted_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Every node that predates the marker is running the listener it loaded
    at boot, so absent means stale here."""
    ran = _a_node_at(monkeypatch, tmp_path, "9ad1122")

    assert deploy_module.converge_node_listener() is True
    assert ran == [["systemctl", "try-restart", "workbench-node.service"]]

    assert deploy_module.converge_node_listener() is False
    assert len(ran) == 1


def test_a_node_listener_is_restarted_when_the_code_moves(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / deploy_module.NODE_LISTENER_MARKER).write_text("506d867\n")
    ran = _a_node_at(monkeypatch, tmp_path, "9ad1122")

    assert deploy_module.converge_node_listener() is True
    assert (tmp_path / deploy_module.NODE_LISTENER_MARKER).read_text().strip() == "9ad1122"
    assert len(ran) == 1


def test_a_failed_listener_restart_is_retried_next_tick(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _a_node_at(monkeypatch, tmp_path, "9ad1122")
    monkeypatch.setattr(
        deploy_module, "_run", lambda argv, **k: _Ran(returncode=1, stderr="Access denied")
    )

    assert deploy_module.converge_node_listener() is False
    assert not (tmp_path / deploy_module.NODE_LISTENER_MARKER).exists()


@pytest.fixture
def real_remote_control_enable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        deploy_module, "converge_remote_control_enabled", _real_converge_remote_control_enabled
    )


_real_converge_remote_control_enabled = deploy_module.converge_remote_control_enabled


def test_a_head_deploy_makes_the_workspace_before_enabling(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first start a deploy caused failed at NAMESPACE, every two seconds,
    because only the installer ever created the session's directory."""
    calls: list[str] = []
    monkeypatch.setattr("workbench.install.systemd_is_running", lambda: True)
    monkeypatch.setattr("workbench.install.install_units", lambda: set())
    monkeypatch.setattr("workbench.install.install_polkit_rule", lambda: False)
    monkeypatch.setattr("workbench.install.ensure_notification_keys", lambda account: None)
    monkeypatch.setattr("workbench.deploy.repo_owner", lambda: None)
    monkeypatch.setattr(
        "workbench.install.ensure_remote_control_workspace",
        lambda account: calls.append("workspace"),
    )
    monkeypatch.setattr(
        deploy_module, "converge_remote_control_enabled", lambda: calls.append("enable")
    )

    assert refresh_units() is None
    assert calls == ["workspace", "enable"]


def test_the_remote_control_session_is_enabled_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, real_remote_control_enable: None
) -> None:
    """The timer delivered the unit and never enabled it, so it never ran."""
    ran = _a_node_at(monkeypatch, tmp_path, "9ad1122")

    assert deploy_module.converge_remote_control_enabled() is True
    assert ran == [["systemctl", "enable", "--now", "workbench-remote-control.service"]]

    assert deploy_module.converge_remote_control_enabled() is False
    assert len(ran) == 1


def test_a_failed_remote_control_enable_is_retried_next_tick(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, real_remote_control_enable: None
) -> None:
    _a_node_at(monkeypatch, tmp_path, "9ad1122")
    monkeypatch.setattr(
        deploy_module, "_run", lambda argv, **k: _Ran(returncode=1, stderr="Access denied")
    )

    assert deploy_module.converge_remote_control_enabled() is False
    assert not (tmp_path / deploy_module.REMOTE_CONTROL_ENABLED_MARKER).exists()


_real_revive_failed_remote_control = deploy_module.revive_failed_remote_control


def _remote_control_showing(monkeypatch: pytest.MonkeyPatch, shown: str) -> list[list[str]]:
    monkeypatch.setattr(
        deploy_module, "revive_failed_remote_control", _real_revive_failed_remote_control
    )
    ran: list[list[str]] = []

    def run(argv: list[str], **kwargs: object) -> _Ran:
        ran.append(argv)
        return _Ran(stdout=shown if argv[1] == "show" else "")

    monkeypatch.setattr(deploy_module, "_run", run)
    return ran


def test_a_session_systemd_gave_up_on_is_started_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """It hit the start limit on a missing directory and stayed down after
    the directory arrived."""
    ran = _remote_control_showing(monkeypatch, "ActiveState=failed\nUnitFileState=enabled\n")

    assert deploy_module.revive_failed_remote_control() is True
    assert ran[1:] == [
        ["systemctl", "reset-failed", "workbench-remote-control.service"],
        ["systemctl", "start", "workbench-remote-control.service"],
    ]


@pytest.mark.parametrize(
    "shown",
    [
        "ActiveState=inactive\nUnitFileState=enabled\n",
        "ActiveState=failed\nUnitFileState=disabled\n",
        "ActiveState=active\nUnitFileState=enabled\n",
    ],
)
def test_a_session_someone_stopped_or_disabled_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, shown: str
) -> None:
    ran = _remote_control_showing(monkeypatch, shown)

    assert deploy_module.revive_failed_remote_control() is False
    assert len(ran) == 1
