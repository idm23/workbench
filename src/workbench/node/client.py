"""The machine that plays the stream: Moonlight, its unit, HDMI sound, Bluetooth and the fan."""

import pwd
import re
import shutil
import subprocess
from pathlib import Path

from workbench.config.machine import DEFAULT_FAN_TEMP_MILLICELSIUS, fan_gpio, stream_host
from workbench.config.service import CLIENT_UNIT_NAME
from workbench.node import packages
from workbench.node.audio import AUDIO_UNITS
from workbench.setup import system
from workbench.setup.system import SYSTEMD_DIR, InstallError, info, step, warn

#: What a client node needs to put a stream on a screen. `moonlight-qt` is the
#: client; the rest is audio. `rtkit` is not optional in practice — Moonlight
#: raises its audio thread with `setpriority()`, and without rtkit granting
#: that, the thread competes with decoding and the stream crackles and drops
#: out. Found on real hardware, where it sounded like a network fault.
#: Build dependencies for Moonlight Embedded, plus the audio stack.
#:
#: Built from source rather than installed, because it is packaged for nothing
#: this runs on - its own apt repository serves a `trixie` suite that contains
#: no `moonlight-embedded` at all. The build is cheap (about two minutes on a
#: Pi 4) and the alternative was disqualifying: see `MOONLIGHT_EMBEDDED_REPO`.
CLIENT_PACKAGES = (
    "cmake",
    "gcc",
    "g++",
    "pkg-config",
    "git",
    "libasound2-dev",
    "libavahi-client-dev",
    "libcurl4-openssl-dev",
    "libevdev-dev",
    "libexpat1-dev",
    "libopus-dev",
    "libudev-dev",
    "libva-dev",
    "libvdpau-dev",
    "libpulse-dev",
    "uuid-dev",
    "libsdl2-dev",
    "libssl-dev",
    "libdrm-dev",
    "libavcodec-dev",
    "libavutil-dev",
    "libswscale-dev",
    "libavformat-dev",
    "pipewire",
    "pipewire-pulse",
    "wireplumber",
    "pulseaudio-utils",
)
#: Groups the account running the client needs: `video` and `render` to open
#: the DRM devices it renders through, `input` for the virtual gamepad it
#: presents, `audio` for the HDMI sink.
#:
#: `systemd-journal` is for the *doctor* rather than the unit, and is the
#: difference between a check and a decoration. `check_client_decoder` reads
#: back what the last stream did, and the doctor runs as the service account -
#: which without this cannot open the unit's journal at all and so reports
#: `unknown` forever, whatever the machine is really doing. A check that can
#: never answer is worse than no check, because it occupies the space where a
#: real answer would go.
#:
#: Granted only inside a client install, and worth stating plainly: it lets
#: this account read every journal on the machine, not only its own unit. On a
#: box whose whole job is to display a stream that is a fair trade; on a head
#: it would deserve more thought, which is why it is not granted there.
CLIENT_GROUPS = ("video", "render", "input", "audio", "systemd-journal")
#: Moonlight Embedded, built from source. `moonlight-qt` was here first and is
#: disqualified, for one reason with three faces: **it cannot be driven from a
#: script.**
#:
#: It ignores `--video-decoder` on the command line. It ignores
#: `videodecoderselection` in its own config file. And its pairing PIN is shown
#: only in a GUI dialog - on a machine whose entire purpose is to have no
#: desktop, behind a modal warning that needs a keyboard to dismiss. Proven on
#: real hardware: the PIN was unobtainable over SSH by any means.
#:
#: Moonlight Embedded is the CLI-native client. `moonlight pair <host>` prints
#: the PIN to stdout and `moonlight stream <host>` needs no window system at
#: all, so every part of a client node can be operated from somewhere else -
#: which is the point of a machine nobody can stand in front of.
MOONLIGHT_EMBEDDED_REPO = "https://github.com/moonlight-stream/moonlight-embedded.git"
#: Where the source is built. Under the service account's home rather than the
#: checkout, because the checkout is what the deploy timer fast-forwards and a
#: build tree in it would make every deploy refuse as "dirty".
MOONLIGHT_BUILD_DIR = "moonlight-embedded"
#: The Switch Pro Controller as Moonlight Embedded should read it. It ships
#: `gamecontrollerdb.txt` and that has no line for this controller's version
#: (`8001`) under `hid-nintendo`, and no default to fall back on either, so
#: every button went through a guess: face buttons swapped, triggers misplaced,
#: and Home moving the mouse. Worked out from the button and axis codes the
#: controller itself reports on the Pi, and confirmed with a controller in hand.
#:
#: The face buttons follow the labels: the button marked A is Moonlight's A.
#: Measured end to end rather than chosen - the gaming node's Sunshine gives
#: Moonlight's buttons to a virtual Pro Controller by label (see
#: `SUNSHINE_GAMEPAD`), so a positional mapping here came out with every face
#: button as its neighbour. `hid-nintendo` reports them by position (b0 south,
#: b1 east, b2 north, b3 west), so A is b1. The Xbox-style positional version
#: (`a:b0`) was right only while that pad was an Xbox 360 one.
#:
#: Worth knowing before trusting a test of this on the Pi: on 16 October a
#: drop-in (`workbench-client.service.d/10-pro-controller-test.conf`) was left
#: behind there carrying a positional mapping, and it silently overrode this
#: one for three days - including the label-following version this replaces,
#: which therefore never reached the television at all.
#:
#: It only applies to a controller SDL reads through evdev, which is why the
#: unit also sets `SDL_JOYSTICK_HIDAPI=0`. After a fresh Bluetooth pairing,
#: Moonlight opened the controller's `/dev/hidraw` node instead, through SDL's
#: own Switch driver: the mapping was silently unused, the face buttons came
#: out in SDL's own layout, and it logged that it could not enable vibration or
#: load stick calibration.
PRO_CONTROLLER_MAPPING = (
    "050000007e0500000920000001800000,Nintendo Switch Pro Controller (hid-nintendo),"
    "a:b1,b:b0,x:b2,y:b3,misc1:b4,leftshoulder:b5,rightshoulder:b6,"
    "lefttrigger:b7,righttrigger:b8,back:b9,start:b10,guide:b11,"
    "leftstick:b12,rightstick:b13,leftx:a0,lefty:a1,rightx:a2,righty:a3,"
    "dpup:h0.1,dpright:h0.2,dpdown:h0.4,dpleft:h0.8,platform:Linux,"
)


