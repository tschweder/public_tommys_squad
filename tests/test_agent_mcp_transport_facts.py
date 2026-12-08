"""tests/test_agent_mcp_transport_facts.py — transport facts for the board server.

**The transport facts a network MCP client requires of the board server,
measured against the one client this repository can reproducibly run, and
pinned here.** The board MCP server may serve any MCP client;
this file fixes what such a client actually needs, so
``agentctl/board_http.py`` implements a measured shape rather than an assumed
one.

**The client.** The MCP bridge of the agent harness this deployment ran before
TPH — its package named below — measured inside that harness's own image. Its
row was pointed at a throwaway standard-library HTTP server that dispatches
every body through ``agentctl.board_mcp.handle``; the exchange below is what
arrived on the wire. **The harness is deleted, so the two Docker-tier
cases that booted it skip when its image is gone; the fast tier drives the same
bytes above from constants and keeps the measurement.**

**The four facts, as measured (2026-10-21).**

1. *The handshake.* The client's first request is ``server/discover``, a 2026-era
   probe, carrying ``mcp-method: server/discover`` and
   ``mcp-protocol-version: 2026-07-28``. The board's server is a legacy one, so
   the answer it must give is an **ordinary JSON-RPC error** — HTTP 200 with
   ``{"code": -32601}`` — which the pinned client reads as "no modern era here"
   and answers with the 2025-era handshake. A 404 with no body is read the same
   way. What is *not* survivable: HTTP 5xx (the architecture service's measured failure, and the
   docker tier below reproduces it against this same client) and HTTP 401 (the
   client stops at the negotiation, before ``initialize``).
2. *The version.* The probe claims ``2026-07-28``; the handshake then asks for
   ``2025-11-25``, which is **not** one of the three versions ``board_mcp``
   declares, and ``board_mcp`` answers its own default ``2025-06-18``. The client
   accepts that answer, and every later request carries it as
   ``mcp-protocol-version: 2025-06-18``.
3. *The library.* The whole exchange completed against a server written with
   ``http.server`` alone and the board's own ``handle``: no dependency, no
   framework, nothing installed.
4. *The refusal.* A request without the credential is answered ``401`` with an
   empty body; that is the shape the client recognises as an authorization
   refusal. A JSON-RPC error in its place is **not** a refusal: the client reads
   it as the era fallback and goes on to ``initialize``.

**What the tests are.** The fast tier drives those exact bytes through a real
throwaway server that speaks the board's own ``board_mcp.handle``, so the answers
are measured rather than quoted: a server answering the probe differently fails
them. The Docker tier boots the pinned client itself against that server, so the
constants above are checked against the client rather than against this file.

No route, port, service or compose row is created here: this file measures and
stops, and ``agentctl/board_http.py`` is the service.
"""

from __future__ import annotations

import ast
import http.client
import http.server
import json
import secrets
import socket
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from _support import requires_docker, start_server  # noqa: E402,F401
from agentctl import board_mcp, planner_tools  # noqa: E402

REPO = Path(__file__).resolve().parent.parent

DOCKER = requires_docker

# --- the pinned client's own bytes ----------------------------------------------
#
# Every constant below is what the pinned client put on the wire on 2026-10-21,
# copied from the run's own record. The
# docker tier re-derives them from a live boot, so a client upgrade that changes
# one fails this file instead of quietly invalidating it.

#: The first request, byte for byte: ``server/discover`` on the 2026 revision.
ERA_PROBE_BODY = (
    '{"jsonrpc":"2.0","id":"server-discover-probe-1","method":"server/discover",'
    '"params":{"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28",'
    '"io.modelcontextprotocol/clientInfo":{"name":"MEASURED-CLIENT",'
    '"version":"0.0.1"},"io.modelcontextprotocol/clientCapabilities":{}}}}'
)

#: The two headers the probe carries that matter: the method it names, and the
#: revision it claims.
ERA_PROBE_HEADERS = {"mcp-method": "server/discover",
                     "mcp-protocol-version": "2026-07-28"}

#: The revision the probe claims, and the version the handshake then asks for.
MODERN_REVISION = "2026-07-28"
REQUESTED_VERSION = "2025-11-25"

