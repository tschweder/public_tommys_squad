"""tests/test_queue_lease.py — leases, fencing and the reaper.

A stale epoch writes nothing; an expired lease comes back as 'queued'
until the Task proves itself a poison pill; the human actions return
exactly what the human's SQL functions return.

The same fence has another reading: a refused renewal is the Task
Execution's own lost-lease signal, a granted one signals nothing, and the signal
of one execution never touches another.
"""

import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import builder, carry, config, debuglog, queue  # noqa: E402
from _support import _project_row, _release_debug_sink  # noqa: E402,F401


def make_project(conn) -> int:
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', 'repo') RETURNING id",
        (f"p-{uuid.uuid4().hex[:8]}",),
    ).fetchone()[0]


def make_queued(conn, project_id, title) -> int:
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, %s, 'the acceptance', 'tommy', 'queued') RETURNING id",
        (project_id, title),
    ).fetchone()[0]
    return task_id


def make_parked(conn, project_id, title) -> int:
    return conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, %s, 'the acceptance', 'tommy', 'parked') RETURNING id",
        (project_id, title),
    ).fetchone()[0]


def expire_lease(conn, task_id):
    conn.execute(
        "UPDATE tasks SET lease_expires_at = now() - interval '1 second' WHERE id = %s",
        (task_id,),
    )
    conn.commit()


def test_expired_lease_is_reaped_to_queued_with_reclaims_one(conn):
    project_id = make_project(conn)
    task_id = make_queued(conn, project_id, "one")
    conn.commit()

    won = queue.claim(conn, project_id, "w1", 300, 10)
    assert won.epoch == 1

    expire_lease(conn, task_id)
    assert queue.reap_expired(conn, max_reclaims=3) == [(task_id, "queued")]

    row = queue.task(conn, task_id)
    assert row["state"] == "queued"
    assert row["reclaims"] == 1
    assert row["claimed_by"] is None
    assert row["lease_expires_at"] is None


def test_task_past_max_reclaims_ends_failed_with_reason(conn):
    project_id = make_project(conn)
    task_id = make_queued(conn, project_id, "poison")
    conn.commit()

    queue.claim(conn, project_id, "w1", 300, 10)
    expire_lease(conn, task_id)
    assert queue.reap_expired(conn, max_reclaims=1) == [(task_id, "queued")]

    queue.claim(conn, project_id, "w1", 300, 10)
    expire_lease(conn, task_id)
    assert queue.reap_expired(conn, max_reclaims=1) == [(task_id, "failed")]

    row = queue.task(conn, task_id)
    assert row["state"] == "failed"
    assert row["failure_reason"] == "reclaimed 2 times: lease expired"


def test_heartbeat_with_current_epoch_extends_the_lease(conn):
    project_id = make_project(conn)
    task_id = make_queued(conn, project_id, "beating")
    conn.commit()

    won = queue.claim(conn, project_id, "w1", 60, 10)
    before = queue.task(conn, task_id)["lease_expires_at"]

    assert queue.heartbeat(conn, task_id, "w1", won.epoch, 3600) is True
    after = queue.task(conn, task_id)["lease_expires_at"]
    assert after > before
    assert after > datetime.now(timezone.utc) + timedelta(seconds=3000)


