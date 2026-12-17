#!/usr/bin/env python
"""The "Jake test": prove a stranger with a bare Ubuntu machine can clone this
repo, run install.sh, and get a working Workbench — with no steps that exist
only in someone's head.

    uv run scripts/test_fresh_install.py                # test the working tree
    uv run scripts/test_fresh_install.py --from-github  # test what a stranger gets

Run through `uv run` (or with the virtualenv active): this imports workbench
for its console logging.

The working tree is the default so uncommitted work can be checked before it is
pushed. --from-github clones the public repo, which is the actual claim.

Docker rather than LXD: no host-side initialisation, and it is what CI runners
provide, so this same script can gate CI.

Caveat: a plain container has no systemd, so install.sh skips the service step
here. This exercises everything up to and including a working app; the systemd
leg is covered by installing on the real server.

It finishes by installing a *node* in the same container — the second thing
this repo can make of a machine — which has neither systemd nor a GPU to work
with, and so proves the half of that install which is about saying what it
could not do.
"""

import argparse
import io
import logging
import os
import shutil
import subprocess
import tarfile
from dataclasses import dataclass
from pathlib import Path

from workbench.logs import BOLD, GREEN, RED, configure_console_logging, paint

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent
GITHUB_URL = "https://github.com/idm23/workbench.git"
TARGET = "/opt/workbench"
DEFAULT_IMAGE = "ubuntu:26.04"

# Never shipped into the container: build artefacts and history that would make
# the transfer huge and, more importantly, would let the install cheat by
# reusing a virtualenv or database that a fresh clone would not have.
EXCLUDED = {".venv", "data", ".git", "__pycache__", ".pytest_cache", ".ruff_cache"}


class TestFailureError(Exception):
    pass


def step(message: str) -> None:
    """Announce the next stage of the test."""
    logger.info("\n%s", paint(BOLD, f"==> {message}"))


def docker(*args: str, check: bool = True) -> int:
    """Run a docker command, letting its output stream to the console.

    Streaming rather than capturing matters here: install.sh's progress is the
    most useful thing to watch when this fails.
    """
    returncode = subprocess.run(["docker", *args]).returncode
    if check and returncode != 0:
        raise TestFailureError(f"`docker {' '.join(args[:3])} ...` failed")
    return returncode


def docker_quiet(*args: str) -> str:
    """Run a docker command without showing its output."""
    result = subprocess.run(["docker", *args], capture_output=True, text=True)
    if result.returncode != 0:
        raise TestFailureError(f"`docker {' '.join(args[:3])} ...` failed\n{result.stderr.strip()}")
    return result.stdout.strip()


def docker_send(*args: str, data: bytes) -> None:
    """Run a docker command with bytes on its standard input."""
    result = subprocess.run(["docker", *args], input=data)
    if result.returncode != 0:
        raise TestFailureError(f"`docker {' '.join(args[:3])} ...` failed")


def require_docker() -> None:
    """Check that docker is installed and running."""
    if shutil.which("docker") is None:
        raise TestFailureError("docker is required to run this test.")

    if subprocess.run(["docker", "info"], capture_output=True).returncode == 0:
        return

    # A very common cause is a selected-but-not-running Docker Desktop context
    # while the system daemon is up. Say so rather than leaving it to guesswork.
    fallback = subprocess.run(
        ["docker", "info"],
        capture_output=True,
        env={**os.environ, "DOCKER_CONTEXT": "default"},
    )
    hint = ""
    if fallback.returncode == 0:
        hint = (
            "\n\n       The 'default' context works but is not selected. Either:\n"
            "           DOCKER_CONTEXT=default uv run scripts/test_fresh_install.py\n"
            "       or switch permanently:\n"
            "           docker context use default"
        )
    raise TestFailureError(f"docker is installed but not usable.{hint}")


def _without_build_artefacts(entry: tarfile.TarInfo) -> tarfile.TarInfo | None:
    if EXCLUDED & set(Path(entry.name).parts):
        return None
    return entry


