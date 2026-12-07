"""planner_panel/events.py — the panel's live event listener.

One listener thread per panel process. It holds its own
connection, ``LISTEN``s on ``tomsquad_events`` — the channel the ``events``
table's AFTER INSERT trigger notifies on (``agentctl/migrations/0004_events_notify.sql``)
— and for each notification reads the row and offers it to every subscriber.
The browser's stream (``planner_panel/routes/events.py``) is served from those
subscriber queues.

**Notifications, never a file.** Nothing here polls: the listener blocks in
PostgreSQL's own ``notifies()`` and wakes when a transaction commits. **One
vocabulary.** What it reads is the ``events`` row itself, in the shape
``agentctl/history.py`` reads it and the *Panel views* contract gives it; a
notification carries an id and nothing else. **Bounded.** Each subscriber's
queue holds at most ``SUBSCRIBER_QUEUE_MAX`` events; a subscriber that cannot
keep up is dropped — its backlog discarded and the stream told — so a slow
browser can never make the panel grow without limit.

A lost connection is not fatal: the listener re-establishes it with back-off,
emits ``events.listener_reconnected``, and catches each subscriber up from the
last event it was offered, so an event committed while the connection was down
is delivered rather than lost.

Every emit failure is the sink's business, never the listener's: an event that cannot be recorded never stops a notification being
delivered.
"""

from __future__ import annotations

import json
import queue as queue_mod
import threading
import time

from agentctl import db, debuglog

COMPONENT = "panel"

# The channel the events trigger notifies on; the id is the whole payload.
CHANNEL = "tomsquad_events"

# One subscriber's queue: past this many undelivered events it is dropped.
SUBSCRIBER_QUEUE_MAX = 1000

# The newest events replayed on connect, and the page size of a catch-up.
REPLAY_LIMIT = 200

# A comment frame when nothing is happening, so a dead peer is noticed.
PING_SECONDS = 15.0

# How long one listen waits before the loop looks at its stop flag again.
LISTEN_TICK_SECONDS = 0.5

# How long a stream waits for the listener's first connection before it serves
# the replay anyway; the listener keeps trying either way.
CONNECT_TIMEOUT_SECONDS = 5.0

# Back-off between reconnect attempts, in order, the last value repeating.
RECONNECT_BACKOFF = (0.1, 0.2, 0.5, 1.0, 2.0, 5.0)

# How many pages a catch-up may read after a reconnect (10 000 events at the
# default page size) before it leaves the rest to the live notification.
CATCH_UP_ROUNDS = 50

# Putting this on a subscriber's queue ends its stream: the subscriber is gone.
DROP = object()

_SELECT = (
    "SELECT e.id, e.created_at, e.component, e.kind, p.slug, e.task_id,"
    " e.epoch, e.attempt_id, e.payload"
    " FROM events e LEFT JOIN projects p ON p.id = e.project_id"
)


def _shape(row) -> dict:
    """One event, exactly as the *Panel views* contract gives it."""
    (event_id, created_at, component, kind, slug, task_id, epoch, attempt_id,
     payload) = row
    return {
        "id": event_id,
        "ts": created_at.isoformat(),
        "component": component,
        "kind": kind,
        "project": slug,
        "task": task_id,
        "epoch": epoch,
        "attempt": attempt_id,
        "fields": payload or {},
    }


def read_events(connection, *, project=None, task=None, epoch=None, after=0,
                limit=REPLAY_LIMIT, newest_first=True) -> list[dict]:
    """Matching events after ``after``, in id order (oldest first).

    ``newest_first`` reads the newest ``limit`` and returns them ascending —
    the replay — while a catch-up reads forward from ``after``. Every filter is
    the caller's own ``project`` slug, Task and epoch. The caller owns the
    transaction: the listener's connection is autocommit, and a route's is
    closed when its request ends.
    """
    where = ["e.id > %s"]
    params: list = [after]
    if project is not None:
        where.append("p.slug = %s")
        params.append(project)
    if task is not None:
        where.append("e.task_id = %s")
        params.append(task)
    if epoch is not None:
        where.append("e.epoch = %s")
        params.append(epoch)
    order = "e.id DESC" if newest_first else "e.id ASC"
    sql = f"{_SELECT} WHERE {' AND '.join(where)} ORDER BY {order} LIMIT %s"
    params.append(limit)

    events = [_shape(row) for row in connection.execute(sql, tuple(params)).fetchall()]
    if newest_first:
        events.reverse()
    return events


def read_event(connection, event_id) -> dict | None:
    """One event by id, or ``None`` when the row is gone."""
    row = connection.execute(f"{_SELECT} WHERE e.id = %s", (event_id,)).fetchone()
    return None if row is None else _shape(row)


def replay(connection, *, project=None, task=None, epoch=None, after=0) -> list[dict]:
    """The newest ``REPLAY_LIMIT`` matching events after ``after``, ascending."""
    return read_events(connection, project=project, task=task, epoch=epoch,
                       after=after, limit=REPLAY_LIMIT, newest_first=True)


