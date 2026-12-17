"""tests/test_board_http.py — the board server over HTTP.

The board MCP server has a second
door: **one POST endpoint speaking JSON-RPC 2.0**, over the transport
measured and pinned in ``tests/test_agent_mcp_transport_facts.py``.
That file's own constants are imported
here rather than copied, so this file cannot drift away from the measurement it
implements.

What this file asserts, and why each one is here:

- **The handshake completes with no database connection at all.** The era probe
  is answered by the transport with the pinned ``-32601``; ``initialize``, the
  notification and ``tools/list`` open nothing, which is what lets a network
  client negotiate before any role is opened.
- **The endpoint serves the client profile alone.** Its ``tools/list`` names the
  board's four reads and the exchange's two tools, and none of the three tools
  that write the Queue; a write tool is refused as an *unknown tool*, and when
  it is forced past the profile the database refuses the INSERT — the two halves
  of one lock.
- **The credential is one header.** No header, a wrong one and the right value
  in a query string are each ``401`` with no body — the shape the pinned client
  reads as an authorization refusal, and never a JSON-RPC error.
- **Framing is bounded before it is read.** A malformed or over-ceiling
  ``Content-Length`` is refused without a byte of the body being read, and the
  endpoint serves a bounded number of connections at once.
- **Nothing is reachable that the deployment did not name.** The bind address is
  a deployment value whose default is the host's loopback, and the Compose row
  publishes the service by that value alone.
- **The credential reaches no event.** Every event the transport writes is
  asserted token-free, and the sink's own redaction is shown to remove one that
  were written.
"""

from __future__ import annotations

import ast
import http.client
import json
import socket
import time
from pathlib import Path

import psycopg
import pytest
import yaml

from _support import start_server  # noqa: E402,F401
import test_agent_mcp_transport_facts as pinned  # noqa: E402

from agentctl import board_http, board_mcp, config, debuglog  # noqa: E402

REPO = Path(__file__).resolve().parent.parent

#: The credential this file uses. It is a test value and never a deployment's.
TOKEN = "c162-board-token"

#: The pinned header: one header, never a query string.
TOKEN_HEADER = pinned.TOKEN_HEADER

#: The one path the endpoint serves.
PATH = "/mcp"

#: The three tools that write. The client's profile must hold none of them, and
#: its role must not be able to execute what they call.
WRITE_TOOLS = ("create_task", "link_blocking", "propose_skill")

#: The client's own tool list, exactly: the board's four
#: reads, two more reads (``list_projects`` and ``get_task``, which
#: the client's role may select the same tables for), and the exchange's two
#: tools, which append a Board Message under the client's own author and
#: write nothing else.
CLIENT_TOOLS = {"board_status", "architecture", "lessons", "skill_suggestions",
                "list_projects", "get_task", "board_messages", "send_message"}

ACCEPTANCE = "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests/test_thing.py"

#: An intent ``plan_from_intent`` accepts, so the forced-write case below fails
#: on the database's refusal rather than on the tool's own validation.
INTENT = {
    "project": "x",
    "title": "filed from outside",
    "goal": "what the Task must achieve",
    "acceptance_criteria": ["the criterion the change must meet"],
    "test_paths": ["tests/test_thing.py"],
    "impl_paths": ["src/thing.py"],
    "acceptance": ACCEPTANCE,
}

#: The modules ``agentctl/board_http.py`` may import: the standard library and
#: this repository. A third-party import would be a dependency nobody
#: measured and this module must not add.
ALLOWED_IMPORTS = frozenset({
    "__future__", "hmac", "json", "sys", "threading", "urllib.parse",
    "http.server", "agentctl",
})


def no_database():
    raise AssertionError("this request must not touch the database")


# ---------------------------------------------------------------------------
# The server, and a client that talks to it
# ---------------------------------------------------------------------------


