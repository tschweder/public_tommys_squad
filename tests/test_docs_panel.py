"""tests/test_docs_panel.py — stale documentation in the panel.

A stale unit is honest only if someone sees it. The Docs
tab lists every unit of an opted-in project with its status and the Task that
made it stale, and its Refresh action creates a **parked** docs Task for the
units the human selected — which, like every Task, runs only after the human
releases it on the Board.

The two routes answer exactly the *Panel views* contract's shapes:
``GET /api/docs/units?project=`` with ``{"project", "enabled", "directory",
"units"}``, stale units first, each unit carrying its stamp and the Task that
made it stale with that Task's state and pull request; and ``POST
/api/docs/refresh {project, units}`` with ``{"ok", "task", "state"}``. A
project without docs answers ``"enabled": false`` and no units and is refused a
Refresh with 400; a path that is not a known unit of that project is refused
with 409. Nothing here calls a model or the forge: the route reads the queue
and writes nothing but one parked Task, through
``tomsquad_human_create_docs_task`` with actor ``"panel"`` and each unit's
``covers`` absent, so the unit keeps the globs its own front matter declares.

``fresh_db`` provides a migrated throwaway database; the panel server runs on
127.0.0.1 with an ephemeral port and a session, with ``deps.db()`` pointed at
that database, as test_panel_board.py's does.
"""

from __future__ import annotations

import http.client
import json
import socket
import sys
import threading
import urllib.request
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import config, debuglog, queue  # noqa: E402
from planner_panel import server  # noqa: E402
from _support import _port, _reset_sink, start_server  # noqa: E402,F401

PASSWORD = "panel-pass-123"

# The keys of one unit (the *Panel views* contract): exactly these.
UNIT_KEYS = {"path", "status", "stamp", "updated_at", "stale_since"}
# The Task that made a unit stale: its id, title, state and pull request.
STALE_SINCE_KEYS = {"id", "title", "state", "pr_number", "pr_url"}

PR_URL = "http://forgejo.local/tommy/docsproj-repo/pulls/42"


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


def _post(port, path, cookie, payload, *, csrf=True):
    return _request(port, "POST", path, cookie=cookie, payload=payload, csrf=csrf)


def _raw(port, method, path, cookie, payload=None):
    """One HTTP/1.1 request over a raw socket.

    The no-outbound-request test patches ``http.client``, so its own request
    cannot travel through it.
    """
    body = b"" if payload is None else json.dumps(payload).encode("utf-8")
    lines = [f"{method} {path} HTTP/1.1", f"Host: 127.0.0.1:{port}",
             f"Cookie: {cookie}", "Connection: close"]
    if body:
        lines += ["Content-Type: application/json",
                  f"Content-Length: {len(body)}", "X-Requested-With: tomsquad"]
    request = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + body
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


def make_project(conn, slug="docsproj", *, docs=False, directory="docs") -> int:
    """One project; ``docs`` opts it into documentation."""
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, docs_enabled, docs_dir)"
        " VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (slug, "tommy", f"{slug}-repo", docs, directory),
    ).fetchone()[0]
    conn.commit()
    return project_id


def make_task(conn, project_id, *, state="reviewing", title="a task",
              pr_number=None, pr_url=None) -> int:
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state,"
        " pr_number, pr_url) VALUES (%s, %s, 'true', 'builder', %s, %s, %s)"
        " RETURNING id",
        (project_id, title, state, pr_number, pr_url),
    ).fetchone()[0]
    conn.commit()
    return task_id


def make_unit(conn, project_id, path, *, status="fresh", stamp=None,
              stale_since=None) -> None:
    conn.execute(
        "INSERT INTO doc_units (project_id, path, status, stamp, stale_since_task)"
        " VALUES (%s, %s, %s, %s, %s)",
        (project_id, path, status, stamp, stale_since),
    )
    conn.commit()


