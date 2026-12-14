"""tests/test_planner_sessions.py — the Planner's session store.

TPH's sessions are Target Project
source, so they live in the Queue with the rest of that class: a session is
one ``planner_sessions`` row, and everything that happens inside it — every
user message, assistant message, tool call, tool result, question, answer,
notice, compaction, attachment and error — is one ``planner_events`` row,
ordered by ``seq`` and never rewritten. The state the loop and the panel need
(``transcript``) is a projection folded from the events, never a mutable row.

What this file asserts, and why each one is here:

- **``create`` inserts a session and returns its id.** A uuid, for a known
  project; an unknown project is refused before a row exists.
- **``append`` assigns ``seq`` inside the insert.** Three calls on one
  connection get 1, 2, 3 in order; two real connections racing on the same
  session never land on the same ``seq`` — the per-session advisory lock
  (``agentctl/queue.py``'s own idiom) is what orders them.
- **``events`` reads forward from a cursor.** ``after=n`` returns what came
  after ``seq`` n, in order, and nothing earlier.
- **``transcript`` is a pure fold.** user/assistant/tool_call/tool_result/
  question/answer become the message list a model request needs — a
  tool_call (or a question, which is the same shape: DeepSeek Harness's
  ``ask_user_question`` is an ordinary tool call to the loop) attaches to the
  assistant turn it followed, and a tool_result (or an answer) is the next
  tool message. A compaction event replaces the span it summarised. Same
  input, same output, always — no file, no database, no clock, no model.
- **The migration is exactly the contract's shape.** Both tables, the ten
  event kinds, ``UNIQUE (session, seq)``, and ``EXPECTED_SCHEMA_VERSION`` is
  28.

Every call that touches the database runs under the Planner's **own** role:
this is the role that will drive it in production (TPH
runs as its own service with the Planner's database role),
and a test that merely called these functions as the owner could pass on
grants the Planner does not actually hold. The role-grant proofs — what the
panel and the builder may and may not do to the two tables, and exactly what
the Planner may not — live beside the other authority proofs, in
``tests/test_queue_roles.py``.
"""

from __future__ import annotations

import sys
import threading
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import db, debuglog  # noqa: E402
from agentctl.tph import sessions  # noqa: E402
from _support import events as recorded_events  # noqa: E402,F401

MIGRATION = ROOT / "agentctl" / "migrations" / "0028_planner_sessions.sql"

PLANNER_ROLE = "tomsquad_planner"


# ---------------------------------------------------------------------------
# Helpers: the fixtures are the owner's, every call through sessions.py is the
# Planner's own role's.
# ---------------------------------------------------------------------------


def as_role(connection, role: str):
    """Assume a role on one connection, committed so it survives a rollback
    elsewhere on the same connection."""
    connection.execute(f"SET ROLE {role}")
    connection.commit()
    return connection


def make_project(conn, slug: str) -> int:
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]


@pytest.fixture
def planner(fresh_db):
    """A connection under the Planner's own role, for every ordinary call."""
    connection = as_role(db.connect_dsn(fresh_db), PLANNER_ROLE)
    yield connection
    connection.close()


# ---------------------------------------------------------------------------
# create()
# ---------------------------------------------------------------------------


def test_create_inserts_a_session_and_returns_its_uuid(conn, planner):
    project_id = make_project(conn, "trivia-game")
    conn.commit()

    session_id = sessions.create(planner, "trivia-game", "a planning session")

    assert isinstance(session_id, uuid.UUID)
    row = conn.execute(
        "SELECT project_id, title, archived_at FROM planner_sessions"
        " WHERE id = %s", (str(session_id),)).fetchone()
    assert row == (project_id, "a planning session", None)


def test_create_refuses_an_unknown_project(conn, planner):
    with pytest.raises(sessions.SessionError) as excinfo:
        sessions.create(planner, "nobody", "t")
    assert "nobody" in str(excinfo.value)
    assert conn.execute("SELECT count(*) FROM planner_sessions").fetchone()[0] == 0


