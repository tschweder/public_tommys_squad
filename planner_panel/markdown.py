"""planner_panel/markdown.py — a unit's Markdown as blocks.

The panel renders API data as **text, never as markup** (the *Panel views*
contract's rule), and a documentation unit's body is Markdown, so
the structure a reader needs is computed here — where it can be tested without a
browser — and the view's only job is to build DOM nodes from it. It is the same split used to draw the Architecture diagram.

**No Markdown library is added.** The
deployment's Python carries none, and the subset a docs Worker actually writes
is small and closed: headings, paragraphs, lists, fenced code, quotes, tables,
rules and inline code, strong, emphasis and links. A construct this subset does not
cover is shown as its own paragraph text rather than dropped, and nothing raises on
text a model wrote.

Everything here is a **pure function of the text**: no file, no database, no
network, no clock, no random source and no model. ``blocks`` cuts what it reads at
:data:`TEXT_LIMIT` and returns at most its ``limit`` (:data:`BLOCK_LIMIT`) blocks,
so a hostile or enormous unit cannot spend a reader's frame. Every value a block
carries is a string, a boolean or a number — never markup: an input that looks
like HTML arrives as the text it is, and the parser invents no tag. A heading's
``id`` is a slug of its text, unique inside the unit, so a table of contents can
point at it.
"""

# debug: exempt — pure functions

from __future__ import annotations

import re

#: How much text is parsed at all, and how many blocks come back. The text limit
#: sits above ``pdocs.BODY_LIMIT``, so a recorded body is never cut a second time
#: by the reader; the block limit is the bound a page can rely on.
TEXT_LIMIT = 200_000
BLOCK_LIMIT = 2_000

# A fence line: the marker, then a language the Worker may have named.
_FENCE = re.compile(r"^\s*(?P<fence>```|~~~)\s*(?P<language>[^`~]*)$")
_HEADING = re.compile(r"^(?P<hashes>#{1,6})[ \t]+(?P<text>.*?)[ \t]*$")
# A horizontal rule: one marker character, three or more of them, spaces allowed.
_RULE = re.compile(r"^\s{0,3}(?P<mark>[-*_])[ \t]*(?:(?P=mark)[ \t]*){2,}$")
# A list item, top-level or indented; `-`, `*`, `+`, `1.` and `1)` all count.
_ITEM = re.compile(r"^(?P<indent>[ \t]*)(?P<marker>[-*+]|\d{1,9}[.)])[ \t]+"
                   r"(?P<text>.*)$")
_QUOTE = re.compile(r"^\s{0,3}>[ \t]?(?P<text>.*)$")
# A GFM table row, with both outer pipes: `a | b` on its own is prose.
_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
_DELIMITER_CELL = re.compile(r"^:?-{2,}:?$")

# Inline: code first, so its content is never parsed; then strong, then emphasis,
# then a link. Emphasis with an underscore does not apply inside a word, so an
# identifier a unit documents (`some_var_name`) stays text.
_CODE = re.compile(r"`[^`\n]+`")
_STRONG = re.compile(r"\*\*[^*\n]+\*\*")
_EMPHASIS = re.compile(r"\*[^*\n]+\*|(?<![\w`])_[^_\n]+_(?![\w`])")
_LINK = re.compile(r"\[(?P<label>[^\]\n]*)\]\((?P<target>[^)\s]*)"
                   r"(?:\s+\"[^\"]*\")?\)")
_INLINE = (("code", _CODE), ("strong", _STRONG), ("emphasis", _EMPHASIS),
           ("link", _LINK))

#: The one id an empty heading gets, so an anchor is never empty.
EMPTY_ID = "section"
_SLUG = re.compile(r"[^a-z0-9]+")


# --- the entry point --------------------------------------------------------------


