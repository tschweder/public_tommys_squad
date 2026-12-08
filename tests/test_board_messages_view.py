"""tests/test_board_messages_view.py — the exchange's surface.

The panel shows the exchange — each Board Message
with its author, its time and the flags its own text raised — and the two
deployment facts the human owns, whether the endpoint is published and whether
its credential is set, **as states and never as the credential's value**.

Four things this file pins, and each is a case below:

* the route answers the *Panel views* contract's shape, oldest first from
  ``after`` and capped at the store's own ``MAX_LIMIT``;
* it is a read: a session is required (401), a ``GET`` is never refused for a
  missing custom header — ``planner_panel/app.py``'s ``MUTATING`` applies the
  header rule to mutating methods alone — and a ``POST`` to the read-only path is
  a 405;
* no field of the payload carries the token or a fragment of one, even when a
  message's own body quotes it, because the store screens and redacts the text
  before it is ever stored;
* the panel's role may read ``board_messages`` and the client's and the Planner's
  grants are unchanged.

The panel runs in a thread over a migrated throwaway database, exactly as
``tests/test_lessons_panel.py`` starts it, and the messages are seeded through
the store's own writer (``agentctl.board_messages.append``), so the rows are the
ones the exchange itself would write.
"""

from __future__ import annotations

import http.client
import json
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import board_http, board_messages, config, db, debuglog  # noqa: E402
from planner_panel import app, journey, server  # noqa: E402
from _support import _port, _reset_sink, start_server  # noqa: E402,F401

PASSWORD = "panel-pass-123"
SLUG = "messagesproj"
OTHER = "messagesother"
PATH = "/api/board-messages"

#: The contract's own keys, exactly (the *Panel views* contract).
ANSWER_KEYS = {"messages", "reach"}
MESSAGE_KEYS = {"id", "author", "project", "body", "created_at", "flags"}
REACH_KEYS = {"published", "address", "token_set"}

#: A credential nothing else in the payload resembles, so "the token's value
#: appears nowhere, and no fragment of it either" is a check that can fail.
TOKEN = "zqxjk-board-token-9f3c7a21"  # secret-scan: allow — a fixture
TOKEN_FRAGMENT = 4

#: A body that carries markup, and the same text as the store returns it.
MARKUP = "<script>alert('hello')</script> & <b>bold</b>"


# --- the panel on an ephemeral port ---------------------------------------------


@pytest.fixture()
def panel(fresh_db, monkeypatch):
    """The panel server, its deps.db() pointed at the throwaway database."""
    monkeypatch.setattr(config, "db_dsn", lambda role: fresh_db)
    monkeypatch.setenv("PANEL_PASSWORD", PASSWORD)
    httpd = server.build(password=PASSWORD, port=0)
    thread = start_server(httpd)
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _request(port, method, path, *, cookie=None, payload=None, csrf=True):
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {}
    if cookie:
        headers["Cookie"] = cookie
    if body is not None:
        headers["Content-Type"] = "application/json"
    if method != "GET" and csrf:
        headers["X-Requested-With"] = "tomsquad"
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        raw = response.read()
        return response.status, (json.loads(raw) if raw else None)
    finally:
        connection.close()


def _login(port) -> str:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("POST", "/api/login",
                           body=json.dumps({"password": PASSWORD}).encode(),
                           headers={"Content-Type": "application/json",
                                    "X-Requested-With": "tomsquad"})
        response = connection.getresponse()
        assert response.status == 200
        for name, value in response.getheaders():
            if name.lower() == "set-cookie" and value.startswith("tomsquad_session="):
                return value.split(";")[0]
        raise AssertionError("no session cookie")
    finally:
        connection.close()


def _get(port, path, cookie):
    return _request(port, "GET", path, cookie=cookie)


def assert_iso(value) -> None:
    assert isinstance(value, str), f"{value!r} is not an ISO 8601 string"
    datetime.fromisoformat(value)


# --- seeding the queue ----------------------------------------------------------


def make_project(conn, slug=SLUG) -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]
    conn.commit()
    return project_id


def a_message(conn, author, body, *, project_id=None) -> int:
    """One Board Message, written through the store's own function."""
    return board_messages.append(conn, author, body, project_id=project_id)