def test_stale_epoch_changes_nothing_and_returns_false(conn):
    project_id = make_project(conn)
    task_id = make_queued(conn, project_id, "fenced")
    conn.commit()

    first = queue.claim(conn, project_id, "w1", 300, 10)
    stale_epoch = first.epoch

    expire_lease(conn, task_id)
    queue.reap_expired(conn, max_reclaims=3)
    second = queue.claim(conn, project_id, "w1", 300, 10)
    assert second.epoch == stale_epoch + 1

    lease = queue.task(conn, task_id)["lease_expires_at"]
    assert queue.heartbeat(conn, task_id, "w1", stale_epoch, 3600) is False
    assert queue.task(conn, task_id)["lease_expires_at"] == lease
    assert queue.heartbeat(conn, task_id, "someone-else", second.epoch, 3600) is False

    assert queue.transition(conn, task_id, "building", claimant="w1", epoch=stale_epoch) is False
    assert queue.task(conn, task_id)["state"] == "claimed"

    assert queue.set_pr(conn, task_id, "w1", stale_epoch, 7, "http://x/7", "abc") is False
    assert queue.task(conn, task_id)["pr_number"] is None

    assert queue.transition(conn, task_id, "building", claimant="w1", epoch=second.epoch) is True
    assert queue.task(conn, task_id)["state"] == "building"
    assert queue.set_pr(conn, task_id, "w1", second.epoch, 7, "http://x/7", "abc") is True
    row = queue.task(conn, task_id)
    assert row["pr_number"] == 7 and row["pr_url"] == "http://x/7" and row["head_sha"] == "abc"


def test_transition_refuses_an_unlisted_target(conn):
    project_id = make_project(conn)
    task_id = make_queued(conn, project_id, "targets")
    conn.commit()

    won = queue.claim(conn, project_id, "w1", 300, 10)
    with pytest.raises(ValueError):
        queue.transition(conn, task_id, "parked", claimant="w1", epoch=won.epoch)
    with pytest.raises(ValueError):
        queue.transition(conn, task_id, "bogus", claimant="w1", epoch=won.epoch)
    assert queue.task(conn, task_id)["state"] == "claimed"
    # 'done' is a legal target in general, but not from 'claimed': fenced, no raise.
    assert queue.transition(conn, task_id, "done", claimant="w1", epoch=won.epoch) is False


def test_transition_to_failed_stores_the_reason(conn):
    project_id = make_project(conn)
    task_id = make_queued(conn, project_id, "failing")
    conn.commit()

    won = queue.claim(conn, project_id, "w1", 300, 10)
    queue.transition(conn, task_id, "building", claimant="w1", epoch=won.epoch)
    assert queue.transition(
        conn, task_id, "failed", claimant="w1", epoch=won.epoch, reason="the gate says no"
    ) is True
    row = queue.task(conn, task_id)
    assert row["state"] == "failed"
    assert row["failure_reason"] == "the gate says no"


def test_human_actions_return_the_sql_function_result(conn):
    project_id = make_project(conn)
    parked = make_parked(conn, project_id, "parked later")
    failed = make_queued(conn, project_id, "to fail")
    conn.commit()

    queue.claim(conn, project_id, "w1", 300, 10)  # claims 'failed', the only workable Task
    queue.transition(conn, failed, "failed", claimant="w1", epoch=1, reason="boom")

    queue.approve(conn, parked, "panel")
    assert queue.release(conn, parked, "panel") is True
    assert queue.release(conn, parked, "panel") is False
    assert queue.requeue(conn, failed, "tommy") is True
    assert queue.requeue(conn, failed, "tommy") is False
    assert queue.cancel(conn, failed, "tommy") is True

    # The released Task walks the legal builder path to 'done'.
    for state in ("claimed", "building", "reviewing", "done"):
        conn.execute("UPDATE tasks SET state = %s WHERE id = %s", (state, parked))
    conn.commit()
    assert queue.cancel(conn, parked, "tommy") is False


def test_the_store_emits_its_decisions(conn, fresh_db):
    debuglog.configure_db(fresh_db)
    project_id = make_project(conn)
    task_id = make_queued(conn, project_id, "loud")
    conn.commit()

    won = queue.claim(conn, project_id, "w1", 300, 10)
    queue.heartbeat(conn, task_id, "w1", won.epoch + 3, 3600)
    queue.transition(conn, task_id, "failed", claimant="w1", epoch=won.epoch, reason="no")
    expire_lease(conn, task_id)  # no-op state-wise: failed is not reaped
    queue.requeue(conn, task_id, "tommy")

    queue.claim(conn, project_id, "w1", 60, 10)
    expire_lease(conn, task_id)
    queue.reap_expired(conn, max_reclaims=3)

    debuglog.flush()
    kinds = [row[0] for row in conn.execute("SELECT kind FROM events ORDER BY id").fetchall()]
    assert "claim.won" in kinds
    assert "lease.lost" in kinds
    assert "task.transition" in kinds
    assert "task.reaped" in kinds
    assert "human.requeue" in kinds

    reaped = conn.execute(
        "SELECT payload FROM events WHERE kind = 'task.reaped'"
    ).fetchall()
    assert reaped[0][0]["state"] == "queued" and reaped[0][0]["reclaims"] == 1


