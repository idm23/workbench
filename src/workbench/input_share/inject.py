"""The gaming node's end of input sharing: replay key and mouse events into X.

This file is sent to the node as source over the same SSH connection that then
carries the events, and run there by the system `python3`. That is why it
imports nothing from `workbench` and nothing outside the standard library, and
why its syntax stays inside Python 3.10 (`tests/test_input_share.py` parses it
that way): it must run on whatever the node has, before any deploy has put this
module there, on a machine whose own checkout may be older than the laptop's.

The events go in through XTest, the X server's own extension for synthetic
input, on the display Steam and Sunshine already share. That is the same screen
Sunshine streams to the television, so what is typed here appears there with no
help from Moonlight and no extra hop through the client node.

The protocol is one event per line on stdin:

    k <keycode> <1|0>   a key, by X keycode, pressed or released
    b <button> <1|0>    a mouse button (4 and 5 are the wheel), pressed or released
    m <fx> <fy>         move the pointer to a fraction of the screen, 0..1 each way
    r                   release everything still held

and one line back on stdout when the display is open: `ready <width> <height>`,
or `error <reason>` followed by exit status 1.

**Everything still held is released when the input ends**, however it ends. A
laptop that crashes, sleeps, or loses its network mid-keypress would otherwise
leave a key down on a machine nobody is sitting at, and a held key auto-repeats
there until someone notices.
"""

import contextlib
import ctypes
import sys
from typing import Protocol, TextIO

READY = "ready"
ERROR = "error"


class XInput(Protocol):
    """What replaying input needs from an X display."""

    def key(self, keycode: int, pressed: bool) -> None:
        """Press or release a key."""
        ...

    def button(self, button: int, pressed: bool) -> None:
        """Press or release a mouse button."""
        ...

    def move(self, x: int, y: int) -> None:
        """Put the pointer somewhere on the screen."""
        ...

    def flush(self) -> None:
        """Send what has been asked for so far."""
        ...


class Injector:
    """Turns protocol lines into X input, remembering what is held."""

    def __init__(self, display: XInput, width: int, height: int) -> None:
        self._display = display
        self._width = width
        self._height = height
        self._keys: set[int] = set()
        self._buttons: set[int] = set()

    def handle(self, line: str) -> None:
        """Apply one line. A line this does not understand is ignored.

        Parameters
        ----------
        line : str
            The line.
        """
        parts = line.split()
        if not parts:
            return
        command, arguments = parts[0], parts[1:]
        try:
            if command == "k" and len(arguments) == 2:
                self._key(int(arguments[0]), arguments[1] == "1")
            elif command == "b" and len(arguments) == 2:
                self._button(int(arguments[0]), arguments[1] == "1")
            elif command == "m" and len(arguments) == 2:
                self._move(float(arguments[0]), float(arguments[1]))
            elif command == "r" and not arguments:
                self.release_all()
                return
            else:
                return
        except ValueError:
            return
        self._display.flush()

    def release_all(self) -> None:
        """Let go of every key and button still held."""
        for keycode in sorted(self._keys):
            self._display.key(keycode, False)
        for button in sorted(self._buttons):
            self._display.button(button, False)
        self._keys.clear()
        self._buttons.clear()
        self._display.flush()

    def _key(self, keycode: int, pressed: bool) -> None:
        if pressed:
            self._keys.add(keycode)
        elif keycode in self._keys:
            self._keys.discard(keycode)
        else:
            return
        self._display.key(keycode, pressed)

    def _button(self, button: int, pressed: bool) -> None:
        if pressed:
            self._buttons.add(button)
        elif button in self._buttons:
            self._buttons.discard(button)
        else:
            return
        self._display.button(button, pressed)

    def _move(self, fx: float, fy: float) -> None:
        x = round(min(max(fx, 0.0), 1.0) * (self._width - 1))
        y = round(min(max(fy, 0.0), 1.0) * (self._height - 1))
        self._display.move(x, y)


