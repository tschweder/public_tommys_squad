"""agentctl/pdocs.py — documentation units and stamps.

A Target Project's documentation drifts from its code one pull request at a
time, so "keep the docs current" is a promise unless a machine can decide
staleness. This module is that decision, and nothing else:

- a **unit** is a Markdown file whose front matter declares ``covers`` — the
  globs of the source paths it documents — and carries ``stamp``, ``status``
  and ``stale_since``;
- a unit's **stamp** is the sha256 over the sorted ``<path>\\0<content hash>``
  lines of every regular file under the tree that any ``covers`` glob matches,
  with ``.git`` excluded. It is computed from a tree on disk, so it is
  reproducible, needs no Git history and moves with one byte of a covered file;
- a unit is **stale** when its stamp is empty or differs from the stamp
  recomputed on the tree.

The front matter is written only by the Scheduler, which is why the
marking functions are text in, text out: ``mark_stale`` and ``mark_fresh``
return a new text in which only the keys they own changed and the body is byte
for byte the same.

Everything here reads a tree and returns text. It never runs Git, never calls a
model and holds no state. The one fact it does not invent is the changelog
fragment's date: it is read from ``facts["date"]``, and only a caller that
passes nothing gets the day the fragment was rendered.

``changelog_fragment(facts)`` is rendered from the Scheduler's own facts:

- ``task_id`` and ``task_title`` (``task``/``title`` are accepted too);
- ``date`` — an ISO 8601 day, ``YYYY-MM-DD``;
- ``stages`` — a list of mappings carrying a name (``type``, ``stage`` or
  ``name``) and a verdict (``verdict``, ``outcome``, ``result``, ``gate`` or
  ``status``), or a mapping of name to verdict;
- ``changes`` — ``(status, path)`` pairs as ``Checkout.changes()`` returns
  them, or the same rendered as strings;
- ``note`` — the Reporter's note, the only model text in the fragment, and it
  is labelled as such.
"""

# debug: exempt — pure functions

from __future__ import annotations

import datetime
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from .gates import matches

# The front matter keys of a unit, in the order they are written.
UNIT_KEYS = ("covers", "stamp", "status", "stale_since")
FRESH = "fresh"
STALE = "stale"
STATUSES = (FRESH, STALE)

DASH = "—"
NONE = "(none)"

# The paths no stamp ever reads: a tree may be a Git working copy, and its
# history is not a fact about its content.
EXCLUDED_DIRS = frozenset({".git"})

