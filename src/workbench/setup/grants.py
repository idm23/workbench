"""The polkit rules that let the service account manage its own units."""

from pathlib import Path

from workbench.config.machine import gaming_user
from workbench.config.service import gaming_unit_name, node_control_unit_name, run_unit_prefix
from workbench.setup import system
from workbench.setup.system import info, warn
from workbench.setup.unit_files import render_unit

#: Where polkit reads local authorisation rules.
POLKIT_DIR = Path("/etc/polkit-1/rules.d")


def polkit_rule_name() -> str:
    """The rule file for this instance.

    Instance-scoped for the same reason the units are, and it is easy to miss
    because the failure is silent and delayed: production and staging grant
    *different* unit patterns, so a shared filename would mean whichever
    installed last silently revoked the other's ability to start runs.

    Numbered so it is read after the packaged defaults; the directory is shared
    with the rest of the system.
    """
    return f"50-{run_unit_prefix()}.rules"


def polkit_rule_path() -> Path:
    """Where this instance's rule goes."""
    return POLKIT_DIR / polkit_rule_name()


def install_polkit_rule() -> bool:
    """Let the service user start its own run units, and nothing else.

    Without this an unprivileged account cannot ask the system manager to start
    anything, so every run would fail at the moment it was started. With it,
    that account can manage units matching `workbench-run@<digits>.service` and
    still nothing else — which matters more than usual here, because it is the
    account that runs model-authored shell commands.

    Returns whether the file changed, so the caller can say so.
    """
    if not POLKIT_DIR.is_dir():
        warn(f"{POLKIT_DIR} does not exist; runs will not be able to start units.")
        return False

    rendered = render_unit("workbench-run.rules.template")
    target = polkit_rule_path()
    if target.is_file() and target.read_text() == rendered:
        info("polkit rule already up to date")
        return False

    system.write_privileged(target, rendered, staged_as=f"{polkit_rule_name()}.staged")
    # World-readable and root-owned: polkit refuses rules it does not trust.
    system.run(["chmod", "0644", str(target)], privileged=True)
    system.run(["chown", "root:root", str(target)], privileged=True)

    info(f"wrote {target}")
    return True


def gaming_rule_path() -> Path:
    """Where the rule for the GPU switch goes."""
    return POLKIT_DIR / f"50-{gaming_unit_name()}.rules"


def install_gaming_rule() -> bool:
    """Let the person at the television flip the switch, and nothing else.

    Sunshine runs in their session and its prep commands ask the *system*
    manager to start a unit, which an unprivileged account cannot do unaided.

    Skipped with a warning rather than refused when no gaming user is recorded:
    the unit still exists and still works when root starts it, which is enough
    to test the exclusion by hand. What does not work is the automatic half, and
    that is worth one line saying so rather than a failed install.
    """
    if not POLKIT_DIR.is_dir():
        warn(f"{POLKIT_DIR} does not exist; Sunshine will not be able to flip the switch.")
        return False

    player = gaming_user()
    if not player:
        warn("no gaming user recorded, so nothing may start the switch but root.")
        info("Re-run with:  --capabilities=inference,gaming --gaming-user=<the person>")
        return False

    rendered = render_unit("workbench-gaming.rules.template")
    target = gaming_rule_path()
    if target.is_file() and target.read_text() == rendered:
        info("gaming polkit rule already up to date")
        return False

    system.write_privileged(target, rendered, staged_as=f"{target.name}.staged")
    # World-readable and root-owned: polkit refuses rules it does not trust.
    system.run(["chmod", "0644", str(target)], privileged=True)
    system.run(["chown", "root:root", str(target)], privileged=True)

    info(f"wrote {target}, letting '{player}' start {gaming_unit_name()}")
    return True


def node_rule_path() -> Path:
    """Where the rule for the node's control listener goes."""
    return POLKIT_DIR / f"50-{node_control_unit_name()}.rules"


def install_node_rule() -> bool:
    """Let the control listener start and stop the units its buttons name.

    Rendered on every node, whatever it offers: a rule naming a unit a machine
    does not have grants nothing, and one rule is one fewer thing to keep in
    step with the capabilities. Returns whether the file changed.
    """
    if not POLKIT_DIR.is_dir():
        warn(f"{POLKIT_DIR} does not exist; the head's buttons will be refused here.")
        return False

    rendered = render_unit("workbench-node.rules.template")
    target = node_rule_path()
    if target.is_file() and target.read_text() == rendered:
        return False

    system.write_privileged(target, rendered, staged_as=f"{target.name}.staged")
    # World-readable and root-owned: polkit refuses rules it does not trust.
    system.run(["chmod", "0644", str(target)], privileged=True)
    system.run(["chown", "root:root", str(target)], privileged=True)
    info(f"wrote {target}")
    return True
