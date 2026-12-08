"""tests/test_control_plane.py — the control plane.

The panel controls the builder through PostgreSQL rows and notifications, and
never through a file or the builder's memory. The channel is one
`builder_control` row per project that the builder reads *before every claim*
and *before every Worker attempt* — so a pause takes effect at a Worker
boundary and never kills a running Worker — one `builder_status` row per
project with a heartbeat and the in-flight positions, and the panel's Builder
tab, which shows the builder as down when its heartbeat is older than thirty
seconds.

A pause is proven here without a Docker daemon. The *Worker* is the one thing a
fake may stand in for — its model server and its Sandbox — so those two are
stubbed, while the Scheduler's own loop, its gate verdicts, its checkout and
the queue are the real ones: the boundary under test is the Scheduler's.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import (  # noqa: E402
    attempt, builder, carry, config, control, db, debuglog, gates, junit, queue,
)
from agentctl.agent.loop import WorkerResult  # noqa: E402
from agentctl.carry import Deps  # noqa: E402
from _support import _project_row, _release_debug_sink, _stage_of, events  # noqa: E402,F401

OWNER = "tommy"
REPO_NAME = "demo"
DEFAULT_BRANCH = "main"
ACCEPTANCE = "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT tests"

STAGES = [
    {"type": "test",
     "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": ["add.py"]}]},
    {"type": "report",
     "workers": [{"profile": "reporter", "paths": []}]},
]

DOWN_AFTER_S = 30.0
IDLE_STEP = 0.05


# ---------------------------------------------------------------------------
# A self-contained fresh database, as test_builder.py and test_lifecycle.py do
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_tables(fresh_db):
    """These tests open their own connections, so they truncate the queue's
    tables themselves after each test."""
    yield
    truncate = psycopg.connect(fresh_db)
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


@pytest.fixture
def owner(fresh_db):
    """A connection to the fresh database as its owner."""
    connection = psycopg.connect(fresh_db)
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture
def panel_conn(fresh_db):
    """A connection acting as the panel's role, exactly as a route's ``db()``
    does: ``tomsquad_panel`` may read everything and write the control
    rows."""
    connection = psycopg.connect(fresh_db)
    connection.execute("SET ROLE tomsquad_panel")
    try:
        yield connection
    finally:
        try:
            connection.execute("RESET ROLE")
        except psycopg.Error:
            pass
        connection.close()


def _add_project(conn, slug="demo", *, limit=1) -> int:
    row = conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch, concurrency_limit)"
        " VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (slug, OWNER, f"{slug}-repo", DEFAULT_BRANCH, limit),
    ).fetchone()
    conn.commit()
    return row[0]


def _set_desired(conn, project_id, desired, *, by="human") -> None:
    conn.execute(
        "INSERT INTO builder_control (project_id, desired, updated_by)"
        " VALUES (%s, %s, %s) ON CONFLICT (project_id) DO UPDATE SET"
        " desired = EXCLUDED.desired, updated_by = EXCLUDED.updated_by,"
        " updated_at = now()",
        (project_id, desired, by))
    conn.commit()


def _queued(conn, project_id, title="a task") -> int:
    """A Task the human has released, with a plan: parked at insert, planned by
    the intake function, queued by the release function."""
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task(%s, %s, 'a goal', %s, %s::jsonb, 0,"
        " 'planner')",
        (_slug_of(conn, project_id), title, ACCEPTANCE, json.dumps(STAGES)),
    ).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    return task_id


def _slug_of(conn, project_id) -> str:
    return conn.execute("SELECT slug FROM projects WHERE id = %s",
                        (project_id,)).fetchone()[0]


def _wait_until(predicate, timeout=20.0, step=0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


def _idle_deps(**overrides) -> Deps:
    """Dependencies a loop the tests drive itself needs nothing from."""
    values = dict(
        engine=config.EngineSettings(), forge=None, model=None,
        model_id="fake-model", git_user="tomsquad-bot",
        git_token="not-a-real-token", forge_url="http://forgejo:3000",
        root=Path("/tmp/tomsquad/checkouts"),
        paused=lambda project_id: False, clock=time.monotonic)
    values.update(overrides)
    return Deps(**values)


# ---------------------------------------------------------------------------
# control.desired — the builder reads the row, and running is the default
# ---------------------------------------------------------------------------


def test_desired_defaults_to_running_and_reads_the_row(fresh_db, owner):
    project_id = _add_project(owner)
    conn = db.connect_dsn(fresh_db)
    try:
        assert control.desired(conn, project_id) == "running"
        for value in ("paused", "stopped", "running"):
            _set_desired(owner, project_id, value)
            assert control.desired(conn, project_id) == value
    finally:
        conn.close()


def test_desired_never_raises_for_an_unknown_project(fresh_db):
    conn = db.connect_dsn(fresh_db)
    try:
        assert control.desired(conn, 999_999) == "running"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# the Waker — one thread, its own connection, one Event per project
# ---------------------------------------------------------------------------


def _notify(conn, project_id) -> None:
    """The panel's own statement: notify on the control channel."""
    conn.execute("SELECT pg_notify(%s, %s)",
                 (control.CONTROL_CHANNEL, str(project_id)))
    conn.commit()


