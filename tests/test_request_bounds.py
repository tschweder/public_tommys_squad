"""tests/test_request_bounds.py — the panel bounds a body before it reads it.

``Content-Length`` is validated before a byte of the body is read —
an integer, one header, nonnegative, and at most the documented ceiling; an
unauthorized protected request is refused before its body where the router
allows; and the body-read deadline bounds no legitimate long-lived streamed
response.

The seam here is the socket, never a friendly fake. Every refusal case sends a
body the server must **not** be able to finish reading — a negative length, a
length nothing follows, a claim over the ceiling — and requires the answer to
arrive while the caller still holds the connection open. A build that reads the
claimed length first waits for an EOF that never comes, and fails on the
deadline instead of on the behaviour.
"""

from __future__ import annotations

import base64
import http.client
import json
import socket
import time
from dataclasses import dataclass, field

import pytest

from planner_panel import app, server
from _support import start_server  # noqa: E402,F401

PASSWORD = "panel-pass-123"

#: The body deadline the deadline tests shorten. The bound is the seam, not the
#: ten seconds it is in production, and a test may not wait ten seconds to see it.
DEADLINE = 0.3

#: The ceiling the panel documents (a module constant). A tree
#: that names none is asked for a length no panel may accept, so the refusal is
#: still the thing under test rather than a missing attribute.
CEILING = getattr(server, "MAX_BODY_BYTES", 1_000_000_000)
TOO_BIG = CEILING + 1

#: How long a refusal that reads no body may take to arrive.
PROMPT = 3.0


# --- the throwaway server ---------------------------------------------------------


@dataclass
class Seen:
    """What the registered routes saw: the handler reached, and its body."""
    calls: list = field(default_factory=list)

    def kinds(self) -> list:
        return [name for name, _body in self.calls]


@dataclass
class Panel:
    httpd: object
    port: int
    seen: Seen


