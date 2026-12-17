"""tests/test_task_view.py — the Task view's route.

The Board opens a Task view over any tab: the Task with its
Blocking Relations, its plan, and every execution with its attempts and
transitions, in exactly the shape the *Panel views* contract gives and
the built view (``planner_panel/public/view-board.js``) renders. The route
reads the queue and its history through ``deps.db()`` with the panel's
role, and nothing else: no Forgejo request, and no file under the debug root.

The queue runs against a fresh, migrated throwaway database (``fresh_db``),
with the process's event writer pointed at it for the transitions, as
test_events_store.py's history tests do. The panel server runs on 127.0.0.1
with an ephemeral port and a session, as test_panel_board.py's does; its
``deps.db()`` is pointed at that throwaway database, because
``tomsquad_panel`` is NOLOGIN outside ``bootstrap``.
"""

from __future__ import annotations

import builtins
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

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import config, debuglog, queue  # noqa: E402
from planner_panel import server  # noqa: E402
from _support import _raw_get, _reset_sink, start_server  # noqa: E402,F401

PASSWORD = "panel-pass-123"

# The keys of one Task: exactly these,
# with the project answering its slug, and the Task's ``skills``.
TASK_KEYS = {"id", "project", "title", "body", "state", "kind", "priority",
             "created_by", "created_at", "released_at", "updated_at", "branch",
             "pr_number", "pr_url", "failure_reason", "blockers", "blocking",
             "skills", "conflicts",
             # What the Task must prove: feature, change, refactor or protected.
             "type",
             # The Task it replaces, and the Tasks that replace it.
             "replaces", "replaced_by",
             # The hint "possible Specification problem", with what it rests
             # on, when the Task's last failure carried one; else None.
             "specification_hint"}

# One execution: its epoch, its bounds, its attempts and its transitions.
EXECUTION_KEYS = {"epoch", "started_at", "finished_at", "attempts", "transitions"}

# One attempt, from the attempts table, the Stage's type and the
# Worker's ordinal; "skills" is what the briefing carried, "model_usage" is
# the tokens per model, {} for a row written before they were recorded, and "flags"
# is the names from the Failure Report's scan, [] when nothing was flagged.
ATTEMPT_KEYS = {"id", "stage", "worker", "attempt_no", "outcome", "reason",
                "tests_total", "tests_failed", "tests_errors", "tokens_in",
                "tokens_out", "model_id", "started_at", "finished_at",
                "duration_ms", "failure_report", "flags", "holdout", "skills",
                "model_usage"}

TRANSITION_KEYS = {"ts", "from", "to", "actor"}

TASK_CARD = {"id", "title", "state"}

PR_URL = "http://forgejo.local/tommy/taskview-repo/pulls/42"
FAILURE_REASON = "green: tests 2 < red 5"


# --- seeding the queue ----------------------------------------------------------


def make_project(conn, slug="taskview") -> int:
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


def make_attempt(conn, task_id, *, epoch, attempt_no=1, stage_id=None,
                 worker_id=None, outcome="running", reason=None, started=None,
                 finished=None, **facts) -> int:
    columns = {"task_id": task_id, "epoch": epoch, "stage_id": stage_id,
               "worker_id": worker_id, "attempt_no": attempt_no,
               "outcome": outcome, "reason": reason,
               "started_at": started or datetime.now(timezone.utc),
               "finished_at": finished}
    columns.update(facts)
    names = ", ".join(columns)
    placeholders = ", ".join(["%s"] * len(columns))
    attempt_id = conn.execute(
        f"INSERT INTO attempts ({names}) VALUES ({placeholders}) RETURNING id",
        tuple(columns.values()),
    ).fetchone()[0]
    conn.commit()
    return attempt_id


def link(conn, *, blocked, blocker) -> None:
    conn.execute("INSERT INTO task_dependencies (blocker_id, blocked_id)"
                 " VALUES (%s, %s)", (blocker, blocked))
    conn.commit()


def transition(project_id, task_id, *, epoch, from_state, to_state) -> None:
    """One `task.transition` event, exactly as ``queue.transition`` emits it."""
    debuglog.emit("queue", "task.transition", project=project_id, task=task_id,
                  epoch=epoch, **{"from": from_state, "to": to_state})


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


def _task_view(port, cookie, task_id):
    return _get(port, f"/api/tasks/{task_id}", cookie)


def assert_iso(value) -> None:
    """A timestamp the contract says is an ISO 8601 string."""
    assert isinstance(value, str), f"{value!r} is not an ISO 8601 string"
    datetime.fromisoformat(value)


# --- the shape the built view renders -------------------------------------------