class Board:
    """One real ``agentctl.board_http`` server on an ephemeral loopback port.

    ``conn_factory`` is the connection the transport opens for a ``tools/call``;
    the default counts the calls and refuses, so a case that expects no database
    fails loudly if one is opened.
    """

    def __init__(self, *, token=TOKEN, conn_factory=None, bind="127.0.0.1",
                 **kwargs):
        self.calls = 0
        self.httpd = board_http.build(
            token=token, conn_factory=conn_factory or self._refuse,
            bind=bind, port=0, **kwargs)
        self.port = self.httpd.server_address[1]
        self.thread = start_server(self.httpd)

    def _refuse(self):
        self.calls += 1
        raise AssertionError("this request must not touch the database")

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def post(self, body, *, headers=None, path=PATH, token=TOKEN):
        sent = {"Content-Type": "application/json",
                "Accept": "application/json, text/event-stream"}
        if token is not None:
            sent[TOKEN_HEADER] = token
        sent.update(headers or {})
        return exchange(self.port, "POST", path, body, sent)

    def get(self, *, token=TOKEN):
        sent = {"Accept": "text/event-stream"}
        if token is not None:
            sent[TOKEN_HEADER] = token
        return exchange(self.port, "GET", PATH, None, sent)

    def raw(self, payload: bytes, *, timeout: float = 5.0) -> socket.socket:
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=timeout)
        sock.sendall(payload)
        return sock


def exchange(port, method, path, body=None, headers=None, timeout=10) -> dict:
    """One request over a fresh connection: status, headers and body."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        answer = response.read().decode("utf-8", "replace")
        return {"status": response.status,
                "headers": {name.lower(): value
                            for name, value in response.getheaders()},
                "body": answer}
    finally:
        connection.close()


def request(method: str, path: str, *, length=None, body: bytes = b"",
            token=None) -> bytes:
    """A request as bytes, so a body can be claimed and never sent."""
    lines = [f"{method} {path} HTTP/1.1", "Host: 127.0.0.1"]
    if token is not None:
        lines.append(f"{TOKEN_HEADER}: {token}")
    if length is not None:
        lines.append(f"Content-Length: {length}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def read_head(sock, *, wait: float = 3.0) -> tuple:
    """The status line and headers, or a failure saying nothing came.

    The wait is the assertion: a server still reading a body that was never sent
    answers nothing at all, and a bare socket timeout would say that less clearly
    than this does.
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
            raise AssertionError(
                f"the server closed without a response ({buffer[:200]!r})")
        buffer += chunk
    head, _, rest = buffer.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status = int(lines[0].split(b" ")[1])
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(b":")
        headers[name.strip().lower().decode()] = value.strip().decode()
    return status, headers, rest


def closed(sock, *, wait: float = 3.0) -> bool:
    """Whether the server ended the connection: the body was left unread, so a
    second request must not be read into the bytes still on the wire."""
    sock.settimeout(wait)
    try:
        while sock.recv(65536):
            pass
        return True
    except TimeoutError:
        return False


