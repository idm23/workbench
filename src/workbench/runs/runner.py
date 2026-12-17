"""The detached process that actually runs a task.

Invoked as `python -m workbench.runs.runner <run_id>` against a run row that
already exists. Nothing here is reachable from the web process: the runner owns
persistence, the web tier is a pure reader, and the only thing passed between
them is a row id.

That split is not tidiness. Agent runs outliving the web process is a
prerequisite rather than a nicety, because deploys land on a timer with nobody
watching — see CLAUDE.md's self-deployment trap. Every interesting thing this
process learns is committed to `run_events` as it happens, so a run that is
killed halfway is still legible afterwards, and a phone that reconnects can
replay what it missed.

The one thing this module must never do is exit without recording an outcome.
A run stuck in `running` with a pid that no longer exists holds a concurrency
slot forever and tells whoever reads it nothing.
"""

import asyncio
import logging
import os
import sys
from collections.abc import Sequence

from sqlalchemy.orm import Session

from workbench.agents.registry import UnknownBackend, get_backend
from workbench.config.agent import agent_environment
from workbench.database.db import session_scope
from workbench.database.models import Run
from workbench.database.states import RunEventKind, RunStatus
from workbench.runs.driving import drive
from workbench.runs.preparing import NotPrepared, prepare
from workbench.runs.recording import record
from workbench.runs.store import append_event, finish_run, mark_running

logger = logging.getLogger(__name__)


def execute(db: Session, run: Run) -> Run:
    """One run, start to finish, always ending in a recorded outcome.

    Parameters
    ----------
    db : Session
        The database session.
    run : Run
        The run.

    Returns
    -------
    Run
        The run.
    """
    mark_running(db, run)
    # An unknown backend spends nothing and says so in a moment, when
    # `prepare` refuses it by name.
    backend = get_backend(run.backend)
    spends = "" if isinstance(backend, UnknownBackend) else f", {backend.billing_notice}"
    append_event(db, run.id, RunEventKind.NOTICE, {"text": f"Backend {run.backend}{spends}."})

    prepared = prepare(db, run)
    if isinstance(prepared, NotPrepared):
        return finish_run(db, run, RunStatus.FAILED, error=prepared.message)

    try:
        ending = asyncio.run(drive(db, run.id, prepared))
    except Exception as exc:
        # Nothing above should raise; a backend returns its failures. If one
        # does anyway, the run must still stop being `running` — an unrecorded
        # run holds a concurrency slot forever and explains nothing.
        logger.exception("Run %s crashed.", run.id)
        return finish_run(db, run, RunStatus.FAILED, error=f"The runner crashed: {exc}")

    return record(db, run, ending)


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point. One argument: the id of a run row that already exists.

    Applying the agent environment here, once, is what makes the billing
    decision in `config/agent.py` real. Every backend inherits this process's
    environment, so stripping metered-API credentials at the single point they
    all pass through beats asking each backend to remember.

    Parameters
    ----------
    argv : Sequence[str] | None, default None
        The command line, without the program's name.

    Returns
    -------
    int
        The exit code.
    """
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or not args[0].isdigit():
        logger.error("Usage: python -m workbench.runs.runner <run_id>")
        return 2

    # Compute the policy against the environment as it stands, then apply only
    # what it removed. Clearing first and rebuilding is the obvious spelling
    # and is wrong: `agent_environment()` reads `os.environ`, so it would see
    # an empty one and hand back nothing — taking HOME with it, which under a
    # subscription is exactly where the credential lives.
    permitted = agent_environment()
    for name in set(os.environ) - set(permitted):
        del os.environ[name]
    os.environ.update(permitted)

    run_id = int(args[0])
    with session_scope() as db:
        run = db.get(Run, run_id)
        if run is None:
            logger.error("No run with id %s.", run_id)
            return 1
        if run.status is not RunStatus.QUEUED:
            # Refusing rather than reconciling, as the deployer does. Two
            # processes driving one run would interleave their events and
            # both write an outcome.
            logger.error("Run %s is %s, not queued.", run_id, run.status.value)
            return 1
        execute(db, run)
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    sys.exit(main())
