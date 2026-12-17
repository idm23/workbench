"""Checks of the tailnet: what is served on it, the device's key and the way home."""

import fnmatch
import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

from workbench import tailnet
from workbench.config.machine import ssh_hosts
from workbench.config.service import port
from workbench.health import probes
from workbench.health.records import Check, CheckState
from workbench.jsontypes import JsonValue

#: How long before a tailnet device key expires this starts saying so. Long,
#: because the remedy is a person at an admin console, and the cost of missing
#: it is a machine that silently drops off the network everything reaches it by.
TAILNET_KEY_WARNING = timedelta(days=30)


def check_tailscale_serve() -> Check:
    """Whether this instance is actually published on the tailnet.

    Valid HTTPS from `tailscale serve` is what makes the phone treat this like
    an app, and it is the second thing the installer cannot do for you. Note
    the empty case answers `{}` and exits **0**, so the verdict comes from the
    output and never from the return code.
    """
    title = "The app is published on the tailnet"
    if shutil.which("tailscale") is None:
        return Check(
            key="tailscale-serve",
            title=title,
            state=CheckState.UNKNOWN,
            detail="tailscale is not installed.",
        )

    probe = probes.run_probe(["tailscale", "serve", "status", "--json"])
    if probe is None or probe.returncode != 0:
        return Check(
            key="tailscale-serve",
            title=title,
            state=CheckState.UNKNOWN,
            detail="tailscale would not report its serve configuration.",
        )

    try:
        config = json.loads(probe.stdout or "{}")
    except json.JSONDecodeError:
        return Check(
            key="tailscale-serve",
            title=title,
            state=CheckState.UNKNOWN,
            detail="tailscale did not report a readable serve configuration.",
        )

    if _serves_port(config, port()):
        return Check(
            key="tailscale-serve",
            title=title,
            state=CheckState.OK,
            detail=f"Port {port()} is published.",
        )

    return Check(
        key="tailscale-serve",
        title=title,
        state=CheckState.WARN,
        detail=(
            f"Nothing publishes port {port()}, so this is reachable only from the machine itself."
        ),
        fix=f"tailscale serve --bg {port()}",
    )


def _serves_port(config: JsonValue, wanted: int) -> bool:
    """Whether any proxy target in the serve config names this instance's port.

    Walks the whole document rather than indexing into it: the shape has
    changed between Tailscale releases, and the question — "does any string in
    here point at localhost:8787" — survives that where a path would not. It
    also keeps production and staging apart, which a bare "is anything served"
    would not.
    """
    needle = f":{wanted}"
    if isinstance(config, str):
        return config.startswith(
            ("http://", "https://", "127.0.0.1", "localhost")
        ) and config.endswith(needle)
    if isinstance(config, dict):
        return any(_serves_port(value, wanted) for value in config.values())
    if isinstance(config, list):
        return any(_serves_port(value, wanted) for value in config)
    return False


def _tailnet_check(
    key: str, title: str, *, socket: Path | None, login: str, missing_daemon_fix: str | None
) -> Check:
    """Whether a daemon is logged in, and whether it will stay that way.

    One check rather than two, because the second question only exists once
    the first is answered yes, and a key-expiry line under a daemon that is not
    running is noise.

    Expiry is the part that was missing. A device logged in as a person expires
    after 180 days and asks for a browser again; a tagged one, or one whose
    expiry was disabled in the admin console, never does. Nothing on the device
    says which it is until the day it drops off, so this does.
    """
    status = tailnet.read_status(socket)
    if isinstance(status, str):
        installed = shutil.which("tailscale") is not None
        return Check(
            key=key,
            title=title,
            state=CheckState.FAIL if installed and socket is not None else CheckState.UNKNOWN,
            detail=status,
            fix=missing_daemon_fix if installed else None,
        )

    if not status.running:
        return Check(
            key=key,
            title=title,
            state=CheckState.FAIL if socket is not None else CheckState.WARN,
            detail=(
                f"tailscale says {status.backend_state or 'nothing'}, "
                "so this machine is off the tailnet."
            ),
            fix=login,
        )

    where = f"as {status.hostname}"
    if status.tailnet:
        where = f"on '{status.tailnet}' {where}"
    if status.key_expiry is None:
        why = f"tagged {', '.join(status.tags)}" if status.tags else "expiry disabled"
        return Check(
            key=key,
            title=title,
            state=CheckState.OK,
            detail=f"Logged in {where}; its key never expires ({why}).",
        )

    left = status.key_expiry - datetime.now(UTC)
    when = status.key_expiry.astimezone().strftime("%Y-%m-%d")
    remedy = (
        f"In the admin console, Machines → {status.hostname} → Disable key expiry "
        f"(or tag it {tailnet.DEFAULT_TAG}) and this never comes back."
    )
    if left <= timedelta(0):
        return Check(
            key=key,
            title=title,
            state=CheckState.FAIL,
            detail=f"Its key expired on {when}. {remedy}",
            fix=login,
        )
    if left <= TAILNET_KEY_WARNING:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=f"Logged in {where}, but its key expires on {when}. {remedy}",
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.OK,
        detail=f"Logged in {where}; key expires {when}. {remedy}",
    )


def check_tailnet() -> Check:
    """This machine's own place on the home tailnet. Asked of heads and nodes."""
    return _tailnet_check(
        "tailnet",
        "This machine is on the tailnet",
        socket=None,
        login="./install.sh --tailscale-auth-key <key>   # or: sudo tailscale up --ssh",
        missing_daemon_fix="sudo systemctl enable --now tailscaled",
    )


def check_home_tailnet() -> Check:
    """The external machine's second daemon, the one logged in to home."""
    socket = tailnet.external_socket()
    return _tailnet_check(
        "home-tailnet",
        "This machine can reach the home tailnet",
        socket=socket,
        login=tailnet.login_command(socket=socket, hostname=tailnet.external_hostname(), ssh=False),
        missing_daemon_fix=f"systemctl --user enable --now {tailnet.EXTERNAL_UNIT}",
    )


def check_home_ssh_route() -> Check:
    """Whether `ssh <home machine>` from here actually goes through that daemon.

    Reads the person's own `~/.ssh/config` for the block the installer owns,
    and the home tailnet for which machines it would reach. A pattern that
    matches nothing online is a warning rather than a failure: the machines may
    simply be off.
    """
    key = "home-ssh-route"
    title = "ssh routes home through that daemon"
    hosts = ssh_hosts()
    if not hosts:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail="No ssh host patterns are recorded, so nothing is routed home.",
            fix="./install.sh --role=external --ssh-hosts 'homebox-*'",
        )

    from workbench.install_external import SSH_BLOCK_START, ssh_config_path

    try:
        config = ssh_config_path().read_text(encoding="utf-8")
    except OSError:
        config = ""
    if SSH_BLOCK_START not in config:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=f"{ssh_config_path()} has no managed block for {' '.join(hosts)}.",
            fix="./install.sh --role=external",
        )

    status = tailnet.read_status(tailnet.external_socket())
    if isinstance(status, str) or not status.running:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail=f"Routing {' '.join(hosts)}; the home daemon is not up to say where to.",
        )
    matched = sorted(
        name for name in status.peers if any(fnmatch.fnmatch(name, pattern) for pattern in hosts)
    )
    online = [name for name in matched if status.peers[name]]
    if not online:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=(
                f"{' '.join(hosts)} matches no machine online on the home tailnet"
                + (f" ({', '.join(matched)} are offline)." if matched else ".")
            ),
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.OK,
        detail=f"Reaches {', '.join(online)}.",
    )