def wait_until(predicate, *, timeout: float = 5.0, what: str = "condition") -> None:
    """Wait for a server-side fact, or fail naming it."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(f"the {what} never happened within {timeout}s")


@pytest.fixture()
def servers():
    """Every server a case starts, shut down afterwards."""
    made: list[Board] = []

    def make(**kwargs) -> Board:
        server = Board(**kwargs)
        made.append(server)
        return server

    yield make
    for server in made:
        server.close()


@pytest.fixture()
def client_connection(fresh_db):
    """A factory opening the External Client's own role on the throwaway database.

    ``SET ROLE`` is what makes the second half of the lock real: the connection
    is the client's, so a write the profile let through is still refused by the
    database.
    """
    def factory():
        connection = psycopg.connect(fresh_db)
        connection.execute("SET ROLE tomsquad_client")
        connection.commit()
        return connection

    return factory


def a_write_call(name="create_task", identifier=2) -> str:
    """One ``tools/call`` for a write tool, with arguments that would succeed."""
    arguments = dict(INTENT)
    if name == "link_blocking":
        arguments = {"blocked": 1, "blocker": 2}
    if name == "propose_skill":
        arguments = {"project": "global", "audience": "planner", "name": "a-skill",
                     "description": "d", "body": "b"}
    return json.dumps({"jsonrpc": "2.0", "id": identifier, "method": "tools/call",
                       "params": {"name": name, "arguments": arguments}})


# ---------------------------------------------------------------------------
# The pinned handshake, re-run against this server
# ---------------------------------------------------------------------------


def test_the_handshake_the_pinned_client_completes_needs_no_database(servers):
    """probe → initialize → initialized → tools/list, with no connection at all.

    The probe is answered by the transport with the pinned ``-32601`` (a 5xx is
    the architecture service's measured hard failure), the requested version is not one the board
    declares, and the board answers its own default — which the client accepts.
    """
    server = servers()

    probe = server.post(pinned.ERA_PROBE_BODY, headers=pinned.ERA_PROBE_HEADERS)
    initialize = server.post(pinned.INITIALIZE_BODY)
    initialized = server.post(pinned.INITIALIZED_BODY)
    listed = server.post(pinned.TOOLS_LIST_BODY)

    assert [probe["status"], initialize["status"], initialized["status"],
            listed["status"]] == [200, 200, 202, 200]
    assert probe["body"] == pinned.ERA_PROBE_ANSWER
    assert probe["headers"]["content-type"] == "application/json"
    assert initialize["body"] == pinned.INITIALIZE_ANSWER
    assert initialized["body"] == ""
    assert json.loads(listed["body"])["result"]["tools"]
    assert server.calls == 0, "the handshake opened a database connection"


def test_the_negotiated_version_is_the_boards_own_default(servers):
    """The version the handshake asks for is not declared, and the default is."""
    requested = json.loads(pinned.INITIALIZE_BODY)["params"]["protocolVersion"]

    answer = servers().post(pinned.INITIALIZE_BODY)

    assert requested == pinned.REQUESTED_VERSION
    assert requested not in board_mcp.SUPPORTED_PROTOCOL_VERSIONS
    assert json.loads(answer["body"])["result"]["protocolVersion"] == \
        pinned.NEGOTIATED_VERSION == board_mcp.DEFAULT_PROTOCOL_VERSION


def test_the_event_stream_get_is_declined_with_405_and_still_needs_the_token(servers):
    """The client opens a stream with ``GET``; 405 is enough.

    The endpoint is one door: a ``GET`` without the credential is refused before
    it is answered at all.
    """
    server = servers()

    without = server.get(token=None)
    with_token = server.get()

    assert without["status"] == 401
    assert with_token["status"] == 405
    assert with_token["body"] == ""


def test_an_ordinary_call_is_a_tool_result_and_opens_the_connection(servers):
    """A call is what opens a connection, and its failure is a tool result.

    The measured shape: a handler that raises is an ordinary
    ``{"content": [...], "isError": true}`` result, never a JSON-RPC error and
    never a broken connection.
    """
    server = servers()

    server.post(pinned.INITIALIZE_BODY)
    server.post(pinned.TOOLS_LIST_BODY)
    called = server.post(pinned.BOARD_STATUS_CALL)

    assert server.calls == 1
    result = json.loads(called["body"])["result"]
    assert result["isError"] is True
    assert result["content"][0]["type"] == "text"
    assert "must not touch the database" in result["content"][0]["text"]


def test_the_endpoint_is_the_one_path_the_client_is_pointed_at(servers):
    """One POST endpoint: any other path is not this server's business."""
    answer = servers().post(pinned.TOOLS_LIST_BODY, path="/somewhere-else")

    assert answer["status"] == 404


# ---------------------------------------------------------------------------
# The client's profile, and the two halves of the lock
# ---------------------------------------------------------------------------


def test_the_client_profile_lists_the_reads_and_no_write_tool(servers):
    """``tools/list`` over this transport is the client's list, and only it."""
    server = servers()

    listed = server.post(pinned.TOOLS_LIST_BODY)
    names = [tool["name"] for tool in json.loads(listed["body"])["result"]["tools"]]

    assert set(names) == CLIENT_TOOLS
    assert set(names) & set(WRITE_TOOLS) == set()
    assert board_http.PROFILE == "client"
    assert board_mcp.PROFILES == ("planner", "client")
    assert tuple(names) == board_mcp.PROFILE_TOOLS["client"]


def test_the_planners_own_door_is_the_whole_board_and_is_unchanged():
    """The harness's stdio path: no profile argument, every tool.

    The tools are one implementation with two doors; this is
    the door that was already there, and it must not move.
    """
    listed = board_mcp.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, no_database)

    names = {tool["name"] for tool in listed["result"]["tools"]}
    assert names == set(board_mcp.TOOL_NAMES)
    assert set(WRITE_TOOLS) <= names, "the Planner's profile still holds the writes"
    assert board_mcp.PROFILE_TOOLS["planner"] == board_mcp.TOOL_NAMES
    assert board_mcp.handle(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, no_database,
        "planner")["result"] == listed["result"]


