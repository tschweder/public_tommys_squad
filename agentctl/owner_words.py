"""agentctl/owner_words.py — the owner's words a `change` Task quotes.

A Task of type ``change`` replaces a rule, and its goal says so in a section
``## Rule it replaces`` (:data:`agentctl.stages.RULE_HEADING`): the rule as it
is, the rule as it shall be, and where the owner said so. That section holds a
word-for-word quotation of the owner, and a filing call that comes from a
Planner session has it checked here, with no model, against what the owner said
or wrote (``agentctl/planner_tools.py`` calls :func:`of_session`,
:func:`verdict` and :func:`refusal`).

**What the owner said or wrote** — the sources, and nothing else:

- the owner's messages and answers in the session the call came from: a
  ``user`` event no one else wrote (the message of the owner's re-plan is the
  system's and is marked ``"by": "system"``, ``agentctl/replan.py``), the whole
  text of a pasted ``attachment``, and an ``answer`` less the Planner's question
  texts it repeats — the Planning view posts ``<question>: <answer>`` per
  question — so what the owner chose or typed is one answer per question. The
  Planner's own question text is not among them, nor is any notice, error,
  tool result or summary;
- a file only the owner changes that the session read with ``read_file``: a
  path the project's own Protected Paths cover (``projects.protected_paths``),
  read through the builder's answered rows (``planner_reads``), so the text is
  the one the Planner was shown. Two paths in that list are not one, because
  another hand's text reaches them by design: the Architecture Model, which the
  Model Worker adds to, and the Decision Record, whose entries the Planner
  proposes.

**What a quotation is.** Text between a pair of quotation marks on one line —
``"…"``, ``“…”``, ``„…“``, ``„…”``, ``„…"``, ``«…»``, ``»…«``, ``‚…‘``, ``‘…’``
and ``'…'`` (a single mark opens only after a space or a bracket and closes only
before one or a sentence mark, so an apostrophe is not one) — or the lines of a
Markdown block quote (``>``). What stands between backticks is a name or code:
a quotation mark inside it opens nothing, and a quotation keeps the code it
holds. An omission mark — ``…``, ``...``, ``[…]``, ``(…)`` — cuts a quotation
into parts, and each part is quoted on its own.

**Word for word.** The same words in the same order. Typography does not count:
both the quotation and the source are read with Unicode's compatibility forms,
every quotation mark and apostrophe as one mark, every dash and minus as one
hyphen with no space around it, Markdown's emphasis, code and strike marks
dropped, a link's text kept and its target dropped, the marks that begin a list
item, a heading or a block quote dropped, every run of white space — line
breaks too — as one space, and case folded; the quotation's own leading and
trailing space and sentence marks are dropped. A quotation is found when it
stands in one source and begins and ends at a word's edge. One of fewer than
:data:`MIN_WORDS` words is found only when it is the whole of one message or
answer of the owner — a bare "Ja" — because a word or two found somewhere in a
long text shows nothing about where the owner said so.

The section passes when it holds at least one quotation and every quotation in
it is found.

**A re-cut after the re-plan.** A Task that replaces a failed Task of another
type is a ``change`` only when a message or an answer of the owner stands in
the session after the latest re-plan message there (:func:`replan_refusal`):
the re-plan is the system's, and only the owner says that a rule is replaced.

A call with no Planner session — the board's MCP door — has no owner's words
to check against: it keeps the rule it had, three lines under the heading, and
is told so in :data:`UNCHECKED`.
"""

# debug: exempt — read-only queries and pure rules; the Planner's filing tools that call it emit

from __future__ import annotations

import json
import re
import unicodedata
import uuid
from dataclasses import dataclass

from . import gates, stages

#: The fewest words a quotation has that is not a whole message or answer.
MIN_WORDS = 3

#: How many characters of one quotation a refusal shows.
SHOWN_CHARS = 160

#: How many of the project's owner-only paths a refusal names.
PATHS_SHOWN = 8