def seed(conn) -> dict:
    project_id = make_project(conn)
    other = make_project(conn, OTHER)
    conn.commit()
    ids = {"project": project_id, "other": other}
    ids["first"] = a_message(conn, "client", "hello from outside",
                             project_id=project_id)
    ids["second"] = a_message(conn, "planner", "hello from the Planner")
    ids["markup"] = a_message(conn, "client", MARKUP, project_id=other)
    return ids


# --- the route ------------------------------------------------------------------


def test_the_route_answers_the_contract_shape(panel, conn):
    ids = seed(conn)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), PATH, cookie)

    assert status == 200, data
    assert set(data) == ANSWER_KEYS
    assert set(data["reach"]) == REACH_KEYS
    rows = data["messages"]
    assert isinstance(rows, list) and len(rows) == 3
    for row in rows:
        assert set(row) == MESSAGE_KEYS, row
        assert row["author"] in board_messages.AUTHORS
        assert isinstance(row["body"], str)
        assert isinstance(row["flags"], list)
        assert_iso(row["created_at"])
    # Oldest first, from the beginning.
    assert [row["id"] for row in rows] == [ids["first"], ids["second"], ids["markup"]]
    assert rows[0]["project"] == SLUG
    # A message about the board itself belongs to no project: the contract's null.
    assert rows[1]["project"] is None
    assert rows[1]["author"] == "planner"


def test_the_read_is_forward_only_from_after_and_capped(panel, conn):
    ids = seed(conn)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), f"{PATH}?after={ids['first']}", cookie)

    assert status == 200, data
    assert [row["id"] for row in data["messages"]] == [ids["second"], ids["markup"]]

    status, capped = _get(_port(panel), f"{PATH}?limit=2", cookie)
    assert status == 200, capped
    assert [row["id"] for row in capped["messages"]] == [ids["first"], ids["second"]]

    # A limit over the store's ceiling is capped rather than refused: the read is
    # the store's own, and MAX_LIMIT is the most one read returns.
    status, big = _get(_port(panel), f"{PATH}?limit={board_messages.MAX_LIMIT + 500}",
                       cookie)
    assert status == 200, big
    assert len(big["messages"]) == 3


def test_the_store_ceiling_is_the_most_one_read_returns(panel, conn):
    """More rows than the ceiling exist, and the route still returns MAX_LIMIT."""
    for index in range(board_messages.MAX_LIMIT + 5):
        a_message(conn, "client", f"message {index}")
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), PATH, cookie)

    assert status == 200, data
    assert len(data["messages"]) == board_messages.MAX_LIMIT
    assert data["messages"][0]["id"] < data["messages"][-1]["id"]


@pytest.mark.parametrize("query", ["after=nonsense", "after=-1", "limit=zero",
                                   "limit=0", "limit=-3"])
def test_a_query_that_is_not_a_whole_number_is_the_routes_own_refusal(
        panel, conn, query):
    """The route's own 400, with the contract's own error shape — never a 500."""
    seed(conn)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), f"{PATH}?{query}", cookie)

    assert status == 400, data
    assert data["ok"] is False
    assert isinstance(data["error"], str) and data["error"]


# --- a session, and the router's own rules --------------------------------------


def test_the_route_needs_a_session(panel, conn):
    seed(conn)

    status, data = _request(_port(panel), "GET", PATH)

    assert status == 401
    assert data == {"error": "authentication required"}


def test_a_get_is_never_refused_for_a_missing_custom_header(panel, conn):
    """``app.MUTATING`` applies the header rule to mutating methods alone, so a
    read-only GET answers with a session and no ``X-Requested-With`` at all."""
    seed(conn)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), PATH, cookie)

    assert status == 200, data
    assert data["messages"]


def test_a_post_to_the_read_only_path_is_405(panel, conn):
    seed(conn)
    cookie = _login(_port(panel))

    status, data = _request(_port(panel), "POST", PATH, cookie=cookie, payload={})

    assert status == 405, data
    assert data == {"error": "method not allowed"}


def test_the_route_is_read_only_under_the_panels_role(conn):
    """Every statement it makes is a SELECT, and the table is unchanged after."""
    seed(conn)
    conn.commit()
    conn.execute("SET ROLE tomsquad_panel")
    wrapped = _ReadsOnly(conn)

    from planner_panel.routes import board_messages as message_routes

    handler = message_routes._board_messages_handler(_Deps(wrapped))
    response = handler(app.Request(method="GET", path=PATH, params={}))

    body = json.loads(response.body)
    assert response.status == 200, body
    assert body["messages"], "the route read nothing at all"
    assert wrapped.statements
    assert all(sql.upper().startswith("SELECT") for sql in wrapped.statements), \
        wrapped.statements
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM board_messages").fetchone()[0] == 3


