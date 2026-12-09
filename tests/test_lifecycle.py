"""tests/test_lifecycle.py — the lifecycle loops.

Three transitions have no human and no carry behind them: an expired lease goes
back to the queue (or, past ``MAX_RECLAIMS``, ends the Task `failed`), a merged
pull request makes its Task `done`, and one closed unmerged makes it
`cancelled`. The reaper owns the first two, the reconciler the last two, and
both read the queue and write the queue; the reconciler's only Forgejo read is a
pull request's own state — the one read that decides anything.

The queue side is a fresh, migrated throwaway database (``fresh_db``); the forge
side is an in-memory ``ForgejoClient`` whose ``request()`` never reaches the
network, so every call the reconciler makes is recorded and can be asserted on.
The builder's own wiring is read with the classes patched: exactly one reaper,
one reconciler and one projector per process, restarted on a crash.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import builder, config, debuglog, forgejo, lifecycle, queue  # noqa: E402
from agentctl.carry import Deps  # noqa: E402
from _support import _release_debug_sink, events  # noqa: E402,F401

OWNER = "tsq-org"
REPO_NAME = "tsq-target"

REAPER_INTERVAL_S = 15.0
RECONCILER_INTERVAL_S = 30.0

# The reason, verbatim: a closed, unmerged pull request cancels its Task.
CLOSED_REASON = "pull request closed unmerged"


# ---------------------------------------------------------------------------
# Fixtures: the fresh queue, a per-pass connection, and the fake forge
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_tables(fresh_db):
    """These tests drive main() directly and never request `conn`, so they
    truncate the queue's tables themselves after each test."""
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
def connect(fresh_db):
    """One connection per pass, exactly as the builder's loops open theirs."""
    return lambda: psycopg.connect(fresh_db)


@pytest.fixture
def forge():
    return FakeForgejo()


# ---------------------------------------------------------------------------
# The fake forge: a ForgejoClient whose transport is in memory
# ---------------------------------------------------------------------------


class FakeForgejo(forgejo.ForgejoClient):
    """A ``ForgejoClient`` whose ``request()`` never reaches the network.

    It serves pull requests only: the reconciler's one read.
    ``pulls`` is keyed by ``(owner, repo, number)``, and a Task with no entry
    answers an ``ApiError``, which is how the "a Forgejo error on one
    Task" case is staged. Every request is recorded as ``(method, path)``.
    """

    def __init__(self):
        super().__init__("http://forge.invalid", "test-token")
        self.requests: list[tuple[str, str]] = []
        self.pulls: dict[tuple[str, str, int], dict] = {}

    def request(self, method, path, body=None, *, basic=None):
        self.requests.append((method, path))
        if method == "GET" and "/pulls/" in path:
            _repos, owner, repo, _pulls, number = path.split("/")[1:6]
            pull = self.pulls.get((owner, repo, int(number)))
            if pull is None:
                raise forgejo.ApiError(f"GET {path} -> HTTP 404: no such pull request")
            return dict(pull)
        raise AssertionError(f"the reconciler made an unexpected request: {method} {path}")

    # -- what a test reads ----------------------------------------------------

    def pull_reads(self) -> list[str]:
        return [path for method, path in self.requests
                if method == "GET" and "/pulls/" in path]

    def issue_reads(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path in self.requests if "/issues" in path]


# ---------------------------------------------------------------------------
# Seeding the queue
# ---------------------------------------------------------------------------


def seed_project(conn, slug="tsq", owner=OWNER, repo=REPO_NAME) -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch)"
        " VALUES (%s, %s, %s, 'main') RETURNING id",
        (slug, owner, repo),
    ).fetchone()[0]
    conn.commit()
    return project_id


# The only state a Task may be inserted in, and the path each target takes from
# it (the lifecycle table, enforced by the database). `claimed` is reached through
# the queue's own claim, which is what gives a Task its claim epoch.
LEGAL_PATH = {
    "parked": (),
    "queued": ("queued",),
    "claimed": ("queued", "claimed"),
    "building": ("queued", "claimed", "building"),
    "reviewing": ("queued", "claimed", "building", "reviewing"),
    "done": ("queued", "claimed", "building", "reviewing", "done"),
    "cancelled": ("queued", "claimed", "building", "reviewing", "cancelled"),
}

CLAIMANT = "builder-1"

# The states a Task reaches by being claimed first.
CLAIMABLE = ("claimed", "building", "reviewing", "done", "cancelled")


