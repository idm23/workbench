"""The buttons a head presses on a node.

The listener is unauthenticated on the LAN, so what is worth pinning is that a
request can only choose *whether* a fixed thing happens, never what: two verbs,
each a `systemctl` call on a unit named by the node itself.
"""

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator, Sequence
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from workbench import node_control
from workbench.agents.tests.helpers import text_at
from workbench.config.service import CLIENT_UNIT_NAME, steam_up_unit_name
from workbench.jsontypes import JsonObject


@pytest.fixture
def node(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """A node, with a record of what its buttons asked systemd for."""
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "data" / "workbench.db"))
    monkeypatch.setenv("WORKBENCH_ROLE", "node")
    monkeypatch.setenv("WORKBENCH_GAMING_USER", "ian")
    calls: list[tuple[str, str]] = []

    def fake(verb: str, unit: str) -> str | None:
        calls.append((verb, unit))
        return None

    monkeypatch.setattr(node_control, "_systemctl", fake)
    return calls


def test_a_client_starts_and_stops_its_stream(
    node: Sequence[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client starts and stops its stream."""
    monkeypatch.setenv("WORKBENCH_CAPABILITIES", "client")

    assert node_control.press("start")["ok"]
    assert node_control.press("stop")["ok"]
    assert node == [("start", CLIENT_UNIT_NAME), ("stop", CLIENT_UNIT_NAME)]


def test_a_gaming_node_starts_steam_and_never_stops_it(
    node: Sequence[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stopping Steam would end a game somebody is in the middle of."""
    monkeypatch.setenv("WORKBENCH_CAPABILITIES", "inference,gaming")

    node_control.press("start")
    node_control.press("stop")

    assert node == [("start", f"{steam_up_unit_name()}.service")]


def test_a_node_that_is_both_starts_steam_before_the_stream(
    node: Sequence[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A node that both games and streams starts Steam first."""
    monkeypatch.setenv("WORKBENCH_CAPABILITIES", "gaming,client")

    node_control.press("start")

    assert node == [("start", f"{steam_up_unit_name()}.service"), ("start", CLIENT_UNIT_NAME)]


def test_a_failure_is_reported_and_the_rest_still_tried(
    node: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure is reported and the rest still tried."""
    monkeypatch.setenv("WORKBENCH_CAPABILITIES", "gaming,client")
    monkeypatch.setattr(
        node_control,
        "_systemctl",
        lambda verb, unit: "Access denied" if "steam" in unit else node.append((verb, unit)),
    )

    outcome = node_control.press("start")

    assert outcome["ok"] is False
    assert outcome["failed"] == ["Access denied"]
    assert node == [("start", CLIENT_UNIT_NAME)]


@pytest.fixture
def listening(node: Sequence[tuple[str, str]], monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """The listener's address, on a client node."""
    monkeypatch.setenv("WORKBENCH_CAPABILITIES", "client")
    server = ThreadingHTTPServer(("127.0.0.1", 0), node_control.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def _post(url: str) -> tuple[int, JsonObject]:
    request = urllib.request.Request(url, data=b"", method="POST")
    try:
        with urllib.request.urlopen(request, timeout=5) as answer:
            return answer.status, json.loads(answer.read())
    except urllib.error.HTTPError as error:
        with error:
            return error.code, json.loads(error.read())


def test_the_listener_presses_a_button(listening: str, node: Sequence[tuple[str, str]]) -> None:
    """The listener presses a button."""
    status, body = _post(f"{listening}/stream/start")

    assert status == 200 and body["ok"]
    assert node == [("start", CLIENT_UNIT_NAME)]


@pytest.mark.parametrize("path", ["/stream/restart", "/stream/../stream/start", "/other/start"])
def test_anything_else_is_refused_and_runs_nothing(
    listening: str, node: Sequence[tuple[str, str]], path: str
) -> None:
    """Any other request is refused, and nothing is run."""
    status, _ = _post(f"{listening}{path}")

    assert status == 404
    assert node == []


def test_a_node_with_nothing_to_stream_says_so(
    listening: str, node: Sequence[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A node with nothing to stream says so."""
    monkeypatch.setenv("WORKBENCH_CAPABILITIES", "inference")

    status, body = _post(f"{listening}/stream/start")

    assert status == 409
    assert "nothing to stream" in text_at(body, "failed", 0)


def _get(url: str) -> tuple[int, JsonObject]:
    try:
        with urllib.request.urlopen(url, timeout=5) as answer:
            return answer.status, json.loads(answer.read())
    except urllib.error.HTTPError as error:
        with error:
            return error.code, json.loads(error.read())


class _Finished:
    def __init__(self, stdout: str) -> None:
        self.stdout = stdout


@pytest.mark.parametrize(
    ("systemd_says", "streaming"),
    [("active\n", True), ("activating\n", True), ("inactive\n", False), ("failed\n", False)],
)
def test_the_listener_says_whether_the_stream_is_on(
    listening: str,
    node: Sequence[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    systemd_says: str,
    streaming: bool,
) -> None:
    """The listener says whether the stream is on."""
    asked: list[list[str]] = []
    monkeypatch.setattr(
        node_control.subprocess,
        "run",
        lambda argv, **k: asked.append(argv) or _Finished(systemd_says),
    )

    status, body = _get(f"{listening}/stream")

    assert status == 200
    assert body["streaming"] is streaming
    # A read, and only of the one unit this node names.
    assert asked == [["systemctl", "is-active", CLIENT_UNIT_NAME]]
    assert node == []


def test_a_node_with_no_screen_cannot_say_it_is_streaming(
    listening: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A node with no screen cannot say it is streaming."""
    monkeypatch.setenv("WORKBENCH_CAPABILITIES", "inference")
    monkeypatch.setattr(
        node_control.subprocess, "run", lambda *a, **k: pytest.fail("asked systemd")
    )

    assert _get(f"{listening}/stream") == (200, {"ok": True, "streaming": None})


@pytest.mark.parametrize("path", ["/stream/start", "/", "/stream?unit=sshd"])
def test_no_other_read_exists(listening: str, node: Sequence[tuple[str, str]], path: str) -> None:
    """The listener answers no other question."""
    status, _ = _get(f"{listening}{path}")

    assert status == 404
    assert node == []