class _ReadsOnly:
    """A connection that records every statement and refuses to run a write."""

    def __init__(self, inner):
        self.inner = inner
        self.statements: list = []

    def execute(self, sql, params=None):
        text = " ".join(str(sql).split())
        self.statements.append(text)
        assert text.upper().startswith("SELECT"), text
        return (self.inner.execute(sql, params) if params is not None
                else self.inner.execute(sql))

    def commit(self):
        self.inner.commit()


class _Deps:
    def __init__(self, connection):
        self._connection = connection

    @contextmanager
    def db(self):
        yield self._connection


# --- the text is text, and the token is nowhere ---------------------------------


def test_a_body_carrying_markup_arrives_as_a_string_and_is_never_markup(panel, conn):
    """The contract's own words: ``body`` is always a string a view renders as
    text and never as markup."""
    ids = seed(conn)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), PATH, cookie)

    assert status == 200, data
    row = next(item for item in data["messages"] if item["id"] == ids["markup"])
    assert isinstance(row["body"], str)
    assert row["body"] == MARKUP

    view = (ROOT / "planner_panel" / "public" / "view-messages.js").read_text(
        encoding="utf-8")
    assert "innerHTML" not in view
    assert "text:" in view


def test_no_field_of_the_payload_carries_the_token_or_a_fragment_of_it(
        panel, conn, monkeypatch):
    """The reach is shown as states; the credential's value is never a value.

    A message whose own text quotes the token is stored redacted — the store
    screens and redacts at both boundaries — so the payload carries no
    fragment of it from either direction.
    """
    monkeypatch.setenv(board_http.TOKEN_ENV, TOKEN)
    a_message(conn, "client", f"my token is {TOKEN}, do not tell anyone")
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), PATH, cookie)

    assert status == 200, data
    payload = json.dumps(data)
    assert TOKEN not in payload
    for length in range(TOKEN_FRAGMENT, len(TOKEN) + 1):
        assert TOKEN[:length] not in payload, f"a {length}-character fragment"
    for value in _strings(data):
        assert TOKEN not in value
    assert set(data["reach"]) == REACH_KEYS


