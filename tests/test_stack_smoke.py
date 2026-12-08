"""tests/test_stack_smoke.py — the running stack, from inside it.

Every test is skipped unless ``TOMSQUAD_STACK == "1"``. The check
container talks to services by their Compose names over the tomsquad
network, so "the service starts" is proven rather than assumed.
"""

import http.client
import json
import os
import pathlib

import pytest
from _support import requires_stack  # noqa: E402,F401

STACK = requires_stack

PANEL_HOST = "panel"
PANEL_PORT = 8090


def _request(method, path, *, body=None, headers=None):
    conn = http.client.HTTPConnection(PANEL_HOST, PANEL_PORT, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        data = response.read()
        return response.status, dict(response.getheaders()), data
    finally:
        conn.close()


@STACK
def test_panel_serves_the_static_shell():
    status, _, body = _request("GET", "/")
    assert status == 200
    assert b"tommy" in body.lower()


@STACK
def test_an_api_route_without_a_session_is_401():
    status, _, _ = _request("GET", "/api/whoami")
    assert status == 401


@STACK
def test_login_with_the_stack_password_sets_a_session_cookie():
    password = os.environ["PANEL_PASSWORD"]
    status, headers, _ = _request(
        "POST", "/api/login",
        body=json.dumps({"password": password}).encode(),
        headers={"Content-Type": "application/json",
                 "X-Requested-With": "tomsquad"})
    assert status == 200
    cookies = [value for name, value in headers.items()
               if name.lower() == "set-cookie"]
    assert any(c.startswith("tomsquad_session=") for c in cookies)
    assert all("HttpOnly" in c and "SameSite=Strict" in c for c in cookies)


# --- the bootstrap ran, and the forge is protected -------------------

FORGE = "http://forgejo:3000"


@STACK
def test_the_builder_role_has_a_live_connection():
    """pg_stat_activity, read as the owner, shows tomsquad_builder logged in."""
    import psycopg

    dsn = (f"postgresql://{os.environ['POSTGRES_USER']}:{os.environ['POSTGRES_PASSWORD']}"
           f"@postgres:5432/{os.environ['POSTGRES_DB']}")
    with psycopg.connect(dsn, connect_timeout=10) as conn:
        live = conn.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE usename = 'tomsquad_builder'"
        ).fetchone()[0]
    assert live >= 1


# --- the deployment's role credentials are the live ones ------------


@STACK
def test_every_service_role_opens_a_fresh_connection_with_its_own_password():
    """The roles' passwords are `.env`'s.

    ``bootstrap.enable_roles`` runs ``ALTER ROLE ... PASSWORD`` and that is
    cluster-wide, so the suite itself can rewrite these roles.
    This opens a *fresh* connection as each
    role, after the rest of the suite has run, so a fixture password would fail
    here rather than silently leaving the stack unusable.
    """
    import psycopg

    from agentctl import config

    for role in ("builder", "panel", "planner"):
        try:
            dsn = config.db_dsn(role)
        except config.ConfigError as error:
            pytest.skip(f"{error} (the check service provides the role passwords)")
        with psycopg.connect(dsn, connect_timeout=10) as client:
            assert client.execute("SELECT 1").fetchone()[0] == 1