def unit_rows(conn, task_id) -> list[tuple]:
    return conn.execute(
        "SELECT path, covers FROM task_doc_units WHERE task_id = %s ORDER BY path",
        (task_id,)).fetchall()


# --- the units ------------------------------------------------------------------


def test_the_units_route_lists_stale_first_with_the_task_that_made_each_stale(
        panel, conn):
    project_id = make_project(conn, "docsproj", docs=True)
    other_id = make_project(conn, "otherproj", docs=True)
    culprit = make_task(conn, project_id, state="reviewing",
                        title="add the parser", pr_number=42, pr_url=PR_URL)
    make_unit(conn, project_id, "docs/aaa.md", status="fresh", stamp="a" * 64)
    make_unit(conn, project_id, "docs/bbb.md", status="stale", stamp="b" * 64,
              stale_since=culprit)
    # A unit that has never been stamped is stale, and no Task made it so.
    make_unit(conn, project_id, "docs/ccc.md", status="stale", stamp=None)
    make_unit(conn, other_id, "docs/zzz.md", status="stale", stamp="c" * 64)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), "/api/docs/units?project=docsproj", cookie)

    assert status == 200, data
    assert set(data) == {"project", "enabled", "directory", "units"}
    assert data["project"] == "docsproj"
    assert data["enabled"] is True
    assert data["directory"] == "docs"
    units = {unit["path"]: unit for unit in data["units"]}
    # Only that project's units, stale first.
    assert [unit["path"] for unit in data["units"]] == [
        "docs/bbb.md", "docs/ccc.md", "docs/aaa.md"]
    for unit in data["units"]:
        assert set(unit) == UNIT_KEYS
        assert_iso(unit["updated_at"])

    flagged = units["docs/bbb.md"]
    assert flagged["status"] == "stale"
    assert flagged["stamp"] == "b" * 64
    assert set(flagged["stale_since"]) == STALE_SINCE_KEYS
    assert flagged["stale_since"] == {"id": culprit, "title": "add the parser",
                                      "state": "reviewing", "pr_number": 42,
                                      "pr_url": PR_URL}
    assert units["docs/aaa.md"]["status"] == "fresh"
    assert units["docs/aaa.md"]["stale_since"] is None
    assert units["docs/ccc.md"]["stamp"] is None
    assert units["docs/ccc.md"]["stale_since"] is None


def test_a_project_without_docs_answers_enabled_false_and_no_units(panel, conn):
    project_id = make_project(conn, "nodocs", docs=False)
    make_unit(conn, project_id, "docs/a.md", status="stale", stamp=None)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), "/api/docs/units?project=nodocs", cookie)

    assert status == 200, data
    assert set(data) == {"project", "enabled", "directory", "units"}
    assert data["project"] == "nodocs"
    assert data["enabled"] is False
    assert data["directory"] == "docs"
    assert data["units"] == []


def test_the_units_route_needs_a_known_project(panel):
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), "/api/docs/units", cookie)
    assert (status, data["ok"]) == (400, False)

    status, data = _get(_port(panel), "/api/docs/units?project=nope", cookie)
    assert (status, data["ok"]) == (404, False)


# --- the Refresh action ---------------------------------------------------------


