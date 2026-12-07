"""planner_panel/server.py — the panel's HTTP server.

A ThreadingHTTPServer whose handler builds a Request (resolving the
session from the cookie header only), dispatches through the router and
writes the Response — plain bodies with a Content-Length, iterables
with chunked encoding. A Response that carries a hijack function is not
written here at all: the raw connection is handed to it, which is how
the reverse proxy carries a WebSocket. The panel password comes
from configuration and the panel refuses to start without it.

What arrives from the network is bounded before it is read. A request's
``Content-Length`` is validated — one header, an ASCII integer, nonnegative,
at most ``MAX_BODY_BYTES`` — before a byte of its body is read, the read
itself is under ``BODY_READ_TIMEOUT``, and a request the router refuses
without a handler is answered without its body being read at all. The
deadline is set for that read alone, so it bounds no streamed response.
"""

from __future__ import annotations

import sys
import urllib.parse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agentctl import config, db, debuglog, health
from . import app, auth, proxy, routes, static

COMPONENT = "panel"

#: The largest request body the panel reads, in bytes.
#: Every route the panel serves takes a small JSON document — a proposal, a
#: plan, a settings form — so a body past this is not a large request, it is a
#: request framing may refuse from its ``Content-Length`` alone.
MAX_BODY_BYTES = 1024 * 1024

#: Seconds the panel waits for a request body before it gives up. It
#: bounds the body **being read** and nothing else: no streamed response — an
#: SSE stream, a hijacked WebSocket — is cut by it.
BODY_READ_TIMEOUT = 10.0

#: ``_read_body``'s other failure: the caller stopped sending and the deadline
#: passed. ``None`` is the peer being gone, and bytes are what arrived.
_DEADLINE = object()


@contextmanager
def panel_db():
    """``deps.db()``: one connection with the panel's role per request.

    The panel executes the human's functions — release, requeue and cancel —
    and the database grants them to ``tomsquad_human``, which only this role
    may act as. The connection is closed when the
    request ends, however the handler ends.
    """
    connection = db.connect("panel")
    try:
        yield connection
    finally:
        connection.close()


def _header_pairs(headers):
    """A Response's headers: a dict, or (name, value) pairs that may repeat —
    ``Set-Cookie`` does, and the proxy relays what the upstream sent."""
    return headers.items() if isinstance(headers, dict) else headers


def _refused_before_the_body(router: app.Router, request: app.Request) -> bool:
    """Whether the router answers this request without reaching a handler.

    ``Router.dispatch`` decides in one order — an unknown path (404, or 405 for
    a known path and a wrong method), then the session (401 on a protected
    route), then the custom header (403 on a state-changing one) — and a
    request it answers at any of those three points never reaches a handler.
    Its body is therefore never read: a
    caller with no session cannot make the panel hold a thread reading a body
    it will only throw away.

    The refusal itself stays the router's: the server asks only whether it is
    safe to ask before the body is read, and it asks the router's own route
    table, so no rule is decided twice.
    """
    route, _params, _methods = router._match(request.path, request.method)
    if route is None:
        return True
    if not route.public and request.session is None:
        return True
    return (route.csrf and request.method in app.MUTATING
            and request.header(app.REQUIRED_HEADER)
            != app.REQUIRED_HEADER_VALUE)


