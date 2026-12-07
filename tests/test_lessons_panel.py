"""tests/test_lessons_panel.py — the panel's lessons, and the counts.

A Lesson is a record of how the public-source pass failed, computed from the
Queue's own facts at no token cost (``CONTEXT.md`` *Lesson*). The
insert-only store and the detector that computes the records have their own tests. This
file proves the **surface**: ``GET /api/lessons?pass=&project=`` answers the
*Panel views* contract's shape — one row per lesson with its case, its gate and
its evidence, and the counts the store's own ``counts()`` returned — and the
route reads and writes nothing else.

Two more claims live here because they are the same surface seen twice: the
lessons are counted per pass, per case and per signature
(driven by ``agentctl.lessons.counts`` and never by a second
query), and the frontend renders every value as text — ``view-lessons.js``
carries no ``innerHTML`` and names no API value as HTML.

The panel runs in a thread over a migrated throwaway database, exactly as
``tests/test_docs_panel.py`` starts it. The lessons are seeded through the
store's own writer (``agentctl.lessons.record``), so the rows are the ones the
pass itself would write.
"""

from __future__ import annotations

import http.client
import json
import socket
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import config, debuglog, lessons  # noqa: E402
from planner_panel import app, server  # noqa: E402
from _support import _port, _reset_sink, start_server  # noqa: E402,F401

PASSWORD = "panel-pass-123"
SLUG = "lessonproj"
OTHER = "lessonother"

#: The contract's own keys, exactly (the *Panel views* contract).
ANSWER_KEYS = {"lessons", "counts"}
LESSON_KEYS = {"id", "pass", "case", "task", "stage", "gate", "reason",
               "signature", "evidence", "created_at"}

REASON = "3 tests, 1 failure"
EVIDENCE = "red: 3 tests, 1 failure"
SIGNATURE = lessons.signature("red", REASON)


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


def make_project(conn, slug=SLUG) -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]
    conn.commit()
    return project_id


def make_task(conn, project_id, *, title="a task") -> int:
    return conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, %s, 'true', 'planner', 'failed') RETURNING id",
        (project_id, title)).fetchone()[0]


def a_lesson(conn, *, pass_id="click-3487", case_slug="click-3487",
             task_id=None, epoch=1, stage="implementation", gate="red",
             reason=REASON, evidence=EVIDENCE) -> int:
    """One lesson, written through the store's own function."""
    return lessons.record(conn, pass_id=pass_id, case_slug=case_slug,
                          task_id=task_id, epoch=epoch, stage=stage, gate=gate,
                          reason=reason, evidence=evidence)


def seed(conn) -> dict:
    project_id = make_project(conn)
    task_id = make_task(conn, project_id)
    other = make_project(conn, OTHER)
    other_task = make_task(conn, other, title="another task")
    conn.commit()
    ids = {"project": project_id, "task": task_id,
           "other": other, "other_task": other_task}
    ids["lesson"] = a_lesson(conn, task_id=task_id)
    ids["other_lesson"] = a_lesson(conn, pass_id="click-2447",
                                   case_slug="click-2447", task_id=other_task,
                                   gate="size", reason="the diff changed 12 files",
                                   evidence="size: 12 files")
    ids["orphan"] = a_lesson(conn, pass_id="click-3487", case_slug="click-3487",
                             gate="unknown", reason="a reason no rule names",
                             evidence="unknown: a reason no rule names")
    conn.commit()
    return ids


# --- the route ------------------------------------------------------------------


def test_the_route_answers_the_contract_shape(panel, conn):
    ids = seed(conn)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), "/api/lessons", cookie)

    assert status == 200, data
    assert set(data) == ANSWER_KEYS
    assert isinstance(data["lessons"], list) and data["lessons"]
    row = next(item for item in data["lessons"] if item["id"] == ids["lesson"])
    assert set(row) == LESSON_KEYS
    assert row["pass"] == "click-3487"
    assert row["case"] == "click-3487"
    assert row["task"] == ids["task"]
    assert row["stage"] == "implementation"
    assert row["gate"] == "red"
    assert row["reason"] == REASON
    assert row["signature"] == SIGNATURE
    assert row["evidence"] == EVIDENCE
    assert_iso(row["created_at"])
    # A lesson no Task names is the contract's own ``null``, never a missing key.
    orphan = next(item for item in data["lessons"] if item["id"] == ids["orphan"])
    assert orphan["task"] is None


def test_the_counts_are_the_stores_own_counts(panel, conn):
    seed(conn)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), "/api/lessons?pass=click-3487", cookie)

    assert status == 200, data
    assert data["counts"] == lessons.counts(conn, "click-3487")
    assert data["counts"]["per_case"] == {"click-3487": 2}
    assert data["counts"]["per_signature"] == {
        SIGNATURE: 1, lessons.signature("unknown", "a reason no rule names"): 1}


def test_the_pass_query_narrows_the_rows_and_the_counts(panel, conn):
    seed(conn)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), "/api/lessons?pass=click-2447", cookie)

    assert status == 200, data
    assert [row["pass"] for row in data["lessons"]] == ["click-2447"]
    assert data["counts"]["per_case"] == {"click-2447": 1}


