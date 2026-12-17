"""tests/test_stop_task.py — the human stops a running Task.

A Task in ``building`` could not be ended: ``cancel`` answers 409 for it, and a
pause only holds it at the next Worker boundary, so whoever resumes pays for
the next attempt (open since the first comparison run). Now the human files a
**stop request**, bound to the claim epoch they saw; the Scheduler reads it at
the next Worker boundary and ends that Task Execution: the Task is
``cancelled`` with no pull request, the attempt that never ran is an
infrastructure outcome, and the Evidence Package is sealed with who stopped it
before which Worker. A Worker that is running finishes its turn.

The queue, role and route tests need only the database. The tests that drive
the real ``carry`` through real Sandboxes are skipped unless
``TOMSQUAD_DOCKER == "1"``, which the check service sets.
"""

from __future__ import annotations

import collections
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import (board_mcp, carry, config, evidence, lesson_detector,  # noqa: E402
                      queue, verify)
from planner_panel import server  # noqa: E402
from _support import (  # noqa: E402,F401
    _claim,
    _git,
    _project_row,
    _release_debug_sink,
    _stage_of,
    events,
    image,
    requires_docker,
    start_server,
)
from test_carry import (  # noqa: E402,F401
    FakeForgejo,
    OWNER,
    REPO_NAME,
    _attempts,
    _deps,
    _green,
    _project,
    _task,
    forge_root,
    model_server,
)

PASSWORD = "panel-pass-123"


def _as_panel(dsn):
    """A connection that acts as the panel's role, as the panel does."""
    connection = psycopg.connect(dsn)
    connection.execute("SET ROLE tomsquad_panel")
    connection.commit()
    return connection


def _released(conn) -> tuple[int, int]:
    project_id = _project(conn)
    return project_id, _task(conn)


def _state(conn, task_id) -> str:
    state = conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()[0]
    conn.commit()
    return state


def _requests(conn, task_id) -> list[dict]:
    return queue.stop_requests(conn, task_id)


# ---------------------------------------------------------------------------
# The request: bound to the epoch, audited, the panel's alone


def test_a_stop_request_for_a_building_task_is_granted_and_bound_to_its_epoch(
        conn, fresh_db, events):
    project_id, task_id = _released(conn)
    claim = _claim(conn, project_id)
    panel = _as_panel(fresh_db)
    try:
        request = queue.request_stop(panel, task_id, claim.epoch, "panel")
    finally:
        panel.close()

    assert request is not None
    [row] = _requests(conn, task_id)
    assert (row["id"], row["epoch"], row["requested_by"], row["granted"],
            row["state_seen"], row["honoured_at"]) == (
        request, claim.epoch, "panel", True, "claimed", None)
    assert queue.pending_stop(conn, task_id, claim.epoch)["id"] == request
    # Filing it moved nothing: the Scheduler ends the execution, not the panel.
    assert _state(conn, task_id) == "claimed"
    [event] = [e for e in events if e[1] == "human.stop"]
    assert event[2]["actor"] == "panel" and event[2]["result"] is True
    assert event[2]["request"] == request and event[2]["epoch"] == claim.epoch


def test_every_request_is_a_row_granted_or_not(conn, fresh_db, events):
    """The table is the audit: a refused request, a second one for the same
    execution and one for an epoch the Task does not run are rows too."""
    project_id, task_id = _released(conn)
    panel = _as_panel(fresh_db)
    try:
        # Queued: nothing runs, so nothing can be stopped.
        assert queue.request_stop(panel, task_id, 1, "panel") is None
        claim = _claim(conn, project_id)
        first = queue.request_stop(panel, task_id, claim.epoch, "panel")
        again = queue.request_stop(panel, task_id, claim.epoch, "panel")
        stale = queue.request_stop(panel, task_id, claim.epoch + 7, "panel")
    finally:
        panel.close()

    assert first is not None and again == first and stale is None
    rows = _requests(conn, task_id)
    assert [(row["granted"], row["reason"]) for row in rows] == [
        (False, f"Task {task_id} is queued"),
        (True, None),
        (False, f"already requested (request {first})"),
        (False, f"Task {task_id} runs execution e{claim.epoch},"
                f" not e{claim.epoch + 7}")]
    assert [e[2]["result"] for e in events if e[1] == "human.stop"] == [
        False, True, True, False]


