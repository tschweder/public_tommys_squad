"""tests/test_parallel_tasks.py — parallel Tasks per project.

A project's loop runs up to its own ``concurrency_limit`` carries at once, each
in its own thread with its own connection and its own heartbeat. Inside a Task
nothing changes: its Stages and its Workers stay strictly sequential.
Claiming is still the queue's one statement, so a project's limit
also holds across builder processes.

These tests replace ``builder.carry`` — the Scheduler — with a stub that records
when it starts and when it ends, so what is measured is the loop's own
scheduling and the queue's claim, never a Worker. The stub ends each Task it
carries the way the Scheduler does, ``claimed`` -> ``building`` -> ``reviewing``:
it has to, because ``claim``'s limit counts the project's ``claimed`` and
``building`` Tasks, so a stub that never ended its Task would hold the project's
budget forever and the loop could never take the next one.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import builder, carry, config, db, debuglog, queue  # noqa: E402
from _support import events  # noqa: E402,F401

HOLD_SECONDS = 30.0   # a stub waiting on the test's own event never hangs a test


@pytest.fixture(autouse=True)
def _fast_idle(monkeypatch):
    """The idle wait is a rhythm, not the behaviour under test: a fraction of a
    second keeps these tests quick without changing what they measure."""
    monkeypatch.setattr(builder, "IDLE_STEP", 0.05)


# --- fixtures and helpers ---------------------------------------------------------


class Recorder:
    """What a stub carried, and how many carries ran at once."""

    def __init__(self):
        self._lock = threading.Lock()
        self._started: list[int] = []
        self._finished: list[int] = []
        self._running = 0
        self.peak = 0

    def start(self, task_id: int) -> None:
        with self._lock:
            self._started.append(task_id)
            self._running += 1
            self.peak = max(self.peak, self._running)

    def end(self, task_id: int) -> None:
        with self._lock:
            self._finished.append(task_id)
            self._running -= 1

    def carried(self) -> list[int]:
        with self._lock:
            return sorted(self._started)

    def finished(self) -> list[int]:
        with self._lock:
            return sorted(self._finished)

    def running(self) -> int:
        with self._lock:
            return self._running


def _deps(tmp_path, *, lease_seconds=120) -> carry.Deps:
    """The Scheduler's dependencies, with nothing a stub needs."""
    return carry.Deps(
        engine=config.EngineSettings(lease_seconds=lease_seconds),
        forge=None, model=None, model_id="fake-model",
        git_user="tomsquad-bot", git_token="not-a-real-token",
        forge_url="http://forgejo:3000", root=tmp_path / "checkouts",
        paused=lambda project_id: False, clock=time.monotonic)


def _project(conn, slug, limit) -> builder.Project:
    row = conn.execute(
        "INSERT INTO projects (slug, owner, repo, concurrency_limit)"
        " VALUES (%s, 'tommy', %s, %s) RETURNING id, owner, repo, default_branch",
        (slug, slug + "-repo", limit),
    ).fetchone()
    conn.commit()
    return builder.Project(id=row[0], slug=slug, owner=row[1], repo=row[2],
                           default_branch=row[3], concurrency_limit=limit,
                           worker_image=None, protected_paths=())


def _queued(conn, project_id, title) -> int:
    """A Task the human has released: parked at insert, queued by the function."""
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, body, acceptance, created_by)"
        " VALUES (%s, %s, 'a goal', 'the acceptance', 'human') RETURNING id",
        (project_id, title),
    ).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    return task_id


