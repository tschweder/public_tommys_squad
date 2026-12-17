"""tests/test_task_metrics.py — per-Task metrics.

"How did the last fifty Tasks go?" is answered from the queue's own columns:
``tasks`` and ``attempts`` are written as the work happens, so the
answer is a query, not a log parse. This module covers ``agentctl/metrics.py``
and its route, ``GET /api/metrics?project=<slug>&limit=<n>``, in exactly
the shape the *Panel views* contract gives it — and the shape the built view
(``planner_panel/public/view-metrics.js``) renders: a summary line above a
table, one row per Task, newest first, no chart.

Metrics read columns; they never parse a log, a blob or a model's text, and the
route reads nothing but the database. The last tests here prove that: with
every outbound request and every read under the debug root refused, the route
still answers, and an event row full of invented numbers changes nothing.

The queue runs against a fresh, migrated throwaway database (``fresh_db``); the
panel server runs on 127.0.0.1 with an ephemeral port and a session, with
``deps.db()`` pointed at that throwaway database, as test_task_view.py's does
(``tomsquad_panel`` is NOLOGIN outside ``bootstrap``).
"""

from __future__ import annotations

import builtins
import datetime as dt
import http.client
import json
import os
import socket
import sys
import threading
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pytest
import psycopg

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import config, debuglog, metrics  # noqa: E402
from planner_panel import server  # noqa: E402
from _support import _raw_get, _reset_sink, start_server  # noqa: E402,F401

PASSWORD = "panel-pass-123"

# The keys one Task row carries for the metrics. ``cost`` and ``unpriced`` are
# added to the same row by the cost estimate — so these keys must all be
# present, and the row may carry more.
METRIC_KEYS = {"id", "title", "state", "executions", "model_attempts",
               "infra_attempts", "wall_time_s", "tokens_in", "tokens_out",
               "tests_red", "tests_green", "models", "last_failure_gate"}

# The states a Task must have reached to be listed.
LISTED_STATES = ("reviewing", "done", "failed", "cancelled")

BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def at(seconds: float) -> datetime:
    """A time ``seconds`` after the fixed base the seeds use."""
    return BASE + dt.timedelta(seconds=seconds)


# --- seeding the queue ----------------------------------------------------------


def make_project(conn, slug="metrics") -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s) RETURNING id",
        (slug, "tommy", f"{slug}-repo"),
    ).fetchone()[0]
    conn.commit()
    return project_id


def make_task(conn, project_id, state="done", **fields) -> int:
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


def make_attempt(conn, task_id, *, epoch=1, attempt_no=1, stage_id=None,
                 worker_id=None, outcome="pass", reason=None, started=None,
                 finished=None, **facts) -> int:
    columns = {"task_id": task_id, "epoch": epoch, "stage_id": stage_id,
               "worker_id": worker_id, "attempt_no": attempt_no,
               "outcome": outcome, "reason": reason,
               "started_at": started or at(0), "finished_at": finished}
    columns.update(facts)
    names = ", ".join(columns)
    placeholders = ", ".join(["%s"] * len(columns))
    attempt_id = conn.execute(
        f"INSERT INTO attempts ({names}) VALUES ({placeholders}) RETURNING id",
        tuple(columns.values()),
    ).fetchone()[0]
    conn.commit()
    return attempt_id


def one_task(conn, project_id, **fields) -> int:
    """A listed Task with one passing attempt, at ``BASE``."""
    task_id = make_task(conn, project_id, claimed_at=at(0), **fields)
    make_attempt(conn, task_id, outcome="pass", started=at(0), finished=at(60))
    return task_id


def rows_for(conn, project=None, **kwargs) -> list[dict]:
    return metrics.task_metrics(conn, project=project, **kwargs)


def by_id(rows) -> dict:
    return {row["id"]: row for row in rows}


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


# --- what is listed, and in what order ------------------------------------------


