"""tests/test_decision_record_panel.py — the human sees the Decision Record.

In the bmd comparison of 2026-12-13 the record reached every Worker and the
Planner and the human never saw it in the panel: what the builder had read,
at which commit, and which of its links named no file. The Docs view's
Decision Record section reads ``GET /api/projects/<slug>/decisions`` — the row
the builder recorded at the default branch's head — and shows its commit, its
entries with their links, the broken links and the missing ones (a file the
project switched on and the record does not link), and the Planner's
proposals. Read-only: the route writes nothing, and the view offers no edit.

The panel runs in a thread over the migrated throwaway database, exactly as
``tests/test_codegraph_panel.py`` starts it.
"""

from __future__ import annotations

import http.client
import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import config, outline_refresh  # noqa: E402
from planner_panel import journey, server  # noqa: E402
from _support import _port, start_server  # noqa: E402,F401
from test_decision_proposals import RECORD, SEED, write_tree  # noqa: E402

PASSWORD = "panel-pass-123"
SLUG = "bmd2"
HEAD = "a" * 40
ROUTE = f"/api/projects/{SLUG}/decisions"
PUBLIC = ROOT / "planner_panel" / "public"
KEYS = {"enabled", "path", "status", "commit", "recorded_at", "sha256", "bytes",
        "entries", "broken", "unlinked", "error", "text", "proposals"}


@pytest.fixture()
def panel(fresh_db, monkeypatch):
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


def _request(port, method, path, *, cookie=None, body=None):
    headers = {"Cookie": cookie} if cookie else {}
    if body is not None:
        headers.update({"Content-Type": "application/json",
                        "X-Requested-With": "tomsquad"})
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, path, headers=headers,
                           body=None if body is None else json.dumps(body).encode())
        response = connection.getresponse()
        raw = response.read()
        cookies = [value for name, value in response.getheaders()
                   if name.lower() == "set-cookie"]
        return response.status, (json.loads(raw) if raw else None), cookies
    finally:
        connection.close()


def _login(port) -> str:
    status, _data, cookies = _request(port, "POST", "/api/login",
                                      body={"password": PASSWORD})
    assert status == 200
    return next(value.split(";")[0] for value in cookies
                if value.startswith("tomsquad_session="))


def _get(panel, path):
    port = _port(panel)
    status, data, _ = _request(port, "GET", path, cookie=_login(port))
    return status, data


def seed(conn, monkeypatch, tmp_path, files, *, architecture=False) -> int:
    """The project, and the outline and record the builder records at HEAD."""
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, decisions_path,"
        " architecture_enabled, architecture_path) VALUES"
        " (%s, 'bench', 'bmd2', 'DECISIONS.md', %s, %s) RETURNING id",
        (SLUG, architecture, "docs/architecture/model.dsl" if architecture
         else None)).fetchone()[0]
    conn.commit()
    outline_refresh._attempted.clear()
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD)
    monkeypatch.setattr(outline_refresh, "export",
                        lambda project, commit, work: write_tree(Path(work) / "t",
                                                                 files))
    monkeypatch.setattr(outline_refresh, "_architecture_due",
                        lambda conn, project, head: None)
    outline_refresh.refresh(conn, SimpleNamespace(
        id=project_id, slug=SLUG, owner="bench", repo="bmd2",
        default_branch="main"), tmp_path)
    outline_refresh._attempted.clear()
    return project_id


