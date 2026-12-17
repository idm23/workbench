"""Setting up a node that serves a model: the server's settings, the pull and the driver."""

import shutil

import pytest

from workbench.node import inference
from workbench.setup import system
from workbench.setup.system import InstallError


def test_the_drop_in_binds_every_interface(monkeypatch: pytest.MonkeyPatch) -> None:
    """The head reaches its node over the LAN and, failing that, the tailnet.
    OLLAMA_HOST takes one address, so binding both means binding all."""
    rendered = inference._drop_in()

    assert "OLLAMA_HOST=0.0.0.0:11434" in rendered
    assert "[Service]" in rendered
    assert "OLLAMA_KEEP_ALIVE" in rendered


def test_the_drop_in_gives_the_model_a_real_context_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Left alone, Ollama picks 4,096 on a card under 24 GB and drops a run's
    task once the conversation outgrows it — silently, and with no error."""
    monkeypatch.delenv("WORKBENCH_INFERENCE_CONTEXT_TOKENS", raising=False)

    assert "OLLAMA_CONTEXT_LENGTH=32768" in inference._drop_in()


def test_a_node_can_choose_its_own_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """A node can choose its own window."""
    monkeypatch.setenv("WORKBENCH_INFERENCE_CONTEXT_TOKENS", "16384")

    assert "OLLAMA_CONTEXT_LENGTH=16384" in inference._drop_in()


def test_a_nonsense_window_falls_back_rather_than_breaking_the_unit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A nonsense window falls back rather than breaking the unit."""
    monkeypatch.setenv("WORKBENCH_INFERENCE_CONTEXT_TOKENS", "lots")

    assert "OLLAMA_CONTEXT_LENGTH=32768" in inference._drop_in()


def test_the_drop_in_says_it_is_generated() -> None:
    """Someone will edit it on the machine, and it is rewritten on deploy."""
    assert "overwritten" in inference._drop_in()


def test_no_systemd_skips_the_server_rather_than_failing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A container has nothing to manage and nothing to start. The install
    still has to finish and say what a real node would have got — this is the
    path `scripts/test_fresh_install.py` takes."""
    monkeypatch.setattr(system, "systemd_is_running", lambda: False)
    monkeypatch.setattr(
        system, "run", lambda *a, **k: pytest.fail("it tried to install Ollama anyway")
    )

    with caplog.at_level("INFO"):
        assert inference.install_inference_server() is False

    assert "Skipping the model server" in caplog.text


def test_a_failed_ollama_install_names_the_command_to_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """The one genuinely fatal step: without a server there is no node."""

    class Failed:
        returncode = 1
        stdout = ""
        stderr = "curl: (7) failed to connect"

    monkeypatch.setattr(system, "systemd_is_running", lambda: True)
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(system, "run", lambda *a, **k: Failed())

    with pytest.raises(InstallError) as raised:
        inference.install_inference_server()

    assert "ollama.com/install.sh" in str(raised.value)


def test_a_model_that_will_not_pull_is_a_warning_not_a_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The node is installed either way, and the fix is one command — better
    said here than by a run failing days later."""

    class Failed:
        returncode = 1
        stdout = ""
        stderr = "no space left on device"

    monkeypatch.setenv("WORKBENCH_LOCAL_MODEL", "qwen2.5-coder:7b")
    monkeypatch.setattr(system, "run", lambda *a, **k: Failed())

    with caplog.at_level("INFO"):
        inference.pull_model()

    assert "ollama pull qwen2.5-coder:7b" in caplog.text


def test_a_missing_driver_is_reported_with_the_command(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Never a failure: a node with no GPU still serves, on the CPU, slowly.
    What it must not be is silent about why."""
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    with caplog.at_level("INFO"):
        inference.check_gpu()

    assert "run on the CPU" in caplog.text
    assert "ubuntu-drivers install" in caplog.text
