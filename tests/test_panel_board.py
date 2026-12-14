"""tests/test_panel_board.py — the board.

The board is the queue and the panel renders it: every
Task with its state, what blocks it and why, its latest attempt and its pull
request, read from PostgreSQL alone. Forgejo is a write-only projection for
browsing — the board never reads an issue or a label to decide anything, and
its route makes no outbound request at all.

The queue runs against a fresh, migrated throwaway database (``fresh_db``).
The panel server runs on 127.0.0.1 with an ephemeral port and a session, as
test_release.py's does; its ``deps.db()`` is pointed at that throwaway
database, because ``tomsquad_panel`` is NOLOGIN outside ``bootstrap``
and the route, its connection and its JSON contract are what is under test
here.
"""

from __future__ import annotations

import http.client
import json
import socket
import sys
import threading
import urllib.request
from pathlib import Path

import pytest
import psycopg

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import config, debuglog  # noqa: E402
from planner_panel import server  # noqa: E402
from _support import _raw_get, start_server  # noqa: E402,F401

PASSWORD = "panel-pass-123"

# The lifecycle: every state the board has a column for, and no other.
BOARD_STATES = ("parked", "queued", "claimed", "building", "reviewing",
                "needs_rebase", "failed", "done", "cancelled")

# The shape of one card on the board.
CARD_KEYS = {"id", "title", "priority", "updated_at", "kind", "blockers",
             "workable", "latest_attempt", "pr_number", "pr_url",
             "failure_reason",
             # What the Task must prove, and whether its specification is
             # approved as it stands.
             "type", "spec_approved",
             # The cancelled or failed blockers a parked or queued Task waits
             # on: never workable until a relation is unlinked.
             "waits_on_dead",
             # How many other open Tasks would collide with it at the merge.
             "conflicts"}

PR_URL = "http://forgejo.local/tommy/boardproj-repo/pulls/42"
FAILURE_REASON = "green: tests 2 < red 5"


# --- seeding the queue ----------------------------------------------------------


def make_project(conn, slug="boardproj") -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s) RETURNING id",
        (slug, "tommy", f"{slug}-repo"),
    ).fetchone()[0]
    conn.commit()
    return project_id


def make_task(conn, project_id, state="parked", **fields) -> int:
    columns = {"project_id": project_id, "title": "a task", "acceptance": "true",
               "created_by": "planner", "state": state}
    columns.update(fields)
    names = ", ".join(columns)
    placeholders = ", ".join(["%s"] * len(columns))
    task_id = conn.execute(
        f"INSERT INTO tasks ({names}) VALUES ({placeholders}) RETURNING id",
        tuple(columns.values()),
    ).fetchone()[0]
    conn.commit()
    return task_id


def make_docs_project(conn, slug="docsproj") -> int:
    """A project that has opted into documentation, so the docs-Task function works."""
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, docs_enabled, docs_dir)"
        " VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (slug, "tommy", f"{slug}-repo", True, "docs"),
    ).fetchone()[0]
    conn.commit()
    return project_id


def make_docs_task(conn, slug="docsproj", *, title="refresh the units") -> int:
    """A docs Task, created the way the panel's Refresh action creates one.

    ``tomsquad_human_create_docs_task`` is the entry point for the panel's
    role, and it is the only thing that writes ``tasks.kind = 'docs'``.
    """
    task_id = conn.execute(
        "SELECT tomsquad_human_create_docs_task(%s, %s, %s, %s::jsonb, 0, %s)",
        (slug, title, "Document the covered modules as they are.",
         json.dumps([{"path": "docs/a.md"}]), "panel"),
    ).fetchone()[0]
    conn.commit()
    return task_id


def make_stage(conn, task_id, *, ordinal=1, stage_type="test") -> int:
    stage_id = conn.execute(
        "INSERT INTO task_stages (task_id, ordinal, type) VALUES (%s, %s, %s)"
        " RETURNING id",
        (task_id, ordinal, stage_type),
    ).fetchone()[0]
    conn.commit()
    return stage_id


def make_worker(conn, stage_id, *, ordinal=1, profile="testwriter",
                paths=("tests/",)) -> int:
    worker_id = conn.execute(
        "INSERT INTO task_workers (stage_id, ordinal, profile, paths)"
        " VALUES (%s, %s, %s, %s) RETURNING id",
        (stage_id, ordinal, profile, list(paths)),
    ).fetchone()[0]
    conn.commit()
    return worker_id