@pytest.mark.parametrize("tool", WRITE_TOOLS)
def test_a_write_tool_is_an_unknown_tool_for_the_client(servers, tool):
    """The write tools do not exist for the client — not "are refused"."""
    server = servers()

    answer = server.post(a_write_call(tool))
    result = json.loads(answer["body"])["result"]

    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "unknown tool" in text
    assert tool in text
    assert server.calls == 0, "the refusal reached the database"


def test_a_write_tool_forced_past_the_profile_is_refused_by_the_database(
        servers, client_connection, monkeypatch, conn):
    """The other half of the lock: force the tool through, and the role refuses.

    The profile is moved aside (the transport would never do this) and the
    connection is the External Client's own, so ``create_task`` reaches the
    database — which answers with the privilege it does not hold. The refusal is
    asserted by the privilege, never by a sentence this repository wrote. The
    project the call names exists, so the call is refused by nothing before the
    privilege: a filing call says first when its project is unknown.
    """
    conn.execute("INSERT INTO projects (slug, owner, repo)"
                 " VALUES (%s, 'tommy', 'x-repo')", (INTENT["project"],))
    conn.commit()
    monkeypatch.setattr(board_http, "PROFILE", "planner")
    server = servers(conn_factory=client_connection)

    answer = server.post(a_write_call("create_task"))
    result = json.loads(answer["body"])["result"]

    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "permission denied for function tomsquad_create_parked_task" in text, text


def test_the_connection_factory_opens_the_clients_role_and_never_the_planners(
        monkeypatch):
    """The transport's own factory names one role, and it is the client's."""
    asked: list[str] = []
    monkeypatch.setattr(board_http.db, "connect", lambda role: asked.append(role))

    board_http.client_connection()

    assert asked == ["client"]


def test_the_connections_own_role_cannot_insert_a_task(client_connection, conn):
    """The INSERT the write tool would have performed, refused by the table.

    The tool's function is refused too (the case above), and this is the
    privilege underneath it: the role the transport opens has SELECT on the
    board and no INSERT on ``tasks``, so there is no path to a Task at all.
    """
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s)"
        " RETURNING id", ("forced-from-outside", "tommy", "forced-repo")
    ).fetchone()[0]
    conn.commit()

    connection = client_connection()
    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege) as refused:
            connection.execute(
                "INSERT INTO tasks (project_id, title, acceptance, created_by,"
                " state) VALUES (%s, 'filed from outside', 'acceptance',"
                " 'client', 'parked')", (project_id,))
        connection.rollback()
    finally:
        connection.close()

    assert refused.value.sqlstate == "42501"
    assert "permission denied for table tasks" in str(refused.value)


# ---------------------------------------------------------------------------
# The credential: one header, never a URL, and never an event
# ---------------------------------------------------------------------------


