"""Checks of a node that streams games."""

import json
import pwd
import re
import shutil
from pathlib import Path

from workbench.config.machine import gaming_user
from workbench.health.records import Check, CheckState


def gaming_install_fix() -> str:
    """The command that installs whatever a gaming node's checks find missing.

    One place rather than two, since `check_steam` and `check_sunshine` both
    point at exactly this.
    """
    player = gaming_user() or "<the person>"
    return f"sudo ./install.sh --role=node --capabilities=inference,gaming --gaming-user={player}"


#: What Steam's own bootstrap leaves behind once it has actually run, relative
#: to the gaming account's home. Ubuntu's wrapper installs into
#: `debian-installation` and links `~/.steam/steam` to it.
STEAM_BOOTSTRAPPED = Path(".steam/steam/ubuntu12_32/steam")
#: Where Ubuntu's package puts `steam`. Named here rather than imported from
#: the node installer, so the doctor stays importable where it never ran.
STEAM_WRAPPER = Path("/usr/games/steam")
#: Written by Steam when somebody signs in, naming each account it remembers.
STEAM_LOGINS = Path(".steam/steam/config/loginusers.vdf")


def check_steam() -> Check:
    """Whether Steam is ready to play on: installed, has run, and is signed in.

    "Installed" alone was the whole check once, and it was green for the entire
    time Steam had never run at all - the package was there, and its first
    launch was a dialog on a screen nobody could see. The three states after
    installation are different problems with different fixes, so they are told
    apart.

    A warning at worst, matching `check_gpu`'s reasoning: a gaming node without
    a working Steam still lends its GPU to inference perfectly well.
    """
    key = "steam"
    title = "Steam is ready"

    # By path as well as PATH: see `install_node.STEAM_BINARY` for why.
    if shutil.which("steam") is None and not STEAM_WRAPPER.exists():
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail="Steam is not installed, so there is nothing here for Sunshine to stream.",
            fix=gaming_install_fix(),
        )

    player = gaming_user()
    ran = False
    try:
        home = Path(pwd.getpwnam(player).pw_dir) if player else None
        ran = home is not None and (home / STEAM_BOOTSTRAPPED).exists()
        logins = (home / STEAM_LOGINS).read_text(errors="replace") if ran and home else ""
    except KeyError, PermissionError:
        # Mode 0750 homes are Ubuntu's default, and the doctor often runs as
        # the service account: not being able to look is not a missing Steam.
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="Steam is installed; the gaming account's home could not be read from here.",
        )
    except OSError:
        logins = ""

    if not ran:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail="Steam is installed but has never run, so there is nothing to stream yet.",
            fix=f"sudo -iu {player or '<the person>'} systemctl --user start workbench-steam",
        )

    names = re.findall(r'"PersonaName"\s+"([^"]*)"', logins)
    if not names:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail="Steam is running but nobody has signed in.",
            fix="Open a stream and scan Steam's sign-in QR code with the Steam app's Guard tab.",
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.OK,
        detail=f"Signed in as {', '.join(names)}.",
    )


def check_sunshine() -> Check:
    """Whether Sunshine is installed on a gaming node."""
    key = "sunshine"
    title = "Sunshine is installed"

    if shutil.which("sunshine") is not None:
        return Check(
            key=key, title=title, state=CheckState.OK, detail="Sunshine is on this machine."
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.WARN,
        detail="Sunshine is not installed, so this node cannot stream to anything.",
        fix=gaming_install_fix(),
    )


def check_render_session() -> Check:
    """Whether this gaming node currently has something for Sunshine to
    capture.

    `UNKNOWN` rather than a guess when it cannot be answered at all (nobody
    playing, or the `gamescope` backend, still unimplemented) — see
    `render.render_session_is_up()`'s own docstring for the real probe this
    now runs for the default `x11-dummy` backend.
    """
    from workbench import render

    key = "render-session"
    title = "A render surface is up"

    up = render.render_session_is_up()
    if up is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="Whether a render surface is running could not be determined.",
        )
    if up:
        return Check(
            key=key, title=title, state=CheckState.OK, detail="A render surface is running."
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.WARN,
        detail="No render surface is running, so a stream would have nothing to show.",
    )


def check_display_never_blanks() -> Check:
    """Whether the render surface will go black on its own.

    Asked of the running server, not read from its configuration: the two
    disagree for exactly as long as a server that predates the configuration
    keeps running. Xorg's defaults blank after ten idle minutes and then power
    the "monitor" off, and a stream carries no local input - so a node went
    black ten minutes into a session that was only being watched, and the
    black frame looked exactly like a broken client.
    """
    from workbench import render

    key = "display-never-blanks"
    title = "The render surface never blanks"

    blanks = render.display_blanks()
    if blanks is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="The X server could not be asked (not running, or no xset).",
        )
    if not blanks:
        return Check(
            key=key,
            title=title,
            state=CheckState.OK,
            detail="Screen saver and DPMS are off.",
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.WARN,
        detail="The X server will blank after idling, and a stream of it will show black.",
        fix="DISPLAY=:0 " + " ".join(render.XSET_NEVER_BLANK),
    )


