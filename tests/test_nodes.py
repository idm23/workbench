"""Registering a node, and deciding which address to reach it on.

The table is the dull half. What is worth testing is the addressing: a node
advertises every route to itself in preference order and the head *probes*
rather than trusts, because which route works is a property of where the
asking happens — and on the two machines this was built for, that answer has
already changed once mid-project.
"""

import dataclasses
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Never, TypedDict, Unpack

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from workbench import nodes
from workbench.app import app
from workbench.config import GAMING
from workbench.database.db import get_db, make_engine
from workbench.database.models import Base, Node
from workbench.nodes import (
    INFERENCE,
    Registration,
    candidates,
    inference_endpoint,
    known_nodes,
    register,
    url_for,
)


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "data" / "test.db"))
    engine = make_engine(f"sqlite+pysqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The app over the same database, for the registration route."""
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "data" / "api.db"))
    engine = make_engine(f"sqlite+pysqlite:///{tmp_path / 'api.db'}")
    Base.metadata.create_all(engine)

    def override() -> Iterator[Session]:
        session = Session(engine)
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
    engine.dispose()


class RegistrationOverrides(TypedDict, total=False):
    """The fields of a `Registration` these tests vary."""

    name: str
    addresses: list[str]
    capabilities: list[str]
    model: str | None
    gpu: str | None


def a_node(**overrides: Unpack[RegistrationOverrides]) -> Registration:
    node = Registration(
        name="homebox-node-1",
        addresses=["192.168.1.155", "100.120.132.42"],
        capabilities=[INFERENCE],
        model="qwen2.5-coder:7b",
        gpu="NVIDIA GeForce RTX 3070 Laptop GPU, 8192 MiB",
    )
    return dataclasses.replace(node, **overrides)


def test_a_node_registers_itself(db: Session) -> None:
    node = register(db, a_node())

    assert node.name == "homebox-node-1"
    assert node.addresses == ["192.168.1.155", "100.120.132.42"]
    assert node.last_seen_at is not None


def test_registering_twice_updates_rather_than_duplicates(db: Session) -> None:
    """A node reinstalled or re-addressed is the same node. A second row for it
    would leave the head probing an address nothing listens on."""
    register(db, a_node())
    register(db, a_node(addresses=["192.168.1.200"], model="qwen3:8b"))

    assert len(known_nodes(db)) == 1
    assert known_nodes(db)[0].addresses == ["192.168.1.200"]
    assert known_nodes(db)[0].model == "qwen3:8b"


def test_a_remembered_route_that_is_gone_is_forgotten(db: Session) -> None:
    """The case that would otherwise hang every run: a node that changed
    network, still holding a `last_good_address` on the old one, which the head
    tries first and waits out."""
    node = register(db, a_node())
    node.last_good_address = "192.168.1.155"
    db.commit()

    register(db, a_node(addresses=["10.0.0.9"]))

    assert known_nodes(db)[0].last_good_address is None


def test_a_remembered_route_that_still_exists_is_kept(db: Session) -> None:
    node = register(db, a_node())
    node.last_good_address = "192.168.1.155"
    db.commit()

    register(db, a_node())

    assert known_nodes(db)[0].last_good_address == "192.168.1.155"


def test_what_answered_last_is_tried_first(db: Session) -> None:
    node = register(db, a_node())
    node.last_good_address = "100.120.132.42"

    assert candidates(node) == ["100.120.132.42", "192.168.1.155"]


def test_otherwise_the_order_the_node_gave_is_the_order(db: Session) -> None:
    """LAN first, tailnet second, because that is how the node listed them."""
    node = register(db, a_node())

    assert candidates(node) == ["192.168.1.155", "100.120.132.42"]


