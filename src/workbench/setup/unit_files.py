"""The systemd units: which belong on this machine, and installing them."""

import os
from collections.abc import Set as AbstractSet
from pathlib import Path

from workbench.config.machine import gaming_user, is_gaming_node, is_node
from workbench.config.paths import repo_root
from workbench.config.runs import RUN_TIMEOUT_SECONDS
from workbench.config.service import (
    CLIENT_UNIT_NAME,
    STEAM_UNIT_NAME,
    deploy_branch,
    deploy_unit_name,
    gaming_unit_name,
    host,
    instance,
    node_control_unit_name,
    port,
    project_session_prefix,
    remote_control_login_dir,
    remote_control_unit_name,
    remote_control_workspace,
    run_unit_prefix,
    service_name,
    steam_up_unit_name,
)
from workbench.setup import system
from workbench.setup.system import SYSTEMD_DIR, info, service_home, service_user

TEMPLATE_DIR = Path("deploy")
#: How often the deployer checks for new commits. Not configurable through the
#: environment: it is baked into the timer at install time, and changing it
#: means re-rendering the unit anyway.
#:
#: The schedule itself is written directly into the timer template rather than
#: rendered from here — see the note there. This is only the wording for the
#: messages a person reads, and the two are kept in step by a test.
DEPLOY_INTERVAL = "5min"


def units() -> tuple[tuple[str, str], ...]:
    """Every unit this instance installs, as (unit filename, template name).

    Computed rather than constant for two reasons. The names carry the
    instance: a staging install writes `workbench-staging.service` alongside
    production's `workbench.service`, and the two must never resolve to the
    same file. And they carry the role: a node runs no app and executes no
    runs, so installing those units there would leave a service failing on a
    database that does not exist.

    Read by the deployer as well as the installer, which is why it consults
    `config.machine.role()` rather than taking an argument — the deploy that re-renders
    units on a node has nobody to pass one.
    """
    deployer = (
        (f"{deploy_unit_name()}.service", "workbench-deploy.service.template"),
        (f"{deploy_unit_name()}.timer", "workbench-deploy.timer.template"),
    )
    if is_node():
        # The timer and nothing else. Self-updating is not optional on a node:
        # a machine that cannot pull its own changes is a permanent manual
        # step, which is the thing this project exists not to have.
        #
        # Unless it also drives a screen, in which case it gets the switch that
        # takes its GPU away from Workbench. Rendered here rather than by the
        # gaming installer so that `refresh_units` converges it on every deploy
        # like everything else — a unit only the installer writes is a unit a
        # machine updated by the timer never gets, which this project has now
        # learned three separate times.
        #
        # Every node also gets the listener a head presses its buttons
        # through, and a gaming node the unit that starts its person's Steam.
        node = (
            *deployer,
            (f"{node_control_unit_name()}.service", "workbench-node.service.template"),
        )
        if not is_gaming_node():
            return node
        gaming = (
            *node,
            (f"{gaming_unit_name()}.service", "workbench-gaming.service.template"),
        )
        # Only with a person to start Steam for: the unit names their account.
        if gaming_user():
            return (
                *gaming,
                (f"{steam_up_unit_name()}.service", "workbench-steam-up.service.template"),
            )
        return gaming
    return (
        (f"{service_name()}.service", "workbench.service.template"),
        *deployer,
        # A template unit, never enabled: started on demand as
        # `workbench-run@<run id>.service`. One per run, so each gets its own
        # cgroup and survives the app restarting under it.
        (f"{run_unit_prefix()}@.service", "workbench-run@.service.template"),
        # Head-only, like the app itself: a node holds no database and
        # executes no runs, and has nothing of its own for a standing session
        # to work on. Enabled and started the same way the app is, in
        # `install_service` — not left on demand the way the run template and
        # the gaming switch are, because the whole point is that it is already
        # running before anyone reaches for it.
        (f"{remote_control_unit_name()}.service", "workbench-remote-control.service.template"),
        # A template like the run unit: one instance per project, which the
        # deployer starts and stops (`rollout.sessions.converge_project_sessions`).
        (
            f"{project_session_prefix()}@.service",
            "workbench-project-session@.service.template",
        ),
    )


