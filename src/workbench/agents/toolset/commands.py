"""The tool that runs a shell command in the worktree."""

import subprocess

from workbench.agents.toolset.records import (
    ToolContext,
    ToolOutcome,
    ToolResult,
    clip_output,
    integer,
)
from workbench.config.agent import agent_environment
from workbench.jsontypes import JsonObject

#: The default and ceiling for `run_command`. A command that has said nothing
#: for five minutes is not going to, and the run's own systemd timeout is an
#: hour — a shell command must not be allowed to spend all of it.
DEFAULT_COMMAND_TIMEOUT_SECONDS = 120
MAX_COMMAND_TIMEOUT_SECONDS = 600


def run_command(context: ToolContext, args: JsonObject) -> ToolOutcome:
    """Run a shell command in the worktree, for a bounded time.

    Parameters
    ----------
    context : ToolContext
        The run the tool is called from.
    args : JsonObject
        The arguments the model gave.

    Returns
    -------
    ToolOutcome
        What to tell the model, or how the run ends.
    """
    command = str(args.get("command") or "").strip()
    if not command:
        return ToolResult("A command is required.", is_error=True)
    timeout = max(
        1,
        min(
            integer(args.get("timeout") or DEFAULT_COMMAND_TIMEOUT_SECONDS),
            MAX_COMMAND_TIMEOUT_SECONDS,
        ),
    )

    # A worktree's own `.venv` comes first, as it would in an activated shell.
    # Run 74 was told to use `.venv/bin/python -m pytest` and typed `pytest`
    # and `python -m pytest` instead, reaching the system Python, which has no
    # pytest. Prepended inside the command rather than through the
    # environment, because a login shell's profile is free to rewrite PATH.
    venv = context.worktree / ".venv"
    if (venv / "bin").is_dir():
        command = f'export VIRTUAL_ENV="{venv}" PATH="{venv}/bin:$PATH"\n{command}'

    try:
        completed = subprocess.run(
            ["bash", "-lc", command],
            cwd=context.worktree,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=agent_environment(worktree=context.worktree),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return ToolResult(f"Command timed out after {timeout}s.", is_error=True)
    except OSError as exc:
        return ToolResult(f"Command could not be started: {exc}", is_error=True)

    body = completed.stdout
    if completed.stderr:
        body = f"{body}\n[stderr]\n{completed.stderr}" if body else completed.stderr
    report = f"[exit {completed.returncode}]\n{body}".rstrip()
    # A non-zero exit is information, not a tool failure: the model asked what
    # happens and this is what happened. Marking it an error invites a retry
    # loop over a test that is legitimately red.
    return ToolResult(clip_output(report))