@pytest.fixture()
def panel(monkeypatch):
    """The panel on an ephemeral port, with four probe routes of its own."""
    monkeypatch.setenv("PANEL_PASSWORD", PASSWORD)
    monkeypatch.delenv("PANEL_BIND", raising=False)
    monkeypatch.delenv("PANEL_PORT", raising=False)
    seen = Seen()

    def register(router, store):
        router.add("GET", "/api/test", lambda request: app.Response.json({"ok": True}))

        def echo(request):
            seen.calls.append(("echo", request.body))
            return app.Response.json({"echo": json.loads(request.body.decode())})

        def guarded(request):
            seen.calls.append(("guarded", request.body))
            return app.Response.json({"ok": True})

        def stream(request):
            seen.calls.append(("stream", request.body))

            def frames():
                for index in range(3):
                    time.sleep(DEADLINE * 2)  # longer than the body deadline
                    yield f"data: {index}\n\n".encode()

            return app.Response(200, {"Content-Type": "text/event-stream"}, frames())

        def upgrade(request):
            seen.calls.append(("upgrade", request.body))

            def handoff(sock, rfile, wfile):
                wfile.write(b"HTTP/1.1 101 Switching Protocols\r\n"
                            b"Upgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
                wfile.flush()

            return app.Response.hijack(handoff)

        router.add("POST", "/api/echo", echo)
        router.add("POST", "/api/guarded", guarded)
        router.add("GET", "/api/stream", stream)
        router.add("GET", "/api/upgrade", upgrade)

    httpd = server.build(password=PASSWORD, port=0, register=register)
    thread = start_server(httpd)
    try:
        yield Panel(httpd, httpd.server_address[1], seen)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.fixture()
def fast_deadline(monkeypatch):
    """The documented body deadline, shortened to something a test can wait."""
    monkeypatch.setattr(server, "BODY_READ_TIMEOUT", DEADLINE, raising=False)


# --- reading a response off the socket ----------------------------------------------


def _raw(port, payload: bytes, *, timeout: float = 5.0) -> socket.socket:
    """A connected socket with one request written to it, still open."""
    sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    sock.sendall(payload)
    return sock


def _read_head(sock, *, wait: float = PROMPT) -> tuple:
    """The status line and headers, or a failure saying nothing came.

    The wait is the assertion: a server still reading a body that was never
    sent answers nothing at all, and a bare socket timeout would say that less
    clearly than this does.
    """
    sock.settimeout(wait)
    buffer = b""
    while b"\r\n\r\n" not in buffer:
        try:
            chunk = sock.recv(65536)
        except TimeoutError:
            raise AssertionError(
                f"no response within {wait}s: the server is still reading a body "
                f"nothing sent (read so far: {buffer[:200]!r})")
        if not chunk:
            raise AssertionError(f"the server closed without a response ({buffer[:200]!r})")
        buffer += chunk
    head, _, rest = buffer.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status = int(lines[0].split(b" ")[1])
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(b":")
        headers[name.strip().lower().decode()] = value.strip().decode()
    return status, headers, rest


def _closed(sock, *, wait: float = PROMPT) -> bool:
    """Whether the server ended the connection: the body was left unread, so a
    second request must not be read into the bytes still on the wire."""
    sock.settimeout(wait)
    try:
        while sock.recv(65536):
            pass
        return True
    except TimeoutError:
        return False


def _request(method: str, path: str, *, length=None, body: bytes = b"",
             cookie: str | None = None, csrf: bool = True) -> bytes:
    """A request as bytes, so a body can be claimed and never sent."""
    lines = [f"{method} {path} HTTP/1.1", "Host: 127.0.0.1"]
    if cookie:
        lines.append(f"Cookie: {cookie}")
    if csrf:
        lines.append("X-Requested-With: tomsquad")
    if length is not None:
        lines.append(f"Content-Length: {length}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def _http(port, method, path, *, body=None, headers=None, timeout=10):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        return (response.status,
                {name.lower(): value for name, value in response.getheaders()},
                response.read())
    finally:
        connection.close()


def _login(port) -> str:
    status, headers, _ = _http(
        port, "POST", "/api/login",
        body=json.dumps({"password": PASSWORD}).encode(),
        headers={"Content-Type": "application/json", "X-Requested-With": "tomsquad"})
    assert status == 200
    return headers["set-cookie"].split(";")[0]


# --- the bound is a named, documented constant ---------------------------------------


def test_the_ceiling_and_the_read_deadline_are_named_module_constants():
    assert isinstance(server.MAX_BODY_BYTES, int) and server.MAX_BODY_BYTES > 0
    assert isinstance(server.BODY_READ_TIMEOUT, (int, float))
    assert server.BODY_READ_TIMEOUT > 0


# --- framing is refused before a byte is read -----------------------------------------


def test_a_negative_content_length_is_refused_without_a_read(panel):
    """The caller claims -1 bytes and sends nothing. A server that reads the
    claimed length reads until EOF, which never comes."""
    cookie = _login(panel.port)
    sock = _raw(panel.port, _request("POST", "/api/echo", length="-1", cookie=cookie))
    try:
        status, _, _ = _read_head(sock)
        assert 400 <= status < 500, status
        assert _closed(sock), "the connection outlived a refusal that read no body"
    finally:
        sock.close()


@pytest.mark.parametrize("length", ["abc", "1.5", "", "1 2", "+7"])
def test_a_malformed_content_length_is_refused_without_a_read(panel, length):
    cookie = _login(panel.port)
    sock = _raw(panel.port, _request("POST", "/api/echo", length=length, cookie=cookie))
    try:
        status, _, _ = _read_head(sock)
        assert 400 <= status < 500, status
        assert _closed(sock)
    finally:
        sock.close()


def test_two_content_length_headers_are_refused_as_ambiguous(panel):
    """Two lengths and nothing to choose between them is not a body size."""
    cookie = _login(panel.port)
    payload = (f"POST /api/echo HTTP/1.1\r\nHost: 127.0.0.1\r\nCookie: {cookie}\r\n"
               "X-Requested-With: tomsquad\r\n"
               "Content-Length: 2\r\nContent-Length: 3\r\n\r\n")
    sock = _raw(panel.port, payload.encode())
    try:
        status, _, _ = _read_head(sock)
        assert 400 <= status < 500, status
        assert _closed(sock)
    finally:
        sock.close()


def test_a_length_over_the_ceiling_is_413_without_a_read(panel):
    cookie = _login(panel.port)
    sock = _raw(panel.port, _request("POST", "/api/echo", length=str(TOO_BIG),
                                     cookie=cookie))
    try:
        status, _, _ = _read_head(sock)
        assert status == 413, status
        assert _closed(sock)
    finally:
        sock.close()


def test_an_oversized_claimed_body_is_refused_as_soon_as_the_header_says_so(panel):
    """A few bytes of a huge body are on the wire and the rest never arrives:
    the refusal comes from the header alone, not from waiting for a body."""
    cookie = _login(panel.port)
    sock = _raw(panel.port, _request("POST", "/api/echo", length=str(TOO_BIG),
                                     body=b"xx", cookie=cookie))
    try:
        status, _, _ = _read_head(sock, wait=2.0)
        assert status == 413, status
        assert _closed(sock)
    finally:
        sock.close()


# --- the body-read deadline ------------------------------------------------------------


def test_a_slow_body_times_out_and_the_next_request_is_served(panel, fast_deadline):
    cookie = _login(panel.port)
    started = time.monotonic()
    sock = _raw(panel.port, _request("POST", "/api/echo", length="64", body=b"xx",
                                     cookie=cookie))
    try:
        status, _, _ = _read_head(sock, wait=DEADLINE * 4)
        waited = time.monotonic() - started
        assert status == 408, status
        assert waited >= DEADLINE * 0.5, "the deadline was not what ended the read"
        assert _closed(sock)
    finally:
        sock.close()
    # The deadline is not the server's health: the next request is served.
    status, _, body = _http(panel.port, "POST", "/api/echo", body=b'{"a": 1}',
                            headers={"Cookie": cookie,
                                     "X-Requested-With": "tomsquad"})
    assert status == 200
    assert json.loads(body) == {"echo": {"a": 1}}


def test_a_legitimate_request_is_untouched(panel):
    cookie = _login(panel.port)
    status, headers, body = _http(panel.port, "POST", "/api/echo", body=b'{"a": 1}',
                                  headers={"Cookie": cookie,
                                           "X-Requested-With": "tomsquad"})
    assert status == 200
    assert json.loads(body) == {"echo": {"a": 1}}
    assert panel.seen.kinds() == ["echo"]
    # A bounded body is not a closed connection: the panel still keeps it alive.
    assert "connection" not in headers
    status, _, _ = _http(panel.port, "GET", "/api/test", headers={"Cookie": cookie})
    assert status == 200


def test_a_streamed_response_is_not_bounded_by_the_body_deadline(panel, fast_deadline):
    """An SSE stream outlives the body deadline and is delivered whole: the
    deadline bounds the body being read, not the response being written."""
    cookie = _login(panel.port)
    status, headers, body = _http(panel.port, "GET", "/api/stream",
                                  headers={"Cookie": cookie})
    assert status == 200
    assert headers["content-type"].startswith("text/event-stream")
    for index in range(3):
        assert f"data: {index}\n\n".encode() in body
    assert panel.seen.kinds() == ["stream"]


def test_a_websocket_upgrade_is_not_bounded_by_the_body_deadline(panel, fast_deadline):
    """An upgrade carries no body: it is answered while the deadline passes."""
    cookie = _login(panel.port)
    key = base64.b64encode(b"0123456789abcdef").decode()
    sock = _raw(panel.port, (
        f"GET /api/upgrade HTTP/1.1\r\nHost: 127.0.0.1\r\nCookie: {cookie}\r\n"
        f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
    try:
        status, headers, _ = _read_head(sock)
        assert status == 101, status
        assert headers.get("upgrade", "").lower() == "websocket"
        assert panel.seen.kinds() == ["upgrade"]
    finally:
        sock.close()


# --- authorization before the body -----------------------------------------------------


def test_an_unauthenticated_protected_post_is_refused_before_its_body(panel):
    """No session, and a body the caller never sends: the 401 is the router's
    own answer, reached without reading a byte of what it refuses."""
    sock = _raw(panel.port, _request("POST", "/api/guarded", length="64"))
    try:
        status, _, _ = _read_head(sock)
        assert status == 401, status
        assert panel.seen.calls == [], "the route's handler was reached without a session"
        assert _closed(sock)
    finally:
        sock.close()


def test_a_protected_post_without_the_custom_header_is_refused_before_its_body(panel):
    cookie = _login(panel.port)
    sock = _raw(panel.port, _request("POST", "/api/guarded", length="64",
                                     cookie=cookie, csrf=False))
    try:
        status, _, _ = _read_head(sock)
        assert status == 403, status
        assert panel.seen.calls == []
        assert _closed(sock)
    finally:
        sock.close()


def test_a_path_no_route_knows_is_refused_before_its_body(panel):
    sock = _raw(panel.port, _request("POST", "/api/nobody-knows-me", length="64"))
    try:
        status, _, _ = _read_head(sock)
        assert status == 404, status
        assert _closed(sock)
    finally:
        sock.close()
