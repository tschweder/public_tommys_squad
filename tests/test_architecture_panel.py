"""tests/test_architecture_panel.py — the panel's Architecture section.

The human sees, per opted-in project, the latest Architecture Snapshot the
Scheduler recorded: its status, its commit, its age, its errors, its element and
relationship counts, and a Mermaid rendering of the model as text the human can
paste elsewhere.

The same answer carries one more key — ``diagram``, the panel's own layout of
that graph, drawn by the Docs view — and the key set below is
therefore nine keys, not eight. Its own layout is proved in
``tests/test_architecture_diagram.py``; here it is only asserted to be the
panel's answer over the row this route read, and to be null wherever the Mermaid
is null.

The route is ``GET /api/projects/<slug>/architecture`` and it reads the
``architecture_snapshots`` row the Scheduler records — the *Panel views* contract's
shape. **The panel renders the Mermaid itself, from the snapshot's own
normalised graph** (:func:`agentctl.architecture.Graph.from_json`): the sealed
``structurizr`` service is reachable only from ``builder`` and ``tph`` over the
internal ``tomsquad-arch`` network, the snapshot stores no
DSL text, and this module therefore makes no outbound request at all. A status that
is not ``valid`` gives ``mermaid`` null and a plain note, never a 500.

A project that has not opted in answers ``enabled`` false and nulls. The panel's
role only selects: the route writes no row and no file, and the browser's Docs
view renders the answer as text, never as HTML (``ui.js``).

The panel runs in a thread over a migrated throwaway database, exactly as
``tests/test_docs_panel.py`` starts it.
"""

from __future__ import annotations

import http.client
import json
import socket
import sys
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import architecture, config, debuglog  # noqa: E402
from planner_panel import app, server  # noqa: E402
from planner_panel.routes import docs as docs_routes  # noqa: E402
from _support import _port, _reset_sink, start_server  # noqa: E402,F401

PASSWORD = "panel-pass-123"
SLUG = "archproj"
WORKSPACE = "docs/architecture/workspace.dsl"

# The nine keys of the answer, exactly (the *Panel views* contract).
ANSWER_KEYS = {"enabled", "status", "commit", "created_at", "errors", "elements",
               "relationships", "mermaid", "diagram"}

STATUSES = ("valid", "invalid", "refused", "absent", "unavailable")

COMMIT = "b" * 40

# One small normalised graph, the shape ``normalise()`` records: a person, a
# system and a container with a parent, and the two relationships between them.
GRAPH = {
    "elements": [
        {"id": 1, "kind": "person", "name": "User", "technology": "",
         "description": "A user", "parent": None, "paths": []},
        {"id": 2, "kind": "softwareSystem", "name": "Demo System",
         "technology": "", "description": "The system", "parent": None,
         "paths": ["app/**"]},
        {"id": 3, "kind": "container", "name": "Web", "technology": "Python",
         "description": "The web app", "parent": 2, "paths": ["app/web/**"]},
    ],
    "relationships": [
        {"source": 1, "destination": 2, "description": "Uses",
         "technology": "HTTPS"},
        {"source": 3, "destination": 2, "description": "part of",
         "technology": ""},
    ],
}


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
    """One GET over a raw socket: the no-outbound-request test patches
    ``http.client``, so its own request cannot travel through it."""
    lines = [f"GET {path} HTTP/1.1", f"Host: 127.0.0.1:{port}",
             f"Cookie: {cookie}", "Connection: close"]
    request = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(request)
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


def make_project(conn, slug=SLUG, *, architecture_enabled=False,
                 path=WORKSPACE) -> int:
    """One project, opted into the Architecture Model or not."""
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo, architecture_enabled,"
        " architecture_path) VALUES (%s, 'tommy', %s, %s, %s) RETURNING id",
        (slug, f"{slug}-repo", architecture_enabled, path),
    ).fetchone()[0]


def make_task(conn, project_id, *, title="a task") -> int:
    return conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, %s, 'true', 'builder', 'reviewing') RETURNING id",
        (project_id, title),
    ).fetchone()[0]


def make_snapshot(conn, project_id, task_id, *, status="valid", graph=GRAPH,
                  errors=None, commit=COMMIT, created_at=None) -> int:
    """One Architecture Snapshot row, as it is recorded (insert-only)."""
    return conn.execute(
        "INSERT INTO architecture_snapshots (project_id, task_id, epoch,"
        " commit_sha, dsl_sha256, status, graph, errors, created_at)"
        " VALUES (%s, %s, 1, %s, %s, %s, %s, %s,"
        " COALESCE(%s::timestamptz, now())) RETURNING id",
        (project_id, task_id, commit, "d" * 64, status,
         Jsonb(graph) if graph is not None else None, errors, created_at),
    ).fetchone()[0]


