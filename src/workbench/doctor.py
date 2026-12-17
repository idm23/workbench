"""What a person still has to do by hand, and whether they have done it.

Workbench's reproducibility rule says a fresh machine, a clone, and
`./install.sh` produce a running service — and that anything which genuinely
cannot be automated belongs in that script's output rather than in a document.
Two things qualify. Joining a tailnet needs a browser login against an account
no script can know, and so does minting the agent's subscription credential.

This module is the other half of that bargain. The installer names those steps;
this says whether they are done, and it is re-runnable, because the answer
changes long after the install — a credential expires, a `tailscale serve`
mapping is reset, a deploy key is revoked. The failure it exists to prevent is
the one that already happened here: a server that installed and deployed
perfectly, then failed every run at authentication, with nothing anywhere
saying why.

Three rules shape what is below.

**A check that cannot be made is not a failure.** `UNKNOWN` is a distinct state
from `FAIL` and it never sets the exit code, because a warning that fires when
the checker itself breaks is one people learn to ignore — and then miss the
real one.

**Nothing returns early.** A doctor that stopped at the first problem would
hide the second, and these problems arrive together: a machine that has not
been authenticated has usually not had its deploy key added either.

**Every failure carries a command.** `fix` is argv a person can run, not prose
about what they should arrange. That is the difference between this and the
documentation it replaces.
"""

import json
import logging
import os
import sys
from collections.abc import Callable, Sequence

from workbench.config.machine import (
    is_client_node,
    is_external,
    is_gaming_node,
    is_inference_node,
    is_node,
)
from workbench.config.paths import repo_root
from workbench.config.runs import default_agent_backend
from workbench.config.service import deployment_root, instance, service_account
from workbench.health import probes
from workbench.health.agent import (
    check_agent_credential,
    check_remote_control_login,
    check_remote_control_unit,
)
from workbench.health.client import (
    check_bluetooth,
    check_client_audio,
    check_client_installed,
    check_client_unit,
    check_fan_control,
    check_stream_host,
)
from workbench.health.gaming import (
    check_display_never_blanks,
    check_render_session,
    check_steam,
    check_stream_encoder,
    check_sunshine,
    check_sunshine_paired,
)
from workbench.health.github import (
    check_deploy_key,
    check_git_identity,
    check_github_token,
    check_github_token_works,
    check_owner_github_tokens,
)
from workbench.health.head import (
    check_head,
    check_inference_node,
    check_notification_keys,
    check_snapshot_source,
)
from workbench.health.inference import INFERENCE_BACKEND, check_gpu, check_inference_endpoint
from workbench.health.machine import (
    check_agent_state,
    check_deployment,
    check_disk_allocated,
    check_home_directory,
)
from workbench.health.network import (
    check_home_ssh_route,
    check_home_tailnet,
    check_tailnet,
    check_tailscale_serve,
)
from workbench.health.records import Check, CheckState
from workbench.jsontypes import JsonObject
from workbench.logs import BOLD, GREEN, RED, YELLOW, configure_console_logging, paint

logger = logging.getLogger(__name__)


#: Additional questions asked only of a node declared for gaming, on top of
#: everything every other node already answers. A node that never said
#: `--capabilities=inference,gaming` gets none of these — the same reasoning
#: that keeps `check_inference_node` off a head that never asked for one.
GAMING_CHECKS = (
    check_steam,
    check_sunshine,
    check_render_session,
    check_display_never_blanks,
    check_sunshine_paired,
    check_stream_encoder,
)
CLIENT_CHECKS = (
    check_client_installed,
    check_stream_host,
    check_client_unit,
    check_client_audio,
    check_bluetooth,
    check_fan_control,
)
HEAD_CHECKS = (
    check_deployment,
    check_home_directory,
    check_agent_credential,
    check_agent_state,
    check_remote_control_unit,
    check_remote_control_login,
    check_git_identity,
    check_snapshot_source,
    check_deploy_key,
    check_github_token,
    check_github_token_works,
    check_owner_github_tokens,
    check_notification_keys,
    check_tailnet,
    check_tailscale_serve,
    check_disk_allocated,
)
#: What a node is asked instead. Most of the list above is about work a node
#: does not do: it holds no credential because it runs no agent, makes no
#: commits, opens no pull requests, and publishes no web app. Answering those
#: anyway would fill a node's report with failures that are all correct and
#: none actionable, which is the fastest way to teach someone to skim it.
#: What every node answers, whatever it was installed to do. Deliberately
#: small: a node is a machine that can be reached, kept up to date and asked
#: what it is. Everything else is a capability and has its own list.
NODE_CHECKS = (
    check_deployment,
    check_home_directory,
    check_tailnet,
    check_head,
    check_disk_allocated,
)
#: What an external machine is asked. No deployment, no account, no head to
#: report to: only whether it can get home, which is the one thing it is for.
EXTERNAL_CHECKS = (
    check_home_tailnet,
    check_home_ssh_route,
)
#: Asked only of a node declared for `inference`. These used to be in
#: `NODE_CHECKS`, which meant a client node with no GPU and no model server
#: reported a missing card and a dead endpoint - both correct, neither
#: actionable, which is the fastest way to teach someone to skim the one
#: report that matters.
INFERENCE_CHECKS = (
    check_gpu,
    check_inference_endpoint,
)


