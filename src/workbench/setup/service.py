"""Starting the service: its migrations, its health, its tailnet and what is left to a person."""

import shutil
import subprocess
import time
import urllib.error
import urllib.request

from workbench import tailnet
from workbench.config.service import host, port, remote_control_unit_name, service_name
from workbench.setup import grants, system, unit_files
from workbench.setup.system import (
    InstallError,
    info,
    service_run_or_fail,
    service_user,
    venv_bin,
    warn,
)
from workbench.setup.unit_files import enable_deploy_timer

HEALTH_TIMEOUT_SECONDS = 20.0


def apply_migrations() -> None:
    """Bring the database to head, as the account that owns it.

    Through the virtualenv's alembic rather than its Python API, which is the
    same shape the deployer already uses. Two reasons, and only one of them is
    tidiness. This module cannot import alembic at all any more — it runs
    before a virtualenv exists. And running the upgrade in-process would run it
    as root, leaving a root-owned database and, worse, root-owned `-wal` and
    `-shm` files beside it: the service would start, read happily, and fail on
    the first write.
    """
    service_run_or_fail([str(venv_bin("alembic")), "upgrade", "head"], "applying migrations")


def install_service() -> None:
    """The head's units: the app, the run template's authorisation, the timer."""
    unit_files.install_units()
    grants.install_polkit_rule()

    system.run(["systemctl", "enable", "--quiet", service_name()], privileged=True)
    system.run(["systemctl", "restart", service_name()], privileged=True)
    info(f"service enabled and started as user '{service_user()}'")

    # Enabled and started unconditionally, same as the app above — the whole
    # point is that this is already running rather than something started by
    # hand. On a fresh install, with no named login yet, it starts and sits at
    # the CLI's own first-run setup screen: `active`, and not yet useful,
    # which is exactly the gap the doctor's remote-control check exists to
    # catch rather than something worth delaying the enable over.
    remote_control_service = f"{remote_control_unit_name()}.service"
    system.run(["systemctl", "enable", "--quiet", remote_control_service], privileged=True)
    system.run(["systemctl", "restart", remote_control_service], privileged=True)
    info("remote-control session enabled and started")

    enable_deploy_timer()


def health_check(timeout: float = HEALTH_TIMEOUT_SECONDS) -> str | None:
    """Wait for the service to answer. Returns an error message, or None.

    A result rather than an exception because the deployer calls this too, and
    that module reports failures into the journal instead of raising. The
    installer turns None-or-message back into its own error below.

    Parameters
    ----------
    timeout : float, default HEALTH_TIMEOUT_SECONDS
        How long to wait, in seconds.

    Returns
    -------
    str | None
        What went wrong, or `None`.
    """
    url = f"http://{host()}:{port()}/healthz"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            # urllib rather than httpx: this module has to stay importable
            # before any virtualenv exists. One GET against localhost is not
            # what httpx is for anyway.
            with urllib.request.urlopen(url, timeout=2.0) as answer:
                if answer.status == 200:
                    return None
        except urllib.error.URLError, OSError:
            pass
        time.sleep(0.5)

    return (
        f"the service did not answer {url} within {timeout:.0f}s.\n"
        f"       Check:  journalctl -u {service_name()} -n 50 --no-pager"
    )


def wait_for_health() -> None:
    """Wait for the service to answer.

    Raises
    ------
    InstallError
        If it does not.
    """
    error = health_check()
    if error is not None:
        raise InstallError(error)
    info("healthy")


def ensure_tailnet() -> None:
    """Put this machine on the home tailnet, with Tailscale SSH, if it can be.

    Three outcomes, and only one of them does anything a person did not ask for:

    - **Already joined**: Tailscale SSH is switched on (idempotent) and nothing
      else is touched. A joined machine is never re-authenticated by an install,
      however it was joined, because re-authenticating over a session that rides
      the tailnet is how an install cuts off its own terminal.
    - **Handed a key**: Tailscale is installed if missing, and the machine joins
      tagged, which also means its key never expires.
    - **Neither**: nothing. The doctor names the login command, as before.

    Never fails the install. A machine off the tailnet still installs perfectly,
    and is reachable on the LAN in the meantime.
    """
    key = tailnet.auth_key()
    status = tailnet.read_status()

    if isinstance(status, str) and shutil.which("tailscale") is None:
        if key is None:
            info("tailscale is not installed; joining the tailnet is left to a person.")
            return
        info("installing Tailscale")
        # Streamed: a package repository being added and a download behind a
        # captured pipe look exactly like a hang. Runs as root (`become_root`).
        installed = subprocess.run(
            ["sh", "-c", f"curl -fsSL {tailnet.TAILSCALE_INSTALLER} | sh"], check=False
        )
        if installed.returncode != 0:
            warn("Tailscale did not install, so this machine was not joined to the tailnet.")
            return
        status = tailnet.read_status()

    if not isinstance(status, str) and status.running:
        where = f" '{status.tailnet}'" if status.tailnet else ""
        info(f"already on the tailnet{where} as {status.hostname}")
        ssh = subprocess.run(
            ["tailscale", "set", "--ssh"], capture_output=True, text=True, check=False
        )
        if ssh.returncode != 0:
            warn(f"could not switch on Tailscale SSH: {(ssh.stderr or ssh.stdout).strip()}")
        return

    if key is None:
        info("not on a tailnet. Re-run with --tailscale-auth-key to join unattended;")
        info("the doctor below names the browser login otherwise.")
        return

    if not system.systemd_is_running():
        warn("no systemd here, so tailscaled is not running and the key was not spent.")
        return

    outcome = tailnet.join(key)
    if isinstance(outcome, tailnet.NotJoined):
        warn(outcome.reason)
        return
    info(f"joined '{outcome.status.tailnet}' as {outcome.status.hostname}, tagged {tailnet.tag()}")


def report_outstanding() -> bool:
    """Say what a person still has to do by hand, and whether anything failed.

    Delegates to `python -m workbench.doctor`, which is also the command it
    tells people to re-run — so what the install says and what they can check
    later are the same thing, not two lists that drift.

    The reproducibility rule does not say every step can be automated — it says
    no step may be undiscoverable. Two here genuinely cannot be: joining a
    tailnet and minting the agent's credential both need a browser login
    against an account no installer can know about.

    So this is the bargain's other half. An install that finishes with work
    outstanding says so, in the terminal, with the exact commands — rather than
    leaving it to be discovered days later by a run that fails at
    authentication with nothing anywhere explaining why. Which is what
    happened, and is why this function exists.
    """
    # Run as a subprocess rather than imported, for two reasons that happen to
    # have one answer. This module has no virtualenv to import a backend from —
    # it runs before one exists. And the question is "can *the service account*
    # authenticate", which is only honestly answered by asking as that account,
    # since the credential is found through its home directory.
    #
    # Streamed, so the doctor's own output is the installer's output. There is
    # no second rendering of these findings to drift from the first.
    result = system.service_run([str(venv_bin("python")), "-m", "workbench.doctor"], stream=True)
    return result.returncode == 0
