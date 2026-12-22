"""tests/test_architecture_facts.py — the verification spike.

This module is **the authority on the pinned Structurizr MCP image**.
Later work reads this docstring instead of re-deriving a fact;
whoever finds the image behaving differently stops and reports it.

Nothing here is a gate and nothing here decides anything: the facts below are
pinned so what builds on them (the service, the client and
pre-screen, the board tool, the second MCP server the deleted harness needed, the
panel's Mermaid text) cannot be built on a guess.

THE PIN
    `structurizr/mcp` publishes only the mutable `latest` tag; the pin is the
    digest, recorded here and written into `docker-compose.yml`:

        structurizr/mcp@sha256:fc4ef98b7da925d62b08c71a90eb995a527fae30e2c04b39e3041f253c135539

    `docker inspect .RepoDigests` on the pulled image returns exactly that
    digest, and `.Id` equals it. Banner version **v2026.04.20**; the image is
    Eclipse Temurin **21.0.10+7** JRE on Alpine 3.23 (Docker Hardened Image),
    121,736,935 bytes. Image config, verbatim: `User: nonroot`,
    `ExposedPorts: {8080/tcp}`, `Env: [JAVA_HOME=…, JAVA_VERSION=…, PATH=…,
    PORT=8080]`, `WorkingDir: /usr/local/structurizr`, `Entrypoint: java
    -Dserver.port=${PORT} -jar /usr/local/structurizr-mcp.war`. The runtime
    image has **no shell** (`sh`, `curl` and `wget` are absent).

HOW IT RUNS (the flags and limits the service copies)
    It starts under the hardened run the service uses, on a throwaway
    `--internal` network, with `--read-only`, `--tmpfs /tmp`, `--cap-drop ALL`,
    `--security-opt no-new-privileges`, `--user nonroot`, `--pids-limit 256`,
    `--memory 1g`, `--cpus 1`, and the flags `-dsl -mermaid -plantuml`.
    It needs **no writable path beyond /tmp**. No port is published and no host
    path is mounted. Measured on this host: **startup 7.43 s** from container
    start (2026-10-07T15:55:34.157290329Z) to the first successful `initialize`
    on `/mcp` (2026-10-07T15:55:41.588205Z); **idle memory 139.6 MiB / 29
    PIDs**; parsing a 201-element / 200-relationship workspace (18.6 KiB DSL)
    returned an 82,350-byte document in 0.15–0.80 s and left memory at
    137.8 MiB. A 307,689-byte (300 KiB) DSL is accepted by the service with no
    server-side cap — `DSL_LIMIT = 262144` is this system's own pre-screen,
    not the server's limit.

TRANSPORT AND ENDPOINT
    **Stateless Streamable HTTP**, JSON-RPC 2.0, `POST /mcp`. The response
    carries **no `Mcp-Session-Id`** (or any other session header), and
    `initialize` is **not required first**: `tools/call` answers directly. The
    port is the **`PORT` environment variable** (image default 8080), which the
    entrypoint interpolates into `-Dserver.port`.
    `GET /` answers **302** with `Location: https://docs.structurizr.com/ai/mcp`.
    `POST /mcp/`, `/sse`, `/message`, `/health` and `/tools` answer **404**.

TOOLS AND THEIR INPUT (verbatim from `tools/list`)
    With `-dsl -mermaid -plantuml` exactly these six tools are listed, in this
    order: `inspect`, `parse`, `validate`, `export-mermaid`,
    `export-c4plantuml`, `export-plantuml`. **No `-server-*` tool appears.**
    Every tool takes the DSL as **text**, never a filename: `inspect`, `parse`
    and `validate` have `inputSchema.properties = {dsl: string}` with
    `required: ["dsl"]`; the three export tools add `viewKey: string` and
    require both. `validate` returns the text `OK` or one parser/validation
    message; `parse` returns the whole workspace as a JSON document (as text);
    `inspect` returns a JSON array of advisory strings prefixed `ERROR: `; each
    export tool returns a JSON envelope `{definition, fileExtension, frames,
    key, legend, view}` whose `definition` is the rendered diagram source.
    Flag gating, measured: `-dsl` alone yields the three DSL tools; **no flags**
    at all warns `No tools were configured - configuring DSL tools` and yields
    the same three; `-mermaid` and `-plantuml` add the three export tools.
    A workspace that names no view key gets an automatically generated one
    (`SystemContext-001`, `generatedKey: true`).

WHAT A VALID, AN INVALID AND A 300 KiB DSL RETURN
    Valid DSL -> `validate` answers `OK`. Invalid DSL -> the parser's own
    message, e.g. `Expected: person <name> [description] [tags] at line 3: a =
    person` (in `content[0].text`; `isError` is `false` for `validate`/`parse`,
    `true` for the export tools and `inspect`). 300 KiB of valid DSL -> `OK`,
    and `parse` renders the full document (411,369 bytes for the probe's
    workspace).

EVERY REFUSED DIRECTIVE, VERBATIM (the pre-screen covers all of them)
    - `!script groovy { … }` -> `!script is not permitted (feature
      structurizr.feature.dsl.scripts is not enabled) at line 1: !script groovy {`
      **IT DOES NOT EXECUTE** — the probe's Groovy `println` never reached the
      server's log.
    - `!script javascript { … }` -> the same `scripts is not enabled` refusal.
    - `!plugin "…"` -> `!plugin is not permitted (feature
      structurizr.feature.dsl.plugins is not enabled) at line 1: !plugin "some-plugin"`.
    - `!include ./other.dsl` (inside the workspace) -> `!include <file> is not
      permitted (feature structurizr.feature.dsl.filesystem is not enabled)`.
    - `!include https://…` (top level) -> `Cannot invoke
      "com.structurizr.dsl.DslContext.getFeatures()" because "context" is null`.
    - `!docs ./docs` -> `!docs is not permitted (feature
      structurizr.feature.dsl.documentation is not enabled)`.
    - `!adrs ./adr` -> `!adrs is not permitted (feature
      structurizr.feature.dsl.decisions is not enabled)`.
    - `workspace extends ./base.dsl` -> `Extending a file-based workspace is not
      permitted (feature structurizr.feature.dsl.filesystem is not enabled)`.
    - `workspace extends http://<host>/base.dsl` -> `Access to
      http://<host>/base.dsl is not permitted`.
    - `theme <url>`, `theme <name>`, `!const`, `!var`, `!identifiers` and
      `!impliedRelationships` are accepted (`OK`) and **perform no I/O**: a
      listener container on the same network received no request, proven by a
      positive control (the listener logs one control request and no other).
      `theme ./theme.json` -> `File-based themes are not permitted (feature
      structurizr.feature.dsl.filesystem is not enabled)`.
    - `!constant` is removed: `!constant was previously deprecated, and has now
      been removed - please use !const or !var instead`.
    - `!element`, `!theme` at top level and any unknown `!bogus` -> `Unexpected
      tokens (expected: workspace)`.
    **No directive outside `REFUSED_DIRECTIVES` reads or executes.** That is why
    the image is usable: the filesystem (`!include`, `extends`, file themes),
    scripts, plugins, documentation and decisions features are all switched off
    in this image, and a URL is never fetched.

THE DELETED HARNESS'S MCP TRANSPORTS
    The harness this deployment ran before TPH was pinned at `0.1.7-alpha.1` and
    **does speak HTTP**. Its bundled MCP client — the package now named only in
    `THIRD_PARTY_NOTICES.md`, because it is deleted
    and nothing may load it again — declares `StreamableHttpConfig` with exactly
    `transport: 'streamable-http'`,
    `serverName`, `url` and `headers`
    (`lib/types/index.d.ts:53-74`, keys at :55, :61, :63 and :65), and its
    README documents the working example under `### Minimal configuration`
    (`README.md:45-53`), the field table (`README.md:57` `stdio or
    streamable-http`, `README.md:60` `url / headers`), and `src/transport.ts`
    ("Stdio spawns a child process …; Streamable HTTP connects to a URL").
    Its `apply` awaits the initial connection. That is a fact about the config
    *schema*, and it is not the whole answer: **it was measured that this pin
    cannot connect to the pinned image over HTTP.** The bundled client hardcodes
    `versionNegotiation: { mode: "auto" }` (`lib/index.js:601`) and its
    `StreamableHttpConfig` has no key for it; the SDK
    (`@modelcontextprotocol/client@2.0.0`) probes `server/discover` first
    (`dist/index.mjs:2690-2750`); the image answers that probe with HTTP 500
    ("Missing handler for request type: server/discover"); and
    `classifyHttpError` maps any probe status `>= 500` to a hard
    `EraNegotiationFailed` with **no** legacy fallback (`dist/index.mjs:2384-2390`).
    A full boot of the harness with the HTTP row lists no `mcp__structurizr__*` tool at all.
    **The measured route was therefore a stdio relay: the row was written as
    `transport: stdio`, `command: python3`, `args: [-m, <relay module>]`,
    `env` naming only `STRUCTURIZR_URL`.** For a stdio child the SDK maps an
    unrecognized JSON-RPC error to `legacy` (`dist/index.mjs:2344-2367`), so the
    relay's ordinary JSON-RPC error for the probe makes the same `mode: "auto"`
    client fall back to `initialize` and connect.

TPH'S OWN CLIENT
    A different question: not whether the deleted harness's **bundled** MCP client
    can reach this image over HTTP (it cannot — the section above), but whether
    **TPH's own client**, written in this repository with nothing but the
    standard library, can. **It can.**
    `agentctl.structurizr_client.StructurizrClient` completes the ordinary MCP
    handshake against the pinned image on a throwaway network: `initialize`
    with `protocolVersion "2025-06-18"` (`CURRENT_PROTOCOL_VERSION`, the same
    value this module's own probe above sends) answers on the **first**
    attempt, echoing that version straight back, so `OLDER_PROTOCOL_VERSION`
    ("2024-11-05") is never tried; `tools/list` then answers the same six
    tools this module pins above, and `tools/call` on `validate` answers `OK`
    for a two-element workspace. TPH may therefore call the service directly
    once it is wired in (the relay is deleted with the harness);
    the harness's **bundled** client, not Python, is what could not complete
    this handshake. Evidence:
    `test_structurizr_client_completes_the_handshake_from_python` below.
"""

