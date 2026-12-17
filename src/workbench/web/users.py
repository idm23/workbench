"""The first screen and a person's own: their projects and their devices."""

import socket
from functools import cache
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request, status
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from workbench.config.secrets import vapid_public_key
from workbench.config.service import instance
from workbench.database.models import DeviceSubscription, User
from workbench.git.revision import head_revision
from workbench.nodes import known_nodes, streaming_states
from workbench.notifications import devices_for, forget, send_test, set_enabled, subscribe
from workbench.web.pages import DbSession, redirect, shared_context, templates, user_or_404

router = APIRouter()


@cache
def deployed_revision() -> str:
    """The commit this process is serving.

    Cached, unlike the underlying helper: a running process cannot change
    revision, and a deploy always restarts the service. So this is fixed for
    the life of the process by construction, and shelling out per request would
    be paying for an answer that cannot differ.
    """
    return head_revision()


@router.get("/healthz")
def healthz() -> dict[str, str]:
    """Liveness, plus what is actually running.

    The revision is here because until now nothing could tell you which commit
    an instance was serving. A deploy moves the checkout and restarts the
    service, and confirming the second half had happened meant reasoning about
    the first — comparing this against `git rev-parse` in the checkout answers
    it directly, and answers it from a phone.

    The instance name is here for the same reason: production and staging
    differ only by port, which is easy to lose track of.
    """
    return {
        "status": "ok",
        "revision": deployed_revision(),
        "instance": instance() or "production",
    }


@router.get("/", response_class=HTMLResponse)
def list_users(
    request: Request,
    db: DbSession,
    error: str | None = None,
    notice: str | None = None,
) -> HTMLResponse:
    """The first screen: who has projects here, and the machines doing the work.

    The machines are here rather than on the services page because pressing
    Play is the thing someone opens this app on a phone to do, and it should
    not be two taps away. This head is listed first, as the machine the page
    itself is coming from.

    Parameters
    ----------
    request : Request
        The page request.
    db : DbSession
        The database session.
    error : str | None, default None
        What went wrong, to show on the page.
    notice : str | None, default None
        What just happened, to show on the page.

    Returns
    -------
    HTMLResponse
        The page.
    """
    users = db.scalars(
        # selectinload so rendering each user's project count is one extra
        # query rather than one per user.
        select(User).options(selectinload(User.projects)).order_by(User.name)
    ).all()
    nodes = known_nodes(db)
    shared = shared_context(db)
    return templates.TemplateResponse(
        request,
        "users.html",
        {
            "rate_limits": shared.rate_limits,
            "warnings": shared.warnings,
            "users": users,
            "head": {
                "name": socket.gethostname(),
                "instance": instance() or "production",
                "revision": deployed_revision(),
            },
            "nodes": nodes,
            "streaming": streaming_states(nodes),
            "error": error,
            "notice": notice,
        },
    )


