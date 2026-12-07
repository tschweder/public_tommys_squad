"""agentctl/board_http.py — the board server over HTTP.

The board MCP server's **second door**: the
same tool functions, served to any MCP client over the transport measured
and pinned in ``tests/test_agent_mcp_transport_facts.py``. Nothing here re-implements a tool —
every body is dispatched through :func:`agentctl.board_mcp.handle`.

**The measured shape, as implemented.** One ``POST`` endpoint at ``/mcp``
speaking JSON-RPC 2.0 and answering ``application/json``; a ``GET`` (the
client's server-to-client stream) answered ``405``, which the pinned transport
reads as "no stream" and carries on from; a notification answered ``202`` with
no body; and the client's first request — the 2026-era ``server/discover``
probe — answered by **this server** with the ordinary JSON-RPC error
``-32601``, which the client reads as "legacy server" and follows with the
2025-era handshake. A 5xx there is a measured hard failure and a JSON-RPC
error is *not* a refusal, so the credential's refusal is an HTTP ``401`` with an
empty body.

**It serves the client profile and nothing else** (``PROFILE``): the tool list
this transport answers is the External Client's, whose role is granted the
board's reads and one append and no write at all. The
connection factory opens ``tomsquad_client`` and never ``tomsquad_planner``.

**Off unless the deployment says otherwise**. The bind address and
the port are deployment values — ``BOARD_MCP_PUBLISH`` and ``BOARD_MCP_PORT`` —
whose defaults are the host's loopback and 8091, so a fresh ``docker compose up
-d`` publishes nothing new. The credential is ``BOARD_MCP_TOKEN``
(``TOKEN_ENV``): one request header, never a query string, compared without an
early exit, and never written to an event — the sink's own redaction is the
second line of that defence, not the first.

**Framing is bounded before it is read**, as the panel's own handler does:
exactly one ``Content-Length``, an ASCII integer, nonnegative and
at most :data:`MAX_BODY_BYTES`, refused from the header alone; the body read is
under :data:`BODY_READ_TIMEOUT`; and at most :data:`MAX_CONNECTIONS` connections
are served at once, so a caller that opens connections and sends nothing cannot
make this process grow a thread per request.

Standard library only: no framework, no ASGI server, no dependency (the
standard library was measured to be enough). Run it with
``python3 -m agentctl.board_http``.
"""

from __future__ import annotations

import hmac
import json
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import board_mcp, config, db, debuglog, health

COMPONENT = "board.http"

#: The bind address and the port this process listens on unless the deployment
#: names others. The defaults are the host's
#: loopback and 8091: a fresh deployment publishes nothing new.
BIND = "127.0.0.1"
PORT = 8091

#: The largest request body this endpoint reads, in bytes. Every message here is
#: a JSON-RPC document — a plan, a tool call, a result — so a body past this is
#: not a large request, it is a request framing may refuse from its
#: ``Content-Length`` alone (the panel's own ceiling).
MAX_BODY_BYTES = 1024 * 1024

#: How many connections are served at once. ``ThreadingHTTPServer`` starts one
#: thread per connection and never bounds them; this is the bound.
MAX_CONNECTIONS = 16

#: Seconds the endpoint waits for a request body before it gives up. It bounds
#: the body **being read** and nothing else, exactly as the panel's does.
BODY_READ_TIMEOUT = 10.0

#: The one request header the credential arrives in — the header the pinned client
#: was measured sending — and the deployment value that holds it.
TOKEN_HEADER = "X-Board-Token"
TOKEN_ENV = "BOARD_MCP_TOKEN"

#: The one path this endpoint serves.
PATH = "/mcp"

#: The one profile this transport serves: the External Client's, whose tools are
#: the board's reads.
PROFILE = "client"

#: The JSON-RPC errors this transport can answer with, and the one method it
#: answers itself: the client's first request is a modern-era probe this server
#: does not speak, and the measured answer is an ordinary "method not found".
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INTERNAL_ERROR = -32603
ERA_PROBE = "server/discover"

#: ``_read_body``'s other failure: the caller stopped sending and the deadline
#: passed. ``None`` is the peer being gone, and bytes are what arrived.
_DEADLINE = object()


def deployment_address() -> str:
    """The bind address the deployment names, or the host's loopback.

    ``BOARD_MCP_PUBLISH`` is the reach the human chooses: the
    Compose row publishes the service by this same value, so the address that is
    published is the address this process binds and no other.
    """
    return config.optional("BOARD_MCP_PUBLISH", BIND)


def deployment_port() -> int:
    """The port the deployment names, or 8091."""
    return config.integer("BOARD_MCP_PORT", PORT)


def client_connection():
    """A connection with the External Client's own role — never the Planner's.

    This is the second half of the lock whose first half is the client profile:
    the tools the profile does not hold cannot be named,
    and the ones it does hold run under a role that may read the board and
    append a Board Message and do nothing else.
    """
    return db.connect("client")


