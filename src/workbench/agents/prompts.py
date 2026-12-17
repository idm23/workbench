"""What Workbench asks the agent to do, in each phase.

These belong to Workbench rather than to any backend. `RunPhase` is this
project's two-step workflow — plan, have a person read it, then carry it out —
and a backend that has no read-only mode of its own honours the plan phase by
being asked to, which only works if the asking is written down somewhere
backend-independent. That is here.
"""

from workbench.database.states import RunPhase


def plan_prompt(title: str, body: str | None = None) -> str:
    """The planning phase: investigate, decide, change nothing.

    Deliberately does not prescribe headings for the `plan` text itself. A
    backend running this in a real plan mode already produces a structured
    plan, and demanding a format tends to yield a filled-in template rather
    than actual thought about the task. The response's overall shape (a
    `plan` string plus a `subtasks` array) is enforced separately, by the
    backend's structured output — this only has to explain what belongs in
    each field, not how to format either one.

    The instruction not to stop and ask is load-bearing rather than stylistic:
    this runs detached, on a server, with nobody attached to the process.

    Parameters
    ----------
    title : str
        The task's title.
    body : str | None, default None
        The task's description.

    Returns
    -------
    str
        The prompt.
    """
    parts = [
        "You are working in a git worktree of this project, on a branch created "
        "for this task alone.",
        "",
        f"# Task: {title}",
    ]
    if body:
        parts += ["", body]
    parts += [
        "",
        "Investigate the codebase and produce a plan for this task. Do not make "
        "any changes yet — this is the planning phase, and a person will review "
        "your plan before anything is carried out.",
        "",
        "If the task is ambiguous, state the interpretation you are planning "
        "against rather than stopping to ask. Planning runs read-only and can "
        "call nothing, so there is no way to ask from here — an execute run "
        "can, and a plan that names the fork clearly is what lets it.",
        "",
        "If this task is genuinely better carried out as several separate "
        "pieces, list them as subtasks rather than one large plan — but do not "
        "decompose a task that does not need it; most tasks are one piece. "
        "Each subtask needs a title and a body detailed enough for whoever "
        "works it next to act on without re-reading this investigation, and "
        "your own judgement on whether it is fully specified enough to carry "
        "out directly (mark it as such) or still needs its own planning pass "
        "first (leave it for one). If no decomposition is warranted, leave the "
        "subtasks empty and let your plan stand on its own.",
    ]
    return "\n".join(parts)


def execute_prompt(title: str, body: str | None = None, context: str | None = None) -> str:
    """The execute phase: carry out the plan.

    Usually this resumes the planning conversation, and stays short for
    exactly the reason it always has — the agent already has the task, the
    codebase, and its own plan in context, and repeating them would invite it
    to re-derive what it already worked out. But a subtask a plan judged
    already fully specified starts execute cold, with no plan run behind it
    to resume, which is why `body` is included when there is one: for a
    resumed run it is a harmless, brief restatement of the original ask; for
    a cold start it is the only specification the agent has.

    It commits but does not push. Workbench pushes and opens the pull request
    itself, so that a run which fails midway leaves its work on a branch rather
    than a half-formed pull request, and so that manual and agent work produce
    the identical artifact.

    Parameters
    ----------
    title : str
        The task's title.
    body : str | None, default None
        The task's description.
    context : str | None, default None
        What else the agent needs, such as the approved plan or what a review asked for.

    Returns
    -------
    str
        The prompt.
    """
    parts = [f"Carry out this task now: {title!r}."]
    if body:
        parts += ["", body]
    if context:
        # What this run cannot get from a resumed session: the plan another
        # agent wrote and a person approved, or what a review asked for. See
        # `runs.preparing.prepare`.
        parts += ["", context]
    parts += [
        "",
        "Commit your work in logical commits as you go, with clear commit "
        "messages. Do not push, and do not open a pull request — Workbench does "
        "both once you finish.",
        "",
        "When you are done, reply with a summary of what you changed and why, "
        "written for someone reviewing the pull request for "
        f"{title!r} without having watched you work. Mention anything you left "
        "undone or were unsure about.",
        "",
        # The obligation, not the mechanism. How a backend reports an outcome
        # is the backend's business — a skill for one, a tool for another —
        # and naming one of them here would put a vendor's vocabulary in the
        # module that exists precisely to have none. Each backend appends its
        # own sentence saying how.
        "Report whether this task finished, failed, or needs re-planning "
        "before you stop — an unreported run is never assumed to have "
        "succeeded.",
        "",
        # Stated as a bound rather than an invitation. The failure being
        # designed against is not silence, it is an agent that asks about
        # everything, which costs a person their attention every time and is
        # worse than one that decides and says so.
        "If you hit a fork you genuinely cannot settle — one where the answer "
        "changes what gets built — ask instead of guessing, and stop there. A "
        "detail you could pick yourself and mention in your summary is not one "
        "of those.",
    ]
    return "\n".join(parts)


