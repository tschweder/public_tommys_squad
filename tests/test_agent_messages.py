"""tests/test_agent_messages.py — a message is a typed record.

An **Agent Message** is one row of typed traffic that a Task produces — a
Worker's report, a note, a hand-back, an attention request — and it is a record,
never a conversation. Nothing on it is read back as an instruction to anyone:
it grants no tool, no path, no release and no merge.

What this file pins is the row's own shape, and each rule is proven where it
actually lives rather than promised in Python:

- the closed sets (`kind`, `state`) and the body cap are **CHECK constraints**,
  so the database refuses an unknown kind, an unknown state and an over-cap body
  whatever a caller did;
- the table is **insert-only**: the sending role may INSERT and SELECT and may
  not UPDATE or DELETE, and the panel's role may SELECT and may not write at
  all. It is proven by assuming each role on a connection to the **fresh
  database** — never as the owner, and never through a second connection built
  from ``conn.info.dsn`` (that string carries no password in the check
  service). Every service role is NOLOGIN; ``SET ROLE`` is how the suite
  assumes one, exactly as ``tests/test_queue_roles.py`` does;
- **dedupe is on the source**: ``(source_kind, source_sha)`` is UNIQUE, and a
  second append of the same source content returns the first row's id — a
  retry that carries a new transport id therefore creates no second message;
- **one owner**: ``owner_id`` is NOT NULL and a foreign key, and a hand-back
  carries its reason and its target in the row;
- ``claim_kind`` and ``source_ref`` exist and are nullable, so claims can fill
  them without extending this migration; a row with no ``claim_kind`` reads as
  unclassified rather than as a fact;
- there is **no tool** for this table: neither ``agentctl/planner_tools.py`` nor
  ``agentctl/agent/tools.py`` names a function that writes ``agent_messages``.

RED today: ``agentctl/agent_messages.py`` and ``0033_agent_messages.sql`` do not
exist yet, so the store is not importable and the schema version is 32.
"""

import ast
import sys
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import db  # noqa: E402

#: The roles, by name. Every one of them is NOLOGIN; ``SET ROLE`` assumes one.
SENDER_ROLE = "tomsquad_builder"
PANEL_ROLE = "tomsquad_panel"

#: The three roles that must hold *nothing* on this table: the Planner's, the
#: client's and the human's (a message grants nobody a capability).
NO_ACCESS_ROLES = ("tomsquad_planner", "tomsquad_client", "tomsquad_human")


def as_role(conn, role: str):
    """Assume a role on one connection, again if a rollback reverted it.

    Roll first so no transaction of the owner's is live, then ``SET ROLE`` and
    commit it: ``SET ROLE`` is transactional, and a later rollback of a refused
    statement would otherwise silently put the connection back to the owner.
    """
    conn.rollback()
    conn.execute(f"SET ROLE {role}")
    conn.commit()
    return conn


def as_owner(conn) -> None:
    conn.rollback()
    conn.execute("RESET ROLE")
    conn.commit()


def make_project(conn, slug="agent-messages") -> int:
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s) RETURNING id",
        (slug, "tommy", f"{slug}-repo")).fetchone()[0]


def make_task(conn, project_id, state="queued") -> int:
    return conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, 'a task', 'acceptance', 'tommy', %s) RETURNING id",
        (project_id, state)).fetchone()[0]


def make_owner(conn, *, project_id=None, slug="agent-messages") -> int:
    """A Task to own a row, written as the owner: fixtures only."""
    if project_id is None:
        project_id = make_project(conn, slug)
    task_id = make_task(conn, project_id)
    conn.commit()
    return task_id


def append(conn, **fields):
    """One insert of one Agent Message, by raw DML, as the owner.

    Raw DML on purpose for the constraint tests: a refusal proven here is the
    database's own, and would still be a refusal if the store never ran.
    """
    from agentctl import agent_messages
    values = {
        "kind": "note", "state": "recorded", "owner_id": None, "body": "a note",
        "source_kind": "manual", "source_sha": "0" * 40,
    }
    values.update(fields)
    columns = ", ".join(values)
    placeholders = ", ".join(["%s"] * len(values))
    return conn.execute(
        f"INSERT INTO agent_messages ({columns}) VALUES ({placeholders}) RETURNING id",
        tuple(values.values())).fetchone()[0]


