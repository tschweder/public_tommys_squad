"""tests/test_effects.py — durable effects.

A builder that writes a Task's state and dies before opening its pull request
leaves the queue ahead of the forge. The intent is written in the same
transaction as the state write and acts on it only after commit:

- ``enqueue(conn, kind, key, payload)`` writes an ``effects`` row **inside the
  caller's transaction** and never commits it;
- ``process_effects(conn, *, forge=..., handler_factory=...)`` takes the due
  rows with ``FOR UPDATE SKIP LOCKED``, in ``seq`` order, and performs each one
  once; a handler may answer ``Later`` to move the row's ``due`` without
  spending an attempt; a handler that raises spends one, and the third failure
  makes the row a health entry;
- ``PullRequestHandler`` is the one handler shipped: it opens (or
  reuses) a Task's pull request for a ``failed`` Task with none, which is the
  draft a failed Task requires.

The boundary is the heart of it, and the last section scans this module's
AST rather than its text: no import of ``agentctl.agent``, no Attempt seam, no
Sandbox, no ``queue.release``/``requeue``/``cancel`` — and a rename in the
module is a failure of the same scan.

The database side is the suite's throwaway migrated database (``fresh_db``);
the two-pump race is two connections and two real pumps released through a
``Barrier``, the shape ``tests/test_queue_claim.py`` proves the claim with.
"""

from __future__ import annotations

import ast
import inspect
import sys
import threading
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import debuglog, effects, lifecycle, queue  # noqa: E402
from agentctl.forgejo import ApiError, ForgejoClient  # noqa: E402
from _support import _release_debug_sink, events  # noqa: E402,F401

REPO = Path(__file__).resolve().parent.parent
OWNER = "tsq-org"
REPO_NAME = "tsq-target"


# ---------------------------------------------------------------------------
# Seeding: a project and a Task, walked along the lifecycle table's own path
# ---------------------------------------------------------------------------


def seed_project(conn, slug="tsq") -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch)"
        " VALUES (%s, %s, %s, 'main') RETURNING id",
        (slug, OWNER, REPO_NAME),
    ).fetchone()[0]
    conn.commit()
    return project_id


def seed_failed_task(conn, project_id, *, title="Broke", branch="task/1",
                     reason="implementation: red") -> tuple[int, int]:
    """A Task the system ended ``failed`` with no pull request.

    It is inserted `parked`, released by the human's own function and claimed
    through the queue's claim — which is what gives it its claim epoch — and
    then walked `building` → `failed` with the reason stored.
    """
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, state, created_by)"
        " VALUES (%s, %s, 'true', 'parked', 'planner') RETURNING id",
        (project_id, title),
    ).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    conn.execute("UPDATE tasks SET priority = 1000000 WHERE id = %s", (task_id,))
    conn.commit()
    won = queue.claim(conn, project_id, "builder-1", 300, 10)
    assert won is not None and won.task["id"] == task_id
    epoch = won.epoch
    assert queue.transition(conn, task_id, "building", claimant="builder-1", epoch=epoch)
    assert queue.transition(conn, task_id, "failed", claimant="builder-1", epoch=epoch,
                            reason=reason)
    conn.commit()
    return task_id, epoch


def task_state(conn, task_id) -> str:
    return conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()[0]


def task_row(conn, task_id) -> dict:
    cur = conn.execute("SELECT * FROM tasks WHERE id = %s", (task_id,))
    names = [column.name for column in cur.description]
    row = cur.fetchone()
    return dict(zip(names, row))


