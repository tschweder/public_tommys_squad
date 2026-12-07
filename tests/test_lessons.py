"""tests/test_lessons.py — the lesson store.

A **Lesson** is one record of how the software failed, computed from the Queue's
own facts at no token cost, with a stable signature and the evidence it was read
from (``CONTEXT.md`` *Lesson*). This module is the *store*: one
insert-only row per lesson, the function that writes it, and the two read shapes
the panel and the Planner ask for. Nothing here computes a verdict, a retry, a
Task state or a draft status — a lesson decides nothing, and the only
way one becomes work is a Task the human files or a skill proposal the human
approves.

The store follows the repository's existing insert-only shapes
(``0010_replay.sql``, ``0015_architecture.sql``): the table has no UPDATE and no
DELETE grant to any role, a trigger refuses both *including* the owner, and the
one writer is a ``SECURITY DEFINER`` function the builder's and the panel's
roles may execute. The Planner may read and may not write.

Every test here is offline, costs nothing and touches no model.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import debuglog, lessons  # noqa: E402,F401
from _support import events  # noqa: E402,F401

ROOT = Path(__file__).resolve().parent.parent

#: The table's columns, in their contracted order.
COLUMNS = ["id", "pass", "case_slug", "task_id", "epoch", "stage", "gate",
           "reason", "signature", "evidence", "created_at"]

#: The three facts a lesson may leave empty: a pass that has no Task yet, a Task
#: execution that has no epoch yet, and a lesson drawn outside a Stage.
NULLABLE = {"task_id", "epoch", "stage"}

#: The reason every fixture below records, and its signature.
REASON = "attempt 3: 2 tests, 1 failure"

#: The function's own call shape, cast explicitly: the relation between the
#: nine facts is the point, and an untyped literal would let PostgreSQL answer
#: "no such function" instead of the refusal each test below is about.
CALL = ("SELECT tomsquad_record_lesson(%s::text, %s::text, %s::bigint,"
        " %s::bigint, %s::text, %s::text, %s::text, %s::text, %s::text)")


def _columns(conn) -> list[str]:
    return [row[0] for row in conn.execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = 'public' AND table_name = 'lessons'"
        " ORDER BY ordinal_position").fetchall()]


def _seed_task(conn, slug="lessons-target") -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, 'a task', 'acceptance', 'tommy', 'parked') RETURNING id",
        (project_id,)).fetchone()[0]
    conn.commit()
    return task_id


def _facts(**overrides) -> dict:
    """One lesson's facts. ``pass`` must travel in a dict: it is a Python keyword."""
    facts = {
        "pass": "pass-1",
        "case_slug": "click-3487",
        "task_id": None,
        "epoch": None,
        "stage": "implementation",
        "gate": "red",
        "reason": REASON,
        "evidence": "the JUnit report, as the Scheduler recorded it",
    }
    facts.update(overrides)
    return facts


def _record(conn, **overrides) -> int:
    return lessons.record(conn, **_facts(**overrides))


# --- the table ------------------------------------------------------------------


def test_the_table_has_exactly_the_contracted_columns(conn):
    assert _columns(conn) == COLUMNS


def test_only_task_epoch_and_stage_may_be_null(conn):
    nullable = {row[0] for row in conn.execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = 'public' AND table_name = 'lessons'"
        " AND is_nullable = 'YES'").fetchall()}
    assert nullable == NULLABLE


def test_a_lesson_is_recorded_through_the_function_and_read_back(conn):
    lesson_id = _record(conn)
    row = conn.execute(
        "SELECT pass, case_slug, task_id, epoch, stage, gate, reason, signature,"
        " evidence, created_at IS NOT NULL FROM lessons WHERE id = %s",
        (lesson_id,)).fetchone()
    assert row == ("pass-1", "click-3487", None, None, "implementation", "red",
                   REASON, lessons.signature("red", REASON),
                   "the JUnit report, as the Scheduler recorded it", True)


def test_the_signature_is_computed_when_the_facts_carry_none(conn):
    """A caller need not name the signature: the store computes the stable one."""
    _record(conn)
    stored = conn.execute("SELECT signature FROM lessons").fetchone()[0]
    assert stored == lessons.signature("red", REASON)


