"""Sunshine, which streams the games: its packages, its configuration and its autostart."""

import json
import os
import pwd
import shutil
from pathlib import Path

from workbench.config.machine import gaming_user
from workbench.config.service import gaming_unit_name
from workbench.jsontypes import JsonObject
from workbench.node import packages
from workbench.setup import system
from workbench.setup.system import InstallError, info, step, warn

#: LizardByte's own Cloudsmith apt repository (added 2026-09-05, verified live
#: before this was written) — the same shape already proven for Moonlight-Qt's
#: own Cloudsmith feed. This replaces an earlier direct-`.deb`-download
#: approach pinned to one Ubuntu codename, which 404'd on real hardware: a
#: repo tracks codenames itself, a pinned URL does not.
SUNSHINE_CLOUDSMITH_SETUP = (
    "https://dl.cloudsmith.io/public/lizardbyte/stable/cfg/setup/bash.deb.sh"
)
#: Groups Sunshine's own documentation asks for: `input` for the virtual
#: controller/keyboard it presents to games, `video` for framebuffer access
#: underneath NvFBC, and `render` for the DRM render nodes every encoder
#: except NvFBC reaches for. Added, not assumed — checked against current
#: membership first, same narrow-privilege instinct as the polkit rule's
#: exact match.
#:
#: `render` was missing for a while and cost nothing visible, which is the
#: point worth recording. `/dev/dri/renderD*` is group `render`, not `video`
#: — two different groups on the same directory — so Sunshine could open
#: `card0` and not `renderD128`. Since NvFBC needs only the former, the whole
#: enumeration still "succeeded": VAAPI failed with `Permission denied`,
#: Sunshine logged it under its own "ignore any errors mentioned above"
#: banner, and fell through to a working encoder. A missing group that only
#: removes fallbacks is invisible until the path you were relying on is the
#: one that breaks.
SUNSHINE_GROUPS = ("input", "video", "render")
#: The unit the `sunshine` package actually installs — confirmed on real
#: hardware via `dpkg -L sunshine`. Not `sunshine.service`: LizardByte ships it
#: under its reverse-DNS app id, and a guessed plain name here means
#: `systemctl --user` reports "could not be found" and silently does nothing,
#: which is exactly what happened before this was checked.
SUNSHINE_UNIT_NAME = "app-dev.lizardbyte.app.Sunshine.service"
#: Sunshine ships `WantedBy=graphical-session.target`, which is right on a
#: desktop and unreachable here. A gaming node has no graphical session and
#: never will: its X server is the *system* unit `workbench-x11`, and nobody
#: ever logs in. So `systemctl --user enable` dutifully writes the symlink
#: into `graphical-session.target.wants/`, reports `enabled`, and the unit
#: cannot start at boot — because that target is never activated.
#:
#: This hid behind `enable --now` for as long as it existed. The `--now` half
#: starts Sunshine imperatively during the install, so a node was always
#: streaming by the time anyone checked, and `systemctl --user is-enabled`
#: said `enabled` the whole time. It was only ever the *next reboot* that
#: silently ended Moonlight streaming, with nothing in any log to say why.
#:
#: `default.target` is the one a lingering user manager actually reaches.
HEADLESS_DROPIN = (
    Path(".config/systemd/user") / f"{SUNSHINE_UNIT_NAME}.d" / "10-workbench-headless.conf"
)

#: Two edits, and the second is not cosmetic. Clearing `After=` drops the
#: ordering against targets this machine never reaches. The `ExecStartPre`
#: replaces Sunshine's packaged `sleep 5` with a wait for the X socket itself:
#: on a cold boot `workbench-x11` and this unit start together, and five
#: seconds is a guess about a race rather than an answer to it. Sunshine's own
#: `Restart=on-failure` allows five tries in 500 seconds, so losing that race
#: repeatedly does not mean a late start — it means a node that has given up
#: for good by the time the television is switched on.
HEADLESS_DROPIN_BODY = """\
[Unit]
# Rendered by install.sh. This node has no graphical session and never will:
# X here is the system unit workbench-x11, and nobody logs in.
After=

[Service]
# Wait for the display rather than guessing at it — see the installer.
ExecStartPre=
ExecStartPre=/bin/sh -c 'until [ -S /tmp/.X11-unix/X0 ]; do sleep 1; done'
"""