def test_the_refresh_creates_one_parked_docs_task_with_a_docwriter_per_unit(
        panel, conn):
    project_id = make_project(conn, "docsproj", docs=True)
    make_unit(conn, project_id, "docs/a.md", status="stale", stamp=None)
    make_unit(conn, project_id, "docs/b.md", status="stale", stamp="b" * 64)
    make_unit(conn, project_id, "docs/c.md", status="fresh", stamp="c" * 64)
    cookie = _login(_port(panel))

    status, data = _post(_port(panel), "/api/docs/refresh", cookie,
                         {"project": "docsproj",
                          "units": ["docs/b.md", "docs/a.md"]})

    assert status == 200, data
    assert set(data) == {"ok", "task", "state"}
    assert data["ok"] is True
    assert data["state"] == "parked"
    task_id = data["task"]
    assert isinstance(task_id, int)

    task = conn.execute(
        "SELECT project_id, title, body, state, kind, created_by, acceptance"
        " FROM tasks WHERE id = %s", (task_id,)).fetchone()
    assert task is not None
    assert task[0] == project_id
    assert task[1] == "Refresh 2 documentation units"
    assert task[3] == "parked"          # only the human's release starts it
    assert task[4] == "docs"
    assert task[5] == "panel"           # the actor the function records
    assert task[6] == ""                # a docs Task has no Acceptance Command

    stages = conn.execute(
        "SELECT ordinal, type FROM task_stages WHERE task_id = %s ORDER BY ordinal",
        (task_id,)).fetchall()
    assert stages == [(1, "docs"), (2, "report")]
    docs_stage = conn.execute(
        "SELECT id FROM task_stages WHERE task_id = %s AND type = 'docs'",
        (task_id,)).fetchone()[0]
    workers = conn.execute(
        "SELECT ordinal, profile, paths FROM task_workers WHERE stage_id = %s"
        " ORDER BY ordinal", (docs_stage,)).fetchall()
    assert workers == [(1, "docwriter", ["docs/b.md"]),
                       (2, "docwriter", ["docs/a.md"])]
    report_stage = conn.execute(
        "SELECT id FROM task_stages WHERE task_id = %s AND type = 'report'",
        (task_id,)).fetchone()[0]
    assert conn.execute(
        "SELECT ordinal, profile, paths FROM task_workers WHERE stage_id = %s",
        (report_stage,)).fetchone() == (1, "reporter", [])
    # `covers` absent: the unit keeps the globs its own front matter declares.
    assert unit_rows(conn, task_id) == [("docs/a.md", None), ("docs/b.md", None)]
    # Nothing ran, and nothing was released: a parked Task is not workable.
    assert conn.execute("SELECT count(*) FROM attempts WHERE task_id = %s",
                        (task_id,)).fetchone()[0] == 0
    assert task_id not in {row["id"] for row in queue.workable(conn, project_id)}
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1


def test_the_refresh_title_counts_the_units(panel, conn):
    project_id = make_project(conn, "docsproj", docs=True)
    make_unit(conn, project_id, "docs/a.md", status="stale", stamp=None)
    cookie = _login(_port(panel))

    status, data = _post(_port(panel), "/api/docs/refresh", cookie,
                         {"project": "docsproj", "units": ["docs/a.md"]})

    assert status == 200, data
    assert conn.execute("SELECT title FROM tasks WHERE id = %s",
                        (data["task"],)).fetchone()[0] == (
        "Refresh 1 documentation units")


def test_an_unknown_path_is_409_and_creates_nothing(panel, conn):
    project_id = make_project(conn, "docsproj", docs=True)
    other = make_project(conn, "otherproj", docs=True)
    make_unit(conn, project_id, "docs/a.md", status="stale", stamp=None)
    # A unit of another project is not a known unit of this one.
    make_unit(conn, other, "docs/b.md", status="stale", stamp=None)
    cookie = _login(_port(panel))

    status, data = _post(_port(panel), "/api/docs/refresh", cookie,
                         {"project": "docsproj", "units": ["docs/nope.md"]})
    assert (status, data["ok"]) == (409, False)

    status, data = _post(_port(panel), "/api/docs/refresh", cookie,
                         {"project": "docsproj", "units": ["docs/a.md",
                                                           "docs/b.md"]})
    assert (status, data["ok"]) == (409, False)

    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM task_doc_units").fetchone()[0] == 0


