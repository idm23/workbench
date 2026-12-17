"""The states a task and a run can be in, as the database spells them."""

from enum import StrEnum

# StrEnum rather than bare strings or a Literal alias. Members compare equal to
# their own values, so `run.status == "running"` still works and templates
# render them unchanged — but there is now one place the states are spelled,
# and a typo is a type error instead of a condition that silently never fires.
#
# The `Enum(..., native_enum=False)` column below stores the value, not the
# member name, so the database holds the same lowercase strings either way.


class TaskStatus(StrEnum):
    OPEN = "open"
    ACTIVE = "active"
    BLOCKED = "blocked"
    DONE = "done"
    CANCELLED = "cancelled"


class RunPhase(StrEnum):
    """Workbench's own vocabulary for what kind of attempt a run is, not a
    property of any backend.

    A backend with no read-only mode of its own can honour the plan phase by
    instruction rather than enforcement; the phases are what Workbench asks
    for, and adapting to them is the adapter's job.
    """

    PLAN = "plan"
    EXECUTE = "execute"
    #: Belongs to a project directly, not a task — see `Run.project_id`.
    #: Open-ended rather than a two-step attempt at one piece of work, which
    #: is why it gets its own turn limit and its own prompt rather than
    #: fitting into the plan/execute split.
    CONVERSATION = "conversation"
    #: A read-only look at finished work, before anything is published: the
    #: diff against the task, and a verdict. Its own phase rather than a kind
    #: of plan because what it produces is a judgement on work that exists,
    #: not a proposal for work that does not.
    REVIEW = "review"


class RunEventKind(StrEnum):
    """The vocabulary a run's output is recorded in.

    Deliberately Workbench's own rather than whatever an SDK happens to emit.
    A backend adapter translates into these, so the event log, the SSE stream,
    and the templates keep working when the backend behind them changes, and a
    run recorded a year ago stays readable after a switch.

    Anything a backend emits with no equivalent here belongs in NOTICE rather
    than in a new member — the set only grows when the *reader* needs the
    distinction.
    """

    #: Prose from the agent, meant to be read.
    TEXT = "text"
    #: Reasoning, where the backend exposes it separately from prose.
    THINKING = "thinking"
    #: The agent invoked a tool.
    TOOL_USE = "tool_use"
    #: What that tool returned.
    TOOL_RESULT = "tool_result"
    #: A lifecycle change Workbench itself recorded, not the backend.
    STATUS = "status"
    #: Anything else worth showing: backend chatter, warnings, progress.
    NOTICE = "notice"
    #: A message a person typed into a run while it was still going. Its own
    #: kind rather than folded into NOTICE: a reader needs to tell what the
    #: person said apart from what the agent or the backend said.
    INPUT = "input"


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    # Earns its keep: a plan run stops here and waits for a person, which is
    # the whole point of the plan/execute split.
    AWAITING_REVIEW = "awaiting_review"
    # The agent asked something and stopped. Distinct from `awaiting_review`,
    # which means a plan is ready to read: both wait on a person, but one
    # wants a decision about work already done and the other wants an answer
    # before any is. They also offer different buttons, which is the practical
    # reason they cannot share a status.
    #
    # Deliberately not terminal and deliberately not active: nothing further
    # happens without a person, and it holds no concurrency slot while it
    # waits — a run blocked on a question that kept a slot would be the
    # five-minute input window all over again.
    AWAITING_ANSWER = "awaiting_answer"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        """Nothing further will happen to a run in this state.

        `awaiting_review` is deliberately not terminal — the run is paused,
        and approving it starts the next phase.
        """
        return self in _TERMINAL_RUN_STATUSES

    @property
    def is_continuable(self) -> bool:
        """Whether this run's session can be reopened to talk to.

        Deliberately wider than `is_terminal`, and the difference is the whole
        point of the Discuss button: a plan `awaiting_review` is exactly the
        run someone wants to argue with, and it is paused rather than
        finished. Asking `is_terminal` here — which is what the code did until
        a page offered the button and the call refused it — turns the most
        useful case into "that run has not finished yet".
        """
        return self in _CONTINUABLE_RUN_STATUSES

    @property
    def is_active(self) -> bool:
        """The run occupies a slot against the concurrency limit."""
        return self in _ACTIVE_RUN_STATUSES


_TERMINAL_RUN_STATUSES = frozenset({RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED})
_ACTIVE_RUN_STATUSES = frozenset({RunStatus.QUEUED, RunStatus.RUNNING})
#: Runs whose session can be reopened as a conversation. Terminal ones, plus
#: `awaiting_review` — which is the case a person most wants: a plan they have
#: read and disagree with, where the alternative to arguing is approving
#: something they did not want.
_CONTINUABLE_RUN_STATUSES = _TERMINAL_RUN_STATUSES | {
    RunStatus.AWAITING_REVIEW,
    RunStatus.AWAITING_ANSWER,
}


class RunOutcome(StrEnum):
    """What the agent itself reported through the live outcome API.

    Distinct from `RunStatus`: a backend process can exit cleanly
    (`AgentFinished`) while the agent reports that the task actually needs
    re-planning or failed outright, and `record()` maps the two together
    rather than treating "the process didn't crash" as "it succeeded".
    """

    FINISHED = "finished"
    FAILED = "failed"
    NEEDS_REPLANNING = "needs_replanning"
    # The agent hit a fork it could not settle and asked rather than guessed.
    # The question itself is `outcome_detail`, which is where the agent's own
    # words about an outcome already go.
    NEEDS_ANSWER = "needs_answer"


def stored_values(enum_type: type[StrEnum]) -> list[str]:
    """Persist enum *values*, not member names.

    SQLAlchemy's Enum stores `RUNNING` by default. Storing `running` keeps the
    column readable in a SQLite browser and means the rendered HTML, the CSS
    class names, and the database all agree.

    Parameters
    ----------
    enum_type : type[StrEnum]
        The enum.

    Returns
    -------
    list[str]
        The values to store.
    """
    return [member.value for member in enum_type]
