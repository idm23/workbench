"""What a finished session answered: a plan, a review, or that it was cut off."""

from claude_agent_sdk import ClaudeSDKError, ResultError, ResultMessage

from workbench.agents.protocol import SubtaskProposal


def is_forgotten_session(exc: ClaudeSDKError) -> bool:
    """Whether a resume was refused because the CLI has no memory of that
    session, rather than some other execution failure.

    `ResultError` carries the CLI's own error text structurally
    (`.errors`, falling back to `.result`) rather than only inside the
    formatted message a caller sees, so this reads those instead of pattern-
    matching the human-readable string — the one piece of this that is
    genuinely fragile, since it depends on wording the CLI does not promise
    to keep, but there is no typed alternative to key off.

    Parameters
    ----------
    exc : ClaudeSDKError
        What the SDK raised.

    Returns
    -------
    bool
        Whether the session is gone.
    """
    if not isinstance(exc, ResultError):
        return False
    text = " ".join(exc.errors) if exc.errors else (exc.result or "")
    return "no conversation found" in text.lower()


def stopped_early(result: ResultMessage) -> bool:
    """Whether the CLI cut the turn short itself, rather than the agent
    choosing to stop. Distinct from an outright error: this is still a
    `ResultMessage` that reached us, just not one to trust a self-reported
    "finished" against.

    Parameters
    ----------
    result : ResultMessage
        The turn's result.

    Returns
    -------
    bool
        Whether it was cut short.
    """
    reason = getattr(result, "terminal_reason", None)
    return reason is not None and reason != "completed"


def plan_text(result: ResultMessage) -> str:
    """The plan's prose, from structured output when there is any.

    `result.result` is the schema's JSON serialised as text when
    `output_format` was set — showing that to a person as "the plan" would
    be unreadable, so the `plan` field is what actually gets shown.

    Parameters
    ----------
    result : ResultMessage
        The turn's result.

    Returns
    -------
    str
        The plan.
    """
    structured = result.structured_output
    if isinstance(structured, dict) and isinstance(structured.get("plan"), str):
        return structured["plan"]
    return result.result or ""


def review_verdict(result: ResultMessage) -> tuple[str, str | None]:
    """A review's readable text and its verdict, from structured output.

    No verdict at all — a model that answered in prose instead — comes back as
    None, which the runner treats as "a person should look", never approval.

    Parameters
    ----------
    result : ResultMessage
        The turn's result.

    Returns
    -------
    tuple[str, str | None]
        The text, and the verdict if there was one.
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


def proposed_subtasks(result: ResultMessage) -> list[SubtaskProposal] | None:
    """A plan's decomposition, from the same structured output.

    Defensive about shape despite the schema: a model can still deviate, and
    this is the one place that would ever see it.

    Parameters
    ----------
    result : ResultMessage
        The turn's result.

    Returns
    -------
    list[SubtaskProposal] | None
        The subtasks, or `None` if it proposed none.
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
