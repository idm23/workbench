"""What a deploy settles on a node: its model server, its listener and its games."""

import logging
import subprocess

from workbench import render
from workbench.config.machine import is_client_node, is_gaming_node, is_inference_node
from workbench.config.service import gaming_unit_name, node_control_unit_name
from workbench.node import client, inference, registration, steam, sunshine
from workbench.rollout import commands
from workbench.rollout.commands import (
    RESTART_TIMEOUT_SECONDS,
    DeployFailed,
    read_marker,
    write_marker,
)
from workbench.setup import system

logger = logging.getLogger(__name__)


def gpu_is_busy_elsewhere() -> bool:
    """Whether something has taken this node's GPU away from Workbench.

    Asked of systemd rather than of a file, because that is where the answer
    lives — see `workbench-gaming.service`. A machine with no such unit, or no
    systemd at all, answers no, which is what every node that never plays a
    game should say.
    """
    if not system.systemd_is_running():
        return False
    try:
        probe = subprocess.run(
            ["systemctl", "is-active", "--quiet", f"{gaming_unit_name()}.service"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as error:
        # Not knowing is not the same as knowing it is idle, but a deploy that
        # refused to converge because it could not ask systemd would be a node
        # that stops updating over a transient. Converge, and say why.
        logger.warning("Could not ask whether the GPU is busy: %s", error)
        return False
    return probe.returncode == 0


def _converge_model_server() -> None:
    """Rewrite the model server's drop-in if it drifted, unless a game has the GPU.

    Only ever asked of an inference node. It used to run on every node, which
    on a client-only Raspberry Pi meant piping Ollama's installer into a shell
    on the first tick that found no `ollama` - the installer had learned to ask
    which capabilities a node declared, and the deploy had not.
    """
    if gpu_is_busy_elsewhere():
        # The one thing a deploy must not converge mid-game. Rewriting the
        # drop-in restarts ollama, which takes the VRAM back from underneath
        # whoever is playing — a five-minute timer doing that unannounced is
        # the worst version of this whole feature. The next idle tick converges
        # it instead, because deciding from state is what these ticks do.
        logger.info(
            "%s is active, so the model server was left alone this tick.",
            gaming_unit_name(),
        )
    else:
        try:
            inference.install_inference_server()
        except Exception as error:
            # Never fatal to a deploy. The node is still updated and still
            # reachable; a model server that needs attention is a thing to say,
            # not a reason to leave the checkout half-deployed.
            logger.warning("Could not converge the model server: %s", error)


#: Which revision this node's control listener was last restarted onto.
NODE_LISTENER_MARKER = "node-listener-revision"


def converge_node_listener() -> bool:
    """Restart the node's control listener when the code on disk is newer than it.

    Returns whether it restarted. Found by its absence: a change that gave the
    listener a new endpoint deployed to every node, and every node went on
    answering with the code it had loaded at boot, because a node's deploy
    re-rendered unit files and converged its own state and restarted nothing.

    The head's `service_is_stale` treats a missing marker as current, to avoid
    restarting a web app every tick forever if the marker can never be written.
    Here a missing marker is stale on purpose: every node that predates this
    has none and is running old code, and restarting a listener costs a
    fraction of a second, so the worst case of an unwritable marker is cheap.
    `try-restart`, so a listener someone stopped stays stopped.
    """
    current = commands.current_revision()
    if read_marker(NODE_LISTENER_MARKER) == current:
        return False
    unit = f"{node_control_unit_name()}.service"
    restarted = commands.run_step(
        ["systemctl", "try-restart", unit], as_owner=False, timeout=RESTART_TIMEOUT_SECONDS
    )
    if restarted.returncode != 0:
        logger.warning("Could not restart %s: %s", unit, (restarted.stderr or "").strip())
        return False
    write_marker(NODE_LISTENER_MARKER, current)
    logger.info("Restarted %s onto %s.", unit, current[:7])
    return True


def converge_node() -> DeployFailed | None:
    """Bring a node back in line with what the repo says, and say it is alive.

    The same convergence rule the units follow: decide from state rather than
    from what this tick happened to pull, so a drop-in edited by hand comes
    back and a changed template takes effect without anyone logging in.

    What it deliberately does *not* do is pull a model. A changed
    `WORKBENCH_LOCAL_MODEL` means gigabytes over a home connection, and a timer
    that starts that unattended at 3am is a surprise rather than a deploy — the
    doctor reports the missing model instead, which is the same split as the
    GPU driver.
    """
    if is_inference_node():
        _converge_model_server()

    if is_client_node():
        try:
            client.converge_client_unit()
        except Exception as error:
            # Same rule as the model server: a client that needs attention is
            # a thing to say, and the node is still updated either way.
            logger.warning("Could not converge the client unit: %s", error)
        try:
            client.enable_bluetooth()
        except Exception as error:
            logger.warning("Could not enable Bluetooth: %s", error)

    if is_gaming_node():
        try:
            render.converge()
        except Exception as error:
            logger.warning("Could not converge the render surface: %s", error)
        try:
            steam.converge_steam_session()
        except Exception as error:
            logger.warning("Could not converge Steam's unit: %s", error)
        try:
            sunshine.converge_sunshine_conf()
        except Exception as error:
            logger.warning("Could not converge Sunshine's settings: %s", error)

    try:
        converge_node_listener()
    except Exception as error:
        logger.warning("Could not converge the node's control listener: %s", error)

    try:
        # Every tick, not only the ones that pulled something. This is what
        # keeps `nodes.last_seen_at` a heartbeat rather than a record of the
        # last deploy — a node that has stopped updating is the one thing a
        # head can notice on its own, since nothing here polls.
        registration.register_with_head()
    except Exception as error:
        logger.warning("Could not register with the head: %s", error)
    return None
