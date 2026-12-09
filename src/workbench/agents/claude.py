"""The Claude backend: the only module in Workbench that imports an agent SDK.

Everything vendor-specific is here — the SDK import, its message classes, its
option names, its notion of a session. The rest of the codebase sees an
`AgentRequest` going in and `AgentEvent`s coming out, which is what makes a
second backend a new file rather than a refactor. `tests/test_seam.py` fails if
this import appears anywhere else.

Two things this module owes the rest of the app. It translates the SDK's
messages into `RunEventKind` rather than passing them through, so the event log
outlives the SDK that wrote it. And it never raises: a missing CLI or a crashed
subprocess comes back as an outcome, because those are ordinary conditions on a
home server and a traceback out of a detached runner helps nobody.
"""

import json
import logging
import shutil
import socket
import subprocess
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

import claude_agent_sdk
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ClaudeSDKError,
    CLINotFoundError,
    ContentBlock,
    Message,
    PermissionMode,
    RateLimitEvent,
    ResultError,
    ResultMessage,
    ServerToolResultBlock,
    ServerToolUseBlock,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from workbench.agents.protocol import (
    CREDENTIAL_API_KEY,
    CREDENTIAL_NONE,
    CREDENTIAL_SUBSCRIPTION,
    CREDENTIAL_UNKNOWN,
    AgentEvent,
    AgentFailed,
    AgentFinished,
    AgentRequest,
    AgentStream,
    AgentUnavailable,
    CredentialStatus,
    SubtaskProposal,
)
from workbench.config import (
    agent_database,
    agent_environment,
    bills_subscription,
    claude_login_dir,
    port,
)
from workbench.database.models import RunEventKind, RunPhase
from workbench.jsontypes import JsonObject, JsonValue

logger = logging.getLogger(__name__)

BACKEND_NAME = "claude"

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
#: nothing for `install.py` to do.
_PLUGIN_DIR = Path(__file__).parent / "plugin"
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

#: Longest string kept in an event payload. A single Write tool call can carry
#: an entire file, and every event is a row that is kept forever — truncating
#: at the point of translation is the cheapest place to bound the table. The
#: full content is on disk in the worktree either way.
MAX_PAYLOAD_CHARS = 10_000

#: System messages that tell a reader nothing. `init` is setup chatter, and
#: `thinking_tokens` fires constantly to report only that the model thought,
#: which the thinking events already say.
_UNINTERESTING_SYSTEM_SUBTYPES = frozenset({"init", "thinking_tokens"})


def _permission_mode(phase: RunPhase) -> PermissionMode:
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


def _clip(text: str) -> str:
    """Bound a payload string, saying so when it is cut."""
    if len(text) <= MAX_PAYLOAD_CHARS:
        return text
    dropped = len(text) - MAX_PAYLOAD_CHARS
    return f"{text[:MAX_PAYLOAD_CHARS]}\n… truncated, {dropped} more characters"


def _clip_value(value: JsonValue) -> JsonValue:
    """Bound the strings inside a tool's input, keeping its shape.

    Tool inputs are dictionaries whose values are mostly small — a path, a
    pattern — with one occasionally enormous one. Clipping per value keeps the
    small keys readable instead of truncating the whole JSON blob mid-object.
    """
    if isinstance(value, str):
        return _clip(value)
    if isinstance(value, dict):
        return {key: _clip_value(inner) for key, inner in value.items()}
    if isinstance(value, list):
        return [_clip_value(inner) for inner in value]
    return value


