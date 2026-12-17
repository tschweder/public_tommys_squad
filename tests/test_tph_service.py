"""tests/test_tph_service.py — the tph service, and the panel's
proxy to it.

TPH runs as its
own sealed service: the application image, its own command, the Planner's
database role, no published port, no Docker socket, a read-only root,
``prompts/`` and ``profiles/`` read-only, on the ``tomsquad`` network and the
``tomsquad-arch`` network the Structurizr service is on (``test_compose_shape.
py``'s own cases cover that shape). Its API is the *TPH* contract's own routes:
sessions, events, a server-sent event stream, messages, answers and archive.
It has no login of its own: every route but ``/health``
requires ``X-TPH-Token``, the value of ``TPH_PANEL_TOKEN``, and the panel
forwards a request only with a valid panel session, under ``/tph/``, with each
streamed event passed on as it arrives.

This file is in two halves:

- **TPH itself** (``agentctl.tph.server``), run in a thread against a real
  throwaway database and a scripted :class:`FakeModel`: creating a session,
  starting a turn from a message and from an answer, each in a worker thread
  that returns to the caller at once, a concurrent second message refused
  ``409``, the event list and the live stream in ``seq`` order, archiving, and
  the token check on every route but ``/health``.
- **The panel's ``/tph/`` proxy** (``planner_panel.proxy``), against a fake raw
  TCP upstream standing in for TPH exactly as the deleted harness's proxy test
  once stood one in: no panel session is ``401`` and TPH is never called; a
  session reaches TPH with ``X-TPH-Token`` and without the panel's own cookie;
  a streamed frame reaches the client before the upstream finishes.
"""

from __future__ import annotations

import http.client
import json
import socket
import sys
import threading
import time
import uuid
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from _support import start_server  # noqa: E402,F401

from agentctl import debuglog  # noqa: E402
from agentctl.agent.model import ModelClient  # noqa: E402
from agentctl.endpoints import Endpoint, Provider  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from agentctl.tph import server as tph_server  # noqa: E402
from agentctl.tph import sessions  # noqa: E402

from planner_panel import proxy as panel_proxy  # noqa: E402
from planner_panel import server as panel_server  # noqa: E402

TOKEN = "c189-tph-token"


# ---------------------------------------------------------------------------
# Helpers shared by both halves
# ---------------------------------------------------------------------------


def make_project(conn, slug: str) -> int:
    """Owner-role setup: tomsquad_planner has no INSERT on projects."""
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]


def _done(message: str) -> dict:
    """A reply that hands ``message`` to the owner: the call a turn ends with."""
    return _reply(tool_calls=[{"name": "reply", "arguments": {"message": message}}])


#: The events one step that ends with ``reply`` appends.
REPLIED = ["assistant", "tool_call", "tool_result"]


def _reply(content="", tool_calls=None, usage=None):
    return {"content": content, "tool_calls": tool_calls or [],
            "usage": usage or {"prompt_tokens": 10, "completion_tokens": 5}}


def _provider(base_url: str) -> Provider:
    return Provider(name="fake", api="openai-chat", base_url=base_url,
                    api_key_env="", thinking_format="none", levels=None,
                    temperature="never", tool_choice=True, passback="none")


def _endpoint(base_url: str, model: str = "fake-model") -> Endpoint:
    return Endpoint(profile="planner", provider=_provider(base_url),
                    base_url=None, model=model, api_key_env="",
                    temperature=None, reasoning=None, context_window=None,
                    version="v1")


# A Planner profile dict, short on purpose.
PROFILE = {"role": "planner", "tools": ["planner"], "max_steps": 10,
           "deadline_s": 20}


