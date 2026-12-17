"""Checks of a machine that plays the stream."""

import shutil
from pathlib import Path

from workbench.config.machine import fan_gpio, stream_host
from workbench.health import probes
from workbench.health.records import Check, CheckState

#: The unit `node.client.install_client()` writes. Named here rather than
#: imported, because the doctor must stay importable on a machine where the
#: installer never ran.
CLIENT_UNIT = "workbench-client.service"


def check_client_installed() -> Check:
    """Whether this client node has the thing it exists to run."""
    key = "client-installed"
    title = "The streaming client is installed"

    if shutil.which("moonlight") is not None:
        return Check(
            key=key,
            title=title,
            state=CheckState.OK,
            detail="Moonlight Embedded is on this machine.",
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.WARN,
        detail="Moonlight Embedded is not installed, so this node cannot show anything.",
        fix="sudo ./install.sh --role=node --capabilities=client",
    )


def check_stream_host() -> Check:
    """Whether this client knows which machine to put on its screen."""
    key = "stream-host"
    title = "This client knows what to stream"

    host = stream_host()
    if host:
        return Check(key=key, title=title, state=CheckState.OK, detail=f"Streaming from {host}.")
    return Check(
        key=key,
        title=title,
        state=CheckState.WARN,
        detail="No stream host recorded, so the client unit was never written.",
        fix="sudo ./install.sh --role=node --capabilities=client --stream-host <machine>",
    )


def check_client_unit() -> Check:
    """Whether the client unit is installed and what it is doing.

    Replaced an earlier check that read back which decoder the last stream
    chose. That worked for `moonlight-qt` and matches nothing here: Moonlight
    Embedded writes nothing to its journal while streaming, so the check could
    only ever report `unknown`. A check that cannot match is a decoration -
    which is the same criticism this file already makes of a permanent TODO.
    """
    key = "client-unit"
    title = "The client unit is installed"

    probe = probes.run_probe(["systemctl", "is-enabled", CLIENT_UNIT])
    if probe is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="systemctl could not be run here.",
        )
    if probe.returncode != 0:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=f"{CLIENT_UNIT} is not installed, so nothing streams at boot.",
            fix="sudo ./install.sh --role=node --capabilities=client",
        )

    # "Running", never "streaming": `is-active` knows the process is alive and
    # nothing about whether a picture is leaving it. This said "streaming now"
    # for twelve days about a client that had never connected.
    active = probes.run_probe(["systemctl", "is-active", CLIENT_UNIT])
    running = active is not None and active.stdout.strip() == "active"
    return Check(
        key=key,
        title=title,
        state=CheckState.OK,
        detail=("Enabled and running." if running else "Enabled, not running right now."),
    )


#: A television is reached by one cable, and the sound has to go down it.
#: PipeWire's own default on a Raspberry Pi is the 3.5mm analogue jack, which
#: on a client node is always wrong - and silently so: the stream carries
#: perfect audio to a socket with nothing plugged into it. Hit twice on real
#: hardware, once per Pi, because nothing anywhere reported it.
def check_client_audio() -> Check:
    """Whether sound will leave by the same cable as the picture."""
    key = "client-audio"
    title = "Sound leaves by HDMI"

    probe = probes.run_probe(["wpctl", "status"])
    if probe is None or probe.returncode != 0:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="The audio devices could not be read from this account.",
        )

    for line in probe.stdout.splitlines():
        # The default sink is the one wpctl marks with an asterisk.
        if "*" not in line or "." not in line:
            continue
        if "hdmi" in line.lower():
            return Check(
                key=key, title=title, state=CheckState.OK, detail="The default sink is HDMI."
            )
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=(
                f"The default sink is not HDMI ({line.strip().lstrip('│ *')}), so the stream "
                "plays video in silence."
            ),
        )

    return Check(
        key=key,
        title=title,
        state=CheckState.UNKNOWN,
        detail="No default audio sink was reported.",
    )


def check_fan_control() -> Check:
    """Whether this machine's fan runs on temperature or runs constantly.

    Reports rather than fixes, and says `unknown` rather than `ok` when no fan
    was declared — a node with no fan, or one wired straight to 5V with no
    control line, has nothing to manage and should not be told it is missing
    something.

    The failure worth catching is the *configured but wrong* one: an overlay
    naming a pin that controls nothing looks exactly like working thermal
    management. So this asks the kernel whether a cooling device actually
    registered, not whether the line is in `config.txt`.
    """
    key = "fan-control"
    title = "The fan runs only when it is needed"

    pin = fan_gpio()
    if pin is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="No fan GPIO recorded, so nothing here manages a fan.",
        )

    devices = sorted(Path("/sys/class/thermal").glob("cooling_device*"))
    for device in devices:
        try:
            kind = (device / "type").read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if kind != "gpio-fan":
            continue
        try:
            current = (device / "cur_state").read_text(encoding="utf-8").strip()
        except OSError:
            current = "?"
        spinning = "spinning now" if current not in {"0", "?"} else "idle"
        return Check(
            key=key,
            title=title,
            state=CheckState.OK,
            detail=f"Thermal governor owns GPIO{pin}; the fan is {spinning}.",
        )

    return Check(
        key=key,
        title=title,
        state=CheckState.WARN,
        detail=(
            f"GPIO{pin} is recorded but no gpio-fan cooling device registered, so the fan "
            "is not under thermal control. A reboot is needed after the overlay is written."
        ),
    )


#: Asked only of a node declared for `client` - the television's end of the
#: link `GAMING_CHECKS` describes from the other side.
#: Where the kernel reports each radio's block state. See `enable_bluetooth`
#: in the node installer for why a client node's radio arrives blocked.
RFKILL_DIR = Path("/sys/class/rfkill")


def check_bluetooth() -> Check:
    """Whether a controller could pair with this client at all.

    Read from sysfs rather than `rfkill` or `bluetoothctl`, so it answers the
    same whoever runs it. Raspberry Pi OS soft-blocks the radio by default and
    restores the block at every boot, which surfaced only as `bluetoothctl
    power on` failing with a generic error while a controller waited.
    """
    key = "bluetooth"
    title = "Bluetooth is on, for a controller"

    try:
        radios = [
            radio
            for radio in RFKILL_DIR.iterdir()
            if (radio / "type").read_text().strip() == "bluetooth"
        ]
    except OSError:
        radios = []
    if not radios:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="No Bluetooth radio is visible here.",
        )

    blocked = [
        radio.name
        for radio in radios
        if (radio / "soft").read_text().strip() != "0"
        or (radio / "hard").read_text().strip() != "0"
    ]
    if blocked:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail="The Bluetooth radio is blocked, so no controller can pair with this client.",
            fix="sudo rfkill unblock bluetooth && bluetoothctl power on",
        )
    return Check(key=key, title=title, state=CheckState.OK, detail="The radio is unblocked.")
