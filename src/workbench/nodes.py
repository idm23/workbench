"""Which machine answers, and how this one reaches it.

A head knows about its nodes because they tell it — a node registers itself at
the end of its install and on every deploy, so adding a machine is a matter of
running the installer on that machine and nothing at all on the head.

The interesting part is not the table but the addressing. A node advertises
every route to itself in preference order, LAN first, and the head *probes*
rather than trusts: which route works is a property of where you are asking
from, not of the node, and the pair of machines this was built on has already
had the answer change once mid-project. So the head tries the address that
worked last, then each one in order, and writes down which answered.
"""

import logging
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

#: The capability a node advertises when it can serve a model. Defined in
#: `config` rather than here, because the node that advertises the word and the
#: head that matches on it must not be able to drift apart — this module is
#: only one side of that wire.
from workbench.config.machine import CLIENT, GAMING, INFERENCE
from workbench.config.service import CONTROL_PORT
from workbench.database.models import Node

logger = logging.getLogger(__name__)

#: How long to wait for a node to answer a probe. Short: this runs before a run
#: starts and on a page render, and a node that is asleep should cost a moment
#: rather than a minute.
PROBE_TIMEOUT_SECONDS = 3.0

#: Where an OpenAI-compatible server answers on a node, and the path that
#: proves it is up. Both fixed by the installer, which is what lets a node
#: advertise addresses rather than URLs.
INFERENCE_PORT = 11434
INFERENCE_PATH = "/v1"


@dataclass(frozen=True)
class Endpoint:
    """A node that answered just now, and what it says it is holding.

    `model` is the point of this being a type rather than a URL. A node knows
    which weights it actually pulled; a head only knows what it was configured
    for, and when those differ it is the head that is wrong — it asks for a
    model the node has never heard of and the run dies at the first request.
    """

    url: str
    #: What the node last reported serving. None when it never said.
    model: str | None
    #: Whose it is, for the notice on the run.
    node: str


@dataclass(frozen=True)
class Registration:
    """What a node says about itself. Plain data, straight off the wire."""

    name: str
    addresses: list[str]
    capabilities: list[str]
    model: str | None = None
    gpu: str | None = None


def register(db: Session, incoming: Registration) -> Node:
    """Record a node, or update what is already known about it.

    Keyed on the name, which is the hostname: a node reinstalled, re-addressed
    or moved to another network is the same node, and a second row for it would
    leave the head probing an address nothing listens on.

    `last_good_address` survives a re-registration only if it is still one of
    the addresses offered. A node that changed networks must not keep a
    remembered route that no longer exists — that is precisely the case where
    the first probe would hang until it timed out, on every run.

    Parameters
    ----------
    db : Session
        The database session.
    incoming : Registration
        What was posted.

    Returns
    -------
    Node
        The node.
    """
    node = db.execute(select(Node).where(Node.name == incoming.name)).scalar_one_or_none()
    if node is None:
        node = Node(name=incoming.name)
        db.add(node)

    node.addresses = list(incoming.addresses)
    node.capabilities = list(incoming.capabilities)
    node.model = incoming.model
    node.gpu = incoming.gpu
    node.last_seen_at = datetime.now(UTC)
    if node.last_good_address not in node.addresses:
        node.last_good_address = None

    db.commit()
    db.refresh(node)
    return node


def url_for(address: str) -> str:
    """The endpoint on a node, from an address it advertised.

    Parameters
    ----------
    address : str
        The address.

    Returns
    -------
    str
        The endpoint.
    """
    return f"http://{address}:{INFERENCE_PORT}{INFERENCE_PATH}"


def _answers(url: str) -> bool:
    """Whether something at this URL is serving models right now."""
    try:
        response = httpx.get(f"{url}/models", timeout=PROBE_TIMEOUT_SECONDS)
    except httpx.HTTPError:
        return False
    return response.status_code == 200


def candidates(node: Node) -> list[str]:
    """Addresses to try, best first: the one that worked, then the rest in the
    order the node offered them.

    Parameters
    ----------
    node : Node
        The node.

    Returns
    -------
    list[str]
        The addresses, best first.
    """
    ordered = [address for address in node.addresses if isinstance(address, str)]
    if node.last_good_address:
        ordered = [node.last_good_address] + [
            address for address in ordered if address != node.last_good_address
        ]
    return ordered


def known_nodes(db: Session) -> list[Node]:
    """Every registered node, for the page that lists them.

    A plain read with no probing: rendering a page must not wait on a machine
    that is asleep, and `last_seen_at` already says whether one is likely to
    be there. Whether a node answers *right now* is the doctor's question, and
    it costs a network round trip to ask.

    Parameters
    ----------
    db : Session
        The database session.

    Returns
    -------
    list[Node]
        The nodes.
    """
    return list(db.execute(select(Node).order_by(Node.name)).scalars().all())