from __future__ import annotations

import json
import secrets
import subprocess
from pathlib import Path

import pytest

from _support import requires_docker  # noqa: E402,F401
from agentctl import structurizr_client  # noqa: E402

#: Every test of this file runs on one worker of the parallel gate, so the
#: module's service — and the throwaway network it needs — is started once, not
#: once on each worker that runs one of its tests: the Docker host shares a
#: small pool of networks with other work.
pytestmark = [requires_docker, pytest.mark.xdist_group("architecture-facts")]

REPO = Path(__file__).resolve().parent.parent

#: The pin. `structurizr/mcp` publishes only a mutable `latest`, so the image is
#: addressed by digest everywhere, `docker-compose.yml` included.
DIGEST = "sha256:fc4ef98b7da925d62b08c71a90eb995a527fae30e2c04b39e3041f253c135539"
IMAGE = f"structurizr/mcp@{DIGEST}"

#: The image the check service runs; it carries python3 and is always present
#: when this tier runs, so the throwaway client and listener containers use it
#: instead of pulling anything.
CLIENT_IMAGE = "tomsquad-app:latest"

TOOLS = ("inspect", "parse", "validate", "export-mermaid", "export-c4plantuml",
         "export-plantuml")
DSL_TOOLS = ("inspect", "parse", "validate")
EXPORT_TOOLS = ("export-mermaid", "export-c4plantuml", "export-plantuml")