class XTestDisplay:
    """An X display reached through libX11 and libXtst, via ctypes.

    ctypes rather than python-xlib or xdotool because the node's system Python
    has neither, and this runs before anything could install them. Both
    libraries are already there: Steam and Sunshine are X clients.
    """

    def __init__(self, x11: ctypes.CDLL, xtst: ctypes.CDLL, handle: int) -> None:
        self._x11 = x11
        self._xtst = xtst
        self._handle = ctypes.c_void_p(handle)
        self.screen: int = x11.XDefaultScreen(self._handle)
        self.width: int = x11.XDisplayWidth(self._handle, self.screen)
        self.height: int = x11.XDisplayHeight(self._handle, self.screen)

    def key(self, keycode: int, pressed: bool) -> None:
        """Press or release a key.

        Parameters
        ----------
        keycode : int
            The key.
        pressed : bool
            Whether it went down rather than up.
        """
        self._xtst.XTestFakeKeyEvent(self._handle, keycode, int(pressed), 0)

    def button(self, button: int, pressed: bool) -> None:
        """Press or release a mouse button.

        Parameters
        ----------
        button : int
            The mouse button.
        pressed : bool
            Whether it went down rather than up.
        """
        self._xtst.XTestFakeButtonEvent(self._handle, button, int(pressed), 0)

    def move(self, x: int, y: int) -> None:
        """Put the pointer somewhere on the screen.

        Parameters
        ----------
        x : int
            Across, in pixels.
        y : int
            Down, in pixels.
        """
        self._xtst.XTestFakeMotionEvent(self._handle, self.screen, x, y, 0)

    def flush(self) -> None:
        """Send what has been asked for so far."""
        self._x11.XFlush(self._handle)


def open_display(name: str) -> XTestDisplay | str:
    """The display, or why it could not be opened.

    Parameters
    ----------
    name : str
        The display's name.

    Returns
    -------
    XTestDisplay | str
        The display, or the reason.
    """
    try:
        x11 = ctypes.CDLL("libX11.so.6")
        xtst = ctypes.CDLL("libXtst.so.6")
    except OSError as error:
        return f"could not load libX11/libXtst: {error}"

    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    for function in ("XDefaultScreen", "XFlush"):
        getattr(x11, function).argtypes = [ctypes.c_void_p]
    for function in ("XDisplayWidth", "XDisplayHeight"):
        getattr(x11, function).argtypes = [ctypes.c_void_p, ctypes.c_int]
    xtst.XTestQueryExtension.argtypes = [ctypes.c_void_p, *[ctypes.POINTER(ctypes.c_int)] * 4]
    xtst.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
    xtst.XTestFakeButtonEvent.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.c_int,
        ctypes.c_ulong,
    ]
    xtst.XTestFakeMotionEvent.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_ulong,
    ]

    handle = x11.XOpenDisplay(name.encode())
    if not handle:
        return f"could not open X display {name}; is the render surface (workbench-x11) up?"

    numbers = [ctypes.c_int() for _ in range(4)]
    if not xtst.XTestQueryExtension(handle, *[ctypes.byref(number) for number in numbers]):
        return f"X display {name} has no XTest extension"
    return XTestDisplay(x11, xtst, handle)


def serve(display: XInput, width: int, height: int, lines: TextIO) -> None:
    """Replay every line until the input ends, then let go of everything.

    Parameters
    ----------
    display : XInput
        The X display.
    width : int
        The screen's width, in pixels.
    height : int
        The screen's height, in pixels.
    lines : TextIO
        Where the lines come from.
    """
    injector = Injector(display, width, height)
    try:
        for line in lines:
            injector.handle(line)
    finally:
        injector.release_all()


def main(argv: list[str]) -> int:
    """Open the display, say how big it is, and replay what arrives on standard input.

    Parameters
    ----------
    argv : list[str]
        The display's name, if it is not `:0`.

    Returns
    -------
    int
        The exit code.
    """
    name = argv[0] if argv else ":0"
    opened = open_display(name)
    if isinstance(opened, str):
        sys.stdout.write(f"{ERROR} {opened}\n")
        sys.stdout.flush()
        return 1
    sys.stdout.write(f"{READY} {opened.width} {opened.height}\n")
    sys.stdout.flush()
    with contextlib.suppress(KeyboardInterrupt):
        serve(opened, opened.width, opened.height, sys.stdin)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