def handler_class(router: app.Router, store: auth.SessionStore):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "tomsquad-panel"

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

        def do_PUT(self):
            self._handle("PUT")

        def do_DELETE(self):
            self._handle("DELETE")

        def _handle(self, method):
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            query = {key: values[0] for key, values in
                     urllib.parse.parse_qs(parsed.query,
                                           keep_blank_values=True).items()}
            length, refusal = self._framing()
            if refusal is not None:
                self._refuse(method, path, *refusal)
                return
            session = auth.session_from_cookie(self.headers.get("Cookie"), store)
            request = app.Request(
                method=method, path=path, query=query,
                raw_query=parsed.query,
                headers={k.lower(): v for k, v in self.headers.items()},
                body=b"", session=session, client=self.client_address[0])
            if _refused_before_the_body(router, request):
                # The router refuses this request before any handler, so no
                # byte of its body is read: the answer is the router's own, and
                # a body that was claimed and not read ends the connection with
                # it — the next request must not be read into those bytes.
                self._write(router.dispatch(request), close=length > 0)
                return
            body = self._read_body(length)
            if body is _DEADLINE:
                self._refuse(method, path, 408, "request body timed out")
                return
            if body is None:  # the peer is gone; there is nobody to answer
                self.close_connection = True
                return
            if len(body) != length:
                self._refuse(method, path, 400, "incomplete request body")
                return
            request.body = body
            response = router.dispatch(request)
            if response.hijack_fn is not None:
                self.close_connection = True  # the handler owns the socket now
                try:
                    response.hijack_fn(self.connection, self.rfile, self.wfile)
                except Exception as error:  # never kill the server thread
                    debuglog.emit(COMPONENT, "http.hijack_failed",
                                  method=method, path=path,
                                  error=f"{type(error).__name__}: {error}")
                return
            self._write(response)

        def _framing(self):
            """The validated body length, or the refusal that framing earns.

            A body is framed by exactly one ``Content-Length``: an ASCII
            integer, nonnegative, and at most ``MAX_BODY_BYTES``. Anything else
            is refused here, before a byte of the body is read, because a
            length that is not a length is not something to start reading.
            """
            values = self.headers.get_all("Content-Length") or []
            if not values:
                return 0, None
            if len(values) > 1:  # two lengths, and nothing to choose between them
                return None, (400, "conflicting Content-Length")
            raw = values[0].strip()
            if not (raw.isascii() and raw.isdigit()):
                return None, (400, "malformed Content-Length")
            length = int(raw)
            if length > MAX_BODY_BYTES:
                return None, (413, "request body over the panel's ceiling")
            return length, None

        def _read_body(self, length: int):
            """``length`` bytes of body, or why there are none.

            The read is under ``BODY_READ_TIMEOUT`` and nothing else is: the
            deadline is set for this read and taken off again before the
            response is dispatched, so a legitimate long-lived streamed
            response outlives it. ``_DEADLINE`` says the caller
            stopped sending; ``None`` says it is gone.
            """
            if length == 0:  # no body to read, and nothing to wait for
                return b""
            previous = self.connection.gettimeout()
            self.connection.settimeout(BODY_READ_TIMEOUT)
            try:
                return self.rfile.read(length)
            except TimeoutError:
                return _DEADLINE
            except OSError:
                return None
            finally:
                self.connection.settimeout(previous)

        def _refuse(self, method: str, path: str, status: int,
                    message: str) -> None:
            """A refusal this layer makes, before or instead of a body.

            No body was read, so the connection ends with the response —
            otherwise the next request would be read into the bytes still on
            the wire. The answer carries no ``ok`` key, exactly as the router's
            own refusals do, because it is the panel's framing layer speaking
            and not a route.
            """
            self.close_connection = True
            debuglog.emit(COMPONENT, "http.refused", method=method, path=path,
                          status=status, reason=message)
            response = app.Response.json({"error": message}, status)
            response.headers["Connection"] = "close"
            self._write(response)

        def _write(self, response: app.Response, *, close: bool = False) -> None:
            if close:
                self.close_connection = True
                if isinstance(response.headers, dict):
                    response.headers.setdefault("Connection", "close")
            self.send_response(response.status)
            body = response.body
            if isinstance(body, (bytes, bytearray)):
                payload = bytes(body)
                self.send_header("Content-Length", str(len(payload)))
            else:  # an iterable of bytes, chunked (the proxy and event streams)
                self.send_header("Transfer-Encoding", "chunked")
            for name, value in _header_pairs(response.headers):
                self.send_header(name, value)
            self.end_headers()
            if isinstance(body, (bytes, bytearray)):
                self.wfile.write(payload)
                return
            for chunk in body:
                if not chunk:
                    continue
                self.wfile.write(f"{len(chunk):x}\r\n".encode())
                self.wfile.write(chunk)
                self.wfile.write(b"\r\n")
            self.wfile.write(b"0\r\n\r\n")

        def log_message(self, fmt, *args):
            pass  # the panel reports through the debug sink, not stderr

    return Handler


def build(*, password: str, register=None, bind: str | None = None,
          port: int | None = None) -> ThreadingHTTPServer:
    """The panel server: static shell, auth routes, the TPH proxy, features."""
    store = auth.SessionStore(password)
    router = app.Router()
    deps = routes.Deps(db=panel_db)
    static.register(router)
    auth.register(router, store)
    proxy.register(router, deps)
    routes.register_all(router, deps)
    if register is not None:  # tests register their probe routes here
        register(router, store)
    bind = bind or config.optional("PANEL_BIND", "127.0.0.1")
    port = port if port is not None else config.integer("PANEL_PORT", 8090)
    return ThreadingHTTPServer((bind, port), handler_class(router, store))


def main() -> int:
    try:
        password = config.require("PANEL_PASSWORD")
    except config.ConfigError as error:
        print(f"config error: {error}", file=sys.stderr)
        return 2
    try:
        debuglog.configure_db(config.db_dsn("panel"))
    except config.ConfigError:
        pass  # the database is not configured yet; the shell still serves
    # The health board's claim and its 5 s beat, on short-lived
    # connections. A claim or a beat that fails is reported and never stops the
    # panel; a panel with no database configured keeps
    # serving the shell and the beat retries.
    heartbeat = health.Heartbeat("panel", "panel")
    try:
        with heartbeat.connection() as startup:
            health.claim(startup, "panel", heartbeat.instance)
    except Exception as error:
        heartbeat.claim_failed(error)
    heartbeat.start()
    httpd = build(password=password)
    try:
        httpd.serve_forever()
    finally:
        heartbeat.stop()
        httpd.server_close()
    return 0