def test_the_task_view_answers_every_key_the_contract_lists(panel, conn):
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="failed", title="a rich task",
                        body="the body", priority=7, created_by="planner",
                        released_at=datetime.now(timezone.utc), branch="task/9",
                        pr_number=42, pr_url=PR_URL, failure_reason=FAILURE_REASON)
    cookie = _login(panel.server_address[1])

    status, data = _task_view(panel.server_address[1], cookie, task_id)

    assert status == 200
    # `replan` says whether the owner is offered re-plan for the Task.
    assert set(data) == {"task", "plan", "executions", "evidence", "proofs",
                         "spec", "stop", "replan", "starter"}
    assert data["proofs"] == []
    # A project that never asked for a starter pull request is told nothing.
    assert data["starter"] is None
    # The human's stop: the execution a request would be bound to (none for a
    # Task that is not claimed or building), and every request filed.
    assert set(data["stop"]) == {"epoch", "requests"}
    task = data["task"]
    assert set(task) == TASK_KEYS
    assert isinstance(task["id"], int) and task["id"] == task_id
    assert task["project"] == "taskview"  # the slug, not the id
    assert task["title"] == "a rich task"
    assert task["body"] == "the body"
    assert task["state"] == "failed"
    # A Task filed without a kind is code.
    assert task["kind"] == "code"
    assert task["priority"] == 7
    assert task["created_by"] == "planner"
    assert_iso(task["created_at"])
    assert_iso(task["released_at"])
    assert_iso(task["updated_at"])
    assert task["branch"] == "task/9"
    assert task["pr_number"] == 42
    assert task["pr_url"] == PR_URL
    assert task["failure_reason"] == FAILURE_REASON
    assert task["blockers"] == []
    assert task["blocking"] == []
    assert isinstance(data["executions"], list)
    assert set(data["plan"]) == {"acceptance", "stages"}


def test_the_task_view_names_the_hint_with_what_it_rests_on(panel, conn):
    """A failed Task whose last execution carried the hint "possible
    Specification problem" answers it whole — its words and its facts — and
    a Task with none answers None."""
    from psycopg.types.json import Jsonb
    hint = {"name": "possible Specification problem",
            "pattern": "criterion-without-test", "tests": [],
            "criteria": {"K2": "the net is rounded"}, "attempts": [5, 6],
            "position": "1.1", "stage": "test", "epoch": 1,
            "text": "Possibly a problem of the Specification, not of the Worker: …"
                    " It may also be a mistake the Worker repeated."}
    project_id = make_project(conn)
    hinted = make_task(conn, project_id, state="failed", failure_reason="criteria: x",
                       claim_epoch=1, specification_hint=Jsonb(hint))
    plain = make_task(conn, project_id, state="failed", failure_reason="red: x")
    # Failed again in a later execution, which carried no hint (the lease
    # reaper's end, for one): the hint of execution 1 is not this failure's.
    later = make_task(conn, project_id, state="failed", claim_epoch=2,
                      failure_reason="reclaimed 4 times: lease expired",
                      specification_hint=Jsonb(hint))
    # Requeued after the hinted failure: no failure ended it yet.
    queued = make_task(conn, project_id, state="queued", claim_epoch=1,
                       specification_hint=Jsonb(hint))
    cookie = _login(panel.server_address[1])

    status, data = _task_view(panel.server_address[1], cookie, hinted)
    assert status == 200
    assert data["task"]["specification_hint"] == hint
    for other in (plain, later, queued):
        status, data = _task_view(panel.server_address[1], cookie, other)
        assert status == 200
        assert data["task"]["specification_hint"] is None, other


def test_a_task_with_no_execution_answers_an_empty_list(panel, conn):
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="queued", title="not run yet")
    cookie = _login(panel.server_address[1])

    status, data = _task_view(panel.server_address[1], cookie, task_id)

    assert status == 200
    assert data["executions"] == []


# --- blocking relations ---------------------------------------------------------


def test_blockers_and_blocking_name_the_tasks_on_each_side(panel, conn):
    project_id = make_project(conn)
    viewed = make_task(conn, project_id, state="queued", title="the viewed one")
    waits_on = make_task(conn, project_id, state="queued", title="the blocker")
    depends = make_task(conn, project_id, state="done", title="the dependent")
    unrelated = make_task(conn, project_id, state="queued", title="unrelated")
    link(conn, blocked=viewed, blocker=waits_on)   # viewed waits on waits_on
    link(conn, blocked=depends, blocker=viewed)    # depends waits on viewed
    cookie = _login(panel.server_address[1])

    status, data = _task_view(panel.server_address[1], cookie, viewed)

    assert status == 200
    assert data["task"]["blockers"] == [
        {"id": waits_on, "title": "the blocker", "state": "queued"}]
    assert data["task"]["blocking"] == [
        {"id": depends, "title": "the dependent", "state": "done"}]
    for card in data["task"]["blockers"] + data["task"]["blocking"]:
        assert set(card) == TASK_CARD
    assert unrelated not in [card["id"] for card in data["task"]["blockers"]]