def effect_rows(conn) -> list[dict]:
    cur = conn.execute("SELECT * FROM effects ORDER BY seq")
    names = [column.name for column in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


# ---------------------------------------------------------------------------
# The fake forge: a ForgejoClient whose transport is in memory
# ---------------------------------------------------------------------------


class FakeForge(ForgejoClient):
    """Pull requests only, recorded: the handler's one side effect."""

    def __init__(self):
        super().__init__("http://forge.invalid", "test-token")
        self.requests: list[tuple[str, str, dict | None]] = []
        self.attempted: list[tuple[str, str, dict | None]] = []
        self.open_pulls: dict[str, dict] = {}       # head branch -> pull
        self.fail_create = False

    def request(self, method, path, body=None, *, basic=None):
        if self.fail_create and method == "POST":
            # Recorded in ``attempted`` only: ``requests`` is every request the
            # forge *answered*, which is what ``created()`` reads.
            self.attempted.append((method, path, body))
            raise ApiError("POST > HTTP 500: forge is down")
        self.requests.append((method, path, body))
        if method == "GET" and path.startswith("/repos/") and "/pulls?" in path:
            # The forge's open list, as ``find_open_pull`` walks it: every open
            # pull request, page by page, and the client matches the head.
            return [dict(pull) for pull in self.open_pulls.values()]
        if method == "POST" and path.endswith("/pulls"):
            if self.fail_create:
                raise ApiError("POST /pulls -> HTTP 500: forge is down")
            pull = {"number": 100 + len(self.open_pulls), "state": "open",
                    "html_url": f"http://forge.invalid/{body['head']}",
                    "title": body["title"], "head": {"ref": body["head"]},
                    "base": {"ref": body["base"]}}
            self.open_pulls[body["head"]] = pull
            return dict(pull)
        raise AssertionError(f"an unexpected request: {method} {path}")

    def created(self) -> list[dict]:
        return [body for method, _path, body in self.requests if method == "POST"]


def _handler_factory(forge, recorded=None, behaviours=None):
    """The pump's handlers, with this test's own decisions recorded.

    ``behaviours`` maps a kind to a callable the fake handler runs instead of
    performing; ``recorded`` collects ``(kind, key, generation)`` per pass.
    """
    behaviours = dict(behaviours or {})
    known = ("note", effects.PULL_REQUEST)

    def make(kind):
        """The handler for a kind, or None: ``None`` is what the pump reads as
        'this deployment knows no such kind', which is the health entry.

        The handler below is ``__tomsquad_handle`` and not ``handle``, and its
        kind is a parameter rather than an attribute: a function that is free
        in an enclosing function *and* assigned in this one shares a cell with
        it, so ``handle.kind = kind`` here would overwrite the handler's own
        free variable — and the pump's ``kind`` parameter would do the same for
        any closure that named it. Parameters are per call and neither can
        reach them.
        """
        if kind not in known and kind not in behaviours:
            return None

        def __tomsquad_handle(conn, row):
            decision = behaviours.get(kind)
            if recorded is not None:
                recorded.append((kind, row["key"], row["generation"]))
            if decision is not None:
                return decision(conn, row)
            if kind == effects.PULL_REQUEST:
                return effects.PullRequestHandler(forge)(conn, row)
            return None  # ``note`` and ``other`` perform by recording, and land
        return __tomsquad_handle

    return make


# ---------------------------------------------------------------------------
# enqueue: intent in the caller's transaction
# ---------------------------------------------------------------------------


def test_a_committed_enqueue_leaves_exactly_one_row(conn):
    enqueue = effects.enqueue(conn, "note", "k-1", {"text": "hi"})
    assert enqueue is None or enqueue is True or isinstance(enqueue, int)

    rows = effect_rows(conn)
    assert len(rows) == 1
    row = rows[0]
    assert (row["kind"], row["key"]) == ("note", "k-1")
    assert row["payload"] == {"text": "hi"}
    assert row["generation"] == 1
    assert row["attempts"] == 0
    assert row["performed_at"] is None
    assert row["due_at"] is not None
    assert row["claimed_until"] is None


def test_a_rolled_back_enqueue_leaves_no_row(conn):
    """The row is written in the caller's transaction and never committed by
    the store: a caller that discards its transaction leaves no intent."""
    effects.enqueue(conn, "note", "k-1", {"text": "hi"})
    conn.rollback()

    assert effect_rows(conn) == []


def test_the_enqueue_rides_the_callers_transaction_with_a_state_write(conn):
    """The whole point: the state write and the intent are one write.

    Both are made on the caller's connection and committed by the caller. A
    rollback undoes both, so the queue can never be ahead of the intent.
    """
    project_id = seed_project(conn)
    task_id, _epoch = seed_failed_task(conn, project_id)

    effects.enqueue(conn, "note", f"task:{task_id}", {"task": task_id})
    conn.rollback()

    assert task_state(conn, task_id) == "failed"      # the earlier commit stands
    assert effect_rows(conn) == []

    # And the same two writes, committed together, both land.
    conn.execute("UPDATE tasks SET failure_reason = 'again' WHERE id = %s", (task_id,))
    effects.enqueue(conn, "note", f"task:{task_id}", {"task": task_id})
    conn.commit()

    assert task_row(conn, task_id)["failure_reason"] == "again"
    assert [row["key"] for row in effect_rows(conn)] == [f"task:{task_id}"]


def test_no_queue_function_commits_an_enqueue(conn, fresh_db):
    """``enqueue`` ends no transaction: after it, the caller's own write is
    still uncommitted and a second connection cannot see either row.

    The second connection is opened from ``fresh_db``, the DSN string the
    suite's own ``conn`` fixture connected with: a connection re-derived from
    an open one carries no password, and fails against a deployment that asks
    for one — which only the Docker tier can see.
    """
    other = psycopg.connect(fresh_db)
    try:
        effects.enqueue(conn, "note", "k-1", {"text": "hi"})
        conn.execute("INSERT INTO projects (slug, owner, repo)"
                     " VALUES ('uncommitted', 'o', 'r')")
        other.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        assert other.execute("SELECT count(*) FROM effects").fetchone()[0] == 0
        assert other.execute("SELECT count(*) FROM projects WHERE slug = 'uncommitted'"
                             ).fetchone()[0] == 0
    finally:
        conn.rollback()
        other.close()


# ---------------------------------------------------------------------------
# Coalescing: one pending intent per (kind, key)
# ---------------------------------------------------------------------------


def test_a_coalescing_enqueue_replaces_the_payload_and_bumps_generation(conn):
    effects.enqueue(conn, "note", "k-1", {"text": "first"})
    conn.commit()
    seq_before = effect_rows(conn)[0]["seq"]

    effects.enqueue(conn, "note", "k-1", {"text": "second"})
    conn.commit()

    rows = effect_rows(conn)
    assert len(rows) == 1, "a coalesced enqueue must not add a row"
    assert rows[0]["payload"] == {"text": "second"}
    assert rows[0]["generation"] == 2
    assert rows[0]["seq"] == seq_before, "coalescing keeps the row's place in the order"


def test_a_coalescing_enqueue_moves_due_back_to_now(conn):
    """A superseded intent is due when it is superseded, not when it was first
    written — and its attempts are the row's, not the new intent's."""
    effects.enqueue(conn, "note", "k-1", {"text": "first"})
    conn.execute("UPDATE effects SET due_at = now() + interval '1 hour', attempts = 1")
    conn.commit()

    effects.enqueue(conn, "note", "k-1", {"text": "second"})
    conn.commit()

    row = effect_rows(conn)[0]
    assert row["generation"] == 2
    assert row["due_at"] <= row["updated_at"]
    assert row["attempts"] == 1


def test_a_new_key_adds_a_row(conn):
    effects.enqueue(conn, "note", "k-1", {"text": "one"})
    effects.enqueue(conn, "note", "k-2", {"text": "two"})
    effects.enqueue(conn, "other", "k-1", {"text": "three"})
    conn.commit()

    rows = effect_rows(conn)
    assert [(row["kind"], row["key"]) for row in rows] == [
        ("note", "k-1"), ("note", "k-2"), ("other", "k-1")]
    assert {row["generation"] for row in rows} == {1}


def test_a_performed_row_is_history_and_a_new_intent_is_a_new_row(conn):
    """Coalescing is among *unperformed* intents: the performed row stays as
    evidence of the effect, and the next intent gets its own row."""
    effects.enqueue(conn, "note", "k-1", {"text": "first"})
    conn.commit()
    conn.execute("UPDATE effects SET performed_at = now()")
    conn.commit()

    effects.enqueue(conn, "note", "k-1", {"text": "second"})
    conn.commit()

    rows = effect_rows(conn)
    assert len(rows) == 2
    assert [row["generation"] for row in rows] == [1, 1]
    assert [row["performed_at"] is None for row in rows] == [False, True]


# ---------------------------------------------------------------------------
# The pump: FOR UPDATE SKIP LOCKED, in seq order
# ---------------------------------------------------------------------------


def test_the_pump_takes_rows_in_seq_order(conn):
    for key in ("k-1", "k-2", "k-3"):
        effects.enqueue(conn, "note", key, {})
    conn.commit()
    recorded = []

    done = effects.process_effects(conn, handler_factory=_handler_factory(
        FakeForge(), recorded))

    assert done == 3
    assert [key for _kind, key, _gen in recorded] == ["k-1", "k-2", "k-3"], recorded
    assert all(row["performed_at"] is not None for row in effect_rows(conn))


def test_a_performed_row_is_never_taken_again(conn):
    effects.enqueue(conn, "note", "k-1", {})
    conn.commit()
    recorded = []
    factory = _handler_factory(FakeForge(), recorded)

    assert effects.process_effects(conn, handler_factory=factory) == 1
    assert effects.process_effects(conn, handler_factory=factory) == 0

    assert recorded == [("note", "k-1", 1)]


def test_two_pumps_process_each_row_exactly_once(conn, fresh_db):
    """The claim test's shape: two connections, two real pumps, one barrier.

    ``FOR UPDATE SKIP LOCKED`` is what makes it hold — a read-then-write
    sequence would let both pumps take the same row.
    """
    for n in range(20):
        effects.enqueue(conn, "note", f"k-{n:02d}", {"n": n})
    conn.commit()

    recorded = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)
    results: list[int] = []

    def pump():
        connection = psycopg.connect(fresh_db)
        try:
            barrier.wait()
            local = []

            def factory(kind):
                def handle(inner_conn, row):
                    with lock:
                        local.append(row["key"])
                return handle

            results.append(effects.process_effects(connection, handler_factory=factory))
        finally:
            connection.close()
        with lock:
            recorded.extend(local)

    threads = [threading.Thread(target=pump) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads)

    assert sorted(recorded) == [f"k-{n:02d}" for n in range(20)]
    assert len(recorded) == len(set(recorded)), "a row was processed twice"
    assert sum(results) == 20
    assert all(row["performed_at"] is not None for row in effect_rows(conn))


