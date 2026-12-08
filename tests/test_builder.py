"""tests/test_builder.py — the builder service skeleton.

The builder is one process with one supervised loop per project, a
heartbeat the panel reads through `builder_status`, and a hard
refusal to run against a schema it does not know. The loops
claim and carry; these tests drive the supervisor itself, so the
loop is given a paused project and never claims.
"""

import sys
import threading
import time
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import builder, carry, config, db, debuglog, queue, sandbox  # noqa: E402
from _support import _release_debug_sink, events  # noqa: E402,F401


@pytest.fixture(autouse=True)
def _clean_tables(fresh_db):
    """These tests drive main() directly and never request `conn`, so they
    truncate the queue's tables themselves after each test."""
    yield
    truncate = db.connect_dsn(fresh_db)
    try:
        tables = [
            row[0]
            for row in truncate.execute(
                "SELECT tablename FROM pg_tables"
                " WHERE schemaname = 'public' AND tablename <> 'schema_migrations'"
            ).fetchall()
        ]
        if tables:
            quoted = ", ".join(f'"{name}"' for name in tables)
            truncate.execute(f"TRUNCATE {quoted} RESTART IDENTITY CASCADE")
            truncate.commit()
    finally:
        truncate.close()


@pytest.fixture(autouse=True)
def _no_docker(monkeypatch):
    """No Docker in these tests: the image prep is stubbed out."""
    monkeypatch.setattr(sandbox, "ensure_image", lambda *a, **k: None)
    monkeypatch.setattr(sandbox, "sweep", lambda *a, **k: 0)


@pytest.fixture(autouse=True)
def _builder_env(monkeypatch):
    """Values main() resolves before it connects (unused with an injected
    connection, but required for the config read)."""
    monkeypatch.setenv("POSTGRES_DB", "testdb")
    monkeypatch.setenv("BUILDER_DB_PASSWORD", "not-a-real-password")


@pytest.fixture(autouse=True)
def _paused_deps(monkeypatch):
    """main() resolves the Scheduler's Deps from the deployment. These tests
    drive the supervisor, not the Scheduler, so the loop gets a stub with no
    forge and no model. The project loop reads the human's control
    row itself, so a test that needs a loop which claims nothing pauses the
    project in the queue (test_queue_depth_counts_queued_tasks); the stub's own
    ``paused`` is the seam ``carry`` reads before every attempt."""
    monkeypatch.setattr(builder, "_build_deps", lambda conn: carry.Deps(
        engine=config.EngineSettings(), forge=None, model=None,
        model_id="fake-model", git_user="tomsquad-bot", git_token="not-a-real-token",
        forge_url="http://forgejo:3000", root=Path("/tmp/tomsquad/checkouts"),
        paused=lambda project_id: True, clock=time.monotonic))


def _add_project(conn, slug, *, limit=1):
    row = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id",
        (slug, slug + "-repo"),
    ).fetchone()
    conn.commit()
    return row[0]


def _run_main(fresh_db, *, rescan_interval=0.1, heartbeat_interval=0.15,
              stop=None, backoff_start=5.0, deps=None, loop_body=None):
    stop = stop or threading.Event()
    outcome = {}

    def target():
        outcome["code"] = builder.main(
            stop=stop,
            connect=lambda: db.connect_dsn(fresh_db),
            db_sink_dsn=fresh_db,
            rescan_interval=rescan_interval,
            heartbeat_interval=heartbeat_interval,
            backoff_start=backoff_start,
            deps=deps,
            loop_body=loop_body,
        )

    thread = threading.Thread(target=target, name="test-builder")
    thread.start()
    return stop, thread, outcome


