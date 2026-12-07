"""tests/test_architecture.py — ``agentctl/architecture.py``.

One requirement: **DSL text is pre-screened before it reaches the
service** — text over the size cap and any ``!script``, ``!plugin``,
``!include``, ``!docs``, ``!adrs`` or ``extends`` is refused by name. The
pre-screen is the only lock this repository holds: the pinned facts show
that the pinned image has every dangerous feature switched off, and that
``!script`` does not execute — but the refusal has to happen here, before any
byte leaves the process.

Everything else in the module is proved against a **fake service** on
``127.0.0.1`` (``http.server`` in a thread), so the fast tier needs no Docker:
the recorded JSON-RPC 2.0 shape (stateless Streamable HTTP on
``POST /mcp``, no ``initialize``, DSL as **text**), the mapping of a timeout,
a refused connection and a JSON-RPC error to the three named exceptions, the
normalisation of a parsed workspace into a small flat graph, and the two pure
functions over it. One test — marked ``docker`` — parses a two-container
workspace through the **real** service, running the client from
the working tree.
"""

from __future__ import annotations

import http.server
import json
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from _support import requires_docker, start_server
from agentctl import architecture, config, debuglog

REPO = Path(__file__).resolve().parent.parent


# --- the fake service -----------------------------------------------------------


@dataclass
class Reply:
    """One fake answer: a JSON-RPC body, an HTTP status and an optional delay."""

    body: dict
    status: int = 200
    delay: float = 0.0


def tool_reply(text, *, is_error=False) -> Reply:
    """A successful ``tools/call`` answer, in its recorded envelope."""
    return Reply({"jsonrpc": "2.0", "id": 1,
                  "result": {"content": [{"type": "text", "text": text}],
                             "isError": is_error}})


def error_reply(code, message) -> Reply:
    """A JSON-RPC error object, which the client maps to ``ArchitectureInvalid``."""
    return Reply({"jsonrpc": "2.0", "id": 1, "error": {"code": code, "message": message}})


