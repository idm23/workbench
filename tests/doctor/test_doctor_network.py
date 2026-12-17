"""The doctor's checks of the tailnet and the other nodes."""

import json
import shutil
from collections.abc import Sequence

import pytest
from doctor_support import answer

from workbench.health import head, network, probes
from workbench.health.records import CheckState
from workbench.nodes import Endpoint

# --- Tailscale -----------------------------------------------------------------


def test_nothing_published_is_a_warning_even_though_the_probe_succeeded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`tailscale serve status` answers `{}` and exits 0 with nothing served.

    Reading the exit code instead of the output is the obvious mistake here,
    and it would report a silent machine as healthy.
    """
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/tailscale")
    monkeypatch.setattr(probes, "run_probe", answer(stdout="{}"))

    check = network.check_tailscale_serve()

    assert check.state is CheckState.WARN
    assert check.fix == "tailscale serve --bg 8787"


def test_this_instances_port_being_published_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The check passes when the tailnet publishes this instance's port."""
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/tailscale")
    served = {"Web": {"host:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8787"}}}}}
    monkeypatch.setattr(probes, "run_probe", answer(stdout=json.dumps(served)))

    assert network.check_tailscale_serve().state is CheckState.OK


def test_the_other_instances_port_does_not_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """Production and staging share a tailnet and a machine. "Something is
    served" would report staging as published because production is."""
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/tailscale")
    served = {"Web": {"host:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8788"}}}}}
    monkeypatch.setattr(probes, "run_probe", answer(stdout=json.dumps(served)))

    assert network.check_tailscale_serve().state is CheckState.WARN


def test_no_tailscale_at_all_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """A machine that is not on a tailnet is not a machine that is broken."""
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    check = network.check_tailscale_serve()

    assert check.state is CheckState.UNKNOWN
    assert not check.failed


def test_unreadable_serve_output_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """Output from `tailscale serve` that cannot be read is unknown."""
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/tailscale")
    monkeypatch.setattr(probes, "run_probe", answer(stdout="not json"))

    assert network.check_tailscale_serve().state is CheckState.UNKNOWN


class _Node:
    """Enough of a node row for the head's check to read."""

    def __init__(self, name: str, capabilities: Sequence[str]) -> None:
        self.name = name
        self.capabilities = capabilities


def _nodes_seen(
    monkeypatch: pytest.MonkeyPatch, registered: Sequence[_Node], chosen: Endpoint | None = None
) -> None:
    """Answer the head's two questions without a database behind them."""
    import contextlib

    from workbench import nodes

    monkeypatch.setattr("workbench.database.db.session_scope", lambda: contextlib.nullcontext(None))
    monkeypatch.setattr(nodes, "known_nodes", lambda _db: registered)
    monkeypatch.setattr(nodes, "inference_endpoint", lambda _db: chosen)


# --- The command line ----------------------------------------------------------


def test_a_node_that_is_busy_warns_rather_than_failing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Registered, seen a moment ago, and streaming a game. Nothing is broken,
    and reporting a healthy machine as down is how a report earns being
    skimmed."""
    _nodes_seen(monkeypatch, [_Node("homebox-node-1", ["gaming"])])

    check = head.check_inference_node()

    assert check.state is CheckState.WARN
    assert "homebox-node-1" in check.detail
    assert "gaming" in check.detail


def test_a_node_that_offers_inference_and_does_not_answer_still_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The original meaning, kept: it said it would and it did not."""
    _nodes_seen(monkeypatch, [_Node("homebox-node-1", ["inference"])], chosen=None)

    check = head.check_inference_node()

    assert check.state is CheckState.FAIL
    assert "none answered" in check.detail