def _receive(listener, *, channel=control.CONTROL_CHANNEL, timeout=10.0):
    """Every notification a listening connection collects before the timeout.

    ``notifies(timeout=...)`` is what drives the socket; nothing here waits on
    a handler, and a connection that never hears anything simply returns ``[]``.
    """
    notes = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        notes.extend(note for note in listener.notifies(timeout=0.2)
                     if note.channel == channel)
        if notes:
            break
    return notes


def test_waker_sets_the_event_of_the_notified_project(fresh_db, owner, monkeypatch):
    project_id = _add_project(owner)
    other_id = _add_project(owner, "other")
    monkeypatch.setenv("POSTGRES_HOST", "postgres")
    monkeypatch.setenv("BUILDER_DB_PASSWORD", "not-a-real-password")

    waker = control.Waker(fresh_db)
    waker.start()
    try:
        assert _wait_until(lambda: waker.ready, timeout=10), "the waker never listened"
        assert waker.wait(project_id, timeout=0.1) is False  # nothing yet
        assert waker.wait(other_id, timeout=0.1) is False

        _notify(owner, project_id)
        assert waker.wait(project_id, timeout=5.0) is True
        assert waker.wait(other_id, timeout=0.2) is False, \
            "another project's Event was set"
    finally:
        waker.stop()
    assert not waker.thread_alive


# ---------------------------------------------------------------------------
# the panel's routes
# ---------------------------------------------------------------------------


def _deps(connection):
    from planner_panel.routes import Deps as PanelDeps

    @contextmanager
    def db():
        yield connection

    return PanelDeps(db=db)


def _router(connection):
    """A router with the panel's feature modules registered, as server.build."""
    from planner_panel import app, routes

    router = app.Router()
    routes.register_all(router, _deps(connection))
    return router


def _call(router, method, path, *, body=None):
    from planner_panel import app

    return router.dispatch(app.Request(
        method=method, path=path,
        query={}, params={},
        headers={"x-requested-with": "tomsquad"},
        body=json.dumps(body).encode("utf-8") if body is not None else b"",
        session="test-session"))


def test_post_control_writes_the_row_and_notifies(panel_conn, owner, fresh_db, events):
    project_id = _add_project(owner)
    router = _router(panel_conn)

    listener = psycopg.connect(fresh_db, autocommit=True)
    listener.execute(f'LISTEN "{control.CONTROL_CHANNEL}"')
    try:
        response = _call(router, "POST", "/api/builder/demo/control",
                         body={"desired": "paused"})
        assert response.status == 200
        assert json.loads(response.body) == {"ok": True, "desired": "paused"}

        row = owner.execute(
            "SELECT desired, updated_by FROM builder_control WHERE project_id = %s",
            (project_id,)).fetchone()
        assert row == ("paused", "panel")

        notes = _receive(listener, timeout=10.0)
        assert notes, "no notification arrived on the control channel"
        assert notes[0].payload == str(project_id)
    finally:
        listener.close()
    assert any(component == "panel" and kind == "panel.control"
               for component, kind, _f in events)


def test_post_control_accepts_draining(panel_conn, owner):
    """The fourth word: claim nothing more, and let what runs finish. The row
    takes it — the schema's own check names it — and the route answers it."""
    project_id = _add_project(owner)
    router = _router(panel_conn)

    response = _call(router, "POST", "/api/builder/demo/control",
                     body={"desired": "draining"})
    assert response.status == 200
    assert json.loads(response.body) == {"ok": True, "desired": "draining"}
    assert owner.execute(
        "SELECT desired FROM builder_control WHERE project_id = %s",
        (project_id,)).fetchone() == ("draining",)


