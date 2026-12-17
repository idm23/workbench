"""Checks of what the server may do on GitHub: its identity, its deploy key and its tokens."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from workbench.config.paths import repo_root
from workbench.config.service import service_account
from workbench.health import probes
from workbench.health.probes import (
    NETWORK_TIMEOUT_SECONDS,
    TokenUnreadable,
    configured_github_token,
    configured_owner_tokens,
)
from workbench.health.records import Check, CheckState

#: How long before a fine-grained PAT expires this starts saying so. Longer
#: than RENEWAL_WARNING because the remedy is different in kind: the agent's
#: credential is renewed by one browser login, a token has to be minted, scoped,
#: and installed on the server, and it is the sort of thing that gets noticed on
#: a phone and actioned a week later at a desk.
TOKEN_EXPIRY_WARNING = timedelta(days=14)


def check_git_identity() -> Check:
    """Whether commits this account makes would have an author.

    Agents commit, and the deployer pushes. Neither is interactive, so an unset
    identity is not a prompt — it is a failed run several minutes in.
    """
    title = "The account can author a commit"
    missing = []
    for setting in ("user.name", "user.email"):
        probe = probes.run_probe(["git", "config", "--global", "--get", setting])
        if probe is None:
            return Check(
                key="git-identity",
                title=title,
                state=CheckState.UNKNOWN,
                detail="git could not be run.",
            )
        if not probe.stdout.strip():
            missing.append(setting)

    if missing:
        return Check(
            key="git-identity",
            title=title,
            state=CheckState.FAIL,
            detail=f"Unset for {probes.running_account().pw_name!r}: {', '.join(missing)}.",
            # The installer sets these, so an account missing them has either
            # never been through one or had them cleared by hand.
            fix="sudo ./install.sh",
        )

    return Check(key="git-identity", title=title, state=CheckState.OK, detail="Set.")


def check_deploy_key() -> Check:
    """Whether this account can actually push to GitHub.

    Two traps encoded here. `ssh -T git@github.com` exits **1** on success,
    because GitHub refuses shell access — so this matches the message and
    ignores the code. And an unreachable network is `UNKNOWN`, never `FAIL`:
    being offline is not a misconfiguration.
    """
    home = Path(probes.running_account().pw_dir)
    title = "The account can push to GitHub"
    key = home / ".ssh" / "id_ed25519"

    if not key.exists():
        return Check(
            key="deploy-key",
            title=title,
            state=CheckState.FAIL,
            detail=f"No SSH key at {key}.",
            fix=f'ssh-keygen -t ed25519 -N "" -f {key}',
        )

    public_half = public_key(key)

    probe = probes.run_probe(
        [
            "ssh",
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "git@github.com",
        ],
        timeout=NETWORK_TIMEOUT_SECONDS,
    )
    if probe is None:
        return Check(
            key="deploy-key", title=title, state=CheckState.UNKNOWN, detail="ssh could not be run."
        )

    answer = f"{probe.stdout}{probe.stderr}".strip()
    first_line = answer.splitlines()[0] if answer else "no answer"
    if "successfully authenticated" in answer or answer.startswith("Hi "):
        return Check(key="deploy-key", title=title, state=CheckState.OK, detail=first_line)

    # The public key itself, not a command that prints it. The person reading
    # this is about to paste it into a browser, and one of the two machines
    # involved is reached over ssh — so making them run something else first,
    # in another window, is a step for no reason.
    return Check(
        key="deploy-key",
        title=title,
        state=CheckState.FAIL,
        detail=(
            f"GitHub did not recognise the key: {first_line}\n"
            f"          Add this as a deploy key with write access, at\n"
            f"          https://github.com/{repository_slug()}/settings/keys/new\n"
            f"          {public_half}"
        ),
    )


def public_key(private: Path) -> str:
    """The public half, as a single line ready to paste.

    Parameters
    ----------
    private : Path
        The private key's file.

    Returns
    -------
    str
        The public key.
    """
    public = (
        private.with_suffix(private.suffix + ".pub") if private.suffix else Path(f"{private}.pub")
    )
    try:
        return public.read_text().strip()
    except OSError:
        return f"(could not read {public})"


def repository_slug() -> str:
    """owner/repo for this checkout, for the link in the message above.

    Best effort: it only builds a URL. A wrong or missing remote costs a
    slightly less helpful message, never a wrong verdict.
    """
    probe = probes.run_probe(["git", "-C", str(repo_root()), "remote", "get-url", "origin"])
    if probe is None or probe.returncode != 0:
        return "<owner>/<repo>"

    remote = probe.stdout.strip().removesuffix(".git")
    if ":" in remote and "//" not in remote:  # git@github.com:owner/repo
        return remote.rsplit(":", 1)[-1]
    return "/".join(remote.rsplit("/", 2)[-2:])


def check_github_token() -> Check:
    """Whether the credential that opens pull requests is installed.

    The second half of publishing, and the only half that is a secret. A run
    pushes with the service account's deploy key and then opens the pull
    request over the API, so a machine with a key and no token pushes every
    branch and opens nothing.

    That failure is silent by construction: `publishing.publish` is documented
    never to turn a successful run into a failed one, because by then the agent
    has done the work and committed it. So the run says it succeeded, the
    branch is on GitHub, and the explanation is a notice partway down a page
    nobody opens. This check is the thing that says it out loud instead.
    """
    key = "github-token"
    title = "Pull requests can be opened"
    token = configured_github_token()

    if isinstance(token, TokenUnreadable):
        return Check(key=key, title=title, state=CheckState.UNKNOWN, detail=token.message)

    if token is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.FAIL,
            detail=(
                f"No WORKBENCH_GITHUB_TOKEN in {probes.ENV_FILE}. Runs will commit and push, "
                "then stop without opening a pull request.\n"
                "          Mint a fine-grained token for "
                f"{repository_slug()} and every private project, with Contents: Read and "
                "write,\n"
                "          Pull requests: Read and write, and Commit statuses: Read and "
                "write, at\n"
                "          https://github.com/settings/personal-access-tokens/new"
            ),
            fix=f"sudo install -m 600 -o {service_account()} -g {service_account()} "
            f"/dev/null {probes.ENV_FILE}",
        )

    return Check(
        key=key,
        title=title,
        state=CheckState.OK,
        detail=f"WORKBENCH_GITHUB_TOKEN is set ({len(token)} characters).",
    )


def check_github_token_works() -> Check:
    """Whether GitHub still accepts that token, and for how much longer.

    Two failures, one probe. A token can be present and wrong — scoped without
    Pull requests, pointed at the wrong repository, revoked — and a token can be
    right and about to expire, which is the same trap the agent credential
    already taught this project: a clock nothing was watching, everything
    reporting healthy until the day it stopped.

    A fine-grained PAT expires within a year and 90 days is the usual choice, so
    this is not a hypothetical. GitHub reports the date in a response header;
    when it does not, that is silence about the expiry rather than evidence of
    the absence of one, so the check stays OK and says so.
    """
    key = "github-token-works"
    title = "GitHub accepts the pull request token"
    token = configured_github_token()

    if isinstance(token, TokenUnreadable):
        return Check(key=key, title=title, state=CheckState.UNKNOWN, detail=token.message)

    if token is None:
        # Already reported by check_github_token, and reporting it twice would
        # be two failures for one cause. Nothing is wrong with this token.
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail="There is no token to check.",
        )

    slug = repository_slug()
    try:
        response = httpx.get(
            f"https://api.github.com/repos/{slug}/pulls",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "User-Agent": "workbench",
            },
            timeout=NETWORK_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as error:
        # Being offline is not a misconfiguration. Same rule as the deploy key.
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail=f"Could not reach GitHub: {error}",
        )

    if response.status_code in (401, 403, 404):
        return Check(
            key=key,
            title=title,
            state=CheckState.FAIL,
            detail=(
                f"GitHub returned {response.status_code} for {slug}. The token is expired, "
                "revoked, or not scoped to this repository.\n"
                "          Runs will push and then fail to open a pull request.\n"
                "          https://github.com/settings/personal-access-tokens"
            ),
        )

    if response.status_code != 200:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail=f"GitHub returned {response.status_code} for {slug}.",
        )

    return _token_expiry(key, title, response.headers.get("github-authentication-token-expiration"))


def _token_expiry(key: str, title: str, header: str | None) -> Check:
    """Turn GitHub's expiry header into a check, tolerating its absence.

    The header is only sent for a token that has an expiry, and its format is
    documented loosely enough to be worth parsing defensively — an unreadable
    date must not become a failure, because the token it describes is working.
    """
    accepted = "GitHub accepts the token."
    if not header:
        return Check(key=key, title=title, state=CheckState.OK, detail=accepted)

    # Seen as "2026-11-30 15:22:33 UTC". Normalised rather than matched exactly,
    # so a trailing zone name or an ISO spelling both land.
    text = header.strip().removesuffix(" UTC").replace(" ", "T", 1)
    try:
        expires = datetime.fromisoformat(text).replace(tzinfo=UTC)
    except ValueError:
        return Check(
            key=key,
            title=title,
            state=CheckState.OK,
            detail=f"{accepted} It reports an expiry of {header!r}, which could not be read.",
        )

    remaining = expires - datetime.now(UTC)
    when = expires.date().isoformat()

    if remaining <= timedelta(0):
        return Check(
            key=key,
            title=title,
            state=CheckState.FAIL,
            detail=f"The token expired on {when}.",
        )

    days = remaining.days
    if remaining <= TOKEN_EXPIRY_WARNING:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=(
                f"{accepted} It expires on {when}, in {days} day{'s' * (days != 1)}.\n"
                "          Mint a replacement before then — pull requests stop the day it "
                "goes.\n"
                "          https://github.com/settings/personal-access-tokens"
            ),
        )

    return Check(
        key=key, title=title, state=CheckState.OK, detail=f"{accepted} It expires on {when}."
    )


def check_owner_github_tokens() -> Check:
    """Whether GitHub accepts each owner's own token, and for how long.

    A project in an organisation is reached entirely through its owner's
    token — cloned, pushed and opened as a pull request — so one that lapses
    stops that project's runs at the first fetch. The same clock the shared
    token has, and the same reason to watch it: nothing else will.

    Asked of `/user`, which any valid token may read whatever it was scoped
    to, because this check does not know which repositories each was minted
    for. Whether a token reaches a given repository is answered, by name, the
    first time a project tries.
    """
    key = "github-owner-tokens"
    title = "GitHub accepts each owner's token"
    tokens = configured_owner_tokens()

    if isinstance(tokens, TokenUnreadable):
        return Check(key=key, title=title, state=CheckState.UNKNOWN, detail=tokens.message)
    if not tokens:
        return Check(
            key=key,
            title=title,
            state=CheckState.OK,
            detail="None configured: every project uses WORKBENCH_GITHUB_TOKEN.",
        )

    results: list[tuple[str, Check]] = []
    for name, token in sorted(tokens.items()):
        try:
            response = httpx.get(
                "https://api.github.com/user",
                headers={
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {token}",
                    "User-Agent": "workbench",
                },
                timeout=NETWORK_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as error:
            results.append(
                (name, Check(key, title, CheckState.UNKNOWN, f"Could not reach GitHub: {error}"))
            )
            continue
        if response.status_code == 401:
            results.append(
                (
                    name,
                    Check(
                        key,
                        title,
                        CheckState.FAIL,
                        "GitHub refused it: expired or revoked. "
                        "https://github.com/settings/personal-access-tokens",
                    ),
                )
            )
            continue
        if response.status_code != 200:
            results.append(
                (
                    name,
                    Check(
                        key, title, CheckState.UNKNOWN, f"GitHub returned {response.status_code}."
                    ),
                )
            )
            continue
        results.append(
            (
                name,
                _token_expiry(
                    key, title, response.headers.get("github-authentication-token-expiration")
                ),
            )
        )

    order = (CheckState.OK, CheckState.UNKNOWN, CheckState.WARN, CheckState.FAIL)
    worst = max((check.state for _, check in results), key=order.index)
    detail = "\n          ".join(f"{name}: {check.detail}" for name, check in results)
    return Check(key=key, title=title, state=worst, detail=detail)
