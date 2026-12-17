"""The local backend: an agent loop over an OpenAI-compatible endpoint.

The second backend, and the first evidence that the seam CLAUDE.md describes
actually holds. It imports no vendor SDK at all — `/chat/completions` is spoken
identically by Ollama, `llama-server` and vLLM, so the choice between them is a
URL rather than a code path, and `tests/test_seam.py` constrains this file
exactly as it constrains everything above it rather than exempting it.

What is different here is that there is no agent on the other end, only a
model. Workbench supplies the tools (`workbench.agents.tools`), drives the
turn loop, decides when the run is over, and keeps the transcript. Three
consequences worth knowing before reading on:

- **The plan phase is read-only by construction**, because the tools that
  write are not in the list sent for it.
- **The transcript is ours**, written under `data/sessions/` and named by an
  opaque token. A local endpoint keeps no session, so this backend has to —
  which incidentally means deleting a worktree does not orphan a conversation
  the way a directory-scoped session would.
- **Nothing here bills anything.** `total_cost_usd` stays null: the run spends
  a GPU, and inventing a dollar figure for it would put a number in a column
  that is read as money.
"""

import httpx

from workbench.agents.local_model.context import ContextWindow, open_conversation, save_transcript
from workbench.agents.local_model.messages import ChatRequest, tell
from workbench.agents.local_model.server import BACKEND_NAME, http_client, server_status
from workbench.agents.local_model.streaming import AssistantReply, stream_turn
from workbench.agents.local_model.tool_calls import head_of, tool_arguments, tool_calls_from_text
from workbench.agents.local_model.wording import (
    FINAL_PLAN_TURN,
    RESEND_TOOL_CALL,
    UNPARSED_TOOL_CALL,
    budget_note,
    nudge_for,
)
from workbench.agents.protocol import (
    AgentEvent,
    AgentFailed,
    AgentFinished,
    AgentRequest,
    AgentStream,
    AgentUnavailable,
    CredentialStatus,
)
from workbench.agents.tools import dispatch, tool_names_for, tools_for
from workbench.agents.toolset.records import PlanSubmitted, ToolContext, ToolResult
from workbench.config.inference import inference_base_url, local_model
from workbench.config.service import port
from workbench.database.states import RunEventKind, RunPhase

#: Turn caps, lower than the Claude adapter's for a reason that is not
#: caution: a turn on an 8 GB card can take a minute, so a limit of 200 is not
#: a limit at all — the run's hour-long systemd timeout would arrive first and
#: kill it with nothing recorded. These are chosen to be reached *before* that.
MAX_TURNS_PLAN = 40
MAX_TURNS_EXECUTE = 120
MAX_TURNS_CONVERSATION = 300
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


def max_turns(phase: RunPhase) -> int:
    """How many turns a run may take.

    Parameters
    ----------
    phase : RunPhase
        What the run is for.

    Returns
    -------
    int
        The number of turns.
    """
    if phase is RunPhase.PLAN:
        return MAX_TURNS_PLAN
    if phase is RunPhase.CONVERSATION:
        return MAX_TURNS_CONVERSATION
    return MAX_TURNS_EXECUTE


