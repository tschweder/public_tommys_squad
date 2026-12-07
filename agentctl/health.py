"""agentctl/health.py — the narrow first-party health board.

Four first-party services — the
builder, the panel, the board's HTTP door and TPH — each **claim their own
name once**. A claim holds a lease: a second live claim of a claimed name is
refused, naming the name and the live holder, and the refused service keeps
running and reports the refusal. When a Compose restart replaces a service the
old row's lease lapses (a beat older than :data:`LEASE_S`), so the restarted
instance reclaims its own name instead of being refused forever.

The board serves each claim in exactly one of four **closed** states —
``starting``, ``ready``, ``paused`` and ``error`` — derived from the claim and
its heartbeat: a claim that has not beaten yet is ``starting``; a fresh beat is
whatever it last reported (``ready`` unless it said ``paused`` or ``error``);
and silence is never ready, so a beat older than the lease is ``error``.

``research`` and the third-party services — ``forgejo``, ``postgres``,
``searxng`` and ``structurizr`` — are reported as **not covered** and cannot
claim. Research is not covered because its networks cannot resolve
``postgres`` and its sink has written no events; the third-party
services are not first-party services at all. There is no fifth state and no
fifth claimant.

**A failure never stops a service.** A claim or a beat that fails is reported
through the one sink and the caller carries on; :class:`Heartbeat`
opens a short-lived connection for every beat, so a database that goes away
and comes back is survived rather than fatal. Instrumentation never changes
behaviour: every emit in this module is wrapped, and no failure of the sink
reaches a caller.

**A state is not an exit code.** Nothing states the 0/1/2/3 mapping, so this
module defines no integer-to-state table and no exit-code name: that rule is
deferred rather than guessed.
"""

from __future__ import annotations

import os
import socket
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from . import config, db, debuglog

COMPONENT = "health"

#: The four first-party claimants, and the only names the table may hold. The
#: four entry points ``docker-compose.yml`` starts are the ones that claim.
CLAIMANTS = ("builder", "panel", "board-mcp", "tph")

#: What the board reports as **not covered** rather than as a missing claim.
#: ``research`` is here because its networks cannot resolve ``postgres`` and
#: its sink has written no events; the four third-party services are
#: not first-party services and cannot claim.
NOT_COVERED = ("research", "forgejo", "postgres", "searxng", "structurizr")

#: The four states, and the whole set: the database's CHECK holds the same four.
STATES = ("starting", "ready", "paused", "error")

#: How long a claim's lease lives without a beat, in seconds. A beat older
#: than this is ``error``, and the name becomes claimable again after it.
LEASE_S = 30.0

#: How often a service renews its claim, in seconds. Well inside the lease, so
#: one missed beat is not an error and a restart reclaims the name quickly.
HEARTBEAT_S = 5.0

_CLAIMANTS_SET = frozenset(CLAIMANTS)

#: The claim, in one statement: a free name is inserted, and an
#: existing row is replaced only by its own instance or after its lease lapsed.
#: Never a read-then-write — the condition is the statement's own.
_CLAIM_SQL = """
    INSERT INTO health_claims (name, instance, state, claimed_at, beat_at)
    VALUES (%s, %s, 'starting', %s, NULL)
    ON CONFLICT (name) DO UPDATE
       SET instance = EXCLUDED.instance,
           state = 'starting',
           claimed_at = EXCLUDED.claimed_at,
           beat_at = NULL
     WHERE health_claims.instance = EXCLUDED.instance
        OR COALESCE(health_claims.beat_at, health_claims.claimed_at)
           < EXCLUDED.claimed_at - make_interval(secs => %s)
    RETURNING name
"""

#: The beat, in one statement: it renews this instance's claim and nowhere
#: else's, and it refuses a claim whose lease has already lapsed.
_BEAT_SQL = """
    UPDATE health_claims
       SET state = %s, beat_at = %s
     WHERE name = %s AND instance = %s
       AND COALESCE(beat_at, claimed_at) >= %s - make_interval(secs => %s)
    RETURNING name
"""

