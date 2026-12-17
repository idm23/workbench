"""What a worktree holds that its base branch does not, and discarding it."""

from dataclasses import dataclass
from pathlib import Path

from workbench.git.commands import GitFailed, GitOk, resolve_ref, run_git


def commits_behind(worktree: Path, base_branch: str) -> int | GitFailed:
    """How far this worktree's branch trails its origin, in commits.

    Purely to say so out loud. `sync_worktree` already decides whether the gap
    can be closed; this answers "how bad is it" for the notice that reports a
    gap it could not close, because "could not be brought forward" and "could
    not be brought forward, and you are 27 commits back" are the same sentence
    with very different urgency.

    Counts `ref..HEAD`'s mirror image — commits the base has that this branch
    does not — so a branch carrying work of its own still reports the drift it
    is missing rather than netting the two against each other.

    Parameters
    ----------
    worktree : Path
        The run's worktree.
    base_branch : str
        The branch the work starts from.

    Returns
    -------
    int | GitFailed
        How many commits, or why git could not say.
    """
    ref = resolve_ref(worktree, base_branch)
    result = run_git(["rev-list", "--count", f"HEAD..{ref}"], cwd=worktree)
    if isinstance(result, GitFailed):
        return result
    counted = result.stdout.strip()
    return int(counted) if counted.isdigit() else 0


def has_commits(worktree: Path, base_branch: str) -> bool | GitFailed:
    """Whether anything was actually committed on this branch.

    Returns `GitFailed` rather than False when the question could not be
    asked. The two are not the same and the difference is expensive: "the
    agent committed nothing" is a fine, expected outcome, while "the base ref
    does not resolve" means work exists and nobody was told. Collapsing them
    is how a run that had made a commit reported that it had not.

    The base is resolved the same way `ensure_worktree` resolves it, which is
    the bug that made the distinction matter — see `resolve_ref`.

    Parameters
    ----------
    worktree : Path
        The run's worktree.
    base_branch : str
        The branch the work starts from.

    Returns
    -------
    bool | GitFailed
        Whether there are any, or why git could not say.
    """
    ref = resolve_ref(worktree, base_branch)
    result = run_git(["rev-list", "--count", f"{ref}..HEAD"], cwd=worktree)
    if isinstance(result, GitFailed):
        return result
    return result.stdout.strip() not in ("", "0")


def branch_diff(worktree: Path, base_branch: str) -> str:
    """The branch's committed change against where it will merge, in full.

    What a reviewer reads. Three dots, so it is the change this branch makes
    and not everything the base has gained since the branch was cut. Empty
    when it cannot be read — the review then says there is nothing to judge
    rather than judging something else.

    Parameters
    ----------
    worktree : Path
        The run's worktree.
    base_branch : str
        The branch the work starts from.

    Returns
    -------
    str
        The diff.
    """
    ref = resolve_ref(worktree, base_branch)
    result = run_git(["diff", f"{ref}...HEAD"], cwd=worktree)
    return result.stdout if isinstance(result, GitOk) else ""


def diffstat(worktree: Path, base_branch: str) -> str:
    """A summary of what changed, relative to the base branch.

    `--stat` rather than a full diff: this is stored on the run and rendered on
    a phone, and it is bounded by the number of files rather than by the size
    of the change.

    Resolves the base the same way `ensure_worktree` does. A clone has a local
    branch only for the one it checked out, so a task branched from anything
    else — `staging`, say — has only `origin/staging` to compare against, and
    the bare name silently produced an empty diffstat.

    Parameters
    ----------
    worktree : Path
        The run's worktree.
    base_branch : str
        The branch the work starts from.

    Returns
    -------
    str
        The summary.
    """
    result = run_git(
        ["diff", "--stat", f"{resolve_ref(worktree, base_branch)}...HEAD"], cwd=worktree
    )
    if isinstance(result, GitFailed):
        return ""
    return result.stdout


def uncommitted_diffstat(worktree: Path) -> str:
    """Changes the agent left behind without committing.

    An interrupted run still has something worth reporting, which is the reason
    the summary is fed both committed and uncommitted work.

    Parameters
    ----------
    worktree : Path
        The run's worktree.

    Returns
    -------
    str
        The summary.
    """
    result = run_git(["diff", "--stat", "HEAD"], cwd=worktree)
    if isinstance(result, GitFailed):
        return ""
    return result.stdout


@dataclass(frozen=True)
class Discarded:
    """The worktree is clean, and what was there is recoverable."""

    #: `git stash` reference the changes went to, e.g. `stash@{0}`.
    stash: str
    summary: str


@dataclass(frozen=True)
class NothingToDiscard:
    """Already clean. Not a failure — pressing the button twice is fine."""


type DiscardResult = Discarded | NothingToDiscard | GitFailed


def discard_changes(worktree: Path) -> DiscardResult:
    """Put a worktree back to its last commit without destroying anything.

    `git stash push -u` rather than `reset --hard` plus `clean -fd`, for the
    same reason relocating a deployment copies rather than moves: the point is
    to unblock `sync_worktree`, not to be rid of the work, and a button on a
    phone is the worst possible place to make something irreversible. The stash
    is named, so `git stash list` in the worktree says where it came from and
    `git stash pop` undoes this completely.

    Untracked files are included (`-u`), because the thing actually blocking a
    sync is `git status --porcelain` being non-empty, and a file the agent
    created but never added counts. Ignored files are deliberately not: those
    are `data/`, `.venv` and friends, which are exactly what a sync must not
    disturb.

    Parameters
    ----------
    worktree : Path
        The run's worktree.

    Returns
    -------
    DiscardResult
        What was put aside, that there was nothing to, or why git refused.
    """
    status = run_git(["status", "--porcelain"], cwd=worktree)
    if isinstance(status, GitFailed):
        return status
    if not status.stdout.strip():
        return NothingToDiscard()

    summary = uncommitted_diffstat(worktree)
    pushed = run_git(
        ["stash", "push", "-u", "-m", "workbench: discarded before sync"], cwd=worktree
    )
    if isinstance(pushed, GitFailed):
        return pushed

    # Asked for rather than assumed to be `stash@{0}`: a worktree may already
    # have stashes, and the reference is the only way back to this one.
    listed = run_git(["stash", "list", "-1", "--format=%gd"], cwd=worktree)
    ref = listed.stdout.strip() if isinstance(listed, GitOk) else "stash@{0}"
    return Discarded(stash=ref or "stash@{0}", summary=summary)


def current_commit(worktree: Path) -> str | None:
    """The commit a worktree is on.

    Parameters
    ----------
    worktree : Path
        The run's worktree.

    Returns
    -------
    str | None
        The commit, or `None` if git cannot say.
    """
    result = run_git(["rev-parse", "HEAD"], cwd=worktree)
    return result.stdout if isinstance(result, GitOk) else None