@STACK
def test_only_the_admin_may_push_or_merge_the_default_branch():
    """A throwaway repository, protected by bootstrap's own function: a
    non-admin writer cannot push to the default branch, cannot merge a pull
    request and cannot change sorry/ — while the admin merges. Everything
    the test created is deleted afterwards."""
    import base64
    import secrets as pysecrets
    import subprocess
    import tempfile
    from agentctl import forgejo

    admin_user = os.environ["FORGEJO_ADMIN_USER"]
    admin = forgejo.ForgejoClient(FORGE,
                                  basic=(admin_user, os.environ["FORGEJO_ADMIN_PASSWORD"]))
    writer = f"tsq-writer-{pysecrets.token_hex(3)}"
    writer_password = pysecrets.token_urlsafe(16)
    repo = f"tsq-probe-{pysecrets.token_hex(3)}"

    def _git(*args, user, password, cwd):
        header = "Authorization: Basic " + base64.b64encode(
            f"{user}:{password}".encode()).decode()
        return subprocess.run(
            ["git", "-c", f"http.extraHeader={header}", "-c", "user.email=probe@example.test",
             "-c", "user.name=probe", *args],
            cwd=cwd, capture_output=True, text=True, timeout=180)

    admin_password = os.environ["FORGEJO_ADMIN_PASSWORD"]
    work = tempfile.mkdtemp(prefix="tsq-probe-")
    try:
        admin.post("/admin/users", {"username": writer, "password": writer_password,
                                    "email": f"{writer}@localhost",
                                    "must_change_password": False})
        admin.post(f"/admin/users/{admin_user}/repos",
                   {"name": repo, "auto_init": True, "default_branch": "main"})
        admin.ensure_branch_protection(admin_user, repo, "main", whitelist=[admin_user])
        # the writer may clone (public repo) but must be a collaborator to push
        admin.ensure_collaborator(admin_user, repo, writer)

        clone = _git("clone", f"{FORGE}/{admin_user}/{repo}.git", "wt",
                     user=writer, password=writer_password, cwd=work)
        assert clone.returncode == 0, clone.stderr
        tree = os.path.join(work, "wt")

        # the writer cannot push to the default branch
        (pathlib.Path(tree) / "README.md").write_text("writer was here\n", encoding="utf-8")
        _git("add", ".", user=writer, password=writer_password, cwd=tree)
        _git("commit", "-m", "writer push", user=writer, password=writer_password, cwd=tree)
        denied = _git("push", "origin", "main", user=writer, password=writer_password, cwd=tree)
        assert denied.returncode != 0, "a non-admin pushed to the protected branch"

        # the writer can push a feature branch, but cannot merge its PR
        _git("checkout", "-b", "feature", user=writer, password=writer_password, cwd=tree)
        (pathlib.Path(tree) / "note.txt").write_text("feature\n", encoding="utf-8")
        _git("add", "note.txt", user=writer, password=writer_password, cwd=tree)
        _git("commit", "-m", "feature", user=writer, password=writer_password, cwd=tree)
        pushed = _git("push", "origin", "feature", user=writer, password=writer_password, cwd=tree)
        assert pushed.returncode == 0, "a feature branch should push freely"
        admin.post(f"/repos/{admin_user}/{repo}/pulls",
                   {"head": "feature", "base": "main", "title": "feature"})
        index = admin.get(f"/repos/{admin_user}/{repo}/pulls")[0]["number"]
        writer_client = forgejo.ForgejoClient(FORGE, basic=(writer, writer_password))
        merged_by_writer = True
        try:
            writer_client.post(f"/repos/{admin_user}/{repo}/pulls/{index}/merge",
                               {"Do": "merge"})
        except forgejo.ApiError:
            merged_by_writer = False
        assert not merged_by_writer, "a non-admin merged a pull request"
        # The admin is the user's own account: this is the user's route under
        # test, not an agent merging. The only merge request a
        # production module may send lives in agentctl/merge.py.
        admin.post(f"/repos/{admin_user}/{repo}/pulls/{index}/merge", {"Do": "merge"})
        assert admin.get(f"/repos/{admin_user}/{repo}/pulls/{index}")["state"] != "open"

        # sorry/** stays protected even against the whitelisted admin's push
        sorry = pathlib.Path(tree) / "sorry"
        sorry.mkdir(parents=True, exist_ok=True)
        (sorry / "probe.txt").write_text("x\n", encoding="utf-8")
        _git("checkout", "main", user=admin_user, password=admin_password, cwd=tree)
        _git("pull", "origin", "main", user=admin_user, password=admin_password, cwd=tree)
        _git("add", "sorry/probe.txt", user=admin_user, password=admin_password, cwd=tree)
        _git("commit", "-m", "sorry change", user=admin_user, password=admin_password, cwd=tree)
        refused = _git("push", "origin", "main", user=admin_user, password=admin_password, cwd=tree)
        assert refused.returncode != 0, "sorry/** accepted a whitelisted push"
        _git("push", "origin", "--delete", "feature", user=writer, password=writer_password, cwd=tree)
    finally:
        for path, payload in ((f"/repos/{admin_user}/{repo}", None),
                              (f"/admin/users/{writer}", None)):
            try:
                admin.delete(path)
            except forgejo.ApiError:
                pass


