"""tests/test_mcp_view.py — the MCP servers the Planner has.

The panel shows what the Planner's two MCP servers are, without asking either of
them anything:

- the board server, whose tools and command are the module's own;
- the sealed ``structurizr`` service, with the pin, the flags, the six tools
  and the pre-screen constants as measured — **bound here to
  ``tests/test_architecture_facts.py``, the
  authority on the pin**, so the panel's description and the measurement cannot
  drift apart silently;
- per opted-in project, the Architecture Snapshot statuses the builder recorded,
  ``unavailable`` included, because that status is how the system says the
  service could not be reached at that claim.

Three properties, each asserted rather than promised:

1. **No probe.** The panel may not reach the service: ``tomsquad-arch`` is
   internal and shared only with ``builder`` and ``tph``
   (``tests/test_architecture_service.py`` enforces it), and
   the panel stays out of that network. The route
   opens no outbound connection, and the seal it states is the seal the Compose
   file actually declares.
2. **Read-only.** The route reads ``projects`` and ``architecture_snapshots``
   with the panel's role and writes nothing.
3. **Text, never HTML** — and a value the queue has no row for reads as the
   shared placeholder, never the word ``null``. That half is the view's,
   and the browser walk reads it; here the payload's own keys are asserted.
"""

from __future__ import annotations

import ast
import http.client
import inspect
import json
import re
import socket
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

#: A credential-looking environment name or value, as the service's own test reads it.
CREDENTIAL = re.compile(r"_[A-Z]*(PASSWORD|TOKEN|KEY|SECRET)\b")

from agentctl import board_mcp, config, debuglog, mcp_servers  # noqa: E402
from agentctl import planner_tools  # noqa: E402
from planner_panel import app, server  # noqa: E402
from planner_panel.routes import mcp as mcp_routes  # noqa: E402
from test_architecture_facts import FLAGS, IMAGE, TOOLS  # noqa: E402
from test_architecture_service import load_compose  # noqa: E402
from _support import _port, _reset_sink, start_server  # noqa: E402,F401

PASSWORD = "panel-pass-123"
SLUG = "mcp-project"

#: The two keys of the answer, exactly (the *Panel views* contract).
ANSWER_KEYS = {"servers", "projects"}

#: One server's keys, exactly.
SERVER_KEYS = {"name", "title", "transport", "command", "connects_as", "tools",
               "writes", "endpoint", "image", "flags",
               "refused_directives", "limits", "seal", "note"}

#: One project's keys, exactly.
PROJECT_KEYS = {"slug", "enabled", "snapshots", "latest"}

#: The seal's keys, exactly.
SEAL_KEYS = {"network", "internal", "reachable_by", "published_ports",
             "volumes", "credentials", "read_only"}


def by_name(servers: list) -> dict:
    return {entry["name"]: entry for entry in servers}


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
    """The session cookie, obtained the way the frontend obtains it."""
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


def _raw(port, path, cookie):
    """One GET over a raw socket: the no-outbound test patches ``http.client``,
    so its own request cannot travel through it."""
    lines = [f"GET {path} HTTP/1.1", f"Host: 127.0.0.1:{port}",
             f"Cookie: {cookie}", "Connection: close"]
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    head, _, raw_body = b"".join(chunks).partition(b"\r\n\r\n")
    status = int(head.split(b"\r\n", 1)[0].split(b" ")[1])
    return status, raw_body


def assert_iso(value) -> None:
    assert isinstance(value, str), f"{value!r} is not an ISO 8601 string"
    datetime.fromisoformat(value)


# --- seeding the queue ----------------------------------------------------------


def make_project(conn, slug=SLUG, *, architecture_enabled=True) -> int:
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo, architecture_enabled,"
        " architecture_path) VALUES (%s, 'tommy', %s, %s,"
        " 'docs/architecture/workspace.dsl') RETURNING id",
        (slug, f"{slug}-repo", architecture_enabled),
    ).fetchone()[0]


def make_task(conn, project_id, *, title="a task") -> int:
    return conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, %s, 'true', 'builder', 'reviewing') RETURNING id",
        (project_id, title),
    ).fetchone()[0]


