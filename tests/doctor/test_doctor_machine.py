"""The doctor's checks of a client and of any machine: sound, display, fan, radio and disk."""

import json
import subprocess
from pathlib import Path

import pytest

from workbench import doctor
from workbench.health import client, gaming, machine, probes
from workbench.health.records import CheckState
from workbench.jsontypes import JsonObject


def test_the_client_audio_check_catches_sound_going_to_the_wrong_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The failure it exists for is silent: PipeWire's default on a Pi is the
    3.5mm jack, so the stream carries perfect audio to a socket with nothing
    plugged into it. Hit twice on real hardware because nothing reported it."""

    class Listing:
        returncode = 0
        stdout = "   *   68. Built-in Audio Stereo   [vol: 0.40]\n"
        stderr = ""

    monkeypatch.setattr(probes, "run_probe", lambda *a, **k: Listing())

    check = client.check_client_audio()
    assert check.state is CheckState.WARN
    assert "silence" in check.detail


def test_the_client_audio_check_is_happy_about_hdmi(monkeypatch: pytest.MonkeyPatch) -> None:
    """The client audio check is happy about HDMI."""

    class Listing:
        returncode = 0
        stdout = "   *   69. Built-in Audio Digital Stereo (HDMI)  [vol: 0.90]\n"
        stderr = ""

    monkeypatch.setattr(probes, "run_probe", lambda *a, **k: Listing())

    assert client.check_client_audio().state is CheckState.OK


def test_the_client_unit_check_says_running_and_never_streaming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`is-active` knows the process is alive, not that a picture is leaving it.
    A client sat unpaired for twelve days while this said "streaming now"."""

    class Result:
        returncode = 0
        stderr = ""

        def __init__(self, out: str) -> None:
            self.stdout = out

    monkeypatch.setattr(
        probes,
        "run_probe",
        lambda argv, *a, **k: Result("active\n" if "is-active" in argv else "enabled\n"),
    )

    check = client.check_client_unit()
    assert check.state is CheckState.OK
    assert "running" in check.detail
    assert "streaming" not in check.detail


def test_an_uninstalled_client_unit_is_a_warning_with_a_fix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An uninstalled client unit is a warning with a fix."""

    class Missing:
        returncode = 1
        stdout = ""
        stderr = ""

    monkeypatch.setattr(probes, "run_probe", lambda *a, **k: Missing())

    check = client.check_client_unit()
    assert check.state is CheckState.WARN
    assert check.fix is not None


def test_no_fan_declared_is_unknown_not_a_complaint(monkeypatch: pytest.MonkeyPatch) -> None:
    """A node with no fan, or one wired straight to 5V with no control line,
    has nothing to manage and must not be told it is missing something."""
    monkeypatch.setattr(client, "fan_gpio", lambda: None)

    check = client.check_fan_control()
    assert check.state is CheckState.UNKNOWN


def test_a_recorded_pin_with_no_cooling_device_is_a_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The failure worth catching: configured but not actually in effect. An
    overlay that never registered looks exactly like working thermal
    management, which is why this asks the kernel rather than config.txt."""
    monkeypatch.setattr(client, "fan_gpio", lambda: 14)
    monkeypatch.setattr(client, "Path", lambda *a: tmp_path / "nothing-here")

    check = client.check_fan_control()
    assert check.state is CheckState.WARN
    assert "reboot" in check.detail.lower()


def test_a_registered_gpio_fan_is_reported_with_what_it_is_doing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A registered GPIO fan is reported with what it is doing."""
    thermal = tmp_path / "thermal"
    device = thermal / "cooling_device0"
    device.mkdir(parents=True)
    (device / "type").write_text("gpio-fan")
    (device / "cur_state").write_text("0")
    monkeypatch.setattr(client, "fan_gpio", lambda: 14)
    monkeypatch.setattr(client, "Path", lambda *a: thermal)

    check = client.check_fan_control()
    assert check.state is CheckState.OK
    assert "idle" in check.detail

    (device / "cur_state").write_text("1")
    assert "spinning now" in client.check_fan_control().detail


def test_a_client_with_no_stream_host_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    """A client with no stream host says so."""
    monkeypatch.setattr(client, "stream_host", lambda: None)

    check = client.check_stream_host()
    assert check.state is CheckState.WARN
    assert check.fix is not None and "--stream-host" in check.fix


def test_a_blanking_display_is_a_warning_with_the_command_that_stops_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The failure it catches looked exactly like a broken client: a solid
    black stream, ten minutes into a session nobody was touching."""
    monkeypatch.setattr("workbench.render.display_blanks", lambda: True)

    check = gaming.check_display_never_blanks()

    assert check.state is CheckState.WARN
    assert check.fix is not None and "xset s off s noblank -dpms" in check.fix