def _tool_result_text(content: str | Sequence[JsonObject] | None) -> str:
    """Flatten a tool result into something a browser can render.

    The SDK hands back either a string or a list of content blocks. The blocks
    that are not text — images, mostly — are named rather than dropped, so a
    reader can tell that something came back and it was not prose.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return _clip(content)

    parts: list[str] = []
    for block in content:
        if block.get("type") == "text":
            parts.append(str(block.get("text", "")))
        else:
            parts.append(f"[{block.get('type', 'unknown')}]")
    return _clip("\n".join(parts))


def _blocks_to_events(content: Sequence[ContentBlock]) -> list[AgentEvent]:
    """Translate one message's content blocks into Workbench's vocabulary.

    A block type with no equivalent becomes a `notice` rather than a new
    `RunEventKind` — the vocabulary grows when a *reader* needs the
    distinction, not whenever an SDK adds a class.
    """
    events: list[AgentEvent] = []
    for block in content:
        match block:
            case TextBlock():
                if block.text.strip():
                    events.append(AgentEvent(RunEventKind.TEXT, {"text": _clip(block.text)}))
            case ThinkingBlock():
                if block.thinking.strip():
                    events.append(
                        AgentEvent(RunEventKind.THINKING, {"text": _clip(block.thinking)})
                    )
            case ToolUseBlock() | ServerToolUseBlock():
                events.append(
                    AgentEvent(
                        RunEventKind.TOOL_USE,
                        {
                            "id": block.id,
                            "name": block.name,
                            "input": _clip_value(block.input),
                        },
                    )
                )
            case ToolResultBlock() | ServerToolResultBlock():
                events.append(
                    AgentEvent(
                        RunEventKind.TOOL_RESULT,
                        {
                            "id": getattr(block, "tool_use_id", None),
                            "text": _tool_result_text(getattr(block, "content", None)),
                            "is_error": bool(getattr(block, "is_error", False)),
                        },
                    )
                )
            case _:
                events.append(
                    AgentEvent(
                        RunEventKind.NOTICE,
                        {"text": f"Unrecognised block: {type(block).__name__}"},
                    )
                )
    return events


def translate(message: Message) -> list[AgentEvent]:
    """One SDK message to zero or more events.

    Split out from the streaming loop so the mapping can be tested against
    constructed messages, with no subprocess, no credential, and no model.
    """
    match message:
        case AssistantMessage():
            events = _blocks_to_events(message.content)
            if message.error:
                events.append(
                    AgentEvent(RunEventKind.NOTICE, {"text": f"Backend error: {message.error}"})
                )
            return events

        case UserMessage():
            # A string here is Workbench's own prompt echoed back; the list
            # form is how tool results arrive.
            if isinstance(message.content, str):
                return []
            return _blocks_to_events(message.content)

        case SystemMessage():
            if message.subtype in _UNINTERESTING_SYSTEM_SUBTYPES:
                return []
            return [
                AgentEvent(
                    RunEventKind.NOTICE,
                    {"text": f"System: {message.subtype}", "data": _clip_value(message.data)},
                )
            ]

        case RateLimitEvent():
            # The signal that actually matters when runs bill a subscription.
            # Money is not the scarce resource there — the five-hour and weekly
            # windows are — and this is the only place the backend says how
            # much of one is left. Recorded structured rather than as prose so
            # a reader can find the run that exhausted a window without
            # rereading every notice.
            info = message.rate_limit_info
            return [
                AgentEvent(
                    RunEventKind.NOTICE,
                    {
                        "text": f"Rate limit {info.status} ({info.rate_limit_type}).",
                        "rate_limit": {
                            "status": info.status,
                            "type": info.rate_limit_type,
                            "utilization": info.utilization,
                            "resets_at": info.resets_at,
                        },
                    },
                )
            ]

        case ResultMessage():
            # Becomes the outcome, not an event.
            return []

        case _:
            return [
                AgentEvent(
                    RunEventKind.NOTICE,
                    {"text": f"Unrecognised message: {type(message).__name__}"},
                )
            ]


def _env_for(request: AgentRequest) -> dict[str, str]:
    """How a run finds its way back to Workbench's own API.

    Meaningful only for execute and conversation — the plan phase is held
    read-only and cannot call anything — but harmless to hand over either
    way.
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
    Claude-shaped half goes: the skill is loaded in `_options` for the execute
    phase, and a skill that is available but never mentioned is one a model
    routinely does not reach for.
    """
    if request.phase is not RunPhase.EXECUTE:
        return request.prompt
    return (
        f"{request.prompt}\n"
        "\n"
        "Use the workbench-outcome skill to report it, and the "
        "workbench-question skill if you need to ask something first."
    )


def _options(request: AgentRequest) -> ClaudeAgentOptions:
    options = ClaudeAgentOptions(
        cwd=request.worktree,
        permission_mode=_permission_mode(request.phase),
        max_turns=_max_turns(request.phase),
        model=request.model,
        resume=request.resume_token,
        # The agent works in a throwaway worktree of the project, so the
        # project's own CLAUDE.md and settings are exactly the context it
        # should have.
        setting_sources=["project"],
        env=_env_for(request),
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


def _is_forgotten_session(exc: ClaudeSDKError) -> bool:
    """Whether a resume was refused because the CLI has no memory of that
    session, rather than some other execution failure.

    `ResultError` carries the CLI's own error text structurally
    (`.errors`, falling back to `.result`) rather than only inside the
    formatted message a caller sees, so this reads those instead of pattern-
    matching the human-readable string — the one piece of this that is
    genuinely fragile, since it depends on wording the CLI does not promise
    to keep, but there is no typed alternative to key off.
    """
    if not isinstance(exc, ResultError):
        return False
    text = " ".join(exc.errors) if exc.errors else (exc.result or "")
    return "no conversation found" in text.lower()


def _stopped_early(result: ResultMessage) -> bool:
    """Whether the CLI cut the turn short itself, rather than the agent
    choosing to stop. Distinct from an outright error: this is still a
    `ResultMessage` that reached us, just not one to trust a self-reported
    "finished" against."""
    reason = getattr(result, "terminal_reason", None)
    return reason is not None and reason != "completed"


def _plan_text(result: ResultMessage) -> str:
    """The plan's prose, from structured output when there is any.

    `result.result` is the schema's JSON serialised as text when
    `output_format` was set — showing that to a person as "the plan" would
    be unreadable, so the `plan` field is what actually gets shown.
    """
    structured = result.structured_output
    if isinstance(structured, dict) and isinstance(structured.get("plan"), str):
        return structured["plan"]
    return result.result or ""


def _review(result: ResultMessage) -> tuple[str, str | None]:
    """A review's readable text and its verdict, from structured output.

    No verdict at all — a model that answered in prose instead — comes back as
    None, which the runner treats as "a person should look", never approval.
    """
    structured = result.structured_output
    if not isinstance(structured, dict):
        return result.result or "", None
    verdict = structured.get("verdict")
    summary = str(structured.get("summary") or "").strip()
    raw = structured.get("findings")
    if isinstance(raw, list):  # the older shape, still accepted
        findings = "\n".join(f"- {str(f).strip()}" for f in raw if str(f).strip())
    else:
        findings = str(raw or "").strip()
    text = f"{summary}\n\n{findings}" if summary and findings else summary or findings
    return text.strip(), verdict if verdict in ("approve", "changes") else None


def _proposed_subtasks(result: ResultMessage) -> list[SubtaskProposal] | None:
    """A plan's decomposition, from the same structured output.

    Defensive about shape despite the schema: a model can still deviate, and
    this is the one place that would ever see it.
    """
    structured = result.structured_output
    if not isinstance(structured, dict):
        return None
    raw = structured.get("subtasks")
    if not isinstance(raw, list):
        return None
    return [
        SubtaskProposal(
            title=str(item["title"]),
            body=str(item.get("body") or ""),
            ready_to_execute=bool(item.get("ready_to_execute", False)),
        )
        for item in raw
        if isinstance(item, dict) and item.get("title")
    ]


#: How long to wait for the credential probe. It is an offline read of a file
#: in a home directory — measured at well under a second — so anything near
#: this bound means the CLI is wedged, and a health check must not hang on it.
AUTH_PROBE_TIMEOUT_SECONDS = 20


def _cli_path() -> str | None:
    """Where the CLI this backend would actually run lives.

    The SDK bundles a binary and prefers it over anything on `PATH`, so asking
    `PATH` first would happily report a different Claude to the one a run uses
    — which is the one way this check could be worse than no check. Derived
    from the package's own location rather than by constructing a transport,
    because building one needs a live connection's worth of arguments.

    This is the only SDK-internal knowledge in the file, and it is here for the
    same reason everything else vendor-shaped is: nothing above the seam may
    know that a bundled binary exists.
    """
    bundled = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
    if bundled.is_file():
        return str(bundled)
    return shutil.which("claude")


def _unknown_credential(detail: str) -> CredentialStatus:
    """A probe that could not be made. Deliberately not a failure — see the
    note on `CREDENTIAL_UNKNOWN` in `protocol.py`."""
    return CredentialStatus(
        backend=BACKEND_NAME,
        logged_in=False,
        method=CREDENTIAL_UNKNOWN,
        detail=detail,
    )


#: The subscription credential, relative to the home directory of whoever the
#: probe runs as. Read directly because `auth status` does not report it: that
#: command answers "which account, by what method", which stays true for weeks
#: after the credential itself has stopped working.
CREDENTIAL_PATH = (".claude", ".credentials.json")

#: The key the OAuth pair lives under. Anything else in that file — an API key
#: entry, a future scheme — is not a subscription window and is left alone.
OAUTH_KEY = "claudeAiOauth"


@dataclass(frozen=True)
class CredentialWindow:
    """How long the credential on disk has left, as far as it can be read.

    Both fields default to None, and that is the important state rather than a
    tidy default: "the window could not be read" must never be mistaken for
    "the window is fine". Every caller treats None as no opinion, so a file
    that moves, gains a format, or is unreadable under a tighter sandbox
    degrades this check to silence rather than to a false alarm.
    """

    expires_at: datetime | None = None
    renewable_until: datetime | None = None

    def renewal_lapsed(self) -> bool:
        """Whether unattended renewal is already impossible.

        False when nothing could be read, for the reason above.
        """
        return self.renewable_until is not None and self.renewable_until <= datetime.now(UTC)


def _moment(value: JsonValue) -> datetime | None:
    """One of the file's timestamps as a datetime, or None if it is not one.

    Milliseconds, unlike the seconds the SDK hands to `runs.rate_limits` — the
    two sources disagree, which is exactly why neither guesses.
    """
    if not isinstance(value, int | float) or isinstance(value, bool):
        return None
    try:
        return datetime.fromtimestamp(value / 1000, tz=UTC)
    except OverflowError, OSError, ValueError:
        logger.warning("Uninterpretable credential expiry: %r", value)
        return None


def _credential_window_at(path: Path) -> CredentialWindow:
    """Shared by the default login and a named one — see the two callers.

    Never raises and never guesses. The file belongs to the vendor, so it may
    be absent (an API key, a long-lived token, a machine nobody has signed in
    on) or shaped differently tomorrow, and either way an empty window is the
    honest answer.
    """
    try:
        payload = json.loads(path.read_text())
    except OSError, json.JSONDecodeError, UnicodeDecodeError:
        # Debug rather than warning: not having one of these is an ordinary
        # state, and the doctor reports the silence itself where it matters.
        logger.debug("no readable credential window at %s", path)
        return CredentialWindow()

    oauth = payload.get(OAUTH_KEY) if isinstance(payload, dict) else None
    if not isinstance(oauth, dict):
        return CredentialWindow()

    return CredentialWindow(
        expires_at=_moment(oauth.get("expiresAt")),
        renewable_until=_moment(oauth.get("refreshTokenExpiresAt")),
    )


def read_credential_window(home: Path | None = None) -> CredentialWindow:
    """When the default login's credential expires, and how long it can renew
    itself. See `read_named_login_window` for the same question about a named
    login, which is not rooted at `home` the same way.
    """
    return _credential_window_at((home or Path.home()).joinpath(*CREDENTIAL_PATH))


def read_named_login_window(config_dir: Path) -> CredentialWindow:
    """The same question as `read_credential_window`, for one named login.

    A named login's directory *is* its `CLAUDE_CONFIG_DIR` directly — unlike
    the default login, there is no nested `.claude` beneath it, because
    nothing ever points `CLAUDE_CONFIG_DIR` at `~`. See `config.claude_login_dir`.
    """
    return _credential_window_at(config_dir / CREDENTIAL_PATH[-1])


def _login_command(cli: str | None) -> tuple[str, ...]:
    """How a person signs this backend in.

    `--claudeai` is spelled out rather than left to the default: the other
    branch is `--console`, which authenticates perfectly and bills the metered
    API, and an instruction that lets someone pick it by accident is the same
    silent failure this whole check exists to catch.
    """
    return () if cli is None else (cli, "auth", "login", "--claudeai")


def read_credential(
    payload: JsonObject,
    cli: str | None = None,
    window: CredentialWindow | None = None,
) -> CredentialStatus:
    """Translate the CLI's `auth status` report into Workbench's vocabulary.

    Split out from the subprocess call so the mapping can be tested against
    real recorded payloads without a binary, which matters because the
    interesting cases here are the ones that are awkward to reproduce on
    demand.

    `window` is the second half of the answer and comes from a different
    source — see `read_credential_window`. It is optional so that the many
    cases where it says nothing (an API key, a signed-out machine) read the
    same as they did before.
    """
    method = str(payload.get("authMethod") or "").strip()
    email, org = payload.get("email"), payload.get("orgName")
    account = (
        (email if isinstance(email, str) else "") or (org if isinstance(org, str) else "") or None
    )

    if method == "claude.ai":
        who = account or "this account"
        window = window or CredentialWindow()

        if window.renewal_lapsed():
            # The case this file could not see before, and the one that
            # actually happened: `auth status` still reports a perfectly good
            # claude.ai login, every run fails at authentication, and nothing
            # on the machine says the two are the same fact.
            return CredentialStatus(
                backend=BACKEND_NAME,
                logged_in=False,
                method=CREDENTIAL_SUBSCRIPTION,
                account=account,
                detail=(
                    f"The subscription login for {who} expired and can no longer renew "
                    "itself, so every run now fails to authenticate. Signing in again is "
                    "the only fix."
                ),
                login_command=_login_command(cli),
                expires_at=window.expires_at,
                renewable_until=window.renewable_until,
            )

        return CredentialStatus(
            backend=BACKEND_NAME,
            logged_in=True,
            method=CREDENTIAL_SUBSCRIPTION,
            account=account,
            detail=f"Signed in as {who}, billing a Claude subscription.",
            login_command=_login_command(cli),
            expires_at=window.expires_at,
            renewable_until=window.renewable_until,
        )

    if method == "api_key":
        source = str(payload.get("apiKeySource") or "an API key")
        if bills_subscription():
            # Reachable despite `agent_environment()` having stripped the
            # variables it knows about: a key can also arrive from a settings
            # file or an `apiKeyHelper`, which no amount of environment
            # scrubbing reaches. That is precisely the case worth shouting
            # about, because nothing visible in Workbench would change.
            return CredentialStatus(
                backend=BACKEND_NAME,
                logged_in=False,
                method=CREDENTIAL_API_KEY,
                account=account,
                detail=(
                    f"Authenticated by {source}, which bills the metered API rather than "
                    "the subscription this instance is configured for. Remove it, or set "
                    "WORKBENCH_BILLING=api to choose metered billing on purpose."
                ),
                login_command=_login_command(cli),
            )
        return CredentialStatus(
            backend=BACKEND_NAME,
            logged_in=True,
            method=CREDENTIAL_API_KEY,
            account=account,
            detail=f"Billing the metered API, authenticated by {source}.",
        )

    if not payload.get("loggedIn"):
        return CredentialStatus(
            backend=BACKEND_NAME,
            logged_in=False,
            method=CREDENTIAL_NONE,
            detail="Not signed in — no agent can run as this account yet.",
            login_command=_login_command(cli),
        )

    return _unknown_credential(
        f"The CLI reported an authentication method Workbench does not know: {method!r}."
    )


def _credential_status_in(config_dir: Path | None) -> CredentialStatus:
    """What `ClaudeBackend.credential_status` asks, parameterised by login.

    `config_dir` is `None` for the default login — `agent_environment()`'s own
    `CLAUDE_CONFIG_DIR`, usually unset, resolving to `~/.claude` — and a named
    login's own directory otherwise. Split out so the doctor can ask this
    about the standing remote-control session's login without going through a
    `Backend`, which has no notion of "which login" beyond the one the rest of
    Workbench is configured to use.

    The exit code is ignored on purpose — a logged-out CLI answers 1 and still
    prints a perfectly good report on stdout, so treating non-zero as
    unreadable would turn the most important case into `unknown`.
    """
    cli = _cli_path()
    if cli is None:
        return _unknown_credential(
            "The Claude CLI could not be found, so the credential was not checked."
        )

    env = agent_environment()
    if config_dir is not None:
        env["CLAUDE_CONFIG_DIR"] = str(config_dir)

    try:
        probe = subprocess.run(
            [cli, "auth", "status", "--json"],
            capture_output=True,
            text=True,
            timeout=AUTH_PROBE_TIMEOUT_SECONDS,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return _unknown_credential(
            f"The Claude CLI did not answer within {AUTH_PROBE_TIMEOUT_SECONDS}s."
        )
    except OSError as exc:
        return _unknown_credential(f"The Claude CLI could not be run: {exc}.")

    try:
        payload = json.loads(probe.stdout)
    except json.JSONDecodeError:
        logger.warning("Unreadable auth status from %s: %r", cli, probe.stdout[:200])
        return _unknown_credential("The Claude CLI did not report a readable status.")

    if not isinstance(payload, dict):
        return _unknown_credential("The Claude CLI did not report a readable status.")

    window = read_credential_window() if config_dir is None else read_named_login_window(config_dir)
    return read_credential(payload, cli, window)


def named_login_credential_status(config_dir: Path) -> CredentialStatus:
    """Whether one named login could authenticate right now, and on whose
    account — the question `check_agent_credential` already asks of the
    default login, asked instead of the standing remote-control session's own.

    Nothing today asks this of a login used for project runs; it did not need
    asking there because a run that cannot authenticate simply fails, loudly,
    on its own. A standing session has no such moment — it either answers to
    Remote Control or it sits there looking alive — which is exactly why this
    exists.
    """
    return _credential_status_in(config_dir)


#: The model a standing session asks for. The CLI's alias rather than a model
#: id, so it means "the newest Opus this CLI knows" and moves with the SDK pin:
#: 2.1.239 knew no Opus 5.5, 2.1.301 does.
REMOTE_CONTROL_MODEL = "opus"


def remote_control_argv(name: str | None = None) -> list[str] | None:
    """The command that starts a standing, remote-controllable session.

    `None` when no CLI can be found — the same condition `credential_status`
    already reports through the doctor, except nothing here has a `Check` to
    hand it to, so the caller (`workbench.remote_control`) logs and exits.

    Named with this machine's hostname unless given a name, rather than left
    to the CLI's own default (which is the hostname too, per
    `--remote-control-session-name-prefix`, just suffixed to stay unique
    across concurrent sessions) — a person reading their Remote Control
    session list from a phone wants to recognise *this* one without having to
    guess which auto-generated name was it. A project's session passes its own.
    """
    cli = _cli_path()
    if cli is None:
        return None
    return [cli, "--remote-control", name or socket.gethostname(), "--model", REMOTE_CONTROL_MODEL]


def cli_config_file(config_dir: Path | None) -> Path:
    """The CLI's own settings file for a login.

    Inside a named login's directory, but *beside* `~/.claude` for the default
    login, not in it — the same two-paths-not-one split the run unit's
    `ReadWritePaths` already had to learn.
    """
    if config_dir is None:
        return Path.home() / ".claude.json"
    return config_dir / ".claude.json"


def skip_first_run_setup(path: Path, workspace: Path) -> None:
    """Answer the CLI's first-run questions for a session nobody is sitting at.

    A login made with `auth login` leaves onboarding unfinished, so the first
    start under a unit sat at the theme picker: `active`, waiting for a key no
    terminal could send. Measured against 2.1.239: with these three keys in the
    login's `.claude.json` (`path`, from `cli_config_file`) it opens straight
    to its prompt. Merged into whatever the login already wrote, never
    replacing it, and the folder trusted is only the one the session works in:
    its own empty workspace, or a project's clone, which runs already work in.
    """
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError:
        state = {}
    if not isinstance(state, dict):
        return
    projects = state.setdefault("projects", {})
    project = projects.setdefault(str(workspace), {})
    wanted = (
        state.get("hasCompletedOnboarding") is True
        and "theme" in state
        and project.get("hasTrustDialogAccepted") is True
    )
    if wanted:
        return
    state["hasCompletedOnboarding"] = True
    state.setdefault("theme", "dark")
    project["hasTrustDialogAccepted"] = True
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f"{path.name}.workbench-tmp")
    staged.write_text(json.dumps(state, indent=2))
    staged.chmod(0o600)
    staged.replace(path)


@dataclass
class _Conversation:
    """What a run's turns have shown so far, shared by every turn of it."""

    #: What actually answered, which is what gets recorded: `request.model`
    #: is only ever a preference.
    model: str | None = None
    #: The SDK's final message for the latest turn, or None while one is under way.
    last_result: ResultMessage | None = None


