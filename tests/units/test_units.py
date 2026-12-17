"""The systemd units, checked before they can reach a machine.

A typo in a unit file is invisible until systemd refuses to load it, and by
then it has already been deployed — the automatic deployer rewrites units as
part of a deploy, so a bad template could take the service down without anyone
running a command. The container-based install test cannot catch this either,
because a plain container has no systemd and skips units entirely.

These run wherever pytest does; the `systemd-analyze` check skips itself when
that tool is absent.
"""

import re
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest
from units_support import PROJECT_SESSION_NAME, SERVICE_NAME, directives

from workbench.setup.unit_files import render_unit

UNIT_NAMES = [
    "workbench.service",
    "workbench-deploy.service",
    "workbench-deploy.timer",
    "workbench-run@.service",
    "workbench-remote-control.service",
    "workbench-project-session@.service",
]


DEPLOY_NAME = "workbench-deploy"


RUN_NAME = "workbench-run"


REMOTE_CONTROL_NAME = "workbench-remote-control"


def test_every_unit_is_rendered(rendered: Mapping[str, str]) -> None:
    """Every unit this instance installs has a rendered template."""
    assert set(rendered) == {
        f"{SERVICE_NAME}.service",
        f"{DEPLOY_NAME}.service",
        f"{DEPLOY_NAME}.timer",
        f"{RUN_NAME}@.service",
        f"{REMOTE_CONTROL_NAME}.service",
        f"{PROJECT_SESSION_NAME}@.service",
    }


@pytest.mark.parametrize("unit", UNIT_NAMES)
def test_no_placeholder_survives(rendered: Mapping[str, str], unit: str) -> None:
    """An unsubstituted `__REPO__` would be a path systemd cannot resolve.

    Directives only. These templates carry comments naming the placeholders
    they argue against — including one explaining why the schedule is no longer
    rendered — and prose that mentions a placeholder is not a placeholder that
    leaked into a setting.
    """
    leftover = [line for line in directives(rendered[unit]) if "__" in line]

    assert leftover == []


def test_no_placeholder_survives_in_the_render_templates() -> None:
    """`render.py`'s two templates are not among `units()` either — a gaming
    node's render surface is its own dispatch point, not a system unit every
    machine renders — so, same as the polkit rule, they sit outside the check
    above and need their own."""
    for template in ("xorg-dummy.conf.template", "workbench-x11.service.template"):
        leftover = [line for line in render_unit(template).splitlines() if "__" in line]
        assert leftover == [], template


def test_the_x11_unit_is_root_and_starts_at_boot() -> None:
    """A system unit, not a user one, and root rather than the narrow default:
    found the hard way that opening the VT this needs is root-only on a
    machine with no setuid `Xorg.wrap` — a `systemd --user` unit can never be
    root at all, by construction, whatever its account's own group
    memberships are. See the template's own comment."""
    rendered = render_unit("workbench-x11.service.template")

    assert "[Install]" in rendered
    assert "WantedBy=multi-user.target" in rendered
    # No User= at all: system units default to root, and root is the point.
    assert "User=" not in directives(rendered)


def test_the_xorg_dummy_config_drives_the_real_gpu() -> None:
    """Deliberately not Xorg's own `dummy` driver, which would mean NvFBC has a
    software framebuffer to read from instead of the actual card."""
    rendered = render_unit("xorg-dummy.conf.template")

    assert 'Driver "nvidia"' in rendered
    assert 'Driver "dummy"' not in rendered


def test_no_placeholder_survives_in_the_polkit_rule() -> None:
    """The rule is rendered by the same function but is not one of `units()`,
    so it sat outside the check above — which is a bad place for it. An
    unsubstituted `__USER__` there is not a broken path, it is a rule granting
    nothing to nobody, and every run failing at start with an authorisation
    error that names neither the unit nor the account."""
    leftover = [
        line for line in render_unit("workbench-run.rules.template").splitlines() if "__" in line
    ]

    assert leftover == []


