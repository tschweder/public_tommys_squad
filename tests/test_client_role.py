"""tests/test_client_role.py — the External Client's own database role.

The client's authority is a capability that does not
exist. Its role is granted the Agent Board's reads and one Board Message
insert, and creating, linking, releasing, requeueing, cancelling, updating and
deleting are **not granted** to it — so every refusal here is asserted by the
privilege the database refuses, and a later accidental GRANT fails this file
rather than being described away.

``SET ROLE`` is transactional: a rolled-back statement reverts it, so the role
is assumed again after every refusal, exactly as ``tests/test_queue_roles.py``
does. The one test that opens a real connection is the one the deployment's own
passwords make possible (never a fixture password, which would rewrite
the running stack's role).
"""

import os
import sys
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import bootstrap, config  # noqa: E402

#: ``bootstrap.enable_roles`` writes the cluster-wide ``pg_authid``, so these
#: tests must not run beside ``tests/test_bootstrap.py``'s own. Same group, one
#: worker; ``scripts/run_checks.py`` asks xdist for ``--dist loadgroup``.
pytestmark = pytest.mark.xdist_group("role-passwords")

#: The Agent Board's read set: the client reads the board
#: and one Board Message store, and nothing else.
READ_SET = (
    "projects", "tasks", "task_stages", "task_workers", "task_dependencies",
    "attempts", "architecture_snapshots", "lessons", "skills",
    "skill_suggestions", "board_messages",
)

#: Tables a client must not be able to read: the debug sink, the documentation
#: the panel serves, the replay corpus and the migration record. A table whose
#: inclusion is arguable was left out, and the report says so.
NOT_IN_READ_SET = ("events", "doc_units", "replay_runs", "skill_proposals",
                   "schema_migrations")

#: The functions the client may not execute, by name and by the call that tries:
#: the human's three transitions and the Planner's two write tools.
REFUSED_FUNCTIONS = (
    ("tomsquad_release", "SELECT tomsquad_release(0, 'client')"),
    ("tomsquad_requeue", "SELECT tomsquad_requeue(0, 'client')"),
    ("tomsquad_cancel", "SELECT tomsquad_cancel(0, 'client')"),
    ("tomsquad_create_parked_task",
     "SELECT tomsquad_create_parked_task('p', 't', 'b', 'a', '[]'::jsonb, 0, 'client')"),
    ("tomsquad_link_blocking", "SELECT tomsquad_link_blocking(0, 0, 'client')"),
)

#: The four role passwords the deployment holds: the client's arrives the
#: way the other three do, from the two compose rows and never from a fixture.
ROLE_VARIABLES = ("BUILDER_DB_PASSWORD", "PANEL_DB_PASSWORD",
                  "PLANNER_DB_PASSWORD", "CLIENT_DB_PASSWORD")


@pytest.fixture()
def role_env():
    """The deployment's own role passwords — never fixtures."""
    missing = [name for name in ROLE_VARIABLES if not os.environ.get(name)]
    if missing:
        pytest.skip(f"needs {', '.join(missing)} set (the check service provides them)")
    return {name: os.environ[name] for name in ROLE_VARIABLES}


def refused(conn, role, statement, params=()):
    """Run ``statement`` as ``role``; return the privilege error it raised."""
    conn.execute(f"SET ROLE {role}")
    with pytest.raises(psycopg.errors.InsufficientPrivilege) as excinfo:
        conn.execute(statement, params)
    conn.rollback()
    conn.execute("RESET ROLE")
    return excinfo.value


def make_project(conn, slug="client-project") -> int:
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s) RETURNING id",
        (slug, "tommy", f"{slug}-repo")).fetchone()[0]


# --- the reads it has -----------------------------------------------------------


def test_the_client_role_reads_the_agent_boards_own_tables(conn):
    conn.execute("SET ROLE tomsquad_client")
    for table in READ_SET:
        conn.execute(f"SELECT count(*) FROM {table}")
    conn.rollback()
    conn.execute("RESET ROLE")


def test_the_client_role_reads_nothing_outside_the_boards_read_set(conn):
    for table in NOT_IN_READ_SET:
        error = refused(conn, "tomsquad_client", f"SELECT count(*) FROM {table}")
        assert error.sqlstate == "42501", error
        assert f"permission denied for table {table}" in str(error), error


# --- the one write it has -------------------------------------------------------


def test_the_client_role_appends_a_board_message_and_reads_it_back(conn):
    project_id = make_project(conn)
    conn.commit()

    conn.execute("SET ROLE tomsquad_client")
    message_id = conn.execute(
        "INSERT INTO board_messages (project_id, author, body)"
        " VALUES (%s, 'client', %s) RETURNING id",
        (project_id, "hello from outside")).fetchone()[0]
    conn.commit()
    rows = conn.execute(
        "SELECT id, author, body FROM board_messages WHERE id > %s ORDER BY id",
        (message_id - 1,)).fetchall()
    conn.rollback()
    conn.execute("RESET ROLE")

    assert rows == [(message_id, "client", "hello from outside")]