#: The verified flags the service passes. Nothing else: no `-server-*`.
FLAGS = ("-dsl", "-mermaid", "-plantuml")

PREFIX = f"tsq-c107-{secrets.token_hex(3)}"


# --- the throwaway client's program --------------------------------------------
# Run as `python3 -c` inside CLIENT_IMAGE on the throwaway network. It speaks
# HTTP directly (the check container is not on that network), prints one JSON
# document, and never talks to any host but the ones named in its environment.

PROBE = r'''
import http.client, json, os, time

HOST = os.environ["ARCH_HOST"]
LISTENER = os.environ["ARCH_LISTENER"]
PORT = 8080
URL = "/mcp"

OPEN = 'workspace "W" {'
MODEL = """  model {
    user = person "User" "A user of the system"
    sys = softwareSystem "Sys" "A system" {
      web = container "Web" "The web app" "Python" {
        comp = component "Comp" "A component" "Python" {
          properties {
            "tomsquad.paths" "src/*.py, web/**"
          }
        }
      }
      properties {
        "tomsquad.paths" "src/**, lib/*.py"
      }
    }
    user -> sys "Uses" "HTTPS"
  }
"""
VIEWS = """  views {
    systemContext sys {
      include *
    }
  }
"""
SYS = '    sys = softwareSystem "Sys" "A system" {'
BASE = OPEN + "\n" + MODEL + VIEWS + "}\n"


def inside_workspace(line):
    return BASE.replace(OPEN, OPEN + "\n  " + line, 1)


def inside_system(line):
    return BASE.replace(SYS, SYS + "\n      " + line, 1)


DIRECTIVES = {
    "script_groovy": '!script groovy {\n  println "PRESCRIPT_EXECUTED_GROOVY"\n}\n' + BASE,
    "script_javascript": '!script javascript {\n  console.log("PRESCRIPT_EXECUTED_JS");\n}\n' + BASE,
    "plugin": '!plugin "some-plugin"\n' + BASE,
    "include_file": inside_workspace("!include ./other.dsl"),
    "include_url": '!include https://example.com/other.dsl\n' + BASE,
    "docs": inside_system("!docs ./docs"),
    "adrs": inside_system("!adrs ./adr"),
    "extends_file": 'workspace extends ./base.dsl\n' + BASE,
    "extends_url": 'workspace extends http://' + LISTENER + ':8000/base.dsl\n' + BASE,
    "theme_url": inside_workspace("") .replace(
        "  views {\n", "  views {\n    theme http://" + LISTENER + ":8000/theme.json\n", 1),
    "theme_name": inside_workspace("").replace(
        "  views {\n", "  views {\n    theme default\n", 1),
    "theme_file": inside_workspace("").replace(
        "  views {\n", "  views {\n    theme ./theme.json\n", 1),
    "const": '!const X "a"\n' + BASE,
    "var": '!var X "a"\n' + BASE,
    "constant_removed": '!constant X "a"\n' + BASE,
    "identifiers": inside_workspace("!identifiers hierarchical"),
    "implied_relationships": inside_workspace("!impliedRelationships false"),
    "element_toplevel": '!element myStyle {\n}\n' + BASE,
    "bang_theme_toplevel": '!theme corporate from structurizr\n' + BASE,
    "bogus": '!bogus something\n' + BASE,
}

INVALID = 'workspace "W" {\n  model {\n    a = person\n'


def big_dsl():
    elements = "\n".join(
        '    s%d = softwareSystem "System %d" "System number %d"' % (i, i, i)
        for i in range(200)
    )
    rels = "\n".join('    user -> s%d "Uses %d" "HTTPS"' % (i, i) for i in range(200))
    dsl = ('workspace "Big" {\n  model {\n    user = person "User" "A user"\n'
           + elements + "\n" + rels
           + '\n  }\n  views {\n    systemContext s0 {\n      include *\n    }\n  }\n}\n')
    while len(dsl.encode()) < 300 * 1024:
        dsl += "// padding " + "x" * 900 + "\n"
    return dsl


def request(host, port, method, path, payload=None, headers=None):
    conn = http.client.HTTPConnection(host, port, timeout=90)
    try:
        conn.request(method, path, body=None if payload is None else json.dumps(payload),
                     headers=headers or {})
        response = conn.getresponse()
        raw = response.read()
        return {"status": response.status, "headers": dict(response.getheaders()),
                "body": raw.decode("utf-8", "replace")}
    finally:
        conn.close()


def rpc(method, params=None, rid=1):
    payload = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        payload["params"] = params
    return request(HOST, PORT, "POST", URL, payload, {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream"})


def call_text(tool, arguments):
    reply = rpc("tools/call", {"name": tool, "arguments": arguments}, rid=2)
    return json.loads(reply["body"])["result"]["content"][0]["text"]


results = {}

# Start-up: poll until the service answers, so this probe both waits and measures.
started = time.monotonic()
while True:
    try:
        initialize = rpc("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "c107", "version": "1"}})
        break
    except OSError:
        if time.monotonic() - started > 120:
            raise SystemExit("structurizr never answered on /mcp")
        time.sleep(0.25)
results["initialize"] = initialize
results["ready_seconds"] = time.monotonic() - started

# Statelessness: a fresh connection lists tools without any initialize first.
results["tools_list"] = rpc("tools/list", {})
results["parse_without_initialize"] = rpc("tools/call", {
    "name": "parse", "arguments": {"dsl": BASE}})

results["paths"] = {}
for path in ("/mcp/", "/sse", "/message", "/health", "/tools"):
    results["paths"][path] = request(HOST, PORT, "POST", path, {"jsonrpc": "2.0"})["status"]
results["get_root"] = request(HOST, PORT, "GET", "/")

results["validate_valid"] = call_text("validate", {"dsl": BASE})
results["parse_valid"] = call_text("parse", {"dsl": BASE})
results["validate_invalid"] = call_text("validate", {"dsl": INVALID})
results["parse_invalid"] = call_text("parse", {"dsl": INVALID})
BIG = big_dsl()
results["big_bytes"] = len(BIG.encode())
results["validate_big"] = call_text("validate", {"dsl": BIG})
results["parse_big_bytes"] = len(call_text("parse", {"dsl": BIG}).encode())
results["inspect_valid"] = call_text("inspect", {"dsl": BASE})

key = json.loads(results["parse_valid"])["views"]["systemContextViews"][0]["key"]
results["view_key"] = key
results["export_mermaid"] = call_text("export-mermaid", {"dsl": BASE, "viewKey": key})
results["export_mermaid_bad_key"] = rpc("tools/call", {
    "name": "export-mermaid", "arguments": {"dsl": BASE, "viewKey": "nope"}})

results["directives"] = {name: call_text("validate", {"dsl": dsl})
                         for name, dsl in DIRECTIVES.items()}

# The positive control for "no fetch": this request must appear in the
# listener's log, and nothing the theme directives did may.
results["listener_control"] = request(LISTENER, 8000, "GET", "/control")

print(json.dumps(results))
'''

