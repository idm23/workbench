"""Setting up a client node: its unit, fan, sound, display and controllers."""

import os
import pwd
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

from workbench import install_node
from workbench.config.machine import DEFAULT_FAN_TEMP_MILLICELSIUS
from workbench.config.service import CLIENT_UNIT_NAME
from workbench.node import client, packages
from workbench.setup import system
from workbench.setup.system import InstallError


def test_a_client_node_does_not_claim_to_serve_a_model(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """It used to. A client node finished its install announcing that it was
    "serving qwen3:8b" at a loopback endpoint nothing listened on, and told the
    reader to point a head at it. Every word false, printed in bold, by an
    install that had otherwise succeeded."""
    monkeypatch.setattr(install_node, "is_inference_node", lambda: False)
    monkeypatch.setattr(install_node, "is_gaming_node", lambda: False)
    monkeypatch.setattr(install_node, "is_client_node", lambda: True)
    monkeypatch.setattr(install_node, "stream_host", lambda: "192.168.1.155")

    with caplog.at_level("INFO"):
        install_node.report_success()

    assert "serving" not in caplog.text
    assert "11434" not in caplog.text
    assert "ollama" not in caplog.text
    # It should say what it actually does, and what is left.
    assert "streaming to a screen" in caplog.text
    assert "192.168.1.155" in caplog.text


def test_an_inference_node_still_gets_its_endpoint_and_commands(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An inference node still gets its endpoint and commands."""
    monkeypatch.setattr(install_node, "is_inference_node", lambda: True)
    monkeypatch.setattr(install_node, "is_gaming_node", lambda: False)
    monkeypatch.setattr(install_node, "is_client_node", lambda: False)

    with caplog.at_level("INFO"):
        install_node.report_success()

    assert "11434" in caplog.text
    assert "ollama" in caplog.text


def test_the_client_unit_renders_without_a_compositor(monkeypatch: pytest.MonkeyPatch) -> None:
    """The client must be drivable from a script. moonlight-qt is not: it
    ignores --video-decoder, ignores videodecoderselection in its own config
    file, and shows its pairing PIN only in a GUI dialog - unobtainable over
    SSH on a machine with no desktop. Moonlight Embedded is CLI-native, which
    is why the unit calls `moonlight` and sets no window-system hints at all."""
    real = pwd.getpwuid(os.getuid())

    unit = client._client_unit("192.168.1.155", real)

    assert "/usr/local/bin/moonlight stream 192.168.1.155" in unit
    assert "-app Desktop" in unit
    # No Qt platform, no SDL video driver: there is no window system to hint at.
    assert "SDL_VIDEODRIVER" not in unit
    assert "moonlight-qt" not in unit
    # Audio needs the runtime dir, or the stream plays video in silence.
    assert "XDG_RUNTIME_DIR" in unit
    assert f"User={real.pw_name}" in unit
    # It must come back by itself: nobody is looking at this machine.
    assert "Restart=on-failure" in unit
    assert "WantedBy=multi-user.target" in unit


def test_no_fan_gpio_means_no_overlay_is_written(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The most important case. A node with no fan, or one wired straight to
    5V with no control line, must not get a `gpio-fan` overlay: an overlay
    naming a pin that controls nothing looks exactly like working thermal
    management and silently is not."""
    monkeypatch.setattr(client, "fan_gpio", lambda: None)
    written = []
    monkeypatch.setattr(system, "write_privileged", lambda *a, **k: written.append(a))

    assert client.configure_fan() is False
    assert written == []


def test_the_fan_overlay_names_the_recorded_pin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The fan overlay names the recorded pin."""
    config = tmp_path / "config.txt"
    config.write_text("dtparam=audio=on\n")
    monkeypatch.setattr(client, "fan_gpio", lambda: 14)
    monkeypatch.setattr(client, "BOOT_CONFIG", config)
    written = {}
    monkeypatch.setattr(
        system, "write_privileged", lambda target, content, **k: written.update(body=content)
    )

    assert client.configure_fan() is True
    assert "dtoverlay=gpio-fan,gpiopin=14,temp=60000" in written["body"]
    # Whatever was already there is kept.
    assert "dtparam=audio=on" in written["body"]


def test_rewriting_the_fan_overlay_replaces_rather_than_appends(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A re-install must converge. Appending would stack a second overlay per
    run, and two gpio-fan overlays on one pin is not twice the cooling."""
    config = tmp_path / "config.txt"
    monkeypatch.setattr(client, "BOOT_CONFIG", config)
    monkeypatch.setattr(client, "fan_gpio", lambda: 14)

    body = {}
    monkeypatch.setattr(
        system, "write_privileged", lambda target, content, **k: body.update(t=content)
    )
    config.write_text("dtparam=audio=on\n")
    client.configure_fan()

    # Feed its own output back in, then ask for a different pin.
    config.write_text(body["t"])
    monkeypatch.setattr(client, "fan_gpio", lambda: 18)
    client.configure_fan()

    assert body["t"].count("dtoverlay=gpio-fan") == 1
    assert "gpiopin=18" in body["t"]
    assert "gpiopin=14" not in body["t"]


def test_an_unchanged_fan_overlay_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An unchanged fan overlay writes nothing."""
    config = tmp_path / "config.txt"
    monkeypatch.setattr(client, "BOOT_CONFIG", config)
    monkeypatch.setattr(client, "fan_gpio", lambda: 14)
    config.write_text(
        "dtparam=audio=on\n\n" + client._fan_block(14, DEFAULT_FAN_TEMP_MILLICELSIUS) + "\n"
    )
    monkeypatch.setattr(system, "write_privileged", lambda *a, **k: pytest.fail("nothing changed"))

    assert client.configure_fan() is False


def test_the_fan_pin_argument_is_parsed_in_both_spellings(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fan's GPIO can be given with or without an equals sign."""
    for argv in (["--fan-gpio", "14"], ["--fan-gpio=14"]):
        monkeypatch.setattr(sys, "argv", ["install_node.py", *argv])
        assert install_node._fan_gpio_argument() == 14


def test_a_nonsense_fan_pin_is_refused_rather_than_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """A nonsense fan pin is refused rather than ignored."""
    monkeypatch.setattr(sys, "argv", ["install_node.py", "--fan-gpio=banana"])
    with pytest.raises(InstallError):
        install_node._fan_gpio_argument()


def test_the_client_grants_journal_access_so_its_doctor_check_can_answer() -> None:
    """Without `systemd-journal` the service account cannot open the unit's
    journal, so the decoder check reports `unknown` forever whatever the
    machine is doing - a check occupying the space where an answer would go."""
    assert "systemd-journal" in client.CLIENT_GROUPS


def test_a_built_client_is_not_rebuilt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Idempotent on the only check that means anything: does the binary run."""
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/local/bin/moonlight")
    monkeypatch.setattr(system, "run_as_account", lambda *a, **k: pytest.fail("nothing to rebuild"))

    assert client.build_moonlight(pwd.getpwuid(os.getuid())) is True


def test_client_audio_is_pushed_out_of_hdmi(monkeypatch: pytest.MonkeyPatch) -> None:
    """PipeWire's default on a Pi is the 3.5mm jack, which on a machine wired to
    a television by one HDMI cable is always wrong - and silently so: the
    stream carries perfect audio to a socket with nothing in it. Hit twice on
    real hardware, once per Pi, because nothing anywhere reports it."""
    real = pwd.getpwuid(os.getuid())

    class Listing:
        returncode = 0
        stderr = ""
        stdout = (
            "  Sinks:\n"
            "   *   68. Built-in Audio Stereo               [vol: 0.40]\n"
            "       69. Built-in Audio Digital Stereo (HDMI) [vol: 0.40]\n"
        )

    calls = []
    monkeypatch.setattr(
        system, "run_as_account", lambda argv, *a, **k: calls.append(argv) or Listing()
    )

    assert client.prefer_hdmi_audio(real) is True
    assert ["wpctl", "set-default", "69"] in calls
    # 69, not 68: the analogue jack is the one it must not pick.
    assert ["wpctl", "set-default", "68"] not in calls


def test_no_hdmi_sink_is_a_warning_not_a_crash(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """No HDMI sink is a warning not a crash."""
    real = pwd.getpwuid(os.getuid())

    class Listing:
        returncode = 0
        stderr = ""
        stdout = "   *   68. Built-in Audio Stereo   [vol: 0.40]\n"

    monkeypatch.setattr(system, "run_as_account", lambda *a, **k: Listing())

    with caplog.at_level("WARNING"):
        assert client.prefer_hdmi_audio(real) is False

    assert "silent" in caplog.text


def test_the_client_unit_grants_the_groups_the_display_needs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`video`/`render` open the DRM devices, `input` is the virtual gamepad,
    `audio` is the HDMI sink. A missing group here is invisible until the one
    path that needed it is the one that breaks."""
    real = pwd.getpwuid(os.getuid())

    unit = client._client_unit("node", real)

    for group in ("video", "render", "input", "audio"):
        assert group in unit


def test_the_stream_host_argument_is_parsed_in_both_spellings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stream host can be given with or without an equals sign."""
    for argv in (["--stream-host", "node-1"], ["--stream-host=node-1"]):
        monkeypatch.setattr(sys, "argv", ["install_node.py", *argv])
        assert install_node._stream_host_argument() == "node-1"


def test_saying_nothing_about_the_stream_host_leaves_it_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same rule as `--head`: a re-install that does not mention it must leave
    a client streaming from exactly what it streamed from before."""
    monkeypatch.setattr(sys, "argv", ["install_node.py", "--role=node"])
    assert install_node._stream_host_argument() is None


def test_a_client_with_no_stream_host_writes_no_unit(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Refused rather than guessed. A unit pointed at nothing would restart
    every five seconds forever, which is a worse way to learn the same thing."""
    monkeypatch.setattr(system, "systemd_is_running", lambda: True)
    monkeypatch.setattr(packages, "package_installed", lambda name: True)
    monkeypatch.setattr(system, "service_passwd", lambda: pwd.getpwuid(os.getuid()))
    monkeypatch.setattr(packages, "in_group", lambda user, group: True)
    monkeypatch.setattr(packages, "ensure_linger", lambda player: None)
    monkeypatch.setattr(client, "stream_host", lambda: None)
    monkeypatch.setattr(client, "build_moonlight", lambda account: True)
    monkeypatch.setattr(client, "prefer_hdmi_audio", lambda account: True)
    monkeypatch.setattr(client, "enable_bluetooth", lambda: True)

    class Ok:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(system, "run_as_account", lambda *a, **k: Ok())
    written = []
    monkeypatch.setattr(system, "write_privileged", lambda *a, **k: written.append(a))

    with caplog.at_level("WARNING"):
        assert client.install_client() is False

    assert written == []
    assert "stream host" in caplog.text


@pytest.fixture
def client_unit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, list[list[str]]]:
    """A client node whose unit lives in this test's own systemd directory."""
    monkeypatch.setattr(client, "SYSTEMD_DIR", tmp_path)
    monkeypatch.setattr(system, "systemd_is_running", lambda: True)
    monkeypatch.setattr(client, "stream_host", lambda: "192.168.1.155")
    monkeypatch.setattr(install_node, "stream_host", lambda: "192.168.1.155")
    monkeypatch.setattr(system, "service_passwd", lambda: pwd.getpwuid(os.getuid()))
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/local/bin/{name}")
    monkeypatch.setattr(
        system,
        "write_privileged",
        lambda target, content, **k: target.write_text(content),
    )
    commands: list[list[str]] = []
    monkeypatch.setattr(system, "run", lambda argv, **k: commands.append(argv))
    return tmp_path / CLIENT_UNIT_NAME, commands


def test_a_stale_client_unit_is_rewritten_and_restarted(
    client_unit: tuple[Path, Sequence[Sequence[str]]],
) -> None:
    """The Pi that ran `moonlight-qt` for twelve days after the change to
    Moonlight Embedded had deployed: the deploy never rewrote the unit, and a
    reload alone would have left the old process running anyway."""
    target, commands = client_unit
    target.write_text("ExecStart=/usr/bin/moonlight-qt stream 192.168.1.155 Desktop\n")

    assert client.converge_client_unit() is True

    assert "/usr/local/bin/moonlight stream 192.168.1.155" in target.read_text()
    assert ["systemctl", "daemon-reload"] in commands
    # try-restart: a client somebody stopped on purpose stays stopped.
    assert ["systemctl", "try-restart", CLIENT_UNIT_NAME] in commands


def test_a_current_client_unit_is_left_alone(
    client_unit: tuple[Path, list[list[str]]],
) -> None:
    """Every deploy tick asks, so an unchanged unit must cost nothing - and
    above all must not restart a stream somebody is watching."""
    _, commands = client_unit
    client.converge_client_unit()
    commands.clear()

    assert client.converge_client_unit() is False
    assert commands == []


def test_a_client_without_moonlight_embedded_keeps_its_old_unit(
    client_unit: tuple[Path, Sequence[Sequence[str]]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A node installed before Moonlight Embedded existed. Pointing its unit at
    a binary it does not have trades an idle client for one restarting every
    five seconds; the installer builds it, and a deploy must not pretend to."""
    target, commands = client_unit
    old = "ExecStart=/usr/bin/moonlight-qt stream 192.168.1.155 Desktop\n"
    target.write_text(old)
    monkeypatch.setattr(shutil, "which", lambda name: None)

    with caplog.at_level("WARNING"):
        assert client.converge_client_unit() is False

    assert target.read_text() == old
    assert commands == []
    assert "Moonlight Embedded is not installed" in caplog.text


def test_a_client_unblocks_bluetooth_and_powers_it_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Raspberry Pi OS ships the radio soft-blocked and systemd restores the
    block every boot, so `bluetoothctl power on` failed with a controller in
    hand and nothing saying why."""
    ran: list[list[str]] = []
    powered: list[list[str]] = []
    monkeypatch.setattr(system, "systemd_is_running", lambda: True)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/sbin/{name}")
    monkeypatch.setattr(system, "run", lambda argv, **k: ran.append(argv))

    class Ok:
        returncode = 0
        stdout = "Changing power on succeeded"
        stderr = ""

    monkeypatch.setattr(subprocess, "run", lambda argv, **k: powered.append(argv) or Ok())

    assert client.enable_bluetooth() is True
    assert ran == [["rfkill", "unblock", "bluetooth"]]
    assert powered == [["bluetoothctl", "power", "on"]]


def test_a_radio_that_will_not_power_on_is_said_out_loud(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A radio that will not power on is said out loud."""
    monkeypatch.setattr(system, "systemd_is_running", lambda: True)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/sbin/{name}")
    monkeypatch.setattr(system, "run", lambda argv, **k: None)

    class Failed:
        returncode = 1
        stdout = "Failed to set power on: org.bluez.Error.Failed"
        stderr = ""

    monkeypatch.setattr(subprocess, "run", lambda argv, **k: Failed())

    with caplog.at_level("WARNING"):
        assert client.enable_bluetooth() is False
    assert "org.bluez.Error.Failed" in caplog.text


def test_no_rfkill_means_nothing_to_unblock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without `rfkill`, the radio is left alone."""
    monkeypatch.setattr(system, "systemd_is_running", lambda: True)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(system, "run", lambda *a, **k: pytest.fail("nothing to run"))

    assert client.enable_bluetooth() is False


def test_the_client_reads_controllers_through_the_kernel_so_its_mapping_applies() -> None:
    """SDL's own HID driver ignores SDL_GAMECONTROLLERCONFIG; found after a
    fresh pairing, when A and B came out swapped with the mapping loaded."""
    import pwd as _pwd

    account = _pwd.struct_passwd(("workbench", "x", 999, 985, "", "/home/workbench", "/bin/sh"))
    unit = client._client_unit("192.168.1.155", account)

    assert "Environment=SDL_JOYSTICK_HIDAPI=0" in unit
    assert f'Environment="SDL_GAMECONTROLLERCONFIG={client.PRO_CONTROLLER_MAPPING}"' in unit
    # By label, because Sunshine's virtual Pro Controller takes them by label.
    assert "a:b1,b:b0,x:b2,y:b3" in client.PRO_CONTROLLER_MAPPING
