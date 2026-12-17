"""tests/test_queue_roles.py — the human and Planner functions.

The human transitions exist only as tomsquad_human's functions; the
Planner's role can create nothing but parked Tasks, through
tomsquad_intake's functions.

SET ROLE is transactional: a rollback reverts it. Role work therefore
runs inside the role, ends with rollback, and only then RESET ROLE.
"""

import sys
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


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


STAGES = '[{"type": "test", "workers": [{"profile": "testwriter", "paths": ["tests/"]}]}, {"type": "implementation", "workers": [{"profile": "implementer", "paths": []}]}]'


def test_planner_creates_a_parked_task_with_stages_and_workers(conn):
    project_id = make_project(conn, "planner1")
    conn.commit()
    conn.execute("SET ROLE tomsquad_planner")
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task('planner1', 'do a thing', 'body', 'acceptance', %s::jsonb, 0, 'planner')",
        (STAGES,),
    ).fetchone()[0]
    conn.commit()
    conn.execute("RESET ROLE")

    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()[0] == "parked"
    stages = conn.execute(
        "SELECT ordinal, type FROM task_stages WHERE task_id = %s ORDER BY ordinal", (task_id,)
    ).fetchall()
    assert stages == [(1, "test"), (2, "implementation")]
    workers = conn.execute(
        "SELECT w.ordinal, w.profile FROM task_workers w"
        " JOIN task_stages s ON s.id = w.stage_id WHERE s.task_id = %s ORDER BY s.ordinal, w.ordinal",
        (task_id,),
    ).fetchall()
    assert workers == [(1, "testwriter"), (1, "implementer")]


def test_planner_release_is_refused(conn):
    make_project(conn, "planner2")
    conn.commit()
    conn.execute("SET ROLE tomsquad_planner")
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task('planner2', 't', 'b', 'a', %s::jsonb, 0, 'planner')",
        (STAGES,),
    ).fetchone()[0]
    conn.commit()
    with pytest.raises(psycopg.Error):
        conn.execute("SELECT tomsquad_release(%s, 'planner')", (task_id,))
    conn.rollback()
    with pytest.raises(psycopg.Error):
        conn.execute("UPDATE tasks SET state = 'queued' WHERE id = %s", (task_id,))
    conn.rollback()
    conn.execute("RESET ROLE")
    # The refused attempts changed nothing.
    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()[0] == "parked"


def test_create_parked_task_rejects_bad_input(conn):
    make_project(conn, "planner3")
    conn.commit()
    conn.execute("SET ROLE tomsquad_planner")
    with pytest.raises(psycopg.Error):
        conn.execute(
            "SELECT tomsquad_create_parked_task('no-such-project', 't', 'b', 'a', %s::jsonb, 0, 'planner')",
            (STAGES,),
        )
    conn.rollback()
    with pytest.raises(psycopg.Error):
        conn.execute(
            "SELECT tomsquad_create_parked_task('planner3', 't', 'b', 'a', '[]'::jsonb, 0, 'planner')"
        )
    conn.rollback()
    with pytest.raises(psycopg.Error):
        conn.execute(
            "SELECT tomsquad_create_parked_task('planner3', 't', 'b', 'a',"
            " '[{\"type\": \"test\", \"workers\": []}]'::jsonb, 0, 'planner')"
        )
    conn.rollback()
    conn.execute("RESET ROLE")
    count = conn.execute("SELECT count(*) FROM tasks WHERE project_id = %s", (make_project_id(conn, "planner3"),)).fetchone()[0]
    assert count == 0


def make_project_id(conn, slug) -> int:
    return conn.execute("SELECT id FROM projects WHERE slug = %s", (slug,)).fetchone()[0]


