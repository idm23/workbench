"""What a small model is told: its instructions, and the nudges when it stops short."""

from dataclasses import dataclass

from workbench.agents.tools import OUTCOME_TOOLS
from workbench.agents.toolset.outcomes import nothing_happened, uncommitted_work
from workbench.agents.toolset.records import ToolContext
from workbench.database.states import RunPhase

#: What that push says. Deliberately concrete — "continue" alone gets another
#: paragraph of intent, where naming the next physical act gets a tool call.
NUDGE = (
    "You have not changed anything yet, so the task is not done. Do not describe "
    "what you will do — do it now, with one tool call, starting from what the "
    "last result actually said."
)
#: What an execute run is told when it stops with work uncommitted.
FINISH_NUDGE = (
    "You have changes in the worktree that are not committed, and you have not "
    "called report_outcome. Check your work (run the tests if there are any), "
    "commit it with run_command, then call report_outcome."
)
#: A plan run that stops with neither a tool call nor any text has not
#: finished, it has stalled — there is nothing to call a plan. Before this
#: existed, one such turn failed the run outright, and a plan run was the only
#: phase with no nudge at all.
PLAN_NUDGE = (
    "You have not submitted a plan yet. Continue with a tool call, or call "
    "submit_plan now if you have read enough to decide."
)
#: The first user turn of a fresh session, once the task lives in the system
#: message. Something has to be there — chat templates expect a user turn —
#: and it is deliberately worth nothing, so losing it to truncation loses
#: nothing.
BEGIN = "Begin the task described in your instructions."
#: Said to a model starting fresh where an earlier attempt left off, because
#: the worktree is not fresh even though the conversation is.
AFTER_A_LONG_ATTEMPT = (
    "An earlier attempt at this task ran in this worktree, and its conversation was "
    "too long to continue. Before changing anything, run `git status` and "
    "`git log --oneline -5` to see what it left, and build on that rather than "
    "starting over."
)


def budget_note(phase: RunPhase, remaining: int) -> str | None:
    """What to tell a model about the turns it has left.

    Parameters
    ----------
    phase : RunPhase
        What the run is for.
    remaining : int
        How many turns are left.

    Returns
    -------
    str | None
        The note, or `None` for a phase with nothing to hurry.
    """
    if phase is RunPhase.PLAN:
        return (
            f"{remaining} turns remain in this planning run. Read only what you "
            "still need, then call submit_plan."
        )
    if phase is RunPhase.EXECUTE:
        return (
            f"{remaining} turns remain in this run. Make sure your work is "
            "committed and call report_outcome before they run out."
        )
    # A conversation is paced by a person, and its cap is a backstop rather
    # than a budget anyone should be working to.
    return None


#: The last turn of a plan run offers exactly one tool. A model given a single
#: option with an instruction to use it does, where "you should submit soon"
#: among eight tools is a suggestion — and a plan written from forty turns of
#: reading is worth far more than the "produced no plan" that replaced it.
FINAL_PLAN_TURN = (
    "This is the last turn of the planning run. Call submit_plan now, with the "
    "best plan you can make from what you have already read."
)
#: How Ollama words the 500 it returns for a tool call it could not parse.
UNPARSED_TOOL_CALL = "error parsing tool call"
RESEND_TOOL_CALL = (
    "Your last tool call was cut off or was not valid JSON, so it did not run. "
    "Send it again, complete, with arguments as a JSON object."
)


