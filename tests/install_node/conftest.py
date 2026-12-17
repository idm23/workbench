"""Guards for the node installer's tests."""

from pathlib import Path

import pytest

from workbench.node import steam


@pytest.fixture(autouse=True)
def no_steam_on_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whether Steam is installed is asked of the disk as well as PATH, so a
    test machine that happens to have Steam must not change any answer here."""
    monkeypatch.setattr(steam, "STEAM_BINARY", tmp_path / "no-steam-here")