def test_the_project_query_narrows_the_rows_to_that_projects_tasks(panel, conn):
    ids = seed(conn)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), f"/api/lessons?project={SLUG}", cookie)

    assert status == 200, data
    assert {row["case"] for row in data["lessons"]} == {"click-3487"}
    # The lesson with no Task belongs to no project, so a project filter drops it.
    assert ids["orphan"] not in {row["id"] for row in data["lessons"]}
    assert ids["other_lesson"] not in {row["id"] for row in data["lessons"]}


def test_an_unknown_pass_is_an_empty_answer_not_an_error(panel, conn):
    seed(conn)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), "/api/lessons?pass=nothing-ran", cookie)

    assert status == 200, data
    assert data["lessons"] == []
    assert data["counts"] == {"per_case": {}, "per_signature": {}}


def test_the_route_needs_a_session(panel, conn):
    seed(conn)

    status, data = _request(_port(panel), "GET", "/api/lessons")

    assert status == 401
    assert data == {"error": "authentication required"}


def test_the_route_makes_no_outbound_request(panel, conn, monkeypatch):
    """The Lessons tab reads the queue and nothing else."""
    import urllib.request

    seed(conn)
    port = _port(panel)
    cookie = _login(port)

    def refuse(*args, **kwargs):
        raise AssertionError("the lessons route made an outbound request")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(http.client, "HTTPConnection", refuse)
    monkeypatch.setattr(http.client, "HTTPSConnection", refuse)

    status, body = _raw(port, "/api/lessons", cookie)
    assert status == 200, body
    assert json.loads(body)["lessons"]


# --- the panel's role, and what the route leaves behind --------------------------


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


def test_the_panel_role_reads_the_lessons_and_writes_nothing(conn):
    seed(conn)
    conn.commit()
    conn.execute("SET ROLE tomsquad_panel")
    wrapped = _ReadsOnly(conn)

    from planner_panel.routes import lessons as lesson_routes

    handler = lesson_routes._lessons_handler(_Deps(wrapped))
    request = app.Request(method="GET", path="/api/lessons", params={})
    response = handler(request)

    body = json.loads(response.body)
    assert response.status == 200, body
    assert body["lessons"], "the route read nothing at all"
    assert wrapped.statements
    assert all("lessons" in sql for sql in wrapped.statements), wrapped.statements
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM lessons").fetchone()[0] == 3


def test_the_read_emits_panel_lessons(panel, conn, fresh_db):
    seed(conn)
    debuglog.configure_db(fresh_db)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), "/api/lessons", cookie)

    assert status == 200, data
    assert debuglog.flush(timeout=5.0) is True
    conn.rollback()
    row = conn.execute(
        "SELECT payload FROM events WHERE component = 'panel'"
        " AND kind = 'panel.lessons' ORDER BY id DESC LIMIT 1").fetchone()
    assert row is not None, "the route emitted no event"
    assert row[0]["lessons"] == 3


# --- the frontend, the route table and the journey --------------------------------


def test_the_route_names_its_card_in_the_frontend_table():
    api = (ROOT / "planner_panel" / "public" / "api.js").read_text(encoding="utf-8")
    assert "    /^\\/api\\/lessons$/,\n" in api
    assert "lessons:" in api


def test_the_lessons_view_is_registered_loaded_and_rendered_as_text():
    public = ROOT / "planner_panel" / "public"
    shell = (public / "index.html").read_text(encoding="utf-8")
    view = (public / "view-lessons.js").read_text(encoding="utf-8")

    assert "/public/view-lessons.js" in shell
    assert "name: 'lessons'" in view
    assert "group: 'insight'" in view
    # API data is rendered as text, never as HTML (the *Panel views* rule).
    assert "innerHTML" not in view
    # A missing value reads as a placeholder, never the word "null".
    assert "noValue" in view


def test_the_journey_clicks_the_route_and_walks_the_view():
    from planner_panel import journey

    assert "lessons" in journey.SURFACES
    steps = [step for step in journey.STEPS if step.path == "/api/lessons"]
    assert len(steps) == 1, "exactly one step per route"
    assert steps[0].method == "GET"


def test_the_view_s_subtitle_says_what_the_view_shows():
    """The line under the title is read by someone who has never heard of the
    pass that records lessons: it says what is on the page — how Tasks on
    open-source test cases failed, each with its case, gate, reason and
    evidence — and the empty state still names the pass and how to run one."""
    view = (ROOT / "planner_panel" / "public" / "view-lessons.js").read_text(
        encoding="utf-8")
    subtitle = next(line for line in view.splitlines()
                    if line.strip().startswith("subtitle:"))

    assert "public-source pass" not in subtitle
    assert "open-source test cases" in subtitle
    assert "case, gate, reason and evidence" in subtitle
    assert "A lesson decides nothing" in subtitle
    # What the subtitle promises is what the table draws.
    for column in ("label: 'Case'", "label: 'Pass'", "label: 'Gate'",
                   "label: 'Reason'", "label: 'Evidence'"):
        assert column in view, column
    assert "Run a pass (TOMSQUAD_PUBLIC=1)" in view