# --- executions, attempts and transitions ---------------------------------------


def test_both_executions_come_back_oldest_first_with_their_attempts_in_order(
        panel, conn, fresh_db):
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="building", title="run twice",
                        claimed_by="builder-2", claim_epoch=2)
    test_stage = make_stage(conn, task_id, ordinal=1, stage_type="test")
    test_worker = make_worker(conn, test_stage, ordinal=1, profile="testwriter")
    impl_stage = make_stage(conn, task_id, ordinal=2, stage_type="implementation")
    impl_worker = make_worker(conn, impl_stage, ordinal=2, profile="implementer",
                              paths=["add.py"])
    now = datetime.now(timezone.utc)
    first = make_attempt(conn, task_id, epoch=1, attempt_no=1, stage_id=test_stage,
                         worker_id=test_worker, outcome="fail", reason="tests 0",
                         started=now.replace(microsecond=0),
                         finished=now.replace(microsecond=0),
                         tests_total=5, tests_failed=3, tests_errors=1,
                         tokens_in=100, tokens_out=20, model_id="fake-model",
                         duration_ms=1234, failure_report="## Failure Report")
    second = make_attempt(conn, task_id, epoch=1, attempt_no=1, stage_id=impl_stage,
                          worker_id=impl_worker, outcome="pass", reason=None,
                          started=now.replace(microsecond=0),
                          finished=now.replace(microsecond=0),
                          tests_total=12, tests_failed=0, tests_errors=0,
                          tokens_in=200, tokens_out=40, model_id="fake-model",
                          duration_ms=4321)
    third = make_attempt(conn, task_id, epoch=2, attempt_no=1, stage_id=test_stage,
                         worker_id=test_worker, outcome="running")
    debuglog.configure_db(fresh_db)
    transition(project_id, task_id, epoch=1, from_state="queued", to_state="claimed")
    transition(project_id, task_id, epoch=1, from_state="claimed", to_state="building")
    transition(project_id, task_id, epoch=2, from_state="queued", to_state="claimed")
    assert debuglog.flush(timeout=5.0) is True
    cookie = _login(panel.server_address[1])

    status, data = _task_view(panel.server_address[1], cookie, task_id)

    assert status == 200
    executions = data["executions"]
    assert [execution["epoch"] for execution in executions] == [1, 2]
    for execution in executions:
        assert set(execution) == EXECUTION_KEYS
        for attempt in execution["attempts"]:
            assert set(attempt) == ATTEMPT_KEYS
            assert_iso(attempt["started_at"])

    finished, live = executions
    assert [attempt["id"] for attempt in finished["attempts"]] == [first, second]
    assert [(attempt["stage"], attempt["worker"]) for attempt in finished["attempts"]] \
        == [("test", 1), ("implementation", 2)]
    assert finished["attempts"][0]["attempt_no"] == 1
    assert finished["attempts"][0]["outcome"] == "fail"
    assert finished["attempts"][0]["reason"] == "tests 0"
    assert (finished["attempts"][0]["tests_total"],
            finished["attempts"][0]["tests_failed"],
            finished["attempts"][0]["tests_errors"]) == (5, 3, 1)
    assert (finished["attempts"][0]["tokens_in"],
            finished["attempts"][0]["tokens_out"]) == (100, 20)
    assert finished["attempts"][0]["model_id"] == "fake-model"
    assert finished["attempts"][0]["duration_ms"] == 1234
    assert finished["attempts"][0]["failure_report"] == "## Failure Report"
    assert finished["attempts"][1]["outcome"] == "pass"
    assert finished["attempts"][1]["skills"] == []
    assert_iso(finished["attempts"][0]["finished_at"])
    assert third not in [attempt["id"] for attempt in finished["attempts"]]
    assert [item["from"] for item in finished["transitions"]] == \
        ["queued", "claimed"]
    assert [item["to"] for item in finished["transitions"]] == \
        ["claimed", "building"]
    for item in finished["transitions"]:
        assert set(item) == TRANSITION_KEYS
        assert_iso(item["ts"])
        assert item["actor"] is None  # the queue's own transition names no actor
    assert_iso(finished["started_at"])
    assert_iso(finished["finished_at"])

    # The current epoch is still building, so it has not finished.
    assert [attempt["id"] for attempt in live["attempts"]] == [third]
    assert live["attempts"][0]["stage"] == "test"
    assert live["attempts"][0]["worker"] == 1
    assert live["attempts"][0]["outcome"] == "running"
    assert live["attempts"][0]["finished_at"] is None
    assert [item["to"] for item in live["transitions"]] == ["claimed"]
    assert_iso(live["started_at"])
    assert live["finished_at"] is None


