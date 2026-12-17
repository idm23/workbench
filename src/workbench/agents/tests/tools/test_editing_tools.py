"""Edits a model can actually make, and seeing what they did."""

from pathlib import Path

import pytest

from workbench.agents.tests.tools.calling import call
from workbench.agents.toolset.records import ToolContext, clip_output

# Every case here is a call gpt-oss really made in run 66, which read the right
# code and then spent fifteen turns failing to change it — and, when a change
# finally went through, inserted tabs into a space-indented function and wiped
# a 1,637-line test file.

LOOP = (
    "def approve(items):\n"
    "    if items:\n"
    "        for item in items:\n"
    "            make(item)\n"
    "        return 'made'\n"
    "    return 'none'\n"
)


@pytest.fixture
def loop_file(worktree: Path) -> Path:
    """A file with a loop in it, to edit."""
    path = worktree / "src" / "loop.py"
    path.write_text(LOOP, encoding="utf-8")
    return path


# --- Edits a model can actually make -------------------------------------------


def test_a_pasted_gutter_is_removed_from_the_replacement(
    context: ToolContext, loop_file: Path
) -> None:
    """A pasted gutter is removed from the replacement."""
    result = call(
        context,
        "edit_file",
        path="src/loop.py",
        old_text="        return 'made'",
        new_text="5\t        finish()\n6\t        return 'made'",
    )

    assert not result.is_error, result.text
    assert "        finish()\n        return 'made'" in loop_file.read_text()


def test_a_replacement_still_carrying_line_numbers_is_refused(
    context: ToolContext, loop_file: Path
) -> None:
    """A number followed by spaces cannot be told apart from indentation, so
    it is refused with a reason rather than guessed at."""
    result = call(
        context,
        "edit_file",
        path="src/loop.py",
        old_text="        return 'made'",
        new_text="5        return 'done'",
    )

    assert result.is_error
    assert "line number" in result.text
    assert loop_file.read_text() == LOOP


def test_a_quote_with_a_retyped_gutter_still_finds_its_lines(
    context: ToolContext, loop_file: Path
) -> None:
    """Run 66's edit #3: the quote's gutter was retyped as spaces, a blank line
    became a bare number, and the replacement was correct under a tab gutter."""
    result = call(
        context,
        "edit_file",
        path="src/loop.py",
        old_text="3        for item in items:\n4            make(item)\n5        return 'made'",
        new_text=(
            "3\t        for item in items:\n4\t            make(item)\n"
            "5\t        finish()\n6\t        return 'made'"
        ),
    )

    assert not result.is_error, result.text
    assert (
        "            make(item)\n        finish()\n        return 'made'" in loop_file.read_text()
    )


def test_a_misindented_replacement_is_refused_not_moved(
    context: ToolContext, loop_file: Path
) -> None:
    """Run 66's edit #7, and the regression that shaped this design: a quote at
    one indentation and a replacement at another. Re-indenting to match put
    `return` inside the loop — valid Python, and wrong. It must be refused."""
    result = call(
        context,
        "edit_file",
        path="src/loop.py",
        old_text="            return 'made'",
        new_text="                finish()\n                return 'made'",
    )

    assert result.is_error
    assert "would no longer compile" in result.text
    assert loop_file.read_text() == LOOP


def test_tabs_into_a_file_indented_with_spaces_are_refused(
    context: ToolContext, loop_file: Path
) -> None:
    """Run 66's edit #8, which the old tool accepted."""
    result = call(
        context,
        "edit_file",
        path="src/loop.py",
        old_text="        return 'made'",
        new_text="\tfinish()\n\treturn 'made'",
    )

    assert result.is_error
    assert loop_file.read_text() == LOOP