@pytest.mark.parametrize("as_instance", ["", "staging"])
def test_the_polkit_rule_grants_the_account_the_unit_runs_as(
    monkeypatch: pytest.MonkeyPatch, as_instance: str
) -> None:
    """The agreement three files have to reach without ever seeing each other.

    systemd reads `User=` from the unit; polkit matches `subject.user` against
    the uid that asks. If those two names diverge the service starts perfectly
    and every run dies at the moment it is started, with an error that mentions
    neither file. Nothing else in the suite would catch it.
    """
    monkeypatch.setenv("WORKBENCH_INSTANCE", as_instance)

    rule = render_unit("workbench-run.rules.template")
    service = render_unit("workbench-run@.service.template")

    granted = re.search(r'subject\.user !== "([^"]+)"', rule)
    runs_as = re.search(r"^User=(.+)$", service, re.MULTILINE)

    assert granted is not None and runs_as is not None
    assert granted.group(1) == runs_as.group(1)


def test_the_polkit_rule_grants_only_this_instances_units(staging: Mapping[str, str]) -> None:
    """Production and staging grant different unit patterns. A rule that
    matched the other instance's would let staging start production's runs."""
    monkeypatch_free_rule = render_unit("workbench-run.rules.template")

    assert "workbench-staging-run" in monkeypatch_free_rule
    assert "workbench-run@" not in monkeypatch_free_rule


def test_a_run_can_read_the_token_that_opens_pull_requests() -> None:
    """The two halves of publishing use different credentials, and only one of
    them is a secret. Pushing rides the service account's deploy key, which the
    account simply has; opening the pull request needs WORKBENCH_GITHUB_TOKEN
    through the API, which reaches the process only from this file.

    Without it `_publish` pushes, finds no token, and leaves a notice saying it
    is not set in /etc/workbench/env — on a machine where it is set correctly,
    because the deployer was the only unit reading that file. The failure is
    quiet by design: publishing never fails a run, so the symptom is pull
    requests that never appear and a run that still says it succeeded.
    """
    unit = render_unit("workbench-run@.service.template")

    assert "EnvironmentFile=-/etc/workbench/env" in directives(unit)


def test_the_token_is_optional_rather_than_required() -> None:
    """The leading `-`. A fresh install has no /etc/workbench/env at all, and a
    unit that demanded one would fail to start every run on a machine that is
    otherwise working — turning a missing pull request into a missing run.
    """
    for line in directives(render_unit("workbench-run@.service.template")):
        if line.startswith("EnvironmentFile="):
            assert line.startswith("EnvironmentFile=-"), line


def test_the_app_runs_unprivileged(rendered: Mapping[str, str]) -> None:
    """The whole security posture rests on this one line."""
    unit = rendered[f"{SERVICE_NAME}.service"]

    assert "User=root" not in unit
    assert any(line.startswith("User=") for line in unit.splitlines())


def test_the_deployer_runs_as_root(rendered: Mapping[str, str]) -> None:
    """It restarts the service, which an unprivileged user cannot do."""
    assert "User=root" in rendered[f"{DEPLOY_NAME}.service"]


def test_the_deployer_is_a_oneshot(rendered: Mapping[str, str]) -> None:
    """A long-running Type would make the timer refuse to fire it again."""
    assert "Type=oneshot" in rendered[f"{DEPLOY_NAME}.service"]


def test_the_deployer_is_not_the_app(rendered: Mapping[str, str]) -> None:
    """Separate units mean the restart lands on a different cgroup.

    If the deployer shared a unit with the app, restarting the app would kill
    the process doing the restarting — the self-deployment trap.
    """
    app = rendered[f"{SERVICE_NAME}.service"]
    deployer = rendered[f"{DEPLOY_NAME}.service"]

    assert "uvicorn" in app
    assert "uvicorn" not in deployer
    assert "workbench.deploy" in deployer
    assert "workbench.deploy" not in app


def test_the_timer_repeats_and_catches_up(rendered: Mapping[str, str]) -> None:
    """A calendar schedule, which repeats, and Persistent, which now works.

    `Persistent=` only applies to `OnCalendar=` timers. It was in this file
    for weeks alongside a monotonic schedule, documented as catching up a
    check missed while the machine was off, and doing nothing at all.
    """
    timer = rendered[f"{DEPLOY_NAME}.timer"]

    assert "OnCalendar=" in timer
    assert "Persistent=true" in timer
    assert "WantedBy=timers.target" in timer