def _one_line(error) -> str:
    """An error as one line, so a message never carries a traceback."""
    message = " ".join(str(error).split())
    return message or error.__class__.__name__


def _token_matches(sent: str | None, expected: str) -> bool:
    """Whether ``sent`` is the credential, compared without an early exit.

    ``hmac.compare_digest`` compares every byte of both values, so the time the
    answer takes does not say how much of a wrong token was right. A missing
    header is not a credential either.
    """
    if sent is None:
        return False
    return hmac.compare_digest(sent.encode("utf-8"), expected.encode("utf-8"))


def handler_class(conn_factory, expected_token: str):
    """The one request handler, closed over its connection factory and token.

    The token is captured here and never written anywhere: the comparison is the
    only thing that touches it.
    """
    factory = conn_factory

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "tomsquad-board-http"

        # -- the two methods the endpoint answers ---------------------------

        def do_GET(self):  # noqa: N802 — http.server's own spelling
            """The client's server-to-client stream: 405 is enough.

            The endpoint is one door, so the credential is still required: a
            ``GET`` without it is refused before it is answered at all.
            """
            if not self._authorized():
                return
            self._refuse(405, "no event stream")

        def do_POST(self):  # noqa: N802
            path = urllib.parse.urlsplit(self.path).path
            if path != PATH:
                self._refuse(404, f"no endpoint at {path!r}")
                return
            if not self._authorized():
                return
            length, refusal = self._framing()
            if refusal is not None:
                self._refuse(*refusal)
                return
            body = self._read_body(length)
            if body is _DEADLINE:
                self._refuse(408, "request body timed out")
                return
            if body is None:  # the peer is gone; there is nobody to answer
                self.close_connection = True
                return
            if len(body) != length:
                self._refuse(400, "incomplete request body")
                return
            self._answer(body)

        # -- the credential -------------------------------------------------

        def _authorized(self) -> bool:
            """Read the one header; refuse with the measured 401 when it is not it.

            The credential is never read from the query string, and the refusal
            is an HTTP status rather than a JSON-RPC error: the pinned client
            reads a JSON-RPC error here as the era fallback and goes on to
            ``initialize``.
            """
            sent = self.headers.get(TOKEN_HEADER)
            if _token_matches(sent, expected_token):
                return True
            self._refuse(401, "credential")
            return False

        # -- framing, before a byte is read ---------------------------------

        def _framing(self):
            """The validated body length, or the refusal that framing earns.

            A body is framed by exactly one ``Content-Length``: an ASCII
            integer, nonnegative, and at most :data:`MAX_BODY_BYTES`. Anything
            else is refused here, before a byte of the body is read, because a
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
                return None, (413, "request body over the board's ceiling")
            return length, None

        def _read_body(self, length: int):
            """``length`` bytes of body, or why there are none.

            The read is under :data:`BODY_READ_TIMEOUT` and nothing else is:
            the deadline bounds the body being read, never a response.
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

        # -- the exchange ----------------------------------------------------

        def _answer(self, body: bytes) -> None:
            """One JSON-RPC message, answered.

            The era probe is answered here rather than by the board's own
            handler: it is a method this server does not implement, and the
            measured answer is the same ``-32601`` ``handle`` gives any unknown
            method. Everything else is ``board_mcp.handle`` under the client
            profile, and a notification is a ``202`` with no body.
            """
            try:
                message = json.loads(body)
            except (ValueError, UnicodeDecodeError) as error:
                self._write_json({"jsonrpc": "2.0", "id": None,
                                  "error": {"code": PARSE_ERROR,
                                            "message": f"parse error: {error}"}})
                return
            if not isinstance(message, dict):
                self._write_json({"jsonrpc": "2.0", "id": None,
                                  "error": {"code": INVALID_REQUEST,
                                            "message": "a request must be an object"}})
                return

            mid = message.get("id")
            if message.get("method") == ERA_PROBE:
                self._write_json({"jsonrpc": "2.0", "id": mid,
                                  "error": {"code": METHOD_NOT_FOUND,
                                            "message": f"method not found: {ERA_PROBE}"}})
                return

            connection = None

            def conn_factory():
                nonlocal connection
                connection = factory()
                return connection

            try:
                reply = board_mcp.handle(message, conn_factory, profile=PROFILE)
            except Exception as error:  # never a traceback, never a dead thread
                debuglog.emit(COMPONENT, "http.error",
                              message=_one_line(error))
                self._write_json({"jsonrpc": "2.0", "id": mid,
                                  "error": {"code": INTERNAL_ERROR,
                                            "message": _one_line(error)}})
                return
            finally:
                if connection is not None:
                    try:
                        connection.close()
                    except Exception:
                        pass

            if reply is None:  # a notification — nothing to answer
                self._write(202)
                return
            self._write_json(reply)

        # -- writing ---------------------------------------------------------

        def _refuse(self, status: int, reason: str) -> None:
            """A refusal this layer makes, before or instead of a body.

            No body was read, so the connection ends with the response —
            otherwise the next request would be read into the bytes still on the
            wire. The event carries the path and never the query string: a
            credential in a URL is not a credential, and it is not an event
            either.
            """
            self.close_connection = True
            debuglog.emit(COMPONENT, "http.refused", status=status, reason=reason,
                          path=urllib.parse.urlsplit(self.path).path)
            self._write(status)

        def _write_json(self, reply: dict) -> None:
            payload = json.dumps(reply).encode("utf-8")
            self._write(200, payload, "application/json")

        def _write(self, status: int, body: bytes = b"",
                   content_type: str | None = None) -> None:
            self.send_response(status)
            if content_type:
                self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            if body:
                self.wfile.write(body)

        def log_message(self, fmt, *args):
            pass  # the endpoint reports through the debug sink, not stderr

    return Handler