def seed_task(conn, project_id, *, title, state="queued", pr_number=None,
              reclaims=0, lease_seconds=None) -> int:
    """One Task, walked to ``state`` along the lifecycle table's legal path.

    The guard is enforced by the database, so a Task is
    inserted `parked` — the only state an insert may carry — and every later
    step is a transition the table allows. A `building` or `reviewing` Task is
    therefore really claimed, which is what gives it its claim epoch.
    """
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, state, created_by,"
        " pr_number, reclaims)"
        " VALUES (%s, %s, 'true', 'parked', 'planner', %s, %s) RETURNING id",
        (project_id, title, pr_number, reclaims),
    ).fetchone()[0]
    if state != "parked":
        # `parked` → `queued` is the human release.
        queue.approve(conn, task_id, "panel")
        conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    if state in CLAIMABLE:
        _claim(conn, task_id, 300 if lease_seconds is None else lease_seconds)
        for step in LEGAL_PATH[state][2:]:
            queue.transition(conn, task_id, step, claimant=CLAIMANT,
                             epoch=_epoch(conn, task_id),
                             reason=CLOSED_REASON if step == "cancelled" else None)
    if reclaims:
        # A reclaimed Task's count is the store's to keep; a test that needs a
        # count already past the ceiling stages it here.
        conn.execute("UPDATE tasks SET reclaims = %s WHERE id = %s", (reclaims, task_id))
    conn.commit()
    return task_id


def _claim(conn, task_id, lease_seconds=300) -> None:
    """Claim ``task_id`` itself, through the queue's own claim.

    The claim takes the project's first workable Task, so a Task staged after
    another one is reached by claiming and giving back the ones before it. The
    Task being staged is taken first by raising its priority for that one
    statement — the claim's own ordering, used rather than worked around — and
    the priority is put back afterwards.
    """
    priority = conn.execute("SELECT priority FROM tasks WHERE id = %s",
                            (task_id,)).fetchone()[0]
    conn.execute("UPDATE tasks SET priority = 1000000 WHERE id = %s", (task_id,))
    conn.commit()
    try:
        for _ in range(12):
            project_id = conn.execute("SELECT project_id FROM tasks WHERE id = %s",
                                      (task_id,)).fetchone()[0]
            won = queue.claim(conn, project_id, CLAIMANT, lease_seconds, 10)
            if won is not None and won.task["id"] == task_id:
                return
            if won is not None:
                # Not the Task this test is staging: hand it back to the queue.
                conn.execute(
                    "UPDATE tasks SET state = 'queued', claimed_by = NULL, claimed_at = NULL,"
                    " lease_expires_at = NULL WHERE id = %s", (won.task["id"],))
                conn.commit()
        raise AssertionError(f"could not claim Task {task_id}")
    finally:
        conn.execute("UPDATE tasks SET priority = %s WHERE id = %s", (priority, task_id))
        conn.commit()


def _epoch(conn, task_id) -> int:
    return conn.execute("SELECT claim_epoch FROM tasks WHERE id = %s",
                        (task_id,)).fetchone()[0]


def seed_dependency(conn, blocker_id, blocked_id) -> None:
    conn.execute("INSERT INTO task_dependencies (blocker_id, blocked_id) VALUES (%s, %s)",
                 (blocker_id, blocked_id))
    conn.commit()


def _state(conn, task_id) -> str:
    return conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()[0]


def _failure_reason(conn, task_id):
    return conn.execute(
        "SELECT failure_reason FROM tasks WHERE id = %s", (task_id,)
    ).fetchone()[0]


def _workable(conn, project_id) -> list[int]:
    rows = conn.execute(
        "SELECT id FROM workable_tasks WHERE project_id = %s ORDER BY id",
        (project_id,),
    ).fetchall()
    return [row[0] for row in rows]


def _settled(events) -> list[dict]:
    return [fields for component, kind, fields in events
            if (component, kind) == ("lifecycle", "reconciler.settled")]


def _errors(events) -> list[dict]:
    return [fields for component, kind, fields in events
            if (component, kind) == ("lifecycle", "reconciler.error")]


