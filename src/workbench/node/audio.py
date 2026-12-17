"""Sound on a machine without a monitor: PipeWire and a sink that goes nowhere."""

import os
import pwd
from pathlib import Path

from workbench.config.machine import gaming_user
from workbench.node import packages
from workbench.setup import system
from workbench.setup.system import InstallError, info, step, warn

#: A gaming node has no sound card. PipeWire therefore comes up with no sink
#: at all, and Sunshine — which captures a sink's *monitor* — has nothing to
#: record, so every stream is silent.
#:
#: Found the same way as everything else here: the first real stream logged
#: `Couldn't connect to pulseaudio: Access denied` followed by `There will be
#: no audio`, and carried on delivering perfect video. Nothing failed, so
#: nothing said so.
#:
#: `pulseaudio-utils` is for the person diagnosing it rather than for
#: Sunshine: `pactl list short sinks` is the one command that answers "is
#: there anything to capture", and a node without it cannot be asked.
AUDIO_PACKAGES = ("pipewire", "pipewire-pulse", "wireplumber", "pulseaudio-utils")
#: A virtual sink for games to play into and Sunshine to read back. Sunshine
#: makes its own `sink-sunshine-stereo` per stream and restores the previous
#: default afterwards — this is the thing it restores *to*, and without one
#: there is no valid default for it to put back.
NULL_SINK_PATH = Path(".config/pipewire/pipewire.conf.d/10-workbench-null-sink.conf")
NULL_SINK_BODY = """\
# Rendered by install.sh. A gaming node has no sound card, so PipeWire starts
# with no sink and Sunshine has nothing to capture.
context.objects = [
    { factory = adapter
      args = {
          factory.name     = support.null-audio-sink
          node.name        = workbench-stream
          node.description = "Workbench stream"
          media.class      = Audio/Sink
          audio.position   = [ FL FR ]
          monitor.channel-volumes = true
      }
    }
]
"""
#: `pipewire.socket` and `pipewire-pulse.socket` alongside the services: the
#: sockets are what a client actually connects to, and Sunshine speaks the
#: PulseAudio protocol rather than PipeWire's own.
AUDIO_UNITS = (
    "pipewire.socket",
    "pipewire.service",
    "wireplumber.service",
    "pipewire-pulse.socket",
    "pipewire-pulse.service",
)


def install_audio() -> bool:
    """Give the gaming user an audio server, and something in it to capture.

    Depends on `ensure_linger` having run, like Sunshine does: these are
    `--user` units on an account nobody logs into.
    """
    player = gaming_user()
    if not player:
        warn("no gaming user recorded, so no audio was configured.")
        return False
    try:
        account = pwd.getpwnam(player)
    except KeyError:
        warn(f"'{player}' is not a real account; no audio was configured.")
        return False

    missing = [name for name in AUDIO_PACKAGES if not packages.package_installed(name)]
    if missing:
        step(f"Installing {', '.join(missing)}")
        try:
            system.run(["apt-get", "install", "-y", *missing], privileged=True, stream=True)
        except InstallError as error:
            warn(f"could not install the audio stack: {error}")
            return False

    target = Path(account.pw_dir) / NULL_SINK_PATH
    if not target.is_file() or target.read_text() != NULL_SINK_BODY:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(NULL_SINK_BODY)
        for path in (target, target.parent, target.parent.parent):
            os.chown(path, account.pw_uid, account.pw_gid)
        info(f"wrote {target}, so a stream has something to capture")

    packages.ensure_linger(player)
    result = system.run_as_account(
        ["systemctl", "--user", "enable", "--now", *AUDIO_UNITS],
        account,
        extra_env={"XDG_RUNTIME_DIR": f"/run/user/{account.pw_uid}"},
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        warn(f"could not start the audio stack for '{player}': {detail}")
        return False
    return True