def test_the_credential_is_one_header_and_a_query_string_is_not_a_credential(servers):
    """No header, a wrong value and the right value in a URL are each 401.

    A credential in a URL is not a credential (the panel's own rule), and the
    refusal is an HTTP 401 with no body — a JSON-RPC error here is read by the
    pinned client as the era fallback and lets it continue.
    """
    server = servers()

    without = server.post(pinned.ERA_PROBE_BODY,
                          headers=pinned.ERA_PROBE_HEADERS, token=None)
    wrong = server.post(pinned.ERA_PROBE_BODY,
                        headers=pinned.ERA_PROBE_HEADERS, token="not-the-token")
    in_query = server.post(pinned.ERA_PROBE_BODY,
                           headers=pinned.ERA_PROBE_HEADERS, token=None,
                           path=f"{PATH}?{TOKEN_HEADER}={TOKEN}")
    right = server.post(pinned.ERA_PROBE_BODY, headers=pinned.ERA_PROBE_HEADERS)

    for answer in (without, wrong, in_query):
        assert answer["status"] == 401, answer
        assert answer["body"] == ""
        assert "jsonrpc" not in answer["body"]
    assert right["status"] == 200
    assert right["body"] == pinned.ERA_PROBE_ANSWER


def test_the_service_refuses_to_start_with_no_token_or_a_placeholder(monkeypatch,
                                                                     capsys):
    """An empty or placeholder credential counts as unset.

    The refusal names the variable, and ``main`` refuses before it opens a port
    or a connection.
    """
    monkeypatch.delenv("BOARD_MCP_TOKEN", raising=False)
    with pytest.raises(config.ConfigError) as missing:
        board_http.build(bind="127.0.0.1", port=0)
    assert "BOARD_MCP_TOKEN" in str(missing.value)

    monkeypatch.setenv("BOARD_MCP_TOKEN", "change-me")
    with pytest.raises(config.ConfigError) as placeholder:
        board_http.build(bind="127.0.0.1", port=0)
    assert "BOARD_MCP_TOKEN" in str(placeholder.value)

    assert board_http.main() == 2
    assert "BOARD_MCP_TOKEN" in capsys.readouterr().err
    assert board_http.TOKEN_ENV == "BOARD_MCP_TOKEN"


def test_an_event_written_for_a_request_carries_no_token(servers, monkeypatch):
    """A token that reaches the debug sink is a token that has escaped.

    Every event the transport writes during a served request and a refused one
    is asserted token-free, and the sink's own redaction is shown to remove one
    that were written.
    """
    monkeypatch.setenv("BOARD_MCP_TOKEN", TOKEN)
    seen: list[tuple] = []
    original = debuglog.emit

    def sink(component, kind, **fields):
        original(component, kind, **fields)
        seen.append((component, kind, fields))

    monkeypatch.setattr(debuglog, "emit", sink)
    server = servers()

    server.post(pinned.TOOLS_LIST_BODY)
    server.post(pinned.ERA_PROBE_BODY, headers=pinned.ERA_PROBE_HEADERS,
                token=None)
    server.post(pinned.TOOLS_LIST_BODY, token=None,
                path=f"{PATH}?{TOKEN_HEADER}={TOKEN}")

    assert [kind for component, kind, _ in seen if component == "board.http"], \
        "the transport wrote no event of its own"
    for component, kind, fields in seen:
        assert TOKEN not in json.dumps(debuglog._sanitize(fields)), \
            f"{component}/{kind} carries the credential: {fields}"

    redacted = debuglog._sanitize({"header": f"{TOKEN_HEADER}: {TOKEN}"})
    assert TOKEN not in redacted["header"], redacted


# ---------------------------------------------------------------------------
# Framing, bounded before it is read
# ---------------------------------------------------------------------------


def test_the_named_constants_are_named_and_positive():
    assert isinstance(board_http.MAX_BODY_BYTES, int)
    assert board_http.MAX_BODY_BYTES > 0
    assert isinstance(board_http.MAX_CONNECTIONS, int)
    assert board_http.MAX_CONNECTIONS > 0


