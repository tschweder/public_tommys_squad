"""agentctl/decisions.py — the Decision Record: one file every agent reads.

A Target Project that opts in keeps one Markdown file in its own repository —
``DECISIONS.md`` unless its project file names another path — and that file is
where the project's decisions are entered: what was decided, and a link to the
place in the repository where the decision lives. "The architecture is modelled
in Structurizr" is an entry that links the workspace; "amounts are read as
written in docs/FORMAT.md" is one that links the contract. The file is the one
place an agent looks to learn where things are, what was decided and how it is
done here, and everything else is found from it by following a link.

What makes it the single source and not one more document:

- **Everybody gets the same text.** The Scheduler reads the file at the commit
  a Task starts from and carries it in every Worker's Task Briefing; the builder
  records it for every new default-branch head, and the Planner's system message
  carries that record. No agent has to know that the file exists.
- **Only the human changes it.** The path is a Protected Path for every Worker;
  an entry gets in by the human's own commit or by a `protected` Task whose
  Approval names the file.
- **Its links are checked, without a model.** A link that names a path the
  commit does not hold is listed as broken beside the text, a file the project
  switched on elsewhere (the Architecture Model) and the record does not link is
  listed as unlinked, and a change that removes a file an entry links to is an
  advisory Finding (``agentctl/findings.py``).

This module is the reading and nothing else: a tree on disk and a path in,
plain data out. It never runs Git, calls a model or writes a file.

The format is Markdown as a person writes it. A level-two heading opens an
entry; an entry whose heading starts with an id (``D7``, ``ADR-12``) is known by
it. A link is an inline Markdown link whose target is a path — relative to the
record's own directory, as Markdown resolves it, or from the repository root
when it starts with ``/``. A web address, an anchor and anything inside a
fenced code block are not links to a file and are left alone.
"""

# debug: exempt — pure functions

from __future__ import annotations

import hashlib
import posixpath
import re
import urllib.parse
from pathlib import Path

#: Where the record lives when the project file names no path.
DEFAULT_PATH = "DECISIONS.md"

VALID = "valid"
ABSENT = "absent"
INVALID = "invalid"
STATUSES = (VALID, ABSENT, INVALID)

#: A record larger than this is not read: it is an index, and an index this
#: size is no longer one.
RECORD_LIMIT_BYTES = 65536

#: How much of the text a Task Briefing and the Planner's system message
#: carry, and how much the compact briefing of a small model does. The file
#: itself stays readable in full at its path.
CARRIED_CHARS = 8000
COMPACT_CHARS = 1500

