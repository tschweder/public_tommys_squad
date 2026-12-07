"""tests/test_codegraph_panel.py — the panel's code-graph section.

The panel shows a project's latest
Code-Graph Snapshot beside its architecture model, **each labelled** — the
architecture model is written by the human, the code graph is computed — both
read from the Queue, with no service call, no library and no API data rendered as
HTML (the architecture diagram's rules).

The route is ``GET /api/projects/<slug>/codegraph`` and it answers exactly
``{enabled, status, commit, created_at, errors, elements, relationships}`` from
the latest ``code_graph_snapshots`` row the Scheduler records: **the snapshot's own facts
and nothing computed on the fly** — the counts are the row's ``summary``, the
document's bytes are never read, and nothing is extracted, walked or drawn here.
A project with no row answers nulls; an unknown slug is the route's own 404.

The answer has an eighth key, ``diagram`` — the panel's own layout of the snapshot's
stored graph, pinned in ``tests/test_codegraph_diagram.py``. It is the one thing
the route reads the document for, and only for a ``valid`` row: the seven facts
above are still the row's own, and still nothing is extracted or walked here.

What is pinned here:

1. the route's shape for a ``valid`` snapshot, for ``absent``, for a refusal with
   its reason, for a project with no row, and the 401 and 404;
2. the route opens no socket and extracts nothing, its seven facts are the row's
   own, and the document is read once, for the picture of a ``valid`` row;
3. the panel's role only selects, and the read leaves no row behind;
4. the journey has a step for the route, and ``SURFACES`` is still the set of
   view files;
5. the view fetches the route and labels both models (a source assertion, as
   ``scripts/check_frontend_routes.py`` makes), and that checker still passes.

The panel runs in a thread over a migrated throwaway database, exactly as
``tests/test_architecture_panel.py`` starts it.
"""

from __future__ import annotations

import gzip
import http.client
import json
import re
import socket
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import codegraph, codegraph_store, config, debuglog  # noqa: E402
from planner_panel import app, journey, server  # noqa: E402
from planner_panel.routes import docs as docs_routes  # noqa: E402
from _support import _port, _reset_sink, start_server  # noqa: E402,F401

PASSWORD = "panel-pass-123"
SLUG = "graphproj"
COMMIT = "b" * 40
ROUTE = f"/api/projects/{SLUG}/codegraph"
PUBLIC = ROOT / "planner_panel" / "public"

#: The seven fact keys (the *Panel views* contract), which are what the
#: journey's step compares, and the answer's keys exactly: those and
#: ``diagram``.
FACT_KEYS = {"enabled", "status", "commit", "created_at", "errors", "elements",
             "relationships"}
ANSWER_KEYS = FACT_KEYS | {"diagram"}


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


def _request(port, method, path, *, cookie=None):
    headers = {"Cookie": cookie} if cookie else {}
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, path, headers=headers)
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


# --- seeding the queue: a real tree, recorded as a claim records it -------------


def write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def a_tree(root: Path) -> Path:
    tree = root / "export"
    write(tree, "app/__init__.py", "")
    write(tree, "app/core.py", "def compute(value):\n    return value * 2\n")
    write(tree, "app/api.py",
          "from app.core import compute\n\n\n"
          "def handle(request):\n    return compute(request)\n")
    return tree


def an_empty_tree(root: Path) -> Path:
    tree = root / "empty"
    write(tree, "README.md", "nothing a parser reads\n")
    return tree


def make_project(conn, slug=SLUG) -> tuple:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, 'a task', 'true', 'builder', 'reviewing') RETURNING id",
        (project_id,)).fetchone()[0]
    conn.commit()
    return project_id, task_id


def record(conn, project_id, task_id, tree, *, epoch=1, commit=COMMIT) -> int:
    return codegraph_store.record(conn, project=project_id, task=task_id,
                                  epoch=epoch, commit=commit, tree=str(tree))


def seed(conn, tree) -> dict:
    project_id, task_id = make_project(conn)
    snapshot_id = record(conn, project_id, task_id, tree)
    return {"project": project_id, "task": task_id, "snapshot": snapshot_id}


# --- 1. the route's shape -------------------------------------------------------