def test_the_first_address_that_answers_wins_and_is_remembered(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    register(db, a_node())
    tried: list[str] = []

    def answers(url: str) -> bool:
        tried.append(url)
        return url == url_for("100.120.132.42")

    monkeypatch.setattr(nodes, "_answers", answers)

    chosen = inference_endpoint(db)

    assert chosen is not None
    assert chosen.url == url_for("100.120.132.42")
    assert chosen.node == "homebox-node-1"
    assert chosen.model == "qwen2.5-coder:7b"
    assert tried == [url_for("192.168.1.155"), url_for("100.120.132.42")]
    assert known_nodes(db)[0].last_good_address == "100.120.132.42"


def test_the_endpoint_carries_what_the_node_is_serving(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The head only knows what it was configured for; the node knows which
    weights it actually pulled. When those differ it is the head that is wrong,
    so the answer has to travel with the address."""
    register(db, a_node(model="gpt-oss:20b"))
    monkeypatch.setattr(nodes, "_answers", lambda _url: True)

    chosen = inference_endpoint(db)

    assert chosen is not None
    assert chosen.model == "gpt-oss:20b"


def test_a_node_that_never_said_what_it_serves_reports_none(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not a guess. None means "ask for whatever you were going to ask for"."""
    register(db, a_node(model=None))
    monkeypatch.setattr(nodes, "_answers", lambda _url: True)

    chosen = inference_endpoint(db)

    assert chosen is not None
    assert chosen.model is None


def test_the_remembered_route_costs_one_request(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    node = register(db, a_node())
    node.last_good_address = "100.120.132.42"
    db.commit()
    tried: list[str] = []

    monkeypatch.setattr(nodes, "_answers", lambda url: tried.append(url) or True)

    inference_endpoint(db)

    assert tried == [url_for("100.120.132.42")]


def test_a_node_that_cannot_do_it_is_not_asked(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    register(db, a_node(capabilities=["storage"]))
    monkeypatch.setattr(nodes, "_answers", lambda _url: pytest.fail("probed the wrong node"))

    assert inference_endpoint(db) is None


def test_no_nodes_is_an_answer_not_a_failure(db: Session) -> None:
    """A single machine is a perfectly good Workbench: the caller falls back to
    its own configuration."""
    assert inference_endpoint(db) is None


def test_a_node_that_answers_nowhere_is_reported_as_none(
    db: Session, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    register(db, a_node())
    monkeypatch.setattr(nodes, "_answers", lambda _url: False)

    with caplog.at_level("WARNING"):
        assert inference_endpoint(db) is None

    assert "did not answer" in caplog.text


def test_registering_over_http(client: TestClient) -> None:
    """The call a node's installer makes, and its deploy timer repeats."""
    response = client.post(
        "/api/nodes",
        json={
            "name": "homebox-node-1",
            "addresses": ["192.168.1.155", "100.120.132.42"],
            "capabilities": ["inference"],
            "model": "qwen2.5-coder:7b",
            "gpu": "RTX 3070 Laptop, 8192 MiB",
        },
    )

    assert response.status_code == 200
    assert response.json()["name"] == "homebox-node-1"
    assert response.json()["addresses"] == ["192.168.1.155", "100.120.132.42"]
    assert client.get("/api/nodes").json()[0]["gpu"] == "RTX 3070 Laptop, 8192 MiB"


def test_re_registering_over_http_is_idempotent(client: TestClient) -> None:
    """The common call is the tenth one, not the first — a node's deploy timer
    makes this every five minutes."""
    body = {
        "name": "homebox-node-1",
        "addresses": ["192.168.1.155"],
        "capabilities": ["inference"],
    }
    client.post("/api/nodes", json=body)
    client.post("/api/nodes", json=body)

    assert len(client.get("/api/nodes").json()) == 1


def test_a_registration_must_say_where_to_reach_it(client: TestClient) -> None:
    """An address list is the whole point of the row; a node with none is
    unreachable, and there is nothing to be done with it."""
    body = {"name": "n", "addresses": [], "capabilities": ["inference"]}
    assert client.post("/api/nodes", json=body).status_code == 422


def test_a_node_offering_nothing_is_still_a_node(client: TestClient) -> None:
    """Not a malformed request: a statement that this machine can do nothing
    for you at the moment — its model server is down, or a game has the card.

    Refusing it would be the one wrong answer available. The registration would
    422, the heartbeat would stop with it, and a head would then conclude the
    node was *gone* rather than busy — which is worse than what it replaced.
    """
    body = {"name": "n", "addresses": ["10.0.0.1"], "capabilities": []}
    assert client.post("/api/nodes", json=body).status_code == 200

    listed = client.get("/api/nodes").json()
    assert listed[0]["capabilities"] == []
    assert listed[0]["last_seen_at"] is not None


def test_a_node_in_the_database_is_a_node_on_the_page(db: Session) -> None:
    register(db, a_node())
    register(db, a_node(name="homebox-node-2"))

    assert [node.name for node in known_nodes(db)] == ["homebox-node-1", "homebox-node-2"]


def test_the_first_screen_lists_a_node(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Including the address that is actually working, because "which route is
    it using" is the question someone asks when a node goes quiet."""
    monkeypatch.setattr("workbench.app.page_warnings", lambda: [])
    client.post(
        "/api/nodes",
        json={
            "name": "homebox-node-1",
            "addresses": ["192.168.1.155", "100.120.132.42"],
            "capabilities": ["inference"],
            "model": "qwen2.5-coder:7b",
            "gpu": "RTX 3070 Laptop, 8192 MiB",
        },
    )

    page = client.get("/").text

    assert "homebox-node-1" in page
    assert "192.168.1.155" in page
    assert "qwen2.5-coder:7b" in page


def test_the_first_screen_says_how_to_add_one(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not an error state: a single machine is a perfectly good Workbench, and
    this panel is how someone learns a second one is possible."""
    monkeypatch.setattr("workbench.app.page_warnings", lambda: [])

    assert "--role=node" in client.get("/").text


def test_the_url_is_built_from_the_address(db: Session) -> None:
    """A node advertises addresses, not URLs: the port and path are fixed by
    the installer, which is what lets the head build one it can trust."""
    assert url_for("192.168.1.155") == "http://192.168.1.155:11434/v1"


def test_a_node_row_is_readable(db: Session) -> None:
    assert "homebox-node-1" in repr(register(db, a_node()))


def test_nodes_are_typed_as_the_model(db: Session) -> None:
    assert isinstance(register(db, a_node()), Node)


def test_a_node_that_stops_offering_inference_stops_being_chosen(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole exclusion mechanism, end to end, with no new schema.

    A node streaming a game re-registers without `inference` and the head skips
    it; when the stream ends it re-registers with it and the head picks it up
    again. `register` already replaces capabilities wholesale and
    `inference_endpoint` already filters on them, so nothing else had to move.
    """
    monkeypatch.setattr(nodes, "_answers", lambda _url: True)

    register(db, a_node(capabilities=[INFERENCE, GAMING]))
    assert inference_endpoint(db) is not None

    register(db, a_node(capabilities=[GAMING]))
    assert inference_endpoint(db) is None

    register(db, a_node(capabilities=[INFERENCE, GAMING]))
    assert inference_endpoint(db) is not None


def test_a_busy_node_is_never_probed(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """It answers perfectly well — it just will not take a model. Probing it
    would spend the timeout to learn what it already said."""
    register(db, a_node(capabilities=[GAMING]))
    monkeypatch.setattr(nodes, "_answers", lambda _url: pytest.fail("probed a busy node"))

    assert inference_endpoint(db) is None


def test_a_node_offering_nothing_keeps_its_remembered_address(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Withdrawing every capability is not moving network. The route that
    worked still works, and paying to rediscover it after every game would be
    the timeout this field exists to avoid."""
    monkeypatch.setattr(nodes, "_answers", lambda _url: True)
    register(db, a_node())
    inference_endpoint(db)
    assert db.query(Node).one().last_good_address == "192.168.1.155"

    register(db, a_node(capabilities=[]))

    assert db.query(Node).one().last_good_address == "192.168.1.155"


# --- The Play button ---------------------------------------------------------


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
    monkeypatch.setattr("workbench.app.page_warnings", lambda: [])
    monkeypatch.setattr(nodes.httpx, "get", answer)
    client.post(
        "/api/nodes",
        json={"name": "homebox-node-2", "addresses": ["192.168.1.171"], "capabilities": ["client"]},
    )
    return client.get("/").text


def test_a_screen_that_is_streaming_offers_only_stop(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = _a_screen(
        client, monkeypatch, lambda url, timeout: _Answer(200, {"ok": True, "streaming": True})
    )

    assert "Stop playing on this screen" in page
    assert "Play on this screen" not in page


def test_a_screen_that_is_idle_offers_only_play(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    page = _a_screen(client, monkeypatch, lambda url, timeout: _Answer(404, {"ok": False}))

    assert "Play on this screen" in page
    assert "Stop playing on this screen" in page


def test_the_first_screen_lists_this_head_first(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("workbench.app.page_warnings", lambda: [])
    monkeypatch.setattr("workbench.app.socket.gethostname", lambda: "homebox-core")
    client.post(
        "/api/nodes",
        json={"name": "homebox-node-1", "addresses": ["192.168.1.155"], "capabilities": ["gaming"]},
    )

    page = client.get("/").text

    assert page.index("homebox-core") < page.index("homebox-node-1")


def test_the_services_page_keeps_services_and_drops_machines(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("workbench.app.page_warnings", lambda: [])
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
    monkeypatch.setattr(nodes.httpx, "post", lambda url, timeout: _Answer(200, {"ok": True}))
    client.post(
        "/api/nodes",
        json={"name": "homebox-node-2", "addresses": ["192.168.1.171"], "capabilities": ["client"]},
    )

    answer = client.post("/nodes/1/stream", data={"action": "stop"}, follow_redirects=False)

    assert answer.headers["location"].startswith("/?")