# --- the closed sets, refused by the DATABASE -----------------------------------


def test_an_unknown_kind_is_refused_by_the_database(conn):
    owner = make_owner(conn)
    with pytest.raises(psycopg.errors.CheckViolation) as excinfo:
        append(conn, owner_id=owner, kind="instruction")
    assert "agent_messages_kind_check" in str(excinfo.value)
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM agent_messages").fetchone()[0] == 0


def test_an_unknown_state_is_refused_by_the_database(conn):
    owner = make_owner(conn)
    with pytest.raises(psycopg.errors.CheckViolation) as excinfo:
        append(conn, owner_id=owner, state="running")
    assert "agent_messages_state_check" in str(excinfo.value)
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM agent_messages").fetchone()[0] == 0


@pytest.mark.parametrize("kind", ["INSTRUCTION", "note ", "", "hand_back"])
def test_a_kind_that_is_not_one_of_the_closed_set_is_refused(conn, kind):
    owner = make_owner(conn)
    with pytest.raises(psycopg.errors.CheckViolation):
        append(conn, owner_id=owner, kind=kind)
    conn.rollback()


@pytest.mark.parametrize("state", ["RECORDED", "", " read"])
def test_a_state_that_is_not_one_of_the_closed_set_is_refused(conn, state):
    owner = make_owner(conn)
    with pytest.raises(psycopg.errors.CheckViolation):
        append(conn, owner_id=owner, state=state)
    conn.rollback()


# --- the cap, refused by the database and by the store --------------------------


def test_a_body_over_the_cap_is_refused_by_the_database(conn):
    from agentctl import agent_messages
    owner = make_owner(conn)
    with pytest.raises(psycopg.errors.CheckViolation) as excinfo:
        append(conn, owner_id=owner, body="x" * (agent_messages.MAX_BODY_BYTES + 1))
    assert "agent_messages_body_check" in str(excinfo.value)
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM agent_messages").fetchone()[0] == 0


def test_a_body_at_the_cap_is_admitted_and_counted_in_bytes(conn):
    from agentctl import agent_messages
    owner = make_owner(conn)
    message_id = append(conn, owner_id=owner, body="x" * agent_messages.MAX_BODY_BYTES)
    assert conn.execute(
        "SELECT octet_length(body) FROM agent_messages WHERE id = %s",
        (message_id,)).fetchone()[0] == agent_messages.MAX_BODY_BYTES
    # Two-byte characters: the same count in characters is twice the body.
    body = "\u00e9" * agent_messages.MAX_BODY_BYTES
    with pytest.raises(psycopg.errors.CheckViolation):
        append(conn, owner_id=owner, body=body, source_sha="1" * 40)
    conn.rollback()


def test_the_store_refuses_a_body_over_the_cap_naming_it(conn):
    from agentctl import agent_messages
    owner = make_owner(conn)
    with pytest.raises(agent_messages.AgentMessageError) as excinfo:
        agent_messages.append(
            conn, kind="note", owner_id=owner, body="x" * (agent_messages.MAX_BODY_BYTES + 1),
            source_kind="manual", source_sha="a" * 40)
    assert str(agent_messages.MAX_BODY_BYTES) in str(excinfo.value)
    assert "MAX_BODY_BYTES" in str(excinfo.value)
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM agent_messages").fetchone()[0] == 0


# --- insert-only, proven by assuming each role ----------------------------------


