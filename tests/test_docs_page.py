"""tests/test_docs_page.py — one unit, and a search over one project.

The Docs tab's own module gains the two reads a reader needs: the unit a person
opened, and the units a word appears in.
Both read **PostgreSQL and nothing else** — the panel has no checkout of a Target
Project and never opens a connection to a repository, a model or the forge — and
both are scoped to one project, so no answer mixes two projects' documentation.

What the page carries: the Markdown blocks of the unit's own recorded text, its link
targets resolved against that project's own unit paths (a target that is a unit
names it, a target that is not says so, and a target that leaves the project is
returned as the text it is), and the units whose own recorded targets name it.
What the search carries: the units whose text matches, a title match first and the
rest by path, capped, each with a bounded plain-text window of its own body.
Nothing here writes, calls a model or emits a unit's text.

``fresh_db`` provides a migrated throwaway database; the panel server runs on
127.0.0.1 with an ephemeral port and a session, with ``deps.db()`` pointed at that
database, as test_docs_panel.py's does.
"""

from __future__ import annotations

import http.client
import json
import sys
from pathlib import Path
from urllib.parse import quote

import pytest
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import config  # noqa: E402
from planner_panel import markdown, server  # noqa: E402
from _support import (  # noqa: E402,F401
    _port,
    _reset_sink,
    events,
    start_server,
)

PASSWORD = "panel-pass-123"

# The keys the *Panel views* contract pins for the docs page, exactly.
PAGE_KEYS = {"project", "path", "title", "blocks", "links", "backlinks",
             "status", "stamp", "truncated", "read_commit", "read_at", "updated_at"}
LINK_KEYS = {"target", "path", "title", "exists"}
BACKLINK_KEYS = {"path", "title"}
SEARCH_KEYS = {"project", "q", "limit", "count", "results"}
RESULT_KEYS = {"path", "title", "snippet", "matched"}

SLUG = "docsproj"
UNIT_A = "docs/queue.md"          # links to B, to a site, and to nothing
UNIT_B = "docs/board.md"          # links back to A
UNIT_C = "docs/elsewhere.md"      # links to itself, and nothing links to it

TITLE_A, TITLE_B, TITLE_C = "The queue", "The board", "Elsewhere"

BODY_A = ("# The queue\n\nA Task is claimed by one statement, and [the board]"
          "(board.md) reads it.\n\nA link that leaves the project is [a site]"
          "(https://example.test/spec), and one to nothing is [gone](missing.md).\n"
          "\n## Claims\n\nOne statement, once.\n")
BODY_B = ("# The board\n\nEvery Task with its state, beside the queue in prose,"
          " and [back](queue.md).\n")
BODY_C = "# Elsewhere\n\nA unit nobody links to, mentioning the queue in prose.\n"

LINKS_A = ["board.md", "https://example.test/spec", "missing.md"]
LINKS_B = ["queue.md"]
LINKS_C = ["elsewhere.md"]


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


def _get(port, path, cookie=None):
    return _request(port, "GET", path, cookie=cookie)


# --- the rows a Scheduler pass would have written --------------------------------


def make_project(conn, slug, *, docs=True) -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, docs_enabled, docs_dir)"
        " VALUES (%s, %s, %s, %s, 'docs') RETURNING id",
        (slug, "tommy", f"{slug}-repo", docs)).fetchone()[0]
    conn.commit()
    return project_id


def make_unit(conn, project_id, path, *, title="", body="", links=(),
              status="fresh", stamp=None, truncated=False,
              read_commit="c0ffee") -> None:
    conn.execute(
        "INSERT INTO doc_units (project_id, path, status, stamp, title, body,"
        " links, truncated, read_commit) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (project_id, path, status, stamp, title, body, Jsonb(list(links)),
         truncated, read_commit))
    conn.commit()


def seed(conn, *, docs=True, slug=SLUG) -> int:
    """The project with its three units, as the Queue records them."""
    project_id = make_project(conn, slug, docs=docs)
    make_unit(conn, project_id, UNIT_A, title=TITLE_A, body=BODY_A,
              links=LINKS_A, stamp="a" * 64)
    make_unit(conn, project_id, UNIT_B, title=TITLE_B, body=BODY_B,
              links=LINKS_B, stamp="b" * 64)
    make_unit(conn, project_id, UNIT_C, title=TITLE_C, body=BODY_C,
              links=LINKS_C, stamp="c" * 64)
    return project_id


def page(port, cookie, *, project=SLUG, path=UNIT_A):
    return _get(port, f"/api/docs/page?project={project}&path={path}", cookie)