def test_post_control_refuses_another_value(panel_conn, owner):
    project_id = _add_project(owner)
    router = _router(panel_conn)

    response = _call(router, "POST", "/api/builder/demo/control",
                     body={"desired": "slower"})
    assert response.status == 400
    body = json.loads(response.body)
    assert body["ok"] is False
    assert body["error"]

    row = owner.execute(
        "SELECT desired FROM builder_control WHERE project_id = %s",
        (project_id,)).fetchone()
    assert row is None, "a refused value wrote a control row"


def test_post_control_for_an_unknown_project_is_404(panel_conn):
    router = _router(panel_conn)
    response = _call(router, "POST", "/api/builder/nope/control",
                     body={"desired": "paused"})
    assert response.status == 404
    assert json.loads(response.body)["ok"] is False


def _status(conn, project_id, *, age_seconds=None, state="running",
            in_flight="[]", depth=0):
    conn.execute(
        "INSERT INTO builder_status (project_id, builder_id, state, heartbeat_at,"
        " in_flight, queue_depth) VALUES (%s, 'host-1', %s::text,"
        " CASE WHEN %s::double precision IS NULL THEN NULL"
        " ELSE now() - make_interval(secs => %s::double precision) END,"
        " %s, %s) ON CONFLICT (project_id) DO UPDATE SET"
        " heartbeat_at = EXCLUDED.heartbeat_at, state = EXCLUDED.state,"
        " in_flight = EXCLUDED.in_flight, queue_depth = EXCLUDED.queue_depth",
        (project_id, state, age_seconds, age_seconds, in_flight, depth))
    conn.commit()

def test_get_builder_lists_the_projects(panel_conn, owner):
    project_id = _add_project(owner)
    _set_desired(owner, project_id, "paused")
    _status(owner, project_id, age_seconds=5, state="paused", depth=3)

    router = _router(panel_conn)
    response = _call(router, "GET", "/api/builder")
    assert response.status == 200
    body = json.loads(response.body)
    (project,) = body["projects"]
    assert project["slug"] == "demo"
    assert project["desired"] == "paused"
    assert project["state"] == "paused"
    assert project["builder_id"] == "host-1"
    assert project["down"] is False
    assert 4.0 <= project["heartbeat_age_s"] <= 12.0
    assert project["heartbeat_at"]
    assert project["queue_depth"] == 3
    assert project["in_flight"] == []
    assert set(project) == {"slug", "desired", "state", "builder_id",
                            "heartbeat_at", "heartbeat_age_s", "down",
                            "queue_depth", "in_flight"}


def test_get_builder_lists_the_in_flight_positions(panel_conn, owner):
    project_id = _add_project(owner)
    entry = {"task": 7, "epoch": 2, "stage": "implementation", "worker": 1,
             "attempt": 3, "started_at": "2026-01-01T00:00:00+00:00"}
    _status(owner, project_id, age_seconds=1, state="running",
            in_flight=json.dumps([entry]))

    body = json.loads(_call(_router(panel_conn), "GET", "/api/builder").body)
    assert "projects" in body, f"the route answered {body}"
    (project,) = body["projects"]
    assert project["in_flight"] == [entry]


# ---------------------------------------------------------------------------
# the panel shows the builder as down when the heartbeat is older than 30 s
# ---------------------------------------------------------------------------


def test_a_31_second_heartbeat_is_down_and_a_5_second_one_is_up(panel_conn, owner):
    stale = _add_project(owner, "stale")
    fresh = _add_project(owner, "fresh")
    _status(owner, stale, age_seconds=31)
    _status(owner, fresh, age_seconds=5)

    body = json.loads(_call(_router(panel_conn), "GET", "/api/builder").body)
    by_slug = {p["slug"]: p for p in body["projects"]}
    assert by_slug["stale"]["down"] is True
    assert by_slug["stale"]["heartbeat_age_s"] >= DOWN_AFTER_S
    assert by_slug["fresh"]["down"] is False
    assert by_slug["fresh"]["heartbeat_age_s"] < DOWN_AFTER_S


def test_no_heartbeat_at_all_is_down_and_state_is_null(panel_conn, owner):
    project_id = _add_project(owner, "never")
    _status(owner, project_id, age_seconds=None, state=None)

    body = json.loads(_call(_router(panel_conn), "GET", "/api/builder").body)
    (project,) = body["projects"]
    assert project["down"] is True
    assert project["state"] is None
    assert project["heartbeat_at"] is None
    assert project["heartbeat_age_s"] is None


