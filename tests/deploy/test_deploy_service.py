"""What a deploy brings into line: the web service, the push keys and a gaming node."""

import ast
import subprocess
from pathlib import Path
from typing import Never

import pytest

import workbench
from workbench import render
from workbench.node import registration, steam, sunshine
from workbench.rollout import node_state
from workbench.rollout.commands import DeployFailed
from workbench.rollout.web_service import (
    converge_service,
    record_serving,
    refresh_units,
    restart_service,
    service_is_stale,
)

# The third step found conditioned on "something changed this tick", and the one
# with the worst symptom. A deploy pulled a commit and died before the restart,
# so the checkout was new, the units were new, and an old process went on
# serving requests — with every later tick AlreadyCurrent and never restarting
# it. Production sat like that until somebody went and looked.


@pytest.fixture
def deployable(checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> Path:
    """A checkout with a data directory for its markers."""
    work, _ = checkout
    monkeypatch.setenv("WORKBENCH_DB", str(work / "data" / "workbench.db"))
    (work / "data").mkdir(parents=True, exist_ok=True)
    return work


def test_a_service_started_into_an_older_revision_is_stale(
    deployable: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A service started into an older revision is stale."""
    record_serving("aaaaaaa")
    monkeypatch.setattr("workbench.rollout.commands.current_revision", lambda: "bbbbbbb")

    assert service_is_stale()


def test_a_service_on_the_current_revision_is_not(
    deployable: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A service on the current revision is not."""
    monkeypatch.setattr("workbench.rollout.commands.current_revision", lambda: "bbbbbbb")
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
    monkeypatch.setattr("workbench.rollout.commands.current_revision", lambda: "bbbbbbb")

    converge_service()

    assert (deployable / "data" / "serving-revision").read_text().strip() == "bbbbbbb"


def test_a_stale_service_is_restarted_on_an_idle_tick(
    deployable: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bug, end to end. Nothing was pulled this tick — the previous deploy
    pulled it and then died — so only the marker can reveal it."""
    record_serving("aaaaaaa")
    monkeypatch.setattr("workbench.rollout.commands.current_revision", lambda: "bbbbbbb")
    restarts: list[str] = []
    monkeypatch.setattr(
        "workbench.rollout.web_service.restart_service", lambda: restarts.append("restart") and None
    )

    converge_service()

    assert restarts == ["restart"]


def test_a_current_service_is_left_alone(deployable: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every five minutes, forever. Restarting a healthy service on an idle
    tick would be a far worse bug than the one being fixed."""
    monkeypatch.setattr("workbench.rollout.commands.current_revision", lambda: "bbbbbbb")
    record_serving("bbbbbbb")
    restarts: list[str] = []
    monkeypatch.setattr(
        "workbench.rollout.web_service.restart_service", lambda: restarts.append("restart") and None
    )

    converge_service()

    assert restarts == []


def test_what_is_recorded_is_a_revision_that_answered(
    deployable: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recorded after the health check, not after the restart command returns.
    A service that was started and never came up is not one that is serving."""
    monkeypatch.setattr("workbench.rollout.commands.current_revision", lambda: "bbbbbbb")
    monkeypatch.setattr(
        "workbench.rollout.commands.run_step",
        lambda argv, **_: subprocess.CompletedProcess(argv, 0, "", ""),
    )
    monkeypatch.setattr("workbench.setup.service.health_check", lambda: "it never answered")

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
    monkeypatch.setattr("workbench.setup.system.systemd_is_running", lambda: True)
    monkeypatch.setattr("workbench.setup.unit_files.install_units", lambda: set())
    monkeypatch.setattr("workbench.setup.grants.install_polkit_rule", lambda: False)
    monkeypatch.setattr(
        "workbench.setup.records.ensure_notification_keys", lambda account: called.append(1)
    )
    monkeypatch.setattr("workbench.rollout.commands.repo_owner", lambda: None)

    assert refresh_units() is None
    assert called == [1]


def test_a_deploy_survives_push_keys_it_cannot_generate(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A machine without them sends no notifications and is otherwise fine,
    which is not worth leaving a checkout half-deployed over."""

    def explode(account: str) -> Never:
        raise RuntimeError("no /etc/workbench")

    monkeypatch.setattr("workbench.setup.system.systemd_is_running", lambda: True)
    monkeypatch.setattr("workbench.setup.unit_files.install_units", lambda: set())
    monkeypatch.setattr("workbench.setup.grants.install_polkit_rule", lambda: False)
    monkeypatch.setattr("workbench.setup.records.ensure_notification_keys", explode)
    monkeypatch.setattr("workbench.rollout.commands.repo_owner", lambda: None)

    with caplog.at_level("WARNING"):
        assert refresh_units() is None

    assert "no /etc/workbench" in caplog.text


def test_the_deployer_imports_every_workbench_module_before_it_pulls() -> None:
    """The deployer imports every Workbench module before it pulls."""
    # A function-level import loads the *new* module off disk beside an *old*
    # `workbench.config` already in sys.modules, and dies on a name only the new
    # config has. Happened twice: once through `install`, once through
    # `install_node`. See "A process that pulls new code must not lazily import
    # it" in docs/learning-notes.md.
    package = Path(workbench.__file__).parent
    loaded = [package / "deploy.py", package / "render.py"]
    loaded += [
        path for name in ("rollout", "setup", "node") for path in (package / name).glob("*.py")
    ]
    late = [
        f"{path.relative_to(package)}:{node.lineno}"
        for path in loaded
        for function in ast.walk(ast.parse(path.read_text()))
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef))
        for node in ast.walk(function)
        if (isinstance(node, ast.ImportFrom) and (node.module or "").startswith("workbench"))
        or (
            isinstance(node, ast.Import)
            and any(alias.name.startswith("workbench") for alias in node.names)
        )
    ]
    assert len(loaded) > 2
    assert not late, f"the deployer imports workbench code inside a function: {late}"


def test_a_gaming_node_deploy_converges_sunshine_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hand-set `gamepad = x360` went unnoticed because only the installer
    ever wrote sunshine.conf."""
    calls = []
    monkeypatch.setattr(node_state, "is_inference_node", lambda: False)
    monkeypatch.setattr(node_state, "is_client_node", lambda: False)
    monkeypatch.setattr(node_state, "is_gaming_node", lambda: True)
    monkeypatch.setattr(render, "converge", lambda: calls.append("render"))
    monkeypatch.setattr(node_state, "converge_node_listener", lambda: calls.append("listener"))
    for module, name in (
        (steam, "converge_steam_session"),
        (sunshine, "converge_sunshine_conf"),
        (registration, "register_with_head"),
    ):
        monkeypatch.setattr(module, name, lambda name=name: calls.append(name))

    assert node_state.converge_node() is None
    assert "converge_sunshine_conf" in calls
