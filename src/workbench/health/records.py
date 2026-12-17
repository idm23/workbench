"""A check's answer: what was asked, what was found and what to do about it."""

from dataclasses import dataclass
from enum import StrEnum


class CheckState(StrEnum):
    OK = "ok"
    WARN = "warn"
    FAIL = "fail"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Check:
    """One question, its answer, and what to do about it."""

    #: Stable across releases and phrasings, because this is what the web
    #: banner selects on and what a person greps a journal for. The title may
    #: be reworded freely; this may not.
    key: str

    title: str
    state: CheckState
    detail: str

    #: Argv a person can run, joined for display. None when there is nothing
    #: to run — either because the check passed, or because the fix is a
    #: decision rather than a command.
    fix: str | None = None

    @property
    def failed(self) -> bool:
        """Only `FAIL` sets the exit code. See the module docstring."""
        return self.state is CheckState.FAIL
