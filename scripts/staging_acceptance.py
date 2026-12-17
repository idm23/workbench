#!/usr/bin/env python
"""Exercise the staging install, and report the verdict back to GitHub.

    uv run scripts/staging_acceptance.py
    uv run scripts/staging_acceptance.py --no-report   # local, no commit status

Run on the server after a staging deploy. Staging holds a snapshot of
production's database, migrated by the deploy that just finished, so this is
the only place a revision meets real rows before the machine you depend on
does.

The result is posted as a commit status on the revision staging is sitting at.
That is an **outbound** call, which is the whole reason this design works: the
server has no public ingress, so GitHub cannot ask how staging went — the
server has to tell it. The same constraint is why deploys poll.

A status named `staging-acceptance` is what branch protection on `main` waits
for, so a commit that has never run here cannot be promoted.
"""

import argparse
import logging
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from workbench.config.paths import repo_root
from workbench.config.secrets import github_token
from workbench.config.service import host, instance, port, service_name
from workbench.database.db import get_session_factory
from workbench.database.models import Project, Run, Task, User
from workbench.git.revision import head_revision
from workbench.health.page import PAGE_STATUS_TIMEOUT_SECONDS
from workbench.logs import BOLD, GREEN, RED, YELLOW, configure_console_logging, paint

logger = logging.getLogger(__name__)

API_ROOT = "https://api.github.com"
STATUS_CONTEXT = "staging-acceptance"
REPO_SLUG = "idm23/workbench"

#: The checks ran but their verdict never reached GitHub — a missing or expired
#: token, or no network. Distinct from 1 (a check failed) because the remedy is
#: completely different, and because a stalled promotion with everything green
#: is otherwise a confusing thing to walk into.
EXIT_NOT_REPORTED = 3

#: How long a page may take before it counts as not rendering. Deliberately
#: longer than the setup probe the first page after a restart waits on: that
#: page is allowed to be up to `PAGE_STATUS_TIMEOUT_SECONDS` late by design, and
#: when the two were equal a cold probe on a busy machine failed "index renders"
#: on a page that then rendered fine (2acc652, homebox-core, 2026-12-13).
PAGE_PATIENCE_SECONDS = PAGE_STATUS_TIMEOUT_SECONDS + 15.0


@dataclass
class Results:
    passed: int = 0
    failures: list[str] = field(default_factory=list)

    def check(self, description: str, condition: bool, detail: str = "") -> bool:
        """Record whether one thing about the deployment holds.

        Parameters
        ----------
        description : str
            What is being checked.
        condition : bool
            Whether it held.
        detail : str, default ''
            What to add to the message if it did not.

        Returns
        -------
        bool
            `condition`.
        """
        if condition:
            logger.info("  %s   %s", paint(GREEN, "ok"), description)
            self.passed += 1
            return True
        logger.error("  %s %s%s", paint(RED, "FAIL"), description, f" — {detail}" if detail else "")
        self.failures.append(description)
        return False

    def note(self, message: str) -> None:
        """Say something that is neither a pass nor a failure.

        Parameters
        ----------
        message : str
            What to say.
        """
        logger.warning("  %s %s", paint(YELLOW, "note"), message)


def revision() -> str:
    """The commit the checkout is on — what the status gets attached to."""
    return head_revision(short=False)


