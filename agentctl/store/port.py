"""agentctl/store/port.py — the persistence port the Scheduler is written against.

The queue's SQL lives in ``agentctl/queue.py`` and stays there: this module moves
nothing, and ``PostgresRepository`` is a thin wrapper that calls the existing
functions and returns what they return (one implementation, not a second
engine). It covers **the methods the Scheduler needs** and nothing beside them:
the human's moves — release, requeue and cancel — are the panel's and the
CLI's, are reached only from there (``tests/test_release.py`` pins the callers),
and are deliberately absent from this port. A port that wrapped them would make
every test that swaps in the double a caller of a human action.

What the port adds is a *named seam* a test can swap: ``Repository`` is the set of
operations the Scheduler needs, ``Port`` says which of them a double may answer
with no database at all, ``Transaction`` is what ``transaction()`` yields, and the
three things the two stores are allowed to differ on are written down here, once,
so a test can assert them by name rather than by comparing two stores blindly:

- **Ordering** is ``ORDER_KEY``: ``priority DESC, id``. A read that returns
  several rows returns them in that order, whatever order they were written in.
- **After-commit visibility — and its real limit.** A write through the port is
  committed by the port method that made it, because every function of the
  queue "commits before it returns" and its wrapper keeps that: the queue
  makes a write atomic per call, not per block. So a write made
  through ``transaction()`` is committed at once, the caller's ``rollback()``
  undoes nothing of it, and the block's commit/rollback governs only statements
  the caller makes directly on the connection. Both stores answer this the same
  way — the double applies a port write immediately, even inside a block —
  because it is the real contract and not a property either store has. A caller
  that needs several writes in one transaction does not get it from this port.
- **Stable identity.** A row's id is the database's sequence (the double's own
  counter, which stands in for it), and re-reading an entity returns the same
  id every time. Ids are never reused within a store's life.

A row leaves either store as an ``Attrs`` — a mapping whose columns are also its
attributes — so both stores hand back one shape and ``claim.epoch`` and
``claim["claim_epoch"]`` name the same column.

The double is ``tests/_memory_store.py`` and is imported by tests only. A
production module that reaches it fails the build
(``scripts/check_no_memory_store.py``). A test that needs a Task ``queued`` says so
through ``mark_queued`` — a test-only move into a state intake or the human owns —
and the double answers it the same way.

# debug: exempt — a protocol and a pass-through wrapper; each write through it is reported by the queue module it calls
"""
from __future__ import annotations

import contextlib
from typing import Any, Protocol, runtime_checkable

from psycopg.types.json import Jsonb

from .. import queue

# The order every multi-row read returns, stated once so the double and the
# SQL cannot drift apart about it silently.
ORDER_KEY = ("priority DESC", "id")

# A Task's states, named so a caller talks about them without a string
# literal. The database's trigger is the lifecycle's authority; this
# tuple neither restates the edges nor decides anything.
STATES = ("parked", "queued", "claimed", "building", "reviewing",
          "needs_rebase", "done", "failed", "cancelled")

# The outcome vocabulary ``finish_attempt`` accepts.
OUTCOMES = ("pass", "fail", "infra_error")

# The attempt facts ``finish_attempt`` writes besides its outcome and reason.
ATTEMPT_FACTS = (
    "head_sha", "exit_code", "tests_total", "tests_failed", "tests_errors",
    "tests_skipped", "tokens_in", "tokens_out", "turns", "model_id",
    "failure_report", "evidence", "skills", "model_usage", "missing_programs",
)


class Attrs:
    """A row as a read returns it: a mapping, reachable by key *and* by attribute.

    The queue hands back plain dicts (``_row``) and the double hands back
    dicts; both stores wrap them here, so a caller that writes ``claim.epoch``
    and one that writes ``claim["claim_epoch"]`` read the same column, and the
    parity test compares one shape rather than two spellings of it. ``.get``,
    ``in``, ``==`` and ``.keys()`` are a dict's; attribute access is the
    addition.
    """

    def __init__(self, row):
        object.__setattr__(self, "_row", dict(row))

    def __getattr__(self, name):
        try:
            return self._row[name]
        except KeyError:
            raise AttributeError(name) from None

    def __getitem__(self, key):
        return self._row[key]

    def get(self, key, default=None):
        return self._row.get(key, default)

    def keys(self):
        return self._row.keys()

    def __contains__(self, key):
        return key in self._row

    def __eq__(self, other):
        if isinstance(other, Attrs):
            return self._row == other._row
        if isinstance(other, dict):
            return self._row == other
        return NotImplemented

    def __repr__(self):
        return f"Attrs({self._row!r})"