def test_link_blocking_refuses_cycles_and_cross_project(conn):
    alpha = make_project(conn, "cycle-a")
    a1 = make_task(conn, alpha, state="queued")
    a2 = make_task(conn, alpha, state="queued")
    other = make_project(conn, "cycle-b")
    b1 = make_task(conn, other, state="queued")
    conn.commit()

    conn.execute("SET ROLE tomsquad_planner")
    assert conn.execute("SELECT tomsquad_link_blocking(%s, %s, 'planner')", (a1, a2)).fetchone()[0] is True
    conn.commit()
    with pytest.raises(psycopg.Error):
        conn.execute("SELECT tomsquad_link_blocking(%s, %s, 'planner')", (a2, a1))
    conn.rollback()
    with pytest.raises(psycopg.Error):
        conn.execute("SELECT tomsquad_link_blocking(%s, %s, 'planner')", (a1, b1))
    conn.rollback()
    conn.execute("RESET ROLE")
    links = conn.execute(
        "SELECT blocker_id, blocked_id FROM task_dependencies WHERE blocked_id = %s", (a1,)
    ).fetchall()
    assert links == [(a2, a1)]  # link_blocking(a1, a2): a1 is blocked by a2


def test_builder_cannot_execute_human_or_intake_functions(conn):
    project_id = make_project(conn, "builderx")
    task_id = make_task(conn, project_id)
    conn.commit()
    calls = (
        ("SELECT tomsquad_release(%s, 'builder')", (task_id,)),
        ("SELECT tomsquad_requeue(%s, 'builder')", (task_id,)),
        ("SELECT tomsquad_cancel(%s, 'builder')", (task_id,)),
        ("SELECT tomsquad_create_parked_task('builderx', 't', 'b', 'a', %s::jsonb, 0, 'builder')", (STAGES,)),
    )
    conn.execute("SET ROLE tomsquad_builder")
    for call, params in calls:
        with pytest.raises(psycopg.Error):
            conn.execute(call, params)
        conn.rollback()
        # SET ROLE is rolled back with the transaction: assume the role again.
        conn.execute("SET ROLE tomsquad_builder")
    conn.execute("RESET ROLE")


# The Planner updates and withdraws its own parked Tasks through two
# functions with names. The right is a function the Planner alone may execute,
# so the builder and the panel hold the same grants for them
# that they held before: none at all.

UPDATE_PARKED = ("tomsquad_planner_update_parked(bigint, text, text, text,"
                 " jsonb, int, text)")
WITHDRAW_PARKED = "tomsquad_planner_withdraw(bigint, text, text)"


def test_the_builder_and_the_panel_cannot_execute_the_planners_own_task_functions(conn):
    """The two functions are the Planner's alone, and nobody else's.

    The Task is the Planner's own and parked, so a grant that had been widened
    would let the call *succeed* rather than merely fail differently: what is
    refused here is the execution itself.
    """
    project_id = make_project(conn, "own-roles")
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by)"
        " VALUES (%s, 'a task', 'acceptance', 'planner') RETURNING id",
        (project_id,)).fetchone()[0]
    conn.commit()

    calls = (
        ("SELECT tomsquad_planner_update_parked(%s, 't', 'b', 'a', %s::jsonb, 0, %s)",
         (task_id, STAGES, "planner")),
        ("SELECT tomsquad_planner_withdraw(%s, 'why', %s)", (task_id, "planner")),
    )

    for role in ("tomsquad_builder", "tomsquad_panel"):
        for function in (UPDATE_PARKED, WITHDRAW_PARKED):
            granted = conn.execute(
                "SELECT has_function_privilege(%s, %s, 'EXECUTE')",
                (role, function)).fetchone()[0]
            assert granted is False, (role, function)

        conn.execute(f"SET ROLE {role}")
        for call, params in calls:
            with pytest.raises(psycopg.Error):
                conn.execute(call, params)
            conn.rollback()
            # SET ROLE is rolled back with the transaction: assume the role again.
            conn.execute(f"SET ROLE {role}")
        conn.execute("RESET ROLE")

    conn.rollback()
    assert conn.execute("SELECT state FROM tasks WHERE id = %s",
                        (task_id,)).fetchone()[0] == "parked"


# The human drafts a skill proposal through a panel-role function.
# The grant is the lock, exactly as it is for every other function: the
# panel's role may file one, and neither the Planner's role nor the builder's
# may. The Planner keeps only its own ``tomsquad_propose_skill``.

HUMAN_BODY = ("---\nname: hand-written\ndescription: a lesson\n"
              "stages: [implementation]\n---\nRun the gate before you push.\n")