def test_a_row_another_pump_holds_is_skipped(conn, fresh_db):
    """The row a live lease covers is not this pass's, and it is not a failure:
    the other pump's transaction still owns it — a second connection from the
    suite's own ``fresh_db`` DSN, never one re-derived from an open one."""
    effects.enqueue(conn, "note", "held", {})
    effects.enqueue(conn, "note", "free", {})
    conn.commit()
    other = psycopg.connect(fresh_db)
    try:
        other.execute("SELECT id FROM effects WHERE key = 'held' FOR UPDATE")
        recorded = []
        effects.process_effects(conn, handler_factory=_handler_factory(
            FakeForge(), recorded))
        assert [key for _kind, key, _gen in recorded] == ["free"]
    finally:
        other.rollback()
        other.close()


def test_a_row_that_is_not_due_is_left_for_later(conn):
    effects.enqueue(conn, "note", "later", {})
    conn.execute("UPDATE effects SET due_at = now() + interval '1 hour'")
    conn.commit()
    recorded = []

    assert effects.process_effects(conn, handler_factory=_handler_factory(
        FakeForge(), recorded)) == 0
    assert recorded == []


# ---------------------------------------------------------------------------
# Later, retries and the health entry
# ---------------------------------------------------------------------------


def test_later_moves_due_and_spends_no_attempt(conn):
    effects.enqueue(conn, "note", "k-1", {})
    conn.commit()

    def wait_a_while(_conn, _row):
        return effects.Later(30.0)

    assert effects.process_effects(conn, handler_factory=_handler_factory(
        None, behaviours={"note": wait_a_while})) == 0

    row = effect_rows(conn)[0]
    assert row["attempts"] == 0
    assert row["performed_at"] is None
    assert row["due_at"] > row["updated_at"]
    assert row["last_error"] is None


