"""What the installer tells the head about a node: its address and what it offers."""

import json
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Never, Self

import pytest

from workbench import install_node
from workbench.node import inference, registration
from workbench.setup.system import InstallError


def test_addresses_are_offered_lan_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """The order is the message: the head probes this list top down, so the
    route that costs one hop has to come before the one that costs WireGuard
    and a coordination server."""

    class Addresses:
        returncode = 0
        stdout = "100.120.132.42 192.168.1.155 172.17.0.1 fe80::1 127.0.0.1\n"
        stderr = ""

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Addresses())

    assert registration.addresses() == ["192.168.1.155", "100.120.132.42"]


def test_addresses_nothing_can_route_to_are_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """Docker's bridge is reachable from nowhere but this machine, and a
    link-local address is worse than useless to a head: it resolves, and then
    it does not work."""

    class Addresses:
        returncode = 0
        stdout = "172.17.0.1 169.254.3.4 127.0.0.1\n"
        stderr = ""

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Addresses())

    assert registration.addresses() == []


def test_the_head_flag_is_read_in_either_spelling(monkeypatch: pytest.MonkeyPatch) -> None:
    """The head can be given with or without an equals sign."""
    for argv in (
        ["--role=node", "--head", "http://homebox-core:8787"],
        ["--head=http://homebox-core:8787/", "--role=node"],
    ):
        monkeypatch.setattr(sys, "argv", ["install", *argv])
        assert install_node._head_argument() == "http://homebox-core:8787"


def test_no_head_flag_is_not_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A node installed without one still serves models. It is simply
    invisible until someone points a head at it."""
    monkeypatch.setattr(sys, "argv", ["install", "--role=node"])

    assert install_node._head_argument() is None


def test_an_unregistered_node_says_how_to_register(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An unregistered node says how to register."""
    monkeypatch.delenv("WORKBENCH_HEAD_URL", raising=False)
    monkeypatch.setattr(registration, "head_url", lambda: None)

    with caplog.at_level("INFO"):
        registration.register_with_head()

    assert "--head" in caplog.text


def test_a_head_that_is_off_does_not_fail_the_install(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The node still serves models, and its deploy timer tries again in five
    minutes. What it must not do is stay quiet about having failed."""
    monkeypatch.setattr(registration, "head_url", lambda: "http://homebox-core:8787")
    monkeypatch.setattr(registration, "addresses", lambda: ["192.168.1.155"])
    monkeypatch.setattr(registration, "gpu_description", lambda: None)

    def refuse(*args: object, **kwargs: object) -> Never:
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)

    with caplog.at_level("INFO"):
        registration.register_with_head()

    assert "could not register" in caplog.text
    assert "try again" in caplog.text


def test_the_lan_address_is_preferred_over_the_tailnet_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """The hint printed at the end of an install. The LAN address is the direct
    route between two machines in the same house; the tailnet one is the
    fallback, and printing it here would send the head the long way round."""

    class Addresses:
        returncode = 0
        stdout = "100.115.84.59 192.168.1.153 fe80::1\n"
        stderr = ""

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Addresses())

    assert registration.lan_address() == "192.168.1.153"


def test_no_address_is_better_than_a_wrong_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """No address is better than a wrong one."""

    class Nothing:
        returncode = 0
        stdout = "100.115.84.59\n"
        stderr = ""

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Nothing())

    assert registration.lan_address() is None


def test_the_capabilities_flag_is_read_in_either_spelling(monkeypatch: pytest.MonkeyPatch) -> None:
    """The capabilities can be given with or without an equals sign."""
    for argv in (
        ["--role=node", "--capabilities", "inference,gaming"],
        ["--capabilities=inference, gaming", "--role=node"],
    ):
        monkeypatch.setattr(sys, "argv", ["install", *argv])
        assert install_node._capabilities_argument() == ["inference", "gaming"]


def test_no_capabilities_flag_leaves_the_declaration_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """A re-install that says nothing must offer exactly what it offered
    before, the way `--head` does. None is 'do not touch', not 'the default'."""
    monkeypatch.setattr(sys, "argv", ["install", "--role=node"])

    assert install_node._capabilities_argument() is None


def test_a_misspelled_capability_is_refused_rather_than_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reading the marker warns and ignores, because a machine that already has
    one must keep working. Typing the flag now is different: silently accepting
    it would hand someone a node that serves no models and says nothing."""
    monkeypatch.setattr(sys, "argv", ["install", "--capabilities=gaming,infrence"])

    with pytest.raises(InstallError) as refused:
        install_node._capabilities_argument()

    assert "infrence" in str(refused.value)
    assert "inference" in str(refused.value)  # names what it should have been


def test_a_node_offers_what_it_declared_when_the_server_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A node offers what it declared when the server answers."""
    monkeypatch.setattr(registration, "declared_capabilities", lambda: ["inference", "gaming"])
    monkeypatch.setattr(inference, "endpoint_answers", lambda *a, **k: True)

    assert registration.capabilities() == ["inference", "gaming"]


def test_a_node_withdraws_inference_when_its_server_is_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The whole feature, in one assertion. A game has the card, or ollama
    died, or the disk filled — the head must stop sending runs either way."""
    monkeypatch.setattr(registration, "declared_capabilities", lambda: ["inference", "gaming"])
    monkeypatch.setattr(inference, "endpoint_answers", lambda *a, **k: False)

    assert registration.capabilities() == ["gaming"]


def test_a_plain_node_with_a_dead_server_offers_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty list rather than a stale claim. This is the case that used to
    be wrong: the node went on advertising inference, and every run paid a
    probe and then failed."""
    monkeypatch.setattr(registration, "declared_capabilities", lambda: ["inference"])
    monkeypatch.setattr(inference, "endpoint_answers", lambda *a, **k: False)

    assert registration.capabilities() == []


def test_a_node_that_never_serves_models_is_not_probed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A gaming-only node should not pay a loopback timeout on every tick."""
    monkeypatch.setattr(registration, "declared_capabilities", lambda: ["gaming"])

    def fail(*args: object, **kwargs: object) -> Never:
        raise AssertionError("probed the endpoint on a node that declared no inference")

    monkeypatch.setattr(inference, "endpoint_answers", fail)

    assert registration.capabilities() == ["gaming"]


def test_registration_sends_what_is_offered_now_not_what_was_declared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The payload is the derived list. Sending the declared one would put the
    burden on the head to guess which half of it is currently true."""
    sent = {}

    monkeypatch.setattr(registration, "head_url", lambda: "http://homebox-core:8787")
    monkeypatch.setattr(registration, "addresses", lambda: ["192.168.1.155"])
    monkeypatch.setattr(registration, "gpu_description", lambda: None)
    monkeypatch.setattr(registration, "capabilities", lambda: ["gaming"])

    class Answer:
        status = 200

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *exc: object) -> bool:
            return False

    def capture(request: urllib.request.Request, timeout: float | None = None) -> Answer:
        assert isinstance(request.data, bytes)
        sent.update(json.loads(request.data))
        return Answer()

    monkeypatch.setattr(urllib.request, "urlopen", capture)
    registration.register_with_head()

    assert sent["capabilities"] == ["gaming"]
