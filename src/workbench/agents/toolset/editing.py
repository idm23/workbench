"""The tools that write: whole files, and replacements inside one."""

import re

from workbench.agents.toolset.feedback import around, broken_python, removed
from workbench.agents.toolset.patches import apply_patch
from workbench.agents.toolset.records import ToolContext, ToolOutcome, ToolResult, integer, resolve
from workbench.jsontypes import JsonObject

#: Line-number gutters a model copies back from `read_file`. Two strengths,
#: because the two halves of an edit are different kinds of text.
#:
#: Quoted text only has to *find* something, so any retyping is accepted —
#: including a bare number followed by spaces, which is what a tab gutter
#: became when gpt-oss typed it back. Replacement text is *content*, so only a
#: gutter that cannot be mistaken for indentation is removed: this tool's `│`,
#: or a tab. A bare number alone is how a blank line looks in either.
_LOOSE_GUTTER = re.compile(r"^\s*\d+(?:│|\t|: |\| | +|$)")
_EXACT_GUTTER = re.compile(r"^\s*\d+(?:│|\t|$)")
_STILL_NUMBERED = re.compile(r"^\s*\d+\s")
#: A leading `+` on every line: new code written as the added half of a diff.
#: gpt-oss did it for every new test it wrote in run 74.
_DIFF_ADDITION = re.compile(r"^\+")
#: How far from the line a model names its quoted text may actually be, and
#: still count as the text it meant. Enough for a line number that drifted
#: after an earlier edit; not enough to reach a different function — which is
#: where "nearest occurrence" alone went when run 74's edit was replayed.
_LINE_SLACK = 3
#: Below this many lines a whole-file rewrite is ordinary, not a warning sign.
_REWRITE_GRACE_LINES = 20


def _ungutter(text: str, pattern: re.Pattern[str]) -> str:
    """Remove a pasted line-number gutter — only when *every* line carries one.

    The all-lines rule is what keeps real code that starts with a number from
    being mangled. gpt-oss pasted `738\t    if proposed:` back five times in one
    run; each of those edits failed on the gutter, not on the code.
    """
    lines = text.split("\n")
    body = [line for line in lines if line.strip()]
    if not body or not all(pattern.match(line) for line in body):
        return text
    return "\n".join(pattern.sub("", line, count=1) for line in lines)


def _locate(content: str, old: str, near: int | None) -> tuple[int, int] | str:
    """Find quoted lines ignoring indentation: (first, end) line indexes, or why not.

    Locating only — the replacement is then used exactly as sent. An earlier
    version re-indented it to match, and turned an inconsistently indented
    quote into `return` *inside* a loop: code that compiled, and would have
    created one subtask and stopped. A refusal is better than that.
    """
    wanted = [line.strip() for line in old.strip("\n").split("\n")]
    lines = content.split("\n")
    stripped = [line.strip() for line in lines]
    hits = [
        i for i in range(len(lines) - len(wanted) + 1) if stripped[i : i + len(wanted)] == wanted
    ]
    if not hits:
        return (
            "That text is not in the file. Read it again and quote it exactly, "
            "or pass line_start and line_end instead."
        )
    if len(hits) > 1:
        places = ", ".join(str(i + 1) for i in hits[:5])
        if near is None:
            return f"That text appears at lines {places}. Pass line_start to say which."
        hits.sort(key=lambda i: abs(i - near))
        if abs(hits[0] - near) > _LINE_SLACK:
            return f"That text is not at line {near + 1}; it appears at lines {places}."
    return hits[0], hits[0] + len(wanted)


def write_file(context: ToolContext, args: JsonObject) -> ToolOutcome:
    """Write a whole file, creating it if it is not there.

    Parameters
    ----------
    context : ToolContext
        The run the tool is called from.
    args : JsonObject
        The arguments the model gave.

    Returns
    -------
    ToolOutcome
        What to tell the model, or how the run ends.
    """
    target = resolve(context, str(args.get("path") or ""))
    if isinstance(target, ToolResult):
        return target
    content = args.get("content")
    if not isinstance(content, str):
        return ToolResult("`content` must be a string.", is_error=True)

    before: str | None = None
    if target.is_file():
        try:
            before = target.read_text(encoding="utf-8")
        except OSError:
            before = None
    if before is not None:
        had, would = len(before.splitlines()), len(content.splitlines())
        # gpt-oss meant to add one test to a 1,637-line file and wrote the test
        # as the whole file. Nobody wants that rewrite.
        if had > _REWRITE_GRACE_LINES and would < had // 2:
            return ToolResult(
                f"Refused: {target.relative_to(context.worktree.resolve())} has {had} lines "
                f"and this would replace all of them with {would}. write_file replaces the "
                f"whole file. To add to it, use edit_file with line_start={had + 1} and your "
                "new lines as new_text; to change part of it, use edit_file.",
                is_error=True,
            )
    if (broken := broken_python(target, before, content)) is not None:
        return ToolResult(f"Not written — it would not compile: {broken}.", is_error=True)

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    except OSError as exc:
        return ToolResult(f"Could not write {target}: {exc}", is_error=True)
    lines = len(content.splitlines())
    return ToolResult(f"Wrote {target.relative_to(context.worktree.resolve())} ({lines} lines).")