def _client_unit(host: str, account: pwd.struct_passwd) -> str:
    """The unit that streams `host` onto this machine's screen.

    `SDL_VIDEODRIVER=kmsdrm` is the entire point, and is why a client node
    wants a *Lite* image with no desktop on it. Under a compositor the client
    cannot take DRM master, so its hardware-decode path fails and it falls
    back to decoding on the CPU — which on a Raspberry Pi 4 is the difference
    between a cheap appliance and a hot one. Learned the hard way on a machine
    running labwc: the client picked the hardware renderer, could not have the
    display, and showed a black screen while reporting success.

    Moonlight Embedded rather than `moonlight-qt`: see
    `MOONLIGHT_EMBEDDED_REPO` for why that is a requirement rather than a
    preference. It needs no window system, so there is no Qt platform to
    choose and no SDL video driver to hint at - which is also why this unit no
    longer sets `SDL_VIDEODRIVER`.
    """
    return f"""\
# Rendered by install.sh — do not edit; re-run the installer instead.
[Unit]
Description=Workbench: stream {host} onto this screen
After=network-online.target sound.target
Wants=network-online.target

[Service]
Type=simple
User={account.pw_name}
SupplementaryGroups={" ".join(CLIENT_GROUPS)}
# XDG_RUNTIME_DIR is for audio: PipeWire's socket lives there, and without it
# the stream plays perfect video in silence.
Environment=XDG_RUNTIME_DIR=/run/user/{account.pw_uid}
# Controllers Moonlight's own database does not know - see the installer.
Environment="SDL_GAMECONTROLLERCONFIG={PRO_CONTROLLER_MAPPING}"
# Read controllers through the kernel's driver, so the mapping above applies.
# SDL otherwise opens a Pro Controller's raw HID device itself, ignores the
# mapping, applies its own layout, and contends with hid-nintendo for it.
Environment=SDL_JOYSTICK_HIDAPI=0
ExecStart=/usr/local/bin/moonlight stream {host} -app Desktop -1080 -fps 60 -bitrate 20000
Restart=on-failure
RestartSec=5
TimeoutStopSec=15

[Install]
WantedBy=multi-user.target
"""