def test_lines_can_be_replaced_by_number(context: ToolContext, loop_file: Path) -> None:
    """How gpt-oss edits: it sent a line range in every edit of run 66."""
    result = call(
        context,
        "edit_file",
        path="src/loop.py",
        line_start=5,
        line_end=5,
        new_text="        finish()\n        return 'made'",
    )

    assert not result.is_error, result.text
    assert loop_file.read_text().count("\n") == LOOP.count("\n") + 1
    assert "5│        finish()" in result.text  # shows the model what it did


def test_a_line_past_the_end_appends(context: ToolContext, loop_file: Path) -> None:
    """A line past the end appends."""
    result = call(
        context, "edit_file", path="src/loop.py", line_start=7, new_text="\n\ndef more():\n    pass"
    )

    assert not result.is_error, result.text
    assert loop_file.read_text().endswith("def more():\n    pass\n")


def test_a_range_outside_the_file_says_how_to_append(context: ToolContext, loop_file: Path) -> None:
    """A range outside the file says how to append."""
    result = call(context, "edit_file", path="src/loop.py", line_start=40, new_text="x = 1")

    assert result.is_error
    assert "line_start=7" in result.text


def test_a_file_already_broken_can_still_be_repaired(context: ToolContext, worktree: Path) -> None:
    """Held to compiling only if it compiled before — or one bad edit would
    lock the model out of fixing it."""
    broken = worktree / "src" / "broken.py"
    broken.write_text("def f(:\n    return 1\n", encoding="utf-8")

    result = call(
        context, "edit_file", path="src/broken.py", old_text="def f(:", new_text="def f():"
    )

    assert not result.is_error, result.text


def test_write_file_will_not_shrink_a_long_file_to_a_fragment(
    context: ToolContext, worktree: Path
) -> None:
    """Run 66's edit #9: one new test written as the whole of a 1,637-line file."""
    long = worktree / "tests_long.py"
    long.write_text("".join(f"x_{i} = {i}\n" for i in range(100)), encoding="utf-8")

    result = call(
        context, "write_file", path="tests_long.py", content="def test_new():\n    pass\n"
    )

    assert result.is_error
    assert "line_start=101" in result.text
    assert long.read_text().count("\n") == 100


def test_write_file_still_creates_and_rewrites_small_files(
    context: ToolContext, worktree: Path
) -> None:
    """`write_file` creates files, and rewrites small ones."""
    assert not call(context, "write_file", path="new.py", content="x = 1\n").is_error
    assert not call(context, "write_file", path="new.py", content="y = 2\n").is_error
    assert (worktree / "new.py").read_text() == "y = 2\n"


# --- Seeing what happened ------------------------------------------------------


def test_long_command_output_keeps_its_verdict() -> None:
    """pytest prints which test failed last. Run 69 never saw it."""
    output = "." * 50_000 + "\nFAILED tests/test_x.py::test_y - TypeError: 'model'\n1 failed"

    shown = clip_output(output)

    assert shown.endswith("1 failed")
    assert "TypeError: 'model'" in shown
    assert "omitted" in shown
    assert len(shown) < 7_000


def test_short_command_output_is_untouched() -> None:
    """Short output from a command is passed on whole."""
    assert clip_output("ok\n") == "ok\n"


def test_an_edit_says_which_lines_it_removed(context: ToolContext, worktree: Path) -> None:
    """Run 69 replaced seventeen lines with five and deleted a column, silently."""
    model = worktree / "src" / "model.py"
    model.write_text(
        "class Run:\n    backend = 1\n    model = 2\n    resume_token = 3\n", encoding="utf-8"
    )

    result = call(
        context,
        "edit_file",
        path="src/model.py",
        line_start=2,
        line_end=4,
        new_text="    backend = 1\n    login = 4",
    )

    assert not result.is_error, result.text
    assert "no longer in the file" in result.text
    assert "model = 2" in result.text
    assert "resume_token = 3" in result.text
    assert "backend = 1\n" not in result.text.split("no longer in the file")[1]