def checks_for_this_machine() -> tuple[Callable[[], Check], ...]:
    """Which list applies here. See `config.machine.role()` for how that is decided.

    The head gains one question only when it is configured to use a local
    model: whether a node will answer. Asking it unconditionally would put a
    warning about worker nodes on every machine that has never wanted one.
    """
    if is_external():
        return EXTERNAL_CHECKS
    if is_node():
        checks = NODE_CHECKS
        if is_inference_node():
            checks = (*checks, *INFERENCE_CHECKS)
        if is_gaming_node():
            checks = (*checks, *GAMING_CHECKS)
        if is_client_node():
            checks = (*checks, *CLIENT_CHECKS)
        return checks
    if default_agent_backend() == INFERENCE_BACKEND:
        return (*HEAD_CHECKS, check_inference_node)
    return HEAD_CHECKS


#: The checks that need to reach the network, skipped by `--offline`.
#:
#: `github-token` is deliberately not here. Whether the token is installed at
#: all is answerable from the filesystem, and it needs to be, because the page
#: banner probes with `--offline` — a machine that cannot open pull requests
#: should say so on every page, not only to whoever thinks to run the doctor.
NETWORK_CHECKS = frozenset(
    {"deploy-key", "github-token-works", "github-owner-tokens", "inference-node"}
)


def run_checks(*, network: bool = True) -> list[Check]:
    """Every check, in order. Never raises; a broken check is `UNKNOWN`.

    Parameters
    ----------
    network : bool, default True
        Whether to include the checks that need the network.

    Returns
    -------
    list[Check]
        The results.
    """
    results = []
    for check in checks_for_this_machine():
        try:
            result = check()
        except Exception:
            # A doctor that crashes tells you less than one that says it could
            # not tell. The traceback still reaches the journal.
            logger.exception("check %s could not be completed", check.__name__)
            results.append(
                Check(
                    key=check.__name__.removeprefix("check_").replace("_", "-"),
                    title=check.__name__,
                    state=CheckState.UNKNOWN,
                    detail="This check could not be completed.",
                )
            )
            continue
        if not network and result.key in NETWORK_CHECKS:
            continue
        results.append(result)
    return results


# --- Reporting ----------------------------------------------------------------

#: How each state is painted and labelled. The label is padded to one width so
#: the details line up down the page, which is what makes a list of eight
#: checks scannable rather than something to read.
_PRESENTATION = {
    CheckState.OK: (GREEN, "ok  "),
    CheckState.WARN: (YELLOW, "warn"),
    CheckState.FAIL: (RED, "FAIL"),
    CheckState.UNKNOWN: (YELLOW, "?   "),
}


