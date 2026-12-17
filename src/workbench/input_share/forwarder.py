"""What the laptop sends: key, button and pointer events as protocol lines.

Kept free of Tk and of the connection, so the rules that decide what reaches
the node can be tested without a display. The window feeds this, and this
writes lines to whatever `LineSink` it was given — in practice the SSH
connection to `inject.py`, whose docstring defines the protocol.

Two things it decides rather than passes through:

- **Auto-repeat is the node's job, not the laptop's.** X reports a held key as
  a release and a press with the same timestamp, over and over. Forwarding those
  would make the node's X server see a key tapped dozens of times a second *and*
  auto-repeat it itself. So a release is held back briefly, and a press arriving
  for the same key at the same moment cancels it: the node sees one long press
  and repeats it as any keyboard would.
- **Nothing is released that was never pressed.** The click that takes control
  is the laptop's, not the game's, so its release must not arrive at the node
  without a press — and a stray release is ignored rather than forwarded.
"""

from dataclasses import dataclass
from typing import Protocol

#: How far apart, in X server milliseconds, a release and the next press of the
#: same key may be and still count as auto-repeat. X gives the pair the same
#: timestamp; one millisecond of slack costs nothing, since no person can
#: release and press a key again that fast.
REPEAT_GAP_MS = 1

#: X's wheel buttons: up, down, left, right.
WHEEL_UP = 4
WHEEL_DOWN = 5
WHEEL_LEFT = 6
WHEEL_RIGHT = 7

#: How much wheel delta Tk reports per notch.
WHEEL_NOTCH = 120


class LineSink(Protocol):
    """Where protocol lines go."""

    def send(self, line: str) -> None:
        """Send one line."""
        ...


@dataclass(frozen=True)
class Pointer:
    """A pointer position as a fraction of the screen, each axis 0..1."""

    fx: float
    fy: float


class Forwarder:
    """Turns local input into protocol lines, without stuck or doubled keys."""

    def __init__(self, sink: LineSink) -> None:
        self._sink = sink
        self._keys: set[int] = set()
        self._buttons: set[int] = set()
        self._pending_releases: dict[int, int] = {}
        self._pointer: Pointer | None = None
        self._sent_pointer: Pointer | None = None

    def key_down(self, keycode: int, time_ms: int) -> None:
        """Press a key, unless this is the autorepeat of one already down.

        Parameters
        ----------
        keycode : int
            The key.
        time_ms : int
            The event's own clock, in milliseconds.
        """
        released_at = self._pending_releases.pop(keycode, None)
        if released_at is not None:
            if 0 <= time_ms - released_at <= REPEAT_GAP_MS:
                return
            self._release_key(keycode)
        if keycode in self._keys:
            return
        self._keys.add(keycode)
        self._sink.send(f"k {keycode} 1")

    def key_up(self, keycode: int, time_ms: int) -> None:
        """Note a release; it is sent by `flush_releases` unless a repeat cancels it.

        Parameters
        ----------
        keycode : int
            The key.
        time_ms : int
            The event's own clock, in milliseconds.
        """
        if keycode in self._keys:
            self._pending_releases[keycode] = time_ms

    def flush_releases(self) -> None:
        """Send every release that was not the first half of an auto-repeat."""
        for keycode in list(self._pending_releases):
            del self._pending_releases[keycode]
            self._release_key(keycode)

    def button(self, button: int, pressed: bool) -> None:
        """Press or release a mouse button, once for each change.

        Parameters
        ----------
        button : int
            The mouse button.
        pressed : bool
            Whether it went down rather than up.
        """
        if pressed:
            if button in self._buttons:
                return
            self._buttons.add(button)
        elif button in self._buttons:
            self._buttons.discard(button)
        else:
            return
        self._sink.send(f"b {button} {int(pressed)}")

    def wheel(self, delta: int, horizontal: bool) -> None:
        """One click of the matching wheel button per notch scrolled.

        Parameters
        ----------
        delta : int
            How far it turned, as Tk reports it.
        horizontal : bool
            Whether it turned sideways.
        """
        if delta == 0:
            return
        if horizontal:
            button = WHEEL_LEFT if delta > 0 else WHEEL_RIGHT
        else:
            button = WHEEL_UP if delta > 0 else WHEEL_DOWN
        for _ in range(max(1, abs(delta) // WHEEL_NOTCH)):
            self._sink.send(f"b {button} 1")
            self._sink.send(f"b {button} 0")

    def move(self, fx: float, fy: float) -> None:
        """Note where the pointer is; sent by `flush_motion`, newest only.

        Parameters
        ----------
        fx : float
            How far across the window, from 0 to 1.
        fy : float
            How far down the window, from 0 to 1.
        """
        self._pointer = Pointer(min(max(fx, 0.0), 1.0), min(max(fy, 0.0), 1.0))

    def flush_motion(self) -> None:
        """Send the pointer's latest position, if it changed since the last one sent.

        Coalesced rather than sent per event: a mouse reports far more often
        than a television refreshes, and every line is a round of SSH framing.
        """
        if self._pointer is None or self._pointer == self._sent_pointer:
            return
        self._sent_pointer = self._pointer
        self._sink.send(f"m {self._pointer.fx:.5f} {self._pointer.fy:.5f}")

    def release_all(self) -> None:
        """Let go of everything, here and on the node."""
        self._pending_releases.clear()
        self._keys.clear()
        self._buttons.clear()
        self._sink.send("r")

    def _release_key(self, keycode: int) -> None:
        if keycode in self._keys:
            self._keys.discard(keycode)
            self._sink.send(f"k {keycode} 0")
