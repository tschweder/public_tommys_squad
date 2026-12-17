"""agentctl/builder.py — the builder service.

One process, one supervised loop per project — plus exactly one reaper, one
pull-request reconciler, one projector, one debug pruner and one
endpoint probe thread, the lifecycle loops. The channel between the builder and the panel is
PostgreSQL: the loop and the heartbeat read and write the queue's tables, never
the panel's memory.

Each project's loop claims Tasks — atomically, through the queue's single
statement — and carries each one to its end with the Scheduler
(``carry()``): the Workers' agent loops run here, their tool calls in a sealed
Sandbox, and their work is judged by the gates and committed in the Scheduler's
own checkout.

A loop runs up to its project's concurrency limit of carries at once, each in
its own thread with its own connection and its own heartbeat.
Inside a Task nothing is parallel: its Stages and their Workers stay strictly
sequential. The claim's own ``limit`` counts the project's claimed and building
Tasks, so the limit also holds across builder processes. A carry that raises
frees its slot and leaves its Task to the reaper, whose lease lapses because its
heartbeat stopped.
"""

from __future__ import annotations

import os
import signal
import socket
import sys
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import psycopg
from psycopg.types.json import Jsonb

from . import (config, control, db, debuglog, decision_proposals, evidence, health,
               lifecycle,
               outline_refresh,
               planner_requests, probe, projector, profiles, queue, reprove, sandbox,
               starter)
from .endpoints import Resolver, load_catalog, load_custom
from .agent.model import ModelClient
from .carry import ABANDONED, Deps, LostLease, carry
from .forgejo import ForgejoClient

COMPONENT = "builder"

# The three lifecycle loops, named at module level so exactly one of
# each is started here and so a test can replace them. The effect pump is
# named the same way and started beside them.
Reaper = lifecycle.Reaper
Reconciler = lifecycle.Reconciler
Projector = projector.Projector
EffectPump = lifecycle.EffectPump

# The sink prunes itself under the same supervisor — one pass at start and
# one an hour, with the executions in flight kept out of it.
DEBUG_PRUNE_INTERVAL_S = 3600.0

# The deadline enforced from outside the loop. An attempt's
# Worker Sandbox is destroyed once its profile's timeout plus this margin has
# passed, whatever the loop is waiting for; the loop then sees its own deadline
# at the next turn and ends with `stop_reason` `deadline`.
WATCHDOG_MARGIN_S = 60.0
WATCHDOG_INTERVAL_S = 5.0


class DebugPruner:
    """The sink's own retention, run under the builder's supervisor.

    One pass at start and every ``DEBUG_PRUNE_INTERVAL_S`` (an hour): the
    executions older than ``AGENTCTL_DEBUG_RETENTION_DAYS`` go, then the oldest
    until the sink is under ``AGENTCTL_DEBUG_MAX_TOTAL_BYTES`` — never one that
    is in flight, because ``keep`` is this builder's own ``InFlight``.

    It holds no connection: the sink is a directory tree, and pruning it needs
    no database. Like the lifecycle loops, a pass that raises is recorded and
    the loop carries on to the next hour.
    """

    interval_s = DEBUG_PRUNE_INTERVAL_S

    def __init__(self, in_flight: "InFlight", root, *,
                 retention_days: int | None = None,
                 max_total_bytes: int | None = None) -> None:
        self.in_flight = in_flight
        self.root = root
        self.retention_days = (
            debuglog.retention_days() if retention_days is None else retention_days)
        self.max_total_bytes = (
            debuglog.max_total_bytes() if max_total_bytes is None else max_total_bytes)

    def keep(self) -> set:
        """The executions in flight, as ``(project, task, epoch)`` triples."""
        return self.in_flight.executions()

    def run_once(self) -> dict:
        """One prune pass, and the fact of it emitted by ``debuglog.prune``."""
        started = time.monotonic()
        result = debuglog.prune(self.root, retention_days=self.retention_days,
                                max_total_bytes=self.max_total_bytes,
                                keep=self.keep())
        debuglog.emit(COMPONENT, "debug_pruner.pass", removed=result["removed"],
                      freed_bytes=result["freed_bytes"],
                      total_bytes=result["total_bytes"],
                      duration_ms=int((time.monotonic() - started) * 1000))
        return result

    def run(self, stop: threading.Event) -> None:
        """One pass at start, then one every ``interval_s`` until ``stop``."""
        while not stop.is_set():
            try:
                self.run_once()
            except Exception as error:
                debuglog.emit(COMPONENT, "loop.crashed", loop="debug_pruner",
                              error=f"{type(error).__name__}: {error}")
            if stop.wait(self.interval_s):
                return


BASE_IMAGE = sandbox.BASE_IMAGE

# The Scheduler's checkout root, inside the builder's data volume.
CHECKOUT_ROOT = "/var/lib/tomsquad/checkouts"

# Where the builder reads a profile's Endpoint Settings from. The
# resolver's root is the repository root — the same root the panel writes them
# under and the tests pass — because `endpoints._endpoints_dir` appends
# `profiles/endpoints` itself. The Compose service mounts `./profiles` at
# `/srv/profiles` and `./config` at `/srv/config`, so the root is `/srv` in the
# image and this checkout in a test. Passing the profiles mount itself made the
# resolver look for `/srv/profiles/profiles/endpoints`, which never exists.
# The resolver only ever reads them; the panel is their only writer.
REPO_ROOT = profiles.REPO_ROOT
CATALOG_PATH = REPO_ROOT / "config" / "providers.yaml"

RESCAN_INTERVAL = 60.0     # seconds between scans of the projects table
HEARTBEAT_INTERVAL = 5.0   # seconds between builder_status beats
IDLE_STEP = 5.0            # one loop's idle wait between claim attempts
SLOT_POLL = 0.25           # a loop with no free slot waits this long for one
BACKOFF_START = 5.0        # a loop that crashed restarts after this,
BACKOFF_MAX = 60.0         # doubling to this cap
HEARTBEAT_SHARE = 3.0      # a lease is renewed every lease_seconds / this

# The probe thread's own knobs. A claim pass runs on
# every notification and at least every ``PROBE_INTERVAL_S``; a pending row
# older than ``PROBE_EXPIRY_S`` is failed rather than waited on for ever.
PROBE_INTERVAL_S = 30.0
PROBE_EXPIRY_S = 600.0
PROBE_POLL_S = 0.25      # how often the listener checks for the stop
PROBE_RECONNECT_S = 1.0  # a lost listener reconnects after this

# The three lifecycle loops every builder process runs, exactly one of
# each, beside one loop per project. Between them they own the transitions no
# human and no carry performs: the reaper, the reconciler and the
# projector. A loop that crashes is restarted with the same backoff as a
# project loop, so a single bad pass cannot end the lifecycle.
LIFECYCLE_BACKOFF_START = 5.0
LIFECYCLE_BACKOFF_MAX = 60.0


