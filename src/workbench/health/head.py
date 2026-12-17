"""Checks between a head and its nodes, and of what only a head holds."""

import os

from workbench.config.machine import head_url
from workbench.config.paths import restore_from
from workbench.health import probes
from workbench.health.probes import TokenUnreadable, configured_setting
from workbench.health.records import Check, CheckState


def check_snapshot_source() -> Check:
    """Whether the database this instance restores from is where it says.

    Only staging sets one. It is checked because the path is baked into a unit
    at install time, so it survives the thing it points at moving — and the
    symptom is a deploy that looks fine while quietly restoring nothing.
    """
    title = "The snapshot this instance restores from exists"
    source = restore_from()

    if source is None:
        return Check(
            key="snapshot-source",
            title=title,
            state=CheckState.OK,
            detail="This instance restores from nothing, which is correct for production.",
        )

    if not source.is_file():
        return Check(
            key="snapshot-source",
            title=title,
            state=CheckState.FAIL,
            detail=f"{source} does not exist, so every deploy restores nothing.",
            fix="sudo ./install.sh   # with WORKBENCH_RESTORE_FROM set to the live database",
        )

    if not os.access(source, os.R_OK):
        return Check(
            key="snapshot-source",
            title=title,
            state=CheckState.FAIL,
            detail=f"{source} is not readable by {probes.running_account().pw_name!r}.",
        )

    return Check(
        key="snapshot-source", title=title, state=CheckState.OK, detail=f"Restores from {source}."
    )


def check_head() -> Check:
    """Whether this node knows which head to report to.

    Not a failure when it does not: a node with no head still serves models
    perfectly well, it is simply invisible until someone points a head at it by
    hand. Saying so is the whole job — an unregistered node is otherwise a
    machine that works and that nothing uses.
    """
    key = "head"
    title = "This node reports to a head"

    configured = head_url()
    if configured is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail="No head configured, so nothing knows this node exists.",
            fix="./install.sh --role=node --head <the URL you open Workbench on>",
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.OK,
        detail=f"Registering with {configured} on every deploy.",
    )


def check_inference_node() -> Check:
    """Whether any registered node will actually answer right now.

    A head's version of the question a node asks about itself, and it exists
    because of where the failure lands otherwise: the head is configured
    perfectly, the node is registered, and every run fails at the first request
    because the machine is asleep or has moved network. Probing here says so
    before a run needs it.
    """
    from workbench.database.db import session_scope
    from workbench.nodes import INFERENCE, inference_endpoint, known_nodes

    key = "inference-node"
    title = "A worker node is answering"

    try:
        with session_scope() as db:
            registered = known_nodes(db)
            known = len(registered)
            # Read before probing: a node that is up and simply not offering
            # inference is a different answer from one that did not answer, and
            # `inference_endpoint` cannot tell them apart because it skips the
            # first without ever making a request.
            offering = [node for node in registered if INFERENCE in (node.capabilities or [])]
            elsewhere = {
                node.name: ", ".join(node.capabilities or []) or "nothing"
                for node in registered
                if node not in offering
            }
            chosen = inference_endpoint(db) if offering else None
    except Exception as error:
        return Check(
            key=key,
            title=title,
            state=CheckState.UNKNOWN,
            detail=f"The node list could not be read: {error}",
        )

    if not known:
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=(
                "No worker nodes are registered, so runs use whatever "
                "WORKBENCH_INFERENCE_URL points at on this machine."
            ),
            fix="./install.sh --role=node --head <this Workbench's URL>   # on the node",
        )
    if not offering:
        # Registered, seen recently, and busy with something else — which is
        # what a node streaming a game looks like. A warning rather than a
        # failure: nothing is broken, and telling someone their node is down
        # while it is mid-game is how a report earns being skimmed.
        listed = "; ".join(f"{name} is offering {what}" for name, what in elsewhere.items())
        return Check(
            key=key,
            title=title,
            state=CheckState.WARN,
            detail=(
                f"{known} node(s) are registered and none is offering inference "
                f"right now ({listed}). Runs on the local backend will fail "
                "until one does."
            ),
        )
    if chosen is None:
        return Check(
            key=key,
            title=title,
            state=CheckState.FAIL,
            detail=(
                f"{len(offering)} node(s) offer inference and none answered. Runs on "
                "the local backend will fail until one does."
            ),
        )
    serving = f" serving {chosen.model}" if chosen.model else ""
    return Check(
        key=key,
        title=title,
        state=CheckState.OK,
        detail=f"{chosen.node} answers at {chosen.url}{serving}.",
    )


def keys_match(private: str, public: str) -> bool | None:
    """Whether these two are halves of one keypair, or None if it cannot tell.

    Derived rather than trusted: the two are written together and could only
    disagree if something wrote them separately, which is exactly the sort of
    thing worth finding out from a check rather than from a push service.

    Parameters
    ----------
    private : str
        The private key.
    public : str
        The public key.

    Returns
    -------
    bool | None
        Whether they are, or `None`.
    """
    try:
        import base64

        from cryptography.hazmat.primitives import serialization
        from py_vapid import Vapid01

        signer = Vapid01.from_string(private_key=private)
        if signer.public_key is None:
            return None
        derived = signer.public_key.public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        encoded = base64.urlsafe_b64encode(derived).decode().rstrip("=")
    except Exception:
        # A key this cannot parse is a separate problem, and one the push
        # itself will report far better than a guess here would.
        return None
    return encoded == public.strip().rstrip("=")


def check_notification_keys() -> Check:
    """Whether this machine can send a push notification at all.

    Nothing about this needs a person — unlike the tailnet and the agent's
    login, a VAPID keypair is generated locally by the installer — so a missing
    one is a re-run rather than a browser trip, and the fix says so.

    A warning rather than a failure: an install with no keys sends nothing and
    is otherwise completely fine. Reads the env file for the same reason the
    token check does — the keys live in a *unit's* environment, and a person
    running this by hand has no such thing.
    """
    key = "notification-keys"
    title = "This machine can send notifications"

    private = configured_setting("WORKBENCH_VAPID_PRIVATE_KEY")
    public = configured_setting("WORKBENCH_VAPID_PUBLIC_KEY")
    if isinstance(private, TokenUnreadable):
        return Check(key=key, title=title, state=CheckState.UNKNOWN, detail=private.message)

    if isinstance(public, TokenUnreadable):
        return Check(key=key, title=title, state=CheckState.UNKNOWN, detail=public.message)

    if private and public:
        matched = keys_match(private, public)
        if matched is False:
            # Worth its own state because the symptom is otherwise a mystery:
            # subscribing works, the device appears, and every push is refused
            # by a service that will only say the token was bad.
            return Check(
                key=key,
                title=title,
                state=CheckState.FAIL,
                detail=(
                    "The push keys are not a pair — devices subscribe with one key and "
                    "this machine signs with another, so every notification is refused."
                ),
            )
        return Check(
            key=key,
            title=title,
            state=CheckState.OK,
            detail="Push keys are configured and match; devices can subscribe.",
        )
    if private or public:
        # Half a keypair is worse than none: a browser can subscribe against a
        # public key nothing can sign for, and every push it then waits for
        # silently never arrives.
        return Check(
            key=key,
            title=title,
            state=CheckState.FAIL,
            detail="Only half the push keypair is set, so subscriptions cannot be sent to.",
            fix="./install.sh",
        )
    return Check(
        key=key,
        title=title,
        state=CheckState.WARN,
        detail="No push keys, so notifications are off. Nothing else is affected.",
        fix="./install.sh",
    )
