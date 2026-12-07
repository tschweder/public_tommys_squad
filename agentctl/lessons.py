"""agentctl/lessons.py — the lesson store.

A **Lesson** is one record of how the software failed, computed from the Queue's
own facts at no token cost, with a stable signature and the evidence it was read
from (``CONTEXT.md`` *Lesson*). This module is the *store* and nothing
more: ``record`` writes one insert-only row through the database's own
``tomsquad_record_lesson`` function, ``for_pass`` and ``counts`` read it back,
and ``signature`` is the identity that makes the same failure on two cases one
signature rather than two.

It decides nothing. Every function here returns a
record, a string or a count — never a verdict, a decision or anything a gate, a
retry, a Task state or a draft status could be computed from. ``agentctl/carry.py``
does not import it, and nothing that runs the Scheduler may: a lesson becomes
work only as a change the human writes up or a skill proposal the human approves.

Insert-only is enforced where it can be — ``0017_lessons.sql`` — not here: no
role has INSERT, UPDATE or DELETE on the table, a trigger refuses UPDATE and
DELETE to every role, and the one writer is a ``SECURITY DEFINER`` function the
builder's and the panel's roles may execute. The Planner may read.
"""

from __future__ import annotations

import hashlib
import re

from . import debuglog

COMPONENT = "lessons"

#: The gates a lesson is drawn from, exactly the ones the lesson detector's rules observe. It
#: is documentation of the vocabulary the Scheduler already writes,
#: never a constraint: the store records whatever gate the pass observed.
LESSON_GATES = ("paths", "protected", "frozen", "red", "green", "report", "size")

#: A normalised reason is the signature's own tail: it stays short, because it is
#: a pattern and not the record of one failure (the same rule as the skill detector's).
NORM_CHARS = 200

#: Every run of digits, and every hex run of seven or more characters — a commit
#: sha, a count, an id — becomes one ``#``. The hex alternative comes first, so a
#: seven-character hex run is one ``#`` rather than its digits alone.
_NUMBERISH = re.compile(r"[0-9a-fA-F]{7,}|\d+")

#: Every path-like token — anything with a separator — becomes ``<path>``, so the
#: same refusal about ``tests/test_utils.py`` and about ``src/core.py`` is one
#: signature.
_PATHISH = re.compile(r"[A-Za-z0-9_.-]*[/\\][A-Za-z0-9_./\\-]+")


class LessonsRefused(RuntimeError):
    """The facts handed to :func:`record` do not name a lesson."""


def signature(gate: str, reason: str) -> str:
    """"A failure shape's identity: sixteen hex characters of sha256.

    The gate is lower-cased and stripped; the reason is normalised — paths
    replaced, digits and hashes replaced, whitespace collapsed, cut to
    :data:`NORM_CHARS` — so ids, counts, paths and Task numbers never split one
    failure into several. The same failure on two cases is one signature, and
    two genuinely different failures are two. Stable across runs.
    """
    payload = f"{(gate or '').strip().lower()}\n{_normalise(reason)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def record(conn, **facts) -> int:
    """Write one lesson through the database's own function and return its id.

    ``facts`` names the lesson: ``pass`` (or ``pass_id`` — ``pass`` is a Python
    keyword and cannot be written as one), ``case_slug``, ``gate``, ``reason``,
    and optionally ``task_id``, ``epoch``, ``stage``, ``evidence`` and
    ``signature``. A missing signature is computed from the gate and the reason;
    a fact the lesson cannot do without is refused by name rather than stored
    empty. One ``lesson.recorded`` event is emitted with the pass, the case, the
    gate and the signature — never the evidence text inline, which belongs in a
    blob and not in an event.
    """
    pass_id = _fact(facts, "pass", "pass_id")
    case_slug = _fact(facts, "case_slug", "case")
    gate = _fact(facts, "gate")
    reason = _fact(facts, "reason")
    signed = facts.get("signature")
    if not isinstance(signed, str) or not signed.strip():
        signed = signature(gate, reason)

    lesson_id = conn.execute(
        "SELECT tomsquad_record_lesson(%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (pass_id, case_slug, facts.get("task_id"), facts.get("epoch"),
         facts.get("stage"), gate, reason,
         signed, facts.get("evidence") or "")).fetchone()[0]
    conn.commit()

    debuglog.emit(COMPONENT, "lesson.recorded", **{
        "pass": pass_id,
        "case": case_slug,
        "gate": gate,
        "signature": signed,
        "lesson": int(lesson_id),
        "task": facts.get("task_id"),
        "stage": facts.get("stage"),
    })
    return int(lesson_id)


def for_pass(conn, pass_id) -> list[dict]:
    """This pass's lessons, in the order they were recorded. Read-only."""
    rows = conn.execute(
        "SELECT id, pass, case_slug, task_id, epoch, stage, gate, reason,"
        " signature, evidence, created_at FROM lessons WHERE pass = %s"
        " ORDER BY id", (pass_id,)).fetchall()
    return [{"id": row[0], "pass": row[1], "case_slug": row[2], "task_id": row[3],
             "epoch": row[4], "stage": row[5], "gate": row[6], "reason": row[7],
             "signature": row[8], "evidence": row[9], "created_at": row[10]}
            for row in rows]


def counts(conn, pass_id) -> dict:
    """How many lessons this pass recorded, per case and per signature.

    The two counts the panel reports, and the only query the panel makes:
    the shape is ``{"per_case": {...}, "per_signature":
    {...}}``. Read-only, no model, no second query in the caller.
    """
    per_case: dict[str, int] = {}
    for case_slug, total in conn.execute(
            "SELECT case_slug, count(*) FROM lessons WHERE pass = %s"
            " GROUP BY case_slug ORDER BY case_slug", (pass_id,)).fetchall():
        per_case[case_slug] = int(total)
    per_signature: dict[str, int] = {}
    for signed, total in conn.execute(
            "SELECT signature, count(*) FROM lessons WHERE pass = %s"
            " GROUP BY signature ORDER BY signature", (pass_id,)).fetchall():
        per_signature[signed] = int(total)
    return {"per_case": per_case, "per_signature": per_signature}


# --- small helpers -------------------------------------------------------------


def _fact(facts: dict, *names: str) -> str:
    """One required fact, by any of its names, or a refusal naming the first."""
    for name in names:
        value = facts.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    raise LessonsRefused(f"a lesson names no {names[0]}: {names[0]} is required")


def _normalise(reason: str) -> str:
    """Lower-case, paths to ``<path>``, digits and hashes to ``#``, 200 kept."""
    text = _PATHISH.sub("<path>", reason or "")
    text = _NUMBERISH.sub("#", text)
    return " ".join(text.lower().split())[:NORM_CHARS]
