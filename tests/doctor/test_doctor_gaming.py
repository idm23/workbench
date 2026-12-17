"""The doctor's checks of a gaming node: Steam, Sunshine and the encoder."""

import json
import pwd
import shutil
from pathlib import Path
from typing import Never

import pytest

from workbench.health import gaming
from workbench.health.records import CheckState


@pytest.fixture
def steam_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Steam installed, for a gaming account whose home is this test's own."""
    monkeypatch.setattr(
        shutil, "which", lambda name: "/usr/games/steam" if name == "steam" else None
    )
    monkeypatch.setattr(gaming, "gaming_user", lambda: "ian")

    class Account:
        pw_dir = str(tmp_path)

    monkeypatch.setattr(pwd, "getpwnam", lambda name: Account())
    return tmp_path


def test_steam_off_the_path_is_still_found(
    steam_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A doctor run from a unit has no `/usr/games` on its PATH."""
    wrapper = steam_home / "steam"
    wrapper.write_text("")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(gaming, "STEAM_WRAPPER", wrapper)

    assert "not installed" not in gaming.check_steam().detail


def test_steam_that_has_never_run_is_not_ready(steam_home: Path) -> None:
    """Installed and green was the whole check once - for the entire time
    Steam had never run, its first launch a dialog nobody could see."""
    check = gaming.check_steam()

    assert check.state is CheckState.WARN
    assert "never run" in check.detail
    assert check.fix is not None and "workbench-steam" in check.fix


def test_steam_nobody_signed_in_to_says_how(steam_home: Path) -> None:
    """A Steam nobody has signed in to says how to."""
    (steam_home / gaming.STEAM_BOOTSTRAPPED).parent.mkdir(parents=True)
    (steam_home / gaming.STEAM_BOOTSTRAPPED).write_text("")

    check = gaming.check_steam()

    assert check.state is CheckState.WARN
    assert check.fix is not None and "QR" in check.fix


def test_steam_signed_in_is_ready_and_says_as_whom(steam_home: Path) -> None:
    """A signed-in Steam is ready, and the check says as whom."""
    (steam_home / gaming.STEAM_BOOTSTRAPPED).parent.mkdir(parents=True)
    (steam_home / gaming.STEAM_BOOTSTRAPPED).write_text("")
    (steam_home / gaming.STEAM_LOGINS).parent.mkdir(parents=True)
    (steam_home / gaming.STEAM_LOGINS).write_text(
        '"users"\n{\n\t"76561198085660128"\n\t{\n\t\t"AccountName"\t\t"cmac433"\n'
        '\t\t"PersonaName"\t\t"newf"\n\t}\n}\n'
    )

    check = gaming.check_steam()

    assert check.state is CheckState.OK
    assert "newf" in check.detail


def test_a_home_the_doctor_cannot_read_is_unknown_not_missing(
    steam_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0750 homes are Ubuntu's default, and the doctor often runs as the
    service account. Not being able to look is not the same as not there."""

    def denied(self: Path) -> Never:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "exists", denied)

    assert gaming.check_steam().state is CheckState.UNKNOWN


def test_steam_missing_warns_with_the_install_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing Steam is a warning, with the command that installs it."""
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(gaming, "STEAM_WRAPPER", tmp_path / "no-steam-here")
    monkeypatch.setattr(gaming, "gaming_user", lambda: "ian")

    check = gaming.check_steam()

    assert check.state is CheckState.WARN
    assert check.fix is not None and "--gaming-user=ian" in check.fix


def test_sunshine_installed_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    """An installed Sunshine passes."""
    monkeypatch.setattr(
        shutil, "which", lambda name: "/usr/bin/sunshine" if name == "sunshine" else None
    )
    assert gaming.check_sunshine().state is CheckState.OK


def test_sunshine_missing_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing Sunshine is a warning."""
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(gaming, "gaming_user", lambda: None)

    check = gaming.check_sunshine()

    assert check.state is CheckState.WARN
    assert check.fix is not None and "<the person>" in check.fix


def test_render_session_unknown_is_reported_as_unknown_not_a_guess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """See render.render_session_is_up's own docstring: no real probe exists
    yet, so `UNKNOWN` is the honest answer, not `OK` or `FAIL`."""
    from workbench import render

    monkeypatch.setattr(render, "render_session_is_up", lambda: None)
    assert gaming.check_render_session().state is CheckState.UNKNOWN