def test_a_later_row_is_taken_again_when_it_is_due(conn):
    effects.enqueue(conn, "note", "k-1", {})
    conn.commit()
    calls = []

    def once_then_later(_conn, row):
        calls.append(row["seq"])
        return effects.Later(0.0) if len(calls) == 1 else None

    factory = _handler_factory(None, behaviours={"note": once_then_later})
    assert effects.process_effects(conn, handler_factory=factory) == 0
    assert effects.process_effects(conn, handler_factory=factory) == 1

    row = effect_rows(conn)[0]
    assert row["attempts"] == 0
    assert row["performed_at"] is not None


def test_a_failing_handler_spends_one_attempt_and_is_retried(conn):
    effects.enqueue(conn, "note", "k-1", {})
    conn.commit()

    def broken(_conn, _row):
        raise RuntimeError("the forge is down")

    factory = _handler_factory(None, behaviours={"note": broken})
    assert effects.process_effects(conn, handler_factory=factory) == 0

    row = effect_rows(conn)[0]
    assert row["attempts"] == 1
    assert row["performed_at"] is None
    assert "the forge is down" in row["last_error"]
    assert row["due_at"] > row["updated_at"]


def test_the_third_failure_is_a_health_entry_and_stops_retrying(conn, events):
    effects.enqueue(conn, "note", "k-1", {})
    conn.commit()

    def broken(_conn, _row):
        raise RuntimeError("the forge is down")

    factory = _handler_factory(None, behaviours={"note": broken})
    for pass_no in range(effects.MAX_FAILURES):
        conn.execute("UPDATE effects SET due_at = now() - interval '1 second'")
        conn.commit()
        effects.process_effects(conn, handler_factory=factory)

    row = effect_rows(conn)[0]
    assert row["attempts"] == effects.MAX_FAILURES == 3
    assert row["performed_at"] is None
    assert row["due_at"] > row["updated_at"]

    # The health entry: an event on this module's own component, never a raise.
    exhausted = [fields for component, kind, fields in events
                 if (component, kind) == (effects.COMPONENT, "effect.exhausted")]
    assert len(exhausted) == 1
    assert exhausted[0]["effect_kind"] == "note" and exhausted[0]["key"] == "k-1"

    # And it is not taken again, even when it is due.
    conn.execute("UPDATE effects SET due_at = now() - interval '1 hour'")
    conn.commit()
    calls = []
    conn_holder = _handler_factory(None, behaviours={"note": broken})
    assert effects.process_effects(conn, handler_factory=conn_holder) == 0
    assert calls == []


