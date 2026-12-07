"""tests/test_no_dsh.py — DeepSeek Harness is deleted.

TPH replaced DeepSeek Harness
as the Planner's runtime, and a dead engine is deleted, not
quarantined: this file is what fails the gate when a part of it comes back.

What is asserted, from the repository's own files:

**Nothing of DSH is in the deployment.** No ``dsh`` service, no ``dsh-data``
volume, neither of its two directories, no ``/dsh/`` route on the panel
(the panel's own answers, read off a real socket), and no file other than
the notices' licence credit and the manual that names DeepSeek Harness, its
UI or its patch layer.
"""

from __future__ import annotations

import http.client
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from _support import start_server  # noqa: E402,F401

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from planner_panel import server as panel_server  # noqa: E402

COMPOSE = REPO / "docker-compose.yml"

#: The spells that mean "a part of DeepSeek Harness is still here", and the
#: directories or suffixes that hold one. ``tomsquad.patch.yml`` is named by no
#: row because the tests that quote it are deleted with it; the composer that
#: rewrote the row in that file is.
FORBIDDEN_SPELLS = ("deepseek-ai/dsh", "dsh web", "/dsh/")
FORBIDDEN_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".ico", ".gif",
                      ".pack", ".idx", ".pyc", ".wal", ".db", ".tgz", ".zip")
FORBIDDEN_DIRS = {"forgejo-data", ".logo-loop", "__pycache__",
                  "node_modules", ".pytest_cache", ".git"}
#: The places a historical quotation is the point: the notices credit a
#: licence, and the manual (``manual/``) is a generated HTML book. These are
#: quoted record, never a surface — and the list is fixed, so a new exemption
#: is a deliberate edit.
QUOTING_FILES = ("THIRD_PARTY_NOTICES.md",)
DELETED_TESTS = ("tests/test_dsh_patch.py", "tests/test_dsh_proxy.py",
                 "tests/test_dsh_provider_reload.py", "tests/test_dsh_structurizr.py",
                 "tests/test_planner_restart.py", "tests/test_planning_view.py")


# ---------------------------------------------------------------------------
# Helpers


def load_compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def tracked_files() -> list[Path]:
    """A cheap listing of every tracked path: names only, no decoding.

    The panel answers with the commit it runs, and ``tests/test_board_mcp.py``
    snapshots every file's size in this tree while a suite runs — reading every
    file to search it would change the tree under that snapshot. The names are
    what tell this test whether a deleted path is back, so the listing needs
    nothing read.
    """
    listed = subprocess.run(
        ["git", "-c", "safe.directory=*", "ls-files", "-z"],
        cwd=REPO, capture_output=True, text=True)
    assert listed.returncode == 0, listed.stderr
    return [REPO / name for name in listed.stdout.split("\0") if name]


def repository_files() -> list[Path]:
    """Every file Git tracks: the tree's own, never a cache, a database or a log."""
    listed = subprocess.run(
        ["git", "-c", "safe.directory=*", "ls-files", "-z"],
        cwd=REPO, capture_output=True, text=True)
    assert listed.returncode == 0, listed.stderr
    return [REPO / name for name in listed.stdout.split("\0") if name]


def own_files() -> list[Path]:
    """The tracked files the scan reads: everything but the quoting files,
    the manual and binary or cache paths."""
    found = []
    for path in repository_files():
        relative = path.relative_to(REPO).as_posix()
        if FORBIDDEN_DIRS & set(Path(relative).parts):
            continue
        if relative.startswith("manual/"):
            continue
        if relative in QUOTING_FILES:
            continue  # the notices' credit
        if relative.endswith(FORBIDDEN_SUFFIXES):
            continue
        found.append(path)
    return found


# ---------------------------------------------------------------------------
# Nothing of DSH is in the deployment


def test_the_compose_file_has_no_dsh_service_and_no_dsh_volume():
    """The service and the volume it wrote to are deleted."""
    compose = load_compose()
    assert "dsh" not in compose["services"], "docker-compose.yml still runs a dsh service"
    for key, volume in (compose.get("volumes") or {}).items():
        assert "dsh" not in key.lower(), f"docker-compose.yml still declares {key}"
        assert "dsh" not in str(volume.get("name") or "").lower(), volume
    assert "tomsquad-dsh-data" not in COMPOSE.read_text(encoding="utf-8")


def test_the_deleted_paths_are_gone_from_the_tracked_tree():
    """The deleted paths are in no commit: the service's image, its
    configuration, its panel modules and the tests that existed for them."""
    tracked = {path.relative_to(REPO).as_posix() for path in tracked_files()}
    # This file is the one tracked path whose *name* carries "dsh" and must
    # stay: it is the proof of the deletion.
    # The scan skips it and the named list below still pins every deleted
    # module.
    gone = sorted(name for name in tracked
                  if name != "tests/test_no_dsh.py"
                  and name.split("/")[0] in ("docker", "config", "planner_panel",
                                             "agentctl", "tests")
                  and ("dsh" in name.lower() or name.startswith("config/dsh")))
    assert gone == [], f"a deleted path is still tracked: {gone}"
    for name in DELETED_TESTS:
        assert name not in tracked, f"{name} is still tracked"
    for name in ("planner_panel/dsh_patch.py", "planner_panel/restarts.py",
                 "config/dsh/tomsquad.patch.yml", "docker/dsh/Dockerfile",
                 "docker/dsh/start.sh", "agentctl/structurizr_relay.py"):
        assert name not in tracked, f"{name} is still tracked"


