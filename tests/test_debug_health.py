"""tests/test_debug_health.py — the debug view and the sink's health.

A debug system that cannot say it is broken is worse than none, because it is
trusted. Three promises are proved here, and each of them is
the whole point of this module:

- **The sink reports its own health.** A JSONL or blob write that fails is a
  ``debug.write_failed`` event — at most once per directory per hour — a
  database writer that drops events reports ``debug.dropped`` with the count,
  and ``debug.cap_reached`` stays as it was built. Reporting never raises into
  a caller and never changes a verdict.
- **The sink prunes itself.** ``prune`` removes the execution directories older
  than ``retention_days``, then the oldest until the total is under
  ``max_total_bytes``, never one named in ``keep``, and emits one
  ``debug.pruned``. The caps are ``AGENTCTL_DEBUG_RETENTION_DAYS``
  (14) and ``AGENTCTL_DEBUG_MAX_TOTAL_BYTES`` (5368709120).
- **The panel lists, reads and serves executions.** ``GET
  /api/debug/executions`` is the history's own list plus whether a sink
  directory exists, ``GET /api/debug/executions/<task>/<epoch>`` is one
  execution's events, and ``GET /api/debug/blob?path=`` serves a blob
  read-only from the debug root — never ``..``, never an absolute path, never a
  symlink out of the root, and never without a session.

Every wait here is bounded: the panel server is polled with a deadline and the
socket has a timeout, so a route that would block fails the test instead of
hanging the run. Nothing waits on a thread, a lock or a stream without a limit.
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import builder, config, debuglog, history  # noqa: E402
from planner_panel import server  # noqa: E402
from _support import start_server  # noqa: E402,F401

PASSWORD = "panel-pass-123"

# The defaults: 14 days, 5 GiB.
DEFAULT_RETENTION_DAYS = 14
DEFAULT_MAX_TOTAL_BYTES = 5368709120

DAY = 86400.0
HOUR = 3600.0

# The one blob the route may serve, exactly as an event records it.
BLOB_REL = "p1/t1-e1/blobs/transcript-1"

EXECUTION_KEYS = {"project", "task", "epoch", "first_ts", "last_ts", "events",
                  "components", "state", "sink"}

EVENT_KEYS = {"id", "ts", "component", "kind", "project", "task", "epoch",
              "attempt", "fields"}


# --- fixtures -------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_sink(monkeypatch):
    """A pristine sink per test: no writer, no counters, no cached switch."""
    debuglog._reset_state()
    monkeypatch.delenv("AGENTCTL_DEBUG", raising=False)
    monkeypatch.delenv("AGENTCTL_DEBUG_ROOT", raising=False)
    monkeypatch.delenv("AGENTCTL_DEBUG_RETENTION_DAYS", raising=False)
    monkeypatch.delenv("AGENTCTL_DEBUG_MAX_TOTAL_BYTES", raising=False)
    yield
    debuglog._reset_state()


@pytest.fixture
def debug_root(tmp_path, monkeypatch):
    """The debug root, as ``AGENTCTL_DEBUG_ROOT`` names it."""
    root = tmp_path / "debug"
    root.mkdir()
    monkeypatch.setenv("AGENTCTL_DEBUG_ROOT", str(root))
    return root


@pytest.fixture
def sink_on(debug_root, monkeypatch):
    """The same root with the JSONL sink switched on."""
    monkeypatch.setenv("AGENTCTL_DEBUG", "1")
    return debug_root


@pytest.fixture
def seeded(conn):
    """One project and one Task, as the history's own query needs them."""
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s) RETURNING id",
        ("debughtml", "tommy", "debughtml-repo"),
    ).fetchone()[0]
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (project_id, "a task", "true", "planner", "parked"),
    ).fetchone()[0]
    conn.commit()
    return {"project": project_id, "task": task_id, "slug": "debughtml"}


# --- seeding a sink -------------------------------------------------------------


def make_exec(root, project=1, task=1, epoch=1, *, age_days=0.0, size=0,
              blob=True) -> Path:
    """One execution directory — ``<root>/p<project>/t<task>-e<epoch>/``.

    ``age_days`` backdates every file in it, so the pruner reads it as that old,
    and ``blob`` gives it a ``blobs/`` file of ``size`` bytes.
    """
    directory = root / f"p{project}" / f"t{task}-e{epoch}"
    (directory / "blobs").mkdir(parents=True)
    (directory / "panel.jsonl").write_text("{}\n", encoding="utf-8")
    if blob and size:
        (directory / "blobs" / "transcript-1").write_bytes(b"x" * size)
    when = time.time() - age_days * DAY
    for path in directory.rglob("*"):
        os.utime(path, (when, when))
    os.utime(directory, (when, when))
    return directory