def make_attempt(conn, task_id, *, epoch=1, stage_id=None, worker_id=None,
                 attempt_no=1, outcome="pass", reason=None) -> int:
    attempt_id = conn.execute(
        "INSERT INTO attempts (task_id, epoch, stage_id, worker_id, attempt_no,"
        " outcome, reason) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (task_id, epoch, stage_id, worker_id, attempt_no, outcome, reason),
    ).fetchone()[0]
    conn.commit()
    return attempt_id


def link(conn, *, blocked, blocker) -> None:
    conn.execute("INSERT INTO task_dependencies (blocker_id, blocked_id)"
                 " VALUES (%s, %s)", (blocker, blocked))
    conn.commit()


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


def _request(port, method, path, *, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, path, headers=headers or {})
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def _login(port) -> str:
    """The session cookie, obtained the way the frontend obtains it."""
    payload = json.dumps({"password": PASSWORD}).encode()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("POST", "/api/login", body=payload,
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
    headers = {"Cookie": cookie} if cookie else {}
    status, body = _request(port, "GET", path, headers=headers)
    return status, (json.loads(body) if body else None)


def _board(port, cookie, slug):
    return _get(port, f"/api/board?project={slug}", cookie)


def _cards(data, state):
    return {card["id"]: card for card in data["groups"][state]}


# --- the projects the selector offers -------------------------------------------


def test_the_projects_route_lists_every_project(panel, conn):
    alpha = make_project(conn, "alpha")
    beta = make_project(conn, "beta")
    cookie = _login(panel.server_address[1])

    status, body = _get(panel.server_address[1], "/api/projects", cookie)

    assert status == 200
    assert body == {"projects": [
        {"id": alpha, "slug": "alpha", "owner": "tommy", "repo": "alpha-repo",
         "default_branch": "main"},
        {"id": beta, "slug": "beta", "owner": "tommy", "repo": "beta-repo",
         "default_branch": "main"},
    ]}


# --- every state lands in its group ---------------------------------------------


def test_every_state_lands_in_its_group_with_the_card_fields(panel, conn):
    project_id = make_project(conn)
    tasks = {state: make_task(conn, project_id, state=state,
                              title=f"a {state} task")
             for state in BOARD_STATES}
    cookie = _login(panel.server_address[1])

    status, data = _board(panel.server_address[1], cookie, "boardproj")

    assert status == 200
    assert data["project"] == "boardproj"
    assert set(data["groups"]) == set(BOARD_STATES)
    assert set(data["counts"]) == set(BOARD_STATES)
    for state in BOARD_STATES:
        assert [task["id"] for task in data["groups"][state]] == [tasks[state]]
        assert data["counts"][state] == 1
        card = data["groups"][state][0]
        assert set(card) == CARD_KEYS
        assert card["id"] == tasks[state]
        assert card["title"] == f"a {state} task"
        assert card["kind"] == "code"
        assert card["blockers"] == []
        assert card["latest_attempt"] is None
        assert card["pr_number"] is None
        assert card["pr_url"] is None
        assert card["failure_reason"] is None
        assert card["updated_at"], "the card carries its queue timestamp"
        # Workability is the queue's own definition: only a queued Task with
        # every blocker done is in workable_tasks.
        assert card["workable"] is (state == "queued")


def test_a_docs_task_reports_its_own_kind(panel, conn):
    """A docs Task's card says ``docs``, from the queue's own column.

    The frontend renders a docs chip and hides the Acceptance Command from
    ``t.kind === 'docs'`` (view-board.js), and a docs Task's ``acceptance`` is
    empty by design — so a hardcoded ``code`` here draws the wrong card and the
    wrong Task view. This is the guard for exactly that gap.
    """
    make_docs_project(conn)
    task_id = make_docs_task(conn)
    cookie = _login(panel.server_address[1])

    status, data = _board(panel.server_address[1], cookie, "docsproj")

    assert status == 200
    card = _cards(data, "parked")[task_id]
    assert set(card) == CARD_KEYS
    assert card["kind"] == "docs"


def test_the_board_shows_only_the_named_project(panel, conn):
    mine = make_project(conn, "mine")
    other = make_project(conn, "other")
    here = make_task(conn, mine, title="mine")
    make_task(conn, other, title="not mine")
    cookie = _login(panel.server_address[1])

    status, data = _board(panel.server_address[1], cookie, "mine")

    assert status == 200
    assert [task["id"] for task in data["groups"]["parked"]] == [here]
    assert data["counts"]["parked"] == 1


def test_a_group_is_ordered_by_priority_then_id(panel, conn):
    """The queue's claim order: priority DESC, id ASC."""
    project_id = make_project(conn)
    low = make_task(conn, project_id, title="low", priority=0)
    five_a = make_task(conn, project_id, title="five a", priority=5)
    top = make_task(conn, project_id, title="top", priority=10)
    five_b = make_task(conn, project_id, title="five b", priority=5)
    cookie = _login(panel.server_address[1])

    _, data = _board(panel.server_address[1], cookie, "boardproj")

    assert [task["id"] for task in data["groups"]["parked"]] == [
        top, five_a, five_b, low]


# --- blockers and workability ----------------------------------------------------


def test_a_task_blocked_by_a_queued_one_is_not_workable_and_names_its_blocker(
        panel, conn):
    project_id = make_project(conn)
    blocker = make_task(conn, project_id, state="queued", title="the blocker")
    blocked = make_task(conn, project_id, state="queued", title="the blocked")
    link(conn, blocked=blocked, blocker=blocker)
    cookie = _login(panel.server_address[1])

    _, data = _board(panel.server_address[1], cookie, "boardproj")

    cards = _cards(data, "queued")
    assert cards[blocked]["workable"] is False
    assert cards[blocked]["blockers"] == [
        {"id": blocker, "title": "the blocker", "state": "queued"}]
    assert cards[blocker]["workable"] is True
    assert cards[blocker]["blockers"] == []


def test_a_task_becomes_workable_once_its_blocker_is_done(panel, conn):
    project_id = make_project(conn)
    blocker = make_task(conn, project_id, state="queued", title="the blocker")
    blocked = make_task(conn, project_id, state="queued", title="the blocked")
    link(conn, blocked=blocked, blocker=blocker)
    # The blocker travels the builder rows of the lifecycle table; the
    # guard refuses every pair that is not in it, so there is no shortcut.
    for state in ("claimed", "building", "reviewing", "done"):
        conn.execute("UPDATE tasks SET state = %s WHERE id = %s", (state, blocker))
        conn.commit()
    cookie = _login(panel.server_address[1])

    _, data = _board(panel.server_address[1], cookie, "boardproj")

    cards = _cards(data, "queued")
    assert cards[blocked]["workable"] is True
    assert cards[blocked]["blockers"] == [
        {"id": blocker, "title": "the blocker", "state": "done"}]
    assert cards[blocked]["waits_on_dead"] == []


# --- attempts and pull requests --------------------------------------------------


def test_the_latest_attempt_is_the_newest_row(panel, conn):
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="failed")
    stage_id = make_stage(conn, task_id, ordinal=2, stage_type="implementation")
    worker_id = make_worker(conn, stage_id, ordinal=1,
                            profile="implementer-small", paths=["add.py"])
    make_attempt(conn, task_id, epoch=1, attempt_no=1, outcome="fail",
                 reason="the first one")
    make_attempt(conn, task_id, epoch=2, stage_id=stage_id, worker_id=worker_id,
                 attempt_no=1, outcome="pass")
    cookie = _login(panel.server_address[1])

    _, data = _board(panel.server_address[1], cookie, "boardproj")

    card = _cards(data, "failed")[task_id]
    assert card["latest_attempt"] == {
        "stage": "implementation", "worker": 1, "attempt_no": 1,
        "outcome": "pass", "reason": None}


