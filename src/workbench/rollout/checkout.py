"""Moving the checkout to a new commit, or refusing to."""

import logging
from dataclasses import dataclass

from workbench.config.service import deploy_branch
from workbench.rollout import commands
from workbench.rollout.commands import GIT_TIMEOUT_SECONDS, AlreadyCurrent, DeployFailed, fail_step

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Advanced:
    """The checkout moved. Nothing has been rebuilt or restarted yet."""

    revision: str


type AdvanceResult = Advanced | AlreadyCurrent | DeployFailed


def advance_checkout() -> AdvanceResult:
    """Decide whether to deploy, and move the checkout if so.

    Separated from rebuilding because this half is where every refusal lives —
    wrong branch, dirty tree, diverged history — and because it is the only
    half that can be exercised without root, a virtualenv, and systemd.
    """
    branch = deploy_branch()

    on_branch = commands.run_step(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], as_owner=True, timeout=30
    )
    if on_branch.returncode != 0:
        return fail_step("checking the current branch", on_branch)
    if on_branch.stdout.strip() != branch:
        # Someone is working on the server by hand. Deploying would yank the
        # checkout out from under them.
        return DeployFailed(
            "checking the current branch",
            f"checkout is on {on_branch.stdout.strip()!r}, not {branch!r}; leaving it alone",
        )

    dirty = commands.run_step(
        # --untracked-files=no on purpose: a stray log or scratch file is not
        # work in progress, and git refuses on its own if an incoming commit
        # would actually overwrite an untracked path.
        ["git", "status", "--porcelain", "--untracked-files=no"],
        as_owner=True,
        timeout=30,
    )
    if dirty.returncode != 0:
        return fail_step("checking for local changes", dirty)
    if dirty.stdout.strip():
        # Checked explicitly rather than left to `git merge --ff-only`, which
        # only refuses when the incoming commit happens to touch the same file
        # someone edited. That makes "is my work safe" depend on what the
        # commit contains, which is not something anyone can reason about from
        # the server. Refusing on any modification is the promise that is
        # actually keepable.
        changed = ", ".join(line[3:] for line in dirty.stdout.strip().splitlines()[:5])
        return DeployFailed(
            "checking for local changes",
            f"the checkout has uncommitted changes ({changed}); leaving it alone",
        )

    fetched = commands.run_step(
        ["git", "fetch", "--quiet", "origin", branch],
        as_owner=True,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    if fetched.returncode != 0:
        return fail_step("fetching from origin", fetched)

    local = commands.run_step(["git", "rev-parse", "HEAD"], as_owner=True, timeout=30)
    remote = commands.run_step(["git", "rev-parse", f"origin/{branch}"], as_owner=True, timeout=30)
    if local.returncode != 0 or remote.returncode != 0:
        return fail_step("comparing revisions", local if local.returncode else remote)
    if local.stdout.strip() == remote.stdout.strip():
        return AlreadyCurrent(commands.current_revision())

    logger.info("Deploying %s -> %s", local.stdout.strip()[:7], remote.stdout.strip()[:7])

    # --ff-only, never a merge or a reset. Uncommitted work is already
    # refused above; this is the remaining case, a checkout carrying local
    # commits, which must not be rewritten either.
    merged = commands.run_step(
        ["git", "merge", "--ff-only", f"origin/{branch}"],
        as_owner=True,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    if merged.returncode != 0:
        return fail_step("fast-forwarding the checkout", merged)

    return Advanced(commands.current_revision())