def check_service(results: Results) -> None:
    """The app is up, and up because of the deploy rather than a restart loop.

    Parameters
    ----------
    results : Results
        Where to record what was found.
    """
    base = f"http://{host()}:{port()}"
    try:
        healthz = httpx.get(f"{base}/healthz", timeout=5.0)
        results.check("service answers /healthz", healthz.status_code == 200)
    except httpx.HTTPError as error:
        results.check("service answers /healthz", False, str(error))
        return

    # The deploy moved the checkout and restarted the service. Those are two
    # separate things, and until /healthz reported a revision there was no way
    # to confirm the second followed the first — a service serving older code
    # answers /healthz exactly as happily as one serving the new code.
    served = healthz.json().get("revision", "")
    expected = head_revision()
    results.check(
        "the running service is on the deployed revision",
        served == expected,
        f"serving {served or 'unknown'}, checkout is {expected}",
    )

    # NRestarts climbing means the unit is crash-looping, which Restart=always
    # will happily hide behind a healthy-looking answer between attempts.
    restarts = subprocess.run(
        ["systemctl", "show", "-p", "NRestarts", "--value", service_name()],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    results.check(
        "service is not restart-looping",
        restarts in ("", "0"),
        f"NRestarts={restarts}",
    )


def check_restored_data(results: Results) -> None:
    """The production snapshot survived being migrated.

    This is the point of staging. Counting rows is not much of a test on its
    own, but these rows arrived through a real migration of real production
    data, which is the step that cannot be rehearsed anywhere else.

    Parameters
    ----------
    results : Results
        Where to record what was found.
    """
    session = get_session_factory()()
    try:
        users = session.query(User).count()
        projects = session.query(Project).count()
        tasks = session.query(Task).count()
        runs = session.query(Run).count()
    finally:
        session.close()

    logger.info(
        "    restored: %d users, %d projects, %d tasks, %d runs", users, projects, tasks, runs
    )
    results.check("the restored database has rows in it", users > 0)

    if projects == 0:
        results.note("no projects in the snapshot; the render check below proves less than usual")


def check_pages_render(results: Results) -> None:
    """Every page real data can reach still renders after migrating.

    A migration that leaves a column the templates read as NULL produces a 500
    on exactly one record's page and none of the others, which no row count
    would catch.

    Pages are discovered by following links rather than built from route
    patterns, so this checks what the deployed revision actually serves. A
    route that does not exist yet is simply never linked to and never probed,
    and starts being covered on its own the commit it ships.

    Parameters
    ----------
    results : Results
        Where to record what was found.
    """
    base = f"http://{host()}:{port()}"
    session = get_session_factory()()
    try:
        user_ids = [row.id for row in session.query(User).all()]
    finally:
        session.close()

    def status_of(client: httpx.Client, path: str) -> int:
        """A connection error is a failing page, not an exception.

        Every check here has to produce a verdict: this script's whole job is
        to report one, and a traceback would leave the pull request with no
        status at all rather than a red one.
        """
        try:
            return client.get(path).status_code
        except httpx.HTTPError:
            return 0

    with httpx.Client(
        base_url=base, timeout=PAGE_PATIENCE_SECONDS, follow_redirects=True
    ) as client:
        results.check("index renders", status_of(client, "/") == 200)

        broken = [i for i in user_ids if status_of(client, f"/users/{i}") != 200]
        results.check("every user page renders", not broken, f"failed: {broken}")

        linked = sorted(_linked_paths(client, [f"/users/{i}" for i in user_ids]))
        broken = [path for path in linked if status_of(client, path) != 200]
        results.check(
            f"every linked page renders ({len(linked)} found)",
            not broken,
            f"failed: {broken}",
        )


def _linked_paths(client: httpx.Client, pages: Sequence[str]) -> set[str]:
    """Internal links found on the given pages, as a user would reach them."""
    found: set[str] = set()
    for page in pages:
        try:
            html = client.get(page).text
        except httpx.HTTPError:
            continue
        for fragment in html.split('href="')[1:]:
            path = fragment.split('"', 1)[0]
            # Relative links only: external ones are GitHub's problem.
            if path.startswith("/") and not path.startswith("//"):
                found.add(path)
    return found


def check_schema_at_head(results: Results) -> None:
    """Staging is running the migrations this commit ships, not older ones.

    Parameters
    ----------
    results : Results
        Where to record what was found.
    """
    alembic = repo_root() / ".venv" / "bin" / "alembic"
    result = subprocess.run(
        [str(alembic), "check"], cwd=repo_root(), capture_output=True, text=True, check=False
    )
    results.check(
        "schema matches the models",
        result.returncode == 0,
        (result.stderr or result.stdout).strip()[:200],
    )


def report(sha: str, success: bool, summary: str) -> bool:
    """Post the commit status. Returns whether GitHub accepted it.

    Parameters
    ----------
    sha : str
        The commit to attach it to.
    success : bool
        Whether staging passed.
    summary : str
        One line, shown beside the commit.

    Returns
    -------
    bool
        Whether GitHub accepted it.
    """
    token = github_token()
    if token is None:
        logger.error(
            "No WORKBENCH_GITHUB_TOKEN, so the result cannot be reported. "
            "The status is what branch protection on main waits for."
        )
        return False

    try:
        response = httpx.post(
            f"{API_ROOT}/repos/{REPO_SLUG}/statuses/{sha}",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "User-Agent": "workbench",
            },
            json={
                "state": "success" if success else "failure",
                "context": STATUS_CONTEXT,
                "description": summary[:140],
            },
            timeout=20.0,
        )
    except httpx.HTTPError as error:
        logger.error("Could not reach GitHub to report the result: %s", error)
        return False

    if response.status_code != 201:
        logger.error("GitHub returned %s posting the status.", response.status_code)
        return False
    return True