def make_snapshot(conn, project_id, task_id, *, status="valid",
                  commit=None, created_at=None) -> int:
    """One Architecture Snapshot row, as it is recorded (insert-only).

    The graph is one element and no relationship: this view counts statuses, and
    the graph itself is not its subject.
    """
    return conn.execute(
        "INSERT INTO architecture_snapshots (project_id, task_id, epoch,"
        " commit_sha, dsl_sha256, status, graph, errors, created_at)"
        " VALUES (%s, %s, 1, %s, %s, %s, %s, %s,"
        " COALESCE(%s::timestamptz, now())) RETURNING id",
        (project_id, task_id, commit or "b" * 40, "d" * 64, status,
         json.dumps({"elements": [{"id": 1, "kind": "softwareSystem",
                                   "name": "Demo", "technology": "",
                                   "description": "", "parent": None,
                                   "paths": ["app/**"]}],
                     "relationships": []}),
         "the parser said no", created_at),
    ).fetchone()[0]


# --- the two servers ------------------------------------------------------------


def test_the_route_answers_the_two_servers_in_the_contract_shape(panel, conn):
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), "/api/mcp", cookie)

    assert status == 200, data
    assert set(data) == ANSWER_KEYS
    assert isinstance(data["servers"], list) and len(data["servers"]) == 2
    assert isinstance(data["projects"], list)
    for entry in data["servers"]:
        assert set(entry) == SERVER_KEYS, sorted(entry)
        # The board server is a command on stdio; the sealed service is
        # reached over its own HTTP endpoint.
        assert entry["transport"] in ("stdio", "streamable-http")
        assert entry["tools"] and all(isinstance(t, str) for t in entry["tools"])
    assert by_name(data["servers"])["board"]["transport"] == "stdio"
    assert by_name(data["servers"])["structurizr"]["transport"] == "streamable-http"
    assert {entry["name"] for entry in data["servers"]} == {"board", "structurizr"}
    # Only the sealed service has a seal to describe; the board's is the
    # Planner's own role, which the entry names in ``connects_as`` instead.
    assert by_name(data["servers"])["structurizr"]["seal"]
    assert by_name(data["servers"])["board"]["seal"] == {}
    assert set(by_name(data["servers"])["structurizr"]["seal"]) == SEAL_KEYS


def test_the_board_server_is_described_from_its_own_module(panel):
    """The tools are imported, never restated: a tool added to the board's own
    server appears here the moment it exists, and one removed disappears."""
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), "/api/mcp", cookie)

    assert status == 200, data
    board = by_name(data["servers"])["board"]
    assert board["tools"] == list(board_mcp.TOOL_NAMES)
    assert board["command"] == "python3 -m agentctl.board_mcp"
    assert board["connects_as"] == board_mcp.ACTOR
    # The tools that write are named as such, and every one of them is a tool
    # the board really has: a name invented here would not be.
    assert set(board["writes"]) <= set(board["tools"]), board["writes"]
    assert "create_task" in board["writes"]
    assert "board_status" not in board["writes"]


# --- which board tools write, read off the tools' own code ----------------------

#: A call into another module that is handed the connection, and what it does
#: with it. A tool's own SQL is read directly; a call that crosses a module is
#: named here, so a new one has to be classified before this file passes.
#: ``request`` is the Planner asking the builder for one answer — a capped file
#: read or one Acceptance Probe — through a row only the builder answers: it
#: changes no Task, link, proposal or message, so the tool is a read.
CONNECTION_CALLS = {
    "stages.plan_from_intent": "read",
    "stages.profile_names": "read",
    "worker_registry.registry": "read",
    "codegraph_store.latest": "read",
    "codegraph_store.document": "read",
    "board_messages.since": "read",
    "conflicts.for_paths": "read",
    "conflicts.for_task": "read",
    # The Filing Hints, read with no model before a filing tool writes.
    "planner_hints.for_task": "read",
    # What the owner said or wrote in the session, read before a `change` is
    # filed to check its quotation.
    "owner_words.of_session": "read",
    "status.stalled": "read",
    # Whether a section waits for the project's starter pull request.
    "starter.waiting_for": "read",
    "planner_requests.wait": "read",
    "planner_requests.reads_left": "read",
    "planner_requests.request_read": "request",
    "planner_requests.request_probe": "request",
    "board_messages.append": "write",
    "setting_proposals.propose": "write",
    "decision_proposals.propose": "write",
    "decision_proposals.wait": "read",
}

#: A statement that changes a row: a ``SELECT`` of one of the Queue's own
#: ``tomsquad_*`` functions — the only way the Planner's role may write — or a
#: bare DML verb, which no tool should hold and which counts all the same.
WRITING_SQL = re.compile(
    r"\bSELECT\s+tomsquad_\w+\(|\bINSERT\s+INTO\b|\bUPDATE\s+\w+\s+SET\b"
    r"|\bDELETE\s+FROM\b")


