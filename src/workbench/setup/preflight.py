"""What has to be true before an install starts: how it was invoked, as whom and on what."""

import os
import pwd
import shutil
import sys
from pathlib import Path

from workbench.config.paths import repo_root
from workbench.config.service import service_account
from workbench.setup.system import InstallError, info, warn


def check_invocation() -> None:
    """Refuse the one way of running this that cannot work.

    Running the installer *as* the service account fails halfway through: that
    account deliberately has no sudo, so it would create the deployment and
    then be unable to write a single unit — leaving a machine in a state that
    is harder to reason about than either end.

    Note what is no longer refused. `sudo ./install.sh` used to be, on the
    grounds that it left a root-owned virtualenv and a service running as root.
    Both are now handled properly rather than avoided: the venv is built by
    `service_run` as the account that will own it, and `User=` comes from the
    checkout's owner rather than from whoever is running this. Root is the
    normal path here, because creating an account requires it.
    """
    try:
        running = pwd.getpwuid(os.geteuid()).pw_name
    except KeyError:  # a uid with no passwd entry; nothing to compare against
        return

    if running == service_account():
        raise InstallError(
            f"Do not run this as '{service_account()}'.\n"
            "       That account has no sudo on purpose, so the install would stop\n"
            "       partway through with some units written and others not.\n"
            "       Run it as yourself:  ./install.sh"
        )


def become_root(entry: str) -> None:
    """Re-exec under sudo, because everything from here needs it.

    Creating an account, writing under /srv, and chowning a tree to another
    user are all root's work, and asking once up front is better than a dozen
    separate `sudo` calls whose password prompts are invisible behind captured
    output — which reads as a hang rather than a prompt.

    `env` sits in front of the command deliberately. sudo scrubs PYTHONPATH
    from the environment it passes on, and this installer is running out of
    `src/` with nothing installed, so losing it would leave the re-exec unable
    to import itself.

    Parameters
    ----------
    entry : str
        The script to run again as root.
    """
    if os.geteuid() == 0:
        return

    if shutil.which("sudo") is None:
        raise InstallError("this install needs root, and sudo is not installed")

    forwarded = [
        f"{name}={value}" for name, value in os.environ.items() if name.startswith("WORKBENCH_")
    ]
    forwarded.append(f"PYTHONPATH={os.environ.get('PYTHONPATH', '')}")
    # Resolved before escalating: sudo resets PATH to secure_path, and uv lives
    # in the invoking user's home rather than anywhere on root's.
    forwarded.append(f"WORKBENCH_UV={shutil.which('uv') or ''}")

    info("escalating with sudo for the rest of the install")
    # `entry` rather than a fixed module: the role is which installer is
    # running, so re-exec the one that is running rather than trusting a flag
    # to survive sudo's environment scrubbing.
    argv = ["sudo", "env", *forwarded, sys.executable, "-m", entry, *sys.argv[1:]]
    os.execvp("sudo", argv)


def os_release() -> dict[str, str]:
    """What `/etc/os-release` says, or nothing if it is not there."""
    path = Path("/etc/os-release")
    if not path.is_file():
        return {}
    fields = {}
    for line in path.read_text().splitlines():
        key, separator, value = line.partition("=")
        if separator:
            fields[key] = value.strip().strip('"')
    return fields


def check_prerequisites() -> None:
    """Check that this machine has what an install needs, and say what it is.

    Raises
    ------
    InstallError
        If a tool is missing.
    """
    fields = os_release()
    if fields:
        info(f"OS: {fields.get('PRETTY_NAME', 'unknown')}")
        if fields.get("ID") != "ubuntu":
            warn("built and tested on Ubuntu; other distributions are untried")

    for tool in ("curl", "git"):
        if shutil.which(tool) is None:
            raise InstallError(f"'{tool}' is required but not installed.")
    info("curl and git present")

    check_not_under_private_tmp()


#: Directories systemd replaces with a private namespace under PrivateTmp=yes.
PRIVATE_TMP_ROOTS = (Path("/tmp"), Path("/var/tmp"))


def check_not_under_private_tmp() -> None:
    """Refuse to install from a checkout the service could never see.

    The unit sets PrivateTmp=yes, which gives it its own /tmp and /var/tmp. A
    checkout under either is simply absent from inside the service, so systemd
    fails to start it — reporting only that "the control process exited with
    error code", with an empty journal because the process never got far enough
    to log anything. Diagnosing that from scratch is genuinely unpleasant, and
    it is entirely avoidable here.
    """
    root = repo_root()
    for private in PRIVATE_TMP_ROOTS:
        if root == private or private in root.parents:
            raise InstallError(
                f"the checkout is under {private}, which the service cannot see.\n"
                f"       The unit runs with PrivateTmp=yes, so {private} inside the\n"
                "       service is a private, empty directory — systemd would fail to\n"
                "       start it with no useful message. Clone somewhere under your\n"
                "       home directory instead."
            )
