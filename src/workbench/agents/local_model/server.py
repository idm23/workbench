"""The model server: reaching it, and whether it has the model."""

import httpx

from workbench.agents.protocol import CREDENTIAL_LOCAL, CREDENTIAL_UNKNOWN, CredentialStatus
from workbench.config.inference import inference_base_url, inference_timeout_seconds, local_model

BACKEND_NAME = "local"
#: How long the credential probe waits. It runs on a page render path, so it
#: has to fail fast when nothing is listening.
PROBE_TIMEOUT_SECONDS = 5.0


def http_client(base_url: str | None = None) -> httpx.AsyncClient:
    """The connection to the model server.

    A function rather than an inline constructor so a test can hand back one
    wired to a transport instead of a socket — the same reason the Claude
    adapter keeps `_cli_path()` separate from the code that uses it.

    Parameters
    ----------
    base_url : str | None, default None
        The server's address; the configured one when omitted.

    Returns
    -------
    httpx.AsyncClient
        The client.
    """
    return httpx.AsyncClient(
        base_url=base_url or inference_base_url(), timeout=inference_timeout_seconds()
    )


def probe_client() -> httpx.Client:
    """The short-lived connection the credential check uses. Separate from
    `http_client` because it is synchronous and must fail fast: it runs while a
    page is rendering."""
    return httpx.Client(base_url=inference_base_url(), timeout=PROBE_TIMEOUT_SECONDS)


def server_status() -> CredentialStatus:
    """Whether the model server answers, and has the configured model."""
    base = inference_base_url()
    host = httpx.URL(base).netloc.decode() or base
    wanted = local_model()

    try:
        with probe_client() as probe:
            response = probe.get("/models")
            response.raise_for_status()
            payload = response.json()
    except httpx.ConnectError:
        return CredentialStatus(
            backend=BACKEND_NAME,
            logged_in=False,
            method=CREDENTIAL_LOCAL,
            detail=(
                f"No model server answered at {base}. Start one on this machine, "
                "or point WORKBENCH_INFERENCE_URL at the node serving it."
            ),
        )
    except (httpx.HTTPError, ValueError) as exc:
        return CredentialStatus(
            backend=BACKEND_NAME,
            logged_in=False,
            method=CREDENTIAL_UNKNOWN,
            detail=f"The model server at {base} did not answer usefully: {exc}",
        )

    served = [
        str(item.get("id"))
        for item in (payload.get("data") or [])
        if isinstance(item, dict) and item.get("id")
    ]
    # A served name may carry a tag the configured name omits
    # (`qwen2.5-coder:7b` vs `qwen2.5-coder:7b-instruct-q4_K_M`), so a
    # prefix match is the honest test rather than equality.
    if not any(name == wanted or name.startswith(f"{wanted}:") for name in served):
        available = ", ".join(served) or "none"
        return CredentialStatus(
            backend=BACKEND_NAME,
            logged_in=False,
            method=CREDENTIAL_LOCAL,
            account=host,
            detail=(
                f"{host} is serving {available}, but not {wanted}. Pull it there "
                f"(`ollama pull {wanted}`) or set WORKBENCH_LOCAL_MODEL to one it has."
            ),
        )
    return CredentialStatus(
        backend=BACKEND_NAME,
        logged_in=True,
        method=CREDENTIAL_LOCAL,
        account=host,
        detail=f"Serving {wanted} at {host}. Nothing to bill and nothing to expire.",
    )