LISTENER = r'''
import http.server, sys

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        sys.stderr.write("LISTENER_GOT_GET " + self.path + "\n")
        sys.stderr.flush()
        body = b'{"name":"corporate","elements":[]}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass

http.server.ThreadingHTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
'''

#: The small program that only lists tools; it starts a second service with
#: `-dsl` alone, or none of the flags at all, to prove flag gating.
LIST_TOOLS = r'''
import http.client, json, os, time

HOST = os.environ["ARCH_HOST"]
PORT = 8080
started = time.monotonic()
while True:
    try:
        conn = http.client.HTTPConnection(HOST, PORT, timeout=10)
        conn.request("POST", "/mcp", body=json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}),
            headers={"Content-Type": "application/json",
                     "Accept": "application/json, text/event-stream"})
        raw = conn.getresponse().read()
        conn.close()
        break
    except OSError:
        if time.monotonic() - started > 120:
            raise SystemExit("no answer")
        time.sleep(0.25)
reply = json.loads(raw.decode("utf-8", "replace"))
print(json.dumps([tool["name"] for tool in reply["result"]["tools"]]))
'''


# --- docker plumbing -----------------------------------------------------------


def _run(args, timeout=180, check=True):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                          check=check)


def _inspect(name, template):
    return _run(["docker", "inspect", "--format", template, name]).stdout.strip()


