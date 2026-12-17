"""How runs are carried out: which backend, which executor, how many and for how long."""

import logging
import os
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)


#: The agent backend used when nothing selects another one. A name, not an
#: import: nothing here knows what implements it, or that Claude exists.
DEFAULT_BACKEND = "claude"


def default_agent_backend() -> str:
    """Which agent backend to use when a project does not name one.

    Workbench is not tied to one agent. This is the machine-wide default; a
    project may override it, and every run records which backend actually ran
    it, so switching later leaves old runs correctly attributed rather than
    silently relabelled.
    """
    return os.environ.get("WORKBENCH_AGENT_BACKEND", DEFAULT_BACKEND).strip() or DEFAULT_BACKEND


#: How a run is started when nothing selects otherwise. A name, not an import:
#: nothing here knows what implements it. `local-process` is the safe default
#: because it works anywhere, including the container the fresh-install test
#: runs in, which has no systemd at all.
DEFAULT_EXECUTOR = "local-process"
#: The executor used where systemd is available and nothing overrides it. One
#: transient unit per run: its own cgroup, so a deploy restarting the app does
#: not take running agents with it, plus journald logs and resource limits per
#: run. See docs/running-agents.md.
SYSTEMD_EXECUTOR = "systemd-unit"


def systemd_available() -> bool:
    """Whether this machine can actually run a unit, not just talk about one.

    The container the fresh-install test runs in has neither, and a laptop
    checkout usually has the binary without the daemon — checking both is
    what tells those apart from a real server.
    """
    return shutil.which("systemctl") is not None and Path("/run/systemd/system").is_dir()


def default_executor() -> str:
    """Which executor to start runs with on this machine.

    Detected rather than configured by default, because the right answer is a
    property of the machine: a server with systemd should get one unit per run,
    and a container without it must still be able to run something. An explicit
    `WORKBENCH_EXECUTOR` wins over both.
    """
    configured = os.environ.get("WORKBENCH_EXECUTOR", "").strip()
    if configured:
        return configured
    if systemd_available():
        return SYSTEMD_EXECUTOR
    return DEFAULT_EXECUTOR


#: How many task runs may be active at once, across every project. Runs bill a
#: subscription, so what too many simultaneous agents waste is a rate-limit
#: window shared with everything else on the account, not a few dollars. A
#: project's own conversation is not counted: see `runs_holding_a_slot`.
DEFAULT_MAX_CONCURRENT_RUNS = 5


def max_concurrent_runs() -> int:
    """The cap on queued-or-running runs. Zero or less means no cap.

    Deliberately small. Three taps on a phone should not start three agents,
    and the number that matters is not this machine's CPU count.
    """
    raw = os.environ.get("WORKBENCH_MAX_CONCURRENT_RUNS", "").strip()
    if not raw:
        return DEFAULT_MAX_CONCURRENT_RUNS
    try:
        return int(raw)
    except ValueError:
        logger.warning("WORKBENCH_MAX_CONCURRENT_RUNS is not a number: %r", raw)
        return DEFAULT_MAX_CONCURRENT_RUNS


#: How long a run keeps listening for something typed into it after it has
#: gone quiet — no new input, no agent output either. Long enough that
#: reading a long reply and typing a reply of your own is not a race; short
#: enough that an abandoned run does not squat a concurrency slot or a
#: rate-limit window until the outer systemd unit timeout finally kills it.
DEFAULT_INPUT_IDLE_SECONDS = 300


def input_idle_seconds() -> int:
    """How long a conversation waits for the next message, in seconds."""
    raw = os.environ.get("WORKBENCH_INPUT_IDLE_SECONDS", "").strip()
    if not raw:
        return DEFAULT_INPUT_IDLE_SECONDS
    try:
        return int(raw)
    except ValueError:
        logger.warning("WORKBENCH_INPUT_IDLE_SECONDS is not a number: %r", raw)
        return DEFAULT_INPUT_IDLE_SECONDS


#: How long a run may take before systemd stops it. A backstop below the
#: backend's own turn limit rather than a replacement for it: turns bound what
#: the agent does, this bounds the process regardless of why it is stuck.
RUN_TIMEOUT_SECONDS = 3600