@pytest.mark.parametrize("length", ["abc", "1.5", "", "1 2", "+7"])
def test_a_malformed_content_length_is_refused_without_a_read(servers, length):
    """The caller claims a length that is not one and sends no body."""
    server = servers()

    sock = server.raw(request("POST", PATH, length=length, token=TOKEN))
    try:
        status, _, _ = read_head(sock)
        assert 400 <= status < 500, status
        assert closed(sock), "the connection outlived a refusal that read no body"
    finally:
        sock.close()


def test_two_content_length_headers_are_refused_as_ambiguous(servers):
    """Two lengths and nothing to choose between them is not a body size."""
    server = servers()
    payload = (f"POST {PATH} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
               f"{TOKEN_HEADER}: {TOKEN}\r\n"
               "Content-Length: 2\r\nContent-Length: 3\r\n\r\n")

    sock = server.raw(payload.encode())
    try:
        status, _, _ = read_head(sock)
        assert 400 <= status < 500, status
        assert closed(sock)
    finally:
        sock.close()


def test_a_body_over_the_ceiling_is_refused_before_a_byte_is_read(servers):
    """A few bytes of a huge body are on the wire and the rest never arrives:
    the refusal comes from the header alone, not from waiting for a body."""
    server = servers()
    over = board_http.MAX_BODY_BYTES + 1

    sock = server.raw(request("POST", PATH, length=str(over), body=b"xx",
                              token=TOKEN))
    try:
        status, _, _ = read_head(sock, wait=2.0)
        assert status == 413, status
        assert closed(sock)
    finally:
        sock.close()


def test_a_legitimate_request_is_untouched(servers):
    """A bounded body is not a closed connection, and the answer is JSON."""
    server = servers()

    answer = server.post(pinned.TOOLS_LIST_BODY)

    assert answer["status"] == 200
    assert answer["headers"]["content-type"] == "application/json"
    assert "connection" not in answer["headers"]
    assert server.post(pinned.TOOLS_LIST_BODY)["status"] == 200


def test_the_endpoint_serves_a_bounded_number_of_connections(servers, monkeypatch):
    """One thread per connection, and a fixed number of them at once.

    Two callers claim a body and send nothing: both slots are held, and the
    third connection is refused rather than given a thread of its own. Closing
    the two releases the slots, and the endpoint serves again. The refusal is
    answered ``503`` and the connection is closed without reading it, so the
    shape is read here from a connection that sends nothing.
    """
    monkeypatch.setattr(board_http, "MAX_CONNECTIONS", 2)
    server = servers()

    held = [server.raw(request("POST", PATH, length="64", body=b"xx", token=TOKEN))
            for _ in range(2)]
    try:
        wait_until(lambda: server.httpd.active == 2, what="connection bound")
        # The shape of the refusal, read from a connection that sends nothing.
        # The server answers 503 and closes without reading, and closing a
        # socket that still holds unread data sends RST, which discards the
        # answer, so a client still writing when it is refused can see the reset
        # instead. That race is real, which is why the shape is pinned here, on
        # a connection that only reads.
        refused = server.raw(b"")
        try:
            answer = refused.recv(4096)
        finally:
            refused.close()
        assert answer.startswith(b"HTTP/1.1 503 Service Unavailable"), answer

        # A client that writes into the refusal is refused either way.
        try:
            busy = server.post(pinned.TOOLS_LIST_BODY)
        except (BrokenPipeError, ConnectionResetError) as exc:
            busy = {"refused": type(exc).__name__}
        assert busy.get("status") == 503 or busy.get("refused"), busy
    finally:
        for sock in held:
            sock.close()

    wait_until(lambda: server.httpd.active == 0, what="release of both slots")
    assert server.post(pinned.TOOLS_LIST_BODY)["status"] == 200


# ---------------------------------------------------------------------------
# Nothing is reachable that the deployment did not name
# ---------------------------------------------------------------------------


def test_the_default_bind_is_the_hosts_loopback_not_the_running_hosts_address(
        servers, monkeypatch):
    monkeypatch.delenv("BOARD_MCP_PUBLISH", raising=False)

    server = servers(bind=None)

    assert board_http.BIND == "127.0.0.1"
    assert board_http.deployment_address() == "127.0.0.1"
    assert server.httpd.server_address[0] == "127.0.0.1"