class _Handler(http.server.BaseHTTPRequestHandler):
    """One ``POST /mcp``: record it, then answer whatever the plan says."""

    protocol_version = "HTTP/1.1"

    def do_POST(self):  # noqa: N802 — http.server's own spelling
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        record = {
            "path": self.path,
            "headers": {name.lower(): value for name, value in self.headers.items()},
            "body": json.loads(raw.decode("utf-8")),
        }
        self.server.requests.append(record)
        reply = self.server.plan(record)
        if reply.delay:
            time.sleep(reply.delay)
        body = json.dumps(reply.body).encode("utf-8")
        try:
            self.send_response(reply.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the client timed out and hung up; that is the test

    def log_message(self, *args):
        pass


@pytest.fixture
def fake():
    """A factory for fake services; every one is shut down at the end."""
    servers = []

    def make(plan) -> http.server.ThreadingHTTPServer:
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        httpd.requests = []
        httpd.plan = plan
        start_server(httpd)
        servers.append(httpd)
        return httpd

    yield make
    for httpd in servers:
        httpd.shutdown()
        httpd.server_close()


def base_url(httpd) -> str:
    return f"http://127.0.0.1:{httpd.server_address[1]}/mcp"


def always(reply: Reply):
    return lambda record: reply


def client_for(httpd, timeout=architecture.TIMEOUT) -> architecture.Client:
    return architecture.Client(base_url=base_url(httpd), timeout=timeout)


@dataclass
class Emitted:
    """Everything the module emitted through the debug API."""

    events: list
    blobs: list

    def kinds(self) -> list:
        return [event["kind"] for event in self.events]

    def blob_text(self) -> str:
        return "\n".join(blob["content"] for blob in self.blobs)


@pytest.fixture
def emitted(monkeypatch) -> Emitted:
    """Capture ``emit`` and ``emit_blob``; nothing is written anywhere."""
    events: list = []
    blobs: list = []

    def emit(component, kind, **fields):
        events.append({"component": component, "kind": kind, "fields": fields})

    def emit_blob(component, kind, name, content, **fields):
        blobs.append({"component": component, "kind": kind, "name": name,
                      "content": content, "fields": fields})

    monkeypatch.setattr(debuglog, "emit", emit)
    monkeypatch.setattr(debuglog, "emit_blob", emit_blob)
    return Emitted(events, blobs)


# --- the pinned DSL -------------------------------------------------------------

#: A small two-container workspace, the shape the facts probe parsed.
DSL = (
    'workspace "W" {\n'
    '  model {\n'
    '    user = person "User" "A user"\n'
    '    sys = softwareSystem "Sys" "A system" {\n'
    '      web = container "Web" "The web app" "Python"\n'
    '      db = container "DB" "The store" "PostgreSQL"\n'
    '      web -> db "Reads and writes" "SQL"\n'
    '      properties {\n'
    '        "tomsquad.paths" "src/**, lib/*.py"\n'
    '      }\n'
    '    }\n'
    '    user -> sys "Uses" "HTTPS"\n'
    '  }\n'
    '}\n'
)

#: A workspace whose elements carry components, to prove the flattening.
NESTED_DSL = (
    'workspace "W" {\n'
    '  model {\n'
    '    sys = softwareSystem "Sys" "A system" {\n'
    '      web = container "Web" "The web app" "Python" {\n'
    '        comp = component "Comp" "A component" "Python" {\n'
    '          properties {\n'
    '            "tomsquad.paths" "src/*.py, web/**"\n'
    '          }\n'
    '        }\n'
    '      }\n'
    '    }\n'
    '  }\n'
    '}\n'
)


def parse_document() -> dict:
    """One parsed workspace, in the shape the pinned ``parse`` tool returns.

    Copied from the facts file's own assertions: people and software systems at the top
    of ``model``, containers under a system, components under a container, a
    relationship list on the element that owns it, and `tomsquad.paths` in
    ``properties``.
    """
    return {
        "id": 1,
        "name": "W",
        "model": {
            "people": [{
                "id": 1, "name": "User", "description": "A user",
                "properties": {},
                "relationships": [{
                    "id": 5, "description": "Uses", "technology": "HTTPS",
                    "sourceId": 1, "destinationId": 2,
                }],
            }],
            "softwareSystems": [{
                "id": 2, "name": "Sys", "description": "A system",
                "properties": {"tomsquad.paths": "src/**, lib/*.py"},
                "relationships": [],
                "containers": [{
                    "id": 3, "name": "Web", "technology": "Python",
                    "description": "The web app", "properties": {},
                    "relationships": [{
                        "id": 6, "description": "Reads and writes", "technology": "SQL",
                        "sourceId": 3, "destinationId": 4,
                    }],
                    "components": [{
                        "id": 4, "name": "Comp", "technology": "Python",
                        "description": "A component",
                        "properties": {"tomsquad.paths": "src/*.py, web/**"},
                        "relationships": [],
                    }],
                }],
            }],
        },
    }


def parsed_reply() -> Reply:
    return tool_reply(json.dumps(parse_document()))


def parsed_client(fake, document=None) -> architecture.Client:
    body = json.dumps(parse_document() if document is None else document)
    return client_for(fake(always(tool_reply(body))))


# --- the contract ---------------------------------------------------------------


def test_the_module_pins_the_contracts_constants():
    """The Architecture contract fixes these names and values in this module."""
    assert architecture.COMPONENT == "architecture"
    assert architecture.DSL_LIMIT == 262144
    assert architecture.MAX_DEPTH == 3
    assert architecture.TIMEOUT == 20
    assert architecture.ANSWER_LIMIT == 16384
    assert architecture.EXCERPT_LIMIT == 6144
    assert architecture.REFUSED_DIRECTIVES == (
        "!script", "!plugin", "!include", "!docs", "!adrs", "extends")


def test_the_component_is_registered():
    """A component is declared and registered, never inferred."""
    assert debuglog.COMPONENTS["architecture"]


def test_the_base_url_is_structured_url_and_defaults_to_the_service(monkeypatch):
    """The one address the service is reached at."""
    monkeypatch.delenv("STRUCTURIZR_URL", raising=False)
    assert config.architecture_url() == "http://structurizr:8080/mcp"
    monkeypatch.setenv("STRUCTURIZR_URL", "http://structurizr:8080/other")
    assert config.architecture_url() == "http://structurizr:8080/other"
    assert architecture.Client().base_url == "http://structurizr:8080/other"


# --- the pre-screen -------------------------------------------------------------


def test_prescreen_returns_a_clean_workspace_unchanged():
    assert architecture.prescreen(DSL) == DSL
    assert architecture.prescreen(NESTED_DSL) == NESTED_DSL


def test_prescreen_refuses_text_over_the_size_limit():
    """The cap is this system's, not the server's."""
    padding = "// " + "x" * (architecture.DSL_LIMIT + 1)
    with pytest.raises(architecture.ArchitectureRefused) as raised:
        architecture.prescreen(padding)
    message = str(raised.value)
    assert "DSL_LIMIT" in message
    assert str(architecture.DSL_LIMIT) in message

    exact = "// " + "x" * (architecture.DSL_LIMIT - 3)
    assert len(exact.encode()) == architecture.DSL_LIMIT
    assert architecture.prescreen(exact) == exact


@pytest.mark.parametrize("directive", architecture.REFUSED_DIRECTIVES)
def test_prescreen_refuses_every_directive_by_name(directive):
    """Case-insensitively, at the start of a line after whitespace."""
    for line in (f"{directive} something", f"\t{directive.upper()} something",
                 f"   {directive} something"):
        text = f'workspace "W" {{\n{line}\n}}\n'
        with pytest.raises(architecture.ArchitectureRefused) as raised:
            architecture.prescreen(text)
        assert directive in str(raised.value)


@pytest.mark.parametrize("directive", architecture.REFUSED_DIRECTIVES)
def test_prescreen_does_not_match_a_directive_inside_a_string(directive):
    """A description that names a directive is text, not a directive."""
    text = ('workspace "W" {\n  model {\n'
            f'    a = person "A" "please {directive} nothing"\n'
            '  }\n}\n')
    assert architecture.prescreen(text) == text


def test_prescreen_refuses_a_workspace_that_extends_a_file():
    """`workspace extends ./base.dsl` is the pinned shape."""
    for text in ('workspace extends ./base.dsl\n', "workspace EXTENDS ./base.dsl\n",
                 'workspace "W" extends ./base.dsl {\n}\n'):
        with pytest.raises(architecture.ArchitectureRefused) as raised:
            architecture.prescreen(text)
        assert "extends" in str(raised.value)


def test_prescreen_refuses_before_any_byte_leaves_the_process(fake):
    """The pre-screen runs first: a refused DSL reaches no service at all."""
    httpd = fake(always(parsed_reply()))
    with pytest.raises(architecture.ArchitectureRefused):
        architecture.parse("!script groovy {\n}\n", client_for(httpd))
    assert httpd.requests == []


def test_a_refusal_emits_and_puts_the_whole_dsl_in_a_blob(emitted):
    with pytest.raises(architecture.ArchitectureRefused):
        architecture.prescreen("!include ./other.dsl\n")
    assert emitted.kinds() == ["architecture.refused"]
    assert "!include" in emitted.events[0]["fields"]["message"]
    assert "!include ./other.dsl" in emitted.blob_text()
    assert emitted.blobs[0]["kind"] == "architecture.dsl"


def test_an_emit_failure_never_changes_the_outcome(monkeypatch):
    """Instrumentation never alters what a caller sees."""
    def explode(*args, **kwargs):
        raise RuntimeError("the sink is broken")

    monkeypatch.setattr(debuglog, "emit", explode)
    monkeypatch.setattr(debuglog, "emit_blob", explode)
    with pytest.raises(architecture.ArchitectureRefused):
        architecture.prescreen("!plugin \"x\"\n")
    assert architecture.prescreen(DSL) == DSL


# --- the client -----------------------------------------------------------------


def test_the_client_speaks_json_rpc_2_0_to_the_service(fake):
    """Stateless Streamable HTTP, `POST /mcp`, the DSL as text."""
    httpd = fake(always(tool_reply("OK")))
    client = client_for(httpd)
    result = client.call("validate", {"dsl": DSL})
    assert result == {"content": [{"type": "text", "text": "OK"}], "isError": False}
    assert len(httpd.requests) == 1
    request = httpd.requests[0]
    assert request["path"] == "/mcp"
    assert request["headers"]["content-type"] == "application/json"
    assert "application/json" in request["headers"]["accept"]
    assert request["body"]["jsonrpc"] == "2.0"
    assert request["body"]["id"] is not None
    assert request["body"]["method"] == "tools/call"
    assert request["body"]["params"]["name"] == "validate"
    assert request["body"]["params"]["arguments"] == {"dsl": DSL}


def test_the_client_sends_no_initialize(fake):
    """The server is stateless and `initialize` is not required."""
    httpd = fake(always(tool_reply("OK")))
    client_for(httpd).call("validate", {"dsl": DSL})
    methods = [request["body"]["method"] for request in httpd.requests]
    assert methods == ["tools/call"]


def test_a_timeout_is_unavailable_timeout(fake):
    httpd = fake(always(Reply(tool_reply("OK").body, delay=2.0)))
    with pytest.raises(architecture.ArchitectureUnavailable) as raised:
        client_for(httpd, timeout=0.25).call("parse", {"dsl": DSL})
    assert raised.value.reason == "timeout"


def test_a_refused_connection_is_unavailable_unreachable():
    with socket.socket() as probe:  # a port nobody is listening on
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    client = architecture.Client(base_url=f"http://127.0.0.1:{port}/mcp", timeout=2)
    with pytest.raises(architecture.ArchitectureUnavailable) as raised:
        client.call("parse", {"dsl": DSL})
    assert raised.value.reason == "unreachable"


def test_a_json_rpc_error_is_invalid(fake):
    httpd = fake(always(error_reply(-32602, "Invalid params")))
    with pytest.raises(architecture.ArchitectureInvalid) as raised:
        client_for(httpd).call("parse", {"dsl": DSL})
    assert str(raised.value) == "Invalid params"


# --- parse and normalise --------------------------------------------------------


def test_parse_flattens_the_workspace_into_a_graph(fake):
    """Systems and containers are flattened, `parent` set, paths split."""
    graph = architecture.parse(NESTED_DSL, parsed_client(fake))
    by_name = {element.name: element for element in graph.elements}
    assert set(by_name) == {"User", "Sys", "Web", "Comp"}
    assert by_name["User"].kind == "person"
    assert by_name["User"].parent is None
    assert by_name["Sys"].kind == "softwareSystem"
    assert by_name["Sys"].paths == ("src/**", "lib/*.py")
    assert by_name["Web"].kind == "container"
    assert by_name["Web"].parent == 2
    assert by_name["Web"].technology == "Python"
    assert by_name["Comp"].kind == "component"
    assert by_name["Comp"].parent == 3
    assert by_name["Comp"].paths == ("src/*.py", "web/**")
    assert by_name["User"].paths == ()


def test_parse_reads_the_relationships_the_parser_returns(fake):
    graph = architecture.parse(NESTED_DSL, parsed_client(fake))
    pairs = [(r.source, r.destination, r.description, r.technology)
             for r in graph.relationships]
    assert pairs == [
        (1, 2, "Uses", "HTTPS"),
        (3, 4, "Reads and writes", "SQL"),
    ]


def test_parse_refuses_before_it_calls_the_service(fake):
    httpd = fake(always(parsed_reply()))
    with pytest.raises(architecture.ArchitectureRefused):
        architecture.parse("!docs ./docs\n", client_for(httpd))
    assert httpd.requests == []


def test_an_invalid_parse_carries_the_parser_message(fake, emitted):
    """`parse` answers the parser's own message on invalid DSL."""
    message = "Expected: person <name> [description] [tags] at line 3: a = person"
    httpd = fake(always(tool_reply(message)))
    with pytest.raises(architecture.ArchitectureInvalid) as raised:
        architecture.parse("workspace \"W\" {\n  model {\n    a = person\n", client_for(httpd))
    assert str(raised.value) == message
    assert "architecture.invalid" in emitted.kinds()
    assert message in emitted.events[0]["fields"]["message"]


def test_a_timeout_during_parse_is_emitted_as_unavailable(fake, emitted):
    httpd = fake(always(Reply(tool_reply("OK").body, delay=2.0)))
    with pytest.raises(architecture.ArchitectureUnavailable) as raised:
        architecture.parse(DSL, client_for(httpd, timeout=0.25))
    assert raised.value.reason == "timeout"
    assert "architecture.unavailable" in emitted.kinds()


def test_the_full_dsl_goes_to_a_blob_and_never_inline(fake, emitted):
    """Full text belongs in a blob; the event names no DSL."""
    marker = "MARKER-THAT-MUST-NOT-BE-INLINE"
    text = DSL.replace("A system", marker)
    httpd = fake(always(tool_reply("Expected: something at line 1: x")))
    with pytest.raises(architecture.ArchitectureInvalid):
        architecture.parse(text, client_for(httpd))
    assert marker in emitted.blob_text()
    for event in emitted.events:
        assert marker not in json.dumps(event["fields"])


# --- the pure functions ---------------------------------------------------------


def graph_for_testing() -> architecture.Graph:
    elements = (
        architecture.Element(id=1, kind="person", name="User", technology="",
                             description="", parent=None, paths=()),
        architecture.Element(id=2, kind="softwareSystem", name="Sys", technology="",
                             description="", parent=None,
                             paths=("src/**", "lib/*.py")),
        architecture.Element(id=3, kind="container", name="Web", technology="Python",
                             description="", parent=2, paths=("src/*.py",)),
        architecture.Element(id=4, kind="container", name="DB", technology="PostgreSQL",
                             description="", parent=2, paths=("db/**",)),
        architecture.Element(id=5, kind="component", name="Far", technology="",
                             description="", parent=3, paths=()),
    )
    relationships = (
        architecture.Relationship(source=1, destination=2, description="Uses",
                                  technology="HTTPS"),
        architecture.Relationship(source=2, destination=3, description="Runs in",
                                  technology=""),
        architecture.Relationship(source=3, destination=4, description="Writes",
                                  technology="SQL"),
        architecture.Relationship(source=4, destination=5, description="Feeds",
                                  technology=""),
    )
    return architecture.Graph(elements, relationships)


def test_covering_matches_element_paths_with_the_gates_rule():
    graph = graph_for_testing()
    assert [element.name for element in architecture.covering(graph, "src/app.py")] == \
        ["Sys", "Web"]
    assert [element.name for element in architecture.covering(graph, "db/schema.sql")] == \
        ["DB"]
    assert architecture.covering(graph, "docs/readme.md") == []


def test_neighbourhood_reaches_both_directions_within_depth():
    graph = graph_for_testing()
    elements, relationships = architecture.neighbourhood(graph, [3], depth=1)
    assert [element.name for element in elements] == ["Sys", "Web", "DB"]
    assert [(r.source, r.destination) for r in relationships] == [(2, 3), (3, 4)]
    elements, relationships = architecture.neighbourhood(graph, [3], depth=2)
    assert [element.name for element in elements] == ["User", "Sys", "Web", "DB", "Far"]
    assert [(r.source, r.destination) for r in relationships] == \
        [(1, 2), (2, 3), (3, 4), (4, 5)]


def test_neighbourhood_accepts_a_single_id_and_string_ids():
    graph = graph_for_testing()
    assert [e.name for e in architecture.neighbourhood(graph, 1, depth=0)[0]] == ["User"]
    assert [e.name for e in architecture.neighbourhood(graph, ["2"], depth=0)[0]] == ["Sys"]
    assert architecture.neighbourhood(graph, [999], depth=1) == ([], [])


def test_neighbourhood_is_capped_at_max_depth_and_zero_is_allowed():
    assert architecture.MAX_DEPTH == 3
    graph = graph_for_testing()
    assert architecture.neighbourhood(graph, [1], depth=99) == \
        architecture.neighbourhood(graph, [1], depth=architecture.MAX_DEPTH)
    elements, relationships = architecture.neighbourhood(graph, [1], depth=0)
    assert [element.name for element in elements] == ["User"]
    assert relationships == []


def test_the_graph_round_trips_through_json():
    graph = graph_for_testing()
    restored = architecture.Graph.from_json(graph.to_json())
    assert restored == graph
    assert architecture.Graph.from_json(json.dumps(graph.to_json())) == graph
    assert isinstance(graph.to_json()["elements"][0]["paths"], list)


# --- the real service (Docker tier) ---------------------------------------------


#: The client, run from the working tree inside a probe container on the
#: throwaway network, against the real service. It polls until the JVM is up
#: (a 7.4 s start was measured), then prints the graph it parsed.
PROBE = r"""
import json, os, time
from agentctl import architecture

DSL = '''workspace "Demo" {
  model {
    user = person "User" "A user of the system"
    sys = softwareSystem "Demo System" "The system" {
      web = container "Web" "The web app" "Python"
      db = container "Database" "The store" "PostgreSQL"
      web -> db "Reads and writes" "SQL"
      properties {
        "tomsquad.paths" "app/**, lib/*.py"
      }
    }
    user -> sys "Uses" "HTTPS"
  }
}
'''

client = architecture.Client(
    base_url="http://" + os.environ["ARCH_HOST"] + ":8080/mcp", timeout=60)
deadline = time.monotonic() + 120
while True:
    try:
        graph = architecture.parse(DSL, client)
        break
    except architecture.ArchitectureUnavailable:
        if time.monotonic() > deadline:
            raise SystemExit("the structurizr service never answered")
        time.sleep(0.25)
print(json.dumps(graph.to_json()))
"""


def _docker(args, timeout=180, check=True):
    return subprocess.run(["docker", *args], capture_output=True, text=True,
                          timeout=timeout, check=check)


@requires_docker
def test_the_real_service_parses_a_two_container_workspace_through_the_client():
    """The real service, reached by this module's own client.

    The service is started from ``docker-compose.yml``'s own spec (the service test's
    helpers translate it), on a throwaway ``--internal`` network. The probe
    runs the **working tree's** module — copied into a created container,
    because the application image's baked copy goes stale the moment the host
    tree changes — and shares that network with the service.
    """
    import secrets

    from test_architecture_service import (IMAGE, PROBE_IMAGE, _ensure_image,
                                           _run_flags, service)

    spec = service()
    _ensure_image()
    prefix = f"tsq-c109-{secrets.token_hex(3)}"
    network, name, runner = f"{prefix}-net", f"{prefix}-structurizr", f"{prefix}-probe"
    _docker(["network", "create", "--internal", network])
    try:
        _docker(["run", "-d", "--name", name, "--network", network,
                 *_run_flags(spec), spec["image"], *spec["command"]])
        _docker(["create", "--name", runner, "--network", network,
                 "-e", f"ARCH_HOST={name}", PROBE_IMAGE, "python3", "-c", PROBE])
        _docker(["cp", f"{REPO / 'agentctl'}/.", f"{runner}:/srv/agentctl"])
        started = _docker(["start", "-a", runner], check=False)
        assert started.stdout.strip().startswith("{"), (
            f"the probe left no graph (exit {started.returncode}): "
            f"{started.stdout}{started.stderr}")
        document = json.loads(started.stdout)
    finally:
        _docker(["rm", "-f", runner, name], check=False)
        _docker(["network", "rm", network], check=False)

    elements = {element["name"]: element for element in document["elements"]}
    assert set(elements) == {"User", "Demo System", "Web", "Database"}
    system = elements["Demo System"]
    assert system["kind"] == "softwareSystem"
    assert system["paths"] == ["app/**", "lib/*.py"]
    for container in ("Web", "Database"):
        assert elements[container]["kind"] == "container"
        assert elements[container]["parent"] == system["id"]
    relationships = {(r["source"], r["destination"]): r for r in document["relationships"]}
    web, database = elements["Web"]["id"], elements["Database"]["id"]
    assert relationships[(web, database)]["description"] == "Reads and writes"
    assert relationships[(web, database)]["technology"] == "SQL"
