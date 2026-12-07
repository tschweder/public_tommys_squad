"""tests/test_docs_markdown.py — a unit's Markdown as blocks.

The panel renders the answers it receives as **text, never as markup** — the rule
``ui.js`` states for every answer. A unit's body is Markdown, so the structure a
reader needs has to exist before a view can draw it, and it is computed
where a browser cannot hide a mistake: ``planner_panel/markdown.py``, one pure,
bounded function of the unit's own text, with **no Markdown library and no new
dependency** — the same split the diagram uses.

Two properties are the point:

* the function is a **pure function of the text** — no file, no database, no
  network, no clock, no random source — bounded in what it reads and in what it
  returns, so the same body always gives the same blocks;
* **no byte of a unit can become markup**: every value a block carries is a
  string a view sets as text, the parser invents no tag, and an input that looks
  like HTML arrives as the text it is.

What a view does with the blocks — the reader pane, the table of contents and the
search — and what the Queue records of a unit are tested elsewhere.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from planner_panel import markdown  # noqa: E402

MODULE = ROOT / "planner_panel" / "markdown.py"

HEADING_KEYS = {"kind", "level", "text", "id"}
BLOCK_KEYS = {
    "heading": HEADING_KEYS,
    "paragraph": {"kind", "spans"},
    "list": {"kind", "ordered", "items"},
    "code": {"kind", "language", "text"},
    "quote": {"kind", "blocks"},
    "table": {"kind", "head", "rows"},
    "rule": {"kind"},
}


def kinds(blocks) -> list[str]:
    return [block["kind"] for block in blocks]


def text_of(spans) -> str:
    """The text a span list carries, markers gone — what a reader would read."""
    return "".join(span["text"] for span in spans)


def blocks_of(text, **kwargs):
    return markdown.blocks(text, **kwargs)


# --- headings ---------------------------------------------------------------------


def test_headings_carry_their_level_text_and_a_unique_slug():
    body = "# One\n\n### Three words here\n\n# One\n"
    found = blocks_of(body)

    assert kinds(found) == ["heading", "heading", "heading"]
    assert [(block["level"], block["text"]) for block in found] == [
        (1, "One"), (3, "Three words here"), (1, "One")]
    assert [block["id"] for block in found] == ["one", "three-words-here", "one-2"]
    assert set(found[0]) == HEADING_KEYS


def test_a_hash_inside_a_fenced_block_is_text_and_not_a_heading():
    found = blocks_of("```sh\n# not a heading\n```\n")

    assert kinds(found) == ["code"]
    assert found[0]["text"] == "# not a heading"


def test_a_heading_with_no_text_still_has_an_id():
    """An anchor a reader can reach: the id is never empty."""
    found = blocks_of("#\n")

    assert kinds(found) == ["paragraph"], "a bare '#' is not a heading"
    assert blocks_of("# \n")[0]["id"] == "section"
    assert blocks_of("# \n\n# \n")[1]["id"] == "section-2"


def test_seven_hashes_are_not_a_heading():
    assert kinds(blocks_of("####### seven\n")) == ["paragraph"]


# --- paragraphs and inline spans ---------------------------------------------------


def test_consecutive_lines_are_one_paragraph():
    found = blocks_of("One line\nand its continuation.\n\nA second paragraph.\n")

    assert kinds(found) == ["paragraph", "paragraph"]
    assert text_of(found[0]["spans"]) == "One line and its continuation."
    assert text_of(found[1]["spans"]) == "A second paragraph."


def test_the_inline_spans_are_the_ones_the_text_carries():
    found = blocks_of("Plain `code`, **strong**, *emphasis* and [a link](../b.md).\n")
    spans = found[0]["spans"]

    assert [(span["kind"], span["text"]) for span in spans] == [
        ("text", "Plain "), ("code", "code"), ("text", ", "),
        ("strong", "strong"), ("text", ", "), ("emphasis", "emphasis"),
        ("text", " and "), ("link", "a link"), ("text", ".")]
    assert spans[7]["target"] == "../b.md"
    assert set(spans[7]) == {"kind", "text", "target"}


def test_an_underscore_inside_a_word_is_not_emphasis():
    """``some_var_name`` is an identifier a unit may well be documenting."""
    spans = blocks_of("Set some_var_name before you start.\n")[0]["spans"]

    assert [span["kind"] for span in spans] == ["text"]
    assert spans[0]["text"] == "Set some_var_name before you start."


def test_an_unclosed_marker_stays_text():
    spans = blocks_of("A lone * and a broken [link(.\n")[0]["spans"]

    assert text_of(spans) == "A lone * and a broken [link(."
    assert all(span["kind"] == "text" for span in spans)


def test_a_link_with_a_title_keeps_its_target():
    spans = blocks_of('See [the queue](tasks.md "The Queue").\n')[0]["spans"]

    assert [(span["kind"], span["text"]) for span in spans] == [
        ("text", "See "), ("link", "the queue"), ("text", ".")]
    assert spans[1]["target"] == "tasks.md"


# --- lists ------------------------------------------------------------------------


def test_a_list_is_one_block_with_its_items():
    found = blocks_of("- one\n- two\n* three\n")

    assert kinds(found) == ["list"]
    assert found[0]["ordered"] is False
    assert [text_of(item) for item in found[0]["items"]] == ["one", "two", "three"]


def test_an_ordered_list_is_ordered():
    found = blocks_of("1. first\n2. second\n")

    assert found[0]["ordered"] is True
    assert [text_of(item) for item in found[0]["items"]] == ["first", "second"]


def test_a_nested_item_stays_in_its_parent_and_starts_no_second_list():
    found = blocks_of("- parent\n  - nested\n")

    assert kinds(found) == ["list"]
    assert [span["text"] for span in found[0]["items"][0]] == ["parent", "nested"]


def test_two_lists_separated_by_a_blank_line_are_two_blocks():
    assert kinds(blocks_of("- one\n\n- two\n")) == ["list", "list"]


# --- code, quotes, tables and rules ------------------------------------------------


def test_fenced_code_carries_its_language_and_its_body_verbatim():
    found = blocks_of("```python\nx = `*not emphasis*`\n```\n")

    assert kinds(found) == ["code"]
    assert found[0]["language"] == "python"
    assert found[0]["text"] == "x = `*not emphasis*`"


def test_a_fence_with_no_language_says_so():
    found = blocks_of("~~~\nplain\n~~~\n")

    assert found[0]["language"] is None and found[0]["text"] == "plain"


def test_an_unclosed_fence_runs_to_the_end_and_is_not_an_exception():
    found = blocks_of("```\nnever closed\n")

    assert kinds(found) == ["code"] and found[0]["text"] == "never closed"


def test_a_quote_parses_its_blocks_and_stays_one_level_deep():
    found = blocks_of("> first\n>\n> - a\n> - b\n")

    assert kinds(found) == ["quote"]
    assert kinds(found[0]["blocks"]) == ["paragraph", "list"]
    assert text_of(found[0]["blocks"][0]["spans"]) == "first"

    nested = blocks_of("> > inner\n")[0]
    assert kinds(nested["blocks"]) == ["paragraph"]
    assert text_of(nested["blocks"][0]["spans"]) == "> inner"


def test_a_table_has_a_head_and_rows():
    found = blocks_of("| Name | Kind |\n|---|---|\n| a | person |\n| b | system |\n")

    assert kinds(found) == ["table"]
    assert [text_of(cell) for cell in found[0]["head"]] == ["Name", "Kind"]
    assert [[text_of(cell) for cell in row] for row in found[0]["rows"]] == [
        ["a", "person"], ["b", "system"]]


def test_a_row_with_a_different_column_count_is_returned_rather_than_dropped():
    found = blocks_of("| A | B |\n|---|---|\n| only one |\n")

    assert len(found[0]["rows"]) == 1
    assert [text_of(cell) for cell in found[0]["rows"][0]] == ["only one"]


def test_a_lone_pipe_line_is_a_paragraph_and_not_a_table():
    assert kinds(blocks_of("a | b\n")) == ["paragraph"]


def test_a_rule_is_one_rule_block():
    for line in ("---\n", "***\n", "___\n", "- - -\n"):
        assert kinds(blocks_of(line)) == ["rule"], line


# --- what the subset does not cover ------------------------------------------------


def test_a_construct_the_parser_does_not_cover_is_its_own_paragraph():
    """Nothing is dropped and nothing raises: the text is shown as text."""
    found = blocks_of("<div>an HTML block</div>\n\n    an indented code block\n\n"
                      "Setext\n======\n")

    assert kinds(found) == ["paragraph", "paragraph", "paragraph"]
    assert text_of(found[0]["spans"]) == "<div>an HTML block</div>"
    assert text_of(found[1]["spans"]) == "an indented code block"
    assert text_of(found[2]["spans"]) == "Setext ======"


# --- purity and bounds -------------------------------------------------------------


def test_the_same_text_gives_the_same_blocks():
    body = "# A unit\n\n- one\n- two\n\n```sh\nx\n```\n\n> quoted\n"

    assert blocks_of(body) == blocks_of(body)
    assert blocks_of(body)  # and it is not empty, so the comparison means something


def test_the_text_is_cut_at_the_text_limit():
    body = "x" * (markdown.TEXT_LIMIT + 500)
    found = blocks_of(body)

    assert kinds(found) == ["paragraph"]
    assert len(text_of(found[0]["spans"])) == markdown.TEXT_LIMIT


def test_the_block_limit_is_respected():
    body = "a paragraph.\n\n" * (markdown.BLOCK_LIMIT + 5)

    assert len(blocks_of(body)) == markdown.BLOCK_LIMIT
    assert len(blocks_of(body, limit=3)) == 3


def test_an_empty_body_is_no_blocks():
    assert blocks_of("") == [] and blocks_of(None) == []


def test_every_block_carries_its_own_keys():
    body = ("# H\n\npara\n\n- item\n\n```\ncode\n```\n\n> quote\n\n"
            "| a | b |\n|---|---|\n| c | d |\n\n---\n")
    found = blocks_of(body)

    assert kinds(found) == ["heading", "paragraph", "list", "code", "quote",
                            "table", "rule"]
    for block in found:
        assert set(block) == BLOCK_KEYS[block["kind"]], block
    json.dumps(found)          # every value is JSON: strings, booleans, numbers


# --- never markup ------------------------------------------------------------------


def test_an_input_that_looks_like_markup_arrives_as_text():
    spans = blocks_of("<script>alert('x')</script>\n")[0]["spans"]

    assert [(span["kind"], span["text"]) for span in spans] == [
        ("text", "<script>alert('x')</script>")]


def test_the_parser_invents_no_markup():
    """A body with no ``<`` in it comes back with no ``<`` in any value."""
    found = blocks_of("# Plain\n\nA `code` and a **strong** word.\n")

    assert "<" not in json.dumps(found)


def test_the_module_builds_no_html():
    source = MODULE.read_text(encoding="utf-8")

    for forbidden in ("innerHTML", "<p", "<div", "createElement", "template"):
        assert forbidden not in source, forbidden