def search(port, cookie, query, *, project=SLUG, limit=None):
    extra = "" if limit is None else f"&limit={limit}"
    return _get(port, f"/api/docs/search?project={project}"
                      f"&q={quote(query, safe='')}{extra}", cookie)


# --- the unit a person opened ----------------------------------------------------


def test_the_page_answers_the_contract_shape_and_the_units_own_blocks(panel, conn):
    seed(conn)
    cookie = _login(_port(panel))

    status, data = page(_port(panel), cookie)

    assert status == 200, data
    assert set(data) == PAGE_KEYS
    assert (data["project"], data["path"], data["title"]) == (SLUG, UNIT_A, TITLE_A)
    assert (data["status"], data["stamp"], data["truncated"]) == \
        ("fresh", "a" * 64, False)
    assert data["read_commit"] == "c0ffee"
    # The blocks are the Markdown blocks of that unit's own body, not a second parser.
    assert data["blocks"] == markdown.blocks(BODY_A)
    assert data["blocks"][0]["kind"] == "heading"
    assert data["blocks"][0]["text"] == TITLE_A


def test_its_links_resolve_against_the_projects_own_units(panel, conn):
    seed(conn)
    cookie = _login(_port(panel))

    _, data = page(_port(panel), cookie)

    assert [set(link) for link in data["links"]] == [LINK_KEYS] * 3
    assert data["links"] == [
        {"target": "board.md", "path": UNIT_B, "title": TITLE_B, "exists": True},
        {"target": "https://example.test/spec", "path": None, "title": None,
         "exists": False},
        {"target": "missing.md", "path": None, "title": None, "exists": False}]


def test_its_backlinks_are_the_units_whose_own_targets_name_it(panel, conn):
    seed(conn)
    cookie = _login(_port(panel))

    _, board = page(_port(panel), cookie, path=UNIT_B)
    _, queue = page(_port(panel), cookie, path=UNIT_A)
    _, elsewhere = page(_port(panel), cookie, path=UNIT_C)

    assert set(board["backlinks"][0]) == BACKLINK_KEYS
    assert board["backlinks"] == [{"path": UNIT_A, "title": TITLE_A}]
    assert queue["backlinks"] == [{"path": UNIT_B, "title": TITLE_B}]
    # A unit that links to itself is not its own backlink.
    assert elsewhere["backlinks"] == []


def test_a_unit_the_queue_holds_no_text_for_answers_no_blocks(panel, conn):
    project_id = make_project(conn, SLUG)
    make_unit(conn, project_id, "docs/silent.md", stamp="d" * 64,
              read_commit=None)
    cookie = _login(_port(panel))

    status, data = page(_port(panel), cookie, path="docs/silent.md")

    assert status == 200, data
    assert data["blocks"] == [] and data["title"] == "docs/silent.md"
    assert (data["links"], data["backlinks"], data["truncated"]) == ([], [], False)
    assert data["read_commit"] is None


def test_a_path_that_is_not_a_unit_of_the_project_is_the_routes_own_404(panel, conn):
    seed(conn)
    other = make_project(conn, "otherproj", docs=True)
    make_unit(conn, other, "docs/only-here.md", title="Only here", body="# Only\n")
    cookie = _login(_port(panel))

    missing = page(_port(panel), cookie, path="docs/nowhere.md")
    foreign = page(_port(panel), cookie, path="docs/only-here.md")
    unscoped = page(_port(panel), cookie, path="docs/queue.md", project="otherproj")

    assert missing[0] == 404 and missing[1]["ok"] is False
    assert "docs/nowhere.md" in missing[1]["error"]
    assert foreign[0] == 404, "another project's unit is not this project's"
    assert unscoped[0] == 404, "a project's own unit is not another project's"


def test_an_unknown_project_and_one_that_has_not_opted_in_are_both_404(panel, conn):
    seed(conn)
    seed(conn, docs=False, slug="plainproj")
    cookie = _login(_port(panel))

    unknown = page(_port(panel), cookie, project="noproj")
    plain = page(_port(panel), cookie, project="plainproj")

    assert unknown[0] == 404 and "unknown" in unknown[1]["error"]
    assert plain[0] == 404 and "opted" in plain[1]["error"]


def test_the_two_reads_need_a_session(panel, conn):
    seed(conn)

    assert page(_port(panel), None)[0] == 401
    assert search(_port(panel), None, "queue")[0] == 401


