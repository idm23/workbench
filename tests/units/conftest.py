"""Fixtures for the unit tests: a production instance and a staging one."""

import pytest

from workbench.setup.unit_files import render_unit, units


@pytest.fixture(autouse=True)
def production_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default every test to the production instance.

    Without this the suite would inherit whatever WORKBENCH_INSTANCE the shell
    happens to carry, and the assertions about unit names would pass or fail
    depending on the environment that ran them.
    """
    monkeypatch.delenv("WORKBENCH_INSTANCE", raising=False)


@pytest.fixture
def rendered() -> dict[str, str]:
    """Every unit this instance installs, by name."""
    return {unit: render_unit(template) for unit, template in units()}


# Staging is a second install on the same box. Almost everything that separates
# it comes free from being a second checkout — its own data/, venv, and port —
# but the unit names do not, and a collision would mean the staging deployer
# restarting production on every merge to `staging`.


@pytest.fixture
def staging(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Every unit a staging instance installs, by name."""
    monkeypatch.setenv("WORKBENCH_INSTANCE", "staging")
    monkeypatch.setenv("WORKBENCH_PORT", "8788")
    monkeypatch.setenv("WORKBENCH_DEPLOY_BRANCH", "staging")
    return {unit: render_unit(template) for unit, template in units()}