def test_a_valid_snapshot_answers_the_contract_shape(panel, conn, tmp_path):
    # An older row of the same project and a row of another project: the route
    # answers the newest row of *this* project.
    project_id, task_id = make_project(conn)
    record(conn, project_id, task_id, an_empty_tree(tmp_path), epoch=1,
           commit="a" * 40)
    record(conn, project_id, task_id, a_tree(tmp_path), epoch=2)
    other, other_task = make_project(conn, "otherproj")
    record(conn, other, other_task, an_empty_tree(tmp_path / "o"), commit="c" * 40)
    summary = codegraph_store.latest(conn, project_id)["summary"]
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), ROUTE, cookie)

    assert status == 200, data
    assert set(data) == ANSWER_KEYS
    assert data["enabled"] is True
    assert data["status"] == "valid"
    assert data["commit"] == COMMIT
    assert data["errors"] is None
    assert_iso(data["created_at"])
    # The counts are the row's own summary — the snapshot's facts.
    assert data["elements"] == summary["elements"] > 0
    assert data["relationships"] == summary["relationships"] > 0


def test_an_absent_snapshot_answers_its_status_and_zero_counts(panel, conn, tmp_path):
    seed(conn, an_empty_tree(tmp_path))
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), ROUTE, cookie)

    assert status == 200, data
    assert set(data) == ANSWER_KEYS
    assert data["enabled"] is True
    assert data["status"] == "absent"
    assert data["commit"] == COMMIT
    assert data["errors"] is None
    assert_iso(data["created_at"])
    assert data["elements"] == 0 and data["relationships"] == 0


def test_a_refused_snapshot_answers_its_reason_and_no_500(panel, conn, tmp_path):
    tree = a_tree(tmp_path)
    (tree / "escape").symlink_to("/etc/passwd")
    seed(conn, tree)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), ROUTE, cookie)

    assert status == 200, data
    assert set(data) == ANSWER_KEYS
    assert data["status"] == "refused"
    assert "escape" in data["errors"]
    assert data["elements"] == 0 and data["relationships"] == 0


def test_a_project_with_no_row_answers_nulls(panel, conn):
    make_project(conn)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), ROUTE, cookie)

    assert status == 200, data
    assert set(data) == ANSWER_KEYS
    # The code graph is not opt-in: there is no switch to be off.
    assert data["enabled"] is True
    assert all(data[key] is None for key in ANSWER_KEYS - {"enabled"}), data


def test_the_route_needs_a_session_and_a_known_project(panel, conn, tmp_path):
    seed(conn, a_tree(tmp_path))
    port = _port(panel)

    status, data = _request(port, "GET", ROUTE)
    assert status == 401, data
    assert data == {"error": "authentication required"}

    cookie = _login(port)
    status, data = _get(port, "/api/projects/nope/codegraph", cookie)
    assert status == 404, data
    # The route's own 404, not the router's: it carries "ok".
    assert data["ok"] is False and "nope" in data["error"]


def test_the_route_does_not_write(panel, conn, tmp_path):
    """No route that writes: the path answers GET and nothing else."""
    seed(conn, a_tree(tmp_path))
    port = _port(panel)
    cookie = _login(port)

    for method in ("POST", "PUT", "DELETE"):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            connection.request(method, ROUTE, body=b"{}",
                               headers={"Cookie": cookie,
                                        "Content-Type": "application/json",
                                        "X-Requested-With": "tomsquad"})
            assert connection.getresponse().status in (404, 405), method
        finally:
            connection.close()


# --- 2. no socket, no decompression, nothing computed on the fly ----------------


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
        return self.inner.commit()

    def rollback(self):
        return self.inner.rollback()


class _Deps:
    def __init__(self, connection):
        self._connection = connection

    @contextmanager
    def db(self):
        yield self._connection


def _handle(connection, slug=SLUG):
    handler = docs_routes._codegraph_handler(_Deps(connection))
    return handler(app.Request(method="GET",
                               path=f"/api/projects/{slug}/codegraph",
                               params={"slug": slug}))