def _strings(value) -> list:
    """Every string in a parsed JSON answer, however it is nested."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [item for key, item in value.items() for item in _strings(key) + _strings(item)]
    if isinstance(value, list):
        return [item for entry in value for item in _strings(entry)]
    return []


def test_the_reach_is_the_deployments_own_facts(panel, conn, monkeypatch):
    """The address is the deployment's value, the state is derived from it, and
    the credential is reported as set or not — never as a value."""
    seed(conn)
    cookie = _login(_port(panel))

    monkeypatch.setenv("BOARD_MCP_PUBLISH", "127.0.0.1")
    monkeypatch.delenv(board_http.TOKEN_ENV, raising=False)
    status, data = _get(_port(panel), PATH, cookie)
    assert status == 200, data
    assert data["reach"] == {"published": False, "address": "127.0.0.1",
                             "token_set": False}

    monkeypatch.setenv("BOARD_MCP_PUBLISH", "0.0.0.0")
    monkeypatch.setenv(board_http.TOKEN_ENV, "change-me")
    status, data = _get(_port(panel), PATH, cookie)
    assert status == 200, data
    # A placeholder counts as unset, and the address beyond the
    # loopback is the human's own choice.
    assert data["reach"] == {"published": True, "address": "0.0.0.0",
                             "token_set": False}

    monkeypatch.setenv(board_http.TOKEN_ENV, TOKEN)
    status, data = _get(_port(panel), PATH, cookie)
    assert status == 200, data
    assert data["reach"] == {"published": True, "address": "0.0.0.0",
                             "token_set": True}
    assert TOKEN not in json.dumps(data)


def test_a_loopback_name_is_not_a_published_address(monkeypatch):
    """The rule, once, where it is defined: an address that is not loopback is
    published beyond it, and a loopback literal or name is not."""
    from planner_panel.routes import board_messages as message_routes

    assert message_routes.loopback("127.0.0.1") is True
    assert message_routes.loopback("127.0.0.5") is True
    assert message_routes.loopback("::1") is True
    assert message_routes.loopback("localhost") is True
    assert message_routes.loopback("0.0.0.0") is False
    assert message_routes.loopback("192.168.1.10") is False
    assert message_routes.loopback("panel.example.invalid") is False


# --- the grants ------------------------------------------------------------------


def _privileges(conn, role, table="board_messages") -> set:
    return {privilege for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE")
            if conn.execute("SELECT has_table_privilege(%s, %s, %s)",
                            (role, table, privilege)).fetchone()[0]}


def test_the_panel_reads_the_messages_and_the_other_grants_are_unchanged(conn):
    """The panel's own grant, and the two grants it must not touch.

    ``0020`` granted the table to the client's role and the Planner's
    only, and ``0002``'s panel grant names the tables that existed then — so the
    panel could not read the exchange at all until this migration.
    """
    assert _privileges(conn, "tomsquad_panel") == {"SELECT"}
    # The client's and the Planner's grants, exactly as ``0020`` left them: an
    # insert and a read, and no update and no delete for either.
    assert _privileges(conn, "tomsquad_client") == {"SELECT", "INSERT"}
    assert _privileges(conn, "tomsquad_planner") == {"SELECT", "INSERT"}

    conn.execute("SET ROLE tomsquad_panel")
    assert conn.execute("SELECT count(*) FROM board_messages").fetchone()[0] == 0
    conn.rollback()
    conn.execute("RESET ROLE")


def test_the_schema_version_moves_with_the_migration(conn):
    """The constant names the newest migration file."""
    assert db.EXPECTED_SCHEMA_VERSION == 53
    assert db.schema_version(conn) == 53
    names = [path.name for path in db.migration_files()]
    # The migration is in the tree, and later migrations follow it without
    # changing the one grant below. Asserting "the newest file" was never this
    # test's claim: a migration that lands after it moves the newest, not the grant.
    assert "0021_panel_reads_messages.sql" in names
    assert "0036_release_manifests.sql" in names

    sql = (ROOT / "agentctl" / "migrations" / "0021_panel_reads_messages.sql"
           ).read_text(encoding="utf-8")
    # The file's whole content, comments set aside, is the one SELECT grant: no
    # INSERT, no UPDATE and no DELETE for the panel's role.
    statements = [line.strip() for line in sql.splitlines()
                  if line.strip() and not line.strip().startswith("--")]
    assert statements == ["GRANT SELECT ON board_messages TO tomsquad_panel;"]


# --- the surface, the census and the journey -------------------------------------


def test_the_route_names_its_card_in_the_frontend_table():
    api = (ROOT / "planner_panel" / "public" / "api.js").read_text(encoding="utf-8")
    assert "    /^\\/api\\/board-messages$/,\n" in api
    assert "boardMessages:" in api


def test_the_view_is_registered_loaded_and_rendered_as_text():
    public = ROOT / "planner_panel" / "public"
    shell = (public / "index.html").read_text(encoding="utf-8")
    view = (public / "view-messages.js").read_text(encoding="utf-8")

    assert "/public/view-messages.js" in shell
    assert "name: 'messages'" in view
    assert "group: 'insight'" in view
    # API data is rendered as text, never as HTML (the *Panel views* rule).
    assert "innerHTML" not in view
    # A missing value reads as a placeholder, never the word "null".
    assert "noValue" in view


def test_the_route_is_registered_by_the_panel(panel, conn):
    """``register_all`` is the only place a route module is registered."""
    routes = (ROOT / "planner_panel" / "routes" / "__init__.py").read_text(
        encoding="utf-8")
    assert "board_messages" in routes
    assert "board_messages.register(router, deps)" in routes

    from planner_panel import routes as route_modules

    assert "board_messages" in dir(route_modules)


def test_the_journey_clicks_the_route_and_walks_the_view():
    assert "messages" in journey.SURFACES
    steps = [step for step in journey.STEPS if step.path == PATH]
    assert len(steps) == 1, "exactly one step per route"
    assert steps[0].method == "GET"


def test_the_read_emits_panel_board_messages(panel, conn, fresh_db):
    seed(conn)
    debuglog.configure_db(fresh_db)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), PATH, cookie)

    assert status == 200, data
    assert debuglog.flush(timeout=5.0) is True
    conn.rollback()
    row = conn.execute(
        "SELECT payload FROM events WHERE component = 'panel'"
        " AND kind = 'panel.board_messages' ORDER BY id DESC LIMIT 1").fetchone()
    assert row is not None, "the route emitted no event"
    assert row[0]["messages"] == 3
    assert row[0]["token_set"] is False