_FENCE = re.compile(r"^(```|~~~)")
_HEADING = re.compile(r"^##\s+(.*?)\s*#*\s*$")
_ENTRY_ID = re.compile(r"^([A-Z][A-Za-z]{0,5}-?\d+)\b[\s:.–—-]*(.*)$")
_LINK = re.compile(r"!?\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def _prose(text: str) -> list[str]:
    """The lines of ``text`` with every fenced code block blanked.

    A link inside a fence is an example of a link, and a ``##`` inside one is
    not a heading. The line count is kept, so nothing downstream shifts.
    """
    lines, fenced = [], None
    for line in text.splitlines():
        marker = _FENCE.match(line.lstrip())
        if fenced is None and marker:
            fenced = marker.group(1)
            lines.append("")
        elif fenced is not None:
            if marker and marker.group(1) == fenced:
                fenced = None
            lines.append("")
        else:
            lines.append(line)
    return lines


def _resolved(target: str, directory: str) -> str | None:
    """The repository path a link target names, or ``None`` for no file link.

    ``None`` is a web address, a mail address or an anchor in the same file. A
    target that climbs out of the repository is returned as it was written, so
    it is reported as broken rather than silently dropped.
    """
    target = urllib.parse.unquote(target.strip())
    if not target or target.startswith("#") or target.startswith("//"):
        return None
    if _SCHEME.match(target):
        return None
    target = target.split("#", 1)[0].split("?", 1)[0]
    if not target:
        return None
    if target.startswith("/"):
        joined = posixpath.normpath(target.lstrip("/"))
    else:
        joined = posixpath.normpath(posixpath.join(directory, target))
    if joined == "." or joined.startswith("../") or joined == "..":
        return target
    return joined


def entries(text: str, path: str = DEFAULT_PATH) -> list[dict]:
    """The record's entries, in order: ``{"id", "title", "links"}`` each.

    An entry is what stands under one level-two heading. ``links`` are the
    repository paths its text links, resolved and in the order written, each
    once. Text above the first heading belongs to no entry; its links are
    reported under an entry with an empty title, so a link is never lost.
    """
    directory = posixpath.dirname(path)
    found: list[dict] = [{"id": None, "title": "", "links": []}]
    for line in _prose(text):
        heading = _HEADING.match(line)
        if heading:
            title = heading.group(1).strip()
            known = _ENTRY_ID.match(title)
            found.append({"id": known.group(1) if known else None,
                          "title": (known.group(2).strip() or title) if known
                          else title, "links": []})
            continue
        for target in _LINK.findall(line):
            resolved = _resolved(target, directory)
            if resolved is not None and resolved not in found[-1]["links"]:
                found[-1]["links"].append(resolved)
    if not found[0]["links"]:
        found = found[1:]
    return found


def links(record_entries) -> list[str]:
    """Every path the entries link, each once, in the order first written."""
    seen: list[str] = []
    for entry in record_entries:
        for link in entry["links"]:
            if link not in seen:
                seen.append(link)
    return seen


def _exists(tree: Path, link: str) -> bool:
    """Whether ``link`` names a file or a directory inside ``tree``."""
    if link.startswith("/") or link.startswith("..") or "\x00" in link:
        return False
    return (tree / link).exists()


def read(tree, path: str = DEFAULT_PATH, *, expected=()) -> dict:
    """The Decision Record of one tree, as plain data.

    ``tree`` is a commit's files on disk — the Scheduler's own export — and
    ``path`` the record's place in it. ``expected`` are paths the project
    switched on elsewhere and the record should therefore link (the
    Architecture Model's workspace); the ones it does not are ``unlinked``.

    The answer always has the same keys. ``status`` is ``absent`` when the tree
    holds no such file, ``invalid`` when it cannot be read as UTF-8 text or is
    larger than :data:`RECORD_LIMIT_BYTES` (``error`` says which), and ``valid``
    otherwise — an empty record is a valid one. Only a valid record has
    ``text``, ``sha256``, ``entries``, ``links``, ``broken`` and ``unlinked``.
    """
    record = {"path": path, "status": ABSENT, "sha256": None, "bytes": 0,
              "text": "", "entries": [], "links": [], "broken": [],
              "unlinked": [], "error": None}
    tree = Path(tree)
    source = tree / path
    if path.startswith("/") or ".." in Path(path).parts or not source.is_file():
        return record
    raw = source.read_bytes()
    record["bytes"] = len(raw)
    if len(raw) > RECORD_LIMIT_BYTES:
        return {**record, "status": INVALID,
                "error": f"{len(raw)} bytes — a Decision Record holds at most"
                         f" {RECORD_LIMIT_BYTES}; move detail into the files it"
                         f" links"}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        return {**record, "status": INVALID,
                "error": f"not UTF-8 text: {error.reason} at byte {error.start}"}
    found = entries(text, path)
    linked = links(found)
    return {**record, "status": VALID, "text": text,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "entries": found, "links": linked,
            "broken": [link for link in linked if not _exists(tree, link)],
            "unlinked": [name for name in expected
                         if name and name not in linked]}


def facts(record: dict) -> dict:
    """What a record says about itself without its text: for a log, a row, a
    manifest. The keys an Evidence Package holds for the execution's record."""
    return {"path": record["path"], "status": record["status"],
            "sha256": record["sha256"], "bytes": record["bytes"],
            "entries": [{"id": entry["id"], "title": entry["title"],
                         "links": list(entry["links"])}
                        for entry in record["entries"]],
            "broken": list(record["broken"]),
            "unlinked": list(record["unlinked"]),
            "error": record["error"]}


def carried(record: dict | None, limit: int = CARRIED_CHARS) -> str:
    """The text an agent is given for this record, or the empty string.

    A valid record is its own text — cut at ``limit`` characters with a line
    that says so and names the file — followed by what the link check found:
    the links that do not resolve at this commit, and the files the project
    switched on that the record does not link. A record that is absent or
    invalid is one sentence saying so, because an agent told nothing would
    assume there are no decisions. A project that has not opted in passes
    ``None`` and gets the empty string.
    """
    if not record:
        return ""
    path = record["path"]
    if record["status"] == ABSENT:
        return (f"This project keeps its decisions in `{path}`, and the commit"
                f" you start from holds no such file.")
    if record["status"] != VALID:
        return (f"This project keeps its decisions in `{path}`, and the file"
                f" could not be read: {record.get('error') or 'invalid'}.")
    text = record["text"].strip("\n")
    if len(text) > limit:
        text = (text[:limit].rstrip()
                + f"\n\n[cut at {limit} characters — read `{path}` for the rest]")
    notes = []
    if record["broken"]:
        notes.append("Links in it that name no file at this commit: "
                     + ", ".join(f"`{link}`" for link in record["broken"]) + ".")
    if record["unlinked"]:
        notes.append("Switched on for this project and not linked from it: "
                     + ", ".join(f"`{name}`" for name in record["unlinked"]) + ".")
    return "\n\n".join([text, *notes]) if text or notes else ""


def orphaned(record: dict | None, removed) -> list[dict]:
    """The entries a change leaves pointing at nothing.

    ``removed`` are the paths a change deletes. Each one an entry links is
    answered as ``{"path", "entry"}`` — the entry's id, or its title when it
    has none — in the order the record lists them. A directory link is
    orphaned by nothing here: only the removal of the linked path itself is.
    """
    if not record or record.get("status") != VALID:
        return []
    gone = set(removed)
    found = []
    for entry in record["entries"]:
        for link in entry["links"]:
            if link in gone:
                found.append({"path": link,
                              "entry": entry["id"] or entry["title"] or "(top)"})
    return found