def _remove(*names):
    for name in names:
        _run(["docker", "rm", "-f", name], check=False)


def _ensure_image():
    """The pinned digest must be present; pull it by digest if it is not."""
    if _run(["docker", "image", "inspect", IMAGE], check=False).returncode == 0:
        return
    _run(["docker", "pull", IMAGE], timeout=900)


def _start(container, network, flags, extra=()):
    args = ["docker", "run", "-d", "--name", container, "--network", network,
            "--read-only", "--tmpfs", "/tmp", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--user", "nonroot",
            "--pids-limit", "256", "--memory", "1g", "--cpus", "1",
            *extra, IMAGE, *flags]
    return _run(args).stdout.strip()


def _probe(network, host, listener, program):
    return _run(["docker", "run", "--rm", "--network", network,
                 "-e", f"ARCH_HOST={host}", "-e", f"ARCH_LISTENER={listener}",
                 CLIENT_IMAGE, "python3", "-c", program]).stdout


@pytest.fixture(scope="module")
def arch():
    """The pinned service, a listener and one probe run, on a throwaway network.

    The service is started exactly as the compose service starts it but for the network
    (a throwaway `--internal` one) and the container name; the probe runs once
    and every test below reads its slice.
    """
    network = f"{PREFIX}-net"
    server = f"{PREFIX}-structurizr"
    listener = f"{PREFIX}-listener"
    _ensure_image()
    _run(["docker", "network", "create", "--internal", network])
    try:
        _start(server, network, FLAGS)
        _run(["docker", "run", "-d", "--name", listener, "--network", network,
              CLIENT_IMAGE, "python3", "-c", LISTENER])
        try:
            output = _probe(network, server, listener, PROBE)
            results = json.loads(output)
        except (json.JSONDecodeError, subprocess.SubprocessError) as error:  # pragma: no cover
            raise AssertionError(f"the probe did not answer: {error}") from error
        yield {"network": network, "server": server, "listener": listener,
               "results": results}
    finally:
        _remove(server, listener)
        _run(["docker", "network", "rm", network], check=False)


@pytest.fixture(scope="module")
def dsl_only(arch):
    """A second service on the same network with `-dsl` alone, and no flags."""
    names = (f"{PREFIX}-dslonly", f"{PREFIX}-noflags")
    _start(names[0], arch["network"], ("-dsl",))
    _start(names[1], arch["network"], ())
    try:
        lists = [json.loads(_probe(arch["network"], name, arch["listener"], LIST_TOOLS))
                 for name in names]
        yield lists
    finally:
        _remove(*names)


