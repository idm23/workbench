"""Keeping the conversation inside the model's window, and between runs."""

import json
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from workbench.agents.local_model.messages import ChatMessage
from workbench.agents.local_model.streaming import AssistantReply
from workbench.agents.local_model.wording import AFTER_A_LONG_ATTEMPT, BEGIN, system_prompt
from workbench.agents.protocol import AgentRequest
from workbench.config.inference import inference_context_tokens
from workbench.config.paths import sessions_dir

logger = logging.getLogger(__name__)


#: How much of the model's window a resumed conversation may already fill.
#: Past this there is no room left to work: run 73 resumed a session that was
#: at the 32k limit on its first turn, and floundered until it gave up.
RESUME_BUDGET_FRACTION = 0.5


def estimated_tokens(messages: Sequence[ChatMessage]) -> int:
    """A rough size for a stored conversation: about four characters a token.

    Rough on purpose. The question is only whether a transcript leaves room to
    work, and the answer for the ones that caused trouble was not close.

    Parameters
    ----------
    messages : Sequence[ChatMessage]
        The conversation so far.

    Returns
    -------
    int
        The estimate.
    """
    chars = 0
    for message in messages:
        chars += len(message["content"] or "") + len(message.get("reasoning", ""))
        chars += sum(len(json.dumps(call)) for call in message.get("tool_calls", []))
    return chars // 4


def resume_budget() -> int:
    """How big a stored conversation may be and still be continued.

    Read from the same setting that sizes the node's window
    (`WORKBENCH_INFERENCE_CONTEXT_TOKENS`); a head whose node uses a different
    window should set it to match.
    """
    return int(inference_context_tokens() * RESUME_BUDGET_FRACTION)


def pinned(system: str, task: str) -> str:
    """The system message with the task inside it, where truncation cannot reach.

    A model server whose window is too small does not refuse: Ollama drops the
    oldest messages until the rest fit, and it keeps the system messages while
    doing it. The first user message is the oldest thing it is allowed to drop
    — and that is where the task used to be. So the one message guaranteed to
    survive held the rules, and the one guaranteed to go first held the job:
    run 63 read the right files for nine turns and then asked whether there
    had been a user query yet.

    With the task here, a run that outgrows its window loses the oldest tool
    output instead of its instructions, which is a degradation rather than a
    different task. It does not replace a window big enough for the run — see
    `node.inference._drop_in` — or the notice when truncation happens anyway.

    Parameters
    ----------
    system : str
        The system message.
    task : str
        What the run was asked to do.

    Returns
    -------
    str
        The two together.
    """
    return f"{system}\n\n---\n\n{task}"


#: Characters per token, as a floor on how much a message *must* cost. Real
#: text runs three to five; eight is loose enough that nothing honest trips it,
#: which matters more here than catching every case.
_CHARS_PER_TOKEN_CEILING = 8
#: How far short of that floor the server's count must fall before it is
#: called truncation. Truncation drops whole messages — the one this watcher
#: caught for real was 1,200 tokens short — while the floor itself can be a few
#: tokens high on text that tokenises unusually well: a wall of pytest's dots
#: set it off at 16,754 against 16,756, with the window half empty.
_TRUNCATION_MARGIN_TOKENS = 256


def _chars(message: ChatMessage) -> int:
    return (
        len(message["content"] or "")
        + len(message.get("reasoning", ""))
        + sum(len(json.dumps(call["function"])) for call in message.get("tool_calls", []))
    )


