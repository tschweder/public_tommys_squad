"""agentctl/skill_detector.py — the suggestion detector.

A Worker repeats a mistake a short written instruction would have prevented, and
the pattern is visible in facts the Scheduler already holds. This module is the
detector that notices it: after a Task ends, it reads the queue's own attempts
and looks for two shapes — a gate that failed with the same normalised detail,
and a failed attempt that the next attempt of the same Worker recovered from —
and raises a Skill Suggestion when a signature occurs in at least three attempts
across at least two Tasks within thirty days.

Promotion: a suggestion is scoped to one
project, so a lesson that crosses the threshold in two or more projects is
offered once as a global suggestion. Promotion is still only a suggestion — it
drafts nothing, approves nothing and revives no suppression — and its threshold
and its grouping come from the queue, never from model text.

Three rules shape it, and each is a boundary rather than a preference:

- **It spends no tokens and reads no model text to decide anything.** A
  signature is the project, the kind, the gate and the Scheduler's own detail;
  a Failure Report is untrusted evidence, cited in the suggestion's excerpts and
  never a trigger.
- **It writes nothing except through ``tomsquad_raise_suggestion``.** No
  table is written here, and a refusal — a suppressed signature, or a project's
  fifth open suggestion — is an event, not an error.
- **It cannot change a Task.** ``detect()`` returns the suggestion ids it raised
  and touches nothing else; ``carry`` calls it after the Task's outcome is
  already committed, and swallows a detector failure.

The detector is pure Python over one read of the queue plus one function call,
so it costs a single query per project and nothing else.
"""

from __future__ import annotations

import re

import psycopg
from psycopg.types.json import Jsonb

from . import debuglog

COMPONENT = "skills"

# The threshold: three attempts, across two Tasks, in thirty days.
MIN_ATTEMPTS = 3
MIN_TASKS = 2
WINDOW = "30 days"

# The threshold for a pattern to be offered once, globally: two
# distinct projects. The global scope's own project token is the one
# ``tomsquad_propose_skill`` already writes for a global signature
# (``"global:planner:<name>"``), so a promoted signature is the pattern with
# that token in place of a project's slug.
MIN_PROJECTS = 2
GLOBAL = "global"

# A normalised detail is the signature's own tail, and it stays short: it is a
# pattern, not the record of one failure.
NORM_CHARS = 200
# The excerpts are untrusted model text cited as evidence, so they are bounded
# in both size and number: the evidence must not grow with the project's history.
EXCERPT_CHARS = 2000
EXCERPT_MAX = 5
UNTRUSTED = "untrusted model text"

# Every run of digits, and every hex string of seven or more characters, is a
# "#" — so a commit sha or a test count never splits one pattern into several.
# The hex alternative comes first, so a seven-character hex string is one "#"
# rather than its digits alone.
_NUMBERISH = re.compile(r"[0-9a-fA-F]{7,}|\d+")


def signature(project_slug, kind, gate, detail) -> str:
    """One pattern's identity: ``"<slug>:<kind>:<gate>:<norm>"``.

    ``detail`` is the Scheduler's own detail from an attempt's ``reason``
    (``"<gate>: <detail>"``); it is lower-cased, its digits and hashes are
    replaced with ``#``, its whitespace is collapsed and it is cut to
    :data:`NORM_CHARS` characters. Nothing a model wrote ever reaches this
    function.
    """
    return f"{project_slug}:{kind}:{gate}:{_normalise(detail)}"


def detect(conn, task_id) -> list:
    """Raise this Task's crossing patterns and return the suggestion ids.

    The candidates come from the Task's own attempts — every failed attempt's
    ``(gate, detail)``, and every Worker position whose attempt *n* failed where
    attempt *n + 1* passed — and each is then counted over the whole project's
    attempts in the last thirty days. A signature that crosses is raised through
    ``tomsquad_raise_suggestion`` (audience ``worker``, scope ``project``); when
    both kinds cross for one gate and detail, only the ``retry_lesson`` is
    raised. A refusal is emitted as ``skills.refused`` and the detector carries
    on with the next signature.
    """
    task = conn.execute(
        "SELECT t.project_id, t.claim_epoch, p.slug FROM tasks t"
        " JOIN projects p ON p.id = t.project_id WHERE t.id = %s",
        (task_id,)).fetchone()
    if task is None:
        return []
    project_id, epoch, slug = task

    rows = _project_attempts(conn, project_id)
    gate_keys, retry_keys, gate_counts, retry_counts = _patterns(rows, task_id)

    raised: list = []
    signatures: list = []
    for key in sorted(gate_keys | retry_keys):
        kind = _kind(key, gate_keys, retry_keys, gate_counts, retry_counts)
        if kind is None:
            continue
        counts = (gate_counts if kind == "gate_repeat" else retry_counts)[key]
        raised_signature = signature(slug, kind, key[0], key[1])
        signatures.append(raised_signature)
        evidence = {"attempts": counts["attempts"], "tasks": len(counts["tasks"]),
                    "gate": key[0], "detail": key[1],
                    "excerpts": _excerpts(counts["rows"])}
        try:
            raised.append(_raise(conn, slug, kind, raised_signature, evidence))
        except psycopg.Error as error:
            # The database refused: the signature is suppressed, or the project
            # already holds twenty open suggestions. That is an event —
            # never an error, and never a reason to stop looking.
            conn.rollback()
            debuglog.emit(COMPONENT, "skills.refused", project=project_id,
                          task=task_id, epoch=epoch, signature=raised_signature,
                          reason=_message(error))

    debuglog.emit(COMPONENT, "skills.detected", project=project_id, task=task_id,
                  epoch=epoch, signatures=signatures, raised=raised)
    return raised


