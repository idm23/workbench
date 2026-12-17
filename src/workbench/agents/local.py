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

from contextlib import aclosing

from workbench.agents.local_model.asking import ServedModel
from workbench.agents.local_model.attempt import Attempt
from workbench.agents.local_model.calling import PhaseTools
from workbench.agents.local_model.context import open_conversation
from workbench.agents.local_model.conversation import Conversation
from workbench.agents.local_model.server import BACKEND_NAME, http_client, server_status
from workbench.agents.local_model.tool_calls import head_of
from workbench.agents.protocol import (
    AgentEvent,
    AgentRequest,
    AgentStream,
    AgentUnavailable,
    CredentialStatus,
)
from workbench.agents.toolset.records import ToolContext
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
        """Set up the conversation, the tools and the model, and let them talk.

        See `local_model.attempt` for the loop itself.

        Parameters
        ----------
        request : AgentRequest
            What the run asks for.

        Yields
        ------
        AgentEvent | AgentOutcome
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
        if opening.notice:
            yield AgentEvent(RunEventKind.NOTICE, {"text": opening.notice})

        async with http_client(base_url) as client:
            attempt = Attempt(
                request=request,
                model=ServedModel(client, base_url),
                model_name=model,
                tools=PhaseTools(phase, context),
                context=context,
                conversation=Conversation(opening.messages, opening.token),
                cap=max_turns(phase),
            )
            async with aclosing(attempt.run()) as events:
                async for item in events:
                    yield item
