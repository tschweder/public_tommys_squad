"""agentctl/lifecycle.py — the lifecycle loops.

The Task lifecycle has three transitions that no human and no carry performs,
and this module owns two of them:

- the **reaper** returns a Task whose lease expired to ``queued``, and fails it
  once it has been reclaimed more than ``MAX_RECLAIMS`` times, so a Task that
  kills its builder cannot loop forever;
- the **reconciler** reads a reviewing Task's pull request — the *only* Forgejo
  read that decides anything, because Forgejo is a pull request's system of
  record — and settles the Task ``done`` when the pull request was
  merged and ``cancelled`` when it was closed unmerged. A human merge through
  any route is therefore picked up with nobody telling the queue.

Neither loop reads an issue: issues are a write-only projection, and
the projection belongs to ``agentctl/projector.py``. Neither loop releases,
requeues or merges anything: those are the human's alone.
Both write through ``agentctl/queue.py``, which owns every statement, and both
emit their decisions so the loops are legible when they go wrong.

There is a third loop of the same shape, and deliberately not a fourth duty
for these two: the **effect pump** performs the durable intents a state write
committed with it, only after that commit (``agentctl/effects.py``).
It is a loop here because that is the shape the reaper and the
reconciler take — a fresh connection per pass, a crashed pass is a missed pass
— and it performs side effects and nothing else: it dispatches no Worker and
judges no gate, runs in no Sandbox, and is not Task state.

The supervisor starts exactly one of each — beside one projector and one loop
per project — as threads of the builder.
"""

from __future__ import annotations

import threading
import time

from . import debuglog, effects, queue
from .forgejo import ApiError

COMPONENT = "lifecycle"

REAPER_INTERVAL_S = 15.0       # one reap pass every 15 s
RECONCILER_INTERVAL_S = 30.0   # one reconcile pass every 30 s
EFFECT_PUMP_INTERVAL_S = 5.0   # one effect pass every 5 s
LOOP_BACKOFF_S = 5.0           # a pass that crashed waits this long

# The two states a reviewed pull request settles into.
DONE, CANCELLED = "done", "cancelled"

# A closed, unmerged pull request is the reason its Task is cancelled.
CLOSED_REASON = "pull request closed unmerged"


class Reaper:
    """Returns expired leases to the queue, and ends the poison pills.

    ``conn_factory`` yields a fresh connection per pass — the loop may outlive
    one — and ``engine`` is the Scheduler's ``EngineSettings``, whose
    ``max_reclaims`` is the ceiling a Task is allowed to prove itself past.
    """

    interval_s = REAPER_INTERVAL_S

    def __init__(self, conn_factory, engine):
        self.conn_factory = conn_factory
        self.engine = engine

    def run_once(self):
        """One pass: ``queue.reap_expired``, and the fact of it emitted.

        Returns the reaped ``(task, state)`` pairs, exactly as the store
        returned them.
        """
        started = time.monotonic()
        conn = self.conn_factory()
        try:
            reaped = queue.reap_expired(conn, self.engine.max_reclaims)
        finally:
            conn.close()
        debuglog.emit(COMPONENT, "reaper.pass", reaped=list(reaped),
                      duration_ms=int((time.monotonic() - started) * 1000))
        return reaped

    def run(self, stop: threading.Event) -> None:
        """One pass every ``interval_s`` until ``stop`` is set.

        A pass that raises is recorded and the loop carries on; it never ends
        the thread, and it never ends another loop.
        """
        while not stop.is_set():
            try:
                self.run_once()
            except Exception as error:
                debuglog.emit(COMPONENT, "loop.crashed", loop="reaper",
                              error=f"{type(error).__name__}: {error}")
            if stop.wait(self.interval_s):
                return