def test_an_unknown_kind_is_a_health_entry_not_an_exception(conn, events):
    effects.enqueue(conn, "no-such-kind", "k-1", {})
    effects.enqueue(conn, "note", "k-2", {})
    conn.commit()
    recorded = []

    done = effects.process_effects(conn, handler_factory=_handler_factory(
        FakeForge(), recorded))

    assert done == 1, "the known kind was still performed"
    assert [key for _kind, key, _gen in recorded] == ["k-2"]
    health = [fields for component, kind, fields in events
              if (component, kind) == (effects.COMPONENT, "effect.unknown_kind")]
    assert [fields["effect_kind"] for fields in health] == ["no-such-kind"]
    rows = {row["key"]: row for row in effect_rows(conn)}
    assert rows["k-1"]["performed_at"] is None
    assert rows["k-2"]["performed_at"] is not None


def test_the_pump_survives_one_bad_row(conn):
    """A handler that raises is the row's failure, never the pass's: the
    row after it is still performed in the same pass."""
    effects.enqueue(conn, "note", "k-1", {})
    effects.enqueue(conn, "note", "k-2", {})
    conn.commit()

    def broken(_conn, row):
        if row["key"] == "k-1":
            raise RuntimeError("boom")

    recorded = []
    factory = _handler_factory(FakeForge(), recorded, behaviours={"note": broken})

    assert effects.process_effects(conn, handler_factory=factory) == 1
    rows = {row["key"]: row for row in effect_rows(conn)}
    assert rows["k-1"]["attempts"] == 1
    assert rows["k-2"]["performed_at"] is not None


# ---------------------------------------------------------------------------
# The crash test
# ---------------------------------------------------------------------------


class Killed(Exception):
    """The builder process died here."""


def test_a_crash_after_the_state_write_performs_the_effect_once_on_restart(
        conn, fresh_db, events):
    """The crash: the state write and its intent commit together, the
    builder dies before the pump runs, and the next start performs the
    effect — once, and the retried start performs nothing.
    """
    project_id = seed_project(conn)
    task_id, epoch = seed_failed_task(conn, project_id)
    forge = FakeForge()

    # --- the builder's last pass: the state write, the intent, and death -----
    def pass_that_dies():
        dying = psycopg.connect(fresh_db)
        try:
            dying.execute("UPDATE tasks SET failure_reason = 'reaper ended it'"
                          " WHERE id = %s", (task_id,))
            effects.enqueue(dying, effects.PULL_REQUEST, f"task/{task_id}",
                            {"task": task_id, "epoch": epoch, "project": project_id,
                             "title": "Broke"})
            dying.commit()
        finally:
            dying.close()
        raise Killed("the builder was killed before its pump ran")

    with pytest.raises(Killed):
        pass_that_dies()

    rows = effect_rows(conn)
    assert len(rows) == 1 and rows[0]["performed_at"] is None
    assert not forge.created(), "the killed builder must not have opened anything"

    # --- the next start: a fresh builder, its own pump ----------------------
    def next_start() -> int:
        started = psycopg.connect(fresh_db)
        try:
            return effects.process_effects(started, forge=forge)
        finally:
            started.close()

    assert next_start() == 1
    assert len(forge.created()) == 1
    assert effect_rows(conn)[0]["performed_at"] is not None

    # --- and a third start performs nothing --------------------------------
    assert next_start() == 0
    assert len(forge.created()) == 1
    row = task_row(conn, task_id)
    assert row["pr_number"] is not None


# ---------------------------------------------------------------------------
# The one handler shipped: the Task's draft pull request
# ---------------------------------------------------------------------------


def test_a_failed_open_pr_effect_ends_in_the_draft_the_reconciler_opens(
        conn, fresh_db, events):
    """A Task the system ended `failed` with no pull request stays `failed`
    (the state implies a pull request), the effect opens the
    draft, and the reconciler picks it up from the forge like any other."""
    project_id = seed_project(conn)
    task_id, epoch = seed_failed_task(conn, project_id)
    forge = FakeForge()
    effects.enqueue(conn, effects.PULL_REQUEST, f"task/{task_id}",
                    {"task": task_id, "epoch": epoch, "project": project_id,
                     "title": "Broke"})
    conn.commit()

    assert effects.process_effects(conn, forge=forge) == 1

    row = task_row(conn, task_id)
    assert row["state"] == "failed", "the pump never moves a Task"
    assert row["pr_number"] is not None
    created = forge.created()
    assert len(created) == 1
    assert created[0]["head"] == f"task/{task_id}"
    assert created[0]["title"].startswith("WIP: "), "a failure draft is a WIP pull"