def test_create_and_append_emit_their_own_events(conn, planner, recorded_events):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    sessions.append(planner, session_id, "user", {"content": "hi"})

    kinds = [(component, kind) for component, kind, _fields in recorded_events]
    assert ("tph.sessions", "session.created") in kinds
    assert ("tph.sessions", "event.appended") in kinds


# ---------------------------------------------------------------------------
# append()
# ---------------------------------------------------------------------------


def test_append_assigns_seq_in_order(conn, planner):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")

    first = sessions.append(planner, session_id, "user", {"content": "one"})
    second = sessions.append(planner, session_id, "assistant", {"content": "two"})
    third = sessions.append(planner, session_id, "notice", {"content": "three"})

    assert (first, second, third) == (1, 2, 3)
    rows = conn.execute(
        "SELECT seq, kind FROM planner_events WHERE session = %s ORDER BY seq",
        (str(session_id),)).fetchall()
    assert rows == [(1, "user"), (2, "assistant"), (3, "notice")]


def test_append_refuses_an_unknown_kind(conn, planner):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")

    with pytest.raises(sessions.SessionError) as excinfo:
        sessions.append(planner, session_id, "not-a-real-kind", {})
    assert "not-a-real-kind" in str(excinfo.value)
    assert conn.execute("SELECT count(*) FROM planner_events").fetchone()[0] == 0


def test_append_refuses_an_unknown_usage_keyword(conn, planner):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")

    with pytest.raises(sessions.SessionError):
        sessions.append(planner, session_id, "user", {"content": "hi"},
                        not_a_real_field=1)


def test_append_records_the_usage_columns(conn, planner):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")

    sessions.append(planner, session_id, "assistant", {"content": "hi"},
                    tokens_in=12, tokens_out=34, model_id="a-model")

    row = conn.execute(
        "SELECT tokens_in, tokens_out, model_id FROM planner_events"
        " WHERE session = %s", (str(session_id),)).fetchone()
    assert row == (12, 34, "a-model")


def test_append_records_what_the_prompt_cache_served(conn, planner):
    """A Planner request is priced like a Worker's: the part of its prompt read
    from and written to the provider's cache has its own price, so it has its
    own columns. A row that says nothing about the cache stays NULL — it was
    not recorded, which is not the same as nothing cached."""
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")

    sessions.append(planner, session_id, "assistant", {"content": "hi"},
                    tokens_in=1_000, tokens_out=34, model_id="a-model",
                    tokens_cache_read=900, tokens_cache_write=60)
    sessions.append(planner, session_id, "assistant", {"content": "old"},
                    tokens_in=12, tokens_out=3, model_id="a-model")

    rows = conn.execute(
        "SELECT tokens_cache_read, tokens_cache_write FROM planner_events"
        " WHERE session = %s ORDER BY seq", (str(session_id),)).fetchall()
    assert rows == [(900, 60), (None, None)]
    read = sessions.events(planner, session_id)
    assert (read[0]["tokens_cache_read"], read[0]["tokens_cache_write"]) == (900, 60)
    assert read[1]["tokens_cache_read"] is None


