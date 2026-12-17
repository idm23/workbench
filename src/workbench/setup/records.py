"""What an install writes down for later: the machine's role, its hardware and its keys."""

import os
import pwd
from collections.abc import Sequence

from workbench.config.machine import (
    capabilities_marker,
    fan_gpio_marker,
    gaming_user_marker,
    head_marker,
    render_backend_marker,
    role_marker,
    stream_host_marker,
)
from workbench.config.paths import data_dir
from workbench.config.secrets import vapid_private_key
from workbench.setup import system
from workbench.setup.system import ENV_FILE, info, venv_bin, warn


def ensure_data_directory(account: pwd.struct_passwd) -> None:
    """Create `data/`, owned by the account that has to write it.

    This is the same trap as everything else in this file, and it caught me:
    `ensure_data_dir()` is an ordinary in-process mkdir, and this process is
    root — so a fresh install left `data/` owned by root and the service could
    not create its own database inside it. Migrations then failed with
    "unable to open database file", which names neither the directory nor the
    ownership that caused it.

    A directory that already exists with the wrong owner is repaired rather
    than left, because that is precisely the state the bug above produced.

    Ownership is set by numeric uid and gid throughout this file rather than by
    name. `-g <name>` quietly assumes a user-private group, which `useradd
    --system` does give us — but the account is only ours when we created it,
    and a checkout owned by a person on a machine whose primary group is
    something else would fail on a group that does not exist.
    Deliberately not recursive: `repos/` and `worktrees/` are made by the
    service itself and are already right, and recursing into a few gigabytes
    of clones to fix a directory would be a poor trade.

    Parameters
    ----------
    account : pwd.struct_passwd
        The account the deployment runs as.
    """
    target = data_dir()
    if not target.is_dir():
        system.run(
            ["install", "-d", "-o", str(account.pw_uid), "-g", str(account.pw_gid), str(target)],
            privileged=True,
        )
        info(f"created {target}")
        return

    if target.stat().st_uid == account.pw_uid:
        return

    owned = f"{account.pw_uid}:{account.pw_gid}"
    system.run(["chown", owned, str(target)], privileged=True)
    for entry in sorted(target.iterdir()):
        if entry.is_file():
            system.run(["chown", owned, str(entry)], privileged=True)
    info(f"{target} now belongs to {account.pw_name}")


def record_role(name: str, account: pwd.struct_passwd) -> None:
    """Write down what this machine was installed as.

    Read back by `config.machine.role()`, which every later question keys off: which
    units belong here, what a deploy should do, which doctor checks apply. A
    file rather than a unit's environment, because a person running the doctor
    by hand on a node must get the node's answer, and an environment variable
    that only exists inside systemd would give them the head's.

    Owned by the service account like everything else under `data/` — this
    runs as root, and a root-owned marker in a directory the service rewrites
    is the same trap as a root-owned database.

    Parameters
    ----------
    name : str
        The role.
    account : pwd.struct_passwd
        The account the deployment runs as.
    """
    marker = role_marker()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(f"{name}\n", encoding="utf-8")
    os.chown(marker, account.pw_uid, account.pw_gid)
    info(f"this machine is a {name}")


def record_head(url: str, account: pwd.struct_passwd) -> None:
    """Write down which head this node reports to. See `record_role`.

    Parameters
    ----------
    url : str
        The head's address.
    account : pwd.struct_passwd
        The account the deployment runs as.
    """
    marker = head_marker()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(f"{url}\n", encoding="utf-8")
    os.chown(marker, account.pw_uid, account.pw_gid)
    info(f"reporting to the head at {url}")


def record_stream_host(host: str, account: pwd.struct_passwd) -> None:
    """Write down which machine this client streams from. See `record_role`.

    Parameters
    ----------
    host : str
        The machine.
    account : pwd.struct_passwd
        The account the deployment runs as.
    """
    marker = stream_host_marker()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(f"{host}\n", encoding="utf-8")
    os.chown(marker, account.pw_uid, account.pw_gid)
    info(f"streaming from {host}")


def record_fan_gpio(pin: int, account: pwd.struct_passwd) -> None:
    """Write down which GPIO this machine's fan is on. See `record_role`.

    Parameters
    ----------
    pin : int
        The GPIO.
    account : pwd.struct_passwd
        The account the deployment runs as.
    """
    marker = fan_gpio_marker()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(f"{pin}\n", encoding="utf-8")
    os.chown(marker, account.pw_uid, account.pw_gid)
    info(f"fan is on GPIO{pin}")


