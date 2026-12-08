"""tests/test_events_store.py — the run history, read from the events table.

The ``events`` table **is** the run history: there is one
writer, and the history answers questions — which executions
ran, what happened inside one, and how a Task got where it is — from the
table rather than from log files. History is read-only: it
writes no event row and adds no event family, and every configured secret
value and all credential-shaped text is already ``<redacted>`` in the stored
rows.

It also proves the writer's two promises the history depends on: a field
that cannot be serialized is stored as its repr (the event is never lost),
and a full writer queue drops and counts rather than blocking its caller.

The queue side runs against a fresh, migrated throwaway database
(``fresh_db``), with the process's event writer pointed at it.
"""

from __future__ import annotations

import json
import os
import queue as queue_mod
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import cli, config, debuglog, history, queue  # noqa: E402
from _support import _reset_sink  # noqa: E402,F401

# The attempts keys the *Panel views* contract lists for one attempt:
# the attempts table's columns, the Stage's type, the Worker's ordinal,
# "skills" empty where the column does not exist yet, and the attempt's
# "evidence" — selected so the Task view can read its flag list.
ATTEMPT_KEYS = {
    "id", "stage", "worker", "attempt_no", "outcome", "reason",
    "tests_total", "tests_failed", "tests_errors", "tokens_in", "tokens_out",
    "model_id", "started_at", "finished_at", "duration_ms", "failure_report",
    "skills", "evidence",
}


# --- seeding the queue ----------------------------------------------------------


def seed_project(conn, slug="tsq", owner="tsq-org", repo="tsq-target"):
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s) RETURNING id",
        (slug, owner, repo),
    ).fetchone()[0]
    conn.commit()
    return project_id


def seed_task(conn, project_id, *, title="A Task", state="building", claim_epoch=1, **fields):
    columns = {"project_id": project_id, "title": title, "acceptance": "true",
               "state": state, "created_by": "planner", "claim_epoch": claim_epoch}
    columns.update(fields)
    names = ", ".join(columns)
    placeholders = ", ".join(["%s"] * len(columns))
    task_id = conn.execute(
        f"INSERT INTO tasks ({names}) VALUES ({placeholders}) RETURNING id",
        tuple(columns.values()),
    ).fetchone()[0]
    conn.commit()
    return task_id


def seed_stage(conn, task_id, *, ordinal=0, type="test"):
    stage_id = conn.execute(
        "INSERT INTO task_stages (task_id, ordinal, type) VALUES (%s, %s, %s) RETURNING id",
        (task_id, ordinal, type),
    ).fetchone()[0]
    conn.commit()
    return stage_id


def seed_worker(conn, stage_id, *, ordinal=0, profile="builder"):
    worker_id = conn.execute(
        "INSERT INTO task_workers (stage_id, ordinal, profile) VALUES (%s, %s, %s) RETURNING id",
        (stage_id, ordinal, profile),
    ).fetchone()[0]
    conn.commit()
    return worker_id


def seed_attempt(conn, task_id, *, epoch, attempt_no=1, stage_id=None, worker_id=None,
                 outcome="running", reason=None, started=None, finished=None, **facts):
    columns = {"task_id": task_id, "epoch": epoch, "stage_id": stage_id,
               "worker_id": worker_id, "attempt_no": attempt_no, "outcome": outcome,
               "reason": reason,
               "started_at": started or datetime.now(timezone.utc), "finished_at": finished}
    columns.update(facts)
    names = ", ".join(columns)
    placeholders = ", ".join(["%s"] * len(columns))
    attempt_id = conn.execute(
        f"INSERT INTO attempts ({names}) VALUES ({placeholders}) RETURNING id",
        tuple(columns.values()),
    ).fetchone()[0]
    conn.commit()
    return attempt_id


# --- events_for -----------------------------------------------------------------