# --- the writes it does not have ------------------------------------------------


def test_the_client_role_cannot_insert_a_task(conn):
    project_id = make_project(conn)
    conn.commit()

    error = refused(
        conn, "tomsquad_client",
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, 'filed from outside', 'acceptance', 'client', 'parked')",
        (project_id,))

    assert error.sqlstate == "42501", error
    assert "permission denied for table tasks" in str(error), error


def test_the_client_role_cannot_update_a_task(conn):
    project_id = make_project(conn)
    conn.commit()

    error = refused(conn, "tomsquad_client",
                    "UPDATE tasks SET state = 'queued' WHERE project_id = %s",
                    (project_id,))

    assert error.sqlstate == "42501", error
    assert "permission denied for table tasks" in str(error), error


@pytest.mark.parametrize("role", ["tomsquad_client", "tomsquad_planner"])
def test_neither_side_may_update_or_delete_a_board_message(conn, role):
    """There is no read receipt and no column to update."""
    message_id = conn.execute(
        "INSERT INTO board_messages (author, body) VALUES ('client', 'a message')"
        " RETURNING id").fetchone()[0]
    conn.commit()

    for statement, params in (
            ("UPDATE board_messages SET body = 'rewritten' WHERE id = %s", (message_id,)),
            ("DELETE FROM board_messages WHERE id = %s", (message_id,))):
        error = refused(conn, role, statement, params)
        assert error.sqlstate == "42501", error
        assert "permission denied for table board_messages" in str(error), error

    assert conn.execute("SELECT body FROM board_messages WHERE id = %s",
                        (message_id,)).fetchone()[0] == "a message"


@pytest.mark.parametrize("name,statement", REFUSED_FUNCTIONS,
                         ids=[name for name, _ in REFUSED_FUNCTIONS])
def test_the_client_role_cannot_execute_the_human_or_the_planners_functions(
        conn, name, statement):
    error = refused(conn, "tomsquad_client", statement)
    assert error.sqlstate == "42501", error
    assert f"permission denied for function {name}" in str(error), error


def test_the_client_role_may_not_execute_any_callable_function(conn):
    """No EXECUTE at all — the skill and docs-Task functions included.

    A trigger function is not callable as a function, so it is not a capability
    and is not counted here; every other function in the schema is.
    """
    granted = [row[0] for row in conn.execute(
        "SELECT p.oid::regprocedure::text FROM pg_proc p"
        " JOIN pg_namespace n ON n.oid = p.pronamespace"
        " WHERE n.nspname = 'public'"
        "   AND p.prokind = 'f'"
        "   AND p.prorettype <> 'pg_catalog.trigger'::regtype"
        "   AND has_function_privilege('tomsquad_client', p.oid, 'EXECUTE')"
        " ORDER BY 1").fetchall()]
    assert granted == []


# --- the client's own credential ------------------------------------------------


def test_the_client_dsn_derives_the_client_role_and_its_password(monkeypatch):
    monkeypatch.setenv("POSTGRES_DB", "tomsquad")
    monkeypatch.setenv("CLIENT_DB_PASSWORD", "pw-client")
    monkeypatch.delenv("POSTGRES_HOST", raising=False)
    assert "tomsquad_client:pw-client@postgres:5432/tomsquad" in config.db_dsn("client")


def test_the_client_dsn_names_its_missing_password(monkeypatch):
    monkeypatch.setenv("POSTGRES_DB", "tomsquad")
    monkeypatch.delenv("CLIENT_DB_PASSWORD", raising=False)
    with pytest.raises(config.ConfigError) as excinfo:
        config.db_dsn("client")
    assert "CLIENT_DB_PASSWORD" in str(excinfo.value)


def test_the_bootstrap_enables_the_client_role_from_its_own_variable(monkeypatch):
    """`enable_roles` holds the row, so the variable must exist or it refuses."""
    asked = []
    statements = []

    class Recorder:
        def execute(self, statement):
            statements.append(statement)

        def commit(self):
            pass

    monkeypatch.setattr(bootstrap.config, "require",
                        lambda name: asked.append(name) or "pw")
    bootstrap.enable_roles(Recorder())

    assert asked == ["BUILDER_DB_PASSWORD", "PANEL_DB_PASSWORD",
                     "PLANNER_DB_PASSWORD", "CLIENT_DB_PASSWORD"]
    assert len(statements) == 4


def test_the_client_role_logs_in_with_its_own_password(conn, role_env):
    """The deployment's own values, never a fixture: the role really connects."""
    bootstrap.enable_roles(conn)
    conn.commit()

    with psycopg.connect(config.db_dsn("client"), connect_timeout=10) as client:
        assert client.execute("SELECT current_user").fetchone()[0] == "tomsquad_client"