def main() -> int:
    """Check staging, and report the verdict to GitHub unless told not to."""
    configure_console_logging()
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--no-report",
        action="store_true",
        help="run the checks without posting a commit status",
    )
    arguments = parser.parse_args()

    if instance() == "":
        logger.error(
            "This is the production instance. Acceptance runs against staging, which\n"
            "holds a disposable copy of this database — running it here would prove\n"
            "nothing and report a status for the wrong install."
        )
        return 2

    sha = revision()
    logger.info("%s", paint(BOLD, f"Staging acceptance for {sha[:7]} on :{port()}"))

    results = Results()
    try:
        check_service(results)
        check_schema_at_head(results)
        check_restored_data(results)
        check_pages_render(results)

        # The HTTP behaviour itself is already covered by smoke_test.py;
        # running it here rather than reimplementing keeps one definition of
        # "the app works".
        smoke = subprocess.run(
            [
                str(repo_root() / ".venv" / "bin" / "python"),
                str(Path(__file__).parent / "smoke_test.py"),
                "--base-url",
                f"http://{host()}:{port()}",
            ],
            check=False,
        )
        results.check("smoke test passes against staging", smoke.returncode == 0)
    except Exception as error:
        # Broad on purpose, and the reason is the whole design: an unhandled
        # exception here would leave the pull request with no status rather
        # than a red one, and "no status" is indistinguishable from "staging
        # has not run yet". A crash is a failure and has to be reported as one.
        logger.exception("Acceptance crashed")
        results.check(f"acceptance completed without crashing ({type(error).__name__})", False)

    success = not results.failures
    summary = (
        f"{results.passed} checks passed"
        if success
        else f"{len(results.failures)} failed: {', '.join(results.failures)[:100]}"
    )
    logger.info("\n%s", paint(BOLD if success else RED, summary))

    if arguments.no_report:
        return 0 if success else 1

    # Distinguished from a failing check on purpose. "Acceptance failed" when
    # every check passed and only the report did not send sends someone looking
    # at the wrong thing — the fix for this is a token, not a code change.
    if not sha:
        logger.error("Could not determine the revision, so nothing was reported.")
        return EXIT_NOT_REPORTED
    if not report(sha, success, summary):
        logger.error(
            "The checks %s, but the result could not be reported. Promotion waits on\n"
            "that status, so it will stall until this is fixed.",
            "passed" if success else "failed",
        )
        return EXIT_NOT_REPORTED

    logger.info("Reported %s to GitHub as %s.", STATUS_CONTEXT, "success" if success else "failure")
    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
