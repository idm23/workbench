"""The standing Claude sessions a head keeps running: its own and each project's."""

import json
import logging

from workbench.config.paths import restore_from
from workbench.config.service import project_session_prefix, remote_control_unit_name
from workbench.rollout import commands
from workbench.rollout.commands import RESTART_TIMEOUT_SECONDS, read_marker, write_marker

logger = logging.getLogger(__name__)


#: Recorded once the deployer has enabled the standing session on this head.
REMOTE_CONTROL_ENABLED_MARKER = "remote-control-enabled"


def converge_remote_control_enabled() -> bool:
    """Enable and start the standing session, once, on a head that never had it.

    Returns whether it did. Found by its absence: the unit reached the head by
    the deploy timer, which writes unit files and enables nothing, so it sat
    `disabled` and never ran for ten days while only `install.sh` would have
    switched it on. Once rather than every tick, so a session someone disables
    by hand stays disabled; the marker is what tells the two apart.
    """
    if read_marker(REMOTE_CONTROL_ENABLED_MARKER) is not None:
        return False
    unit = f"{remote_control_unit_name()}.service"
    enabled = commands.run_step(
        ["systemctl", "enable", "--now", unit], as_owner=False, timeout=RESTART_TIMEOUT_SECONDS
    )
    if enabled.returncode != 0:
        logger.warning("Could not enable %s: %s", unit, (enabled.stderr or "").strip())
        return False
    write_marker(REMOTE_CONTROL_ENABLED_MARKER, commands.current_revision())
    logger.info("Enabled and started %s.", unit)
    return True


def revive_failed_remote_control() -> bool:
    """Start the standing session again if systemd has given up on it.

    Returns whether it did. `Restart=always` stops at the start limit, and a
    unit in `failed` then stays down for good: exactly what happened when the
    first start a deploy caused crashed on a missing directory, five times in
    ten seconds, and the fix arriving five minutes later changed nothing.
    Only `failed`: a session someone stopped is `inactive`, and one someone
    disabled is left alone, so neither is undone.
    """
    return _revive_if_failed(f"{remote_control_unit_name()}.service")


def _revive_if_failed(unit: str) -> bool:
    shown = commands.run_step(
        ["systemctl", "show", unit, "--property=ActiveState,UnitFileState"],
        as_owner=False,
        timeout=RESTART_TIMEOUT_SECONDS,
    )
    state = dict(line.split("=", 1) for line in (shown.stdout or "").splitlines() if "=" in line)
    if state.get("ActiveState") != "failed" or state.get("UnitFileState") != "enabled":
        return False
    commands.run_step(
        ["systemctl", "reset-failed", unit], as_owner=False, timeout=RESTART_TIMEOUT_SECONDS
    )
    started = commands.run_step(
        ["systemctl", "start", unit], as_owner=False, timeout=RESTART_TIMEOUT_SECONDS
    )
    if started.returncode != 0:
        logger.warning("Could not restart %s: %s", unit, (started.stderr or "").strip())
        return False
    logger.info("Restarted %s, which systemd had given up on.", unit)
    return True


#: What the deployer last converged the project sessions to, `{id: fingerprint}`.
PROJECT_SESSIONS_MARKER = "project-sessions"


def converge_project_sessions() -> None:
    """One standing session per project, as the project's own login.

    Which projects, and as whom, is `workbench.project_sessions`, run as the
    service account because it reads the database. What is left here is what
    needs root: a new project's session is enabled and started, one whose spec
    changed (another login, a moved clone) is restarted, one systemd gave up on
    is started again, and one whose project is gone is stopped and disabled.
    Enabled once, like the head's own session, so one someone disabled by hand
    stays disabled until its spec changes. Production only: staging's database
    is a copy of production's projects, and a second session per project
    signed in as nobody would be the whole of what it added.
    """
    if restore_from() is not None:
        return
    wrote = commands.run_step(
        [str(commands.python()), "-m", "workbench.project_sessions", "write"],
        as_owner=True,
        timeout=RESTART_TIMEOUT_SECONDS,
    )
    if wrote.returncode != 0:
        logger.warning(
            "Could not work out the projects' sessions: %s", (wrote.stderr or "").strip()
        )
        return
    wanted: dict[str, str] = json.loads(wrote.stdout.strip().splitlines()[-1])
    try:
        before: dict[str, str] = json.loads(read_marker(PROJECT_SESSIONS_MARKER) or "{}")
    except ValueError:
        before = {}

    def systemctl(*argv: str) -> bool:
        ran = commands.run_step(
            ["systemctl", *argv], as_owner=False, timeout=RESTART_TIMEOUT_SECONDS
        )
        if ran.returncode != 0:
            logger.warning("systemctl %s: %s", " ".join(argv), (ran.stderr or "").strip())
        return ran.returncode == 0

    converged = dict(before)
    for project_id, fingerprint in wanted.items():
        unit = f"{project_session_prefix()}@{project_id}.service"
        if project_id not in before:
            if systemctl("enable", "--now", unit):
                converged[project_id] = fingerprint
                logger.info("Started %s.", unit)
        elif before[project_id] != fingerprint:
            if systemctl("try-restart", unit):
                converged[project_id] = fingerprint
                logger.info("Restarted %s onto its new spec.", unit)
        else:
            _revive_if_failed(unit)
    for project_id in set(before) - set(wanted):
        unit = f"{project_session_prefix()}@{project_id}.service"
        if systemctl("disable", "--now", unit):
            del converged[project_id]
            logger.info("Stopped %s: its project no longer has a session.", unit)
    if converged != before:
        write_marker(PROJECT_SESSIONS_MARKER, json.dumps(converged, sort_keys=True))
