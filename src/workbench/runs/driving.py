"""Driving the agent: its events into the log, a person's messages into the session."""

import asyncio
import signal
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace

from sqlalchemy.orm import Session

from workbench.agents.protocol import AgentEvent, AgentFailed, AgentOutcome
from workbench.config.runs import input_idle_seconds
from workbench.database.states import RunPhase
from workbench.runs.preparing import Prepared
from workbench.runs.store import append_event, fetch_new_inputs

#: How often to check for something typed into the run, matching the cadence
#: `stream.py` already polls `run_events` at for the browser's own tailing.
INPUT_POLL_SECONDS = 1.0


@dataclass(frozen=True)
class Interrupted:
    """The process was signalled before the agent finished.

    A deploy restarting the service is the ordinary cause, which is why this is
    an expected ending rather than a crash. Whatever the agent committed is
    still on the branch.
    """

    signal_name: str


type Ending = AgentOutcome | Interrupted


@dataclass
class _Activity:
    """The last moment anything happened on this run — agent output or
    typed input — as a plain monotonic timestamp shared between the event
    loop and the input watcher below."""

    last: float = field(default_factory=time.monotonic)

    def touch(self) -> None:
        self.last = time.monotonic()


async def _watch_for_input(
    db: Session, run_id: int, activity: _Activity, idle_seconds: float
) -> AsyncIterator[str]:
    """Everything typed into this run, as it arrives, until it goes quiet.

    Polls `run_inputs` the same way `stream.py` polls `run_events` for the
    browser — this process and whatever handles the `POST /runs/{id}/message`
    route are different processes, so there is nothing to await but the
    table. Stops (closing the generator) once neither this nor the agent's
    own output has touched `activity` for `idle_seconds`, which is what lets
    a conversation actually end rather than poll forever: `query()` in
    `agents/claude.py` only stops once this generator does.

    Fetches *before* checking the idle deadline, not after: checking first
    would let a row committed just as the deadline passes be missed even
    though it was there the whole time this loop was already going to look —
    a real race when `idle_seconds` and the poll cadence are close in
    magnitude, found by a genuinely concurrent smoke test rather than assumed
    safe from the unit tests alone.
    """
    last_seq = 0
    while True:
        for row in fetch_new_inputs(db, run_id, after_seq=last_seq):
            last_seq = row.seq
            activity.touch()
            yield row.body
        if time.monotonic() - activity.last > idle_seconds:
            return
        await asyncio.sleep(INPUT_POLL_SECONDS)


async def drive(db: Session, run_id: int, prepared: Prepared) -> Ending:
    """Run the agent, committing every event as it arrives.

    The database writes are synchronous inside the event loop deliberately.
    This process does one thing, the writes are local and sub-millisecond, and
    the alternative — a thread hop per event — would cost more than it saves
    while making the ordering harder to reason about.

    SIGTERM is caught rather than fatal because the ordinary cause is a deploy
    restarting the service, and a run that vanishes without a word is the thing
    the event log exists to prevent.

    Parameters
    ----------
    db : Session
        The database session.
    run_id : int
        The run.
    prepared : Prepared
        What the run starts from.

    Returns
    -------
    Ending
        How it ended.
    """
    current = asyncio.current_task()
    loop = asyncio.get_running_loop()
    caught: list[str] = []

    def on_signal(name: str) -> None:
        caught.append(name)
        if current is not None:
            current.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, on_signal, sig.name)

    # Only a conversation waits for someone to type. A plan or execute run
    # has delivered its result — a structured plan, or a reported outcome —
    # and there is nobody expected to say anything back, so listening for
    # five more minutes bought nothing and cost a great deal: the run stayed
    # `running` long after it was done, held one of two concurrency slots,
    # and delayed the pull request by the length of the window.
    #
    # It also could not have worked. `request.inputs` is only pulled from
    # *between* turns, so nothing typed during a plan run reaches the agent
    # anyway; the window only ever offered a follow-up after the fact, which
    # is what continuing the run deliberately now does instead.
    #
    # A long tool-call loop with nothing typed into it must not let the idle
    # clock expire mid-turn — every event touches `activity`, not only new
    # input.
    activity = _Activity()
    inputs = None
    if prepared.request.phase is RunPhase.CONVERSATION:
        inputs = _watch_for_input(db, run_id, activity, input_idle_seconds())
    request = replace(prepared.request, inputs=inputs)

    outcome: AgentOutcome | None = None
    try:
        async for item in prepared.backend.run(request):
            if isinstance(item, AgentEvent):
                activity.touch()
                append_event(db, run_id, item.kind, item.payload)
            else:
                outcome = item
    except asyncio.CancelledError:
        return Interrupted(caught[0] if caught else "cancelled")
    finally:
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(sig)

    if outcome is None:
        # The protocol says a backend always yields one. A backend that does
        # not is broken, and saying so beats a run that silently succeeds.
        return AgentFailed("The backend produced no outcome.")
    return outcome
