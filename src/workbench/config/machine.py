"""What this machine is: its role, its capabilities and the hardware it was told about."""

import logging
import os
from pathlib import Path

from workbench.config.paths import data_dir

logger = logging.getLogger(__name__)


#: What an install is for. A head runs the app, the database and the runs; a
#: node lends the head something it does not have — a GPU today, and whatever
#: the next machine is good at after that.
#:
#: Deliberately not a list of features. "What is this machine" is one question
#: with one answer, and the moment a node needs to differ in a second way (its
#: units, its deploy steps, its checks) a role is what those all key off.
ROLE_HEAD = "head"
ROLE_NODE = "node"
#: A machine that is neither: it lives somewhere other than the home network,
#: usually on another tailnet, and only needs to *reach* the head and its nodes.
#: A work laptop is the first. It runs no Workbench units, holds no deployment,
#: and lends nothing - it is a person's way in, and that is the whole of it.
ROLE_EXTERNAL = "external"
ROLES = (ROLE_HEAD, ROLE_NODE, ROLE_EXTERNAL)


def role_marker() -> Path:
    """The file recording what the installer made this machine.

    A file rather than a unit's `Environment=`, because the question is asked
    by things nobody started from a unit: `python -m workbench.doctor` run by
    hand on a node must answer as a node, and an environment variable that only
    exists inside systemd would have it answering as a head.
    """
    return data_dir() / "role"


def role() -> str:
    """Head or node, from the environment or from what the installer wrote.

    Defaults to head, because that is what every existing install is and what
    a checkout on a laptop should behave as. An unrecognised value is a
    misconfiguration worth saying out loud rather than quietly treating as a
    head — a node that believes it is a head installs the wrong units.
    """
    configured = os.environ.get("WORKBENCH_ROLE", "").strip().lower()
    if not configured:
        try:
            configured = role_marker().read_text(encoding="utf-8").strip().lower()
        except OSError:
            return ROLE_HEAD
    if not configured:
        return ROLE_HEAD
    if configured not in ROLES:
        logger.warning("Unknown role %r; treating this as a %s.", configured, ROLE_HEAD)
        return ROLE_HEAD
    return configured


def is_node() -> bool:
    """Whether this machine lends its hardware to a head."""
    return role() == ROLE_NODE


def is_external() -> bool:
    """Whether this machine only reaches the home tailnet, and runs nothing of Workbench's."""
    return role() == ROLE_EXTERNAL


def ssh_hosts_marker() -> Path:
    """The file recording which SSH host patterns an external machine routes home."""
    return data_dir() / "ssh-hosts"


def ssh_hosts() -> list[str]:
    """The `Host` patterns this external machine sends through the home tailnet.

    Recorded rather than derived from the tailnet's peer list, because a pattern
    (`homebox-*`) keeps working when a node is added, where a list of names
    written at install time would quietly miss the newest machine.
    """
    configured = os.environ.get("WORKBENCH_SSH_HOSTS", "").strip()
    if not configured:
        try:
            configured = ssh_hosts_marker().read_text(encoding="utf-8").strip()
        except OSError:
            return []
    return configured.replace(",", " ").split()


def head_marker() -> Path:
    """The file recording which head this node reports to.

    Beside `data/role` and for the same reason: the node's deploy timer
    re-registers on every tick, and it has to know where to send that without
    anyone re-running the installer with the flag again.
    """
    return data_dir() / "head"


def head_url() -> str | None:
    """Where this node's head is, or None if it was never told.

    None is an ordinary state, not an error: a node installed without `--head`
    still serves models perfectly well — it is simply not registered, so a
    person has to point the head at it by hand. The doctor says so.
    """
    configured = os.environ.get("WORKBENCH_HEAD_URL", "").strip()
    if not configured:
        try:
            configured = head_marker().read_text(encoding="utf-8").strip()
        except OSError:
            return None
    return configured.rstrip("/") or None