#: Each opening quotation mark, and the marks that close it.
PAIRS = {
    '"': '"',
    "\u201c": "\u201d\u201c\"",   # left double: closed by right double, left double or "
    "\u201e": "\u201c\u201d\"",   # low double: closed by left double, right double or "
    "\u201d": "\u201d",            # right double: closed by right double
    "\u00ab": "\u00bb",            # left guillemet: closed by right guillemet
    "\u00bb": "\u00ab\u00bb",     # right guillemet: closed by left or right guillemet
    "\u2039": "\u203a",            # single left guillemet: closed by single right
    "\u203a": "\u2039\u203a",     # single right guillemet: closed by single left or right
    "\u201a": "\u2018\u2019",     # low single: closed by left or right single
    "\u2018": "\u2019\u2018",     # left single: closed by right or left single
    "'": "'",
}

#: The marks that are also an apostrophe, or look like one: they open and
#: close only at a word's edge, so ``accountant's`` and ``owners\u2019`` quote
#: nothing.
SINGLE = frozenset("'\u2018\u2019\u201a\u2039\u203a")

#: Every quotation mark and apostrophe, read as one.
QUOTE_MARKS = ("\"'\u201c\u201d\u201e\u201f\u00ab\u00bb\u2039\u203a\u201a\u2018\u2019"
               "\u201b\u00b4\u2032\u2033")

#: Every dash and minus, read as a hyphen.
DASHES = "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d"

#: The marks that cut a quotation into the parts it quotes: an ellipsis, or
#: three full stops, alone or in square or round brackets.
OMISSION = re.compile(r"\[\s*(?:\.\.\.|\u2026)\s*\]|\(\s*(?:\.\.\.|\u2026)\s*\)"
                      r"|\.\.\.|\u2026")

#: What may stand before a single mark that opens a quotation.
_OPENS_AFTER = " \t([{/\u2014\u2013-:"

#: What may stand after a single mark that closes one.
_CLOSES_BEFORE = " \t.,;:!?)]}/\u2014\u2013-\"\u201c\u201d\u00bb\u00ab"

_CODE = re.compile(r"(`+)(.+?)\1")
_FENCE = re.compile(r"^\s*(```|~~~)")
_BLOCK = re.compile(r"^\s*(?:(?:[-*+]|\d+[.)])\s+)?>\s?(.*)$")
_LINE_MARKS = re.compile(r"^\s*(?:(?:#{1,6}|[-*+]|\d+[.)]|>)(?:\s+|$)|>)+")
_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_TRIM = " \t.,;:!?\"'"
_WORD = re.compile(r"\w+")

#: What a filing call through the board's MCP door is warned of, for a
#: ``change`` Task: no session, so no owner's words to check the quotation with.
UNCHECKED = ("the quotation in `## Rule it replaces` was not checked against what"
             " the owner said or wrote: this call came through the board's MCP"
             " door, which has no Planner session to read the owner's words from")


@dataclass(frozen=True)
class OwnerWords:
    """What the owner said or wrote, as one session holds it.

    ``said`` are the owner's messages and pasted texts as written, and the
    owner's answers one per question, without the Planner's question text;
    ``files`` the ``(path, text)`` of every file only the owner changes that the
    session read; ``owner_only`` the project's patterns for such files, which a
    refusal names when none was read. ``spoke_after_replan`` is whether a message
    or an answer of the owner stands after the latest re-plan message of the
    session (after its start when there is none), and ``replanned`` whether the
    session holds a re-plan message at all.
    """

    said: tuple = ()
    files: tuple = ()
    owner_only: tuple = ()
    spoke_after_replan: bool = False
    replanned: bool = False


@dataclass(frozen=True)
class Verdict:
    """What one section quotes and which of it was not found.

    ``quotations`` as written; ``missing`` those not found word for word;
    ``short`` those under :data:`MIN_WORDS` words that are no whole message or
    answer of the owner.
    """

    quotations: tuple = ()
    missing: tuple = ()
    short: tuple = ()

    @property
    def holds(self) -> bool:
        return bool(self.quotations) and not self.missing and not self.short


