"""What each unit and rule lets its account see and do."""

import re
from collections.abc import Mapping
from pathlib import Path

import pytest
from units_support import PROJECT_SESSION_NAME, directives

from workbench.config.service import (
    CLIENT_UNIT_NAME,
    STEAM_UNIT_NAME,
    gaming_unit_name,
    node_control_unit_name,
    steam_up_unit_name,
)
from workbench.setup.preflight import check_not_under_private_tmp
from workbench.setup.system import InstallError
from workbench.setup.unit_files import render_unit

# The unit gets its own /tmp and /var/tmp. A checkout under either is invisible
# from inside the service, and systemd's only complaint is that "the control
# process exited with error code" against an empty journal. Caught once in CI;
# refused up front from now on.


def test_a_checkout_under_tmp_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A checkout under tmp is refused."""
    monkeypatch.setattr("workbench.setup.preflight.repo_root", lambda: Path("/tmp/workbench"))

    with pytest.raises(InstallError, match="PrivateTmp"):
        check_not_under_private_tmp()


def test_var_tmp_is_refused_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """PrivateTmp covers /var/tmp as well, which is the less obvious half."""
    monkeypatch.setattr("workbench.setup.preflight.repo_root", lambda: Path("/var/tmp/workbench"))

    with pytest.raises(InstallError):
        check_not_under_private_tmp()


def test_a_checkout_under_home_is_fine(monkeypatch: pytest.MonkeyPatch) -> None:
    """A checkout under home is fine."""
    monkeypatch.setattr("workbench.setup.preflight.repo_root", lambda: Path.home() / "workbench")

    check_not_under_private_tmp()


def test_the_service_still_gets_a_private_tmp(rendered: Mapping[str, str]) -> None:
    """The refusal above only makes sense while this is actually set."""
    assert "PrivateTmp=yes" in rendered["workbench.service"]


def test_no_placeholder_survives_in_the_gaming_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """Outside `units()` like the run rule, and worse if unsubstituted: a rule
    granting nothing to nobody means Sunshine's prep command is refused, the
    game launches anyway, and the model keeps the card. Nothing looks broken."""
    monkeypatch.setenv("WORKBENCH_GAMING_USER", "ian")

    leftover = [
        line for line in render_unit("workbench-gaming.rules.template").splitlines() if "__" in line
    ]

    assert leftover == []


def test_the_gaming_rule_grants_the_unit_the_switch_is(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same agreement the run rule has to reach, between two more files.
    A rule naming a different unit than the one that exists is an authorisation
    error naming neither."""
    monkeypatch.setenv("WORKBENCH_GAMING_USER", "ian")

    rule = render_unit("workbench-gaming.rules.template")
    granted = re.search(r'action\.lookup\("unit"\) === "([^"]+)"', rule)

    assert granted is not None
    assert granted.group(1) == f"{gaming_unit_name()}.service"


def joined_directives(rendered: str) -> str:
    """A unit file without its commentary.

    These templates explain at length which directives are deliberately absent,
    so asserting that one is missing has to read the directives alone — or the
    explanation of why `Conflicts=` is wrong reads as a `Conflicts=`.
    """
    return "\n".join(
        line for line in rendered.splitlines() if not line.lstrip().startswith(("#", "//"))
    )


def test_the_gaming_rule_grants_the_recorded_person(monkeypatch: pytest.MonkeyPatch) -> None:
    """The whole reason the username is recorded rather than a boolean.
    Sunshine runs in a human's graphical session, so the grant has to name one
    — on the server that is emphatically not the account Workbench runs as,
    though on a laptop checkout the two can happen to coincide."""
    monkeypatch.setenv("WORKBENCH_GAMING_USER", "someone-else")

    granted = re.search(
        r'subject\.user !== "([^"]+)"', render_unit("workbench-gaming.rules.template")
    )

    assert granted is not None
    assert granted.group(1) == "someone-else"


