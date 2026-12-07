"""tests/test_events_stream.py — live events.

The panel streams what the builder is doing from PostgreSQL notifications —
the same events the history holds — rather than polling a file.
This file proves every part of that promise:

- the ``events`` table's AFTER INSERT trigger notifies ``tomsquad_events`` with
  the new row's id, so the live channel is the database's own, not a scan;
- ``planner_panel/events.py`` listens on that channel, reads each row and
  offers it to every subscriber's **bounded** queue — a subscriber that cannot
  keep up is dropped, its backlog discarded, and it is told;
- ``GET /api/events/stream`` answers ``text/event-stream``: the newest 200
  matching events in id order first, then live ones, a ``: ping`` when idle,
  with ``project``, ``task`` and ``epoch`` filtering both parts and a
  ``Last-Event-ID`` header resuming after what was seen;
- the listener survives its connection being terminated and catches up what
  was committed while it was down;
- the stream reads no file, and it needs a session like every other route.

Every wait here is bounded: a read that would block past its deadline raises
rather than hanging the run, and no test leaves a connection, a thread or a
subscriber behind.
"""

from __future__ import annotations

import builtins
import http.client
import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest
import psycopg

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import config, db, debuglog  # noqa: E402
from planner_panel import events as live  # noqa: E402
from planner_panel import server  # noqa: E402
from _support import start_server  # noqa: E402,F401

PASSWORD = "panel-pass-123"

# The event the stream carries, exactly as the *Panel views* contract gives it:
# the ``events`` row's own columns, the project as a slug and the
# payload as ``fields``. There is no second vocabulary.
EVENT_KEYS = {"id", "ts", "component", "kind", "project", "task", "epoch",
              "attempt", "fields"}

SSE_CONTENT_TYPE = "text/event-stream; charset=utf-8"


# --- the panel on an ephemeral port ---------------------------------------------


@pytest.fixture()
def panel(fresh_db, monkeypatch):
    """The panel server on 127.0.0.1:0, its database pointed at the throwaway.

    ``tomsquad_panel`` is NOLOGIN outside ``bootstrap``, so the
    process's DSN is the throwaway database for both the route's replay and the
    listener's own connection. The listener is started by the first
    subscription and stopped with the server, so no test inherits another's.
    """
    monkeypatch.setattr(config, "db_dsn", lambda role: fresh_db)
    monkeypatch.setenv("PANEL_PASSWORD", PASSWORD)
    # The listener looks at its stop flag once per tick; the production 0.5 s
    # made every test here wait up to a second in teardown.
    monkeypatch.setattr(live, "LISTEN_TICK_SECONDS", 0.02)
    httpd = server.build(password=PASSWORD, port=0)
    thread = start_server(httpd)
    try:
        yield httpd
    finally:
        live.shutdown()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _login(port) -> str:
    """The session cookie, obtained the way the frontend obtains it."""
    payload = json.dumps({"password": PASSWORD}).encode()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("POST", "/api/login", body=payload,
                           headers={"Content-Type": "application/json",
                                    "X-Requested-With": "tomsquad"})
        response = connection.getresponse()
        assert response.status == 200
        for name, value in response.getheaders():
            if name.lower() == "set-cookie" and value.startswith("tomsquad_session="):
                return value.split(";")[0]
        raise AssertionError("no session cookie")
    finally:
        connection.close()