class LocalBackend:
    """Drives a model served on this machine or this network.

    Holds no state between runs, like the Claude adapter: continuity is the
    transcript named by the resume token, not this object.
    """

    @property
    def wants_endpoint(self) -> bool:
        """The whole point of this backend: it talks to whatever OpenAI-compatible
        server the runner picked, which may be another machine entirely."""
        return True

    @property
    def name(self) -> str:
        """What a project calls this backend."""
        return BACKEND_NAME

    @property
    def billing_notice(self) -> str:
        """A run spends a GPU and a wall clock, which is the point of having it."""
        return "spending a GPU and a wall clock, billing nothing"

    def credential_status(self) -> CredentialStatus:
        """Whether a run started now would reach a model, and which one.

        The same question the Claude adapter answers about a login, asked in
        local terms — there is no credential, so what matters is whether
        anything is listening and whether it has the model loaded. Both
        failures are ordinary and both are reported rather than raised.
        """
        return server_status()

    async def run(self, request: AgentRequest) -> AgentStream:
        """Drive the loop: ask, run what it asks for, ask again.

        The turn count, not the wall clock, is what ends a run that is going
        nowhere — and the two termination cases are deliberately different. A
        plan run ends when it submits a plan; a working run ends when the
        model replies without asking for a tool, which is the natural shape of
        "I am done" and needs no cooperation from a small model beyond
        stopping.

        Parameters
        ----------
        request : AgentRequest
            What the run asks for.

        Returns
        -------
        AgentStream
            The run's events, then its outcome.
        """
        phase = request.phase
        if phase is RunPhase.REVIEW:
            # Not offered as a reviewer (see `registry.can_review`); refused here
            # too, so a review that reaches this backend anyway fails with a
            # reason rather than running as a plan with no way to deliver.
            yield AgentUnavailable(
                "The local backend does not review work. Choose a reviewer that can, "
                "such as claude, in the project's Agent panel."
            )
            return
        model = request.model or local_model()
        # What the runner picked, else this machine's own configuration. The
        # fallback is what keeps a single-machine install working with no nodes
        # registered at all.
        base_url = request.endpoint or inference_base_url()
        context = ToolContext(
            worktree=request.worktree,
            api_base=f"http://127.0.0.1:{port()}",
            run_id=request.run_id,
            task_id=request.task_id,
            project_id=request.project_id,
            head_at_start=head_of(request.worktree),
        )

        opening = open_conversation(request)
        messages, token = opening.messages, opening.token
        if opening.notice:
            yield AgentEvent(RunEventKind.NOTICE, {"text": opening.notice})

        tools = tools_for(phase)
        turns = 0
        answered: str | None = None
        plan: PlanSubmitted | None = None
        failures = 0
        started = False
        nudges = 0
        #: Whether the loop ended because the agent stopped, as opposed to
        #: because it ran out of turns. Tracked rather than inferred: a run
        #: that stalled, was nudged, and then ground on to the turn limit has
        #: an `answered` from the stall, and inferring from that would report
        #: a run cut short as one that chose to stop — which is exactly the
        #: distinction `stopped_early` exists to make, since the runner
        #: distrusts a self-reported outcome without it.
        ended_cleanly = False
        window = ContextWindow()

        async with http_client(base_url) as client:
            cap = max_turns(phase)
            notice_at = max(1, int(cap * BUDGET_NOTICE_FRACTION))
            while turns < cap:
                turns += 1
                offered = tools
                if turns == notice_at and (note := budget_note(phase, cap - turns + 1)):
                    tell(messages, note)
                    yield AgentEvent(RunEventKind.NOTICE, {"text": f"Told the model: {note}"})
                if phase is RunPhase.PLAN and turns == cap and cap > 1:
                    tell(messages, FINAL_PLAN_TURN)
                    offered = [t for t in tools if t["function"]["name"] == "submit_plan"]
                    yield AgentEvent(
                        RunEventKind.NOTICE,
                        {"text": "Last planning turn: offering only submit_plan."},
                    )
                payload: ChatRequest = {
                    "model": model,
                    "messages": messages,
                    "tools": offered,
                    "stream": True,
                    # So the last chunk says how much the server actually read.
                    "stream_options": {"include_usage": True},
                }

                reply = AssistantReply()
                try:
                    async for item in stream_turn(client, payload):
                        if isinstance(item, AgentEvent):
                            yield item
                        else:
                            reply = item
                except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                    if not started:
                        # Nothing was attempted: there is no summary to write,
                        # no diff to take, and nothing to record but the fact
                        # that no model answered.
                        yield AgentUnavailable(f"No model server answered at {base_url}: {exc}")
                        return
                    yield AgentFailed(
                        f"The model server stopped answering: {exc}",
                        resume_token=token,
                        model=model,
                        num_turns=turns,
                    )
                    return
                except httpx.HTTPStatusError as exc:
                    # A tool call the *server* could not parse, reported as its
                    # own 500. Ollama does this when a model's call is cut off
                    # or malformed — seen when a 4k window ran out mid-call —
                    # and it is the same mistake as arguments that will not
                    # parse here, so it gets the same treatment: say so, count
                    # it, try again, rather than ending a run over one turn.
                    if started and UNPARSED_TOOL_CALL in str(exc):
                        failures += 1
                        if failures >= MAX_CONSECUTIVE_TOOL_FAILURES:
                            yield AgentFailed(
                                "The model could not form a tool call the server could "
                                f"parse: {failures} attempts in a row.",
                                resume_token=token,
                                model=model,
                                num_turns=turns,
                            )
                            return
                        yield AgentEvent(
                            RunEventKind.NOTICE,
                            {"text": "The server could not parse the model's tool call; retrying."},
                        )
                        messages.append({"role": "user", "content": RESEND_TOOL_CALL})
                        save_transcript(token, messages)
                        continue
                    if not started:
                        yield AgentUnavailable(f"The model server refused the request: {exc}")
                        return
                    yield AgentFailed(
                        f"The model server failed mid-run: {exc}",
                        resume_token=token,
                        model=model,
                        num_turns=turns,
                    )
                    return
                except httpx.HTTPError as exc:
                    if not started:
                        yield AgentUnavailable(f"The model server refused the request: {exc}")
                        return
                    yield AgentFailed(
                        f"The model server failed mid-run: {exc}",
                        resume_token=token,
                        model=model,
                        num_turns=turns,
                    )
                    return

                started = True
                model = reply.model or model
                if dropped := window.check(messages, reply):
                    yield AgentEvent(RunEventKind.NOTICE, {"text": dropped})
                window.sent = len(messages)

                if not reply.tool_calls:
                    # Before believing "no tool calls" means "done", check
                    # whether it wrote one out as text. See
                    # `tool_calls_from_text` — this is the single most common
                    # thing a small model gets wrong.
                    recovered = tool_calls_from_text(reply.text, set(tool_names_for(phase)))
                    if recovered:
                        yield AgentEvent(
                            RunEventKind.NOTICE,
                            {
                                "text": (
                                    f"The model wrote {len(recovered)} tool call(s) as text "
                                    "rather than calling them; recovered."
                                )
                            },
                        )
                        reply.tool_calls = recovered
                        reply.text = ""

                messages.append(reply.as_message())
                save_transcript(token, messages)

                if not reply.tool_calls:
                    answered = reply.text.strip()
                    nudge = None
                    if nudges < MAX_NUDGES:
                        nudge = nudge_for(
                            phase,
                            context,
                            silent=not answered and plan is None and turns < cap,
                        )
                    if nudge is not None:
                        nudges += 1
                        yield AgentEvent(
                            RunEventKind.NOTICE,
                            {"text": f"{nudge.notice} ({nudges}/{MAX_NUDGES})."},
                        )
                        messages.append({"role": "user", "content": nudge.message})
                        save_transcript(token, messages)
                        continue
                    if phase is not RunPhase.CONVERSATION:
                        ended_cleanly = True
                        break
                    # A conversation waits for the next thing typed, which is
                    # the whole point of one. Nothing typed ends it.
                    if request.inputs is None:
                        ended_cleanly = True
                        break
                    try:
                        typed = await anext(request.inputs)
                    except StopAsyncIteration:
                        ended_cleanly = True
                        break
                    messages.append({"role": "user", "content": typed})
                    save_transcript(token, messages)
                    continue

                # A small model composes whole scripts: read, edit, commit,
                # report, all in one message, before any of them has run. The
                # second real run did exactly that, and its edit was authored
                # against a file it had not read yet. So the batch stops at the
                # first failure — every call after one is reasoning from a
                # result that never happened.
                batch_failed = False
                for call in reply.tool_calls:
                    name = call["function"]["name"]
                    call_id_early = call.get("id") or f"call_{turns}"
                    if batch_failed:
                        skipped = (
                            f"Not run: {name} was queued behind a call that failed. "
                            "Look at that result and decide again."
                        )
                        yield AgentEvent(
                            RunEventKind.TOOL_RESULT,
                            {"id": call_id_early, "text": skipped, "is_error": True},
                        )
                        # Still answered, because a tool call with no matching
                        # result is a malformed conversation to a strict server.
                        messages.append(
                            {"role": "tool", "tool_call_id": call_id_early, "content": skipped}
                        )
                        continue
                    arguments = tool_arguments(call)
                    call_id = call.get("id") or f"call_{turns}"

                    # Logged even when the arguments are unusable: a run that
                    # went nowhere because the model kept sending broken JSON
                    # should show what it kept sending.
                    yield AgentEvent(
                        RunEventKind.TOOL_USE,
                        {
                            "id": call_id,
                            "name": name,
                            "input": (
                                arguments if isinstance(arguments, dict) else {"raw": arguments}
                            ),
                        },
                    )
                    outcome: PlanSubmitted | ToolResult
                    if isinstance(arguments, str):
                        failures += 1
                        outcome = ToolResult(
                            "Those arguments were not valid JSON. Send the tool call "
                            "again with a JSON object matching the schema.",
                            is_error=True,
                        )
                    else:
                        outcome = dispatch(phase, name, arguments, context)
                        failed = isinstance(outcome, ToolResult) and outcome.is_error
                        failures = failures + 1 if failed else 0

                    if isinstance(outcome, PlanSubmitted):
                        plan = outcome
                        yield AgentEvent(
                            RunEventKind.TOOL_RESULT,
                            {"id": call_id, "text": "Plan submitted.", "is_error": False},
                        )
                        break

                    yield AgentEvent(
                        RunEventKind.TOOL_RESULT,
                        {"id": call_id, "text": outcome.text, "is_error": outcome.is_error},
                    )
                    messages.append(
                        {"role": "tool", "tool_call_id": call_id, "content": outcome.text}
                    )
                    batch_failed = outcome.is_error

                save_transcript(token, messages)
                if plan is not None:
                    ended_cleanly = True
                    break
                if failures >= MAX_CONSECUTIVE_TOOL_FAILURES:
                    yield AgentEvent(
                        RunEventKind.NOTICE,
                        {"text": f"{failures} tool calls in a row failed; giving up."},
                    )
                    yield AgentFailed(
                        f"The model could not use its tools: {failures} consecutive failed calls.",
                        resume_token=token,
                        model=model,
                        num_turns=turns,
                    )
                    return

        stopped_early = not ended_cleanly
        if stopped_early:
            yield AgentEvent(
                RunEventKind.NOTICE,
                {"text": f"Stopped at the {turns}-turn limit for this phase."},
            )

        if phase is RunPhase.PLAN:
            text = plan.plan if plan else (answered or "")
            if plan is None and text:
                # It planned in prose and never called the tool. The plan is
                # still worth keeping — a person reads it either way — so this
                # is a notice rather than a failure.
                yield AgentEvent(
                    RunEventKind.NOTICE,
                    {"text": "The model wrote a plan without calling submit_plan."},
                )
            if not text:
                yield AgentFailed(
                    "The planning run produced no plan.",
                    resume_token=token,
                    model=model,
                    num_turns=turns,
                )
                return
            yield AgentFinished(
                text=text,
                resume_token=token,
                model=model,
                num_turns=turns,
                proposed_subtasks=plan.subtasks if plan else [],
                stopped_early=stopped_early,
            )
            return

        yield AgentFinished(
            text=answered or "",
            resume_token=token,
            model=model,
            num_turns=turns,
            stopped_early=stopped_early,
        )