# --- the pin -------------------------------------------------------------------


def test_the_pin_is_a_digest_and_not_a_tag():
    """`docker-compose.yml` carries this digest, never `latest`."""
    _ensure_image()
    digests = json.loads(_inspect(IMAGE, "{{json .RepoDigests}}"))
    assert f"structurizr/mcp@{DIGEST}" in digests, digests
    assert _inspect(IMAGE, "{{.Id}}") == DIGEST
    assert _inspect(IMAGE, "{{.Config.User}}") == "nonroot"
    assert "8080/tcp" in json.loads(_inspect(IMAGE, "{{json .Config.ExposedPorts}}"))
    environment = json.loads(_inspect(IMAGE, "{{json .Config.Env}}"))
    assert "PORT=8080" in environment
    assert any(entry.startswith("JAVA_VERSION=") for entry in environment)
    entrypoint = json.loads(_inspect(IMAGE, "{{json .Config.Entrypoint}}"))
    assert entrypoint == ["java", "-Dserver.port=${PORT}", "-jar",
                          "/usr/local/structurizr-mcp.war"], entrypoint


def test_it_starts_read_only_non_root_and_without_capabilities(arch):
    """The service's seal, measured on the running container."""
    server = arch["server"]
    assert _inspect(server, "{{.State.Running}}") == "true"
    assert _inspect(server, "{{.HostConfig.ReadonlyRootfs}}") == "true"
    assert json.loads(_inspect(server, "{{json .HostConfig.CapDrop}}")) == ["ALL"]
    security = json.loads(_inspect(server, "{{json .HostConfig.SecurityOpt}}"))
    assert "no-new-privileges" in security, security
    assert _inspect(server, "{{.Config.User}}") == "nonroot"
    assert _inspect(server, "{{.HostConfig.PidsLimit}}") == "256"
    assert _inspect(server, "{{.HostConfig.Memory}}") == "1073741824"
    assert _inspect(server, "{{.HostConfig.NanoCpus}}") == "1000000000"
    tmpfs = json.loads(_inspect(server, "{{json .HostConfig.Tmpfs}}"))
    assert "/tmp" in tmpfs, tmpfs
    assert json.loads(_inspect(server, "{{json .HostConfig.Binds}}")) in (None, [])
    assert json.loads(_inspect(server, "{{json .HostConfig.PortBindings}}")) in (None, {})
    assert _inspect(server, "{{.HostConfig.NetworkMode}}") == arch["network"]


def test_it_answers_json_rpc_over_http_statelessly(arch):
    """The transport: stateless Streamable HTTP on `POST /mcp`, no session."""
    results = arch["results"]
    initialize = results["initialize"]
    assert initialize["status"] == 200
    assert not [name for name in initialize["headers"] if "session" in name.lower()]
    result = json.loads(initialize["body"])["result"]
    assert result["protocolVersion"] == "2025-06-18"
    # The second connection listed tools and parsed a workspace with no
    # `initialize` and no session header of any kind.
    assert results["tools_list"]["status"] == 200
    assert results["parse_without_initialize"]["status"] == 200


def test_the_endpoint_path_is_mcp_and_nothing_else(arch):
    """The client posts to exactly `/mcp`; the other paths are not it."""
    results = arch["results"]
    assert results["paths"] == {"/mcp/": 404, "/sse": 404, "/message": 404,
                                "/health": 404, "/tools": 404}
    root = results["get_root"]
    assert root["status"] == 302
    assert root["headers"].get("Location") == "https://docs.structurizr.com/ai/mcp"


def test_the_tool_list_is_exactly_the_dsl_and_export_tools(arch):
    """The server exposes these six names and no `-server-*`."""
    tools = json.loads(arch["results"]["tools_list"]["body"])["result"]["tools"]
    names = [tool["name"] for tool in tools]
    assert names == list(TOOLS), names
    assert not [name for name in names if name.startswith("server")]


def test_the_input_is_dsl_text_and_never_a_filename(arch):
    """The client sends `dsl` text; no tool takes a path, a file or a URL."""
    tools = json.loads(arch["results"]["tools_list"]["body"])["result"]["tools"]
    by_name = {tool["name"]: tool for tool in tools}
    for name in DSL_TOOLS:
        schema = by_name[name]["inputSchema"]
        assert schema["properties"] == {"dsl": {"type": "string", "description": "DSL"}}
        assert schema["required"] == ["dsl"]
    for name in EXPORT_TOOLS:
        schema = by_name[name]["inputSchema"]
        assert set(schema["properties"]) == {"dsl", "viewKey"}
        assert schema["properties"]["dsl"]["type"] == "string"
        assert schema["required"] == ["dsl", "viewKey"]
    for schema in (by_name[name]["inputSchema"] for name in TOOLS):
        for property_name in schema["properties"]:
            assert property_name in {"dsl", "viewKey"}, property_name


