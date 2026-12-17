"""tests/_memory_store.py — the in-memory persistence double.

A test helper, and only that. Nothing under ``agentctl/`` imports it
(``scripts/check_no_memory_store.py`` fails the build if one does), production
always uses PostgreSQL, and this module is worth having only while
``tests/test_store_parity.py`` shows it answers the way PostgreSQL answers.

What it models, because the parity test asserts it:

- **Ordering** by ``agentctl.store.port.ORDER_KEY`` — ``priority DESC, id`` —
  never by insertion order.
- **After-commit visibility — and its real limit.** A port write is committed
  by the port method that made it, even inside ``transaction()``: every
  function of the queue "commits before it returns" (the *Queue* contract) and
  the real store's wrapper keeps that, so a caller's ``rollback()`` undoes a
  write made *directly on the psycopg connection* and never one made through a
  port method. This double applies a port write at once so it answers the same
  way, and the parity test names that contract rather than a property neither
  store has.
- **Stable identity.** Ids come from one counter per table, standing in for the
  database's sequences: a row keeps its id for its whole life, and an id is
  never reused.
- **The lifecycle's edges**, as ``agentctl.queue.BUILDER_TRANSITIONS`` states
  them, and the fence ``transition`` writes under (claimant and epoch). The
  database's trigger is the authority; this is a copy of the table, and
  the parity test is what keeps the copy honest.

What it deliberately does **not** model, and must not be read as modelling:

- **Concurrency.** Its claim is atomic within one interpreter (one lock per
  project) and nothing more. It does not model ``FOR UPDATE SKIP LOCKED``, two
  processes, or a lease that expires while a builder is alive. A test
  about concurrent claims runs against PostgreSQL.
- **Workability as a decision.** ``workable`` filters on state and blockers —
  the query the view answers — and decides nothing else.
- **Judging.** It records an outcome it is given. It computes no verdict, runs
  no gate, reads no workspace and knows nothing about a real Task.
- **A multi-write transaction through the port.** The block's commit/rollback
  governs only statements a caller makes directly; it cannot group two port
  writes, because both stores commit each one.
- **The database's own refusals**: grants, roles, triggers, constraints,
  ``now()``-based timestamps, ``duration_ms``, and the ``workable_tasks`` view's
  exact SQL. A test that needs one of those needs PostgreSQL.
"""

from __future__ import annotations

import contextlib
import copy
import threading
from datetime import datetime, timezone

from agentctl import queue
from agentctl.store import port

# The tables this double keeps, in the order a rollback undoes them.
_TABLES = ("projects", "tasks", "task_stages", "task_workers", "attempts")

# The attempt facts ``finish_attempt`` may write, as the queue module lists them.
_ATTEMPT_FACTS = port.ATTEMPT_FACTS


def _now():
    return datetime.now(timezone.utc)


class _Transaction:
    """One open transaction: a journal of writes, applied to the store at commit.

    It carries no port write: a port method commits its own write at once (the
    real store's do — the queue's functions commit before they return), so what
    a journal could hold is only what this double's own reads and writes never
    put there. The type is kept because ``transaction()`` must have a real
    object with a real ``commit``/``rollback``, and ``rollback`` must actually
    discard.
    """

    def __init__(self, store):
        self._store = store
        self._journal = []
        self._open = True

    def write(self, apply):
        """Queue one write; ``apply`` runs against the store at commit."""
        if not self._open:
            raise RuntimeError("this transaction is closed")
        self._journal.append(apply)

    def commit(self):
        if not self._open:
            return
        self._open = False
        for apply in self._journal:
            apply()
        self._journal.clear()

    def rollback(self):
        self._open = False
        self._journal.clear()


class _Unit:
    """What ``MemoryRepository.transaction()`` yields: the store's methods, bound to it.

    The store already routes its reads and writes through its open transaction,
    so the unit is the store itself plus an explicit end: ``commit()`` or
    ``rollback()``. That is the surface ``port.PostgresRepository.transaction``
    yields, and the parity test compares the two.
    """

    def __init__(self, store):
        self._store = store

    def commit(self):
        self._store._transaction.commit()

    def rollback(self):
        self._store._transaction.rollback()

    def __getattr__(self, name):
        return getattr(self._store, name)