def _stub(recorders, *, sleep=0.3, hold=None, fail=()):
    """A carry stub, one Recorder per project slug.

    It records its start and its end, sleeps or waits on the test's event, and
    ends the Task the way the Scheduler does — except for a Task in ``fail``,
    which raises before any transition, exactly as a crash would: the Task stays
    ``claimed`` and only the reaper can bring it back.
    """
    def carry_stub(conn, claim, project, deps):
        task_id = claim.task["id"]
        recorder = recorders[project.slug]
        recorder.start(task_id)
        try:
            if hold is not None:
                hold.wait(timeout=HOLD_SECONDS)
            elif sleep:
                time.sleep(sleep)
            if task_id in fail:
                raise RuntimeError(f"carry exploded on Task {task_id}")
            claimant = claim.task["claimed_by"]
            queue.transition(conn, task_id, "building",
                             claimant=claimant, epoch=claim.epoch)
            queue.transition(conn, task_id, "reviewing",
                             claimant=claimant, epoch=claim.epoch)
        finally:
            recorder.end(task_id)
    return carry_stub


def _loop(project, tmp_path, fresh_db, claimant, *, lease_seconds=120):
    return builder.ProjectLoop(project, _deps(tmp_path, lease_seconds=lease_seconds),
                               connect=lambda: db.connect_dsn(fresh_db),
                               claimant=claimant)


def _run(loops) -> tuple[threading.Event, list[threading.Thread]]:
    stop = threading.Event()
    threads = [threading.Thread(target=loop.run, args=(stop,), daemon=True,
                                name=f"project-loop-{n}")
               for n, loop in enumerate(loops)]
    for thread in threads:
        thread.start()
    return stop, threads


def _stop(stop, threads) -> None:
    """Every thread is joined before the test returns: the `conn` fixture
    truncates on its own connection, and a live carry holds a lock."""
    stop.set()
    for thread in threads:
        thread.join(timeout=HOLD_SECONDS + 10)
    assert not any(thread.is_alive() for thread in threads), \
        "a loop thread outlived the test"