def test_the_bind_address_and_the_port_are_the_deployments_own_values(monkeypatch):
    monkeypatch.setenv("BOARD_MCP_PUBLISH", "0.0.0.0")
    monkeypatch.setenv("BOARD_MCP_PORT", "9001")
    assert board_http.deployment_address() == "0.0.0.0"
    assert board_http.deployment_port() == 9001

    monkeypatch.delenv("BOARD_MCP_PUBLISH", raising=False)
    monkeypatch.delenv("BOARD_MCP_PORT", raising=False)
    assert board_http.deployment_address() == board_http.BIND == "127.0.0.1"
    assert board_http.deployment_port() == board_http.PORT == 8091


def test_the_compose_service_publishes_only_what_the_deployment_names():
    """One service of the one Compose project, with no writable mount.

    The publish value is the deployment's, the default is the host's loopback,
    and there is no second knob: the address in ``ports`` is the address a human
    sets, and nothing here reaches the host until they set it.
    """
    service = yaml.safe_load(
        (REPO / "docker-compose.yml").read_text(encoding="utf-8"))["services"]["board-mcp"]

    assert service["image"] == "tomsquad-app:latest"
    assert service["command"] == ["python3", "-m", "agentctl.board_http"]
    assert service["ports"] == \
        ["${BOARD_MCP_PUBLISH:-127.0.0.1}:${BOARD_MCP_PORT:-8091}:8091"]
    assert "profiles" not in service, "`up -d` starts the board server"
    # It reads the deployment's project files and Endpoint Settings to refuse a
    # Task at filing that its Workers' endpoints cannot build — and writes
    # neither: every mount is read-only, and those two are all it has.
    volumes = service.get("volumes") or []
    assert all(volume.endswith(":ro") for volume in volumes), \
        "the board server holds no writable mount"
    assert sorted(volume.split(":")[1] for volume in volumes) == [
        "/srv/config/projects", "/srv/profiles/endpoints"]
    assert "docker.sock" not in yaml.safe_dump(service)
    assert not service.get("env_file"), "the board server holds no provider key"
    assert service["depends_on"]["postgres"] == {"condition": "service_healthy"}
    env = service["environment"]
    assert env["POSTGRES_HOST"] == "postgres"
    for name in ("POSTGRES_DB", "CLIENT_DB_PASSWORD", "BOARD_MCP_TOKEN"):
        assert env[name].startswith("${" + name + ":?"), f"{name} must be required"
    assert env["BOARD_MCP_PORT"] == "${BOARD_MCP_PORT:-8091}"
    # Inside the container it listens on all interfaces, as the panel does: a
    # container's loopback is unreachable from the host. The
    # address the host publishes is the deployment's BOARD_MCP_PUBLISH.
    assert env["BOARD_MCP_PUBLISH"] == "0.0.0.0"
    assert service["ports"][0].startswith("${BOARD_MCP_PUBLISH:-127.0.0.1}:")


def test_the_env_example_ships_the_knobs_with_an_empty_token():
    values = {}
    for line in (REPO / ".env.example").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value

    assert values["BOARD_MCP_PUBLISH"] == "127.0.0.1"
    assert values["BOARD_MCP_PORT"] == "8091"
    assert values["BOARD_MCP_TOKEN"] == ""


# ---------------------------------------------------------------------------
# The transport is the standard library, and the board's own handler
# ---------------------------------------------------------------------------


def test_the_transport_is_the_standard_library_and_the_boards_own_handler():
    """No dependency, no framework, no ASGI server (the measured answer)."""
    tree = ast.parse((REPO / "agentctl" / "board_http.py").read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            # A relative import is this repository's own package.
            imported.add("agentctl" if node.level else (node.module or ""))
    assert imported <= ALLOWED_IMPORTS, sorted(imported - ALLOWED_IMPORTS)
    assert "http.server" in imported
    assert "agentctl" in imported, "the board's own handle is the dispatcher"