def worktree_tarball() -> bytes:
    """The working tree as a gzipped tar, without what a build leaves behind."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for entry in sorted(REPO_ROOT.iterdir()):
            if entry.name in EXCLUDED:
                continue
            archive.add(entry, arcname=entry.name, filter=_without_build_artefacts)
    return buffer.getvalue()


#: Where the install's own output is kept inside the container, so it can be
#: both watched live and asserted on afterwards.
INSTALL_LOG = "/tmp/install.log"

#: Where the install puts the deployment, whatever directory it was started
#: from. TARGET deliberately stays somewhere else, so every run of this test
#: exercises the relocation rather than the already-in-place path.
DEPLOYMENT = "/srv/workbench"

#: The account the deployment ends up owned by, and served as.
ACCOUNT = "workbench"

#: Secrets and machine-wide settings, which the installer writes push keys into.
ENV_FILE = "/etc/workbench/env"

#: The node install, run as a second instance in the same container. Its own
#: account, directory and unit names fall out of WORKBENCH_INSTANCE, which is
#: the same isolation staging uses to sit beside production on one machine.
NODE_INSTALL_LOG = "/tmp/install-node.log"
NODE_DEPLOYMENT = "/srv/workbench-node"


@dataclass(frozen=True)
class Container:
    """The clean machine, and the few ways this test touches it."""

    name: str

    def run(self, shell: str) -> None:
        """Run something that has to work, with its output on the console."""
        docker("exec", self.name, "bash", "-c", shell)

    def holds(self, shell: str) -> bool:
        """Whether a shell condition is true."""
        return docker("exec", self.name, "bash", "-c", shell, check=False) == 0

    def expect(self, shell: str, complaint: str) -> None:
        """Fail with the complaint unless a shell condition is true."""
        if not self.holds(shell):
            raise TestFailureError(complaint)

    def output(self, shell: str) -> str:
        """What a command prints."""
        return docker_quiet("exec", self.name, "bash", "-c", shell)

    def start(self, shell: str) -> None:
        """Leave something running."""
        docker("exec", "-d", self.name, "bash", "-c", shell)

    def unpack(self, tarball: bytes, directory: str) -> None:
        """Unpack a gzipped tar into a directory that may not exist yet."""
        self.run(f"mkdir -p {directory}")
        docker_send("exec", "-i", self.name, "tar", "xzf", "-", "-C", directory, data=tarball)

    def install(self, log: str, command: str = "./install.sh") -> str:
        """Run the installer from the checkout, and return what it said.

        Through `tee` rather than captured, because install.sh's progress is the
        most useful thing to watch when this fails — and `pipefail` because
        otherwise the pipeline reports tee's exit code and a failed install
        sails through as a pass.
        """
        self.run(f"set -o pipefail; cd {TARGET} && {command} 2>&1 | tee {log}")
        return self.output(f"cat {log}")

    def push_keys(self) -> str:
        """The push notification keys the installer wrote."""
        return self.output(f"grep VAPID {ENV_FILE} | sort")


def run_test(image: str, from_github: bool, name: str) -> None:
    """Install Workbench on a clean machine and check that it works."""
    machine = start_machine(image, name)
    fetch_source(machine, from_github)
    step("Running install.sh")
    said = machine.install(INSTALL_LOG)
    check_named_steps(said)
    check_push_keys(machine)
    keys = machine.push_keys()
    check_ownership(machine)
    check_git_identity(machine, said)
    check_app_works(machine)
    check_reinstalls(machine, keys)
    install_a_node(machine)


def start_machine(image: str, name: str) -> Container:
    """A clean container with the tools a fresh Ubuntu does not ship."""
    step(f"Starting a clean {image} container")
    docker_quiet("run", "-d", "--name", name, image, "sleep", "infinity")
    logger.info("    %s", name)

    step("Installing base tools (what a fresh Ubuntu does not ship)")
    machine = Container(name)
    machine.run(
        "export DEBIAN_FRONTEND=noninteractive && "
        "apt-get update -qq >/dev/null && "
        "apt-get install -y -qq curl git ca-certificates >/dev/null"
    )
    return machine


def fetch_source(machine: Container, from_github: bool) -> None:
    """Put the source where a person would: a clone, or this working tree as one."""
    if from_github:
        step("Cloning from GitHub")
        machine.run(f"git clone --depth 1 {GITHUB_URL} {TARGET}")
    else:
        step("Copying the working tree in")
        machine.unpack(worktree_tarball(), TARGET)


def check_named_steps(said: str) -> None:
    """The installer names every step that needs a person."""
    step("Confirming the install named the steps it cannot do for you")
    # The reproducibility rule does not promise every step is automatable — it
    # promises none is undiscoverable. Minting the agent's credential needs a
    # browser login against an account no script can know, so the bar it has to
    # clear is that the installer says so, out loud, with the command. This
    # assertion is the whole of that promise: without it the step silently
    # slips back out of the output and is rediscovered by a failed run, which
    # is exactly how it was found the first time.
    if "auth login" not in said:
        raise TestFailureError("the install did not tell anyone how to authenticate the agent")

    # The same bargain, third instance. Minting a fine-grained PAT is a browser
    # login too, and without it a run commits, pushes, and then opens no pull
    # request while still reporting success — the quietest failure this project
    # has, and the one that cost a debugging session to find.
    if "personal-access-tokens" not in said:
        raise TestFailureError("the install did not say how to get the pull request token")


def check_push_keys(machine: Container) -> None:
    """The installer generates what does not need one."""
    step("Confirming push notification keys were generated")
    # Nothing about a VAPID keypair needs a person, so the reproducibility rule
    # says the installer generates one rather than naming it as a step.
    machine.expect(
        f"grep -q WORKBENCH_VAPID_PRIVATE_KEY {ENV_FILE}",
        "the install generated no push notification keys",
    )


def check_ownership(machine: Container) -> None:
    """The deployment is in its own place, owned by its own account."""
    step("Confirming the deployment moved, and belongs to its own account")
    machine.expect(f"id {ACCOUNT}", "the service account was not created")
    machine.expect(
        f'test "$(stat -c %U {DEPLOYMENT})" = {ACCOUNT}',
        f"{DEPLOYMENT} is not owned by {ACCOUNT}",
    )
    # The credential directory is the one that fails late when it is wrong: an
    # OAuth token is refreshed periodically, so a root-owned ~/.claude works
    # until the first refresh and then stops.
    machine.expect(
        f'test "$(stat -c %U:%a /home/{ACCOUNT}/.claude)" = "{ACCOUNT}:700"',
        f"/home/{ACCOUNT}/.claude is not a private directory owned by {ACCOUNT}",
    )
    machine.expect(
        f"test ! -e {TARGET}/.venv",
        "a virtualenv was built in the checkout the install was about to leave",
    )


def check_git_identity(machine: Container, said: str) -> None:
    """An agent could commit, and the deployer could push."""
    step("Confirming the account can author a commit and has a key to push with")
    # Both are unattended on the server: an agent commits its own work and the
    # deployer pushes. Neither can answer a prompt, so a missing identity or
    # key is not a question — it is a run dying several minutes in, having
    # already done the work.
    machine.expect(
        f"su -s /bin/bash {ACCOUNT} -c 'git config --global --get user.email'",
        f"{ACCOUNT} has no git identity, so an agent could not commit",
    )
    machine.expect(
        f"test -f /home/{ACCOUNT}/.ssh/id_ed25519.pub",
        f"{ACCOUNT} has no SSH key, so the deployer could not push",
    )
    # The half a person has to paste. The install cannot authorise a key, so
    # naming it is the whole of the obligation — same bargain as the login.
    if "ssh-ed25519 " not in said:
        raise TestFailureError("the install did not print the public key to add as a deploy key")


def check_app_works(machine: Container) -> None:
    """The app starts, and passes the smoke test that every deploy runs."""
    step("Starting the app as the service account (no systemd in a container)")
    machine.start(
        f"su -s /bin/bash {ACCOUNT} -c "
        f"'cd {DEPLOYMENT} && .venv/bin/uvicorn workbench.app:app "
        "--host 127.0.0.1 --port 8787' >/tmp/uvicorn.log 2>&1"
    )

    step("Smoke testing inside the container")
    if not machine.holds(f"cd {DEPLOYMENT} && .venv/bin/python scripts/smoke_test.py"):
        logger.error("\n--- uvicorn log ---")
        machine.holds("cat /tmp/uvicorn.log")
        raise TestFailureError("smoke test failed")


def check_reinstalls(machine: Container, keys: str) -> None:
    """Installing again, from either place, loses nothing."""
    step("Re-running install.sh from the abandoned checkout (must be harmless)")
    # Somebody will do this: the directory they cloned into is the one they
    # remember. It must hand off to the deployment rather than copy a stale
    # tree over it.
    if "deployment already exists" not in machine.install(f"{INSTALL_LOG}.rerun"):
        raise TestFailureError(
            "re-running the abandoned checkout copied over the deployment instead of "
            "handing off to it"
        )

    step("Re-running install.sh from the deployment itself")
    machine.run(f"cd {DEPLOYMENT} && ./install.sh")

    step("Confirming data survived the second install")
    machine.expect(
        "curl -s http://127.0.0.1:8787/ | grep -q smoketest-",
        "the user created before the re-install is gone",
    )

    step("Confirming the re-installs left the push keys alone")
    # The one that matters. The public half travels into every subscription a
    # browser makes, so regenerating on a re-install would silently orphan
    # every device already subscribed — they keep the old key, and every push
    # is rejected by a service that has no reason to explain why.
    if machine.push_keys() != keys:
        raise TestFailureError(
            "re-running the install changed the push keys, orphaning every "
            "device already subscribed"
        )


def install_a_node(machine: Container) -> None:
    """The other half of the Jake test: `./install.sh --role=node`.

    In the same container as a second deployment — `WORKBENCH_INSTANCE=node`
    gives it its own account, its own `/srv` directory and its own unit names,
    which is the same isolation staging already relies on. A second container
    would be tidier and costs a full apt install to say the same thing.

    What is proved here is what a container *can* prove: that the node path
    runs to completion on a machine with no systemd and no GPU, records what it
    is, skips the database it does not have, and names both of the things it
    could not do. The unit selection itself is a unit test — `tests/roles/test_roles.py`
    — because installing units needs the systemd this container has not got.
    """
    step("Installing a node in the same container, as a second deployment")
    output = machine.install(NODE_INSTALL_LOG, "WORKBENCH_INSTANCE=node ./install.sh --role=node")

    step("Confirming the node knows what it is")
    machine.expect(
        f"grep -qx node {NODE_DEPLOYMENT}/data/role",
        "the node install did not record its role",
    )

    step("Confirming the node did not migrate a database it has no use for")
    machine.expect(
        f"test ! -f {NODE_DEPLOYMENT}/data/workbench.db",
        "the node install created a database",
    )

    step("Confirming the node named what it could not do here")
    # The same bargain the head install keeps, in the two places a node has to
    # keep it: a driver install needs a reboot, and a model server needs a
    # service manager. Neither is automatable in a container, so both have to
    # be *said* — which is exactly the assertion that stops them quietly
    # slipping out of the output later.
    if "ubuntu-drivers install" not in output:
        raise TestFailureError("the node install did not say how to get a GPU driver working")
    if "Skipping the model server" not in output:
        raise TestFailureError("the node install did not say the model server was skipped")


def main() -> int:
    """Run the fresh install test in a container, and remove it afterwards."""
    configure_console_logging()

    # __doc__ is None under `python -OO`; argparse accepts None, so pass it
    # through rather than indexing into it.
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--from-github",
        action="store_true",
        help="clone the public repo instead of using the working tree",
    )
    parser.add_argument("--image", default=DEFAULT_IMAGE)
    arguments = parser.parse_args()

    container = f"workbench-freshtest-{os.getpid()}"
    try:
        require_docker()
        run_test(arguments.image, arguments.from_github, container)
    except TestFailureError as failure:
        logger.error("\n%s %s\n", paint(RED, "error:"), failure)
        return 1
    finally:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True)

    source = "github" if arguments.from_github else "worktree"
    logger.info(
        "\n%s Source: %s, image: %s\n",
        paint(GREEN, "Fresh install works."),
        source,
        arguments.image,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
