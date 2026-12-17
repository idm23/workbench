"""Rebuilding and restarting after the checkout moved, with the database to fall back on."""

import logging
import sqlite3
from contextlib import closing

from workbench.config.machine import is_node
from workbench.config.paths import database_path, ensure_data_dir, restore_from
from workbench.rollout import commands, node_state, web_service
from workbench.rollout.commands import (
    GIT_TIMEOUT_SECONDS,
    SYNC_TIMEOUT_SECONDS,
    DeployFailed,
    alembic,
    fail_step,
)

logger = logging.getLogger(__name__)


def restore_snapshot() -> DeployFailed | None:
    """Copy another instance's database over this one, before migrating.

    Only staging does this, and only because it is the point: migrating a copy
    of production is the one test that catches a revision which passes against
    an empty database and fails against real rows.

    Uses sqlite3's own backup API rather than copying the file. The source is a
    live database in WAL mode, where the committed state is split between the
    file and its write-ahead log — a plain copy can capture a torn version of
    it. This also needs no `sqlite3` binary, which neither machine has.
    """
    source = restore_from()
    if source is None:
        return None

    if not source.is_file():
        return DeployFailed(
            "restoring the database snapshot",
            f"{source} does not exist, so there is nothing to restore from",
        )

    target = database_path()
    if source == target:
        # Refusing rather than clobbering: this would be production restoring
        # over itself, which is only ever a misconfiguration.
        return DeployFailed(
            "restoring the database snapshot",
            f"WORKBENCH_RESTORE_FROM points at this instance's own database ({target})",
        )

    ensure_data_dir()
    logger.info("Restoring a snapshot of %s over %s", source, target)
    try:
        # closing(), not the connection's own context manager: that one commits
        # and never closes, which leaks both handles on every staging deploy.
        with (
            closing(sqlite3.connect(source)) as origin,
            closing(sqlite3.connect(target)) as replica,
        ):
            origin.backup(replica)
    except sqlite3.Error as error:
        return DeployFailed("restoring the database snapshot", str(error))

    return None


def rebuild_and_restart() -> DeployFailed | None:
    """Bring the installed service in line with the checkout as it now stands.

    Only reached once the checkout has actually moved, so it is never paying
    for a sync and a restart on the overwhelmingly common no-op tick.
    """
    commands.uv = commands.uv()
    if commands.uv is None:
        return DeployFailed(
            "syncing dependencies", "uv is not installed for the account that owns the checkout"
        )
    synced = commands.run_step(
        [commands.uv, "sync", "--frozen", "--no-dev"],
        as_owner=True,
        timeout=SYNC_TIMEOUT_SECONDS,
    )
    if synced.returncode != 0:
        return fail_step("syncing dependencies", synced)

    # Preflight before anything irreversible. Importing the app in a throwaway
    # process catches syntax errors, bad imports, and a missing dependency
    # while the running service is still untouched — most crash-on-boot
    # failures never get as far as the restart.
    preflight = commands.run_step(
        [str(commands.python()), "-c", "import workbench.app"],
        as_owner=True,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    if preflight.returncode != 0:
        return fail_step("importing the new code", preflight)

    if is_node():
        # A node holds no database and serves no app, so everything between
        # here and the restart is about something that is not on this machine.
        # Its units still have to converge — that is how a change to the
        # deployer or to the drop-in reaches a node at all.
        unit_error = web_service.refresh_units()
        if unit_error is not None:
            return unit_error
        return node_state.converge_node()

    restore_error = restore_snapshot()
    if restore_error is not None:
        return restore_error

    # Migrations before the restart, and a failure here stops the deploy. The
    # service is still running the previous code from memory, which matches the
    # database it has; restarting into new code against an unmigrated schema
    # would turn a failed deploy into an outage.
    migrated = commands.run_step(
        [str(alembic()), "upgrade", "head"],
        as_owner=True,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    if migrated.returncode != 0:
        return fail_step("applying migrations", migrated)

    # Models and migrations agreeing is checked here rather than trusted from
    # CI: a merge that skipped a revision would otherwise only surface as
    # confusing runtime errors after the restart.
    drift = commands.run_step([str(alembic()), "check"], as_owner=True, timeout=GIT_TIMEOUT_SECONDS)
    if drift.returncode != 0:
        return fail_step("checking for schema drift", drift)

    unit_error = web_service.refresh_units()
    if unit_error is not None:
        return unit_error

    return web_service.restart_service()