def _now() -> str:
    """One ISO 8601 timestamp, the shape the panel's contract asks for."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Project:
    """One row of the projects table: one queue scope, one loop."""

    id: int
    slug: str
    owner: str
    repo: str
    default_branch: str
    concurrency_limit: int
    worker_image: str | None
    protected_paths: tuple[str, ...]


def _load_projects(conn) -> list[Project]:
    """The projects this builder supervises: the rows whose file still names
    them. A retired row keeps its history and gets no loop — a loop for a
    project whose file is gone is the loop the human stopped."""
    rows = conn.execute(
        "SELECT id, slug, owner, repo, default_branch, concurrency_limit,"
        " worker_image, protected_paths FROM projects"
        " WHERE retired_at IS NULL ORDER BY id"
    ).fetchall()
    conn.commit()
    return [
        Project(id=r[0], slug=r[1], owner=r[2], repo=r[3], default_branch=r[4],
                concurrency_limit=r[5], worker_image=r[6],
                protected_paths=tuple(r[7] or ()))
        for r in rows
    ]


def _queue_depth(conn, project_id: int) -> int:
    return conn.execute(
        "SELECT count(*) FROM tasks WHERE project_id = %s AND state = 'queued'",
        (project_id,),
    ).fetchone()[0]


def _build_deps(conn) -> Deps:
    """The Scheduler's dependencies, resolved from the deployment.

    The builder holds only the *bot's* identity — never the admin's, whose
    account is the only one that may merge. The bot token is read
    once, from the secrets volume, and reaches a command only as an environment
    entry: never an argv, a URL or a file. The forge is reached by its
    Compose service name, never a published address.
    """
    settings = config.ForgejoSettings(
        bot_user=config.optional("FORGEJO_BOT_USER", "tomsquad-bot"))
    token = Path(settings.bot_token_path).read_text(encoding="utf-8").strip()
    model = config.worker_model()
    return Deps(
        engine=config.engine(),
        forge=ForgejoClient(settings.internal_url, token),
        model=ModelClient(model),
        model_id=model.model_id,
        git_user=settings.bot_user,
        git_token=token,
        forge_url=settings.internal_url,
        root=Path(CHECKOUT_ROOT),
        # The human's control row, read fresh at every Worker attempt. A
        # connection is per thread — a psycopg connection is not shareable — so
        # the carry threads and the loops each read the row on their own.
        paused=_control_reader(),
        clock=time.monotonic,
        # The profile's own Endpoint Settings, re-read by the loop before
        # every request. The mounts are the Compose service's own —
        # `./profiles` and `./config`, both read-only — and the resolver writes
        # nothing.
        endpoints=Resolver(REPO_ROOT, CATALOG_PATH),
    )


def _control_reader() -> Callable[[int], bool]:
    """``paused(project_id)``, reading the control row on a per-thread connection.

    ``Deps.paused`` is called from every loop's thread and every carry thread,
    and a psycopg connection may not be used by two threads at once: the reader
    keeps one connection per thread, opened on first use and left to the thread's
    own end.
    """
    local = threading.local()

    def paused(project_id: int) -> bool:
        connection = getattr(local, "connection", None)
        if connection is None or connection.closed:
            connection = local.connection = _connect()
        return control.holds(control.desired(connection, project_id))

    return paused


def position_hook(in_flight: "InFlight") -> Callable:
    """The Scheduler's own report of where a Worker is.

    ``carry()`` calls this when an attempt starts, so the heartbeat's
    ``in_flight`` entry names the Stage, the Worker and the attempt — never the
    empty position the slot was taken with.
    """
    def record(*, project, task, stage, worker, attempt) -> None:
        in_flight.position(project.id, task, stage=stage, worker=worker,
                           attempt=attempt)
    return record


class InFlight:
    """The carries a builder is running, per project and Task.

    Each carry thread writes its own entry and the heartbeat thread reads the
    list, so ``builder_status.in_flight`` names the Tasks that are running *now*
    — never the empty list a beat would otherwise write over it. The entry is
    written when the slot is taken and set to its position — the Stage, the
    Worker and the attempt — when that attempt starts.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[int, dict[int, dict]] = {}

    def add(self, project_id: int, task_id: int, epoch: int,
            started_at: str) -> list[dict]:
        with self._lock:
            self._entries.setdefault(project_id, {})[task_id] = {
                "task": task_id, "epoch": epoch, "stage": None, "worker": None,
                "attempt": None, "started_at": started_at}
            return self._snapshot(project_id)

    def position(self, project_id: int, task_id: int, *, stage, worker,
                 attempt) -> None:
        """Record where the Task's Worker is, at the attempt's start."""
        with self._lock:
            entry = self._entries.get(project_id, {}).get(task_id)
            if entry is None:
                return  # the carry already ended; nothing to report
            entry["stage"] = stage
            entry["worker"] = worker
            entry["attempt"] = attempt

    def remove(self, project_id: int, task_id: int) -> list[dict]:
        with self._lock:
            self._entries.get(project_id, {}).pop(task_id, None)
            return self._snapshot(project_id)

    def snapshot(self, project_id: int) -> list[dict]:
        with self._lock:
            return self._snapshot(project_id)

    def executions(self) -> set:
        """Every execution in flight, as ``(project, task, epoch)`` triples.

        What the debug pruner must never remove: a running execution's
        sink directory is being written to right now.
        """
        with self._lock:
            return {(project_id, entry["task"], entry["epoch"])
                    for project_id, entries in self._entries.items()
                    for entry in entries.values()}

    def _snapshot(self, project_id: int) -> list[dict]:
        """The project's entries by Task id; the lock is already held."""
        entries = self._entries.get(project_id, {})
        return [dict(entries[task_id]) for task_id in sorted(entries)]


# --- the deadline, from outside the loop ----------------------------------------


def destroy_execution(task, epoch, *, database=None, role=None, reason="",
                      sweep=None) -> int:
    """Destroy one execution's Sandboxes by their own labels.

    A Sandbox carries the Task and the epoch it belongs to, so it can be found
    and destroyed without a handle the builder might no longer hold — which is
    the whole point of the watchdog and of the lease loss: the loop may be
    blocked, and the builder may already have lost the Task.

    ``role`` narrows the sweep to one kind of Sandbox: the watchdog destroys
    only the attempt's own Worker Sandbox, never a gate's, which has its own
    timeout. ``database`` keeps the sweep inside this deployment, as the
    builder's own start sweep does. A sweep that fails is recorded and returns
    zero: cleanup never raises into a loop.
    """
    labels = {"tomsquad.task": str(task), "tomsquad.epoch": str(epoch)}
    if role is not None:
        labels["tomsquad.role"] = role
    if database:
        labels["tomsquad.db"] = str(database)
    sweep = sweep or sandbox.sweep
    try:
        removed = sweep(labels)
    except Exception as error:
        debuglog.emit(COMPONENT, "sandboxes.destroy_failed", task=task,
                      epoch=epoch, reason=reason, labels=labels,
                      error=f"{type(error).__name__}: {error}")
        return 0
    debuglog.emit(COMPONENT, "sandboxes.destroyed", task=task, epoch=epoch,
                  reason=reason, labels=labels, removed=removed)
    return removed


def _database_of(conn) -> str | None:
    """The database a connection is in, or None when it cannot say."""
    try:
        return conn.info.dbname
    except Exception:
        return None


class SandboxWatchdog:
    """Destroys an attempt's Sandbox once its deadline has passed.

    The agent loop checks its own deadline only between turns, so a Worker
    blocked inside one tool call — or one model request that never answers —
    outlives the profile's timeout for as long as the block lasts. This is that
    deadline enforced from outside the loop: ``arm()`` records
    ``timeout + WATCHDOG_MARGIN_S`` for one execution, and the thread destroys
    that execution's Worker Sandbox when it passes, whatever the loop is doing.
    The loop then ends with ``stop_reason`` ``deadline`` — at its next turn, or
    at the tool call that finds the Sandbox gone — which the Scheduler already
    treats as a model failure: no verdict, budget or state changes here.

    An attempt that ends normally calls ``disarm()`` in its ``finally``, so a
    Sandbox that finished is never destroyed twice.
    """

    def __init__(self, *, interval: float = WATCHDOG_INTERVAL_S,
                 margin: float = WATCHDOG_MARGIN_S, clock=time.monotonic,
                 database: str | None = None, sweep=None) -> None:
        self.interval = interval
        self.margin = margin
        self.database = database
        self._clock = clock
        self._sweep = sweep or sandbox.sweep
        self._lock = threading.Lock()
        self._armed: dict[tuple[int, int], float] = {}

    def arm(self, *, task, epoch, timeout) -> None:
        """Give one execution's Worker Sandbox ``timeout`` plus the margin."""
        with self._lock:
            self._armed[(int(task), int(epoch))] = (
                self._clock() + float(timeout) + self.margin)

    def disarm(self, *, task, epoch) -> None:
        """The attempt ended on its own: there is nothing left to destroy."""
        with self._lock:
            self._armed.pop((int(task), int(epoch)), None)

    def due(self, now: float | None = None) -> list[tuple[int, int]]:
        """The executions past their deadline, taken out of the register."""
        now = self._clock() if now is None else now
        with self._lock:
            due = [key for key, deadline in self._armed.items() if deadline <= now]
            for key in due:
                del self._armed[key]
        return due

    def run_once(self) -> int:
        """One pass: destroy every attempt whose deadline has passed."""
        removed = 0
        for task, epoch in self.due():
            removed += destroy_execution(task, epoch, database=self.database,
                                         role="worker", reason="deadline",
                                         sweep=self._sweep)
        return removed

    def run(self, stop: threading.Event) -> None:
        """The watchdog thread: one pass every ``interval`` until ``stop``."""
        while not stop.wait(self.interval):
            try:
                self.run_once()
            except Exception as error:
                debuglog.emit(COMPONENT, "loop.crashed", loop="watchdog",
                              error=f"{type(error).__name__}: {error}")