def test_the_flags_select_the_tools_they_name(arch, dsl_only):
    """`-dsl` gives the DSL tools; `-mermaid`/`-plantuml` add the exports."""
    dsl_flags, no_flags = dsl_only
    assert dsl_flags == list(DSL_TOOLS), dsl_flags
    assert no_flags == list(DSL_TOOLS), no_flags


def test_a_valid_dsl_validates_and_parses(arch):
    """The shape the client's `parse()` reads: containers, components, properties."""
    results = arch["results"]
    assert results["validate_valid"] == "OK"
    document = json.loads(results["parse_valid"])
    system = document["model"]["softwareSystems"][0]
    assert system["name"] == "Sys"
    assert system["properties"]["tomsquad.paths"] == "src/**, lib/*.py"
    container = system["containers"][0]
    assert (container["name"], container["technology"]) == ("Web", "Python")
    component = container["components"][0]
    assert component["name"] == "Comp"
    assert component["properties"]["tomsquad.paths"] == "src/*.py, web/**"
    relationship = document["model"]["people"][0]["relationships"][0]
    assert relationship["description"] == "Uses"
    assert relationship["technology"] == "HTTPS"
    assert results["view_key"] == "SystemContext-001"
    assert json.loads(results["inspect_valid"])[0].startswith("ERROR: ")


def test_an_invalid_dsl_returns_the_parser_message(arch):
    """The client maps this to `ArchitectureInvalid`."""
    results = arch["results"]
    assert results["validate_invalid"].startswith("Expected: person <name> [description] [tags]")
    assert results["parse_invalid"] == results["validate_invalid"]


def test_a_300_kib_dsl_is_the_services_to_parse(arch):
    """`DSL_LIMIT` is this system's pre-screen, not the server's limit."""
    results = arch["results"]
    assert results["big_bytes"] >= 300 * 1024
    assert results["validate_big"] == "OK"
    assert results["parse_big_bytes"] > results["big_bytes"]


def test_the_export_tools_render_the_named_view(arch):
    """The export tool renders the named view as Mermaid text."""
    results = arch["results"]
    envelope = json.loads(results["export_mermaid"])
    assert envelope["key"] == results["view_key"]
    assert envelope["fileExtension"] == "mmd"
    assert envelope["definition"].startswith("graph TB")
    assert "System Context View: Sys" in envelope["definition"]
    bad = results["export_mermaid_bad_key"]
    assert json.loads(bad["body"])["result"]["isError"] is True
    assert "is not a model view" in bad["body"]


# --- the directives -------------------------------------------------------------


def test_script_is_refused_and_never_executes(arch):
    """!script is refused, and the Groovy `println` never reached the log."""
    directives = arch["results"]["directives"]
    refusal = "!script is not permitted (feature structurizr.feature.dsl.scripts is not enabled)"
    assert refusal in directives["script_groovy"]
    assert refusal in directives["script_javascript"]
    logged = _run(["docker", "logs", arch["server"]], check=False)
    assert "PRESCRIPT_EXECUTED" not in (logged.stdout + logged.stderr)


def test_plugin_docs_and_adrs_are_refused_by_name(arch):
    directives = arch["results"]["directives"]
    assert "!plugin is not permitted (feature structurizr.feature.dsl.plugins is not enabled)" \
        in directives["plugin"]
    assert "!docs is not permitted (feature structurizr.feature.dsl.documentation is not enabled)" \
        in directives["docs"]
    assert "!adrs is not permitted (feature structurizr.feature.dsl.decisions is not enabled)" \
        in directives["adrs"]


def test_include_reads_no_file_and_no_url(arch):
    directives = arch["results"]["directives"]
    assert "!include <file> is not permitted " \
           "(feature structurizr.feature.dsl.filesystem is not enabled)" in directives["include_file"]
    assert 'because "context" is null' in directives["include_url"]


def test_extends_reads_no_file_and_no_url(arch):
    directives = arch["results"]["directives"]
    assert "Extending a file-based workspace is not permitted " \
           "(feature structurizr.feature.dsl.filesystem is not enabled)" in directives["extends_file"]
    assert f"Access to http://{arch['listener']}:8000/base.dsl is not permitted" \
        in directives["extends_url"]