def test_the_route_opens_no_socket(conn, tmp_path, monkeypatch):
    """No service call: ``socket`` is patched and never called."""
    seed(conn, a_tree(tmp_path))
    opened: list = []

    def refuse(*args, **_kwargs):
        opened.append(args)
        raise AssertionError("the codegraph route opened a socket")

    # Undone before the test ends: the fixtures' own teardown opens the
    # throwaway database again, and that is not the route's doing.
    with monkeypatch.context() as patch:
        patch.setattr(socket, "socket", refuse)
        patch.setattr(socket, "create_connection", refuse)
        patch.setattr(socket, "getaddrinfo", refuse)
        patch.setattr(http.client, "HTTPConnection", refuse)
        patch.setattr(http.client, "HTTPSConnection", refuse)

        response = _handle(conn)

    body = json.loads(response.body)
    assert response.status == 200, body
    assert body["status"] == "valid"
    assert opened == []


def test_the_route_computes_nothing_on_the_fly(conn, tmp_path, monkeypatch):
    """No extraction or walk runs in the panel, and the facts are the row's own.

    The stored document is read once, through the store's one read of the
    bytes, for the picture of a ``valid`` row — and for nothing else.
    """
    seeded = seed(conn, a_tree(tmp_path))
    summary = codegraph_store.latest(conn, seeded["project"])["summary"]
    read: list = []
    stored = codegraph_store.document

    def explode(*_args, **_kwargs):
        raise AssertionError("the codegraph route computed something on the fly")

    def reading(connection, snapshot_id):
        read.append(snapshot_id)
        return stored(connection, snapshot_id)

    monkeypatch.setattr(codegraph_store, "document", reading)
    monkeypatch.setattr(codegraph, "extract", explode)
    monkeypatch.setattr(codegraph, "prescreen", explode)
    monkeypatch.setattr(codegraph, "neighbourhood", explode)
    wrapped = _ReadsOnly(conn)

    response = _handle(wrapped)

    body = json.loads(response.body)
    assert response.status == 200, body
    assert body["status"] == "valid"
    assert body["elements"] == summary["elements"] > 0
    assert body["relationships"] == summary["relationships"]
    assert read == [seeded["snapshot"]]
    # One statement selects the `document` column itself: that read.
    selecting = [sql for sql in wrapped.statements
                 if re.search(r"\bdocument\b(?!_)", sql)]
    assert len(selecting) == 1, wrapped.statements


def test_a_row_that_is_not_valid_has_its_bytes_left_alone(conn, tmp_path,
                                                          monkeypatch):
    """Every status but ``valid``: the bytes are never read or decompressed."""
    seed(conn, an_empty_tree(tmp_path))

    def explode(*_args, **_kwargs):
        raise AssertionError("the codegraph route read a document it has not got")

    monkeypatch.setattr(codegraph_store, "document", explode)
    monkeypatch.setattr(gzip, "decompress", explode)
    wrapped = _ReadsOnly(conn)

    response = _handle(wrapped)

    body = json.loads(response.body)
    assert response.status == 200, body
    assert body["status"] == "absent" and body["diagram"] is None
    for sql in wrapped.statements:
        assert not re.search(r"\bdocument\b(?!_)", sql), sql


# --- 3. the panel's role, and what the route leaves behind ----------------------


def test_the_panel_role_reads_the_snapshot_and_writes_nothing(conn, tmp_path):
    seed(conn, a_tree(tmp_path))
    conn.execute("SET ROLE tomsquad_panel")
    wrapped = _ReadsOnly(conn)

    response = _handle(wrapped)

    body = json.loads(response.body)
    assert response.status == 200, body
    assert body["status"] == "valid"
    assert wrapped.statements, "the route read nothing at all"
    assert any("code_graph_snapshots" in sql for sql in wrapped.statements)
    assert any("projects" in sql for sql in wrapped.statements)
    conn.rollback()
    conn.execute("RESET ROLE")
    assert conn.execute(
        "SELECT count(*) FROM code_graph_snapshots").fetchone()[0] == 1


def test_an_unknown_slug_is_the_routes_own_404_at_the_handler(conn):
    response = _handle(conn, "nope")
    body = json.loads(response.body)
    assert response.status == 404
    assert body["ok"] is False and "nope" in body["error"]


