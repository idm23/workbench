"""What the doctor's tests share: scripted answers from commands, credentials and GitHub."""

import pwd
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path


def answer(
    stdout: str = "", returncode: int = 0
) -> Callable[..., subprocess.CompletedProcess[str]]:
    """A stand-in for one probe's completed process."""

    def run(argv: Sequence[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, returncode, stdout, "")

    return run


def account(home: Path) -> pwd.struct_passwd:
    """A passwd entry pointing at a temporary directory."""

    real = pwd.getpwuid(0)
    return pwd.struct_passwd(
        (
            real.pw_name,
            real.pw_passwd,
            real.pw_uid,
            real.pw_gid,
            real.pw_gecos,
            str(home),
            real.pw_shell,
        )
    )