def _sunshine_config_dir() -> Path | None:
    """Where the gaming user's Sunshine state lives, or None if there is no
    gaming user to ask about."""
    player = gaming_user()
    if not player:
        return None
    try:
        account = pwd.getpwnam(player)
    except KeyError:
        return None
    return Path(account.pw_dir) / ".config" / "sunshine"


def check_sunshine_paired() -> Check:
    """Whether anything has paired with Sunshine yet.

    Pairing is a one-time browser action against Sunshine's own web UI, the
    same shape as the tailnet login and the agent credential — so `WARN` with
    no `fix` command, exactly as those report, rather than a command nobody
    can run for someone else.

    This used to be a permanent `UNKNOWN` with a TODO, because Sunshine's
    paired-client state had not been found on a real install. It is
    `sunshine_state.json`, beside `apps.json`, and the clients are
    `root.named_devices` — each with the name the person typed into Moonlight,
    which is worth reporting rather than just counting: "paired with roth"
    answers a question "1 client paired" only half answers.
    """
    key = "sunshine-paired"
    title = "Sunshine has a paired client"

    if shutil.which("sunshine") is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="Sunshine is not installed, so there is nothing to pair with yet.",
        )

    config_dir = _sunshine_config_dir()
    state = config_dir / "sunshine_state.json" if config_dir else None
    if state is None or not state.is_file():
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=(
                "Nothing has paired with Sunshine yet, so no client can stream from here. "
                "Pair one at https://<this node>:47990."
            ),
        )

    try:
        devices = json.loads(state.read_text()).get("root", {}).get("named_devices", [])
    except OSError, ValueError:
        # Mode 0600 in the gaming user's home, so a person running the doctor
        # as themselves cannot read it. `unknown`, never `fail` — the same
        # reasoning as the pull request token's check: the unreadable state is
        # the correct one, and telling someone their pairing is gone when it
        # is fine is worse than saying nothing.
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="Sunshine's paired-client state could not be read from this account.",
        )

    names = [device.get("name", "?") for device in devices if device.get("enabled") != "false"]
    if not names:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=(
                "Nothing has paired with Sunshine yet, so no client can stream from here. "
                "Pair one at https://<this node>:47990."
            ),
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.OK,
        detail=f"Paired with {', '.join(sorted(names))}.",
    )


#: What Sunshine writes when it has picked an encoder, one line per codec.
#: `[nvenc]`, `[vaapi]`, `[software]` — the bracketed name is the encoder
#: family, and `software` is the one that means the GPU is not being used.
_ENCODER_LINE = re.compile(r"Found (\S+) encoder: (\S+) \[(\S+)\]")


def check_stream_encoder() -> Check:
    """Whether the last stream actually used the GPU this node exists for.

    This is the check that would have caught the real thing. Sunshine probes
    every encoder at stream time, logs each failure under its own "you can
    safely ignore those errors" banner, and falls through to `libx264` on the
    CPU. The stream *works* — it is smooth, it is the right resolution, and
    nothing anywhere is red — so a gaming node can spend months software-
    encoding on a machine bought for its graphics card.

    What made it silent was that the fallback is a feature: it is exactly what
    you want on a node with no GPU. The only way to tell the two apart is to
    ask what was chosen, which nothing did.

    Here it cost an entire driver series. Sunshine's ffmpeg wanted NVENC API
    13.1 and the installed driver offered 13.0, which is one `apt install`
    away and completely invisible from `nvidia-smi`, whose output is happy and
    correct in both cases.
    """
    key = "stream-encoder"
    title = "Streams are encoded on the GPU"

    if shutil.which("sunshine") is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="Sunshine is not installed, so nothing has chosen an encoder here.",
        )

    config_dir = _sunshine_config_dir()
    log = config_dir / "sunshine.log" if config_dir else None
    if log is None or not log.is_file():
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="Sunshine has no log here yet, so no stream has chosen an encoder.",
        )

    try:
        found = _ENCODER_LINE.findall(log.read_text(errors="replace"))
    except OSError:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="Sunshine's log could not be read from this account.",
        )

    if not found:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="No stream has started since Sunshine last started, so nothing has been chosen.",
        )

    # The last one wins: the log is append-only across restarts, and what
    # matters is what this machine is doing now, not what it did in August.
    codec, encoder, family = found[-1]
    if family == "software":
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=(
                f"The last stream encoded {codec} with {encoder} on the CPU, not the GPU. "
                "Sunshine falls back silently, so streaming still works and looks fine."
            ),
            fix="sudo ubuntu-drivers install",
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.OK,
        detail=f"{codec} is encoded by {encoder} [{family}].",
    )