def make_process_dir(root, *, age_days=0.0) -> Path:
    """One no-Task directory: ``<root>/_process/<component>-<pid>-<start>/``."""
    directory = root / "_process" / "sink-123-456"
    directory.mkdir(parents=True)
    (directory / "sink.jsonl").write_text("{}\n", encoding="utf-8")
    when = time.time() - age_days * DAY
    for path in directory.rglob("*"):
        os.utime(path, (when, when))
    os.utime(directory, (when, when))
    return directory


def free_bytes(root: Path) -> int:
    return sum(path.stat().st_size for path in root.rglob("*") if path.is_file())


def events_of_kind(fresh_db, kind, *, timeout=5.0) -> list[dict]:
    """The ``kind`` rows in the events table, once the writer has drained.

    The events table is the run history and this file's database is the
    session's, so a test that wants only its own rows clears them first
    (``forget_events``) — nothing here is inferred from a previous test.
    """
    assert debuglog.flush(timeout=timeout) is True, "the event writer never drained"
    return _rows_of_kind(fresh_db, kind)


def _rows_of_kind(fresh_db, kind) -> list[dict]:
    connection = psycopg.connect(fresh_db)
    try:
        rows = connection.execute(
            "SELECT component, project_id, task_id, epoch, attempt_id, payload"
            " FROM events WHERE kind = %s ORDER BY id", (kind,)
        ).fetchall()
        connection.commit()
    finally:
        connection.close()
    return [
        {"component": component, "project": project, "task": task, "epoch": epoch,
         "attempt": attempt, "fields": payload or {}}
        for component, project, task, epoch, attempt, payload in rows
    ]


def forget_events(fresh_db, *kinds) -> None:
    """Remove the named event kinds, so a test sees only what it caused.

    The database is the session's and the events table is the run history;
    a health test must not read a previous test's rows as its own.

    The writer drains *first*: ``configure_db`` runs a background writer, so an
    event that has been emitted may still be sitting in its queue. Draining
    before the DELETE puts every row emitted so far in the table, so the DELETE
    leaves none of them behind — a row that landed after it would be read as a
    later test's own. A test that asserts on an event it causes therefore
    clears the kind *before* the action, never after it: clearing afterwards
    would delete that event, because the drain would have written it.
    """
    assert debuglog.flush(timeout=5.0) is True, "the event writer never drained"
    connection = psycopg.connect(fresh_db)
    try:
        connection.execute("DELETE FROM events WHERE kind = ANY(%s)", (list(kinds),))
        connection.commit()
    finally:
        connection.close()


def _block(directory: Path) -> None:
    """Put a regular file where an execution directory must go."""
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.write_text("a file where the directory must go", encoding="utf-8")


# --- the panel on an ephemeral port ---------------------------------------------


@pytest.fixture()
def panel(fresh_db, monkeypatch):
    """The panel server, its ``deps.db()`` pointed at the throwaway database."""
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