# --- the section and its quotations ---------------------------------------------------


def rule_section(text) -> str:
    """The lines under every ``## Rule it replaces`` heading of ``text``, each
    up to the next ``## `` heading — the lines ``stages.states_rule`` counts."""
    lines, inside = [], False
    for line in (text or "").splitlines():
        if line.strip() == stages.RULE_HEADING:
            inside = True
            continue
        if line.startswith("## "):
            inside = False
            continue
        if inside:
            lines.append(line)
    return "\n".join(lines).strip("\n")


def _code_spans(line: str) -> list[tuple[int, int]]:
    return [(match.start(), match.end()) for match in _CODE.finditer(line)]


def _in_code(position: int, spans) -> bool:
    return any(start <= position < end for start, end in spans)


def _may_open(line: str, at: int) -> bool:
    """Whether the mark at ``at`` may open a quotation: any mark with text after
    it; a single one only at a word's start, after a space or a bracket."""
    if at + 1 >= len(line):
        return False
    if line[at] in SINGLE:
        return (at == 0 or line[at - 1] in _OPENS_AFTER) and not line[at + 1].isspace()
    return True


def _may_close(line: str, at: int) -> bool:
    """Whether the mark at ``at`` may close one: any mark; a single one only at a
    word's end, before a space, a sentence mark or the line's end."""
    if line[at] in SINGLE:
        return (at + 1 == len(line) or line[at + 1] in _CLOSES_BEFORE) \
            and not line[at - 1].isspace()
    return True


def _inline(line: str) -> list[str]:
    """The quotations of one line, left to right."""
    spans = _code_spans(line)
    found, at = [], 0
    while at < len(line):
        mark = line[at]
        if mark in PAIRS and not _in_code(at, spans) and _may_open(line, at):
            end = next((index for index in range(at + 1, len(line))
                        if line[index] in PAIRS[mark] and not _in_code(index, spans)
                        and _may_close(line, index)), None)
            if end is not None and line[at + 1:end].strip():
                found.append(line[at + 1:end].strip())
                at = end + 1
                continue
        at += 1
    return found


def _unwrapped(text: str) -> str:
    """A block quote's text without the quotation marks around it, if any."""
    text = text.strip()
    inner = _inline(text)
    if len(inner) == 1 and len(inner[0]) >= len(text) - 2:
        return inner[0]
    return text


def quotations(section: str) -> list[str]:
    """Every quotation of a section, as written, in its order.

    A block quote is one quotation — without the quotation marks around it,
    when it has them — unless it holds quotations of its own beside other text,
    such as the name of the file it quotes: then those are its quotations.
    """
    found: list[str] = []
    block: list[str] = []
    fenced = False

    def close_block():
        text = "\n".join(block).strip()
        block.clear()
        if not text:
            return
        whole = _unwrapped(text)
        if whole != text:
            found.append(whole)
            return
        found.extend(_inline(text) or [text])

    for line in (section or "").splitlines():
        if _FENCE.match(line):
            close_block()
            fenced = not fenced
            continue
        if fenced:
            continue
        quoted = _BLOCK.match(line)
        if quoted:
            block.append(quoted.group(1))
            continue
        close_block()
        found.extend(_inline(line))
    close_block()
    return found


# --- word for word ---------------------------------------------------------------------


def normalised(text) -> str:
    """``text`` as it is compared: the typography the module docstring lists
    taken out, case folded."""
    text = unicodedata.normalize("NFKC", str(text or ""))
    text = _LINK.sub(r"\1", text)
    text = " ".join(_LINE_MARKS.sub("", line) for line in text.splitlines())
    text = re.sub(r"[*_`~]", "", text)
    text = text.translate({ord(mark): '"' for mark in QUOTE_MARKS})
    text = text.translate({ord(dash): "-" for dash in DASHES})
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r" ?- ?", "-", text)
    return text.strip().casefold()


