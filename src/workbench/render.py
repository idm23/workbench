"""Give Steam and Sunshine something to render into, on a machine with nothing
plugged into its GPU.

`install_gaming()` gets this far and then has nowhere to put a game: no
desktop environment, no display manager, no monitor. Two real answers exist
for a headless NVIDIA box, and neither can be picked from documentation alone:

- **X11 + a virtual display + NvFBC capture** — the deeper, longer-running
  community precedent specifically for *Sunshine on NVIDIA*, not NVIDIA in
  general. Older stack, better-trodden path for this exact pairing.
- **`gamescope` (a Wayland micro-compositor) + KMS/DRM-lease capture** — newer,
  more Steam-Deck-shaped than server-shaped. NVIDIA's headless-Wayland output
  story has historically been the less-exercised one on that vendor's driver;
  whether that is still true on whatever driver a given node has is a question
  for that node, not for this docstring.

This module exists so that question stays contained. `install()` is the one
call site `install_gaming()` uses; everything about *which* backend and *how*
it works lives behind it, keyed off `config.machine.render_backend()`. Switching a
node from one to the other later is writing `_install_gamescope()` for real
and flipping the marker — not touching `gaming.py`, the doctor, the polkit
rule, or `install_gaming()`'s call site.

`x11-dummy` is the default, for the precedent reason above, and has now run
against real hardware. The one thing that did not survive contact with it was
the *unit shape*, not the display recipe: a first attempt ran the X server as
a `systemd --user` unit for the gaming account, on the theory that Steam and
Sunshine's own privilege narrowing should extend to the display too. It
cannot work, independent of any one machine's configuration — a user unit
always runs as whoever's own systemd instance loaded it, so it can never be
root, and opening a VT is a root-only operation on a machine with no setuid
`Xorg.wrap` (confirmed on this project's own node: `/dev/tty7` is
`crw-------`, zero permission bits for anyone else). `workbench-x11.service`
is a system unit, root, for that reason alone — see its template's own
comment for the rest of the story. Steam and Sunshine stay unprivileged: they
are X clients, not the server, and that split needs nothing this module owns.
"""

import logging
import os
import pwd
import re
import shutil
import subprocess
from pathlib import Path

from workbench.config.machine import GAMESCOPE, gaming_user, render_backend
from workbench.setup import system
from workbench.setup.system import SYSTEMD_DIR, InstallError, info, warn
from workbench.setup.unit_files import render_unit

logger = logging.getLogger(__name__)

#: Where the X11-dummy backend's static configuration lands. Not instance-
#: scoped like the systemd units: a machine plays at most one game at a time
#: regardless of how many Workbench instances happen to be installed on it.
X11_CONF_PATH = Path("/etc/X11/xorg.conf.d/10-workbench-dummy.conf")

X11_UNIT_NAME = "workbench-x11.service"

#: Where needrestart reads extra configuration. See the template for why the
#: render surface needs some: an unattended upgrade otherwise restarts the X
#: server under a running game.
NEEDRESTART_DIR = Path("/etc/needrestart/conf.d")
NEEDRESTART_CONF_PATH = NEEDRESTART_DIR / "50-workbench.conf"

#: Where the first version of this backend put the X server: a *user* unit,
#: before it was found that one cannot run Xorg here (see this module's
#: docstring). The system unit replaced it, but nothing removed it, and on
#: homebox-node-1 it crash-looped beside the real server for a month - 581,193
#: restarts, each one failing to take a display the system unit already owns.
STALE_USER_X11_UNIT = Path("/etc/systemd/user") / X11_UNIT_NAME


def install() -> bool:
    """Set up whatever this node's declared render backend needs.

    Returns whether a render surface now exists. `False` is an ordinary
    answer, not a failure — mirrors `install_inference_server()`'s shape for
    the same reason: the fresh-install-in-a-container CI path has no systemd
    and no gaming user, and the install still has to finish and say why it
    skipped this rather than raise.
    """
    backend = render_backend()
    if backend == GAMESCOPE:
        return _install_gamescope()
    return _install_x11_dummy()