def _wait_until(predicate, timeout=30.0, step=0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


def _heartbeats() -> list[str]:
    return [thread.name for thread in threading.enumerate()
            if thread.is_alive() and thread.name.startswith("heartbeat-")]


# --- one loop, its own limit ------------------------------------------------------


def test_a_loop_runs_at_most_its_limit_and_carries_each_task_once(
        conn, fresh_db, tmp_path, monkeypatch):
    project = _project(conn, "parallel", 2)
    ids = [_queued(conn, project.id, f"task {n}") for n in range(6)]
    recorder = Recorder()
    monkeypatch.setattr(builder, "carry", _stub({"parallel": recorder}, sleep=0.3))

    stop, threads = _run([_loop(project, tmp_path, fresh_db, "one-loop")])
    try:
        assert _wait_until(lambda: len(recorder.finished()) == 6), \
            f"carried {recorder.carried()}, finished {recorder.finished()}"
    finally:
        _stop(stop, threads)

    assert recorder.carried() == sorted(ids), "every queued Task is carried"
    assert len(set(recorder.carried())) == 6, "no Task is carried twice"
    assert recorder.peak <= 2, f"{recorder.peak} carries ran at once, limit is 2"
    assert recorder.peak == 2, "the loop never used its second slot"


# --- two projects, two limits -----------------------------------------------------


def test_a_projects_limit_does_not_count_another_projects_tasks(
        conn, fresh_db, tmp_path, monkeypatch):
    alpha = _project(conn, "alpha", 2)
    beta = _project(conn, "beta", 1)
    for n in range(2):
        _queued(conn, alpha.id, f"alpha {n}")
    beta_task = _queued(conn, beta.id, "beta 0")

    recorders = {"alpha": Recorder(), "beta": Recorder()}
    hold = threading.Event()
    monkeypatch.setattr(builder, "carry", _stub(recorders, hold=hold))

    stop, threads = _run([_loop(alpha, tmp_path, fresh_db, "loop-a"),
                          _loop(beta, tmp_path, fresh_db, "loop-b")])
    try:
        # both projects work at the same time: alpha fills both its slots while
        # beta holds its one — 3 carries, which only its own limit allowed
        assert _wait_until(lambda: recorders["alpha"].running() == 2
                           and recorders["beta"].running() == 1), \
            f"alpha {recorders['alpha'].running()}, beta {recorders['beta'].running()}"
        assert recorders["alpha"].peak == 2
        assert recorders["beta"].peak == 1
    finally:
        hold.set()
        _stop(stop, threads)

    assert recorders["alpha"].carried() == sorted(
        row[0] for row in conn.execute(
            "SELECT id FROM tasks WHERE project_id = %s", (alpha.id,)).fetchall())
    assert recorders["beta"].carried() == [beta_task]
    assert recorders["alpha"].peak <= 2 and recorders["beta"].peak <= 1


# --- two builder instances, one project -------------------------------------------


def test_two_builder_instances_share_the_projects_limit(
        conn, fresh_db, tmp_path, monkeypatch):
    project = _project(conn, "shared", 2)
    ids = [_queued(conn, project.id, f"task {n}") for n in range(6)]
    recorder = Recorder()
    monkeypatch.setattr(builder, "carry", _stub({"shared": recorder}, sleep=0.2))

    loops = [_loop(project, tmp_path, fresh_db, f"builder-{n}") for n in range(2)]
    stop, threads = _run(loops)
    try:
        assert _wait_until(lambda: len(recorder.finished()) == 6, timeout=60), \
            f"carried {recorder.carried()}, finished {recorder.finished()}"
    finally:
        _stop(stop, threads)

    assert recorder.carried() == sorted(ids), "every queued Task is carried once"
    assert len(set(recorder.carried())) == 6, "two builders carried one Task twice"
    assert recorder.peak <= 2, \
        f"{recorder.peak} carries ran at once across two builders, limit is 2"


# --- a crashed carry --------------------------------------------------------------


def test_a_carry_that_raises_frees_its_slot_and_its_task(
        conn, fresh_db, tmp_path, monkeypatch, events):
    project = _project(conn, "crashy", 1)
    doomed = _queued(conn, project.id, "doomed")
    recorder = Recorder()
    monkeypatch.setattr(builder, "carry",
                        _stub({"crashy": recorder}, sleep=0.1, fail={doomed}))

    loop = _loop(project, tmp_path, fresh_db, "crasher", lease_seconds=1)
    stop, threads = _run([loop])
    try:
        assert _wait_until(lambda: any(kind == "scheduler.carry_crashed"
                                       for _c, kind, _f in events))
    finally:
        _stop(stop, threads)

    crashed = [fields for _c, kind, fields in events
               if kind == "scheduler.carry_crashed"]
    assert crashed[0]["task"] == doomed and crashed[0]["error"]

    # the slot, the heartbeat and the connection are gone
    assert loop.in_flight.snapshot(project.id) == []
    assert _heartbeats() == []

    row = conn.execute("SELECT state, claimed_by, claim_epoch FROM tasks WHERE id = %s",
                       (doomed,)).fetchone()
    assert row[0] == "claimed", "a crashed carry leaves its Task to the reaper"
    old_claimant, old_epoch = row[1], row[2]

    # its heartbeat stopped, so its lease lapses and the reaper brings it back
    assert _wait_until(lambda: (doomed, "queued") in queue.reap_expired(conn, 3),
                       timeout=15), "the lease never lapsed"
    assert conn.execute("SELECT state, reclaims FROM tasks WHERE id = %s",
                        (doomed,)).fetchone() == ("queued", 1)

    # the re-claim is a new claim: a new epoch, and the old one can no longer write
    again = queue.claim(conn, project.id, "second-builder", 120, 1)
    assert again is not None and again.task["id"] == doomed
    assert again.epoch > old_epoch
    assert queue.heartbeat(conn, doomed, old_claimant, old_epoch, 120) is False
    assert queue.transition(conn, doomed, "building", claimant=old_claimant,
                            epoch=old_epoch) is False
    assert queue.set_branch(conn, doomed, old_claimant, old_epoch,
                            "task/doomed", "0" * 40) is False


# --- scoping ----------------------------------------------------------------------


def test_a_loop_claims_only_its_own_projects_task(conn, fresh_db, tmp_path, monkeypatch):
    quiet = _project(conn, "quiet", 1)
    busy = _project(conn, "busy", 1)
    quiet_task = _queued(conn, quiet.id, "mine")
    other_task = _queued(conn, busy.id, "not mine")

    recorder = Recorder()
    monkeypatch.setattr(builder, "carry", _stub({"quiet": recorder, "busy": Recorder()},
                                                sleep=0.1))

    stop, threads = _run([_loop(quiet, tmp_path, fresh_db, "quiet-loop")])
    try:
        assert _wait_until(lambda: recorder.finished() == [quiet_task])
    finally:
        _stop(stop, threads)

    assert conn.execute("SELECT state, claimed_by FROM tasks WHERE id = %s",
                        (other_task,)).fetchone() == ("queued", None)


# --- stop -------------------------------------------------------------------------


def test_stop_lets_a_running_carry_finish(conn, fresh_db, tmp_path, monkeypatch):
    project = _project(conn, "stoppy", 1)
    task = _queued(conn, project.id, "slow")
    recorder = Recorder()
    hold = threading.Event()
    monkeypatch.setattr(builder, "carry", _stub({"stoppy": recorder}, hold=hold))

    stop, threads = _run([_loop(project, tmp_path, fresh_db, "stoppy-loop")])
    try:
        assert _wait_until(lambda: recorder.carried() == [task])
        stop.set()
        threads[0].join(timeout=0.5)
        assert threads[0].is_alive(), "stop killed a running carry"
        assert recorder.finished() == [], "the carry ended before it could finish"
    finally:
        hold.set()
        _stop(stop, threads)
    assert recorder.finished() == [task], "the carry did not finish after stop"


# --- the heartbeat the panel reads ------------------------------------------------


def _in_flight(fresh_db, project_id):
    conn = db.connect_dsn(fresh_db)
    try:
        row = conn.execute("SELECT in_flight FROM builder_status WHERE project_id = %s",
                           (project_id,)).fetchone()
        conn.commit()
    finally:
        conn.close()
    return None if row is None else row[0]


def test_builder_status_lists_the_running_tasks(fresh_db, conn, tmp_path, monkeypatch,
                                                events):
    project = _project(conn, "beaten", 1)
    task = _queued(conn, project.id, "running")
    recorder = Recorder()
    hold = threading.Event()
    monkeypatch.setattr(builder, "carry", _stub({"beaten": recorder}, hold=hold))

    supervisor = builder.Builder(lambda: db.connect_dsn(fresh_db),
                                 rescan_interval=60, heartbeat_interval=0.05,
                                 deps=_deps(tmp_path))
    supervisor.start_loop(project)
    supervisor.start_heartbeat()
    try:
        assert _wait_until(
            lambda: (_in_flight(fresh_db, project.id) or [{}])[0].get("task") == task
        ), f"in_flight is {_in_flight(fresh_db, project.id)}"
        entries = _in_flight(fresh_db, project.id)
        assert [entry["task"] for entry in entries] == [task]
        assert entries[0]["epoch"] >= 1
        assert entries[0]["started_at"]

        hold.set()
        assert _wait_until(lambda: _in_flight(fresh_db, project.id) == []), \
            "the heartbeat still lists a Task that has finished"
    finally:
        hold.set()
        supervisor.stop_all()

    taken = [fields for _c, kind, fields in events if kind == "project_loop.slot_taken"]
    freed = [fields for _c, kind, fields in events if kind == "project_loop.slot_freed"]
    assert taken and taken[0]["task"] == task and taken[0]["in_flight"][0]["task"] == task
    assert freed and freed[0]["task"] == task and freed[0]["in_flight"] == []