def _trimmed(text: str) -> str:
    return normalised(text).strip(_TRIM)


def _edge(text: str, at: int) -> bool:
    return 0 <= at < len(text) and (text[at].isalnum() or text[at] == "_")


def _stands_in(part: str, source: str) -> bool:
    """Whether ``part`` (normalised) stands in ``source`` (normalised) and
    begins and ends at a word's edge there."""
    start = 0
    while True:
        at = source.find(part, start)
        if at < 0:
            return False
        end = at + len(part)
        before = not (_edge(part, 0) and _edge(source, at - 1))
        after = not (_edge(part, len(part) - 1) and _edge(source, end))
        if before and after:
            return True
        start = at + 1


def _parts(quotation: str) -> list[str]:
    """The parts an omission mark cuts a quotation into, normalised; a mark
    inside code — ``zins(...)`` — cuts nothing."""
    spans = _code_spans(quotation)
    parts, at = [], 0
    for mark in OMISSION.finditer(quotation):
        if _in_code(mark.start(), spans):
            continue
        parts.append(quotation[at:mark.start()])
        at = mark.end()
    parts.append(quotation[at:])
    return [part for part in (_trimmed(part) for part in parts) if part]


def _judged(quotation: str, sources: list[str], wholes: set[str]) -> str:
    """``"found"``, ``"missing"`` or ``"short"`` for one quotation."""
    parts = _parts(quotation)
    if not parts:
        return "missing"
    whole = len(parts) == 1 and parts[0] in wholes
    short = False
    for part in parts:
        if not any(_stands_in(part, source) for source in sources):
            return "missing"
        if len(_WORD.findall(part)) < MIN_WORDS and not whole:
            short = True
    return "short" if short else "found"


def verdict(section: str, owner: OwnerWords) -> Verdict:
    """Which quotations of ``section`` the owner's words hold, word for word."""
    quoted = quotations(section)
    sources = [normalised(text) for text in owner.said]
    sources += [normalised(text) for _path, text in owner.files]
    wholes = {_trimmed(text) for text in owner.said}
    judged = [(quotation, _judged(quotation, sources, wholes)) for quotation in quoted]
    return Verdict(
        quotations=tuple(quoted),
        missing=tuple(quotation for quotation, found in judged if found == "missing"),
        short=tuple(quotation for quotation, found in judged if found == "short"))


# --- the sentences the Planner reads ---------------------------------------------------


def _shown(quotation: str) -> str:
    one = " ".join(quotation.split())
    if len(one) > SHOWN_CHARS:
        one = one[:SHOWN_CHARS - 1] + "…"
    return f"“{one}”"


def _listed(items) -> str:
    items = list(items)
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def where_looked(owner: OwnerWords) -> str:
    """The two sentences that say where the owner's words were looked for: the
    session's messages and answers, and the files only the owner changes."""
    count = len(owner.said)
    if count == 0:
        said = ("This session holds no message or answer of the owner: a message the"
                " system wrote, such as a re-plan's, and your own questions do not"
                " count.")
    else:
        what = ("message or answer" if count == 1 else "messages and answers")
        said = (f"It looked in the owner's {count} {what} in this session, not in a"
                f" message the system wrote, such as a re-plan's, nor in your own"
                f" questions.")
    paths = sorted({path for path, _text in owner.files})
    if paths:
        files = (f"It also looked in {_listed(paths)}, which only the owner changes and"
                 f" this session read with `read_file`.")
    elif owner.owner_only:
        shown = list(owner.owner_only[:PATHS_SHOWN])
        more = len(owner.owner_only) - len(shown)
        named = ", ".join(shown) + (f" and {more} more" if more > 0 else "")
        files = (f"Of the files only the owner changes ({named}), this session read"
                 f" none: `read_file` reads one.")
    else:
        files = "This project names no file that only the owner changes."
    return f"{said} {files}"