def test_a_project_with_no_status_row_is_down_with_a_null_state(panel_conn, owner):
    _add_project(owner, "bare")
    body = json.loads(_call(_router(panel_conn), "GET", "/api/builder").body)
    (project,) = body["projects"]
    assert project["down"] is True
    assert project["state"] is None
    assert project["builder_id"] is None


# ---------------------------------------------------------------------------
# the loop: paused claims nothing, stopped ends the loop once idle
# ---------------------------------------------------------------------------


def _run_loop(project, fresh_db, *, deps=None):
    stop = threading.Event()
    loop = builder.ProjectLoop(
        project, deps or _idle_deps(),
        connect=lambda: db.connect_dsn(fresh_db), claimant="tester-1")
    thread = threading.Thread(target=loop.run, args=(stop,), daemon=True)
    thread.start()
    return stop, thread


def test_a_paused_loop_claims_nothing(owner, fresh_db, monkeypatch):
    project_id = _add_project(owner, "paused")
    _set_desired(owner, project_id, "paused")
    task = _queued(owner, project_id)

    claimed = []
    real_claim = queue.claim

    def record_claim(*args, **kwargs):
        claimed.append(args)
        return real_claim(*args, **kwargs)

    monkeypatch.setattr(queue, "claim", record_claim)
    monkeypatch.setattr(builder, "IDLE_STEP", IDLE_STEP)

    stop, thread = _run_loop(_project_row(owner, project_id), fresh_db)
    try:
        time.sleep(0.5)
        assert claimed == [], "a paused loop claimed a Task"
        assert owner.execute("SELECT state, claimed_by FROM tasks WHERE id = %s",
                             (task,)).fetchone() == ("queued", None)
    finally:
        stop.set()
        thread.join(timeout=10)
    assert not thread.is_alive()


def test_a_draining_loop_claims_nothing(owner, fresh_db, monkeypatch):
    project_id = _add_project(owner, "draining")
    _set_desired(owner, project_id, "draining")
    task = _queued(owner, project_id)

    claimed = []
    real_claim = queue.claim

    def record_claim(*args, **kwargs):
        claimed.append(args)
        return real_claim(*args, **kwargs)

    monkeypatch.setattr(queue, "claim", record_claim)
    monkeypatch.setattr(builder, "IDLE_STEP", IDLE_STEP)

    stop, thread = _run_loop(_project_row(owner, project_id), fresh_db)
    try:
        time.sleep(0.5)
        assert claimed == [], "a draining loop claimed a Task"
        assert owner.execute("SELECT state, claimed_by FROM tasks WHERE id = %s",
                             (task,)).fetchone() == ("queued", None)
    finally:
        stop.set()
        thread.join(timeout=10)
    assert not thread.is_alive()


def test_the_boundary_holds_for_a_pause_and_not_for_a_drain():
    """The two reads of one row: the loop claims only while it says `running`,
    and a Worker boundary waits only while it says `paused` or `stopped`."""
    assert control.holds("paused") and control.holds("stopped")
    assert not control.holds("running")
    assert not control.holds("draining")


def test_the_builders_own_reader_does_not_hold_a_draining_project(
        owner, fresh_db, monkeypatch):
    """``Deps.paused`` is what every carry asks before a Worker: it answers
    for a drain what it answers for `running`, and holds for a pause."""
    project_id = _add_project(owner, "reader")
    monkeypatch.setattr(builder, "_connect", lambda: db.connect_dsn(fresh_db))
    paused = builder._control_reader()

    _set_desired(owner, project_id, "draining")
    assert paused(project_id) is False
    _set_desired(owner, project_id, "paused")
    assert paused(project_id) is True


def test_a_stopped_project_ends_the_loop_once_idle(owner, fresh_db, monkeypatch):
    """Nothing is in flight and nothing can be taken, so the loop returns —
    with no stop set, and without claiming anything."""
    project_id = _add_project(owner, "stopped")
    _set_desired(owner, project_id, "stopped")
    monkeypatch.setattr(builder, "IDLE_STEP", IDLE_STEP)

    project = _project_row(owner, project_id)
    conn = db.connect_dsn(fresh_db)
    try:
        loop = builder.ProjectLoop(project, _idle_deps(),
                                   connect=lambda: db.connect_dsn(fresh_db),
                                   claimant="tester-1")
        assert loop._idle(conn) is True, "an idle stopped loop is not idle"
    finally:
        conn.close()

    stop, thread = _run_loop(project, fresh_db)
    thread.join(timeout=10)
    assert not thread.is_alive(), "the loop of a stopped project never ended"
    assert not stop.is_set(), "the loop ended only because the stop was set"
    assert owner.execute("SELECT count(*) FROM tasks WHERE state <> 'parked'"
                         ).fetchone() == (0,)