class BoundedServer(ThreadingHTTPServer):
    """A ``ThreadingHTTPServer`` that serves at most ``limit`` at once.

    ``ThreadingHTTPServer`` starts one thread per connection and never bounds
    them, so a caller that opens connections and sends nothing holds a thread
    each for as long as it likes. One slot is taken before a connection is
    handed to its handler thread and released when that thread ends; when every
    slot is taken the connection is refused with ``503`` rather than given a
    thread, so the accept loop never blocks and the process never grows.
    """

    def __init__(self, address, handler, *, limit=MAX_CONNECTIONS,
                 bind_and_activate=True):
        self.connection_limit = limit
        self.active = 0
        self._slots = threading.BoundedSemaphore(limit)
        super().__init__(address, handler, bind_and_activate=bind_and_activate)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self._refuse_busy(request, client_address)
            return
        self.active += 1
        try:
            super().process_request(request, client_address)
        except BaseException:
            # The handler thread never started, so nothing else will release
            # this slot: `process_request_thread` is what releases every other.
            self.active -= 1
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.active -= 1
            self._slots.release()

    def _refuse_busy(self, request, client_address) -> None:
        """A connection over the bound: ``503``, and the socket is closed.

        It never reached a handler, so no body was read and no slot was taken.
        """
        debuglog.emit(COMPONENT, "http.refused", status=503,
                      reason="too many connections",
                      client=f"{client_address[0]}")
        try:
            request.sendall(b"HTTP/1.1 503 Service Unavailable\r\n"
                            b"Content-Length: 0\r\nConnection: close\r\n\r\n")
        except OSError:
            pass
        self.close_request(request)

    def handle_error(self, request, client_address):
        """A handler that raised: recorded, and never a traceback on stderr."""
        error = sys.exc_info()[1]
        debuglog.emit(COMPONENT, "http.error",
                      message=f"{type(error).__name__}: {_one_line(error)}")


def build(*, conn_factory=None, token=None, bind=None, port=None,
          limit=None) -> BoundedServer:
    """The board's HTTP server, bound to the deployment's own address.

    ``token`` is resolved here and refused when it is unset or a placeholder,
    so a deployment with no credential does not start
    a listener at all. ``bind`` and ``port`` default to the deployment's values;
    ``limit`` defaults to :data:`MAX_CONNECTIONS`.
    """
    expected = config.require(TOKEN_ENV) if token is None else token
    if config.is_placeholder(expected):
        raise config.ConfigError(f"{TOKEN_ENV} is unset")
    address = bind or deployment_address()
    number = deployment_port() if port is None else port
    return BoundedServer(
        (address, number),
        handler_class(conn_factory or client_connection, expected),
        limit=MAX_CONNECTIONS if limit is None else limit)


def main() -> int:
    """Serve the client profile until the process is stopped."""
    try:
        expected = config.require(TOKEN_ENV)
    except config.ConfigError as error:
        print(f"board_http: {error}", file=sys.stderr)
        return 2
    try:
        debuglog.configure_db(config.db_dsn("client"))
    except config.ConfigError as error:
        print(f"board_http: event sink disabled — {error}", file=sys.stderr)

    # The health board's claim and its 5 s beat, on the External
    # Client's own role: this door serves that profile and claims its name
    # `board-mcp`. A failure is reported and never stops the listener.
    heartbeat = health.Heartbeat("board-mcp", "client")
    try:
        with heartbeat.connection() as startup:
            health.claim(startup, "board-mcp", heartbeat.instance)
    except Exception as error:
        heartbeat.claim_failed(error)
    heartbeat.start()

    address, number = deployment_address(), deployment_port()
    httpd = build(token=expected, bind=address, port=number)
    print(f"board_http: the client profile on {address}:{number}", file=sys.stderr)
    try:
        httpd.serve_forever()
    finally:
        heartbeat.stop()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