def test_a_stop_for_an_old_epoch_does_nothing_to_the_next_execution(conn, fresh_db):
    """A request is bound to the execution it was filed for. The Task was
    reclaimed since, so the new execution has nothing pending, and a request
    naming the old epoch is refused rather than applied to the new one."""
    project_id, task_id = _released(conn)
    first = _claim(conn, project_id)
    panel = _as_panel(fresh_db)
    try:
        assert queue.request_stop(panel, task_id, first.epoch, "panel") is not None
        # The execution ends without reading it (its lease lapsed) and the Task
        # is claimed again under a new epoch.
        assert queue.transition(conn, task_id, "queued", claimant="tester-1",
                                epoch=first.epoch)
        second = _claim(conn, project_id, claimant="tester-2")
        assert second.epoch > first.epoch
        assert queue.pending_stop(conn, task_id, second.epoch) is None
        assert queue.request_stop(panel, task_id, first.epoch, "panel") is None
    finally:
        panel.close()
    # And the old request cannot be used to cancel the new execution.
    assert not queue.stop(conn, task_id, claimant="tester-2", epoch=second.epoch,
                          request_id=_requests(conn, task_id)[0]["id"],
                          before="Worker 1.1", reason="stopped: test")
    assert _state(conn, task_id) == "claimed"


def test_the_planner_cannot_file_a_stop(conn):
    _project_id, task_id = _released(conn)
    conn.execute("SET ROLE tomsquad_planner")
    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT tomsquad_request_stop(%s, 1, 'planner')", (task_id,))
        conn.rollback()
        conn.execute("SET ROLE tomsquad_planner")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(
                "INSERT INTO stop_requests (task_id, epoch, requested_by, state_seen,"
                " epoch_seen, granted) VALUES (%s, 1, 'planner', 'building', 1, true)",
                (task_id,))
        conn.rollback()
    finally:
        conn.execute("RESET ROLE")
        conn.commit()
    # Nor does any tool of the Planner's board offer one.
    for profile in ("planner", "client"):
        tools = board_mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                 lambda: None, profile)["result"]["tools"]
        assert not [tool["name"] for tool in tools if "stop" in tool["name"]]


def test_the_builder_cannot_cancel_a_running_task_without_a_request(conn, fresh_db):
    project_id, task_id = _released(conn)
    claim = _claim(conn, project_id)
    conn.execute("SET ROLE tomsquad_builder")
    try:
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("UPDATE tasks SET state = 'cancelled' WHERE id = %s", (task_id,))
        conn.rollback()
        # The panel's role cannot either: it files, the Scheduler ends.
        conn.execute("SET ROLE tomsquad_panel")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE stop_requests SET honoured_at = now()")
        conn.rollback()
    finally:
        conn.execute("RESET ROLE")
        conn.commit()
    panel = _as_panel(fresh_db)
    try:
        request = queue.request_stop(panel, task_id, claim.epoch, "panel")
    finally:
        panel.close()
    builder_conn = psycopg.connect(fresh_db)
    builder_conn.execute("SET ROLE tomsquad_builder")
    builder_conn.commit()
    try:
        # Another claimant is fenced out, and nothing is honoured.
        assert not queue.stop(builder_conn, task_id, claimant="someone-else",
                              epoch=claim.epoch, request_id=request,
                              before="Worker 1.1", reason="stopped: x")
        assert queue.pending_stop(builder_conn, task_id, claim.epoch)["id"] == request
        assert queue.stop(builder_conn, task_id, claimant="tester-1", epoch=claim.epoch,
                          request_id=request, before="Worker 1.1 (test)",
                          reason="stopped: panel asked")
    finally:
        builder_conn.close()
    assert _state(conn, task_id) == "cancelled"
    [row] = _requests(conn, task_id)
    assert row["honoured_before"] == "Worker 1.1 (test)" and row["honoured_at"]