def test_a_stopped_loop_with_work_left_keeps_running(owner, fresh_db, monkeypatch):
    """A queued Task keeps the loop alive: the human may start the project
    again from the panel, and the loop is what claims the work."""
    project_id = _add_project(owner, "stopped-busy")
    _set_desired(owner, project_id, "stopped")
    _queued(owner, project_id)
    monkeypatch.setattr(builder, "IDLE_STEP", IDLE_STEP)

    project = _project_row(owner, project_id)
    conn = db.connect_dsn(fresh_db)
    try:
        loop = builder.ProjectLoop(project, _idle_deps(),
                                   connect=lambda: db.connect_dsn(fresh_db),
                                   claimant="tester-1")
        assert loop._idle(conn) is False, "a loop with queued work called itself idle"
    finally:
        conn.close()

    stop, thread = _run_loop(project, fresh_db)
    try:
        time.sleep(0.5)
        assert thread.is_alive(), "the loop ended with a queued Task waiting"
    finally:
        stop.set()
        thread.join(timeout=10)


def test_the_loop_waits_on_the_projects_event(owner, fresh_db, monkeypatch):
    """The loop waits on the project's Event, not for a poll."""
    project_id = _add_project(owner, "waked")
    _set_desired(owner, project_id, "paused")
    monkeypatch.setattr(builder, "IDLE_STEP", 5.0)

    waits = []

    class FakeWaker:
        ready = True

        def wait(self, pid, timeout=None):
            waits.append((pid, timeout))
            time.sleep(0.02)
            return False

    stop, thread = _run_loop(_project_row(owner, project_id), fresh_db,
                             deps=_idle_deps(waker=FakeWaker()))
    try:
        assert _wait_until(lambda: bool(waits), timeout=5)
        assert waits[0][0] == project_id
    finally:
        stop.set()
        thread.join(timeout=10)


# ---------------------------------------------------------------------------
# builder_status carries stage, worker and attempt
# ---------------------------------------------------------------------------


def test_in_flight_carries_stage_worker_and_attempt(owner, fresh_db, tmp_path,
                                                    monkeypatch):
    """The heartbeat's in_flight entry is written when an attempt starts, with
    the Stage, the Worker and the attempt number."""
    project_id = _add_project(owner, "in-flight")
    _queued(owner, project_id)
    project = _project_row(owner, project_id)
    remote = _bare_remote(tmp_path, project)

    flights = builder.InFlight()
    gates_run = []
    seen = []

    def worker(**kwargs):
        seen.append(kwargs["correlation"])
        time.sleep(3.0)          # long enough for the heartbeat to be read
        return WorkerResult(turns=1, tokens_in=1, tokens_out=1,
                            finished=True, stop_reason="done")

    _stub_the_worker(monkeypatch, gates_run, worker)
    deps = _carry_deps(remote, lambda pid: False, in_flight=_in_flight_hook(flights))

    loop = builder.ProjectLoop(
        project, deps, connect=lambda: db.connect_dsn(fresh_db),
        claimant="tester-1", in_flight=flights)
    supervisor = builder.Builder(lambda: db.connect_dsn(fresh_db),
                                 rescan_interval=60, heartbeat_interval=0.05,
                                 deps=_idle_deps(), in_flight=flights)
    supervisor.start_heartbeat()
    conn = db.connect_dsn(fresh_db)
    try:
        claim = _claim(conn, project_id)
        carry_thread = threading.Thread(target=loop._run_carry, args=(claim,),
                                        daemon=True)
        carry_thread.start()
        assert _wait_until(
            lambda: (_in_flight(fresh_db, project_id) or [{}])[0].get("stage")
            == "test", timeout=30), f"in_flight is {_in_flight(fresh_db, project_id)}"
        entry = _in_flight(fresh_db, project_id)[0]
        assert entry["task"] == claim.task["id"]
        assert entry["epoch"] == claim.epoch
        assert entry["stage"] == "test"
        assert entry["worker"] == 1
        assert entry["attempt"] >= 1
        assert entry["started_at"]
        assert set(entry) == {"task", "epoch", "stage", "worker", "attempt",
                              "started_at"}
        carry_thread.join(timeout=60)
        assert seen, "the Worker never ran"
    finally:
        supervisor.stop_all()
        conn.close()


