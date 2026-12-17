"""Install a worker node: a machine that lends the head something it lacks.

Today that is a GPU serving an OpenAI-compatible endpoint, which
`workbench.agents.local` then drives. A node runs no web app, holds no
database, and executes no runs — it answers `/v1/chat/completions` and keeps
itself up to date, and that is the whole of it.

The Jake test extends rather than bends: a fresh Ubuntu machine, a clone, and
`./install.sh --role=node` produces a node. What it cannot automate it names,
exactly as the head's install does — a driver that needs a reboot and a head
address nobody can guess are steps a person takes, not steps that go missing.

Two things here are deliberately *not* ours to own:

- **The GPU driver is reported, never installed.** A driver install is
  reboot-shaped, and an unattended script that reboots a machine someone is
  standing at is worse than one that tells them what to run.
- **The model server is Ollama, driven rather than reimplemented.** We install
  it, own a drop-in that decides where it listens, and pull the model. Its
  CUDA handling is the part we least want to maintain, and `llama-server` or
  vLLM fit behind the same URL if it ever disappoints.
"""

import logging
import os
import sys

from workbench import render
from workbench.config.inference import inference_base_url, local_model
from workbench.config.machine import (
    CAPABILITIES,
    ROLE_NODE,
    is_client_node,
    is_gaming_node,
    is_inference_node,
    stream_host,
)
from workbench.config.paths import repo_root
from workbench.config.service import CLIENT_UNIT_NAME, deploy_branch
from workbench.logs import BOLD, RED, configure_console_logging, paint
from workbench.node import inference, registration, steam
from workbench.node.audio import install_audio
from workbench.node.client import install_client
from workbench.node.inference import check_gpu, pull_model, wait_for_endpoint
from workbench.node.registration import lan_address
from workbench.node.steam import install_steam
from workbench.node.sunshine import configure_sunshine_prep_command, install_sunshine
from workbench.setup import system, unit_files
from workbench.setup.account import ensure_service_account
from workbench.setup.grants import install_gaming_rule, install_node_rule
from workbench.setup.preflight import become_root, check_invocation, check_prerequisites
from workbench.setup.records import (
    ensure_data_directory,
    record_capabilities,
    record_fan_gpio,
    record_gaming_user,
    record_head,
    record_role,
    record_stream_host,
)
from workbench.setup.relocation import (
    build_environment,
    ensure_uv_for_owner,
    hand_off_to,
    needs_relocation,
    relocate,
)
from workbench.setup.service import ensure_tailnet, report_outstanding
from workbench.setup.system import InstallError, info, step, venv_bin, warn
from workbench.setup.unit_files import DEPLOY_INTERVAL, converge_node_control, enable_deploy_timer

logger = logging.getLogger(__name__)


ENTRY = "workbench.install_node"


def report_success() -> None:
    """What this node now is, and the one thing a person still has to do.

    Written per capability rather than as one story, because the one story used
    to be the inference one: a client node finished its install by announcing
    that it was "serving qwen3:8b" at a loopback endpoint nothing listened on,
    and telling the reader to point a head at it. Every word of that was false,
    and the install had just printed it in bold.
    """
    doing = []
    if is_inference_node():
        doing.append(f"serving {local_model()}")
    if is_gaming_node():
        doing.append("lending its GPU to a screen")
    if is_client_node():
        doing.append("streaming to a screen")
    summary = ", ".join(doing) if doing else "connected and updating itself"
    logger.info("\n%s", paint(BOLD, f"This machine is a Workbench node, {summary}"))

    lines = [
        f"\nIt updates itself from '{deploy_branch()}' every {DEPLOY_INTERVAL}.",
    ]

    if is_inference_node():
        lines.append(
            f"""
It serves {inference_base_url()}. Point a head at it — on the head,
in /etc/workbench/env:

    WORKBENCH_AGENT_BACKEND=local
    WORKBENCH_INFERENCE_URL=http://{lan_address() or "this-machine"}:11434/v1

    systemctl status ollama
    journalctl -u ollama -f
    ollama ps                                    # what is loaded right now"""
        )

    if is_client_node():
        lines.append(
            f"""
It streams from {stream_host() or "nothing yet"}. The unit is installed but not
started: pair this client first, at https://{stream_host() or "<the host>"}:47990.

    systemctl status {CLIENT_UNIT_NAME}
    journalctl -u {CLIENT_UNIT_NAME} -f"""
        )

    lines.append(
        f"""
    {venv_bin("python")} -m workbench.doctor   # re-check everything below
"""
    )
    logger.info("%s", "\n".join(lines))