def _tool_layer():
    """``planner_tools``' functions by name, and the sibling modules it imports."""
    tree = ast.parse(inspect.getsource(planner_tools))
    functions = {node.name: node for node in tree.body
                 if isinstance(node, ast.FunctionDef)}
    modules = {alias.asname or alias.name
               for node in tree.body
               if isinstance(node, ast.ImportFrom) and node.level == 1
               for alias in node.names}
    return functions, modules


def _reached(functions: dict, name: str) -> set[str]:
    """Every function of the tool layer ``name`` can reach, itself included."""
    seen: set[str] = set()
    pending = [name]
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        pending.extend(node.id for node in ast.walk(functions[current])
                       if isinstance(node, ast.Name) and node.id in functions)
    return seen


def _what_a_tool_does(tool: str) -> tuple[bool, set[str]]:
    """``(writes SQL, connection calls)`` for one board tool, from its code."""
    functions, modules = _tool_layer()
    writes_sql = False
    calls: set[str] = set()
    for name in _reached(functions, planner_tools.TOOL_FUNCTIONS[tool].__name__):
        for node in ast.walk(functions[name]):
            if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and WRITING_SQL.search(node.value)):
                writes_sql = True
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in modules):
                handed = [arg for arg in node.args] + [kw.value for kw in node.keywords]
                if any(isinstance(arg, ast.Name) and arg.id == "conn"
                       for arg in handed):
                    calls.add(f"{node.func.value.id}.{node.func.attr}")
    return writes_sql, calls


def _writing_tools() -> list[str]:
    """The board tools that write, in the board's own order, read off the code."""
    writing = []
    for tool in planner_tools.TOOL_NAMES:
        writes_sql, calls = _what_a_tool_does(tool)
        unknown = sorted(calls - set(CONNECTION_CALLS))
        assert unknown == [], (
            f"{tool} hands the connection to {unknown}: say in CONNECTION_CALLS"
            f" whether that reads, requests or writes")
        if writes_sql or any(CONNECTION_CALLS[call] == "write" for call in calls):
            writing.append(tool)
    return writing


def test_the_tools_that_write_are_the_ones_whose_code_writes():
    """The list the view draws under "Tools that write" is every board tool
    whose code changes a Task, a Blocking Relation, a proposal or a Board
    Message — no more and no fewer. The answer is read off the tool functions
    themselves, so a tool that starts to write, or a new tool that does, is
    missing from the description for exactly as long as this test is red."""
    writing = _writing_tools()

    # What the code says today, spelled out so a reader need not run it.
    assert writing == ["create_task", "create_plan", "update_parked_task",
                       "withdraw_parked_task", "link_blocking", "unlink_blocking",
                       "propose_skill",
                       "propose_worker", "propose_setting", "propose_decision",
                       "send_message"]
    assert mcp_servers.board()["writes"] == writing
    # The registry names the reads and derives the rest, so a tool nobody has
    # classified is described as one that writes, never as one that cannot.
    assert set(mcp_servers.BOARD_READS) <= set(board_mcp.TOOL_NAMES)
    assert (set(mcp_servers.BOARD_READS) | set(writing)
            == set(board_mcp.TOOL_NAMES))
    assert not set(mcp_servers.BOARD_READS) & set(writing)
    # The two that ask the builder are reads, and the description says how.
    for tool in ("read_file", "probe_acceptance"):
        _, calls = _what_a_tool_does(tool)
        assert {CONNECTION_CALLS[call] for call in calls} == {"request", "read"}
        assert tool in mcp_servers.BOARD_READS
        assert f"`{tool}`" in mcp_servers.BOARD_NOTE


def test_the_description_names_tph_and_claims_no_start_that_does_not_happen():
    """TPH calls the board's tools in-process; nothing starts the stdio server
    for the Planner, and "the harness" names nothing a reader can look up."""
    board = mcp_servers.board()
    assert "TPH" in board["note"]
    assert "in-process" in board["note"]
    assert "started by the harness" not in board["note"]
    view = (ROOT / "planner_panel" / "public" / "view-mcp.js").read_text(
        encoding="utf-8")
    assert "the harness" not in view
    assert "TPH, the Planner’s harness" in view