def _in_flight_hook(flights):
    """The builder's own hook: set the position on the live entry."""
    def hook(*, project, task, stage, worker, attempt):
        flights.position(project.id, task, stage=stage, worker=worker,
                         attempt=attempt)
    return hook


def _in_flight(fresh_db, project_id):
    conn = psycopg.connect(fresh_db)
    try:
        row = conn.execute(
            "SELECT in_flight FROM builder_status WHERE project_id = %s",
            (project_id,)).fetchone()
    except psycopg.Error:
        return None
    finally:
        conn.close()
    return None if row is None else row[0]


def test_the_status_row_state_follows_the_control_row(owner, fresh_db, events):
    project_id = _add_project(owner, "controlled")
    _set_desired(owner, project_id, "paused")

    supervisor = builder.Builder(lambda: db.connect_dsn(fresh_db),
                                 rescan_interval=60, heartbeat_interval=0.05,
                                 deps=_idle_deps())
    conn = db.connect_dsn(fresh_db)
    try:
        supervisor._beat(conn)
        conn.commit()      # the heartbeat loop's own commit, once per beat
        owner.rollback()   # a fresh snapshot: the beat wrote on its own connection
        row = owner.execute("SELECT state, heartbeat_at FROM builder_status"
                            " WHERE project_id = %s", (project_id,)).fetchone()
        assert row is not None, "the beat wrote no builder_status row"
        assert row[0] == "paused"
        assert row[1] is not None
        # and the change is recorded once, when the builder sees it
        supervisor._beat(conn)
        conn.commit()
    finally:
        conn.close()
    changes = [fields for component, kind, fields in events
               if component == "builder" and kind == "control.changed"]
    assert len(changes) == 1
    assert changes[0]["desired"] == "paused"
    assert changes[0]["project"] == project_id


# ---------------------------------------------------------------------------
# carry: a pause lands at a Worker boundary (no Docker: the Worker is a fake)
# ---------------------------------------------------------------------------


class _FakeForge:
    """An in-memory pull-request client: these tests are about the boundary."""

    def __init__(self):
        self.pulls = []

    def find_open_pull(self, owner, repo, head):
        return None

    def create_pull(self, owner, repo, *, base, head, title, body):
        pull = {"number": len(self.pulls) + 1, "html_url": "http://forge.test/1"}
        self.pulls.append(pull)
        return pull

    def edit_pull(self, owner, repo, number, **fields):
        return {"number": number, "html_url": "http://forge.test/1"}


class _StubSandbox:
    """A Sandbox without a Docker daemon: it stands in for the copy, so the
    Worker's scripted writes reach the Scheduler's checkout exactly as a real
    Worker's would.

    ``carry`` copies the briefing tree in and the Worker's output out; this
    remembers the tree-in path on the instance, and ``copy_out`` hands that same
    tree back to ``import_tree``.
    """

    def __init__(self):
        self.tree_in = None

    @classmethod
    def create(cls, image, *, name, labels, limits=None):
        return cls()

    def copy_in(self, src):
        self.tree_in = Path(src)

    def copy_out(self, dest):
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        if self.tree_in is not None:
            shutil.copytree(self.tree_in, dest, dirs_exist_ok=True)

    def destroy(self):
        return None


def _stub_the_worker(monkeypatch, gates_run, worker):
    """Replace the Worker (its Sandbox and its model) and the two gate checks
    that need a Docker daemon. The verdicts stay the real ones.

    The scripted Acceptance Command fails while the implementation is missing
    and passes once it exists, which is what the test Stage's red run and the
    implementation Stage's green run mean — the real `verdict_red` and
    `verdict_green` still decide the attempt's fate.
    """
    monkeypatch.setattr(attempt, "Sandbox", _StubSandbox)
    monkeypatch.setattr(attempt, "run_worker", worker)

    def parse(tree, files, *, image, labels):
        gates_run.append("parse")

    def acceptance(tree, command, *, image, labels, timeout=gates.ACCEPTANCE_TIMEOUT):
        # The scripted suite: the test Stage's test fails until the
        # implementation Stage leaves `add.py` beside it, and passes once it
        # does. The real verdicts decide either way.
        red = not (Path(tree) / "add.py").exists()
        gates_run.append("acceptance")
        return gates.AcceptanceRun(
            exit_code=1 if red else 0, output="stub",
            junit=junit.JUnitSummary(1, 1 if red else 0, 0, 0))

    monkeypatch.setattr(gates, "check_parse", parse)
    monkeypatch.setattr(gates, "run_acceptance", acceptance)


