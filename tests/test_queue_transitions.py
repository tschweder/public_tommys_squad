"""tests/test_queue_transitions.py — the lifecycle guard.

The database, not application code, enforces the transition table.
Identities are switched with SET ROLE / RESET ROLE; the fixture user is
the database owner (a superuser in the Compose image).
"""

import sys
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import queue  # noqa: E402


def make_project(conn, slug) -> int:
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s) RETURNING id",
        (slug, "tommy", f"{slug}-repo"),
    ).fetchone()[0]


def make_task(conn, project_id, state="parked") -> int:
    return conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, 'a task', 'acceptance', 'tommy', %s) RETURNING id",
        (project_id, state),
    ).fetchone()[0]


def test_owner_moves_parked_to_queued(conn):
    project_id = make_project(conn, "ownera")
    task_id = make_task(conn, project_id)
    conn.execute("UPDATE tasks SET state = 'queued' WHERE id = %s", (task_id,))
    conn.commit()


@pytest.mark.parametrize("target", ["building", "done"])
def test_owner_refused_outside_the_table(conn, target):
    project_id = make_project(conn, "ownerb")
    task_id = make_task(conn, project_id)
    with pytest.raises(psycopg.Error):
        conn.execute("UPDATE tasks SET state = %s WHERE id = %s", (target, task_id))
    conn.rollback()


def test_owner_cannot_requeue_done(conn):
    project_id = make_project(conn, "ownerc")
    task_id = make_task(conn, project_id, state="done")
    with pytest.raises(psycopg.Error):
        conn.execute("UPDATE tasks SET state = 'queued' WHERE id = %s", (task_id,))
    conn.rollback()


def test_builder_cannot_release_and_may_claim(conn):
    project_id = make_project(conn, "builder")
    parked = make_task(conn, project_id)
    queued = make_task(conn, project_id, state="queued")
    conn.execute("SET ROLE tomsquad_builder")
    with pytest.raises(psycopg.Error):
        conn.execute("UPDATE tasks SET state = 'queued' WHERE id = %s", (parked,))
    conn.rollback()
    conn.execute("UPDATE tasks SET state = 'claimed', claimed_by = 'b1', claim_epoch = 1 WHERE id = %s", (queued,))
    conn.commit()
    conn.execute("RESET ROLE")


def test_the_builder_role_may_run_the_real_claim_statement(conn):
    """The builder must be able to run `queue.claim` itself, not a lookalike.

    `test_builder_cannot_release_and_may_claim` above hand-writes its UPDATE,
    which proves the column grants and says nothing about the real statement:
    `queue.claim` takes its `FOR UPDATE SKIP LOCKED` over the `workable_tasks`
    **view**, and PostgreSQL checks the locking clause against the relation being
    locked. The builder holds SELECT only on that view, so the real claim failed
    with "permission denied for view workable_tasks" while the hand-written twin
    passed. In the running stack the builder's project loop then crashed every
    sixty seconds and no Task was ever claimed.
    """
    project_id = make_project(conn, "builderclaim")
    task_id = make_task(conn, project_id, state="queued")
    conn.commit()
    conn.execute("SET ROLE tomsquad_builder")
    try:
        won = queue.claim(conn, project_id, "builder-1", 300, 1)
    finally:
        conn.rollback()  # a refused claim leaves the transaction aborted
        conn.execute("RESET ROLE")
    assert won is not None, "the builder must be able to claim a queued Task"
    assert won.task["id"] == task_id


def test_panel_cannot_update_tasks_but_release_works(conn):
    project_id = make_project(conn, "panel")
    task_id = make_task(conn, project_id)
    conn.commit()
    conn.execute("SET ROLE tomsquad_panel")
    with pytest.raises(psycopg.Error):
        conn.execute("UPDATE tasks SET state = 'queued' WHERE id = %s", (task_id,))
    conn.rollback()
    queue.approve(conn, task_id, "panel")
    assert conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,)).fetchone()[0] is True
    assert conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,)).fetchone()[0] is False
    conn.commit()
    conn.execute("RESET ROLE")


def test_release_sets_released_at(conn):
    project_id = make_project(conn, "released")
    task_id = make_task(conn, project_id)
    conn.commit()
    conn.execute("SET ROLE tomsquad_panel")
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    conn.execute("RESET ROLE")
    row = conn.execute("SELECT state, released_at FROM tasks WHERE id = %s", (task_id,)).fetchone()
    assert row[0] == "queued"
    assert row[1] is not None


def test_intake_may_only_insert_parked(conn):
    project_id = make_project(conn, "intake")
    conn.commit()
    conn.execute("SET ROLE tomsquad_intake")
    with pytest.raises(psycopg.Error):
        conn.execute(
            "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
            " VALUES (%s, 'x', 'acceptance', 'planner', 'queued')",
            (project_id,),
        )
    conn.rollback()
    conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, 'x', 'acceptance', 'planner', 'parked')",
        (project_id,),
    )
    conn.commit()
    conn.execute("RESET ROLE")


def make_frozen_row(conn, project_id) -> int:
    task_id = make_task(conn, project_id)
    attempt_id = conn.execute(
        "INSERT INTO attempts (task_id, epoch, attempt_no) VALUES (%s, 1, 1) RETURNING id",
        (task_id,),
    ).fetchone()[0]
    return conn.execute(
        "INSERT INTO frozen_files (task_id, epoch, path, sha256, attempt_id)"
        " VALUES (%s, 1, 'tests/test_x.py', 'abc', %s) RETURNING task_id",
        (task_id, attempt_id),
    ).fetchone()[0]


def test_frozen_files_cannot_change(conn):
    project_id = make_project(conn, "frozen")
    task_id = make_frozen_row(conn, project_id)
    conn.commit()
    with pytest.raises(psycopg.Error):
        conn.execute(
            "UPDATE frozen_files SET sha256 = 'tampered' WHERE task_id = %s AND epoch = 1",
            (task_id,),
        )
    conn.rollback()
    conn.execute("SET ROLE tomsquad_builder")
    with pytest.raises(psycopg.Error):
        conn.execute("DELETE FROM frozen_files WHERE task_id = %s", (task_id,))
    conn.rollback()
    conn.execute("RESET ROLE")