def _wait_until(predicate, timeout=10.0, step=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


# --- startup refusals ------------------------------------------------------------


def test_exits_2_when_configuration_is_missing(monkeypatch):
    monkeypatch.delenv("POSTGRES_DB", raising=False)
    monkeypatch.delenv("BUILDER_DB_PASSWORD", raising=False)
    assert builder.main() == 2  # it refuses before touching the database


def test_exits_3_on_schema_mismatch(fresh_db, monkeypatch, events):
    monkeypatch.setattr(db, "EXPECTED_SCHEMA_VERSION", 99)
    code = builder.main(connect=lambda: db.connect_dsn(fresh_db),
                        db_sink_dsn=fresh_db, rescan_interval=60, heartbeat_interval=5)
    assert code == 3
    assert any(component == "builder" and kind == "schema_mismatch"
               for component, kind, _f in events)


# --- the loops, the heartbeat, the supervisor -------------------------------------


def test_two_projects_write_two_status_rows(fresh_db, events):
    conn = db.connect_dsn(fresh_db)
    try:
        _add_project(conn, "alpha")
        _add_project(conn, "beta")
        conn.commit()
    finally:
        conn.close()

    stop, thread, outcome = _run_main(fresh_db)
    try:
        assert _wait_until(lambda: _status_rows(fresh_db) == 2)
        rows = _status_rows(fresh_db, full=True)
        for row in rows:
            assert row["state"] == "running"
            assert row["builder_id"]
            assert row["queue_depth"] == 0
            assert row["heartbeat_at"] is not None
    finally:
        stop.set()
        thread.join(timeout=15)
    assert outcome.get("code") == 0
    assert any(kind == "started" for _c, kind, _f in events)
    assert any(kind == "stopped" for _c, kind, _f in events)


def _status_rows(fresh_db, full=False):
    conn = db.connect_dsn(fresh_db)
    try:
        rows = conn.execute(
            "SELECT project_id, builder_id, state, heartbeat_at, in_flight, queue_depth"
            " FROM builder_status").fetchall()
        conn.commit()
    finally:
        conn.close()
    if full:
        return [
            {"project_id": r[0], "builder_id": r[1], "state": r[2],
             "heartbeat_at": r[3], "in_flight": r[4], "queue_depth": r[5]}
            for r in rows
        ]
    return len(rows)


def test_project_added_later_gets_a_loop_after_a_rescan(fresh_db, events):
    seen = []

    def body(project, stop):
        seen.append(project.slug)
        while not stop.wait(0.05):
            pass

    stop, thread, outcome = _run_main(fresh_db, loop_body=body)
    try:
        conn = db.connect_dsn(fresh_db)
        try:
            _add_project(conn, "late")
            conn.commit()
        finally:
            conn.close()
        # the loop must appear once the rescan sees the new row
        assert _wait_until(lambda: bool(seen), timeout=10)
        assert "late" in seen
    finally:
        stop.set()
        thread.join(timeout=15)
    assert outcome.get("code") == 0


def test_loop_that_raises_once_is_restarted(fresh_db, events):
    conn = db.connect_dsn(fresh_db)
    try:
        project_id = _add_project(conn, "crashy")
        conn.commit()
    finally:
        conn.close()

    calls = []

    def body(project, stop):
        calls.append(project.id)
        if len(calls) == 1:
            raise RuntimeError("boom")
        while not stop.wait(0.05):
            pass

    stop, thread, outcome = _run_main(
        fresh_db, backoff_start=0.1, loop_body=body)
    try:
        assert _wait_until(lambda: len(calls) >= 2)
    finally:
        stop.set()
        thread.join(timeout=15)
    assert outcome.get("code") == 0
    assert calls[0] == calls[1] == project_id
    crashed = [f for c, k, f in events if k == "project_loop.crashed"]
    assert crashed and "boom" in str(crashed[0])


def test_stop_ends_every_thread(fresh_db, events):
    conn = db.connect_dsn(fresh_db)
    try:
        _add_project(conn, "stoppable")
        conn.commit()
    finally:
        conn.close()

    stop, thread, outcome = _run_main(fresh_db)
    assert _wait_until(lambda: _status_rows(fresh_db) == 1)
    stop.set()
    thread.join(timeout=15)
    assert outcome.get("code") == 0
    alive = [t.name for t in threading.enumerate()
             if t.is_alive() and t.name.startswith(("builder-", "project-"))]
    assert alive == []


def test_queue_depth_counts_queued_tasks(fresh_db, events):
    conn = db.connect_dsn(fresh_db)
    try:
        project_id = _add_project(conn, "depthy")
        conn.commit()
        # A parked Task is inserted by the human/planner; the guard allows it.
        task_id = conn.execute(
            "INSERT INTO tasks (project_id, title, body, acceptance, created_by)"
            " VALUES (%s, 't', 'b', 'a', 'human') RETURNING id",
            (project_id,)).fetchone()[0]
        queue.approve(conn, task_id, "panel")
        conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
        # The human has this project paused, so the loop claims nothing
        # and the released Task stays queued — which is what this test counts.
        conn.execute(
            "INSERT INTO builder_control (project_id, desired, updated_by)"
            " VALUES (%s, 'paused', 'human')", (project_id,))
        conn.commit()
    finally:
        conn.close()

    stop, thread, outcome = _run_main(fresh_db)
    try:
        assert _wait_until(lambda: any(
            row["queue_depth"] == 1 for row in _status_rows(fresh_db, full=True)))
    finally:
        stop.set()
        thread.join(timeout=15)
    assert outcome.get("code") == 0


# --- the beat and the execution's lost-lease signal ------------------
#
# ``queue.heartbeat`` already refuses a renewal this claimant or epoch may not
# make; the lost-lease signal is what happens to that False. The heartbeat thread sets the
# execution's own signal — keyed by the Task and the claim epoch — and the
# Scheduler reads it at its next dispatch, gate or pause boundary.


def _lost_lease(deps):
    """The execution's own lost-lease signal.

    Read through an assertion rather than an attribute access, so a run against
    code without it says what is missing — a refused renewal with nowhere to go
    — instead of raising an AttributeError out of a module.
    """
    signal = getattr(deps, "lost_lease", None)
    assert signal is not None, (
        "the Task Execution carries no lost-lease signal: "
        "a refused lease renewal has nowhere to go")
    return signal


def _lease(dsn, task_id):
    """The Task's lease expiry, on its own connection: the beat writes on its own."""
    conn = db.connect_dsn(dsn)
    try:
        row = conn.execute("SELECT lease_expires_at FROM tasks WHERE id = %s",
                           (task_id,)).fetchone()
        conn.commit()
        return row[0]
    finally:
        conn.close()


def _take_the_task(dsn, task_id) -> None:
    """Another claim takes the Task, exactly as a reclaim after a lapsed lease does."""
    conn = db.connect_dsn(dsn)
    try:
        conn.execute(
            "UPDATE tasks SET claim_epoch = claim_epoch + 1 WHERE id = %s",
            (task_id,))
        conn.commit()
    finally:
        conn.close()


def _beat_deps() -> carry.Deps:
    """The heartbeat's own knobs: a three-second lease, renewed every second."""
    return carry.Deps(
        engine=config.EngineSettings(lease_seconds=3), forge=None, model=None,
        model_id="fake-model", git_user="tomsquad-bot",
        git_token="not-a-real-token", forge_url="http://forgejo:3000",
        root=Path("/tmp/tommys_squad-beat"), paused=lambda project_id: False,
        clock=time.monotonic)


def test_the_beat_signals_a_refused_renewal_and_not_a_granted_one(fresh_db, events):
    """The heartbeat thread turns ``queue.heartbeat``'s False into the
    execution's lost-lease signal, and a successful renewal into nothing."""
    conn = db.connect_dsn(fresh_db)
    try:
        project_id = _add_project(conn, "invoices")
        task_id = conn.execute(
            "INSERT INTO tasks (project_id, title, body, acceptance, created_by)"
            " VALUES (%s, 't', 'b', 'a', 'human') RETURNING id",
            (project_id,)).fetchone()[0]
        queue.approve(conn, task_id, "panel")
        conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
        conn.commit()

        # A one-second lease renewed with a three-second one, so the extension
        # the beat writes is visible on the row itself.
        claim = queue.claim(conn, project_id, "tester-1", 1, 1)
        assert claim is not None and claim.task["id"] == task_id

        project = builder.Project(
            id=project_id, slug="invoices", owner="tommy", repo="invoices-repo",
            default_branch="main", concurrency_limit=1, worker_image=None,
            protected_paths=())
        loop = builder.ProjectLoop(project, _beat_deps(),
                                   connect=lambda: db.connect_dsn(fresh_db),
                                   claimant="tester-1")
        signal = _lost_lease(loop.deps)

        before = _lease(fresh_db, task_id)
        stop = threading.Event()
        thread = threading.Thread(target=loop._beat, args=(claim, stop), daemon=True)
        thread.start()
        try:
            assert _wait_until(lambda: _lease(fresh_db, task_id) > before,
                               timeout=15), "the beat never renewed the lease"
            assert signal.lost(task_id, claim.epoch) is False, \
                "a granted renewal set the lost-lease signal"

            _take_the_task(fresh_db, task_id)
            assert _wait_until(lambda: signal.lost(task_id, claim.epoch),
                               timeout=15), \
                "a refused lease renewal did not set the lost-lease signal"
        finally:
            stop.set()
            thread.join(timeout=15)
        assert not thread.is_alive()

        # The loss is recorded once, with the Task and the epoch it belongs to.
        lost = [fields for component, kind, fields in events
                if kind == "heartbeat.lease_lost"]
        assert len(lost) == 1, lost
        assert lost[0]["task"] == task_id and lost[0]["epoch"] == claim.epoch
    finally:
        conn.close()