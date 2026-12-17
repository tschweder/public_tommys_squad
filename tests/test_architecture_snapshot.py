"""tests/test_architecture_snapshot.py — the Architecture Snapshot.

Two requirements, one module:

- An opted-in project names one Structurizr DSL workspace in its
  project file, and that file is a Protected Path for every Worker of every
  Task, so only the human changes it.
- The Scheduler records an Architecture Snapshot of each claimed
  Task's starting commit; a snapshot that is absent, refused, invalid or
  unavailable changes no claim, gate, retry, state or draft status.

The snapshot's five statuses are the tree's, not a model's: ``absent`` when the
workspace is not in the starting commit, ``refused`` when the pre-screen
names a directive, ``invalid`` when the sealed service answers the parser's own
message, ``unavailable`` when the service cannot be reached, and ``valid`` when
the normalised graph is recorded. The Scheduler records one row per claim, from
its own export of the starting commit — never a live tree and never a Sandbox.

Everything outside the Docker tier runs against a fake service on 127.0.0.1
(``http.server`` in a thread) and a fresh database; the invariant at the end is
proved with real Sandboxes, a fake model and an in-memory forge, exactly as
``tests/test_carry.py`` drives ``carry()``.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import (  # noqa: E402
    architecture, builder, carry, config, projects, queue,
)
from agentctl.agent.model import ModelClient  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import (  # noqa: E402,F401
    _git,
    _release_debug_sink,
    _remote_file,
    events,
    image,
    requires_docker,
    start_server,
)

REPO = Path(__file__).resolve().parent.parent

#: The one workspace path the project file names.
WORKSPACE = "docs/architecture/workspace.dsl"

#: The project file every loader test starts from.
PROJECT = """slug: tsq
owner: tsq-org
repo: tsq-target
default_branch: main
concurrency_limit: 1
worker_image: null
protected_paths: []
"""

#: A small valid workspace, the shape the facts probe parsed.
DSL = (
    'workspace "Demo" {\n'
    '  model {\n'
    '    user = person "User" "A user"\n'
    '    sys = softwareSystem "Demo System" "The system" {\n'
    '      web = container "Web" "The web app" "Python"\n'
    '      db = container "Database" "The store" "PostgreSQL"\n'
    '      web -> db "Reads and writes" "SQL"\n'
    '      properties {\n'
    '        "tomsquad.paths" "app/**, lib/*.py"\n'
    '      }\n'
    '    }\n'
    '    user -> sys "Uses" "HTTPS"\n'
    '  }\n'
    '}\n'
)

#: A workspace the pre-screen refuses by name, before any byte leaves.
REFUSED_DSL = 'workspace "W" {\n!script groovy {\n}\n}\n'

DSL_LIMIT_DSL = "// " + "x" * (architecture.DSL_LIMIT + 1)


def _write(root, rel: str, text: str) -> Path:
    path = Path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _project_file(tmp_path, text=PROJECT, name="tsq.yaml") -> Path:
    return _write(tmp_path, name, text)


# --- the fake service (the recorded envelope) -------------------------------


def _parsed_document() -> dict:
    return {
        "id": 1, "name": "Demo",
        "model": {
            "people": [{
                "id": 1, "name": "User", "description": "A user",
                "properties": {},
                "relationships": [{"id": 5, "description": "Uses",
                                   "technology": "HTTPS",
                                   "sourceId": 1, "destinationId": 2}],
            }],
            "softwareSystems": [{
                "id": 2, "name": "Demo System", "description": "The system",
                "properties": {"tomsquad.paths": "app/**, lib/*.py"},
                "relationships": [],
                "containers": [{
                    "id": 3, "name": "Web", "technology": "Python",
                    "description": "The web app", "properties": {},
                    "relationships": [{"id": 6, "description": "Reads and writes",
                                       "technology": "SQL",
                                       "sourceId": 3, "destinationId": 4}],
                }, {
                    "id": 4, "name": "Database", "technology": "PostgreSQL",
                    "description": "The store", "properties": {},
                    "relationships": [],
                }],
            }],
        },
    }


def tool_reply(text, *, is_error=False) -> dict:
    return {"jsonrpc": "2.0", "id": 1,
            "result": {"content": [{"type": "text", "text": text}],
                       "isError": is_error}}


def parsed_reply() -> dict:
    return tool_reply(json.dumps(_parsed_document()))


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):  # noqa: N802 — http.server's own spelling
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        self.server.requests.append(json.loads(raw.decode("utf-8")))
        body = json.dumps(self.server.plan(self.server.requests[-1])).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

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


def _base_url(httpd) -> str:
    return f"http://127.0.0.1:{httpd.server_address[1]}/mcp"


def client_for(httpd, timeout=architecture.TIMEOUT) -> architecture.Client:
    return architecture.Client(base_url=_base_url(httpd), timeout=timeout)


def always(reply):
    return lambda record: reply


# --- the project file's opt-in ---------------------------


def test_the_architecture_section_opts_a_project_in(tmp_path):
    text = PROJECT + "architecture:\n  enabled: true\n  path: docs/architecture/workspace.dsl\n"
    project = projects.load_project(_project_file(tmp_path, text))
    assert "architecture" in projects.PROJECT_KEYS
    assert project["architecture"] == {
        "enabled": True, "path": "docs/architecture/workspace.dsl"}


def test_a_missing_architecture_section_means_disabled(tmp_path):
    project = projects.load_project(_project_file(tmp_path))
    assert project["architecture"] == {"enabled": False, "path": None}


@pytest.mark.parametrize("section,needle", [
    ("architecture:\n  enabled: true\n", "path"),
    ('architecture:\n  enabled: true\n  path: "/abs/workspace.dsl"\n', "path"),
    ('architecture:\n  enabled: true\n  path: "../escape.dsl"\n', "path"),
    ('architecture:\n  enabled: true\n  path: "a/../b.dsl"\n', "path"),
    ("architecture:\n  enabled: true\n  path: docs/workspace.dsl\n  view: context\n", "view"),
    ("architecture: yes\n", "architecture"),
    ('architecture:\n  enabled: "yes"\n  path: docs/workspace.dsl\n', "enabled"),
])
def test_load_project_refuses_a_bad_architecture_section(tmp_path, section, needle):
    with pytest.raises(ValueError) as excinfo:
        projects.load_project(_project_file(tmp_path, PROJECT + section))
    assert needle in str(excinfo.value)


def test_protected_paths_includes_the_workspace_only_when_enabled(tmp_path):
    text = PROJECT + "architecture:\n  enabled: true\n  path: docs/architecture/workspace.dsl\n"
    enabled = projects.load_project(_project_file(tmp_path, text))
    disabled = projects.load_project(_project_file(tmp_path))

    assert WORKSPACE in projects.protected_paths(enabled)
    assert WORKSPACE not in projects.protected_paths(disabled)
    # the defaults are untouched in both directions
    assert projects.DEFAULT_PROTECTED_PATHS[0] in projects.protected_paths(enabled)


def test_sync_projects_caches_the_opt_in_and_the_protected_path(conn, tmp_path):
    text = PROJECT + "architecture:\n  enabled: true\n  path: docs/architecture/workspace.dsl\n"
    enabled = projects.load_project(_project_file(tmp_path, text))
    other = (PROJECT.replace("slug: tsq", "slug: other")
             .replace("repo: tsq-target", "repo: other-target"))
    disabled = projects.load_project(_project_file(tmp_path, other, name="other.yaml"))

    projects.sync_projects(conn, [enabled, disabled])
    rows = {
        slug: (arch_enabled, arch_path, list(protected or ()))
        for slug, arch_enabled, arch_path, protected in conn.execute(
            "SELECT slug, architecture_enabled, architecture_path, protected_paths"
            " FROM projects ORDER BY slug").fetchall()
    }
    assert rows["tsq"] == (True, WORKSPACE, [WORKSPACE])
    assert rows["other"] == (False, None, [])


# --- the migration ---------------------------------------

ARCH_COLUMNS = {"id", "project_id", "task_id", "epoch", "commit_sha",
                "dsl_sha256", "status", "graph", "errors", "created_at"}

ARCH_STATUSES = ("valid", "invalid", "refused", "absent", "unavailable")


def _columns(conn, table) -> set:
    return {row[0] for row in conn.execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = 'public' AND table_name = %s", (table,)).fetchall()}


def _seed(conn, slug="arch") -> tuple:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, 'a task', 'acceptance', 'tommy', 'parked') RETURNING id",
        (project_id,)).fetchone()[0]
    conn.commit()
    return project_id, task_id


def _insert(conn, project_id, task_id, status):
    return conn.execute(
        "INSERT INTO architecture_snapshots (project_id, task_id, epoch, commit_sha,"
        " status) VALUES (%s, %s, 1, 'deadbeef', %s) RETURNING id",
        (project_id, task_id, status)).fetchone()[0]


def test_the_snapshot_table_has_exactly_the_contracted_columns(conn):
    assert _columns(conn, "architecture_snapshots") == ARCH_COLUMNS


def test_only_the_contracted_columns_are_nullable(conn):
    """``task_id`` and ``epoch`` since 0062: a default-branch snapshot has no Task."""
    nullable = {row[0]: row[1] for row in conn.execute(
        "SELECT column_name, is_nullable FROM information_schema.columns"
        " WHERE table_name = 'architecture_snapshots'")}
    assert {name for name, value in nullable.items() if value == "YES"} == {
        "dsl_sha256", "graph", "errors", "task_id", "epoch"}


def test_the_status_is_exactly_the_five_words(conn):
    project_id, task_id = _seed(conn)
    for status in ARCH_STATUSES:
        _insert(conn, project_id, task_id, status)
    conn.commit()
    assert conn.execute("SELECT count(*) FROM architecture_snapshots").fetchone()[0] == 5
    with pytest.raises(psycopg.errors.CheckViolation):
        _insert(conn, project_id, task_id, "maybe")
    conn.rollback()


def test_the_graph_is_jsonb(conn):
    project_id, task_id = _seed(conn)
    snapshot_id = conn.execute(
        "INSERT INTO architecture_snapshots (project_id, task_id, epoch, commit_sha,"
        " status, graph) VALUES (%s, %s, 1, 'deadbeef', 'valid',"
        " '{\"elements\": [], \"relationships\": []}'::jsonb) RETURNING id",
        (project_id, task_id)).fetchone()[0]
    conn.commit()
    document = conn.execute(
        "SELECT graph FROM architecture_snapshots WHERE id = %s",
        (snapshot_id,)).fetchone()[0]
    assert document == {"elements": [], "relationships": []}


def test_the_builder_may_insert_and_select_and_may_never_change_a_row(conn):
    project_id, task_id = _seed(conn)
    conn.commit()
    conn.execute("SET ROLE tomsquad_builder")
    _insert(conn, project_id, task_id, "absent")
    conn.commit()
    assert conn.execute("SELECT count(*) FROM architecture_snapshots").fetchone()[0] == 1
    conn.commit()

    with pytest.raises(psycopg.Error):
        conn.execute("UPDATE architecture_snapshots SET errors = 'x'")
    conn.rollback()
    conn.execute("SET ROLE tomsquad_builder")
    with pytest.raises(psycopg.Error):
        conn.execute("DELETE FROM architecture_snapshots")
    conn.rollback()
    conn.execute("RESET ROLE")

    assert conn.execute("SELECT count(*) FROM architecture_snapshots").fetchone()[0] == 1


@pytest.mark.parametrize("role", ["tomsquad_panel", "tomsquad_planner"])
def test_the_panel_and_the_planner_may_only_select(conn, role):
    project_id, task_id = _seed(conn)
    _insert(conn, project_id, task_id, "valid")
    conn.commit()

    conn.execute(f"SET ROLE {role}")
    assert conn.execute("SELECT count(*) FROM architecture_snapshots").fetchone()[0] == 1
    conn.commit()

    for statement in (
        "INSERT INTO architecture_snapshots (project_id, task_id, epoch, commit_sha,"
        " status) VALUES (1, 1, 1, 'x', 'absent')",
        "UPDATE architecture_snapshots SET errors = 'x'",
        "DELETE FROM architecture_snapshots",
    ):
        with pytest.raises(psycopg.Error):
            conn.execute(statement)
        conn.rollback()
        conn.execute(f"SET ROLE {role}")
    conn.execute("RESET ROLE")

    assert conn.execute("SELECT count(*) FROM architecture_snapshots").fetchone()[0] == 1


# --- the snapshot at claim -----------------------------------------


def _facts(conn, project_id, task_id, *, base="deadbeef"):
    return carry._Facts(
        task={"id": task_id},
        project=SimpleNamespace(id=project_id),
        plan={}, correlation={"project": project_id, "task": task_id, "epoch": 7},
        connection=conn, database="db", base=base)


def _record(conn, project_id, task_id, tree, client=None, *, path=WORKSPACE):
    return carry._record_snapshot(
        conn, project_id=project_id, task_id=task_id, epoch=7,
        commit_sha="deadbeef", tree=tree,
        config={"enabled": True, "path": path}, client=client)


def test_a_disabled_project_records_no_row_and_calls_no_service(conn, fake, monkeypatch):
    project_id, task_id = _seed(conn)
    httpd = fake(always(parsed_reply()))
    monkeypatch.setenv("STRUCTURIZR_URL", _base_url(httpd))

    assert carry._snapshot(conn, _facts(conn, project_id, task_id), None) is None
    assert httpd.requests == []
    assert conn.execute("SELECT count(*) FROM architecture_snapshots").fetchone()[0] == 0


def test_a_missing_workspace_is_absent(conn, tmp_path, fake):
    project_id, task_id = _seed(conn)
    httpd = fake(always(parsed_reply()))
    record = _record(conn, project_id, task_id, tmp_path, client_for(httpd))

    assert record["status"] == "absent"
    assert record["dsl_sha256"] is None
    assert record["graph"] is None
    assert WORKSPACE in record["errors"]
    assert httpd.requests == []
    assert conn.execute("SELECT status FROM architecture_snapshots").fetchone()[0] == "absent"


def test_a_refused_directive_is_refused_with_its_name(conn, tmp_path, fake):
    project_id, task_id = _seed(conn)
    _write(tmp_path, WORKSPACE, REFUSED_DSL)
    httpd = fake(always(parsed_reply()))
    record = _record(conn, project_id, task_id, tmp_path, client_for(httpd))

    assert record["status"] == "refused"
    assert "!script" in record["errors"]
    assert record["graph"] is None
    assert httpd.requests == []
    assert record["dsl_sha256"] == hashlib.sha256(REFUSED_DSL.encode()).hexdigest()


def test_oversized_dsl_is_refused_before_any_byte_leaves(conn, tmp_path, fake):
    project_id, task_id = _seed(conn)
    _write(tmp_path, WORKSPACE, DSL_LIMIT_DSL)
    httpd = fake(always(parsed_reply()))
    record = _record(conn, project_id, task_id, tmp_path, client_for(httpd))

    assert record["status"] == "refused"
    assert "DSL_LIMIT" in record["errors"]
    assert httpd.requests == []


def test_an_invalid_workspace_is_invalid_with_the_parser_message(conn, tmp_path, fake):
    project_id, task_id = _seed(conn)
    _write(tmp_path, WORKSPACE, DSL)
    message = "Expected: person <name> [description] [tags] at line 3: a = person"
    httpd = fake(always(tool_reply(message)))
    record = _record(conn, project_id, task_id, tmp_path, client_for(httpd))

    assert record["status"] == "invalid"
    assert record["errors"] == message
    assert record["graph"] is None
    assert len(httpd.requests) == 1
    assert record["dsl_sha256"] == hashlib.sha256(DSL.encode()).hexdigest()


def test_a_service_that_is_down_is_unavailable(conn, tmp_path):
    project_id, task_id = _seed(conn)
    _write(tmp_path, WORKSPACE, DSL)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    client = architecture.Client(base_url=f"http://127.0.0.1:{port}/mcp", timeout=2)
    record = _record(conn, project_id, task_id, tmp_path, client)

    assert record["status"] == "unavailable"
    assert "unreachable" in record["errors"]
    assert record["graph"] is None


def test_a_valid_workspace_records_the_graph_and_the_hash(conn, tmp_path, fake):
    project_id, task_id = _seed(conn)
    _write(tmp_path, WORKSPACE, DSL)
    httpd = fake(always(parsed_reply()))
    record = _record(conn, project_id, task_id, tmp_path, client_for(httpd))

    assert record["status"] == "valid"
    assert record["errors"] is None
    assert record["dsl_sha256"] == hashlib.sha256(DSL.encode()).hexdigest()
    names = {element["name"] for element in record["graph"]["elements"]}
    assert names == {"User", "Demo System", "Web", "Database"}
    stored = conn.execute("SELECT status, graph FROM architecture_snapshots").fetchone()
    assert stored[0] == "valid"
    assert {element["name"] for element in stored[1]["elements"]} == names


def test_each_call_records_exactly_one_insert_only_row(conn, tmp_path, fake):
    project_id, task_id = _seed(conn)
    _write(tmp_path, WORKSPACE, DSL)
    httpd = fake(always(parsed_reply()))
    for _ in range(3):
        _record(conn, project_id, task_id, tmp_path, client_for(httpd))
    assert conn.execute("SELECT count(*) FROM architecture_snapshots").fetchone()[0] == 3


def test_the_snapshot_is_emitted_with_its_status(conn, tmp_path, fake, events):
    project_id, task_id = _seed(conn)
    _write(tmp_path, WORKSPACE, DSL)
    httpd = fake(always(parsed_reply()))
    _record(conn, project_id, task_id, tmp_path, client_for(httpd))

    emitted = [(component, fields) for component, kind, fields in events
               if kind == "architecture.snapshot"]
    assert len(emitted) == 1
    component, fields = emitted[0]
    assert component == "architecture"
    assert fields["status"] == "valid"
    assert fields["task"] == task_id


def test_a_snapshot_failure_never_raises_into_carry(conn, tmp_path, monkeypatch, events):
    project_id, task_id = _seed(conn)
    conn.execute("UPDATE projects SET architecture_enabled = true, architecture_path = %s"
                 " WHERE id = %s", (WORKSPACE, project_id))
    conn.commit()

    class _Tree:
        def __enter__(self):
            return tmp_path

        def __exit__(self, *exc):
            return None

    monkeypatch.setattr(carry, "_tree", lambda checkout, ref: _Tree())

    def explode(*args, **kwargs):
        raise RuntimeError("the snapshot is broken")

    monkeypatch.setattr(carry, "_record_snapshot", explode)
    assert carry._snapshot(conn, _facts(conn, project_id, task_id), None) is None
    assert any(kind == "scheduler.snapshot_error" for _, kind, _ in events)


# --- the invariant, with real Sandboxes --------------------

OWNER = "tommy"
REPO_NAME = "arch-demo"
DEFAULT_BRANCH = "main"

ACCEPTANCE = "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT tests"

TEST_PATH = "tests/test_add.py"
TEST_SOURCE = ("def test_add():\n"
               "    import add\n"
               "    assert add.add(1, 2) == 3\n")
IMPL_PATH = "add.py"
IMPL_SOURCE = "def add(a, b):\n    return a + b\n"
NOTE = "Added add() and the test that covers it.\n"

STAGES = [
    {"type": "test",
     "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": [IMPL_PATH]}]},
    {"type": "report",
     "workers": [{"profile": "reporter", "paths": []}]},
]

#: The same plan, with the implementation Worker owning the directory the
#: workspace lives in: only the protected-path rule can refuse it then.
ARCH_STAGES = [
    {"type": "test",
     "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     # `add.py` is the module the test imports: the red/green matrix stubs
     # only what an implementation Worker's paths may hold.
     "workers": [{"profile": "implementer-small", "paths": ["docs/**", "add.py"]}]},
    {"type": "report",
     "workers": [{"profile": "reporter", "paths": []}]},
]


@pytest.fixture
def forge_root(tmp_path):
    """``<root>/<owner>/<repo>.git``, seeded with a README."""
    root = tmp_path / "forge"
    remote = root / OWNER / f"{REPO_NAME}.git"
    remote.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "--bare", "-b", DEFAULT_BRANCH, str(remote)],
                   capture_output=True, check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(remote), str(seed)],
                   capture_output=True, check=True)
    (seed / "README.md").write_text("hello\n", encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed",
         "commit", "-m", "seed", cwd=seed)
    _git("push", "origin", DEFAULT_BRANCH, cwd=seed)
    return root


def _commit_to_main(forge_root, files: dict, *, remove=()) -> None:
    """One commit on the default branch, the base every new Task starts from."""
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    work = Path(tempfile.mkdtemp(prefix="tsq-arch-seed-"))
    subprocess.run(["git", "clone", str(remote), str(work)],
                   capture_output=True, check=True)
    for path in remove:
        target = work / path
        if target.exists():
            target.unlink()
    for path, text in files.items():
        _write(work, path, text)
    _git("add", "-A", cwd=work)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed",
         "commit", "--allow-empty", "-m", "seed the architecture", cwd=work)
    _git("push", "origin", DEFAULT_BRANCH, cwd=work)


class FakeForgejo:
    """An in-memory ``ForgejoClient``; the point is the pull request it opens."""

    def __init__(self):
        self.pulls = []
        self.created = []

    def find_open_pull(self, owner, repo, head):
        return None

    def create_pull(self, owner, repo, *, base, head, title, body):
        number = len(self.pulls) + 1
        pull = {"number": number, "state": "open", "title": title, "body": body,
                "head": {"ref": head}, "base": {"ref": base},
                "html_url": f"http://forge.test/{owner}/{repo}/pulls/{number}"}
        self.pulls.append(pull)
        self.created.append(pull)
        return pull

    def edit_pull(self, owner, repo, number, **fields):
        return self.pulls[number - 1]

    def get_pull(self, owner, repo, number):
        return self.pulls[number - 1]


def _responder(files, reads=None):
    """A scripted Worker: read what it rewrites, write ``files[stage]``, stop.

    The builder refuses an overwrite of a file the Worker has not read, so a Stage that
    rewrites a file the starting tree already holds reads it in its first turn.
    """
    reads = reads or {}

    def respond(request):
        messages = request.get("messages") or []
        stage = _stage_of(messages)
        used = sum(1 for message in messages if message.get("role") == "tool")
        wanted = reads.get(stage) or []
        if used < len(wanted):
            return {"tool_calls": [{"name": "read_file",
                                    "arguments": {"path": path}}
                                   for path in wanted]}
        if used > len(wanted):
            return {"content": "done"}
        writes = files.get(stage) or []
        if not writes:
            return {"content": "nothing to do"}
        return {"tool_calls": [{"name": "write_file",
                                "arguments": {"path": path, "content": content}}
                               for path, content in writes]}
    return respond


def _stage_of(messages):
    for message in messages:
        if message.get("role") != "user":
            continue
        text = message.get("content") or ""
        if "Your tests must fail now" in text:
            return "test"
        if "Make the tests pass without changing them" in text:
            return "implementation"
        if ".tomsquad/facts.md" in text:
            return "report"
    return None


@pytest.fixture
def model_server():
    servers = []

    def start(files, reads=None):
        fake = FakeModel(_responder(files, reads=reads))
        url = fake.start()
        servers.append(fake)
        return fake, url

    yield start
    for fake in servers:
        fake.stop()


def _make_project(conn, *, enabled=False, path=None, slug="demo"):
    projects.sync_projects(conn, [{
        "slug": slug, "owner": OWNER, "repo": REPO_NAME,
        "default_branch": DEFAULT_BRANCH, "concurrency_limit": 1,
        "worker_image": None, "protected_paths": [],
        "docs": {"enabled": False, "directory": "docs"},
        "architecture": {"enabled": enabled, "path": path},
    }])
    return conn.execute("SELECT id FROM projects WHERE slug = %s", (slug,)).fetchone()[0]


def _project_row(conn, project_id):
    row = conn.execute(
        "SELECT id, slug, owner, repo, default_branch, concurrency_limit,"
        " worker_image, protected_paths FROM projects WHERE id = %s",
        (project_id,)).fetchone()
    return builder.Project(id=row[0], slug=row[1], owner=row[2], repo=row[3],
                           default_branch=row[4], concurrency_limit=row[5],
                           worker_image=row[6], protected_paths=tuple(row[7] or ()))


def _task(conn, slug="demo", *, stages=None) -> int:
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task(%s, 'add a function', 'a goal', %s,"
        " %s::jsonb, 0, 'planner')",
        (slug, ACCEPTANCE, json.dumps(stages or STAGES))).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    return task_id


def _deps(forge_root, tmp_path, model_url, forge):
    return carry.Deps(
        engine=config.EngineSettings(),
        forge=forge,
        model=ModelClient(config.ModelSettings(
            base_url=model_url, model_id="fake-model", api_key=None)),
        model_id="fake-model",
        git_user="tomsquad-bot",
        git_token="bot-token",
        forge_url=str(forge_root),
        root=tmp_path / "checkouts",
        paused=lambda project_id: False,
        clock=time.monotonic,
    )


def _green() -> dict:
    return {"test": [(TEST_PATH, TEST_SOURCE)],
            "implementation": [(IMPL_PATH, IMPL_SOURCE)],
            "report": [(".tomsquad/note.md", NOTE)]}


def _state(conn, task_id) -> str:
    return conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()[0]


@requires_docker
def test_every_snapshot_status_leaves_the_run_identical_to_a_disabled_project(
        conn, forge_root, tmp_path, image, model_server, events, monkeypatch):
    """A snapshot decides nothing. All five statuses, one baseline.

    The signature is the Task's own record: its transition sequence, every
    gate verdict in order, the number of attempts, the final state and whether
    its pull request is a draft. A run whose snapshot is absent, refused,
    invalid or unavailable must produce exactly the baseline's.
    """
    project_id = _make_project(conn)
    project = _project_row(conn, project_id)
    _, model_url = model_server(_green())
    forge = FakeForgejo()
    deps = _deps(forge_root, tmp_path, model_url, forge)

    valid = None
    invalid = None
    closed_port = None
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]

    def one(*, enabled, path, files, remove, workspace_url):
        _commit_to_main(forge_root, files, remove=remove)
        conn.execute(
            "UPDATE projects SET architecture_enabled = %s, architecture_path = %s"
            " WHERE id = %s", (enabled, path, project_id))
        conn.commit()
        monkeypatch.setenv("STRUCTURIZR_URL",
                           workspace_url or f"http://127.0.0.1:{closed_port}/mcp")
        task_id = _task(conn)
        first_event, first_pull = len(events), len(forge.created)
        claim = queue.claim(conn, project_id, "tester-1", 300, 1)
        outcome = carry.carry(conn, claim, project, deps)

        gates = [(fields.get("position"), fields.get("gate"), fields.get("passed"))
                 for _, kind, fields in events[first_event:]
                 if kind == "scheduler.gate"]
        transitions = [(fields.get("from"), fields.get("to"))
                       for _, kind, fields in events[first_event:]
                       if kind == "task.transition" and fields.get("task") == task_id]
        attempts = conn.execute(
            "SELECT count(*) FROM attempts WHERE task_id = %s AND epoch = %s",
            (task_id, claim.epoch)).fetchone()[0]
        pull = forge.created[first_pull]
        return {"outcome": outcome, "transitions": transitions, "gates": gates,
                "attempts": attempts, "state": _state(conn, task_id),
                "draft": pull["title"].startswith("WIP: ")}

    baseline = one(enabled=False, path=None, files={}, remove=(WORKSPACE,),
                   workspace_url=None)

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
    httpd_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    httpd_server.requests = []
    # The valid model covers every file the Task adds: a model that does not
    # runs the Model Worker after the implementation, which is that Worker's
    # business (tests/test_model_worker.py) and not the snapshot's status.
    covering = _parsed_document()
    covering["model"]["softwareSystems"][0]["properties"]["tomsquad.paths"] = "**"
    httpd_server.plan = always(tool_reply(json.dumps(covering)))
    start_server(httpd_server)
    invalid_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    invalid_server.requests = []
    invalid_server.plan = always(tool_reply("Expected: something at line 1: x"))
    start_server(invalid_server)
    try:
        statuses = [
            one(enabled=True, path=WORKSPACE, files={}, remove=(WORKSPACE,),
                workspace_url=_base_url(httpd_server)),
            one(enabled=True, path=WORKSPACE, files={WORKSPACE: REFUSED_DSL},
                remove=(), workspace_url=_base_url(httpd_server)),
            one(enabled=True, path=WORKSPACE, files={WORKSPACE: DSL}, remove=(),
                workspace_url=_base_url(invalid_server)),
            one(enabled=True, path=WORKSPACE, files={WORKSPACE: DSL}, remove=(),
                workspace_url=f"http://127.0.0.1:{closed_port}/mcp"),
            one(enabled=True, path=WORKSPACE, files={WORKSPACE: DSL}, remove=(),
                workspace_url=_base_url(httpd_server)),
        ]
    finally:
        for server in (httpd_server, invalid_server):
            server.shutdown()
            server.server_close()

    for signature in statuses:
        assert signature == baseline

    rows = conn.execute(
        "SELECT status FROM architecture_snapshots ORDER BY id").fetchall()
    assert [row[0] for row in rows] == [
        "absent", "refused", "invalid", "unavailable", "valid"]


@requires_docker
def test_an_implementation_worker_may_not_change_the_workspace(
        conn, forge_root, tmp_path, image, model_server):
    """The workspace is a Protected Path for every Worker.

    The implementation Worker owns ``docs/**``, so its change is inside its own
    paths; only the protected-path rule can refuse it.
    """
    project_id = _make_project(conn, enabled=True, path=WORKSPACE)
    project = _project_row(conn, project_id)
    assert WORKSPACE in project.protected_paths
    _commit_to_main(forge_root, {WORKSPACE: DSL})
    _, model_url = model_server({
        "test": [(TEST_PATH, TEST_SOURCE)],
        "implementation": [(WORKSPACE, DSL.replace("Demo System", "Renamed"))],
        "report": [(".tomsquad/note.md", NOTE)],
    }, reads={"implementation": [WORKSPACE]})
    forge = FakeForgejo()
    deps = _deps(forge_root, tmp_path, model_url, forge)
    task_id = _task(conn, stages=ARCH_STAGES)

    assert carry.carry(conn, queue.claim(conn, project_id, "tester-1", 300, 1),
                       project, deps) == "failed"

    reason = conn.execute("SELECT failure_reason FROM tasks WHERE id = %s",
                          (task_id,)).fetchone()[0]
    assert WORKSPACE in reason
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    assert _remote_file(remote, f"task/{task_id}", WORKSPACE) == DSL
    assert "Renamed" not in (_remote_file(remote, f"task/{task_id}", WORKSPACE) or "")
