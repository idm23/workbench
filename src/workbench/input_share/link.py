"""The SSH connection that carries input from the laptop to a gaming node.

One `ssh` process for the whole session: it starts `inject.py` on the node,
sent as source on the command line so nothing has to be deployed first, and
then stays open with each event as one line on its stdin. Closing stdin is how
the session ends, and `inject.py` lets go of every key and button when it does
— so does a dropped connection, which ends stdin the same way.

`BatchMode=yes` because there is no terminal to answer a prompt in. An SSH
that wanted a password or a host-key confirmation would otherwise wait forever
behind a window that just says "connecting"; this way it fails, and the window
says why.
"""

import contextlib
import logging
import queue
import shlex
import subprocess
import threading
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from workbench.input_share import inject

logger = logging.getLogger(__name__)

#: How many of ssh's last stderr lines to keep for explaining a failure.
STDERR_LINES_KEPT = 20


@dataclass(frozen=True)
class Connecting:
    """No answer from the node yet."""


@dataclass(frozen=True)
class Ready:
    """The node's display is open, at this resolution."""

    width: int
    height: int


@dataclass(frozen=True)
class Failed:
    """The session cannot carry input, and why."""

    reason: str


type LinkState = Connecting | Ready | Failed


def injector_source() -> str:
    """`inject.py` as text, to be run on the node."""
    return Path(inject.__file__).read_text(encoding="utf-8")


def ssh_argv(host: str, display: str) -> list[str]:
    """The command that opens a session on `host`'s X display.

    Parameters
    ----------
    host : str
        The node, as ssh knows it.
    display : str
        The X display.

    Returns
    -------
    list[str]
        The command.
    """
    remote = f"python3 -u -c {shlex.quote(injector_source())} {shlex.quote(display)}"
    return [
        "ssh",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "ServerAliveInterval=5",
        "-o",
        "ServerAliveCountMax=3",
        host,
        remote,
    ]


def parse_greeting(line: str) -> Ready | Failed:
    """What the node's first line says about the session.

    Parameters
    ----------
    line : str
        The line.

    Returns
    -------
    Ready | Failed
        The screen's size, or why the session failed.
    """
    parts = line.strip().split(maxsplit=1)
    if len(parts) == 2 and parts[0] == inject.READY:
        size = parts[1].split()
        if len(size) == 2 and all(value.isdigit() for value in size):
            return Ready(width=int(size[0]), height=int(size[1]))
    if parts and parts[0] == inject.ERROR:
        return Failed(reason=parts[1] if len(parts) == 2 else "the node reported an error")
    return Failed(reason=f"unexpected reply from the node: {line.strip()!r}")


class NodeLink:
    """One session's ssh process, as a state to poll and a place to send lines."""

    def __init__(self, host: str, display: str) -> None:
        self._argv = ssh_argv(host, display)
        self._process: subprocess.Popen[str] | None = None
        self._greetings: queue.Queue[str] = queue.Queue()
        self._stderr: deque[str] = deque(maxlen=STDERR_LINES_KEPT)
        self._state: LinkState = Connecting()

    def start(self) -> None:
        """Open the session on the node, without waiting for it to answer."""
        try:
            process = subprocess.Popen(
                self._argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
        except OSError as error:
            self._state = Failed(reason=f"could not run ssh: {error}")
            return
        self._process = process
        threading.Thread(target=self._read_stdout, args=(process,), daemon=True).start()
        threading.Thread(target=self._read_stderr, args=(process,), daemon=True).start()

    def poll(self) -> LinkState:
        """The session's state now. Called from the window's own loop."""
        if isinstance(self._state, Failed):
            return self._state
        with contextlib.suppress(queue.Empty):
            self._state = parse_greeting(self._greetings.get_nowait())
        if isinstance(self._state, Failed):
            return self._state
        if self._process is not None and self._process.poll() is not None:
            self._state = Failed(reason=self._exit_reason(self._process.returncode))
        return self._state

    def send(self, line: str) -> None:
        """Send one line to the node, if the session is up.

        Parameters
        ----------
        line : str
            The line.
        """
        if not isinstance(self._state, Ready) or self._process is None:
            return
        stdin = self._process.stdin
        if stdin is None:
            return
        try:
            stdin.write(line + "\n")
            stdin.flush()
        except OSError as error:
            self._state = Failed(reason=f"the connection dropped: {error}")

    def close(self) -> None:
        """End the session; the node releases anything still held."""
        process = self._process
        if process is None:
            return
        if process.stdin is not None:
            with contextlib.suppress(OSError):
                process.stdin.close()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    def _read_stdout(self, process: subprocess.Popen[str]) -> None:
        if process.stdout is None:
            return
        for line in process.stdout:
            self._greetings.put(line)
            return

    def _read_stderr(self, process: subprocess.Popen[str]) -> None:
        if process.stderr is None:
            return
        for line in process.stderr:
            stripped = line.rstrip()
            if stripped:
                self._stderr.append(stripped)
                logger.debug("ssh: %s", stripped)

    def _exit_reason(self, code: int) -> str:
        if self._stderr:
            return self._stderr[-1]
        return f"ssh exited with status {code}"