def test_the_ids_are_contiguous(conn):
    assert [_record(conn) for _ in range(3)] == [1, 2, 3]


def test_the_function_refuses_a_lesson_with_no_signature(conn):
    with pytest.raises(psycopg.Error) as refused:
        conn.execute(CALL, ("p", "c", None, None, "stage", "red", "a reason",
                            "", ""))
    assert "signature" in str(refused.value)
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM lessons").fetchone()[0] == 0


def test_the_function_refuses_a_lesson_with_no_gate(conn):
    with pytest.raises(psycopg.Error) as refused:
        conn.execute(CALL, ("p", "c", None, None, "stage", "", "a reason",
                            "sig", ""))
    assert "gate" in str(refused.value)
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM lessons").fetchone()[0] == 0


# --- insert-only, enforced ------------------------------------------------------


def test_a_lesson_cannot_be_updated_or_deleted_even_by_the_owner(conn):
    _record(conn)
    for statement in ("UPDATE lessons SET reason = 'x'",
                      "DELETE FROM lessons"):
        with pytest.raises(psycopg.Error):
            conn.execute(statement)
        conn.rollback()
    assert conn.execute("SELECT count(*) FROM lessons").fetchone()[0] == 1


@pytest.mark.parametrize("role", ["tomsquad_builder", "tomsquad_panel",
                                  "tomsquad_planner"])
def test_no_role_may_update_or_delete_a_lesson(conn, role):
    _record(conn)
    conn.execute(f"SET ROLE {role}")
    for statement in ("UPDATE lessons SET reason = 'x'",
                      "DELETE FROM lessons"):
        with pytest.raises(psycopg.Error):
            conn.execute(statement)
        conn.rollback()
        conn.execute(f"SET ROLE {role}")
    conn.execute("RESET ROLE")
    assert conn.execute("SELECT count(*) FROM lessons").fetchone()[0] == 1


@pytest.mark.parametrize("role", ["tomsquad_builder", "tomsquad_panel",
                                  "tomsquad_planner"])
def test_no_role_may_insert_a_lesson_directly(conn, role):
    """The function is the one writer; the table itself is not writable."""
    conn.execute(f"SET ROLE {role}")
    with pytest.raises(psycopg.Error):
        conn.execute(
            "INSERT INTO lessons (pass, case_slug, gate, reason, signature)"
            " VALUES ('p', 'c', 'red', 'r', 'sig')")
    conn.rollback()
    conn.execute("RESET ROLE")
    assert conn.execute("SELECT count(*) FROM lessons").fetchone()[0] == 0


def test_the_builder_and_the_panel_may_record_and_read(conn):
    for role in ("tomsquad_builder", "tomsquad_panel"):
        conn.execute(f"SET ROLE {role}")
        lesson_id = conn.execute(
            CALL, ("pass-1", "click-3487", None, None, "implementation", "red",
                   REASON, "sig", "")).fetchone()[0]
        conn.commit()
        assert conn.execute("SELECT count(*) FROM lessons").fetchone()[0] >= 1
        conn.commit()
        conn.execute("RESET ROLE")
        assert lesson_id is not None


def test_the_planner_may_read_and_may_not_record(conn):
    _record(conn)
    conn.execute("SET ROLE tomsquad_planner")
    assert conn.execute("SELECT count(*) FROM lessons").fetchone()[0] == 1
    conn.commit()
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(
            CALL, ("pass-1", "click-3487", None, None, "implementation", "red",
                   REASON, "sig", ""))
    conn.rollback()
    conn.execute("RESET ROLE")
    assert conn.execute("SELECT count(*) FROM lessons").fetchone()[0] == 1


# --- the signature is the identity ----------------------------------------------


def test_the_signature_is_hash_shaped_and_deterministic():
    one = lessons.signature("red", REASON)
    assert re.fullmatch(r"[0-9a-f]{16}", one)
    assert one == lessons.signature("red", REASON)


def test_the_same_failure_words_differently_one_signature():
    """Ids, counts and paths are volatile: the same shape is one signature."""
    assert (lessons.signature("red", "attempt 12: 3 tests, 2 failures")
            == lessons.signature("red", "attempt 99: 41 tests, 2 failures"))
    assert (lessons.signature("paths", "tests/test_utils.py is not owned by this Stage")
            == lessons.signature("paths", "src/core.py is not owned by this Stage"))