def test_only_the_tasks_that_reached_a_listed_state_come_back(conn):
    """A Task still parked, queued, claimed or building is not listed yet."""
    project_id = make_project(conn)
    listed = {}
    for index, state in enumerate(LISTED_STATES):
        listed[state] = one_task(conn, project_id, state=state,
                                 title=f"a {state} task", updated_at=at(index))
    for index, state in enumerate(("parked", "queued", "claimed", "building")):
        make_task(conn, project_id, state=state, title=f"a {state} task",
                  updated_at=at(100 + index))

    rows = rows_for(conn)

    assert sorted(row["id"] for row in rows) == sorted(listed.values())
    assert {row["state"] for row in rows} == set(LISTED_STATES)


def test_the_tasks_come_back_newest_first(conn):
    """Newest first: the Task whose last state change is the most recent."""
    project_id = make_project(conn)
    oldest = one_task(conn, project_id, title="oldest", updated_at=at(10))
    middle = one_task(conn, project_id, title="middle", updated_at=at(20))
    newest = one_task(conn, project_id, title="newest", updated_at=at(30))

    rows = rows_for(conn)

    assert [row["id"] for row in rows] == [newest, middle, oldest]


def test_limit_bounds_the_list_and_is_clamped_to_one_and_five_hundred(conn):
    """``limit`` selects the last N Tasks; 1…500 bounds it (the contract)."""
    project_id = make_project(conn)
    ids = [one_task(conn, project_id, title=f"task {n}", updated_at=at(n))
           for n in range(1, 5)]           # newest is ids[3]

    assert [row["id"] for row in rows_for(conn)] == list(reversed(ids))
    assert [row["id"] for row in rows_for(conn, limit=2)] == [ids[3], ids[2]]
    # Out of bounds is clamped, never a silent whole-table read and never an
    # error: a listing endpoint bounds what one answer can cost.
    assert [row["id"] for row in rows_for(conn, limit=0)] == [ids[3]]
    assert [row["id"] for row in rows_for(conn, limit=-7)] == [ids[3]]
    assert [row["id"] for row in rows_for(conn, limit=9999)] == list(reversed(ids))
    assert [row["id"] for row in rows_for(conn, limit=1)] == [ids[3]]


def test_project_narrows_the_list_to_one_slug(conn):
    first = make_project(conn, slug="alpha")
    second = make_project(conn, slug="beta")
    mine = one_task(conn, first, title="alpha task", updated_at=at(1))
    theirs = one_task(conn, second, title="beta task", updated_at=at(2))

    assert [row["id"] for row in rows_for(conn, project="alpha")] == [mine]
    assert [row["id"] for row in rows_for(conn, project="beta")] == [theirs]
    # No project at all means every project (the contract).
    assert {row["id"] for row in rows_for(conn)} == {mine, theirs}


# --- attempts, executions, tokens, wall time ------------------------------------


def test_model_and_infrastructure_attempts_are_counted_apart(conn):
    """The attempts' own outcomes split them: pass and fail are model
    attempts, infra_error is an infrastructure attempt."""
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="failed", claimed_at=at(0))
    make_attempt(conn, task_id, attempt_no=1, outcome="pass",
                 started=at(0), finished=at(10))
    make_attempt(conn, task_id, attempt_no=2, outcome="fail",
                 reason="red: no failing test", started=at(10), finished=at(20))
    make_attempt(conn, task_id, attempt_no=3, outcome="infra_error",
                 reason="infra: SandboxError: gone", started=at(20),
                 finished=at(30))
    make_attempt(conn, task_id, attempt_no=4, outcome="infra_error",
                 reason="infra: InfraError: unreachable", started=at(30),
                 finished=at(40))

    row = by_id(rows_for(conn))[task_id]

    assert row["model_attempts"] == 2
    assert row["infra_attempts"] == 2


def test_a_task_with_two_executions_counts_both(conn):
    """One execution is one claim epoch: two epochs, two."""
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="failed", claimed_at=at(0),
                        claim_epoch=2)
    make_attempt(conn, task_id, epoch=1, attempt_no=1, outcome="fail",
                 reason="green: tests 2 < red 5", started=at(0), finished=at(30))
    make_attempt(conn, task_id, epoch=2, attempt_no=1, outcome="pass",
                 started=at(60), finished=at(90))

    row = by_id(rows_for(conn))[task_id]

    assert row["executions"] == 2
    assert row["model_attempts"] == 2