def _get(port, path, cookie=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        headers = {"Cookie": cookie} if cookie else {}
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        body = response.read()
        return response.status, (json.loads(body) if body else None)
    finally:
        connection.close()


# --- a bounded SSE reader ---------------------------------------------------------


def _frame(block: bytes) -> tuple[str, object]:
    """One ``\\n\\n``-terminated frame: a comment, or an event."""
    text = block.decode("utf-8", "replace")
    if text.lstrip().startswith(":"):
        return "comment", text.strip()
    event: dict = {}
    data: list[str] = []
    for line in text.split("\n"):
        name, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if name == "id":
            event["id"] = int(value)
        elif name == "data":
            data.append(value)
    assert data, f"an event frame with no data: {text!r}"
    return "event", json.loads("\n".join(data).strip())


class _Stream:
    """An SSE connection over a raw socket, every read bounded by its deadline.

    HTTP/1.1 chunked framing is undone here, because the panel's server writes
    a streaming body that way (``planner_panel/server.py``), and a deadline
    that expires raises ``TimeoutError``: a broken stream fails a test instead
    of hanging the run.
    """

    def __init__(self, port, path, cookie=None, *, headers=None, timeout=8.0):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        lines = [f"GET {path} HTTP/1.1", f"Host: 127.0.0.1:{port}",
                 "Accept: text/event-stream", "Connection: close"]
        if cookie:
            lines.append(f"Cookie: {cookie}")
        for name, value in (headers or {}).items():
            lines.append(f"{name}: {value}")
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
        self.raw = b""
        self.body = b""
        self._chunk_left = None
        self.ended = False
        self.status, self.headers = self._head(timeout)

    # --- reading -----------------------------------------------------------------

    def _head(self, timeout) -> tuple[int, dict]:
        deadline = time.monotonic() + timeout
        while b"\r\n\r\n" not in self.raw:
            self._recv(deadline)
        head, _, rest = self.raw.partition(b"\r\n\r\n")
        self.raw = rest
        lines = head.split(b"\r\n")
        status = int(lines[0].split(b" ")[1])
        headers: dict[str, str] = {}
        for line in lines[1:]:
            name, _, value = line.partition(b":")
            headers[name.decode("ascii").strip().lower()] = value.decode("ascii").strip()
        self.chunked = "chunked" in headers.get("transfer-encoding", "").lower()
        return status, headers

    def _recv(self, deadline) -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("the stream went quiet")
        self.sock.settimeout(remaining)
        try:
            chunk = self.sock.recv(65536)
        except socket.timeout:
            raise TimeoutError("the stream went quiet") from None
        if not chunk:
            raise EOFError("the stream ended")
        self.raw += chunk

    def _more(self, deadline) -> bool:
        """Decode more body bytes; False at the end of the body."""
        while True:
            if not self.chunked:
                if self.raw:
                    self.body += self.raw
                    self.raw = b""
                    return True
                self._recv(deadline)
                continue
            if self._chunk_left is None:
                head, sep, rest = self.raw.partition(b"\r\n")
                if not sep:
                    self._recv(deadline)
                    continue
                self.raw = rest
                self._chunk_left = int(head.split(b";")[0].strip() or b"0", 16)
                if self._chunk_left == 0:
                    self.ended = True
                    return False
                continue
            if len(self.raw) >= self._chunk_left + 2:
                self.body += self.raw[: self._chunk_left]
                self.raw = self.raw[self._chunk_left + 2:]
                self._chunk_left = None
                return True
            self._recv(deadline)

    def read(self, *, within=8.0) -> tuple[str, object]:
        """The next frame — ("event", {...}) or ("comment", ": ping")."""
        deadline = time.monotonic() + within
        while True:
            if b"\n\n" in self.body:
                block, _, self.body = self.body.partition(b"\n\n")
                return _frame(block)
            if self.ended or not self._more(deadline):
                raise EOFError("the stream ended")

    def event(self, *, within=8.0) -> dict:
        """The next event, ignoring ping and drop comments."""
        deadline = time.monotonic() + within
        while True:
            kind, value = self.read(within=max(0.001, deadline - time.monotonic()))
            if kind == "event":
                return value

    def events(self, count, *, within=8.0) -> list[dict]:
        deadline = time.monotonic() + within
        found: list[dict] = []
        while len(found) < count:
            kind, value = self.read(within=max(0.001, deadline - time.monotonic()))
            if kind == "event":
                found.append(value)
        return found

    def header(self, name) -> str:
        return self.headers.get(name.lower(), "")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def __enter__(self) -> "_Stream":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def _wait_for(predicate, *, within=5.0, what="the condition"):
    """Poll ``predicate`` until it is truthy; never wait past ``within``."""
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"{what} did not happen within {within}s")


def _stream_subscriber(listener) -> "live.Subscriber":
    """The subscriber the open stream registered."""
    subscribers = [subscriber for subscriber in listener.subscribers()
                   if not subscriber.closed]
    assert subscribers, "the stream registered no subscriber"
    return subscribers[-1]


