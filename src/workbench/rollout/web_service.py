"""The web service and the units around it: whether what runs is what is checked out."""

import logging

# The setup modules are imported as modules, not by name: their functions are
# reached through the module at call time so that a test patching
# `workbench.setup.system.x` is actually patching what this calls. With names
# bound at import it would not be, and the first thing to notice would be a
# unit test shelling out to sudo.
from workbench.config.machine import is_node
from workbench.config.service import service_name
from workbench.rollout import commands
from workbench.rollout.commands import (
    RESTART_TIMEOUT_SECONDS,
    DeployFailed,
    fail_step,
    read_marker,
    write_marker,
)
from workbench.rollout.sessions import (
    converge_project_sessions,
    converge_remote_control_enabled,
    revive_failed_remote_control,
)
from workbench.setup import account, grants, records, service, system, unit_files

logger = logging.getLogger(__name__)


#: The revision the running service was last started into. Not the checkout's
#: revision, which is what the *files* say — this is what the process is.
SERVING_MARKER = "serving-revision"


def service_is_stale() -> bool:
    """Whether the running service is older than the code on disk.

    The third step found conditioned on "something changed this tick", and the
    one with the worst symptom. A deploy that pulled a commit and then failed
    before the restart leaves new code and new units on disk with an old
    process still serving — and since the checkout has already advanced, every
    later tick is AlreadyCurrent and never restarts it. Production sat like
    that until somebody looked.

    Read from a marker rather than from the app's own /healthz revision.
    That value is cached for the life of the process at its first request, so a
    service that started but had not yet answered anything when a pull landed
    would report the *new* revision while running the old code — leaving
    exactly the stuck state this exists to clear.

    A machine that has never recorded one is *not* treated as stale, and that
    is a deliberate trade rather than an oversight. Treating it as stale would
    mean a machine where the marker cannot be written — a full disk, a
    permission the relocation missed — restarts the service every five minutes
    forever, which is a worse failure than the one this fixes. The absent case
    is instead seeded on the next idle tick, where the service is current by
    definition because nothing was pulled.

    Returns
    -------
    bool
        Whether it is.
    """
    serving = read_marker(SERVING_MARKER)
    if serving is None:
        return False
    return serving != commands.current_revision()


def converge_service() -> DeployFailed | None:
    """Make the running service match the code on disk, and record that it does.

    Seeding matters as much as restarting. The marker only distinguishes stale
    from current once it exists, and the deploy that would have created it is
    exactly the one that crashed — so an idle tick writes it while nothing is
    in doubt, and a later failed deploy then has an old revision to disagree
    with.
    """
    if service_is_stale():
        logger.info("The running service is older than the checkout")
        return restart_service()

    if read_marker(SERVING_MARKER) is None:
        record_serving(commands.current_revision())

    return None


def record_serving(revision: str) -> None:
    """Write down the revision that is being served.

    Parameters
    ----------
    revision : str
        The commit.
    """
    write_marker(SERVING_MARKER, revision)


def restart_service() -> DeployFailed | None:
    """Restart, and wait until it answers. Records what it is now serving."""
    restarted = commands.run_step(
        ["systemctl", "restart", service_name()],
        as_owner=False,
        timeout=RESTART_TIMEOUT_SECONDS,
    )
    if restarted.returncode != 0:
        return fail_step("restarting the service", restarted)

    # Without this a deploy that installs code which dies on startup reports
    # success into the journal while Restart=always thrashes, and the first
    # sign of trouble is the app being unreachable from a phone.
    unhealthy = service.health_check()
    if unhealthy is not None:
        return DeployFailed("waiting for the service to come back", unhealthy)

    # After the health check, not before: what is recorded is a revision that
    # actually came up and answered, not one that was merely started.
    record_serving(commands.current_revision())
    return None


def refresh_units() -> DeployFailed | None:
    """Reinstall the systemd units and the polkit rule, if either changed.

    Without this, a change to the unit — a new `ReadWritePaths` entry, say —
    would sit in the repository and never reach systemd, and the failure would
    show up much later as a permission error inside an agent run.

    The polkit rule is here for exactly that reason, and it was missed the
    first time: an install by hand wrote it, but a deploy did not, so a machine
    updated automatically would grow the ability to *ask* systemd to start a
    run unit without the authorisation to have it granted. Every run would fail
    with access denied, and the fix would have been a manual `install.sh` — the
    kind of remembered step this whole file exists to abolish.

    Safe to run as root, and now load-bearing rather than incidental:
    `install.service_user()` reads the *checkout's owner*, which after the move
    to /srv is the dedicated service account. Reading the effective uid here
    would re-render every unit with `User=root` on the first automatic deploy
    and hand an agent a root shell.
    """
    if not system.systemd_is_running():
        return None

    try:
        changed = unit_files.install_units()
        grants.install_polkit_rule()
    except Exception as error:
        # The setup modules signal failure by raising, so this is the boundary where
        # that becomes a result again. Broad on purpose: a deploy must report
        # every failure into the journal rather than exit on a traceback.
        return DeployFailed("installing systemd units", str(error))

    if is_node():
        try:
            grants.install_node_rule()
            unit_files.converge_node_control(changed)
        except Exception as error:
            # The buttons on the head are a convenience; a node that cannot
            # offer them is still updated and still does its job.
            logger.warning("Could not converge the node's control listener: %s", error)

    if not is_node():
        # Node-only units (the gaming switch) are reinstalled above like any
        # other; this is the one that also wants restarting on its own change
        # rather than left for the next crash — see the function for why that
        # is not simply folded into `restart_service`.
        unit_files.converge_remote_control_unit(changed)
        try:
            # Before enabling: a unit whose WorkingDirectory is missing fails
            # at NAMESPACE, every two seconds, forever.
            account.ensure_remote_control_workspace(system.service_passwd())
            converge_remote_control_enabled()
            revive_failed_remote_control()
        except Exception as error:
            logger.warning("Could not enable the remote-control session: %s", error)
        try:
            converge_project_sessions()
        except Exception as error:
            logger.warning("Could not converge the projects' sessions: %s", error)

    converge_notification_keys()
    return None


def converge_notification_keys() -> None:
    """Generate the push keypair on a machine updated by the timer.

    The third thing to arrive by deploy that the installer alone used to
    create, after the units and the polkit rule — and it failed the same way
    both of those did. Push notifications reached production, the unit was
    re-rendered to read `/etc/workbench/env`, and the page still said there
    were no keys, because only `install.sh` wrote them and nobody had a reason
    to run it.

    Idempotent and non-rotating: it writes only when there is nothing there,
    because the public half lives inside every subscription a browser has
    already made.

    Never fails a deploy. A machine without push keys sends no notifications
    and is otherwise completely fine, which is not worth leaving a checkout
    half-deployed over.
    """
    try:
        records.ensure_notification_keys(commands.repo_owner())
    except Exception as error:
        logger.warning("Could not generate push notification keys: %s", error)