def _ensure_headless_autostart(account: pwd.struct_passwd) -> bool:
    """Make Sunshine start at boot on a machine with no graphical session.

    `add-wants` rather than an `[Install]` section in the drop-in: systemd
    reads `[Install]` from the unit file proper, and a drop-in carrying one is
    not a reliable way to change what `enable` links. `add-wants` writes the
    one symlink both would have written, and says so out loud.
    """
    target = Path(account.pw_dir) / HEADLESS_DROPIN
    changed = not target.is_file() or target.read_text() != HEADLESS_DROPIN_BODY
    if changed:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(HEADLESS_DROPIN_BODY)
        for path in (target, target.parent, target.parent.parent):
            os.chown(path, account.pw_uid, account.pw_gid)
        info(f"wrote {target}, so Sunshine survives a reboot")
        system.run_as_account(
            ["systemctl", "--user", "daemon-reload"],
            account,
            extra_env={"XDG_RUNTIME_DIR": f"/run/user/{account.pw_uid}"},
        )

    # Idempotent in systemd itself, so it runs every time rather than only
    # when the drop-in changed — the same lesson `enable --now` below records.
    result = system.run_as_account(
        ["systemctl", "--user", "add-wants", "default.target", SUNSHINE_UNIT_NAME],
        account,
        extra_env={"XDG_RUNTIME_DIR": f"/run/user/{account.pw_uid}"},
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        warn(f"could not add {SUNSHINE_UNIT_NAME} to default.target: {detail}")
    return changed


def install_sunshine() -> bool:
    """Put Sunshine on the machine, and give the gaming user what it needs.

    LizardByte's own Cloudsmith apt repository — see `SUNSHINE_CLOUDSMITH_SETUP`'s
    own comment for why this replaced an earlier direct-`.deb`-download.
    """
    if shutil.which("sunshine") is not None:
        info("Sunshine already installed")
    else:
        step("Adding LizardByte's apt repository")
        try:
            system.run(
                ["sh", "-c", f"curl -1sLf {SUNSHINE_CLOUDSMITH_SETUP} | sudo -E bash"],
                stream=True,
            )
        except InstallError as error:
            warn(f"could not add LizardByte's apt repository: {error}")
            return False

        step("Installing Sunshine")
        try:
            result = system.run(
                ["apt-get", "install", "-y", "sunshine"], privileged=True, stream=True
            )
        except InstallError as error:
            warn(f"could not install Sunshine: {error}")
            return False
        if result.returncode != 0:
            warn("could not install Sunshine.")
            return False

    player = gaming_user()
    if not player:
        warn("no gaming user recorded, so Sunshine's groups were not granted.")
        return True

    changed = False
    for group in SUNSHINE_GROUPS:
        if packages.in_group(player, group):
            continue
        system.run(["usermod", "-aG", group, player], privileged=True)
        info(f"added '{player}' to the '{group}' group")
        changed = True

    if changed:
        # Found the hard way: a `usermod` here does nothing for a process
        # that was already running when it ran — including this account's own
        # `systemd --user` manager, if `loginctl enable-linger` started it
        # earlier in this same install. Sunshine inherited the *old* group
        # list and could not open the render surface's devices until this ran.
        system.restart_user_manager(pwd.getpwnam(player))

    return True


#: Sunshine ships with no apps of its own, and Moonlight can only ask for an
#: app that exists — with an empty list there is nothing on the client to
#: select and so nothing that could ever start a stream. `"Desktop"` with no
#: `cmd` is Sunshine's own convention for "stream whatever is already on
#: screen" rather than launching something new, which is exactly this render
#: surface's whole job.
def _sunshine_apps_json() -> JsonObject:
    return {
        "env": {},
        "apps": [
            {
                "name": "Desktop",
                "image-path": "desktop.png",
            }
        ],
    }


#: The prep commands go in `sunshine.conf`, NOT in `apps.json`, and that
#: distinction cost a working-looking switch that had never once fired.
#:
#: `apps.json` grew a top-level `global_prep_cmd` here first, on the strength
#: of documentation describing exactly that. Sunshine parsed the file, listed
#: the app, streamed happily — and silently ignored the key, because this
#: version reads global prep commands from `sunshine.conf` (they are edited on
#: the *Configuration* page of its web UI, not the *Applications* page). The
#: symptom was the worst available one: streaming worked, so nothing looked
#: broken, while every stream left Ollama running and the node still
#: advertising inference on a GPU a game was using.
#:
#: No `elevated` key: that field is Windows-only — Sunshine's own UI adds it
#: only when the platform is Windows — and on Linux the authorisation comes
#: from `install_gaming_rule`'s polkit grant instead.
def _sunshine_prep_commands(unit: str) -> str:
    commands = [{"do": f"systemctl start {unit}", "undo": f"systemctl stop {unit}"}]
    return json.dumps(commands, separators=(",", ":"))


#: Which virtual pad Sunshine gives a client's controller. `switch` makes it a
#: Nintendo Pro Controller - real enough over uhid that the gaming node's own
#: `hid-nintendo` binds to it, and that Steam sees exactly the controller in
#: the person's hands, glyphs and all. Owned here because it was found set to
#: `x360` by hand, which nothing in the repo would ever have noticed.
#:
#: Sunshine maps Moonlight's buttons onto this pad *by label*: Moonlight's A
#: arrives as the Pro Controller's A, which sits on the right. That is why
#: `PRO_CONTROLLER_MAPPING` on a client also follows labels.
SUNSHINE_GAMEPAD = "switch"


def _sunshine_conf_with_prep(existing: str, unit: str) -> str:
    """`sunshine.conf` with the settings this installer owns - the prep
    command and the virtual pad - leaving every other setting alone.

    Rewritten rather than appended blindly, because Sunshine rewrites this
    whole file itself whenever anyone saves from its web UI — so this has to
    be something that converges when run twice, not something that stacks up a
    duplicate key per install.
    """
    owned = {
        "global_prep_cmd": _sunshine_prep_commands(unit),
        "gamepad": SUNSHINE_GAMEPAD,
    }
    kept = [line for line in existing.splitlines() if line.split("=", 1)[0].strip() not in owned]
    while kept and not kept[-1].strip():
        kept.pop()
    kept.extend(f"{key} = {value}" for key, value in owned.items())
    return "\n".join(kept) + "\n"


def converge_sunshine_conf() -> bool:
    """Keep `sunshine.conf`'s owned settings as the repo says. Returns whether it changed.

    From the installer and from every deploy tick. A deploy never restarts
    Sunshine to apply it - that would end whatever is streaming - so a change
    takes effect the next time Sunshine starts.
    """
    player = gaming_user()
    if not player:
        return False
    try:
        account = pwd.getpwnam(player)
    except KeyError:
        return False
    conf = Path(account.pw_dir) / ".config" / "sunshine" / "sunshine.conf"
    existing = conf.read_text() if conf.is_file() else ""
    wanted = _sunshine_conf_with_prep(existing, gaming_unit_name())
    if existing == wanted:
        info("Sunshine's settings already configured")
        return False
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text(wanted)
    os.chown(conf, account.pw_uid, account.pw_gid)
    info(f"wrote {conf}: the gaming switch, and a Pro Controller as the virtual pad")
    return True


def configure_sunshine_prep_command() -> bool:
    """Wire Sunshine into the switch: start it before a stream, stop it after.

    No sudo needed for either command — that is what `install_gaming_rule`'s
    polkit grant already buys the gaming user, which is why `elevated` is
    `False` rather than routing this through a password Sunshine has no way
    to supply.
    """
    player = gaming_user()
    if not player:
        return False
    try:
        account = pwd.getpwnam(player)
    except KeyError:
        warn(f"'{player}' is not a real account; Sunshine was not configured.")
        return False

    config_dir = Path(account.pw_dir) / ".config" / "sunshine"
    config_dir.mkdir(parents=True, exist_ok=True)
    os.chown(config_dir, account.pw_uid, account.pw_gid)

    apps = config_dir / "apps.json"
    rendered = json.dumps(_sunshine_apps_json(), indent=4) + "\n"
    if apps.is_file() and apps.read_text() == rendered:
        info("Sunshine's app list already configured")
    else:
        apps.write_text(rendered)
        os.chown(apps, account.pw_uid, account.pw_gid)
        info(f"wrote {apps}, giving Moonlight something to select")

    converge_sunshine_conf()

    packages.ensure_linger(player)
    _ensure_headless_autostart(account)

    # `enable --now`, not `restart`: a fresh install has never started this
    # unit at all, and `restart` on a unit that was never enabled starts it
    # for this boot only — every reboot would need a person to do this again.
    # `SUNSHINE_UNIT_NAME`, not the plain-looking guess `sunshine.service`:
    # see that constant's own comment for what a wrong name costs silently.
    #
    # Run every time, not only when apps.json above changed — found the hard
    # way that skipping it on an unchanged file leaves Sunshine
    # enabled-but-stopped whenever something *else* in this same install (a
    # group grant's `restart_user_manager`, most likely) stopped it in
    # between. `enable --now` on an already-active unit is a harmless no-op,
    # so there is no idempotency actually being bought by skipping it.
    result = system.run_as_account(
        ["systemctl", "--user", "enable", "--now", SUNSHINE_UNIT_NAME],
        account,
        extra_env={"XDG_RUNTIME_DIR": f"/run/user/{account.pw_uid}"},
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        warn(f"could not enable {SUNSHINE_UNIT_NAME} for '{player}': {detail}")
        return False
    return True
