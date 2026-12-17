"""Git operations: cloning a project, and giving each task its own worktree.

One worktree per task, not per run. A planning run and the execute run that
follows it are two attempts at one piece of work, and the second resumes the
first's conversation through an opaque token the backend scopes to the
directory it ran in. Per-run worktrees would invalidate that token every time.

Every function returns a result object instead of raising, so callers
discriminate with `isinstance` and a type checker can prove they handled the
failure. Git is full of expected failures (dirty tree, missing branch, no
network) and none of them deserve a traceback.
"""

import logging
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from workbench.config.agent import agent_database_dir, agent_environment
from workbench.config.paths import repos_dir, worktrees_dir
from workbench.config.secrets import github_token, github_token_setting, owner_github_token
from workbench.git.commands import (
    NETWORK_TIMEOUT_SECONDS,
    GitFailed,
    GitOk,
    GitResult,
    resolve_ref,
    run_git,
)

logger = logging.getLogger(__name__)


_SLUG_STRIP = re.compile(r"[^a-z0-9]+")


def slugify(text: str, limit: int = 40) -> str:
    """A branch-safe fragment of a task title.

    Trailing hyphens are stripped after truncation, so a title cut mid-word
    does not produce `task-12-add-support-for-` as a branch name.

    Parameters
    ----------
    text : str
        The title.
    limit : int, default 40
        How many to return at most.

    Returns
    -------
    str
        The fragment.
    """
    slug = _SLUG_STRIP.sub("-", text.strip().lower()).strip("-")
    return slug[:limit].strip("-") or "task"


def branch_name(task_id: int, title: str) -> str:
    """The branch a task's work happens on.

    Namespaced under `workbench/` so these are obvious in `git branch` and easy
    to clean up in bulk.

    Parameters
    ----------
    task_id : int
        The task.
    title : str
        The task's title.

    Returns
    -------
    str
        The branch.
    """
    return f"workbench/task-{task_id}-{slugify(title)}"


def clone_path_for(owner: str, repo: str) -> Path:
    """Where this project's clone belongs on this machine.

    Deterministic from the owner and repository name, which is why nothing
    stores it. A stored path would be an absolute path to one machine's disk,
    and this database gets copied between instances — staging restores a
    snapshot of production every deploy, so a stored path would arrive in
    staging still pointing at production's checkout.

    Parameters
    ----------
    owner : str
        The GitHub owner.
    repo : str
        The GitHub repository's name.

    Returns
    -------
    Path
        The directory.
    """
    return repos_dir() / f"{owner}-{repo}"


def local_checkout(owner: str, repo: str) -> Path | None:
    """The project's clone, or None if it has not been cloned here.

    Asked of the filesystem rather than the database on purpose. It is one
    stat, it is always right for the instance asking, and it cannot go stale —
    a directory deleted by hand stops being a checkout immediately rather than
    when someone remembers to clear a column.

    Parameters
    ----------
    owner : str
        The GitHub owner.
    repo : str
        The GitHub repository's name.

    Returns
    -------
    Path | None
        The clone, or `None`.
    """
    path = clone_path_for(owner, repo)
    return path if (path / ".git").exists() else None


def worktree_path_for(task_id: int, title: str) -> Path:
    """Where a task's worktree belongs on this machine.

    Parameters
    ----------
    task_id : int
        The task.
    title : str
        The task's title.

    Returns
    -------
    Path
        The directory.
    """
    return worktrees_dir() / f"task-{task_id}-{slugify(title)}"


@dataclass(frozen=True)
class Cloned:
    path: Path


type CloneResult = Cloned | GitFailed


def fetch_checkout(repo: Path) -> GitResult:
    """Bring a clone's remote-tracking branches up to date.

    `ensure_worktree` branches from `origin/<base>` when that ref exists, but
    that ref is only as fresh as the last fetch. A clone's first fetch happens
    here or in `clone_project`; nothing after that did, which meant a task
    started days after the initial clone silently branched from whatever
    `origin/main` happened to be at clone time — a repository that is present
    on disk is not the same thing as one whose remote-tracking branches are
    current. Safe to call on a repository with no remote at all: git treats
    `fetch --all` with nothing configured as a no-op rather than an error.

    Parameters
    ----------
    repo : Path
        The project's checkout.

    Returns
    -------
    GitResult
        What git said, or why it failed.
    """
    return run_git(["fetch", "--all", "--prune"], cwd=repo, network=True)


