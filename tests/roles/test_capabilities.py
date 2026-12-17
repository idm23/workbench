"""What a node declares it can do, and the units and upkeep that follow from it."""

import subprocess
from pathlib import Path
from typing import Never

import pytest

from workbench import render
from workbench.config.machine import (
    CLIENT,
    GAMING,
    INFERENCE,
    declared_capabilities,
    is_client_node,
    is_gaming_node,
    is_inference_node,
)
from workbench.config.service import gaming_unit_name, steam_up_unit_name
from workbench.rollout import node_state
from workbench.setup import unit_files


def test_a_node_with_no_capabilities_marker_serves_models(offering: Path) -> None:
    """Every node installed before this file existed does exactly that, and
    must keep doing it without anyone re-running the installer."""
    assert declared_capabilities() == [INFERENCE]


def test_a_node_declares_what_it_was_installed_for(offering: Path) -> None:
    """A node declares what it was installed for."""
    offering.write_text("inference,gaming\n")

    assert declared_capabilities() == [INFERENCE, GAMING]


def test_a_declaration_may_leave_out_inference(offering: Path) -> None:
    """A machine bought to drive a TV lends the head a GPU it must never
    dispatch a model to."""
    offering.write_text("gaming\n")

    assert declared_capabilities() == [GAMING]