def _ensure_xorg_installed() -> bool:
    """Whether the Xorg server binary is present, installing it if not.

    Not assumed: a minimal Ubuntu Server image has no display server at all,
    unlike the NVIDIA driver itself, which a gaming node already has by the
    time `install_gaming()` runs.
    """
    missing = [
        package
        for binary, package in (("Xorg", "xserver-xorg-core"), ("xset", "x11-xserver-utils"))
        if shutil.which(binary) is None
    ]
    if not missing:
        return True
    info(f"installing {' '.join(missing)}")
    try:
        system.run(["apt-get", "install", "-y", *missing], privileged=True, stream=True)
    except InstallError as error:
        warn(f"could not install {' '.join(missing)}: {error}")
        return False
    return True


def _write_xorg_conf() -> bool:
    """Render the X server's configuration. Returns whether it changed."""
    rendered = render_unit("xorg-dummy.conf.template")
    if X11_CONF_PATH.is_file() and X11_CONF_PATH.read_text() == rendered:
        info("Xorg configuration already up to date")
        return False
    X11_CONF_PATH.parent.mkdir(parents=True, exist_ok=True)
    system.write_privileged(X11_CONF_PATH, rendered, staged_as="xorg-dummy.conf.staged")
    info(f"wrote {X11_CONF_PATH}")
    return True


def _write_needrestart_conf() -> bool:
    """Keep needrestart from restarting the X server. Returns whether it changed.

    Skipped on a machine without needrestart: there is nothing to configure,
    and a deploy tick after it is installed converges this anyway.
    """
    if not NEEDRESTART_DIR.is_dir():
        return False
    rendered = render_unit("needrestart-workbench.conf.template")
    if NEEDRESTART_CONF_PATH.is_file() and NEEDRESTART_CONF_PATH.read_text() == rendered:
        return False
    system.write_privileged(
        NEEDRESTART_CONF_PATH, rendered, staged_as="needrestart-workbench.staged"
    )
    info(f"wrote {NEEDRESTART_CONF_PATH}, so an upgrade never restarts the render surface")
    return True


#: The display every client of the render surface is pointed at. See
#: `_write_display_environment`, which hands the same answer to the gaming
#: account's own services.
DISPLAY = ":0"

#: What stops a running server blanking, for a server that started before its
#: configuration said so. The configuration is what holds across a restart;
#: this is what makes it true now, without one.
XSET_NEVER_BLANK = ("xset", "s", "off", "s", "noblank", "-dpms")


def _xset(*args: str) -> subprocess.CompletedProcess[str] | None:
    """Run `xset` against the render surface, or None if it cannot be run."""
    if shutil.which("xset") is None:
        return None
    try:
        return subprocess.run(
            list(args),
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
            env={**os.environ, "DISPLAY": DISPLAY},
        )
    except OSError, subprocess.TimeoutExpired:
        return None


def stop_blanking() -> bool:
    """Tell the running X server never to blank. Returns whether it answered.

    Applied live rather than by restarting the server, because a restart ends
    every client of it - Steam, Sunshine's capture, whatever is on screen - and
    a deploy tick doing that unannounced would be the worst thing it could do
    on a node somebody is playing on.
    """
    result = _xset(*XSET_NEVER_BLANK)
    return result is not None and result.returncode == 0


def display_blanks() -> bool | None:
    """Whether the render surface will go black on its own, for the doctor.

    Asks the server rather than reading the configuration, because the two
    differ for as long as a server that predates the configuration is running
    - which is exactly the case that sent a node black. `None` when the server
    cannot be asked at all.
    """
    result = _xset("xset", "q")
    if result is None or result.returncode != 0:
        return None
    timeout = re.search(r"timeout:\s+(\d+)", result.stdout)
    saver_on = timeout is not None and timeout.group(1) != "0"
    return saver_on or "DPMS is Enabled" in result.stdout


#: A window manager, for one reason: focus. With none, X gives keyboard focus
#: to whatever had it and never moves it, so a game that opens over Big Picture
#: is drawn on top and gets no input - Steam routes the controller to the
#: focused window, and that stayed one of Steam's own. Found with Slay the
#: Spire 2 on screen and a controller that moved nothing.
#:
#: Matchbox because it is made for exactly this screen: every window
#: fullscreen, no title bars, and the newest one focused. A desktop window
#: manager would decorate windows nobody can drag on a television.
WINDOW_MANAGER_PACKAGE = "matchbox-window-manager"
WINDOW_MANAGER_BINARY = Path("/usr/bin/matchbox-window-manager")
WINDOW_MANAGER_UNIT_NAME = "workbench-wm.service"

