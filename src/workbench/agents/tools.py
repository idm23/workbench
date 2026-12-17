"""The tools a locally-served model is given, and what they do.

A hosted coding agent arrives with its own tools; a model behind a plain
`/chat/completions` endpoint arrives with none, so Workbench supplies them.
That is the real cost of the local backend and also its one advantage: what
the agent can do is a list in this file rather than a vendor's decision.

Two properties are worth stating because they are load-bearing rather than
incidental.

**Every path is confined to the worktree.** Not as a security boundary — the
containment is the unprivileged service account, exactly as it is for the
Claude backend, and `run_command` can obviously reach past it — but because a
model that wanders into `/srv` and edits the deployment is the failure mode of
a small model, and refusing it by construction is cheaper than noticing later.

**The plan phase is enforced by absence.** The Claude backend gets read-only
planning from the SDK's plan mode; here it comes from `tools_for` simply not
returning the tools that write. There is nothing to bypass, which makes this
the stronger of the two guarantees rather than the improvised one.
"""

import logging

from workbench.agents.toolset.commands import run_command
from workbench.agents.toolset.editing import edit_file, write_file
from workbench.agents.toolset.outcomes import ask_user, report_outcome, start_run, submit_plan
from workbench.agents.toolset.patches import apply_patch
from workbench.agents.toolset.reading import list_files, read_file, search
from workbench.agents.toolset.records import Tool, ToolContext, ToolOutcome, ToolResult, ToolSchema
from workbench.database.states import RunPhase
from workbench.jsontypes import JsonObject

logger = logging.getLogger(__name__)


