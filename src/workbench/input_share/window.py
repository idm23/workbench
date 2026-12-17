"""The laptop's window: click in, and this keyboard and mouse drive the television.

Taking control makes the window fullscreen and focused, so the whole laptop
screen stands for the node's screen: the pointer's place on one is its place on
the other, with no pointer lock or acceleration to fight.

**Ctrl+Alt+Shift, held together, gives them back.** A chord of modifiers rather
than one key, because the first version used Right Ctrl and the first person to
use it had a keyboard without one — and, with a global grab on, no other way
out at all. Every keyboard has these three, and no game asks for all of them at
once.

**There is deliberately no grab.** The window takes focus, not the keyboard, so
the desktop's own shortcuts (Alt+Tab, Super) still work and are always a way
out. That costs those keys inside the game, which is the right trade: a tool
that can trap a person at their own laptop is worse than one that cannot send
Alt+Tab.

Letting go — by the chord, by the window losing focus, or by the connection
dropping — always releases everything on the node first, so a key held at that
moment does not stay held on a machine nobody is sitting at.
"""

import tkinter as tk

from workbench.input_share.forwarder import Forwarder
from workbench.input_share.link import Connecting, Failed, LinkState, NodeLink, Ready

#: The modifiers which, all held at once, give the keyboard and mouse back.
#: Each is a group, either side counting, since keyboards differ in which
#: sides they have.
RELEASE_CHORD: dict[str, frozenset[str]] = {
    "ctrl": frozenset({"Control_L", "Control_R"}),
    "alt": frozenset({"Alt_L", "Alt_R", "Meta_L", "Meta_R", "ISO_Level3_Shift"}),
    "shift": frozenset({"Shift_L", "Shift_R"}),
}
RELEASE_HINT = "Ctrl+Alt+Shift"

#: How often motion is sent and the connection checked: about one frame at 120 Hz.
TICK_MS = 8

#: How long a key release waits for an auto-repeat press to cancel it.
RELEASE_DELAY_MS = 15

#: How long after losing focus to check whether it really went elsewhere. Going
#: fullscreen can produce a brief focus-out and focus-in on the same window.
FOCUS_CHECK_MS = 200

BACKGROUND = "#101014"
FOREGROUND = "#e8e8ee"