def test_events_for_returns_one_executions_events_in_id_order(conn, fresh_db):
    project = seed_project(conn)
    debuglog.configure_db(fresh_db)
    debuglog.emit("queue", "first", project=project, task=5, epoch=2, attempt=11, note="a")
    debuglog.emit("panel", "second", project=project, task=5, epoch=2, note="b")
    debuglog.emit("panel", "another_epoch", project=project, task=5, epoch=3)
    debuglog.emit("panel", "another_task", project=project, task=6, epoch=2)
    assert debuglog.flush(timeout=5.0) is True

    events = history.events_for(conn, 5, 2)

    assert [event["kind"] for event in events] == ["first", "second"]
    first, second = events
    assert first["id"] < second["id"]
    assert (first["component"], first["project"], first["task"], first["epoch"],
            first["attempt"]) == ("queue", "tsq", 5, 2, 11)
    assert (second["component"], second["task"], second["epoch"], second["attempt"]) == (
        "panel", 5, 2, None)
    assert first["fields"]["note"] == "a"
    assert first["ts"] is not None
    # The page resumes after an id, and a bound is a bound.
    assert [event["kind"] for event in history.events_for(conn, 5, 2, after_id=first["id"])] == ["second"]
    assert [event["kind"] for event in history.events_for(conn, 5, 2, limit=1)] == ["first"]
    assert history.events_for(conn, 5, 9) == []
    assert history.events_for(conn, 6, 2) != []


def _failing_execution(conn, fresh_db) -> int:
    """One execution: two requests answered, a gate passed, a gate refused, an
    endpoint error — and the attempts they belong to."""
    project = seed_project(conn)
    debuglog.configure_db(fresh_db)
    for kind, attempt, fields in [
            ("model.response", 11, {"turn": 1}),
            ("scheduler.gate", 11, {"gate": "paths", "passed": True}),
            ("scheduler.gate", 11, {"gate": "red", "passed": False}),
            ("attempt.retrying", 11, {"reason": "red: tests passed"}),
            ("model.response", 12, {"turn": 1}),
            ("model.error", 12, {"status": 400}),
            ("attempt.exhausted", 12, {"reason": "infra"})]:
        debuglog.emit("scheduler", kind, project=project, task=5, epoch=2,
                      attempt=attempt, **fields)
    assert debuglog.flush(timeout=5.0) is True
    return project


def test_events_for_filters_by_kind_and_by_attempt(conn, fresh_db):
    _failing_execution(conn, fresh_db)

    responses = history.events_for(conn, 5, 2, kinds=("model.response",))
    second = history.events_for(conn, 5, 2, attempt=12)
    both = history.events_for(conn, 5, 2, kinds=("model.response", "model.error"),
                              attempt=12)

    assert [event["attempt"] for event in responses] == [11, 12]
    assert [event["kind"] for event in second] == [
        "model.response", "model.error", "attempt.exhausted"]
    assert [event["kind"] for event in both] == ["model.response", "model.error"]


def test_events_for_can_answer_only_what_went_wrong(conn, fresh_db):
    """``errors`` keeps the refused gate and drops the passed one, and keeps
    every kind that names a failure — an error, a retry, an exhausted budget."""
    _failing_execution(conn, fresh_db)

    wrong = history.events_for(conn, 5, 2, errors=True)

    assert [(event["kind"], event["fields"].get("gate")) for event in wrong] == [
        ("scheduler.gate", "red"), ("attempt.retrying", None),
        ("model.error", None), ("attempt.exhausted", None)]


def test_a_filtered_page_resumes_after_its_last_id(conn, fresh_db):
    _failing_execution(conn, fresh_db)

    first = history.events_for(conn, 5, 2, errors=True, limit=3)
    rest = history.events_for(conn, 5, 2, errors=True, limit=3,
                              after_id=first[-1]["id"])

    assert [event["kind"] for event in first + rest] == [
        "scheduler.gate", "attempt.retrying", "model.error", "attempt.exhausted"]