def test_the_read_emits_panel_codegraph(panel, conn, fresh_db, tmp_path):
    project_id = seed(conn, a_tree(tmp_path))["project"]
    debuglog.configure_db(fresh_db)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), ROUTE, cookie)

    assert status == 200, data
    assert debuglog.flush(timeout=5.0) is True
    conn.rollback()
    row = conn.execute(
        "SELECT project_id, payload FROM events WHERE component = 'panel'"
        " AND kind = 'panel.codegraph' ORDER BY id DESC LIMIT 1").fetchone()
    assert row is not None, "the route emitted no event"
    project, payload = row
    assert project == project_id
    assert payload["status"] == "valid"
    assert payload["elements"] == data["elements"]


# --- 4. the journey -------------------------------------------------------------


def test_the_journey_has_a_step_for_the_route():
    steps = [step for step in journey.STEPS
             if step.path == "/api/projects/<project>/codegraph"]

    assert len(steps) == 1, [step.name for step in steps]
    step = steps[0]
    assert step.method == "GET"
    assert step.writes is False
    # The step compares the answer with the contract's seven keys.
    answer = {key: None for key in ANSWER_KEYS}
    assert step.expect(answer) is None
    for key in sorted(FACT_KEYS):
        short = {name: None for name in ANSWER_KEYS if name != key}
        assert step.expect(short), f"the step does not notice a missing {key!r}"


def test_the_step_sits_in_the_docs_surface_beside_the_architecture_one():
    paths = [step.path for step in journey.STEPS]
    architecture = paths.index("/api/projects/<project>/architecture")
    assert paths[architecture + 1] == "/api/projects/<project>/codegraph"


def test_surfaces_still_equals_the_set_of_view_files():
    """The section is drawn in the Docs view: the code graph adds no view."""
    registered = set()
    for path in sorted(PUBLIC.glob("view-*.js")):
        text = path.read_text(encoding="utf-8")
        name = re.search(r"^\s*name:\s*'([\w-]+)',\s*$", text, re.MULTILINE)
        group = re.search(r"^\s*group:\s*'(\w+)',\s*$", text, re.MULTILINE)
        order = re.search(r"^\s*order:\s*(\d+),\s*$", text, re.MULTILINE)
        if name and group and order:
            registered.add(name.group(1))

    assert set(journey.SURFACES) == registered
    assert len(journey.SURFACES) == len(set(journey.SURFACES))


# --- 5. the view (source assertions, as check_frontend_routes.py makes them) ----


def test_the_api_client_has_the_fetch():
    api = (PUBLIC / "api.js").read_text(encoding="utf-8")

    assert "/api/projects/${enc(slug)}/codegraph" in api
    assert re.search(r"codegraph:\s*\(slug\)\s*=>\s*call\('GET',", api)
    # The frontend's route table lists the route.
    assert re.search(r"^\s*/\S*\\/codegraph\$/,$", api, re.M)


def test_the_view_fetches_the_route():
    view = (PUBLIC / "view-docs.js").read_text(encoding="utf-8")

    assert "TS.api.codegraph(" in view
    assert "codeGraphSection(" in view


def test_the_view_labels_both_models():
    """One surface, and it says which model is which."""
    view = (PUBLIC / "view-docs.js").read_text(encoding="utf-8")

    assert "written by the human" in view
    assert "computed" in view
    assert "Code graph" in view
    # The architecture section keeps its place and gains its label.
    section = view[view.index("    architectureSection(slug) {"):
                   view.index("    architectureSnapshot(a) {")]
    assert "written by the human" in section
    graph = view[view.index("    codeGraphSection(slug) {"):]
    graph = graph[:graph.index("\n    },\n")]
    assert "computed" in graph


def test_the_view_renders_api_data_as_text_never_as_html():
    view = (PUBLIC / "view-docs.js").read_text(encoding="utf-8")

    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML",
                      "document.write"):
        assert forbidden not in view, forbidden


def test_the_frontend_and_the_router_still_agree():
    """The route has a caller: ``check_frontend_routes.py`` passes."""
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_frontend_routes.py")],
        capture_output=True, text=True, cwd=str(ROOT), timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
