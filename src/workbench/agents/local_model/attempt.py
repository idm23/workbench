"""One attempt at one phase: ask, run what the model asks for, ask again."""

from collections.abc import AsyncGenerator, Iterator
from contextlib import aclosing
from dataclasses import dataclass, field

from workbench.agents.local_model.asking import Model, TurnFailed, UnparsedCall
from workbench.agents.local_model.calling import BatchDone, Tools, run_calls
from workbench.agents.local_model.context import ContextWindow
from workbench.agents.local_model.conversation import Conversation
from workbench.agents.local_model.messages import ChatRequest
from workbench.agents.local_model.streaming import AssistantReply
from workbench.agents.local_model.tool_calls import tool_calls_from_text
from workbench.agents.local_model.wording import (
    FINAL_PLAN_TURN,
    RESEND_TOOL_CALL,
    budget_note,
    nudge_for,
)
from workbench.agents.protocol import (
    AgentEvent,
    AgentFailed,
    AgentFinished,
    AgentOutcome,
    AgentRequest,
    AgentUnavailable,
)
from workbench.agents.toolset.records import PlanSubmitted, ToolContext, ToolSchema
from workbench.database.states import RunEventKind, RunPhase

#: How many times a run that has done nothing is asked to carry on before it
#: is allowed to end. Bounded rather than absent: a model that will not act is
#: a model that will not act, and an unbounded nudge is a rate limit spent on
#: asking the same question.
MAX_NUDGES = 2
#: When a run is told how many turns it has left, as a fraction of its cap.
#:
#: Nothing told a model its budget, and a capable one does not stop reading on
#: its own. gpt-oss, given its whole task and its own reasoning back, read the
#: right files — `app.py`, `activity.py`, `lifecycle.py`, the template, the
#: route tests — and then kept going until the cap ended the run with no plan,
#: twice in a row. A person told "twenty left" wraps up; so, it turns out, does
#: the model.
BUDGET_NOTICE_FRACTION = 0.5
#: How many malformed tool calls in a row before this is not going to work.
#: Small models emit unparseable arguments; they usually recover when told,
#: and when they do not they do it forever.
MAX_CONSECUTIVE_TOOL_FAILURES = 4


def _notice(text: str) -> AgentEvent:
    return AgentEvent(RunEventKind.NOTICE, {"text": text})