def request(port, method, path, *, headers=None, body=None):
    """One request with a bounded socket: a blocked route raises, never hangs."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def login(port) -> str:
    payload = json.dumps({"password": PASSWORD}).encode("utf-8")
    status, headers, _ = request(
        port, "POST", "/api/login", body=payload,
        headers={"Content-Type": "application/json",
                 "X-Requested-With": "tomsquad",
                 "Content-Length": str(len(payload))})
    assert status == 200, f"login answered {status}"
    for name, value in headers.items():
        if name.lower() == "set-cookie" and value.startswith("tomsquad_session="):
            return value.split(";")[0]
    raise AssertionError("no session cookie")


def get(port, path, cookie=None):
    headers = {"Cookie": cookie} if cookie else {}
    return request(port, "GET", path, headers=headers)


def blob_url(path: str) -> str:
    return "/api/debug/blob?" + urllib.parse.urlencode({"path": path})


# ---------------------------------------------------------------------------
# 1. prune: by age, by size, and never one in keep
# ---------------------------------------------------------------------------


def test_prune_removes_an_execution_older_than_retention(debug_root):
    stale = make_exec(debug_root, task=1, epoch=1, age_days=30)
    fresh = make_exec(debug_root, task=2, epoch=1, age_days=1)

    result = debuglog.prune(debug_root, retention_days=14,
                            max_total_bytes=DEFAULT_MAX_TOTAL_BYTES)

    assert not stale.exists()
    assert fresh.exists()
    assert result["removed"] == 1
    assert result["freed_bytes"] > 0
    assert result["total_bytes"] == free_bytes(debug_root)


def test_prune_removes_the_oldest_first_until_under_the_size_cap(debug_root):
    # Nothing ages out (retention is effectively forever), so the size cap
    # alone decides — and it must take the oldest first, then stop.
    oldest = make_exec(debug_root, task=1, epoch=1, age_days=3, size=500_000)
    middle = make_exec(debug_root, task=2, epoch=1, age_days=2, size=500_000)
    newest = make_exec(debug_root, task=3, epoch=1, age_days=1, size=500_000)
    cap = free_bytes(debug_root) - 400_000

    result = debuglog.prune(debug_root, retention_days=365_000,
                            max_total_bytes=cap)

    assert not oldest.exists()
    assert middle.exists() and newest.exists()
    assert result["removed"] == 1
    assert result["total_bytes"] <= cap
    assert result["total_bytes"] == free_bytes(debug_root)


def test_prune_keeps_going_while_the_sink_is_still_over_the_cap(debug_root):
    oldest = make_exec(debug_root, task=1, epoch=1, age_days=3, size=500_000)
    middle = make_exec(debug_root, task=2, epoch=1, age_days=2, size=500_000)
    newest = make_exec(debug_root, task=3, epoch=1, age_days=1, size=500_000)
    # A cap no single execution can satisfy: everything has to go, oldest first.
    cap = min(free_bytes(debug_root / "p1" / "t1-e1"), 1) * 4 // 5

    result = debuglog.prune(debug_root, retention_days=365_000,
                            max_total_bytes=cap)

    assert result["removed"] == 3
    assert not oldest.exists() and not middle.exists() and not newest.exists()
    assert result["total_bytes"] == 0 == free_bytes(debug_root)


def test_prune_takes_the_age_first_and_the_size_after_it(debug_root):
    """Both rules, in their fixed order: age, then the cap on the rest."""
    ancient = make_exec(debug_root, task=1, epoch=1, age_days=90, size=10_000)
    old = make_exec(debug_root, task=2, epoch=1, age_days=60, size=10_000)
    not_old_enough_but_named_by_the_cap = make_exec(debug_root, task=3, epoch=1,
                                                    age_days=20, size=500_000)
    fresh = make_exec(debug_root, task=4, epoch=1, age_days=1, size=10_000)
    total = free_bytes(debug_root)

    result = debuglog.prune(debug_root, retention_days=14,
                            max_total_bytes=total - 400_000)

    # The age pass takes the two past retention; the size pass then takes the
    # oldest of what is left, and stops as soon as the total is under the cap.
    assert not ancient.exists()
    assert not old.exists()
    assert not not_old_enough_but_named_by_the_cap.exists()
    assert fresh.exists()
    assert result["removed"] == 3
    assert result["total_bytes"] == free_bytes(debug_root)


def test_prune_never_removes_an_execution_named_in_keep(debug_root):
    kept = make_exec(debug_root, project=7, task=2, epoch=1, age_days=90, size=500_000)
    # Younger and smaller than the kept one, so the kept one is the pruner's
    # first choice — by age and by the size cap — and must still survive.
    stale = make_exec(debug_root, task=1, epoch=1, age_days=60, size=100)
    other = make_exec(debug_root, task=2, epoch=1, age_days=30, size=100)

    result = debuglog.prune(debug_root, retention_days=1, max_total_bytes=1,
                            keep={(7, 2, 1)})

    assert kept.exists(), "an execution named in keep was removed"
    assert not stale.exists()
    assert not other.exists()
    assert result["removed"] == 2
    assert result["total_bytes"] == free_bytes(debug_root)


def test_prune_emits_exactly_one_debug_pruned(fresh_db, debug_root):
    debuglog.configure_db(fresh_db)
    # Cleared before the prune, not after it: the emit is asynchronous, so a
    # clear afterwards would delete the very event this test asserts on.
    forget_events(fresh_db, "debug.pruned")
    make_exec(debug_root, task=1, epoch=1, age_days=30)
    make_exec(debug_root, task=2, epoch=1, age_days=30)
    make_exec(debug_root, task=3, epoch=1, age_days=1)

    result = debuglog.prune(debug_root, retention_days=14,
                            max_total_bytes=DEFAULT_MAX_TOTAL_BYTES)
    events = events_of_kind(fresh_db, "debug.pruned")

    assert len(events) == 1
    event = events[0]
    assert event["component"] == "sink"
    assert event["fields"]["removed"] == result["removed"] == 2
    assert event["fields"]["freed_bytes"] == result["freed_bytes"]
    assert event["fields"]["total_bytes"] == result["total_bytes"]
    assert result["total_bytes"] == free_bytes(debug_root)


def test_prune_removes_nothing_when_nothing_is_old_or_over_the_cap(debug_root):
    fresh = make_exec(debug_root, task=1, epoch=1, age_days=1)
    before = free_bytes(debug_root)

    result = debuglog.prune(debug_root, retention_days=14,
                            max_total_bytes=DEFAULT_MAX_TOTAL_BYTES)

    assert fresh.exists()
    assert result == {"removed": 0, "freed_bytes": 0, "total_bytes": before}


def test_prune_is_at_home_with_a_root_that_does_not_exist(tmp_path):
    missing = tmp_path / "never-created"

    result = debuglog.prune(missing, retention_days=14,
                            max_total_bytes=DEFAULT_MAX_TOTAL_BYTES)

    assert result == {"removed": 0, "freed_bytes": 0, "total_bytes": 0}
    assert not missing.exists()


def test_prune_also_takes_the_process_directories(debug_root):
    process = make_process_dir(debug_root, age_days=90)
    execution = make_exec(debug_root, task=1, epoch=1, age_days=90)

    debuglog.prune(debug_root, retention_days=14,
                   max_total_bytes=DEFAULT_MAX_TOTAL_BYTES)

    assert not process.exists()
    assert not execution.exists()


# ---------------------------------------------------------------------------
# 2. the caps and their defaults
# ---------------------------------------------------------------------------


def test_the_caps_default_to_fourteen_days_and_five_gib(monkeypatch):
    monkeypatch.delenv("AGENTCTL_DEBUG_RETENTION_DAYS", raising=False)
    monkeypatch.delenv("AGENTCTL_DEBUG_MAX_TOTAL_BYTES", raising=False)

    assert debuglog.retention_days() == DEFAULT_RETENTION_DAYS
    assert debuglog.max_total_bytes() == DEFAULT_MAX_TOTAL_BYTES


def test_the_caps_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("AGENTCTL_DEBUG_RETENTION_DAYS", "3")
    monkeypatch.setenv("AGENTCTL_DEBUG_MAX_TOTAL_BYTES", "1024")

    assert debuglog.retention_days() == 3
    assert debuglog.max_total_bytes() == 1024


def test_a_cap_that_is_not_a_number_falls_back_to_the_default(monkeypatch):
    monkeypatch.setenv("AGENTCTL_DEBUG_RETENTION_DAYS", "fourteen")
    monkeypatch.setenv("AGENTCTL_DEBUG_MAX_TOTAL_BYTES", "")

    assert debuglog.retention_days() == DEFAULT_RETENTION_DAYS
    assert debuglog.max_total_bytes() == DEFAULT_MAX_TOTAL_BYTES


# ---------------------------------------------------------------------------
# 3. health events: write failures, drops, and never raising
# ---------------------------------------------------------------------------


def test_a_failing_jsonl_write_emits_debug_write_failed_and_never_raises(
        fresh_db, sink_on):
    debuglog.configure_db(fresh_db)
    forget_events(fresh_db, "debug.write_failed")
    blocked = sink_on / "p1" / "t1-e1"
    _block(blocked)

    assert debuglog.emit("panel", "test.blocked", project=1, task=1, epoch=1) is None
    events = events_of_kind(fresh_db, "debug.write_failed")

    assert len(events) == 1
    event = events[0]
    assert event["component"] == "sink"
    assert event["fields"]["path"] == str(blocked)
    assert isinstance(event["fields"]["error"], str) and event["fields"]["error"]


def test_a_failing_blob_write_emits_debug_write_failed(fresh_db, sink_on):
    debuglog.configure_db(fresh_db)
    forget_events(fresh_db, "debug.write_failed")
    _block(sink_on / "p1" / "t1-e1" / "blobs")

    debuglog.emit_blob("panel", "transcript", "name", "content",
                       project=1, task=1, epoch=1)
    events = events_of_kind(fresh_db, "debug.write_failed")

    assert len(events) == 1
    assert events[0]["fields"]["path"] == str(sink_on / "p1" / "t1-e1")


def test_a_write_failure_is_reported_at_most_once_per_directory_per_hour(
        fresh_db, sink_on):
    debuglog.configure_db(fresh_db)
    forget_events(fresh_db, "debug.write_failed")
    blocked = sink_on / "p1" / "t1-e1"
    _block(blocked)

    debuglog.emit("panel", "test.blocked.one", project=1, task=1, epoch=1)
    debuglog.emit("panel", "test.blocked.two", project=1, task=1, epoch=1)
    debuglog.emit_blob("panel", "transcript", "n", "c", project=1, task=1, epoch=1)
    assert len(events_of_kind(fresh_db, "debug.write_failed")) == 1

    # ... and once the hour is up, the same directory is reported again.
    with debuglog._lock:
        debuglog._write_reported[str(blocked)] = time.monotonic() - 2 * HOUR
    debuglog.emit("panel", "test.blocked.three", project=1, task=1, epoch=1)
    assert len(events_of_kind(fresh_db, "debug.write_failed")) == 2


def test_a_health_event_goes_to_the_events_table_and_not_to_the_sink(
        fresh_db, sink_on):
    """The report of a failing sink is not written by the sink.

    Otherwise a broken sink would report its own failure with the write that
    failed, over and over. The event is the ``events`` row, which is always on,
    and the execution's own file — which is what failed — carries no health
    kind.
    """
    debuglog.configure_db(fresh_db)
    forget_events(fresh_db, "debug.write_failed")
    blocked = sink_on / "p1" / "t1-e1"
    _block(blocked)

    debuglog.emit("panel", "test.blocked", project=1, task=1, epoch=1)
    events = events_of_kind(fresh_db, "debug.write_failed")

    assert len(events) == 1
    assert [event["fields"]["path"] for event in events] == [str(blocked)]
    assert blocked.is_file()  # the sink wrote nothing; this is still the blocker


def test_a_blob_that_cannot_be_written_never_raises_into_a_caller(sink_on):
    """The sink is on and the blob cannot land: emit still returns None."""
    _block(sink_on / "p1" / "t1-e1" / "blobs")

    assert debuglog.emit("panel", "test.blocked", project=1, task=1, epoch=1) is None
    assert debuglog.emit_blob("panel", "b", "n", "c", project=1, task=1, epoch=1) is None
    assert debuglog._failures() >= 1
    # And emit() keeps working for a good path afterwards.
    debuglog.emit("panel", "test.after", project=2, task=1, epoch=1)
    assert (sink_on / "p2" / "t1-e1" / "panel.jsonl").exists()


def _due() -> None:
    """Make the next drop report due, whatever the clock says."""
    with debuglog._lock:
        debuglog._dropped_reported_at = 0.0


def _hold_queue(monkeypatch, fresh_db):
    """Swap in a one-slot, already-full queue and return the real one.

    The real queue must come back before the report is made: a full queue
    would drop the report too, and the row is what is under test.
    """
    real_queue = debuglog._queue
    monkeypatch.setattr(debuglog, "_queue", debuglog._queue_mod.Queue(maxsize=1))
    debuglog._queue.put_nowait({"component": "sink", "kind": "filler", "project": None,
                                "task": None, "epoch": None, "attempt": None})
    return real_queue


def test_dropped_events_are_reported_with_their_count(fresh_db, monkeypatch):
    """A full queue drops events, and the drop is a ``debug.dropped`` with a count.

    One drop is deterministic: the queue holds exactly one filler, so the emit
    after it cannot be queued — and the automatic report that emit triggers is
    silenced, so the call under test is the one that reports.
    """
    debuglog.configure_db(fresh_db)
    forget_events(fresh_db, "debug.dropped")
    real_queue = _hold_queue(monkeypatch, fresh_db)
    real = debuglog._report_drops
    monkeypatch.setattr(debuglog, "_report_drops", lambda: 0)
    debuglog.emit("panel", "test.dropped", project=1, task=1, epoch=1)
    monkeypatch.setattr(debuglog, "_report_drops", real)

    assert debuglog._dropped == 1
    # The queue is healthy again before the report, so the row is written.
    monkeypatch.setattr(debuglog, "_queue", real_queue)
    _due()
    assert debuglog._report_drops() == 1

    events = events_of_kind(fresh_db, "debug.dropped")
    assert len(events) == 1
    assert events[0]["component"] == "sink"
    assert events[0]["fields"]["count"] == 1


def test_a_drop_report_carries_only_what_is_new_since_the_last_one(fresh_db,
                                                                  monkeypatch):
    """Each report carries the drops since the previous one, not all of them."""
    debuglog.configure_db(fresh_db)
    forget_events(fresh_db, "debug.dropped")
    real_queue = _hold_queue(monkeypatch, fresh_db)
    real = debuglog._report_drops
    monkeypatch.setattr(debuglog, "_report_drops", lambda: 0)
    debuglog.emit("panel", "test.dropped.one", project=1, task=1, epoch=1)
    debuglog.emit("panel", "test.dropped.two", project=1, task=1, epoch=1)
    monkeypatch.setattr(debuglog, "_report_drops", real)
    assert debuglog._dropped == 2

    # The first report carries both drops, and is written on a healthy queue.
    monkeypatch.setattr(debuglog, "_queue", real_queue)
    _due()
    assert debuglog._report_drops() == 2

    # The second carries none: the first report already told the whole count.
    _due()
    assert debuglog._report_drops() == 0

    counts = [event["fields"]["count"]
              for event in events_of_kind(fresh_db, "debug.dropped")]
    assert counts == [2]


def test_health_reporting_never_raises_when_unconfigured(sink_on):
    """No database, no writer: the health path still returns quietly."""
    _block(sink_on / "p1" / "t1-e1")

    assert debuglog.emit("panel", "test.no_db", project=1, task=1, epoch=1) is None
    assert debuglog._report_drops() == 0


def test_cap_reached_is_still_exactly_as_it_was_built(sink_on, monkeypatch):
    monkeypatch.setenv("AGENTCTL_DEBUG_MAX_EXEC_BYTES", "100")
    directory = sink_on / "p1" / "t1-e1"

    debuglog.emit_blob("panel", "transcript", "one", "B" * 300,
                       project=1, task=1, epoch=1)
    debuglog.emit_blob("panel", "transcript", "two", "C" * 50,
                       project=1, task=1, epoch=1)

    values = [json.loads(line) for line
              in (directory / "panel.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [value["kind"] for value in values].count("debug.cap_reached") == 1
    assert not any(value["kind"] == "debug.write_failed" for value in values)


# ---------------------------------------------------------------------------
# 4. the builder's pruning thread
# ---------------------------------------------------------------------------


def test_the_builder_starts_one_pruner_under_its_supervisor(monkeypatch, fresh_db):
    """One pruning loop under the supervisor, joined by ``stop_all``.

    It runs at start and every hour, with ``keep`` the executions in flight.
    """
    seen = threading.Event()

    class FakePruner:
        interval_s = 3600.0

        def __init__(self, *args, **kwargs):
            pass

        def run(self, stop):
            seen.set()
            assert stop.wait(10) is True  # ends because stop_all set it

    monkeypatch.setattr(builder, "DebugPruner", FakePruner)
    instance = builder.Builder(lambda: psycopg.connect(fresh_db),
                               rescan_interval=60, heartbeat_interval=60)
    try:
        instance.start_debug_pruner()
        assert seen.wait(5), "the pruner thread never ran"
        assert len(instance._lifecycle_threads) == 1
    finally:
        instance.stop_all()


def test_the_pruner_runs_at_start_and_then_waits_the_hour(monkeypatch, debug_root):
    """``run_once`` happens before the first wait, and ``stop`` ends the thread."""
    calls = []
    monkeypatch.setattr(builder.DebugPruner, "run_once",
                        lambda self: calls.append(self.interval_s))
    pruner = builder.DebugPruner(builder.InFlight(), debug_root,
                                 retention_days=14, max_total_bytes=1024)
    stop = threading.Event()
    thread = threading.Thread(target=pruner.run, args=(stop,), daemon=True)
    thread.start()
    time.sleep(0.3)
    stop.set()
    thread.join(timeout=5)

    assert not thread.is_alive()
    assert calls, "the pruner never made its first pass"


def test_the_pruner_keeps_the_executions_in_flight(debug_root):
    """``keep`` is the executions in flight: their directories are never pruned."""
    in_flight = builder.InFlight()
    in_flight.add(9, 5, 3, "2026-01-01T00:00:00+00:00")
    running = make_exec(debug_root, project=9, task=5, epoch=3, age_days=90)
    stale = make_exec(debug_root, project=1, task=1, epoch=1, age_days=90)
    pruner = builder.DebugPruner(in_flight, debug_root,
                                 retention_days=14, max_total_bytes=1)

    pruner.run_once()

    assert running.exists(), "the pruner removed an execution that is in flight"
    assert not stale.exists()


# ---------------------------------------------------------------------------
# 5. the panel: executions, one execution, and its blobs
# ---------------------------------------------------------------------------


def test_the_executions_route_lists_what_history_returns(panel, conn, fresh_db, seeded):
    debuglog.configure_db(fresh_db)
    debuglog.emit("builder", "task.claimed", project=seeded["project"],
                  task=seeded["task"], epoch=2)
    assert debuglog.flush(timeout=5.0) is True
    port = panel.server_address[1]

    expected = history.executions(conn)
    status, _, body = get(port, "/api/debug/executions", login(port))

    assert status == 200
    data = json.loads(body)
    assert set(data) == {"executions"}
    assert data["executions"], "the route answered no executions"
    assert [(row["project"], row["task"], row["epoch"]) for row in data["executions"]] \
        == [(row["project"], row["task"], row["epoch"]) for row in expected]
    for row in data["executions"]:
        assert set(row) == EXECUTION_KEYS
        assert row["sink"] is False  # no sink directory exists for it


def test_the_executions_route_says_when_a_sink_directory_exists(panel, conn, fresh_db,
                                                                 seeded, debug_root):
    debuglog.configure_db(fresh_db)
    debuglog.emit("builder", "task.claimed", project=seeded["project"],
                  task=seeded["task"], epoch=5)
    assert debuglog.flush(timeout=5.0) is True
    make_exec(debug_root, project=seeded["project"], task=seeded["task"], epoch=5)

    port = panel.server_address[1]
    status, _, body = get(port, "/api/debug/executions", login(port))

    assert status == 200
    row = next(row for row in json.loads(body)["executions"] if row["epoch"] == 5)
    assert row["sink"] is True


def test_one_execution_route_answers_its_events_in_order(panel, conn, fresh_db, seeded):
    debuglog.configure_db(fresh_db)
    project, task = seeded["project"], seeded["task"]
    debuglog.emit("builder", "one", project=project, task=task, epoch=4)
    debuglog.emit("gates", "two", project=project, task=task, epoch=4)
    debuglog.emit("builder", "other_epoch", project=project, task=task, epoch=9)
    assert debuglog.flush(timeout=5.0) is True
    port = panel.server_address[1]

    status, _, body = get(port, f"/api/debug/executions/{task}/4", login(port))

    assert status == 200, body
    events = json.loads(body)["events"]
    assert [event["kind"] for event in events] == ["one", "two"]
    assert set(events[0]) == EVENT_KEYS


def test_one_execution_route_pages_and_filters(panel, conn, fresh_db, seeded):
    """A long execution is read page by page, and a question — only the
    errors, only one kind, only one attempt — is answered without the rest.
    The page says where the next one starts, or ``null`` when it was the last:
    nothing is cut off without a word."""
    debuglog.configure_db(fresh_db)
    project, task = seeded["project"], seeded["task"]
    for number in range(5):
        debuglog.emit("agent", "model.response", project=project, task=task,
                      epoch=4, turn=number)
    debuglog.emit("agent", "model.error", project=project, task=task, epoch=4,
                  status=400)
    assert debuglog.flush(timeout=5.0) is True
    port = panel.server_address[1]
    cookie = login(port)

    def page(query):
        status, _, body = get(port, f"/api/debug/executions/{task}/4?{query}", cookie)
        assert status == 200, body
        return json.loads(body)

    # The route records its own read under the same execution, so the pages
    # are asked for the Worker's kinds: what they hold then stands still.
    worker = "kind=model.response,model.error"
    first = page(f"{worker}&limit=4")
    assert len(first["events"]) == 4 and first["next"] == first["events"][-1]["id"]
    second = page(f"{worker}&limit=4&after={first['next']}")
    assert [event["kind"] for event in second["events"]] == [
        "model.response", "model.error"]
    assert second["next"] is None

    assert [event["kind"] for event in page("errors=1")["events"]] == ["model.error"]
    assert len(page("kind=model.response")["events"]) == 5
    assert len(page("kind=model.response,model.error")["events"]) == 6
    assert page("attempt=99")["events"] == []
    # A bound that cannot be read is the default, never an error and never all.
    assert len(page(f"{worker}&limit=nope")["events"]) == 6
    assert len(page(f"{worker}&limit=0")["events"]) == 1


def test_the_why_route_answers_one_failed_attempt(panel, conn, fresh_db, seeded):
    """``GET /api/debug/why/<task>`` is the history's own answer as JSON, and a
    Task nobody filed is a 404 that names it."""
    task = seeded["task"]
    attempt_id = conn.execute(
        "INSERT INTO attempts (task_id, epoch, attempt_no, outcome, reason,"
        " tokens_in, tokens_out, turns, started_at, finished_at)"
        " VALUES (%s, 1, 1, 'fail', 'paths: stray.txt', 10, 2, 1, now(), now())"
        " RETURNING id", (task,)).fetchone()[0]
    conn.commit()
    port = panel.server_address[1]
    cookie = login(port)

    status, _, body = get(port, f"/api/debug/why/{task}", cookie)
    named, _, _ = get(port, f"/api/debug/why/{task}?attempt={attempt_id}", cookie)
    missing, _, refusal = get(port, "/api/debug/why/999999", cookie)

    assert (status, named) == (200, 200), body
    why = json.loads(body)
    assert why["attempt"]["id"] == attempt_id
    assert (why["gate"], why["detail"]) == ("paths", "stray.txt")
    assert why["tokens"]["tokens_in"] == 10
    assert why["attempt"]["started_at"].startswith("20")     # a string, not a datetime
    assert missing == 404 and "999999" in json.loads(refusal)["error"]


def test_one_execution_route_never_reads_the_debug_sink(panel, conn, fresh_db, seeded,
                                                        debug_root, monkeypatch):
    """The events come from the queue; the sink's files are not consulted."""
    import builtins

    debuglog.configure_db(fresh_db)
    debuglog.emit("builder", "one", project=seeded["project"],
                  task=seeded["task"], epoch=6)
    assert debuglog.flush(timeout=5.0) is True
    root = debug_root.resolve()
    real_open = builtins.open

    def guard(file, *args, **kwargs):
        if not isinstance(file, int):
            target = Path(os.fspath(file)).resolve()
            if target == root or root in target.parents:
                raise AssertionError(f"the route opened {target}")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guard)
    port = panel.server_address[1]
    status, _, body = get(port, f"/api/debug/executions/{seeded['task']}/6",
                          login(port))

    assert status == 200
    assert [event["kind"] for event in json.loads(body)["events"]] == ["one"]