WINDOW_MANAGER_UNIT = f"""\
# Rendered by install.sh — do not edit; re-run the installer instead.
[Unit]
Description=Workbench: a window manager, so a game that opens gets the controller

[Service]
Type=simple
# DISPLAY comes from environment.d, written by the render backend.
ExecStart={WINDOW_MANAGER_BINARY} -use_titlebar no
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
"""


def converge_window_manager() -> bool:
    """Install the window manager and keep it running for the gaming account.

    Returns whether its unit changed. Safe on every deploy tick, mid-game: a
    window manager started on a running display adopts the windows already
    there, and nothing here restarts the X server or Steam. A changed unit is
    restarted, which re-adopts them the same way.
    """
    player = gaming_user()
    if not player or not system.systemd_is_running():
        return False
    if not WINDOW_MANAGER_BINARY.exists():
        info(f"installing {WINDOW_MANAGER_PACKAGE}")
        try:
            system.run(
                ["apt-get", "install", "-y", "--no-install-recommends", WINDOW_MANAGER_PACKAGE],
                privileged=True,
                stream=True,
            )
        except InstallError as error:
            warn(f"could not install {WINDOW_MANAGER_PACKAGE}: {error}")
            return False

    account = pwd.getpwnam(player)
    target = Path(account.pw_dir) / ".config/systemd/user" / WINDOW_MANAGER_UNIT_NAME
    changed = not target.is_file() or target.read_text() != WINDOW_MANAGER_UNIT
    if changed:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(WINDOW_MANAGER_UNIT)
        os.chown(target, account.pw_uid, account.pw_gid)
        info(f"wrote {target}")

    env = {"XDG_RUNTIME_DIR": f"/run/user/{account.pw_uid}"}
    system.run_as_account(["systemctl", "--user", "daemon-reload"], account, extra_env=env)
    result = system.run_as_account(
        ["systemctl", "--user", "enable", "--now", WINDOW_MANAGER_UNIT_NAME], account, extra_env=env
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        warn(f"could not start {WINDOW_MANAGER_UNIT_NAME} for '{player}': {detail}")
    elif changed:
        system.run_as_account(
            ["systemctl", "--user", "try-restart", WINDOW_MANAGER_UNIT_NAME],
            account,
            extra_env=env,
        )
    return changed


def remove_stale_user_x11_unit() -> bool:
    """Stop and delete the user-level X unit an early install left behind.

    Returns whether there was one. Disabled as the gaming account first, so its
    restart loop ends and the `default.target.wants` link in that account's
    home goes with it; the file itself is root's.
    """
    if not STALE_USER_X11_UNIT.is_file() or not system.systemd_is_running():
        return False
    player = gaming_user()
    account = pwd.getpwnam(player) if player else None
    if account:
        env = {"XDG_RUNTIME_DIR": f"/run/user/{account.pw_uid}"}
        result = system.run_as_account(
            ["systemctl", "--user", "disable", "--now", X11_UNIT_NAME], account, extra_env=env
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            warn(f"could not stop the old user-level {X11_UNIT_NAME} for '{player}': {detail}")
    try:
        system.run(["rm", "-f", str(STALE_USER_X11_UNIT)], privileged=True)
    except InstallError as error:
        warn(f"could not remove {STALE_USER_X11_UNIT}: {error}")
        return False
    if account:
        system.run_as_account(
            ["systemctl", "--user", "daemon-reload"],
            account,
            extra_env={"XDG_RUNTIME_DIR": f"/run/user/{account.pw_uid}"},
        )
    info(f"removed {STALE_USER_X11_UNIT}, the user-level X server this backend no longer uses")
    return True


def converge() -> None:
    """Keep a gaming node's render surface as the repo says, from a deploy tick.

    Only the part that can change without ending a session: the configuration
    files (the server's own, and needrestart's promise to leave it alone), and
    the running server's blanking. The unit and the server itself
    are the installer's, because restarting them ends every game on screen.
    Applied on every tick rather than only when the file changed, so a server
    that blanked for any reason - an earlier start, somebody's `xset` - comes
    back on its own.
    """
    if render_backend() == GAMESCOPE or not system.systemd_is_running():
        return
    remove_stale_user_x11_unit()
    _write_xorg_conf()
    _write_needrestart_conf()
    if render_session_is_up():
        stop_blanking()
        converge_window_manager()


def _write_x11_unit() -> bool:
    """Render the system unit that runs the X server. Returns whether it changed."""
    rendered = render_unit("workbench-x11.service.template")
    target = SYSTEMD_DIR / X11_UNIT_NAME
    if target.is_file() and target.read_text() == rendered:
        info(f"{X11_UNIT_NAME} already up to date")
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    system.write_privileged(target, rendered, staged_as=f"{X11_UNIT_NAME}.staged")
    info(f"wrote {target}")
    return True


def _enable_system_unit() -> bool:
    """Start the render surface, root, no different from any other system unit.

    No per-account impersonation needed — see this module's own docstring for
    why that was tried first and does not apply here.
    """
    try:
        system.run(["systemctl", "enable", "--now", X11_UNIT_NAME], privileged=True)
    except InstallError as error:
        warn(f"could not enable {X11_UNIT_NAME}: {error}")
        return False
    info(f"{X11_UNIT_NAME} enabled")
    return True


#: Where a client running as the gaming account learns which display this
#: backend put its render surface on. `environment.d` rather than
#: `systemctl --user set-environment`: the latter is runtime-only and does not
#: survive a restart of the account's user manager, let alone a reboot — found
#: by using it directly, then losing it the moment something else needed that
#: manager restarted anyway.
DISPLAY_ENV_PATH = Path(".config/environment.d/10-workbench-display.conf")


def _write_display_environment(account: pwd.struct_passwd) -> bool:
    """Give every `systemd --user` service this account runs a `DISPLAY` to
    find, without each one having to know the render backend's convention
    itself. Returns whether it changed."""
    target = Path(account.pw_dir) / DISPLAY_ENV_PATH
    rendered = "DISPLAY=:0\n"
    if target.is_file() and target.read_text() == rendered:
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(rendered)
    os.chown(target.parent, account.pw_uid, account.pw_gid)
    os.chown(target, account.pw_uid, account.pw_gid)
    info(f"wrote {target}")
    return True


def _install_x11_dummy() -> bool:
    if not system.systemd_is_running():
        warn("no systemd here, so no render surface was installed.")
        info("A real gaming node would get an X server standing in for a monitor.")
        return False

    if not _ensure_xorg_installed():
        warn("could not install xserver-xorg-core; no render surface was installed.")
        return False

    remove_stale_user_x11_unit()
    _write_xorg_conf()
    _write_needrestart_conf()
    changed = _write_x11_unit()
    if changed:
        system.run(["systemctl", "daemon-reload"], privileged=True)

    started = _enable_system_unit()
    if started:
        stop_blanking()

    # Nothing about the server itself needs the gaming account — but anything
    # that connects to it as a client (Sunshine, today) does, and nothing sets
    # DISPLAY for that account's own systemd --user manager on its own.
    player = gaming_user()
    if player:
        account = pwd.getpwnam(player)
        if _write_display_environment(account):
            system.restart_user_manager(account)
        if started:
            converge_window_manager()

    return started


def _install_gamescope() -> bool:
    """The Wayland alternative, not yet built.

    Named and stubbed so the dispatch point and the doctor check already have
    the right shape to grow into if `x11-dummy` proves unreliable on some
    node's card — see this module's own docstring for why it is the fallback
    rather than the default.
    """
    warn("the gamescope render backend is not implemented yet.")
    info("Set WORKBENCH_RENDER_BACKEND=x11-dummy, or re-run without --capabilities=gaming.")
    return False


def render_session_is_up() -> bool | None:
    """Whether a render surface is actually running right now, for the doctor.

    A real probe now that `workbench-x11.service` is a system unit: `systemctl
    is-active` needs no per-account impersonation, unlike the `systemd --user`
    shape this was first tried against. `None` only when there is nobody
    playing at all, or nothing installed to ask about (`gamescope`, still
    unimplemented) — a question this doctor check should not even be asking
    yet, rather than a probe that failed.
    """
    if not gaming_user():
        return None
    if render_backend() == GAMESCOPE:
        # Nothing to probe: the backend itself is not implemented yet.
        return False
    # subprocess directly, not install.run(): `systemctl is-active` returns
    # nonzero for every state that is not "active", by design, and run()
    # would turn that ordinary "no" into a raised InstallError.
    probe = subprocess.run(
        ["systemctl", "is-active", X11_UNIT_NAME], capture_output=True, text=True, check=False
    )
    return probe.stdout.strip() == "active"