def test_a_stopped_attempt_is_no_lesson():
    """An attempt the human's stop kept from running is not a failure of the
    software: no lesson under any rule, whatever ``unknown`` takes in."""
    case = {"case_slug": "c", "records": {}, "attempts": [
        {"id": 1, "task_id": 1, "epoch": 1, "attempt_no": 1, "outcome": "infra_error",
         "reason": f"{queue.STOP_GATE}: panel asked to stop the Task before Worker 2.1",
         "stage": "implementation", "tests_total": None, "tests_failed": None,
         "tests_errors": None, "tokens_in": 0, "tokens_out": 0, "duration_ms": 0}]}

    assert lesson_detector.HUMAN_STOP == queue.STOP_GATE
    assert lesson_detector._unknown_lessons(case) == []
    assert lesson_detector._gate_lessons(case) == []
    assert lesson_detector._stalled_lessons(case) == []


# ---------------------------------------------------------------------------
# The panel: the Task view names the execution, the route files the request


@pytest.fixture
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


def _login(port) -> str:
    """The session cookie, obtained the way the frontend obtains it."""
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/login",
        data=json.dumps({"password": PASSWORD}).encode(), method="POST",
        headers={"Content-Type": "application/json", "X-Requested-With": "tomsquad"})
    with urllib.request.urlopen(request) as response:
        for name, value in response.getheaders():
            if name.lower() == "set-cookie" and value.startswith("tomsquad_session="):
                return value.split(";")[0]
    raise AssertionError("no session cookie")


def _call(port, cookie, method, path, body=None):
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Cookie": cookie, "X-Requested-With": "tomsquad",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def test_the_panel_files_a_stop_for_the_epoch_the_task_view_names(conn, panel, events):
    project_id, task_id = _released(conn)
    port = panel.server_address[1]
    cookie = _login(port)

    # Queued: the view names no execution, and the route refuses.
    status, view = _call(port, cookie, "GET", f"/api/tasks/{task_id}")
    assert status == 200 and view["stop"] == {"epoch": None, "requests": []}
    claim = _claim(conn, project_id)
    conn.execute("UPDATE tasks SET state = 'building' WHERE id = %s", (task_id,))
    conn.commit()
    status, view = _call(port, cookie, "GET", f"/api/tasks/{task_id}")
    assert view["stop"]["epoch"] == claim.epoch

    # Cancel refuses a building Task, moves nothing, and offers the Stop
    # Request for the execution the view names.
    status, answer = _call(port, cookie, "POST", f"/api/tasks/{task_id}/cancel")
    assert status == 409 and answer["error"].startswith(
        f"Task {task_id} is building — a running Task is stopped, not cancelled")
    assert answer["stop"] == {"epoch": claim.epoch}

    assert _call(port, cookie, "POST", f"/api/tasks/{task_id}/stop", {})[0] == 400
    assert _call(port, cookie, "POST", f"/api/tasks/{task_id}/stop",
                 {"epoch": "1"})[0] == 400
    assert _call(port, cookie, "POST", "/api/tasks/99999/stop", {"epoch": 1})[0] == 404
    status, answer = _call(port, cookie, "POST", f"/api/tasks/{task_id}/stop",
                           {"epoch": claim.epoch + 1})
    assert status == 409 and answer["error"] == (
        f"Task {task_id} runs execution e{claim.epoch}, not e{claim.epoch + 1}")
    status, answer = _call(port, cookie, "POST", f"/api/tasks/{task_id}/stop",
                           {"epoch": claim.epoch})
    assert status == 200 and answer["ok"] and answer["epoch"] == claim.epoch

    status, view = _call(port, cookie, "GET", f"/api/tasks/{task_id}")
    assert [(r["granted"], r["requested_by"], r["epoch"]) for r in view["stop"]["requests"]] \
        == [(False, "panel", claim.epoch + 1), (True, "panel", claim.epoch)]
    assert _state(conn, task_id) == "building"
    assert [e[2]["result"] for e in events if e[1] == "human.stop"] == [False, True]