def wait_until(predicate, *, timeout: float = 5.0, what: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(f"the {what} never happened within {timeout}s")


# ===========================================================================
# PART ONE — agentctl.tph.server, against a real database
# ===========================================================================


@pytest.fixture
def planner_conn_factory(fresh_db):
    """A factory opening the Planner's own role on the throwaway database —
    the role TPH runs as in production."""

    def factory():
        connection = psycopg.connect(fresh_db)
        connection.execute("SET ROLE tomsquad_planner")
        connection.commit()
        return connection

    return factory


class TPH:
    """One real ``agentctl.tph.server`` on an ephemeral loopback port."""

    def __init__(self, *, conn_factory, token=TOKEN, client=None,
                 endpoint_for=None, profile=None, prompt_path=None):
        self.httpd = tph_server.build(
            token=token, conn_factory=conn_factory, client=client,
            endpoint_for=endpoint_for, profile=profile or PROFILE,
            prompt_path=prompt_path or _fixture_prompt(), bind="127.0.0.1",
            port=0)
        self.port = self.httpd.server_address[1]
        self.thread = start_server(self.httpd)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def request(self, method, path, *, body=None, token=TOKEN, timeout=10):
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers[tph_server.TOKEN_HEADER] = token
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            return response.status, _maybe_json(raw)
        finally:
            connection.close()


def _maybe_json(raw: bytes):
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        return raw


_PROMPT_FIXTURE = ROOT / "prompts" / "planner.md"


def _fixture_prompt():
    """The real prompt: no throwaway file needed for these tests."""
    return _PROMPT_FIXTURE


@pytest.fixture()
def tph_servers():
    made: list[TPH] = []

    def make(**kwargs) -> TPH:
        instance = TPH(**kwargs)
        made.append(instance)
        return instance

    yield make
    for instance in made:
        instance.close()


# ---------------------------------------------------------------------------
# POST /sessions, GET /sessions
# ---------------------------------------------------------------------------


def test_post_sessions_creates_a_session(conn, planner_conn_factory, tph_servers):
    make_project(conn, "trivia-game")
    conn.commit()
    server = tph_servers(conn_factory=planner_conn_factory)

    status, answer = server.request(
        "POST", "/sessions",
        body=json.dumps({"project": "trivia-game", "title": "a session"}).encode())

    assert status == 200
    assert uuid.UUID(answer["id"])  # a real uuid


def test_post_sessions_with_an_unknown_project_is_400(conn, planner_conn_factory,
                                                       tph_servers):
    server = tph_servers(conn_factory=planner_conn_factory)

    status, answer = server.request(
        "POST", "/sessions",
        body=json.dumps({"project": "no-such-project", "title": "t"}).encode())

    assert status == 400
    assert "no-such-project" in answer["error"]


def test_post_sessions_requires_project_and_title(conn, planner_conn_factory,
                                                   tph_servers):
    make_project(conn, "trivia-game")
    conn.commit()
    server = tph_servers(conn_factory=planner_conn_factory)

    missing_title = server.request(
        "POST", "/sessions", body=json.dumps({"project": "trivia-game"}).encode())
    missing_project = server.request(
        "POST", "/sessions", body=json.dumps({"title": "t"}).encode())

    assert missing_title[0] == 400
    assert missing_project[0] == 400


def test_get_sessions_lists_every_session_newest_first(conn, planner_conn_factory,
                                                        tph_servers):
    make_project(conn, "trivia-game")
    conn.commit()
    server = tph_servers(conn_factory=planner_conn_factory)

    first = server.request(
        "POST", "/sessions",
        body=json.dumps({"project": "trivia-game", "title": "first"}).encode())[1]["id"]
    second = server.request(
        "POST", "/sessions",
        body=json.dumps({"project": "trivia-game", "title": "second"}).encode())[1]["id"]

    status, answer = server.request("GET", "/sessions")

    assert status == 200
    ids = [row["id"] for row in answer["sessions"]]
    assert ids == [second, first]
    assert answer["sessions"][0]["project"] == "trivia-game"
    assert answer["sessions"][0]["title"] == "second"
    assert answer["sessions"][0]["archived_at"] is None


# ---------------------------------------------------------------------------
# POST /sessions/<id>/messages starts a turn and returns at once
# ---------------------------------------------------------------------------


def test_post_messages_starts_a_turn_and_returns_at_once(conn, planner_conn_factory,
                                                          tph_servers):
    make_project(conn, "trivia-game")
    conn.commit()
    server = tph_servers(conn_factory=planner_conn_factory)
    session_id = server.request(
        "POST", "/sessions",
        body=json.dumps({"project": "trivia-game", "title": "t"}).encode())[1]["id"]

    released = threading.Event()

    def responder(request):
        released.wait(timeout=10)  # the request is still "in flight"
        return _done("done")

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        server2 = tph_servers(conn_factory=planner_conn_factory,
                              endpoint_for=lambda: endpoint)
        status, answer = server2.request(
            "POST", f"/sessions/{session_id}/messages",
            body=json.dumps({"content": "what's on the board?"}).encode())
        assert status == 200
        assert answer == {"ok": True}

        probe = planner_conn_factory()
        try:
            wait_until(lambda: len(sessions.events(probe, session_id)) >= 1,
                      what="the user event to be appended")
            # "returns at once": the HTTP response already arrived above, and
            # the model has still not answered — the turn is still in flight.
            assert [row["kind"] for row in sessions.events(probe, session_id)] == ["user"]
        finally:
            probe.close()

        # Let the model answer, and wait for the turn to finish *while the
        # fake is still alive* — stopping it first would race the in-flight
        # response against the fake's own shutdown.
        released.set()
        probe = planner_conn_factory()
        try:
            wait_until(lambda: [row["kind"] for row in sessions.events(probe, session_id)]
                       == ["user", *REPLIED],
                      what="the turn to finish", timeout=10)
        finally:
            probe.close()
    finally:
        released.set()
        fake.stop()


def test_a_second_message_while_a_turn_runs_is_409(conn, planner_conn_factory,
                                                    tph_servers):
    make_project(conn, "trivia-game")
    conn.commit()

    released = threading.Event()
    entered = threading.Event()

    def responder(request):
        entered.set()
        released.wait(timeout=10)
        return _done("done")

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        server = tph_servers(conn_factory=planner_conn_factory,
                             endpoint_for=lambda: endpoint)
        session_id = server.request(
            "POST", "/sessions",
            body=json.dumps({"project": "trivia-game", "title": "t"}).encode())[1]["id"]

        first = server.request(
            "POST", f"/sessions/{session_id}/messages",
            body=json.dumps({"content": "go"}).encode())
        assert first[0] == 200
        assert entered.wait(timeout=5), "the model was never asked"

        second = server.request(
            "POST", f"/sessions/{session_id}/messages",
            body=json.dumps({"content": "go again"}).encode())
        assert second[0] == 409

        # Let the first turn finish *while the fake is still alive* — the
        # same ordering test_post_messages_starts_a_turn_and_returns_at_once
        # depends on, for the same reason.
        released.set()
        probe = planner_conn_factory()
        try:
            wait_until(lambda: [row["kind"] for row in sessions.events(probe, session_id)]
                       == ["user", *REPLIED],
                      what="the first turn to finish", timeout=10)
            # the refused second call appended no event of its own
            kinds = [row["kind"] for row in sessions.events(probe, session_id)]
            assert kinds.count("user") == 1
        finally:
            probe.close()
    finally:
        released.set()
        fake.stop()


def test_a_second_message_after_the_turn_finished_is_accepted(
        conn, planner_conn_factory, tph_servers):
    """The running flag is released once the turn is over."""
    make_project(conn, "trivia-game")
    conn.commit()

    def responder(request):
        return _done("done")

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        server = tph_servers(conn_factory=planner_conn_factory,
                             endpoint_for=lambda: endpoint)
        session_id = server.request(
            "POST", "/sessions",
            body=json.dumps({"project": "trivia-game", "title": "t"}).encode())[1]["id"]

        first = server.request(
            "POST", f"/sessions/{session_id}/messages",
            body=json.dumps({"content": "go"}).encode())
        assert first[0] == 200

        probe = planner_conn_factory()
        try:
            wait_until(lambda: [row["kind"] for row in sessions.events(probe, session_id)]
                       == ["user", *REPLIED], what="the first turn to finish")
        finally:
            probe.close()

        second = server.request(
            "POST", f"/sessions/{session_id}/messages",
            body=json.dumps({"content": "go again"}).encode())
        assert second[0] == 200

        # Wait for the second turn's own thread to finish before the fake
        # stops — otherwise it retries against a dead endpoint, holding its
        # database connection open for the whole backoff.
        probe = planner_conn_factory()
        try:
            wait_until(lambda: [row["kind"] for row in sessions.events(probe, session_id)]
                       == ["user", *REPLIED, "user", *REPLIED],
                      what="the second turn to finish")
        finally:
            probe.close()
    finally:
        fake.stop()


def test_messages_requires_content(conn, planner_conn_factory, tph_servers):
    make_project(conn, "trivia-game")
    conn.commit()
    server = tph_servers(conn_factory=planner_conn_factory)
    session_id = server.request(
        "POST", "/sessions",
        body=json.dumps({"project": "trivia-game", "title": "t"}).encode())[1]["id"]

    status, answer = server.request(
        "POST", f"/sessions/{session_id}/messages", body=json.dumps({}).encode())

    assert status == 400
    assert "content" in answer["error"]


def test_messages_to_an_unknown_session_is_404(conn, planner_conn_factory, tph_servers):
    server = tph_servers(conn_factory=planner_conn_factory)

    status, answer = server.request(
        "POST", f"/sessions/{uuid.uuid4()}/messages",
        body=json.dumps({"content": "go"}).encode())

    assert status == 404


def test_messages_to_a_malformed_session_id_is_404(conn, planner_conn_factory,
                                                    tph_servers):
    server = tph_servers(conn_factory=planner_conn_factory)

    status, answer = server.request(
        "POST", "/sessions/not-a-uuid/messages",
        body=json.dumps({"content": "go"}).encode())

    assert status == 404


# ---------------------------------------------------------------------------
# POST /sessions/<id>/answers resumes a turn that asked
# ---------------------------------------------------------------------------


def test_post_answers_resumes_a_turn_that_asked(conn, planner_conn_factory,
                                                tph_servers):
    make_project(conn, "trivia-game")
    conn.commit()

    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        if responder.n == 1:
            return _reply(tool_calls=[{
                "name": "ask_user_question",
                "arguments": {"questions": [
                    {"id": "model-choice", "question": "cheap or fast?"}]},
            }])
        return _done("thanks, filing it now")

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        profile = {"role": "planner", "tools": ["planner", "ask_user_question"],
                  "max_steps": 10, "deadline_s": 20}
        server = tph_servers(conn_factory=planner_conn_factory,
                             endpoint_for=lambda: endpoint, profile=profile)
        session_id = server.request(
            "POST", "/sessions",
            body=json.dumps({"project": "trivia-game", "title": "t"}).encode())[1]["id"]

        first = server.request(
            "POST", f"/sessions/{session_id}/messages",
            body=json.dumps({"content": "which model?"}).encode())
        assert first[0] == 200

        probe = planner_conn_factory()
        try:
            wait_until(lambda: [row["kind"] for row in sessions.events(probe, session_id)]
                       == ["user", "assistant", "question"],
                      what="the question to be asked")
            call_id = [row for row in sessions.events(probe, session_id)
                      if row["kind"] == "question"][0]["payload"]["id"]
        finally:
            probe.close()

        answered = server.request(
            "POST", f"/sessions/{session_id}/answers",
            body=json.dumps({"id": call_id, "content": "cheap"}).encode())
        assert answered[0] == 200

        probe = planner_conn_factory()
        try:
            wait_until(lambda: [row["kind"] for row in sessions.events(probe, session_id)]
                       == ["user", "assistant", "question", "answer", *REPLIED],
                      what="the second turn to finish")
        finally:
            probe.close()
    finally:
        fake.stop()


def test_answers_requires_id_and_content(conn, planner_conn_factory, tph_servers):
    make_project(conn, "trivia-game")
    conn.commit()
    server = tph_servers(conn_factory=planner_conn_factory)
    session_id = server.request(
        "POST", "/sessions",
        body=json.dumps({"project": "trivia-game", "title": "t"}).encode())[1]["id"]

    missing_id = server.request(
        "POST", f"/sessions/{session_id}/answers",
        body=json.dumps({"content": "x"}).encode())
    missing_content = server.request(
        "POST", f"/sessions/{session_id}/answers",
        body=json.dumps({"id": "call_1_0"}).encode())

    assert missing_id[0] == 400
    assert missing_content[0] == 400


# ---------------------------------------------------------------------------
# GET /sessions/<id>/events?after=<seq>
# ---------------------------------------------------------------------------


def test_get_events_after_returns_the_rest(conn, planner_conn_factory, tph_servers):
    make_project(conn, "trivia-game")
    conn.commit()
    server = tph_servers(conn_factory=planner_conn_factory)
    session_id = server.request(
        "POST", "/sessions",
        body=json.dumps({"project": "trivia-game", "title": "t"}).encode())[1]["id"]

    writer = planner_conn_factory()
    try:
        sessions.append(writer, uuid.UUID(session_id), "user", {"content": "one"})
        sessions.append(writer, uuid.UUID(session_id), "notice", {"content": "two"})
        sessions.append(writer, uuid.UUID(session_id), "notice", {"content": "three"})
    finally:
        writer.close()

    status, answer = server.request("GET", f"/sessions/{session_id}/events?after=0")
    assert status == 200
    assert [row["seq"] for row in answer["events"]] == [1, 2, 3]
    assert [row["payload"]["content"] for row in answer["events"]] == \
        ["one", "two", "three"]

    status2, answer2 = server.request("GET", f"/sessions/{session_id}/events?after=1")
    assert [row["seq"] for row in answer2["events"]] == [2, 3]


def test_get_events_for_an_unknown_session_is_404(conn, planner_conn_factory,
                                                   tph_servers):
    server = tph_servers(conn_factory=planner_conn_factory)
    status, _answer = server.request("GET", f"/sessions/{uuid.uuid4()}/events")
    assert status == 404


def test_get_events_with_a_malformed_after_is_400(conn, planner_conn_factory,
                                                   tph_servers):
    make_project(conn, "trivia-game")
    conn.commit()
    server = tph_servers(conn_factory=planner_conn_factory)
    session_id = server.request(
        "POST", "/sessions",
        body=json.dumps({"project": "trivia-game", "title": "t"}).encode())[1]["id"]

    status, _answer = server.request(
        "GET", f"/sessions/{session_id}/events?after=not-a-number")
    assert status == 400


# ---------------------------------------------------------------------------
# GET /sessions/<id>/stream: server-sent events, in order, and closes on
# disconnect
# ---------------------------------------------------------------------------


def _open_stream(port: int, path: str, token: str, *, timeout: float = 10.0):
    sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    sock.sendall((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                 f"{tph_server.TOKEN_HEADER}: {token}\r\n\r\n").encode())
    reader = sock.makefile("rb")
    head = b""
    while not head.endswith(b"\r\n\r\n"):
        line = reader.readline()
        if not line:
            raise AssertionError("tph closed the stream before its head")
        head += line
    return sock, reader


def _read_frame(sock, reader, *, deadline: float = 3.0) -> dict:
    sock.settimeout(deadline)
    try:
        size = int(reader.readline().strip().split(b";")[0] or b"0", 16)
        payload = reader.read(size)
        reader.read(2)  # the CRLF ending the piece
    except TimeoutError:
        raise AssertionError(f"no frame arrived within {deadline}s")
    assert payload.startswith(b"data: ")
    return json.loads(payload[len(b"data: "):].strip())


def _close(sock, reader) -> None:
    try:
        reader.close()
    except OSError:
        pass
    sock.close()


def test_get_stream_yields_appended_events_in_order(conn, planner_conn_factory,
                                                    tph_servers):
    make_project(conn, "trivia-game")
    conn.commit()
    server = tph_servers(conn_factory=planner_conn_factory)
    session_id = server.request(
        "POST", "/sessions",
        body=json.dumps({"project": "trivia-game", "title": "t"}).encode())[1]["id"]

    sock, reader = _open_stream(server.port, f"/sessions/{session_id}/stream", TOKEN)
    try:
        writer = planner_conn_factory()
        try:
            sessions.append(writer, uuid.UUID(session_id), "user", {"content": "alpha"})
        finally:
            writer.close()
        first = _read_frame(sock, reader)
        assert first["seq"] == 1
        assert first["kind"] == "user"
        assert first["payload"]["content"] == "alpha"

        writer = planner_conn_factory()
        try:
            sessions.append(writer, uuid.UUID(session_id), "notice", {"content": "beta"})
        finally:
            writer.close()
        second = _read_frame(sock, reader)
        assert second["seq"] == 2
        assert second["payload"]["content"] == "beta"
    finally:
        _close(sock, reader)


def test_get_stream_with_after_skips_the_replayed_events(conn, planner_conn_factory,
                                                         tph_servers):
    make_project(conn, "trivia-game")
    conn.commit()
    server = tph_servers(conn_factory=planner_conn_factory)
    session_id = server.request(
        "POST", "/sessions",
        body=json.dumps({"project": "trivia-game", "title": "t"}).encode())[1]["id"]
    writer = planner_conn_factory()
    try:
        sessions.append(writer, uuid.UUID(session_id), "user", {"content": "alpha"})
        sessions.append(writer, uuid.UUID(session_id), "notice", {"content": "beta"})
    finally:
        writer.close()

    sock, reader = _open_stream(server.port, f"/sessions/{session_id}/stream?after=1",
                                TOKEN)
    try:
        only = _read_frame(sock, reader)
        assert only["seq"] == 2
        assert only["payload"]["content"] == "beta"
    finally:
        _close(sock, reader)


def test_get_stream_for_an_unknown_session_is_404(conn, planner_conn_factory,
                                                   tph_servers):
    server = tph_servers(conn_factory=planner_conn_factory)
    status, _answer = server.request("GET", f"/sessions/{uuid.uuid4()}/stream")
    assert status == 404


def test_get_stream_closes_when_the_client_goes_away(conn, planner_conn_factory,
                                                      tph_servers, monkeypatch):
    make_project(conn, "trivia-game")
    conn.commit()
    server = tph_servers(conn_factory=planner_conn_factory)
    session_id = server.request(
        "POST", "/sessions",
        body=json.dumps({"project": "trivia-game", "title": "t"}).encode())[1]["id"]

    seen = []
    original = debuglog.emit

    def sink(component, kind, **fields):
        original(component, kind, **fields)
        seen.append((component, kind, fields))

    monkeypatch.setattr(debuglog, "emit", sink)

    sock, reader = _open_stream(server.port, f"/sessions/{session_id}/stream", TOKEN)
    writer = planner_conn_factory()
    try:
        sessions.append(writer, uuid.UUID(session_id), "user", {"content": "alpha"})
    finally:
        writer.close()
    _read_frame(sock, reader)
    _close(sock, reader)

    wait_until(
        lambda: any(kind == "stream.closed" and fields.get("session") == session_id
                   for component, kind, fields in seen if component == "tph.server"),
        what="the stream to close on the server side")


# ---------------------------------------------------------------------------
# POST /sessions/<id>/archive
# ---------------------------------------------------------------------------


def test_post_archive_archives_a_session(conn, planner_conn_factory, tph_servers):
    make_project(conn, "trivia-game")
    conn.commit()
    server = tph_servers(conn_factory=planner_conn_factory)
    session_id = server.request(
        "POST", "/sessions",
        body=json.dumps({"project": "trivia-game", "title": "t"}).encode())[1]["id"]

    status, answer = server.request("POST", f"/sessions/{session_id}/archive")

    assert status == 200
    assert answer["id"] == session_id
    assert answer["archived_at"]

    listed = server.request("GET", "/sessions")[1]["sessions"]
    assert listed[0]["archived_at"] == answer["archived_at"]


def test_post_archive_for_an_unknown_session_is_404(conn, planner_conn_factory,
                                                     tph_servers):
    server = tph_servers(conn_factory=planner_conn_factory)
    status, _answer = server.request("POST", f"/sessions/{uuid.uuid4()}/archive")
    assert status == 404


# ---------------------------------------------------------------------------
# POST /sessions/<id>/stop — the human stops a running turn
# ---------------------------------------------------------------------------
#
# A turn the deadline ends in the middle of tool work now continues once on
# its own (agentctl/tph/loop.py), so the human needs a stop that is not "do not
# say continue": the stop ends the turn at its next step boundary.


def _a_turn_held_in_its_first_step(conn, planner_conn_factory, tph_servers):
    """A server whose turn is inside its first model request until released;
    the request answers a tool call, so the turn would go on without a stop."""
    make_project(conn, "trivia-game")
    conn.commit()
    released, entered = threading.Event(), threading.Event()

    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        entered.set()
        released.wait(timeout=10)
        return _reply(tool_calls=[{"name": "board_status",
                                   "arguments": {"project": "trivia-game"}}])

    fake = FakeModel(responder)
    endpoint = _endpoint(fake.start())
    server = tph_servers(conn_factory=planner_conn_factory,
                         endpoint_for=lambda: endpoint)
    session_id = server.request(
        "POST", "/sessions",
        body=json.dumps({"project": "trivia-game", "title": "t"}).encode())[1]["id"]
    assert server.request("POST", f"/sessions/{session_id}/messages",
                          body=json.dumps({"content": "go"}).encode())[0] == 200
    assert entered.wait(timeout=5), "the model was never asked"
    return server, session_id, fake, responder, released


def _ends_stopped(planner_conn_factory, session_id) -> list:
    probe = planner_conn_factory()
    try:
        wait_until(lambda: [row["kind"] for row in sessions.events(probe, session_id)][-1:]
                   == ["notice"], what="the turn to stop", timeout=10)
        return sessions.events(probe, session_id)
    finally:
        probe.close()


def test_post_stop_ends_a_running_turn_at_its_next_step(conn, planner_conn_factory,
                                                        tph_servers):
    server, session_id, fake, responder, released = _a_turn_held_in_its_first_step(
        conn, planner_conn_factory, tph_servers)
    try:
        status, answer = server.request("POST", f"/sessions/{session_id}/stop",
                                        body=b"{}")
        assert status == 200 and answer == {"id": session_id, "stopping": True}
        released.set()
        rows = _ends_stopped(planner_conn_factory, session_id)
    finally:
        released.set()
        fake.stop()

    assert [row["kind"] for row in rows] == ["user", "assistant", "tool_call",
                                             "tool_result", "notice"]
    assert rows[-1]["payload"]["content"] == "the human stopped this turn"
    assert responder.n == 1
    # The turn is over: the session takes a message again.
    wait_until(lambda: server.request("POST", f"/sessions/{session_id}/stop",
                                      body=b"{}")[0] == 409,
               what="the running flag to clear")


def test_archiving_a_session_stops_its_running_turn(conn, planner_conn_factory,
                                                    tph_servers):
    server, session_id, fake, responder, released = _a_turn_held_in_its_first_step(
        conn, planner_conn_factory, tph_servers)
    try:
        assert server.request("POST", f"/sessions/{session_id}/archive")[0] == 200
        released.set()
        rows = _ends_stopped(planner_conn_factory, session_id)
    finally:
        released.set()
        fake.stop()

    assert rows[-1]["payload"]["content"] == "the human stopped this turn"
    assert responder.n == 1


def test_post_stop_with_no_turn_running_is_409(conn, planner_conn_factory,
                                               tph_servers):
    make_project(conn, "trivia-game")
    conn.commit()
    server = tph_servers(conn_factory=planner_conn_factory)
    session_id = server.request(
        "POST", "/sessions",
        body=json.dumps({"project": "trivia-game", "title": "t"}).encode())[1]["id"]

    status, _answer = server.request("POST", f"/sessions/{session_id}/stop",
                                     body=b"{}")
    assert status == 409


def test_post_stop_for_an_unknown_session_is_404(conn, planner_conn_factory,
                                                 tph_servers):
    server = tph_servers(conn_factory=planner_conn_factory)
    status, _answer = server.request("POST", f"/sessions/{uuid.uuid4()}/stop",
                                     body=b"{}")
    assert status == 404


# ---------------------------------------------------------------------------
# The token: every route but /health
# ---------------------------------------------------------------------------


def test_every_route_but_health_requires_the_token(conn, planner_conn_factory,
                                                   tph_servers):
    make_project(conn, "trivia-game")
    conn.commit()
    server = tph_servers(conn_factory=planner_conn_factory)
    session_id = server.request(
        "POST", "/sessions",
        body=json.dumps({"project": "trivia-game", "title": "t"}).encode())[1]["id"]

    cases = [
        ("GET", "/sessions"),
        ("POST", "/sessions"),
        ("GET", f"/sessions/{session_id}/events"),
        ("POST", f"/sessions/{session_id}/messages"),
        ("POST", f"/sessions/{session_id}/answers"),
        ("POST", f"/sessions/{session_id}/archive"),
        ("POST", f"/sessions/{session_id}/stop"),
    ]
    for method, path in cases:
        without = server.request(method, path, body=b"{}", token=None)
        wrong = server.request(method, path, body=b"{}", token="not-the-token")
        assert without[0] == 401, (method, path, without)
        assert wrong[0] == 401, (method, path, wrong)


def test_health_needs_no_token(conn, planner_conn_factory, tph_servers):
    server = tph_servers(conn_factory=planner_conn_factory)

    status, answer = server.request("GET", "/health", token=None)

    assert status == 200
    assert answer == {"ok": True}


def test_unknown_path_is_404(conn, planner_conn_factory, tph_servers):
    server = tph_servers(conn_factory=planner_conn_factory)
    status, _answer = server.request("GET", "/nowhere")
    assert status == 404


# ---------------------------------------------------------------------------
# Instrumentation (AGENTS.md section 9)
# ---------------------------------------------------------------------------


def test_the_service_refuses_to_start_with_no_token_or_a_placeholder(monkeypatch):
    from agentctl import config

    monkeypatch.delenv("TPH_PANEL_TOKEN", raising=False)
    with pytest.raises(config.ConfigError) as missing:
        tph_server.build(bind="127.0.0.1", port=0)
    assert "TPH_PANEL_TOKEN" in str(missing.value)

    with pytest.raises(config.ConfigError):
        tph_server.build(token="change-me", bind="127.0.0.1", port=0)


def test_module_declares_its_registered_component_and_emits():
    assert tph_server.COMPONENT == "tph.server"
    assert debuglog.COMPONENTS["tph.server"].strip()
    source = Path(tph_server.__file__).read_text(encoding="utf-8")
    assert "emit(" in source or "emit_blob(" in source


# ===========================================================================
# PART TWO — the panel's /tph/ proxy, against a fake raw upstream
# ===========================================================================


class FakeTPH:
    """A TCP server standing in for TPH, exactly as the deleted proxy test
    stood a ``FakeUpstream`` in: it records the request line and the
    headers it was sent, so every promise the proxy makes is read from the
    wire."""

    def __init__(self):
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self.port = self._sock.getsockname()[1]
        self.requests: list[dict] = []
        self.responder = self._ok
        self._closed = threading.Event()
        threading.Thread(target=self._accept, daemon=True).start()

    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _ok(self, conn, request):
        body = f"upstream {request['method']} {request['target']}".encode()
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
                     b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)

    def _accept(self):
        while not self._closed.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        try:
            conn.settimeout(10)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                data += chunk
            head, _, rest = data.partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, target, _version = lines[0].split(" ", 2)
            headers = []
            for line in lines[1:]:
                name, _, value = line.partition(":")
                headers.append((name.strip().lower(), value.strip()))
            length = int(dict(headers).get("content-length") or 0)
            body = rest
            while len(body) < length:
                more = conn.recv(4096)
                if not more:
                    break
                body += more
            self.requests.append({"method": method, "target": target,
                                  "headers": headers, "body": body})
            self.responder(conn, self.requests[-1])
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def saw(self, name: str, index: int = -1) -> str | None:
        values = [value for header, value in self.requests[index]["headers"]
                 if header == name.lower()]
        return values[-1] if values else None

    def close(self):
        self._closed.set()
        try:
            self._sock.close()
        except OSError:
            pass