def blocks(text, *, limit: int = BLOCK_LIMIT) -> list[dict]:
    """``text`` as at most ``limit`` blocks, each a plain dict of plain values.

    The caller gets the unit's own words, structured: ``heading`` (its level, its
    text and a unique slug ``id``), ``paragraph`` (a span list), ``list``
    (``ordered`` and one span list per item), ``code`` (its ``language`` and its
    body verbatim), ``quote`` (its own ``blocks``, one level deep), ``table``
    (``head`` and ``rows`` of span lists) and ``rule``. A span is ``text``,
    ``code``, ``strong`` or ``emphasis`` with its ``text``, or ``link`` with its
    ``text`` and its ``target``.
    """
    source = "" if text is None else str(text)
    lines = source[:TEXT_LIMIT].splitlines()
    return _parse(lines, max(0, int(limit)), {}, allow_quote=True)


# --- the parser --------------------------------------------------------------------


def _parse(lines, limit: int, seen: dict, *, allow_quote: bool) -> list[dict]:
    """Every block of ``lines``, in order, bounded by ``limit``."""
    out: list[dict] = []
    index = 0
    while index < len(lines) and len(out) < limit:
        line = lines[index]
        if not line.strip():
            index += 1
            continue
        if _FENCE.match(line):
            block, index = _code(lines, index)
            if block is not None:
                out.append(block)
            continue
        heading = _HEADING.match(line)
        if heading is not None:
            out.append(_heading(heading, seen))
            index += 1
            continue
        if _RULE.match(line):
            out.append({"kind": "rule"})
            index += 1
            continue
        if allow_quote and _QUOTE.match(line):
            block, index = _quote(lines, index, limit, seen)
            out.append(block)
            continue
        if _is_table(lines, index):
            block, index = _table(lines, index)
            out.append(block)
            continue
        item = _ITEM.match(line)
        if item is not None and not item.group("indent"):
            block, index = _list(lines, index)
            out.append(block)
            continue
        block, index = _paragraph(lines, index, allow_quote=allow_quote)
        out.append(block)
    return out[:limit]


def _heading(match: re.Match, seen: dict) -> dict:
    """One heading, with an id that is unique inside the unit."""
    text = match.group("text").strip()
    return {"kind": "heading", "level": len(match.group("hashes")),
            "text": text, "id": _identity(text, seen)}


def _identity(text: str, seen: dict) -> str:
    """A stable slug for ``text``, made unique through ``seen``."""
    base = _SLUG.sub("-", text.lower()).strip("-") or EMPTY_ID
    count = seen.get(base, 0) + 1
    seen[base] = count
    return base if count == 1 else f"{base}-{count}"


def _code(lines, index: int):
    """The fenced block at ``index``, its body verbatim, and where it ends."""
    match = _FENCE.match(lines[index])
    marker = match.group("fence")
    language = match.group("language").strip() or None
    body: list[str] = []
    index += 1
    while index < len(lines) and not lines[index].strip().startswith(marker):
        body.append(lines[index])
        index += 1
    if index < len(lines):
        index += 1                      # past the closing fence
    return {"kind": "code", "language": language, "text": "\n".join(body)}, index


def _quote(lines, index: int, limit: int, seen: dict):
    """The quoted lines at ``index``, parsed once — never a quote inside one."""
    inner: list[str] = []
    while index < len(lines):
        match = _QUOTE.match(lines[index])
        if match is None:
            break
        inner.append(match.group("text"))
        index += 1
    return ({"kind": "quote",
             "blocks": _parse(inner, limit, seen, allow_quote=False)}, index)


def _list(lines, index: int):
    """The list at ``index``: one block, one span list per item.

    A nested, indented item is appended to its parent's spans rather than
    starting a second list, because a unit's outline is shallower than a parser's
    grammar and a reader wants the parent and its detail together. A top-level
    item with the other kind of marker (ordered versus not) starts a new list —
    that is the paragraph loop's next iteration.
    """
    first = _ITEM.match(lines[index])
    ordered = first.group("marker")[0].isdigit()
    items: list[list[dict]] = [_spans(first.group("text"))]
    index += 1
    while index < len(lines):
        match = _ITEM.match(lines[index])
        if match is None:
            break
        if not match.group("indent"):
            if match.group("marker")[0].isdigit() != ordered:
                break
            items.append(_spans(match.group("text")))
        else:
            items[-1].append({"kind": "text", "text": match.group("text")})
        index += 1
    return {"kind": "list", "ordered": ordered, "items": items}, index