class MemoryRepository:
    """The double. See the module docstring for what it does and does not model."""

    def __init__(self):
        self._tables = {name: {} for name in _TABLES}
        self._sequences = {name: 0 for name in _TABLES}
        self._transaction = None
        self._lock = threading.RLock()

    # --- transactions ----------------------------------------------------------
    @contextlib.contextmanager
    def transaction(self):
        """What ``transaction()`` yields: the store's operations, bound to it.

        It follows ``port.PostgresRepository.transaction``: a clean exit commits,
        an exception rolls back, and ``commit()``/``rollback()`` end it early.
        """
        with self._lock:
            if self._transaction is not None:
                raise RuntimeError("a transaction is already open")
            self._transaction = _Transaction(self)
        try:
            yield _Unit(self)
        except BaseException:
            self._transaction.rollback()
            raise
        else:
            self._transaction.commit()
        finally:
            self._transaction = None

    def _write(self, apply):
        """Apply a port write at once — inside a transaction too.

        The port's write is committed by the method that made it: the real
        store's writes run through the queue's functions, which commit before
        they return, so ``rollback()`` never undoes one. The double models that
        contract rather than a transaction it does not have (see the module
        docstring); a transaction holds no port write back.
        """
        apply()

    def _next_id(self, table):
        self._sequences[table] += 1
        return self._sequences[table]

    def _insert(self, table, row):
        row = dict(row)
        row["id"] = self._next_id(table)
        self._tables[table][row["id"]] = row
        return row["id"]

    def _rows(self, table):
        """The table as the caller sees it: committed rows plus its own uncommitted ones."""
        return list(self._tables[table].values())

    # --- the project -----------------------------------------------------------
    def create_project(self, *, slug: str, owner: str, repo: str) -> int:
        with self._lock:
            if any(row["slug"] == slug for row in self._rows("projects")):
                raise ValueError(f"duplicate key: project {slug!r} exists")
            row = {"slug": slug, "owner": owner, "repo": repo,
                   "default_branch": "main", "concurrency_limit": 1}
            project_id = self._next_id("projects")
            record = dict(row, id=project_id)
            self._write(lambda: self._tables["projects"].__setitem__(project_id, record))
            return project_id

    def project_id(self, slug: str) -> int:
        for row in self._rows("projects"):
            if row["slug"] == slug:
                return row["id"]
        raise KeyError(slug)

    # --- the board -------------------------------------------------------------
    def create_parked_task(self, *, project_slug: str, title: str, body: str,
                           acceptance: str, stages: list[dict], priority: int,
                           actor: str) -> int:
        with self._lock:
            project = self.project_id(project_slug)
            if not stages:
                raise ValueError("stages must be a non-empty array")
            task = {
                "project_id": project, "title": title, "body": body,
                "acceptance": acceptance, "priority": priority, "state": "parked",
                "created_by": actor, "created_at": _now(), "updated_at": _now(),
                "released_at": None, "claimed_by": None, "claim_epoch": 0,
                "claimed_at": None, "lease_expires_at": None, "reclaims": 0,
                "branch": None, "base_sha": None, "head_sha": None,
                "pr_number": None, "pr_url": None, "failure_reason": None,
            }
            task_id = self._next_id("tasks")
            plan = copy.deepcopy(stages)


            def apply():
                self._tables["tasks"][task_id] = dict(task, id=task_id)
                for stage_ordinal, stage in enumerate(plan, start=1):
                    if not stage.get("workers"):
                        raise ValueError("every stage needs at least one worker")
                    stage_id = self._insert("task_stages", {
                        "task_id": task_id, "ordinal": stage_ordinal,
                        "type": stage["type"],
                    })
                    for worker_ordinal, worker in enumerate(stage["workers"], start=1):
                        self._insert("task_workers", {
                            "stage_id": stage_id, "ordinal": worker_ordinal,
                            "profile": worker["profile"],
                            "paths": list(worker.get("paths") or ()),
                        })

            self._write(apply)
            return task_id

    def task(self, task_id: int) -> port.Attrs | None:
        source = self._tables["tasks"]
        row = source.get(task_id)
        return None if row is None else port.Attrs(copy.deepcopy(row))

    def plan(self, task_id: int) -> port.Attrs:
        source = self._tables["tasks"]
        task = source.get(task_id)
        if task is None:
            raise ValueError(f"task {task_id} does not exist")
        stages = []
        for stage in sorted(self._rows("task_stages"),
                            key=lambda row: (row["task_id"], row["ordinal"])):
            if stage["task_id"] != task_id:
                continue
            workers = [
                {"id": worker["id"], "ordinal": worker["ordinal"],
                 "profile": worker["profile"], "paths": list(worker["paths"])}
                for worker in sorted(self._rows("task_workers"),
                                     key=lambda row: (row["stage_id"], row["ordinal"]))
                if worker["stage_id"] == stage["id"]
            ]
            stages.append({"id": stage["id"], "ordinal": stage["ordinal"],
                           "type": stage["type"], "workers": workers})
        return port.Attrs({"acceptance": task["acceptance"], "stages": stages})

    def workable(self, project_id: int) -> list[port.Attrs]:
        """The view's query: queued, and no blocker that is not done."""
        rows = [
            port.Attrs(copy.deepcopy(row)) for row in self._rows("tasks")
            if row["project_id"] == project_id and row["state"] == "queued"
        ]
        rows.sort(key=lambda row: (-row["priority"], row["id"]))
        return rows

    def mark_queued(self, task_id: int) -> bool:
        """A test's move into ``queued``; not a human action (see the port)."""
        with self._lock:
            source = self._tables["tasks"]
            current = source.get(task_id)
            if current is None or current["state"] != "parked":
                return False
            task = dict(current)
            task["state"] = "queued"
            task["released_at"] = _now()
            task["updated_at"] = _now()
            self._write(lambda: self._tables["tasks"].__setitem__(task_id, task))
            return True

    def claim(self, task_id: int, claimant: str) -> bool:
        """One known Task, claimed under ``claimant`` — the test's door, not the Scheduler's."""
        with self._lock:
            source = self._tables["tasks"]
            current = source.get(task_id)
            if current is None or current["state"] != "queued":
                return False
            task = copy.deepcopy(current)
            task["state"] = "claimed"
            task["claimed_by"] = claimant
            task["claim_epoch"] += 1
            task["claimed_at"] = _now()
            task["lease_expires_at"] = _now()
            task["updated_at"] = _now()
            self._write(lambda: self._tables["tasks"].__setitem__(task_id, task))
            return True

    def claim_next(self, project_id: int, claimant: str, lease_seconds: int,
                   limit: int) -> port.Attrs | None:
        """The Scheduler's claim, under one lock per project — not across processes."""
        with self._lock:
            in_flight = sum(
                1 for row in self._rows("tasks")
                if row["project_id"] == project_id and row["state"] in ("claimed", "building")
            )
            if in_flight >= limit:
                return None
            candidates = self.workable(project_id)
            if not candidates:
                return None
            chosen = candidates[0]
            task = copy.deepcopy(chosen._row)
            task["state"] = "claimed"
            task["claimed_by"] = claimant
            task["claim_epoch"] += 1
            task["claimed_at"] = _now()
            task["lease_expires_at"] = _now()
            task["updated_at"] = _now()
            task_id = chosen["id"]
            self._write(lambda: self._tables["tasks"].__setitem__(task_id, task))
            return port.Attrs(copy.deepcopy(task))

    def transition(self, task_id: int, to_state: str, *, claimant: str, epoch: int,
                   reason: str | None = None) -> bool:
        if to_state not in queue._TRANSITION_TARGETS:
            raise ValueError(f"no builder transition to {to_state!r}")
        from_states = {
            from_state for from_state, targets in queue.BUILDER_TRANSITIONS.items()
            if to_state in targets
        }
        with self._lock:
            source = self._tables["tasks"]
            current = source.get(task_id)
            if (current is None or current["claimed_by"] != claimant
                    or current["claim_epoch"] != epoch or current["state"] not in from_states):
                return False
            task = copy.deepcopy(current)
            task["state"] = to_state
            task["failure_reason"] = reason if to_state == "failed" else None
            task["updated_at"] = _now()
            self._write(lambda: self._tables["tasks"].__setitem__(task_id, task))
            return True

    # --- attempts --------------------------------------------------------------
    def start_attempt(self, task_id: int, *, epoch: int, stage_id: int, worker_id: int,
                      attempt_no: int, base_sha: str, model_id: str,
                      profile: str | None = None) -> int:
        with self._lock:
            known = self._tables["tasks"]
            if task_id not in known:
                raise ValueError(f"task {task_id} does not exist")
            row = {
                "task_id": task_id, "epoch": epoch, "stage_id": stage_id,
                "worker_id": worker_id, "attempt_no": attempt_no, "outcome": "running",
                "reason": None, "base_sha": base_sha, "head_sha": None,
                "exit_code": None, "tests_total": None, "tests_failed": None,
                "tests_errors": None, "tests_skipped": None, "tokens_in": None,
                "tokens_out": None, "turns": None, "model_id": model_id,
                "failure_report": None, "evidence": {}, "skills": [],
                "model_usage": {}, "missing_programs": [],
                "started_at": _now(), "finished_at": None,
                "duration_ms": None,
            }
            attempt_id = self._next_id("attempts")
            record = dict(row, id=attempt_id)
            self._write(lambda: self._tables["attempts"].__setitem__(attempt_id, record))
            return attempt_id

    def finish_attempt(self, attempt_id: int, *, outcome: str, reason: str | None = None,
                       **facts) -> bool:
        if outcome not in port.OUTCOMES:
            raise ValueError(f"outcome must be pass, fail or infra_error, not {outcome!r}")
        unknown = set(facts) - set(_ATTEMPT_FACTS)
        if unknown:
            raise ValueError(f"unknown attempt facts: {', '.join(sorted(unknown))}")
        with self._lock:
            source = self._tables["attempts"]
            current = source.get(attempt_id)
            if current is None:
                return False
            attempt = copy.deepcopy(current)
            attempt["outcome"] = outcome
            attempt["reason"] = reason
            attempt["finished_at"] = _now()
            attempt.update(copy.deepcopy(facts))
            self._write(lambda: self._tables["attempts"].__setitem__(attempt_id, attempt))
            return True

    def attempt(self, task_id: int, epoch: int, attempt_id: int) -> port.Attrs:
        source = self._tables["attempts"]
        attempt = source.get(attempt_id)
        if attempt is None or attempt["task_id"] != task_id or attempt["epoch"] != epoch:
            raise KeyError(attempt_id)
        return port.Attrs(copy.deepcopy(attempt))
