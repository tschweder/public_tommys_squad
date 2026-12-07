"""tests/test_replay_panel.py — the promotion gate in the panel.

A replay is only worth running if a human can see it and act on it. The Replay
tab's two routes (no view exists yet; these are its two routes)
answer:

- ``GET /api/replay`` â€” the sets, the candidates, the recent runs and each
  case's verdicts as text, with the active baseline and the thresholds in
  force.
- ``POST /api/replay/promote {"sha256"}`` â€” the human's promotion, through
  ``tomsquad_promote_baseline``, and only when the candidate's paired runs
  against the active baseline meet the deployment's thresholds
  (``REPLAY_MIN_SAMPLES``, ``REPLAY_MIN_MEAN_DELTA``, ``REPLAY_MIN_WIN_RATE``).
  A candidate that does not is refused with 409 and the
  numbers, never promoted.

Nothing here calls a model, the forge or a Sandbox: the panel reads the queue
and executes one human SQL function through its own role.

``fresh_db`` provides a migrated throwaway database; the panel server runs on
127.0.0.1 with an ephemeral port and a session, with ``deps.db()`` pointed at
that database, as test_docs_panel.py's does.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import sys
import threading
from pathlib import Path

from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

from agentctl import config, debuglog, replay  # noqa: E402
from planner_panel import server  # noqa: E402
from _support import _port, start_server  # noqa: E402,F401

PASSWORD = "panel-pass-123"

BASE_SHA = "0" * 40
ACCEPTANCE = "python3 -m pytest -q > $TOMSQUAD_JUNIT"
TEST_PATH = "tests/test_x.py"
TEST_SOURCE = "def test_x():\n    assert True\n"

CANDIDATE = {
    "profiles": [
        {"name": "testwriter", "stage": "test",
         "system_prompt": "prompts/testwriter.md",
         "allowed_tools": ["write_file", "read_file"],
         "max_turns": 20, "timeout": 300},
    ],
    "prompts": [{"name": "testwriter", "text": "You write the tests."}],
    "worker_model_id": "fake-model",
    "skill_versions": [],
}

# The top-level keys of GET /api/replay.
VIEW_KEYS = {"sets", "candidates", "baseline", "runs", "cases", "thresholds"}


@pytest.fixture(autouse=True)
def _reset_sink(monkeypatch):
    """A pristine sink per test: no database configured, no switch cached."""
    debuglog._reset_state()
    monkeypatch.delenv("AGENTCTL_DEBUG", raising=False)
    monkeypatch.delenv("AGENTCTL_DEBUG_ROOT", raising=False)
    for name in ("REPLAY_MIN_SAMPLES", "REPLAY_MIN_MEAN_DELTA",
                 "REPLAY_MIN_WIN_RATE"):
        monkeypatch.delenv(name, raising=False)
    yield
    debuglog._reset_state()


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


def _post(port, path, cookie, payload, *, csrf=True):
    return _request(port, "POST", path, cookie=cookie, payload=payload, csrf=csrf)


# --- the queue's side of the setup --------------------------------------------


def _seed(conn, *, cases=2, baseline_score=0.0, candidate_score=1.0,
          baseline_sha=None) -> dict:
    """A project, cases, a set, two candidates and their paired runs.

    ``baseline_sha`` names the candidate the active baseline points at; when it
    is None the baseline pointer is left unset.
    """
    project = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES ('demo', 'tommy', 'demo-repo')"
        " RETURNING id").fetchone()[0]
    case_ids = []
    for index in range(cases):
        task_id = conn.execute(
            "INSERT INTO tasks (project_id, title, acceptance, created_by, state,"
            " kind, base_sha, claim_epoch) VALUES (%s, %s, %s, 'planner', 'done',"
            " 'code', %s, 1) RETURNING id",
            (project, f"task {index}", ACCEPTANCE, f"{index + 1:040d}"),
        ).fetchone()[0]
        attempt = conn.execute(
            "INSERT INTO attempts (task_id, epoch, attempt_no) VALUES (%s, 1, 1)"
            " RETURNING id", (task_id,)).fetchone()[0]
        conn.execute(
            "INSERT INTO frozen_files (task_id, epoch, path, sha256, attempt_id)"
            " VALUES (%s, 1, %s, %s, %s)",
            (task_id, TEST_PATH, hashlib.sha256(TEST_SOURCE.encode()).hexdigest(),
             attempt),
        )
        case_ids.append(replay.case_from_task(conn, task_id))
    conn.execute("INSERT INTO replay_sets (name, case_ids) VALUES ('before', %s)",
                 (case_ids,))

    baseline = replay.store_candidate(conn, CANDIDATE)
    candidate = replay.store_candidate(
        conn, dict(CANDIDATE, worker_model_id="another-model"))
    for case_id in case_ids:
        for sha, score in ((baseline, baseline_score), (candidate, candidate_score)):
            conn.execute(
                "INSERT INTO replay_runs (candidate, case_id, verdict, attempts,"
                " tokens_in, tokens_out, evidence)"
                " VALUES (%s, %s, %s, 1, 10, 5, %s)",
                (sha, case_id, "pass" if score else "green", Jsonb({"score": score})),
            )
    if baseline_sha is not None:
        conn.execute("SELECT tomsquad_promote_baseline(%s, 'panel')", (baseline_sha,))
    conn.commit()
    return {"project": project, "cases": case_ids, "baseline": baseline,
            "candidate": candidate, "set": None}


# --- GET /api/replay -----------------------------------------------------------


def test_get_replay_lists_sets_candidates_runs_and_verdicts(conn, fresh_db, panel):
    seeded = _seed(conn, baseline_sha=None)
    port = _port(panel)
    cookie = _login(port)

    status, body = _get(port, "/api/replay", cookie)

    assert status == 200
    assert set(body) == VIEW_KEYS
    assert [case["id"] for case in body["sets"]] == [1]
    assert body["sets"][0]["name"] == "before"
    assert body["sets"][0]["cases"] == seeded["cases"]
    assert sorted(row["sha256"] for row in body["candidates"]) == sorted(
        [seeded["baseline"], seeded["candidate"]])
    # No promotion yet: no baseline, and every candidate says so.
    assert body["baseline"] is None
    assert [row["baseline"] for row in body["candidates"]] == [False, False]
    # Recent runs, newest first, each with its verdict as text.
    assert len(body["runs"]) == 4
    assert body["runs"][0]["verdict"] in ("pass", "green")
    assert body["runs"][0]["candidate"] == seeded["candidate"]
    assert body["runs"][0]["case"] == seeded["cases"][-1]
    assert body["runs"][0]["tokens_in"] == 10
    # Per-case verdicts: one per case, naming what each candidate's run said.
    assert [case["case"] for case in body["cases"]] == seeded["cases"]
    assert all(len(case["verdicts"]) == 2 for case in body["cases"])
    assert {verdict["candidate"] for verdict in body["cases"][0]["verdicts"]} == {
        seeded["baseline"], seeded["candidate"]}
    assert body["thresholds"]["min_samples"] == 2


def test_get_replay_shows_the_active_baseline(conn, fresh_db, panel):
    seeded = _seed(conn, baseline_sha=None)
    conn.execute("SELECT tomsquad_promote_baseline(%s, 'panel')",
                 (seeded["baseline"],))
    conn.commit()
    port = _port(panel)
    cookie = _login(port)

    status, body = _get(port, "/api/replay", cookie)

    assert status == 200
    assert body["baseline"]["sha256"] == seeded["baseline"]
    assert body["baseline"]["actor"] == "panel"
    assert [row["baseline"] for row in body["candidates"]] == [True, False]


# --- POST /api/replay/promote --------------------------------------------------


def test_promote_returns_ok_when_the_thresholds_are_met(conn, fresh_db, panel):
    seeded = _seed(conn, baseline_sha=None)
    conn.execute("SELECT tomsquad_promote_baseline(%s, 'panel')",
                 (seeded["baseline"],))
    conn.commit()
    port = _port(panel)
    cookie = _login(port)

    status, body = _post(port, "/api/replay/promote", cookie,
                         {"sha256": seeded["candidate"]})

    assert status == 200
    assert body == {"ok": True}
    assert conn.execute("SELECT sha256 FROM replay_baseline").fetchone()[0] == (
        seeded["candidate"])
    # One audit row per promotion, the baseline's and the candidate's.
    assert [row[0] for row in conn.execute(
        "SELECT sha256 FROM replay_promotions ORDER BY id").fetchall()] == [
            seeded["baseline"], seeded["candidate"]]


def test_promote_refuses_a_candidate_that_does_not_beat_the_baseline(conn, fresh_db,
                                                                     panel):
    seeded = _seed(conn, baseline_score=1.0, candidate_score=0.0, baseline_sha=None)
    conn.execute("SELECT tomsquad_promote_baseline(%s, 'panel')",
                 (seeded["baseline"],))
    conn.commit()
    port = _port(panel)
    cookie = _login(port)

    status, body = _post(port, "/api/replay/promote", cookie,
                         {"sha256": seeded["candidate"]})

    assert status == 409
    assert body["ok"] is False
    assert "threshold" in body["error"].lower()
    assert conn.execute("SELECT sha256 FROM replay_baseline").fetchone()[0] == (
        seeded["baseline"])


def test_promote_applies_the_deployment_thresholds(conn, fresh_db, panel, monkeypatch):
    # The deployment says three paired samples are needed; this set has two
    # (one knob per concern, resolved in config).
    monkeypatch.setenv("REPLAY_MIN_SAMPLES", "3")
    seeded = _seed(conn, baseline_sha=None)
    conn.execute("SELECT tomsquad_promote_baseline(%s, 'panel')",
                 (seeded["baseline"],))
    conn.commit()
    port = _port(panel)
    cookie = _login(port)

    status, body = _post(port, "/api/replay/promote", cookie,
                         {"sha256": seeded["candidate"]})

    assert status == 409
    assert "samples" in body["error"]


def test_promote_without_a_baseline_is_refused(conn, fresh_db, panel):
    seeded = _seed(conn, baseline_sha=None)   # no baseline pointer at all
    port = _port(panel)
    cookie = _login(port)

    status, body = _post(port, "/api/replay/promote", cookie,
                         {"sha256": seeded["candidate"]})

    assert status == 409
    assert "baseline" in body["error"]


def test_promote_refuses_an_unknown_candidate(conn, fresh_db, panel):
    seeded = _seed(conn)
    port = _port(panel)
    cookie = _login(port)

    status, body = _post(port, "/api/replay/promote", cookie, {"sha256": "f" * 64})

    assert status == 409
    assert body["ok"] is False
    assert "f" * 8 in body["error"]


def test_promote_refuses_the_baseline_itself(conn, fresh_db, panel):
    seeded = _seed(conn)
    port = _port(panel)
    cookie = _login(port)

    status, body = _post(port, "/api/replay/promote", cookie,
                         {"sha256": seeded["baseline"]})

    assert status == 409
    assert "baseline" in body["error"]


def test_promote_requires_a_sha256(conn, fresh_db, panel):
    _seed(conn)
    port = _port(panel)
    cookie = _login(port)

    for payload in ({}, {"sha256": ""}, {"sha256": 7}, {"sha256": "not-a-hash"}):
        status, body = _post(port, "/api/replay/promote", cookie, payload)
        assert status == 400, payload
        assert body["ok"] is False


def test_the_routes_need_a_session(conn, fresh_db, panel):
    _seed(conn)
    port = _port(panel)

    status, body = _get(port, "/api/replay", None)
    assert status == 401
    assert body == {"error": "authentication required"}

    status, body = _post(port, "/api/replay/promote", None, {"sha256": "a" * 64})
    assert status == 401


def test_promote_needs_the_custom_header(conn, fresh_db, panel):
    seeded = _seed(conn)
    port = _port(panel)
    cookie = _login(port)

    status, body = _post(port, "/api/replay/promote", cookie,
                         {"sha256": seeded["candidate"]}, csrf=False)

    assert status == 403
