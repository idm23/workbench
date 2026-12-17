"""The check of a deployed revision that is reported to GitHub."""

import logging
from pathlib import Path

from workbench.config.paths import data_dir, repo_root, restore_from
from workbench.rollout import commands
from workbench.rollout.commands import read_marker, write_marker

logger = logging.getLogger(__name__)


#: Acceptance drives the app over HTTP and reports to GitHub; generous so a
#: slow check never looks like a failed deploy.
ACCEPTANCE_TIMEOUT_SECONDS = 600
#: staging_acceptance.py's exit code for "the checks ran, the verdict did not
#: reach GitHub". Kept in step with EXIT_NOT_REPORTED there.
ACCEPTANCE_EXIT_NOT_REPORTED = 3
#: The revision acceptance last reported a verdict on to GitHub.
ACCEPTANCE_MARKER = "acceptance-reported"


def acceptance_marker() -> Path:
    """The file naming the last revision reported on."""
    return data_dir() / ACCEPTANCE_MARKER


def acceptance_is_outstanding() -> bool:
    """Whether this revision still owes GitHub a verdict.

    Read from a local file rather than by asking GitHub. An outbound GET every
    five minutes to answer "did I already do this" would be a network round
    trip on the overwhelmingly common tick where the answer is no, and it would
    make the deploy depend on GitHub being reachable to decide it has nothing
    to do.

    Returns
    -------
    bool
        Whether it does.
    """
    if restore_from() is None:
        return False

    return read_marker(ACCEPTANCE_MARKER) != commands.current_revision()


def record_acceptance_reported(revision: str) -> None:
    """Write down that a revision has been reported on.

    Parameters
    ----------
    revision : str
        The commit.
    """
    write_marker(ACCEPTANCE_MARKER, revision)


def run_acceptance() -> None:
    """Where the data is disposable: exercise what just deployed, and report it.

    **Gated on `restore_from()`, not on being a non-production instance.**
    Acceptance drives the app over HTTP and creates records as it goes, so it
    can only run where losing data is fine. An instance that replaces its whole
    database from a snapshot on every deploy is exactly that, and nothing else
    is — so the same setting that makes staging disposable is the one that
    makes running this against it safe.

    Testing `instance()` instead would mean any second install gets its data
    quietly mutated by a deploy. That is not hypothetical: it is how this was
    found, when the CI instance's seeded rows were rewritten mid-test.

    Deliberately does not change the deploy's own result. Failing acceptance is
    not a failed *deploy* — the code is installed and running, which is exactly
    the state someone needs in order to go and look at what broke. What it does
    instead is post a red commit status, which is what stops promotion.

    Runs as the checkout's owner rather than as root: it opens the database,
    and SQLite would leave root-owned WAL files beside it that the
    unprivileged service could then not write.
    """
    if restore_from() is None:
        return

    script = repo_root() / "scripts" / "staging_acceptance.py"
    if not script.is_file():
        logger.warning("No acceptance script at %s; skipping.", script)
        return

    logger.info("Running staging acceptance")
    result = commands.run_step(
        [str(commands.python()), str(script)],
        as_owner=True,
        timeout=ACCEPTANCE_TIMEOUT_SECONDS,
    )
    logger.info("%s", (result.stdout or result.stderr).strip())

    if result.returncode == ACCEPTANCE_EXIT_NOT_REPORTED:
        logger.warning(
            "Acceptance ran but its verdict never reached GitHub — check "
            "WORKBENCH_GITHUB_TOKEN in /etc/workbench/env. Promotion waits on that "
            "status, so it will stall with nothing obviously wrong."
        )
        # Deliberately not recorded, so the next tick tries again. This is the
        # one outcome that is worth retrying: the verdict exists and simply did
        # not arrive, which a restored token fixes with no other action.
        return

    record_acceptance_reported(commands.current_revision())

    if result.returncode != 0:
        logger.warning(
            "Staging acceptance failed. The deploy itself succeeded; the red commit "
            "status is what blocks promotion."
        )
