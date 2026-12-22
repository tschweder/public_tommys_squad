"""tests/test_architecture_service.py — the ``structurizr`` service.

The service, built from the facts pinned
in ``tests/test_architecture_facts.py`` — that module is the authority, and the
image, its digest, its flags and its tool list are imported from it rather than
written down twice here.

Two halves, one requirement:

- **the shape**, read from ``docker-compose.yml`` with ``yaml.safe_load`` and no
  Docker daemon: the digest pin, the three DSL and export flags and no
  ``-server-*``, no port, no volume, no credential, a read-only root, a non-root
  user, no capabilities, the resource limits, and ``tomsquad-arch`` as an
  internal network shared only with ``builder`` and ``tph``;
- **the running service** (marked ``docker``), started by the test from that
  same spec through ``docker run`` — the check image carries the Docker CLI but
  no Compose plugin — and asked its tool list, a valid and an invalid DSL, its
  egress and its published ports. The container is inspected too, because the
  acceptance is that the *running* service proves the seal, not that the file
  describes one.
"""

from __future__ import annotations

import json
import re
import secrets
import subprocess
from pathlib import Path

import pytest
import yaml

from _support import requires_docker
from test_architecture_facts import FLAGS, IMAGE, TOOLS

#: Every test of this file runs on one worker of the parallel gate, so the
#: module's one ``running`` service — and the throwaway network it needs — is
#: started once, not once on each worker that runs a test of the Docker tier:
#: the Docker host shares a small pool of networks with other work.
pytestmark = pytest.mark.xdist_group("architecture-service")

REPO = Path(__file__).resolve().parent.parent

#: The image that runs the probes: the application image carries python3 and is
#: always present when the Docker tier runs.
PROBE_IMAGE = "tomsquad-app:latest"

#: A credential-looking environment name or value. The service holds none.
CREDENTIAL = re.compile(r"_[A-Z]*(PASSWORD|TOKEN|KEY|SECRET)\b")


# --- the file, without a daemon --------------------------------------------------


def load_compose() -> dict:
    return yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))


def service() -> dict:
    return load_compose()["services"]["structurizr"]


def compose_text() -> str:
    return (REPO / "docker-compose.yml").read_text(encoding="utf-8")


def service_block(key: str) -> str:
    """One service's lines, with the comment block above it.

    The comment belongs to the block: it states the shape the service has and
    the measurements its limits come from.
    """
    lines = compose_text().splitlines()
    start = lines.index(f"  {key}:")
    while start and (lines[start - 1].startswith("  #") or not lines[start - 1].strip()):
        start -= 1
    while not lines[start].strip():  # the blank line above the comment block
        start += 1
    block = []
    for line in lines[start:]:
        if block and re.match(r"^  \S", line) and not line.startswith("  #"):
            break
        block.append(line)
    return "\n".join(block).rstrip()


def test_the_service_runs_the_pinned_image_with_the_verified_flags():
    """The pinned digest, and exactly the measured flags: no ``-server-*``."""
    spec = service()
    assert spec["image"] == IMAGE, "the pin is the recorded digest"
    assert "latest" not in spec["image"]
    assert spec["command"] == list(FLAGS)
    assert not [flag for flag in spec["command"] if flag.startswith("-server-")]


def test_the_service_publishes_nothing_and_mounts_nothing():
    spec = service()
    assert "ports" not in spec
    assert "volumes" not in spec
    assert "env_file" not in spec
    assert "profiles" not in spec, "it starts with the default profile"


def test_the_service_holds_no_credential():
    spec = service()
    for name, value in (spec.get("environment") or {}).items():
        assert not CREDENTIAL.search(name), name
        assert not CREDENTIAL.search(str(value)), (name, value)
    assert not CREDENTIAL.search(json.dumps(spec))


