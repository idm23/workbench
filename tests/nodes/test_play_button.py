"""Starting and stopping a screen's stream from the page that lists the nodes."""

from collections.abc import Callable
from typing import Never

import pytest
from fastapi.testclient import TestClient
from nodes_support import a_node
from sqlalchemy.orm import Session

from workbench import nodes
from workbench.config.machine import GAMING
from workbench.database.models import Node
from workbench.nodes import INFERENCE, register


class _Answer:
    def __init__(self, status: int, body: dict) -> None:
        self.status_code = status
        self._body = body

    def json(self) -> dict:
        return self._body


def _screens(db: Session) -> tuple[Node, Node]:
    pi = register(
        db, a_node(name="homebox-node-2", addresses=["192.168.1.171"], capabilities=["client"])
    )
    laptop = register(db, a_node(capabilities=[INFERENCE, GAMING]))
    return pi, laptop


def test_play_starts_steam_before_the_stream(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """Play starts Steam before the stream."""
    pressed: list[str] = []
    monkeypatch.setattr(
        nodes.httpx, "post", lambda url, timeout: pressed.append(url) or _Answer(200, {"ok": True})
    )
    pi, _laptop = _screens(db)

    assert nodes.play_on(db, pi) == []
    assert pressed == [
        "http://192.168.1.155:8790/stream/start",
        "http://192.168.1.171:8790/stream/start",
    ]


def test_an_unreachable_address_falls_through_to_the_next(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreachable address falls through to the next."""
    pressed: list[str] = []

    def post(url: str, timeout: float) -> _Answer:
        pressed.append(url)
        if "192.168" in url:
            raise nodes.httpx.ConnectError("no route")
        return _Answer(200, {"ok": True})

    monkeypatch.setattr(nodes.httpx, "post", post)
    _pi, laptop = _screens(db)

    assert nodes._press(laptop, "start") is None
    assert pressed[-1] == "http://100.120.132.42:8790/stream/start"


def test_a_refusal_is_reported_rather_than_retried(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A node that answered has said something true; asking it again by
    another route would only say it twice."""
    pressed: list[str] = []
    monkeypatch.setattr(
        nodes.httpx,
        "post",
        lambda url, timeout: (
            pressed.append(url) or _Answer(502, {"ok": False, "failed": ["Access denied"]})
        ),
    )
    _pi, laptop = _screens(db)

    assert nodes._press(laptop, "start") == "homebox-node-1: Access denied"
    assert len(pressed) == 1


def test_the_button_reports_back_on_the_first_screen(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The button reports back on the first screen."""
    monkeypatch.setattr(nodes.httpx, "post", lambda url, timeout: _Answer(200, {"ok": True}))
    monkeypatch.setattr(
        nodes.httpx, "get", lambda url, timeout: _Answer(200, {"ok": True, "streaming": False})
    )
    client.post(
        "/api/nodes",
        json={"name": "homebox-node-2", "addresses": ["192.168.1.171"], "capabilities": ["client"]},
    )

    page = client.get("/").text
    assert "Play on this screen" in page

    answer = client.post("/nodes/1/stream", data={"action": "start"})
    assert answer.status_code == 200
    assert "Playing on homebox-node-2." in answer.text


def test_a_node_with_no_screen_has_no_button(client: TestClient) -> None:
    """A node with no screen has no button."""
    client.post(
        "/api/nodes",
        json={
            "name": "homebox-node-1",
            "addresses": ["192.168.1.155"],
            "capabilities": ["inference"],
        },
    )

    assert "Play on this screen" not in client.get("/").text
    assert client.post("/nodes/1/stream", data={"action": "start"}).status_code == 404


def _a_screen(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, answer: Callable[..., _Answer]
) -> str:
    monkeypatch.setattr("workbench.web.pages.page_warnings", lambda: [])
    monkeypatch.setattr(nodes.httpx, "get", answer)
    client.post(
        "/api/nodes",
        json={"name": "homebox-node-2", "addresses": ["192.168.1.171"], "capabilities": ["client"]},
    )
    return client.get("/").text


def test_a_screen_that_is_streaming_offers_only_stop(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A screen that is streaming offers only stop."""
    page = _a_screen(
        client, monkeypatch, lambda url, timeout: _Answer(200, {"ok": True, "streaming": True})
    )

    assert "Stop playing on this screen" in page
    assert "Play on this screen" not in page


def test_a_screen_that_is_idle_offers_only_play(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A screen that is idle offers only play."""
    page = _a_screen(
        client, monkeypatch, lambda url, timeout: _Answer(200, {"ok": True, "streaming": False})
    )

    assert "Play on this screen" in page
    assert "Stop playing on this screen" not in page


def test_a_screen_that_cannot_be_asked_offers_both(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guessing would hide the button that was needed."""

    def unreachable(url: str, timeout: float) -> Never:
        raise nodes.httpx.ConnectError("no route")

    page = _a_screen(client, monkeypatch, unreachable)

    assert "Play on this screen" in page
    assert "Stop playing on this screen" in page


def test_a_listener_from_before_the_question_offers_both(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listener from before the question offers both."""
    page = _a_screen(client, monkeypatch, lambda url, timeout: _Answer(404, {"ok": False}))

    assert "Play on this screen" in page
    assert "Stop playing on this screen" in page


def test_the_first_screen_lists_this_head_first(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first page lists this head before its nodes."""
    monkeypatch.setattr("workbench.web.pages.page_warnings", lambda: [])
    monkeypatch.setattr("workbench.web.users.socket.gethostname", lambda: "homebox-core")
    client.post(
        "/api/nodes",
        json={"name": "homebox-node-1", "addresses": ["192.168.1.155"], "capabilities": ["gaming"]},
    )

    page = client.get("/").text

    assert page.index("homebox-core") < page.index("homebox-node-1")


def test_the_services_page_keeps_services_and_drops_machines(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The services page keeps services and drops machines."""
    monkeypatch.setattr("workbench.web.pages.page_warnings", lambda: [])
    client.post(
        "/api/nodes",
        json={"name": "homebox-node-1", "addresses": ["192.168.1.155"], "capabilities": ["gaming"]},
    )

    page = client.get("/services").text

    assert "Services" in page
    assert "homebox-node-1" not in page
    assert 'href="/services"' in client.get("/").text


def test_a_button_returns_to_the_first_screen(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A button returns to the first screen."""
    monkeypatch.setattr(nodes.httpx, "post", lambda url, timeout: _Answer(200, {"ok": True}))
    client.post(
        "/api/nodes",
        json={"name": "homebox-node-2", "addresses": ["192.168.1.171"], "capabilities": ["client"]},
    )

    answer = client.post("/nodes/1/stream", data={"action": "stop"}, follow_redirects=False)

    assert answer.headers["location"].startswith("/?")
