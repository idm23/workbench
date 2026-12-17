"""The automatic deployer, deciding whether to deploy and moving the checkout.

Split in two because the halves are testable to different depths.
`advance_checkout` decides whether to deploy and moves the checkout, and every
refusal lives there — wrong branch, dirty tree, diverged history. Those are the
cases that matter most: a deploy that wrongly proceeds discards someone's work
or restarts the service into a schema it does not match, and both are silent
until much later. All of it runs against a real git remote here.

`rebuild_and_restart` needs root, a virtualenv, and systemd, so it is exercised
on the server rather than in this file.
"""

from pathlib import Path

import pytest
from deploy_support import git

from workbench.deploy import deploy
from workbench.rollout.checkout import Advanced, advance_checkout
from workbench.rollout.commands import AlreadyCurrent, Deployed, DeployFailed


def advance_origin(origin: Path) -> None:
    """Add a commit to the remote."""
    (origin / "README.md").write_text("two\n")
    git(origin, "add", ".")
    git(origin, "commit", "-qm", "second")


def test_no_new_commits_is_a_no_op(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With nothing new on the branch, nothing is deployed."""
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")

    assert isinstance(deploy(), AlreadyCurrent)


def test_a_checkout_on_another_branch_is_left_alone(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Someone is working on the server by hand; do not yank the tree."""
    work, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    git(work, "checkout", "-q", "-b", "experiment")
    advance_origin(origin)

    result = deploy()

    assert isinstance(result, DeployFailed)
    assert "leaving it alone" in result.message
    assert git(work, "rev-parse", "--abbrev-ref", "HEAD") == "experiment"


def test_uncommitted_work_blocks_the_deploy(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dirty checkout is someone's work in progress, not something to discard."""
    work, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    (work / "README.md").write_text("edited by hand\n")
    advance_origin(origin)

    result = deploy()

    assert isinstance(result, DeployFailed)
    assert result.step == "checking for local changes"
    assert (work / "README.md").read_text() == "edited by hand\n"


def test_uncommitted_work_blocks_a_commit_that_touches_nothing_it_owns(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The case `git merge --ff-only` waves through, and the reason for the
    explicit check.

    Git only refuses a fast-forward that would overwrite a modified file. An
    incoming commit adding an unrelated path merges cleanly straight over
    someone's working state — so whether their work is respected would depend
    on what the commit happens to contain, which is not something anyone can
    reason about from the server.
    """
    work, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    (work / "README.md").write_text("edited by hand\n")

    # Touches only a path nobody has edited locally.
    (origin / "UNRELATED.md").write_text("new file\n")
    git(origin, "add", ".")
    git(origin, "commit", "-qm", "add an unrelated file")

    result = deploy()

    assert isinstance(result, DeployFailed)
    assert result.step == "checking for local changes"
    assert not (work / "UNRELATED.md").exists()
    assert (work / "README.md").read_text() == "edited by hand\n"


def test_a_staged_change_blocks_the_deploy(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Staged but uncommitted is still work in progress."""
    work, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    (work / "README.md").write_text("staged edit\n")
    git(work, "add", "README.md")
    advance_origin(origin)

    result = deploy()

    assert isinstance(result, DeployFailed)
    assert result.step == "checking for local changes"


def test_untracked_files_do_not_block_a_deploy(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scratch file or a stray log is not work in progress.

    Git still refuses on its own if an incoming commit would overwrite an
    untracked path, so nothing is lost by allowing this.
    """
    work, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    (work / "scratch.log").write_text("noise\n")
    advance_origin(origin)

    assert isinstance(advance_checkout(), Advanced)
    assert (work / "scratch.log").read_text() == "noise\n"


def test_a_diverged_checkout_is_never_rewritten(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """--ff-only, so a local commit is preserved rather than reset away."""
    work, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    (work / "local.txt").write_text("local only\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "local work")
    local_head = git(work, "rev-parse", "HEAD")
    advance_origin(origin)

    result = deploy()

    assert isinstance(result, DeployFailed)
    assert git(work, "rev-parse", "HEAD") == local_head


def test_a_missing_remote_fails_without_touching_the_checkout(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing remote fails without touching the checkout."""
    work, _ = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    head = git(work, "rev-parse", "HEAD")
    git(work, "remote", "set-url", "origin", str(work.parent / "does-not-exist"))

    result = deploy()

    assert isinstance(result, DeployFailed)
    assert result.step == "fetching from origin"
    assert git(work, "rev-parse", "HEAD") == head


def test_deploy_branch_is_configurable(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A checkout following `release` must ignore commits landing on main."""
    _, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "release")
    advance_origin(origin)

    result = deploy()

    assert isinstance(result, DeployFailed)
    assert "not 'release'" in result.message


def test_results_are_distinguishable_without_catching_anything() -> None:
    """The contract the systemd unit depends on: outcomes are values."""
    assert not isinstance(AlreadyCurrent("abc123"), DeployFailed)
    assert not isinstance(Deployed("abc123"), DeployFailed)
    assert DeployFailed("step", "why").step == "step"


# --- Actually advancing --------------------------------------------------------


# The refusals above are only half the contract. These check the deployer does
# the thing it exists for, which nothing else in this file proves.


def test_new_commits_are_fast_forwarded_in(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """New commits are fast-forwarded in."""
    work, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    advance_origin(origin)

    result = advance_checkout()

    assert isinstance(result, Advanced)
    assert (work / "README.md").read_text() == "two\n"
    assert git(work, "rev-parse", "HEAD") == git(origin, "rev-parse", "HEAD")


def test_advancing_reports_the_revision_it_landed_on(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Advancing reports the revision it landed on."""
    work, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    advance_origin(origin)

    result = advance_checkout()

    assert isinstance(result, Advanced)
    assert result.revision == git(work, "rev-parse", "--short", "HEAD")


def test_several_commits_land_in_one_go(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A weekend of merges is one deploy, not one per commit."""
    work, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    for index in range(3):
        (origin / f"file{index}.txt").write_text("x\n")
        git(origin, "add", ".")
        git(origin, "commit", "-qm", f"change {index}")

    assert isinstance(advance_checkout(), Advanced)
    assert git(work, "rev-parse", "HEAD") == git(origin, "rev-parse", "HEAD")
    assert (work / "file2.txt").exists()


def test_advancing_twice_is_a_no_op_the_second_time(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The timer fires every few minutes; all but one tick must do nothing."""
    _, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    advance_origin(origin)

    assert isinstance(advance_checkout(), Advanced)
    assert isinstance(advance_checkout(), AlreadyCurrent)


def test_a_failed_rebuild_is_reported_not_raised(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """deploy() composes the halves: a rebuild failure surfaces as a result."""
    _, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    advance_origin(origin)
    monkeypatch.setattr(
        "workbench.deploy.rebuild_and_restart",
        lambda: DeployFailed("applying migrations", "boom"),
    )

    result = deploy()

    assert isinstance(result, DeployFailed)
    assert result.step == "applying migrations"


def test_a_successful_rebuild_reports_the_new_revision(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A successful rebuild reports the new revision."""
    work, origin = checkout
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    advance_origin(origin)
    monkeypatch.setattr("workbench.deploy.rebuild_and_restart", lambda: None)

    result = deploy()

    assert isinstance(result, Deployed)
    assert result.revision == git(work, "rev-parse", "--short", "HEAD")


def test_nothing_is_rebuilt_when_there_is_nothing_to_deploy(
    checkout: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The common tick must not pay for a sync and a restart."""
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "main")
    calls: list[int] = []
    monkeypatch.setattr(
        "workbench.deploy.rebuild_and_restart",
        lambda: calls.append(1),
    )

    assert isinstance(deploy(), AlreadyCurrent)
    assert calls == []