#: What the Planner can do, said at the end of every refusal of a quotation.
WAY_OUT = ("Quote the owner's own words between quotation marks or as a `>` block —"
           " a whole message or answer, or at least three words of one — and put the"
           " names of tests, files and code between backticks. If the owner did not"
           " say that the rule is replaced, ask the owner with `ask_user_question`,"
           " or file the Task as the type it is: a `feature` leaves every existing"
           " test as it is.")


def refusal(found: Verdict, owner: OwnerWords) -> str | None:
    """The refusal of a section whose quotation was not found, or ``None``."""
    if found.holds:
        return None
    looked = where_looked(owner)
    if not found.quotations:
        return ("`goal`: the section `## Rule it replaces` holds no quotation of the"
                " owner, so it does not show where the owner said that the rule is"
                f" replaced. {looked} {WAY_OUT}")
    sentences = []
    if found.missing:
        sentences.append(
            "`goal`: the section `## Rule it replaces` quotes words that were not"
            f" found, word for word, in what the owner said or wrote:"
            f" {_listed(_shown(quote) for quote in found.missing)}.")
    if found.short:
        lead = "`goal`: the section `## Rule it replaces` quotes" if not found.missing \
            else "And it quotes"
        sentences.append(
            f"{lead} {_listed(_shown(quote) for quote in found.short)}, under three"
            f" words and no whole message or answer of the owner, which shows nothing"
            f" about where the owner said so.")
    return " ".join(sentences + [looked, WAY_OUT])


def replan_refusal(task: int, was: str, owner: OwnerWords) -> str | None:
    """The refusal of a ``change`` that replaces Task ``task``, a failed Task of
    type ``was``, filed while no word of the owner stands after the re-plan; or
    ``None``."""
    if owner.spoke_after_replan:
        return None
    after = "after the re-plan" if owner.replanned else "at all"
    return (f"`type`: Task {task} failed as a `{was}`, and a Task that replaces it is"
            f" a `change` only on the owner's word: no message or answer of the owner"
            f" stands in this session {after}. Ask the owner with `ask_user_question`"
            f" whether the rule is replaced, and quote the answer in `## Rule it"
            f" replaces`; or file the re-cut as a `{was}`.")


# --- the session's facts ---------------------------------------------------------------


def _is_session(session) -> bool:
    try:
        uuid.UUID(str(session))
    except (ValueError, AttributeError, TypeError):
        return False
    return True


def _asked(payload: dict) -> tuple[str, ...]:
    """The Planner's own question texts in one ``question`` event: the
    ``question`` of each of the call's questions (``agentctl/tph/tools.py``,
    ``ask_user_question``)."""
    arguments = payload.get("arguments")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            arguments = None
    if not isinstance(arguments, dict):
        return ()
    items = arguments.get("questions")
    items = items if isinstance(items, list) else [arguments]
    return tuple(item["question"].strip() for item in items
                 if isinstance(item, dict) and isinstance(item.get("question"), str)
                 and item["question"].strip())


def _answered(content, asked: tuple[str, ...]) -> list:
    """The owner's own words in an answer: its text with the Planner's
    question texts taken out. The Planning view posts one line
    ``<question>: <the chosen option or the typed text>`` per question
    (``planner_panel/public/view-planning.js``), so what is left is one answer
    per question — a bare "Ja" among them."""
    if not isinstance(content, str):
        return []
    pieces = [content]
    for question in sorted(set(asked), key=len, reverse=True):
        pieces = [part for piece in pieces for part in piece.split(question)]
    return [piece.strip().lstrip(":").strip() for piece in pieces]