def test_the_blob_route_serves_a_blob_as_plain_text(panel, debug_root):
    make_exec(debug_root, project=1, task=1, epoch=1)
    (debug_root / BLOB_REL).write_text("the full transcript\n", encoding="utf-8")
    port = panel.server_address[1]

    status, headers, body = get(port, blob_url(BLOB_REL), login(port))

    assert status == 200
    assert headers["Content-Type"].startswith("text/plain")
    assert body.decode("utf-8") == "the full transcript\n"


@pytest.mark.parametrize("bad", [
    "../x",
    "../../etc/passwd",
    "p1/t1-e1/blobs/../../../../x",
    "/etc/passwd",
    "/var/lib/tomsquad/debug/p1/t1-e1/blobs/transcript-1",
])
def test_the_blob_route_refuses_a_path_outside_the_debug_root(panel, debug_root, bad):
    make_exec(debug_root, project=1, task=1, epoch=1)
    (debug_root / BLOB_REL).write_text("the full transcript\n", encoding="utf-8")
    port = panel.server_address[1]
    cookie = login(port)

    status, _, body = get(port, blob_url(bad), cookie)

    assert status in (400, 404), f"{bad!r} answered {status}"
    assert b"the full transcript" not in body


def test_the_blob_route_refuses_a_symlink_out_of_the_root(panel, debug_root, tmp_path):
    secret = tmp_path / "outside" / "secret.txt"
    secret.parent.mkdir()
    secret.write_text("not the sink's\n", encoding="utf-8")
    directory = debug_root / "p1" / "t1-e1" / "blobs"
    directory.mkdir(parents=True)
    link = directory / "escape"
    try:
        link.symlink_to(secret)
    except (OSError, NotImplementedError):
        pytest.skip("this filesystem does not make symlinks")
    port = panel.server_address[1]

    status, _, body = get(port, blob_url("p1/t1-e1/blobs/escape"), login(port))

    assert status in (400, 404), f"a symlink out of the root answered {status}"
    assert b"not the sink's" not in body