_CLAIMS_SQL = (
    "SELECT name, instance, state, claimed_at, beat_at"
    " FROM health_claims WHERE name = ANY(%s) ORDER BY name"
)


class HealthError(RuntimeError):
    """A claim or a beat the board refuses; the caller decides what happens."""


def _emit(kind: str, **fields) -> None:
    """One event through the one sink; a sink failure never reaches a caller."""
    try:
        debuglog.emit(COMPONENT, kind, **fields)
    except Exception:
        pass


def _require_name(name: str) -> None:
    """The claimant set is closed: a fifth name is refused, never stored."""
    if name not in _CLAIMANTS_SET:
        _emit("health.claim_refused", name=name, instance=None,
              reason="not one of the four first-party claimants")
        raise HealthError(
            f"{name!r} is not a first-party claimant; the closed set is"
            f" {', '.join(CLAIMANTS)}")


def _require_state(state: str) -> None:
    """The state set is closed: a fifth state is refused before the write."""
    if state not in STATES:
        raise HealthError(
            f"unknown health state {state!r}; the closed set is"
            f" {', '.join(STATES)}")


def _at(now: float | None) -> datetime:
    """``now`` as a timezone-aware UTC instant, from the injected float epoch."""
    return datetime.fromtimestamp(time.time() if now is None else float(now),
                                  timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def connect(role: str):
    """A connection with the service's own role, for one claim or beat.

    The caller closes it: a beat holds a connection for the length of its one
    statement and no longer, so a database that goes away is retried on the
    next beat instead of wedging the service.
    """
    return db.connect_dsn(config.db_dsn(role))


def instance_id() -> str:
    """This process's instance name: its host (the Compose container) and pid."""
    return f"{socket.gethostname()}:{os.getpid()}"


def claim(conn, name: str, instance: str, *, now: float | None = None) -> None:
    """Claim ``name`` for ``instance``, refusing a live holder.

    One statement decides it: a free name is inserted as ``starting`` with no
    beat, and an existing row is reclaimed by the same instance or once its
    lease has lapsed. A live claim by another instance is refused with an
    error that names both the name and the holder; the caller is expected to
    report it and keep running.
    """
    _require_name(name)
    moment = _at(now)
    row = conn.execute(_CLAIM_SQL,
                       (name, instance, moment, LEASE_S)).fetchone()
    if row is None:
        holder = conn.execute(
            "SELECT instance FROM health_claims WHERE name = %s",
            (name,)).fetchone()
        live = None if holder is None else holder[0]
        _emit("health.claim_refused", name=name, instance=instance,
              holder=live)
        raise HealthError(
            f"{name} is held by the live instance {live}; its lease must"
            f" lapse before {instance} may claim it")
    conn.commit()
    _emit("health.claimed", name=name, instance=instance)


def beat(conn, name: str, instance: str, state: str = "ready", *,
         now: float | None = None) -> None:
    """Renew ``instance``'s claim on ``name``, recording ``state``.

    The state must be one of the four. A beat whose claim has lapsed — or was
    taken by another instance — is refused: the service no longer holds the
    name, and :class:`Heartbeat` answers that by claiming it again.
    """
    _require_name(name)
    _require_state(state)
    moment = _at(now)
    row = conn.execute(_BEAT_SQL,
                       (state, moment, name, instance, moment,
                        LEASE_S)).fetchone()
    if row is None:
        _emit("health.beat_lost", name=name, instance=instance)
        raise HealthError(
            f"{name} is no longer held by {instance}; its lease lapsed or"
            " another instance claimed it")
    conn.commit()


def release(conn, name: str, instance: str) -> bool:
    """Delete this instance's own claim on a clean stop (never another's).

    The delete names the instance as well as the name, so a stop can only
    release the claim the stopping process made. Returns whether a row went.
    """
    _require_name(name)
    row = conn.execute(
        "DELETE FROM health_claims WHERE name = %s AND instance = %s"
        " RETURNING name", (name, instance)).fetchone()
    conn.commit()
    if row is not None:
        _emit("health.released", name=name, instance=instance)
    return row is not None


def _served(stored: str, claimed_at: datetime, beat_at: datetime | None,
            now_s: float) -> str:
    """One claim's served state, derived from its claim and its heartbeat.

    A beat older than the lease is ``error`` — silence is never ready. Before
    the first beat the claim is ``starting``; after one, the state it reported
    is served, and a stored state outside the closed set is ``error``.
    """
    last = claimed_at if beat_at is None else beat_at
    if now_s - last.timestamp() > LEASE_S:
        return "error"
    if beat_at is None:
        return "starting"
    return stored if stored in STATES else "error"


def board(conn, *, now: float | None = None) -> dict:
    """The payload ``GET /api/health`` serves: every claim and what is not covered.

    Read-only. Each entry carries the claimant's ``name``, its ``instance``, the
    served ``state``, the ``lease`` it holds and the two instants the derivation
    reads. ``not_covered`` is the closed list of names no claim covers.
    """
    now_s = time.time() if now is None else float(now)
    claims = []
    for name, instance, stored, claimed_at, beat_at in conn.execute(
            _CLAIMS_SQL, (list(CLAIMANTS),)).fetchall():
        claims.append({
            "name": name,
            "instance": instance,
            "state": _served(stored, claimed_at, beat_at, now_s),
            "lease": LEASE_S,
            "claimed_at": _iso(claimed_at),
            "beat_at": _iso(beat_at),
        })
    return {"claims": claims, "not_covered": list(NOT_COVERED)}


class Heartbeat:
    """A service's claim and its 5 s beat, on short-lived connections.

    ``start()`` begins one daemon thread that renews the claim every
    :data:`HEARTBEAT_S`, opening the service's own role DSN for each beat and
    closing it again. A beat that finds the claim lapsed claims the name back;
    any failure is reported and the loop goes on, so a database outage or a
    live holder never stops the service. ``stop()`` releases the claim on a
    clean stop; an unclean stop is left to the lease.
    """

    def __init__(self, name: str, role: str, *, instance: str | None = None,
                 connect=None, interval: float = HEARTBEAT_S) -> None:
        _require_name(name)
        self.name = name
        self.role = role
        self.instance = instance_id() if instance is None else instance
        self.interval = float(interval)
        self._connect = connect or (lambda: connect_for(role))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._state = "ready"

    def connection(self):
        """One short-lived connection, closed when the block ends."""
        return self._open()

    @contextmanager
    def _open(self):
        connection = self._connect()
        try:
            yield connection
        finally:
            connection.close()

    def start(self) -> "Heartbeat":
        """Start the beat thread (once); a failed claim is retried by the loop."""
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._run, name=f"health-{self.name}", daemon=True)
            self._thread.start()
        return self

    def _run(self) -> None:
        while not self._stop.is_set():
            self._beat_once()
            self._stop.wait(self.interval)

    def _beat_once(self) -> None:
        try:
            with self._open() as connection:
                try:
                    beat(connection, self.name, self.instance,
                         state=self._state)
                except HealthError:
                    # The lease lapsed or the row is gone: this process is the
                    # one that should hold the name, so it claims it again.
                    claim(connection, self.name, self.instance)
        except Exception as error:
            _emit("health.beat_failed", name=self.name,
                  instance=self.instance,
                  error=f"{type(error).__name__}: {error}")

    def claim_failed(self, error: BaseException) -> None:
        """Report a startup claim that failed; the beat loop retries it."""
        _emit("health.claim_failed", name=self.name, instance=self.instance,
              error=f"{type(error).__name__}: {error}")

    def stop(self) -> None:
        """Stop the beat and release this instance's claim on a clean stop."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(1.0, self.interval))
        try:
            with self._open() as connection:
                release(connection, self.name, self.instance)
        except Exception as error:
            _emit("health.beat_failed", name=self.name,
                  instance=self.instance,
                  error=f"{type(error).__name__}: {error}")


def connect_for(role: str):
    """The module-level connection helper behind :class:`Heartbeat`'s default."""
    return connect(role)
