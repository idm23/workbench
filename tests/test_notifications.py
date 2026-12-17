"""Telling a person something happened.

Nothing here sends a real push. What is worth pinning is the decisions either
side of the send: which transitions are worth an interruption, which devices
hear about them, and what happens when a push fails — because the one thing a
notification must never do is affect the run it is about.
"""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Never

import pytest
from sqlalchemy.orm import Session

from workbench import notifications
from workbench.database.base import Base
from workbench.database.db import make_engine
from workbench.database.models import DeviceSubscription, Project, Task, User
from workbench.database.states import RunPhase, RunStatus
from workbench.notifications import (
    ALL_KINDS,
    RUN_FINISHED,
    RUN_NEEDS_YOU,
    about_run,
    devices_for,
    forget,
    set_enabled,
    subscribe,
)
from workbench.runs.store import create_run, finish_run


@pytest.fixture(autouse=True)
def keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """A machine that has been through the installer. Without this every send
    is skipped, which would make most of these pass for the wrong reason."""
    monkeypatch.setenv("WORKBENCH_VAPID_PRIVATE_KEY", "a-private-key")
    monkeypatch.setenv("WORKBENCH_VAPID_PUBLIC_KEY", "a-public-key")


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    """A session on an empty database."""
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "data" / "test.db"))
    engine = make_engine(f"sqlite+pysqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.fixture
def user(db: Session) -> User:
    """A user to notify."""
    person = User(name="ian")
    db.add(person)
    db.commit()
    return person


@pytest.fixture
def task(db: Session, user: User) -> Task:
    """One of that user's tasks."""
    project = Project(user=user, owner="idm23", repo="workbench", github_url="u")
    item = Task(project=project, title="Add a healthz endpoint")
    db.add(item)
    db.commit()
    return item


@dataclass(frozen=True)
class Push:
    """One push that would have gone out: to which device, saying what."""

    device: DeviceSubscription
    payload: str


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[Push]:
    """Every push that would have gone out."""
    posted: list[Push] = []
    monkeypatch.setattr(
        notifications,
        "_send",
        lambda device, payload: posted.append(Push(device=device, payload=payload)) or True,
    )
    return posted


def a_device(
    db: Session,
    user: User,
    *,
    endpoint: str = "https://push.example/abc",
    label: str = "iPhone",
    event_kinds: Sequence[str] | None = None,
) -> DeviceSubscription:
    """A device that user has subscribed."""
    return subscribe(
        db,
        user,
        endpoint=endpoint,
        p256dh="key",
        auth="secret",
        label=label,
        event_kinds=event_kinds,
    )


# --- Which transitions are worth an interruption ----------------------------


def test_a_question_is_something_only_you_can_unblock(db: Session, task: Task) -> None:
    """A question is something only you can unblock."""
    run = create_run(db, task, RunPhase.EXECUTE, backend="claude")
    run.outcome_detail = "Should this replace the old endpoint?"
    finish_run(db, run, RunStatus.AWAITING_ANSWER)

    decided = about_run(run)

    assert decided is not None
    kind, title, body = decided

    assert kind == RUN_NEEDS_YOU
    assert "asked a question" in title
    assert body == "Should this replace the old endpoint?"


def test_a_plan_waiting_to_be_read_is_too(db: Session, task: Task) -> None:
    """A plan waiting to be read is something only you can unblock, too."""
    run = create_run(db, task, RunPhase.PLAN, backend="claude")
    finish_run(db, run, RunStatus.AWAITING_REVIEW)

    decided = about_run(run)

    assert decided is not None
    kind, title, _ = decided

    assert kind == RUN_NEEDS_YOU
    assert "ready to read" in title


def test_a_finished_run_is_news_rather_than_a_summons(db: Session, task: Task) -> None:
    """A finished run is news rather than a summons."""
    run = create_run(db, task, RunPhase.EXECUTE, backend="claude")
    finish_run(db, run, RunStatus.SUCCEEDED, summary="Added the endpoint and a test.")

    decided = about_run(run)

    assert decided is not None
    kind, title, body = decided

    assert kind == RUN_FINISHED
    assert "done" in title
    assert "Added the endpoint" in body


def test_a_failure_says_why(db: Session, task: Task) -> None:
    """A failure says why."""
    run = create_run(db, task, RunPhase.EXECUTE, backend="claude")
    finish_run(db, run, RunStatus.FAILED, error="Tests fail and I could not find why.")

    decided = about_run(run)

    assert decided is not None
    kind, _, body = decided

    assert kind == RUN_FINISHED
    assert "Tests fail" in body


def test_cancelling_says_nothing(db: Session, task: Task) -> None:
    """You pressed the button. Being told is being told what you just did."""
    run = create_run(db, task, RunPhase.EXECUTE, backend="claude")
    finish_run(db, run, RunStatus.CANCELLED)

    assert about_run(run) is None


# --- Who hears about it -----------------------------------------------------


def test_a_run_ending_notifies_the_owner(
    db: Session, task: Task, user: User, sent: Sequence[Push]
) -> None:
    """A run ending notifies the owner."""
    a_device(db, user)
    run = create_run(db, task, RunPhase.EXECUTE, backend="claude")

    finish_run(db, run, RunStatus.SUCCEEDED, summary="Done.")

    assert len(sent) == 1
    assert "Add a healthz endpoint" in sent[0].payload
    assert f'"url": "/runs/{run.id}"' in sent[0].payload


def test_a_silenced_device_hears_nothing(
    db: Session, task: Task, user: User, sent: Sequence[Push]
) -> None:
    """A silenced device hears nothing."""
    set_enabled(db, a_device(db, user), False)
    run = create_run(db, task, RunPhase.EXECUTE, backend="claude")

    finish_run(db, run, RunStatus.SUCCEEDED)

    assert sent == []


def test_a_device_can_want_only_the_interruptions(
    db: Session, task: Task, user: User, sent: Sequence[Push]
) -> None:
    """The reason kinds are a list rather than a flag: a phone worth waking for
    a question is not necessarily worth waking for every finished run."""
    a_device(db, user, event_kinds=[RUN_NEEDS_YOU])
    run = create_run(db, task, RunPhase.EXECUTE, backend="claude")

    finish_run(db, run, RunStatus.SUCCEEDED)
    assert sent == []

    other = create_run(db, task, RunPhase.EXECUTE, backend="claude")
    finish_run(db, other, RunStatus.AWAITING_ANSWER)
    assert len(sent) == 1


def test_another_persons_devices_are_not_told(
    db: Session, task: Task, user: User, sent: Sequence[Push]
) -> None:
    """Another person's devices are not told."""
    stranger = User(name="someone-else")
    db.add(stranger)
    db.commit()
    a_device(db, stranger, endpoint="https://push.example/theirs")
    run = create_run(db, task, RunPhase.EXECUTE, backend="claude")

    finish_run(db, run, RunStatus.SUCCEEDED)

    assert sent == []


def test_a_machine_with_no_keys_sends_nothing(
    db: Session, task: Task, user: User, sent: Sequence[Push], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A machine with no keys sends nothing."""
    monkeypatch.delenv("WORKBENCH_VAPID_PRIVATE_KEY")
    a_device(db, user)
    run = create_run(db, task, RunPhase.EXECUTE, backend="claude")

    finish_run(db, run, RunStatus.SUCCEEDED)

    assert sent == []


# --- Subscribing ------------------------------------------------------------


def test_subscribing_twice_from_one_device_is_one_device(db: Session, user: User) -> None:
    """A browser hands back the same endpoint, and two rows would mean two
    notifications for one event."""
    a_device(db, user)
    a_device(db, user, label="iPhone 15")

    devices = devices_for(db, user.id)

    assert len(devices) == 1
    assert devices[0].label == "iPhone 15"


def test_a_new_subscription_wants_everything_by_default(db: Session, user: User) -> None:
    """A new subscription wants everything by default."""
    assert set(a_device(db, user).event_kinds) == set(ALL_KINDS)


def test_re_subscribing_clears_a_previous_failure(db: Session, user: User) -> None:
    """Re-subscribing clears a previous failure."""
    device = a_device(db, user)
    device.enabled = False
    device.last_error = "gone"
    db.commit()

    revived = a_device(db, user)

    assert revived.enabled
    assert revived.last_error is None


def test_forgetting_a_device_removes_it(db: Session, user: User) -> None:
    """Forgetting a device removes it."""
    forget(db, a_device(db, user))

    assert devices_for(db, user.id) == []


# --- When a push fails ------------------------------------------------------


def test_a_failing_push_never_reaches_the_run(
    db: Session, task: Task, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one thing this must never do. A person not being told is worth a log
    line; it is not worth failing the run that was trying to tell them."""

    def explode(device: DeviceSubscription, payload: str) -> Never:
        raise RuntimeError("the push service is on fire")

    monkeypatch.setattr(notifications, "_send", explode)
    a_device(db, user)
    run = create_run(db, task, RunPhase.EXECUTE, backend="claude")

    finish_run(db, run, RunStatus.SUCCEEDED, summary="Done.")

    assert run.status is RunStatus.SUCCEEDED
    assert run.summary == "Done."


def test_a_gone_subscription_is_disabled_rather_than_deleted(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the push service knows a browser threw its subscription away.
    Disabled keeps the row, and the reason, in the list."""

    class Response:
        status_code = 410

    class GoneError(Exception):
        response = Response()

    import pywebpush

    monkeypatch.setattr(pywebpush, "WebPushException", GoneError)

    def refuse(**kwargs: object) -> Never:
        raise GoneError("gone")

    monkeypatch.setattr(pywebpush, "webpush", refuse)
    device = a_device(db, user)

    assert notifications._send(device, "{}") is False
    assert not device.enabled
    assert device.last_error is not None
    assert "gone" in device.last_error


def test_the_default_subject_is_one_a_push_service_will_accept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Found by sending a real push rather than a stubbed one: the library
    requires a `sub` that could route, so `mailto:workbench@some-hostname` is
    refused — and the error names neither the setting nor the reason."""
    from py_vapid import _check_sub

    from workbench.config.secrets import vapid_subject

    monkeypatch.delenv("WORKBENCH_VAPID_SUBJECT", raising=False)

    assert _check_sub(vapid_subject())


def test_a_configured_subject_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    """A configured contact is used for pushes."""
    monkeypatch.setenv("WORKBENCH_VAPID_SUBJECT", "mailto:ian@example.com")

    from workbench.config.secrets import vapid_subject

    assert vapid_subject() == "mailto:ian@example.com"


# --- Serving the worker ------------------------------------------------------


def test_the_service_worker_is_served_from_the_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its scope is the directory it is served from. At `/static/sw.js` it
    could only ever control `/static/…`, so subscribing from a user page waited
    on a worker that would never control it — the button stayed disabled and
    nothing said why."""
    from fastapi.testclient import TestClient

    from workbench.app import app

    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "data" / "sw.db"))
    with TestClient(app) as client:
        response = client.get("/sw.js")

    assert response.status_code == 200
    assert "text/javascript" in response.headers["content-type"]
    assert "showNotification" in response.text


def test_the_subscription_script_registers_the_root_worker() -> None:
    """Pinned because the failure is silent: a worker registered under
    `/static` installs perfectly and then controls nothing that matters."""
    source = (
        Path(__file__).resolve().parent.parent / "src/workbench/static/notifications.js"
    ).read_text()
    # Comments stripped: one of them explains why `ready` is not used, and a
    # test that cannot tell an explanation from a call is one that fails for
    # being right about it.
    script = "\n".join(line for line in source.splitlines() if not line.strip().startswith("//"))

    assert 'register("/sw.js")' in script
    assert "serviceWorker.ready" not in script


# --- The token this machine signs with --------------------------------------


def test_the_token_expires_inside_apples_window() -> None:
    """Apple requires *no more than* 24 hours, `py_vapid` asks for exactly
    that, and this machine's clock was measured 2.4 seconds fast — so every
    push came back `403 BadJwtToken`, a four-word reason for a two-second
    problem. Tested here rather than discovered there."""
    import time

    from workbench.notifications import vapid_claims

    expiry = vapid_claims().exp

    assert isinstance(expiry, int)
    lifetime = expiry - int(time.time())
    assert 0 < lifetime < 24 * 60 * 60
    # And with real margin, not by a second: latency and future clock drift
    # both eat into it.
    assert lifetime <= 12 * 60 * 60


def test_the_token_says_who_is_sending() -> None:
    """A push's token names its sender."""
    from workbench.notifications import vapid_claims

    assert vapid_claims().sub.startswith("mailto:")


def test_a_test_push_reports_whether_it_worked(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The point of the button: an answer now, rather than after a run."""
    from workbench.notifications import send_test

    device = a_device(db, user)
    monkeypatch.setattr(notifications, "_send", lambda d, payload: True)

    assert send_test(db, device) is True


def test_a_failing_test_push_says_so(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing test push says so."""
    from workbench.notifications import send_test

    device = a_device(db, user)
    monkeypatch.setattr(notifications, "_send", lambda d, payload: False)

    assert send_test(db, device) is False


def test_the_subject_prefers_the_site_it_was_subscribed_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Apple refused `mailto:workbench@<host>.invalid` — syntactically a
    mailto, semantically an address reserved so it can never exist. The site's
    own URL is real, reachable, and exactly the contact information the claim
    is for."""
    from workbench.config.secrets import vapid_subject

    monkeypatch.delenv("WORKBENCH_VAPID_SUBJECT", raising=False)

    assert vapid_subject("https://homebox-core.ts.net/") == "https://homebox-core.ts.net"
    assert vapid_subject(None).startswith("mailto:")


def test_an_explicit_subject_still_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    """A configured contact beats the device's own site."""
    from workbench.config.secrets import vapid_subject

    monkeypatch.setenv("WORKBENCH_VAPID_SUBJECT", "https://chosen.example")

    assert vapid_subject("https://somewhere.else") == "https://chosen.example"


def test_a_device_signs_with_the_site_it_came_from(db: Session, user: User) -> None:
    """A device signs with the site it came from."""
    from workbench.notifications import vapid_claims

    device = a_device(db, user)
    device.site_url = "https://homebox-core.ts.net"
    db.commit()

    assert vapid_claims(device.site_url).sub == "https://homebox-core.ts.net"


def test_a_failed_push_records_what_it_claimed(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So the next failure explains itself instead of needing this session."""
    import pywebpush

    class RefusedError(Exception):
        response = None

    def refuse(**kwargs: object) -> Never:
        raise RefusedError("BadJwtToken")

    monkeypatch.setattr(pywebpush, "WebPushException", RefusedError)
    monkeypatch.setattr(pywebpush, "webpush", refuse)
    device = a_device(db, user)
    device.site_url = "https://homebox-core.ts.net"

    notifications._send(device, "{}")

    assert device.last_error is not None
    assert "signed as https://homebox-core.ts.net" in device.last_error


def test_mismatched_keys_are_reported_rather_than_left_to_the_push_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Subscribing works, the device appears, and every push is refused with
    four words. A check can say it outright."""
    import base64

    from cryptography.hazmat.primitives import serialization
    from py_vapid import Vapid01

    from workbench.health.head import keys_match

    one, other = Vapid01(), Vapid01()
    one.generate_keys()
    other.generate_keys()
    # `generate_keys` fills both halves in, which the type does not know.
    assert one.private_key is not None
    assert one.public_key is not None
    assert other.public_key is not None

    def encode(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    private = encode(one.private_key.private_numbers().private_value.to_bytes(32, "big"))
    mine = encode(
        one.public_key.public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
    )
    theirs = encode(
        other.public_key.public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
    )

    assert keys_match(private, mine) is True
    assert keys_match(private, theirs) is False
    assert keys_match("not-a-key", mine) is None