def test_render_session_down_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    """A render surface that is not running is a warning."""
    from workbench import render

    monkeypatch.setattr(render, "render_session_is_up", lambda: False)
    assert gaming.check_render_session().state is CheckState.WARN


def test_render_session_up_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A running render surface passes."""
    from workbench import render

    monkeypatch.setattr(render, "render_session_is_up", lambda: True)
    assert gaming.check_render_session().state is CheckState.OK


def test_sunshine_pairing_is_unknown_without_sunshine_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without Sunshine, whether anything has paired is unknown."""
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert gaming.check_sunshine_paired().state is CheckState.UNKNOWN


def test_sunshine_pairing_reads_the_real_state_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`sunshine_state.json`, beside `apps.json` — found on real hardware, and
    what retired this check's long-standing TODO. The client's own name is
    reported rather than a count, because "paired with roth" answers the
    question a person is actually asking."""
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/sunshine")
    monkeypatch.setattr(gaming, "_sunshine_config_dir", lambda: tmp_path)
    (tmp_path / "sunshine_state.json").write_text(
        json.dumps({"root": {"named_devices": [{"name": "roth", "enabled": "true"}]}})
    )

    check = gaming.check_sunshine_paired()
    assert check.state is CheckState.OK
    assert "roth" in check.detail


def test_sunshine_pairing_warns_when_nothing_has_paired(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A Sunshine that nothing has paired with is a warning."""
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/sunshine")
    monkeypatch.setattr(gaming, "_sunshine_config_dir", lambda: tmp_path)

    check = gaming.check_sunshine_paired()
    assert check.state is CheckState.WARN
    assert "47990" in check.detail


def test_sunshine_pairing_is_unknown_when_the_state_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Mode 0600 in the gaming user's home is the *correct* state, so a person
    running the doctor as themselves must not be told their pairing is gone —
    the same reasoning as the pull request token's check."""
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/sunshine")
    monkeypatch.setattr(gaming, "_sunshine_config_dir", lambda: tmp_path)
    (tmp_path / "sunshine_state.json").write_text("not json at all")

    check = gaming.check_sunshine_paired()
    assert check.state is CheckState.UNKNOWN


def test_the_encoder_check_catches_a_gpu_node_encoding_on_the_cpu(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The check that would have caught the real thing. Sunshine's fallback to
    libx264 is a feature on a node with no GPU and a silent failure on one
    bought for its graphics card, and the only way to tell them apart is to
    ask what was chosen."""
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/sunshine")
    monkeypatch.setattr(gaming, "_sunshine_config_dir", lambda: tmp_path)
    (tmp_path / "sunshine.log").write_text(
        "Error: [h264_nvenc] Driver does not support the required nvenc API version.\n"
        "Info: Found H.264 encoder: libx264 [software]\n"
    )

    check = gaming.check_stream_encoder()
    assert check.state is CheckState.WARN
    assert "CPU" in check.detail


def test_the_encoder_check_is_happy_about_nvenc(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The encoder check is happy about NVENC."""
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/sunshine")
    monkeypatch.setattr(gaming, "_sunshine_config_dir", lambda: tmp_path)
    (tmp_path / "sunshine.log").write_text("Info: Found H.264 encoder: h264_nvenc [nvenc]\n")

    check = gaming.check_stream_encoder()
    assert check.state is CheckState.OK
    assert "h264_nvenc" in check.detail


def test_the_encoder_check_reads_the_most_recent_choice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Sunshine's log is append-only across restarts, so an old software
    fallback must not outvote the nvenc the machine is using today."""
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/sunshine")
    monkeypatch.setattr(gaming, "_sunshine_config_dir", lambda: tmp_path)
    (tmp_path / "sunshine.log").write_text(
        "Info: Found H.264 encoder: libx264 [software]\n"
        "Info: Found H.264 encoder: h264_nvenc [nvenc]\n"
    )

    assert gaming.check_stream_encoder().state is CheckState.OK


def test_the_encoder_check_says_nothing_before_a_first_stream(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An honest UNKNOWN rather than a warning: a node nobody has streamed
    from yet has not chosen badly, it has not chosen."""
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/sunshine")
    monkeypatch.setattr(gaming, "_sunshine_config_dir", lambda: tmp_path)
    (tmp_path / "sunshine.log").write_text("Info: Starting main loop\n")

    assert gaming.check_stream_encoder().state is CheckState.UNKNOWN