def test_events_for_carries_no_secret_in_the_stored_row(conn, fresh_db, monkeypatch):
    """The history reads the same redacted rows the writer stored."""
    project = seed_project(conn)
    monkeypatch.setenv("PANEL_PASSWORD", "panel-secret-88")
    debuglog.configure_db(fresh_db)
    debuglog.emit("panel", "with_secret", project=project, task=5, epoch=1,
                  header="Bearer abc123def456")
    assert debuglog.flush(timeout=5.0) is True

    (event,) = history.events_for(conn, 5, 1)
    stored = json.dumps(event["fields"])
    assert "abc123def456" not in stored
    assert "<redacted>" in stored


# --- executions -----------------------------------------------------------------


def test_executions_lists_them_newest_first_with_counts_and_state(conn, fresh_db):
    alpha = seed_project(conn, slug="alpha")
    beta = seed_project(conn, slug="beta", owner="o", repo="beta")
    other = seed_task(conn, beta, title="Other", state="building", claim_epoch=1)
    older = seed_task(conn, alpha, title="Older", state="failed", claim_epoch=1)
    newest = seed_task(conn, alpha, title="Newest", state="done", claim_epoch=2)

    debuglog.configure_db(fresh_db)
    debuglog.emit("queue", "beta", project=beta, task=other, epoch=1)
    debuglog.emit("queue", "old-1", project=alpha, task=older, epoch=1)
    debuglog.emit("queue", "old-2", project=alpha, task=older, epoch=1)
    debuglog.emit("queue", "new-1", project=alpha, task=newest, epoch=2)
    debuglog.emit("panel", "new-2", project=alpha, task=newest, epoch=2)
    debuglog.emit("scheduler", "new-3", project=alpha, task=newest, epoch=2)
    debuglog.emit("sink", "process_only", note="belongs to no Task execution")
    assert debuglog.flush(timeout=5.0) is True

    rows = history.executions(conn)

    assert [(row["task"], row["epoch"]) for row in rows] == [
        (newest, 2), (older, 1), (other, 1)]
    assert [row["events"] for row in rows] == [3, 2, 1]
    assert rows[0]["project"] == "alpha"
    assert rows[0]["components"] == ["panel", "queue", "scheduler"]
    assert rows[0]["state"] == "done"
    assert rows[0]["first_ts"] <= rows[0]["last_ts"]
    assert rows[1]["state"] == "failed"
    assert rows[2]["project"] == "beta"
    assert rows[2]["components"] == ["queue"]
    assert rows[2]["state"] == "building"
    # The project filter is the slug; the limit bounds the page.
    assert [row["task"] for row in history.executions(conn, project="alpha")] == [newest, older]
    assert len(history.executions(conn, limit=1)) == 1
    assert history.executions(conn, project="nope") == []


# --- timeline -------------------------------------------------------------------