def test_the_sending_role_may_insert_and_select_and_neither_update_nor_delete(conn):
    """The builder writes a Task's traffic and can never rewrite or erase it.

    Proven under ``SET ROLE`` on the fresh database, never as the owner: as the
    owner everything succeeds, so the owner proves nothing. Each refusal rolls
    back, which reverts ``SET ROLE`` too, so the role is assumed again.
    """
    project_id = make_project(conn, "sender")
    task_id = make_task(conn, project_id)
    conn.commit()

    as_role(conn, SENDER_ROLE)
    message_id = conn.execute(
        "INSERT INTO agent_messages (kind, state, owner_id, body, source_kind,"
        " source_sha) VALUES ('note', 'recorded', %s, 'a note', 'manual', %s)"
        " RETURNING id", (task_id, "b" * 40)).fetchone()[0]
    conn.commit()
    assert conn.execute("SELECT body FROM agent_messages WHERE id = %s",
                        (message_id,)).fetchone()[0] == "a note"

    for sql, params in (
            ("UPDATE agent_messages SET body = 'rewritten' WHERE id = %s", (message_id,)),
            ("UPDATE agent_messages SET state = 'recorded' WHERE id = %s", (message_id,)),
            ("DELETE FROM agent_messages WHERE id = %s", (message_id,))):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(sql, params)
        conn.rollback()
        as_role(conn, SENDER_ROLE)
    as_owner(conn)

    assert conn.execute("SELECT body FROM agent_messages WHERE id = %s",
                        (message_id,)).fetchone()[0] == "a note"


def test_the_panels_role_may_select_and_may_not_write_at_all(conn):
    owner = make_owner(conn, slug="panel-reads")
    message_id = append(conn, owner_id=owner, source_sha="c" * 40)
    conn.commit()

    as_role(conn, PANEL_ROLE)
    assert conn.execute("SELECT count(*) FROM agent_messages WHERE id = %s",
                        (message_id,)).fetchone()[0] == 1
    for sql, params in (
            ("INSERT INTO agent_messages (kind, state, owner_id, body, source_kind,"
             " source_sha) VALUES ('note', 'recorded', %s, 'x', 'manual', %s)",
             (owner, "d" * 40)),
            ("UPDATE agent_messages SET body = 'x' WHERE id = %s", (message_id,)),
            ("DELETE FROM agent_messages WHERE id = %s", (message_id,))):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(sql, params)
        conn.rollback()
        as_role(conn, PANEL_ROLE)
    as_owner(conn)
    assert conn.execute("SELECT count(*) FROM agent_messages").fetchone()[0] == 1


@pytest.mark.parametrize("role", NO_ACCESS_ROLES)
def test_no_other_role_can_read_or_write_the_table(conn, role):
    owner = make_owner(conn, slug=f"nobody-{role}")
    append(conn, owner_id=owner, source_sha="e" * 40)
    conn.commit()

    for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
        granted = conn.execute("SELECT has_table_privilege(%s, 'agent_messages', %s)",
                               (role, privilege)).fetchone()[0]
        assert granted is False, (role, privilege)

    as_role(conn, role)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("SELECT count(*) FROM agent_messages").fetchone()
    conn.rollback()
    as_owner(conn)