def epoch_of(row) -> int:
    """The claim epoch a row carries, whichever of the two names it was written under."""
    return row["claim_epoch"] if "claim_epoch" in row else row["epoch"]


@runtime_checkable
class Transaction(Protocol):
    """What ``transaction()`` yields, in both stores.

    The transaction is the store's own operations, bound to it: a caller makes
    its writes through it (``unit.mark_queued(...)``) and reads them back
    through it (``unit.task(...)``, ``unit.workable(...)``) — read-committed, so
    its own uncommitted writes are visible and no one else's are. ``commit()``
    and ``rollback()`` end it early; a clean exit commits and an exception
    rolls back.
    """

    def commit(self) -> None:
        """Make this transaction's writes permanent."""

    def rollback(self) -> None:
        """Discard this transaction's writes."""


@runtime_checkable
class Repository(Protocol):
    """Everything the Scheduler's database work needs.

    Every method here is answered by ``PostgresRepository`` in production and by
    the test double in a test; a method added here and implemented on one side
    only is the failure ``tests/test_store_parity.py`` exists to catch, so the
    two sides are compared by name and by signature.

    ``@runtime_checkable`` makes ``isinstance(store, Repository)`` legal; it
    checks method **names** only, which is why the parity test also compares
    signatures pairwise.
    """

    # --- the project -----------------------------------------------------------
    def create_project(self, *, slug: str, owner: str, repo: str) -> int:
        """The project's id; one project per slug."""

    def project_id(self, slug: str) -> int:
        """The id of the project with that slug; ``KeyError`` when there is none."""

    # --- the board -------------------------------------------------------------
    def create_parked_task(self, *, project_slug: str, title: str, body: str,
                           acceptance: str, stages: list[dict], priority: int,
                           actor: str) -> int:
        """A parked Task with its plan, as ``tomsquad_create_parked_task`` files one."""

    def task(self, task_id: int) -> Attrs | None:
        """One Task's row as an ``Attrs``, or None."""

    def plan(self, task_id: int) -> Attrs:
        """``{"acceptance", "stages": [...]}`` as an ``Attrs``."""

    def workable(self, project_id: int) -> list[Attrs]:
        """The project's workable Tasks, as ``Attrs`` rows in ``ORDER_KEY`` order."""

    def mark_queued(self, task_id: int) -> bool:
        """Put a parked Task in the queue, the way intake or the human's release does.

        It is **not** release, requeue or cancel: it decides no authority
        and is the only way a test gives itself a queued Task when no human
        action is in reach. Nothing under ``agentctl/store/`` claims to be a
        human path, and ``tests/test_release.py`` pins that.
        """

    def claim(self, task_id: int, claimant: str) -> bool:
        """Claim one **known** Task under ``claimant``: a test's door, not the Scheduler's.

        The Scheduler claims through ``claim_next`` and only through it:
        one statement over the workable set. This method exists so a test can put
        a known Task in a known claim without reproducing that statement, and it
        decides nothing — in the real store the lifecycle's own edges still
        apply, so the Task must already be ``queued``.
        """

    def claim_next(self, project_id: int, claimant: str, lease_seconds: int,
                   limit: int) -> Attrs | None:
        """The Scheduler's claim: the queue's one statement over the workable set."""

    def transition(self, task_id: int, to_state: str, *, claimant: str, epoch: int,
                   reason: str | None = None) -> bool:
        """One fenced builder transition; ``False`` when the fence does not hold."""

    # --- attempts --------------------------------------------------------------
    def start_attempt(self, task_id: int, *, epoch: int, stage_id: int, worker_id: int,
                      attempt_no: int, base_sha: str, model_id: str,
                      profile: str | None = None) -> int:
        """A new attempt's id."""

    def finish_attempt(self, attempt_id: int, *, outcome: str, reason: str | None = None,
                       **facts: Any) -> bool:
        """Close an attempt; ``False`` when no attempt exists."""

    def attempt(self, task_id: int, epoch: int, attempt_id: int) -> Attrs:
        """One attempt row as an ``Attrs``, re-read by its id; ``KeyError`` when none."""

    # --- transactions ----------------------------------------------------------
    def transaction(self) -> Transaction:
        """What ``transaction()`` yields: the store's operations plus ``commit``/``rollback``.

        It does not make a port write transactional: a port method commits its
        own write (the queue's functions do), so the block governs the caller's
        own statements alone. See this module's docstring.
        """