def test_an_unknown_capability_is_ignored_and_said_out_loud(
    offering: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Warned rather than refused, unlike the installer's flag: this file is
    already on a machine, and a node that stops registering over a typo is
    worse than one that does less than someone thinks."""
    offering.write_text("inference,minecraft\n")

    with caplog.at_level("WARNING"):
        assert declared_capabilities() == [INFERENCE]

    assert "minecraft" in caplog.text


def test_the_environment_beats_the_capabilities_marker(
    offering: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The environment beats the capabilities marker."""
    offering.write_text("inference\n")
    monkeypatch.setenv("WORKBENCH_CAPABILITIES", "gaming")

    assert declared_capabilities() == [GAMING]


def test_a_client_node_serves_no_model(offering: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The decomposition this refactor is for. `--role=node` is the minimum to
    be reachable and updatable; serving a model is a capability like any other.

    Before this, every node installed Ollama whether or not it would ever
    answer - which on an arm64 Raspberry Pi meant a CUDA-shaped install on a
    machine whose job is to *display* a stream."""
    monkeypatch.setenv("WORKBENCH_ROLE", "node")
    offering.write_text("client\n")
    monkeypatch.setattr("workbench.node.client.enable_bluetooth", lambda: True)

    assert is_client_node()
    assert not is_inference_node()
    assert not is_gaming_node()


def test_an_inference_node_is_not_a_client(offering: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An inference node is not a client."""
    monkeypatch.setenv("WORKBENCH_ROLE", "node")
    offering.write_text("inference\n")

    assert is_inference_node()
    assert not is_client_node()


def test_capabilities_compose(offering: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing says a machine does one job. The head asks about each
    separately, which is why this is a list rather than a kind."""
    monkeypatch.setenv("WORKBENCH_ROLE", "node")
    offering.write_text("inference,gaming,client\n")

    assert is_inference_node()
    assert is_gaming_node()
    assert is_client_node()


def test_a_head_is_never_a_client_however_it_is_declared(
    offering: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same reasoning as the gaming switch: these describe what a *node* lends
    the system, and a head is the thing being lent to."""
    monkeypatch.setenv("WORKBENCH_ROLE", "head")
    offering.write_text("inference,client\n")

    assert not is_client_node()
    assert not is_inference_node()


def test_client_is_a_known_capability(
    offering: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A typo is warned about and dropped; `client` must not be one of them."""
    monkeypatch.setenv("WORKBENCH_ROLE", "node")
    offering.write_text("client\n")
    monkeypatch.setattr("workbench.node.client.enable_bluetooth", lambda: True)

    with caplog.at_level("WARNING"):
        assert CLIENT in declared_capabilities()

    assert "client" not in caplog.text


def test_a_gaming_node_also_gets_the_switch(
    offering: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rendered by `units()` rather than by the gaming installer, so a deploy
    converges it. A unit only the installer writes is a unit a machine updated
    by the timer never gets, which this project has learned three times."""
    monkeypatch.setenv("WORKBENCH_ROLE", "node")
    offering.write_text("inference,gaming\n")

    names = [name for name, _ in unit_files.units()]

    assert f"{gaming_unit_name()}.service" in names
    # Still a node: no app, no run template.
    assert not any(name.startswith("workbench.service") for name in names)


def test_a_plain_node_gets_no_switch(offering: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A plain node gets no switch."""
    monkeypatch.setenv("WORKBENCH_ROLE", "node")
    offering.write_text("inference\n")

    assert f"{gaming_unit_name()}.service" not in [name for name, _ in unit_files.units()]


def test_a_head_gets_no_switch_however_it_is_declared(
    offering: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The switch is about lending a GPU elsewhere. A head has nowhere to lend
    it to, and `is_gaming_node` says so rather than the capability alone."""
    monkeypatch.setenv("WORKBENCH_ROLE", "head")
    offering.write_text("inference,gaming\n")

    assert not is_gaming_node()
    assert f"{gaming_unit_name()}.service" not in [name for name, _ in unit_files.units()]


def test_a_deploy_does_not_take_the_gpu_back_mid_game(
    offering: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The one thing a five-minute timer must not converge unannounced.

    Rewriting the drop-in restarts ollama, which takes the VRAM back from
    underneath whoever is playing. The next idle tick converges it instead —
    deciding from state, which is what these ticks already do.
    """
    monkeypatch.setenv("WORKBENCH_ROLE", "node")
    converged: list[int] = []
    registered: list[int] = []
    monkeypatch.setattr(node_state, "gpu_is_busy_elsewhere", lambda: True)
    monkeypatch.setattr(
        "workbench.node.inference.install_inference_server", lambda: converged.append(1)
    )
    monkeypatch.setattr(
        "workbench.node.registration.register_with_head", lambda: registered.append(1)
    )

    with caplog.at_level("INFO"):
        assert node_state.converge_node() is None

    assert converged == []
    # Still heartbeats, and that is the point: a busy node is not a gone node.
    assert registered == [1]
    assert gaming_unit_name() in caplog.text


def test_an_idle_node_converges_normally(offering: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An idle node converges normally."""
    monkeypatch.setenv("WORKBENCH_ROLE", "node")
    converged: list[int] = []
    monkeypatch.setattr(node_state, "gpu_is_busy_elsewhere", lambda: False)
    monkeypatch.setattr(
        "workbench.node.inference.install_inference_server", lambda: converged.append(1)
    )
    monkeypatch.setattr("workbench.node.registration.register_with_head", lambda: None)

    assert node_state.converge_node() is None
    assert converged == [1]


def test_a_client_only_node_never_touches_a_model_server(
    offering: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deploy used to converge the model server on every node, so a
    client-only Raspberry Pi with no `ollama` would have had Ollama's installer
    piped into a shell on its first tick. The installer already asked which
    capabilities were declared; now the deploy does too."""
    monkeypatch.setenv("WORKBENCH_ROLE", "node")
    offering.write_text("client\n")
    monkeypatch.setattr("workbench.node.client.enable_bluetooth", lambda: True)
    clients: list[int] = []
    monkeypatch.setattr(
        "workbench.node.inference.install_inference_server",
        lambda: pytest.fail("a client-only node was handed a model server"),
    )
    monkeypatch.setattr(
        "workbench.node.client.converge_client_unit", lambda: bool(clients.append(1))
    )
    monkeypatch.setattr("workbench.node.registration.register_with_head", lambda: None)

    assert node_state.converge_node() is None
    assert clients == [1]


def test_an_inference_node_is_not_handed_a_client(
    offering: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An inference node is not handed a client."""
    monkeypatch.setenv("WORKBENCH_ROLE", "node")
    offering.write_text("inference\n")
    monkeypatch.setattr(node_state, "gpu_is_busy_elsewhere", lambda: False)
    monkeypatch.setattr("workbench.node.inference.install_inference_server", lambda: True)
    monkeypatch.setattr(
        "workbench.node.client.converge_client_unit",
        lambda: pytest.fail("a node with no screen converged a client unit"),
    )
    monkeypatch.setattr("workbench.node.registration.register_with_head", lambda: None)

    assert node_state.converge_node() is None


def test_a_client_node_turns_its_bluetooth_on_every_tick(
    offering: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So a radio that came back blocked after a reboot is on again within
    one tick, before anyone reaches for a controller."""
    monkeypatch.setenv("WORKBENCH_ROLE", "node")
    offering.write_text("client\n")
    enabled: list[int] = []
    monkeypatch.setattr("workbench.node.client.converge_client_unit", lambda: False)
    monkeypatch.setattr("workbench.node.client.enable_bluetooth", lambda: bool(enabled.append(1)))
    monkeypatch.setattr("workbench.node.registration.register_with_head", lambda: None)

    assert node_state.converge_node() is None
    assert enabled == [1]


def test_a_broken_client_does_not_fail_a_deploy(
    offering: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A broken client does not fail a deploy."""
    monkeypatch.setenv("WORKBENCH_ROLE", "node")
    offering.write_text("client\n")
    monkeypatch.setattr("workbench.node.client.enable_bluetooth", lambda: True)
    registered: list[int] = []

    def explode() -> bool:
        raise RuntimeError("systemctl exploded")

    monkeypatch.setattr("workbench.node.client.converge_client_unit", explode)
    monkeypatch.setattr(
        "workbench.node.registration.register_with_head", lambda: registered.append(1)
    )

    with caplog.at_level("WARNING"):
        assert node_state.converge_node() is None

    assert "systemctl exploded" in caplog.text
    assert registered == [1]


def test_a_gaming_node_converges_its_render_surface(
    offering: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So a server that is blanking stops, without anyone logging in."""
    monkeypatch.setenv("WORKBENCH_ROLE", "node")
    offering.write_text("inference,gaming\n")
    monkeypatch.setattr(node_state, "gpu_is_busy_elsewhere", lambda: False)
    monkeypatch.setattr("workbench.node.inference.install_inference_server", lambda: True)
    monkeypatch.setattr("workbench.node.registration.register_with_head", lambda: None)
    converged: list[int] = []
    monkeypatch.setattr(render, "converge", lambda: converged.append(1))

    assert node_state.converge_node() is None
    assert converged == [1]


def test_a_node_that_does_not_game_has_no_render_surface_to_converge(
    offering: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A node that does not game has no render surface to converge."""
    monkeypatch.setenv("WORKBENCH_ROLE", "node")
    offering.write_text("inference\n")
    monkeypatch.setattr(node_state, "gpu_is_busy_elsewhere", lambda: False)
    monkeypatch.setattr("workbench.node.inference.install_inference_server", lambda: True)
    monkeypatch.setattr("workbench.node.registration.register_with_head", lambda: None)
    monkeypatch.setattr(render, "converge", lambda: pytest.fail("no gaming, no render surface"))

    assert node_state.converge_node() is None


def test_a_machine_without_systemd_is_never_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    """The container the fresh-install test runs in, and any laptop checkout."""
    monkeypatch.setattr("workbench.setup.system.systemd_is_running", lambda: False)

    assert node_state.gpu_is_busy_elsewhere() is False


def test_not_being_able_to_ask_converges_rather_than_stalls(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Not knowing is not the same as knowing it is idle — but a node that
    stopped updating over a transient would be worse than a restarted model
    server. Converge, and say why."""
    monkeypatch.setattr("workbench.setup.system.systemd_is_running", lambda: True)

    def missing(*args: object, **kwargs: object) -> Never:
        raise OSError("systemctl vanished")

    monkeypatch.setattr(subprocess, "run", missing)

    with caplog.at_level("WARNING"):
        assert node_state.gpu_is_busy_elsewhere() is False

    assert "systemctl vanished" in caplog.text


def test_a_gaming_node_with_a_player_gets_the_unit_that_starts_their_steam(
    offering: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gaming node with a player gets the unit that starts their Steam."""
    monkeypatch.setenv("WORKBENCH_ROLE", "node")
    monkeypatch.setenv("WORKBENCH_GAMING_USER", "ian")
    offering.write_text("inference,gaming\n")

    assert f"{steam_up_unit_name()}.service" in [name for name, _ in unit_files.units()]


def test_no_steam_unit_without_a_player_to_start_it_for(
    offering: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It names the account in its command line; with none it would name `@`."""
    monkeypatch.setenv("WORKBENCH_ROLE", "node")
    monkeypatch.delenv("WORKBENCH_GAMING_USER", raising=False)
    offering.write_text("inference,gaming\n")

    assert f"{steam_up_unit_name()}.service" not in [name for name, _ in unit_files.units()]