def test_the_switch_runs_as_root_because_it_drives_ollama(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unlike every other unit here. Stopping ollama.service needs it, and the
    unit writes nothing into the deployment, so it leaves no root-owned file
    for the service account to trip over."""
    monkeypatch.setenv("WORKBENCH_GAMING_USER", "ian")
    service = render_unit("workbench-gaming.service.template")

    assert re.search(r"^User=root$", service, re.MULTILINE)
    assert re.search(r"^RemainAfterExit=yes$", service, re.MULTILINE)
    # Never enabled, never wanted at boot: a reboot is what clears a stuck one.
    assert "[Install]" not in joined_directives(service)


def test_the_switch_does_not_conflict_with_ollama(monkeypatch: pytest.MonkeyPatch) -> None:
    """`Conflicts=` is symmetric, so anything starting ollama would kill a live
    game, and an ExecStop that starts a unit it is ordered against deadlocks.
    The exclusion is one-directional on purpose, and this pins that."""
    monkeypatch.setenv("WORKBENCH_GAMING_USER", "ian")
    service = render_unit("workbench-gaming.service.template")

    assert "Conflicts=" not in joined_directives(service)


def test_a_run_may_open_enough_files_to_run_a_test_suite() -> None:
    """At systemd's default 1,024 this project's own suite cannot finish:
    part 1 of task 64 crashed at pytest teardown with "Too many open files"."""
    assert "LimitNOFILE=65536" in render_unit("workbench-run@.service.template")


def test_a_named_logins_token_can_be_refreshed() -> None:
    """A named login's token can be refreshed."""
    assert ".claude-logins" in render_unit("workbench-run@.service.template")


def test_no_placeholder_survives_in_the_node_rule_or_its_units(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rule naming `__USER__` grants nobody, and the Play button is refused
    with an authorisation error that names neither."""
    monkeypatch.setenv("WORKBENCH_GAMING_USER", "ian")

    for template in (
        "workbench-node.rules.template",
        "workbench-node.service.template",
        "workbench-steam-up.service.template",
    ):
        leftover = [line for line in render_unit(template).splitlines() if "__" in line]
        assert leftover == [], template


def test_the_node_rule_grants_the_listener_exactly_its_buttons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The listener is unauthenticated on the LAN, so its account must be able
    to start the stream and Steam and nothing else at all."""
    monkeypatch.setenv("WORKBENCH_GAMING_USER", "ian")
    rule = render_unit("workbench-node.rules.template")

    subject = re.search(r'subject\.user !== "([^"]+)"', rule)
    runs_as = re.search(
        r"^User=(.+)$", render_unit("workbench-node.service.template"), re.MULTILINE
    )
    granted = set(re.findall(r'unit === "([^"]+)"', rule))

    # The agreement the run rule has to reach too: the account the listener
    # runs as is the one the rule names, or every press is refused.
    assert subject is not None and runs_as is not None
    assert subject.group(1) == runs_as.group(1)
    assert granted == {CLIENT_UNIT_NAME, f"{steam_up_unit_name()}.service"}


def test_the_listener_never_runs_as_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """The listener never runs as root."""
    service = joined_directives(render_unit("workbench-node.service.template"))

    assert "User=root" not in service
    assert re.search(r"^User=\S+$", service, re.MULTILINE)
    assert "-m workbench.node_control" in service
    assert node_control_unit_name() == "workbench-node"


def test_steam_is_started_in_the_players_own_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    """Steam is started in the player's own manager."""
    monkeypatch.setenv("WORKBENCH_GAMING_USER", "ian")
    service = joined_directives(render_unit("workbench-steam-up.service.template"))

    assert f"--user -M ian@ start {STEAM_UNIT_NAME}" in service
    # Started again on every press, so it must not stay "active".
    assert "RemainAfterExit" not in service


def test_a_project_session_can_write_clones_but_not_the_database(
    rendered: Mapping[str, str],
) -> None:
    """Its project's clone is where it works; the database beside it is the one
    file GitHub cannot give back."""
    unit = directives(rendered[f"{PROJECT_SESSION_NAME}@.service"])

    assert any(line.endswith("/data/repos") for line in unit if line.startswith("ReadWritePaths="))
    assert not any(line.endswith("/data") for line in unit if line.startswith("ReadWritePaths="))
    assert "ExecStart=" in "".join(unit)
    assert any(line.endswith("-m workbench.remote_control --project %i") for line in unit)