def _paragraph(lines, index: int, *, allow_quote: bool):
    """The prose at ``index``: consecutive lines, joined into one paragraph."""
    parts = [lines[index].strip()]
    index += 1
    while (index < len(lines) and lines[index].strip()
           and not _starts_block(lines, index, allow_quote=allow_quote)):
        parts.append(lines[index].strip())
        index += 1
    return {"kind": "paragraph", "spans": _spans(" ".join(parts))}, index


def _starts_block(lines, index: int, *, allow_quote: bool) -> bool:
    """Whether the line at ``index`` opens a block of its own."""
    line = lines[index]
    if _FENCE.match(line) or _HEADING.match(line) or _RULE.match(line):
        return True
    if allow_quote and _QUOTE.match(line):
        return True
    if _is_table(lines, index):
        return True
    item = _ITEM.match(line)
    return item is not None and not item.group("indent")


def _is_table(lines, index: int) -> bool:
    """A table row is one whose next line is its delimiter row."""
    if not _TABLE_ROW.match(lines[index]):
        return False
    if index + 1 >= len(lines) or not _TABLE_ROW.match(lines[index + 1]):
        return False
    cells = _cells(lines[index + 1])
    return bool(cells) and all(_DELIMITER_CELL.match(cell) for cell in cells)


def _cells(line: str) -> list[str]:
    """The cells of one table row: outer pipes gone, each cell stripped."""
    inner = line.strip()
    if inner.startswith("|"):
        inner = inner[1:]
    if inner.endswith("|"):
        inner = inner[:-1]
    return [cell.strip() for cell in inner.split("|")]


def _table(lines, index: int):
    """The table at ``index``: its head, then every row that follows it."""
    head = [_spans(cell) for cell in _cells(lines[index])]
    index += 2                          # the head and its delimiter row
    rows: list[list[list[dict]]] = []
    while index < len(lines) and _TABLE_ROW.match(lines[index]):
        rows.append([_spans(cell) for cell in _cells(lines[index])])
        index += 1
    return {"kind": "table", "head": head, "rows": rows}, index


# --- inline ------------------------------------------------------------------------


def _spans(text: str) -> list[dict]:
    """The inline spans of ``text``, plus the plain text between them.

    The earliest match wins, and a tie goes to the pattern listed first (code
    before strong, strong before emphasis, emphasis before link) — which is what
    makes ``**bold**`` strong rather than an emphasis inside an emphasis, and
    keeps a code span's content unparsed.
    """
    out: list[dict] = []
    position = 0
    while position < len(text):
        found = None
        for kind, pattern in _INLINE:
            match = pattern.search(text, position)
            if match is not None and (found is None or match.start() < found[1].start()):
                found = (kind, match)
        if found is None:
            out.append({"kind": "text", "text": text[position:]})
            break
        kind, match = found
        if match.start() > position:
            out.append({"kind": "text", "text": text[position:match.start()]})
        out.append(_span(kind, match))
        position = match.end()
    return [span for span in out if span["kind"] != "text" or span["text"]]


def _span(kind: str, match: re.Match) -> dict:
    """One matched span, with its markers gone."""
    if kind == "link":
        return {"kind": "link", "text": match.group("label"),
                "target": match.group("target")}
    value = match.group(0)
    if kind == "code":
        return {"kind": "code", "text": value[1:-1]}
    if kind == "strong":
        return {"kind": "strong", "text": value[2:-2]}
    return {"kind": "emphasis", "text": value[1:-1]}