def _owners(kind: str, payload: dict, asked: dict) -> list:
    """The owner's texts in one session event — none when it is not the
    owner's. ``asked`` holds the Planner's question texts by the id of the call
    that asked them, which an answer names."""
    if kind == "user" and payload.get("by") is None:
        texts = [payload.get("content")]
    elif kind == "attachment" and payload.get("by") is None:
        texts = [payload.get("text")]
    elif kind == "answer":
        texts = _answered(payload.get("content"), asked.get(str(payload.get("id")), ()))
    else:
        return []
    return [text for text in texts if isinstance(text, str) and text.strip()]


def _joined(pieces) -> list[str]:
    """The texts one file's answered pieces make, each piece at its offset: one
    text where the pieces meet or overlap, one more after a gap."""
    texts, start, current = [], None, ""
    for offset, text in sorted(pieces, key=lambda piece: piece[0]):
        text = text or ""
        if start is not None and offset <= start + len(current):
            if offset + len(text) > start + len(current):
                current = current[:offset - start] + text
            continue
        if start is not None:
            texts.append(current)
        start, current = offset, text
    if start is not None:
        texts.append(current)
    return texts


def _project(conn, project: str) -> tuple[tuple, frozenset]:
    """``(patterns, written)``: the project's patterns of files only the owner
    changes — its own Protected Paths, less ``written`` — and ``written``, the
    paths in that list that another hand's text reaches by design: the
    Architecture Model, which the Model Worker adds to, and the Decision
    Record, whose entries the Planner proposes (``agentctl/decision_proposals.py``)."""
    row = conn.execute("SELECT protected_paths, architecture_path, decisions_path"
                       " FROM projects WHERE slug = %s", (project,)).fetchone()
    if row is None:
        return (), frozenset()
    written = frozenset(path for path in row[1:] if path)
    return tuple(pattern for pattern in (row[0] or ()) if pattern not in written), written


def of_session(conn, session, project: str) -> OwnerWords:
    """What the owner said or wrote in ``session``, for a Task of ``project``.

    Read in the caller's transaction, which this never ends: filing tools read
    first and write after.
    """
    patterns, written = _project(conn, project)
    if not _is_session(session):
        return OwnerWords(owner_only=patterns)
    said, owner_seqs, replanned_at = [], [], None
    asked: dict = {}
    for seq, kind, payload in conn.execute(
            "SELECT seq, kind, payload FROM planner_events WHERE session = %s::uuid"
            " ORDER BY seq", (str(session),)).fetchall():
        if isinstance(payload, str):
            payload = json.loads(payload or "{}")
        payload = payload if isinstance(payload, dict) else {}
        if kind == "user" and payload.get("by") == "system" \
                and payload.get("action") == "re-plan":
            replanned_at = seq
        if kind == "question":
            # A call id is the turn's step and the call's place in it, so a
            # later turn may ask under the same id: the latest question holds.
            asked[str(payload.get("id"))] = _asked(payload)
            continue
        for text in _owners(kind, payload, asked):
            said.append(text)
            owner_seqs.append(seq)
    pieces: dict = {}
    for path, commit, offset, text in conn.execute(
            "SELECT r.path, r.commit_sha, r.offset_chars, r.text FROM planner_reads r"
            " JOIN projects p ON p.id = r.project_id WHERE p.slug = %s"
            " AND r.session = %s AND r.state = 'answered' AND r.text IS NOT NULL"
            " ORDER BY r.id", (project, str(session))).fetchall():
        # The path as the builder read it: a leading `./` names the same file.
        while path.startswith("./"):
            path = path[2:]
        if path in written or not any(gates.matches(path, pattern)
                                      for pattern in patterns):
            continue
        pieces.setdefault((path, commit), []).append((offset or 0, text))
    files = tuple((path, text) for (path, _commit), parts in pieces.items()
                  for text in _joined(parts))
    after = replanned_at if replanned_at is not None else 0
    return OwnerWords(said=tuple(said), files=files, owner_only=patterns,
                      spoke_after_replan=any(seq > after for seq in owner_seqs),
                      replanned=replanned_at is not None)