def _wait_until(predicate, timeout=10.0, step=0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


# ---------------------------------------------------------------------------
# queue.settle: reviewing only, done or cancelled only
# ---------------------------------------------------------------------------


def test_settle_moves_a_reviewing_task_to_done(conn):
    """The reconciler's write: `reviewing` → `done`, unfenced, one statement."""
    project_id = seed_project(conn)
    task_id = seed_task(conn, project_id, title="Land it", state="reviewing",
                        pr_number=7)

    assert queue.settle(conn, task_id, "done") is True

    assert _state(conn, task_id) == "done"


def test_settle_cancels_with_the_reason(conn):
    """`reviewing` → `cancelled` stores its reason in `failure_reason`."""
    project_id = seed_project(conn)
    task_id = seed_task(conn, project_id, title="Drop it", state="reviewing",
                        pr_number=8)

    assert queue.settle(conn, task_id, "cancelled", reason=CLOSED_REASON) is True

    assert _state(conn, task_id) == "cancelled"
    assert _failure_reason(conn, task_id) == CLOSED_REASON


def test_settle_refuses_a_target_that_is_not_done_or_cancelled(conn):
    """A programming error, not a refusal: only `done` and `cancelled` exist."""
    project_id = seed_project(conn)
    task_id = seed_task(conn, project_id, title="Land it", state="reviewing",
                        pr_number=7)

    for target in ("failed", "queued", "building", "bogus", "reviewing"):
        with pytest.raises(ValueError):
            queue.settle(conn, task_id, target)

    assert _state(conn, task_id) == "reviewing"


def test_settle_refuses_from_any_state_but_reviewing(conn):
    """Not fenced, but guarded: the claim is over, the state is not arbitrary.
    A Task in another state is refused without raising, and nothing moves."""
    project_id = seed_project(conn)
    for state in ("parked", "queued", "claimed", "building", "done", "cancelled"):
        task_id = seed_task(conn, project_id, title=f"a {state} task", state=state)

        assert queue.settle(conn, task_id, "done") is False
        assert queue.settle(conn, task_id, "cancelled", reason="no") is False

        assert _state(conn, task_id) == state


def test_settle_refuses_a_task_that_does_not_exist(conn):
    assert queue.settle(conn, 999999, "done") is False


def test_settle_emits_task_transition(conn, events):
    """The settle is a transition like any other, and it says so."""
    project_id = seed_project(conn)
    task_id = seed_task(conn, project_id, title="Drop it", state="reviewing",
                        pr_number=9)

    queue.settle(conn, task_id, "cancelled", reason=CLOSED_REASON)

    transitions = [fields for component, kind, fields in events
                   if (component, kind) == ("queue", "task.transition")]
    settled_transitions = [fields for fields in transitions
                           if fields["from"] == "reviewing"]
    assert len(settled_transitions) == 1
    fields = settled_transitions[0]
    assert fields["task"] == task_id
    assert fields["from"] == "reviewing"
    assert fields["to"] == "cancelled"
    assert fields["reason"] == CLOSED_REASON


# ---------------------------------------------------------------------------
# The reaper
# ---------------------------------------------------------------------------


def test_an_expired_lease_is_reaped_in_one_pass(conn, connect, events):
    """One pass of the reaper returns the Task to the queue, with its reclaim
    counted, and emits `reaper.pass`."""
    project_id = seed_project(conn)
    task_id = seed_task(conn, project_id, title="Slow", state="building",
                        lease_seconds=-1)

    reaper = lifecycle.Reaper(connect, config.EngineSettings(max_reclaims=3))
    assert reaper.run_once() == [(task_id, "queued")]

    row = queue.task(conn, task_id)
    assert row["state"] == "queued"
    assert row["reclaims"] == 1
    assert row["claimed_by"] is None
    assert row["lease_expires_at"] is None

    passes = [fields for component, kind, fields in events
              if (component, kind) == ("lifecycle", "reaper.pass")]
    assert len(passes) == 1
    assert passes[0]["reaped"] == [(task_id, "queued")]


def test_a_task_reclaimed_past_max_reclaims_ends_failed(conn, connect, events):
    """The poison pill: one reclaim past the ceiling ends it `failed`, with its
    reason stored."""
    project_id = seed_project(conn)
    task_id = seed_task(conn, project_id, title="Poison", state="building",
                        reclaims=2, lease_seconds=-1)

    reaper = lifecycle.Reaper(connect, config.EngineSettings(max_reclaims=2))
    assert reaper.run_once() == [(task_id, "failed")]

    row = queue.task(conn, task_id)
    assert row["state"] == "failed"
    assert row["reclaims"] == 3
    assert row["failure_reason"] == "reclaimed 3 times: lease expired"


def test_a_live_lease_is_left_alone(conn, connect):
    """A Task the builder is still working on is not the reaper's."""
    project_id = seed_project(conn)
    task_id = seed_task(conn, project_id, title="Running", state="building",
                        lease_seconds=300)

    assert lifecycle.Reaper(connect, config.EngineSettings()).run_once() == []

    assert _state(conn, task_id) == "building"


def test_the_reaper_interval_is_fifteen_seconds(monkeypatch):
    """``run(stop)`` is the thread's body: every 15 s, until the stop is set."""
    assert lifecycle.REAPER_INTERVAL_S == REAPER_INTERVAL_S
    monkeypatch.setattr(lifecycle, "REAPER_INTERVAL_S", 0.01)
    passes = []
    reaper = lifecycle.Reaper(lambda: None, config.EngineSettings())
    monkeypatch.setattr(reaper, "interval_s", lifecycle.REAPER_INTERVAL_S)
    monkeypatch.setattr(reaper, "run_once", lambda: passes.append(1) and [])

    stop = threading.Event()
    thread = threading.Thread(target=reaper.run, args=(stop,))
    thread.start()
    assert _wait_until(lambda: len(passes) >= 2, timeout=5.0)
    stop.set()
    thread.join(timeout=5.0)

    assert not thread.is_alive(), "run() did not return when the stop was set"


# ---------------------------------------------------------------------------
# The reconciler
# ---------------------------------------------------------------------------


def _reconcile_until(fresh_db, forge, task_id, wanted, events, timeout=10.0):
    """Run one reconciler pass at a time until the Task reaches ``wanted``.

    Each pass opens and closes its own connection, exactly as the builder's
    reconciler thread does; the assertion is re-read from the queue each pass.
    """
    every = lifecycle.Reconciler(lambda: psycopg.connect(fresh_db), forge)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        every.run_once()
        probe = psycopg.connect(fresh_db)
        try:
            if _state(probe, task_id) == wanted:
                return _settled(events)
        finally:
            probe.close()
        time.sleep(0.02)
    raise AssertionError(f"Task {task_id} never reached {wanted!r}")


def test_a_merged_pull_request_makes_its_task_done(fresh_db, connect, forge, events):
    """A human merge through any route is picked up from the pull request's own
    state alone, and its Task ends `done`."""
    conn = connect()
    try:
        project_id = seed_project(conn)
        task_id = seed_task(conn, project_id, title="Merge me", state="reviewing",
                            pr_number=7)
    finally:
        conn.close()
    forge.pulls[(OWNER, REPO_NAME, 7)] = {"number": 7, "state": "closed",
                                          "merged": True}

    settled = _reconcile_until(fresh_db, forge, task_id, "done", events)

    assert [fields["task"] for fields in settled] == [task_id]
    assert settled[0]["state"] == "done"
    assert settled[0]["pr"] == 7
    assert forge.pull_reads(), "the reconciler read no pull request at all"


def test_a_merge_makes_a_blocked_task_workable(fresh_db, connect, forge, events):
    """A blocker that is merged is `done`, and `done` is the only state that
    satisfies a Blocking Relation."""
    conn = connect()
    try:
        project_id = seed_project(conn)
        blocker = seed_task(conn, project_id, title="First", state="reviewing",
                            pr_number=7)
        blocked = seed_task(conn, project_id, title="Then", state="queued")
        seed_dependency(conn, blocker, blocked)
        assert blocked not in _workable(conn, project_id)
    finally:
        conn.close()
    forge.pulls[(OWNER, REPO_NAME, 7)] = {"number": 7, "state": "closed",
                                          "merged": True}

    _reconcile_until(fresh_db, forge, blocker, "done", events)

    probe = connect()
    try:
        assert probe.execute("SELECT state FROM tasks WHERE id = %s",
                             (blocker,)).fetchone()[0] == "done"
        assert blocked in _workable(probe, project_id)
    finally:
        probe.close()


def test_a_closed_unmerged_pull_request_cancels_its_task(fresh_db, connect, forge, events):
    """A close without a merge cancels the Task, and the reason says which
    close it was."""
    conn = connect()
    try:
        project_id = seed_project(conn)
        task_id = seed_task(conn, project_id, title="Drop me", state="reviewing",
                            pr_number=8)
    finally:
        conn.close()
    forge.pulls[(OWNER, REPO_NAME, 8)] = {"number": 8, "state": "closed",
                                          "merged": False}

    settled = _reconcile_until(fresh_db, forge, task_id, "cancelled", events)

    assert [fields["task"] for fields in settled] == [task_id]
    assert settled[0]["state"] == "cancelled"
    probe = connect()
    try:
        assert _failure_reason(probe, task_id) == CLOSED_REASON
    finally:
        probe.close()


def test_an_open_pull_request_changes_nothing(fresh_db, connect, forge, events):
    """Open: still being reviewed, so the reconciler writes nothing and says so
    by emitting no settle."""
    conn = connect()
    try:
        project_id = seed_project(conn)
        task_id = seed_task(conn, project_id, title="Still open", state="reviewing",
                            pr_number=9)
    finally:
        conn.close()
    forge.pulls[(OWNER, REPO_NAME, 9)] = {"number": 9, "state": "open",
                                          "merged": False}

    lifecycle.Reconciler(connect, forge).run_once()

    probe = connect()
    try:
        assert _state(probe, task_id) == "reviewing"
    finally:
        probe.close()
    assert _settled(events) == []
    assert forge.pull_reads() == [f"/repos/{OWNER}/{REPO_NAME}/pulls/9"]


def test_only_reviewing_tasks_with_a_pull_request_number_are_read(fresh_db, connect, forge):
    """The queue says which pull requests to read: a Task with no number is not
    a pull request the reconciler may go looking for."""
    conn = connect()
    try:
        project_id = seed_project(conn)
        seed_task(conn, project_id, title="No pull request", state="reviewing")
        seed_task(conn, project_id, title="Still building", state="building",
                  pr_number=11)
        seed_task(conn, project_id, title="Long done", state="done", pr_number=12)
        live = seed_task(conn, project_id, title="In review", state="reviewing",
                         pr_number=13)
    finally:
        conn.close()
    forge.pulls[(OWNER, REPO_NAME, 13)] = {"number": 13, "state": "open"}

    lifecycle.Reconciler(connect, forge).run_once()

    assert forge.pull_reads() == [f"/repos/{OWNER}/{REPO_NAME}/pulls/13"]
    probe = connect()
    try:
        assert _state(probe, live) == "reviewing"
    finally:
        probe.close()


def test_a_forge_error_on_one_task_moves_on_and_is_retried(fresh_db, connect, forge, events):
    """One refused read emits ``reconciler.error`` for that Task and the pass
    carries on; the next pass retries it and settles it."""
    conn = connect()
    try:
        project_id = seed_project(conn)
        broken = seed_task(conn, project_id, title="Unreachable", state="reviewing",
                           pr_number=21)
        good = seed_task(conn, project_id, title="Fine", state="reviewing",
                         pr_number=22)
    finally:
        conn.close()
    forge.pulls[(OWNER, REPO_NAME, 22)] = {"number": 22, "state": "closed",
                                           "merged": True}

    assert lifecycle.Reconciler(connect, forge).run_once() == 1

    probe = connect()
    try:
        assert _state(probe, good) == "done"
        assert _state(probe, broken) == "reviewing"
    finally:
        probe.close()
    errors = _errors(events)
    assert [fields["task"] for fields in errors] == [broken]
    assert [fields["task"] for fields in _settled(events)] == [good]

    forge.pulls[(OWNER, REPO_NAME, 21)] = {"number": 21, "state": "closed",
                                           "merged": False}
    assert lifecycle.Reconciler(connect, forge).run_once() == 1
    probe = connect()
    try:
        assert _state(probe, broken) == "cancelled"
    finally:
        probe.close()


def test_the_reconciler_never_reads_an_issue(fresh_db, connect, forge):
    """The only Forgejo read that decides anything is a pull request's own
    state; no request of the reconciler's touches an issues path."""
    conn = connect()
    try:
        project_id = seed_project(conn)
        seed_task(conn, project_id, title="One", state="reviewing", pr_number=31)
        seed_task(conn, project_id, title="Two", state="reviewing", pr_number=32)
    finally:
        conn.close()
    forge.pulls[(OWNER, REPO_NAME, 31)] = {"number": 31, "state": "closed",
                                           "merged": True}
    forge.pulls[(OWNER, REPO_NAME, 32)] = {"number": 32, "state": "closed",
                                           "merged": False}

    lifecycle.Reconciler(connect, forge).run_once()

    assert forge.issue_reads() == []
    assert forge.pull_reads(), "no pull request was read — the assertion is vacuous"
    assert all(path.startswith("/repos/") and "/pulls/" in path
               for path in forge.pull_reads())


def test_the_get_pull_read_is_the_pull_request_itself():
    """``get_pull`` is the read the reconciler rests on: the pull
    request's own path, and never a merged-flag endpoint of its own."""
    client = FakeForgejo()
    client.pulls[(OWNER, REPO_NAME, 5)] = {"number": 5, "state": "open"}

    assert client.get_pull(OWNER, REPO_NAME, 5)["number"] == 5
    assert client.pull_reads() == [f"/repos/{OWNER}/{REPO_NAME}/pulls/5"]


def test_the_reconciler_interval_is_thirty_seconds(monkeypatch):
    """``run(stop)`` is the thread's body: every 30 s, until the stop is set."""
    assert lifecycle.RECONCILER_INTERVAL_S == RECONCILER_INTERVAL_S
    monkeypatch.setattr(lifecycle, "RECONCILER_INTERVAL_S", 0.01)
    passes = []
    every = lifecycle.Reconciler(lambda: None, None)
    monkeypatch.setattr(every, "interval_s", lifecycle.RECONCILER_INTERVAL_S)
    monkeypatch.setattr(every, "run_once", lambda: passes.append(1) and 0)

    stop = threading.Event()
    thread = threading.Thread(target=every.run, args=(stop,))
    thread.start()
    assert _wait_until(lambda: len(passes) >= 2, timeout=5.0)
    stop.set()
    thread.join(timeout=5.0)

    assert not thread.is_alive(), "run() did not return when the stop was set"


def test_a_raising_pass_does_not_end_the_loop(fresh_db, connect, events, monkeypatch):
    """An unexpected failure inside one pass is caught, recorded, and the loop
    keeps running: a reconciler that raises once is still reconciling."""
    conn = connect()
    try:
        project_id = seed_project(conn)
        task_id = seed_task(conn, project_id, title="Merged", state="reviewing",
                            pr_number=41)
    finally:
        conn.close()
    forge = FakeForgejo()
    forge.pulls[(OWNER, REPO_NAME, 41)] = {"number": 41, "state": "closed",
                                           "merged": True}
    calls = []

    class Flaky(lifecycle.Reconciler):
        def run_once(self):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("boom")
            return super().run_once()

    monkeypatch.setattr(lifecycle, "RECONCILER_INTERVAL_S", 0.01)
    every = Flaky(connect, forge)
    monkeypatch.setattr(every, "interval_s", lifecycle.RECONCILER_INTERVAL_S)
    stop = threading.Event()
    thread = threading.Thread(target=every.run, args=(stop,), daemon=True)
    thread.start()
    try:
        assert _wait_until(lambda: len(calls) >= 2, timeout=5.0), \
            "the loop did not survive a raising pass"
        assert _wait_until(lambda: any(
            fields.get("task") == task_id for fields in _settled(events)),
            timeout=10.0), "the restarted loop never settled the Task"
    finally:
        stop.set()
        thread.join(timeout=10.0)
    assert not thread.is_alive()
    crashed = [fields for component, kind, fields in events
               if (component, kind) == ("lifecycle", "loop.crashed")]
    assert crashed and "boom" in str(crashed[0]["error"])


# ---------------------------------------------------------------------------
# The builder: exactly one reaper, one reconciler and one projector
# ---------------------------------------------------------------------------


class _FakeLoop:
    """A lifecycle loop that starts, answers its call, and waits for the stop."""

    instances: list["_FakeLoop"] = []

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.ran = threading.Event()
        _FakeLoop.instances.append(self)

    def run(self, stop):
        self.ran.set()
        while not stop.wait(0.05):
            pass


def _builder_env(monkeypatch):
    """main() resolves configuration and Docker before it starts its threads."""
    monkeypatch.setenv("POSTGRES_DB", "testdb")
    monkeypatch.setenv("BUILDER_DB_PASSWORD", "not-a-real-password")
    monkeypatch.setattr(builder.sandbox, "ensure_image", lambda *a, **k: None)
    monkeypatch.setattr(builder.sandbox, "sweep", lambda *a, **k: 0)


def _paused_deps(monkeypatch, engine=None):
    monkeypatch.setattr(builder, "_build_deps", lambda conn: Deps(
        engine=engine or config.EngineSettings(), forge=None, model=None,
        model_id="fake-model", git_user="tomsquad-bot", git_token="not-a-real-token",
        forge_url="http://forgejo:3000", root=Path("/tmp/tomsquad/checkouts"),
        paused=lambda project_id: True, clock=time.monotonic))


def _run_main(fresh_db, *, deps=None, loop_body=None):
    """Drive builder.main() in a thread, as tests/test_builder.py does."""
    stop = threading.Event()
    outcome = {}

    def target():
        from agentctl import db

        outcome["code"] = builder.main(
            stop=stop,
            connect=lambda: db.connect_dsn(fresh_db),
            db_sink_dsn=fresh_db,
            rescan_interval=0.05,
            heartbeat_interval=0.1,
            backoff_start=0.05,
            deps=deps,
            loop_body=loop_body,
            lifecycle_backoff_start=0.05,
        )

    thread = threading.Thread(target=target, name="test-lifecycle-builder")
    thread.start()
    return stop, thread, outcome


def test_main_starts_exactly_one_reaper_one_reconciler_and_one_projector(
        fresh_db, monkeypatch, events):
    """One of each per builder process, beside the project loops, each with its
    own connection."""
    _FakeLoop.instances = []
    _builder_env(monkeypatch)
    _paused_deps(monkeypatch)
    monkeypatch.setattr(builder, "Reaper", _FakeLoop)
    monkeypatch.setattr(builder, "Reconciler", _FakeLoop)
    monkeypatch.setattr(builder, "Projector", _FakeLoop)
    conn = psycopg.connect(fresh_db)
    try:
        seed_project(conn, slug="alpha")
    finally:
        conn.close()

    stop, thread, outcome = _run_main(fresh_db)
    try:
        assert _wait_until(lambda: len(_FakeLoop.instances) == 3), \
            f"the builder started {len(_FakeLoop.instances)} loops, not 3"
        assert _wait_until(lambda: all(loop.ran.is_set()
                                       for loop in _FakeLoop.instances))
    finally:
        stop.set()
        thread.join(timeout=15)

    assert outcome.get("code") == 0
    assert len(_FakeLoop.instances) == 3
    # Each loop got a connection factory of its own; the reaper also got the
    # engine, whose max_reclaims bounds it.
    assert all(callable(loop.args[0]) for loop in _FakeLoop.instances)
    engines = [loop.args[1] for loop in _FakeLoop.instances
               if len(loop.args) > 1 and hasattr(loop.args[1], "max_reclaims")]
    assert engines, "the reaper was not given the engine that bounds it"
    assert all(isinstance(engine, config.EngineSettings) for engine in engines)


def test_the_builder_restarts_a_reconciler_that_raises(fresh_db, monkeypatch, events):
    """A reconciler whose supervised unit crashes is restarted with a backoff,
    and the project loops keep running beside it."""
    _FakeLoop.instances = []
    _builder_env(monkeypatch)
    _paused_deps(monkeypatch)
    monkeypatch.setattr(builder, "Projector", _FakeLoop)

    attempts = {"reconciler": 0}
    started = threading.Event()

    class CrashyReconciler(_FakeLoop):
        def run(self, stop):
            attempts["reconciler"] += 1
            if attempts["reconciler"] == 1:
                raise RuntimeError("the reconciler crashed")
            started.set()
            while not stop.wait(0.05):
                pass

    class CalmReaper(_FakeLoop):
        pass

    monkeypatch.setattr(builder, "Reconciler", CrashyReconciler)
    monkeypatch.setattr(builder, "Reaper", CalmReaper)

    conn = psycopg.connect(fresh_db)
    try:
        seed_project(conn, slug="alpha")
    finally:
        conn.close()

    project_runs = []

    def body(project, stop):
        project_runs.append(project.slug)
        while not stop.wait(0.05):
            pass

    stop, thread, outcome = _run_main(fresh_db, loop_body=body)
    try:
        assert _wait_until(lambda: attempts["reconciler"] >= 2, timeout=10.0), \
            "the builder never restarted the reconciler"
        assert _wait_until(lambda: "alpha" in project_runs, timeout=10.0), \
            "the project loops stopped when the reconciler crashed"
    finally:
        stop.set()
        thread.join(timeout=15)

    assert outcome.get("code") == 0
    assert any(kind == "loop.crashed" for _c, kind, _f in events)

