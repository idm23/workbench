"""The tools a local model is handed, and the two things they must never do.

Most of what is here is ordinary — read a file, edit it, run a command — and
tested because a small model leans on the error messages to correct itself, so
the wording is part of the interface rather than decoration.

The two that are not ordinary: nothing may touch a path outside the worktree,
and the plan phase must not be able to reach a tool that writes even if it
asks for one by name.
"""

import json
import shutil
from pathlib import Path
from typing import Never

import pytest

from workbench.agents.tests.tools.calling import call
from workbench.agents.tools import _ALIASES, READ_ONLY_TOOLS, dispatch, tool_names_for, tools_for
from workbench.agents.toolset.records import MAX_OUTPUT_CHARS, ToolContext, ToolResult
from workbench.config.agent import agent_database
from workbench.database.states import RunPhase


def test_reading_a_file_numbers_its_lines(context: ToolContext) -> None:
    """`edit_file` matches on text, so a model that can cite a line number is
    one that can quote the right text back."""
    result = call(context, "read_file", path="src/app.py")

    assert isinstance(result, ToolResult)
    assert not result.is_error
    assert "1│def main():" in result.text


def test_reading_takes_a_window(context: ToolContext) -> None:
    """Reading takes a window."""
    result = call(context, "read_file", path="src/app.py", offset=2, limit=1)

    assert "2│    return 1" in result.text
    assert "def main" not in result.text


def test_a_long_file_says_where_it_was_cut(context: ToolContext, worktree: Path) -> None:
    """Text that stops with no marker is text the model treats as complete."""
    (worktree / "long.txt").write_text("\n".join(f"line {n}" for n in range(500)))

    result = call(context, "read_file", path="long.txt", limit=10)

    assert "more lines; read again with a later offset" in result.text


def test_output_is_bounded(context: ToolContext, worktree: Path) -> None:
    """Every result is both a row kept forever and a slice of a small context
    window. The window is the tighter of the two."""
    (worktree / "huge.txt").write_text("x" * (MAX_OUTPUT_CHARS * 3))

    result = call(context, "read_file", path="huge.txt")

    assert len(result.text) < MAX_OUTPUT_CHARS * 2
    assert "truncated" in result.text


def test_listing_skips_the_git_directory(context: ToolContext) -> None:
    """Not correctness — the difference between a listing a 7B model can use
    and one buried under object files."""
    result = call(context, "list_files", path=".", depth=3)

    assert "src/app.py" in result.text
    assert ".git" not in result.text


def test_listing_skips_the_git_pointer_file_in_a_worktree(
    context: ToolContext, worktree: Path
) -> None:
    """Every worktree looks like this: `git worktree add` writes `.git` as a
    file pointing at the real gitdir, not as a directory. Filtering only
    directories put it at the top of every listing the agent asked for."""
    shutil.rmtree(worktree / ".git")
    (worktree / ".git").write_text("gitdir: /elsewhere/.git/worktrees/task-1\n")

    result = call(context, "list_files", path=".", depth=2)

    assert ".git" not in result.text
    assert "README.md" in result.text


def test_search_finds_matches_and_reports_none(context: ToolContext) -> None:
    """Search finds matches and reports none."""
    found = call(context, "search", pattern="def main")
    missing = call(context, "search", pattern="def nonexistent_thing")

    assert "src/app.py" in found.text
    assert missing.text.startswith("No matches for 'def nonexistent_thing'.")
    assert not missing.is_error  # finding nothing is an answer, not a failure


def test_a_command_reports_its_exit_code(context: ToolContext) -> None:
    """A command reports its exit code."""
    result = call(context, "run_command", command="echo hello")

    assert "[exit 0]" in result.text
    assert "hello" in result.text


def test_a_command_cannot_reach_this_instances_database(
    context: ToolContext, tmp_path: Path
) -> None:
    """`alembic upgrade head` in a worktree must not migrate production (#87)."""
    result = call(context, "run_command", command='echo "db=$WORKBENCH_DB"')

    assert f"db={tmp_path / 'data' / 'workbench.db'}" not in result.text
    assert f"db={agent_database(context.worktree)}" in result.text