def test_an_edit_that_removes_nothing_says_nothing_about_it(
    context: ToolContext, loop_file: Path
) -> None:
    """An edit that removes nothing says nothing about it."""
    result = call(
        context,
        "edit_file",
        path="src/loop.py",
        old_text="        return 'made'",
        new_text="        finish()\n        return 'made'",
    )

    assert "no longer in the file" not in result.text


REPEATED = (
    "def one(\n    *,\n    executor: str | None = None,\n):\n    pass\n\n\n"
    "def two(\n    *,\n    executor: str | None = None,\n):\n    pass\n"
)


# --- Run 74 --------------------------------------------------------------------


def test_line_start_says_which_repeated_quote_was_meant(
    context: ToolContext, worktree: Path
) -> None:
    """It quoted a line that appears twice and named the line it meant. That is
    not ambiguous, and it was refused four times as though it were."""
    path = worktree / "src" / "repeated.py"
    path.write_text(REPEATED, encoding="utf-8")

    result = call(
        context,
        "edit_file",
        path="src/repeated.py",
        line_start=10,
        old_text="    executor: str | None = None,\n",
        new_text="    executor: str | None = None,\n    login: str | None = None,\n",
    )

    assert not result.is_error, result.text
    text = path.read_text()
    assert text.count("login") == 1
    assert text.index("login") > text.index("def two")


def test_a_repeated_quote_without_a_line_does_not_suggest_replace_all(
    context: ToolContext, worktree: Path
) -> None:
    """Told "or pass replace_all", it did, and changed three functions."""
    path = worktree / "src" / "repeated.py"
    path.write_text(REPEATED, encoding="utf-8")

    result = call(
        context,
        "edit_file",
        path="src/repeated.py",
        old_text="    executor: str | None = None,\n",
        new_text="    x = 1\n",
    )

    assert result.is_error
    assert "replace_all" not in result.text
    assert "lines 3, 10" in result.text


def test_new_code_written_as_a_diff_loses_its_plus_signs(
    context: ToolContext, loop_file: Path
) -> None:
    """New code written as a diff loses its plus signs."""
    result = call(
        context,
        "edit_file",
        path="src/loop.py",
        line_start=7,
        new_text="+\n+\n+def more():\n+    return 1",
    )

    assert not result.is_error, result.text
    assert loop_file.read_text().endswith("def more():\n    return 1\n")


def test_commands_use_the_worktrees_own_virtualenv(context: ToolContext, worktree: Path) -> None:
    """`pytest` and `python` should mean what they would in an activated shell."""
    bin_dir = worktree / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    fake = bin_dir / "python"
    fake.write_text("#!/bin/sh\necho from-the-worktree-venv\n", encoding="utf-8")
    fake.chmod(0o755)

    result = call(context, "run_command", command="python")

    assert "from-the-worktree-venv" in result.text


def test_a_line_that_does_not_point_at_the_quote_is_refused(
    context: ToolContext, worktree: Path
) -> None:
    """Nearest-occurrence alone reached a different function's signature,
    thirty lines away, when run 74's retries were replayed."""
    path = worktree / "src" / "repeated.py"
    path.write_text(REPEATED + "\n" * 30 + "def three():\n    pass\n", encoding="utf-8")

    result = call(
        context,
        "edit_file",
        path="src/repeated.py",
        line_start=40,
        old_text="    executor: str | None = None,\n",
        new_text="    x = 1\n",
    )

    assert result.is_error
    assert "not at line 40" in result.text
    assert "x = 1" not in path.read_text()


# Run 83's first five edits were all patches like these, sent to edit_file and
# refused for having no `new_text`. Replayed, four of the five now apply; the
# fifth used `...` as an ellipsis inside its context and is rightly refused.

MODULE = (
    "class Backend:\n"
    "    def name(self) -> str:\n"
    "        ...\n"
    "\n"
    "    def run(self) -> None:\n"
    "        ...\n"
)