def test_the_grants_are_exactly_the_contracts(conn):
    """The table's own ACL: the contract's two roles, and nobody else at all.

    ``PUBLIC`` is a pseudo-role, not a role: ``has_table_privilege('PUBLIC', ...)``
    asks for a role that does not exist and raises. ``has_table_privilege`` is
    also a *superset* test — it would answer for a role that inherited a grant —
    so the exact grantee set is read from the table's own ACL instead, and the
    real roles the table could matter to are checked one by one.
    """
    for role, privilege, allowed in (
            (SENDER_ROLE, "SELECT", True),
            (SENDER_ROLE, "INSERT", True),
            (SENDER_ROLE, "UPDATE", False),
            (SENDER_ROLE, "DELETE", False),
            (PANEL_ROLE, "SELECT", True),
            (PANEL_ROLE, "INSERT", False),
            (PANEL_ROLE, "UPDATE", False),
            (PANEL_ROLE, "DELETE", False)):
        granted = conn.execute("SELECT has_table_privilege(%s, 'agent_messages', %s)",
                               (role, privilege)).fetchone()[0]
        assert granted is allowed, (role, privilege)

    # The exact grantees on the table: the builder may SELECT and INSERT, the
    # panel may SELECT, the owner holds everything — and nobody else holds
    # anything, `PUBLIC` included (an empty grantee means `PUBLIC`, and is the
    # only way a pseudorole is represented in an ACL).
    owner = conn.execute("SELECT current_user").fetchone()[0]
    grantees = {
        (row[0], row[1])
        for row in conn.execute(
            "SELECT grantee, privilege_type FROM information_schema.role_table_grants"
            " WHERE table_schema = 'public' AND table_name = 'agent_messages'"
        ).fetchall()
    }
    permitted = {(owner, privilege) for privilege in
                 ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")}
    permitted |= {(SENDER_ROLE, "SELECT"), (SENDER_ROLE, "INSERT"), (PANEL_ROLE, "SELECT")}
    assert grantees == permitted, grantees ^ permitted
    assert "" not in {grantee for grantee, _ in grantees}, grantees
    assert "PUBLIC" not in {grantee for grantee, _ in grantees}, grantees

    # Every role that is not the owner: nothing on this table, and nothing on
    # its sequence except the builder's USAGE.
    for role in (SENDER_ROLE, PANEL_ROLE, *NO_ACCESS_ROLES):
        for privilege in ("UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
            granted = conn.execute("SELECT has_table_privilege(%s, 'agent_messages', %s)",
                                   (role, privilege)).fetchone()[0]
            assert granted is False, (role, privilege)
    for role, allowed in ((SENDER_ROLE, True), (PANEL_ROLE, False)):
        granted = conn.execute(
            "SELECT has_sequence_privilege(%s, 'agent_messages_id_seq', 'USAGE')",
            (role,)).fetchone()[0]
        assert granted is allowed, role


# --- dedupe on the source -------------------------------------------------------


def test_the_same_source_twice_is_one_row_and_the_second_append_returns_its_id(conn):
    from agentctl import agent_messages
    owner = make_owner(conn, slug="dedupe")
    conn.commit()
    fields = dict(kind="report", owner_id=owner, body="the same words",
                  source_kind="attempt", source_sha="f" * 40)

    first = agent_messages.append(conn, **fields, transport_id="t-1")
    # A retry: new transport id, same source, different words. Build it from a
    # COPY of `fields` with the body replaced — `**fields` plus an explicit
    # `body=` would pass `body` twice and fail on the call, not on the source.
    second = agent_messages.append(
        conn, **{**fields, "body": "reworded"}, transport_id="t-2")
    assert first == second
    assert conn.execute("SELECT count(*) FROM agent_messages").fetchone()[0] == 1
    # The first row is the one kept: a second append never rewrites evidence.
    assert conn.execute("SELECT body FROM agent_messages WHERE id = %s",
                        (first,)).fetchone()[0] == "the same words"


def test_a_different_source_sha_is_a_second_row(conn):
    from agentctl import agent_messages
    owner = make_owner(conn, slug="dedupe-second")
    conn.commit()
    first = agent_messages.append(conn, kind="report", owner_id=owner, body="one",
                                  source_kind="attempt", source_sha="1" * 40)
    second = agent_messages.append(conn, kind="report", owner_id=owner, body="two",
                                   source_kind="attempt", source_sha="2" * 40)
    assert second != first
    assert conn.execute("SELECT count(*) FROM agent_messages").fetchone()[0] == 2


def test_the_unique_key_is_the_database_and_not_the_store(conn):
    """Raw DML of the same source is refused too: the key is the table's."""
    owner = make_owner(conn, slug="dedupe-db")
    append(conn, owner_id=owner, source_kind="attempt", source_sha="3" * 40)
    with pytest.raises(psycopg.errors.UniqueViolation) as excinfo:
        append(conn, owner_id=owner, source_kind="attempt", source_sha="3" * 40)
    assert "agent_messages" in str(excinfo.value)
    conn.rollback()


def test_a_different_source_kind_with_the_same_sha_is_a_second_row(conn):
    owner = make_owner(conn, slug="dedupe-kind")
    append(conn, owner_id=owner, source_kind="attempt", source_sha="4" * 40)
    append(conn, owner_id=owner, source_kind="manual", source_sha="4" * 40)
    assert conn.execute("SELECT count(*) FROM agent_messages").fetchone()[0] == 2


# --- one owner ------------------------------------------------------------------


def test_a_row_with_no_owner_is_refused(conn):
    with pytest.raises(psycopg.errors.NotNullViolation) as excinfo:
        append(conn, owner_id=None)
    assert "owner_id" in str(excinfo.value)
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM agent_messages").fetchone()[0] == 0


def test_an_owner_that_is_not_a_task_is_refused(conn):
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        append(conn, owner_id=987654321)
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM agent_messages").fetchone()[0] == 0


def test_a_hand_back_carries_its_reason_and_its_target_in_the_row(conn):
    """A hand-back is data: the reason and the target are columns, not prose."""
    from agentctl import agent_messages
    owner = make_owner(conn, slug="hand-back")
    target = make_owner(conn, slug="hand-back-target")
    conn.commit()
    reason = "needs a human decision on the release"
    message_id = agent_messages.append(
        conn, kind="hand_back", owner_id=owner, body="handing this back",
        source_kind="attempt", source_sha="5" * 40,
        reason=reason, target_owner_id=target)
    row = conn.execute(
        "SELECT kind, reason, target_owner_id FROM agent_messages WHERE id = %s",
        (message_id,)).fetchone()
    assert row == ("hand_back", reason, target)


# --- unknown fields are refused -------------------------------------------------


def test_append_refuses_an_unexpected_keyword_argument(conn):
    """An unexpected keyword is refused by the store, naming the field.

    ``append`` declares its fields keyword-only and ends its signature with
    ``**unexpected`` on purpose: that makes the refusal **this store's own**
    one-line ``AgentMessageError`` naming the field, rather than the interpreter's
    ``TypeError`` (which a caller could not tell from any other mis-call). This
    asserts the behaviour the signature and the docstring declare — and, because
    it also accepts every *known* keyword, it proves the refusal is about the
    unknown one and not about the call being malformed.
    """
    from agentctl import agent_messages
    owner = make_owner(conn, slug="unknown-kwarg")
    conn.commit()
    with pytest.raises(agent_messages.AgentMessageError) as excinfo:
        agent_messages.append(conn, kind="note", owner_id=owner, body="x",
                              source_kind="manual", source_sha="6" * 40,
                              instruction="release the tasks")
    assert "instruction" in str(excinfo.value)
    assert isinstance(excinfo.value, ValueError)  # one line, never a traceback
    assert conn.execute("SELECT count(*) FROM agent_messages").fetchone()[0] == 0


def test_append_refuses_a_dict_with_an_extra_key(conn):
    from agentctl import agent_messages
    owner = make_owner(conn, slug="unknown-key")
    conn.commit()
    fields = {"kind": "note", "owner_id": owner, "body": "x",
              "source_kind": "manual", "source_sha": "7" * 40,
              "tool": "run_acceptance"}
    with pytest.raises(agent_messages.AgentMessageError) as excinfo:
        agent_messages.append(conn, **fields)
    assert "tool" in str(excinfo.value)
    assert conn.execute("SELECT count(*) FROM agent_messages").fetchone()[0] == 0


def test_append_refuses_an_unknown_kind_and_state_by_name(conn):
    from agentctl import agent_messages
    owner = make_owner(conn, slug="store-closed-sets")
    conn.commit()
    with pytest.raises(agent_messages.AgentMessageError):
        agent_messages.append(conn, kind="instruction", owner_id=owner, body="x",
                              source_kind="manual", source_sha="8" * 40)
    with pytest.raises(agent_messages.AgentMessageError):
        agent_messages.append(conn, kind="note", state="granted", owner_id=owner,
                              body="x", source_kind="manual", source_sha="8" * 40)
    assert conn.execute("SELECT count(*) FROM agent_messages").fetchone()[0] == 0


# --- claim_kind and source_ref, nullable ----------------------------------


def test_claim_kind_and_source_ref_exist_accept_a_value_and_are_nullable(conn):
    owner = make_owner(conn, slug="c211-shape")
    classified = append(conn, owner_id=owner, claim_kind="fact",
                        source_ref="tests/test_queue.py::test_a", source_sha="9" * 40)
    unclassified = append(conn, owner_id=owner, source_sha="a" * 40)
    row = conn.execute(
        "SELECT claim_kind, source_ref FROM agent_messages WHERE id = %s",
        (classified,)).fetchone()
    assert row == ("fact", "tests/test_queue.py::test_a")
    # No claim_kind reads as NULL — unclassified, never as a fact by default.
    assert conn.execute("SELECT claim_kind, source_ref FROM agent_messages"
                        " WHERE id = %s", (unclassified,)).fetchone() == (None, None)
    assert conn.execute(
        "SELECT is_nullable FROM information_schema.columns"
        " WHERE table_name = 'agent_messages' AND column_name = 'claim_kind'"
    ).fetchone()[0] == "YES"


def test_the_store_reads_an_absent_claim_kind_as_unclassified(conn):
    from agentctl import agent_messages
    owner = make_owner(conn, slug="c211-read")
    conn.commit()
    message_id = agent_messages.append(conn, kind="note", owner_id=owner, body="x",
                                       source_kind="manual", source_sha="b" * 40)
    row = agent_messages.read_forward(conn, 0, 100)[0]
    assert row["id"] == message_id
    assert "claim_kind" in row and row["claim_kind"] is None


# --- reading is forward from the last id, like a Board Message ------------------


def test_read_forward_returns_rows_newer_than_the_last_id_oldest_first(conn):
    from agentctl import agent_messages
    owner = make_owner(conn, slug="read-forward")
    conn.commit()
    ids = [agent_messages.append(conn, kind="note", owner_id=owner, body=f"n{i}",
                                 source_kind="manual", source_sha=str(i) * 4)
           for i in range(3)]
    first_read = agent_messages.read_forward(conn, 0, 100)
    assert [row["id"] for row in first_read] == ids
    assert [row["body"] for row in first_read] == ["n0", "n1", "n2"]

    after = agent_messages.read_forward(conn, ids[1], 100)
    assert [row["id"] for row in after] == [ids[2]]

    following = agent_messages.append(conn, kind="note", owner_id=owner, body="n3",
                                      source_kind="manual", source_sha="c" * 4)
    assert [row["id"] for row in agent_messages.read_forward(conn, ids[2], 100)] == [following]


def test_read_forward_is_capped_at_max_limit(conn):
    from agentctl import agent_messages
    owner = make_owner(conn, slug="read-capped")
    conn.commit()
    for i in range(agent_messages.MAX_LIMIT + 2):
        agent_messages.append(conn, kind="note", owner_id=owner, body=f"n{i}",
                              source_kind="manual", source_sha=f"{i:038d}")
    rows = agent_messages.read_forward(conn, 0, agent_messages.MAX_LIMIT + 50)
    assert len(rows) == agent_messages.MAX_LIMIT
    with pytest.raises(agent_messages.AgentMessageError):
        agent_messages.read_forward(conn, 0, 0)


# --- nothing here grants or instructs -------------------------------------------


def test_the_row_carries_no_capability_column(conn):
    """No grant, no path, no release, no merge: a message is a record."""
    columns = [row[0] for row in conn.execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = 'public' AND table_name = 'agent_messages'"
        " ORDER BY ordinal_position").fetchall()]
    assert columns == [
        "id", "kind", "state", "owner_id", "target_owner_id", "reason", "body",
        "source_kind", "source_sha", "transport_id", "claim_kind", "source_ref",
        "created_at"]
    for forbidden in ("grant", "path", "release", "merge", "instruction"):
        assert not any(forbidden in column for column in columns), forbidden


# --- no tool, for anyone, on this table -----------------------------------------
#
# There is no Planner tool and no Worker tool for this table. The two
# modules are inspected by *source syntax tree*, not by import: the names they
# define are what is kept, so it holds even when the table is reached through a
# helper, and it is rename-proof as long as the table's own name is the thing
# written. Planner tools import psycopg at module level, and a Worker's tools are
# a different module in the same tree; the AST needs neither installed.

WRITER_VERBS = ("append", "insert", "write", "create", "send", "add", "emit",
                "upsert", "record")


def _names_writing_the_table(path: Path) -> list[str]:
    """Every definition in ``path`` whose body names ``agent_messages``.

    A mention outside every function — a module-level import of the store, or a
    module-level statement that names the table — is reported as
    ``"<module level>"``, so a writer smuggled in at module scope is caught too.
    """
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    found: list[str] = []
    shown: set[int] = set()

    def mentions_table(node) -> bool:
        for child in ast.walk(node):
            if isinstance(child, ast.Constant) and isinstance(child.value, str) \
                    and "agent_messages" in child.value:
                return True
            if isinstance(child, ast.Name) and child.id == "agent_messages":
                return True
            if isinstance(child, ast.Attribute) and child.attr == "agent_messages":
                return True
        return False

    def visit(node) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if mentions_table(node):
                found.append(node.name)
                shown.update(id(child) for child in ast.walk(node))
            return
        if mentions_table(node):
            found.append("<module level>")
            shown.update(id(child) for child in ast.walk(node))
            return
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    return sorted(set(found))


def test_the_planner_tools_define_no_function_that_writes_agent_messages():
    from agentctl import planner_tools
    writers = _names_writing_the_table(ROOT / "agentctl" / "planner_tools.py")
    assert writers == [], writers
    # And no tool it offers is about this table, by name or by description.
    for profile in sorted(getattr(planner_tools, "PROFILES", {})):
        for definition in planner_tools.definitions(profile):
            text = f"{definition.get('name', '')} {definition.get('description', '')}"
            assert "agent_messages" not in text, (profile, definition.get("name"))


def test_the_worker_tools_define_no_function_that_writes_agent_messages():
    from agentctl.agent import tools
    writers = _names_writing_the_table(ROOT / "agentctl" / "agent" / "tools.py")
    assert writers == [], writers
    definitions = tools.TOOLS
    entries = definitions.values() if isinstance(definitions, dict) else definitions
    for definition in entries:
        name = definition.get("name") if isinstance(definition, dict) else getattr(
            definition, "name", "")
        description = definition.get("description", "") if isinstance(definition, dict) else ""
        assert "agent_messages" not in f"{name} {description}", name


def test_no_tool_grants_a_release_a_merge_or_a_path_from_a_message():
    """A read of this table is never an instruction: there is no such tool."""
    from agentctl import planner_tools
    from agentctl.agent import tools
    forbidden = ("release", "requeue", "cancel", "merge")

    def matches(definitions):
        entries = definitions.values() if isinstance(definitions, dict) else definitions
        hits = []
        for definition in entries:
            name = (definition.get("name", "") if isinstance(definition, dict)
                    else getattr(definition, "name", ""))
            if "message" in name and any(verb in name for verb in forbidden):
                hits.append(name)
        return hits

    for profile in sorted(getattr(planner_tools, "PROFILES", {})):
        assert matches(planner_tools.definitions(profile)) == [], profile
    assert matches(tools.TOOLS) == []


# --- the schema version ---------------------------------------------------------


def test_the_schema_version_is_thirty_six(conn):
    # ``0033_agent_messages.sql`` adds the
    # Agent Message table and touches no other table.
    assert db.EXPECTED_SCHEMA_VERSION == 56
    assert db.schema_version(conn) == 56
    assert "0036_release_manifests.sql" in [path.name for path in db.migration_files()]