def build_moonlight(account: pwd.struct_passwd) -> bool:
    """Build and install Moonlight Embedded from source.

    Idempotent by the only check that means anything here: whether the binary
    exists and runs. A source tree present but half-built is not a reason to
    skip, and a rebuild costs about two minutes.

    Parameters
    ----------
    account : pwd.struct_passwd
        The account the deployment runs as.

    Returns
    -------
    bool
        Whether it is installed.
    """
    if shutil.which("moonlight") is not None:
        info("Moonlight Embedded already installed")
        return True

    tree = Path(account.pw_dir) / MOONLIGHT_BUILD_DIR
    build = tree / "build"
    step("Building Moonlight Embedded from source")
    try:
        if not tree.exists():
            system.run_as_account(
                [
                    "git",
                    "clone",
                    "--recurse-submodules",
                    "--depth",
                    "1",
                    MOONLIGHT_EMBEDDED_REPO,
                    str(tree),
                ],
                account,
                stream=True,
            )
        # `sh -c` with an explicit cd: cmake and make are the two commands here
        # that care where they run, and `run_as_account` has no cwd of its own.
        system.run_as_account(
            ["sh", "-c", f"mkdir -p {build} && cd {build} && cmake .. && make -j4"],
            account,
            stream=True,
        )
        system.run(["sh", "-c", f"cd {build} && make install"], privileged=True, stream=True)
        # Without this the freshly installed binary cannot find its own
        # libraries in /usr/local/lib and dies on `libgamestream.so.4:
        # cannot open shared object file` - which looks like a broken build
        # rather than a stale linker cache.
        system.run(["ldconfig"], privileged=True)
    except InstallError as error:
        warn(f"could not build Moonlight Embedded: {error}")
        return False

    if shutil.which("moonlight") is None:
        warn("Moonlight Embedded built but is not on PATH.")
        return False
    return True


#: The card a client node's audio must come out of. PipeWire's own default on
#: a Raspberry Pi is the 3.5mm analogue jack, which on a machine wired to a
#: television by one HDMI cable is always wrong - and silently so: the stream
#: carries perfect audio to a socket with nothing in it. Found twice on real
#: hardware, once per Pi, because nothing anywhere reports it.
HDMI_SINK_HINT = "hdmi"


def prefer_hdmi_audio(account: pwd.struct_passwd) -> bool:
    """Make HDMI the default sink, so sound leaves by the same cable as picture.

    Parameters
    ----------
    account : pwd.struct_passwd
        The account the deployment runs as.

    Returns
    -------
    bool
        Whether it is now the default.
    """
    env = {"XDG_RUNTIME_DIR": f"/run/user/{account.pw_uid}"}
    listing = system.run_as_account(["wpctl", "status"], account, extra_env=env)
    if listing.returncode != 0:
        warn("could not read the audio devices; left the default sink alone.")
        return False

    for line in listing.stdout.splitlines():
        if HDMI_SINK_HINT not in line.lower():
            continue
        # Lines look like "│      69. Built-in Audio Digital Stereo (HDMI) ..."
        match = re.search(r"(\d+)\.", line)
        if not match:
            continue
        sink = match.group(1)
        system.run_as_account(["wpctl", "set-default", sink], account, extra_env=env)
        system.run_as_account(["wpctl", "set-volume", sink, "0.9"], account, extra_env=env)
        system.run_as_account(["wpctl", "set-mute", sink, "0"], account, extra_env=env)
        info(f"audio will leave by HDMI (sink {sink})")
        return True

    warn("no HDMI audio sink found; the stream may be silent.")
    return False