def test_the_panel_shows_the_record_with_its_commit_entries_and_link_check(
        panel, conn, monkeypatch, tmp_path):
    files = {name: text for name, text in SEED.items()
             if name != "docs/BAUNOTIZEN.md"}
    project_id = seed(conn, monkeypatch, tmp_path, files, architecture=True)
    conn.execute(
        "INSERT INTO decision_proposals (project_id, path, commit_sha, title, body,"
        " link, entry, state, branch, base_commit, pr_number, pr_url) VALUES"
        " (%s, 'DECISIONS.md', %s, 'E9 — Kostenstelle', 'b', 'docs/GLOSSAR.md',"
        " '## E9', 'opened', 'decisions/proposal-1', %s, 7,"
        " 'http://forge.test/bench/bmd2/pulls/7')", (project_id, HEAD, HEAD))
    conn.commit()

    status, data = _get(panel, ROUTE)

    assert status == 200, data
    assert set(data) == KEYS
    assert (data["enabled"], data["path"], data["status"], data["commit"]) == (
        True, "DECISIONS.md", "valid", HEAD)
    assert data["text"] == RECORD
    assert [entry["id"] for entry in data["entries"]] == [f"E{n}" for n in range(1, 9)]
    e8 = data["entries"][-1]
    assert e8["title"].startswith("Was beim Bauen entschieden wird")
    assert e8["links"] == [{"path": "docs/BAUNOTIZEN.md", "broken": True}]
    assert data["entries"][0]["links"] == [{"path": "docs/FORMAT.md", "broken": False}]
    assert data["broken"] == ["docs/BAUNOTIZEN.md"]
    # The architecture model the project switched on, which no entry links.
    assert data["unlinked"] == ["docs/architecture/model.dsl"]
    (proposal,) = data["proposals"]
    assert (proposal["state"], proposal["pr_number"], proposal["pr_url"]) == (
        "opened", 7, "http://forge.test/bench/bmd2/pulls/7")


def test_a_project_without_a_record_or_not_read_yet_says_so(panel, conn):
    conn.execute("INSERT INTO projects (slug, owner, repo) VALUES ('plain', 'x', 'y')")
    conn.execute("INSERT INTO projects (slug, owner, repo, decisions_path)"
                 " VALUES (%s, 'bench', 'bmd2', 'DECISIONS.md')", (SLUG,))
    conn.commit()

    status, plain = _get(panel, "/api/projects/plain/decisions")
    assert status == 200 and plain["enabled"] is False and plain["status"] is None

    status, unread = _get(panel, ROUTE)
    assert status == 200
    assert (unread["enabled"], unread["path"], unread["status"]) == (
        True, "DECISIONS.md", None)

    status, _ = _get(panel, "/api/projects/nope/decisions")
    assert status == 404


def test_the_route_is_read_only(panel, conn, monkeypatch, tmp_path):
    seed(conn, monkeypatch, tmp_path, SEED)
    before = conn.execute("SELECT count(*) FROM decision_records").fetchone()[0]
    conn.commit()

    port = _port(panel)
    cookie = _login(port)
    for method in ("POST", "PUT", "DELETE"):
        status, _data, _ = _request(port, method, ROUTE, cookie=cookie, body={})
        assert status in (404, 405), (method, status)
    _request(port, "GET", ROUTE, cookie=cookie)

    assert conn.execute("SELECT count(*) FROM decision_records").fetchone()[0] == before
    assert conn.execute("SELECT count(*) FROM decision_proposals").fetchone()[0] == 0


# --- the four places a route lives ----------------------------------------------


def test_the_journey_has_one_step_for_the_route():
    steps = [step for step in journey.STEPS
             if step.path == "/api/projects/<project>/decisions"]

    assert len(steps) == 1
    step = steps[0]
    assert (step.method, step.writes) == ("GET", False)
    assert step.expect({key: None for key in KEYS}) is None
    assert step.expect({key: None for key in KEYS if key != "entries"})


def test_the_api_client_and_the_view_fetch_it_and_render_text_only():
    api = (PUBLIC / "api.js").read_text(encoding="utf-8")
    view = (PUBLIC / "view-docs.js").read_text(encoding="utf-8")

    assert re.search(r"^\s*/\S*\\/decisions\$/,$", api, re.M)
    assert re.search(r"decisions:\s*\(slug\)\s*=>\s*call\('GET',", api)
    assert "TS.api.decisions(" in view and "decisionsSection(" in view
    section = view[view.index("    decisionsSection(slug) {"):
                   view.index("    decisionProposals(proposals) {")]
    for said in ("Decision Record", "Broken links", "Missing links", "Commit"):
        assert said in section, said
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML"):
        assert forbidden not in view


def test_the_frontend_and_the_router_still_agree():
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_frontend_routes.py")],
        capture_output=True, text=True, cwd=str(ROOT), timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