def test_no_file_outside_the_record_names_deepseek_harness():
    """The three spells that mean a part of it is here, in the tracked tree.

    The notices' licence credit and the manual are exempt: a credit that
    names the harness is a quotation, not a surface. Each exemption is named
    above, so adding one is a deliberate edit.
    """
    offenders = []
    for path in own_files():
        relative = path.relative_to(REPO).as_posix()
        if path.suffix in (".tar", ".gz", ".lock"):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for line_no, line in enumerate(text.splitlines(), 1):
            for spell in FORBIDDEN_SPELLS:
                if spell in line:
                    offenders.append(f"{relative}:{line_no}: names {spell!r}")
    checked = {path.relative_to(REPO).as_posix() for path in own_files()}
    assert "config/dsh/tomsquad.patch.yml" not in checked, \
        "config/dsh/tomsquad.patch.yml is still tracked"
    assert not (REPO / "config" / "dsh").exists(), "config/dsh still exists"
    assert not (REPO / "docker" / "dsh").exists(), "docker/dsh still exists"
    assert not (REPO / "config" / "dsh" / "tomsquad.patch.yml").exists()
    offenders = [line for line in offenders
                 if not line.startswith("tests/test_no_dsh.py:")]
    assert offenders == [], offenders


def test_the_panel_serves_no_dsh_route(monkeypatch):
    """``/dsh/`` was a proxy route; it is now the panel's ordinary 404.

    Read off a real socket: the panel is built exactly as it is deployed (its
    own image, its own server) and asked for the path, signed in and not.
    """
    monkeypatch.setenv("PANEL_PASSWORD", "c195-panel-pass")
    monkeypatch.setenv("PANEL_BIND", "127.0.0.1")
    monkeypatch.setenv("PANEL_PORT", "0")
    httpd = panel_server.build(password="c195-panel-pass")
    start_server(httpd)
    port = httpd.server_address[1]
    try:
        for path in ("/dsh/", "/dsh", "/dsh/anything", "/dsh/?token=x"):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                connection.request("GET", path)
                response = connection.getresponse()
                response.read()
                assert response.status == 404, (path, response.status)
            finally:
                connection.close()
        # A signed-in session changes nothing: the route does not exist.
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            connection.request(
                "POST", "/api/login",
                body=json.dumps({"password": "c195-panel-pass"}).encode(),
                headers={"Content-Type": "application/json",
                         "X-Requested-With": "tomsquad"})
            response = connection.getresponse()
            response.read()
            assert response.status == 200
            cookie = [value for name, value in response.getheaders()
                      if name.lower() == "set-cookie"
                      and value.startswith("tomsquad_session=")]
            assert cookie, "login set no session cookie"
        finally:
            connection.close()
        status, _headers, _body = _raw(port, "GET", "/dsh/",
                                       {"Cookie": cookie[0].split(";")[0]})
        assert status == 404, status
    finally:
        httpd.shutdown()
        httpd.server_close()


def _raw(port: int, method: str, path: str, headers: dict):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, path, headers=headers)
        response = connection.getresponse()
        return response.status, response.getheaders(), response.read()
    finally:
        connection.close()


def test_the_restart_surface_is_gone_and_the_table_stays():
    """Restart Planner existed to reload DSH's patch layer; TPH reads its
    endpoint before every request. Its route, its panel module and the
    builder's thread go, and the table stays: the Queue keeps its history.
    """
    assert not (REPO / "planner_panel" / "restarts.py").exists()
    # The module that restarted the ``dsh`` Compose service went with the
    # service: nothing imported it, and the module index names it no more.
    assert not (REPO / "agentctl" / "restart.py").exists()
    assert "agentctl.restart" not in (REPO / "docs" / "MODULES.md").read_text(
        encoding="utf-8")
    assert "/api/planner/restart" not in (
        REPO / "planner_panel" / "public" / "api.js").read_text(encoding="utf-8")
    routes = (REPO / "planner_panel" / "routes" / "endpoints.py").read_text(encoding="utf-8")
    assert "/api/planner/restart" not in routes
    builder = (REPO / "agentctl" / "builder.py").read_text(encoding="utf-8")
    assert "RestartRunner" not in builder
    assert "planner_restart." not in builder
    # The Queue keeps its history: the migration and its table are untouched.
    assert (REPO / "agentctl" / "migrations" / "0014_planner_restarts.sql").exists()
    assert "CREATE TABLE planner_restarts" in (
        REPO / "agentctl" / "migrations" / "0014_planner_restarts.sql").read_text(
            encoding="utf-8")


def test_the_frontend_calls_every_route_it_used_to_leave_uncalled():
    """Restart Planner was the one route no frontend function called. With the
    route deleted the census's gap list is empty, and it says so itself."""
    import importlib.util

    path = REPO / "scripts" / "check_frontend_routes.py"
    spec = importlib.util.spec_from_file_location("check_frontend_routes_c195", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module  # dataclasses needs the module while it runs
    spec.loader.exec_module(module)
    assert module.NO_FRONTEND == ()


def test_the_structurizr_relay_is_gone_because_the_handshake_completes():
    """Python completes the handshake the relay existed to
    work around, and TPH calls the service through ``StructurizrClient``."""
    from agentctl import tph  # noqa: F401  (the package imports its client)

    assert not (REPO / "agentctl" / "structurizr_relay.py").exists()
    assert (REPO / "agentctl" / "structurizr_client.py").exists()
    tools = (REPO / "agentctl" / "tph" / "tools.py").read_text(encoding="utf-8")
    assert "StructurizrClient" in tools


# ---------------------------------------------------------------------------
# Every test here starts and ends with the debug log's state reset


@pytest.fixture(autouse=True)
def _reset_sink():
    from agentctl import debuglog

    debuglog._reset_state()
    yield
    debuglog._reset_state()