def _probe_providers() -> dict:
    """Every provider a profile may name, from the builder's own mounts.

    The committed catalog plus the human's custom providers — the same two files
    the resolver reads, read fresh for every probe so a provider added
    from the panel is honoured without a restart.
    """
    catalog = load_catalog(CATALOG_PATH)
    providers = dict(catalog)
    providers.update(load_custom(REPO_ROOT, catalog=catalog))
    return providers


class ProbeRunner:
    """The builder's half of a probe: LISTEN, claim, send, write back.

    The panel's order is a row in ``endpoint_probes`` and PostgreSQL's own
    notification is the doorbell: this thread LISTENs on
    ``tomsquad_probe``, claims the pending rows — oldest first — with
    ``FOR UPDATE SKIP LOCKED``, sends one request through each row's settings
    with the builder's own key, and writes ``state``, ``detail``, ``models`` and
    ``finished_at`` back.

    The claim and the write share **one transaction**, so the row stays locked
    while the probe is in flight: a second thread's claim skips it and no
    endpoint is ever probed twice for one row. A probe that dies rolls the claim
    back and the row stays ``pending``, where the next pass takes it again; a row
    no builder claimed within ``PROBE_EXPIRY_S`` is failed with ``expired``.

    A lost connection is not fatal: the thread reconnects, exactly as the
    control channel's listener does. Nothing here is a verdict on a Worker —
    a probe decides only whether a save may be kept.
    """

    interval_s = PROBE_INTERVAL_S

    def __init__(self, connect, *, providers=None, run=None,
                 interval: float = PROBE_INTERVAL_S,
                 expiry_s: float = PROBE_EXPIRY_S) -> None:
        self.connect = connect
        self.providers = providers or _probe_providers
        self.run_probe = run or probe.run_probe
        self.interval = interval
        self.expiry_s = expiry_s
        self._listening = threading.Event()

    @property
    def ready(self) -> bool:
        """Whether the thread has established its own connection and LISTENed."""
        return self._listening.is_set()

    # -- the thread ------------------------------------------------------------

    def run(self, stop: threading.Event) -> None:
        """LISTEN, and claim on every notification and every ``interval``."""
        while not stop.is_set():
            connection = None
            try:
                connection = self.connect()
                # The channel's listener must be able to receive a notification
                # while it is idle, and the claim needs a transaction of its own
                # — both on this one connection.
                connection.autocommit = True
                connection.execute(f'LISTEN "{probe.PROBE_CHANNEL}"')
                self._listening.set()
                debuglog.emit(COMPONENT, "probe.listening",
                              channel=probe.PROBE_CHANNEL)
                while not stop.is_set():
                    self.run_once(connection)
                    self._wait_for_work(connection, stop)
            except psycopg.Error as error:
                debuglog.emit(COMPONENT, "probe.listener_lost",
                              channel=probe.PROBE_CHANNEL,
                              error=f"{type(error).__name__}: {error}")
            except Exception as error:  # never let the probe thread die silently
                debuglog.emit(COMPONENT, "probe.listener_crashed",
                              channel=probe.PROBE_CHANNEL,
                              error=f"{type(error).__name__}: {error}")
            finally:
                self._listening.clear()
                if connection is not None:
                    try:
                        connection.close()
                    except psycopg.Error:
                        pass
            if stop.wait(PROBE_RECONNECT_S):
                return

    def _wait_for_work(self, connection, stop: threading.Event) -> None:
        """Wait for the channel's doorbell, or ``interval``, or the stop.

        The row is the truth and the notification only shortens the wait, so a
        lost notification costs one interval and never a missed probe.
        """
        deadline = time.monotonic() + self.interval
        while not stop.is_set() and time.monotonic() < deadline:
            if list(connection.notifies(timeout=PROBE_POLL_S)):
                return

    # -- one pass --------------------------------------------------------------

    def run_once(self, connection) -> list[int]:
        """Claim and probe every pending row; the ids probed.

        ``connection`` must be in autocommit mode: the claim's lock has to span
        the probe and its write, which is what makes the claim exactly once.
        """
        self._expire(connection)
        probed: list[int] = []
        while True:
            with connection.transaction():
                row = self._claim(connection)
                if row is None:
                    return probed
                probe.started(row["profile"])
                ok, detail, models, capabilities = self._probe(
                    row["profile"], row["settings"])
                self._finish(connection, row["id"], ok, detail, models,
                             capabilities)
            # The verdict is committed before it is recorded: an event never
            # reports a probe the queue does not hold.
            probe.finished(row["profile"], ok)
            probed.append(row["id"])

    def _probe(self, profile, settings):
        """``(ok, detail, models, capabilities)`` for one row.

        A broken catalog is a failure. A probe function that answers only the
        first three — an older one, or a test's — learned no capabilities.
        """
        try:
            providers = self.providers()
        except Exception as error:
            return False, f"{type(error).__name__}: {error}", [], {}
        ok, detail, models, *rest = self.run_probe(profile, settings,
                                                   providers=providers)
        return ok, detail, models, (rest[0] if rest else {})

    _CLAIM = (
        "UPDATE endpoint_probes SET state = 'pending'"
        " WHERE id = (SELECT id FROM endpoint_probes WHERE state = 'pending'"
        "             ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)"
        " RETURNING id, profile, settings")

    _FINISH = (
        "UPDATE endpoint_probes SET state = %s, detail = %s, models = %s,"
        " capabilities = %s, finished_at = now() WHERE id = %s")

    _EXPIRE = (
        "UPDATE endpoint_probes SET state = 'failed', detail = 'expired',"
        " finished_at = now()"
        " WHERE state = 'pending'"
        "   AND requested_at < now() - make_interval(secs => %s)"
        " RETURNING id, profile")

    def _claim(self, connection):
        """One pending row, oldest first, locked for this transaction."""
        row = connection.execute(self._CLAIM).fetchone()
        if row is None:
            return None
        return {"id": row[0], "profile": row[1], "settings": row[2]}

    def _finish(self, connection, probe_id, ok, detail, models,
                capabilities=None) -> None:
        connection.execute(self._FINISH,
                           ("passed" if ok else "failed", detail, Jsonb(models),
                            Jsonb(capabilities or {}), probe_id))

    def _expire(self, connection) -> list[int]:
        """Fail the pending rows no builder answered in time."""
        rows = connection.execute(self._EXPIRE, (self.expiry_s,)).fetchall()
        for probe_id, profile in rows:
            probe.finished(profile, False, reason="expired")
        return [row[0] for row in rows]