def test_a_different_gate_or_a_different_reason_is_a_different_signature():
    assert (lessons.signature("red", "3 tests, 2 failures")
            != lessons.signature("green", "3 tests, 2 failures"))
    assert (lessons.signature("size", "the diff changed 12 files")
            != lessons.signature("size", "3 tests, 2 failures"))


# --- the read shapes ------------------------------------------------------------


def test_for_pass_returns_this_pass_lessons_in_order(conn):
    _record(conn, case_slug="click-3487")
    _record(conn, case_slug="click-2447", gate="green", reason="3 tests, 0 failures")
    _record(conn, **{"pass": "pass-2", "case_slug": "pluggy-733"})
    rows = lessons.for_pass(conn, "pass-1")
    assert [row["case_slug"] for row in rows] == ["click-3487", "click-2447"]
    assert [row["id"] for row in rows] == [1, 2]
    assert rows[0]["pass"] == "pass-1"
    assert rows[0]["gate"] == "red"
    assert rows[0]["reason"] == REASON
    assert rows[0]["signature"] == lessons.signature("red", REASON)


def test_counts_are_per_case_and_per_signature(conn):
    red = lessons.signature("red", "3 tests, 1 failure")
    green = lessons.signature("green", "3 tests, 0 failures")
    _record(conn, case_slug="click-3487", gate="red", reason="3 tests, 1 failure")
    _record(conn, case_slug="click-3487", gate="red", reason="3 tests, 1 failure")
    _record(conn, case_slug="click-2447", gate="green", reason="3 tests, 0 failures")
    _record(conn, **{"pass": "pass-2", "case_slug": "pluggy-733"})
    assert lessons.counts(conn, "pass-1") == {
        "per_case": {"click-2447": 1, "click-3487": 2},
        "per_signature": {red: 2, green: 1},
    }
    assert lessons.counts(conn, "pass-2") == {
        "per_case": {"pluggy-733": 1},
        "per_signature": {lessons.signature("red", REASON): 1},
    }


# --- a lesson decides nothing ---------------------------------------------------


def test_carry_does_not_import_the_lesson_store():
    """The Scheduler may not read a lesson to decide anything."""
    tree = ast.parse((ROOT / "agentctl" / "carry.py").read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported |= {alias.name for alias in node.names}
    assert not any(name == "lessons" or name.endswith(".lessons")
                   for name in imported)


def test_the_store_computes_no_verdict(conn):
    """The module returns records and counts, never a decision."""
    tree = ast.parse((ROOT / "agentctl" / "lessons.py").read_text(encoding="utf-8"))
    defined = {node.name for node in ast.walk(tree)
               if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    for word in ("verdict", "decide", "should", "approve", "release", "merge"):
        assert not any(word in name for name in defined), name

    lesson_id = _record(conn)
    assert isinstance(lesson_id, int)
    assert isinstance(lessons.signature("red", REASON), str)
    assert isinstance(lessons.for_pass(conn, "pass-1"), list)
    assert isinstance(lessons.counts(conn, "pass-1"), dict)
    assert "verdict" not in lessons.for_pass(conn, "pass-1")[0]


def test_recording_a_lesson_changes_no_task(conn):
    task_id = _seed_task(conn)
    before = conn.execute(
        "SELECT state, claim_epoch, failure_reason FROM tasks WHERE id = %s",
        (task_id,)).fetchone()
    _record(conn, task_id=task_id, epoch=7)
    after = conn.execute(
        "SELECT state, claim_epoch, failure_reason FROM tasks WHERE id = %s",
        (task_id,)).fetchone()
    assert after == before


# --- instrumentation ------------------------------------------------------------


def test_the_recorded_event_names_the_pass_the_case_the_gate_and_the_signature(
        conn, events):
    _record(conn)
    recorded = [event for event in events
                if event[0] == "lessons" and event[1] == "lesson.recorded"]
    assert len(recorded) == 1
    fields = recorded[0][2]
    assert fields["pass"] == "pass-1"
    assert fields["case"] == "click-3487"
    assert fields["gate"] == "red"
    assert fields["signature"] == lessons.signature("red", REASON)
    # The evidence text is never carried inline (blobs, not truncation).
    assert "evidence" not in fields