WORKER_FILES = {
    "test": {"tests/test_add.py":
             "def test_add():\n    import add\n    assert add.add(1, 2) == 3\n"},
    "implementation": {"add.py": "def add(a, b):\n    return a + b\n"},
    "report": {".tomsquad/note.md": "Added add() and the test that covers it.\n"},
}


def _worker(files, seen, *, before=None):
    """A Worker stand-in: it leaves the files the Stage would have left.

    The Worker is the one thing a fake may replace — its model is not here and
    its work is a scripted write — while the Scheduler's gates, checkout and
    queue stay real.
    """
    def run(**kwargs):
        if before is not None:
            before(**kwargs)
        brief = kwargs["briefing"]
        stage = _stage_of([{"role": "user", "content": brief}])
        seen.append(stage)
        tree = kwargs["sandbox"].tree_in
        assert tree is not None, "the Sandbox copied nothing in"
        for path, content in (files.get(stage) or {}).items():
            target = tree / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        return WorkerResult(turns=1, tokens_in=1, tokens_out=1,
                            finished=True, stop_reason="done")
    return run


def _bare_remote(tmp_path, project) -> Path:
    """`<root>/<owner>/<repo>.git`, the shape `deps.forge_url` prefixes."""
    root = tmp_path / "forge"
    remote = root / project.owner / f"{project.repo}.git"
    remote.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "--bare", "-b", DEFAULT_BRANCH, str(remote)],
                   capture_output=True, check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(remote), str(seed)],
                   capture_output=True, check=True)
    (seed / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=seed, capture_output=True, check=True)
    subprocess.run(["git", "-c", "user.email=seed@localhost",
                    "-c", "user.name=seed", "commit", "-m", "seed"],
                   cwd=seed, capture_output=True, check=True)
    subprocess.run(["git", "push", "origin", DEFAULT_BRANCH],
                   cwd=seed, capture_output=True, check=True)
    return root


def _carry_deps(remote, paused, **overrides):
    values = dict(
        engine=config.EngineSettings(retry_max_attempts=1, infra_retry_max=1),
        forge=_FakeForge(), model=None, model_id="fake-model",
        git_user="tomsquad-bot", git_token="not-a-real-token",
        forge_url=str(remote), root=remote.parent / "checkouts",
        paused=paused, clock=time.monotonic)
    values.update(overrides)
    return Deps(**values)


def _claim(conn, project_id):
    claim = queue.claim(conn, project_id, "tester-1", 300, 1)
    assert claim is not None
    return claim


def test_a_pause_lets_a_running_worker_finish_and_its_gate_run(
        owner, fresh_db, tmp_path, events, monkeypatch):
    """The pause lands at the boundary: the Worker in flight finishes, the gate
    judges the commit it produced, the running Worker is never killed, and the
    next position's attempt waits until the project runs again."""
    project_id = _add_project(owner, "boundary")
    task = _queued(owner, project_id)
    project = _project_row(owner, project_id)
    remote = _bare_remote(tmp_path, project)

    conn = db.connect_dsn(fresh_db)
    try:
        claim = _claim(conn, project_id)
        gates_run = []
        stages = []
        began = threading.Event()     # the first Worker has started
        finish = threading.Event()    # the test lets it finish

        def block_until_released(**kwargs):
            began.set()
            assert finish.wait(30), "the test never released the Worker"

        worker = _worker(WORKER_FILES, stages, before=block_until_released)
        _stub_the_worker(monkeypatch, gates_run, worker)
        deps = _carry_deps(
            remote, lambda pid: control.desired(conn, pid) != "running")

        carried = {}

        def drive():
            carried["outcome"] = carry.carry(conn, claim, project, deps)

        thread = threading.Thread(target=drive, daemon=True)
        thread.start()
        try:
            assert began.wait(30), "the Worker never started"
            # The human pauses *while the Worker runs*: it is not killed.
            _set_desired(owner, project_id, "paused")
            finish.set()
            assert _wait_until(
                lambda: any(kind == "builder.paused_at_boundary"
                            for _c, kind, _f in events), timeout=30), \
                "the pause never landed at a Worker boundary"
            # The Worker in flight finished and its gate ran; the next position
            # started nothing while the project was paused.
            assert stages == ["test"], "the running Worker did not finish"
            assert "acceptance" in gates_run, \
                "the gate of the running Worker never ran"
            _set_desired(owner, project_id, "running")
        finally:
            finish.set()
            thread.join(timeout=60)
        assert not thread.is_alive(), "the carry never finished"
        assert carried["outcome"] == "reviewing", carried
        assert stages == ["test", "implementation", "report"], \
            "the paused boundary did not resume when the project ran again"
        owner.rollback()
        assert owner.execute("SELECT state FROM tasks WHERE id = %s",
                             (task,)).fetchone() == ("reviewing",)
    finally:
        conn.close()