class Subscriber:
    """One browser's bounded queue, and the filter it asked the panel for."""

    def __init__(self, *, project=None, task=None, epoch=None):
        self.project = project
        self.task = task
        self.epoch = epoch
        self.queue: queue_mod.Queue = queue_mod.Queue(maxsize=SUBSCRIBER_QUEUE_MAX)
        self.dropped = False
        self.closed = False
        self.reason = "the subscriber's queue was full"
        # The highest event id the listener has offered this subscriber, so a
        # reconnect can catch it up from where it really stopped.
        self.last_seen = 0

    def matches(self, event) -> bool:
        """Whether this subscriber's filters take the event."""
        if self.project is not None and event.get("project") != self.project:
            return False
        if self.task is not None and event.get("task") != self.task:
            return False
        if self.epoch is not None and event.get("epoch") != self.epoch:
            return False
        return True

    def offer(self, event) -> bool:
        """Offer one event; ``False`` when the subscriber has been dropped.

        A subscriber past its bound is dropped rather than waited for, and the
        drop is an event of the system's own vocabulary — never silence.
        """
        if self.dropped or self.closed:
            return False
        last_seen = event.get("id") or 0
        if last_seen > self.last_seen:
            self.last_seen = last_seen
        if not self.matches(event):
            return True
        try:
            self.queue.put_nowait(event)
            return True
        except queue_mod.Full:
            self.drop("the subscriber's queue was full")
            debuglog.emit(COMPONENT, "events.subscriber_dropped",
                          reason=self.reason, buffer=SUBSCRIBER_QUEUE_MAX,
                          last_seen=self.last_seen)
            return False

    def drop(self, reason: str) -> None:
        """Discard the backlog and put the terminal sentinel where the stream
        sees it, so a dropped subscriber is told and its memory is freed."""
        if self.dropped or self.closed:
            return
        self.dropped = True
        self.reason = reason
        while True:
            try:
                self.queue.get_nowait()
            except queue_mod.Empty:
                break
        try:
            self.queue.put_nowait(DROP)
        except queue_mod.Full:  # pragma: no cover — the only producer is here
            pass


class Listener:
    """The panel's one listener: its connection, its thread, its subscribers.

    ``connect`` is ``db.connect("panel")`` by default — the panel's own role,
    which may read ``events`` — and is a parameter so the tests can point
    it at a throwaway database.
    """

    def __init__(self, *, connect=None):
        self._connect = connect or (lambda: db.connect("panel"))
        self._lock = threading.Lock()
        self._subscribers: list[Subscriber] = []
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._stopped = True
        self._pid: int | None = None
        self.reconnects = 0

    # --- the subscriber side -------------------------------------------------

    def subscribe(self, *, project=None, task=None, epoch=None) -> Subscriber:
        """A new subscriber, and the listener started if it was not."""
        subscriber = Subscriber(project=project, task=task, epoch=epoch)
        with self._lock:
            self._subscribers.append(subscriber)
        self.start()
        return subscriber

    def unsubscribe(self, subscriber) -> None:
        with self._lock:
            if subscriber in self._subscribers:
                self._subscribers.remove(subscriber)
        subscriber.closed = True

    def subscribers(self) -> list[Subscriber]:
        with self._lock:
            return list(self._subscribers)

    # --- the listener side ---------------------------------------------------

    @property
    def pid(self) -> int | None:
        """The backend pid of the listener's live connection, or ``None``."""
        with self._lock:
            return self._pid

    def ready(self) -> bool:
        return self._ready.is_set()

    def wait_ready(self, timeout=CONNECT_TIMEOUT_SECONDS) -> bool:
        """Whether the listener is listening, within ``timeout``."""
        return self._ready.wait(timeout)

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopped = False
            self._thread = threading.Thread(target=self._run,
                                            name="panel-events-listener",
                                            daemon=True)
            self._thread.start()

    def stop(self, *, wait=5.0) -> None:
        """Stop the thread and end every stream it was serving."""
        with self._lock:
            self._stopped = True
            thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=wait)
        for subscriber in self.subscribers():
            subscriber.drop("the listener stopped")
        with self._lock:
            self._subscribers = []
            self._pid = None
        self._ready.clear()

    # --- the thread ----------------------------------------------------------

    def _run(self) -> None:
        failures = 0
        connected_before = False
        while not self._stopped:
            connection = None
            try:
                connection = self._connect()
                connection.autocommit = True
                connection.execute(f"LISTEN {CHANNEL}")
                self._connected(connection)
                if connected_before:
                    self.reconnects += 1
                    debuglog.emit(COMPONENT, "events.listener_reconnected",
                                  attempt=failures + 1)
                    self._catch_up(connection)
                else:
                    debuglog.emit(COMPONENT, "events.listener_started",
                                  channel=CHANNEL)
                connected_before = True
                failures = 0
                self._follow(connection)
            except Exception as error:  # a lost connection, not a crash
                if self._stopped:
                    break
                failures += 1
                delay = _backoff(failures)
                debuglog.emit(COMPONENT, "events.listener_unavailable",
                              error=f"{type(error).__name__}: {error}",
                              retry_in_s=delay)
                self._disconnected()
                self._sleep(delay)
            finally:
                if connection is not None:
                    try:
                        connection.close()
                    except Exception:  # already gone
                        pass
        self._disconnected()
        self._ready.clear()

    def _connected(self, connection) -> None:
        with self._lock:
            self._pid = connection.info.backend_pid
        self._ready.set()

    def _disconnected(self) -> None:
        self._ready.clear()
        with self._lock:
            self._pid = None

    def _follow(self, connection) -> None:
        """Deliver notifications until the connection dies or we are stopped.

        ``notifies()`` holds the connection's lock (a plain ``threading.Lock``,
        not a re-entrant one) while it yields, so the batch is collected
        *first* and the rows are read afterwards: running a query inside the
        generator deadlocks this thread with no error and no timeout.
        """
        while not self._stopped:
            payloads = [notify.payload
                        for notify in connection.notifies(
                            timeout=LISTEN_TICK_SECONDS, stop_after=1)]
            for payload in payloads:
                if self._stopped:
                    return
                self._deliver(connection, payload)

    def _deliver(self, connection, payload) -> None:
        try:
            event_id = int(payload)
        except (TypeError, ValueError):  # not our channel's shape; ignore
            return
        event = read_event(connection, event_id)
        if event is None:
            return  # the row is gone (rolled back, or truncated)
        for subscriber in self.subscribers():
            subscriber.offer(event)

    def _catch_up(self, connection) -> None:
        """Everything committed while the connection was down.

        Each subscriber is read forward from the last event it was offered, so
        a lost connection loses no event; the page size and the round cap keep
        the work bounded.
        """
        for subscriber in self.subscribers():
            for _ in range(CATCH_UP_ROUNDS):
                if subscriber.dropped or subscriber.closed:
                    break
                events = read_events(connection, project=subscriber.project,
                                     task=subscriber.task,
                                     epoch=subscriber.epoch,
                                     after=subscriber.last_seen,
                                     limit=REPLAY_LIMIT, newest_first=False)
                for event in events:
                    subscriber.offer(event)
                if len(events) < REPLAY_LIMIT:
                    break

    def _sleep(self, seconds: float) -> None:
        """A back-off that a stop request interrupts."""
        deadline = time.monotonic() + seconds
        while not self._stopped:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.1, remaining))