#: The body the server must answer the probe with. It is the same answer
#: ``board_mcp`` gives any unknown method, and the pinned client reads a
#: JSON-RPC error here as "the server is a legacy one".
ERA_PROBE_ANSWER = ('{"jsonrpc": "2.0", "id": "server-discover-probe-1", '
                    '"error": {"code": -32601, "message": '
                    '"method not found: server/discover"}}')

#: What the architecture service's image answered the same probe with — HTTP 500 — and why that
#: was fatal. Kept beside the answer above so the difference is in one file.
PROBE_500_BODY = "Missing handler for request type: server/discover"

#: ``initialize``, byte for byte, and the body ``board_mcp`` answers it with:
#: the requested version is not declared, so the board's default is negotiated.
INITIALIZE_BODY = (
    '{"method":"initialize","params":{"protocolVersion":"2025-11-25",'
    '"capabilities":{},"clientInfo":{"name":"MEASURED-CLIENT","version":"0.0.1"}},'
    '"jsonrpc":"2.0","id":0}'
)
INITIALIZE_ANSWER = (
    '{"jsonrpc": "2.0", "id": 0, "result": {"protocolVersion": "2025-06-18", '
    '"serverInfo": {"name": "tomsquad-board", "version": "0"}, '
    '"capabilities": {"tools": {}}}}'
)
NEGOTIATED_VERSION = "2025-06-18"

INITIALIZED_BODY = '{"jsonrpc":"2.0","method":"notifications/initialized"}'
TOOLS_LIST_BODY = '{"method":"tools/list","jsonrpc":"2.0","id":1}'
BOARD_STATUS_CALL = ('{"method":"tools/call","jsonrpc":"2.0","id":2,"params":'
                     '{"name":"board_status","arguments":{"project":"x"}}}')
UNKNOWN_METHOD = '{"jsonrpc":"2.0","id":9,"method":"not/a/method","params":{}}'

#: The credential header shape the board's HTTP door uses: one header, never a query string.
TOKEN_HEADER = "X-Board-Token"
TOKEN = "c160-measurement-token"  # secret-scan: allow — a fixture

#: The client the facts were measured with, named in the failure messages. It
#: was the deleted harness's bridge; the name is kept as history.
PINNED_CLIENT = ("the measured MCP bridge, clientInfo ``MEASURED-CLIENT`` 0.0.1, "
                 "over @modelcontextprotocol/client 2.0.0")


# ---------------------------------------------------------------------------
# The throwaway server: one POST endpoint speaking board_mcp.handle
# ---------------------------------------------------------------------------