# --- a refused renewal is the execution's lost-lease signal ---------------------
#
# ``queue.heartbeat`` answers False for a renewal this execution may no longer
# make — a stale epoch, another claimant, a Task that left claimed/building.
# That False is not discarded: the heartbeat thread sets the
# execution's own signal, keyed by the Task and the claim epoch, and the
# Scheduler reads it at its next boundary.


def _deps(*, lease_seconds=300) -> carry.Deps:
    """A Scheduler's dependencies with no forge, no model and no Docker."""
    return carry.Deps(
        engine=config.EngineSettings(lease_seconds=lease_seconds), forge=None,
        model=None, model_id="fake-model", git_user="tomsquad-bot",
        git_token="not-a-real-token", forge_url="http://forgejo:3000",
        root=Path("/tmp/tommys_squad-lease"), paused=lambda project_id: False,
        clock=time.monotonic)


def _loop(conn, project_id, claimant) -> builder.ProjectLoop:
    """The builder's own execution of a claim: its claimant and its signal."""
    return builder.ProjectLoop(_project_row(conn, project_id), _deps(),
                               connect=lambda: None, claimant=claimant)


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


def test_a_granted_renewal_leaves_the_signal_alone(conn):
    """A heartbeat that succeeds sets nothing: the execution still owns the Task."""
    project_id = make_project(conn)
    task_id = make_queued(conn, project_id, "renewed")
    conn.commit()

    claim = queue.claim(conn, project_id, "w1", 300, 10)
    loop = _loop(conn, project_id, "w1")
    signal = _lost_lease(loop.deps)

    assert loop._renew(conn, claim) is True
    assert signal.lost(task_id, claim.epoch) is False

    row = queue.task(conn, task_id)
    assert row["claimed_by"] == "w1" and row["claim_epoch"] == claim.epoch


def test_a_refused_renewal_signals_only_that_execution(conn):
    """The signal is per execution — (task, epoch) — never a global switch.

    Another claim takes one Task while a second Task of the same project stays
    this claimant's: the first execution's renewal is refused and its own signal
    is set, and the second execution's renewal still succeeds with its signal
    untouched.
    """
    project_id = make_project(conn)
    losing = make_queued(conn, project_id, "losing")
    healthy = make_queued(conn, project_id, "healthy")
    conn.commit()

    loop = _loop(conn, project_id, "w1")
    signal = _lost_lease(loop.deps)

    first = queue.claim(conn, project_id, "w1", 300, 10)
    second = queue.claim(conn, project_id, "w1", 300, 10)
    assert (first.task["id"], second.task["id"]) == (losing, healthy)

    # A renewal this execution still owns extends the lease and signals nothing.
    assert loop._renew(conn, second) is True
    assert signal.lost(healthy, second.epoch) is False

    # Another execution takes the first Task: this one's renewal is refused.
    expire_lease(conn, losing)
    assert queue.reap_expired(conn, max_reclaims=3) == [(losing, "queued")]
    taken = queue.claim(conn, project_id, "w2", 300, 10)
    assert (taken.task["id"], taken.epoch) == (losing, first.epoch + 1)

    assert loop._renew(conn, first) is False
    assert signal.lost(losing, first.epoch) is True

    # …and the other execution is untouched: its lease is intact and its own
    # signal was never set.
    assert signal.lost(healthy, second.epoch) is False
    assert signal.lost(healthy, first.epoch) is False
    assert loop._renew(conn, second) is True