# ---------------------------------------------------------------------------
# A real Task Execution — Docker


def _stop_during(fresh_db, task_id, stage, counter):
    """``model_server``'s ``before`` hook: file the stop on the first request
    of ``stage``'s Worker, through the panel's own role, while it runs."""
    def before(request):
        current = _stage_of(request.get("messages") or [])
        counter[current] += 1
        if current == stage and counter[current] == 1:
            panel = _as_panel(fresh_db)
            try:
                epoch = panel.execute("SELECT claim_epoch FROM tasks WHERE id = %s",
                                      (task_id,)).fetchone()[0]
                panel.commit()
                assert queue.request_stop(panel, task_id, epoch, "panel") is not None
            finally:
                panel.close()
    return before


def _run(conn, fresh_db, forge_root, tmp_path, model_server, *, stage=None,
         paused=None, while_paused=None):
    project_id, task_id = _released(conn)
    project = _project_row(conn, project_id)
    counter = collections.Counter()
    before = _stop_during(fresh_db, task_id, stage, counter) if stage else None
    _, url = model_server(_green(), before=before)
    forge = FakeForgejo()
    claim = _claim(conn, project_id)
    if while_paused is not None:
        threading.Thread(target=while_paused, args=(task_id, claim.epoch),
                         daemon=True).start()
    outcome = carry.carry(conn, claim, project,
                          _deps(forge_root, tmp_path, url, forge, paused=paused))
    return type("World", (), dict(
        outcome=outcome, task=task_id, epoch=claim.epoch, forge=forge, asked=counter,
        project=project_id,
        package=evidence.package_dir(project_id, task_id, claim.epoch),
        attempts=_attempts(conn, task_id, claim.epoch),
        remote=forge_root / OWNER / f"{REPO_NAME}.git"))


@requires_docker
def test_a_stop_filed_while_the_test_worker_runs_ends_the_task_before_the_next_worker(
        conn, fresh_db, forge_root, tmp_path, image, model_server, events):
    world = _run(conn, fresh_db, forge_root, tmp_path, model_server, stage="test")

    assert world.outcome == "cancelled"
    assert _state(conn, world.task) == "cancelled"
    # The test Worker was not interrupted: it finished its turn (asked twice —
    # its write, then its end), its gate judged it, and its commit was pushed.
    assert world.asked["test"] == 2
    # The implementation Worker never started: not one request was made for it.
    assert world.asked["implementation"] == 0 and world.asked["report"] == 0
    assert [(a["stage"], a["outcome"]) for a in world.attempts] == [
        ("test", "pass"), ("implementation", "infra_error")]
    never = world.attempts[1]
    assert never["reason"].startswith(
        "stopped: panel asked to stop the Task before Worker 2.1 (implementation,")
    assert (never["turns"], never["tokens_in"], never["tokens_out"],
            never["failure_report"], never["tests_total"]) == (0, 0, 0, None, None)
    # No pull request and no Failure Report: the Task is cancelled, not failed.
    assert world.forge.created == [] and world.forge.edited == []
    log = _git("log", "--format=%s", f"main..task/{world.task}", cwd=world.remote)
    assert len(log.stdout.strip().splitlines()) == 1, log.stdout
    assert "failure report" not in log.stdout
    row = conn.execute("SELECT pr_number, failure_reason FROM tasks WHERE id = %s",
                       (world.task,)).fetchone()
    assert row[0] is None and row[1] == never["reason"]

    # The request is honoured, naming the Worker it stopped before.
    [request] = _requests(conn, world.task)
    assert request["honoured_at"] is not None
    assert request["honoured_before"].startswith("Worker 2.1 (implementation,")
    attempt_id = conn.execute(
        "SELECT id FROM attempts WHERE task_id = %s AND outcome = 'infra_error'",
        (world.task,)).fetchone()[0]
    assert request["honoured_attempt"] == attempt_id
    [stopped] = [e[2] for e in events if e[1] == "scheduler.stopped"]
    assert (stopped["requested_by"], stopped["request"], stopped["attempt"]) == (
        "panel", request["id"], attempt_id)

    # The Evidence Package is sealed, says how it ended, and verifies.
    manifest = evidence.read_manifest(world.package)
    assert manifest["outcome"] == "cancelled"
    assert manifest["stopped"]["requested_by"] == "panel"
    assert manifest["stopped"]["before"] == request["honoured_before"]
    assert [(a["stage"], a["outcome"], a["gate"]) for a in manifest["attempts"]] == [
        ("test", "pass", ""), ("implementation", "infra_error", "stopped")]
    kinds = [entry["kind"] for entry in evidence.entries(world.package)]
    assert "scheduler.stopped" in kinds
    points = verify.verify(world.package, repo=world.remote,
                           root=manifest["chain"]["root"])
    assert [(p.name, p.detail) for p in points if p.verdict == verify.REFUTED] == []
    # Counted as infrastructure, never as a model attempt: the metrics' split.
    infra, model = conn.execute(
        "SELECT count(*) FILTER (WHERE outcome = 'infra_error'),"
        " count(*) FILTER (WHERE outcome IN ('pass', 'fail'))"
        " FROM attempts WHERE task_id = %s", (world.task,)).fetchone()
    assert (infra, model) == (1, 1)