def render_unit(template_name: str) -> str:
    """A unit template with this machine's own values in it.

    Parameters
    ----------
    template_name : str
        The template's file name.

    Returns
    -------
    str
        The unit.
    """
    template = (repo_root() / TEMPLATE_DIR / template_name).read_text()
    replacements = {
        "__REPO__": str(repo_root()),
        "__USER__": service_user(),
        "__HOME__": str(service_home()),
        "__HOST__": host(),
        "__PORT__": str(port()),
        "__BRANCH__": deploy_branch(),
        "__INSTANCE__": instance(),
        "__SERVICE__": service_name(),
        # A staging install restores production's database before migrating;
        # production leaves this empty and never restores anything.
        "__RESTORE_FROM__": os.environ.get("WORKBENCH_RESTORE_FROM", "").strip(),
        "__RUN_PREFIX__": run_unit_prefix(),
        "__PROJECT_SESSION_PREFIX__": project_session_prefix(),
        "__RUN_TIMEOUT__": str(RUN_TIMEOUT_SECONDS),
        "__GAMING_UNIT__": gaming_unit_name(),
        "__CLIENT_UNIT__": CLIENT_UNIT_NAME,
        "__STEAM_UNIT__": STEAM_UNIT_NAME,
        "__STEAM_UP_UNIT__": steam_up_unit_name(),
        # Empty on a machine nobody plays games on. The gaming rule is the only
        # template that reads it, and it is not rendered there.
        "__GAMING_USER__": gaming_user() or "",
        "__REMOTE_CONTROL_WORKSPACE__": str(remote_control_workspace()),
        # Not `claude_login_dir`, which answers None for a login that does not
        # exist yet — the unit has to name this path before anyone has signed
        # in, the same way the doctor's fix command does.
        "__REMOTE_CONTROL_LOGIN_DIR__": str(remote_control_login_dir()),
    }
    for placeholder, value in replacements.items():
        template = template.replace(placeholder, value)
    return template


def install_units() -> set[str]:
    """Write every unit whose rendered content has changed. Returns which did.

    Separate from starting anything, because the deployer calls this too: a
    change to a unit template has to reach systemd on the next deploy, or it
    sits in the repository and only surfaces much later as a permission error
    inside an agent run.
    """
    changed: set[str] = set()

    for unit_name, template_name in units():
        rendered = render_unit(template_name)
        target = SYSTEMD_DIR / unit_name

        if target.is_file() and target.read_text() == rendered:
            continue

        system.write_privileged(target, rendered, staged_as=f"{unit_name}.staged")
        info(f"wrote {target}")
        changed.add(unit_name)

    if not changed:
        info("units already up to date")
        return changed

    system.run(["systemctl", "daemon-reload"], privileged=True)

    # A timer re-reads its schedule when restarted, not on daemon-reload alone,
    # so a changed interval would otherwise not take effect until the next
    # reboot. The service units are left alone here — restarting those is the
    # caller's decision, and for workbench.service it is the deploy's last step.
    timer = f"{deploy_unit_name()}.timer"
    if timer in changed:
        system.run(["systemctl", "restart", timer], privileged=True)
        info(f"restarted {timer} to pick up its new schedule")

    return changed


def converge_remote_control_unit(changed: AbstractSet[str]) -> None:
    """Restart the standing session, but only when its own unit changed.

    Unlike `workbench.service`, which the deployer restarts on every tick that
    moves the checkout forward, this one may be a person's live conversation —
    restarting it just because *something else* in the app changed would
    interrupt it for no reason connected to this unit at all. `try-restart`
    rather than `restart`, so stopping it by hand (to free the login for the
    one-time first-run setup, say) is not silently undone by the next deploy.

    Mirrors `node.client.converge_client_unit`, which taught this project the
    same lesson from the other end: a changed unit that nobody restarts is a
    unit still running the thing it was *before* the change.

    Parameters
    ----------
    changed : AbstractSet[str]
        The units whose files changed.
    """
    unit = f"{remote_control_unit_name()}.service"
    if unit not in changed:
        return
    system.run(["systemctl", "try-restart", unit], privileged=True)
    info(f"restarted {unit} to pick up its own change")


def converge_node_control(changed: AbstractSet[str]) -> None:
    """Keep the control listener enabled and running, restarted on its own change.

    `enable --now` every time rather than only at install, because a node
    installed before the listener existed only ever gets it from a deploy — the
    lesson this project keeps relearning about units only an installer starts.

    Parameters
    ----------
    changed : AbstractSet[str]
        The units whose files changed.
    """
    unit = f"{node_control_unit_name()}.service"
    system.run(["systemctl", "enable", "--now", "--quiet", unit], privileged=True)
    if unit in changed:
        system.run(["systemctl", "restart", unit], privileged=True)
        info(f"restarted {unit} to pick up its own change")


def enable_deploy_timer() -> None:
    """What makes a merge to the deploy branch reach this machine without
    anyone logging in. Both roles want it — a node that cannot update itself
    is a manual step for as long as it exists."""
    system.run(
        ["systemctl", "enable", "--now", "--quiet", f"{deploy_unit_name()}.timer"], privileged=True
    )
    info(f"deploying from '{deploy_branch()}' automatically, every {DEPLOY_INTERVAL}")
