"""Telling the head this node exists, where it answers and what it can do."""

import json
import shutil
import socket
import subprocess
import urllib.error
import urllib.request

from workbench.config.inference import local_model
from workbench.config.machine import INFERENCE, declared_capabilities, head_url
from workbench.node import inference
from workbench.setup.system import info, warn

#: How long to wait on the head when registering. Short: it is one small POST
#: over a LAN, and a head that is off should cost a warning rather than a wait.
REGISTER_TIMEOUT_SECONDS = 10
#: How to spell the head's address, wherever this has to say so. Not
#: `http://<host>:8787`: the head's app binds loopback and is published by
#: `tailscale serve`, so that form reaches nothing from another machine — and
#: it is exactly what someone writes when guessing.
HEAD_HINT = "--head <the URL you open Workbench on>"
#: What this node advertises when it can serve a model. The string the head
#: matches on — see `workbench.nodes.INFERENCE`, which is the same word from
#: the other side, and `config.INFERENCE`, which is where it actually lives so
#: that the two sides cannot drift.
INFERENCE_CAPABILITY = INFERENCE
#: Addresses to leave out of what a node advertises. Docker's bridge is
#: reachable from nowhere but this machine, and a link-local address is worse
#: than useless to a head: it resolves and then does not work.
_UNROUTABLE_PREFIXES = ("172.17.", "169.254.", "127.")


def addresses() -> list[str]:
    """Every way to reach this node, best route first.

    LAN before tailnet, because one hop between two machines in the same house
    beats WireGuard and a coordination server — and because the head probes
    this list in order rather than trusting it, a route that stops working
    costs one failed connection rather than a run.

    IPv6 is left out. Both paths here are IPv4, and an address that resolves
    but does not route is the failure this list exists to avoid.
    """
    probe = subprocess.run(["hostname", "-I"], capture_output=True, text=True, check=False)
    lan: list[str] = []
    tailnet: list[str] = []
    for candidate in probe.stdout.split():
        if ":" in candidate or candidate.startswith(_UNROUTABLE_PREFIXES):
            continue
        # 100.64.0.0/10 is the shared address space Tailscale hands out.
        (tailnet if candidate.startswith("100.") else lan).append(candidate)
    return lan + tailnet


def lan_address() -> str | None:
    """The first LAN address, for the hint printed at the end of an install."""
    found = [one for one in addresses() if not one.startswith("100.")]
    return found[0] if found else None


def gpu_description() -> str | None:
    """What this node is lending, in one line, or None if it has no card."""
    if shutil.which("nvidia-smi") is None:
        return None
    probe = subprocess.run(
        ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
        capture_output=True,
        text=True,
        check=False,
    )
    lines = probe.stdout.strip().splitlines() if probe.returncode == 0 else []
    return lines[0].strip() if lines else None


def capabilities() -> list[str]:
    """What this node is offering the head *right now*.

    The declared list narrowed to what is actually true this second. Two ideas
    meet here and both are load-bearing:

    - **Declared** is what someone installed this machine to do, and it does
      not change on its own. It lives in `data/capabilities`.
    - **Offered** is what it can do at this moment. `inference` is withdrawn
      whenever the model server is not answering — because a game has the card,
      because it crashed, because the disk filled, because it is mid-upgrade.

    Deriving rather than setting is what makes this survive the deploy timer.
    The obvious design — something writes "busy" when a game starts — is a bug
    here, because `rollout.node_state.converge_node()` re-registers every five minutes and
    would cheerfully un-announce it again mid-game. Computing the answer from
    state instead turns that tick from a clobber into a repair, which is the
    same rule the units and the restart already follow.

    It also fixes something that was already wrong: a node whose model server
    had died went on advertising `inference`, so every run paid a probe and
    then failed.

    Asking the endpoint rather than `systemctl is-active ollama` is deliberate.
    It is the same question the head asks (`nodes._answers`), it needs no
    systemd — so it answers honestly inside the fresh-install container — and
    it covers every reason the server is down rather than the one we thought of.
    """
    declared = declared_capabilities()
    # Probed only when it was declared, so a node that never served a model
    # does not pay a loopback timeout on every deploy tick.
    serving = INFERENCE in declared and inference.endpoint_answers()
    return [name for name in declared if name != INFERENCE or serving]


def register_with_head() -> None:
    """Tell the head this node exists, and how to reach it.

    Best effort by design. A head that is off, or on the other side of a
    network that is down, must not fail a node's install — the node still
    serves models, and the next deploy tries again in five minutes. What it
    must not do is stay quiet about having failed.
    """
    head = head_url()
    if head is None:
        info("no head configured, so this node is not registered with one.")
        info(f"Re-run with {HEAD_HINT} to register it.")
        return

    payload = json.dumps(
        {
            "name": socket.gethostname(),
            "addresses": addresses(),
            "capabilities": capabilities(),
            "model": local_model(),
            "gpu": gpu_description(),
        }
    ).encode()
    request = urllib.request.Request(
        f"{head}/api/nodes",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        # urllib rather than httpx, like every other request in the installer:
        # this module has to stay importable before a virtualenv exists.
        with urllib.request.urlopen(request, timeout=REGISTER_TIMEOUT_SECONDS) as answer:
            if answer.status < 300:
                info(f"registered with the head at {head}")
                return
            warn(f"the head at {head} answered {answer.status} to this registration.")
    except (urllib.error.URLError, OSError) as error:
        warn(f"could not register with the head at {head}: {error}")
        # Named because it is the likely cause and the least guessable one: the
        # head's app binds loopback and is published by `tailscale serve`, so
        # `http://<host>:8787` reaches nothing from another machine however
        # correct it looks.
        info("Is that the URL you actually open Workbench on? The head's app binds")
        info("127.0.0.1, so a bare http://<host>:8787 answers only on the head itself.")
        info("The node still serves models; its deploy timer will try again.")
