"""tests/test_queue_claim.py — the atomic claim.

claim() is one statement; the race test releases eight claimants through
a Barrier against one throwaway database and expects every Task claimed
exactly once. The limit, Blocking Relations and the ordering
(priority DESC, id ASC) are the claim's whole decision surface.
"""

import sys
import threading
import uuid
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import debuglog, queue  # noqa: E402
from _support import _release_debug_sink  # noqa: E402,F401


def make_project(conn) -> int:
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', 'repo') RETURNING id",
        (f"p-{uuid.uuid4().hex[:8]}",),
    ).fetchone()[0]


def make_task(conn, project_id, title, priority=0) -> int:
    return conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, priority)"
        " VALUES (%s, %s, 'the acceptance', 'tommy', %s) RETURNING id",
        (project_id, title, priority),
    ).fetchone()[0]


def make_queued(conn, project_id, title, priority=0) -> int:
    task_id = make_task(conn, project_id, title, priority)
    conn.execute("UPDATE tasks SET state = 'queued' WHERE id = %s", (task_id,))
    return task_id


def walk_to_done(conn, task_id):
    """The legal builder path to 'done': queued->claimed->building->reviewing->done."""
    for state in ("building", "reviewing", "done"):
        conn.execute("UPDATE tasks SET state = %s WHERE id = %s", (state, task_id))
    conn.commit()


#: How long a racer waits at the barrier for the other seven. A racer whose
#: connection failed breaks the barrier instead of leaving seven threads
#: waiting for ever: under a gate whose Postgres is near its client limit that
#: hang stopped a whole card gate at 99 %.
BARRIER_S = 60


def _connected(dsn, barrier):
    """A racer's own connection; a failure breaks the barrier, then raises."""
    try:
        return psycopg.connect(dsn)
    except Exception:
        barrier.abort()
        raise


def test_race_eight_threads_claim_every_task_exactly_once(conn, fresh_db):
    debuglog.configure_db(fresh_db)
    project_id = make_project(conn)
    ids = [make_queued(conn, project_id, f"task {n}") for n in range(40)]
    conn.commit()

    for _round in range(5):
        barrier = threading.Barrier(8, timeout=BARRIER_S)
        results = []

        def worker(index):
            connection = _connected(fresh_db, barrier)
            try:
                barrier.wait()
                claimed = []
                while True:
                    won = queue.claim(connection, project_id, f"worker-{index}", 300, 100)
                    if won is None:
                        break
                    claimed.append(won.task["id"])
                results.append(claimed)
            finally:
                connection.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        won_ids = sorted(task_id for claimed in results for task_id in claimed)
        assert won_ids == sorted(ids)
        states = conn.execute(
            "SELECT id, state, claimed_by, claim_epoch FROM tasks WHERE project_id = %s",
            (project_id,),
        ).fetchall()
        assert all(state == "claimed" for _, state, _, _ in states)
        assert all(claimed_by is not None and epoch >= 1 for _, _, claimed_by, epoch in states)
        conn.execute(
            "UPDATE tasks SET state = 'queued', claimed_by = NULL, claimed_at = NULL,"
            " lease_expires_at = NULL, reclaims = 0 WHERE project_id = %s",
            (project_id,),
        )
        conn.commit()

    debuglog.flush()
    kinds = [row[0] for row in conn.execute("SELECT kind FROM events WHERE kind = 'claim.won'").fetchall()]
    assert kinds.count("claim.won") >= 40


def test_claim_respects_the_limit(conn):
    project_id = make_project(conn)
    for n in range(5):
        make_queued(conn, project_id, f"task {n}")
    conn.commit()

    assert queue.claim(conn, project_id, "w1", 300, 2) is not None
    assert queue.claim(conn, project_id, "w2", 300, 2) is not None
    assert queue.claim(conn, project_id, "w3", 300, 2) is None


def test_the_limit_holds_when_claimants_race(conn, fresh_db):
    """The guard is a count, and a count read from a snapshot that predates a
    concurrent claimant's commit let every racer win: the
    project's claimants are ordered, so a limit of 2 is two."""
    project_id = make_project(conn)
    for n in range(8):
        make_queued(conn, project_id, f"task {n}")
    conn.commit()

    barrier = threading.Barrier(8, timeout=BARRIER_S)
    won = []
    lock = threading.Lock()

    def worker(index):
        connection = _connected(fresh_db, barrier)
        try:
            barrier.wait()
            claim = queue.claim(connection, project_id, f"racer-{index}", 300, 2)
            if claim is not None:
                with lock:
                    won.append(claim.task["id"])
        finally:
            connection.close()

    pool = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for thread in pool:
        thread.start()
    for thread in pool:
        thread.join()

    assert len(won) == 2, f"{len(won)} claimants won a Task with a limit of 2"
    assert conn.execute(
        "SELECT count(*) FROM tasks WHERE project_id = %s"
        " AND state IN ('claimed', 'building')", (project_id,)).fetchone()[0] == 2


def test_claim_never_returns_a_blocked_task(conn):
    project_id = make_project(conn)
    blocker = make_queued(conn, project_id, "blocker")
    blocked = make_queued(conn, project_id, "blocked")
    conn.execute(
        "INSERT INTO task_dependencies (blocker_id, blocked_id) VALUES (%s, %s)",
        (blocker, blocked),
    )
    conn.commit()

    won = queue.claim(conn, project_id, "w1", 300, 10)
    assert won.task["id"] == blocker
    assert queue.claim(conn, project_id, "w2", 300, 10) is None

    walk_to_done(conn, blocker)
    won = queue.claim(conn, project_id, "w3", 300, 10)
    assert won.task["id"] == blocked


def test_priority_first_then_lower_id(conn):
    project_id = make_project(conn)
    low = make_queued(conn, project_id, "low", priority=0)
    first_five = make_queued(conn, project_id, "five a", priority=5)
    top = make_queued(conn, project_id, "top", priority=10)
    second_five = make_queued(conn, project_id, "five b", priority=5)
    conn.commit()

    order = [queue.claim(conn, project_id, "w", 300, 10).task["id"] for _ in range(4)]
    assert order == [top, first_five, second_five, low]