def test_a_display_that_cannot_be_asked_is_unknown_not_a_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A display that cannot be asked is unknown not a warning."""
    monkeypatch.setattr("workbench.render.display_blanks", lambda: None)

    assert gaming.check_display_never_blanks().state is CheckState.UNKNOWN


def _radio(root: Path, name: str, kind: str, soft: str = "0", hard: str = "0") -> None:
    radio = root / name
    radio.mkdir()
    (radio / "type").write_text(f"{kind}\n")
    (radio / "soft").write_text(f"{soft}\n")
    (radio / "hard").write_text(f"{hard}\n")


def test_a_soft_blocked_bluetooth_radio_warns_with_the_unblock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What homebox-node-2 reported, via `rfkill list`, with a controller in
    hand: Bluetooth and Wi-Fi both soft-blocked, as Raspberry Pi OS ships."""
    _radio(tmp_path, "rfkill0", "bluetooth", soft="1")
    _radio(tmp_path, "rfkill1", "wlan", soft="1")
    monkeypatch.setattr(client, "RFKILL_DIR", tmp_path)

    check = client.check_bluetooth()

    assert check.state is CheckState.WARN
    assert check.fix is not None and "rfkill unblock bluetooth" in check.fix


def test_an_unblocked_bluetooth_radio_passes_whatever_wifi_is_doing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wi-Fi blocked is fine on a client wired to the television's switch."""
    _radio(tmp_path, "rfkill0", "bluetooth")
    _radio(tmp_path, "rfkill1", "wlan", soft="1")
    monkeypatch.setattr(client, "RFKILL_DIR", tmp_path)

    assert client.check_bluetooth().state is CheckState.OK


def test_no_bluetooth_radio_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No Bluetooth radio is unknown."""
    monkeypatch.setattr(client, "RFKILL_DIR", tmp_path / "absent")

    assert client.check_bluetooth().state is CheckState.UNKNOWN


#: homebox-node-1's own `lsblk` tree: a 1 TB disk whose root volume Ubuntu
#: Server's installer made 100 GB, leaving ~850 GB that nothing could use.
NODE_1_LSBLK: JsonObject = {
    "blockdevices": [
        {
            "name": "nvme0n1",
            "path": "/dev/nvme0n1",
            "size": 1024209543168,
            "type": "disk",
            "mountpoint": None,
            "children": [
                {
                    "name": "nvme0n1p1",
                    "path": "/dev/nvme0n1p1",
                    "size": 1127219200,
                    "type": "part",
                    "mountpoint": "/boot/efi",
                },
                {
                    "name": "nvme0n1p2",
                    "path": "/dev/nvme0n1p2",
                    "size": 2147483648,
                    "type": "part",
                    "mountpoint": "/boot",
                },
                {
                    "name": "nvme0n1p3",
                    "path": "/dev/nvme0n1p3",
                    "size": 1020932390912,
                    "type": "part",
                    "mountpoint": None,
                    "children": [
                        {
                            "name": "ubuntu--vg-ubuntu--lv",
                            "path": "/dev/mapper/ubuntu--vg-ubuntu--lv",
                            "size": 107374182400,
                            "type": "lvm",
                            "mountpoint": "/",
                        }
                    ],
                },
            ],
        }
    ]
}


def _lsblk(monkeypatch: pytest.MonkeyPatch, tree: JsonObject | None, returncode: int = 0) -> None:
    stdout = json.dumps(tree) if tree is not None else ""
    result = subprocess.CompletedProcess(["lsblk"], returncode, stdout=stdout, stderr="")
    monkeypatch.setattr(probes, "run_probe", lambda argv, **k: result)


def test_a_root_volume_given_a_tenth_of_its_disk_warns_with_the_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Steam said "46 GB free" on a 1 TB disk, and nothing said why."""
    _lsblk(monkeypatch, NODE_1_LSBLK)

    check = machine.check_disk_allocated()

    assert check.state is CheckState.WARN
    assert "851 GB" in check.detail
    assert check.fix == "sudo lvextend -r -l +100%FREE /dev/mapper/ubuntu--vg-ubuntu--lv"


def test_a_root_volume_that_fills_its_partition_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A root volume that fills its partition passes."""
    tree = json.loads(json.dumps(NODE_1_LSBLK))
    partition = tree["blockdevices"][0]["children"][2]
    partition["children"][0]["size"] = partition["size"] - 4 * 1024**2

    _lsblk(monkeypatch, tree)

    assert machine.check_disk_allocated().state is CheckState.OK


def test_a_root_on_a_plain_partition_has_nothing_held_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """A root on a plain partition has nothing held back."""
    _lsblk(
        monkeypatch,
        {
            "blockdevices": [
                {
                    "name": "mmcblk0",
                    "size": 64 * 1024**3,
                    "type": "disk",
                    "mountpoint": None,
                    "children": [
                        {
                            "name": "mmcblk0p2",
                            "size": 63 * 1024**3,
                            "type": "part",
                            "mountpoint": "/",
                        }
                    ],
                }
            ]
        },
    )

    assert machine.check_disk_allocated().state is CheckState.OK


def test_no_lsblk_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """No `lsblk` is unknown."""
    _lsblk(monkeypatch, None, returncode=1)

    assert machine.check_disk_allocated().state is CheckState.UNKNOWN


def test_every_machine_is_asked_about_its_disk() -> None:
    """Every machine is asked about its disk."""
    assert machine.check_disk_allocated in doctor.HEAD_CHECKS
    assert machine.check_disk_allocated in doctor.NODE_CHECKS