def continuation_prompt(title: str) -> str:
    """Reopening a finished run, because a person chose to ask something.

    The session is resumed, so the agent already has the task, the codebase
    and everything it did — restating any of that would only invite it to
    re-derive what it already worked out.

    What it does need is the one thing the transcript cannot tell it: that
    the work is over and this is a conversation, not a second attempt. Left
    out, a resumed agent reads a new prompt as a new instruction and starts
    working again, which is the opposite of what the button offered.

    Parameters
    ----------
    title : str
        The task's title.

    Returns
    -------
    str
        The prompt.
    """
    return (
        f"That run is finished and this is a follow-up conversation about it, "
        f"not a new attempt at {title!r}.\n"
        "\n"
        "Someone has opened this deliberately to ask you something. Say briefly "
        "that you are here and what you last did, then wait — do not redo, "
        "extend, or 'improve' the work unless you are actually asked to.\n"
        "\n"
        "This conversation stays open for a while: reply to each message and "
        "then wait for the next one rather than assuming you are finished."
    )


def seeded_continuation_prompt(title: str, message: str) -> str:
    """Reopening a finished run with something specific to say.

    Same framing as `continuation_prompt` — the session is resumed, the work
    is over, and this is a follow-up conversation rather than a second
    attempt at `title` — but skips the empty "say you're here" round trip
    `continuation_prompt` asks for when nobody had anything particular in
    mind. Here someone did, and the whole point of seeding it was for the
    agent to see it as the first line of this conversation rather than a
    second message it has to wait for.

    Parameters
    ----------
    title : str
        The task's title.
    message : str
        What the person typed.

    Returns
    -------
    str
        The prompt.
    """
    return (
        f"That run is finished and this is a follow-up conversation about it, "
        f"not a new attempt at {title!r}.\n"
        "\n"
        f"{message}\n"
        "\n"
        "This conversation stays open for a while: reply to each message and "
        "then wait for the next one rather than assuming you are finished."
    )


#: Ask the agent to decompose the task the way a plan run's structured output
#: would have, using the same skill a project conversation already relies on
#: to touch the task list through the API rather than only describing it.
SPLIT_SHORTCUT = (
    "Split this task into subtasks using the workbench-tasks skill, the way "
    "a plan run's structured output would have, and briefly explain the "
    "breakdown you chose."
)

#: Ask the agent to look at CI on the branch it already committed to, and fix
#: whatever it finds failing rather than only reporting it.
CHECK_CI_SHORTCUT = (
    "Check whether CI is passing on this task's branch and pull request. If "
    "anything is failing, look into why and fix it."
)


#: What goes in front of an approved plan when it is handed to a different
#: agent to carry out. That agent cannot resume the planner's session, so the
#: plan has to travel in the prompt.
APPROVED_PLAN_HEADER = (
    "A plan for this task was written by another agent and approved by a person. "
    "Follow it; where the code disagrees with it, trust the code and say so in your "
    "summary."
)

#: What goes in front of a review's findings when work is sent back.
REVIEW_FEEDBACK_HEADER = (
    "Your earlier work on this task was reviewed, and the reviewer asked for changes. "
    "The work so far is committed on this branch — check `git log` — so address "
    "these points on top of it rather than starting over:"
)

#: Longest diff a review prompt carries. Past this the reviewer is told what was
#: cut and reads the rest itself.
MAX_REVIEW_DIFF_CHARS = 60_000