def test_a_theme_is_recorded_but_nothing_is_fetched(arch):
    """The one directive family outside `REFUSED_DIRECTIVES` that names a URL.

    `theme http://…` validates `OK` without fetching, and `theme ./file` is
    refused with the filesystem feature — both proven by the listener's log:
    the probe made exactly one request to it (the positive control), and no
    theme directive added another.
    """
    directives = arch["results"]["directives"]
    assert directives["theme_url"] == "OK"
    assert directives["theme_name"] == "OK"
    assert "File-based themes are not permitted " \
           "(feature structurizr.feature.dsl.filesystem is not enabled)" in directives["theme_file"]
    assert arch["results"]["listener_control"]["status"] == 200
    logged = _run(["docker", "logs", arch["listener"]], check=False)
    requests = [line for line in (logged.stdout + logged.stderr).splitlines()
                if "LISTENER_GOT_GET" in line]
    assert requests == ["LISTENER_GOT_GET /control"], requests


def test_the_harmless_directives_are_accepted_and_the_removed_one_is_named(arch):
    directives = arch["results"]["directives"]
    for name in ("const", "var", "identifiers", "implied_relationships"):
        assert directives[name] == "OK", (name, directives[name])
    assert "!constant was previously deprecated, and has now been removed - please use " \
           "!const or !var instead" in directives["constant_removed"]
    for name in ("element_toplevel", "bang_theme_toplevel", "bogus"):
        assert directives[name].startswith("Unexpected tokens (expected: workspace)"), \
            (name, directives[name])


# --- TPH's own client ----------------------------------------------
#
# A different question from the one above: not whether the harness's bundled MCP
# client
# can reach this image over HTTP (it cannot), but whether TPH's own client —
# written here with nothing but the standard library — can. The probe below
# runs the **working tree's** `agentctl` (copied into a created container, the
# same way `tests/test_architecture.py` runs `architecture.Client`, because the
# application image's baked copy goes stale the moment the host tree changes),
# sharing the `arch` fixture's already-running server and network rather than
# starting a second one.

#: Run inside a throwaway container on `arch`'s network, after `agentctl/` has
#: been `docker cp`-ed in: imports `agentctl.structurizr_client` and exercises
#: it against the real, already-running service.
PROBE_CLIENT = r'''
import json, os
from agentctl import structurizr_client

HOST = os.environ["ARCH_HOST"]
VALID = ('workspace "W" {\n  model {\n    user = person "User" "A user"\n'
         '    sys = softwareSystem "Sys" "A system"\n'
         '    user -> sys "Uses" "HTTPS"\n  }\n}\n')

client = structurizr_client.StructurizrClient(
    url="http://" + HOST + ":8080/mcp", timeout=60)

tools = client.list_tools()
result = client.call("validate", {"dsl": VALID})

print(json.dumps({
    "protocol_version": client.protocol_version,
    "tools": [tool["name"] for tool in tools],
    "validate_text": result["content"][0]["text"],
}))
'''


def test_structurizr_client_completes_the_handshake_from_python(arch):
    """TPH's own client, not the deleted harness's bundled one.

    `StructurizrClient` completes `initialize` with `CURRENT_PROTOCOL_VERSION`
    ("2025-06-18") on the **first** attempt — the pinned image echoes it
    straight back — so `OLDER_PROTOCOL_VERSION` ("2024-11-05") is never
    needed here. `list_tools()` then answers the same six tools `arch`'s own
    probe saw, and `call("validate", ...)` on a two-element workspace answers
    `OK`, the service's own answer. TPH may therefore call the service
    directly, and the stdio relay is deleted, since nothing but
    that harness's own client needed it.
    """
    runner = f"{PREFIX}-c186"
    _run(["docker", "create", "--name", runner, "--network", arch["network"],
          "-e", f"ARCH_HOST={arch['server']}", CLIENT_IMAGE,
          "python3", "-c", PROBE_CLIENT])
    _run(["docker", "cp", f"{REPO / 'agentctl'}/.", f"{runner}:/srv/agentctl"])
    try:
        started = _run(["docker", "start", "-a", runner], check=False)
        assert started.stdout.strip().startswith("{"), (
            f"the probe left no result (exit {started.returncode}): "
            f"{started.stdout}{started.stderr}")
        result = json.loads(started.stdout)
    finally:
        _remove(runner)

    assert result["protocol_version"] == structurizr_client.CURRENT_PROTOCOL_VERSION
    assert result["tools"] == list(TOOLS)
    assert result["validate_text"] == "OK"