@pytest.fixture()
def fake_tph():
    fake = FakeTPH()
    try:
        yield fake
    finally:
        fake.close()


class Panel:
    def __init__(self, httpd):
        self._httpd = httpd
        self.port = httpd.server_address[1]

    def request(self, method, path, *, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return (response.status, dict(response.getheaders()), response.read())
        finally:
            connection.close()

    def login(self) -> str:
        status, headers, _ = self.request(
            "POST", "/api/login",
            body=json.dumps({"password": PANEL_PASSWORD}).encode(),
            headers={"Content-Type": "application/json",
                     "X-Requested-With": "tomsquad"})
        assert status == 200
        for name, value in headers.items():
            if name.lower() == "set-cookie" and value.startswith("tomsquad_session="):
                return value.split(";")[0]
        raise AssertionError("login set no session cookie")


PANEL_PASSWORD = "c189-panel-pass"


@pytest.fixture()
def panel(monkeypatch, fake_tph):
    monkeypatch.setenv("PANEL_PASSWORD", PANEL_PASSWORD)
    monkeypatch.setenv("PANEL_BIND", "127.0.0.1")
    monkeypatch.setenv("PANEL_PORT", "0")
    monkeypatch.setenv("TPH_URL", fake_tph.url())
    monkeypatch.setenv("TPH_PANEL_TOKEN", TOKEN)
    httpd = panel_server.build(password=PANEL_PASSWORD)
    start_server(httpd)
    handle = Panel(httpd)
    try:
        yield handle
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_tph_route_without_a_session_is_refused_and_tph_is_never_called(
        panel, fake_tph):
    status, _headers, _body = panel.request("GET", "/tph/sessions")

    assert status == 401
    assert fake_tph.requests == []


def test_tph_route_with_a_session_reaches_tph_with_the_token_and_without_the_cookie(
        panel, fake_tph):
    sid = panel.login()

    status, _headers, body = panel.request(
        "GET", "/tph/sessions", headers={"Cookie": sid})

    assert status == 200
    assert body == b"upstream GET /sessions"
    assert fake_tph.requests[0]["target"] == "/sessions"
    assert fake_tph.saw(panel_proxy.TPH_TOKEN_HEADER) == TOKEN
    assert fake_tph.saw("cookie") is None, "the panel's session must not travel upstream"


def test_a_tph_post_reaches_tph_with_the_custom_header(panel, fake_tph):
    sid = panel.login()

    status, _headers, body = panel.request(
        "POST", "/tph/sessions", body=b'{"project":"x","title":"t"}',
        headers={"Cookie": sid, "Content-Type": "application/json",
                 "X-Requested-With": "tomsquad"})

    assert status == 200
    assert fake_tph.requests[0]["method"] == "POST"
    assert fake_tph.requests[0]["body"] == b'{"project":"x","title":"t"}'
    assert fake_tph.saw(panel_proxy.TPH_TOKEN_HEADER) == TOKEN


def test_without_a_session_tph_is_never_called_even_for_health(panel, fake_tph):
    status, _headers, _body = panel.request("GET", "/tph/health")
    assert status == 401
    assert fake_tph.requests == []


# --- the streamed path (reused for /tph/) -------------------------------------


def _stream_head(conn):
    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                 b"Transfer-Encoding: chunked\r\n\r\n")