class ProjectLoop:
    """One project's loop: claim while it has a free slot, carry, repeat.

    Up to ``project.concurrency_limit`` carries run at once, each in its own
    thread with its own connection and its own heartbeat. Inside a Task nothing
    is parallel.

    The human's control row decides whether the loop claims at all: a
    ``paused`` project claims nothing and waits for the row to change, a
    ``stopped`` project behaves the same way and ends its thread once nothing is
    in flight, and neither ever interrupts a Worker that is already running.
    A ``draining`` project claims nothing either, and unlike the other two it
    holds no claimed Task at a Worker boundary: what runs, runs to its end.
    The wait is the waker's Event when there is one, so a pause
    lifts at once; ``deps.paused`` is still the *read* the Scheduler's own
    attempt loop uses before every Worker.

    ``body`` is the supervised unit's test seam: when it is given the loop
    runs it instead of claiming, so the supervisor's crash and restart path can
    be exercised without a queue or a Docker daemon.

    The loop has the builder's deadline watchdog, so every attempt it
    carries is armed with the profile's own timeout and disarmed when the
    attempt ends.

    It has the lost-lease registry: one signal per Task Execution, keyed
    by the Task and the claim epoch, which this loop's heartbeat threads set and
    the Scheduler reads at its next dispatch, gate or pause boundary.

    It has the outline refresh: once per pass the loop starts one
    background refresh of the project's Project Outline when a new default-branch
    head is recorded, so the Planner always reads the branch as it is. It runs on
    its own thread and its own connection, so it never delays a claim and never
    touches a Task, a branch or a pull request.

    It has the Planner's reads: once per pass the loop also starts one
    background pass over the pending reads of ``planner_reads``, on its own
    thread and its own connection, so the builder is what answers a file the
    Planner asked for — from a clean export of the commit the row names, never
    from a Task's checkout (``planner_requests``).

    It has the Planner's probes: once per pass the loop also starts one
    background pass over the pending probes of ``acceptance_probes``, on its own
    thread and its own connection, so the builder is what runs a proposed
    Acceptance Command in a fresh Sandbox through the gate's own runner. One
    probe runs at a time, and the pass sits *beside* the loop and never inside a
    carry: a Task's own gate is never delayed by a probe, and a probe never runs
    ahead of it.

    It has the Planner's Decision Record proposals: once per pass the loop also
    starts one background pass over the pending rows of ``decision_proposals``,
    so the builder appends a proposed entry to the record on a branch of its
    own and opens a pull request with the Bot Account — no Worker, no model,
    and the human merges it (``decision_proposals``). The same pass opens the
    project's starter pull request, when its creation asked for one
    (``starter``).
    """

    def __init__(self, project: Project, deps: Deps, *,
                 connect: Callable[[], psycopg.Connection] | None = None,
                 claimant: str | None = None,
                 body: Callable[[Project, threading.Event], None] | None = None,
                 in_flight: InFlight | None = None,
                 watchdog: SandboxWatchdog | None = None,
                 refresh: Callable | None = None,
                 answers: Callable | None = None,
                 probes: Callable | None = None,
                 proposals: Callable | None = None,
                 starters: Callable | None = None):
        self.project = project
        self.connect = connect or _connect
        self.claimant = claimant or f"{socket.gethostname()}-{os.getpid()}"
        self.body = body
        self.in_flight = in_flight if in_flight is not None else InFlight()
        self.watchdog = watchdog
        # The refresh this loop starts once per pass, and the one thread
        # it may have in flight. A caller with a seam of its own (a test, a
        # caller that does not hold a forge) passes one; the default is the
        # module's own function.
        self.refresh = refresh or outline_refresh.refresh
        self._refresh_thread: threading.Thread | None = None
        # The answering pass, started once per pass for the same reason
        # and with a seam of its own, so a test answers reads without a
        # repository and the loop never waits for either background pass.
        self.answers = answers or planner_requests.answer_reads
        self._answer_thread: threading.Thread | None = None
        # The probing pass, started once per pass with a seam of its own,
        # so a test probes without Docker and the loop never waits for it. The
        # builder brings no Sandbox factory: a probe's Sandbox is the gate's own.
        self.probes = probes or planner_requests.answer_probes
        self._probe_thread: threading.Thread | None = None
        # The Planner's Decision Record proposals, answered once per pass with
        # a seam of their own: the bot appends the entry on a branch and opens
        # a pull request, and the human merges it or closes it.
        self.proposals = proposals or decision_proposals.answer_proposals
        # The project's starter pull request, answered in the same pass with a
        # seam of its own: the bot opens it, and the human merges or closes it.
        self.starters = starters or starter.answer
        self._proposal_thread: threading.Thread | None = None
        self._running: dict[int, threading.Thread] = {}
        # This loop's carry threads report their position here, so the
        # heartbeat's in_flight entry is the *live* one. The same
        # threads get the deadline watchdog, which the Scheduler arms per attempt.
        # They also get the lost-lease registry the heartbeat threads set: one
        # per loop unless a caller brought its own, and keyed by (task, epoch),
        # so it serves every carry this loop starts.
        self.deps = replace(deps, in_flight=position_hook(self.in_flight),
                            watchdog=watchdog,
                            lost_lease=deps.lost_lease or LostLease())

    def run(self, stop: threading.Event) -> None:
        if self.body is not None:
            self.body(self.project, stop)
            return
        if not self._ensure_image():
            return
        conn = self.connect()
        try:
            while not stop.is_set():
                self._join_finished()
                self._start_refresh()
                self._start_answering()
                self._start_probing()
                self._start_proposing()
                state = self._desired(conn)
                if state != control.RUNNING:
                    if state == "stopped" and self._idle(conn):
                        # Idle: nothing is in flight and nothing can be taken
                        # (a stopped project claims nothing), so the loop ends.
                        debuglog.emit(COMPONENT, "project_loop.idle",
                                      project=self.project.id, slug=self.project.slug,
                                      desired=state)
                        return
                    self._wait_for_control(conn, stop)
                    continue
                if len(self._running) >= self.project.concurrency_limit:
                    # No free slot: wait for one, and never claim over the limit.
                    self._join_finished(timeout=SLOT_POLL)
                    continue
                claim = queue.claim(conn, self.project.id, self.claimant,
                                    self.deps.engine.lease_seconds,
                                    self.project.concurrency_limit)
                if claim is None:
                    if self._wait(conn, stop, IDLE_STEP):
                        break
                    continue
                self._start(claim)
        finally:
            # stop lets every running carry finish; it never kills one.
            self._finish_running()
            conn.close()

    def _desired(self, conn) -> str:
        """The project's desired state, read from the queue."""
        return control.desired(conn, self.project.id)

    def _ensure_image(self) -> bool:
        """Build this project's own image before the loop claims anything.

        ``image_for`` derives the attempt's image from the project's overlay, but
        nothing built it, so a project whose dependencies are not in the base
        image could not run at all — a Sandbox has no network. The
        build happens here, in the builder and before the first claim, so no
        Task ever waits for it inside its own deadline.

        A failed build is **infrastructure, not a Task failure**: there is no
        Task yet, and the record carries the project's slug. The loop does not
        start — claiming a Task into an image that cannot import the project's
        package would spend a model budget on a sure failure. The next rescan
        starts the loop again, so a transient daemon failure is not permanent.
        """
        try:
            image = sandbox.ensure_project_image(self.project)
        except (sandbox.SandboxError, ValueError) as error:
            debuglog.emit(COMPONENT, "project_loop.image_failed",
                          project=self.project.id, slug=self.project.slug,
                          error=f"{type(error).__name__}: {error}")
            return False
        debuglog.emit(COMPONENT, "project_loop.image_ready", project=self.project.id,
                      slug=self.project.slug, image=image)
        return True

    def _idle(self, conn) -> bool:
        """Whether this loop may end: nothing is in flight here, and the
        project's own queue holds nothing it could take.

        A Task that is queued while the project is stopped keeps the loop
        alive — the human may start the project again from the panel, and the
        loop is what claims it — so "stopped" ends a loop only when there is
        genuinely nothing left to do.
        """
        return not self._running and not queue.workable(conn, self.project.id)

    def _start_refresh(self) -> None:
        """Start one outline refresh, at most one in flight and one per pass.

        The builder keeps every project's Project Outline current: a new
        default-branch head gets a row rendered from a clean export of it, and
        the Planner reads that row. The read and the render
        happen on their own thread and their own connection, so this loop never
        waits for them and a Task that arrives mid-refresh is claimed at once —
        the refresh never delays a claim.

        At most one refresh is in flight: while the previous one is alive this
        does nothing, so a slow forge cannot stack threads. A refresh that raises
        is its own ``outline.failed`` event (:mod:`agentctl.outline_refresh`), and
        this loop carries on either way.
        """
        thread = self._refresh_thread
        if thread is not None and thread.is_alive():
            return
        thread = threading.Thread(
            target=self._refresh, daemon=True,
            name=f"outline-{self.project.slug}")
        self._refresh_thread = thread
        thread.start()

    def _refresh(self) -> None:
        """One outline refresh on its own connection, and never a raise.

        ``outline_refresh.refresh`` records its own failures; this catches
        anything that escapes it so a defect in the refresh can never kill the
        thread's caller or leave a connection open.
        """
        connection = None
        try:
            connection = self.connect()
            self.refresh(connection, self.project, Path(self.deps.root))
        except Exception as error:
            debuglog.emit(COMPONENT, "outline_refresh.crashed",
                          project=self.project.id, slug=self.project.slug,
                          error=f"{type(error).__name__}: {error}")
        finally:
            if connection is not None:
                connection.close()

    def _start_answering(self) -> None:
        """Start one answering pass, at most one in flight and one per pass.

        The Planner holds no repository, so a file it wants to see is a row in
        ``planner_reads`` and the builder is what answers it: one clean export of
        the commit the row names, the rules, and the answer written back
        (:mod:`agentctl.planner_requests`). The export happens on
        this thread and this connection, so a claim is never delayed by it, and
        answering the *pending* rows is not this project's own work: two loops
        answering at once is exactly what ``FOR UPDATE SKIP LOCKED`` is for.

        At most one answering pass is in flight here: while the previous one is
        alive this does nothing, so a slow clone cannot stack threads.
        """
        thread = self._answer_thread
        if thread is not None and thread.is_alive():
            return
        thread = threading.Thread(
            target=self._answer, daemon=True,
            name=f"reads-{self.project.slug}")
        self._answer_thread = thread
        thread.start()

    def _answer(self) -> None:
        """One answering pass on its own connection, and never a raise.

        ``planner_requests.answer_reads`` records every answer and every refusal
        itself, and a failure inside it is already an answer with the failure as
        its reason; this catches anything that escapes it so a defect in a read
        can never kill the thread's caller or leave a connection open.
        """
        connection = None
        try:
            connection = self.connect()
            self.answers(connection, Path(self.deps.root))
        except Exception as error:
            debuglog.emit(COMPONENT, "planner_reads.crashed",
                          project=self.project.id, slug=self.project.slug,
                          error=f"{type(error).__name__}: {error}")
        finally:
            if connection is not None:
                connection.close()

    def _start_probing(self) -> None:
        """Start one probing pass, at most one in flight and one per pass.

        The Planner holds no repository and no Docker socket, so a proposed
        Acceptance Command is a row in ``acceptance_probes`` and the builder is
        what runs it: a clean export of the commit the row names, then the
        command through the gate's own runner in a fresh sealed Sandbox, under the
        gate's own deadline (:mod:`agentctl.planner_requests`).

        The run happens on this thread and this connection, so it sits **beside**
        the loop and never inside a carry: a Task's own gate is never delayed by a
        probe, and a probe is never run ahead of it. One probe runs at a time —
        each is a real Sandbox and a real command — and answering the *pending*
        rows is not this project's own work: two loops answering at once is
        exactly what ``FOR UPDATE SKIP LOCKED`` is for.

        At most one probing pass is in flight here: while the previous one is
        alive this does nothing, so a slow command cannot stack threads.
        """
        thread = self._probe_thread
        if thread is not None and thread.is_alive():
            return
        thread = threading.Thread(
            target=self._probe, daemon=True,
            name=f"probes-{self.project.slug}")
        self._probe_thread = thread
        thread.start()

    def _probe(self) -> None:
        """One probing pass on its own connection, and never a raise.

        ``planner_requests.answer_probes`` records every answer and every refusal
        itself, and a failure inside it is already an answer with the failure as
        its reason; this catches anything that escapes it so a defect in a probe
        can never kill the thread's caller or leave a connection open. The
        builder brings no Sandbox factory: a probe's Sandbox is the gate's own.
        """
        connection = None
        try:
            connection = self.connect()
            self.probes(connection, Path(self.deps.root), None)
        except Exception as error:
            debuglog.emit(COMPONENT, "acceptance_probes.crashed",
                          project=self.project.id, slug=self.project.slug,
                          error=f"{type(error).__name__}: {error}")
        finally:
            if connection is not None:
                connection.close()

    def _start_proposing(self) -> None:
        """Start one pass over the Planner's Decision Record proposals.

        A proposal is a row in ``decision_proposals`` and the builder is what
        answers it: a clone of the default branch with the Bot Account's
        credential, the entry appended to the record on a branch of its own,
        a push and one pull request (:mod:`agentctl.decision_proposals`). No
        Worker, no model and no merge. It runs on its own thread and its own
        connection, at most one in flight, so a claim is never delayed by it.
        """
        thread = self._proposal_thread
        if thread is not None and thread.is_alive():
            return
        thread = threading.Thread(
            target=self._propose, daemon=True,
            name=f"decisions-{self.project.slug}")
        self._proposal_thread = thread
        thread.start()

    def _propose(self) -> None:
        """One proposal pass on its own connection, and never a raise.

        The same pass answers this project's starter pull request
        (:mod:`agentctl.starter`): the bot opens it once, the forge's state of
        the open one is read now and then, and the human merges it or closes
        it. Each half's failure is its own event and leaves the other alone.
        """
        connection = None
        try:
            connection = self.connect()
            try:
                self.proposals(connection, self.deps)
            except Exception as error:
                debuglog.emit(COMPONENT, "decision_proposals.crashed",
                              project=self.project.id, slug=self.project.slug,
                              error=f"{type(error).__name__}: {error}")
                try:
                    connection.rollback()
                except Exception:
                    pass
            try:
                self.starters(connection, self.deps, self.project)
            except Exception as error:
                debuglog.emit(COMPONENT, "starter.crashed",
                              project=self.project.id, slug=self.project.slug,
                              error=f"{type(error).__name__}: {error}")
        except Exception as error:
            debuglog.emit(COMPONENT, "decision_proposals.crashed",
                          project=self.project.id, slug=self.project.slug,
                          error=f"{type(error).__name__}: {error}")
        finally:
            if connection is not None:
                connection.close()

    def _wait(self, conn, stop: threading.Event, timeout: float) -> bool:
        """Wait on the project's Event — or the timeout — whichever is first.

        ``True`` means the stop was set while waiting. The row is the truth; the
        notification only shortens the wait, so a loop whose waker is missing
        (or whose listener is down) still sees a change on the next poll.
        """
        waker = getattr(self.deps, "waker", None)
        if waker is not None:
            if waker.wait(self.project.id, timeout):
                return stop.is_set()
        elif stop.wait(timeout):
            return True
        return stop.is_set()

    def _wait_for_control(self, conn, stop: threading.Event) -> None:
        """A paused or stopped project claims nothing: wait for the row."""
        self._wait(conn, stop, IDLE_STEP)

    def _join_finished(self, timeout: float = 0.0) -> None:
        """Reap the carries that have ended, freeing their slots."""
        for task_id, thread in list(self._running.items()):
            thread.join(timeout=timeout)
            if not thread.is_alive():
                del self._running[task_id]

    def _finish_running(self) -> None:
        """Join every carry this loop started, however long it takes."""
        for thread in list(self._running.values()):
            thread.join()
        self._running.clear()

    def _start(self, claim) -> None:
        """Run one claimed Task in its own thread, with its own connection."""
        thread = threading.Thread(
            target=self._run_carry, args=(claim,), daemon=True,
            name=f"carry-{self.project.slug}-{claim.task['id']}")
        self._running[claim.task["id"]] = thread
        thread.start()

    def _run_carry(self, claim) -> None:
        """Carry one claimed Task, with its own connection and heartbeat.

        The slot, the heartbeat and the connection are released in a ``finally``,
        whatever ``carry()`` raised. A carry that raises frees its slot at once
        and leaves its Task to the reaper: its lease lapses because its heartbeat
        stopped, and it can neither stall nor starve the project.

        A carry that comes back ``abandoned`` has lost the Task's lease,
        and the execution's Sandboxes are destroyed before this thread stops
        working on the Task — no Worker is left running for a Task
        this builder no longer owns.

        The heartbeat thread's signal is what brings a lost lease back
        ``abandoned`` from the Scheduler's own boundary checks, and the signal is
        dropped here, once this execution is over.
        """
        task_id = claim.task["id"]
        in_flight = self.in_flight.add(self.project.id, task_id, claim.epoch, _now())
        debuglog.emit(COMPONENT, "project_loop.slot_taken", project=self.project.id,
                      task=task_id, epoch=claim.epoch, in_flight=in_flight)
        conn = None
        beat = None
        stop_beat = threading.Event()
        try:
            conn = self.connect()
            beat = threading.Thread(
                target=self._beat, args=(claim, stop_beat), daemon=True,
                name=f"heartbeat-{self.project.slug}-{task_id}")
            beat.start()
            outcome = carry(conn, claim, self.project, self.deps)
            if outcome == ABANDONED:
                destroy_execution(task_id, claim.epoch,
                                  database=_database_of(conn), reason="lease")
        except Exception as error:
            debuglog.emit(COMPONENT, "scheduler.carry_crashed",
                          project=self.project.id, task=task_id, epoch=claim.epoch,
                          error=f"{type(error).__name__}: {error}")
        finally:
            stop_beat.set()
            if beat is not None:
                beat.join(timeout=30)
            if conn is not None:
                conn.close()
            # This execution is over, so its signal is nobody's to read.
            if self.deps.lost_lease is not None:
                self.deps.lost_lease.clear(task_id, claim.epoch)
            in_flight = self.in_flight.remove(self.project.id, task_id)
            debuglog.emit(COMPONENT, "project_loop.slot_freed", project=self.project.id,
                          task=task_id, epoch=claim.epoch, in_flight=in_flight)

    def _beat(self, claim, stop_beat: threading.Event) -> None:
        """Renew the lease from its own connection, independently of the Worker."""
        interval = max(1.0, self.deps.engine.lease_seconds / HEARTBEAT_SHARE)
        connection = self.connect()
        try:
            while not stop_beat.wait(interval):
                try:
                    self._renew(connection, claim)
                except psycopg.Error:
                    connection.close()
                    connection = self.connect()
        finally:
            connection.close()

    def _renew(self, connection, claim) -> bool:
        """One renewal, and the lost-lease signal when it is refused.

        ``queue.heartbeat`` answers False when this claimant or this epoch no
        longer owns the Task — the lease lapsed and the reaper requeued it,
        another claim took it, or it has left ``claimed``/``building``. The
        heartbeat thread must not discard that answer: it is the Task
        Execution's lost-lease signal, and the Scheduler reads it at its next
        dispatch, gate or pause boundary.
        """
        renewed = queue.heartbeat(connection, claim.task["id"], self.claimant,
                                  claim.epoch, self.deps.engine.lease_seconds)
        if not renewed:
            self._lose(claim)
        return renewed

    def _lose(self, claim) -> None:
        """Record one execution's loss — once, with its Task and its epoch."""
        signal = self.deps.lost_lease
        if signal is None:
            return          # a Deps that carries none: nothing to set
        if not signal.lose(claim.task["id"], claim.epoch):
            return          # already recorded: one event per execution, not per beat
        debuglog.emit(COMPONENT, "heartbeat.lease_lost", project=self.project.id,
                      task=claim.task["id"], epoch=claim.epoch)


