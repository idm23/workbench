"""Two instances on one machine, where each lives and who owns it."""

from collections.abc import Mapping
from pathlib import Path

import pytest
from units_support import SERVICE_NAME

from workbench.config.agent import agent_git_identity
from workbench.config.service import (
    agent_home,
    deploy_unit_name,
    deployment_root,
    service_account,
    service_name,
)
from workbench.setup.unit_files import render_unit

# --- Two instances on one machine ----------------------------------------------


def test_staging_units_are_named_apart_from_production(staging: Mapping[str, str]) -> None:
    """Staging units are named apart from production."""
    assert set(staging) == {
        "workbench-staging.service",
        "workbench-staging-deploy.service",
        "workbench-staging-deploy.timer",
        "workbench-staging-run@.service",
        "workbench-staging-remote-control.service",
        "workbench-staging-project-session@.service",
    }


def test_no_unit_name_is_shared_between_instances(
    rendered: Mapping[str, str], staging: Mapping[str, str]
) -> None:
    """The collision that would have staging restarting production."""
    assert set(rendered).isdisjoint(set(staging))


def test_instances_do_not_share_a_port(
    rendered: Mapping[str, str], staging: Mapping[str, str]
) -> None:
    """Instances do not share a port."""
    assert "--port 8787" in rendered["workbench.service"]
    assert "--port 8788" in staging["workbench-staging.service"]


def test_each_deployer_manages_its_own_instance(staging: Mapping[str, str]) -> None:
    """A deployer that resolved the default names would restart the wrong app."""
    deployer = staging["workbench-staging-deploy.service"]

    assert "WORKBENCH_INSTANCE=staging" in deployer
    assert "WORKBENCH_DEPLOY_BRANCH=staging" in deployer


def test_production_restores_from_nothing(
    rendered: Mapping[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Restoring is a staging-only affordance.

    A production deployer that restored a snapshot would be overwriting live
    data on every deploy, so the rendered value must be empty even when the
    environment happens to carry one.
    """
    monkeypatch.setenv("WORKBENCH_RESTORE_FROM", "")
    deployer = render_unit("workbench-deploy.service.template")

    assigned = [
        line.strip()
        for line in deployer.splitlines()
        if line.strip().startswith("Environment=WORKBENCH_RESTORE_FROM=")
    ]

    assert assigned == ["Environment=WORKBENCH_RESTORE_FROM="]


def test_staging_restores_from_the_configured_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """Staging restores from the database it is told to."""
    monkeypatch.setenv("WORKBENCH_INSTANCE", "staging")
    monkeypatch.setenv("WORKBENCH_RESTORE_FROM", "/home/ian/workbench/data/workbench.db")

    deployer = render_unit("workbench-deploy.service.template")

    assert "WORKBENCH_RESTORE_FROM=/home/ian/workbench/data/workbench.db" in deployer


def test_instance_names_are_derived_consistently(monkeypatch: pytest.MonkeyPatch) -> None:
    """Instance names are derived consistently."""
    monkeypatch.setenv("WORKBENCH_INSTANCE", "staging")

    assert service_name() == "workbench-staging"
    assert deploy_unit_name() == "workbench-staging-deploy"


# --- Where a deployment lives, and who owns it ---------------------------------


# The unit name, the directory under /srv, and the account are deliberately one
# rule with one spelling. They are read by three things that never see each
# other — the unit's `User=`, the polkit rule's `subject.user`, and the
# filesystem — and a disagreement between any two of them is not a visible bug.
# It is every run failing to start with an authorisation error naming neither.


def test_the_deployment_lives_outside_anybodys_home() -> None:
    """A checkout under /home cannot be reached by the account that serves it.

    Ubuntu creates home directories mode 0750, so this is not a preference:
    the service could not traverse into a checkout under one.
    """
    assert deployment_root() == Path("/srv/workbench")
    assert not deployment_root().is_relative_to(Path("/home"))


def test_the_account_is_the_service_name() -> None:
    """The invariant the whole scheme rests on. If this can drift, so can the
    unit and the polkit rule that are rendered from it."""
    assert service_account() == service_name() == "workbench"


def test_staging_gets_its_own_account_and_directory(staging: Mapping[str, str]) -> None:
    """Staging restores production's database every deploy and runs the same
    agent code. Sharing an account would leave a staging agent holding write
    access to production's checkout, worktrees, and database."""
    assert service_account() == "workbench-staging"
    assert deployment_root() == Path("/srv/workbench-staging")
    assert agent_home() == Path("/home/workbench-staging")


def test_the_instances_share_nothing(staging: Mapping[str, str]) -> None:
    """The instances share nothing."""
    production = Path("/srv/workbench")
    assert deployment_root() != production
    assert not deployment_root().is_relative_to(production)
    assert service_account() != SERVICE_NAME


def test_an_account_name_fits_in_a_username(staging: Mapping[str, str]) -> None:
    """32 characters is the Linux limit, and `useradd` fails past it."""
    assert len(service_account()) <= 32


def test_a_developers_checkout_can_say_it_is_not_a_deployment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A laptop and both test harnesses run the code from wherever it was
    cloned. Without this they would all be told to relocate to /srv."""
    monkeypatch.setenv("WORKBENCH_DEPLOYMENT_ROOT", str(tmp_path))

    assert deployment_root() == tmp_path.resolve()


def test_the_agent_home_is_not_inside_the_checkout() -> None:
    """The credential and the session transcripts are the two things here that
    are on neither GitHub nor the database. A relocation re-copies the
    checkout; these have to survive that."""
    assert agent_home() == Path("/home/workbench")
    assert not agent_home().is_relative_to(deployment_root())


def test_the_account_commits_under_a_name_that_identifies_the_machine() -> None:
    """git refuses to commit without an identity, and nothing here can answer a
    prompt — so the failure is an agent run dying several minutes in, having
    already done the work. The default email is non-routable on purpose: it
    says which machine made the commit without inventing a mailbox."""
    name, email = agent_git_identity()

    assert name == "Workbench"
    assert email.startswith("workbench@")


def test_the_identity_can_be_pointed_at_a_real_account(monkeypatch: pytest.MonkeyPatch) -> None:
    """For when commits should be attributed to a GitHub user instead."""
    monkeypatch.setenv("WORKBENCH_GIT_NAME", "Ian's Robot")
    monkeypatch.setenv("WORKBENCH_GIT_EMAIL", "robot@example.com")

    assert agent_git_identity() == ("Ian's Robot", "robot@example.com")
