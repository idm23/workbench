"""The setup warnings a page shows, asked of the doctor in a process of its own and cached."""

import json
import logging
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from functools import cache

from workbench.config.paths import repo_root
from workbench.health.records import CheckState

logger = logging.getLogger(__name__)


# --- The web-facing half ------------------------------------------------------
#
# The install says these things once. Nobody re-reads a terminal, and the state
# they describe changes long afterwards — a credential expires, a serve mapping
# is reset. So the app says them too, on every page, until they are fixed.


#: Which findings are worth interrupting a page for. Deliberately not all of
#: them: an unset git identity or an unauthorised deploy key breaks a *run*,
#: and a run says so where it happens. These two are the ones that make every
#: page misleading — a task tree offering to start an agent that cannot
#: authenticate, and an app that looks published and is reachable from nowhere.
BANNER_KEYS = ("agent-credential", "tailscale-serve")
#: Long enough that a page load never waits on a probe the last one just did,
#: short enough that fixing the problem clears the banner while the person who
#: fixed it is still looking at the page.
PAGE_STATUS_TTL_SECONDS = 60
#: Bounded well below any patience a browser has. On expiry the page renders
#: with no banner rather than late — see `_probe_page_warnings`.
PAGE_STATUS_TIMEOUT_SECONDS = 15


@dataclass(frozen=True)
class PageWarning:
    """One finding, in the shape a template wants."""

    key: str
    title: str
    detail: str
    fix: str | None

    #: A failure rather than a warning. Drives the styling, and nothing else.
    urgent: bool


def page_warnings() -> tuple[PageWarning, ...]:
    """What every page should be saying, at most `PAGE_STATUS_TTL_SECONDS` stale.

    Stale-while-revalidate: an expired answer is still served, and the probe
    that replaces it runs behind the request rather than in front of it. The
    probe is a subprocess that takes about 2.6 seconds on the server, so a TTL
    that made the unlucky request wait turned every page opened after a minute
    away into a 50x slower one. The warnings were always allowed to be a minute
    out of date; what was not acceptable is somebody waiting for the refresh.

    Only the very first request of a process waits, because there is nothing
    stale to serve yet.

    Contrast `web.users.deployed_revision`, which caches for the life of the process
    and argues it is safe *because* a running process cannot change revision.
    That reasoning does not transfer. The whole point of this is that someone
    goes and fixes the thing while the process keeps running, so the answer
    must go on changing.
    """
    return page_warnings_cache().get()


class _PageWarningsCache:
    """The last answer, when it was asked, and whether a refresh is in flight.

    Guarded by a lock because FastAPI renders sync routes on a threadpool, and
    two requests finding the same expired answer must start one probe, not two.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._first_probe = threading.Lock()
        self._answer: tuple[PageWarning, ...] | None = None
        self._asked_at = 0.0
        self._refresh: threading.Thread | None = None

    def get(self) -> tuple[PageWarning, ...]:
        with self._lock:
            answer = self._answer
            if answer is not None:
                expired = time.monotonic() - self._asked_at >= PAGE_STATUS_TTL_SECONDS
                if expired and self._refresh is None:
                    self._refresh = threading.Thread(
                        target=self._ask, name="page-warnings", daemon=True
                    )
                    self._refresh.start()
                return answer

        # Nothing to serve yet. Concurrent first requests share one probe.
        with self._first_probe:
            with self._lock:
                if self._answer is not None:
                    return self._answer
            return self._ask()

    def _ask(self) -> tuple[PageWarning, ...]:
        answer = _probe_page_warnings()
        with self._lock:
            self._answer = answer
            self._asked_at = time.monotonic()
            self._refresh = None
        return answer

    def settle(self) -> None:
        """Wait for a refresh in flight. For tests, which need to see it land."""
        with self._lock:
            refresh = self._refresh
        if refresh is not None:
            refresh.join()


@cache
def page_warnings_cache() -> _PageWarningsCache:
    """The process's one cache of what the doctor last said."""
    return _PageWarningsCache()


def _probe_page_warnings() -> tuple[PageWarning, ...]:
    """Ask a subprocess, because the answer needs a backend and this is the web.

    The web process must never pull a vendor SDK into its import graph — see
    CLAUDE.md and `agents/tests/test_seam.py`. Importing the registry here is
    fine, but *calling* it would load ~100MB of vendor code into uvicorn to
    answer a question asked once a minute. A process boundary keeps that where
    it belongs, and matches what `git/revision.py` and `runs/executors.py`
    already do: subprocess, explicit timeout, never raises.
    """
    try:
        probe = subprocess.run(
            [sys.executable, "-m", "workbench.doctor", "--json", "--offline"],
            capture_output=True,
            text=True,
            timeout=PAGE_STATUS_TIMEOUT_SECONDS,
            cwd=repo_root(),
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        logger.warning("could not check setup state: %s", error)
        return ()

    # Note what is *not* checked: the return code. The doctor exits 1 whenever
    # anything failed, which is precisely when there is something to show —
    # treating non-zero as unreadable would blank the banner exactly when it
    # was needed.
    try:
        payload = json.loads(probe.stdout)
    except json.JSONDecodeError:
        logger.warning("setup check returned no readable status")
        return ()

    return tuple(
        PageWarning(
            key=check["key"],
            title=check["title"],
            detail=check["detail"],
            fix=check.get("fix"),
            urgent=check["state"] == CheckState.FAIL,
        )
        for check in payload.get("checks", [])
        if check["key"] in BANNER_KEYS and check["state"] in (CheckState.FAIL, CheckState.WARN)
    )