@requires_docker
def test_a_stop_filed_while_the_reporter_runs_ends_the_task_before_the_pull_request(
        conn, fresh_db, forge_root, tmp_path, image, model_server):
    world = _run(conn, fresh_db, forge_root, tmp_path, model_server, stage="report")

    assert world.outcome == "cancelled"
    # The Reporter finished; no Worker was left, so no attempt was kept from
    # running — the boundary is the pull request's.
    assert [(a["stage"], a["outcome"]) for a in world.attempts] == [
        ("test", "pass"), ("implementation", "pass"), ("report", "pass")]
    assert world.forge.created == []
    [request] = _requests(conn, world.task)
    assert request["honoured_before"] == "the pull request"
    assert request["honoured_attempt"] is None
    assert evidence.read_manifest(world.package)["outcome"] == "cancelled"


@requires_docker
def test_a_paused_execution_the_human_stops_ends_without_resuming(
        conn, fresh_db, forge_root, tmp_path, image, model_server):
    """Paused at the first boundary, then stopped: nobody pays for an attempt."""
    def file_stop(task_id, epoch):
        time.sleep(0.5)
        panel = _as_panel(fresh_db)
        try:
            queue.request_stop(panel, task_id, epoch, "panel")
        finally:
            panel.close()

    world = _run(conn, fresh_db, forge_root, tmp_path, model_server,
                 paused=lambda project_id: True, while_paused=file_stop)

    assert world.outcome == "cancelled"
    assert sum(world.asked.values()) == 0
    assert [(a["stage"], a["outcome"]) for a in world.attempts] == [("test", "infra_error")]
    assert world.attempts[0]["reason"].startswith(
        "stopped: panel asked to stop the Task before Worker 1.1 (test,")


@requires_docker
def test_a_stop_for_the_previous_epoch_lets_the_new_execution_run(
        conn, fresh_db, forge_root, tmp_path, image, model_server):
    project_id, task_id = _released(conn)
    project = _project_row(conn, project_id)
    first = _claim(conn, project_id)
    panel = _as_panel(fresh_db)
    try:
        assert queue.request_stop(panel, task_id, first.epoch, "panel") is not None
    finally:
        panel.close()
    assert queue.transition(conn, task_id, "queued", claimant="tester-1",
                            epoch=first.epoch)
    _, url = model_server(_green())
    second = _claim(conn, project_id)

    outcome = carry.carry(conn, second, project, _deps(forge_root, tmp_path, url))

    assert outcome == "reviewing"
    [request] = _requests(conn, task_id)
    assert request["epoch"] == first.epoch and request["honoured_at"] is None