@runtime_checkable
class Port(Repository, Protocol):
    """What a double may answer with no database at all.

    It names the same methods as ``Repository`` and is narrower in what it
    *means*, not in what it implements: the double answers every one so a parity
    test can call it, and a caller that type-hints ``Port`` is a test saying
    "this logic does not depend on PostgreSQL". The bounds are
    reproduced in the double's docstring:

    - it **never decides workability**: ``workable`` filters on state and
      blockers, which is the query the view answers, and nothing else decides it;
    - it **never judges a real Task**: it records an outcome it is given
      and computes no verdict, runs no gate and reads no workspace;
    - it **does not claim to be atomic across processes**: ``claim_next``
      is atomic within one interpreter, which is not what ``FOR UPDATE SKIP
      LOCKED`` buys. A test about concurrent claims runs against PostgreSQL;
    - it **never moves a Task as a human**: ``mark_queued`` is a test's
      way into the queue, not an authority check, and the double offers no
      release, requeue or cancel at all.
    """


@contextlib.contextmanager
def _real_transaction(conn):
    """The connection, plus the port's operations and an explicit end.

    It does not commit on the way in and it commits on a clean exit only to
    close whatever the caller left open: a port method has already committed
    its own write (the queue's functions do, see the module docstring), so the
    block's end governs the caller's own statements and nothing of a port
    write. ``rollback()`` calls the connection's rollback, which undoes exactly
    what is still uncommitted — none of it a port write.
    """
    unit = _Connection(conn)
    try:
        yield unit
    except BaseException:
        if not conn.closed:
            conn.rollback()
        raise
    else:
        if not conn.closed:
            conn.commit()


class _Connection:
    """A ``Transaction`` over a psycopg connection: the repository's methods, bound to it."""

    def __init__(self, conn):
        self._repo = PostgresRepository(conn)

    def commit(self) -> None:
        self._repo._conn.commit()

    def rollback(self) -> None:
        self._repo._conn.rollback()

    def __getattr__(self, name):
        return getattr(self._repo, name)