def promote(conn) -> list:
    """Raise one global suggestion for every pattern open in two or more projects.

    A suggestion is scoped to one project; a lesson true everywhere
    should be offered once. Each open project-scoped suggestion is
    grouped by the pattern it carries — its signature without its own project's
    slug — and a pattern open in at least :data:`MIN_PROJECTS` distinct projects
    is raised once through ``tomsquad_raise_suggestion`` with no project, scope
    ``global``, the audience its project suggestions carry, and evidence naming
    the projects.

    Three rules are the database function's own and are deliberately not repeated here:
    a signature the human suppressed globally is refused; an already-promoted
    signature is one open row whose recurrence the function counts in its
    ``occurrences``; and the global scope holds at most twenty open suggestions. A
    refusal is emitted as ``skills.refused`` and the next pattern is tried.

    Promotion raises nothing but that suggestion: it writes no project
    suggestion, so a suppression a project holds is never revived, and it
    drafts, proposes and approves nothing.
    """
    rows = conn.execute(
        "SELECT s.id, s.kind, s.audience, s.signature, s.occurrences, p.slug"
        " FROM skill_suggestions s JOIN projects p ON p.id = s.project_id"
        " WHERE s.state = 'open' AND s.scope = 'project'"
        " ORDER BY s.id").fetchall()

    groups: dict = {}
    for _id, kind, audience, row_signature, occurrences, slug in rows:
        groups.setdefault(_core(row_signature, slug), []).append(
            {"kind": kind, "audience": audience, "occurrences": occurrences,
             "slug": slug})

    promoted: list = []
    for core in sorted(groups):
        group = groups[core]
        projects = sorted({entry["slug"] for entry in group})
        if len(projects) < MIN_PROJECTS:
            continue
        global_signature = f"{GLOBAL}:{core}"
        evidence = {"projects": projects,
                    "occurrences": sum(entry["occurrences"] for entry in group)}
        try:
            promoted.append(_raise(conn, None, group[0]["kind"], global_signature,
                                   evidence, audience=group[0]["audience"],
                                   scope="global"))
        except psycopg.Error as error:
            # The database refused: the signature is suppressed globally, or the
            # global scope already holds twenty open suggestions. As in detect(),
            # that is an event and never a reason to stop.
            conn.rollback()
            debuglog.emit(COMPONENT, "skills.refused", signature=global_signature,
                          projects=projects, reason=_message(error))
            continue
        debuglog.emit(COMPONENT, "skills.promoted", signature=global_signature,
                      projects=projects)
    return promoted


# --- the Task's candidates, and the project's counts ----------------------------


def _project_attempts(conn, project_id) -> list:
    """The project's attempts of the last thirty days, in position order.

    ``COALESCE(finished_at, started_at)`` is when the attempt happened; an
    attempt older than the window is not part of any count.
    """
    rows = conn.execute(
        "SELECT a.id, a.task_id, a.epoch, a.worker_id, a.attempt_no, a.outcome,"
        " a.reason, a.failure_report FROM attempts a JOIN tasks t ON t.id = a.task_id"
        " WHERE t.project_id = %s"
        "   AND COALESCE(a.finished_at, a.started_at) >= now() - %s::interval"
        " ORDER BY a.task_id, a.epoch, a.worker_id, a.attempt_no",
        (project_id, WINDOW)).fetchall()
    names = ("id", "task_id", "epoch", "worker_id", "attempt_no", "outcome",
             "reason", "failure_report")
    return [dict(zip(names, row)) for row in rows]