@pytest.fixture
def module(worktree: Path) -> Path:
    """A module to patch."""
    path = worktree / "src" / "protocol.py"
    path.write_text(MODULE, encoding="utf-8")
    return path


# --- gpt-oss's own patch format ------------------------------------------------


def test_a_full_patch_updates_a_file_by_its_context(context: ToolContext, module: Path) -> None:
    """A full patch updates a file by its context."""
    result = call(
        context,
        "apply_patch",
        patch=(
            "*** Begin Patch\n*** Update File: src/protocol.py\n@@\n"
            "     def name(self) -> str:\n         ...\n+\n+    def billing(self) -> str:\n"
            "+        ...\n*** End Patch"
        ),
    )

    assert not result.is_error, result.text
    assert "    def billing(self) -> str:\n        ...\n\n    def run" in module.read_text()


def test_edit_file_forwards_a_bare_patch_with_its_path(context: ToolContext, module: Path) -> None:
    """How gpt-oss actually sent them: to edit_file, as `patch`, file in `path`."""
    result = call(
        context,
        "edit_file",
        path="src/protocol.py",
        patch="@@\n     def run(self) -> None:\n-        ...\n+        return None\n",
    )

    assert not result.is_error, result.text
    assert "        return None\n" in module.read_text()


def test_a_chunk_that_does_not_match_changes_nothing(context: ToolContext, module: Path) -> None:
    """A chunk that does not match changes nothing."""
    result = call(
        context,
        "apply_patch",
        patch=(
            "*** Update File: src/protocol.py\n@@\n"
            "     def gone(self):\n-        ...\n+        pass\n"
        ),
    )

    assert result.is_error
    assert "does not match" in result.text
    assert module.read_text() == MODULE


def test_a_block_retyped_one_level_out_is_shifted_back_uniformly(
    context: ToolContext, module: Path
) -> None:
    """Every context line four columns short: the model's structure, shifted."""
    result = call(
        context,
        "apply_patch",
        patch=(
            "*** Update File: src/protocol.py\n@@\n"
            " def run(self) -> None:\n-    ...\n+    return None\n"
        ),
    )

    assert not result.is_error, result.text
    assert "    def run(self) -> None:\n        return None\n" in module.read_text()


def test_the_header_hint_picks_the_right_place(context: ToolContext, module: Path) -> None:
    """The header hint picks the right place."""
    result = call(
        context,
        "apply_patch",
        patch=(
            "*** Update File: src/protocol.py\n@@ def run(self) -> None:\n"
            "-        ...\n+        pass\n"
        ),
    )

    assert not result.is_error, result.text
    text = module.read_text()
    assert text.count("        ...") == 1 and "        pass" in text.split("def run")[1]


def test_files_can_be_added_and_deleted(context: ToolContext, worktree: Path, module: Path) -> None:
    """Files can be added and deleted."""
    result = call(
        context,
        "apply_patch",
        patch=(
            "*** Begin Patch\n*** Add File: src/new.py\n+x = 1\n"
            "*** Delete File: src/protocol.py\n*** End Patch"
        ),
    )

    assert not result.is_error, result.text
    assert (worktree / "src" / "new.py").read_text() == "x = 1\n"
    assert not module.exists()


def test_a_patch_is_applied_whole_or_not_at_all(
    context: ToolContext, worktree: Path, module: Path
) -> None:
    """The second file would not compile, so the first is not written either."""
    (worktree / "src" / "other.py").write_text("y = 2\n", encoding="utf-8")

    result = call(
        context,
        "apply_patch",
        patch=(
            "*** Begin Patch\n*** Update File: src/protocol.py\n@@\n"
            "     def run(self) -> None:\n-        ...\n+        return None\n"
            "*** Update File: src/other.py\n@@\n-y = 2\n+y = (\n*** End Patch"
        ),
    )

    assert result.is_error
    assert "would no longer compile" in result.text
    assert module.read_text() == MODULE