def test_the_blob_route_wants_a_path(panel, debug_root):
    port = panel.server_address[1]

    status, _, _ = get(port, "/api/debug/blob", login(port))

    assert status == 400


def test_the_blob_route_answers_404_for_a_blob_that_is_not_there(panel, debug_root):
    port = panel.server_address[1]

    status, _, _ = get(port, blob_url("p1/t9-e9/blobs/transcript-1"), login(port))

    assert status == 404


def test_the_debug_routes_need_a_session(panel, debug_root):
    port = panel.server_address[1]
    make_exec(debug_root, project=1, task=1, epoch=1)

    for path in ("/api/debug/executions", "/api/debug/executions/1/1",
                 blob_url(BLOB_REL)):
        status, _, body = get(port, path)
        assert status == 401, f"{path} answered {status} without a session"
        assert json.loads(body) == {"error": "authentication required"}


def test_the_execution_list_s_clipped_column_never_widens_the_table():
    """The Debug view's execution list sits in a grid column of at most 520 px
    and has six columns that do not wrap. Its Components cell was clipped at a
    fixed 190 px, so the table needed about 560 px and the last header, Blobs,
    was cut at the column's edge. The Components column now takes the width the
    other five leave — its text was already clipped with an ellipsis and a
    title — so the table fits its column, and it still sits in the panel's
    scrolling wrapper for a window that is narrower still."""
    public = ROOT / "planner_panel" / "public"
    css = (public / "style.css").read_text(encoding="utf-8")
    view = (public / "view-debug.js").read_text(encoding="utf-8")
    ui = (public / "ui.js").read_text(encoding="utf-8")

    column = view[view.index("{ key: 'components', label: 'Components',"):]
    column = column[:column.index("\n")]
    assert "className: 'cell-fill'" in column
    assert "class: 'cell-sub cell-clip'" in column
    assert "title: (x.components || []).join(', ')" in column
    # The cell takes what is left and contributes no width of its own, and the
    # clip inside it follows the cell instead of a fixed width.
    assert ".table .cell-fill { width: 100%; max-width: 0; }" in css
    assert ".table .cell-fill .cell-clip { max-width: none; }" in css
    # A column's class reaches its header and its cells alike.
    assert ui.count("(col.className || '')") == 2
    # Every table the panel draws is wrapped in the element that scrolls it.
    assert "const wrap = h('div', { class: 'table-wrap' });" in ui
    wrap = css[css.index(".table-wrap {"):]
    assert "overflow-x: auto;" in wrap[:wrap.index("}")]
