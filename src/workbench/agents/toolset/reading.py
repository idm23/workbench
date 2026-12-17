"""The tools that look: listing, reading and searching files."""

import os
import subprocess
from pathlib import Path

from workbench.agents.toolset.records import (
    ToolContext,
    ToolOutcome,
    ToolResult,
    clip,
    integer,
    resolve,
)
from workbench.jsontypes import JsonObject

#: Directories never worth walking into or searching. Not a correctness
#: measure — a model can still `read_file` into any of them — but the
#: difference between a listing a small model can use and one that buries the
#: source tree under a virtualenv.
SKIPPED_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache"})
#: How long `search` may take before it is the thing that is stuck.
SEARCH_TIMEOUT_SECONDS = 30


def list_files(context: ToolContext, args: JsonObject) -> ToolOutcome:
    """List a directory, a few levels deep.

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
    target = resolve(context, str(args.get("path") or "."))
    if isinstance(target, ToolResult):
        return target
    if not target.is_dir():
        return ToolResult(f"{target} is not a directory.", is_error=True)

    root = context.worktree.resolve()
    depth = max(1, min(integer(args.get("depth") or 2), 6))
    lines: list[str] = []
    for current, dirnames, filenames in os.walk(target):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIPPED_DIRS)
        here = Path(current)
        if len(here.relative_to(target).parts) >= depth:
            # Named, not silently dropped. Listing only files meant a directory
            # holding nothing but directories vanished outright: `src/` holds
            # only `workbench/`, so at depth 1 a model was never told `src`
            # existed, and qwen3 spent a planning run guessing `app` and `runs`
            # at the top level. A trailing slash says "there is more in here".
            lines.extend(f"{(here / name).relative_to(root)}/" for name in dirnames)
            dirnames.clear()
        # Filtered out of the files too, not only the directories: inside a
        # worktree `.git` is a *file* holding a pointer to the real gitdir, so
        # a listing that only skipped directories showed it at the top of
        # every listing the agent ever asked for.
        for name in sorted(n for n in filenames if n not in SKIPPED_DIRS):
            lines.append(str((here / name).relative_to(root)))
        if len(lines) > 500:
            lines.append("… more files not listed; narrow the path or the depth.")
            break
    return ToolResult(clip("\n".join(lines) or "(no files)"))


def read_file(context: ToolContext, args: JsonObject) -> ToolOutcome:
    """Show a file, or a window of it, with line numbers.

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
    if not target.is_file():
        return ToolResult(f"{target} is not a file.", is_error=True)

    try:
        content = target.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return ToolResult(f"Could not read {target}: {exc}", is_error=True)

    lines = content.splitlines()
    offset = max(1, integer(args.get("offset") or args.get("line_start") or 1))
    requested = args.get("limit")
    if requested is None and args.get("line_end") is not None:
        # gpt-oss's own spelling is an inclusive range — see `_ALIASES`.
        requested = integer(args["line_end"]) - offset + 1
    limit = max(1, min(integer(requested or 400), 2000))
    window = lines[offset - 1 : offset - 1 + limit]
    # Numbered, because a model that can cite a line number can edit by it. The
    # gutter is `│`, not a tab: with a tab, gpt-oss read the separator as part
    # of the indentation and wrote tab-indented code into a file indented with
    # spaces. Whatever it copies back is stripped again — see `_ungutter`.
    numbered = "\n".join(f"{offset + i}{GUTTER}{line}" for i, line in enumerate(window))
    tail = ""
    if offset - 1 + limit < len(lines):
        remaining = len(lines) - (offset - 1 + limit)
        tail = f"\n… {remaining} more lines; read again with a later offset."
    return ToolResult(clip(numbered + tail) or "(empty file)")


def search(context: ToolContext, args: JsonObject) -> ToolOutcome:
    """Find a piece of text or a regular expression in the worktree's files.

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
    # `query` is gpt-oss's spelling, from the search tool it was trained with;
    # under a tight window it reached for it four times running and was told
    # only that a pattern was required. Same bargain as `_ALIASES`.
    pattern = str(args.get("pattern") or args.get("query") or "").strip()
    if not pattern:
        return ToolResult(
            "search needs `pattern`: the text or regular expression to find.", is_error=True
        )
    target = resolve(context, str(args.get("path") or "."))
    if isinstance(target, ToolResult):
        return target

    argv = ["grep", "-rnI", "--color=never"]
    argv += [f"--exclude-dir={name}" for name in sorted(SKIPPED_DIRS)]
    argv += ["-e", pattern, str(target)]
    try:
        # No shell: the pattern comes from a model, and `-e` keeps one that
        # starts with a dash from being read as an option.
        found = subprocess.run(
            argv, capture_output=True, text=True, timeout=SEARCH_TIMEOUT_SECONDS, check=False
        )
    except FileNotFoundError:
        return ToolResult("grep is not installed on this machine.", is_error=True)
    except subprocess.TimeoutExpired:
        return ToolResult(f"Search timed out after {SEARCH_TIMEOUT_SECONDS}s.", is_error=True)

    if found.returncode == 1:
        # The hint is for one specific mistake, made eleven times in one run:
        # `approve_plan.*?app\.py`, a symbol and a filename in one regex, as if
        # the pattern matched paths. It matches lines of text.
        return ToolResult(
            f"No matches for {pattern!r}. The pattern is matched against each line "
            "of file contents, not against file names — to look inside one file or "
            "directory, pass it as `path` and search for the text alone."
        )
    if found.returncode > 1:
        return ToolResult(clip(found.stderr or "Search failed."), is_error=True)
    root = context.worktree.resolve()
    relative = found.stdout.replace(f"{root}/", "")
    return ToolResult(clip(relative))


#: What separates a line number from the line in `read_file`'s output.
GUTTER = "│"
