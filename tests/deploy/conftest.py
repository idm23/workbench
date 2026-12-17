"""Fixtures for the deployer's tests: a checkout with a real remote, and no privileged installs."""

from pathlib import Path

import pytest
from deploy_support import git, make_database


@pytest.fixture(autouse=True)
def no_privileged_installs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never let these tests touch /etc.

    `deploy()` now converges the units on an idle tick as well as a real one,
    and `install_units` writes to /etc/systemd/system with sudo. That is
    covered in `tests/units` against rendered content; here it would be a
    test that asks for a password, or worse, gets one.
    """
    monkeypatch.setattr("workbench.rollout.web_service.refresh_units", lambda: None)
    # Same argument for the restart, which an idle tick now performs when the
    # running service is older than the checkout: here it would be a real
    # `systemctl restart` against whatever this machine happens to have
    # installed. Tests that mean to exercise it patch it back themselves.
    monkeypatch.setattr("workbench.rollout.web_service.restart_service", lambda: None)
    # And the standing session: a real `install -d` in a home directory and
    # a real `systemctl enable --now`. Tests that mean either patch them back.
    monkeypatch.setattr(
        "workbench.setup.account.ensure_remote_control_workspace", lambda account: None
    )
    monkeypatch.setattr(
        "workbench.rollout.web_service.converge_remote_control_enabled", lambda: False
    )
    monkeypatch.setattr("workbench.rollout.web_service.revive_failed_remote_control", lambda: False)
    monkeypatch.setattr("workbench.rollout.web_service.converge_project_sessions", lambda: None)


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
    monkeypatch.setattr("workbench.rollout.commands.repo_root", lambda: work)
    monkeypatch.setattr("workbench.rollout.acceptance.repo_root", lambda: work)
    monkeypatch.setattr("workbench.deploy.repo_root", lambda: work)
    monkeypatch.setattr("workbench.config.paths.repo_root", lambda: work)
    # install too, because the deployer's privilege drop lives there now — one
    # copy shared with the installer rather than two that can drift.
    monkeypatch.setattr("workbench.setup.system.repo_root", lambda: work)
    return work, origin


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
