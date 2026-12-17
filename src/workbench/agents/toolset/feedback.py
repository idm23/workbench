"""What an edit did, told to the model: new syntax errors, the lines around it, lines lost."""

from pathlib import Path

from workbench.agents.toolset.reading import GUTTER


def broken_python(target: Path, before: str | None, after: str) -> str | None:
    """A syntax error this change would introduce into a Python file, if any.

    Refused before it is written, because the alternative is what happened: an
    edit that "succeeded" by inserting tab-indented lines into a space-indented
    function, left for tests the run never reached to find. A file that did not
    compile *before* is not held to it, or one bad edit would lock the model out
    of repairing its own mistake.

    Parameters
    ----------
    target : Path
        The file.
    before : str | None
        What it held, or `None` if it is new.
    after : str
        What it would hold.

    Returns
    -------
    str | None
        The error, or `None`.
    """
    if target.suffix != ".py":
        return None
    if before is not None:
        try:
            compile(before, str(target), "exec")
        except SyntaxError:
            return None
    try:
        compile(after, str(target), "exec")
    except SyntaxError as exc:
        return f"line {exc.lineno}: {exc.msg}"
    return None


def around(content: str, first: int, last: int) -> str:
    """The edited lines with a little context, numbered, so the model can check.

    Parameters
    ----------
    content : str
        The file as it now is.
    first : int
        The first edited line.
    last : int
        The last edited line.

    Returns
    -------
    str
        The numbered lines.
    """
    lines = content.split("\n")
    lo, hi = max(0, first - 2), min(len(lines), last + 2)
    return "\n".join(f"{i + 1}{GUTTER}{lines[i]}" for i in range(lo, hi))


def removed(before: str, after: str) -> list[str]:
    """Lines of real content that were in the file and no longer are.

    Compared as multisets of stripped, non-blank lines, so moving a line or
    re-indenting it does not count — only content that has gone. Run 69
    replaced seventeen lines with five and deleted a column definition that
    way: still valid Python, so nothing refused it, and nothing said so.

    Parameters
    ----------
    before : str
        What the file held.
    after : str
        What it holds now.

    Returns
    -------
    list[str]
        The lines that are gone.
    """
    remaining: dict[str, int] = {}
    for line in after.split("\n"):
        if line.strip():
            remaining[line.strip()] = remaining.get(line.strip(), 0) + 1
    gone = []
    for line in before.split("\n"):
        key = line.strip()
        if not key:
            continue
        if remaining.get(key):
            remaining[key] -= 1
        else:
            gone.append(key)
    return gone