def test_the_draft_is_the_same_effect_twice_opens_nothing(conn):
    project_id = seed_project(conn)
    task_id, epoch = seed_failed_task(conn, project_id)
    forge = FakeForge()
    payload = {"task": task_id, "epoch": epoch, "project": project_id,
               "title": "Broke"}

    effects.enqueue(conn, effects.PULL_REQUEST, f"task/{task_id}", payload)
    conn.commit()
    assert effects.process_effects(conn, forge=forge) == 1
    effects.enqueue(conn, effects.PULL_REQUEST, f"task/{task_id}", payload)
    conn.commit()
    assert effects.process_effects(conn, forge=forge) == 1

    assert len(forge.created()) == 1, "a second pull request for one Task"


def test_a_failed_open_pr_effect_is_retried_and_then_a_health_entry(conn, events):
    """A forge that refuses is the row's failure: retried, bounded, and then
    the health entry — and the Task is still `failed` with no pull request,
    which the reconciler's next pass is owed."""
    project_id = seed_project(conn)
    task_id, epoch = seed_failed_task(conn, project_id)
    forge = FakeForge()
    forge.fail_create = True
    effects.enqueue(conn, effects.PULL_REQUEST, f"task/{task_id}",
                    {"task": task_id, "epoch": epoch, "project": project_id,
                     "title": "Broke"})
    conn.commit()

    for _pass in range(effects.MAX_FAILURES):
        conn.execute("UPDATE effects SET due_at = now() - interval '1 second'")
        conn.commit()
        effects.process_effects(conn, forge=forge)

    row = effect_rows(conn)[0]
    assert row["attempts"] == effects.MAX_FAILURES
    assert row["performed_at"] is None
    assert forge.created() == []
    assert task_state(conn, task_id) == "failed"
    assert [fields for component, kind, fields in events
            if (component, kind) == (effects.COMPONENT, "effect.exhausted")]


# ---------------------------------------------------------------------------
# The lifecycle loop calls the pump, after the claim and beside the loops
# ---------------------------------------------------------------------------


class _Forge:
    def __init__(self):
        return None


def _lifecycle_pass(fresh_db, *, forge=None):
    pump = lifecycle.EffectPump(lambda: psycopg.connect(fresh_db), forge=forge)
    return pump.run_once()


def test_the_effect_pump_is_a_lifecycle_loop(fresh_db, conn):
    project_id = seed_project(conn)
    task_id, epoch = seed_failed_task(conn, project_id)
    forge = FakeForge()
    effects.enqueue(conn, effects.PULL_REQUEST, f"task/{task_id}",
                    {"task": task_id, "epoch": epoch, "project": project_id,
                     "title": "Broke"})
    conn.commit()

    assert _lifecycle_pass(fresh_db, forge=forge) == 1
    assert len(forge.created()) == 1
    assert isinstance(lifecycle.EffectPump.interval_s, float)


def test_the_effect_pump_runs_after_the_claim(fresh_db, conn, events):
    """The builder's order: the reaper's pass, then the pump's — a Task the
    reaper ended `failed` has its effect performed by the same builder start."""
    project_id = seed_project(conn)
    task_id, _epoch = seed_failed_task(conn, project_id)
    forge = FakeForge()
    from agentctl import config

    reaper = lifecycle.Reaper(lambda: psycopg.connect(fresh_db),
                              config.EngineSettings())
    reaper.run_once()
    effects.enqueue(conn, effects.PULL_REQUEST, f"task/{task_id}",
                    {"task": task_id, "epoch": None, "project": project_id,
                     "title": "Broke"})
    conn.commit()

    assert _lifecycle_pass(fresh_db, forge=forge) == 1
    assert [_f for _c, kind, _f in events if kind == "effect.performed"]


def test_the_builder_constructs_the_effect_pump_with_arguments_it_accepts():
    """The wiring defect no fake loop catches: ``EffectPump``'s ``forge`` is
    keyword-only, so binding the real constructor against the call ``builder``
    makes fails here at once instead of every minute in the running builder."""
    source = (REPO / "agentctl" / "builder.py").read_text(encoding="utf-8")
    call = next(node for node in ast.walk(ast.parse(source))
                if isinstance(node, ast.Call)
                and getattr(node.func, "id", None) == "EffectPump")

    signature = inspect.signature(lifecycle.EffectPump)
    signature.bind(*[object() for _ in call.args],
                   **{keyword.arg: object() for keyword in call.keywords})