def test_the_structurizr_server_is_bound_to_the_pinned_facts(panel):
    """The drift binding: the panel's description of the sealed service equals
    the pinned measurement, or this test fails."""
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), "/api/mcp", cookie)

    assert status == 200, data
    structurizr = by_name(data["servers"])["structurizr"]
    assert structurizr["image"] == IMAGE
    assert structurizr["flags"] == list(FLAGS)
    assert structurizr["tools"] == list(TOOLS)
    assert not [t for t in structurizr["tools"] if t.startswith("server")]
    # TPH reaches the service over its own HTTP endpoint;
    # the stdio relay the old harness needed is deleted.
    assert structurizr["transport"] == "streamable-http"
    assert structurizr["command"] == mcp_servers.STRUCTURIZR_CLIENT
    # The endpoint is the deployment value, and the module under test is the one
    # place it may live: the registry calls config.architecture_url().
    assert structurizr["endpoint"] == config.architecture_url()
    assert "/mcp" in structurizr["endpoint"]


def test_the_pre_screen_constants_are_the_client_s_own(panel):
    """The limits and the refused directives are imported from the module that
    enforces them, so the surface cannot promise a bound the pre-screen does not
    hold."""
    from agentctl import architecture

    cookie = _login(_port(panel))
    status, data = _get(_port(panel), "/api/mcp", cookie)
    assert status == 200, data

    structurizr = by_name(data["servers"])["structurizr"]
    assert structurizr["refused_directives"] == list(architecture.REFUSED_DIRECTIVES)
    assert structurizr["limits"]["dsl_bytes"] == architecture.DSL_LIMIT
    assert structurizr["limits"]["depth"] == architecture.MAX_DEPTH
    assert structurizr["limits"]["timeout_s"] == architecture.TIMEOUT


def test_the_seal_the_answer_states_is_the_seal_the_compose_file_declares(panel):
    """The surface's own words about the seal are checked against the file, so a
    hardening flag that changed in the deployment would fail here rather than be
    described wrongly on a panel."""
    compose = load_compose()
    spec = compose["services"]["structurizr"]
    network = compose["networks"]["tomsquad-arch"]

    cookie = _login(_port(panel))
    status, data = _get(_port(panel), "/api/mcp", cookie)
    assert status == 200, data

    seal = by_name(data["servers"])["structurizr"]["seal"]
    assert seal["network"] == "tomsquad-arch"
    assert seal["internal"] is network["internal"] is True
    assert seal["published_ports"] is ("ports" in spec)
    assert seal["volumes"] is ("volumes" in spec)
    assert seal["credentials"] is False
    for name, value in (spec.get("environment") or {}).items():
        assert not CREDENTIAL.search(name), name
        assert not CREDENTIAL.search(str(value)), (name, value)
    assert seal["read_only"] is spec["read_only"] is True
    joiners = [name for name, entry in compose["services"].items()
               if "tomsquad-arch" in (entry.get("networks") or [])]
    # tph joins tomsquad-arch too, for its own Structurizr tools.
    assert seal["reachable_by"] == ["builder", "tph"]
    assert set(joiners) == {"builder", "tph", "structurizr"}
    assert spec["networks"] == ["tomsquad-arch"]


# --- the projects half ----------------------------------------------------------


def test_the_projects_half_counts_the_snapshots_the_builder_recorded(panel, conn):
    """``unavailable`` is the fact that matters: it is how the system says the
    service could not be reached at that claim."""
    project_id = make_project(conn, SLUG)
    task_id = make_task(conn, project_id)
    make_snapshot(conn, project_id, task_id, status="valid")
    make_snapshot(conn, project_id, task_id, status="valid")
    make_snapshot(conn, project_id, task_id, status="unavailable")
    make_snapshot(conn, project_id, task_id, status="refused")
    off = make_project(conn, "not-opted-in", architecture_enabled=False)
    make_snapshot(conn, off, make_task(conn, off), status="valid")
    empty = make_project(conn, "opted-in-but-empty")
    make_task(conn, empty)
    conn.commit()

    cookie = _login(_port(panel))
    status, data = _get(_port(panel), "/api/mcp", cookie)

    assert status == 200, data
    projects = {entry["slug"]: entry for entry in data["projects"]}
    assert set(projects) == {SLUG, "opted-in-but-empty"}, "only opted-in projects"
    for entry in projects.values():
        assert set(entry) == PROJECT_KEYS, sorted(entry)

    ours = projects[SLUG]
    assert ours["enabled"] is True
    assert ours["snapshots"] == {"total": 4, "by_status": {
        "refused": 1, "unavailable": 1, "valid": 2}}
    assert ours["latest"]["status"] == "refused"
    assert ours["latest"]["commit"] == "b" * 40
    assert_iso(ours["latest"]["created_at"])

    # An opted-in project the builder has never snapshotted reads as zero, not
    # as an absent key: a missing model and an empty one are different facts.
    assert projects["opted-in-but-empty"]["snapshots"] == {"total": 0, "by_status": {}}
    assert projects["opted-in-but-empty"]["latest"] is None