def test_two_concurrent_appends_never_share_a_seq(conn, fresh_db):
    """Two real connections, not two cursors on one: a genuine race."""
    make_project(conn, "trivia-game")
    conn.commit()
    owner_planner = as_role(db.connect_dsn(fresh_db), PLANNER_ROLE)
    try:
        session_id = sessions.create(owner_planner, "trivia-game", "t")
    finally:
        owner_planner.close()

    barrier = threading.Barrier(2)
    results: list[int] = []

    def worker(name: str) -> None:
        connection = as_role(db.connect_dsn(fresh_db), PLANNER_ROLE)
        try:
            barrier.wait(timeout=5)
            results.append(sessions.append(connection, session_id, "user",
                                           {"content": name}))
        finally:
            connection.close()

    threads = [threading.Thread(target=worker, args=(name,))
               for name in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert sorted(results) == [1, 2]
    rows = conn.execute(
        "SELECT count(DISTINCT seq) FROM planner_events WHERE session = %s",
        (str(session_id),)).fetchone()[0]
    assert rows == 2


# ---------------------------------------------------------------------------
# events()
# ---------------------------------------------------------------------------


def test_events_returns_rows_after_the_cursor_in_order(conn, planner):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    sessions.append(planner, session_id, "user", {"content": "one"})
    sessions.append(planner, session_id, "assistant", {"content": "two"})
    sessions.append(planner, session_id, "notice", {"content": "three"})

    everything = sessions.events(planner, session_id)
    assert [row["seq"] for row in everything] == [1, 2, 3]
    assert [row["kind"] for row in everything] == ["user", "assistant", "notice"]
    assert everything[0]["payload"] == {"content": "one"}

    after_one = sessions.events(planner, session_id, after=1)
    assert [row["seq"] for row in after_one] == [2, 3]

    after_everything = sessions.events(planner, session_id, after=3)
    assert after_everything == []


# ---------------------------------------------------------------------------
# transcript() — pure, no connection at all
# ---------------------------------------------------------------------------


def test_transcript_folds_user_and_assistant_messages():
    events_in = [
        {"seq": 1, "kind": "user", "payload": {"content": "hello"}},
        {"seq": 2, "kind": "assistant", "payload": {"content": "hi there"}},
    ]
    assert sessions.transcript(events_in) == [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi there"},
    ]


def test_transcript_attaches_a_tool_call_to_the_assistant_turn_and_folds_the_result():
    events_in = [
        {"seq": 1, "kind": "assistant", "payload": {"content": None}},
        {"seq": 2, "kind": "tool_call",
         "payload": {"id": "call_1_0", "name": "run", "arguments": {"cmd": "ls"}}},
        {"seq": 3, "kind": "tool_result",
         "payload": {"id": "call_1_0", "content": "exit 0"}},
    ]
    assert sessions.transcript(events_in) == [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1_0", "type": "function",
             "function": {"name": "run", "arguments": '{"cmd": "ls"}'}},
        ]},
        {"role": "tool", "tool_call_id": "call_1_0", "content": "exit 0"},
    ]


def test_transcript_folds_a_question_and_answer_the_same_shape_as_a_tool_call():
    """DeepSeek Harness's ask_user_question is an ordinary tool call to the
    loop; question/answer fold identically."""
    events_in = [
        {"seq": 1, "kind": "assistant", "payload": {"content": None}},
        {"seq": 2, "kind": "question",
         "payload": {"id": "call_1_0", "name": "ask_user_question",
                    "arguments": {"questions": [{"question": "which model?"}]}}},
        {"seq": 3, "kind": "answer",
         "payload": {"id": "call_1_0", "content": "the cheaper one"}},
    ]
    result = sessions.transcript(events_in)
    assert result[0]["tool_calls"][0]["function"]["name"] == "ask_user_question"
    assert result[1] == {"role": "tool", "tool_call_id": "call_1_0",
                         "content": "the cheaper one"}


def test_two_tool_calls_in_one_turn_both_attach_before_their_results():
    events_in = [
        {"seq": 1, "kind": "assistant", "payload": {"content": None}},
        {"seq": 2, "kind": "tool_call",
         "payload": {"id": "call_1_0", "name": "read_file", "arguments": {}}},
        {"seq": 3, "kind": "tool_call",
         "payload": {"id": "call_1_1", "name": "list_dir", "arguments": {}}},
        {"seq": 4, "kind": "tool_result",
         "payload": {"id": "call_1_0", "content": "a"}},
        {"seq": 5, "kind": "tool_result",
         "payload": {"id": "call_1_1", "content": "b"}},
    ]
    result = sessions.transcript(events_in)
    assert len(result) == 3
    assert [call["id"] for call in result[0]["tool_calls"]] == ["call_1_0", "call_1_1"]
    assert result[1]["tool_call_id"] == "call_1_0"
    assert result[2]["tool_call_id"] == "call_1_1"


def test_a_compaction_event_replaces_the_span_it_summarised():
    events_in = [
        {"seq": 1, "kind": "user", "payload": {"content": "one"}},
        {"seq": 2, "kind": "assistant", "payload": {"content": "two"}},
        {"seq": 3, "kind": "compaction",
         "payload": {"through_seq": 2, "summary": "the user said one, I said two"}},
        {"seq": 4, "kind": "user", "payload": {"content": "three"}},
    ]
    assert sessions.transcript(events_in) == [
        {"role": "user", "content": "the user said one, I said two"},
        {"role": "user", "content": "three"},
    ]