def _replace_lines(content: str, first: int, end: int, new: str) -> str:
    """Lines [first, end) replaced by `new`, keeping the file's final newline."""
    trailing = content.endswith("\n")
    lines = (content[:-1] if trailing else content).split("\n")
    replacement = (new[:-1] if new.endswith("\n") else new).split("\n")
    lines[first : min(end, len(lines))] = replacement
    return "\n".join(lines) + ("\n" if trailing else "")


def edit_file(context: ToolContext, args: JsonObject) -> ToolOutcome:
    """Change part of a file, by quoting it or by naming its lines.

    Two ways in, because two models edit two ways. Quoting (`old_text`) stays
    the default. Naming lines (`line_start`, `line_end`) is how gpt-oss edits —
    it sent a line range in all eight edits of one run, and refusing it cost
    that run most of its turns.

    Parameters
    ----------
    context : ToolContext
        The run the tool is called from.
    args : JsonObject
        The arguments the model gave.

    Returns
    -------
    ToolOutcome
        What to tell the model, or how the run ends.
    """
    if isinstance(args.get("patch"), str):
        # gpt-oss's own format, sent here more often than to apply_patch.
        return apply_patch(context, args)
    target = resolve(context, str(args.get("path") or ""))
    if isinstance(target, ToolResult):
        return target
    new = args.get("new_text", args.get("content"))
    if not isinstance(new, str):
        return ToolResult("`new_text` must be a string.", is_error=True)
    if not target.is_file():
        return ToolResult(f"{target} is not a file.", is_error=True)
    try:
        content = target.read_text(encoding="utf-8")
    except OSError as exc:
        return ToolResult(f"Could not read {target}: {exc}", is_error=True)

    new = _ungutter(_ungutter(new, _DIFF_ADDITION), _EXACT_GUTTER)
    body = [line for line in new.split("\n") if line.strip()]
    if body and all(_STILL_NUMBERED.match(line) for line in body):
        return ToolResult(
            "new_text starts every line with a line number. Send only the code, "
            "without the numbers read_file shows.",
            is_error=True,
        )

    try:
        near = integer(args["line_start"]) - 1 if args.get("line_start") is not None else None
        end_line = integer(args.get("line_end") or args["line_start"]) if near is not None else 0
    except TypeError, ValueError:
        return ToolResult("line_start and line_end must be line numbers.", is_error=True)

    old = args.get("old_text")
    if isinstance(old, str) and old.strip():
        count = content.count(old)
        replace_all = bool(args.get("replace_all"))
        if count > 1 and not replace_all:
            starts = [i for i in range(len(content)) if content.startswith(old, i)]
            if near is None:
                lines = ", ".join(str(content.count("\n", 0, i) + 1) for i in starts[:6])
                # replace_all is deliberately not offered as the way out. Run 74
                # was told "or pass replace_all", took it, and changed three
                # functions' signatures when it meant one.
                return ToolResult(
                    f"That text appears {count} times, at lines {lines}. Pass line_start "
                    "to say which one, or quote more of the surrounding lines.",
                    is_error=True,
                )
            # Which occurrence was meant is exactly what line_start says. Run 74
            # quoted a repeated parameter line *and* named its line, and was
            # refused four times for being ambiguous.
            index = min(starts, key=lambda i: abs(content.count("\n", 0, i) - near))
            first = content.count("\n", 0, index)
            if abs(first - near) > _LINE_SLACK:
                lines = ", ".join(str(content.count("\n", 0, i) + 1) for i in starts[:6])
                return ToolResult(
                    f"That text is not at line {near + 1}; it appears at lines {lines}. "
                    "Read the file again and name the line it is on.",
                    is_error=True,
                )
            updated = content[:index] + new + content[index + len(old) :]
        elif count:
            index = content.index(old)
            updated = content.replace(old, new) if replace_all else content.replace(old, new, 1)
            first = content.count("\n", 0, index)
        else:
            found = _locate(content, _ungutter(old, _LOOSE_GUTTER), near)
            if isinstance(found, str):
                return ToolResult(found, is_error=True)
            first, end = found
            updated = _replace_lines(content, first, end, new)
    elif near is not None:
        total = len(content.splitlines())
        if near < 0 or near > total or end_line < near:
            return ToolResult(
                f"Lines {near + 1} to {end_line} are outside the file, which has {total} "
                f"lines. Use line_start={total + 1} to add to the end.",
                is_error=True,
            )
        first = near
        updated = _replace_lines(content, near, end_line, new)
    else:
        return ToolResult(
            "Say what to change: old_text to quote it, or line_start and line_end to "
            "name its lines.",
            is_error=True,
        )

    if (broken := broken_python(target, content, updated)) is not None:
        return ToolResult(
            f"Not applied — the file would no longer compile: {broken}. Check the "
            "indentation matches the lines around it.",
            is_error=True,
        )
    try:
        target.write_text(updated, encoding="utf-8")
    except OSError as exc:
        return ToolResult(f"Could not write {target}: {exc}", is_error=True)
    where = target.relative_to(context.worktree.resolve())
    last = first + new.count("\n") + 1
    report = f"Edited {where}.\n{around(updated, first, last)}"
    if gone := removed(content, updated):
        shown = "\n".join(f"  {line}" for line in gone[:8])
        more = f"\n  … and {len(gone) - 8} more" if len(gone) > 8 else ""
        report += (
            f"\n\nThese lines are no longer in the file — make sure that was meant:\n{shown}{more}"
        )
    return ToolResult(report)
