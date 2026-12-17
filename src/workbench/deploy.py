"""Bring the running install up to date with `main`.

Invoked as `python -m workbench.deploy`, on a timer. Fetches, fast-forwards,
syncs dependencies, applies migrations, and restarts the service — so merging a
pull request is the whole deployment.

**Why polling rather than a webhook or a CI push.** The server has no public
ingress: it is reachable only over Tailscale, and `tailscale funnel` is ruled
out on purpose. GitHub therefore cannot reach in, and a GitHub Actions job
cannot SSH in either. A self-hosted runner would work but means registering a
long-lived credential and letting workflow code execute here. Polling needs no
inbound path, no secret, and no new daemon — just a systemd timer. The cost is
that a merge lands within the timer interval rather than instantly.

**Why a separate unit from the web service.** Restarting `workbench` from
inside `workbench` kills the process doing the restarting. Running under
`workbench-deploy.service` puts this in its own cgroup, so the restart it
triggers cannot kill it. Agent runs are already detached for the same reason,
so a deploy does not disturb one in flight.

Every step is a result rather than an exception, because most of the failures
here are ordinary conditions — a dirty checkout, a diverged branch, no network
— and they need to be reported into the journal, not raised into a traceback.
"""

import logging
import subprocess

from workbench.config.machine import is_node
from workbench.config.paths import repo_root
from workbench.config.service import host, port
from workbench.logs import configure_console_logging
from workbench.rollout import node_state, web_service
from workbench.rollout.acceptance import acceptance_is_outstanding, run_acceptance
from workbench.rollout.checkout import Advanced, advance_checkout
from workbench.rollout.commands import AlreadyCurrent, Deployed, DeployFailed, DeployResult
from workbench.rollout.rebuild import rebuild_and_restart
from workbench.rollout.web_service import converge_service

logger = logging.getLogger(__name__)


def deploy() -> DeployResult:
    """One deployment attempt. Safe to call when there is nothing to do."""
    advanced = advance_checkout()
    if not isinstance(advanced, Advanced):
        if isinstance(advanced, AlreadyCurrent):
            # Converge the units even with nothing to pull.
            #
            # A change to the *deployer* only takes effect on the deploy after
            # the one that delivered it: this process imported its own code
            # before pulling, so the run that brings in a new install step is
            # the last run that does not perform it. Without this line the new
            # step then waits for an unrelated commit to come along, and in the
            # meantime the machine is running code whose install half never
            # happened.
            #
            # Installing is idempotent and compares rendered content before
            # writing, so on the overwhelmingly common no-op tick this reads
            # four templates and does nothing. That also makes it
            # self-healing: a unit or rule deleted by hand comes back.
            failure = web_service.refresh_units()
            if failure is not None:
                return failure

            # A node's own convergence, on every tick and for the same
            # reason: state, not events. It also re-registers, which is what
            # keeps `nodes.last_seen_at` a heartbeat — a node that stopped
            # deploying is the one failure a head can notice by itself, since
            # nothing here polls.
            if is_node():
                failure = node_state.converge_node()
                if failure is not None:
                    return failure
                return advanced

            # And converge acceptance, for the same reason and a sharper one.
            # Acceptance used to run only on the tick that advanced the
            # checkout — so a deploy that pulled a commit and then failed
            # afterwards left that commit reported on by nobody, and every
            # later tick was AlreadyCurrent and skipped it. The status never
            # arrives, promotion waits forever, and nothing on the machine
            # looks wrong: the service is healthy and serving the new code.
            #
            # Observed exactly once, which was enough. See docs/learning-notes.
            #
            # The restart is the third step with this shape, and the one with
            # the worst symptom: new code and new units on disk, an old process
            # still serving, and nothing anywhere looking wrong. Converged the
            # same way — from what the service *is*, not from what this tick
            # happened to do. Both are about the app, which a node has not got.
            failure = converge_service()
            if failure is not None:
                return failure

            if acceptance_is_outstanding():
                logger.info("Acceptance has not reported on this revision yet")
                run_acceptance()
        return advanced

    failure = rebuild_and_restart()
    if failure is not None:
        return failure

    if not is_node():
        run_acceptance()
    return Deployed(advanced.revision)


def main() -> int:
    """Deploy once, and say how it went."""
    configure_console_logging()

    if not (repo_root() / ".git").exists():
        logger.error("%s is not a git checkout; nothing to deploy.", repo_root())
        return 1

    try:
        result = deploy()
    except subprocess.TimeoutExpired as error:
        logger.error("Deploy timed out running %s", error.cmd)
        return 1

    match result:
        case AlreadyCurrent(revision):
            logger.info("Already up to date at %s.", revision)
            return 0
        case Deployed(revision):
            logger.info(
                "Deployed %s. Service restarted and listening on %s:%s.",
                revision,
                host(),
                port(),
            )
            return 0
        case DeployFailed(step, message):
            logger.error("Deploy failed while %s:\n%s", step, message)
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