def _patterns(rows, task_id) -> tuple:
    """The Task's candidate keys, and every key's counts over the project.

    A position is ``(task, epoch, worker)`` — the series of attempts that all
    start from one commit — so "the next attempt passed" is read from
    that series alone. Only a ``fail`` attempt is a candidate or a count: an
    infrastructure failure judged no work and no gate refused it.
    """
    positions: dict = {}
    for row in rows:
        positions.setdefault(
            (row["task_id"], row["epoch"], row["worker_id"]), []).append(row)

    gate_keys: set = set()
    retry_keys: set = set()
    gate_counts: dict = {}
    retry_counts: dict = {}

    for (row_task, _epoch, _worker), group in positions.items():
        for index, row in enumerate(group):
            if row["outcome"] != "fail":
                continue
            parsed = _reason(row["reason"])
            if parsed is None:
                continue
            key = (parsed[0], _normalise(parsed[1]))
            _count(gate_counts, key, row)
            if row_task == task_id:
                gate_keys.add(key)
            if index + 1 < len(group) and group[index + 1]["outcome"] == "pass":
                _count(retry_counts, key, row)
                if row_task == task_id:
                    retry_keys.add(key)

    return gate_keys, retry_keys, gate_counts, retry_counts


def _kind(key, gate_keys, retry_keys, gate_counts, retry_counts):
    """Which kind this key crosses as, or None.

    A retry lesson is the narrower pattern — every matching retry is also a
    matching failure — so when both kinds cross for one gate and detail, the
    retry lesson is the one raised.
    """
    if key in retry_keys and _crosses(retry_counts[key]):
        return "retry_lesson"
    if key in gate_keys and _crosses(gate_counts[key]):
        return "gate_repeat"
    return None


def _crosses(counts) -> bool:
    return counts["attempts"] >= MIN_ATTEMPTS and len(counts["tasks"]) >= MIN_TASKS


def _count(index: dict, key, row) -> None:
    counts = index.setdefault(key, {"attempts": 0, "tasks": set(), "rows": []})
    counts["attempts"] += 1
    counts["tasks"].add(row["task_id"])
    counts["rows"].append(row)


# --- the suggestion, and its evidence -------------------------------------------


def _raise(conn, slug, kind, raised_signature, evidence, *, audience="worker",
           scope="project") -> int:
    """The database function, on this connection, as the builder — the only write."""
    suggestion = conn.execute(
        "SELECT tomsquad_raise_suggestion(%s, %s, %s, %s, %s, %s,"
        " 'builder')",
        (slug, kind, raised_signature, audience, scope,
         Jsonb(evidence))).fetchone()[0]
    conn.commit()
    return suggestion


def _core(row_signature: str, slug: str) -> str:
    """A project-scoped signature without its project: ``"<kind>:<gate>:<norm>"``.

    :func:`signature` writes ``"<slug>:"`` first, so removing that prefix leaves
    the pattern two projects can share — which is what promotion groups on.
    A signature that does not begin with its project's slug is kept
    whole: it belongs to the project it was raised for and groups with nothing.
    """
    prefix = f"{slug}:"
    if row_signature.startswith(prefix):
        return row_signature[len(prefix):]
    return row_signature


def _excerpts(rows, *, limit: int = EXCERPT_MAX) -> list:
    """The matching attempts' Failure Reports, cut and labelled as untrusted.

    Model-written text is cited and never a trigger, so each excerpt
    carries the label a reader — and ``skill_suggestions`` — must show.
    """
    excerpts: list = []
    for row in rows:
        text = (row["failure_report"] or "").strip()
        if not text:
            continue
        excerpts.append({"task": row["task_id"], "attempt": row["id"],
                         "label": UNTRUSTED, "text": text[:EXCERPT_CHARS]})
        if len(excerpts) >= limit:
            break
    return excerpts


# --- small helpers --------------------------------------------------------------


def _normalise(detail: str) -> str:
    """Lower-case, digits and hashes to ``#``, whitespace collapsed, 200 kept."""
    text = _NUMBERISH.sub("#", detail or "")
    return " ".join(text.lower().split())[:NORM_CHARS]


#: The gate a stall is recorded under. Its detail is the stop reason with the
#: stall's kind after it in brackets — ``stalled (re-read)`` — and the kind is
#: not part of the pattern: every kind of stall is the one signature a stall
#: always had, counted against one threshold.
STALLED = "stalled"


def _reason(reason):
    """``"<gate>: <detail>"`` as ``(gate, detail)``, or None when it has none.

    The split is on the first ``": "`` only: a gate's own detail may contain
    colons of its own (the builder writes the reason). A stall's detail is its
    stop reason, without the kind in brackets after it.
    """
    if not reason:
        return None
    gate, separator, detail = reason.partition(": ")
    if not separator:
        return None
    gate, detail = gate.strip(), detail.strip()
    if gate == STALLED:
        detail = detail.split(" (", 1)[0]
    return gate, detail


def _message(error) -> str:
    """The database's own refusal message, without psycopg's decoration."""
    primary = getattr(getattr(error, "diag", None), "message_primary", None)
    return primary or str(error)