_PATH_PROPERTY: JsonObject = {
    "type": "string",
    "description": "Path relative to the worktree root.",
}
#: Every tool, by name. Availability by phase is `tools_for` below; this is
#: only the definition, so a tool cannot exist in one phase's list and be
#: unimplemented in the dispatcher.
TOOLS: dict[str, Tool] = {
    tool.name: tool
    for tool in (
        Tool(
            name="list_files",
            description=(
                "List files under a directory in the worktree. Directories beyond "
                "the depth are shown with a trailing slash; list them to see inside."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": _PATH_PROPERTY,
                    "depth": {"type": "integer", "description": "How many levels deep, 1-6."},
                },
            },
            handler=list_files,
        ),
        Tool(
            name="read_file",
            description="Read a file from the worktree, with line numbers.",
            parameters={
                "type": "object",
                "properties": {
                    "path": _PATH_PROPERTY,
                    "offset": {"type": "integer", "description": "First line to read, 1-based."},
                    "limit": {"type": "integer", "description": "How many lines to read."},
                },
                "required": ["path"],
            },
            handler=read_file,
        ),
        Tool(
            name="search",
            description=(
                "Search file contents for a regular expression, like grep -rn. The "
                "pattern matches lines of text, never file names; use `path` to "
                "search inside one file or directory."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "pattern": {
                        "type": "string",
                        "description": "Text or a grep regular expression to find in lines.",
                    },
                    "path": _PATH_PROPERTY,
                },
                "required": ["pattern"],
            },
            handler=search,
        ),
        Tool(
            name="run_command",
            description=(
                "Run a shell command in the worktree. Use this for git, tests, and "
                "build tools. Commits happen here; never push."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "The shell command."},
                    "timeout": {"type": "integer", "description": "Seconds to allow, up to 600."},
                },
                "required": ["command"],
            },
            handler=run_command,
        ),
        Tool(
            name="write_file",
            description=(
                "Create a new file, or replace one entirely. To add to or change an "
                "existing file, use edit_file."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": _PATH_PROPERTY,
                    "content": {"type": "string", "description": "The complete file contents."},
                },
                "required": ["path", "content"],
            },
            handler=write_file,
        ),
        Tool(
            name="edit_file",
            description=(
                "Change part of a file. Either quote the text to replace in old_text "
                "(it must appear once, unless replace_all), or give line_start and "
                "line_end to replace those lines. line_start one past the last line "
                "adds to the end. Line numbers are the ones read_file shows."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": _PATH_PROPERTY,
                    "old_text": {"type": "string", "description": "Text to replace, verbatim."},
                    "line_start": {"type": "integer", "description": "First line to replace."},
                    "line_end": {"type": "integer", "description": "Last line to replace."},
                    "new_text": {"type": "string", "description": "What to put in its place."},
                    "replace_all": {"type": "boolean", "description": "Replace every occurrence."},
                },
                "required": ["path", "new_text"],
            },
            handler=edit_file,
        ),
        Tool(
            name="apply_patch",
            description=(
                "Apply a patch in the *** Begin Patch format. Each file starts with "
                "`*** Update File: <path>`, `*** Add File: <path>` or `*** Delete File: "
                "<path>`; in an update, `@@` starts a chunk, lines starting with a space "
                "are unchanged context that locates it, `-` lines are removed and `+` "
                "lines added. Copy context lines exactly from the file."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "patch": {"type": "string", "description": "The whole patch."},
                },
                "required": ["patch"],
            },
            handler=apply_patch,
        ),
        Tool(
            name="report_outcome",
            description=(
                "Tell Workbench how this task went. Call it once, near the end, "
                "before your final summary."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "outcome": {
                        "type": "string",
                        "enum": ["finished", "failed", "needs_replanning"],
                        "description": (
                            "finished only when the work is complete and committed; "
                            "failed when you hit something you could not work around; "
                            "needs_replanning when the task itself turned out wrong."
                        ),
                    },
                    "detail": {"type": "string", "description": "One line of context."},
                },
                "required": ["outcome"],
            },
            handler=report_outcome,
        ),
        Tool(
            name="ask_user",
            description=(
                "Ask the person a question and stop. Use this only for a fork you "
                "genuinely cannot settle and that changes what gets built — not for "
                "a detail you could choose and mention in your summary. The run ends "
                "here and resumes with their answer, so ask everything you need in "
                "one question."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": (
                            "What you need to know, and enough context to answer it "
                            "without reading the transcript."
                        ),
                    },
                },
                "required": ["question"],
            },
            handler=ask_user,
        ),
        Tool(
            name="submit_plan",
            description=(
                "Deliver the plan and end the planning run. Call this exactly once, "
                "when your investigation is done."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "plan": {"type": "string", "description": "The plan, in prose."},
                    "subtasks": {
                        "type": "array",
                        "description": "Only if the task genuinely needs splitting up.",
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
                "required": ["plan"],
            },
            handler=submit_plan,
        ),
        Tool(
            name="start_run",
            description=(
                "Start a plan or execute run on a task — the same action as the "
                "Plan/Execute buttons in the task tree. Only call this when the "
                "person you are talking with has just asked you to, for this "
                "specific task, in this conversation. Never decide on your own "
                "to start one, and never start more than the one task they "
                "named — a run spends a concurrency slot and may open a pull "
                "request, which is not something to do unattended on a guess."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "task_id": {"type": "integer", "description": "The task to run."},
                    "phase": {
                        "type": "string",
                        "enum": ["plan", "execute"],
                        "description": (
                            "'plan' to investigate and propose, changing nothing; "
                            "'execute' to carry out an approved plan, or to make "
                            "the change directly for a task simple enough to skip "
                            "planning."
                        ),
                    },
                    "origin": {
                        "type": "string",
                        "description": (
                            "Which branch to start the task's worktree from. Only "
                            "matters before the task has one; usually leave unset."
                        ),
                    },
                    "agent": {
                        "type": "string",
                        "description": (
                            "backend, or backend:login, to run as. Usually leave "
                            "unset to use the project's default or, for a task "
                            "run before, whatever it last used."
                        ),
                    },
                },
                "required": ["task_id", "phase"],
            },
            handler=start_run,
        ),
    )
}
#: The tools that end a run by reporting how it went. A run that has called
#: one of these has finished on purpose, which is what makes stopping right
#: afterwards correct rather than a stall — see the nudge in `agents/local.py`,
#: which fired twice at a run that had just asked a question and was waiting
#: for the answer.
OUTCOME_TOOLS = frozenset({"report_outcome", "ask_user"})
#: What the plan phase gets: enough to investigate, nothing that writes and no
#: shell. See the module docstring — this tuple *is* the read-only guarantee.
READ_ONLY_TOOLS = ("list_files", "read_file", "search", "submit_plan")
#: What the other phases get. `submit_plan` is deliberately absent: a run that
#: is carrying work out has no plan to deliver, and offering it invites a
#: model to end the run by describing what it was about to do.
WORKING_TOOLS = (
    "list_files",
    "read_file",
    "search",
    "run_command",
    "write_file",
    "edit_file",
    "apply_patch",
    "report_outcome",
    "ask_user",
)
#: What a conversation gets beyond the working set: the ability to start a
#: fresh run on a task, because that is the one thing the task tree's own
#: buttons do that nothing else offers from here. Not given to execute or
#: plan — a run that is itself carrying out work has no business spinning up
#: another one unasked, and planning cannot call anything regardless.
CONVERSATION_TOOLS = (*WORKING_TOOLS, "start_run")