def inference_endpoint(db: Session) -> Endpoint | None:
    """A node that will serve a model right now, or None.

    None is an ordinary answer, not a failure: a machine with no nodes serves
    its own inference or none at all, and the caller falls back to whatever
    `config.inference.inference_base_url()` says. That fallback is what keeps a
    single-machine install working with no rows in this table at all.

    Probing costs one HTTP request in the common case, because the address that
    answered last is tried first and written back when it answers again.

    With more than one capable node this takes the first by name rather than
    balancing between them. Deliberately dull while there is one: choosing
    *which* node — least loaded, biggest card, nearest — is a real question and
    wants real inputs, and inventing an answer now would be a policy nobody
    asked for sitting in the way of the one they eventually want.

    Parameters
    ----------
    db : Session
        The database session.

    Returns
    -------
    Endpoint | None
        The node's endpoint, or `None`.
    """
    nodes = db.execute(select(Node).order_by(Node.name)).scalars().all()
    for node in nodes:
        if INFERENCE not in (node.capabilities or []):
            continue
        for address in candidates(node):
            url = url_for(address)
            if not _answers(url):
                continue
            if node.last_good_address != address:
                node.last_good_address = address
                db.commit()
                logger.info("Node %s answers at %s.", node.name, address)
            return Endpoint(url=url, model=node.model, node=node.name)
        logger.warning("Node %s did not answer on any of %s.", node.name, node.addresses)
    return None


#: How long to wait for a node to carry out a button. Longer than a probe,
#: because starting Steam is a real start: the node's own unit allows thirty
#: seconds. Connecting is still the probe's short wait, so a node that is off
#: costs a moment rather than this.
CONTROL_TIMEOUT_SECONDS = 45.0


def _press(node: Node, verb: str) -> str | None:
    """Press a button on one node. None when it did it, else what went wrong.

    Each advertised address is tried in turn, like a probe, but only a failure
    to *connect* moves on to the next one. A node that answered and refused has
    said something true, and asking it again by another route would only say it
    twice.
    """
    timeout = httpx.Timeout(CONTROL_TIMEOUT_SECONDS, connect=PROBE_TIMEOUT_SECONDS)
    for address in candidates(node):
        try:
            response = httpx.post(f"http://{address}:{CONTROL_PORT}/stream/{verb}", timeout=timeout)
        except httpx.ConnectError, httpx.ConnectTimeout:
            continue
        except httpx.HTTPError as error:
            return f"{node.name}: {error}"
        try:
            outcome = response.json()
        except ValueError:
            return f"{node.name} answered {response.status_code}"
        if response.status_code == 200 and outcome.get("ok"):
            return None
        failed = outcome.get("failed") or [f"answered {response.status_code}"]
        return f"{node.name}: {'; '.join(str(item) for item in failed)}"
    return f"{node.name} did not answer on any of {', '.join(candidates(node)) or 'no addresses'}"


def play_on(db: Session, screen: Node) -> list[str]:
    """Put the game on a client node's screen. Returns what went wrong, if anything.

    Every gaming node's Steam first, then the stream — so the stream opens onto
    Steam rather than onto an empty desktop. Every gaming node rather than the
    one this client streams from, because the head does not know which that is
    (a client records its stream host locally and never reports it), and with
    one gaming node the difference is nothing. A Steam that could not be
    started is reported and the stream started anyway: a desktop on the
    television is more useful than a refusal.

    Parameters
    ----------
    db : Session
        The database session.
    screen : Node
        The client node.

    Returns
    -------
    list[str]
        What went wrong.
    """
    problems: list[str] = []
    for node in known_nodes(db):
        if GAMING not in (node.capabilities or []) or node.id == screen.id:
            continue
        if (problem := _press(node, "start")) is not None:
            problems.append(problem)
    if (problem := _press(screen, "start")) is not None:
        problems.append(problem)
    return problems


def stop_on(screen: Node) -> list[str]:
    """Take the stream off a client node's screen. Steam is left running.

    Parameters
    ----------
    screen : Node
        The client node.

    Returns
    -------
    list[str]
        What went wrong.
    """
    problem = _press(screen, "stop")
    return [] if problem is None else [problem]


#: How long the home page waits to learn whether a screen is streaming, per
#: address. Short, because the page renders after it: a node that is off costs
#: this once per address it advertises, and then the page says it does not know.
STREAM_STATE_TIMEOUT_SECONDS = 0.5


def _streaming_at(addresses: Sequence[str]) -> bool | None:
    for address in addresses:
        try:
            response = httpx.get(
                f"http://{address}:{CONTROL_PORT}/stream", timeout=STREAM_STATE_TIMEOUT_SECONDS
            )
        except httpx.HTTPError:
            continue
        if response.status_code != 200:
            # A node still running a listener from before this question existed.
            return None
        try:
            answer = response.json().get("streaming")
        except ValueError:
            return None
        return answer if isinstance(answer, bool) else None
    return None


def streaming_states(nodes: Sequence[Node]) -> dict[int, bool | None]:
    """Whether each screen among these nodes is showing a stream right now.

    True or False when the node said so, None when it could not be asked - in
    which case the page offers both buttons rather than guessing. All screens
    are asked at once, so a page with several waits for the slowest rather than
    the sum.

    Parameters
    ----------
    nodes : Sequence[Node]
        The nodes.

    Returns
    -------
    dict[int, bool | None]
        Each screen's answer by node id, `None` where it could not be had.
    """
    asked = {node.id: candidates(node) for node in nodes if is_screen(node)}
    if not asked:
        return {}
    with ThreadPoolExecutor(max_workers=len(asked)) as pool:
        futures = {
            node_id: pool.submit(_streaming_at, addresses) for node_id, addresses in asked.items()
        }
        return {node_id: future.result() for node_id, future in futures.items()}


def is_screen(node: Node) -> bool:
    """Whether a node has a screen a stream can be put on.

    Parameters
    ----------
    node : Node
        The node.

    Returns
    -------
    bool
        Whether it has.
    """
    return CLIENT in (node.capabilities or [])