def _frame(conn, payload: bytes):
    conn.sendall(f"{len(payload):x}\r\n".encode() + payload + b"\r\n")


def _open_panel_stream(port: int, path: str, cookie: str, *, timeout: float = 10.0):
    sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    sock.sendall((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                 f"Cookie: {cookie}\r\n\r\n").encode())
    reader = sock.makefile("rb")
    head = b""
    while not head.endswith(b"\r\n\r\n"):
        line = reader.readline()
        if not line:
            raise AssertionError("the panel closed the stream before its head")
        head += line
    return sock, reader


def _read_panel_frame(sock, reader, *, deadline: float = 2.0) -> bytes:
    sock.settimeout(deadline)
    try:
        size = int(reader.readline().strip().split(b";")[0] or b"0", 16)
        payload = reader.read(size)
        reader.read(2)
    except TimeoutError:
        raise AssertionError(f"the panel sent no frame within {deadline}s of an arriving one")
    return payload


SSE_FRAME = b"data: x\n\n"


def test_a_tph_streamed_frame_reaches_the_client_before_the_upstream_finishes(
        panel, fake_tph):
    released = threading.Event()

    def responder(conn, request):
        _stream_head(conn)
        _frame(conn, SSE_FRAME)
        released.wait(timeout=10)
        conn.sendall(b"0\r\n\r\n")

    fake_tph.responder = responder
    sid = panel.login()
    sock, reader = _open_panel_stream(panel.port, "/tph/sessions/x/stream", sid)
    try:
        assert _read_panel_frame(sock, reader) == SSE_FRAME
    finally:
        released.set()
        try:
            reader.close()
        except OSError:
            pass
        sock.close()


if __name__ == "__main__":
    raise SystemExit(pytest.main([str(Path(__file__).resolve()), "-q"]))
