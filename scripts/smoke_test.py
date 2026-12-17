#!/usr/bin/env python
"""Verify a running Workbench actually works, end to end over HTTP.

    uv run scripts/smoke_test.py [--base-url URL]

Safe to run against an install with real data in it: everything it creates is
namespaced with a timestamp.

Uses httpx rather than curl partly for readability and partly because httpx
switches a 303 redirect to GET automatically. Doing that wrong with curl (by
passing -X POST, which forces the method through the redirect) silently turns
every check into a 405 and reports false failures.
"""

import argparse
import logging
import re
import time
from dataclasses import dataclass, field

import httpx

from workbench.logs import GREEN, RED, YELLOW, configure_console_logging, paint

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "http://127.0.0.1:8787"
STARTUP_TIMEOUT_SECONDS = 20.0


@dataclass
class Results:
    passed: int = 0
    failures: list[str] = field(default_factory=list)

    def record_pass(self, description: str) -> None:
        """Count a check that passed, and say so.

        Parameters
        ----------
        description : str
            What is being checked.
        """
        logger.info("  %s   %s", paint(GREEN, "ok"), description)
        self.passed += 1

    def check(self, description: str, expected: str, actual: str) -> bool:
        """Check that a page holds what it should.

        Parameters
        ----------
        description : str
            What is being checked.
        expected : str
            Text that must be in the page.
        actual : str
            The page.

        Returns
        -------
        bool
            Whether it was there.
        """
        if expected in actual:
            self.record_pass(description)
            return True
        condensed = " ".join(actual.split())[:200]
        logger.error("  %s %s", paint(RED, "FAIL"), description)
        logger.error("       wanted: %s", expected)
        logger.error("       got:    %s", condensed)
        self.failures.append(description)
        return False

    def check_absent(self, description: str, unwanted: str, actual: str) -> bool:
        """The mirror of check(), for things that must have disappeared.

        Deletion can only be verified this way: a page rendering successfully
        proves nothing if the row is still on it.

        Parameters
        ----------
        description : str
            What is being checked.
        unwanted : str
            Text that must not be in the page.
        actual : str
            The page.

        Returns
        -------
        bool
            Whether it was gone.
        """
        if unwanted not in actual:
            self.record_pass(description)
            return True
        logger.error("  %s %s", paint(RED, "FAIL"), description)
        logger.error("       still present: %s", unwanted)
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


def wait_until_healthy(client: httpx.Client) -> bool:
    """The service may still be starting, especially right after an install.

    Returns whether it ever answered, so the caller can record an unreachable
    service as a failed check instead of walking into a connection error on the
    next request.

    Parameters
    ----------
    client : httpx.Client
        A client for the app.

    Returns
    -------
    bool
        Whether it ever answered.
    """
    deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            if client.get("/healthz", timeout=2.0).status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    return False