# ``---`` on its own line, the front matter, then ``---`` on its own line —
# the same front matter rule ``agentctl/skills.py`` reads.
_FRONT_MATTER = re.compile(
    r"\A---[ \t]*\r?\n(?P<front>.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)


@dataclass(frozen=True)
class Unit:
    """One documentation unit: what it covers, its stamp, and its body.

    ``stale_since`` is the id of the Task that made the unit stale, or None.
    An empty ``stamp`` is a unit that has never been stamped — stale by
    definition.
    """

    covers: tuple = ()
    stamp: str = ""
    status: str = FRESH
    stale_since: int | None = None
    body: str = ""

    def __post_init__(self):
        covers = self.covers
        if isinstance(covers, str):
            covers = (covers,)
        object.__setattr__(self, "covers", tuple(str(cover) for cover in covers or ()))
        object.__setattr__(self, "stamp", _stamp_text(self.stamp))
        object.__setattr__(self, "status", _status(self.status))
        object.__setattr__(self, "stale_since", _task_id(self.stale_since))


# --- reading a unit --------------------------------------


def load_unit(text) -> Unit | None:
    """The unit ``text`` declares, or None when it is not a unit.

    A file whose front matter has no ``covers`` — and a file with no front
    matter, front matter that does not parse, or ``covers`` that is not a
    non-empty list of globs — is not a unit: it is prose, and it is left
    alone. This is a reader, never a validator: a Worker's stray Markdown file
    must not be able to fail anything by being unreadable.
    """
    if not isinstance(text, str):
        return None
    match = _FRONT_MATTER.match(text)
    if match is None:
        return None
    front = _front(match.group("front"))
    covers = _covers(front.get("covers"))
    if covers is None:
        return None
    return Unit(covers=covers, stamp=front.get("stamp"),
                status=front.get("status"), stale_since=front.get("stale_since"),
                body=text[match.end():])


def units(tree, docs_dir: str = "docs") -> dict[str, Unit]:
    """Every unit under ``docs_dir``, keyed by its path relative to ``tree``.

    ``docs_dir`` is relative to the tree, as a project file declares it. The
    changelog fragments live in ``docs_dir/changes/`` and are not units; a file
    without ``covers`` is not one either, so it is not returned.
    """
    root = Path(tree)
    base = root / str(docs_dir)
    if not base.is_dir():
        return {}
    changes = (Path(str(docs_dir)) / "changes").as_posix()
    found: dict[str, Unit] = {}
    for path in sorted(base.rglob("*.md")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if EXCLUDED_DIRS.intersection(Path(rel).parts):
            continue
        if rel == changes or rel.startswith(changes + "/"):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        unit = load_unit(text)
        if unit is not None:
            found[rel] = unit
    return found


# --- what a unit says ----------------------------------
#
# The panel reads a project's documentation from the Queue, because it holds no
# checkout of a Target Project and PostgreSQL is its only channel.
# What it reads is the unit's own text, recorded here from the `Unit`
# the Scheduler's pass already parsed: every function below is pure, takes the
# text it judges, and decides nothing — no stamp, no status and no front matter
# is computed or written by any of them.

#: How much of a unit's body the Queue holds. A body over this is cut and the
#: row says so (``truncated``), so a reader can tell a short unit from one it is
#: shown only a part of.
BODY_LIMIT = 65536

# A level-one heading; the fence that opens or closes a code block; a Markdown
# inline link; a reference definition ("[id]: target …"); an inline code span.
_H1 = re.compile(r"^#[ \t]+(.+?)[ \t]*$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_LINK = re.compile(r"\[[^\]]*\]\((?P<target>[^)\s]*)(?:\s+\"[^\"]*\")?\)")
_DEFINITION = re.compile(r"^\s*\[[^\]]+\]:\s")
_INLINE_CODE = re.compile(r"`[^`\n]*`")


def title(body, path: str = "") -> str:
    """A unit's title: its first level-one heading, or its path.

    A ``#`` inside a fenced code block, a level-two heading and prose are not a
    title. The path is the honest answer for a unit that declares none, because
    it is what the panel lists the unit under.
    """
    for line in _outside_fences(body or ""):
        match = _H1.match(line)
        if match is not None:
            return match.group(1).strip()
    return str(path or "")


def link_targets(body) -> list[str]:
    """The inline-link targets a body names, in order, deduplicated.

    Only an inline link is a target: a bare URL, an autolink, a reference link
    and its definition, and anything inside a fenced block or an inline code
    span contribute nothing, because a target is a path the unit names rather
    than text that happens to look like one. An anchor (``#…``) and a query
    string (``?…``) are stripped, so a link to a section names no unit.
    """
    found: list[str] = []
    for line in _outside_fences(body or ""):
        if _DEFINITION.match(line):
            continue
        for match in _LINK.finditer(_INLINE_CODE.sub("", line)):
            target = match.group("target").split("#", 1)[0]
            target = target.split("?", 1)[0].strip()
            if target and target not in found:
                found.append(target)
    return found


def recorded(unit: Unit, path: str, commit: str | None = None) -> dict:
    """Every column one ``doc_units`` row records for a unit.

    The unit's own text — its title, the body cut at :data:`BODY_LIMIT`, the
    targets its inline links name and whether the body was cut — the commit it
    was read from, and the status, the stale-since Task and the stamp the unit's
    **own front matter** declares. This claims no verdict: the pass recomputes a
    stamp only for a unit whose covered paths moved, so a unit it did not flag
    keeps what it already carried. ``read_at`` is the database's own ``now()``
    when the row is written, and the body carries no front matter — the front
    matter has one writer and it is not a reader's.
    """
    whole = unit.body or ""
    kept = whole[:BODY_LIMIT]
    return {"title": title(kept, path),
            "body": kept,
            "links": link_targets(kept),
            "truncated": len(whole) > BODY_LIMIT,
            "read_commit": commit,
            "status": unit.status,
            "stale_since": unit.stale_since,
            "stamp": unit.stamp or None}


def _outside_fences(text: str):
    """The lines of ``text`` that are not inside a fenced code block."""
    fenced = False
    for line in text.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
            continue
        if not fenced:
            yield line


# --- the stamp -------------------------------------------


def stamp(tree, covers) -> str:
    """The sha256 of the covered files' sorted paths and content hashes.

    One line per regular file under ``tree`` that any glob in ``covers``
    matches — ``"<path>\\0<sha256 of the file's bytes>\\n"``, ``gates.matches``
    semantics, ``.git`` excluded — sorted, joined, hashed. No Git history is
    consulted, so a squash, a rebase or a fresh clone changes nothing.
    """
    root = Path(tree)
    patterns = [str(cover) for cover in (covers or ())]
    lines: list[str] = []
    for path in _files(root):
        rel = path.relative_to(root).as_posix()
        if not any(matches(rel, pattern) for pattern in patterns):
            continue
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            continue
        lines.append(f"{rel}\0{digest}\n")
    lines.sort()
    return hashlib.sha256("".join(lines).encode("utf-8")).hexdigest()


def is_stale(tree, unit: Unit) -> bool:
    """Whether ``unit`` is behind the tree: no stamp, or a different one."""
    if not unit.stamp:
        return True
    return unit.stamp != stamp(tree, unit.covers)


def _files(root: Path):
    """Every regular file under ``root``, ``.git`` excluded, in path order."""
    if not root.is_dir():
        return
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        if EXCLUDED_DIRS.intersection(path.relative_to(root).parts):
            continue
        yield path


# --- writing a unit's front matter (only the Scheduler does this) ---------------


def render_unit(unit: Unit) -> str:
    """A unit as text: the four keys in their fixed order, then its body."""
    return _front_text(unit.covers, unit.stamp, unit.status, unit.stale_since) \
        + (unit.body or "")


def mark_stale(text: str, task_id) -> str:
    """``text`` with ``status: stale`` and ``stale_since`` naming the Task.

    The covers, the stamp and the body are untouched: a stale unit still says
    which revision of its files it describes.
    """
    return _rewrite(text, status=STALE, stale_since=_task_id(task_id))


def mark_fresh(text: str, covers, stamp_value) -> str:
    """``text`` with fresh ``covers`` and ``stamp``, and no ``stale_since``."""
    return _rewrite(text, covers=covers, stamp=stamp_value, status=FRESH,
                    stale_since=None)


def _rewrite(text: str, **changes) -> str:
    """``text`` with the named front matter keys changed and nothing else."""
    match = _FRONT_MATTER.match(text or "")
    if match is None:
        front: dict = {}
        body = text or ""
    else:
        front = _front(match.group("front"))
        body = text[match.end():]

    covers = changes.get("covers", front.get("covers"))
    stamp_value = changes.get("stamp", front.get("stamp"))
    status = changes.get("status", front.get("status"))
    stale_since = changes["stale_since"] if "stale_since" in changes \
        else front.get("stale_since")
    return _front_text(covers, stamp_value, status, stale_since) + body


def _front_text(covers, stamp_value, status, stale_since) -> str:
    """The front matter block: the four keys, in their fixed order."""
    front = {
        "covers": list(_covers(covers) or ()),
        "stamp": _stamp_text(stamp_value),
        "status": _status(status),
        "stale_since": _task_id(stale_since),
    }
    dumped = yaml.safe_dump(front, sort_keys=False, default_flow_style=False,
                            allow_unicode=True)
    return "---\n" + dumped + "---\n"


# --- the changelog fragment ------------------------------


def changelog_fragment(facts: dict) -> str:
    """One Task's changelog fragment, from the Scheduler's own facts.

    The Task's id and title, the date, the Stages with their verdicts, the
    files changed, and the Reporter's note under a heading that says whose text
    it is. The facts' keys are the module docstring's; a fact that is missing
    reads `—`, so a Task that reported nothing still leaves a complete
    fragment.
    """
    facts = facts or {}
    lines = [f"# Task {_text(_first(facts, 'task_id', 'task'))} — "
             f"{_text(_first(facts, 'task_title', 'title'))}",
             "",
             f"Date: {_text(_first(facts, 'date') or datetime.date.today().isoformat())}",
             "",
             "## Stages",
             "",
             "| Stage | Verdict |",
             "|---|---|"]
    lines += _stage_rows(facts.get("stages")) or [f"| {DASH} | {DASH} |"]
    lines += ["", "## Files changed", ""]
    lines += _change_lines(facts.get("changes")) or [f"- {DASH}"]
    lines += ["", "## Note (model text)", "",
              _text(facts.get("note"), NONE), ""]
    return "\n".join(lines)


def _stage_rows(stages) -> list[str]:
    """One table row per Stage and its verdict, in the order given."""
    if isinstance(stages, dict):
        stages = [{"type": name, "verdict": verdict}
                  for name, verdict in stages.items()]
    rows: list[str] = []
    for stage in stages or ():
        if isinstance(stage, dict):
            name = _first(stage, "type", "stage", "name")
            verdict = _first(stage, "verdict", "outcome", "result", "gate",
                             "status")
        elif isinstance(stage, (tuple, list)) and len(stage) == 2:
            name, verdict = stage
        else:
            name, verdict = stage, ""
        rows.append(f"| {_text(name)} | {_text(verdict)} |")
    return rows


def _change_lines(changes) -> list[str]:
    """One line per changed path, ``(status, path)`` pairs or strings."""
    lines: list[str] = []
    for change in changes or ():
        if isinstance(change, (tuple, list)) and len(change) == 2:
            status, path = change
            lines.append(f"- {_text(status)} {_text(path)}")
        else:
            lines.append(f"- {_text(change)}")
    return lines


# --- small helpers --------------------------------------------------------------


def _front(raw: str) -> dict:
    """Front matter as a mapping; anything unreadable is an empty one."""
    try:
        parsed = yaml.safe_load(raw)
    except yaml.YAMLError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _covers(value) -> tuple[str, ...] | None:
    """``covers`` as a non-empty tuple of globs, or None when it is not one.

    A unit's front matter carries a YAML list; a ``Unit`` carries a tuple.
    Both are read here, and anything else — a string, a number, an empty list,
    a list with an empty entry — is not a declaration of covered paths.
    """
    if not isinstance(value, (list, tuple)) or not value:
        return None
    covers: list[str] = []
    for cover in value:
        if not isinstance(cover, str) or not cover.strip():
            return None
        covers.append(cover.strip())
    return tuple(covers)


def _stamp_text(value) -> str:
    """A stamp as text: absent, null and empty are all the empty stamp."""
    if value is None:
        return ""
    return str(value).strip()


def _status(value) -> str:
    """A unit's status: ``fresh`` or ``stale``; anything else is ``fresh``."""
    return value if value in STATUSES else FRESH


def _task_id(value) -> int | None:
    """A Task id, or None when the front matter does not carry one."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    return int(text) if text.isdigit() else None


def _first(facts: dict, *keys):
    """The first of ``keys`` that ``facts`` carries with a value."""
    for key in keys:
        value = facts.get(key)
        if value is not None and value != "":
            return value
    return None


def _text(value, default: str = DASH) -> str:
    """One fact as a line of text, or ``default`` when it is absent."""
    if value is None or value == "":
        return default
    return str(value)