def test_the_panel_may_file_a_human_proposal_and_no_other_role_may(conn):
    make_project(conn, "human62")
    conn.commit()

    conn.execute("SET ROLE tomsquad_panel")
    proposal = conn.execute(
        "SELECT tomsquad_human_propose_skill('human62', 'worker', 'hand-written',"
        " ARRAY['implementation'], %s, 'panel')", (HUMAN_BODY,)).fetchone()[0]
    conn.commit()
    conn.execute("RESET ROLE")
    assert conn.execute("SELECT state FROM skill_proposals WHERE id = %s",
                        (proposal,)).fetchone()[0] == "pending"

    for role in ("tomsquad_planner", "tomsquad_builder"):
        conn.execute(f"SET ROLE {role}")
        with pytest.raises(psycopg.Error):
            conn.execute(
                "SELECT tomsquad_human_propose_skill('human62', 'worker',"
                " 'not-yours', ARRAY['implementation'], %s, %s)",
                (HUMAN_BODY, role))
        conn.rollback()
        conn.execute("RESET ROLE")

    # The Planner's own function is still the Planner's, and it is not the
    # human's: the two entry points are deliberately independent.
    conn.execute("SET ROLE tomsquad_panel")
    with pytest.raises(psycopg.Error):
        conn.execute(
            "SELECT tomsquad_propose_skill('human62', 'worker', 'not-yours',"
            " ARRAY['implementation'], %s, NULL, 'the panel saw this', 'panel')",
            (HUMAN_BODY,))
    conn.rollback()
    conn.execute("RESET ROLE")

    assert conn.execute("SELECT count(*) FROM skill_proposals").fetchone()[0] == 1
    assert conn.execute("SELECT proposed_by FROM skill_proposals").fetchone()[0] == "panel"
    assert conn.execute(
        "SELECT kind FROM skill_suggestions s JOIN skill_proposals p"
        " ON p.suggestion_id = s.id").fetchone()[0] == "human"


# The Planner's session store — planner_sessions and planner_events.
# There is no answering role on the other side
# of this one (unlike planner_reads or acceptance_probes, which the builder
# answers): the Planner inserts and reads both tables directly, so the grants
# are the whole lock, proven the way every rule above is —
# by connecting as the role, never by reading the code.


def test_the_planner_writes_its_own_session_and_two_columns_only(conn):
    """INSERT and SELECT on both tables; UPDATE only title/archived_at; no
    DELETE, and no UPDATE of an event, ever — a session is kept, and an event
    is never a mutable row."""
    project_id = make_project(conn, "sessions1")
    conn.commit()

    conn.execute("SET ROLE tomsquad_planner")
    session_id = conn.execute(
        "INSERT INTO planner_sessions (project_id, title) VALUES (%s, 'a session')"
        " RETURNING id", (project_id,)).fetchone()[0]
    event_id = conn.execute(
        "INSERT INTO planner_events (session, seq, kind, payload)"
        " VALUES (%s, 1, 'user', '{}'::jsonb) RETURNING id",
        (session_id,)).fetchone()[0]
    assert conn.execute("SELECT title FROM planner_sessions WHERE id = %s",
                        (session_id,)).fetchone()[0] == "a session"
    assert conn.execute("SELECT kind FROM planner_events WHERE id = %s",
                        (event_id,)).fetchone()[0] == "user"
    conn.execute("UPDATE planner_sessions SET title = 'renamed' WHERE id = %s",
                 (session_id,))
    conn.execute("UPDATE planner_sessions SET archived_at = now() WHERE id = %s",
                 (session_id,))
    conn.commit()  # SET ROLE is committed with it, and holds for what follows.

    refusals = (
        ("UPDATE planner_sessions SET project_id = %s WHERE id = %s",
         (project_id, session_id)),
        ("UPDATE planner_sessions SET created_at = now() WHERE id = %s",
         (session_id,)),
        ("UPDATE planner_events SET kind = 'error' WHERE id = %s", (event_id,)),
        ("UPDATE planner_events SET payload = '{}'::jsonb WHERE id = %s",
         (event_id,)),
        ("UPDATE planner_events SET seq = 2 WHERE id = %s", (event_id,)),
        ("DELETE FROM planner_events WHERE id = %s", (event_id,)),
        ("DELETE FROM planner_sessions WHERE id = %s", (session_id,)),
    )
    for sql, params in refusals:
        with pytest.raises(psycopg.Error):
            conn.execute(sql, params)
        conn.rollback()
    conn.execute("RESET ROLE")

    row = conn.execute("SELECT title, archived_at FROM planner_sessions"
                       " WHERE id = %s", (session_id,)).fetchone()
    assert row[0] == "renamed" and row[1] is not None
    assert conn.execute("SELECT count(*) FROM planner_events").fetchone()[0] == 1


