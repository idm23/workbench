"""The credential files the agent's login is read from."""

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

# Every payload below is a real recording of `claude auth status --json` rather
# than a guess at its shape, because the whole value of this check is that it
# distinguishes cases nobody would think to invent — notably an API key, which
# reports itself as a perfectly good login.

SIGNED_IN = {
    "loggedIn": True,
    "authMethod": "claude.ai",
    "apiProvider": "firstParty",
    "email": "someone@example.com",
    "orgName": "someone@example.com's Organization",
    "subscriptionType": "pro",
}


# `auth status` reports which account and by what method, and both stay true
# for weeks after the credential itself has stopped working. The window below
# is the other half, and the reason it is read at all: on the real server a
# perfectly good `claude.ai` report sat next to every run failing on a 401.


def a_credentials_file(home: Path, **oauth: int | str | None) -> Path:
    """Write a login's credential file under a home directory."""
    directory = home / ".claude"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / ".credentials.json"
    path.write_text(json.dumps({"claudeAiOauth": oauth}))
    return path


def in_hours(hours: float) -> int:
    """A moment, in the milliseconds the credential file actually stores."""
    return int((datetime.now(UTC) + timedelta(hours=hours)).timestamp() * 1000)


class FakeProbe:
    """Stands in for the CLI. Records the environment it was handed, which is
    the only way to assert on the thing that matters most here."""

    def __init__(
        self, stdout: str = "", returncode: int = 0, raises: Exception | None = None
    ) -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.raises = raises
        self.env: dict[str, str] = {}
        self.argv: list[str] = []

    def __call__(
        self, argv: list[str], *, env: dict[str, str] | None = None, **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        """Record the command and its environment, then answer as the test asked."""
        self.argv = argv
        self.env = env or {}
        if self.raises is not None:
            raise self.raises
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, "")
