"""The service account and what it needs to run an agent."""

import pwd
import shutil
from pathlib import Path

from workbench.config.agent import agent_git_identity
from workbench.config.service import agent_home, instance, service_account
from workbench.setup import system
from workbench.setup.system import info, service_run_or_fail, warn


def ensure_service_account() -> pwd.struct_passwd:
    """Create the account the units run as, if it is not there already.

    A system account: no password, no login, and nothing else on the machine
    belongs to it. That is the whole security claim — an agent executes
    model-authored shell commands, and the account it runs as is the only real
    bound on what those commands can reach.

    It gets a real shell despite not being loginable, because `sudo -iu` needs
    one, and signing the agent in is a step someone has to perform *as this
    account*. A `nologin` shell would make the one manual step in the install
    impossible to carry out.
    """
    account = service_account()
    try:
        return pwd.getpwnam(account)
    except KeyError:
        pass

    system.run(
        [
            "useradd",
            "--system",
            "--create-home",
            "--home-dir",
            str(agent_home()),
            "--shell",
            "/bin/bash",
            "--comment",
            f"Workbench service ({instance() or 'production'})",
            account,
        ],
        privileged=True,
    )
    # 0750: the account's home holds the agent's credential, and nothing else
    # on the machine has any business reading it.
    system.run(["chmod", "0750", str(agent_home())], privileged=True)
    info(f"created system account '{account}' with home {agent_home()}")
    return pwd.getpwnam(account)


def ensure_agent_state_dir(account: pwd.struct_passwd) -> None:
    """Create the directory the backend keeps its credential in.

    Created here rather than left to first use because the service runs under
    ProtectSystem=strict: a directory that does not exist when the unit starts
    cannot be created by anything inside it.

    Created *as the account*, which is the part that is easy to get wrong. A
    root-owned `~/.claude` fails late and confusingly — the agent reads the
    credential fine for days, then cannot save the refreshed one.

    Taken from the account's own passwd entry rather than from `agent_home()`,
    because the two only agree when this install created the account. Pin the
    deployment somewhere else and the service account is whoever owns it, whose
    home is wherever their home actually is.

    Parameters
    ----------
    account : pwd.struct_passwd
        The account the deployment runs as.
    """
    target = Path(account.pw_dir) / ".claude"
    if target.is_dir():
        # Ownership only. `install -d -m` re-applies the mode to a directory
        # that already exists, and this path is a *person's* home directory
        # whenever the deployment root is overridden — the rollback in
        # docs/deployment-setup.md does exactly that. Tightening someone's own
        # ~/.claude as a side effect of a re-install is not this function's
        # business.
        system.run(["chown", f"{account.pw_uid}:{account.pw_gid}", str(target)], privileged=True)
    else:
        system.run(
            [
                "install",
                "-d",
                "-o",
                str(account.pw_uid),
                "-g",
                str(account.pw_gid),
                "-m",
                "0700",
                str(target),
            ],
            privileged=True,
        )
    info(f"agent state directory ready at {target}")


def ensure_remote_control_workspace(account: pwd.struct_passwd) -> None:
    """Create the directory the standing remote-control session works in.

    Same reasoning as `ensure_agent_state_dir`, and the same shape: a
    directory absent when `workbench-remote-control.service` starts can never
    be created by anything inside it, because that unit runs under
    ProtectSystem=strict too.

    Parameters
    ----------
    account : pwd.struct_passwd
        The account the deployment runs as.
    """
    target = Path(account.pw_dir) / "remote-control"
    if target.is_dir():
        system.run(["chown", f"{account.pw_uid}:{account.pw_gid}", str(target)], privileged=True)
    else:
        system.run(
            [
                "install",
                "-d",
                "-o",
                str(account.pw_uid),
                "-g",
                str(account.pw_gid),
                "-m",
                "0700",
                str(target),
            ],
            privileged=True,
        )
    info(f"remote-control workspace ready at {target}")


def ensure_agent_identity(account: pwd.struct_passwd) -> None:
    """Give the account what it needs to commit and to push.

    Both are unattended: an agent commits its own work, and the deployer
    pushes. Neither can answer a prompt, so an unset identity or a missing key
    is not a question — it is a run that dies several minutes in, having
    already done the work.

    Only the automatable half happens here. A keypair can be generated; a
    keypair cannot be *authorised*, because that means pasting the public half
    into a GitHub repository nobody here has credentials for. So this is the
    same bargain as the agent's login: do what can be done, and let the doctor
    name what is left, with the key to paste.

    Nothing already set is overwritten. Someone who has configured this
    account by hand has made a decision, and re-running the installer must not
    quietly undo it.

    Parameters
    ----------
    account : pwd.struct_passwd
        The account the deployment runs as.
    """
    name, email = agent_git_identity()
    for setting, value in (("user.name", name), ("user.email", email)):
        existing = system.service_run(["git", "config", "--global", "--get", setting])
        if existing.returncode == 0 and existing.stdout.strip():
            continue
        service_run_or_fail(
            ["git", "config", "--global", setting, value],
            f"setting git {setting}",
        )
        info(f"git {setting} = {value}")

    ssh_dir = Path(account.pw_dir) / ".ssh"
    system.run(
        [
            "install",
            "-d",
            "-o",
            str(account.pw_uid),
            "-g",
            str(account.pw_gid),
            "-m",
            "0700",
            str(ssh_dir),
        ],
        privileged=True,
    )

    key = ssh_dir / "id_ed25519"
    if not key.exists():
        service_run_or_fail(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-C", email, "-f", str(key)],
            "generating an SSH key",
        )
        info(f"generated {key}")

    _trust_github(ssh_dir)


def _trust_github(ssh_dir: Path) -> None:
    """Record GitHub's host key, so the first push is not the first prompt.

    ssh writes `known_hosts` itself on first connection — but the run unit is
    non-interactive and, until recently, could not write its own home under
    ProtectSystem=strict. Doing it here means the first agent push fails for
    reasons to do with the key, if it fails at all, rather than for reasons to
    do with a host it has never met.

    A warning rather than an error when it does not work: this needs the
    network, and an install on a machine that cannot currently reach GitHub is
    not a broken install.
    """
    known_hosts = ssh_dir / "known_hosts"
    if known_hosts.is_file() and "github.com" in known_hosts.read_text():
        return

    scanned = system.service_run(
        ["ssh-keyscan", "-t", "rsa,ecdsa,ed25519", "github.com"], timeout=30
    )
    if scanned.returncode != 0 or not scanned.stdout.strip():
        warn("could not reach github.com to record its host key; the first push may fail")
        return

    with known_hosts.open("a") as handle:
        handle.write(scanned.stdout)
    shutil.chown(
        known_hosts, user=system.service_passwd().pw_name, group=system.service_passwd().pw_name
    )
    known_hosts.chmod(0o644)
    info(f"recorded github.com in {known_hosts}")