def test_tokens_are_summed_per_task(conn):
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="done", claimed_at=at(0))
    make_attempt(conn, task_id, epoch=1, attempt_no=1, outcome="fail",
                 reason="red: no failing test", started=at(0), finished=at(10),
                 tokens_in=100, tokens_out=20)
    make_attempt(conn, task_id, epoch=2, attempt_no=1, outcome="pass",
                 started=at(20), finished=at(30), tokens_in=250, tokens_out=40)

    row = by_id(rows_for(conn))[task_id]

    assert (row["tokens_in"], row["tokens_out"]) == (350, 60)


def test_wall_time_runs_from_claimed_at_to_the_last_attempts_finish(conn):
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="done", claimed_at=at(0))
    make_attempt(conn, task_id, attempt_no=1, outcome="pass",
                 started=at(10), finished=at(90))
    make_attempt(conn, task_id, attempt_no=2, outcome="pass",
                 started=at(90), finished=at(300))

    row = by_id(rows_for(conn))[task_id]

    assert row["wall_time_s"] == 300.0


def test_wall_time_is_null_while_no_attempt_has_finished(conn):
    """A Task listed after a reclaim whose attempts never closed has no wall
    time to report — null, never a guess."""
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="failed", claimed_at=at(0))
    make_attempt(conn, task_id, outcome="running", started=at(10))

    row = by_id(rows_for(conn))[task_id]

    assert row["wall_time_s"] is None


def test_the_models_are_the_ids_the_attempts_recorded(conn):
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="done", claimed_at=at(0))
    make_attempt(conn, task_id, attempt_no=1, outcome="pass",
                 started=at(0), finished=at(10), model_id="zz-model")
    make_attempt(conn, task_id, attempt_no=2, outcome="pass",
                 started=at(10), finished=at(20), model_id="aa-model")
    make_attempt(conn, task_id, attempt_no=3, outcome="pass",
                 started=at(20), finished=at(30), model_id="zz-model")

    row = by_id(rows_for(conn))[task_id]

    assert row["models"] == ["aa-model", "zz-model"]


# --- the red and green runs -----------------------------------------------------


def test_the_test_counts_come_from_the_stages_that_ran_the_acceptance(conn):
    """The red run is the test Stage's own accepted acceptance run and the
    green run is the implementation Stage's last Worker's."""
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="done", claimed_at=at(0))
    test_stage = make_stage(conn, task_id, ordinal=1, stage_type="test")
    make_attempt(conn, task_id, attempt_no=1, outcome="pass", stage_id=test_stage,
                 started=at(0), finished=at(60), tests_total=5, tests_failed=3,
                 tests_errors=1, tests_skipped=0)
    impl_stage = make_stage(conn, task_id, ordinal=2, stage_type="implementation")
    make_attempt(conn, task_id, attempt_no=1, outcome="pass", stage_id=impl_stage,
                 started=at(60), finished=at(120), tests_total=12,
                 tests_failed=0, tests_errors=0, tests_skipped=2)
    report_stage = make_stage(conn, task_id, ordinal=3, stage_type="report")
    make_attempt(conn, task_id, attempt_no=1, outcome="pass", stage_id=report_stage,
                 started=at(120), finished=at(150))

    row = by_id(rows_for(conn))[task_id]

    assert row["tests_red"] == {"total": 5, "failed": 3, "errors": 1}
    assert row["tests_green"] == {"total": 12, "failed": 0, "errors": 0}


def test_a_task_whose_green_run_was_refused_answers_null_not_zero(conn):
    """A Task that failed the green gate has no green run: the numbers of the
    report that gate refused are not a green run, so the answer is null —
    never 0/0 — and ``last_failure_gate`` names the gate that refused it."""
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="failed", claimed_at=at(0))
    test_stage = make_stage(conn, task_id, ordinal=1, stage_type="test")
    make_attempt(conn, task_id, attempt_no=1, outcome="pass", stage_id=test_stage,
                 started=at(0), finished=at(60), tests_total=5, tests_failed=3,
                 tests_errors=1)
    impl_stage = make_stage(conn, task_id, ordinal=2, stage_type="implementation")
    make_attempt(conn, task_id, attempt_no=1, outcome="fail", stage_id=impl_stage,
                 reason="green: tests 2 < red 5", started=at(60), finished=at(120),
                 tests_total=12, tests_failed=2, tests_errors=0)

    row = by_id(rows_for(conn))[task_id]

    assert row["tests_red"] == {"total": 5, "failed": 3, "errors": 1}
    assert row["tests_green"] is None
    assert row["last_failure_gate"] == "green"