def test_transcript_is_pure_same_input_same_output_and_never_mutates_it():
    events_in = [
        {"seq": 1, "kind": "user", "payload": {"content": "hello"}},
        {"seq": 2, "kind": "assistant", "payload": {"content": "hi"}},
    ]
    before = [dict(event) for event in events_in]

    assert sessions.transcript(events_in) == sessions.transcript(events_in)
    assert events_in == before


# ---------------------------------------------------------------------------
# The module declares its component and emits (AGENTS.md section 9)
# ---------------------------------------------------------------------------


def test_the_module_declares_its_registered_component_and_emits():
    assert sessions.COMPONENT == "tph.sessions"
    assert debuglog.COMPONENTS["tph.sessions"].strip()
    source = Path(sessions.__file__).read_text(encoding="utf-8")
    assert "emit(" in source


# ---------------------------------------------------------------------------
# The migration and the schema version
# ---------------------------------------------------------------------------


def _statements(path: Path) -> list:
    body = "\n".join(line for line in path.read_text(encoding="utf-8").splitlines()
                     if not line.strip().startswith("--"))
    return [" ".join(part.split()) for part in body.split(";") if part.strip()]


def test_the_migration_declares_both_tables_and_the_ten_kinds():
    assert MIGRATION.is_file(), f"{MIGRATION.name} does not exist yet"
    statements = _statements(MIGRATION)

    sessions_create = [statement for statement in statements
                       if statement.startswith("CREATE TABLE planner_sessions")]
    events_create = [statement for statement in statements
                     if statement.startswith("CREATE TABLE planner_events")]
    assert len(sessions_create) == 1, statements
    assert len(events_create) == 1, statements

    for column in ("id uuid PRIMARY KEY", "project_id bigint NOT NULL",
                   "title text NOT NULL", "created_at timestamptz",
                   "archived_at timestamptz"):
        assert column in sessions_create[0], (column, sessions_create[0])

    for column in ("id bigserial PRIMARY KEY", "session uuid NOT NULL",
                   "seq int NOT NULL", "kind text NOT NULL",
                   "payload jsonb NOT NULL", "tokens_in int", "tokens_out int",
                   "model_id text", "UNIQUE (session, seq)"):
        assert column in events_create[0], (column, events_create[0])

    for kind in ("user", "assistant", "tool_call", "tool_result", "question",
                "answer", "notice", "compaction", "attachment", "error"):
        assert f"'{kind}'" in events_create[0], kind


def test_the_migration_grants_exactly_the_contracts_shape():
    statements = _statements(MIGRATION)
    grants = [statement for statement in statements
              if statement.startswith(("GRANT ", "REVOKE ", "DROP "))]
    assert grants == [
        "GRANT SELECT, INSERT ON planner_sessions, planner_events"
        " TO tomsquad_planner",
        "GRANT USAGE ON SEQUENCE planner_events_id_seq TO tomsquad_planner",
        "GRANT UPDATE (title, archived_at) ON planner_sessions TO tomsquad_planner",
        "GRANT SELECT ON planner_sessions, planner_events TO tomsquad_panel",
    ], grants
    # No DELETE grant anywhere, no function to widen PUBLIC's default EXECUTE
    # on, and nothing removed: a session is kept, not discarded.
    assert not [statement for statement in statements
                if statement.startswith("GRANT") and "DELETE" in statement]
    assert not [statement for statement in statements
                if statement.startswith(("DELETE", "TRUNCATE", "DROP", "ALTER"))]
    assert not [statement for statement in statements if "PUBLIC" in statement]


def test_the_schema_version_is_thirty_six(conn):
    assert db.EXPECTED_SCHEMA_VERSION == 63
    assert db.schema_version(conn) == 63
    assert "0036_release_manifests.sql" in [path.name for path in db.migration_files()]


def test_readme_names_both_tables_in_the_backup_inventory():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "planner_sessions" in text
    assert "planner_events" in text