def test_an_opted_in_project_with_one_snapshot_names_it_as_the_latest(panel, conn):
    project_id = make_project(conn, SLUG)
    make_snapshot(conn, project_id, make_task(conn, project_id),
                  status="valid", commit="e" * 40)
    conn.commit()

    cookie = _login(_port(panel))
    status, data = _get(_port(panel), "/api/mcp", cookie)

    assert status == 200, data
    entry = {e["slug"]: e for e in data["projects"]}[SLUG]
    assert entry["snapshots"] == {"total": 1, "by_status": {"valid": 1}}
    assert entry["latest"]["status"] == "valid"
    assert entry["latest"]["commit"] == "e" * 40
    assert entry["latest"]["elements"] == 1
    assert entry["latest"]["relationships"] == 0


def test_the_route_needs_a_session(panel, conn):
    project_id = make_project(conn, SLUG)
    make_snapshot(conn, project_id, make_task(conn, project_id))
    conn.commit()

    status, data = _request(_port(panel), "GET", "/api/mcp")

    assert status == 401, data
    assert data == {"error": "authentication required"}


def test_an_empty_deployment_answers_the_servers_and_no_projects(panel):
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), "/api/mcp", cookie)

    assert status == 200, data
    assert data["projects"] == []
    assert len(data["servers"]) == 2


# --- no probe, and nothing written ----------------------------------------------


def test_the_route_makes_no_outbound_request(panel, conn, monkeypatch):
    """The sealed service is not the panel's to reach:
    with urllib and http.client unable to open
    anything, the route still answers."""
    import urllib.request

    project_id = make_project(conn, SLUG)
    make_snapshot(conn, project_id, make_task(conn, project_id),
                  status="unavailable")
    conn.commit()
    port = _port(panel)
    cookie = _login(port)

    def refuse(*args, **kwargs):
        raise AssertionError("the MCP route made an outbound request")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(http.client, "HTTPConnection", refuse)
    monkeypatch.setattr(http.client, "HTTPSConnection", refuse)

    status, body = _raw(port, "/api/mcp", cookie)
    assert status == 200, body
    answer = json.loads(body)
    assert by_name(answer["servers"])["structurizr"]["endpoint"] == \
        mcp_servers.structurizr()["endpoint"]
    assert answer["projects"][0]["snapshots"]["by_status"] == {"unavailable": 1}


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


class _Deps:
    def __init__(self, connection):
        self._connection = connection

    @contextmanager
    def db(self):
        yield self._connection


def test_the_panel_role_reads_and_writes_nothing(conn):
    project_id = make_project(conn, SLUG)
    make_snapshot(conn, project_id, make_task(conn, project_id))
    conn.commit()
    conn.execute("SET ROLE tomsquad_panel")
    wrapped = _ReadsOnly(conn)

    handler = mcp_routes._mcp_handler(_Deps(wrapped))
    response = handler(app.Request(method="GET", path="/api/mcp"))

    body = json.loads(response.body)
    assert response.status == 200, body
    assert wrapped.statements, "the route read nothing at all"
    assert any("architecture_snapshots" in sql for sql in wrapped.statements)
    assert any("projects" in sql for sql in wrapped.statements)
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM architecture_snapshots").fetchone()[0] == 1


# --- what the panel records about the read --------------------------------------


def test_the_read_emits_panel_mcp(panel, conn, fresh_db):
    project_id = make_project(conn, SLUG)
    make_snapshot(conn, project_id, make_task(conn, project_id))
    conn.commit()
    debuglog.configure_db(fresh_db)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), "/api/mcp", cookie)

    assert status == 200, data
    assert debuglog.flush(timeout=5.0) is True
    conn.rollback()
    row = conn.execute(
        "SELECT payload FROM events WHERE component = 'panel'"
        " AND kind = 'panel.mcp' ORDER BY id DESC LIMIT 1").fetchone()
    assert row is not None, "the route emitted no event"
    payload = row[0]
    assert payload["servers"] == 2 and payload["projects"] == 1