def test_the_last_failure_gate_is_the_last_failed_attempts_gate(conn):
    """The gate is written on the attempt's reason as "<gate>: <detail>",
    and the last failure is the newest failed attempt."""
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="failed", claimed_at=at(0))
    make_attempt(conn, task_id, attempt_no=1, outcome="fail",
                 reason="red: no failing test", started=at(0), finished=at(10))
    make_attempt(conn, task_id, attempt_no=2, outcome="fail",
                 reason="green: tests 2 < red 5", started=at(10), finished=at(20))
    make_attempt(conn, task_id, attempt_no=3, outcome="pass",
                 started=at(20), finished=at(30))

    row = by_id(rows_for(conn))[task_id]

    assert row["last_failure_gate"] == "green"


def test_a_task_that_never_failed_names_no_gate(conn):
    project_id = make_project(conn)
    task_id = one_task(conn, project_id, state="done")

    row = by_id(rows_for(conn))[task_id]

    assert row["last_failure_gate"] is None


# --- the summary line -----------------------------------------------------------


def test_the_summary_counts_the_states_the_median_and_the_tokens(conn):
    project_id = make_project(conn)
    # Four Tasks, one attempt each, so every number is exact:
    #   walls 300, 600, 900, 1200 s → median 750 s = 12.5 min
    #   attempts 4 over 4 Tasks → 1.0 per Task
    #   tokens 120 + 240 + 360 + 0 → 720
    for state, span, tokens, outcome, reason in (
            ("done", 300, (100, 20), "pass", None),
            ("done", 600, (200, 40), "pass", None),
            ("failed", 900, (300, 60), "fail", "green: tests 2 < red 5"),
            ("cancelled", 1200, (0, 0), "infra_error", "infra: InfraError: gone")):
        task_id = make_task(conn, project_id, state=state, claimed_at=at(0))
        make_attempt(conn, task_id, outcome=outcome, reason=reason,
                     started=at(0), finished=at(span),
                     tokens_in=tokens[0], tokens_out=tokens[1])

    rows = rows_for(conn)
    line = metrics.summary(rows)

    assert line == ("4 Tasks: 2 green, 1 failed, 1 cancelled; median 12.5 min;"
                    " 1.0 attempts per Task; 720 tokens")


def test_the_summary_of_nothing_is_a_line_of_zeroes():
    assert metrics.summary([]) == ("0 Tasks: 0 green, 0 failed, 0 cancelled;"
                                   " median 0.0 min; 0.0 attempts per Task;"
                                   " 0 tokens")


def test_the_summary_ignores_the_wall_time_of_a_task_that_has_none(conn):
    """The median is over the Tasks that have a wall time; a Task with none
    neither contributes nor zeroes the median."""
    project_id = make_project(conn)
    for span in (600, 1200):
        task_id = make_task(conn, project_id, state="done", claimed_at=at(0))
        make_attempt(conn, task_id, outcome="pass", started=at(0),
                     finished=at(span))
    open_task = make_task(conn, project_id, state="failed", claimed_at=at(0))
    make_attempt(conn, open_task, outcome="running", started=at(0))

    line = metrics.summary(rows_for(conn))

    assert "median 15.0 min" in line


# --- the route ------------------------------------------------------------------