def system_prompt(phase: RunPhase) -> str:
    """What the model is, and how this loop expects to be talked to.

    Deliberately not where the *task* is described — that is
    `workbench.agents.prompts`, which is backend-independent. This only covers
    what a model behind a bare endpoint cannot know: that it has tools, that
    nobody is watching, and how the run ends.

    Parameters
    ----------
    phase : RunPhase
        What the run is for.

    Returns
    -------
    str
        The system message.
    """
    common = (
        "You are a software engineer working autonomously inside a git worktree. "
        "You have tools; use them. Never claim to have read, changed, or run "
        "something without actually calling the tool that does it, and never "
        "write a tool call out as text in your reply — call it.\n"
        "\n"
        "Always look before you conclude. Read the files the task names, and the "
        "ones around them, before deciding anything — including deciding that the "
        "task cannot be done. A verdict reached without reading anything is a "
        "guess, and this run has no one to correct it.\n"
        "\n"
        "Nobody is watching this session as it runs. Work in small steps, and "
        "check what you changed afterwards."
    )
    if phase is RunPhase.PLAN:
        return (
            f"{common}\n"
            "\n"
            "This is a planning run and you have read-only tools only, so there "
            "is no way to ask anything from here: decide, and say which "
            "interpretation you chose. When your investigation is done, call "
            "submit_plan exactly once with the plan in prose. That ends the run."
        )
    if phase is RunPhase.CONVERSATION:
        return (
            f"{common}\n"
            "\n"
            "This is a conversation. Answer what is asked, then stop and wait for "
            "the next message rather than inventing more work.\n"
            "\n"
            "You can start a plan or execute run on a task with start_run — the "
            "same action as the Plan/Execute buttons in the task tree. Only call "
            "it when the person you are talking with has just asked you to, for "
            "that specific task, right now. Never decide on your own to start one, "
            "and never start more than the one task they named. A run you start "
            "keeps going after this conversation does; nothing here shows what it "
            "reports, so check back by reading the task again if you are asked."
        )
    return (
        f"{common}\n"
        "\n"
        "Work in this order: read what the task refers to, make the change, check "
        "it, commit it with run_command, then call report_outcome once. Do not "
        "push and do not open a pull request — Workbench does both once you "
        "finish. After report_outcome, reply with your summary and no further "
        "tool calls: that reply ends the run and is what a reviewer reads.\n"
        "\n"
        "If you hit a fork you genuinely cannot settle, and the answer changes "
        "what gets built, call ask_user instead of guessing and stop there. Not "
        "for a detail you could choose and mention — every question costs a "
        "person their attention, and asking about everything is worse than "
        "deciding and saying so."
    )


@dataclass(frozen=True)
class Nudge:
    """One push for a model that stopped short: what it is told, and the notice of it."""

    message: str
    notice: str


def nudge_for(phase: RunPhase, context: ToolContext, *, silent: bool) -> Nudge | None:
    """The push a model needs when it stops calling tools too early.

    A reply with no tool calls is how a capable model says it is done. A small
    one says it the same way after a failed call — narrating what it intends to
    do next instead of doing it. If the worktree is untouched, nothing has been
    done, so this is not an ending; it is a stall, and one push is worth more
    than a run that reports nothing.

    Parameters
    ----------
    phase : RunPhase
        What the run is for.
    context : ToolContext
        The run the tool is called from.
    silent : bool
        Whether the reply was empty.

    Returns
    -------
    Nudge | None
        The push, or `None` if the run may end here.
    """
    # A run that has reported an outcome stopped on purpose. Asking it to carry
    # on is not a nudge, it is an argument with a decision — and after a question
    # it is worse, because the thing it is waiting for is a person, not a reminder.
    if phase is RunPhase.EXECUTE and context.used.isdisjoint(OUTCOME_TOOLS):
        if nothing_happened(context):
            return Nudge(
                NUDGE, "The model stopped without changing anything; asking it to continue"
            )
        if uncommitted_work(context):
            # The other way to stop early: the work is done, or half done, and
            # left lying in the worktree. Run 66 ended like this — edits made,
            # nothing committed, no outcome — so nothing was published and
            # nobody was told.
            return Nudge(
                FINISH_NUDGE,
                "The model stopped with uncommitted changes and no outcome; asking it to finish",
            )
    if phase is RunPhase.PLAN and silent:
        return Nudge(
            PLAN_NUDGE,
            "The model stopped with no plan and nothing to say; asking it to continue",
        )
    return None