def _connect() -> psycopg.Connection:
    """A connection with the builder's role."""
    return db.connect_dsn(config.db_dsn("builder"))


#: The doorbell channel a rollback request rings (0043). One name, read
#: by the trigger that rings it and by the thread that listens.
ROLLBACK_CHANNEL = "tomsquad_rollback_request"

#: How often the responder looks even with no notification, and how long an
#: unanswered request waits before it is answered as expired. The interval is the
#: probe thread's; the deadline is generous because a request is a note to the
#: operator, not a health check.
ROLLBACK_INTERVAL_S = 30.0
ROLLBACK_EXPIRY_S = 24 * 60 * 60.0

#: What the builder answers a rollback request with. It does not run the
#: rollback, and the sentence says why in the words a person needs: the
#: restoration is the operator's own command, and it is the only thing that can
#: write the record.
ROLLBACK_ANSWER = (
    "the operator runs `agentctl release rollback --to <id>`: the builder does not"
    " deploy the stack, and the platform keeps no rollback the builder performed"
)


class RollbackRunner:
    """The builder's answer to a panel rollback request (0043).

    The panel's control is a row in ``release_rollback_requests``; PostgreSQL's own
    notification is the doorbell, exactly as the probe channel's is (0013).
    This thread LISTENs on :data:`ROLLBACK_CHANNEL`, claims the pending rows oldest
    first with ``FOR UPDATE SKIP LOCKED``, and **answers** them — ``state`` becomes
    ``answered``, with :data:`ROLLBACK_ANSWER` as the reason.

    **It does not roll back, and that is the decision, not an omission.** The
    restoration is ``agentctl release rollback``, the human's command.
    A builder that ran it would move the stack and leave the
    platform no record of having done so: ``release.rollback()`` writes
    ``release_rollbacks`` and its ``release_smoke`` row **as the owner**, and
    0037/0038 grant this role SELECT only on both. Widening those grants to let it
    write would be a change to who may write them.

    A lost connection is not fatal: the thread reconnects, exactly as the probe
    thread does. A request nobody answers within ``ROLLBACK_EXPIRY_S`` is failed
    with ``expired``, so the panel's control is never wedged behind a row no one
    will ever take.
    """

    interval_s = ROLLBACK_INTERVAL_S

    _CLAIM = (
        "UPDATE release_rollback_requests SET state = 'answered',"
        " reason = %s, answered_at = now()"
        " WHERE id = (SELECT id FROM release_rollback_requests"
        "             WHERE state = 'pending' ORDER BY id LIMIT 1"
        "             FOR UPDATE SKIP LOCKED)"
        " RETURNING id, to_manifest, from_manifest")

    _EXPIRE = (
        "UPDATE release_rollback_requests SET state = %s,"
        " reason = 'no builder answered this request', answered_at = now()"
        " WHERE state = 'pending'"
        "   AND requested_at < now() - make_interval(secs => %s)"
        " RETURNING id")

    def __init__(self, connect, *, answer: str = ROLLBACK_ANSWER,
                 interval: float = ROLLBACK_INTERVAL_S,
                 expiry_s: float = ROLLBACK_EXPIRY_S) -> None:
        self.connect = connect
        self.answer = answer
        self.interval = interval
        self.expiry_s = expiry_s
        self._listening = threading.Event()

    @property
    def ready(self) -> bool:
        """Whether the thread has established its own connection and LISTENed."""
        return self._listening.is_set()

    def run_once(self, connection) -> int:
        """Answer every pending request, oldest first. Returns how many."""
        answered = 0
        while True:
            row = connection.execute(self._CLAIM, (self.answer,)).fetchone()
            connection.commit()
            if row is None:
                break
            answered += 1
            debuglog.emit(COMPONENT, "rollback.answered", request=row[0],
                          to_manifest=row[1], from_manifest=row[2])
        expired = connection.execute(
            self._EXPIRE, ("answered", self.expiry_s)).fetchall()
        connection.commit()
        for row in expired:
            debuglog.emit(COMPONENT, "rollback.expired", request=row[0])
        return answered

    def run(self, stop: threading.Event) -> None:
        """LISTEN, and answer on every notification and every ``interval``."""
        while not stop.is_set():
            connection = None
            try:
                connection = self.connect()
                connection.autocommit = True
                connection.execute(f'LISTEN "{ROLLBACK_CHANNEL}"')
                self._listening.set()
                debuglog.emit(COMPONENT, "rollback.listening",
                              channel=ROLLBACK_CHANNEL)
                while not stop.is_set():
                    self.run_once(connection)
                    deadline = time.monotonic() + self.interval
                    while not stop.is_set() and time.monotonic() < deadline:
                        if list(connection.notifies(timeout=PROBE_POLL_S)):
                            break
            except psycopg.Error as error:
                debuglog.emit(COMPONENT, "rollback.listener_lost",
                              channel=ROLLBACK_CHANNEL,
                              error=f"{type(error).__name__}: {error}")
            except Exception as error:  # never let the thread die silently
                debuglog.emit(COMPONENT, "rollback.listener_crashed",
                              channel=ROLLBACK_CHANNEL,
                              error=f"{type(error).__name__}: {error}")
            finally:
                self._listening.clear()
                if connection is not None:
                    try:
                        connection.close()
                    except psycopg.Error:
                        pass
            if stop.wait(PROBE_RECONNECT_S):
                return