def test_the_service_runs_read_only_non_root_and_without_capabilities():
    spec = service()
    assert spec["read_only"] is True
    assert "/tmp" in spec["tmpfs"]
    assert spec["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in spec["security_opt"]
    assert spec["user"] not in ("root", "0", 0)


def test_the_service_is_bounded_by_the_recorded_measurement():
    """Memory is the measured 139.6 MiB idle plus headroom, stated in the comment."""
    spec = service()
    assert spec["mem_limit"] == "1g"
    assert spec["cpus"] == 1
    assert spec["pids_limit"] == 256
    block = service_block("structurizr")
    assert "measured" in block and "plus headroom" in block
    assert "139.6 MiB" in block, "the comment states the measurement"


def test_the_service_restarts_and_joins_only_the_architecture_network():
    spec = service()
    assert spec["restart"] == "unless-stopped"
    assert spec["networks"] == ["tomsquad-arch"]


def test_the_architecture_network_is_internal_and_shared_only_with_builder_and_tph():
    """`tph` is on this network too: its Structurizr tools are
    dispatched through the same sealed service, over the same internal network
    the builder already shares with it. The
    harness that used to be the others' peer is removed, so these two are the reach."""
    compose = load_compose()
    network = compose["networks"]["tomsquad-arch"]
    assert network["internal"] is True, "no route out of the Compose project"
    assert network["name"] == "tomsquad-arch"
    for name in ("builder", "tph"):
        networks = compose["services"][name]["networks"]
        assert "tomsquad-arch" in networks, networks
        # `tph` is on the internal `research` network as well, and
        # it is still on no network with a route out.
        assert "research-egress" not in networks, networks
    assert compose["services"]["builder"]["networks"] == ["tomsquad", "tomsquad-arch"]
    others = [name for name, spec in compose["services"].items()
              if name not in ("builder", "tph", "structurizr")
              and "tomsquad-arch" in (spec.get("networks") or [])]
    assert others == [], others


def test_neither_builder_nor_tph_waits_for_the_service():
    """A missing service is a snapshot status, never a failed start."""
    compose = load_compose()
    for name in ("builder", "tph"):
        assert "structurizr" not in (compose["services"][name].get("depends_on") or {})


# --- the running service -----------------------------------------------------------


def _docker(args, timeout=180, check=True):
    return subprocess.run(["docker", *args], capture_output=True, text=True,
                          timeout=timeout, check=check)


def _inspect(name, template):
    return _docker(["inspect", "--format", template, name]).stdout.strip()


def _run_flags(spec) -> list[str]:
    """The Compose service's hardening, as ``docker run`` arguments.

    The check image carries no Compose plugin, so the Docker tier starts the
    service itself — from this translation of the file's own spec, never from a
    second, hand-written copy of it.
    """
    flags: list[str] = []
    if spec.get("read_only"):
        flags.append("--read-only")
    for mount in spec.get("tmpfs") or []:
        flags += ["--tmpfs", str(mount)]
    for capability in spec.get("cap_drop") or []:
        flags += ["--cap-drop", str(capability)]
    for option in spec.get("security_opt") or []:
        flags += ["--security-opt", str(option)]
    if spec.get("user"):
        flags += ["--user", str(spec["user"])]
    if spec.get("mem_limit"):
        flags += ["--memory", str(spec["mem_limit"])]
    if spec.get("cpus") is not None:
        flags += ["--cpus", str(spec["cpus"])]
    if spec.get("pids_limit") is not None:
        flags += ["--pids-limit", str(spec["pids_limit"])]
    return flags


def _ensure_image():
    if _docker(["image", "inspect", IMAGE], check=False).returncode == 0:
        return
    _docker(["pull", IMAGE], timeout=900)


def _probe(network: str, program: str, host: str | None = None) -> str:
    args = ["run", "--rm", "--network", network]
    if host:
        args += ["-e", f"ARCH_HOST={host}"]
    return _docker([*args, PROBE_IMAGE, "python3", "-c", program]).stdout


#: Lists the tools, validates one valid and one invalid DSL, and prints one
#: JSON document — the same shape the facts probe used.
PROBE = r'''
import http.client, json, os, time

HOST = os.environ["ARCH_HOST"]
VALID = ('workspace "W" {\n  model {\n    user = person "User" "A user"\n'
         '    sys = softwareSystem "Sys" "A system"\n'
         '    user -> sys "Uses" "HTTPS"\n  }\n}\n')
INVALID = 'workspace "W" {\n  model {\n    a = person\n'


def rpc(method, params=None, rid=1):
    conn = http.client.HTTPConnection(HOST, 8080, timeout=60)
    try:
        payload = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            payload["params"] = params
        conn.request("POST", "/mcp", body=json.dumps(payload),
                     headers={"Content-Type": "application/json",
                              "Accept": "application/json, text/event-stream"})
        response = conn.getresponse()
        return response.status, response.read().decode("utf-8", "replace")
    finally:
        conn.close()


started = time.monotonic()
while True:
    try:
        rpc("tools/list", {})
        break
    except OSError:
        if time.monotonic() - started > 120:
            raise SystemExit("structurizr never answered on /mcp")
        time.sleep(0.25)

_, listing = rpc("tools/list", {})
tools = [entry["name"] for entry in json.loads(listing)["result"]["tools"]]
_, valid = rpc("tools/call", {"name": "validate", "arguments": {"dsl": VALID}}, rid=2)
_, invalid = rpc("tools/call", {"name": "validate", "arguments": {"dsl": INVALID}}, rid=3)
print(json.dumps({
    "tools": tools,
    "valid": json.loads(valid)["result"]["content"][0]["text"],
    "invalid": json.loads(invalid)["result"]["content"][0]["text"],
}))
'''

#: Run with ``--network container:<the service>``, so this attempt leaves the
#: process through the service's own network namespace. The runtime image has no
#: shell and no python, which is why the probe shares its namespace instead of
#: running inside it. A numeric address, so DNS is not what is being measured.
EGRESS = r'''
import socket

try:
    socket.create_connection(("1.1.1.1", 80), timeout=5).close()
    print("EGRESS_REACHED")
except OSError as error:
    print("EGRESS_BLOCKED " + type(error).__name__)
'''


@pytest.fixture(scope="module")
def running():
    """The service, started exactly as the Compose file declares it.

    On a throwaway ``--internal`` network of its own (the Compose network is
    the running stack's), with every hardening flag the shape tests read, and
    one probe run whose answers the tests below read.
    """
    spec = service()
    _ensure_image()
    prefix = f"tsq-c108-{secrets.token_hex(3)}"
    network, name = f"{prefix}-net", f"{prefix}-structurizr"
    _docker(["network", "create", "--internal", network])
    try:
        _docker(["run", "-d", "--name", name, "--network", network,
                 *_run_flags(spec), spec["image"], *spec["command"]])
        try:
            results = json.loads(_probe(network, PROBE, host=name))
        except (json.JSONDecodeError, subprocess.SubprocessError) as error:
            raise AssertionError(f"the probe did not answer: {error}") from error
        yield {"spec": spec, "name": name, "network": network, "results": results}
    finally:
        _docker(["rm", "-f", name], check=False)
        _docker(["network", "rm", network], check=False)


@requires_docker
def test_the_running_service_holds_the_seal(running):
    """The hardening is on the container, not only in the file."""
    name, spec = running["name"], running["spec"]
    assert _inspect(name, "{{.State.Running}}") == "true"
    assert _inspect(name, "{{.HostConfig.ReadonlyRootfs}}") == "true"
    assert json.loads(_inspect(name, "{{json .HostConfig.CapDrop}}")) == ["ALL"]
    security = json.loads(_inspect(name, "{{json .HostConfig.SecurityOpt}}"))
    # `--security-opt no-new-privileges` and its `:true` spelling are the same
    # flag to Docker, and the file uses the spelling Compose documents.
    assert any(str(option).startswith("no-new-privileges") for option in security), security
    assert _inspect(name, "{{.Config.User}}") == spec["user"]
    assert _inspect(name, "{{.HostConfig.PidsLimit}}") == str(spec["pids_limit"])
    assert _inspect(name, "{{.HostConfig.Memory}}") == str(1024 ** 3)
    assert _inspect(name, "{{.HostConfig.NanoCpus}}") == str(1000000000)
    assert "/tmp" in json.loads(_inspect(name, "{{json .HostConfig.Tmpfs}}"))
    assert json.loads(_inspect(name, "{{json .HostConfig.Binds}}")) in (None, [])
    assert json.loads(_inspect(name, "{{json .HostConfig.PortBindings}}")) in (None, {})
    assert _inspect(name, "{{.HostConfig.NetworkMode}}") == running["network"]


@requires_docker
def test_the_running_service_lists_only_the_dsl_and_export_tools(running):
    names = running["results"]["tools"]
    assert names == list(TOOLS), names
    assert not [name for name in names if name.startswith("server")]


@requires_docker
def test_a_valid_and_an_invalid_dsl_answer_as_recorded(running):
    assert running["results"]["valid"] == "OK"
    assert running["results"]["invalid"].startswith(
        "Expected: person <name> [description] [tags]")


@requires_docker
def test_the_service_has_no_way_out(running):
    """From inside the service's own network namespace, nothing answers."""
    output = _probe(f"container:{running['name']}", EGRESS)
    assert output.strip().startswith("EGRESS_BLOCKED"), output


@requires_docker
def test_the_running_service_publishes_nothing(running):
    published = _docker(["port", running["name"]]).stdout.strip()
    assert published == "", published