def clone_project(clone_url: str, owner: str, repo: str) -> CloneResult:
    """Clone a project repository, or adopt the clone that is already there.

    Idempotent: an existing checkout is fetched rather than re-cloned, so this
    is safe to call from a button someone may press twice.

    Parameters
    ----------
    clone_url : str
        Where to clone from.
    owner : str
        The GitHub owner.
    repo : str
        The GitHub repository's name.

    Returns
    -------
    CloneResult
        The clone, or why there is none.
    """
    target = clone_path_for(owner, repo)
    if (target / ".git").exists():
        logger.info("Repository already cloned at %s; fetching.", target)
        fetched = fetch_checkout(target)
        if isinstance(fetched, GitFailed):
            return fetched
        return Cloned(target)

    target.parent.mkdir(parents=True, exist_ok=True)
    result = run_git(
        ["clone", clone_url, str(target)],
        network=True,
        owner=owner,
    )
    if isinstance(result, GitFailed):
        return _explain_refusal(result, owner)
    return Cloned(target)


#: What git says when GitHub wanted credentials it was not given, or refused
#: the ones it was. Matched on the text, because the exit code is 128 for
#: every failure from a typo to a full disk.
_AUTH_REFUSALS = ("terminal prompts disabled", "Authentication failed", "could not read Username")


def _explain_refusal(failed: GitFailed, owner: str) -> GitFailed:
    """Name the setting when a clone failed for want of a credential.

    git's own words — "could not read Username: terminal prompts disabled" —
    are accurate and say nothing about what to do, and on a private
    repository they are what every clone ends in until a token is configured.
    """
    if not any(phrase in failed.stderr for phrase in _AUTH_REFUSALS):
        return failed
    own = github_token_setting(owner)
    if owner_github_token(owner):
        hint = (
            f"GitHub refused {own} for this repository: it has expired, or was not "
            "granted Contents: Read on it."
        )
    elif github_token():
        hint = (
            "GitHub refused WORKBENCH_GITHUB_TOKEN for this repository: it has expired, or "
            "was not granted Contents: Read on it. A fine-grained token only reaches one "
            f"owner's repositories, so one of {owner}'s goes in {own}."
        )
    else:
        hint = (
            f"The repository is private, and reading one needs {own} (or "
            "WORKBENCH_GITHUB_TOKEN) with Contents: Read on it, in /etc/workbench/env."
        )
    return GitFailed(f"{failed.message} {hint}", stderr=failed.stderr)


@dataclass(frozen=True)
class WorktreeReady:
    path: Path
    branch: str


type WorktreeResult = WorktreeReady | GitFailed


def ensure_worktree(repo: Path, task_id: int, title: str, base_branch: str) -> WorktreeResult:
    """Create the task's branch and worktree, or return the existing one.

    Parameters
    ----------
    repo : Path
        The project's checkout.
    task_id : int
        The task.
    title : str
        The task's title.
    base_branch : str
        The branch the work starts from.

    Returns
    -------
    WorktreeResult
        The worktree, or why there is none.
    """
    branch = branch_name(task_id, title)
    path = worktree_path_for(task_id, title)

    if path.exists():
        if (path / ".git").exists():
            return WorktreeReady(path, branch)
        return GitFailed(f"{path} exists but is not a worktree. Remove it and retry.")

    path.parent.mkdir(parents=True, exist_ok=True)
    start_point = resolve_ref(repo, base_branch)

    existing_branch = run_git(["rev-parse", "--verify", branch], cwd=repo)
    if isinstance(existing_branch, GitOk):
        # The branch survived a previous run whose worktree was removed.
        # Re-attach rather than failing on "branch already exists".
        result = run_git(["worktree", "add", str(path), branch], cwd=repo)
    else:
        result = run_git(["worktree", "add", "-b", branch, str(path), start_point], cwd=repo)

    if isinstance(result, GitFailed):
        return result
    return WorktreeReady(path, branch)


