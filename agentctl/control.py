"""agentctl/control.py — the control plane's own row and its waker.

The human's control of a project is **one row** — ``builder_control``, whose
``desired`` is ``running``, ``paused``, ``stopped`` or ``draining`` — written by
the panel and read by the builder *before every claim* and *before every Worker
attempt*. The loop claims only while it says ``running``; a Worker boundary
waits only while it says ``paused`` or ``stopped`` (:func:`holds`), so a
``draining`` project takes nothing new and finishes what it holds.
The two processes never call each other and never share a file: the
row is the order and PostgreSQL's own notification is the doorbell.

``desired()`` is the read. ``Waker`` is the doorbell's other end: one thread
with its own connection, ``LISTEN``ing on ``tomsquad_control``, setting a
``threading.Event`` per project id from the notification's payload, so a loop
that is waiting for a pause to lift wakes at once instead of on its next poll.
The row is the truth; the notification only shortens the wait, so a lost
notification costs a poll and never a wrong decision.
"""

from __future__ import annotations

import threading

import psycopg

from . import debuglog

COMPONENT = "control"

# The channel the panel notifies on and the builder listens to.
CONTROL_CHANNEL = "tomsquad_control"

# The four words the row may hold, and the one it holds without a row.
DESIRED = ("running", "paused", "stopped", "draining")
RUNNING = "running"
# Claim nothing more and let what runs finish: what a deploy asks for before
# it restarts the builder.
DRAINING = "draining"

# How long the listener thread waits after a dropped connection before it
# reconnects; short, because a notification missed here only costs a poll.
RECONNECT_SECONDS = 1.0
POLL_SECONDS = 0.25   # a loop's own poll while it waits for the pause to lift


def desired(conn, project_id: int) -> str:
    """The project's desired state, from the queue alone.

    ``running`` when there is no row — the schema's own default, and the only
    safe reading of "the human has said nothing". Any other value
    means the row could not be read, and a builder that cannot read its orders
    does not act on them.
    """
    row = conn.execute(
        "SELECT desired FROM builder_control WHERE project_id = %s",
        (project_id,),
    ).fetchone()
    conn.commit()
    if row is None or row[0] not in DESIRED:
        return RUNNING
    return row[0]


def holds(desired: str) -> bool:
    """Whether a claimed Task waits at its next Worker boundary.

    ``paused`` and ``stopped`` hold it there until the human says otherwise;
    ``draining`` does not, because a drain exists to let the Task finish.
    """
    return desired not in (RUNNING, DRAINING)


def notify(conn, project_id: int) -> None:
    """The panel's own statement: notify on the control channel.

    Issued as SQL on the panel's connection, never as a call to the builder:
    the notification is delivered to whoever is listening, and the panel does
    not need to know whether anyone is.
    """
    conn.execute("SELECT pg_notify(%s, %s)",
                 (CONTROL_CHANNEL, str(project_id)))
    conn.commit()


class Waker:
    """The listener: one thread, one connection, one Event per project.

    ``wait(project_id, timeout)`` returns as soon as a notification for that
    project arrived (or the timeout expired), whichever comes first. A dropped
    connection is not fatal: the thread reconnects and every waiter is released,
    so a loop falls back to its own poll until the listener is back.
    """

    def __init__(self, dsn: str, *, reconnect: float = RECONNECT_SECONDS) -> None:
        self.dsn = dsn
        self.reconnect = reconnect
        self._lock = threading.Lock()
        self._events: dict[int, threading.Event] = {}
        self._stop = threading.Event()
        self._connected = threading.Event()
        self._thread = threading.Thread(target=self._run, name="control-waker",
                                        daemon=True)

    # -- the thread's own life -------------------------------------------------

    def start(self) -> "Waker":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=5)

    @property
    def ready(self) -> bool:
        """Whether the listener has established its own connection."""
        return self._connected.is_set()

    @property
    def thread_alive(self) -> bool:
        return self._thread.is_alive()

    # -- the waiters -----------------------------------------------------------

    def event(self, project_id: int) -> threading.Event:
        with self._lock:
            return self._events.setdefault(int(project_id), threading.Event())

    def wait(self, project_id: int, timeout: float | None = None) -> bool:
        """Wait for this project's notification; ``False`` when none arrived.

        The Event is cleared *before* the wait, and never after it: an Event
        left set would make every later wait return at once, and a loop waiting
        for a pause to lift would spin instead of sleeping. Clearing first is
        lossless because the notification is only the doorbell — a caller reads
        the row before it waits, so a note delivered before the clear is already
        reflected in the truth that caller holds.
        """
        if timeout is None:
            timeout = POLL_SECONDS
        event = self.event(project_id)
        event.clear()
        return event.wait(timeout)

    def _set(self, project_id: int) -> None:
        with self._lock:
            self._events.setdefault(int(project_id), threading.Event()).set()

    def _release_all(self) -> None:
        """Release every waiter: the listener is down, so polling resumes."""
        with self._lock:
            events = list(self._events.values())
        for event in events:
            event.set()

    # -- the thread itself -----------------------------------------------------

    def _run(self) -> None:
        while not self._stop.is_set():
            connection = None
            try:
                connection = psycopg.connect(self.dsn, autocommit=True)
                connection.execute(f'LISTEN "{CONTROL_CHANNEL}"')
                self._connected.set()
                debuglog.emit(COMPONENT, "control.listening",
                              channel=CONTROL_CHANNEL)
                while not self._stop.is_set():
                    notes = list(connection.notifies(timeout=POLL_SECONDS))
                    for note in notes:
                        self._on_note(note)
            except psycopg.Error as error:
                debuglog.emit(COMPONENT, "control.listener_lost",
                              channel=CONTROL_CHANNEL,
                              error=f"{type(error).__name__}: {error}")
            except Exception as error:  # never let the listener die silently
                debuglog.emit(COMPONENT, "control.listener_crashed",
                              channel=CONTROL_CHANNEL,
                              error=f"{type(error).__name__}: {error}")
            finally:
                self._connected.clear()
                if connection is not None:
                    try:
                        connection.close()
                    except psycopg.Error:
                        pass
            self._release_all()
            if self._stop.wait(self.reconnect):
                return

    def _on_note(self, note) -> None:
        try:
            project_id = int(note.payload)
        except (TypeError, ValueError):
            debuglog.emit(COMPONENT, "control.payload_ignored",
                          channel=CONTROL_CHANNEL, payload=str(note.payload))
            return
        self._set(project_id)