@dataclass
class Attempt:
    """The turn loop. It knows neither HTTP nor the tools, only a `Model` and `Tools`.

    The turn count, not the wall clock, is what ends a run that is going
    nowhere — and the two termination cases are deliberately different. A plan
    run ends when it submits a plan; a working run ends when the model replies
    without asking for a tool, which is the natural shape of "I am done" and
    needs no cooperation from a small model beyond stopping.
    """

    request: AgentRequest
    model: Model
    #: The model asked for, then the one that answered.
    model_name: str
    tools: Tools
    #: What the run has done, read to tell a stall from an ending.
    context: ToolContext
    conversation: Conversation
    #: The most turns it may take.
    cap: int

    window: ContextWindow = field(default_factory=ContextWindow)
    turns: int = 0
    failures: int = 0
    nudges: int = 0
    started: bool = False
    answered: str | None = None
    plan: PlanSubmitted | None = None

    @property
    def phase(self) -> RunPhase:
        """What the run is for."""
        return self.request.phase

    async def run(self) -> AsyncGenerator[AgentEvent | AgentOutcome]:
        """Take turns until the model is done or the attempt is out of them.

        Yields
        ------
        AgentEvent | AgentOutcome
            The run's events, then its outcome.
        """
        # Whether the agent stopped, as opposed to running out of turns. Tracked
        # rather than inferred from `answered`: a run that stalled, was nudged,
        # and then ground on to the turn limit has an answer from the stall, and
        # inferring from that would report a run cut short as one that chose to
        # stop — exactly the distinction `stopped_early` exists to make, since
        # the runner distrusts a self-reported outcome without it.
        ended = False
        while not ended and self.turns < self.cap:
            self.turns += 1
            for event in self._reminders():
                yield event
            reply: AssistantReply | TurnFailed = AssistantReply()
            async with aclosing(self.model.ask(self._request())) as turn:
                async for item in turn:
                    if isinstance(item, AgentEvent):
                        yield item
                    else:
                        reply = item
            if isinstance(reply, TurnFailed):
                answer = self._after_failure(reply)
                yield answer
                if isinstance(answer, AgentEvent):
                    continue
                return

            for event in self._take(reply):
                yield event
            if not reply.tool_calls:
                self.answered = reply.text.strip()
                if nudged := self._nudge():
                    yield nudged
                else:
                    ended = not await self._told_more()
                continue

            for done in run_calls(
                reply.tool_calls,
                self.tools,
                self.conversation,
                turn=self.turns,
                failures=self.failures,
            ):
                if isinstance(done, BatchDone):
                    self.failures, self.plan = done.failures, done.plan
                else:
                    yield done
            self.conversation.save()
            ended = self.plan is not None
            if self.failures >= MAX_CONSECUTIVE_TOOL_FAILURES:
                yield _notice(f"{self.failures} tool calls in a row failed; giving up.")
                yield self._failed(
                    f"The model could not use its tools: {self.failures} consecutive failed calls."
                )
                return

        for conclusion in self._conclude(stopped_early=not ended):
            yield conclusion

    @property
    def _last_plan_turn(self) -> bool:
        return self.phase is RunPhase.PLAN and self.turns == self.cap and self.cap > 1

    def _reminders(self) -> Iterator[AgentEvent]:
        """What the model is told of its budget before this turn."""
        if self.turns == max(1, int(self.cap * BUDGET_NOTICE_FRACTION)) and (
            note := budget_note(self.phase, self.cap - self.turns + 1)
        ):
            self.conversation.remind(note)
            yield _notice(f"Told the model: {note}")
        if self._last_plan_turn:
            self.conversation.remind(FINAL_PLAN_TURN)
            yield _notice("Last planning turn: offering only submit_plan.")

    def _offered(self) -> list[ToolSchema]:
        if self._last_plan_turn:
            return [t for t in self.tools.schemas if t["function"]["name"] == "submit_plan"]
        return self.tools.schemas

    def _request(self) -> ChatRequest:
        return {
            "model": self.model_name,
            "messages": self.conversation.messages,
            "tools": self._offered(),
            "stream": True,
            # So the last chunk says how much the server actually read.
            "stream_options": {"include_usage": True},
        }

    def _after_failure(self, failure: TurnFailed) -> AgentEvent | AgentOutcome:
        """A notice when the turn is worth another try, else how the run ends."""
        if not self.started:
            return AgentUnavailable(failure.at_first)
        if not isinstance(failure, UnparsedCall):
            return self._failed(failure.mid_run)
        self.failures += 1
        if self.failures >= MAX_CONSECUTIVE_TOOL_FAILURES:
            return self._failed(
                "The model could not form a tool call the server could "
                f"parse: {self.failures} attempts in a row."
            )
        self.conversation.say(RESEND_TOOL_CALL)
        return _notice("The server could not parse the model's tool call; retrying.")

    def _take(self, reply: AssistantReply) -> Iterator[AgentEvent]:
        """Put a reply into the conversation, having read it for what it meant."""
        self.started = True
        self.model_name = reply.model or self.model_name
        if dropped := self.window.check(self.conversation.messages, reply):
            yield _notice(dropped)
        self.window.sent = len(self.conversation.messages)
        if not reply.tool_calls:
            # Before believing "no tool calls" means "done", check whether it
            # wrote one out as text. See `tool_calls_from_text` — this is the
            # single most common thing a small model gets wrong.
            recovered = tool_calls_from_text(reply.text, set(self.tools.names))
            if recovered:
                yield _notice(
                    f"The model wrote {len(recovered)} tool call(s) as text "
                    "rather than calling them; recovered."
                )
                reply.tool_calls = recovered
                reply.text = ""
        self.conversation.hear(reply)

    def _nudge(self) -> AgentEvent | None:
        """Push a model that stopped too early, or None if it may stop."""
        if self.nudges >= MAX_NUDGES:
            return None
        silent = not self.answered and self.plan is None and self.turns < self.cap
        nudge = nudge_for(self.phase, self.context, silent=silent)
        if nudge is None:
            return None
        self.nudges += 1
        self.conversation.say(nudge.message)
        return _notice(f"{nudge.notice} ({self.nudges}/{MAX_NUDGES}).")

    async def _told_more(self) -> bool:
        """Whether a person typed something else to go on with.

        A conversation waits for the next thing typed, which is the whole point
        of one. Nothing typed ends it, and no other phase waits.
        """
        if self.phase is not RunPhase.CONVERSATION or self.request.inputs is None:
            return False
        try:
            typed = await anext(self.request.inputs)
        except StopAsyncIteration:
            return False
        self.conversation.say(typed)
        return True

    def _failed(self, message: str) -> AgentFailed:
        return AgentFailed(
            message,
            resume_token=self.conversation.token,
            model=self.model_name,
            num_turns=self.turns,
        )

    def _conclude(self, *, stopped_early: bool) -> Iterator[AgentEvent | AgentOutcome]:
        """The run's product, once it is over."""
        if stopped_early:
            yield _notice(f"Stopped at the {self.turns}-turn limit for this phase.")
        text = self.plan.plan if self.plan else (self.answered or "")
        if self.phase is RunPhase.PLAN:
            if self.plan is None and text:
                # It planned in prose and never called the tool. The plan is
                # still worth keeping — a person reads it either way — so this
                # is a notice rather than a failure.
                yield _notice("The model wrote a plan without calling submit_plan.")
            if not text:
                yield self._failed("The planning run produced no plan.")
                return
        subtasks = self.plan.subtasks if self.plan else []
        yield AgentFinished(
            text=text,
            resume_token=self.conversation.token,
            model=self.model_name,
            num_turns=self.turns,
            proposed_subtasks=subtasks if self.phase is RunPhase.PLAN else None,
            stopped_early=stopped_early,
        )