def shape_task(conn, project_id) -> int:
    """One Task carrying a value in every column the row answers."""
    task_id = make_task(conn, project_id, state="failed", title="a rich task",
                        claimed_at=at(0), claim_epoch=2, updated_at=at(500),
                        failure_reason="green: tests 2 < red 5",
                        pr_number=42, branch="task/9")
    test_stage = make_stage(conn, task_id, ordinal=1, stage_type="test")
    impl_stage = make_stage(conn, task_id, ordinal=2, stage_type="implementation")
    make_attempt(conn, task_id, epoch=1, attempt_no=1, outcome="pass",
                 stage_id=test_stage, started=at(0), finished=at(60),
                 tests_total=5, tests_failed=3, tests_errors=1,
                 tokens_in=100, tokens_out=20, model_id="fake-model")
    make_attempt(conn, task_id, epoch=1, attempt_no=2, outcome="infra_error",
                 stage_id=impl_stage, reason="infra: SandboxError: gone",
                 started=at(60), finished=at(120), tokens_in=30, tokens_out=10,
                 model_id="fake-model")
    make_attempt(conn, task_id, epoch=2, attempt_no=1, outcome="pass",
                 stage_id=impl_stage, started=at(200), finished=at(500),
                 tests_total=12, tests_failed=0, tests_errors=0,
                 tokens_in=200, tokens_out=40, model_id="other-model")
    return task_id


def test_the_route_answers_the_summary_and_one_row_per_task(panel, conn):
    project_id = make_project(conn)
    task_id = shape_task(conn, project_id)
    port = panel.server_address[1]
    cookie = _login(port)

    status, data = _get(port, "/api/metrics", cookie)

    assert status == 200
    # The failed Tasks by group: model, infrastructure, and the hint
    # "possible Specification problem" beside them.
    assert set(data) == {"summary", "tasks", "failures"}
    assert data["summary"] == metrics.summary(
        metrics.task_metrics(conn, project="metrics"))
    assert data["failures"] == metrics.failures(
        metrics.task_metrics(conn, project="metrics"))
    assert [row["id"] for row in data["tasks"]] == [task_id]
    row = data["tasks"][0]
    assert METRIC_KEYS <= set(row)
    assert row["id"] == task_id
    assert row["title"] == "a rich task"
    assert row["state"] == "failed"
    assert row["executions"] == 2
    assert row["model_attempts"] == 2
    assert row["infra_attempts"] == 1
    assert row["wall_time_s"] == 500.0
    assert (row["tokens_in"], row["tokens_out"]) == (330, 70)
    assert row["tests_red"] == {"total": 5, "failed": 3, "errors": 1}
    assert row["tests_green"] == {"total": 12, "failed": 0, "errors": 0}
    assert row["models"] == ["fake-model", "other-model"]
    assert row["last_failure_gate"] == "infra"


def test_the_route_honours_project_and_limit(panel, conn):
    first = make_project(conn, slug="alpha")
    second = make_project(conn, slug="beta")
    older = one_task(conn, first, title="older", updated_at=at(1))
    newer = one_task(conn, first, title="newer", updated_at=at(2))
    other = one_task(conn, second, title="elsewhere", updated_at=at(3))
    port = panel.server_address[1]
    cookie = _login(port)

    status, scoped = _get(port, "/api/metrics?project=alpha", cookie)
    _, limited = _get(port, "/api/metrics?project=alpha&limit=1", cookie)
    _, all_projects = _get(port, "/api/metrics", cookie)

    assert status == 200
    assert [row["id"] for row in scoped["tasks"]] == [newer, older]
    assert [row["id"] for row in limited["tasks"]] == [newer]
    assert [row["id"] for row in all_projects["tasks"]] == [other, newer, older]


def test_an_unknown_project_is_404_with_ok_false(panel, conn):
    """A slug no project has is refused, exactly as the board refuses it."""
    make_project(conn, slug="alpha")
    port = panel.server_address[1]
    cookie = _login(port)

    status, body = _get(port, "/api/metrics?project=nope", cookie)

    assert status == 404
    assert body == {"ok": False, "error": "project nope is unknown"}


def test_the_route_without_a_session_is_401(panel):
    status, body = _get(panel.server_address[1], "/api/metrics")

    assert status == 401
    assert body == {"error": "authentication required"}


# --- the event the route emits, with a numeric project --------------------------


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