#: What a node offers to do, as opposed to what it *is*. The role answers "what
#: is this machine" and stays one word for the reason argued above; this is a
#: list, because one machine can lend its GPU to two unrelated jobs and the head
#: asks about them separately.
#:
#: Plain strings and an open set, for the same reason `runs.backend` is one: the
#: second capability should not need a migration. They are canonical *here* so
#: that the node advertising one and the head matching on it cannot drift apart
#: — see `nodes.INFERENCE` and `install_node.INFERENCE_CAPABILITY`, which are
#: this same word reached from either side.
INFERENCE = "inference"
GAMING = "gaming"
CLIENT = "client"
CAPABILITIES = (INFERENCE, GAMING, CLIENT)
#: What a node offers when nobody said. Every node installed before this file
#: existed serves models and nothing else, and must keep doing exactly that.
#:
#: Note this is a *compatibility* default, not a statement that inference is
#: what nodes are for. `--role=node` on its own installs the smallest thing
#: that can be reached and kept up to date; every job beyond that is a
#: capability. See `install_node.main()`.
DEFAULT_CAPABILITIES = (INFERENCE,)


def gaming_user_marker() -> Path:
    """The file recording whose graphical session Sunshine runs in."""
    return data_dir() / "gaming-user"


def gaming_user() -> str | None:
    """The human account that plays games here, or None if nobody said.

    A username rather than a boolean, because the fact that matters everywhere
    downstream is that this is *not* the service account. Everything Workbench
    owns runs as `workbench`; Sunshine has to run inside a person's graphical
    session, so the polkit grant, the config files and the session checks all
    need to name them.
    """
    configured = os.environ.get("WORKBENCH_GAMING_USER", "").strip()
    if not configured:
        try:
            configured = gaming_user_marker().read_text(encoding="utf-8").strip()
        except OSError:
            return None
    return configured or None


def stream_host_marker() -> Path:
    """The file recording which machine a client node streams from."""
    return data_dir() / "stream-host"


def stream_host() -> str | None:
    """The node this client puts on its screen, or None if nobody said.

    Recorded rather than discovered, for now. A client could ask the head which
    node offers `gaming` and stream from that, and probably should once there
    is more than one — but "ask a second machine which third machine to talk
    to" is a lot of moving parts to put between a television and a picture,
    and every one of them is a way for the screen to stay black. An address in
    a file is a thing a person can read and a script can set.
    """
    configured = os.environ.get("WORKBENCH_STREAM_HOST", "").strip()
    if not configured:
        try:
            configured = stream_host_marker().read_text(encoding="utf-8").strip()
        except OSError:
            return None
    return configured or None


#: Where a client node's fan is wired, and when it should run. Recorded rather
#: than detected: which header pin a fan sits on is a fact about one machine's
#: wiring that nothing on the machine reports. `homebox-node-2` has it on
#: GPIO14 (header pin 8), which was *measured* rather than assumed — under an
#: identical load the board reached 82°C and climbing with that pin held low,
#: and plateaued at ~63°C with it high.
#:
#: The threshold is a default rather than a decision: 60°C sits above idle
#: (~33°C) and above a streaming workload (~42°C), so the fan stays silent in
#: ordinary use and spins only when something is actually working the board.
DEFAULT_FAN_TEMP_MILLICELSIUS = 60000


def fan_gpio_marker() -> Path:
    """The file recording which GPIO a client node's fan is wired to."""
    return data_dir() / "fan-gpio"


def fan_gpio() -> int | None:
    """The GPIO pin controlling this machine's fan, or None if nobody said.

    None means "leave the fan alone", which is the right default: a node with
    no fan, or one wired straight to 5V with no control line, must not have a
    `gpio-fan` overlay written for it. An overlay naming a pin that controls
    nothing is the worst outcome available — it looks like thermal management
    and silently is not.
    """
    configured = os.environ.get("WORKBENCH_FAN_GPIO", "").strip()
    if not configured:
        try:
            configured = fan_gpio_marker().read_text(encoding="utf-8").strip()
        except OSError:
            return None
    if not configured:
        return None
    try:
        return int(configured)
    except ValueError:
        logger.warning("Fan GPIO %r is not a number; ignoring it.", configured)
        return None