def test_the_pull_request_and_failure_fields_appear(panel, conn):
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="failed", pr_number=42,
                        pr_url=PR_URL, failure_reason=FAILURE_REASON)
    cookie = _login(panel.server_address[1])

    _, data = _board(panel.server_address[1], cookie, "boardproj")

    card = _cards(data, "failed")[task_id]
    assert card["pr_number"] == 42
    assert card["pr_url"] == PR_URL
    assert card["failure_reason"] == FAILURE_REASON


# --- the terminal states are bounded ---------------------------------------------


def test_done_and_cancelled_are_cut_to_the_newest_fifty(panel, conn):
    project_id = make_project(conn)
    done = [make_task(conn, project_id, state="done", title=f"done {n}")
            for n in range(55)]
    cancelled = [make_task(conn, project_id, state="cancelled",
                           title=f"cancelled {n}") for n in range(51)]
    cookie = _login(panel.server_address[1])

    _, data = _board(panel.server_address[1], cookie, "boardproj")

    assert data["counts"]["done"] == 55
    assert data["counts"]["cancelled"] == 51
    assert [task["id"] for task in data["groups"]["done"]] == \
        sorted(done, reverse=True)[:50]
    assert [task["id"] for task in data["groups"]["cancelled"]] == \
        sorted(cancelled, reverse=True)[:50]