def _head_argument() -> str | None:
    """The `--head` this install was given, in either spelling.

    Parsed by hand rather than with argparse because this module is reached
    through `install.sh` with the role flag still in `sys.argv`, and a parser
    strict enough to be useful would reject that.
    """
    argv = sys.argv[1:]
    for index, argument in enumerate(argv):
        if argument.startswith("--head="):
            return argument.split("=", 1)[1].strip().rstrip("/") or None
        if argument == "--head" and index + 1 < len(argv):
            return argv[index + 1].strip().rstrip("/") or None
    return None


def _stream_host_argument() -> str | None:
    """The `--stream-host` this install was given, or None if it said nothing.

    Same hand-parse and the same "None means leave it alone" rule as
    `--head`: a re-install that does not mention it must leave a client
    streaming from exactly what it streamed from before.
    """
    argv = sys.argv[1:]
    for index, argument in enumerate(argv):
        if argument.startswith("--stream-host="):
            return argument.split("=", 1)[1].strip().rstrip("/") or None
        if argument == "--stream-host" and index + 1 < len(argv):
            return argv[index + 1].strip().rstrip("/") or None
    return None


def _fan_gpio_argument() -> int | None:
    """The `--fan-gpio` this install was given, or None if it said nothing.

    Same hand-parse and the same "None means leave it alone" rule as
    `--head`: a re-install that does not mention it must leave a machine's fan
    exactly as it was.
    """
    argv = sys.argv[1:]
    raw: str | None = None
    for index, argument in enumerate(argv):
        if argument.startswith("--fan-gpio="):
            raw = argument.split("=", 1)[1].strip()
        elif argument == "--fan-gpio" and index + 1 < len(argv):
            raw = argv[index + 1].strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError as error:
        raise InstallError(f"--fan-gpio wants a pin number, not {raw!r}.") from error


def _capabilities_argument() -> list[str] | None:
    """The `--capabilities` this install was given, or None if it said nothing.

    Same hand-parse as `_head_argument`, for the same reason, and safe through
    both re-execs for the same reason too: `become_root` re-execs with
    `*sys.argv[1:]` and `hand_off_to` comes back as the same module, which is
    exactly what `--head` already relies on. Unlike `--role`, this only
    parameterises the flow rather than selecting it, so argv is trust enough.

    An unrecognised name is refused here rather than dropped. `config` warns and
    ignores when *reading* the marker, because a machine that already has one
    must keep working; but a person typing the flag now is better told that
    `--capabilities=gaming,infrence` gave them a node that serves no models.
    """
    argv = sys.argv[1:]
    raw: str | None = None
    for index, argument in enumerate(argv):
        if argument.startswith("--capabilities="):
            raw = argument.split("=", 1)[1]
            break
        if argument == "--capabilities" and index + 1 < len(argv):
            raw = argv[index + 1]
            break
    if raw is None:
        return None

    named = [word.strip().lower() for word in raw.replace(",", " ").split()]
    unknown = [word for word in named if word not in CAPABILITIES]
    if unknown:
        raise InstallError(
            f"unknown capability {', '.join(repr(one) for one in unknown)}. "
            f"Known: {', '.join(CAPABILITIES)}"
        )
    if not named:
        raise InstallError("--capabilities was given nothing to offer")
    return named


def _gaming_user_argument() -> str | None:
    """Whose session Sunshine will run in, from the flag or from sudo.

    Defaults to `SUDO_USER`, which is right almost always: the person running
    `./install.sh --gaming` on their own laptop is the person who will play on
    it. When that is empty — already root, or a container — the flag is
    required rather than guessed.

    Guessing uid 1000 was the alternative and is worse than failing: it writes a
    Sunshine configuration into the wrong home, and the symptom is a stream that
    connects and captures nothing, which looks like a Sunshine bug for an
    afternoon.
    """
    argv = sys.argv[1:]
    for index, argument in enumerate(argv):
        if argument.startswith("--gaming-user="):
            return argument.split("=", 1)[1].strip() or None
        if argument == "--gaming-user" and index + 1 < len(argv):
            return argv[index + 1].strip() or None
    return os.environ.get("SUDO_USER", "").strip() or None