def test_timeline_joins_attempts_and_transitions(conn, fresh_db):
    project = seed_project(conn)
    task = seed_task(conn, project, title="Timeline", state="claimed",
                     claimed_by="builder-2", claim_epoch=2)
    stage = seed_stage(conn, task, ordinal=0, type="test")
    worker = seed_worker(conn, stage, ordinal=0, profile="builder")
    now = datetime.now(timezone.utc)
    first_attempt = seed_attempt(conn, task, epoch=1, attempt_no=1, stage_id=stage,
                                 worker_id=worker, outcome="fail", reason="tests 0",
                                 started=now - timedelta(minutes=10),
                                 finished=now - timedelta(minutes=9))
    second_attempt = seed_attempt(conn, task, epoch=1, attempt_no=2, stage_id=stage,
                                  worker_id=worker, outcome="pass", tests_total=12,
                                  started=now - timedelta(minutes=8),
                                  finished=now - timedelta(minutes=4))
    seed_attempt(conn, task, epoch=2, attempt_no=1, stage_id=stage, worker_id=worker,
                 outcome="running", started=now - timedelta(minutes=2))

    debuglog.configure_db(fresh_db)
    debuglog.emit("queue", "task.transition", project=project, task=task, epoch=1,
                  **{"from": "queued", "to": "claimed"})
    debuglog.emit("scheduler", "scheduler.gate", project=project, task=task, epoch=1,
                  attempt=first_attempt, gate="red", passed=False)
    assert queue.transition(conn, task, "building", claimant="builder-2", epoch=2) is True
    assert debuglog.flush(timeout=5.0) is True

    rows = history.timeline(conn, task)

    assert [row["epoch"] for row in rows] == [1, 2]  # oldest first
    finished_epoch, current_epoch = rows
    assert [attempt["id"] for attempt in finished_epoch["attempts"]] == [
        first_attempt, second_attempt]  # id order
    assert [attempt["attempt_no"] for attempt in finished_epoch["attempts"]] == [1, 2]
    assert set(finished_epoch["attempts"][0]) == ATTEMPT_KEYS
    assert finished_epoch["attempts"][0]["stage"] == "test"
    assert finished_epoch["attempts"][0]["worker"] == 0
    assert finished_epoch["attempts"][0]["outcome"] == "fail"
    assert finished_epoch["attempts"][0]["reason"] == "tests 0"
    assert finished_epoch["attempts"][0]["skills"] == []
    assert (finished_epoch["attempts"][1]["outcome"],
            finished_epoch["attempts"][1]["tests_total"]) == ("pass", 12)
    assert [transition["to"] for transition in finished_epoch["transitions"]] == ["claimed"]
    assert set(finished_epoch["transitions"][0]) == {"ts", "from", "to", "actor"}
    assert finished_epoch["transitions"][0]["from"] == "queued"
    assert finished_epoch["transitions"][0]["ts"] is not None
    assert finished_epoch["started_at"] <= finished_epoch["finished_at"]
    assert [attempt["outcome"] for attempt in current_epoch["attempts"]] == ["running"]
    assert [transition["to"] for transition in current_epoch["transitions"]] == ["building"]
    assert current_epoch["started_at"] is not None
    assert current_epoch["finished_at"] is None  # the current epoch, still building


def test_timeline_lists_an_execution_whose_events_never_landed(conn, fresh_db):
    """An execution is the attempts table's fact too, not only the events'."""
    project = seed_project(conn)
    task = seed_task(conn, project, title="Attempt only", state="done", claim_epoch=1)
    now = datetime.now(timezone.utc)
    seed_attempt(conn, task, epoch=1, attempt_no=1, outcome="pass",
                 started=now - timedelta(minutes=5), finished=now - timedelta(minutes=4))

    rows = history.timeline(conn, task)

    assert [row["epoch"] for row in rows] == [1]
    assert len(rows[0]["attempts"]) == 1
    assert rows[0]["transitions"] == []
    assert rows[0]["started_at"] is not None
    assert rows[0]["finished_at"] is not None
    assert history.timeline(conn, 999_999) == []


# --- read-only ------------------------------------------------------------------


def test_history_changes_no_event_row_and_adds_no_family(conn, fresh_db):
    project = seed_project(conn)
    task = seed_task(conn, project, title="Read only", state="done", claim_epoch=1)
    debuglog.configure_db(fresh_db)
    debuglog.emit("queue", "task.transition", project=project, task=task, epoch=1,
                  **{"from": "queued", "to": "claimed"})
    assert debuglog.flush(timeout=5.0) is True

    before = conn.execute(
        "SELECT id, component, kind, project_id, task_id, epoch, attempt_id, payload"
        " FROM events ORDER BY id").fetchall()

    history.executions(conn)
    history.events_for(conn, task, 1)
    history.timeline(conn, task)

    after = conn.execute(
        "SELECT id, component, kind, project_id, task_id, epoch, attempt_id, payload"
        " FROM events ORDER BY id").fetchall()
    assert after == before


# --- redaction ------------------------------------------------------------------