def test_no_attempt_starts_while_the_project_is_paused(
        owner, fresh_db, tmp_path, events, monkeypatch):
    """A paused project's claimed Task waits: no Worker starts and no attempt
    row is written until the project runs again, and the first attempt is the
    Task's attempt 1."""
    project_id = _add_project(owner, "held")
    _queued(owner, project_id)
    _set_desired(owner, project_id, "paused")
    project = _project_row(owner, project_id)
    remote = _bare_remote(tmp_path, project)

    conn = db.connect_dsn(fresh_db)
    try:
        claim = _claim(conn, project_id)
        gates_run = []
        stages = []
        _stub_the_worker(monkeypatch, gates_run, _worker(WORKER_FILES, stages))
        deps = _carry_deps(
            remote, lambda pid: control.desired(conn, pid) != "running")

        carried = {}

        def drive():
            carried["outcome"] = carry.carry(conn, claim, project, deps)

        thread = threading.Thread(target=drive, daemon=True)
        thread.start()
        try:
            # While the row says paused, the boundary holds: nothing starts.
            assert _wait_until(
                lambda: any(kind == "builder.paused_at_boundary"
                            for _c, kind, _f in events), timeout=30), \
                "the pause was not recorded at the Worker boundary"
            time.sleep(0.5)
            assert stages == [], "a Worker started while the project was paused"
            owner.rollback()
            assert owner.execute("SELECT count(*) FROM attempts WHERE task_id = %s",
                                 (claim.task["id"],)).fetchone() == (0,), \
                "an attempt row was written while the project was paused"
            _set_desired(owner, project_id, "running")
        finally:
            thread.join(timeout=60)
        assert not thread.is_alive(), "the carry never finished"
        assert carried["outcome"] == "reviewing", carried
        assert stages, "the Worker never started after the pause ended"
        attempts = conn.execute(
            "SELECT attempt_no, outcome FROM attempts WHERE task_id = %s"
            " ORDER BY id", (claim.task["id"],)).fetchall()
        # One attempt per position, all green: the pause cost no retry.
        assert {row[0] for row in attempts} == {1}, attempts
        assert {row[1] for row in attempts} == {"pass"}, attempts
    finally:
        conn.close()


def test_a_drain_lets_a_claimed_task_run_to_its_end(
        owner, fresh_db, tmp_path, events, monkeypatch):
    """A drain is not a pause: the Task the builder already holds runs every
    position to its pull request, and no boundary waits for the human."""
    project_id = _add_project(owner, "drained")
    task = _queued(owner, project_id)
    project = _project_row(owner, project_id)
    remote = _bare_remote(tmp_path, project)

    conn = db.connect_dsn(fresh_db)
    try:
        claim = _claim(conn, project_id)
        _set_desired(owner, project_id, "draining")
        gates_run = []
        stages = []
        _stub_the_worker(monkeypatch, gates_run, _worker(WORKER_FILES, stages))
        deps = _carry_deps(
            remote, lambda pid: control.holds(control.desired(conn, pid)))

        carried = {}

        def drive():
            carried["outcome"] = carry.carry(conn, claim, project, deps)

        thread = threading.Thread(target=drive, daemon=True)
        thread.start()
        thread.join(timeout=60)
        assert not thread.is_alive(), "the carry waited although the project drains"
        assert carried["outcome"] == "reviewing", carried
        assert stages == ["test", "implementation", "report"]
        assert not any(kind == "builder.paused_at_boundary"
                       for _c, kind, _f in events), \
            "a drain was held at a Worker boundary"
        owner.rollback()
        assert owner.execute("SELECT state FROM tasks WHERE id = %s",
                             (task,)).fetchone() == ("reviewing",)
    finally:
        conn.close()
