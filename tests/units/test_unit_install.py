"""Installing the units, and keeping them installed on every tick."""

import sys
from pathlib import Path
from typing import Never

import pytest
from units_support import directives

from workbench import deploy, install_core
from workbench.rollout import web_service
from workbench.setup import unit_files
from workbench.setup.unit_files import render_unit


def test_a_deploy_installs_everything_an_install_does(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gap that made every run fail with access denied on an updated box.

    `install.sh` wrote the polkit rule and the deployer did not, so a machine
    that only ever updated automatically got the run unit without the
    authorisation to start it. The fix for that would have been a remembered
    manual step, which is the thing the automatic deployer exists to abolish.

    The remote-control unit's own convergence is asserted here too, for the
    same reason: a unit only `install.sh` restarts on change is a unit a
    machine updated by the timer alone never picks a template change up for.
    """
    from workbench.rollout import web_service

    called: list[str] = []

    def fake_install_units() -> set[str]:
        called.append("units")
        return set()

    monkeypatch.setattr("workbench.setup.system.systemd_is_running", lambda: True)
    monkeypatch.setattr("workbench.setup.unit_files.install_units", fake_install_units)
    monkeypatch.setattr(
        "workbench.setup.grants.install_polkit_rule", lambda: called.append("polkit")
    )
    monkeypatch.setattr(
        "workbench.setup.unit_files.converge_remote_control_unit",
        lambda changed: called.append("remote-control"),
    )

    assert web_service.refresh_units() is None
    assert called == ["units", "polkit", "remote-control"]


def test_a_failure_installing_the_rule_is_reported_not_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deploy reports into the journal rather than dying on a traceback."""
    from workbench.rollout import web_service

    monkeypatch.setattr("workbench.setup.system.systemd_is_running", lambda: True)
    monkeypatch.setattr("workbench.setup.unit_files.install_units", lambda: None)

    def explode() -> Never:
        raise OSError("read-only filesystem")

    monkeypatch.setattr("workbench.setup.grants.install_polkit_rule", explode)

    result = web_service.refresh_units()

    assert result is not None
    assert "read-only filesystem" in str(result)


def test_units_are_installed_even_when_there_is_nothing_to_pull(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The trap that left a machine running code whose install half never ran.

    A change to the deployer takes effect on the deploy *after* the one that
    delivered it — the process imported its own code before pulling — so the
    run that brings in a new install step is the last run that does not perform
    it. Without converging on an idle tick, that step then waits for an
    unrelated commit.
    """
    from workbench.rollout import commands

    called: list[str] = []
    monkeypatch.setattr(deploy, "advance_checkout", lambda: commands.AlreadyCurrent("abc1234"))
    monkeypatch.setattr(web_service, "refresh_units", lambda: called.append("refreshed"))

    result = deploy.deploy()

    assert isinstance(result, commands.AlreadyCurrent)
    assert called == ["refreshed"]


def test_an_idle_tick_does_not_restart_anything(monkeypatch: pytest.MonkeyPatch) -> None:
    """Converging is not deploying: nothing was pulled, so nothing is rebuilt."""
    from workbench.rollout import commands

    monkeypatch.setattr(deploy, "advance_checkout", lambda: commands.AlreadyCurrent("abc1234"))
    monkeypatch.setattr(web_service, "refresh_units", lambda: None)
    monkeypatch.setattr(
        deploy, "rebuild_and_restart", lambda: pytest.fail("should not rebuild on an idle tick")
    )

    assert isinstance(deploy.deploy(), commands.AlreadyCurrent)


def test_a_failure_converging_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failure bringing the units into line is reported."""
    from workbench.rollout import commands

    monkeypatch.setattr(deploy, "advance_checkout", lambda: commands.AlreadyCurrent("abc1234"))
    monkeypatch.setattr(
        web_service,
        "refresh_units",
        lambda: commands.DeployFailed("installing systemd units", "nope"),
    )

    assert isinstance(deploy.deploy(), commands.DeployFailed)


def test_the_install_points_at_the_deployments_own_interpreter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Not `sys.executable`, which is a different thing after a relocation.

    The installer is started by `uv run` from whichever checkout someone typed
    `./install.sh` in, and that interpreter path survives both the escalation
    and the handoff to /srv. Printing it tells a person to re-check their
    install using the *abandoned* checkout's virtualenv, which then reports —
    correctly and uselessly — that it is not the deployment.
    """
    monkeypatch.setattr("workbench.setup.system.repo_root", lambda: tmp_path)

    with caplog.at_level("INFO"):
        install_core.report_success()

    assert f"{tmp_path}/.venv/bin/python -m workbench.doctor" in caplog.text
    assert sys.executable not in caplog.text


def test_the_interval_a_person_is_told_matches_the_one_configured() -> None:
    """The schedule moved into the template and the wording stayed behind, so
    nothing but this keeps them honest. Being told deploys land within five
    minutes when they land every fifteen is worse than being told nothing."""
    schedule = next(
        line.split("=", 1)[1]
        for line in directives(render_unit("workbench-deploy.timer.template"))
        if line.startswith("OnCalendar=")
    )

    minutes = schedule.rsplit("/", 1)[-1]
    assert f"{minutes}min" == unit_files.DEPLOY_INTERVAL
