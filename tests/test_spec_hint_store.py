"""tests/test_spec_hint_store.py — where the hint "possible Specification problem"
is kept and read.

The Scheduler stores it on the failed Task, with what it rests on, in the same
fenced way it writes the rest of the Task's build state. Everything else reads
it from there: the Planner's function (``spec_hint.of_task``) among them.
"""

from __future__ import annotations

import sys
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import queue, spec_hint  # noqa: E402
from test_task_metrics import make_project, make_task  # noqa: E402

HINT = {"name": spec_hint.NAME, "pattern": spec_hint.EXISTING_RED,
        "tests": ["tests.test_pricing::test_gross_adds_the_tax"], "criteria": {},
        "attempts": [21, 22], "position": "2.1", "stage": "implementation",
        "epoch": 3,
        "text": "Possibly a problem of the Specification, not of the Worker: …"
                " It may also be a mistake the Worker repeated."}


def _building(conn, project_id, *, claimant="builder-1", epoch=3) -> int:
    return make_task(conn, project_id, state="building", claimed_by=claimant,
                     claim_epoch=epoch)


def _stored(conn, task_id):
    value = conn.execute("SELECT specification_hint FROM tasks WHERE id = %s",
                         (task_id,)).fetchone()[0]
    conn.commit()
    return value


def test_the_builder_stores_the_hint_on_the_task_it_holds(conn):
    project_id = make_project(conn, "hint-store")
    task_id = _building(conn, project_id)

    conn.execute("SET ROLE tomsquad_builder")
    try:
        assert queue.set_specification_hint(conn, task_id, "builder-1", 3, HINT) is True
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")
        conn.commit()
    assert _stored(conn, task_id) == HINT


def test_the_write_is_fenced_by_the_claimant_and_the_epoch(conn):
    project_id = make_project(conn, "hint-fence")
    task_id = _building(conn, project_id)

    assert queue.set_specification_hint(conn, task_id, "builder-1", 2, HINT) is False
    assert queue.set_specification_hint(conn, task_id, "builder-2", 3, HINT) is False
    assert _stored(conn, task_id) is None


def test_a_failure_with_no_hint_clears_the_one_an_earlier_execution_left(conn):
    project_id = make_project(conn, "hint-clear")
    task_id = _building(conn, project_id)
    assert queue.set_specification_hint(conn, task_id, "builder-1", 3, HINT)
    assert queue.set_specification_hint(conn, task_id, "builder-1", 3, None)
    assert _stored(conn, task_id) is None


def test_no_other_role_writes_the_hint(conn):
    project_id = make_project(conn, "hint-roles")
    task_id = _building(conn, project_id)
    for role in ("tomsquad_panel", "tomsquad_planner"):
        conn.execute(f"SET ROLE {role}")
        with pytest.raises(psycopg.Error):
            conn.execute("UPDATE tasks SET specification_hint = %s WHERE id = %s",
                         (Jsonb(HINT), task_id))
        conn.rollback()
    conn.execute("RESET ROLE")
    conn.commit()


def test_the_planner_s_function_answers_the_hint_s_text_and_facts(conn):
    project_id = make_project(conn, "hint-planner")
    task_id = make_task(conn, project_id, state="failed",
                        specification_hint=Jsonb(HINT))
    plain = make_task(conn, project_id, state="failed")

    conn.execute("SET ROLE tomsquad_planner")
    try:
        found = spec_hint.of_task(conn, task_id)
        assert found == HINT
        assert found["text"].startswith("Possibly")
        assert spec_hint.of_task(conn, plain) is None
        assert spec_hint.of_task(conn, 987654) is None
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")
        conn.commit()