def test_the_panel_reads_sessions_and_events_and_writes_neither(conn):
    project_id = make_project(conn, "sessions2")
    conn.commit()
    conn.execute("SET ROLE tomsquad_planner")
    session_id = conn.execute(
        "INSERT INTO planner_sessions (project_id, title) VALUES (%s, 't')"
        " RETURNING id", (project_id,)).fetchone()[0]
    conn.execute(
        "INSERT INTO planner_events (session, seq, kind, payload)"
        " VALUES (%s, 1, 'user', '{}'::jsonb)", (session_id,))
    conn.commit()
    conn.execute("RESET ROLE")

    conn.execute("SET ROLE tomsquad_panel")
    assert conn.execute("SELECT count(*) FROM planner_sessions WHERE id = %s",
                        (session_id,)).fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM planner_events WHERE session = %s",
                        (session_id,)).fetchone()[0] == 1
    for sql, params in (
            ("INSERT INTO planner_sessions (project_id, title) VALUES (%s, 'x')",
             (project_id,)),
            ("UPDATE planner_sessions SET title = 'x' WHERE id = %s", (session_id,)),
            ("DELETE FROM planner_sessions WHERE id = %s", (session_id,)),
            ("INSERT INTO planner_events (session, seq, kind, payload)"
             " VALUES (%s, 2, 'user', '{}'::jsonb)", (session_id,)),
            ("DELETE FROM planner_events WHERE session = %s", (session_id,))):
        with pytest.raises(psycopg.Error):
            conn.execute(sql, params)
        conn.rollback()
        conn.execute("SET ROLE tomsquad_panel")
    conn.execute("RESET ROLE")


def test_planner_sessions_privileges_are_exactly_the_contracts(conn):
    """The table-level grants, and the Planner's column-restricted UPDATE.

    ``has_table_privilege`` reads only the table's own ACL: a column-level
    grant (the Planner's ``UPDATE (title, archived_at)``) lives in a
    different ACL and reads as *not* having the table-level privilege here —
    exactly how ``tomsquad_builder``'s column-restricted UPDATE of
    ``planner_reads`` reads in that table's own proof.
    """
    for table in ("planner_sessions", "planner_events"):
        for role, privilege, allowed in (
                ("tomsquad_planner", "SELECT", True),
                ("tomsquad_planner", "INSERT", True),
                ("tomsquad_planner", "UPDATE", False),
                ("tomsquad_planner", "DELETE", False),
                ("tomsquad_panel", "SELECT", True),
                ("tomsquad_panel", "INSERT", False),
                ("tomsquad_panel", "UPDATE", False),
                ("tomsquad_panel", "DELETE", False),
                ("tomsquad_builder", "SELECT", False),
                ("tomsquad_builder", "INSERT", False),
                ("tomsquad_builder", "UPDATE", False),
                ("tomsquad_builder", "DELETE", False)):
            granted = conn.execute(
                "SELECT has_table_privilege(%s, %s, %s)",
                (role, table, privilege)).fetchone()[0]
            assert granted is allowed, (table, role, privilege)

    for column, allowed in (("title", True), ("archived_at", True),
                            ("project_id", False), ("created_at", False),
                            ("id", False)):
        granted = conn.execute(
            "SELECT has_column_privilege('tomsquad_planner', 'planner_sessions',"
            " %s, 'UPDATE')", (column,)).fetchone()[0]
        assert granted is allowed, (column, granted)

    # No column of planner_events is UPDATE-able by the Planner's role either.
    for column in ("kind", "payload", "seq", "tokens_in", "tokens_out", "model_id"):
        granted = conn.execute(
            "SELECT has_column_privilege('tomsquad_planner', 'planner_events',"
            " %s, 'UPDATE')", (column,)).fetchone()[0]
        assert granted is False, column

    # ... and the sequence the planner_events insert needs is handed to the
    # one role that inserts, and nobody else.
    for role, allowed in (("tomsquad_planner", True), ("tomsquad_panel", False),
                         ("tomsquad_builder", False)):
        granted = conn.execute(
            "SELECT has_sequence_privilege(%s, 'planner_events_id_seq', 'USAGE')",
            (role,)).fetchone()[0]
        assert granted is allowed, role