def test_the_two_reads_are_reads(panel, conn):
    """No method but GET, and the row is exactly as it was afterwards."""
    seed(conn)
    cookie = _login(_port(panel))
    before = conn.execute(
        "SELECT status, stamp, title, body, truncated, read_commit FROM doc_units"
        " WHERE path = %s", (UNIT_A,)).fetchone()

    wrong = _request(_port(panel), "POST", f"/api/docs/page?project={SLUG}"
                                        f"&path={UNIT_A}", cookie=cookie)

    assert wrong[0] == 405
    after = conn.execute(
        "SELECT status, stamp, title, body, truncated, read_commit FROM doc_units"
        " WHERE path = %s", (UNIT_A,)).fetchone()
    assert after == before


# --- the search over one project -------------------------------------------------


def test_a_word_only_one_unit_carries_finds_that_unit(panel, conn):
    seed(conn)
    cookie = _login(_port(panel))

    status, data = search(_port(panel), cookie, "nobody")

    assert status == 200, data
    assert set(data) == SEARCH_KEYS
    assert (data["project"], data["q"], data["limit"], data["count"]) == \
        (SLUG, "nobody", 20, 1)
    assert [set(result) for result in data["results"]] == [RESULT_KEYS]
    assert data["results"][0]["path"] == UNIT_C
    assert data["results"][0]["matched"] == "body"


def test_a_title_match_comes_first_and_the_rest_follow_by_path(panel, conn):
    seed(conn)
    cookie = _login(_port(panel))

    _, data = search(_port(panel), cookie, "queue")

    assert [(result["path"], result["matched"]) for result in data["results"]] == [
        (UNIT_A, "title"), (UNIT_B, "body"), (UNIT_C, "body")]


def test_search_is_refused_without_a_query_and_above_the_ceiling(panel, conn):
    seed(conn)
    cookie = _login(_port(panel))
    port = _port(panel)

    assert _get(port, f"/api/docs/search?project={SLUG}", cookie)[0] == 400
    assert search(port, cookie, "")[0] == 400
    assert search(port, cookie, "queue", limit=0)[0] == 400
    assert search(port, cookie, "queue", limit=101)[0] == 400
    assert search(port, cookie, "queue", limit="many")[0] == 400
    assert search(port, cookie, "queue", limit=1)[1]["limit"] == 1
    assert len(search(port, cookie, "queue", limit=1)[1]["results"]) == 1


def test_a_query_that_is_not_a_tsquery_cannot_raise(panel, conn):
    """``websearch_to_tsquery`` takes whatever a person typed."""
    seed(conn)
    cookie = _login(_port(panel))

    for query in ("!!!", "& | (", '"', "and and"):
        status, data = search(_port(panel), cookie, query)
        assert status == 200, (query, data)
        assert isinstance(data["results"], list)


def test_the_search_never_crosses_a_project(panel, conn):
    seed(conn)
    other = make_project(conn, "otherproj", docs=True)
    make_unit(conn, other, "docs/secret.md", title="Secret", body="# Secret\n\nnobody\n")
    cookie = _login(_port(panel))

    _, data = search(_port(panel), cookie, "nobody")
    _, theirs = search(_port(panel), cookie, "nobody", project="otherproj")

    assert [result["path"] for result in data["results"]] == [UNIT_C]
    assert [result["path"] for result in theirs["results"]] == ["docs/secret.md"]


def test_the_snippet_is_a_bounded_window_of_the_units_own_text(panel, conn):
    project_id = make_project(conn, SLUG)
    body = "# Long\n\n" + ("filler sentence. " * 40) + "the needle is here. " \
        + ("more filler. " * 40) + "\n"
    make_unit(conn, project_id, "docs/long.md", title="Long", body=body)
    cookie = _login(_port(panel))

    _, data = search(_port(panel), cookie, "needle")
    snippet = data["results"][0]["snippet"]

    assert "needle" in snippet
    assert "\n" not in snippet, "a snippet is one line"
    assert len(snippet) <= 300, len(snippet)
    assert "<" not in snippet and ">" not in snippet
    # The window is the unit's own words, with whitespace folded and the cuts
    # marked: nothing here is the panel's invention.
    collapsed = " ".join(body.split())
    assert " ".join(snippet.replace("…", " ").split()) in collapsed, snippet


def test_the_answer_carries_no_event_with_a_units_text(panel, conn, events):
    """The text is Target Project source, and an event is not a page."""
    seed(conn)
    cookie = _login(_port(panel))

    page(_port(panel), cookie)
    search(_port(panel), cookie, "statement")

    kinds = {kind for _component, kind, _fields in events}
    assert {"panel.docs_page", "panel.docs_search"} <= kinds, kinds
    for _component, kind, fields in events:
        flat = json.dumps(fields)
        for fragment in ("one statement", "claimed by one", "the board]",
                         "Every Task with its state", "nobody links to"):
            assert fragment not in flat, (kind, fragment)