def tool_names_for(phase: RunPhase) -> tuple[str, ...]:
    """The tools a phase may call.

    Parameters
    ----------
    phase : RunPhase
        What the run is for.

    Returns
    -------
    tuple[str, ...]
        Their names.
    """
    if phase is RunPhase.PLAN:
        return READ_ONLY_TOOLS
    if phase is RunPhase.CONVERSATION:
        return CONVERSATION_TOOLS
    return WORKING_TOOLS


def tools_for(phase: RunPhase) -> list[ToolSchema]:
    """The tool schemas to send with a request, for one phase.

    Parameters
    ----------
    phase : RunPhase
        What the run is for.

    Returns
    -------
    list[ToolSchema]
        The schemas.
    """
    return [TOOLS[name].schema() for name in tool_names_for(phase)]


#: Names a model reaches for that mean a tool this loop already has.
#:
#: gpt-oss asks for `open_file(path, line_start, line_end)` — its own trained
#: spelling of reading a file — and asked for it 14 times across two planning
#: runs on one task, plus `view_file` once, against a list that offers
#: `read_file`. Every one was refused with the list of real names, and it kept
#: asking: up to eight of forty turns spent on a tool that did not exist.
#: Understanding the spelling is the same bargain `_apply_delta` makes with
#: three names for reasoning, and cheaper than teaching one model another.
#:
#: Aliases point only at read-only tools, and that is checked structurally
#: (`test_every_alias_is_read_only`): the phase gate runs on the *resolved*
#: name, so no spelling can reach a tool the phase was not offered.
_ALIASES = {"open_file": "read_file", "view_file": "read_file"}


def dispatch(phase: RunPhase, name: str, args: JsonObject, context: ToolContext) -> ToolOutcome:
    """Run one tool call, or explain why it did not happen.

    Refuses a tool that exists but is not offered in this phase, rather than
    running it: a model that hallucinates `run_command` during planning must
    not get a shell because the dispatcher was more permissive than the
    schema it was handed.

    Parameters
    ----------
    phase : RunPhase
        What the run is for.
    name : str
        The tool's name.
    args : JsonObject
        The arguments the model gave.
    context : ToolContext
        The run the tool is called from.

    Returns
    -------
    ToolOutcome
        What to tell the model, or how the run ends.
    """
    name = _ALIASES.get(name, name)
    if name not in tool_names_for(phase):
        available = ", ".join(tool_names_for(phase))
        known = " It is not available in this phase." if name in TOOLS else ""
        return ToolResult(
            f"There is no tool called {name!r} here.{known} Available: {available}.",
            is_error=True,
        )
    context.used.add(name)
    try:
        return TOOLS[name].handler(context, args)
    except Exception as exc:
        # A crashing tool is the model's problem to route around, not the
        # run's to die of. The traceback still reaches the journal.
        logger.exception("Tool %s failed.", name)
        return ToolResult(f"The {name} tool failed: {exc}", is_error=True)
