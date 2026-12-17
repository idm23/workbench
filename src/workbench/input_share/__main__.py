"""`python -m workbench.input_share <host>`: drive a gaming node from this laptop.

Opens a window; click in it and this keyboard and mouse type and point on the
node's screen — the one Sunshine streams to the television — until Ctrl+Alt+Shift.
See `docs/gaming.md`.
"""

import argparse
import sys
import tkinter as tk
from collections.abc import Sequence

from workbench.input_share.link import NodeLink
from workbench.input_share.window import ShareWindow
from workbench.logs import configure_console_logging


def main(argv: Sequence[str] | None = None) -> int:
    """Open the window that shares this computer's keyboard and mouse.

    Parameters
    ----------
    argv : Sequence[str] | None, default None
        The command line, without the program's name.

    Returns
    -------
    int
        The exit code.
    """
    configure_console_logging()
    parser = argparse.ArgumentParser(
        prog="python -m workbench.input_share",
        description="Use this computer's keyboard and mouse on a gaming node's screen.",
    )
    parser.add_argument("host", help="the gaming node, as ssh knows it (e.g. homebox-node-1)")
    parser.add_argument("--display", default=":0", help="the node's X display (default :0)")
    arguments = parser.parse_args(sys.argv[1:] if argv is None else argv)

    link = NodeLink(arguments.host, arguments.display)
    link.start()
    root = tk.Tk()
    ShareWindow(root, link, arguments.host)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
