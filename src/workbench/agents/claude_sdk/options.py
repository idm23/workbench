"""What a session is started with: its prompt, its permissions, its skills and its environment."""

from pathlib import Path

from claude_agent_sdk import ClaudeAgentOptions, PermissionMode

from workbench.agents.protocol import AgentRequest
from workbench.config.agent import agent_database
from workbench.config.service import claude_login_dir, port
from workbench.database.states import RunPhase

#: A run still going at this many turns is stuck rather than slow, and the
#: bound matters more than usual because nobody is watching it spend money.
MAX_TURNS_PLAN = 60
MAX_TURNS_EXECUTE = 200
#: A conversation is meant to run for a while, on and off, as someone keeps
#: typing into it — the idle timeout in `runs/runner.py` is what actually
#: ends it in the ordinary case, so this only needs to guard against one
#: that is somehow still being fed input turn after turn with nothing to
#: show for it.
MAX_TURNS_CONVERSATION = 500
#: Where the agent-facing skills live. Ships inside the repo rather than
#: being installed anywhere — `plugins` takes a plain path, so there is
#: nothing for the installer to do.
_PLUGIN_DIR = Path(__file__).parent.parent / "plugin"
_OUTCOME_SKILL = "workbench-outcome"
_QUESTION_SKILL = "workbench-question"
_TASKS_SKILL = "workbench-tasks"
_RUNS_SKILL = "workbench-runs"
#: What a plan run's structured response must contain. Enforced by the SDK,
#: not parsed out of prose — `output_format` works under real plan mode
#: (`permission_mode="plan"`) because it shapes the final answer rather than
#: running a tool, which is the one thing that mode disallows outright.
_PLAN_OUTPUT_FORMAT = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "plan": {"type": "string"},
            "subtasks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "body": {"type": "string"},
                        "ready_to_execute": {"type": "boolean"},
                    },
                    "required": ["title", "body", "ready_to_execute"],
                },
            },
        },
        "required": ["plan", "subtasks"],
    },
}
#: The shape of a review's answer. Structured output for the same reason a
#: plan's is: plan mode, which a review runs in, allows no tool that could
#: report it any other way.
#:
#: Only `verdict` is required, and `findings` is one markdown string rather
#: than an array — both learned from run 87. Its first four answers were real
#: reviews that failed validation because the findings array was mangled into
#: the summary string; the fifth, which passed, was `{"summary": "test",
#: "findings": ["a", "b"]}`. A strict schema did not make the answer better,
#: it made the recorded answer a placeholder.
_REVIEW_OUTPUT_FORMAT = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "verdict": {"type": "string", "enum": ["approve", "changes"]},
            "summary": {"type": "string"},
            "findings": {
                "type": "string",
                "description": "Each finding as a markdown bullet: file, problem, fix.",
            },
        },
        "required": ["verdict"],
    },
}


def permission_mode(phase: RunPhase) -> PermissionMode:
    """How much the agent is allowed to do, by phase.

    `acceptEdits` is the trap here, and it cost 33 turns to find: it permits
    file edits but still gates Bash, so the agent edits happily and then cannot
    run `git commit`. It retries, fails the same way, and burns the turn limit
    achieving nothing — and because a run is detached there is no prompt for
    anyone to answer.

    So the execute phase runs with permissions bypassed. That is not as
    alarming as it reads, but only because of where the real boundary is: an
    agent is bounded by the account it runs as, not by the permission mode it
    was started with. A mode that gates Bash on a headless run does not contain
    the agent, it just makes it fail. The containment is the unprivileged
    service user, no sudo, and a working tree whose contents are recoverable
    from GitHub.

    The plan phase is different, and gets the SDK's real plan mode: read-only
    is the *product* there, not a restriction on it, so enforcement and
    intention agree.

    Parameters
    ----------
    phase : RunPhase
        What the run is for.

    Returns
    -------
    PermissionMode
        The SDK's permission mode.
    """
    # A review is held to plan mode too: it judges work, and a reviewer that
    # could edit what it is judging would be reviewing its own changes.
    return "plan" if phase in (RunPhase.PLAN, RunPhase.REVIEW) else "bypassPermissions"


