"""The model a node serves, and how long and how much to ask of it."""

import logging
import os

logger = logging.getLogger(__name__)


#: Where a local model answers, and what to ask it for. An OpenAI-compatible
#: URL rather than a vendor name, because Ollama, `llama-server` and vLLM all
#: speak it and the choice between them should not reach any code: swapping
#: one for another is a different value here, not a different backend.
#:
#: The default is loopback because that is the case needing no configuration
#: at all — a machine serving its own inference. A head reaching a worker node
#: sets this, or (once nodes are registered) learns it from one.
DEFAULT_INFERENCE_URL = "http://127.0.0.1:11434/v1"
#: The model the local backend asks for when nothing names another.
#:
#: Which model is not a matter of benchmarks, and this default has now been
#: changed twice on evidence. `qwen2.5-coder:7b` is the better coder on paper and
#: cannot drive a run at all: it writes every tool call as prose, so Ollama's
#: parser never sees one. `qwen3:8b` replaced it because it uses the tool-call
#: channel and completes a small task — and it was kept "for fitting rather than
#: for winning", since it fits an 8 GB card with room for context.
#:
#: That room turned out to be the problem. The context it fitted with was the
#: 4,096 tokens Ollama picks for a small card, which silently cost every long
#: run its task (see `DEFAULT_INFERENCE_CONTEXT_TOKENS`). Given a window a real
#: run needs, a dense 8B's cache no longer fits the card and it spills onto the
#: CPU, while `gpt-oss:20b` — a mixture of experts with a small cache — barely
#: notices. So on the 8 GB node this was built for, at 32k, measured on task 50:
#: `gpt-oss:20b` planned correctly four times in four; `qwen3:8b`, reading the
#: same files, was wrong or half-right both times and up to ten times slower.
#:
#: The cost is real and belongs in the open: 13 GB of weights, so a node needs
#: roughly 16 GB of GPU and system memory together, and a fresh node's install
#: pulls that much. A smaller machine should say so through
#: WORKBENCH_LOCAL_MODEL — `qwen3:8b` still passes the harness — see
#: docs/nodes.md.
DEFAULT_LOCAL_MODEL = "gpt-oss:20b"
#: How long one request to a local model may take. Generous compared to a
#: hosted API on purpose: a MoE with its experts offloaded to system RAM can
#: spend minutes on a single long turn, and a timeout that fires mid-run costs
#: the whole run rather than the turn.
DEFAULT_INFERENCE_TIMEOUT_SECONDS = 600
#: How much conversation a node's model server holds, in tokens. The single
#: most consequential number on a node, and for a long time nobody chose it.
#:
#: Ollama sizes its window from the GPU unless told otherwise, and on a card
#: under 24 GB that means 4,096 tokens — which one plan run passes by its fifth
#: turn. Past that it does not refuse; it drops the *oldest* messages to fit,
#: keeping the system prompt and discarding the task. So every local run long
#: enough to be useful went on working, fluently, without its instructions.
#: That one fact produced a plan about the wrong subject, a model asking
#: whether there had been a user query yet, and empty replies that failed
#: runs — all on the same task, and none looking like truncation.
#:
#: Measured on task 50 against the node: the transcript crossed 4,096 at turn
#: five and reached 7,555. With the whole transcript sent, a 4,096 window
#: evaluated 3,016 of its 7,480 tokens and the model answered with nothing; at
#: 16,384 it quoted the task's title back verbatim.
#:
#: 32k because gpt-oss's attention keeps its cache small, so the window costs
#: it almost no memory; a node whose model pays more for it can say so.
DEFAULT_INFERENCE_CONTEXT_TOKENS = 32_768


def inference_base_url() -> str:
    """The OpenAI-compatible endpoint the local backend talks to."""
    configured = os.environ.get("WORKBENCH_INFERENCE_URL", "").strip()
    return (configured or DEFAULT_INFERENCE_URL).rstrip("/")


def local_model_override() -> str | None:
    """The model this machine was explicitly told to use, if it was told.

    Separate from `local_model()` because "the operator chose this" and "nobody
    said, so here is the default" are different answers, and only the first
    should outrank what a worker node reports it actually has loaded. Without
    the distinction a head silently asks every node for its own default, which
    is a run that fails at the first request on any node holding anything else.
    """
    return os.environ.get("WORKBENCH_LOCAL_MODEL", "").strip() or None


def local_model() -> str:
    """Which model the local backend asks that endpoint for."""
    return local_model_override() or DEFAULT_LOCAL_MODEL


def inference_timeout_seconds() -> float:
    """How long to wait for the model server, in seconds."""
    raw = os.environ.get("WORKBENCH_INFERENCE_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return DEFAULT_INFERENCE_TIMEOUT_SECONDS
    try:
        return float(raw)
    except ValueError:
        logger.warning("WORKBENCH_INFERENCE_TIMEOUT_SECONDS is not a number: %r", raw)
        return DEFAULT_INFERENCE_TIMEOUT_SECONDS


def inference_context_tokens() -> int:
    """The context window a node tells its model server to use.

    Read on the node, where it is written into the model server's drop-in.
    A setting rather than a constant for the same reason `WORKBENCH_LOCAL_MODEL`
    is: what fits is a fact about one machine's memory.
    """
    raw = os.environ.get("WORKBENCH_INFERENCE_CONTEXT_TOKENS", "").strip()
    if not raw:
        return DEFAULT_INFERENCE_CONTEXT_TOKENS
    try:
        value = int(raw)
    except ValueError:
        logger.warning("WORKBENCH_INFERENCE_CONTEXT_TOKENS is not a number: %r", raw)
        return DEFAULT_INFERENCE_CONTEXT_TOKENS
    return value if value > 0 else DEFAULT_INFERENCE_CONTEXT_TOKENS