#: Where the firmware reads its device tree overlays from.
BOOT_CONFIG = Path("/boot/firmware/config.txt")
#: Marks the block this installer owns, so it can be replaced rather than
#: appended to on every re-install.
FAN_BLOCK_START = "# --- workbench: thermal fan control ---"
FAN_BLOCK_END = "# --- end workbench fan control ---"


def _fan_block(pin: int, temp: int) -> str:
    return f"""{FAN_BLOCK_START}
# Hands the fan to the kernel's thermal governor, so it runs only above the
# threshold rather than whenever the machine has power. Below it the driver
# holds the pin low and the fan is silent.
#
# The pin is a fact about this machine's wiring and is recorded, never guessed:
# an overlay naming a pin that controls nothing looks exactly like working
# thermal management and silently is not.
dtoverlay=gpio-fan,gpiopin={pin},temp={temp}
{FAN_BLOCK_END}"""


def enable_bluetooth() -> bool:
    """Unblock and power on the radio a controller pairs over. Returns whether it is on.

    Raspberry Pi OS ships with Bluetooth soft-blocked, and systemd restores that
    block at every boot. A client node therefore came up with a working adapter
    that `bluetoothctl power on` could only answer with `org.bluez.Error.Failed`
    - found with a controller in hand and nothing on the node reporting why.
    `rfkill unblock` is what systemd then saves and restores instead, so this
    holds across reboots once it has run.

    Pairing a controller stays a person's step (see docs/gaming.md): it needs
    the controller held in pairing mode, which no script can do.
    """
    # Root's PATH has /usr/sbin, where rfkill lives, and both callers are root.
    if not system.systemd_is_running() or shutil.which("rfkill") is None:
        return False
    try:
        system.run(["rfkill", "unblock", "bluetooth"], privileged=True)
    except InstallError as error:
        warn(f"could not unblock Bluetooth: {error}")
        return False
    if shutil.which("bluetoothctl") is None:
        return False
    powered = subprocess.run(
        ["bluetoothctl", "power", "on"], capture_output=True, text=True, check=False, timeout=15
    )
    if powered.returncode != 0:
        warn(f"Bluetooth did not power on: {(powered.stderr or powered.stdout).strip()}")
        return False
    return True


def configure_fan() -> bool:
    """Put this machine's fan under thermal control, if one was declared.

    Returns whether `config.txt` changed — which the caller reports, because a
    device tree overlay only takes effect at boot and an install that quietly
    did nothing until the next reboot would be indistinguishable from one that
    failed.
    """
    pin = fan_gpio()
    if pin is None:
        return False
    if not BOOT_CONFIG.is_file():
        warn(f"no {BOOT_CONFIG}; the fan was left alone.")
        return False

    existing = BOOT_CONFIG.read_text()
    wanted = _fan_block(pin, DEFAULT_FAN_TEMP_MILLICELSIUS)
    if FAN_BLOCK_START in existing:
        head, _, rest = existing.partition(FAN_BLOCK_START)
        _, _, tail = rest.partition(FAN_BLOCK_END)
        updated = f"{head}{wanted}{tail}"
    else:
        updated = existing.rstrip("\n") + "\n\n" + wanted + "\n"

    if updated == existing:
        info(f"fan already under thermal control on GPIO{pin}")
        return False

    system.write_privileged(BOOT_CONFIG, updated, staged_as="config.txt")
    info(f"fan on GPIO{pin} will run only above {DEFAULT_FAN_TEMP_MILLICELSIUS // 1000}C")
    warn("a reboot is needed before the fan overlay takes effect.")
    return True


