"""The checks that stand in for a document nobody reads, run together.

Two things are pinned harder than the rest. That `UNKNOWN` never becomes
`FAIL` — a warning which fires when the checker itself breaks is one people
learn to ignore, and then miss the real one. And that every failure carries
argv rather than advice, because that is the entire difference between this and
the README paragraph it replaces.
"""

import json
from pathlib import Path
from typing import Never

import pytest
from doctor_support import account

from workbench import doctor
from workbench.health import head, inference, probes, records
from workbench.health.records import CheckState

# --- Running them all ----------------------------------------------------------


def test_a_check_that_crashes_becomes_unknown_rather_than_a_traceback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A doctor that dies tells you less than one that says it could not tell."""

    def explode() -> Never:
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(doctor, "HEAD_CHECKS", (explode,))

    results = doctor.run_checks(network=False)

    assert [check.state for check in results] == [CheckState.UNKNOWN]
    assert not results[0].failed


def test_offline_skips_the_checks_that_need_a_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Offline, the checks that need a network are skipped."""
    monkeypatch.setattr(doctor, "check_deploy_key", lambda: pytest.fail("the network was reached"))
    monkeypatch.setattr(
        doctor, "check_github_token_works", lambda: pytest.fail("the network was reached")
    )
    monkeypatch.setattr(doctor, "HEAD_CHECKS", (head.check_snapshot_source,))

    assert doctor.run_checks(network=False)


def test_offline_drops_the_network_checks_from_the_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`--offline` leaves the network checks out of the report."""
    monkeypatch.setattr(probes, "running_account", lambda: account(tmp_path))

    keys = {check.key for check in doctor.run_checks(network=False)}

    assert "deploy-key" not in keys
    assert "github-token-works" not in keys


def test_whether_the_token_exists_survives_offline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The page banner probes with --offline. A machine that cannot open pull
    requests has to say so there, not only to whoever runs the doctor by hand —
    which is the whole reason this check does no network I/O."""
    monkeypatch.setattr(probes, "running_account", lambda: account(tmp_path))

    keys = {check.key for check in doctor.run_checks(network=False)}

    assert "github-token" in keys


def all_states(*states: CheckState) -> list[records.Check]:
    """One check in each of these states."""
    return [
        records.Check(key=f"k{index}", title="t", state=state, detail="d")
        for index, state in enumerate(states)
    ]


# --- The command line ----------------------------------------------------------


def test_warnings_and_unknowns_do_not_fail_the_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Warnings and unknowns do not fail the command."""
    monkeypatch.setattr(
        doctor, "run_checks", lambda **_k: all_states(CheckState.WARN, CheckState.UNKNOWN)
    )

    assert doctor.main([]) == 0


def test_one_failure_fails_the_command(monkeypatch: pytest.MonkeyPatch) -> None:
    """One failure fails the command."""
    monkeypatch.setattr(
        doctor, "run_checks", lambda **_k: all_states(CheckState.OK, CheckState.FAIL)
    )

    assert doctor.main([]) == 1


def test_json_mode_writes_one_object_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """stdout is the interface here, and the caller parsing it is a web request
    that has no way to ask what went wrong with the stream."""
    monkeypatch.setattr(doctor, "run_checks", lambda **_k: all_states(CheckState.OK))

    doctor.main(["--json"])

    payload = json.loads(capsys.readouterr().out)
    assert [check["state"] for check in payload["checks"]] == ["ok"]


def test_an_unknown_option_is_refused_rather_than_ignored() -> None:
    """An unknown option is refused rather than ignored."""
    assert doctor.main(["--dry-run"]) == 2


def test_a_failure_with_no_single_command_still_reaches_the_to_do_list(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A deploy key is a public half to paste, not a command to run. Filtering
    the list on `fix` quietly dropped it — and a FAIL missing from the list of
    things to do is worse than a slightly longer list."""
    check = records.Check(
        key="deploy-key",
        title="The account can push to GitHub",
        state=CheckState.FAIL,
        detail="Add this key: ssh-ed25519 AAAA-paste-me",
    )

    with caplog.at_level("INFO"):
        doctor.report([check])

    assert "ssh-ed25519 AAAA-paste-me" in caplog.text
    assert caplog.text.count("The account can push to GitHub") == 2


def _declare(
    monkeypatch: pytest.MonkeyPatch,
    *,
    inference: bool = False,
    gaming: bool = False,
    client: bool = False,
) -> None:
    """Say what this node was installed to do, for the selection tests below.

    All three are patched every time, deliberately. Patching only the one a
    test cares about leaves the others reading the real markers, which is how
    two of these tests used to pass for a reason that had nothing to do with
    what they claimed to assert.
    """
    monkeypatch.setattr(doctor, "is_node", lambda: True)
    monkeypatch.setattr(doctor, "is_inference_node", lambda: inference)
    monkeypatch.setattr(doctor, "is_gaming_node", lambda: gaming)
    monkeypatch.setattr(doctor, "is_client_node", lambda: client)


def test_a_gaming_node_gets_the_gaming_checks_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """A gaming node gets the gaming checks too."""
    _declare(monkeypatch, inference=True, gaming=True)

    checks = doctor.checks_for_this_machine()

    assert set(doctor.GAMING_CHECKS) <= set(checks)
    assert set(doctor.NODE_CHECKS) <= set(checks)


def test_a_plain_node_does_not_get_the_gaming_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    """A plain node does not get the gaming checks."""
    _declare(monkeypatch, inference=True)

    checks = doctor.checks_for_this_machine()

    assert set(doctor.GAMING_CHECKS).isdisjoint(checks)
    assert set(doctor.NODE_CHECKS) <= set(checks)


def test_a_node_that_declares_nothing_answers_only_the_base_questions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--role=node` on its own is the smallest machine that can be reached and
    kept up to date. It has no GPU to report on and no endpoint to probe."""
    _declare(monkeypatch)

    assert doctor.checks_for_this_machine() == doctor.NODE_CHECKS


def test_a_client_node_is_not_asked_about_a_gpu_or_a_model_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bug this pins down: these checks used to live in `NODE_CHECKS`, so a
    Raspberry Pi whose job is to display a stream reported a missing card and a
    dead inference endpoint. Both true, neither actionable, and noise is how a
    report stops being read."""
    _declare(monkeypatch, client=True)

    checks = doctor.checks_for_this_machine()

    assert set(doctor.CLIENT_CHECKS) <= set(checks)
    assert inference.check_gpu not in checks
    assert inference.check_inference_endpoint not in checks


def test_an_inference_node_is_asked_about_its_gpu(monkeypatch: pytest.MonkeyPatch) -> None:
    """An inference node is asked about its GPU."""
    _declare(monkeypatch, inference=True)

    checks = doctor.checks_for_this_machine()

    assert set(doctor.INFERENCE_CHECKS) <= set(checks)


def test_one_machine_can_be_asked_every_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """Capabilities compose. A laptop that serves models, lends its GPU to a
    television and shows a stream is a legitimate, if unlikely, machine."""
    _declare(monkeypatch, inference=True, gaming=True, client=True)

    checks = doctor.checks_for_this_machine()

    for group in (
        doctor.NODE_CHECKS,
        doctor.INFERENCE_CHECKS,
        doctor.GAMING_CHECKS,
        doctor.CLIENT_CHECKS,
    ):
        assert set(group) <= set(checks)