def test_the_metrics_event_lands_with_the_numeric_project_id(panel, conn, fresh_db):
    """The route's event must reach ``events`` with the project's **id**.

    ``task_metrics`` takes the slug, but ``events.project_id`` is a bigint and
    AGENTS.md §9 makes the sink swallow an emit failure: emitting the slug here
    fails the cast and the event is dropped without a trace — invisible in the
    Debug view and to the live-events stream. Only driving the route and reading
    the row back can see that drop, so this guard does exactly that.
    """
    project_id = make_project(conn, slug="alpha")
    one_task(conn, project_id, state="done", updated_at=at(1))
    port = panel.server_address[1]
    cookie = _login(port)
    debuglog.configure_db(fresh_db)
    _forget_events(fresh_db, "panel.metrics")

    status, _ = _get(port, "/api/metrics?project=alpha", cookie)
    projects = _event_projects(fresh_db, "panel.metrics")

    assert status == 200
    assert projects == [project_id], "the metrics event did not land as the id"


def test_the_metrics_event_of_every_project_lands_with_no_project(
        panel, conn, fresh_db):
    """No ``project`` means every project, and the event stays ``None``.

    The id is resolved from the same ``_PROJECT`` row the route already reads;
    that case has no row at all, and its event must not invent one.
    """
    project_id = make_project(conn, slug="alpha")
    one_task(conn, project_id, state="done", updated_at=at(1))
    port = panel.server_address[1]
    cookie = _login(port)
    debuglog.configure_db(fresh_db)
    _forget_events(fresh_db, "panel.metrics")

    status, _ = _get(port, "/api/metrics", cookie)
    projects = _event_projects(fresh_db, "panel.metrics")

    assert status == 200
    assert projects == [None], "an unprojected metrics event named a project"


# --- the columns, and nothing else ----------------------------------------------


def test_an_event_row_changes_no_number(panel, conn):
    """Metrics read ``tasks`` and ``attempts``; the events table is never
    consulted."""
    project_id = make_project(conn)
    task_id = one_task(conn, project_id, state="done", updated_at=at(1))
    conn.execute(
        "INSERT INTO events (component, kind, project_id, task_id, epoch, payload)"
        " VALUES ('builder', 'attempt.finished', %s, %s, 1, %s)",
        (project_id, task_id,
         json.dumps({"tokens_in": 10 ** 6, "tokens_out": 10 ** 6,
                     "tests_total": 999, "executions": 99})))
    conn.commit()
    port = panel.server_address[1]
    cookie = _login(port)

    status, data = _get(port, "/api/metrics", cookie)

    assert status == 200
    row = data["tasks"][0]
    assert (row["tokens_in"], row["tokens_out"]) == (0, 0)
    assert row["executions"] == 1
    assert row["tests_red"] is None


def test_the_route_reads_the_queue_and_opens_nothing_else(panel, conn,
                                                          monkeypatch, tmp_path):
    """With every outbound request and every read under the debug root refused,
    the route still answers: it reads the database, never a log or a blob."""
    debug_root = tmp_path / "debug-root"
    debug_root.mkdir()
    monkeypatch.setenv("AGENTCTL_DEBUG_ROOT", str(debug_root))
    project_id = make_project(conn)
    task_id = one_task(conn, project_id, state="done", title="no debug read",
                       updated_at=at(1))
    port = panel.server_address[1]
    cookie = _login(port)

    def refuse(*args, **kwargs):
        raise AssertionError("the metrics route made an outbound request")

    real_open = builtins.open

    def guard(file, *args, **kwargs):
        if not isinstance(file, int):
            target = Path(os.fspath(file)).resolve()
            if target == debug_root or debug_root in target.parents:
                raise AssertionError(f"the metrics route opened {target}")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(http.client, "HTTPConnection", refuse)
    monkeypatch.setattr(http.client, "HTTPSConnection", refuse)
    monkeypatch.setattr(builtins, "open", guard)

    status, body = _raw_get(port, "/api/metrics", cookie)

    assert status == 200
    data = json.loads(body)
    assert [row["id"] for row in data["tasks"]] == [task_id]
    assert data["summary"].startswith("1 Tasks: 1 green")
