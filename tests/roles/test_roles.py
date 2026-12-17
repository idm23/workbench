"""What a machine is, and everything that keys off the answer.

A head runs Workbench; a node lends it a GPU. The role is one fact, recorded
once by the installer, and three separate things read it: which units belong
here, what a deploy should do, and which questions the doctor asks. This file
covers the fact and all three readers together, because the failure worth
guarding against is them disagreeing — a node that installs the head's units
is a machine with a web service failing on a database that was never created.
"""

from pathlib import Path

import pytest

from workbench import doctor
from workbench.config.machine import ROLE_HEAD, ROLE_NODE, is_node, role, role_marker
from workbench.rollout import commands, node_state, rebuild, web_service
from workbench.setup import unit_files


@pytest.fixture
def marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A `data/` of this test's own, so the marker is this test's marker."""
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "data" / "workbench.db"))
    monkeypatch.delenv("WORKBENCH_ROLE", raising=False)
    path = role_marker()
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def test_a_machine_with_no_marker_is_a_head(marker: Path) -> None:
    """Every install that predates roles is a head, and a laptop checkout
    should behave as one without being told."""
    assert role() == ROLE_HEAD
    assert not is_node()


def test_the_marker_is_what_makes_a_node(marker: Path) -> None:
    """The marker is what makes a node."""
    marker.write_text("node\n")

    assert role() == ROLE_NODE
    assert is_node()


def test_the_environment_beats_the_marker(marker: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """So a person can ask "what would this look like as a node" without
    reinstalling, which is how the node checks get exercised at all here."""
    marker.write_text("head\n")
    monkeypatch.setenv("WORKBENCH_ROLE", "node")

    assert role() == ROLE_NODE


def test_an_unrecognised_role_falls_back_to_head_and_says_so(
    marker: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Quietly treating a typo as a node would install the wrong units."""
    marker.write_text("nodee\n")

    with caplog.at_level("WARNING"):
        assert role() == ROLE_HEAD

    assert "nodee" in caplog.text


def test_a_head_installs_the_app_the_deployer_and_the_run_template(marker: Path) -> None:
    """A head installs the app the deployer and the run template."""
    names = {unit for unit, _template in unit_files.units()}

    assert "workbench.service" in names
    assert "workbench-deploy.timer" in names
    assert "workbench-run@.service" in names


def test_a_node_installs_the_deployer_its_listener_and_nothing_else(marker: Path) -> None:
    """No app, because there is no database to serve; no run template, because
    runs execute on the head. The timer, which is not optional: a node that
    cannot update itself is a manual step for as long as it exists. And the
    listener the head's Play button reaches it through."""
    marker.write_text("node\n")

    names = {unit for unit, _template in unit_files.units()}

    assert names == {"workbench-deploy.service", "workbench-deploy.timer", "workbench-node.service"}


def test_a_node_is_asked_about_its_gpu_and_its_model_server(marker: Path) -> None:
    """A node is asked about its GPU and its model server."""
    marker.write_text("node\n")

    keys = {check.__name__ for check in doctor.checks_for_this_machine()}

    assert "check_gpu" in keys
    assert "check_inference_endpoint" in keys


def test_a_node_is_not_asked_about_work_it_does_not_do(marker: Path) -> None:
    """A report full of correct, unactionable failures is one people skim."""
    marker.write_text("node\n")

    keys = {check.__name__ for check in doctor.checks_for_this_machine()}

    assert "check_deploy_key" not in keys
    assert "check_github_token" not in keys
    assert "check_agent_credential" not in keys
    assert "check_tailscale_serve" not in keys


def test_a_head_is_asked_the_list_it_always_was(
    marker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A head is asked the list it always was."""
    monkeypatch.delenv("WORKBENCH_AGENT_BACKEND", raising=False)

    assert doctor.checks_for_this_machine() == doctor.HEAD_CHECKS


def test_a_head_that_uses_a_local_model_is_asked_about_its_nodes(
    marker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """And only then. Asking unconditionally would put a warning about worker
    nodes on every machine that has never wanted one."""
    monkeypatch.setenv("WORKBENCH_AGENT_BACKEND", "local")

    names = [check.__name__ for check in doctor.checks_for_this_machine()]

    assert names[-1] == "check_inference_node"


def test_a_node_deploy_does_not_migrate_a_database_it_has_not_got(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The node's `data/` holds a role marker and nothing else. Running
    migrations there would create a schema nothing reads, and `alembic check`
    would then be deciding whether a deploy succeeded on a machine that has no
    stake in the answer."""
    monkeypatch.setenv("WORKBENCH_ROLE", "node")
    ran: list[list[str]] = []

    class Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(commands, "uv", lambda: "/usr/bin/uv")
    monkeypatch.setattr(
        commands, "run_step", lambda argv, **_kwargs: (ran.append(argv), Completed())[1]
    )
    monkeypatch.setattr(web_service, "refresh_units", lambda: None)
    monkeypatch.setattr(node_state, "converge_node", lambda: None)
    monkeypatch.setattr(
        web_service,
        "restart_service",
        lambda: pytest.fail("a node restarted an app it never installed"),
    )

    assert rebuild.rebuild_and_restart() is None
    assert not any("alembic" in " ".join(argv) for argv in ran)


def test_a_node_deploy_still_syncs_and_converges_its_units(monkeypatch: pytest.MonkeyPatch) -> None:
    """The two things that must keep happening: the venv the deploy timer runs
    out of, and the units — which is how a change to either reaches a node."""
    monkeypatch.setenv("WORKBENCH_ROLE", "node")
    refreshed: list[int] = []

    class Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(commands, "uv", lambda: "/usr/bin/uv")
    ran: list[list[str]] = []
    monkeypatch.setattr(
        commands, "run_step", lambda argv, **_kwargs: (ran.append(argv), Completed())[1]
    )
    monkeypatch.setattr(web_service, "refresh_units", lambda: refreshed.append(1))
    monkeypatch.setattr(node_state, "converge_node", lambda: None)

    rebuild.rebuild_and_restart()

    assert refreshed == [1]
    assert any("sync" in " ".join(argv) for argv in ran)


def test_a_node_reregisters_on_every_deploy_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not only when something was pulled. `nodes.last_seen_at` is the one
    failure a head can notice by itself — nothing polls — so a node that is
    alive has to keep saying so."""
    monkeypatch.setenv("WORKBENCH_ROLE", "node")
    registered: list[int] = []
    monkeypatch.setattr("workbench.node.inference.install_inference_server", lambda: True)
    monkeypatch.setattr(
        "workbench.node.registration.register_with_head", lambda: registered.append(1)
    )

    assert node_state.converge_node() is None
    assert registered == [1]


def test_a_broken_model_server_does_not_fail_a_deploy(
    offering: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The node is still updated and still reachable. A model server needing
    attention is a thing to say, not a reason to leave a checkout half
    deployed at 3am with nobody watching."""
    monkeypatch.setenv("WORKBENCH_ROLE", "node")

    def explode() -> bool:
        raise RuntimeError("ollama is not installed")

    monkeypatch.setattr("workbench.node.inference.install_inference_server", explode)
    monkeypatch.setattr("workbench.node.registration.register_with_head", lambda: None)

    with caplog.at_level("WARNING"):
        assert node_state.converge_node() is None

    assert "ollama is not installed" in caplog.text