def seed(conn, *, architecture_enabled=True, status="valid", graph=GRAPH,
         errors=None) -> dict:
    project_id = make_project(conn, SLUG, architecture_enabled=architecture_enabled)
    task_id = make_task(conn, project_id)
    snapshot_id = make_snapshot(conn, project_id, task_id, status=status,
                                graph=graph, errors=errors)
    conn.commit()
    return {"project": project_id, "task": task_id, "snapshot": snapshot_id}


# --- the route ------------------------------------------------------------------


def test_the_route_answers_the_latest_snapshot_in_the_contract_shape(panel, conn):
    # An older refused snapshot of the same project, and a snapshot of another
    # project: the route answers the newest row of *this* project.
    project_id = make_project(conn, SLUG, architecture_enabled=True)
    task_id = make_task(conn, project_id)
    make_snapshot(conn, project_id, task_id, status="invalid",
                  graph=None, errors="the parser said no", commit="a" * 40)
    make_snapshot(conn, project_id, task_id, status="valid",
                  graph=GRAPH, commit=COMMIT)
    other = make_project(conn, "otherproj", architecture_enabled=True)
    other_task = make_task(conn, other)
    make_snapshot(conn, other, other_task, commit="c" * 40)
    conn.commit()
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), f"/api/projects/{SLUG}/architecture", cookie)

    assert status == 200, data
    assert set(data) == ANSWER_KEYS
    assert data["enabled"] is True
    assert data["status"] == "valid"
    assert data["commit"] == COMMIT
    assert data["errors"] is None
    assert_iso(data["created_at"])
    assert data["elements"] == len(GRAPH["elements"]) == 3
    assert data["relationships"] == len(GRAPH["relationships"]) == 2
    # The Mermaid is the panel's own, over the graph the row stored.
    assert data["mermaid"] == docs_routes.mermaid(
        architecture.Graph.from_json(GRAPH))
    assert data["mermaid"].splitlines()[0] == "flowchart LR"
    assert "Demo System" in data["mermaid"]
    assert "-->|" in data["mermaid"]


def test_the_mermaid_is_rendered_from_the_stored_graph_with_no_service(
        panel, conn):
    """The pure function, and the route's own answer through it.

    No network is involved — the graph comes from the ``graph`` column the snapshot
    recorded — so the same graph always renders the same text.
    """
    graph = architecture.Graph.from_json(GRAPH)
    text = docs_routes.mermaid(graph)

    assert docs_routes.mermaid(graph) == text  # deterministic
    assert text.splitlines()[0] == "flowchart LR"
    for element in graph.elements:
        assert element.name in text, element
    assert '-->|"Uses (HTTPS)"|' in text
    # A relationship with no description still draws its arrow.
    assert text.count("-->") == len(graph.relationships) == 2
    # An empty model is still Mermaid text, never an empty string.
    assert docs_routes.mermaid(architecture.Graph.from_json(
        {"elements": [], "relationships": []})) == "flowchart LR"

    ids = seed(conn)
    cookie = _login(_port(panel))
    status, data = _get(_port(panel), f"/api/projects/{SLUG}/architecture", cookie)
    assert status == 200, data
    assert data["mermaid"] == text
    assert ids["snapshot"]


def test_the_diagram_is_the_panels_own_layout_of_the_stored_graph(panel, conn):
    """The same row, the same graph, drawn by the panel itself."""
    seed(conn)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), f"/api/projects/{SLUG}/architecture", cookie)

    assert status == 200, data
    assert data["diagram"] == docs_routes.diagram(
        architecture.Graph.from_json(GRAPH))
    assert [node["id"] for node in data["diagram"]["nodes"]] == ["1", "2", "3"]
    assert [edge["number"] for edge in data["diagram"]["edges"]] == [1, 2]
    assert data["diagram"]["edges"][0]["path"].startswith("M ")


def test_a_status_that_is_not_valid_gives_no_diagram(panel, conn):
    """Wherever the Mermaid is null the picture is too — it is the same rule."""
    seed(conn, status="invalid", graph=GRAPH, errors="the parser said no")
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), f"/api/projects/{SLUG}/architecture", cookie)

    assert status == 200, data
    assert data["mermaid"] is None and data["diagram"] is None


def test_a_valid_graph_with_no_element_gives_no_diagram(panel, conn):
    """A model with nothing to draw is not an empty canvas."""
    seed(conn, graph={"elements": [], "relationships": []})
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), f"/api/projects/{SLUG}/architecture", cookie)

    assert status == 200, data
    assert data["status"] == "valid"
    assert data["mermaid"] == "flowchart LR"
    assert data["diagram"] is None
    assert data["elements"] == 0


