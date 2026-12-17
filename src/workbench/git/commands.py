"""Running git: its answer as a result, and the token it may need."""

import os
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from workbench.config.secrets import github_token
from workbench.git.github import InvalidReference, parse_repo_reference

#: Git operations that touch the network. Generous, because a first clone of a
#: large repository over a home connection is legitimately slow.
NETWORK_TIMEOUT_SECONDS = 600
#: Everything local. A worktree add or a diff should be near-instant; a minute
#: means something is wrong.
LOCAL_TIMEOUT_SECONDS = 60


@dataclass(frozen=True)
class GitOk:
    """The command succeeded."""

    stdout: str


@dataclass(frozen=True)
class GitFailed:
    """The command ran and returned non-zero, or could not be run at all."""

    message: str
    stderr: str = ""


type GitResult = GitOk | GitFailed
#: The credential helper GitHub's HTTPS remotes are given. A shell function
#: rather than the token itself, so the secret never appears in a config value
#: or on a command line — `/proc/<pid>/cmdline` is readable by every account
#: on the machine, a process's environment only by its own.
_TOKEN_HELPER = (
    '!f() { test "$1" = get && '
    "printf 'username=x-access-token\\npassword=%s\\n' \"$WORKBENCH_GIT_TOKEN\"; }; f"
)


def network_environment(
    owner: str | None = None, base: Mapping[str, str] | None = None
) -> dict[str, str]:
    """The environment for a git command that talks to GitHub.

    Never prompts: a clone run from a web request has nobody to type a
    password, and a prompt with no terminal is a hang until the timeout
    rather than an answer.

    With a token configured for `owner` — see `config.secrets.github_token` — HTTPS
    to github.com also authenticates as it — the token the doctor already asks for with
    Contents: Read, which is what makes a private project clonable. Supplied
    through a credential helper rather than a header, because git only asks a
    helper after GitHub says 401: a public repository is still fetched
    anonymously, so a token that has expired breaks private projects and
    nothing else. The empty helper first resets any the account has
    configured, so a storing helper never writes the token to disk.

    Set through `GIT_CONFIG_*` for this one process, never in the clone's own
    config. The clone is the directory an agent works beside, and an agent
    running `git fetch` there should get exactly what it got before.

    Parameters
    ----------
    owner : str | None, default None
        The GitHub owner.
    base : Mapping[str, str] | None, default None
        The environment to start from; this process's own when omitted.

    Returns
    -------
    dict[str, str]
        The environment.
    """
    env = dict(os.environ if base is None else base)
    env["GIT_TERMINAL_PROMPT"] = "0"
    token = github_token(owner)
    if token:
        env["WORKBENCH_GIT_TOKEN"] = token
        env["GIT_CONFIG_COUNT"] = "2"
        env["GIT_CONFIG_KEY_0"] = "credential.https://github.com.helper"
        env["GIT_CONFIG_VALUE_0"] = ""
        env["GIT_CONFIG_KEY_1"] = "credential.https://github.com.helper"
        env["GIT_CONFIG_VALUE_1"] = _TOKEN_HELPER
    return env


def run_git(
    args: Sequence[str],
    cwd: Path | None = None,
    *,
    network: bool = False,
    owner: str | None = None,
) -> GitResult:
    """Run git, capturing both streams and never raising.

    `check=False` throughout: a non-zero exit is data here, not an exception.
    `network` is for the commands that talk to GitHub: they get the longer
    timeout and the credentials together, so one cannot be had without the
    other. Whose credentials is `owner`'s, read from `cwd`'s origin when not
    given — only a clone, which has no origin yet, has to say.

    Parameters
    ----------
    args : Sequence[str]
        The arguments after `git`.
    cwd : Path | None, default None
        Where to run it.
    network : bool, default False
        Whether it talks to GitHub, and so needs the token and longer to finish.
    owner : str | None, default None
        The GitHub owner.

    Returns
    -------
    GitResult
        What git said, or why it failed.
    """
    timeout = NETWORK_TIMEOUT_SECONDS if network else LOCAL_TIMEOUT_SECONDS
    if network and owner is None and cwd is not None:
        owner = origin_owner(cwd)
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=network_environment(owner) if network else None,
        )
    except FileNotFoundError:
        return GitFailed("git is not installed on this machine.")
    except subprocess.TimeoutExpired:
        return GitFailed(f"git {args[0]} timed out after {timeout}s.")

    if completed.returncode != 0:
        return GitFailed(
            f"git {args[0]} failed (exit {completed.returncode}).",
            stderr=completed.stderr.strip(),
        )
    return GitOk(completed.stdout.strip())


def origin_owner(cwd: Path) -> str | None:
    """Who owns the GitHub repository `cwd`'s origin points at, if anyone.

    Parameters
    ----------
    cwd : Path
        The checkout.

    Returns
    -------
    str | None
        The owner, or `None`.
    """
    url = run_git(["remote", "get-url", "origin"], cwd=cwd)
    if isinstance(url, GitFailed):
        return None
    ref = parse_repo_reference(url.stdout)
    return None if isinstance(ref, InvalidReference) else ref.owner


def resolve_ref(repo: Path, base_branch: str) -> str:
    """`origin/<base>` when that ref exists, so work starts from what GitHub
    has rather than from whatever this clone happens to be sitting on;
    falls back to the plain name otherwise — a repository with no remote,
    or a `base_branch` that already names a local-only branch (another
    task's own, never pushed).

    Safe to call with a worktree as well as the clone: a worktree shares its
    repository's refs, which is what lets the helpers below resolve a base
    without being handed the clone separately.

    Parameters
    ----------
    repo : Path
        The project's checkout.
    base_branch : str
        The branch the work starts from.

    Returns
    -------
    str
        The ref.
    """
    candidate = f"origin/{base_branch}"
    if isinstance(run_git(["rev-parse", "--verify", candidate], cwd=repo), GitFailed):
        return base_branch
    return candidate