def report(checks: Sequence[Check]) -> None:
    """Print every check, then repeat only the ones with something to do.

    The repetition is deliberate. The list above is the state of the machine;
    the list below is a to-do list someone can work through without picking
    the actionable lines back out of it.

    Parameters
    ----------
    checks : Sequence[Check]
        The checks' results.
    """
    account = probes.running_account().pw_name
    where = instance() or "production"
    logger.info("\n%s", paint(BOLD, f"==> Workbench doctor ({where}, as {account})"))

    for check in checks:
        colour, label = _PRESENTATION[check.state]
        logger.info("    %s  %s", paint(colour, label), check.title)
        logger.info("          %s", check.detail)

    outstanding = [check for check in checks if check.state in (CheckState.FAIL, CheckState.WARN)]
    if not outstanding:
        return

    logger.info("\n%s", paint(BOLD, "==> What is left to do"))
    for check in outstanding:
        logger.info("    %s", check.title)
        # Not every outstanding thing is a single command — a deploy key is a
        # public half to paste into a browser, which lives in the detail. This
        # deliberately does not filter on `fix`: a FAIL silently missing from
        # the list of things to do is worse than a slightly longer list.
        logger.info("        %s", paint(BOLD, check.fix) if check.fix else check.detail)


def as_payload(checks: Sequence[Check]) -> JsonObject:
    """The machine-readable form, read by the web tier over a process boundary.

    Parameters
    ----------
    checks : Sequence[Check]
        The checks' results.

    Returns
    -------
    JsonObject
        The results, as JSON.
    """
    return {
        "instance": instance() or "production",
        "account": probes.running_account().pw_name,
        "checks": [
            {
                "key": check.key,
                "title": check.title,
                "state": check.state.value,
                "detail": check.detail,
                "fix": check.fix,
            }
            for check in checks
        ],
    }


# --- Entry point --------------------------------------------------------------

FLAGS = ("--json", "--offline", "--login")


def _login() -> int:
    """Hand over to whatever signs the configured backend in.

    An `execv` rather than a subprocess: this is an interactive browser login,
    and putting a parent process between a person and a terminal that wants to
    draw a prompt has no upside.
    """
    from workbench.agents.registry import UnknownBackend, get_backend

    backend = get_backend()
    if isinstance(backend, UnknownBackend):
        logger.error("%s %s", paint(RED, "error:"), backend.message)
        return 1

    command = backend.credential_status().login_command
    if not command:
        logger.error(
            "%s The %s backend cannot be signed in from here.", paint(RED, "error:"), backend.name
        )
        return 1

    account = probes.running_account()
    expected = service_account()
    if repo_root() == deployment_root() and account.pw_name != expected:
        # The credential lands in whichever home this runs from, and the unit
        # reads the service account's. Signing in as the wrong user produces a
        # credential nothing will ever use, and a doctor that still says FAIL.
        logger.error(
            "%s This is %s's deployment, but you are %s. Sign in as the account the units run as:\n"
            "       sudo -iu %s %s -m workbench.doctor --login",
            paint(RED, "error:"),
            expected,
            account.pw_name,
            expected,
            sys.executable,
        )
        return 1

    logger.info("Handing over to: %s\n", " ".join(command))
    try:
        os.execv(command[0], list(command))
    except OSError as error:
        logger.error("%s could not run %s: %s", paint(RED, "error:"), command[0], error)
        return 1


def main(argv: Sequence[str] | None = None) -> int:
    """Run the checks the command line asks for, and print what they found.

    Parameters
    ----------
    argv : Sequence[str] | None, default None
        The command line, without the program's name.

    Returns
    -------
    int
        1 if a check failed, 2 for an option it does not know, otherwise 0.
    """
    arguments = list(sys.argv[1:] if argv is None else argv)
    unknown = [argument for argument in arguments if argument not in FLAGS]
    if unknown:
        configure_console_logging()
        logger.error("%s unknown option %s", paint(RED, "error:"), unknown[0])
        logger.info("usage: python -m workbench.doctor [--json] [--offline] [--login]")
        return 2

    as_json = "--json" in arguments

    if as_json:
        # stdout is the interface in this mode, so logging goes to stderr. A
        # library warning on the wrong stream would corrupt the payload, and
        # the caller parsing it is a web request that cannot ask what happened.
        logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="%(message)s")
    else:
        configure_console_logging()

    if "--login" in arguments:
        return _login()

    checks = run_checks(network="--offline" not in arguments)

    if as_json:
        sys.stdout.write(json.dumps(as_payload(checks)))
    else:
        report(checks)

    return 1 if any(check.failed for check in checks) else 0


if __name__ == "__main__":
    raise SystemExit(main())