def test_a_project_not_opted_in_answers_enabled_false_and_nulls(panel, conn):
    """Even with a snapshot a previous opt-in left behind."""
    seed(conn, architecture_enabled=False)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), f"/api/projects/{SLUG}/architecture", cookie)

    assert status == 200, data
    assert set(data) == ANSWER_KEYS
    assert data["enabled"] is False
    for key in ANSWER_KEYS - {"enabled"}:
        assert data[key] is None, key


def test_an_opted_in_project_with_no_snapshot_answers_nulls(panel, conn):
    project_id = make_project(conn, SLUG, architecture_enabled=True)
    make_task(conn, project_id)
    conn.commit()
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), f"/api/projects/{SLUG}/architecture", cookie)

    assert status == 200, data
    assert data["enabled"] is True
    for key in ANSWER_KEYS - {"enabled"}:
        assert data[key] is None, key


@pytest.mark.parametrize("status_name", ["invalid", "refused", "absent",
                                         "unavailable"])
def test_a_status_that_is_not_valid_gives_mermaid_null_and_no_500(
        panel, conn, status_name):
    graph = GRAPH if status_name != "absent" else None
    errors = None if status_name == "absent" else "the parser said no"
    seed(conn, status=status_name, graph=graph, errors=errors)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), f"/api/projects/{SLUG}/architecture", cookie)

    assert status == 200, data
    assert set(data) == ANSWER_KEYS
    assert data["status"] == status_name
    assert data["errors"] == errors
    assert data["mermaid"] is None
    if graph is None:
        assert data["elements"] is None and data["relationships"] is None
    else:
        assert data["elements"] == 3 and data["relationships"] == 2


def test_the_route_needs_a_session_and_a_known_project(panel, conn):
    seed(conn)
    port = _port(panel)

    status, data = _request(port, "GET", f"/api/projects/{SLUG}/architecture")
    assert status == 401, data
    assert data == {"error": "authentication required"}

    cookie = _login(port)
    status, data = _get(port, "/api/projects/nope/architecture", cookie)
    assert status == 404, data
    assert data["ok"] is False and "nope" in data["error"]


def test_the_route_makes_no_outbound_request(panel, conn, monkeypatch):
    """The sealed ``structurizr`` service is not the panel's to reach:
    with urllib and http.client unable to open anything,
    the route still answers the snapshot's own graph."""
    seed(conn)
    port = _port(panel)
    cookie = _login(port)

    def refuse(*args, **kwargs):
        raise AssertionError("the architecture route made an outbound request")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(http.client, "HTTPConnection", refuse)
    monkeypatch.setattr(http.client, "HTTPSConnection", refuse)

    status, body = _raw(port, f"/api/projects/{SLUG}/architecture", cookie)
    assert status == 200, body
    answer = json.loads(body)
    assert answer["status"] == "valid"
    assert answer["mermaid"].splitlines()[0] == "flowchart LR"


# --- the panel's role, and what the route leaves behind --------------------------


class _ReadsOnly:
    """A connection that records every statement and refuses to run a write.

    The route reads two tables and writes nothing; this makes "writes nothing"
    an assertion rather than a hope, and the connection it wraps is the
    ``tomsquad_panel`` role, which the database grants SELECT alone (see
    ``test_the_panel_and_the_planner_may_only_select``).
    """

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


def test_the_panel_role_reads_the_snapshot_and_writes_nothing(conn):
    ids = seed(conn)
    conn.commit()
    conn.execute("SET ROLE tomsquad_panel")
    wrapped = _ReadsOnly(conn)

    handler = docs_routes._architecture_handler(_Deps(wrapped))
    request = app.Request(method="GET",
                          path=f"/api/projects/{SLUG}/architecture",
                          params={"slug": SLUG})
    response = handler(request)

    body = json.loads(response.body)
    assert response.status == 200, body
    assert body["status"] == "valid"
    assert wrapped.statements, "the route read nothing at all"
    assert any("architecture_snapshots" in sql for sql in wrapped.statements)
    assert any("projects" in sql for sql in wrapped.statements)
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM architecture_snapshots").fetchone()[0] == 1


# --- what the panel records about the read --------------------------------------


def test_the_read_emits_panel_architecture(panel, conn, fresh_db):
    project_id = seed(conn)["project"]
    debuglog.configure_db(fresh_db)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), f"/api/projects/{SLUG}/architecture", cookie)

    assert status == 200, data
    assert debuglog.flush(timeout=5.0) is True
    conn.rollback()
    row = conn.execute(
        "SELECT project_id, payload FROM events WHERE component = 'panel'"
        " AND kind = 'panel.architecture' ORDER BY id DESC LIMIT 1").fetchone()
    assert row is not None, "the route emitted no event"
    project, payload = row
    assert project == project_id
    assert payload["enabled"] is True and payload["status"] == "valid"