def test_a_project_without_docs_or_an_empty_list_is_400(panel, conn):
    project_id = make_project(conn, "docsproj", docs=True)
    make_unit(conn, project_id, "docs/a.md", status="stale", stamp=None)
    # A project that has not opted in, even with a unit row.
    nodocs = make_project(conn, "nodocs", docs=False)
    make_unit(conn, nodocs, "docs/a.md", status="stale", stamp=None)
    cookie = _login(_port(panel))

    status, data = _post(_port(panel), "/api/docs/refresh", cookie,
                         {"project": "nodocs", "units": ["docs/a.md"]})
    assert (status, data["ok"]) == (400, False)

    for payload in ({"project": "docsproj", "units": []},
                    {"project": "docsproj"},
                    {"project": "docsproj", "units": [""]},
                    {"project": "docsproj", "units": [1]},
                    {"project": "docsproj", "units": "docs/a.md"},
                    {"units": ["docs/a.md"]}):
        status, data = _post(_port(panel), "/api/docs/refresh", cookie, payload)
        assert (status, data["ok"]) == (400, False), payload

    status, data = _post(_port(panel), "/api/docs/refresh", cookie,
                         {"project": "nope", "units": ["docs/a.md"]})
    assert (status, data["ok"]) == (404, False)

    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


# --- the routes' refusals and their honesty --------------------------------------


def test_every_docs_route_needs_a_session(panel):
    for method, path, payload in (
            ("GET", "/api/docs/units?project=docsproj", None),
            ("POST", "/api/docs/refresh", {"project": "docsproj",
                                           "units": ["docs/a.md"]})):
        status, data = _request(_port(panel), method, path, payload=payload)
        assert status == 401, path
        assert data == {"error": "authentication required"}


def test_a_state_changing_docs_route_needs_the_custom_header(panel):
    cookie = _login(_port(panel))

    status, data = _post(_port(panel), "/api/docs/refresh", cookie,
                         {"project": "docsproj", "units": ["docs/a.md"]},
                         csrf=False)

    assert status == 403
    assert data == {"error": "missing X-Requested-With"}


def test_the_docs_routes_make_no_outbound_request(panel, conn, monkeypatch):
    """The panel reads the queue, never a model and never the forge:
    with urllib and http.client unable to open
    anything, both routes still answer."""
    project_id = make_project(conn, "docsproj", docs=True)
    make_unit(conn, project_id, "docs/a.md", status="stale", stamp=None)
    port = _port(panel)
    cookie = _login(port)

    def refuse(*args, **kwargs):
        raise AssertionError("a docs route made an outbound request")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(http.client, "HTTPConnection", refuse)
    monkeypatch.setattr(http.client, "HTTPSConnection", refuse)

    status, body = _raw(port, "GET", "/api/docs/units?project=docsproj", cookie)
    assert status == 200, body
    assert json.loads(body)["units"][0]["path"] == "docs/a.md"

    status, body = _raw(port, "POST", "/api/docs/refresh", cookie,
                        {"project": "docsproj", "units": ["docs/a.md"]})
    assert status == 200, body
    assert json.loads(body)["state"] == "parked"


def test_the_refresh_emits_panel_docs_refresh(panel, fresh_db, conn):
    project_id = make_project(conn, "docsproj", docs=True)
    make_unit(conn, project_id, "docs/a.md", status="stale", stamp=None)
    make_unit(conn, project_id, "docs/b.md", status="stale", stamp=None)
    debuglog.configure_db(fresh_db)
    cookie = _login(_port(panel))

    status, data = _post(_port(panel), "/api/docs/refresh", cookie,
                         {"project": "docsproj", "units": ["docs/a.md",
                                                           "docs/b.md"]})

    assert status == 200, data
    assert debuglog.flush(timeout=5.0) is True
    conn.rollback()
    row = conn.execute(
        "SELECT project_id, task_id, payload FROM events WHERE component = 'panel'"
        " AND kind = 'panel.docs_refresh' ORDER BY id DESC LIMIT 1").fetchone()
    assert row is not None, "the refresh emitted no event"
    project, task, payload = row
    assert project == project_id
    assert task == data["task"]
    assert payload["units"] == ["docs/a.md", "docs/b.md"]