def install_client() -> bool:
    """Everything a client node needs to show a stream.

    Deliberately not started here. Pairing with the machine it streams from is
    a one-time browser action nobody can automate — the same shape as joining
    the tailnet or signing the agent in — so the unit is installed and enabled
    and `report_outstanding` says what is left. Starting it before pairing
    would produce a unit that restarts every five seconds forever, which is a
    worse way to learn the same thing.
    """
    if not system.systemd_is_running():
        warn("no systemd here, so the client was not installed.")
        info("A real client node would get a unit that streams to its screen.")
        return False

    missing = [name for name in CLIENT_PACKAGES if not packages.package_installed(name)]
    if missing:
        step(f"Installing {len(missing)} packages for the client")
        try:
            system.run(
                ["apt-get", "install", "-y", "--no-install-recommends", *missing],
                privileged=True,
                stream=True,
            )
        except InstallError as error:
            warn(f"could not install the client's dependencies: {error}")
            return False

    account = system.service_passwd()
    if not build_moonlight(account):
        return False

    changed = False
    for group in CLIENT_GROUPS:
        if packages.in_group(account.pw_name, group):
            continue
        system.run(["usermod", "-aG", group, account.pw_name], privileged=True)
        info(f"added '{account.pw_name}' to the '{group}' group")
        changed = True
    if changed:
        # Same lesson the gaming install records: a `usermod` does nothing for
        # an already-running manager, and this account's one may be running.
        system.restart_user_manager(account)

    packages.ensure_linger(account.pw_name)
    audio = system.run_as_account(
        ["systemctl", "--user", "enable", "--now", *AUDIO_UNITS],
        account,
        extra_env={"XDG_RUNTIME_DIR": f"/run/user/{account.pw_uid}"},
    )
    if audio.returncode != 0:
        warn(f"could not start audio: {(audio.stderr or audio.stdout or '').strip()}")
    else:
        prefer_hdmi_audio(account)

    configure_fan()
    enable_bluetooth()

    host = stream_host()
    if not host:
        warn("no stream host recorded, so the client unit was not written.")
        info("Re-run with --stream-host <the machine to stream from>.")
        return False

    converge_client_unit()
    system.run(["systemctl", "enable", CLIENT_UNIT_NAME], privileged=True)
    info(f"installed {CLIENT_UNIT_NAME}, streaming from {host}")
    return True


def converge_client_unit() -> bool:
    """Bring the client unit in line with the template. Returns whether it changed.

    Called by the installer and by every deploy tick, because only the first
    used to write it. A client node took the change to Moonlight Embedded in a
    deploy, kept the unit that ran `moonlight-qt`, and spent twelve days
    `active` with that client sitting unpaired on a black screen. Nothing
    looked wrong: the unit was enabled and running, just running the old thing.

    A changed unit is restarted, not merely reloaded, for the same reason: a
    reload rewrites what systemd *would* run and leaves the process it is
    running alone. `try-restart` rather than `restart`, so a unit somebody
    stopped on purpose stays stopped. That does interrupt a stream in progress,
    which is acceptable only because it happens when the template changes and
    never otherwise.

    Nothing is written when the unit would name a binary this machine does not
    have. A node installed before Moonlight Embedded existed would otherwise
    trade an idle client for one restarting every five seconds forever; the
    installer builds the binary, and a deploy should not pretend to.
    """
    host = stream_host()
    if not host or not system.systemd_is_running():
        return False
    if shutil.which("moonlight") is None:
        warn("Moonlight Embedded is not installed, so the client unit was left alone.")
        info("Re-run ./install.sh --role=node to build it.")
        return False

    target = SYSTEMD_DIR / CLIENT_UNIT_NAME
    rendered = _client_unit(host, system.service_passwd())
    if target.is_file() and target.read_text() == rendered:
        return False

    system.write_privileged(target, rendered, staged_as="workbench-client")
    system.run(["systemctl", "daemon-reload"], privileged=True)
    system.run(["systemctl", "try-restart", CLIENT_UNIT_NAME], privileged=True)
    info(f"wrote {target}")
    return True