class PostgresRepository:
    """The production store: the queue's own functions, called as they are.

    Every method is one call to ``agentctl.queue`` (or one plain statement for
    the three the queue has no function for — a project row, a known Task's
    claim, and the owner's move into ``queued``). Nothing is re-implemented, so
    the claim is still the queue's single statement, the lifecycle
    trigger is still the database's, and the workable read is still the
    view's.
    """

    def __init__(self, conn):
        self._conn = conn

    # --- the project -----------------------------------------------------------
    def create_project(self, *, slug: str, owner: str, repo: str) -> int:
        """Insert the project. No service role holds INSERT here, by design.

        A project is deployment configuration, not queue traffic: the bootstrap
        creates it as the owner. Tests connected as the owner (the ``conn``
        fixture is) may create one; a service role gets the database's own
        refusal.
        """
        project_id = self._conn.execute(
            "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s) RETURNING id",
            (slug, owner, repo),
        ).fetchone()[0]
        self._conn.commit()
        return project_id

    def project_id(self, slug: str) -> int:
        row = self._conn.execute(
            "SELECT id FROM projects WHERE slug = %s", (slug,)
        ).fetchone()
        self._conn.commit()
        if row is None:
            raise KeyError(slug)
        return row[0]

    # --- the board -------------------------------------------------------------
    def create_parked_task(self, *, project_slug: str, title: str, body: str,
                           acceptance: str, stages: list[dict], priority: int,
                           actor: str) -> int:
        """File a parked Task exactly the way the intake function does.

        ``tomsquad_create_parked_task`` is ``SECURITY DEFINER`` and owned
        by ``tomsquad_intake``; the owner running it, as this test-connected
        connection does, sees the same effect.
        """
        row = self._conn.execute(
            "SELECT tomsquad_create_parked_task(%s, %s, %s, %s, %s, %s, %s)",
            (project_slug, title, body, acceptance, Jsonb(stages), priority, actor),
        ).fetchone()
        self._conn.commit()
        return row[0]

    def task(self, task_id: int) -> Attrs | None:
        row = queue.task(self._conn, task_id)
        return None if row is None else Attrs(row)

    def plan(self, task_id: int) -> Attrs:
        return Attrs(queue.plan(self._conn, task_id))

    def workable(self, project_id: int) -> list[Attrs]:
        return [Attrs(row) for row in queue.workable(self._conn, project_id)]

    def mark_queued(self, task_id: int) -> bool:
        """The owner's plain move into ``queued``, for a test that has no human.

        It is not a human action: no authority is checked and no guard function
        is called, and the lifecycle trigger still decides whether the move is
        an edge. Production files, releases and cancels through the
        panel and the CLI, never through here.
        """
        cur = self._conn.execute(
            "UPDATE tasks SET state = 'queued' WHERE id = %s AND state = 'parked'",
            (task_id,),
        )
        moved = cur.rowcount == 1
        self._conn.commit()
        return moved

    def claim(self, task_id: int, claimant: str) -> bool:
        """Set one known Task claimed under ``claimant``, bumping its epoch.

        A test's door, not the Scheduler's: the queue has no function for it and
        must not grow one (a second route to ``claimed`` is forbidden), so this
        is fenced on the state the lifecycle already gives it (``queued``).
        """
        cur = self._conn.execute(
            "UPDATE tasks SET state = 'claimed', claimed_by = %s,"
            " claim_epoch = claim_epoch + 1, claimed_at = now(),"
            " lease_expires_at = now() + interval '10 minutes'"
            " WHERE id = %s AND state = 'queued'",
            (claimant, task_id),
        )
        claimed = cur.rowcount == 1
        self._conn.commit()
        return claimed

    def claim_next(self, project_id: int, claimant: str, lease_seconds: int,
                   limit: int) -> Attrs | None:
        taken = queue.claim(self._conn, project_id, claimant, lease_seconds, limit)
        return None if taken is None else Attrs(taken.task)

    def transition(self, task_id: int, to_state: str, *, claimant: str, epoch: int,
                   reason: str | None = None) -> bool:
        return queue.transition(self._conn, task_id, to_state,
                                claimant=claimant, epoch=epoch, reason=reason)

    # --- attempts --------------------------------------------------------------
    def start_attempt(self, task_id: int, *, epoch: int, stage_id: int, worker_id: int,
                      attempt_no: int, base_sha: str, model_id: str,
                      profile: str | None = None) -> int:
        return queue.start_attempt(
            self._conn, task_id=task_id, epoch=epoch, stage_id=stage_id,
            worker_id=worker_id, attempt_no=attempt_no, base_sha=base_sha,
            model_id=model_id, profile=profile,
        )

    def finish_attempt(self, attempt_id: int, *, outcome: str, reason: str | None = None,
                       **facts: Any) -> bool:
        return queue.finish_attempt(self._conn, attempt_id, outcome=outcome,
                                    reason=reason, **facts)

    def attempt(self, task_id: int, epoch: int, attempt_id: int) -> Attrs:
        """The attempt row, read by the same three keys ``attempts_for`` uses."""
        cur = self._conn.execute(
            "SELECT * FROM attempts WHERE id = %s AND task_id = %s AND epoch = %s",
            (attempt_id, task_id, epoch),
        )
        row = cur.fetchone()
        columns = [column.name for column in cur.description]
        self._conn.commit()
        if row is None:
            raise KeyError(attempt_id)
        return Attrs(dict(zip(columns, row)))

    # --- transactions ----------------------------------------------------------
    def transaction(self):
        return _real_transaction(self._conn)