def test_every_configured_secret_and_credential_shape_is_redacted(conn, fresh_db,
                                                                  monkeypatch, tmp_path):
    token_file = tmp_path / "forgejo-bot-token"
    token_file.write_text("bot-token-55\n", encoding="utf-8")
    monkeypatch.setattr(config, "BOT_TOKEN_PATH", str(token_file))
    monkeypatch.setenv("POSTGRES_PASSWORD", "pg-secret-77")
    monkeypatch.setenv("PANEL_PASSWORD", "panel-secret-88")
    monkeypatch.setenv("WORKER_API_KEY", "worker-key-99")

    project = seed_project(conn)
    debuglog.configure_db(fresh_db)
    debuglog.emit(
        "panel", "test.secrets", project=project, task=5, epoch=1,
        dsn="postgresql://tomsquad:pg-secret-77@db:5432/tomsquad",  # secret-scan: allow — a fixture
        panel="PANEL_PASSWORD is panel-secret-88",
        worker="WORKER_API_KEY is worker-key-99",
        bot="the bot token is bot-token-55",
        bearer="Bearer abc123",
        clone="https://user:pw@example.org/repo.git",
        text="password=hunter2",
        nested={"deep": [{"note": "panel-secret-88 and bot-token-55"}],
                ("a", "b"): "worker-key-99"},
    )
    assert debuglog.flush(timeout=5.0) is True

    payload = conn.execute("SELECT payload FROM events WHERE kind = 'test.secrets'").fetchone()[0]
    stored = json.dumps(payload)
    for secret in ("pg-secret-77", "panel-secret-88", "worker-key-99", "bot-token-55",
                   "abc123", "user:pw", "hunter2"):
        assert secret not in stored, f"{secret!r} reached the events table"
    assert "<redacted>" in stored
    assert payload["bearer"] == "Bearer <redacted>"
    assert payload["clone"] == "https://<redacted>@example.org/repo.git"
    assert payload["text"] == "password=<redacted>"
    # Nested fields are redacted too.
    assert payload["nested"]["deep"][0]["note"] == "<redacted> and <redacted>"
    assert payload["nested"]["('a', 'b')"] == "<redacted>"


# --- the writer's promises ------------------------------------------------------


def test_a_field_that_is_not_json_serializable_is_stored_as_its_repr(conn, fresh_db):
    class Handle:
        def __repr__(self):
            return "<Handle 7>"

    class Hostile:
        def __repr__(self):
            raise RuntimeError("no repr for you")

    when = datetime(2026, 9, 23, 12, 0, tzinfo=timezone.utc)
    debuglog.configure_db(fresh_db)
    debuglog.emit("panel", "test.repr", project=1, task=1, epoch=1,
                  handle=Handle(), when=when, nested={"pair": {(1, 2): "kept"}})
    debuglog.emit("panel", "test.hostile", project=1, task=1, epoch=1, value=Hostile())
    assert debuglog.flush(timeout=5.0) is True

    row = conn.execute("SELECT payload FROM events WHERE kind = 'test.repr'").fetchone()
    assert row is not None, "a non-serializable field must never lose the event"
    payload = row[0]
    assert payload["handle"] == repr(Handle())
    assert payload["when"] == repr(when)
    assert payload["nested"]["pair"] == {"(1, 2)": "kept"}

    row = conn.execute("SELECT payload FROM events WHERE kind = 'test.hostile'").fetchone()
    assert row is not None, "a repr that raises must not lose the event either"
    assert row[0]["value"] == "<unserializable Hostile>"


def test_a_full_writer_queue_drops_and_counts_without_blocking(monkeypatch):
    debuglog._reset_state()
    # A queue of one, and a writer of this test's own pointed at a database
    # that is not there: the state the caller must survive without waiting.
    # The writer is started below, after the burst — a thread
    # that was already draining would let events through and the queue would
    # never fill, so the drop count would not be the deterministic 24. What
    # must not be assumed is a *sibling's* writer: this test used to rely on
    # one, and failed alone in a fresh process, where flush() has no thread
    # to consume the queued event and the pending drop report.
    dsn = "postgresql://tomsquad:x@127.0.0.1:1/tomsquad"
    monkeypatch.setattr(debuglog, "_db_dsn", dsn)
    # The queue is put in by hand, not with monkeypatch: the writer thread this
    # test starts outlives it, and monkeypatch's undo would leave the module
    # with no queue at all for that thread to poll. It is handed a normal one
    # in the finally, whatever happens below.
    debuglog._queue = queue_mod.Queue(maxsize=1)
    try:
        started = time.monotonic()
        for index in range(25):
            debuglog.emit("panel", "test.full", project=1, task=1, epoch=1, index=index)
        elapsed = time.monotonic() - started

        assert elapsed < 1.0, "a full writer queue must never block the caller"
        assert debuglog._dropped == 24

        debuglog.configure_db(dsn)
        assert debuglog.flush(timeout=0.5) is True
        assert debuglog._dropped == 24
    finally:
        debuglog._queue = queue_mod.Queue(maxsize=debuglog._QUEUE_MAX)