class Builder:
    """The supervisor: one thread per project, restarted on a crash with a
    backoff doubling from 5 s to 60 s; and a heartbeat thread."""

    def __init__(self, connect: Callable[[], psycopg.Connection], *,
                 rescan_interval: float, heartbeat_interval: float,
                 backoff_start: float = BACKOFF_START,
                 backoff_max: float = BACKOFF_MAX, deps: Deps | None = None,
                 loop_body: Callable[[Project, threading.Event], None] | None = None,
                 in_flight: InFlight | None = None,
                 lifecycle_backoff_start: float = LIFECYCLE_BACKOFF_START,
                 lifecycle_backoff_max: float = LIFECYCLE_BACKOFF_MAX,
                 database: str | None = None,
                 watchdog: SandboxWatchdog | None = None):
        self.stop = threading.Event()
        self.connect = connect
        self.rescan_interval = rescan_interval
        self.heartbeat_interval = heartbeat_interval
        self.backoff_start = backoff_start
        self.backoff_max = backoff_max
        self.lifecycle_backoff_start = lifecycle_backoff_start
        self.lifecycle_backoff_max = lifecycle_backoff_max
        self.deps = deps
        self.loop_body = loop_body
        self.in_flight = in_flight if in_flight is not None else InFlight()
        # One deadline watchdog per builder process, started beside the
        # lifecycle loops and handed to every project loop.
        self.watchdog = watchdog if watchdog is not None \
            else SandboxWatchdog(database=database)
        self.builder_id = f"{socket.gethostname()}-{os.getpid()}"
        self._threads: dict[int, threading.Thread] = {}
        self._lifecycle_threads: list[threading.Thread] = []
        self._heartbeat_thread: threading.Thread | None = None
        # What this builder last saw in each project's control row, so a
        # change is recorded once — when it was seen, not on every beat.
        self._last_control: dict[int, str] = {}

    # -- supervision ----------------------------------------------------------

    def start_loop(self, project: Project) -> None:
        if project.id in self._threads and self._threads[project.id].is_alive():
            return
        thread = threading.Thread(target=self._supervise, args=(project,),
                                  name=f"project-{project.slug}", daemon=True)
        self._threads[project.id] = thread
        thread.start()

    def _supervise(self, project: Project) -> None:
        backoff = self.backoff_start
        while not self.stop.is_set():
            debuglog.emit(COMPONENT, "project_loop.started", project=project.id,
                          slug=project.slug)
            try:
                ProjectLoop(project, self.deps, connect=self.connect,
                            claimant=self.builder_id,
                            body=self.loop_body, in_flight=self.in_flight,
                            watchdog=self.watchdog).run(self.stop)
                return  # the loop ended because the stop was set
            except Exception as error:
                debuglog.emit(COMPONENT, "project_loop.crashed", project=project.id,
                              slug=project.slug, error=f"{type(error).__name__}: {error}")
            if self.stop.wait(backoff):
                return
            backoff = min(backoff * 2, self.backoff_max)

    def start_heartbeat(self) -> None:
        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat, name="builder-heartbeat", daemon=True)
        self._heartbeat_thread.start()

    # -- the lifecycle loops --------------------------------------------------

    def start_lifecycle(self, name: str, make_loop: Callable[[], object]) -> None:
        """Start one lifecycle loop — the reaper, the reconciler, the projector.

        ``make_loop()`` is called once per attempt, so a loop that crashes gets
        a fresh one — a fresh connection and a fresh unit — and never the state
        of the pass that failed.
        """
        thread = threading.Thread(
            target=self._supervise_loop, args=(name, make_loop),
            name=name, daemon=True)
        self._lifecycle_threads.append(thread)
        thread.start()

    def _supervise_loop(self, name: str, make_loop: Callable[[], object]) -> None:
        backoff = self.lifecycle_backoff_start
        while not self.stop.is_set():
            try:
                make_loop().run(self.stop)
                return  # the loop ended because the stop was set
            except Exception as error:
                debuglog.emit(COMPONENT, "loop.crashed", loop=name,
                              error=f"{type(error).__name__}: {error}")
            if self.stop.wait(backoff):
                return
            backoff = min(backoff * 2, self.lifecycle_backoff_max)

    def start_debug_pruner(self) -> None:
        """Start the sink's own retention loop, beside the lifecycle ones.

        One pass at start and every hour, started under the same supervisor and
        joined by ``stop_all``, with ``keep`` this builder's executions in
        flight so a running execution is never pruned out from under itself.
        """
        self.start_lifecycle(
            "debug_pruner",
            lambda: DebugPruner(self.in_flight, debuglog._root()))

    def start_probe(self) -> None:
        """Start the endpoint probe thread, beside the lifecycle ones.

        It is the builder's half of "probed before it is kept": the
        panel's row is the order, the notification is the doorbell, and this
        thread answers with the builder's own key.
        """
        self.start_lifecycle(
            "probe", lambda: ProbeRunner(self.connect, providers=_probe_providers))

    def start_rollback(self) -> None:
        """Start the rollback-request thread, beside the probe one.

        The panel's Release view files a request and this thread answers it. It
        **does not** roll the stack back: the restoration is the operator's own
        `agentctl release rollback`, and a builder that performed
        it would leave no record — `release.rollback()` writes its evidence as the
        owner, and this role holds SELECT only (0037, 0038).
        """
        self.start_lifecycle(
            "rollback", lambda: RollbackRunner(self.connect))

    def _heartbeat(self) -> None:
        conn = self.connect()
        try:
            while not self.stop.wait(self.heartbeat_interval):
                try:
                    self._beat(conn)
                    conn.commit()
                except Exception as error:
                    debuglog.emit(COMPONENT, "heartbeat.failed",
                                  error=f"{type(error).__name__}: {error}")
                    try:
                        conn.rollback()
                    except psycopg.Error:
                        conn = self.connect()
        finally:
            conn.close()

    def _beat(self, conn) -> None:
        builder_id = self.builder_id
        # The key *names* this process holds, so the panel's Settings tab
        # can offer them and never sees a value.
        keys = Jsonb(probe.key_names())
        for project in _load_projects(conn):
            desired = self._control(conn, project)
            depth = _queue_depth(conn, project.id)
            in_flight = Jsonb(self.in_flight.snapshot(project.id))
            conn.execute(
                """
                INSERT INTO builder_status
                    (project_id, builder_id, state, heartbeat_at, in_flight, queue_depth,
                     key_names)
                VALUES (%s, %s, %s, now(), %s, %s, %s)
                ON CONFLICT (project_id) DO UPDATE SET
                    builder_id = EXCLUDED.builder_id,
                    state = EXCLUDED.state,
                    heartbeat_at = now(),
                    in_flight = EXCLUDED.in_flight,
                    queue_depth = EXCLUDED.queue_depth,
                    key_names = EXCLUDED.key_names,
                    updated_at = now()
                """,
                (project.id, builder_id, desired, in_flight, depth, keys),
            )

    def _control(self, conn, project: Project) -> str:
        """The project's desired state, and the one event that records a change.

        The row is read from the queue every beat; the event is
        emitted when the builder *sees* a change, which is the fact the debug
        sink needs — the panel's write is the panel's own event.
        """
        desired = control.desired(conn, project.id)
        if self._last_control.get(project.id) != desired:
            self._last_control[project.id] = desired
            debuglog.emit(COMPONENT, "control.changed", project=project.id,
                          slug=project.slug, desired=desired)
        return desired

    def stop_all(self) -> None:
        """Set the stop and join every loop and the heartbeat."""
        self.stop.set()
        for thread in list(self._threads.values()):
            thread.join(timeout=30)
        for thread in list(self._lifecycle_threads):
            thread.join(timeout=30)
        if self._heartbeat_thread is not None:
            self._heartbeat_thread.join(timeout=30)