def test_a_failing_command_is_information_not_a_tool_error(context: ToolContext) -> None:
    """A red test is an answer to the question the model asked. Marking it an
    error invites a retry loop over something that is legitimately failing."""
    result = call(context, "run_command", command="exit 3")

    assert "[exit 3]" in result.text
    assert not result.is_error


def test_a_command_runs_in_the_worktree(context: ToolContext, worktree: Path) -> None:
    """A command runs in the worktree."""
    result = call(context, "run_command", command="pwd")

    assert str(worktree.resolve()) in result.text


def test_a_command_that_hangs_is_stopped(context: ToolContext) -> None:
    """A command that hangs is stopped."""
    result = call(context, "run_command", command="sleep 5", timeout=1)

    assert result.is_error
    assert "timed out" in result.text


def test_writing_then_reading_a_file(context: ToolContext, worktree: Path) -> None:
    """Writing then reading a file."""
    written = call(context, "write_file", path="src/new.py", content="x = 1\n")

    assert not written.is_error
    assert (worktree / "src" / "new.py").read_text() == "x = 1\n"


def test_editing_replaces_exact_text(context: ToolContext, worktree: Path) -> None:
    """Editing replaces exact text."""
    result = call(context, "edit_file", path="src/app.py", old_text="return 1", new_text="return 2")

    assert not result.is_error
    assert "return 2" in (worktree / "src" / "app.py").read_text()


def test_editing_text_that_is_not_there_says_to_quote_it_exactly(context: ToolContext) -> None:
    """The commonest failure of a small model, and it recovers when told."""
    result = call(context, "edit_file", path="src/app.py", old_text="return 9", new_text="x")

    assert result.is_error
    assert "quote it exactly" in result.text


def test_an_ambiguous_edit_is_refused_with_the_count(context: ToolContext, worktree: Path) -> None:
    """An ambiguous edit is refused with the count."""
    (worktree / "twice.py").write_text("a = 1\na = 1\n")

    result = call(context, "edit_file", path="twice.py", old_text="a = 1", new_text="a = 2")

    assert result.is_error
    assert "appears 2 times" in result.text
    assert (worktree / "twice.py").read_text() == "a = 1\na = 1\n"


def test_an_ambiguous_edit_goes_through_when_asked(context: ToolContext, worktree: Path) -> None:
    """An ambiguous edit goes through when asked."""
    (worktree / "twice.py").write_text("a = 1\na = 1\n")

    result = call(
        context, "edit_file", path="twice.py", old_text="a = 1", new_text="a = 2", replace_all=True
    )

    assert not result.is_error
    assert (worktree / "twice.py").read_text() == "a = 2\na = 2\n"


def test_a_path_outside_the_worktree_is_refused(context: ToolContext, tmp_path: Path) -> None:
    """Not the security boundary — that is the unprivileged account — but a
    model that wanders into the deployment is a realistic failure of a small
    one, and refusing by construction is cheaper than noticing afterwards."""
    outside = call(context, "write_file", path="../escaped.py", content="x = 1")

    assert outside.is_error
    assert "outside the worktree" in outside.text
    assert not (tmp_path / "escaped.py").exists()


def test_an_absolute_path_outside_the_worktree_is_refused(context: ToolContext) -> None:
    """An absolute path outside the worktree is refused."""
    result = call(context, "read_file", path="/etc/passwd")

    assert result.is_error
    assert "outside the worktree" in result.text


def test_a_symlink_out_of_the_worktree_is_refused(
    context: ToolContext, worktree: Path, tmp_path: Path
) -> None:
    """`resolve()` before comparing, so `..` and a symlink are one case."""
    secret = tmp_path / "secret.txt"
    secret.write_text("shh")
    (worktree / "link.txt").symlink_to(secret)

    result = call(context, "read_file", path="link.txt")

    assert result.is_error


def test_the_plan_phase_is_given_no_tool_that_writes() -> None:
    """The Claude adapter gets read-only planning from the SDK's plan mode.
    Here it is the absence of the tools, which is the stronger guarantee: there
    is nothing to bypass."""
    offered = tool_names_for(RunPhase.PLAN)

    assert "run_command" not in offered
    assert "write_file" not in offered
    assert "edit_file" not in offered
    assert "submit_plan" in offered