# --- the command line -----------------------------------------------------------


def test_the_cli_prints_the_executions_and_one_tasks_timeline(conn, fresh_db, capsys):
    project = seed_project(conn)
    task = seed_task(conn, project, title="Print me", state="claimed",
                     claimed_by="builder-1", claim_epoch=1)
    debuglog.configure_db(fresh_db)
    assert queue.transition(conn, task, "building", claimant="builder-1", epoch=1) is True
    assert debuglog.flush(timeout=5.0) is True

    open_a_connection = lambda: psycopg.connect(fresh_db)  # noqa: E731

    assert cli.main(["history"], connect=open_a_connection) == 0
    out = capsys.readouterr().out
    assert f"tsq task {task} e1" in out
    assert "building" in out

    assert cli.main(["history", "--project", "tsq"], connect=open_a_connection) == 0
    assert f"tsq task {task} e1" in capsys.readouterr().out

    assert cli.main(["history", "--task", str(task)], connect=open_a_connection) == 0
    out = capsys.readouterr().out
    assert f"Task {task}" in out
    assert "e1" in out
    assert "claimed -> building" in out

    assert cli.main(["history", "--project", "nope"], connect=open_a_connection) == 0
    assert capsys.readouterr().out.strip() == "no executions."


if __name__ == "__main__":
    raise SystemExit(__import__("pytest").main([os.path.abspath(__file__), "-q"]))


# --- why_failed -------------------------------------------------------------------
#
# "Why did it fail?" in one answer: the gate, the endpoint's own words where it
# refused a request, what the Worker last did, how its output ended and what it
# had spent — read from the attempt row and the execution's events, nothing else.


def _failed_task(conn, fresh_db):
    project = seed_project(conn)
    task = seed_task(conn, project, state="failed",
                     failure_reason="infra: EndpointError: HTTP 400: Bad Request")
    stage = seed_stage(conn, task, ordinal=2, type="implementation")
    worker = seed_worker(conn, stage, ordinal=1, profile="implementer")
    passed = seed_attempt(conn, task, epoch=1, attempt_no=1, outcome="pass")
    refused = seed_attempt(
        conn, task, epoch=1, attempt_no=1, stage_id=stage, worker_id=worker,
        outcome="fail", reason="red: 2 tests failed", tokens_in=900, tokens_out=90,
        turns=4, failure_report="gate: red\noutput:\n" + "\n".join(
            f"line {number}" for number in range(100)))
    failed = seed_attempt(
        conn, task, epoch=1, attempt_no=2, stage_id=stage, worker_id=worker,
        outcome="infra_error", reason="infra: EndpointError: HTTP 400: Bad Request",
        tokens_in=300, tokens_out=14, turns=3, model_id="a-model",
        model_usage=Jsonb({"a-model": {"tokens_in": 300, "tokens_out": 14}}),
        failure_report="gate: infra\noutput:\n",
        evidence=Jsonb({"endpoint": {"status": 400, "body": "{\"error\": \"bad\"}",
                                    "shape": {"roles": ["system", "user"]}}}))
    debuglog.configure_db(fresh_db)
    for turn, tool, target in [(1, "list_dir", "."), (1, "read_file", "calc.py"),
                               (2, "write_file", "calc.py"),
                               (2, "run", "python3 -m pytest -q")]:
        debuglog.emit("agent", "tool.call", project=project, task=task, epoch=1,
                      attempt=failed, turn=turn, tool=tool, target=target)
        # The loop also records each call's arguments and each result as a
        # blob, under the same kinds: a record of a blob is not a second call.
        debuglog.emit_blob("agent", "tool.call", "arguments", "{}", project=project,
                           task=task, epoch=1, attempt=failed)
        debuglog.emit("agent", "tool.result", project=project, task=task, epoch=1,
                      attempt=failed, turn=turn, tool=tool, result_bytes=20 * turn)
        debuglog.emit_blob("agent", "tool.result", "result", "x" * 106,
                           project=project, task=task, epoch=1, attempt=failed)
    for turn in (1, 2):
        debuglog.emit("agent", "model.response", project=project, task=task,
                      epoch=1, attempt=failed, turn=turn, tokens_in=150,
                      tokens_out=7)
    debuglog.emit("agent", "model.error", project=project, task=task, epoch=1,
                  attempt=failed, turn=3, status=400, body="{\"error\": \"bad\"}",
                  error="EndpointError")
    debuglog.emit("scheduler", "scheduler.gate", project=project, task=task,
                  epoch=1, attempt=refused, gate="red", passed=False,
                  detail="2 tests failed")
    assert debuglog.flush(timeout=5.0) is True
    return task, passed, refused, failed