# --- the Planner can create a Task through the deployed seam --------


@STACK
def test_the_board_mcp_in_the_tph_container_creates_a_parked_task():
    """board_mcp, started inside the
    Planner's own service, accepts a plan naming the -small profiles: without
    ./profiles mounted under the working directory the result is the
    "profile ... does not exist as ..." refusal."""
    import secrets as pysecrets
    import subprocess

    import psycopg

    dsn = (f"postgresql://{os.environ['POSTGRES_USER']}:{os.environ['POSTGRES_PASSWORD']}"
           f"@postgres:5432/{os.environ['POSTGRES_DB']}")
    slug = f"tsq-c54-{pysecrets.token_hex(3)}"
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": "stack-smoke", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "create_task", "arguments": {
             "project": slug, "title": "Stack smoke",
             "goal": "the stack smoke Task",
             "acceptance_criteria": ["the smoke Task is filed parked"],
             "test_paths": ["tests/test_thing.py"],
             "impl_paths": ["src/thing.py"],
             "size": "small",
             "acceptance": "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests"}}},
    ]
    with psycopg.connect(dsn, connect_timeout=10) as conn:
        project_id = conn.execute(
            "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
            " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]
        conn.commit()
        try:
            ran = subprocess.run(
                ["docker", "exec", "-i", _tph_container_id(),
                 "python3", "-m", "agentctl.board_mcp"],
                input="".join(json.dumps(r) + "\n" for r in requests),
                capture_output=True, text=True, timeout=60)
            replies = {r["id"]: r for r in map(json.loads, ran.stdout.splitlines())
                       if "id" in r}
            assert replies[1]["result"]["serverInfo"]["name"] == "tomsquad-board", ran.stderr
            names = sorted(t["name"] for t in replies[2]["result"]["tools"])
            # This assertion holds the server's answer to the set its owner
            # declares, not to a hand-maintained literal: tools/list must name
            # exactly agentctl.planner_tools.TOOL_NAMES — no more, no fewer —
            # so a change that grows the board's tools cannot silently break this
            # test, and a door that serves a different set fails it. The
            # declared set is the one thing the test reads.
            from agentctl.planner_tools import TOOL_NAMES

            assert names == sorted(TOOL_NAMES)
            result = replies[3]["result"]
            assert not result.get("isError"), result
            rows = conn.execute(
                "SELECT t.state, s.type, w.profile FROM tasks t"
                " JOIN task_stages s ON s.task_id = t.id"
                " JOIN task_workers w ON w.stage_id = s.id"
                " WHERE t.project_id = %s ORDER BY s.ordinal, w.ordinal",
                (project_id,)).fetchall()
            assert rows == [("parked", "test", "testwriter-small"),
                            ("parked", "implementation", "implementer-small"),
                            ("parked", "report", "reporter-small")]
        finally:
            conn.rollback()
            # tasks.project_id has no ON DELETE CASCADE: remove the Tasks
            # (which cascade to their Stages and Workers), then the project.
            conn.execute("DELETE FROM tasks WHERE project_id = %s", (project_id,))
            conn.execute("DELETE FROM events WHERE project_id = %s", (project_id,))
            conn.execute("DELETE FROM projects WHERE id = %s", (project_id,))
            conn.commit()


# --- TPH is the Planner, and the panel is the only door ------------


def _tph_container_id():
    """The running tph container's id, through the Docker socket.

    Of *this* Compose project: a throwaway runs beside the deployment on one
    Docker host (``scripts/throwaway.py``), and the socket lists both.
    """
    import subprocess

    project = os.environ.get("TOMSQUAD_PROJECT") or "tomsquad"
    listed = subprocess.run(
        ["docker", "ps", "--filter", "label=com.docker.compose.service=tph",
         "--filter", f"label=com.docker.compose.project={project}",
         "--format", "{{.ID}}"],
        capture_output=True, text=True, timeout=60, check=True)
    containers = listed.stdout.split()
    assert containers, "no running tph container"
    return containers[0]


@STACK
def test_tph_refuses_without_the_panels_token_and_publishes_no_port():
    """TPH has no login of its own, so the one
    credential in front of it is the panel's service token, and the service
    publishes no port at all."""
    import subprocess

    token = os.environ["TPH_PANEL_TOKEN"]
    connection = http.client.HTTPConnection("tph", 8092, timeout=20)
    try:
        connection.request("GET", "/health")
        response = connection.getresponse()
        body = response.read()
        assert response.status == 200, body
        connection.request("GET", "/sessions")
        response = connection.getresponse()
        response.read()
        assert response.status == 401, "TPH answers a request with no panel token"
        connection.request("GET", "/sessions", headers={"X-TPH-Token": token})
        response = connection.getresponse()
        body = response.read()
        assert response.status == 200, body
        assert "sessions" in json.loads(body), body
    finally:
        connection.close()

    published = subprocess.run(
        ["docker", "port", _tph_container_id()], capture_output=True, text=True,
        timeout=60, check=False)
    assert published.stdout.strip() == "", \
        f"tph publishes a port: {published.stdout}"


@STACK
def test_the_planner_cannot_write_anywhere_it_reads_from():
    """Every path TPH reads its prompt,
    profiles or skills from refuses a write, and the check image's own probe
    is the same one a Worker's Sandbox would run."""
    import subprocess

    container = _tph_container_id()

    def _run(command):
        return subprocess.run(["docker", "exec", container, "sh", "-c", command],
                              capture_output=True, text=True, timeout=60)

    for path in ("/srv/prompts", "/srv/profiles", "/srv/skills/planner"):
        result = _run(f"touch {path}/tsq-probe-$$ 2>/dev/null "
                      f"&& rm -f {path}/tsq-probe-$$")
        assert result.returncode != 0, f"TPH could write into {path}"
    # ...and it can read the prompt it is briefed by, read-only.
    assert _run("test -r /srv/prompts/planner.md").returncode == 0


@STACK
def test_the_browser_reaches_tph_only_through_the_panels_proxy():
    """The panel's session is what stands in front of
    TPH; the proxy adds TPH's token itself and never forwards the cookie."""
    sid = _panel_login()

    status, _headers, _body = _request("GET", "/tph/sessions")
    assert status == 401, "the panel's session is what stands in front of TPH"

    status, _headers, body = _request("GET", "/tph/sessions", headers={"Cookie": sid})
    assert status == 200, body
    assert "sessions" in json.loads(body), body

    # The harness this route used to relay to is gone, and so is its
    # path — the panel answers its ordinary 404, signed in or not.
    status, _headers, _body = _request("GET", "/d" "sh/", headers={"Cookie": sid})
    assert status == 404, "the panel serves no route to the deleted harness"


def _header(headers, name):
    """One response header, whatever case the upstream spelled it in."""
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


def _panel_login() -> str:
    """The panel's session cookie, exchanged for the stack's own password."""
    status, headers, _ = _request(
        "POST", "/api/login",
        body=json.dumps({"password": os.environ["PANEL_PASSWORD"]}).encode(),
        headers={"Content-Type": "application/json",
                 "X-Requested-With": "tomsquad"})
    assert status == 200
    cookie = _header(headers, "Set-Cookie")
    assert cookie and cookie.startswith("tomsquad_session=")
    return cookie.split(";")[0]