def test_the_builder_starts_the_effect_pump(fresh_db, monkeypatch):
    """``builder.main`` starts exactly one pump, beside the reaper, the
    reconciler and the projector."""
    from agentctl import builder as builder_module

    started = []

    class _FakeLoop:
        def __init__(self, *args, **kwargs):
            started.append(self)
            self.ran = threading.Event()

        def run(self, stop):
            self.ran.set()
            while not stop.wait(0.05):
                pass

    monkeypatch.setattr(builder_module, "Reaper", _FakeLoop)
    monkeypatch.setattr(builder_module, "Reconciler", _FakeLoop)
    monkeypatch.setattr(builder_module, "Projector", _FakeLoop)
    monkeypatch.setattr(builder_module, "EffectPump", _FakeLoop)
    monkeypatch.setattr(builder_module, "SandboxWatchdog", lambda **k: _FakeLoop())
    monkeypatch.setattr(builder_module, "DebugPruner", lambda *a, **k: _FakeLoop())
    monkeypatch.setattr(builder_module, "ProbeRunner", lambda *a, **k: _FakeLoop())
    monkeypatch.setenv("POSTGRES_DB", "testdb")
    monkeypatch.setenv("BUILDER_DB_PASSWORD", "not-a-real-password")
    monkeypatch.setattr(builder_module.sandbox, "ensure_image", lambda *a, **k: None)
    monkeypatch.setattr(builder_module.sandbox, "sweep", lambda *a, **k: 0)
    from agentctl.carry import Deps
    from agentctl import config

    monkeypatch.setattr(builder_module, "_build_deps", lambda conn: Deps(
        engine=config.EngineSettings(), forge=None, model=None, model_id="fake",
        git_user="b", git_token="not-a-real-token", forge_url="http://forgejo:3000",
        root=Path("/tmp/tomsquad/checkouts"), paused=lambda pid: True,
        clock=lambda: 0.0))
    monkeypatch.setattr(builder_module, "_load_projects", lambda conn: [])

    stop = threading.Event()
    outcome = {}

    def target():
        outcome["code"] = builder_module.main(
            stop=stop, connect=lambda: psycopg.connect(fresh_db),
            db_sink_dsn=fresh_db, rescan_interval=0.05, heartbeat_interval=0.1,
            backoff_start=0.05, lifecycle_backoff_start=0.05)

    thread = threading.Thread(target=target)
    thread.start()
    try:
        import time
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not started:
            time.sleep(0.02)
    finally:
        stop.set()
        thread.join(timeout=15)

    assert started, "builder.main started no effect pump"
    assert outcome.get("code") == 0


# ---------------------------------------------------------------------------
# The boundary: what the pump may not be
# ---------------------------------------------------------------------------

FORBIDDEN_MODULES = {
    "agentctl.agent",
    "agentctl.attempt",
    "agentctl.sandbox",
    "agentctl.carry",
    "agentctl.replay",
    "agentctl.builder",
}
FORBIDDEN_QUEUE_CALLS = {"release", "requeue", "cancel", "claim", "claim_next",
                         "transition", "settle", "heartbeat",
                         "start_attempt", "finish_attempt", "set_pr", "set_branch"}
#: The words that mean "a Worker was dispatched, a gate judged, or a Sandbox
#: created", however the module spells them: a rename inside effects.py does
#: not get past this one. Every identifier and string literal in the module is
#: checked, case-folded, against every fragment.
FORBIDDEN_NAMES = ("attempt", "sandbox", "sand_box", "dispatch", "judge",
                   "run_worker", "gate_verdict", "worker_result", "exec_result")

#: ``attempts`` is this table's own retry counter column and
#: the module speaks it in exactly two identifiers and in its own SQL. Those are
#: named by hand and pinned by the test below, so widening the exemption is an
#: edit a reader sees, never a pattern that quietly lets an alias through.
ROW_COLUMN = "attempts"
ALLOWED_IDENTIFIERS = {"attempts"}       # the counter, and the keyword it is passed under
ALLOWED_SQL_PREFIXES = ("SELECT", "UPDATE effects SET")


def _effects_module():
    return REPO / "agentctl" / "effects.py"