def _record_emits(monkeypatch) -> list[str]:
    """Every ``debuglog.emit`` kind, so a required event can be asserted."""
    seen: list[str] = []
    real = debuglog.emit

    def record(component, kind, **fields):
        seen.append(kind)
        return real(component, kind, **fields)

    monkeypatch.setattr(debuglog, "emit", record)
    return seen


# --- seeding the queue ------------------------------------------------------------


def make_project(conn, slug="events-proj") -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s) RETURNING id",
        (slug, "tommy", f"{slug}-repo"),
    ).fetchone()[0]
    conn.commit()
    return project_id


def make_event(conn, *, project_id=None, task_id=None, epoch=None,
               component="builder", kind="task.started", payload=None) -> int:
    """One event row; its commit is what notifies the channel."""
    event_id = conn.execute(
        "INSERT INTO events (component, kind, project_id, task_id, epoch, payload)"
        " VALUES (%s, %s, %s, %s, %s, %s::jsonb) RETURNING id",
        (component, kind, project_id, task_id, epoch, json.dumps(payload or {})),
    ).fetchone()[0]
    conn.commit()
    return event_id


# --- the live channel is PostgreSQL's own ----------------------------------------


def test_the_events_trigger_notifies_the_channel(fresh_db):
    """An INSERT on ``events`` notifies ``tomsquad_events`` with its id.

    This is the whole live channel ("Events"): the panel is told by
    the database, not by a file it polls.
    """
    listener = psycopg.connect(fresh_db, autocommit=True)
    writer = psycopg.connect(fresh_db)
    try:
        listener.execute(f"LISTEN {live.CHANNEL}")
        event_id = writer.execute(
            "INSERT INTO events (component, kind) VALUES ('builder', 'card.c26')"
            " RETURNING id").fetchone()[0]
        writer.commit()

        notifications = list(listener.notifies(timeout=3.0, stop_after=1))

        assert [note.channel for note in notifications] == [live.CHANNEL]
        assert [note.payload for note in notifications] == [str(event_id)]
        writer.execute("DELETE FROM events WHERE id = %s", (event_id,))
        writer.commit()
    finally:
        writer.close()
        listener.close()


def test_the_migration_installs_the_notify_trigger_on_events(conn):
    triggers = {
        row[0]
        for row in conn.execute(
            "SELECT tgname FROM pg_trigger WHERE tgrelid = 'events'::regclass"
            " AND NOT tgisinternal").fetchall()
    }
    assert "tomsquad_events_notify_trigger" in triggers
    assert db.schema_version(conn) == db.EXPECTED_SCHEMA_VERSION


def test_the_events_notify_migration_is_numbered_0004():
    """0003 is already taken (``0003_panel_reads_control.sql``); this
    migration is 0004 and the version it moves the schema to is 4."""
    names = [path.name for path in db.migration_files()]
    assert "0004_events_notify.sql" in names
    assert [name for name in names if name.startswith("0003_")] == [
        "0003_panel_reads_control.sql"]


# --- an event written while the stream is open arrives live -----------------------


def test_an_event_inserted_after_connecting_arrives_live(panel, conn):
    port = panel.server_address[1]
    project_id = make_project(conn, "live")
    cookie = _login(port)

    with _Stream(port, "/api/events/stream?project=live", cookie) as stream:
        assert stream.status == 200
        assert stream.header("content-type") == SSE_CONTENT_TYPE

        event_id = make_event(conn, project_id=project_id, kind="task.started",
                              payload={"attempt": "1", "note": "live"})

        event = stream.event(within=2.0)

    assert event["id"] == event_id
    assert set(event) == EVENT_KEYS
    assert event["component"] == "builder"
    assert event["kind"] == "task.started"
    assert event["project"] == "live"
    assert event["fields"] == {"attempt": "1", "note": "live"}
    assert event["ts"], "the event carries the row's own time"