def _backoff(attempt: int) -> float:
    if not RECONNECT_BACKOFF:
        return 0.0
    index = min(max(attempt, 1), len(RECONNECT_BACKOFF)) - 1
    return RECONNECT_BACKOFF[index]


# --- the frames a browser reads ------------------------------------------------


def _frame(event: dict) -> bytes:
    return f"id: {event['id']}\ndata: {json.dumps(event, default=str)}\n\n".encode()


def stream(listener: Listener, subscriber: Subscriber, replayed: list[dict],
           *, ping_seconds: float | None = None):
    """The SSE body: ``replayed`` first, then live events, ``: ping`` when idle.

    The subscriber is removed however the stream ends — a client that hangs up
    (the server's write fails and this generator is closed), a drop, or the
    listener stopping — so no subscriber outlives its browser.
    """
    try:
        yield from _frames(subscriber, replayed, ping_seconds=ping_seconds)
    finally:
        listener.unsubscribe(subscriber)


def _frames(subscriber: Subscriber, replayed: list[dict],
            *, ping_seconds: float | None = None):
    sent = 0
    for event in replayed:
        sent = max(sent, event["id"])
        yield _frame(event)

    ping = PING_SECONDS if ping_seconds is None else ping_seconds
    while True:
        if subscriber.dropped:
            yield f": dropped: {subscriber.reason}\n\n".encode()
            return
        try:
            item = subscriber.queue.get(timeout=ping)
        except queue_mod.Empty:
            yield b": ping\n\n"
            continue
        if item is DROP:
            yield f": dropped: {subscriber.reason}\n\n".encode()
            return
        event = item
        if (event.get("id") or 0) <= sent:
            continue  # already sent by the replay, or caught up twice
        sent = event["id"]
        yield _frame(event)


# --- the process's one listener ------------------------------------------------


_LISTENER: Listener | None = None
_LISTENER_LOCK = threading.Lock()


def listener() -> Listener:
    """The panel process's one listener, built on first use and started by the
    first subscription."""
    global _LISTENER
    with _LISTENER_LOCK:
        if _LISTENER is None:
            _LISTENER = Listener()
        return _LISTENER


def shutdown(*, wait=5.0) -> None:
    """Stop the process's listener; the next ``listener()`` builds a new one."""
    global _LISTENER
    with _LISTENER_LOCK:
        current, _LISTENER = _LISTENER, None
    if current is not None:
        current.stop(wait=wait)