def test_the_builder_reads_which_model_answered_the_planner_and_nothing_else(conn):
    """The lesson detector runs under the builder's role and names the model
    that answered the Planner session which filed a Task: the builder may read
    an event's id, session, model and time, and never the conversation."""
    for column, allowed in (("id", True), ("session", True), ("model_id", True),
                            ("created_at", True), ("payload", False), ("kind", False),
                            ("tokens_in", False)):
        granted = conn.execute(
            "SELECT has_column_privilege('tomsquad_builder', 'planner_events',"
            " %s, 'SELECT')", (column,)).fetchone()[0]
        assert granted is allowed, (column, granted)
    for column in ("id", "session", "model_id", "created_at"):
        for privilege in ("INSERT", "UPDATE"):
            granted = conn.execute(
                "SELECT has_column_privilege('tomsquad_builder', 'planner_events',"
                " %s, %s)", (column, privilege)).fetchone()[0]
            assert granted is False, (column, privilege)


# --- Retirement is the human's, and the history is a sequence -----------------


def test_only_the_panels_role_may_retire_or_unretire_a_worker(conn):
    """The rule is proved by connecting as each forbidden role.

    A retirement is a recorded human act, so the panel's role executes
    both functions and the builder's and the Planner's are refused by the
    database — not by reading the migration, and not by connecting as the owner.
    """
    for role in ("tomsquad_planner", "tomsquad_builder"):
        for function in ("tomsquad_retire_worker", "tomsquad_unretire_worker"):
            conn.rollback()
            conn.execute(f"SET ROLE {role}")
            try:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(
                        f"SELECT {function}('testwriter', 'why', 'panel')")
            finally:
                conn.rollback()
                conn.execute("RESET ROLE")
                conn.rollback()

    conn.execute("SET ROLE tomsquad_panel")
    try:
        assert conn.execute(
            "SELECT tomsquad_retire_worker('testwriter', 'why', 'panel')"
        ).fetchone()[0]
        conn.commit()
        assert conn.execute(
            "SELECT tomsquad_unretire_worker('testwriter', 'back', 'panel')"
        ).fetchone()[0]
        conn.commit()
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")
        conn.rollback()


def test_no_role_may_write_a_retirement_row_except_through_the_function(conn):
    """A retirement is evidence: insert-only for every service role, no UPDATE
    and no DELETE for anyone."""
    conn.execute("SET ROLE tomsquad_panel")
    try:
        conn.execute(
            "SELECT tomsquad_retire_worker('testwriter', 'why', 'panel')")
        conn.commit()
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")
        conn.rollback()

    for role in ("tomsquad_panel", "tomsquad_planner", "tomsquad_builder"):
        for statement in ("UPDATE worker_retirements SET reason = 'rewritten'",
                          "DELETE FROM worker_retirements"):
            conn.rollback()
            conn.execute(f"SET ROLE {role}")
            try:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(statement)
            finally:
                conn.rollback()
                conn.execute("RESET ROLE")
                conn.rollback()

    # And no service role may insert directly either: the function is the door.
    for role in ("tomsquad_panel", "tomsquad_planner", "tomsquad_builder"):
        conn.rollback()
        conn.execute(f"SET ROLE {role}")
        try:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(
                    "INSERT INTO worker_retirements (profile, retired, reason, actor)"
                    " VALUES ('testwriter', true, 'why', 'panel')")
        finally:
            conn.rollback()
            conn.execute("RESET ROLE")
            conn.rollback()