@dataclass
class ContextWindow:
    """Notices when the model server has started dropping the conversation.

    Truncation is silent by design on the server's side, and that silence is
    what made it cost three runs before anyone looked. The server does say how
    many tokens it read, though, and within one chain of tool calls the prompt
    only ever grows — so if it grew by less than the text just added could
    possibly cost, something was dropped.

    Only compared across turns with no user message between them, and that is
    not a nicety. Templates drop earlier reasoning at every new user turn, so a
    nudge or a reply shrinks the prompt legitimately, and comparing across one
    would cry wolf at exactly the moments a person is reading the run.

    It is a floor, not a meter: a drop small enough to hide inside the slack is
    missed. What it catches is a window that is simply too small for the run,
    which is the case worth telling someone about.
    """

    last_tokens: int | None = None
    sent: int = 0
    reported: bool = False

    def check(self, messages: Sequence[ChatMessage], reply: AssistantReply) -> str | None:
        """Notice a server that is quietly dropping the start of the conversation.

        Parameters
        ----------
        messages : Sequence[ChatMessage]
            What was sent.
        reply : AssistantReply
            What came back, with its token count.

        Returns
        -------
        str | None
            What to warn about, once, or `None`.
        """
        added = messages[self.sent :]
        previous, self.last_tokens = self.last_tokens, reply.prompt_tokens
        if (
            self.reported
            or previous is None
            or reply.prompt_tokens is None
            or any(m.get("role") == "user" for m in added)
        ):
            return None
        floor = sum(_chars(m) for m in added) // _CHARS_PER_TOKEN_CEILING
        if reply.prompt_tokens >= previous + floor - _TRUNCATION_MARGIN_TOKENS:
            return None
        self.reported = True
        return (
            f"The model server read {reply.prompt_tokens} tokens of a conversation that "
            f"was at least {previous + floor}: it is dropping the oldest messages to fit "
            "its context window. The task is kept, but earlier tool output is gone. "
            "Raise WORKBENCH_INFERENCE_CONTEXT_TOKENS on the node if runs need more."
        )


def session_path(token: str) -> Path:
    """Where a session's messages are kept.

    Parameters
    ----------
    token : str
        The GitHub token.

    Returns
    -------
    Path
        The file.
    """
    return sessions_dir() / f"{token}.json"


def load_transcript(token: str | None) -> list[ChatMessage] | None:
    """An earlier run's messages, or None if there are none to be had.

    A token pointing at a file that is gone reads as "start fresh" rather than
    as an error: the alternative is a task whose every future run fails on a
    token read back from the same row, which is the trap the Claude adapter
    had to be taught to recover from.

    Parameters
    ----------
    token : str | None
        The GitHub token.

    Returns
    -------
    list[ChatMessage] | None
        The messages, or `None`.
    """
    if not token:
        return None
    path = session_path(token)
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError:
        logger.warning("No usable transcript at %s; starting fresh.", path)
        return None
    return loaded if isinstance(loaded, list) else None


def save_transcript(token: str, messages: Sequence[ChatMessage]) -> None:
    """Write the conversation so far. Called every turn, not just at the end:
    a run killed by a deploy should still be continuable.

    Parameters
    ----------
    token : str
        The GitHub token.
    messages : Sequence[ChatMessage]
        The conversation so far.
    """
    path = session_path(token)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(messages), encoding="utf-8")
    except OSError:
        logger.exception("Could not write the transcript at %s.", path)


@dataclass(frozen=True)
class Opening:
    """The conversation a run starts with, and the token it is saved under."""

    messages: list[ChatMessage]
    token: str

    #: What to tell the person when an earlier conversation was not continued.
    notice: str | None = None


def open_conversation(request: AgentRequest) -> Opening:
    """Continue the session a request names, or start a fresh one.

    Parameters
    ----------
    request : AgentRequest
        What the run asks for.

    Returns
    -------
    Opening
        The messages to start from, and the session they belong to.
    """
    messages = load_transcript(request.resume_token)
    begin = BEGIN
    notice = None
    if messages is not None and request.resume_token:
        size = estimated_tokens(messages)
        if size <= resume_budget():
            messages.append({"role": "user", "content": request.prompt})
            return Opening(messages, request.resume_token)
        notice = (
            f"The earlier conversation is about {size:,} tokens — too long to "
            "continue in this model's context window. Starting a fresh session "
            "in the same worktree."
        )
        begin = f"{BEGIN}\n\n{AFTER_A_LONG_ATTEMPT}"
    elif request.resume_token:
        notice = "The earlier conversation could not be found; starting fresh."
    return Opening(
        [
            # The task goes in the system message, not the first user turn —
            # see `pinned`. A continuation keeps the one its session began with.
            {"role": "system", "content": pinned(system_prompt(request.phase), request.prompt)},
            {"role": "user", "content": begin},
        ],
        uuid.uuid4().hex,
        notice,
    )