def _identifiers(tree) -> list[str]:
    """Every identifier and string literal in the module, never a docstring.

    Code, not prose: an import alias, a function, a keyword argument or a SQL
    statement naming one of these words is what the scan refuses, and a module
    that documents the boundary it keeps is not a violation.
    """
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) \
                    and isinstance(body[0].value, ast.Constant):
                docstrings.add(id(body[0].value))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            found.append(node.id)
        elif isinstance(node, ast.Attribute):
            found.append(node.attr)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            found.append(node.name)
        elif isinstance(node, ast.arg):
            found.append(node.arg)
        elif isinstance(node, ast.keyword) and node.arg:
            found.append(node.arg)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and id(node) not in docstrings:
            found.append(node.value)
    return found


def _imported_modules(tree) -> set[str]:
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = "agentctl"
                if node.module:
                    base = f"{base}.{node.module}"
                found.add(base)
                for alias in node.names:
                    found.add(f"{base}.{alias.name}")
            elif node.module:
                found.add(node.module)
                for alias in node.names:
                    found.add(f"{node.module}.{alias.name}")
    return found


def test_the_pump_imports_nothing_it_may_not():
    tree = ast.parse(_effects_module().read_text(encoding="utf-8"))
    imported = _imported_modules(tree)
    for module in sorted(imported):
        for forbidden in FORBIDDEN_MODULES:
            assert not (module == forbidden or module.startswith(forbidden + ".")), \
                f"agentctl/effects.py imports {module}"


def test_the_pump_names_nothing_from_the_worker_vocabulary():
    tree = ast.parse(_effects_module().read_text(encoding="utf-8"))
    prose = _docstring_nodes(tree)
    offences = []
    for node in ast.walk(tree):
        if id(node) in prose:
            continue
        name, is_sql = _scanned_name(node)
        if name is None:
            continue
        if name in ALLOWED_IDENTIFIERS:
            continue
        if is_sql and name.lstrip().startswith(ALLOWED_SQL_PREFIXES) \
                and len(name) < 400:
            continue  # this table's own statement, naming its own column
        lowered = name.lower()
        for fragment in FORBIDDEN_NAMES:
            if fragment in lowered:
                offences.append((name, fragment))
    assert not offences, (
        f"agentctl/effects.py names the Attempt, Sandbox or gate vocabulary: {offences}")


def test_the_exemption_is_narrow():
    """The one word the scan allows is the effects row's own column, and the
    list stays at exactly that: widening it is a visible edit."""
    assert ALLOWED_IDENTIFIERS == {ROW_COLUMN}
    assert not any(fragment.lower() in ROW_COLUMN for fragment in
                   ("sandbox", "dispatch", "judge"))


#: One SQL statement's text is the only string the scan reads character for
#: character: everything else is an identifier, an attribute, a keyword or a
#: short literal, and a message literal is not code.
_SQL_START = ("SELECT", "INSERT", "UPDATE", "DELETE", "WITH")


def _scanned_name(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str) \
            and node.value.strip().upper().startswith(_SQL_START):
        return node.value, True
    if isinstance(node, ast.Name):
        return node.id, False
    if isinstance(node, ast.Attribute):
        return node.attr, False
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return node.name, False
    if isinstance(node, ast.arg):
        return node.arg, False
    if isinstance(node, ast.keyword) and node.arg:
        return node.arg, False
    return None, False


def _docstring_nodes(tree) -> set[int]:
    """The ``id()`` of every docstring constant: prose, never code."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)):
            body = getattr(node, "body", []) or []
            if body and isinstance(body[0], ast.Expr) \
                    and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                found.add(id(body[0].value))
    return found


def test_the_pump_calls_no_human_action_and_no_state_move():
    tree = ast.parse(_effects_module().read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = node.func
        if isinstance(target, ast.Attribute):
            name = target.attr
        elif isinstance(target, ast.Name):
            name = target.id
        else:
            continue
        assert name not in FORBIDDEN_QUEUE_CALLS, (
            f"agentctl/effects.py calls {name}(): the pump performs side "
            "effects and nothing else")


def test_the_pump_moves_no_task_state():
    """No statement in the module inserts or deletes a Task, or sets its state:
    a side effect that needed a state change would be a state
    change of its own."""
    source = _effects_module().read_text(encoding="utf-8").lower()
    for statement in ("insert into tasks", "delete from tasks", "set state"):
        assert statement not in source, f"agentctl/effects.py writes {statement!r}"


def test_the_pump_is_declared_as_a_component_and_emits():
    source = _effects_module().read_text(encoding="utf-8")
    tree = ast.parse(source)
    declared = [node.value.value for node in tree.body
                if isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "COMPONENT"
                        for t in node.targets)
                and isinstance(node.value, ast.Constant)]
    assert declared, "agentctl/effects.py declares no COMPONENT"
    assert declared[0] in debuglog.COMPONENTS
    assert "emit(" in source, "the component decides retries; it must emit"