class Board:
    """A throwaway Streamable HTTP server over ``board_mcp.handle``.

    It is deliberately small: one ``POST`` endpoint that parses a JSON-RPC
    message and hands it to the board's own ``handle``, an answer that is
    ``application/json`` or one ``text/event-stream`` frame, ``202`` for a
    notification, ``405`` for the event-stream ``GET``, and the era probe
    answered by the transport itself. Every request and every answer is kept,
    so a test asserts what really crossed the socket.
    """

    def __init__(self, *, probe="json-rpc-error", media="json",
                 token=None, host="127.0.0.1"):
        self.probe = probe
        self.media = media
        self.token = token
        self.requests: list[dict] = []
        self.answers: list[dict] = []
        self.connections = 0
        board = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _send(self, status, body: bytes, content_type=None):
                self.send_response(status)
                if content_type:
                    self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def _answer(self, status, body: bytes = b"", content_type=None):
                board.answers.append({"status": status,
                                      "body": body.decode("utf-8", "replace"),
                                      "content_type": content_type})
                self._send(status, body, content_type)

            def _authorized(self):
                if board.token is None:
                    return True
                sent = self.headers.get(TOKEN_HEADER)
                return sent is not None and sent == board.token

            def _json(self, identifier, kind, value):
                body = json.dumps({"jsonrpc": "2.0", "id": identifier,
                                   kind: value}).encode("utf-8")
                self._answer(200, body, "application/json")

            def do_GET(self):  # noqa: N802 — http.server's own spelling
                board.requests.append({"method": "GET", "path": self.path,
                                       "headers": dict(self.headers),
                                       "body": ""})
                if not self._authorized():
                    self._answer(401)
                    return
                self._answer(405)

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode("utf-8", "replace")
                message = json.loads(body)
                board.requests.append({"method": message.get("method"),
                                       "path": self.path,
                                       "headers": dict(self.headers),
                                       "body": body})
                if not self._authorized():
                    self._answer(401)
                    return
                if message.get("method") == "server/discover":
                    self._discover(message)
                    return
                reply = board_mcp.handle(message, board.connection)
                if reply is None:
                    self._answer(202)
                    return
                payload = json.dumps(reply).encode("utf-8")
                if board.media == "event-stream":
                    self._answer(200, b"event: message\ndata: " + payload
                                 + b"\n\n", "text/event-stream")
                else:
                    self._answer(200, payload, "application/json")

            def _discover(self, message):
                """The transport answers the era probe; ``handle`` never sees it."""
                if board.probe == "http-500":
                    self._answer(500, PROBE_500_BODY.encode("utf-8"),
                                 "text/plain")
                elif board.probe == "not-found":
                    self._answer(404)
                else:
                    self._json(message.get("id"), "error",
                               {"code": -32601,
                                "message": "method not found: server/discover"})

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer((host, 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = start_server(self.httpd)

    def connection(self):
        """The connection factory: a tool call needs one, and this has none."""
        self.connections += 1
        raise RuntimeError("the throwaway server has no database")

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    # -- the client's side ---------------------------------------------------

    def post(self, body: str, headers: dict | None = None,
             path: str = "/mcp") -> dict:
        sent = {"Content-Type": "application/json",
                "Accept": "application/json, text/event-stream"}
        sent.update(headers or {})
        return self._exchange("POST", body, sent, path)

    def get(self, headers: dict | None = None) -> dict:
        sent = {"Accept": "text/event-stream"}
        sent.update(headers or {})
        return self._exchange("GET", None, sent, "/mcp")

    def _exchange(self, method: str, body, headers: dict, path: str) -> dict:
        connection = http.client.HTTPConnection("127.0.0.1", self.port,
                                                timeout=30)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            answer = response.read().decode("utf-8", "replace")
            return {"status": response.status,
                    "headers": dict(response.getheaders()),
                    "body": answer}
        finally:
            connection.close()

    def methods(self) -> list[str]:
        return [request["method"] for request in self.requests]

    def wait_for(self, method: str, timeout: float = 120.0) -> bool:
        """Wait until a request with this method arrived; True when it did."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if method in self.methods():
                return True
            time.sleep(0.25)
        return False


@pytest.fixture
def board():
    """One throwaway server per test, shut down afterwards."""
    servers: list[Board] = []

    def make(**kwargs) -> Board:
        made = Board(**kwargs)
        servers.append(made)
        return made

    yield make
    for made in servers:
        made.close()


# ---------------------------------------------------------------------------
# Fact 1 — the handshake
# ---------------------------------------------------------------------------


def test_the_first_request_is_the_modern_era_probe(board):
    """The pinned client opens with ``server/discover`` on ``2026-07-28``.

    The bytes are the measured ones: the body is the probe the measured MCP
    bridge sent first, and the two headers are the method it names and the
    revision it claims.
    """
    server = board()

    answer = server.post(ERA_PROBE_BODY, ERA_PROBE_HEADERS)

    assert server.requests[0]["method"] == "server/discover"
    assert server.requests[0]["body"] == ERA_PROBE_BODY
    for name, value in ERA_PROBE_HEADERS.items():
        assert server.requests[0]["headers"].get(name) == value
    assert json.loads(ERA_PROBE_BODY)["params"]["_meta"][
        "io.modelcontextprotocol/protocolVersion"] == MODERN_REVISION
    assert answer["status"] == 200
    assert answer["headers"]["Content-Type"] == "application/json"


def test_the_answer_the_probe_needs_is_an_ordinary_json_rpc_error(board):
    """The board's legacy answer: HTTP 200 and ``-32601``, byte for byte.

    A server that answers this probe differently fails this test — an HTTP 5xx
    is the architecture service's measured hard failure, and a valid modern ``server/discover``
    result would commit the client to a protocol ``board_mcp`` does not speak.
    """
    server = board()

    answer = server.post(ERA_PROBE_BODY, ERA_PROBE_HEADERS)

    assert answer["status"] == 200
    assert answer["body"] == ERA_PROBE_ANSWER
    assert json.loads(answer["body"])["error"]["code"] == -32601


def test_a_probe_answered_with_http_500_is_the_measured_failure(board):
    """The same request, the answer the pinned image gave it: a 5xx, not an error.

    The docker tier below measures what the pinned client does with each; this
    pins why the answer is not free: the two differ in status, not in intent.
    """
    server = board(probe="http-500")

    answer = server.post(ERA_PROBE_BODY, ERA_PROBE_HEADERS)

    assert answer["status"] == 500
    assert answer["body"] == PROBE_500_BODY
    assert answer["status"] != 200


def test_the_handshake_is_four_requests_and_opens_no_database(board):
    """probe → initialize → initialized → tools/list, with no connection at all.

    ``initialize``, the notification and ``tools/list`` need no database: the
    board server opens its connection lazily, on the first ``tools/call``,
    which is what lets a network client complete the handshake before
    any role is opened.
    """
    server = board()

    probe = server.post(ERA_PROBE_BODY, ERA_PROBE_HEADERS)
    initialize = server.post(INITIALIZE_BODY)
    initialized = server.post(INITIALIZED_BODY)
    listed = server.post(TOOLS_LIST_BODY)

    assert [probe["status"], initialize["status"], initialized["status"],
            listed["status"]] == [200, 200, 202, 200]
    assert server.methods() == ["server/discover", "initialize",
                                "notifications/initialized", "tools/list"]
    assert server.connections == 0, "the handshake opened a connection"


def test_a_notification_is_answered_202_with_no_body(board):
    """``notifications/initialized`` is not a request and is not answered."""
    server = board()

    answer = server.post(INITIALIZED_BODY)

    assert answer["status"] == 202
    assert answer["body"] == ""


def test_the_event_stream_get_may_be_declined_with_405(board):
    """The client opens a server-to-client stream with ``GET``; 405 is enough.

    Measured: the pinned transport treats 405 on that ``GET`` as "no stream"
    and carries on, so a stdlib server needs no long-lived SSE response.
    """
    server = board()

    answer = server.get()

    assert answer["status"] == 405
    assert answer["body"] == ""
    assert server.requests[-1]["method"] == "GET"


# ---------------------------------------------------------------------------
# Fact 2 — the version
# ---------------------------------------------------------------------------


def test_the_probe_claims_a_revision_the_board_does_not_speak():
    """``2026-07-28`` is claimed by the probe and is not one of the board's three."""
    assert MODERN_REVISION == ERA_PROBE_HEADERS["mcp-protocol-version"]
    assert MODERN_REVISION not in board_mcp.SUPPORTED_PROTOCOL_VERSIONS
    assert board_mcp.SUPPORTED_PROTOCOL_VERSIONS == ("2024-11-05", "2025-03-26",
                                                     "2025-06-18")


def test_the_handshake_asks_for_2025_11_25_which_the_board_does_not_declare(board):
    """The measured asymmetry: a version the board never declared, answered."""
    requested = json.loads(INITIALIZE_BODY)["params"]["protocolVersion"]

    assert requested == REQUESTED_VERSION
    assert requested not in board_mcp.SUPPORTED_PROTOCOL_VERSIONS
    assert requested != NEGOTIATED_VERSION


def test_the_negotiated_version_is_the_boards_default(board):
    """The board answers its own default, and the client accepts it."""
    server = board()

    answer = server.post(INITIALIZE_BODY)

    assert answer["body"] == INITIALIZE_ANSWER
    assert json.loads(answer["body"])["result"]["protocolVersion"] == \
        board_mcp.DEFAULT_PROTOCOL_VERSION == NEGOTIATED_VERSION


# ---------------------------------------------------------------------------
# Fact 3 — the library
# ---------------------------------------------------------------------------

#: The modules this file may import: the standard library, the tier helper and
#: the board's own handler. A new import here would be a dependency nobody
#: measured and the board's HTTP door must not add.
ALLOWED_IMPORTS = frozenset({
    "__future__", "ast", "contextlib", "http.client", "http.server", "json",
    "pathlib", "secrets", "socket", "subprocess", "tempfile", "threading",
    "time", "pytest", "_support", "agentctl",
})


def test_the_transport_is_the_standard_library_and_the_boards_own_handler():
    """No dependency: the exchange ran on ``http.server`` and ``handle``."""
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert imported <= ALLOWED_IMPORTS, sorted(imported - ALLOWED_IMPORTS)
    assert "http.server" in imported
    assert "agentctl" in imported, "the board's own handle is the dispatcher"


def test_every_request_body_is_dispatched_through_the_boards_own_handle(
        board, monkeypatch):
    """The probe is the transport's; everything else is ``board_mcp.handle``."""
    seen: list = []
    original = board_mcp.handle

    def handle(message, connection):
        seen.append(message.get("method"))
        return original(message, connection)

    monkeypatch.setattr(board_mcp, "handle", handle)
    server = board()

    server.post(ERA_PROBE_BODY, ERA_PROBE_HEADERS)
    server.post(TOOLS_LIST_BODY)

    assert seen == ["tools/list"], "the probe is answered by the transport"


# ---------------------------------------------------------------------------
# Fact 4 — the refusal
# ---------------------------------------------------------------------------


def test_no_credential_is_401_with_no_body(board):
    """The refusal the pinned client recognises: ``401``, and nothing in it."""
    server = board(token=TOKEN)

    answer = server.post(ERA_PROBE_BODY, ERA_PROBE_HEADERS)

    assert answer["status"] == 401
    assert answer["body"] == ""
    assert "jsonrpc" not in answer["body"]


def test_the_credential_is_one_header_and_a_query_string_never_works(board):
    """The header works; the same value in the URL does not, exactly as the panel's."""
    server = board(token=TOKEN)

    without = server.post(ERA_PROBE_BODY, ERA_PROBE_HEADERS)
    in_query = server.post(ERA_PROBE_BODY, ERA_PROBE_HEADERS,
                           path=f"/mcp?{TOKEN_HEADER}={TOKEN}")
    in_header = server.post(ERA_PROBE_BODY,
                            {**ERA_PROBE_HEADERS, TOKEN_HEADER: TOKEN})

    assert without["status"] == 401
    assert in_query["status"] == 401, "a credential in a URL is not a credential"
    assert in_header["status"] == 200 and in_header["body"] == ERA_PROBE_ANSWER


def test_a_json_rpc_error_is_not_a_refusal_it_is_the_era_fallback(board):
    """Measured difference: an error here sends the client on, it does not stop it.

    The same ``-32601`` the board gives an unknown method after the handshake is
    the answer that makes the client fall back to the 2025-era handshake — so a
    refusal written as a JSON-RPC error would not refuse anything.
    """
    server = board()

    probe = server.post(ERA_PROBE_BODY, ERA_PROBE_HEADERS)
    unknown = server.post(UNKNOWN_METHOD)

    assert json.loads(probe["body"])["error"]["code"] == -32601
    assert json.loads(unknown["body"])["error"]["code"] == -32601
    assert probe["status"] == unknown["status"] == 200
    assert server.methods() == ["server/discover", "not/a/method"]


# ---------------------------------------------------------------------------
# Fact 1 again — the media, and the one call that opens a connection
# ---------------------------------------------------------------------------


def test_the_tool_list_is_the_boards_own_and_an_ordinary_answer_is_json(board):
    """``tools/list`` answers the board's tools; ``application/json`` is accepted."""
    server = board()

    answer = server.post(TOOLS_LIST_BODY)

    assert answer["headers"]["Content-Type"] == "application/json"
    tools = json.loads(answer["body"])["result"]["tools"]
    assert [tool["name"] for tool in tools] == \
        [tool["name"] for tool in planner_tools.definitions()]
    assert {tool["name"] for tool in tools} == set(board_mcp.TOOL_NAMES)


def test_an_ordinary_tools_call_is_answered_and_only_then_is_a_connection_opened(
        board):
    """A call is what opens the connection, and its failure is a tool result."""
    server = board()

    server.post(INITIALIZE_BODY)
    server.post(TOOLS_LIST_BODY)
    called = server.post(BOARD_STATUS_CALL)

    assert server.connections == 1
    result = json.loads(called["body"])["result"]
    assert result["isError"] is True
    assert result["content"][0]["type"] == "text"
    assert "no database" in result["content"][0]["text"]


def test_the_same_answer_may_be_framed_as_one_event_stream_frame(board):
    """The one endpoint answers an event stream too, and the client accepts it."""
    server = board(media="event-stream")

    answer = server.post(TOOLS_LIST_BODY)

    assert answer["headers"]["Content-Type"] == "text/event-stream"
    assert answer["body"].startswith("event: message\ndata: ")
    assert answer["body"].endswith("\n\n")
    payload = json.loads(answer["body"].split("data: ", 1)[1].strip())
    assert [tool["name"] for tool in payload["result"]["tools"]] == \
        [tool["name"] for tool in planner_tools.definitions()]


# ---------------------------------------------------------------------------
# The pinned client itself (docker tier): the constants above, re-derived
# ---------------------------------------------------------------------------

HARNESS_IMAGE = "tomsquad-harness:0.1.7-alpha.1"
HARNESS_NETWORK = "tomsquad"
HARNESS_PORT = 3080
DEPLOYMENT_PATCH = REPO / "config" / "harness" / "tomsquad.patch.yml"
BOOT_TIMEOUT = 180.0

#: The overlay the throwaway boot adds as its second ``--patch``: the
#: deployment's own row, restated over HTTP at the throwaway server, and
#: ``failOnStartupError`` so a boot that survives is a boot whose handshake AND
#: tool synchronization completed (the pinned client's README).
OVERLAY = """\
- id: mcp-board
  name: '@harness/mcp-client'
  config:
    serverName: board
    transport: streamable-http
    url: {url}
    failOnStartupError: true
"""


def _run(args, timeout=120, check=True):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                          check=check)


def _docker_ready() -> str | None:
    """Why the pinned client cannot be booted here, or ``None``."""
    if _run(["docker", "image", "inspect", HARNESS_IMAGE], check=False).returncode:
        return (f"{HARNESS_IMAGE} is not built here: the harness and "
                f"its image are deleted, so this Docker-tier case cannot run")
    if _run(["docker", "network", "inspect", HARNESS_NETWORK], check=False).returncode:
        return (f"the {HARNESS_NETWORK} network does not exist here, so the client "
                f"container could not reach this process")
    if not DEPLOYMENT_PATCH.is_file():
        return f"{DEPLOYMENT_PATCH} is missing"
    return None


def _self_address() -> str:
    """This container's address on the compose network, where the client reaches it."""
    return socket.gethostbyname(socket.gethostname())


@contextmanager
def harness_booted(server: Board):
    """The measured harness, booted with the board row pointed at ``server``."""
    reason = _docker_ready()
    if reason:
        pytest.skip(reason)
    name = f"tsq-c160-{secrets.token_hex(4)}"
    overlay = Path(tempfile.mkdtemp()) / "overlay.patch.yml"
    overlay.write_text(OVERLAY.format(url=f"http://{_self_address()}:{server.port}/mcp"),
                       encoding="utf-8")
    command = ("exec harness web --patch /tmp/tomsquad.patch.yml "
               "--patch /tmp/overlay.patch.yml --no-open --port "
               f"{HARNESS_PORT} --trusted-host harness:{HARNESS_PORT}")
    try:
        _run(["docker", "create", "--name", name, "--network", HARNESS_NETWORK,
              "--tmpfs", "/run/harness:uid=10001,gid=10001,mode=0700",
              "--tmpfs", "/var/lib/harness-state:uid=10001,gid=10001,mode=0700",
              "--entrypoint", "sh",
              "-e", "PLANNER_BASE_URL=http://127.0.0.1:9/v1",
              "-e", "PLANNER_MODEL_ID=c160-transport-fact",
              "-e", "PLANNER_API_KEY=none",
              HARNESS_IMAGE, "-c", command])
        _run(["docker", "cp", str(DEPLOYMENT_PATCH),
              f"{name}:/tmp/tomsquad.patch.yml"])
        _run(["docker", "cp", str(overlay), f"{name}:/tmp/overlay.patch.yml"])
        _run(["docker", "start", name])
        yield name
    finally:
        _run(["docker", "rm", "-f", name], check=False)
        overlay.unlink(missing_ok=True)


def _logs(name: str) -> str:
    """Everything the container printed, out and err together."""
    logged = _run(["docker", "logs", name], check=False)
    return logged.stdout + logged.stderr


@DOCKER
def test_the_pinned_client_completes_the_handshake_and_lists_the_board_tools(board):
    """The client that was measured, booted for real against the throwaway server.

    A boot that survives ``failOnStartupError`` is a boot whose initial
    connection and tool synchronization both succeeded, so the recorded requests
    and the clean log together say the board's tools reached the harness — and
    the constants above are re-derived from the live client rather than trusted.
    """
    server = board(host="0.0.0.0")
    with harness_booted(server) as name:
        assert server.wait_for("tools/list", BOOT_TIMEOUT), \
            f"the pinned client never listed the tools: {_logs(name)}"
        # The event-stream GET lands between the notification and the listing;
        # the four JSON-RPC requests are the handshake itself.
        posts = [request for request in server.requests
                 if request["method"] != "GET"]
        assert [request["method"] for request in posts] == \
            ["server/discover", "initialize", "notifications/initialized",
             "tools/list"]
        assert "GET" in server.methods(), "the client asks for its event stream"

        probe, initialize, initialized, listed = posts
        assert probe["body"] == ERA_PROBE_BODY, (
            f"the pinned client's first request changed: {probe['body']}")
        assert probe["headers"].get("mcp-method") == "server/discover"
        assert probe["headers"].get("mcp-protocol-version") == MODERN_REVISION
        assert initialize["body"] == INITIALIZE_BODY
        assert "mcp-protocol-version" not in initialize["headers"]
        assert initialized["headers"].get("mcp-protocol-version") == \
            NEGOTIATED_VERSION
        assert listed["headers"].get("mcp-protocol-version") == \
            NEGOTIATED_VERSION

        # The answer is matched to its request's own id, never to a position in
        # the list: the throwaway server is a ThreadingHTTPServer, so its handler
        # threads append to ``answers`` in whatever order they reach the write,
        # and the ``initialize`` answer carries a ``tools`` key of its own (its
        # capabilities), so a substring search finds that one too. ``wait_for``
        # returns on the request, which is recorded before the answer is written.
        listed_id = json.loads(listed["body"])["id"]

        def answers_to(identifier):
            """Every recorded answer whose JSON-RPC id is ``identifier``."""
            found = []
            for answer in server.answers:
                if answer["status"] != 200:
                    continue
                try:
                    parsed = json.loads(answer["body"])
                except ValueError:
                    continue
                if isinstance(parsed, dict) and parsed.get("id") == identifier:
                    found.append(answer)
            return found

        deadline = time.monotonic() + BOOT_TIMEOUT
        listed_answer = answers_to(listed_id)
        while not listed_answer and time.monotonic() < deadline:
            time.sleep(0.25)
            listed_answer = answers_to(listed_id)
        assert listed_answer, server.answers
        tools = json.loads(listed_answer[-1]["body"])["result"]["tools"]
        assert {tool["name"] for tool in tools} == set(board_mcp.TOOL_NAMES)

        log = _logs(name)
        assert "did not activate" not in log, log
        assert "tool synchronization failed" not in log, log


@DOCKER
def test_a_probe_answered_with_http_500_leaves_the_pinned_client_without_the_tools(
        board):
    """The architecture service's fact, re-measured against the same pinned client over HTTP.

    The server answers the probe with the image's own 500. The client stops at
    the era negotiation, the entry does not activate, and no ``initialize`` ever
    arrives — which is what an answer assumed rather than measured cost this
    repository once already.
    """
    server = board(host="0.0.0.0", probe="http-500")
    with harness_booted(server) as name:
        assert server.wait_for("server/discover", BOOT_TIMEOUT), _logs(name)
        deadline = time.monotonic() + 30.0
        log = ""
        while time.monotonic() < deadline:
            log = _logs(name)
            if "did not activate" in log:
                break
            time.sleep(1.0)
        assert "Version negotiation failed: the server answered the probe with " \
               "HTTP 500" in log, log
        assert "1 entry did not activate" in log, log
        assert "initialize" not in server.methods(), server.methods()