class ClaudeBackend:
    """Drives Claude through `claude_agent_sdk`.

    Holds no state between runs: a run is one call to `run()`, and continuity
    across phases comes from the resume token, not from this object.
    """

    @property
    def wants_endpoint(self) -> bool:
        """A hosted service: there is no endpoint to choose, and a worker node's
        URL means nothing here. See `Backend.wants_endpoint`."""
        return False

    @property
    def name(self) -> str:
        return BACKEND_NAME

    @property
    def billing_notice(self) -> str:
        """Which account pays is decided by `config.billing_mode`, not here."""
        if bills_subscription():
            return "billing a Claude subscription"
        return "billing the metered API"

    def credential_status(self) -> CredentialStatus:
        """Ask the CLI who it would authenticate as. See the protocol's note.

        Delegates to `_credential_status_in(None)` — the default login, read
        from whatever `agent_environment()` resolves `CLAUDE_CONFIG_DIR` to.
        See `named_login_credential_status` for the same question asked of a
        named login instead, which nothing above the seam may ask through a
        `Backend` — it is specific to this one.
        """
        return _credential_status_in(None)

    async def run(self, request: AgentRequest) -> AgentStream:
        """Drive the conversation on one persistent connection, turn by turn.

        `query()` — used here until this was found live in production — is
        documented by the SDK itself as unidirectional: fire everything
        known upfront, read back everything it produces. It happily accepts
        an `AsyncIterable` prompt, which is what made it *look* like the
        right tool for typed follow-ups, but nothing requires the CLI to
        keep listening once a turn's result has gone out, and in practice it
        does not: a project conversation got its first reply and then ended
        on its own, `succeeded`, before anyone had a chance to type a
        second thing. `ClaudeSDKClient` is the SDK's own answer for exactly
        this shape — "interactive conversations with follow-ups... send
        messages based on responses" — connect once, then `query()` /
        `receive_response()` per turn on the same session for as long as
        `request.inputs` keeps producing them.
        """
        if request.login and claude_login_dir(request.login) is None:
            yield AgentUnavailable(
                f"There is no Claude login named {request.login!r} on this machine."
            )
            return
        seen = _Conversation()

        async def turn(client: ClaudeSDKClient) -> AsyncIterator[AgentEvent]:
            async for message in client.receive_response():
                if isinstance(message, AssistantMessage) and message.model:
                    seen.model = message.model
                if isinstance(message, ResultMessage):
                    seen.last_result = message
                for event in translate(message):
                    yield event

        async def drive(options: ClaudeAgentOptions) -> AsyncIterator[AgentEvent]:
            async with ClaudeSDKClient(options=options) as client:
                await client.query(prompt_for(request))
                async for event in turn(client):
                    yield event

                # Every later message typed into this run, as it arrives —
                # `request.inputs` is what makes that lazy rather than a fixed
                # list. Stops pulling from it once a turn has already failed,
                # since nothing above expects an error partway through a
                # conversation to be followed by more of it.
                if request.inputs is not None:
                    while seen.last_result is not None and not seen.last_result.is_error:
                        try:
                            text = await anext(request.inputs)
                        except StopAsyncIteration:
                            break
                        seen.last_result = None
                        await client.query(text)
                        async for event in turn(client):
                            yield event

        options = _options(request)
        try:
            async for event in drive(options):
                yield event

        except CLINotFoundError as exc:
            # Nothing was attempted: the wheel's bundled CLI is missing or
            # unrunnable, which is an install problem rather than a run that
            # went wrong.
            logger.exception("Claude CLI unavailable.")
            yield AgentUnavailable(f"The Claude CLI could not be started: {exc}")
            return

        except ClaudeSDKError as exc:
            if options.resume and _is_forgotten_session(exc):
                # The CLI has no memory of a session this run was told to
                # resume — found live, on the very first project conversation
                # to outlive its first session. Failing outright would brick
                # this task's or project's conversation for good: the resume
                # token is read back from the same run row on every future
                # attempt, so nothing would ever un-stick it. One retry with a
                # fresh session, forgetting the old conversation but working
                # again, is what a person would do by hand anyway.
                logger.warning("Resume token %r is stale, starting fresh.", options.resume)
                seen.last_result = None
                try:
                    async for event in drive(replace(options, resume=None)):
                        yield event
                except CLINotFoundError as retry_exc:
                    logger.exception("Claude CLI unavailable on retry.")
                    yield AgentUnavailable(f"The Claude CLI could not be started: {retry_exc}")
                    return
                except ClaudeSDKError as retry_exc:
                    logger.exception("Claude run failed even after starting fresh.")
                    yield AgentFailed(f"The agent failed: {retry_exc}", model=seen.model)
                    return
            else:
                # Everything else the SDK raises — a dropped connection, a
                # crashed subprocess, undecodable output. The agent may well
                # have committed work before this, so it is a failure rather
                # than unavailability.
                logger.exception("Claude run failed.")
                yield AgentFailed(f"The agent failed: {exc}", model=seen.model)
                return

        model, last_result = seen.model, seen.last_result
        if last_result is None:
            # The stream ended without the SDK's final message for its last
            # turn. Whatever the agent did is still in the worktree, so this
            # is a failed run and not an unavailable one.
            yield AgentFailed("The agent stopped without reporting a result.", model=model)
            return

        is_plan = request.phase is RunPhase.PLAN
        verdict: str | None = None
        if request.phase is RunPhase.REVIEW:
            text, verdict = _review(last_result)
        elif is_plan:
            text = _plan_text(last_result)
        else:
            text = last_result.result or ""
        finished = AgentFinished(
            text=text,
            verdict=verdict,
            resume_token=last_result.session_id,
            model=model,
            total_cost_usd=last_result.total_cost_usd,
            num_turns=last_result.num_turns,
            proposed_subtasks=_proposed_subtasks(last_result) if is_plan else None,
            stopped_early=_stopped_early(last_result),
        )
        if last_result.is_error:
            yield AgentFailed(
                message=last_result.result
                or f"The agent reported an error ({last_result.subtype}).",
                resume_token=finished.resume_token,
                model=finished.model,
                total_cost_usd=finished.total_cost_usd,
                num_turns=finished.num_turns,
            )
            return
        yield finished
