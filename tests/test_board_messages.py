"""tests/test_board_messages.py — the Board Message store's shape.

A Board Message is an insert-only, bounded row. The store
admits an insert and a forward read, no update and no delete for either side,
and a body over the ceiling is refused by the database itself rather than by a
caller that might not check.

What happens at the row's two boundaries — the screening and the redaction —
is ``tests/test_agent_messages_scan.py``'s, not this file's: this file pins the row's own shape.
"""

import sys
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import db  # noqa: E402

#: The ceiling the row's CHECK carries, counted in bytes:
#: ``octet_length(body) <= 16384``. ``agentctl/board_messages.py``'s
#: ``MAX_BODY_BYTES`` is the same number, so the database is not the
#: only bound.
CEILING = 16384


def append(conn, body, author="client", project_id=None):
    """One insert of one Board Message, as either side may make it."""
    return conn.execute(
        "INSERT INTO board_messages (project_id, author, body)"
        " VALUES (%s, %s, %s) RETURNING id",
        (project_id, author, body)).fetchone()[0]


def make_project(conn, slug="board-project") -> int:
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s) RETURNING id",
        (slug, "tommy", f"{slug}-repo")).fetchone()[0]


# --- the row's shape ------------------------------------------------------------


def test_the_row_is_exactly_the_five_columns(conn):
    """One table, two sides, no read flag: there is no column to update."""
    columns = [row[0] for row in conn.execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = 'public' AND table_name = 'board_messages'"
        " ORDER BY ordinal_position").fetchall()]
    assert columns == ["id", "project_id", "author", "body", "created_at"]


def test_a_board_message_carries_its_author_its_project_and_its_time(conn):
    project_id = make_project(conn)
    message_id = append(conn, "hello from outside", project_id=project_id)
    row = conn.execute(
        "SELECT project_id, author, body, created_at FROM board_messages"
        " WHERE id = %s", (message_id,)).fetchone()
    assert row[0] == project_id
    assert row[1] == "client"
    assert row[2] == "hello from outside"
    assert row[3] is not None


def test_a_board_message_may_name_no_project(conn):
    """The exchange is between a client and the Planner, not between projects."""
    message_id = append(conn, "no project here")
    assert conn.execute("SELECT project_id FROM board_messages WHERE id = %s",
                        (message_id,)).fetchone()[0] is None


def test_the_two_sides_are_the_only_authors(conn):
    first = append(conn, "from the client", author="client")
    second = append(conn, "from the planner", author="planner")
    authors = conn.execute(
        "SELECT author FROM board_messages WHERE id IN (%s, %s) ORDER BY id",
        (first, second)).fetchall()
    assert authors == [("client",), ("planner",)]


@pytest.mark.parametrize("author", ["human", "Client", "planner ", " builder", ""])
def test_an_author_that_is_neither_side_is_refused(conn, author):
    with pytest.raises(psycopg.errors.CheckViolation) as excinfo:
        append(conn, "who wrote this?", author=author)
    assert "board_messages_author_check" in str(excinfo.value)
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM board_messages").fetchone()[0] == 0


def test_a_second_insert_is_a_second_row(conn):
    first = append(conn, "one")
    second = append(conn, "two")
    assert second != first
    rows = conn.execute("SELECT id, body FROM board_messages ORDER BY id").fetchall()
    assert rows == [(first, "one"), (second, "two")]


# --- the ceiling, which the database enforces itself ----------------------------


def test_a_body_over_the_ceiling_is_refused_by_the_database(conn):
    with pytest.raises(psycopg.errors.CheckViolation) as excinfo:
        append(conn, "x" * (CEILING + 1))
    assert "board_messages_body_check" in str(excinfo.value)
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM board_messages").fetchone()[0] == 0


def test_a_body_at_the_ceiling_is_admitted(conn):
    message_id = append(conn, "x" * CEILING)
    assert conn.execute("SELECT octet_length(body) FROM board_messages WHERE id = %s",
                        (message_id,)).fetchone()[0] == CEILING


def test_the_ceiling_is_counted_in_bytes_and_not_in_characters(conn):
    """``MAX_BODY_BYTES`` is bytes: the same characters are twice the body."""
    body = "\u00e9" * CEILING
    assert len(body) == CEILING
    assert len(body.encode("utf-8")) == 2 * CEILING
    with pytest.raises(psycopg.errors.CheckViolation):
        append(conn, body)
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM board_messages").fetchone()[0] == 0


# --- the schema version ---------------------------------------------------------


def test_the_schema_version_is_thirty_six(conn):
    assert db.EXPECTED_SCHEMA_VERSION == 56
    assert db.schema_version(conn) == 56
    assert "0036_release_manifests.sql" in [path.name for path in db.migration_files()]


def test_a_service_that_still_expects_twenty_refuses_to_start(conn, monkeypatch):
    """The store arrived with version 20; a build on 20 refuses the schema."""
    monkeypatch.setattr(db, "EXPECTED_SCHEMA_VERSION", 20)
    with pytest.raises(db.SchemaMismatch) as excinfo:
        db.require_schema(conn)
    assert "20" in str(excinfo.value)
    # The refusal names the version the code expects, whatever it is today.
    assert str(db.EXPECTED_SCHEMA_VERSION) in str(excinfo.value)