def test_why_failed_answers_the_last_failed_attempt_in_one_piece(conn, fresh_db):
    task, _passed, _refused, failed = _failed_task(conn, fresh_db)

    why = history.why_failed(conn, task)

    assert why["task"] == {"id": task, "state": "failed", "failure_reason":
                           "infra: EndpointError: HTTP 400: Bad Request"}
    assert why["attempt"]["id"] == failed
    assert (why["attempt"]["stage"], why["attempt"]["profile"],
            why["attempt"]["attempt_no"], why["attempt"]["outcome"]) == (
        "implementation", "implementer", 2, "infra_error")
    assert (why["gate"], why["detail"]) == (
        "infra", "EndpointError: HTTP 400: Bad Request")
    assert why["endpoint"] == {"status": 400, "body": "{\"error\": \"bad\"}",
                               "shape": {"roles": ["system", "user"]}}
    # The last three things the Worker did, oldest first, each with its result.
    assert [(action["turn"], action["tool"], action["target"], action["result_bytes"])
            for action in why["last_actions"]] == [
        (1, "read_file", "calc.py", 20), (2, "write_file", "calc.py", 40),
        (2, "run", "python3 -m pytest -q", 40)]
    # What it had spent: the row, and the events' own sum beside it.
    assert why["tokens"] == {"tokens_in": 300, "tokens_out": 14, "turns": 3,
                             "requests_answered": 2, "events_tokens_in": 300,
                             "events_tokens_out": 14}


def test_why_failed_reads_a_named_attempt_and_the_end_of_its_output(conn, fresh_db):
    task, _passed, refused, _failed = _failed_task(conn, fresh_db)

    why = history.why_failed(conn, task, attempt=refused)

    assert why["attempt"]["id"] == refused
    assert (why["gate"], why["detail"]) == ("red", "2 tests failed")
    assert why["endpoint"] is None
    assert why["gates"] == [{"gate": "red", "detail": "2 tests failed"}]
    tail = why["output_tail"].splitlines()
    assert len(tail) == history.WHY_TAIL_LINES and tail[-1] == "line 99"
    assert why["last_actions"] == []


def test_why_failed_of_a_task_with_no_failed_attempt_says_so(conn, fresh_db):
    project = seed_project(conn)
    task = seed_task(conn, project, state="reviewing")
    seed_attempt(conn, task, epoch=1, outcome="pass")

    why = history.why_failed(conn, task)

    assert why["attempt"] is None and why["task"]["state"] == "reviewing"
    assert history.why_failed(conn, 999_999) is None
    # An attempt of another Task is not this Task's.
    other = seed_attempt(conn, seed_task(conn, project), epoch=1, outcome="fail")
    assert history.why_failed(conn, task, attempt=other)["attempt"] is None
