"""tests/test_release.py — the human's actions.

Release, requeue and cancel are the human's alone.
The database already refuses them to every role
but tomsquad_human; this file proves the two places the human
performs them — the panel's three routes and the CLI's three commands —
and that no other code path reaches them.

The queue runs against a fresh, migrated throwaway database (``fresh_db``).
The panel server runs on 127.0.0.1 with an ephemeral port and a session;
its ``deps.db()`` is pointed at that throwaway database, because
tomsquad_panel is NOLOGIN outside ``bootstrap``. The role's own
grants are proven by tests/test_queue_roles.py; here the routes, the
context manager and the JSON contract are what is under test.
"""

from __future__ import annotations

import http.client
import json
import re
import hashlib
import sys
import threading
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import cli, config, queue  # noqa: E402
from planner_panel import server  # noqa: E402
from _support import start_server  # noqa: E402,F401

PASSWORD = "panel-pass-123"
HUMAN_ACTIONS = ("release", "requeue", "cancel")
HUMAN_SQL = tuple(f"tomsquad_{name}" for name in HUMAN_ACTIONS)

# The two places the human acts. A third caller anywhere under agentctl/
# or planner_panel/ is the bug this test exists to catch.
HUMAN_CALLERS = {"agentctl/cli.py", "planner_panel/routes/tasks.py"}


# --- seeding the queue ----------------------------------------------------------


def make_project(conn, slug="panelproj") -> int:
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


def row_of(conn, task_id) -> dict:
    columns = ("state", "released_at", "claimed_by", "claim_epoch",
               "lease_expires_at", "reclaims", "failure_reason")
    names = ", ".join(columns)
    row = conn.execute(f"SELECT {names} FROM tasks WHERE id = %s", (task_id,)).fetchone()
    conn.commit()
    return dict(zip(columns, row))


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