def run(base_url: str) -> Results:
    """Drive the app through adding, changing and deleting everything a person can.

    Parameters
    ----------
    base_url : str
        Where the app is.

    Returns
    -------
    Results
        What passed and what failed.
    """
    results = Results()
    user_name = f"smoketest-{int(time.time())}"

    with httpx.Client(base_url=base_url, follow_redirects=True, timeout=15.0) as client:
        if not wait_until_healthy(client):
            # Report it rather than raising. This script is run by the
            # fresh-install test and by staging acceptance, both of which turn
            # its exit code into a verdict — a traceback there reads as "the
            # test is broken", not "the service is down".
            results.check(
                "service is reachable",
                "an HTTP response",
                f"nothing listening on {base_url} after {STARTUP_TIMEOUT_SECONDS:.0f}s",
            )
            return results

        results.check("health endpoint answers", '"status":"ok"', client.get("/healthz").text)
        results.check("user list renders", "Workbench", client.get("/").text)

        client.post("/users", data={"name": user_name})
        results.check("created user appears", user_name, client.get("/").text)

        results.check(
            "duplicate user rejected",
            "already a user called",
            client.post("/users", data={"name": user_name}).text,
        )

        # Find the user we just made, so the run is independent of any existing
        # data on the machine.
        links = re.findall(r"/users/\d+", client.get("/").text)
        if not links:
            results.check("found the new user's page", "a /users/<id> link", "none in the page")
            return results
        results.record_pass("found the new user's page")
        projects_url = f"{links[-1]}/projects"

        added = client.post(projects_url, data={"reference": "idm23/workbench"}).text
        results.check("project added", "idm23/workbench", added)
        if "without details" in added:
            # Unauthenticated GitHub allows 60 requests an hour, and the app
            # deliberately still saves the project. Exercising that path is a
            # pass, not a failure.
            results.note("GitHub metadata unavailable (rate limit?) — degrade path worked")

        results.check(
            "duplicate project rejected",
            "already has idm23/workbench",
            client.post(
                projects_url, data={"reference": "git@github.com:idm23/workbench.git"}
            ).text,
        )
        results.check(
            "bad reference rejected",
            "is not a GitHub repository",
            client.post(projects_url, data={"reference": "not a repo"}).text,
        )
        results.check(
            "unknown user is a 404",
            "404",
            str(client.get("/users/99999999").status_code),
        )

        _check_tasks(client, results)

    return results


def _check_tasks(client: httpx.Client, results: Results) -> None:
    """The task tree, on the project just added.

    Stops short of cloning: that pulls a repository over the network into
    `data/`, which is a lot of work to prove a button posts a form, and it
    would leave a clone behind on every staging acceptance run.
    """
    users = re.findall(r"/users/\d+", client.get("/").text)
    projects = re.findall(r"/projects/\d+", client.get(users[-1]).text)
    if not projects:
        results.check("found a project to add tasks to", "a /projects/<id> link", "none")
        return
    results.record_pass("found a project to add tasks to")

    project = projects[-1]
    tasks_url = f"{project}/tasks"

    results.check("project page renders", "Add a task", client.get(project).text)

    page = client.post(tasks_url, data={"title": "Smoke test task", "body": "detail"}).text
    results.check("task added", "Smoke test task", page)

    parents = re.findall(r"/tasks/(\d+)/status", page)
    if not parents:
        results.check("found the new task", "a /tasks/<id> control", "none in the page")
        return
    parent = parents[-1]

    page = client.post(tasks_url, data={"title": "Smoke test subtask", "parent_id": parent}).text
    results.check("subtask nests under its parent", "Smoke test subtask", page)
    results.check("parent shows no children done yet", "0/1", page)

    children = [i for i in re.findall(r"/tasks/(\d+)/status", page) if i != parent]
    if not children:
        results.check("found the subtask", "a second /tasks/<id> control", "none")
        return

    results.check(
        "completing a subtask updates the parent",
        "1/1",
        client.post(f"/tasks/{children[-1]}/status", data={"new_status": "done"}).text,
    )
    results.check(
        "an invalid status is refused",
        "is not a task status",
        client.post(f"/tasks/{children[-1]}/status", data={"new_status": "nonsense"}).text,
    )

    # The delete confirmation repeats the title, so the tree's own controls are
    # what says whether the rows are really gone.
    page = client.post(f"/tasks/{parent}/delete").text
    results.check_absent("deleting a parent removes it", f"/tasks/{parent}/status", page)
    results.check_absent(
        "deleting a parent removes its children", f"/tasks/{children[-1]}/status", page
    )


def main() -> int:
    """Run the smoke test against the app the command line names.

    Returns
    -------
    int
        0 if every check passed, otherwise 1.
    """
    configure_console_logging()

    # __doc__ is None under `python -OO`; argparse accepts None, so pass it
    # through rather than indexing into it.
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    arguments = parser.parse_args()

    logger.info("Smoke testing %s\n", arguments.base_url)
    results = run(arguments.base_url)
    logger.info("\npassed=%d failed=%d", results.passed, len(results.failures))
    return 1 if results.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