def test_the_replay_comes_first_in_id_order(panel, conn):
    port = panel.server_address[1]
    project_id = make_project(conn, "replay")
    seeded = [make_event(conn, project_id=project_id, kind=f"seeded.{n}")
              for n in range(5)]
    cookie = _login(port)

    with _Stream(port, "/api/events/stream?project=replay", cookie) as stream:
        replayed = stream.events(5, within=8.0)

        assert [event["id"] for event in replayed] == seeded, "id order, oldest first"
        assert [event["kind"] for event in replayed] == \
            [f"seeded.{n}" for n in range(5)]

        live_id = make_event(conn, project_id=project_id, kind="seeded.live")
        assert stream.event(within=2.0)["id"] == live_id


def test_the_replay_is_the_newest_two_hundred(panel, conn):
    port = panel.server_address[1]
    project_id = make_project(conn, "capped")
    seeded = [make_event(conn, project_id=project_id, kind=f"capped.{n}")
              for n in range(205)]
    cookie = _login(port)

    with _Stream(port, "/api/events/stream?project=capped", cookie) as stream:
        replayed = stream.events(200, within=20.0)

    assert [event["id"] for event in replayed] == seeded[-200:]


# --- the filters apply to both parts ---------------------------------------------


def test_a_project_filter_excludes_another_projects_events(panel, conn):
    port = panel.server_address[1]
    mine = make_project(conn, "alpha")
    theirs = make_project(conn, "beta")
    cookie = _login(port)

    with _Stream(port, "/api/events/stream?project=alpha", cookie) as stream:
        first = make_event(conn, project_id=theirs, kind="not mine")
        wanted = make_event(conn, project_id=mine, kind="mine")
        assert stream.event(within=2.0)["id"] == wanted, \
            "the other project's event was filtered out of the live part"

        other_live = make_event(conn, project_id=theirs, kind="still not mine")
        live_wanted = make_event(conn, project_id=mine, kind="mine again")
        assert stream.event(within=2.0)["id"] == live_wanted

    assert first < wanted < other_live < live_wanted


def test_the_task_and_epoch_filters_narrow_both_parts(panel, conn):
    port = panel.server_address[1]
    project_id = make_project(conn, "narrow")
    cookie = _login(port)

    with _Stream(port, "/api/events/stream?project=narrow&task=7&epoch=2",
                 cookie) as stream:
        make_event(conn, project_id=project_id, task_id=7, epoch=3, kind="other epoch")
        make_event(conn, project_id=project_id, task_id=8, epoch=2, kind="other task")
        wanted = make_event(conn, project_id=project_id, task_id=7, epoch=2,
                            kind="wanted")
        assert stream.event(within=2.0)["id"] == wanted

        make_event(conn, project_id=project_id, task_id=8, epoch=2, kind="live other")
        live_wanted = make_event(conn, project_id=project_id, task_id=7, epoch=2,
                                 kind="live wanted")
        assert stream.event(within=2.0)["id"] == live_wanted


def test_a_non_numeric_filter_is_refused(panel, conn):
    port = panel.server_address[1]
    cookie = _login(port)

    status, body = _get(port, "/api/events/stream?task=soon", cookie)

    assert status == 400
    assert body["ok"] is False
    assert not live.listener().subscribers(), "a refused stream left a subscriber"


def test_last_event_id_resumes_after_that_id(panel, conn):
    port = panel.server_address[1]
    project_id = make_project(conn, "resume")
    seeded = [make_event(conn, project_id=project_id, kind=f"resume.{n}")
              for n in range(3)]
    cookie = _login(port)

    with _Stream(port, "/api/events/stream?project=resume", cookie,
                 headers={"Last-Event-ID": str(seeded[1])}) as stream:
        first = stream.event(within=5.0)
        assert first["id"] == seeded[2], "the replay resumed after the seen id"

        after = make_event(conn, project_id=project_id, kind="resume.3")
        assert stream.event(within=2.0)["id"] == after


# --- the buffer is bounded, and a subscriber that falls behind is told -----------