class ShareWindow:
    def __init__(self, root: tk.Tk, link: NodeLink, host: str) -> None:
        self._root = root
        self._link = link
        self._host = host
        self._forwarder = Forwarder(link)
        self._captured = False
        self._held_modifiers: set[str] = set()
        self._state: LinkState = Connecting()

        root.title(f"Keyboard and mouse → {host}")
        root.geometry("640x360")
        root.configure(background=BACKGROUND)
        self._label = tk.Label(
            root,
            background=BACKGROUND,
            foreground=FOREGROUND,
            font=("TkDefaultFont", 14),
            justify="center",
            wraplength=560,
        )
        self._label.pack(expand=True, fill="both")
        self._show(f"Connecting to {host}…")

        root.bind("<ButtonPress>", self._on_button_down)
        root.bind("<ButtonRelease>", self._on_button_up)
        root.bind("<Motion>", self._on_motion)
        root.bind("<MouseWheel>", self._on_wheel)
        root.bind("<Shift-MouseWheel>", self._on_horizontal_wheel)
        root.bind("<KeyPress>", self._on_key_down)
        root.bind("<KeyRelease>", self._on_key_up)
        root.bind("<FocusOut>", self._on_focus_out)
        root.bind("<Configure>", self._on_resize)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(TICK_MS, self._tick)

    def close(self) -> None:
        """Let go of the keyboard and mouse, end the session and close the window."""
        if self._captured:
            self._let_go()
        self._link.close()
        self._root.destroy()

    def _tick(self) -> None:
        state = self._link.poll()
        if state != self._state:
            self._state = state
            self._on_state(state)
        if self._captured:
            self._forwarder.flush_motion()
        self._root.after(TICK_MS, self._tick)

    def _on_state(self, state: LinkState) -> None:
        match state:
            case Ready(width=width, height=height):
                self._show_idle(width, height)
            case Failed(reason=reason):
                if self._captured:
                    self._let_go()
                self._show(f"Lost {self._host}.\n\n{reason}\n\nClose this window and try again.")
            case Connecting():
                pass

    def _show(self, text: str) -> None:
        self._label.configure(text=text)

    def _show_idle(self, width: int, height: int) -> None:
        self._show(
            f"Connected to {self._host} ({width}x{height}).\n\n"
            "Click here to use this keyboard and mouse on its screen.\n"
            f"{RELEASE_HINT} together gives them back."
        )

    def _capture(self) -> None:
        self._captured = True
        self._root.attributes("-fullscreen", True)
        self._root.configure(cursor="none")
        self._label.configure(cursor="none")
        self._show(
            f"Your keyboard and mouse are on {self._host}.\n\n{RELEASE_HINT} together to let go."
        )
        self._held_modifiers.clear()
        self._root.focus_force()

    def _let_go(self) -> None:
        self._forwarder.release_all()
        self._captured = False
        self._held_modifiers.clear()
        self._root.attributes("-fullscreen", False)
        self._root.configure(cursor="")
        self._label.configure(cursor="")
        if isinstance(self._state, Ready):
            self._show_idle(self._state.width, self._state.height)

    def _fraction(self, x_root: int, y_root: int) -> tuple[float, float]:
        width = max(self._root.winfo_width(), 1)
        height = max(self._root.winfo_height(), 1)
        return (
            (x_root - self._root.winfo_rootx()) / width,
            (y_root - self._root.winfo_rooty()) / height,
        )

    def _on_button_down(self, event: tk.Event[tk.Misc]) -> str | None:
        if not self._captured:
            if event.num == 1 and isinstance(self._state, Ready):
                self._capture()
            return None
        self._forwarder.move(*self._fraction(event.x_root, event.y_root))
        self._forwarder.flush_motion()
        self._forwarder.button(event.num, True)
        return "break"

    def _on_button_up(self, event: tk.Event[tk.Misc]) -> str | None:
        if not self._captured:
            return None
        self._forwarder.button(event.num, False)
        return "break"

    def _on_motion(self, event: tk.Event[tk.Misc]) -> str | None:
        if not self._captured:
            return None
        self._forwarder.move(*self._fraction(event.x_root, event.y_root))
        return "break"

    def _on_wheel(self, event: tk.Event[tk.Misc]) -> str | None:
        if not self._captured:
            return None
        self._forwarder.wheel(event.delta, horizontal=False)
        return "break"

    def _on_horizontal_wheel(self, event: tk.Event[tk.Misc]) -> str | None:
        if not self._captured:
            return None
        self._forwarder.wheel(event.delta, horizontal=True)
        return "break"

    def _on_key_down(self, event: tk.Event[tk.Misc]) -> str | None:
        if not self._captured:
            return None
        self._forwarder.key_down(event.keycode, event.time)
        for group, keysyms in RELEASE_CHORD.items():
            if event.keysym in keysyms:
                self._held_modifiers.add(group)
        if set(RELEASE_CHORD) <= self._held_modifiers:
            self._let_go()
        return "break"

    def _on_key_up(self, event: tk.Event[tk.Misc]) -> str | None:
        if not self._captured:
            return None
        for group, keysyms in RELEASE_CHORD.items():
            if event.keysym in keysyms:
                self._held_modifiers.discard(group)
        self._forwarder.key_up(event.keycode, event.time)
        self._root.after(RELEASE_DELAY_MS, self._forwarder.flush_releases)
        return "break"

    def _on_focus_out(self, _event: tk.Event[tk.Misc]) -> None:
        if self._captured:
            self._root.after(FOCUS_CHECK_MS, self._check_focus)

    def _check_focus(self) -> None:
        if not self._captured:
            return
        try:
            focused = self._root.focus_get()
        except KeyError:
            focused = None
        if focused is None:
            self._let_go()

    def _on_resize(self, _event: tk.Event[tk.Misc]) -> None:
        self._label.configure(wraplength=max(self._root.winfo_width() - 80, 200))