def test_the_plan_is_the_queues_own_plan(panel, conn):
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="parked", title="planned",
                        acceptance="python3 -m pytest $TOMSQUAD_JUNIT")
    test_stage = make_stage(conn, task_id, ordinal=1, stage_type="test")
    make_worker(conn, test_stage, ordinal=1, profile="testwriter",
                paths=["tests/"])
    make_worker(conn, test_stage, ordinal=2, profile="testwriter",
                paths=["tests/more/"])
    report_stage = make_stage(conn, task_id, ordinal=2, stage_type="report")
    make_worker(conn, report_stage, ordinal=1, profile="reporter", paths=[])
    cookie = _login(panel.server_address[1])

    status, data = _task_view(panel.server_address[1], cookie, task_id)

    assert status == 200
    assert data["plan"] == queue.plan(conn, task_id)
    assert data["plan"]["acceptance"] == "python3 -m pytest $TOMSQUAD_JUNIT"
    assert [stage["type"] for stage in data["plan"]["stages"]] == \
        ["test", "report"]
    assert [worker["ordinal"] for worker in data["plan"]["stages"][0]["workers"]] \
        == [1, 2]


# --- the route's own refusals ---------------------------------------------------


def test_an_unknown_id_is_404_with_ok_false(panel):
    cookie = _login(panel.server_address[1])

    status, body = _task_view(panel.server_address[1], cookie, 987654)

    assert status == 404
    assert body == {"ok": False, "error": "Task 987654 not found"}


def test_the_task_view_without_a_session_is_401(panel):
    status, body = _get(panel.server_address[1], "/api/tasks/1")

    assert status == 401
    assert body == {"error": "authentication required"}


# --- the queue alone, and nothing outbound --------------------------------------


def test_the_task_view_makes_no_outbound_request(panel, conn, monkeypatch):
    """The Task view reads the queue only: with urllib and
    http.client unable to open anything, it still answers — Forgejo is never
    consulted."""
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="queued", title="a task")
    port = panel.server_address[1]
    cookie = _login(port)

    def refuse(*args, **kwargs):
        raise AssertionError("the Task view made an outbound request")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(http.client, "HTTPConnection", refuse)
    monkeypatch.setattr(http.client, "HTTPSConnection", refuse)

    status, body = _raw_get(port, f"/api/tasks/{task_id}", cookie)

    assert status == 200
    assert json.loads(body)["task"]["title"] == "a task"


def test_the_task_view_opens_no_file_under_the_debug_root(panel, conn,
                                                          monkeypatch, tmp_path):
    """The route reads the database, never the debug sink's files:
    with every open() under the configured debug root refused, it still answers."""
    debug_root = tmp_path / "debug-root"
    debug_root.mkdir()
    monkeypatch.setenv("AGENTCTL_DEBUG_ROOT", str(debug_root))
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="queued", title="no debug read")
    port = panel.server_address[1]
    cookie = _login(port)

    real_open = builtins.open

    def guard(file, *args, **kwargs):
        if not isinstance(file, int):
            target = Path(os.fspath(file)).resolve()
            if target == debug_root or debug_root in target.parents:
                raise AssertionError(f"the Task view opened {target}")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guard)

    status, data = _task_view(port, cookie, task_id)

    assert status == 200
    assert data["task"]["title"] == "no debug read"


# --- the open Tasks that change the same file -----------------------------------


def _with_impl(conn, project_id, title, paths, state="reviewing") -> int:
    task_id = make_task(conn, project_id, state=state, title=title)
    make_worker(conn, make_stage(conn, task_id, ordinal=2,
                                 stage_type="implementation"),
                profile="implementer", paths=paths)
    return task_id


def test_the_task_view_names_the_open_tasks_that_change_the_same_file(panel, conn):
    """Two pull requests that both change one file cannot both merge cleanly:
    the human who merges them reads it on the Task, before the merge. A Task a
    Blocking Relation orders it with, and one that is done, are not listed."""
    project_id = make_project(conn)
    first = _with_impl(conn, project_id, "Round prices", ["shop/pricing.py"])
    second = _with_impl(conn, project_id, "Add a discount", ["shop/"])
    ordered = _with_impl(conn, project_id, "Add tax", ["shop/pricing.py"],
                         state="parked")
    _with_impl(conn, project_id, "Old work", ["shop/pricing.py"], state="done")
    link(conn, blocked=ordered, blocker=first)
    port = panel.server_address[1]

    _, data = _task_view(port, _login(port), first)

    (conflict,) = data["task"]["conflicts"]
    assert (conflict["task"], conflict["title"], conflict["state"]) == (
        second, "Add a discount", "reviewing")
    assert (conflict["path"], conflict["their_path"]) == ("shop/pricing.py", "shop/")
    assert f"#{second}" in conflict["message"]
