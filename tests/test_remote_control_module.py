"""The remote-control wrapper and its unit's own convergence, without a real
pty or a real systemd.

`workbench.remote_control.main` is the thing `ExecStart=` actually runs — see
that module for why it exists rather than invoking the CLI directly. These
pin the three things worth getting wrong: no CLI found, an ordinary exit, and
a signal-terminated child folding into the same plain non-zero rather than
something more precise nobody asked for.

`setup.unit_files.converge_remote_control_unit` is the deploy-time half: restart only
when the unit's own name is in the `changed` set it was handed, never on an
unrelated change elsewhere in the app — see the function's own docstring for
why that restraint matters for a unit that may be a person's live session.
"""

from pathlib import Path

import pytest

from workbench import remote_control
from workbench.setup import service, system, unit_files


@pytest.fixture(autouse=True)
def no_config_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start from the default login, whatever the machine is set to."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)


def waitstatus(*, exit_code: int | None = None, signal: int | None = None) -> int:
    """A raw `os.wait()`-style status, encoded the way the kernel actually
    does it — exit code in the high byte, signal number in the low seven bits
    — so these tests exercise the real `os.WIFEXITED`/`os.WEXITSTATUS` rather
    than a stand-in for them."""
    if signal is not None:
        return signal
    return (exit_code or 0) << 8


def test_main_fails_without_a_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    """The standing session fails if there is no CLI to run."""
    monkeypatch.setattr(remote_control, "remote_control_argv", lambda name=None: None)

    assert remote_control.main([]) == 1


def test_main_returns_the_wrapped_commands_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    """The standing session ends with its command's exit code."""
    monkeypatch.setattr(
        remote_control, "remote_control_argv", lambda name=None: ["claude", "--remote-control"]
    )
    monkeypatch.setattr(remote_control.pty, "spawn", lambda argv: waitstatus(exit_code=2))

    assert remote_control.main([]) == 2


def test_main_folds_a_signal_into_a_plain_nonzero_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    """`pty.spawn`'s status is `os.wait`-shaped, not a plain exit code — a
    child killed by a signal is not `WIFEXITED`, and `Restart=always` only
    needs "did it exit", so this is reported as 1 rather than guessed at."""
    monkeypatch.setattr(
        remote_control, "remote_control_argv", lambda name=None: ["claude", "--remote-control"]
    )
    monkeypatch.setattr(remote_control.pty, "spawn", lambda argv: waitstatus(signal=9))

    assert remote_control.main([]) == 1


def test_converge_remote_control_unit_restarts_only_its_own_unit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The standing session restarts only when its own unit changed."""
    monkeypatch.setattr(unit_files, "remote_control_unit_name", lambda: "workbench-remote-control")
    monkeypatch.setattr(service, "remote_control_unit_name", lambda: "workbench-remote-control")
    calls: list[list[str]] = []
    monkeypatch.setattr(system, "run", lambda argv, **_kwargs: calls.append(argv))

    unit_files.converge_remote_control_unit({"workbench-remote-control.service", "other.service"})

    assert calls == [["systemctl", "try-restart", "workbench-remote-control.service"]]


def test_converge_remote_control_unit_leaves_an_unchanged_unit_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A standing session whose unit did not change is left running."""
    monkeypatch.setattr(unit_files, "remote_control_unit_name", lambda: "workbench-remote-control")
    monkeypatch.setattr(service, "remote_control_unit_name", lambda: "workbench-remote-control")
    calls: list[list[str]] = []
    monkeypatch.setattr(system, "run", lambda argv, **_kwargs: calls.append(argv))

    unit_files.converge_remote_control_unit({"other.service"})

    assert calls == []


def test_main_answers_first_run_setup_before_starting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The CLI's first-run questions are answered before it starts."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    order: list[str] = []
    monkeypatch.setattr(
        remote_control, "skip_first_run_setup", lambda cfg, ws: order.append(f"setup {cfg}")
    )
    monkeypatch.setattr(
        remote_control, "remote_control_argv", lambda name=None: ["claude", "--remote-control"]
    )
    monkeypatch.setattr(
        remote_control.pty, "spawn", lambda argv: order.append("spawn") or waitstatus(exit_code=0)
    )

    assert remote_control.main([]) == 0
    assert order == [f"setup {tmp_path / '.claude.json'}", "spawn"]