def main(*, stop: threading.Event | None = None,
         connect: Callable[[], psycopg.Connection] | None = None,
         db_sink_dsn: str | None = None,
         rescan_interval: float = RESCAN_INTERVAL,
         heartbeat_interval: float = HEARTBEAT_INTERVAL,
         backoff_start: float = BACKOFF_START,
         deps: Deps | None = None,
         loop_body: Callable[[Project, threading.Event], None] | None = None,
         lifecycle_backoff_start: float = LIFECYCLE_BACKOFF_START) -> int:
    """Run the builder until ``stop`` is set (or SIGTERM/SIGINT arrives).

    Returns the process exit code: 2 on missing configuration, 3 on a
    schema mismatch, 0 after a clean stop.
    """
    stop = stop or threading.Event()
    dsn: str | None = None
    if connect is None:
        try:
            dsn = config.db_dsn("builder")
        except config.ConfigError as error:
            print(f"config error: {error}", file=sys.stderr)
            return 2
        connect = lambda: db.connect_dsn(dsn)  # noqa: E731

    conn = connect()
    try:
        try:
            db.require_schema(conn)
        except db.SchemaMismatch as error:
            debuglog.emit(COMPONENT, "schema_mismatch", error=str(error))
            print(f"schema mismatch: {error}", file=sys.stderr)
            return 3
    except Exception:
        conn.close()
        raise

    sink_dsn = db_sink_dsn if dsn is None else dsn
    if sink_dsn:
        debuglog.configure_db(sink_dsn)

    if deps is None:
        try:
            deps = _build_deps(conn)
        except (config.ConfigError, OSError) as error:
            debuglog.emit(COMPONENT, "config_missing", error=str(error))
            print(f"config error: {error}", file=sys.stderr)
            conn.close()
            return 2

    # The health board's claim and its 5 s beat, on short-lived
    # connections. A claim or a beat that fails is reported and never stops the
    # service; an injected ``connect`` is a test's own
    # database and not this deployment's role DSN, so nothing claims there.
    heartbeat = None
    if dsn is not None:
        heartbeat = health.Heartbeat("builder", "builder", connect=connect)
        try:
            with heartbeat.connection() as startup:
                health.claim(startup, "builder", heartbeat.instance)
        except Exception as error:
            heartbeat.claim_failed(error)
        heartbeat.start()

    # The control channel's doorbell, when this process resolved its own
    # deployment. An injected Deps (a test, a caller with its own waker) brings
    # its own, and the loops fall back to their own poll without one.
    waker = None
    if dsn is not None and getattr(deps, "waker", None) is None:
        waker = control.Waker(dsn).start()
        deps = replace(deps, waker=waker)

    sandbox.ensure_base_image()
    # Only the sandboxes this builder's own database owns: a stray container from
    # another environment is not this builder's to remove.
    sandbox.sweep({"tomsquad.db": conn.info.dbname})
    # An execution this builder's predecessor died under left its Evidence
    # Package open. Nothing runs yet, so every open package is one of those:
    # each is sealed as crashed, with what it recorded.
    for seal in evidence.seal_orphans():
        debuglog.emit(COMPONENT, "evidence.orphan_sealed", root=seal.root,
                      entries=seal.entries, lost=seal.lost,
                      package=str(seal.directory))

    builder = Builder(connect, rescan_interval=rescan_interval,
                      heartbeat_interval=heartbeat_interval,
                      backoff_start=backoff_start, deps=deps, loop_body=loop_body,
                      lifecycle_backoff_start=lifecycle_backoff_start,
                      database=conn.info.dbname)
    _install_signal_handlers(stop)
    for project in _load_projects(conn):
        builder.start_loop(project)
    # Exactly one reaper, one reconciler and one projector per builder process,
    # beside the project loops, each with its own connection.
    builder.start_lifecycle("reaper", lambda: Reaper(connect, deps.engine))
    builder.start_lifecycle("reconciler", lambda: Reconciler(connect, deps.forge))
    builder.start_lifecycle("projector", lambda: Projector(connect, deps.forge))
    # The merge queue: a reviewing Task's branch proven again on today's
    # default branch, one request at a time, with no model.
    builder.start_lifecycle("prover", lambda: reprove.Prover(connect, deps))
    # The durable effects a state write committed, performed after that
    # commit — beside the loops above, with its own connection, and performing
    # side effects only.
    builder.start_lifecycle("effects", lambda: EffectPump(connect, forge=deps.forge))
    # The deadline enforced from outside the loop, under the same
    # supervisor — one thread for this builder's Worker Sandboxes.
    builder.start_lifecycle("watchdog", lambda: builder.watchdog)
    # The sink prunes itself here too — one pass at start, one an hour,
    # never an execution this builder is running.
    builder.start_debug_pruner()
    # The builder's half of "probed before it is kept": one
    # thread listening for the panel's probe rows and answering them.
    builder.start_probe()
    # The Release view's rollback requests. It answers them; it never
    # performs one.
    builder.start_rollback()
    builder.start_heartbeat()
    debuglog.emit(COMPONENT, "started", builder_id=builder.builder_id)

    try:
        while not stop.wait(rescan_interval):
            for project in _load_projects(conn):
                builder.start_loop(project)  # new rows since the last scan
    finally:
        debuglog.emit(COMPONENT, "stopped", builder_id=builder.builder_id)
        if heartbeat is not None:
            heartbeat.stop()
        builder.stop_all()
        if waker is not None:
            waker.stop()
        conn.close()
    return 0


def _install_signal_handlers(stop: threading.Event) -> None:
    """SIGTERM and SIGINT set the stop; never outside the main thread."""
    try:
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        signal.signal(signal.SIGINT, lambda *_: stop.set())
    except ValueError:
        pass  # tests run main() in a thread