def _request(port, method, path, *, body=None, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        return response.status, dict(response.getheaders()), data
    finally:
        connection.close()


def _login(port) -> str:
    status, headers, _ = _request(
        port, "POST", "/api/login",
        body=json.dumps({"password": PASSWORD}).encode(),
        headers={"Content-Type": "application/json",
                 "X-Requested-With": "tomsquad"})
    assert status == 200
    for name, value in headers.items():
        if name.lower() == "set-cookie" and value.startswith("tomsquad_session="):
            return value.split(";")[0]
    raise AssertionError("no session cookie")


def _action(port, task_id, action, *, cookie=None, header=True):
    headers = {}
    if cookie is not None:
        headers["Cookie"] = cookie
    if header:
        headers["X-Requested-With"] = "tomsquad"
    status, _, body = _request(
        port, "POST", f"/api/tasks/{task_id}/{action}", headers=headers)
    return status, (json.loads(body) if body else None)


# --- release ---------------------------------------------------------------------


def test_release_moves_a_parked_task_to_queued_and_stamps_released_at(panel, conn):
    task_id = make_task(conn, make_project(conn))
    cookie = _login(panel.server_address[1])

    queue.approve(conn, task_id, "panel")

    status, body = _action(panel.server_address[1], task_id, "release", cookie=cookie)

    assert status == 200
    assert body == {"ok": True}
    row = row_of(conn, task_id)
    assert row["state"] == "queued"
    assert row["released_at"] is not None


def test_release_is_refused_with_409_when_the_task_is_not_parked(panel, conn):
    task_id = make_task(conn, make_project(conn), state="queued")
    cookie = _login(panel.server_address[1])

    status, body = _action(panel.server_address[1], task_id, "release", cookie=cookie)

    assert status == 409
    assert body == {"ok": False, "error": f"Task {task_id} is queued"}
    assert row_of(conn, task_id)["state"] == "queued"


def test_a_second_release_is_refused_with_409(panel, conn):
    task_id = make_task(conn, make_project(conn))
    port = panel.server_address[1]
    cookie = _login(port)

    queue.approve(conn, task_id, "panel")

    assert _action(port, task_id, "release", cookie=cookie)[0] == 200
    status, body = _action(port, task_id, "release", cookie=cookie)

    assert status == 409
    assert body == {"ok": False, "error": f"Task {task_id} is queued"}


# --- requeue ---------------------------------------------------------------------


def test_requeue_moves_a_failed_task_to_queued_and_clears_the_claim(panel, conn):
    task_id = make_task(
        conn, make_project(conn), state="failed", claimed_by="builder-1",
        claim_epoch=4, lease_expires_at="2030-01-01T00:00:00Z", reclaims=2,
        failure_reason="green: tests 2 < red 5")
    cookie = _login(panel.server_address[1])

    status, body = _action(panel.server_address[1], task_id, "requeue", cookie=cookie)

    assert status == 200
    assert body == {"ok": True}
    row = row_of(conn, task_id)
    assert row["state"] == "queued"
    assert row["claimed_by"] is None
    assert row["lease_expires_at"] is None
    assert row["failure_reason"] is None
    assert row["reclaims"] == 0


def test_requeue_is_refused_with_409_when_the_task_is_not_failed(panel, conn):
    task_id = make_task(conn, make_project(conn), state="queued")

    status, body = _action(panel.server_address[1], task_id, "requeue",
                           cookie=_login(panel.server_address[1]))

    assert status == 409
    assert body == {"ok": False, "error": f"Task {task_id} is queued"}


# --- cancel ----------------------------------------------------------------------


@pytest.mark.parametrize("state", ["parked", "queued", "failed", "reviewing"])
def test_cancel_works_from_every_state_the_human_may_cancel(panel, conn, state):
    task_id = make_task(conn, make_project(conn), state=state)

    status, body = _action(panel.server_address[1], task_id, "cancel",
                           cookie=_login(panel.server_address[1]))

    assert status == 200
    # A cancel names the Tasks now waiting on the cancelled one; none here.
    assert body == {"ok": True, "waiting": []}
    assert row_of(conn, task_id)["state"] == "cancelled"


@pytest.mark.parametrize("state", ["building", "claimed", "done"])
def test_cancel_is_refused_with_409_from_a_state_the_human_may_not_cancel(panel, conn, state):
    task_id = make_task(conn, make_project(conn), state=state)

    status, body = _action(panel.server_address[1], task_id, "cancel",
                           cookie=_login(panel.server_address[1]))

    assert status == 409
    if state in ("building", "claimed"):
        # A running Task is stopped, not cancelled: the answer offers the Stop
        # Request for the epoch the queue holds, not a bare refusal.
        epoch = conn.execute("SELECT claim_epoch FROM tasks WHERE id = %s",
                             (task_id,)).fetchone()[0]
        conn.commit()
        assert body["ok"] is False and body["stop"] == {"epoch": epoch}
        assert body["error"].startswith(f"Task {task_id} is {state} — a running"
                                        f" Task is stopped, not cancelled")
    else:
        assert body == {"ok": False, "error": f"Task {task_id} is {state}"}
    assert row_of(conn, task_id)["state"] == state


# --- the router's own refusals ---------------------------------------------------


def test_an_action_without_a_session_is_401(panel, conn):
    task_id = make_task(conn, make_project(conn))

    status, _ = _action(panel.server_address[1], task_id, "release")

    assert status == 401
    assert row_of(conn, task_id)["state"] == "parked"


def test_an_action_without_the_custom_header_is_403(panel, conn):
    task_id = make_task(conn, make_project(conn))
    port = panel.server_address[1]

    status, _ = _action(port, task_id, "release", cookie=_login(port), header=False)

    assert status == 403
    assert row_of(conn, task_id)["state"] == "parked"


def test_an_action_on_an_unknown_task_is_404(panel):
    status, body = _action(panel.server_address[1], 999999, "release",
                           cookie=_login(panel.server_address[1]))

    assert status == 404
    assert body["ok"] is False


# --- the CLI ---------------------------------------------------------------------


@pytest.fixture()
def run_cli(fresh_db, capsys):
    """`agentctl <action> <id>` against the throwaway database."""

    def run(*argv):
        code = cli.main(list(argv), connect=lambda: psycopg.connect(fresh_db))
        return code, capsys.readouterr().out

    return run


def test_cli_releases_a_parked_task(run_cli, conn):
    task_id = make_task(conn, make_project(conn))

    queue.approve(conn, task_id, "panel")

    code, _ = run_cli("release", str(task_id))

    assert code == 0
    assert row_of(conn, task_id)["state"] == "queued"


def test_cli_requeues_a_failed_task(run_cli, conn):
    task_id = make_task(conn, make_project(conn), state="failed",
                        claimed_by="builder-1", lease_expires_at="2030-01-01T00:00:00Z")

    code, _ = run_cli("requeue", str(task_id))

    assert code == 0
    row = row_of(conn, task_id)
    assert row["state"] == "queued"
    assert row["claimed_by"] is None
    assert row["lease_expires_at"] is None


def test_cli_cancels_a_parked_task(run_cli, conn):
    task_id = make_task(conn, make_project(conn))

    code, _ = run_cli("cancel", str(task_id))

    assert code == 0
    assert row_of(conn, task_id)["state"] == "cancelled"


def test_cli_reports_the_state_when_the_action_does_not_apply(run_cli, conn):
    task_id = make_task(conn, make_project(conn), state="queued")

    code, out = run_cli("release", str(task_id))

    assert code == 1
    assert f"Task {task_id} is queued" in out
    assert row_of(conn, task_id)["state"] == "queued"


def test_cli_reports_an_unknown_task(run_cli):
    code, out = run_cli("cancel", "999999")

    assert code == 1
    assert "999999" in out


# --- nothing else may perform them ------------------------------------------------


def _package_modules():
    for base in (ROOT / "agentctl", ROOT / "planner_panel"):
        for path in sorted(base.rglob("*.py")):
            if "migrations" in path.parts or "__pycache__" in path.parts:
                continue
            yield path


def test_no_module_but_queue_names_the_human_sql_functions():
    """The queue grants tomsquad_release, tomsquad_requeue and tomsquad_cancel to
    tomsquad_human alone; queue.py composes their names and is the only
    module that may — an agent loop naming one would fail here."""
    elsewhere = {}
    for path in _package_modules():
        relative = path.relative_to(ROOT).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        for name in HUMAN_SQL:
            if name in text and relative != "agentctl/queue.py":
                elsewhere.setdefault(name, []).append(relative)
    assert elsewhere == {}


def test_the_human_actions_are_reached_only_from_the_panel_and_the_cli():
    """A text scan: no loop, timer or agent module calls queue.release,
    queue.requeue or queue.cancel."""
    callers = set()
    pattern = re.compile(r"queue\.(?:release|requeue|cancel)\b")
    for path in _package_modules():
        if pattern.search(path.read_text(encoding="utf-8", errors="replace")):
            callers.add(path.relative_to(ROOT).as_posix())
    assert callers == HUMAN_CALLERS


# --- The release basis record ----------------------------------------------------
#
# `tomsquad_release(task, actor)` records the release and grants nothing: one
# insert-only row naming the surface the function was called from, the time of
# that release, the sha256 of the ordered plan and a snapshot of it. A refused
# release writes none, a requeue leaves the first unchanged, no service role may
# insert, update or delete a row, and the requirement/decision id columns stay
# empty because no write path supplies one.
#
# The plan is read from `task_stages` and `task_workers`, ordered by their own
# ordinals, exactly as task 29 held it: test/testwriter-security,
# implementation/implementer-small, report/reviewer+reporter.

BASIS_STAGES = (
    ("test", ["testwriter-security"]),
    ("implementation", ["implementer-small"]),
    ("report", ["reviewer", "reporter"]),
)

BASIS_PLAN = [
    {"type": stage_type, "workers": list(workers)}
    for stage_type, workers in BASIS_STAGES
]

BASIS_COLUMNS = ("task_id", "actor", "released_at", "plan_sha256", "plan",
                 "requirement_ids", "decision_ids")


def make_plan(conn, task_id, stages=BASIS_STAGES) -> None:
    """The Task's ordered Stages and their Workers, as the Planner files them."""
    for ordinal, (stage_type, workers) in enumerate(stages, start=1):
        stage_id = conn.execute(
            "INSERT INTO task_stages (task_id, ordinal, type)"
            " VALUES (%s, %s, %s) RETURNING id",
            (task_id, ordinal, stage_type),
        ).fetchone()[0]
        for worker_ordinal, profile in enumerate(workers, start=1):
            conn.execute(
                "INSERT INTO task_workers (stage_id, ordinal, profile)"
                " VALUES (%s, %s, %s)",
                (stage_id, worker_ordinal, profile),
            )
    conn.commit()


def basis_rows(conn, task_id) -> list[dict]:
    """Every task_releases row for the Task, oldest first."""
    rows = conn.execute(
        f"SELECT {', '.join(BASIS_COLUMNS)} FROM task_releases"
        " WHERE task_id = %s ORDER BY released_at",
        (task_id,),
    ).fetchall()
    conn.commit()
    return [dict(zip(BASIS_COLUMNS, row)) for row in rows]


def release_as(conn, task_id, actor):
    """Call the human's own function as the role that holds it."""
    conn.execute("SET ROLE tomsquad_panel")
    try:
        return conn.execute(
            "SELECT tomsquad_release(%s, %s)", (task_id, actor)
        ).fetchone()[0]
    finally:
        conn.commit()
        conn.execute("RESET ROLE")


def test_a_granted_release_writes_one_basis_row(conn):
    """One row, the surface it was called from, the time, the plan and its hash."""
    task_id = make_task(conn, make_project(conn))
    make_plan(conn, task_id)

    queue.approve(conn, task_id, "panel")

    assert release_as(conn, task_id, "panel") is True

    rows = basis_rows(conn, task_id)
    assert len(rows) == 1, rows
    row = rows[0]
    assert row["actor"] == "panel"
    assert row["released_at"] is not None
    assert re.fullmatch(r"[0-9a-f]{64}", row["plan_sha256"]), row["plan_sha256"]
    assert row["plan"] == BASIS_PLAN
    assert row["requirement_ids"] == [] and row["decision_ids"] == []
    # The hash is the sha256 of the canonical text —
    # `<type>:<worker>,<worker>` per Stage in ordinal order, joined by `;` —
    # so a reader recomputes it from task_stages/task_workers (or from this
    # snapshot's own order) without trusting the function that wrote it.
    canonical = ";".join(
        f"{stage['type']}:" + ",".join(str(worker) for worker in stage["workers"])
        for stage in row["plan"])
    assert hashlib.sha256(canonical.encode("utf-8")).hexdigest() == row["plan_sha256"]
    assert row_of(conn, task_id)["state"] == "queued"


def test_a_refused_release_writes_no_basis_row(conn):
    """A Task that is no longer parked is refused and the first row is untouched."""
    task_id = make_task(conn, make_project(conn))
    make_plan(conn, task_id)
    queue.approve(conn, task_id, "panel")
    assert release_as(conn, task_id, "panel") is True
    before = basis_rows(conn, task_id)
    assert len(before) == 1

    assert release_as(conn, task_id, "panel") is False

    assert basis_rows(conn, task_id) == before


def test_a_requeue_keeps_the_basis_row(conn):
    """Release, fail, requeue (task 28's shape): the first release stays the record."""
    task_id = make_task(conn, make_project(conn))
    make_plan(conn, task_id)
    queue.approve(conn, task_id, "panel")
    assert release_as(conn, task_id, "panel") is True
    before = basis_rows(conn, task_id)
    assert len(before) == 1

    # The builder's own path to `failed`, exactly as the lifecycle table allows
    # it; the release row is not the builder's to change.
    conn.execute("SET ROLE tomsquad_builder")
    conn.execute(
        "UPDATE tasks SET state = 'claimed', claimed_by = 'builder-1',"
        " claim_epoch = 1 WHERE id = %s", (task_id,))
    conn.execute("UPDATE tasks SET state = 'building' WHERE id = %s", (task_id,))
    conn.execute("UPDATE tasks SET state = 'failed' WHERE id = %s", (task_id,))
    conn.commit()
    conn.execute("RESET ROLE")

    # The queue's own requeue, not a hand UPDATE of the state column.
    assert queue.requeue(conn, task_id, "panel") is True

    assert basis_rows(conn, task_id) == before
    # `tasks.released_at` is "last entry into queued" and moves with the requeue;
    # the basis row's own time does not.
    assert row_of(conn, task_id)["released_at"] > before[0]["released_at"]


def test_the_basis_row_is_immutable(conn):
    """The panel holds no UPDATE/DELETE, and the owner's are refused by the trigger."""
    task_id = make_task(conn, make_project(conn))
    make_plan(conn, task_id)
    queue.approve(conn, task_id, "panel")
    assert release_as(conn, task_id, "panel") is True
    before = basis_rows(conn, task_id)
    assert len(before) == 1

    # The panel's role: the privileges are absent, so the statement is refused
    # before any row is touched.
    conn.execute("SET ROLE tomsquad_panel")
    with pytest.raises(psycopg.Error):
        conn.execute(
            "UPDATE task_releases SET actor = 'cli' WHERE task_id = %s", (task_id,))
    conn.rollback()
    conn.execute("SET ROLE tomsquad_panel")
    with pytest.raises(psycopg.Error):
        conn.execute("DELETE FROM task_releases WHERE task_id = %s", (task_id,))
    conn.rollback()
    conn.execute("RESET ROLE")

    # Even the owner, who may do anything, is refused: the row is insert-only.
    with pytest.raises(psycopg.Error):
        conn.execute(
            "UPDATE task_releases SET actor = 'cli' WHERE task_id = %s", (task_id,))
    conn.rollback()
    with pytest.raises(psycopg.Error):
        conn.execute("DELETE FROM task_releases WHERE task_id = %s", (task_id,))
    conn.rollback()

    assert basis_rows(conn, task_id) == before


def test_the_planner_and_the_builder_cannot_insert_a_basis_row(conn):
    """No service role holds INSERT: the release function is the only writer."""
    task_id = make_task(conn, make_project(conn))
    insert = (
        "INSERT INTO task_releases (task_id, actor, released_at, plan_sha256, plan)"
        " VALUES (%s, 'panel', now(), %s, '[]'::jsonb)"
    )
    for role in ("tomsquad_planner", "tomsquad_builder"):
        conn.execute(f"SET ROLE {role}")
        with pytest.raises(psycopg.Error):
            conn.execute(insert, (task_id, "0" * 64))
        conn.rollback()
        conn.execute("RESET ROLE")

    assert basis_rows(conn, task_id) == []
    # And the row the release function writes is the only shape there is: the
    # id columns hold their empty default and no role may fill them in.
    for role in ("tomsquad_planner", "tomsquad_builder", "tomsquad_panel"):
        assert conn.execute(
            "SELECT has_table_privilege(%s, 'task_releases', 'INSERT')", (role,)
        ).fetchone()[0] is False
        assert conn.execute(
            "SELECT has_table_privilege(%s, 'task_releases', 'UPDATE')", (role,)
        ).fetchone()[0] is False
        assert conn.execute(
            "SELECT has_table_privilege(%s, 'task_releases', 'DELETE')", (role,)
        ).fetchone()[0] is False
        assert conn.execute(
            "SELECT has_table_privilege(%s, 'task_releases', 'TRUNCATE')", (role,)
        ).fetchone()[0] is False
    conn.commit()


def test_the_signature_is_unchanged_and_ids_have_no_producer(conn):
    """`tomsquad_release(task bigint, actor text) RETURNS boolean` — no id parameter."""
    task_id = make_task(conn, make_project(conn))
    make_plan(conn, task_id)
    queue.approve(conn, task_id, "panel")
    assert release_as(conn, task_id, "panel") is True

    signatures = conn.execute(
        "SELECT pg_get_function_arguments(oid), pg_get_function_result(oid),"
        " prosecdef FROM pg_proc"
        " WHERE proname = 'tomsquad_release'"
        " AND pronamespace = 'public'::regnamespace"
    ).fetchall()
    conn.commit()
    assert signatures == [("task bigint, actor text", "boolean", True)]

    # No producer for either id column: no function parameter names one, the
    # columns default to the empty array on every row the function writes, and
    # no role but the function can insert a row at all.
    assert conn.execute(
        "SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace"
        " AND (proargnames @> ARRAY['requirement_ids']"
        "      OR proargnames @> ARRAY['decision_ids'])"
    ).fetchone()[0] == 0
    row = basis_rows(conn, task_id)
    conn.commit()
    assert len(row) == 1
    assert row[0]["requirement_ids"] == [] and row[0]["decision_ids"] == []
    defaults = {
        name: (default, nullable)
        for name, default, nullable in conn.execute(
            "SELECT column_name, column_default, is_nullable"
            " FROM information_schema.columns"
            " WHERE table_schema = 'public' AND table_name = 'task_releases'"
        ).fetchall()
    }
    conn.commit()
    for name in ("requirement_ids", "decision_ids"):
        assert defaults[name][1] == "NO", defaults
        assert defaults[name][0] in ("'{}'::text[]", "ARRAY[]::text[]"), defaults