class Reconciler:
    """Settles reviewing Tasks from their pull requests' own state.

    ``conn_factory`` yields a fresh connection per pass; ``forge`` is the bot's
    ``ForgejoClient``, and the only method this module calls on it is
    ``get_pull`` — a pull request's own state, never an issue.
    """

    interval_s = RECONCILER_INTERVAL_S

    def __init__(self, conn_factory, forge):
        self.conn_factory = conn_factory
        self.forge = forge

    def run_once(self) -> int:
        """One pass over every reviewing Task that has a pull request number.

        Returns the number of Tasks settled. A pull request's own state decides:
        merged settles ``done``, closed and unmerged settles ``cancelled`` with
        its reason, open changes nothing. A Forgejo error on one Task emits
        ``reconciler.error`` and moves on, leaving that Task for the next pass.
        """
        conn = self.conn_factory()
        settled = 0
        try:
            for task in _tasks_to_read(conn):
                try:
                    pull = self.forge.get_pull(task["owner"], task["repo"],
                                               task["pr_number"])
                except ApiError as error:
                    debuglog.emit(COMPONENT, "reconciler.error", project=task["project_id"],
                                  task=task["id"], pr=task["pr_number"], error=str(error))
                    continue
                state = pull_state(pull)
                if state is None:
                    continue
                if queue.settle(conn, task["id"], state,
                                reason=CLOSED_REASON if state == CANCELLED else None):
                    settled += 1
                    debuglog.emit(COMPONENT, "reconciler.settled", project=task["project_id"],
                                  task=task["id"], state=state, pr=task["pr_number"])
        finally:
            conn.close()
        return settled

    def run(self, stop: threading.Event) -> None:
        """One pass every ``interval_s`` until ``stop`` is set.

        A pass that raises is recorded and the loop carries on, exactly as the
        reaper's does: a crashed pass is a missed pass, never a dead loop.
        """
        while not stop.is_set():
            try:
                self.run_once()
            except Exception as error:
                debuglog.emit(COMPONENT, "loop.crashed", loop="reconciler",
                              error=f"{type(error).__name__}: {error}")
            if stop.wait(self.interval_s):
                return


class EffectPump:
    """Performs the durable effects a committed state write recorded.

    ``conn_factory`` yields a fresh connection per pass, exactly as the reaper's
    and the reconciler's do; ``forge`` is the bot's ``ForgejoClient``, which the
    handlers use for a Task's draft pull request and for closing a cancelled
    Task's one. The pump
    itself decides nothing: ``agentctl/effects.py``'s ``process_effects`` takes
    the due rows with ``FOR UPDATE SKIP LOCKED`` and runs each kind's one
    handler, and every failure or deferral is that row's, never this loop's.
    """

    interval_s = EFFECT_PUMP_INTERVAL_S

    def __init__(self, conn_factory, *, forge=None):
        self.conn_factory = conn_factory
        self.forge = forge

    def run_once(self) -> int:
        """One pass: every due effect, oldest first. Returns how many landed."""
        started = time.monotonic()
        conn = self.conn_factory()
        try:
            # The one debt no state write could carry: the human's cancel runs
            # as a role that writes no intent, so the close its pull request is
            # owed is read from the queue here and performed below.
            owed = effects.owe_cancelled_pulls(conn)
            conn.commit()
            performed = effects.process_effects(conn, forge=self.forge)
        finally:
            conn.close()
        debuglog.emit(COMPONENT, "effects.pass", performed=performed, owed=owed,
                      duration_ms=int((time.monotonic() - started) * 1000))
        return performed

    def run(self, stop: threading.Event) -> None:
        """One pass every ``interval_s`` until ``stop`` is set.

        A pass that raises is recorded and the loop carries on: a crashed pass
        is a missed pass, never a dead loop — and the rows it did not reach are
        still due, so the next pass finds them.
        """
        while not stop.is_set():
            try:
                self.run_once()
            except Exception as error:
                debuglog.emit(COMPONENT, "loop.crashed", loop="effects",
                              error=f"{type(error).__name__}: {error}")
            if stop.wait(self.interval_s):
                return


def pull_state(pull: dict) -> str | None:
    """What a pull request's own state settles its Task to, or None for open.

    Only the pull request's fields decide: a merge is ``merged`` set, or a
    ``merged_at`` timestamp, whichever the forge reports; a close without one is
    unmerged. Anything else — open, draft, reopened — changes nothing.
    """
    merged = bool(pull.get("merged")) or pull.get("merged_at") is not None
    if merged:
        return DONE
    if str(pull.get("state", "")).lower() == "closed":
        return CANCELLED
    return None


def _tasks_to_read(conn) -> list[dict]:
    """Every reviewing Task with a pull request number, in Task order.

    A Task with no ``pr_number`` is not a pull request the reconciler may go
    looking for: the queue says what to read.
    """
    rows = conn.execute(
        "SELECT t.id, t.project_id, t.pr_number, p.owner, p.repo"
        " FROM tasks t JOIN projects p ON p.id = t.project_id"
        # `needs_rebase` has an open pull request too: the human may merge or
        # close it all the same, and the queue must hear of it.
        " WHERE t.state IN ('reviewing', 'needs_rebase') AND t.pr_number IS NOT NULL"
        " ORDER BY t.id"
    ).fetchall()
    conn.commit()
    return [{"id": row[0], "project_id": row[1], "pr_number": row[2],
             "owner": row[3], "repo": row[4]} for row in rows]
