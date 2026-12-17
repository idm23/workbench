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

import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ClaudeSDKError,
    CLINotFoundError,
    ResultMessage,
)

from workbench.agents.claude_sdk.credentials import BACKEND_NAME, credential_status_in
from workbench.agents.claude_sdk.events import translate
from workbench.agents.claude_sdk.options import options_for, prompt_for
from workbench.agents.claude_sdk.results import (
    is_forgotten_session,
    plan_text,
    proposed_subtasks,
    review_verdict,
    stopped_early,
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
from workbench.config.agent import bills_subscription
from workbench.config.service import claude_login_dir
from workbench.database.states import RunPhase

logger = logging.getLogger(__name__)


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
        """What a project calls this backend."""
        return BACKEND_NAME

    @property
    def billing_notice(self) -> str:
        """Which account pays is decided by `config.agent.billing_mode`, not here."""
        if bills_subscription():
            return "billing a Claude subscription"
        return "billing the metered API"

    def credential_status(self) -> CredentialStatus:
        """Ask the CLI who it would authenticate as. See the protocol's note.

        Delegates to `credential_status_in(None)` — the default login, read
        from whatever `agent_environment()` resolves `CLAUDE_CONFIG_DIR` to.
        See `named_login_credential_status` for the same question asked of a
        named login instead, which nothing above the seam may ask through a
        `Backend` — it is specific to this one.
        """
        return credential_status_in(None)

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

        Parameters
        ----------
        request : AgentRequest
            What the run asks for.

        Returns
        -------
        AgentStream
            The run's events, then its outcome.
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

        options = options_for(request)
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
            if options.resume and is_forgotten_session(exc):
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
            text, verdict = review_verdict(last_result)
        elif is_plan:
            text = plan_text(last_result)
        else:
            text = last_result.result or ""
        finished = AgentFinished(
            text=text,
            verdict=verdict,
            resume_token=last_result.session_id,
            model=model,
            total_cost_usd=last_result.total_cost_usd,
            num_turns=last_result.num_turns,
            proposed_subtasks=proposed_subtasks(last_result) if is_plan else None,
            stopped_early=stopped_early(last_result),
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
