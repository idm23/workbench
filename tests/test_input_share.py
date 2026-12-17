"""Input sharing: the laptop's forwarding rules and the node's replay of them."""

import ast
import io
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, field

import pytest

from workbench.input_share import inject
from workbench.input_share.forwarder import Forwarder
from workbench.input_share.link import Failed, Ready, injector_source, parse_greeting, ssh_argv


@dataclass
class RecordingSink:
    lines: list[str] = field(default_factory=list)

    def send(self, line: str) -> None:
        """Record the line."""
        self.lines.append(line)


@dataclass
class RecordingDisplay:
    events: list[tuple[str, int, int]] = field(default_factory=list)
    flushes: int = 0

    def key(self, keycode: int, pressed: bool) -> None:
        """Record the key."""
        self.events.append(("key", keycode, int(pressed)))

    def button(self, button: int, pressed: bool) -> None:
        """Record the button."""
        self.events.append(("button", button, int(pressed)))

    def move(self, x: int, y: int) -> None:
        """Record the position."""
        self.events.append(("move", x, y))

    def flush(self) -> None:
        """Count the flush."""
        self.flushes += 1


def forwarder() -> tuple[Forwarder, RecordingSink]:
    """A forwarder, and the record of what it sends."""
    sink = RecordingSink()
    return Forwarder(sink), sink


# The laptop's side.


def test_a_key_tap_is_a_press_and_a_release() -> None:
    """A key tap is a press and a release."""
    sent, sink = forwarder()
    sent.key_down(38, time_ms=1000)
    sent.key_up(38, time_ms=1080)
    sent.flush_releases()
    assert sink.lines == ["k 38 1", "k 38 0"]


def test_auto_repeat_reaches_the_node_as_one_long_press() -> None:
    """Autorepeat reaches the node as one long press."""
    sent, sink = forwarder()
    sent.key_down(22, time_ms=1000)
    for time_ms in (1500, 1533, 1566):
        sent.key_up(22, time_ms=time_ms)
        sent.key_down(22, time_ms=time_ms)
    sent.key_up(22, time_ms=1600)
    sent.flush_releases()
    assert sink.lines == ["k 22 1", "k 22 0"]


def test_a_fast_second_tap_is_not_mistaken_for_auto_repeat() -> None:
    """A fast second tap is not mistaken for autorepeat."""
    sent, sink = forwarder()
    sent.key_down(38, time_ms=1000)
    sent.key_up(38, time_ms=1050)
    sent.key_down(38, time_ms=1090)
    sent.key_up(38, time_ms=1140)
    sent.flush_releases()
    assert sink.lines == ["k 38 1", "k 38 0", "k 38 1", "k 38 0"]


def test_a_release_without_a_press_is_not_forwarded() -> None:
    """A release without a press is not forwarded."""
    sent, sink = forwarder()
    sent.key_up(38, time_ms=1000)
    sent.flush_releases()
    sent.button(1, pressed=False)
    assert sink.lines == []


def test_buttons_are_forwarded_once_each_way() -> None:
    """Buttons are forwarded once each way."""
    sent, sink = forwarder()
    sent.button(1, pressed=True)
    sent.button(1, pressed=True)
    sent.button(1, pressed=False)
    assert sink.lines == ["b 1 1", "b 1 0"]


def test_the_wheel_clicks_once_per_notch() -> None:
    """The wheel clicks once per notch."""
    sent, sink = forwarder()
    sent.wheel(240, horizontal=False)
    sent.wheel(-120, horizontal=True)
    assert sink.lines == ["b 4 1", "b 4 0", "b 4 1", "b 4 0", "b 7 1", "b 7 0"]


def test_motion_sends_only_the_latest_position_and_only_when_it_moved() -> None:
    """Motion sends only the latest position and only when it moved."""
    sent, sink = forwarder()
    sent.move(0.1, 0.1)
    sent.move(0.5, 1.7)
    sent.flush_motion()
    sent.flush_motion()
    assert sink.lines == ["m 0.50000 1.00000"]


def test_letting_go_releases_everything_on_the_node() -> None:
    """Letting go releases everything on the node."""
    sent, sink = forwarder()
    sent.key_down(50, time_ms=1000)
    sent.key_up(50, time_ms=1100)
    sent.release_all()
    sent.flush_releases()
    assert sink.lines == ["k 50 1", "r"]


# The node's side.


def test_the_injector_replays_lines_onto_the_display() -> None:
    """The injector replays lines onto the display."""
    display = RecordingDisplay()
    injector = inject.Injector(display, width=1920, height=1080)
    for line in ("k 38 1", "k 38 0", "b 3 1", "b 3 0", "m 0.5 1.0", "m -1 0"):
        injector.handle(line)
    assert display.events == [
        ("key", 38, 1),
        ("key", 38, 0),
        ("button", 3, 1),
        ("button", 3, 0),
        ("move", 960, 1079),
        ("move", 0, 0),
    ]


def test_the_injector_ignores_lines_it_does_not_understand() -> None:
    """The injector ignores lines it does not understand."""
    display = RecordingDisplay()
    injector = inject.Injector(display, width=1920, height=1080)
    for line in ("", "k", "k x 1", "z 1 1", "m 0.5", "k 38 0"):
        injector.handle(line)
    assert display.events == []


def test_everything_held_is_released_when_the_input_ends() -> None:
    """Everything held is released when the input ends."""
    display = RecordingDisplay()
    inject.serve(display, 1920, 1080, io.StringIO("k 50 1\nk 38 1\nb 1 1\nk 38 0\n"))
    assert display.events[-2:] == [("key", 50, 0), ("button", 1, 0)]


def test_the_injector_is_standard_library_and_python_310() -> None:
    """The injector uses only the standard library, and syntax Python 3.10 has."""
    tree = ast.parse(injector_source(), feature_version=(3, 10))
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        (node.module or "").split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    }
    assert imported <= set(sys.stdlib_module_names)


@pytest.mark.skipif(shutil.which("python3") is None, reason="no system python3")
def test_the_injector_runs_as_sent_and_explains_a_missing_display() -> None:
    """The injector runs as sent and explains a missing display."""
    finished = subprocess.run(
        ["python3", "-u", "-c", injector_source(), ":97"],
        input="",
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert finished.returncode == 1
    assert isinstance(parse_greeting(finished.stdout), Failed)


# The connection.


def test_the_greeting_carries_the_resolution_or_the_reason() -> None:
    """The greeting carries the resolution or the reason."""
    assert parse_greeting("ready 1920 1080\n") == Ready(width=1920, height=1080)
    assert parse_greeting("error no XTest\n") == Failed(reason="no XTest")
    assert isinstance(parse_greeting("Welcome to Ubuntu\n"), Failed)


def test_the_remote_command_runs_the_injector_on_the_display_asked_for() -> None:
    """The remote command runs the injector on the display asked for."""
    argv = ssh_argv("homebox-node-1", ":0")
    assert argv[0] == "ssh"
    assert "BatchMode=yes" in argv
    assert argv[-2] == "homebox-node-1"
    assert shlex.split(argv[-1]) == ["python3", "-u", "-c", injector_source(), ":0"]