# --- the router's own refusals ---------------------------------------------------


def test_the_board_without_a_session_is_401(panel):
    status, body = _get(panel.server_address[1], "/api/board?project=boardproj")

    assert status == 401
    assert body == {"error": "authentication required"}


def test_the_projects_route_without_a_session_is_401(panel):
    status, body = _get(panel.server_address[1], "/api/projects")

    assert status == 401
    assert body == {"error": "authentication required"}


def test_an_unknown_project_is_404(panel):
    cookie = _login(panel.server_address[1])

    status, body = _board(panel.server_address[1], cookie, "nope")

    assert status == 404
    assert body == {"ok": False, "error": "project nope is unknown"}


def test_the_board_without_a_project_is_400(panel):
    cookie = _login(panel.server_address[1])

    status, body = _get(panel.server_address[1], "/api/board", cookie)

    assert status == 400
    assert body["ok"] is False


# --- the queue alone, and nothing outbound ---------------------------------------


def test_the_board_makes_no_outbound_request(panel, conn, monkeypatch):
    """The board reads the queue only: with urllib and http.client
    unable to open anything, it still answers — Forgejo is never consulted."""
    project_id = make_project(conn)
    make_task(conn, project_id, state="queued", title="a task")
    port = panel.server_address[1]
    cookie = _login(port)

    def refuse(*args, **kwargs):
        raise AssertionError("the board made an outbound request")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(http.client, "HTTPConnection", refuse)
    monkeypatch.setattr(http.client, "HTTPSConnection", refuse)

    status, body = _raw_get(port, "/api/board?project=boardproj", cookie)

    assert status == 200
    data = json.loads(body)
    assert [task["title"] for task in data["groups"]["queued"]] == ["a task"]


# --- the event the board emits, with a numeric project ---------------------------


def _forget_events(fresh_db, *kinds) -> None:
    """Clear the named event kinds *before* the action, never after it: the
    emit is asynchronous, so a clear afterwards would delete the row under test.
    """
    assert debuglog.flush(timeout=5.0) is True, "the event writer never drained"
    connection = psycopg.connect(fresh_db)
    try:
        connection.execute("DELETE FROM events WHERE kind = ANY(%s)",
                           (list(kinds),))
        connection.commit()
    finally:
        connection.close()


def _event_projects(fresh_db, kind) -> list:
    """The ``project_id`` of every ``kind`` row, once the writer has drained."""
    assert debuglog.flush(timeout=5.0) is True, "the event writer never drained"
    connection = psycopg.connect(fresh_db)
    try:
        rows = connection.execute(
            "SELECT project_id FROM events WHERE kind = %s ORDER BY id", (kind,)
        ).fetchall()
        connection.commit()
    finally:
        connection.close()
    return [row[0] for row in rows]


def test_the_board_event_lands_with_the_numeric_project_id(panel, conn, fresh_db):
    """The board's event must reach ``events`` with the project's **id**.

    ``events.project_id`` is a bigint and AGENTS.md §9 forbids an emit failure
    reaching its caller, so the sink swallows it: emitting the slug here fails
    the cast and the event is dropped without a trace — invisible in the Debug
    view and to the live-events stream. Only driving the route and reading the
    row back can see that drop, so this guard does exactly that.
    """
    project_id = make_project(conn)
    make_task(conn, project_id, state="queued", title="a task")
    port = panel.server_address[1]
    cookie = _login(port)
    debuglog.configure_db(fresh_db)
    try:
        _forget_events(fresh_db, "board.read")

        status, _ = _board(port, cookie, "boardproj")
        projects = _event_projects(fresh_db, "board.read")
    finally:
        debuglog._reset_state()

    assert status == 200
    assert projects == [project_id], "the board's event did not land as the id"