def test_the_timer_survives_being_restarted(rendered: Mapping[str, str]) -> None:
    """The property the old assertion was blind to, having asserted the bug.

    A monotonic timer measures from an anchor — the boot, or the last time the
    service it triggers ran. Restart it any later than boot and both anchors
    are gone: the boot moment cannot recur, and the interval has nothing to
    measure from until the service runs, which is what the timer was meant to
    cause. systemd parks it at `active (elapsed)`, reporting itself enabled and
    active, and never fires again until reboot.

    That is not hypothetical: `install_units` restarts this timer on purpose
    whenever the rendered file changes, so the one path meant to update the
    schedule was the path that turned deployment off. A calendar schedule has
    no anchor to lose.
    """
    settings = directives(rendered[f"{DEPLOY_NAME}.timer"])

    assert not [line for line in settings if line.startswith(("OnBootSec=", "OnUnitActiveSec="))]
    assert any(line.startswith("OnCalendar=") for line in settings)


def test_the_schedule_is_one_systemd_accepts(rendered: Mapping[str, str]) -> None:
    """A calendar expression is a small language, and a typo in it does not
    fail loudly — it produces a timer that simply never fires."""
    schedule = next(
        line.split("=", 1)[1]
        for line in directives(rendered[f"{DEPLOY_NAME}.timer"])
        if line.startswith("OnCalendar=")
    )

    checked = subprocess.run(
        ["systemd-analyze", "calendar", schedule],
        capture_output=True,
        text=True,
        check=False,
    )
    if checked.returncode != 0 and "command not found" in checked.stderr:
        pytest.skip("systemd-analyze is not available here")

    assert checked.returncode == 0, checked.stderr
    # It has to actually recur. `systemd-analyze` accepts a one-shot timestamp
    # perfectly happily, and that would deploy once and never again.
    assert "Next elapse:" in checked.stdout


def test_the_timer_names_the_service_it_triggers() -> None:
    """systemd pairs a timer with the service of the same stem, so the names
    have to stay in lockstep even though nothing references them explicitly."""
    timer = f"{DEPLOY_NAME}.timer"
    service = f"{DEPLOY_NAME}.service"

    assert timer.removesuffix(".timer") == service.removesuffix(".service")
    assert {timer, service} <= set(UNIT_NAMES)


def test_no_secret_is_baked_into_a_unit(rendered: Mapping[str, str]) -> None:
    """Credentials belong in EnvironmentFile, which is not in the repository.

    Scans directives only. Comments are allowed to *mention* tokens — they have
    to, to explain where the real one lives — so matching on prose would make
    this fail for documenting itself.
    """
    secretish = ("token", "password", "api_key", "secret")

    for unit, text in rendered.items():
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if not stripped.startswith("Environment="):
                continue

            _, _, assignment = stripped.partition("Environment=")
            name, _, value = assignment.partition("=")
            if any(word in name.lower() for word in secretish):
                assert value == "", f"{unit} assigns {name} a literal value"


# --- PrivateTmp ----------------------------------------------------------------


@pytest.mark.skipif(shutil.which("systemd-analyze") is None, reason="systemd-analyze not present")
def test_systemd_accepts_the_units(rendered: Mapping[str, str], tmp_path: Path) -> None:
    """The real parser's opinion, rather than ours.

    Catches unknown directives and malformed values that string assertions
    above would happily let through.
    """
    for unit, text in rendered.items():
        (tmp_path / unit).write_text(text)

    result = subprocess.run(
        ["systemd-analyze", "verify", *(str(tmp_path / unit) for unit in rendered)],
        capture_output=True,
        text=True,
        check=False,
    )

    # Complaints about *our* units name them; systemd also emits unrelated
    # warnings about whatever is installed on the host, which are not ours.
    ours = [
        line
        for line in (result.stderr + result.stdout).splitlines()
        if any(unit in line for unit in rendered)
    ]

    assert ours == [], "\n".join(ours)


def test_every_timer_placeholder_is_one_an_older_installer_provides() -> None:
    """A template is read from the new checkout and rendered by the old
    installer — the deployer imports its own code before it pulls. So a
    template needing a placeholder the running renderer has never heard of
    emits it verbatim, and `OnCalendar=__SCHEDULE__` is a bad unit file setting
    that fails the timer restart and kills the timer.

    Adding a placeholder is safe, because the old renderer simply never
    encounters it. Requiring a *new* one in an existing template is not. This
    pins the timer's schedule as literal text for that reason.
    """
    template = (Path("deploy") / "workbench-deploy.timer.template").read_text()
    schedule = [line for line in template.splitlines() if line.startswith("OnCalendar=")]

    assert schedule == ["OnCalendar=*:0/5"]
    assert "__" not in schedule[0]