@router.post("/users")
def create_user(db: DbSession, name: Annotated[str, Form()]) -> RedirectResponse:
    """Add a user.

    Parameters
    ----------
    db : DbSession
        The database session.
    name : Annotated[str, Form()]
        The name that was typed.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    cleaned = name.strip()
    if not cleaned:
        return redirect("/", error="Enter a name.")

    db.add(User(name=cleaned))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return redirect("/", error=f"There is already a user called {cleaned}.")
    return redirect("/")


@router.get("/sw.js", include_in_schema=False)
def service_worker() -> FileResponse:
    """The push service worker, served from the root rather than `/static`.

    A service worker's scope defaults to the directory it was served from, so
    `/static/sw.js` can only ever control `/static/…`. That is not a detail:
    `navigator.serviceWorker.ready` waits for a worker controlling *this page*,
    so subscribing from `/users/1` against a `/static`-scoped worker waits
    forever — the button stays disabled, nothing is added, and no error is
    raised anywhere. Which is exactly what it did.

    Served at the root so its scope is the whole app, which is also what makes
    tapping a notification focus a tab that is already open rather than
    opening a second one.
    """
    return FileResponse(
        Path(__file__).parent.parent / "static" / "sw.js",
        media_type="text/javascript",
        # The browser re-checks the worker on every registration; a cached copy
        # is how a fixed worker stays broken.
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/users/{user_id}", response_class=HTMLResponse)
def show_user(
    request: Request,
    db: DbSession,
    user_id: int,
    error: str | None = None,
    notice: str | None = None,
) -> HTMLResponse:
    """A user's page: their projects and their devices.

    Parameters
    ----------
    request : Request
        The page request.
    db : DbSession
        The database session.
    user_id : int
        The user.
    error : str | None, default None
        What went wrong, to show on the page.
    notice : str | None, default None
        What just happened, to show on the page.

    Returns
    -------
    HTMLResponse
        The page.
    """
    user = user_or_404(db, user_id)
    shared = shared_context(db)
    return templates.TemplateResponse(
        request,
        "user_detail.html",
        {
            "rate_limits": shared.rate_limits,
            "warnings": shared.warnings,
            "user": user,
            "error": error,
            "notice": notice,
            # The closest thing this app has to a settings page, which is why
            # the device list lives here rather than behind a new one.
            "devices": devices_for(db, user.id),
            # None when this machine never generated keys, which is what the
            # template checks to decide whether to offer the button at all.
            "vapid_public_key": vapid_public_key(),
        },
    )


@router.post("/users/{user_id}/devices")
def subscribe_device(
    request: Request,
    db: DbSession,
    user_id: int,
    endpoint: Annotated[str, Form()],
    p256dh: Annotated[str, Form()],
    auth: Annotated[str, Form()],
    label: Annotated[str, Form()] = "This device",
) -> RedirectResponse:
    """Record a subscription the browser just minted.

    Posted by `static/notifications.js` rather than by a form a person fills
    in: only the browser can create a subscription, so this route exists to
    receive one rather than to make one.

    Parameters
    ----------
    request : Request
        The page request.
    db : DbSession
        The database session.
    user_id : int
        The user.
    endpoint : Annotated[str, Form()]
        Where the browser's push service is.
    p256dh : Annotated[str, Form()]
        The browser's public key.
    auth : Annotated[str, Form()]
        The browser's shared secret.
    label : Annotated[str, Form()], default 'This device'
        What to call the device.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    user = user_or_404(db, user_id)
    subscribe(
        db,
        user,
        endpoint=endpoint,
        p256dh=p256dh,
        auth=auth,
        label=label,
        # Where this app actually answers, which only the browser knows: the
        # server binds loopback and is published by something it was never
        # told about. Used as the push token's contact claim.
        site_url=str(request.base_url),
    )
    return redirect(f"/users/{user.id}", notice="This device will be notified.")


@router.post("/devices/{device_id}/toggle")
def toggle_device(db: DbSession, device_id: int) -> RedirectResponse:
    """Silence a device, or start telling it things again.

    Toggling rather than deleting is the point: a device can be silenced from
    anywhere, and re-subscribed only from itself.

    Parameters
    ----------
    db : DbSession
        The database session.
    device_id : int
        The device.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    device = db.get(DeviceSubscription, device_id)
    if device is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No device with id {device_id}.")
    set_enabled(db, device, not device.enabled)
    return redirect(f"/users/{device.user_id}")


@router.post("/devices/{device_id}/test")
def test_device(request: Request, db: DbSession, device_id: int) -> RedirectResponse:
    """Send one notification to this device, now.

    The alternative way to find out whether notifications work is to start an
    agent and wait for it to finish — which, when they do not work, tells you
    nothing about why. The result lands on the device row either way.

    Parameters
    ----------
    request : Request
        The page request.
    db : DbSession
        The database session.
    device_id : int
        The device.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    device = db.get(DeviceSubscription, device_id)
    if device is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No device with id {device_id}.")

    if not device.site_url:
        # A device that subscribed before this was recorded learns it here
        # rather than having to subscribe again — which, on a phone, means
        # finding the setting that revokes permission first.
        device.site_url = str(request.base_url).rstrip("/")
        db.commit()

    target = f"/users/{device.user_id}"
    if send_test(db, device):
        return redirect(target, notice=f"Sent a test notification to {device.label}.")
    return redirect(target, error=device.last_error or "That push could not be sent.")


@router.post("/devices/{device_id}/delete")
def delete_device(db: DbSession, device_id: int) -> RedirectResponse:
    """Forget a device.

    Parameters
    ----------
    db : DbSession
        The database session.
    device_id : int
        The device.

    Returns
    -------
    RedirectResponse
        A redirect back to the page.
    """
    device = db.get(DeviceSubscription, device_id)
    if device is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No device with id {device_id}.")
    user_id = device.user_id
    forget(db, device)
    return redirect(f"/users/{user_id}", notice="That device was forgotten.")