def review_prompt(title: str, body: str | None, diff: str, summary: str | None = None) -> str:
    """The review phase: judge finished work against its task, change nothing.

    The diff is in the prompt rather than left to the reviewer to produce, so
    that every reviewer starts from the same, complete picture of the change,
    whatever its tools. (Claude's plan mode can still run commands — the first
    live reviews ran `git log`, `ruff` and the test suite to check their
    claims — it cannot edit, which is the part that matters.)

    The checklist is not generic. Each item is a mistake that reached a pull
    request here while the only reviewer was a person: a call site the task
    named as the important one, left out; an existing test's assertion deleted
    by an edit that added new tests; tests reported as passing that had never
    run.

    Parameters
    ----------
    title : str
        The task's title.
    body : str | None
        The task's description.
    diff : str
        The change to judge.
    summary : str | None, default None
        What the agent that made it said it did.

    Returns
    -------
    str
        The prompt.
    """
    if len(diff) > MAX_REVIEW_DIFF_CHARS:
        cut = len(diff) - MAX_REVIEW_DIFF_CHARS
        diff = (
            f"{diff[:MAX_REVIEW_DIFF_CHARS]}\n… {cut} more characters of diff not shown; "
            "read the changed files directly."
        )
    parts = [
        "You are reviewing work another agent did on this branch, before it is "
        "published as a pull request. Change nothing: read, judge, and report.",
        "",
        f"# Task: {title}",
    ]
    if body:
        parts += ["", body]
    if summary:
        parts += ["", "## What the agent says it did", "", summary]
    parts += [
        "",
        "## The change, as a diff against the branch it will merge into",
        "",
        "```diff",
        diff or "(no changes)",
        "```",
        "",
        "Read the files around the change as well as the diff. Check in particular:",
        "- Does it do everything the task asks, including any part the task singles "
        "out as important? List anything missing.",
        "- Did it remove or weaken anything it should not have — an existing test's "
        "assertion, a column, a call site? Deleted lines in the diff deserve a look.",
        "- Do the tests actually exercise the change, and would they fail without it?",
        "- Is anything claimed in the agent's summary not borne out by the diff?",
        "",
        "Approve only if the change is correct and complete enough to merge as it is. "
        "Otherwise ask for changes, and make each finding specific enough to act on: "
        "the file, what is wrong, and what it should be instead.",
        "",
        "Give your verdict once, with the summary and all findings in the same answer. "
        "Write the findings as one markdown list — a line per finding starting with `- ` "
        "— not as separate values.",
    ]
    return "\n".join(parts)


def prompt_for(phase: RunPhase, title: str, body: str | None = None) -> str:
    """The prompt for a task phase, so callers switch on the enum in one
    place. `CONVERSATION` is not a task phase — see `conversation_prompt`.

    Parameters
    ----------
    phase : RunPhase
        What the run is for.
    title : str
        The task's title.
    body : str | None, default None
        The task's description.

    Returns
    -------
    str
        The prompt.
    """
    if phase is RunPhase.PLAN:
        return plan_prompt(title, body)
    return execute_prompt(title, body)


def conversation_prompt(owner: str, repo: str) -> str:
    """The conversation phase: an open-ended chat about one project.

    Short, like execute — the mechanics of actually touching the task list
    belong to the `workbench-tasks` skill, not here. This only sets the
    scene: which project, and that managing tasks is something to actually
    do through the API when asked, not just describe.

    The one explicit bound worth stating here, rather than leaving it to the
    `workbench-runs` skill's own description alone, is the same shape as the
    one `execute_prompt` states about asking: a capability that costs
    something real (a concurrency slot, maybe a pull request) needs the
    bound said twice, once where the model reads what it is doing and once
    in the tool it reaches for.

    Parameters
    ----------
    owner : str
        The GitHub owner.
    repo : str
        The GitHub repository's name.

    Returns
    -------
    str
        The prompt.
    """
    return (
        f"You are Workbench's assistant for the project {owner}/{repo}, "
        "talking directly with the person who owns it rather than working "
        "one task in isolation.\n"
        "\n"
        "Chat naturally. When asked to look at, add, change, or clean up "
        "items on the project's task list, use the workbench-tasks skill to "
        "actually do it through the API rather than only describing what "
        "should happen. When asked to plan or execute a specific task, use "
        "the workbench-runs skill to actually start that run — but only when "
        "asked, for the task named, and never as your own decision to work "
        "through several tasks unattended.\n"
        "\n"
        "This conversation runs for a while — reply to each message and "
        "then wait for the next one rather than assuming you are finished."
    )


def seeded_conversation_prompt(owner: str, repo: str, message: str) -> str:
    """`conversation_prompt`, opening with what the person just typed.

    The chat beside the task tree starts a session only when someone sends
    something, so there is always a first message. Handing it over as the
    opening skips the "say you're here" round trip, which bills a reply
    nobody asked for.

    Parameters
    ----------
    owner : str
        The GitHub owner.
    repo : str
        The GitHub repository's name.
    message : str
        What the person typed.

    Returns
    -------
    str
        The prompt.
    """
    return f"{conversation_prompt(owner, repo)}\n\nThey wrote:\n\n{message}"