def record_gaming_user(name: str, account: pwd.struct_passwd) -> None:
    """Write down whose session Sunshine runs in. See `record_role`.

    Owned by the service account like the other markers, and naming a different
    account entirely — that difference is the point of recording it at all.

    Parameters
    ----------
    name : str
        The account.
    account : pwd.struct_passwd
        The account the deployment runs as.
    """
    marker = gaming_user_marker()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(f"{name}\n", encoding="utf-8")
    os.chown(marker, account.pw_uid, account.pw_gid)
    info(f"games here are played by '{name}'")


def record_render_backend(name: str, account: pwd.struct_passwd) -> None:
    """Write down how this gaming node renders a game to capture. See `record_role`.

    Kept alongside `render_backend()` rather than in `render.py`: every other
    "what does this machine say about itself" marker is written here, and a
    reader should not have to remember that this one is the exception.

    Parameters
    ----------
    name : str
        The backend.
    account : pwd.struct_passwd
        The account the deployment runs as.
    """
    marker = render_backend_marker()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(f"{name}\n", encoding="utf-8")
    os.chown(marker, account.pw_uid, account.pw_gid)
    info(f"rendering games via '{name}'")


def record_capabilities(names: Sequence[str], account: pwd.struct_passwd) -> None:
    """Write down what this node was installed to do. See `record_role`.

    The declared list, not the offered one: what this machine is *for* is a
    decision someone made and does not change when a model server stops
    answering. Narrowing it to what is true right now is `install_node`'s job.

    Parameters
    ----------
    names : Sequence[str]
        The capabilities.
    account : pwd.struct_passwd
        The account the deployment runs as.
    """
    marker = capabilities_marker()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(",".join(names) + "\n", encoding="utf-8")
    os.chown(marker, account.pw_uid, account.pw_gid)
    info(f"offering {', '.join(names)}")


#: Generated in the deployment's own virtualenv, because that is where the
#: library lives — this module imports nothing but the standard library, and
#: runs before a virtualenv exists at all.
_VAPID_SCRIPT = """
import base64
from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid01

key = Vapid01()
key.generate_keys()
raw_private = key.private_key.private_numbers().private_value.to_bytes(32, "big")
raw_public = key.public_key.public_bytes(
    serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
)
encode = lambda raw: base64.urlsafe_b64encode(raw).decode().rstrip("=")
print(encode(raw_private))
print(encode(raw_public))
"""


def ensure_notification_keys(account: pwd.struct_passwd) -> None:
    """Give this machine an identity to send push notifications with.

    Unlike the tailnet and the agent's login, nothing here needs a person: a
    VAPID keypair is generated locally and identifies the *sender* to push
    services. So it is automated, which is what the reproducibility rule asks
    of any step that can be.

    Written once and never rotated by a re-install. The public half travels
    into every subscription a browser makes, so regenerating would silently
    orphan every device that had subscribed — they would keep their old key,
    and every push would be rejected.

    Parameters
    ----------
    account : pwd.struct_passwd
        The account the deployment runs as.
    """
    if vapid_private_key() is not None:
        info("push notification keys already configured")
        return

    existing = ""
    if ENV_FILE.is_file():
        existing = ENV_FILE.read_text()
        if "WORKBENCH_VAPID_PRIVATE_KEY" in existing:
            info(f"push notification keys already in {ENV_FILE}")
            return

    generated = system.service_run([str(venv_bin("python")), "-c", _VAPID_SCRIPT])
    lines = [line.strip() for line in generated.stdout.splitlines() if line.strip()]
    if generated.returncode != 0 or len(lines) != 2:
        warn("could not generate push notification keys; notifications stay off.")
        info(f"    {(generated.stderr or '').strip()[:200]}")
        return

    private, public = lines
    ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    addition = (
        "\n# Web Push identity for this machine, generated by the installer.\n"
        "# The public half is handed to every browser that subscribes, so\n"
        "# replacing these silently orphans every device already subscribed.\n"
        f"WORKBENCH_VAPID_PRIVATE_KEY={private}\n"
        f"WORKBENCH_VAPID_PUBLIC_KEY={public}\n"
    )
    ENV_FILE.write_text(existing + addition)
    # Mode and owner match what the file is for: secrets the units read as the
    # service account, and nothing else on the machine needs to.
    ENV_FILE.chmod(0o600)
    os.chown(ENV_FILE, account.pw_uid, account.pw_gid)
    info(f"generated push notification keys into {ENV_FILE}")