def is_gaming_node() -> bool:
    """Whether this machine was installed to drive a screen as well as a model.

    Declared rather than detected. A node that happens to have Steam on it is
    not a gaming node until someone says so, because the consequence is real:
    this is what installs the switch that stops Workbench dispatching here.
    """
    return is_node() and GAMING in declared_capabilities()


def is_inference_node() -> bool:
    """Whether this machine was installed to serve a model.

    Declared like the others, and asked in the one place it decides something:
    a node without this capability installs no Ollama, pulls no weights, and
    is never waited on for an endpoint that is never coming. Before this
    existed every node installed the model server whether or not it would ever
    answer — which on a Raspberry Pi meant an arm64 machine being handed a
    CUDA-shaped install it could not use.
    """
    return is_node() and INFERENCE in declared_capabilities()


def is_client_node() -> bool:
    """Whether this machine was installed to put a picture in front of a person.

    The mirror of `is_gaming_node()`: that one lends a GPU *to* a television,
    this one is the television's end of the same link. It lends the head a
    screen in a room, which is as real a thing to lend as a card is.
    """
    return is_node() and CLIENT in declared_capabilities()


#: How a gaming node gives Steam and Sunshine something to render into. Named
#: rather than assumed, because which one is right for a given card and driver
#: is not something documentation can settle — see `render.py`'s own docstring
#: for the reasoning behind the default and what the alternative costs.
X11_DUMMY = "x11-dummy"
GAMESCOPE = "gamescope"
RENDER_BACKENDS = (X11_DUMMY, GAMESCOPE)
#: What a gaming node gets when nobody said. The deeper, longer-running
#: community precedent specifically for Sunshine on an NVIDIA card, at the
#: cost of X11 being the older stack — see `render.py`.
DEFAULT_RENDER_BACKEND = X11_DUMMY


def render_backend_marker() -> Path:
    """The file recording how this node renders a game to capture."""
    return data_dir() / "render-backend"


def render_backend() -> str:
    """Which render backend this gaming node uses, or the default if nobody said.

    Same shape as `declared_capabilities()`: an environment override, then a
    marker file, then a default that keeps a node installed before this
    existed working exactly as it always did — which for every node so far is
    "not a gaming node," so this is never even read.
    """
    configured = os.environ.get("WORKBENCH_RENDER_BACKEND", "").strip().lower()
    if not configured:
        try:
            configured = render_backend_marker().read_text(encoding="utf-8").strip().lower()
        except OSError:
            return DEFAULT_RENDER_BACKEND

    if configured not in RENDER_BACKENDS:
        logger.warning("Unknown render backend %r; using %r.", configured, DEFAULT_RENDER_BACKEND)
        return DEFAULT_RENDER_BACKEND
    return configured


def capabilities_marker() -> Path:
    """The file recording what this node was installed to do.

    Beside `data/role` and `data/head`, and a file for the reason those are:
    the deploy timer re-registers on every tick and the doctor is run by hand,
    and neither of them has the argv the installer was given.
    """
    return data_dir() / "capabilities"


def declared_capabilities() -> list[str]:
    """What this node says it is for, before asking whether it can right now.

    Declared, not derived. This is the operator's statement of intent, and
    `node.registration.capabilities()` is what narrows it to what is actually true
    this second — a node declared for inference that is currently serving a
    game offers nothing here, and that difference is the whole mechanism.

    An unreadable or empty marker means the default rather than an error: a
    node that predates this file is an inference node, and every one of them
    must keep working untouched.
    """
    configured = os.environ.get("WORKBENCH_CAPABILITIES", "").strip()
    if not configured:
        try:
            configured = capabilities_marker().read_text(encoding="utf-8").strip()
        except OSError:
            return list(DEFAULT_CAPABILITIES)

    named = [word.strip().lower() for word in configured.replace(",", " ").split()]
    for word in named:
        if word not in CAPABILITIES:
            # Said out loud rather than silently dropped, exactly as `role()`
            # does: a typo here is a machine that quietly does less than the
            # person who installed it believes.
            logger.warning("Unknown capability %r; ignoring it.", word)
    return [word for word in named if word in CAPABILITIES] or list(DEFAULT_CAPABILITIES)