def remove_worktree(repo: Path, path: Path) -> GitResult:
    """Detach a worktree and delete its directory.

    `--force` because an abandoned agent run routinely leaves the tree dirty,
    and refusing to clean up would strand the directory permanently. The task
    row is being deleted; its scratch space goes with it, including the
    database its agents were given in place of the real one.

    Parameters
    ----------
    repo : Path
        The project's checkout.
    path : Path
        The file.

    Returns
    -------
    GitResult
        What git said, or why it failed.
    """
    shutil.rmtree(agent_database_dir(path), ignore_errors=True)
    result = run_git(["worktree", "remove", "--force", str(path)], cwd=repo)
    if isinstance(result, GitFailed) and path.exists():
        # Worktree metadata can be missing or stale — the recorded repo may
        # itself be gone. The directory should still not outlive the task.
        shutil.rmtree(path, ignore_errors=True)
        run_git(["worktree", "prune"], cwd=repo)
        return GitOk("")
    return result


@dataclass(frozen=True)
class Synced:
    """The branch is now at (or already was at) the tip of its origin."""

    message: str


@dataclass(frozen=True)
class SyncRefused:
    """Safe to leave alone rather than force through.

    Either the working tree has uncommitted changes — someone's in-progress
    work, on a worktree pressing a button should never touch — or the branch
    has commits of its own, which is not a fast-forward and would need an
    actual merge or rebase to resolve.
    """

    message: str


type SyncResult = Synced | SyncRefused | GitFailed


def sync_worktree(repo: Path, worktree: Path, base_branch: str) -> SyncResult:
    """Fast-forward a task's branch onto its origin, or refuse.

    A task's branch is created once and never touched again on its own —
    `ensure_worktree` only looks at `base_branch` the first time a worktree is
    made. Left long enough between planning and approving, it drifts behind
    whatever `base_branch` has since gained, which is a problem for exactly
    the same reason the original stale-clone bug was: an agent working from
    it does not have what has since landed.

    `git merge --ff-only` is the whole safety mechanism here, not a detail:
    it succeeds silently when there is nothing to reconcile and fails loudly
    the moment there is something real to lose, rather than this function
    having to work out the difference itself.

    Parameters
    ----------
    repo : Path
        The project's checkout.
    worktree : Path
        The run's worktree.
    base_branch : str
        The branch the work starts from.

    Returns
    -------
    SyncResult
        What changed, or why it was refused.
    """
    status = run_git(["status", "--porcelain"], cwd=worktree)
    if isinstance(status, GitFailed):
        return status
    if status.stdout.strip():
        return SyncRefused(
            "This task's worktree has uncommitted changes — commit or discard them first."
        )

    fetched = fetch_checkout(repo)
    if isinstance(fetched, GitFailed):
        return fetched

    ref = resolve_ref(repo, base_branch)
    merged = run_git(["merge", "--ff-only", ref], cwd=worktree)
    if isinstance(merged, GitFailed):
        return SyncRefused(
            f"This task's branch has commits of its own and cannot be fast-forwarded "
            f"to {base_branch}. Merge or rebase it by hand."
        )
    return Synced(merged.stdout)


def run_setup_command(worktree: Path, command: str) -> GitResult:
    """Run the project's setup command inside a fresh worktree.

    A worktree contains tracked files only — no .env, no node_modules, no venv
    — so without this most first builds fail for reasons unrelated to the task.
    Shell-quoted by the user, so it runs through a shell deliberately.

    It runs the task branch's code, so it gets the same scratch database an
    agent does. A setup command that migrates must never migrate production.

    Parameters
    ----------
    worktree : Path
        The run's worktree.
    command : str
        The project's setup command.

    Returns
    -------
    GitResult
        What git said, or why it failed.
    """
    try:
        completed = subprocess.run(
            command,
            cwd=worktree,
            shell=True,
            capture_output=True,
            text=True,
            timeout=NETWORK_TIMEOUT_SECONDS,
            env=agent_environment(worktree=worktree),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return GitFailed(f"Setup command timed out after {NETWORK_TIMEOUT_SECONDS}s.")

    if completed.returncode != 0:
        return GitFailed(
            f"Setup command failed (exit {completed.returncode}).",
            stderr=completed.stderr.strip()[-2000:],
        )
    return GitOk(completed.stdout.strip())