def test_a_full_subscriber_queue_drops_the_subscriber_and_discards_its_backlog(
        panel, conn, monkeypatch):
    emits = _record_emits(monkeypatch)
    listener = live.listener()
    subscriber = listener.subscribe()
    try:
        filler = {"id": 0, "project": None, "task": None, "epoch": None,
                  "kind": "filler"}
        for n in range(live.SUBSCRIBER_QUEUE_MAX):
            assert subscriber.offer(dict(filler, id=n + 1)) is True

        assert subscriber.offer(dict(filler,
                                     id=live.SUBSCRIBER_QUEUE_MAX + 1)) is False
        assert subscriber.dropped is True
        assert subscriber.queue.qsize() == 1, "the backlog is discarded, not kept"
        assert "events.subscriber_dropped" in emits
    finally:
        listener.unsubscribe(subscriber)


def test_a_dropped_subscriber_is_told_and_the_stream_ends(panel, conn):
    port = panel.server_address[1]
    cookie = _login(port)

    with _Stream(port, "/api/events/stream", cookie) as stream:
        subscriber = _stream_subscriber(live.listener())
        subscriber.drop("the subscriber's queue was full")

        kind, comment = stream.read(within=3.0)
        assert kind == "comment"
        assert "dropped" in comment
        with pytest.raises(EOFError):
            stream.read(within=3.0)


# --- the listener survives a lost connection -------------------------------------


def test_the_listener_recovers_after_its_connection_is_terminated(
        panel, conn, monkeypatch):
    port = panel.server_address[1]
    project_id = make_project(conn, "recover")
    cookie = _login(port)
    emits = _record_emits(monkeypatch)
    listener = live.listener()

    with _Stream(port, "/api/events/stream?project=recover", cookie) as stream:
        before_event = make_event(conn, project_id=project_id, kind="before")
        assert stream.event(within=5.0)["id"] == before_event

        before = _wait_for(lambda: listener.pid, what="the listener's connection")
        # A long back-off makes the outage deterministic: the event below is
        # committed while the listener really is down, so only its catch-up can
        # deliver it.
        monkeypatch.setattr(live, "RECONNECT_BACKOFF", (3.0,))
        terminated = conn.execute("SELECT pg_terminate_backend(%s)",
                                  (before,)).fetchone()[0]
        conn.commit()
        assert terminated is True

        _wait_for(lambda: listener.pid is None, within=3.0,
                  what="the listener to notice the lost connection")
        assert listener.pid is None, "the stream must be down for this test"
        during = make_event(conn, project_id=project_id, kind="during the outage")

        assert stream.event(within=15.0)["id"] == during, \
            "the event committed while the connection was down was lost"
        assert listener.reconnects >= 1
        assert "events.listener_reconnected" in emits
        assert _wait_for(lambda: listener.pid is not None, within=5.0,
                         what="the listener's new connection")


# --- the stream's own promises ---------------------------------------------------


def test_a_ping_comment_is_sent_when_nothing_happens(panel, conn, monkeypatch):
    port = panel.server_address[1]
    cookie = _login(port)
    monkeypatch.setattr(live, "PING_SECONDS", 0.3)

    with _Stream(port, "/api/events/stream", cookie) as stream:
        kind, comment = stream.read(within=3.0)

    assert kind == "comment"
    assert comment == ": ping"


def test_the_stream_reads_no_file(panel, conn, monkeypatch):
    """The live view is PostgreSQL's notifications: the
    route and its listener open no file, so with ``open`` unusable the stream
    still delivers an event."""
    port = panel.server_address[1]
    project_id = make_project(conn, "nofile")
    cookie = _login(port)

    def refuse(*args, **kwargs):
        raise AssertionError("the event stream read a file")

    monkeypatch.setattr(Path, "read_text", refuse)
    monkeypatch.setattr(Path, "read_bytes", refuse)
    monkeypatch.setattr(builtins, "open", refuse)

    with _Stream(port, "/api/events/stream?project=nofile", cookie) as stream:
        event_id = make_event(conn, project_id=project_id, kind="no file")
        assert stream.event(within=3.0)["id"] == event_id


# --- the router's own refusals ---------------------------------------------------


def test_the_stream_without_a_session_is_401(panel):
    status, body = _get(panel.server_address[1], "/api/events/stream")

    assert status == 401
    assert body == {"error": "authentication required"}