def install_gaming() -> bool:
    """Everything a gaming node needs beyond the switch itself.

    In order: the switch's authorisation (existing), a render surface for
    Steam and Sunshine to use, Steam, Sunshine, an audio server for the stream
    to carry, Sunshine's own wiring back into the switch, and then Steam
    actually running - which, until it had a unit, nothing ever did. Each step is
    independent and degrades honestly — "Steam installed, Sunshine did not" is
    a real, reportable state, not a reason to abort the rest of the install.

    Audio goes before the prep command deliberately: that step is what leaves
    Sunshine running, and Sunshine picks its capture device at startup.
    """
    if not system.systemd_is_running():
        warn("no systemd here, so the gaming switch was not installed.")
        info("A real node would get a unit that hands its GPU to a game.")
        return False

    install_gaming_rule()
    render.install()
    install_steam()
    install_sunshine()
    install_audio()
    configure_sunshine_prep_command()
    # After the render surface and the account's environment, which it needs
    # to have somewhere to draw.
    steam.converge_steam_session(start=True)
    return True


def main() -> int:
    """Install a node: what it was declared to do, and the units that keep it doing so."""
    configure_console_logging()
    os.chdir(repo_root())

    try:
        check_invocation()

        step("Checking prerequisites")
        check_prerequisites()
        # Only a node that will serve a model cares whether there is a card in
        # this machine. Asking on a client is how a Raspberry Pi gets told to
        # go install an NVIDIA driver.
        if is_inference_node():
            check_gpu()

        become_root(ENTRY)

        # Before relocating, so the copy that is handed off to finds the machine
        # already joined and does nothing. Spending the key twice is harmless;
        # asking a person to approve a browser login twice is not.
        step("Joining the tailnet")
        ensure_tailnet()

        if needs_relocation():
            step("Preparing the service account")
            account = ensure_service_account()

            step(f"Moving the deployment to {repo_root()}")
            hand_off_to(relocate(account), ENTRY)
            return 0  # unreachable: hand_off_to execs

        account = system.service_passwd()
        info(f"deployment at {repo_root()}, owned by '{account.pw_name}'")

        step("Building the environment")
        build_environment(ensure_uv_for_owner(account))

        # No migrations and no agent state: a node holds no database and runs
        # no agent. It serves a model, which is the whole difference.
        step("Recording what this machine is")
        ensure_data_directory(account)
        record_role(ROLE_NODE, account)
        if (head := _head_argument()) is not None:
            record_head(head, account)
        # Only when asked. A re-install that says nothing must leave a node
        # offering exactly what it offered before, the way `--head` does.
        if (offering := _capabilities_argument()) is not None:
            record_capabilities(offering, account)
        if is_gaming_node() and (player := _gaming_user_argument()) is not None:
            record_gaming_user(player, account)
        if is_client_node() and (source := _stream_host_argument()) is not None:
            record_stream_host(source, account)
        if (pin := _fan_gpio_argument()) is not None:
            record_fan_gpio(pin, account)

        # Everything below is a *capability*. `--role=node` on its own is the
        # smallest machine that can be reached, kept up to date and asked what
        # it is: a role marker, a head to report to, units and a deploy timer.
        # Each job a node does beyond that is declared, never assumed.
        #
        # This used to install the model server unconditionally, which was
        # fine while every node was an inference node and wrong the moment one
        # was not — an arm64 Raspberry Pi whose job is to *display* a stream
        # was still handed Ollama and a CUDA-shaped install it could not use.
        serving = False
        if is_inference_node():
            step("Installing the model server")
            serving = inference.install_inference_server()
            if serving:
                pull_model()

        if is_gaming_node():
            step("Installing the gaming switch")
            install_gaming()

        if is_client_node():
            step("Installing the client")
            install_client()

        step("Installing the updater")
        if not system.systemd_is_running():
            logger.info("\n%s\n", paint(BOLD, "Node install complete (without any units)."))
        else:
            changed = unit_files.install_units()
            install_node_rule()
            converge_node_control(changed)
            enable_deploy_timer()

            if serving:
                step("Waiting for the model server to answer")
                wait_for_endpoint()

            report_success()

        step("Registering with the head")
        registration.register_with_head()

        # Said on every path, including the one that installed no units at all.
        # The head's installer learned this the hard way: an early return that
        # skipped it was how a machine could finish an install perfectly and
        # never mention the one step a person still had to take.
        step("Checking what still needs a person")
        report_outstanding()
        return 0

    except InstallError as error:
        logger.error("\n%s %s\n", paint(RED, "error:"), error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