def _max_turns(phase: RunPhase) -> int:
    if phase in (RunPhase.PLAN, RunPhase.REVIEW):
        return MAX_TURNS_PLAN
    if phase is RunPhase.CONVERSATION:
        return MAX_TURNS_CONVERSATION
    return MAX_TURNS_EXECUTE


def env_for(request: AgentRequest) -> dict[str, str]:
    """How a run finds its way back to Workbench's own API.

    Meaningful only for execute and conversation — the plan phase is held
    read-only and cannot call anything — but harmless to hand over either
    way.

    Parameters
    ----------
    request : AgentRequest
        What the run asks for.

    Returns
    -------
    dict[str, str]
        The variables to add.
    """
    env: dict[str, str] = {
        "WORKBENCH_RUN_ID": str(request.run_id),
        "WORKBENCH_TASK_ID": str(request.task_id),
        "WORKBENCH_PROJECT_ID": str(request.project_id),
        "WORKBENCH_API_BASE": f"http://127.0.0.1:{port()}",
    }
    # Laid over the runner's environment, which still names the real database
    # because the runner writes to it. See `agent_database`.
    env["WORKBENCH_DB"] = str(agent_database(request.worktree))
    if request.login:
        directory = claude_login_dir(request.login)
        if directory is not None:
            env["CLAUDE_CONFIG_DIR"] = str(directory)
    return env


def prompt_for(request: AgentRequest) -> str:
    """Workbench's prompt, plus how *this* backend reports an outcome.

    `prompts.execute_prompt` states the obligation and deliberately not the
    mechanism, because a second backend has a different one. This is where the
    Claude-shaped half goes: the skill is loaded in `options_for` for the execute
    phase, and a skill that is available but never mentioned is one a model
    routinely does not reach for.

    Parameters
    ----------
    request : AgentRequest
        What the run asks for.

    Returns
    -------
    str
        The prompt.
    """
    if request.phase is not RunPhase.EXECUTE:
        return request.prompt
    return (
        f"{request.prompt}\n"
        "\n"
        "Use the workbench-outcome skill to report it, and the "
        "workbench-question skill if you need to ask something first."
    )


def options_for(request: AgentRequest) -> ClaudeAgentOptions:
    """The SDK options for a run.

    Parameters
    ----------
    request : AgentRequest
        What the run asks for.

    Returns
    -------
    ClaudeAgentOptions
        The options.
    """
    options = ClaudeAgentOptions(
        cwd=request.worktree,
        permission_mode=permission_mode(request.phase),
        max_turns=_max_turns(request.phase),
        model=request.model,
        resume=request.resume_token,
        # The agent works in a throwaway worktree of the project, so the
        # project's own CLAUDE.md and settings are exactly the context it
        # should have.
        setting_sources=["project"],
        env=env_for(request),
    )
    if request.phase is RunPhase.PLAN:
        # Structured output, not a tool call — the one decomposition
        # mechanism that works under real plan mode. See _PLAN_OUTPUT_FORMAT.
        options.output_format = _PLAN_OUTPUT_FORMAT
    elif request.phase is RunPhase.REVIEW:
        options.output_format = _REVIEW_OUTPUT_FORMAT
    elif request.phase is RunPhase.CONVERSATION:
        # Task management, not outcome reporting — a conversation has no
        # single task to call finished or failed. It can still start a run
        # on one, through workbench-runs, when the person actually asks.
        options.plugins = [{"type": "local", "path": str(_PLUGIN_DIR)}]
        options.skills = [_TASKS_SKILL, _RUNS_SKILL]
    else:
        # These only make sense once tools can actually run, which plan mode
        # does not allow — which is also why a plan run cannot ask a question
        # and is still told to state its interpretation instead.
        options.plugins = [{"type": "local", "path": str(_PLUGIN_DIR)}]
        options.skills = [_OUTCOME_SKILL, _QUESTION_SKILL]
    return options