def test_the_plan_phase_refuses_a_writing_tool_it_was_never_offered(
    context: ToolContext, worktree: Path
) -> None:
    """A model that hallucinates a tool must not get one because the
    dispatcher was more permissive than the schema it was handed."""
    result = dispatch(RunPhase.PLAN, "run_command", {"command": "touch escaped"}, context)

    assert isinstance(result, ToolResult)
    assert result.is_error
    assert "not available in this phase" in result.text
    assert not (worktree / "escaped").exists()


def test_an_unknown_tool_lists_what_there_is(context: ToolContext) -> None:
    """An unknown tool lists what there is."""
    result = call(context, "invent_a_tool")

    assert result.is_error
    assert "list_files" in result.text


def test_a_crashing_tool_is_reported_rather_than_raised(
    context: ToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tool that throws is the model's problem to route around, not the
    run's to die of."""
    from workbench.agents import tools

    def explode(*args: object, **kwargs: object) -> Never:
        raise RuntimeError("boom")

    monkeypatch.setitem(
        tools.TOOLS,
        "read_file",
        tools.TOOLS["read_file"].__class__(
            name="read_file",
            description="",
            parameters={},
            handler=explode,
        ),
    )

    result = call(context, "read_file", path="src/app.py")

    assert result.is_error
    assert "boom" in result.text


def test_the_schemas_are_what_chat_completions_expects() -> None:
    """Sent verbatim to the endpoint, so a wrong shape is a run that fails at
    the first request with a message from someone else's server."""
    schemas = tools_for(RunPhase.EXECUTE)

    assert all(schema["type"] == "function" for schema in schemas)
    assert all("name" in schema["function"] for schema in schemas)
    # Serialisable, because that is what actually goes over the wire.
    assert json.loads(json.dumps(schemas))


# --- Names a model reaches for -------------------------------------------------


def test_open_file_is_understood_as_read_file(context: ToolContext) -> None:
    """gpt-oss's own spelling, asked for fourteen times in two planning runs."""
    result = call(
        context, "open_file", phase=RunPhase.PLAN, path="src/app.py", line_start=2, line_end=2
    )

    assert not result.is_error
    assert "2│    return 1" in result.text
    assert "def main" not in result.text


def test_view_file_is_understood_too(context: ToolContext) -> None:
    """`view_file` is taken to mean `read_file`."""
    assert not call(context, "view_file", phase=RunPhase.PLAN, path="src/app.py").is_error


def test_every_alias_is_read_only() -> None:
    """The gate runs on the resolved name, so this is what keeps a spelling
    from ever reaching a tool that writes."""
    assert set(_ALIASES.values()) <= set(READ_ONLY_TOOLS)


def test_a_directory_beyond_the_depth_is_named_not_dropped(
    context: ToolContext, worktree: Path
) -> None:
    """`src/` holds only `workbench/`, and listing files alone made it vanish:
    a model at depth 1 was never told the code existed."""
    (worktree / "src" / "pkg" / "deep").mkdir(parents=True)
    (worktree / "src" / "pkg" / "deep" / "mod.py").write_text("x = 1\n")

    listing = call(context, "list_files", path=".", depth=1).text.splitlines()

    assert "src/app.py" in listing
    assert "src/pkg/" in listing


def test_no_matches_says_what_a_pattern_matches(context: ToolContext) -> None:
    """A symbol and a filename in one regex returns nothing, forever, unless
    something says the pattern is matched against lines of text."""
    result = call(context, "search", pattern=r"main.*?app\.py")

    assert "not against file names" in result.text
    assert "path" in result.text


def test_query_is_understood_as_the_search_pattern(context: ToolContext) -> None:
    """gpt-oss's own spelling, sent four times in a row under pressure."""
    result = dispatch(RunPhase.PLAN, "search", {"query": "def main"}, context)

    assert isinstance(result, ToolResult)
    assert "src/app.py" in result.text
