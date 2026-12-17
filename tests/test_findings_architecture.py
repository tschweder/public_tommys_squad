"""tests/test_findings_architecture.py — the two advisory architecture Findings.

Two rules join the list of advisory Findings:

- ``architecture-invalid`` — the model at the Task's tree is not valid. It reads
  the recorded Architecture Snapshot, never the Worker's tree, which
  cannot change the protected model anyway.
- ``architecture-unmapped`` — a file the attempt added is under no element's
  ``tomsquad.paths``.

``findings.scan_architecture`` is pure: a change list and the execution's
snapshot in, a list of findings out. Neither rule decides anything — the
verdict, the retry count, the Task's state and the pull request's draft flag are
the same with them and without them. A project that has not
opted in gets neither.

The rule tests build snapshots by hand and need nothing but a temporary
directory. The last section drives the real ``carry`` through real Sandboxes and
is skipped unless ``TOMSQUAD_DOCKER == "1"``, which the check service sets.
"""

from __future__ import annotations

import http.server
import json
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import (  # noqa: E402
    architecture, briefing, builder, carry, config, findings, projects, queue,
    reports,
)
from agentctl.agent.model import ModelClient  # noqa: E402
from agentctl.profiles import select_by_name  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import (  # noqa: E402,F401
    _git, events, image, requires_docker, start_server,
)

REPO = Path(__file__).resolve().parent.parent

#: The one workspace path an opted-in project names.
WORKSPACE = "docs/architecture/workspace.dsl"

HEADING = "Findings — advisory (they change no verdict):"

# --- the snapshots the rule tests read ------------------------------------------


def _element(name, paths, *, kind="softwareSystem", technology=""):
    """One flattened C4 element, mapped to code by ``tomsquad.paths``."""
    return architecture.Element(id=name, kind=kind, name=name,
                                technology=technology, description="",
                                parent=None, paths=tuple(paths))


def _graph(*elements) -> dict:
    """A normalised graph's JSON document, the shape the snapshot row holds."""
    return architecture.Graph(tuple(elements), ()).to_json()


def _snapshot(status, *, graph=None, errors=None, path=WORKSPACE) -> dict:
    """The snapshot record stored on the facts, as carry returns it."""
    return {"id": 1, "status": status, "commit_sha": "deadbeef",
            "dsl_sha256": "a" * 64, "graph": graph, "errors": errors,
            "path": path}


# --- architecture-invalid -------------------------------------------------------


def test_a_project_without_a_model_gets_no_architecture_findings():
    """No snapshot at all — the project has not opted in."""
    assert findings.scan_architecture([("A", "add.py")], None) == []
    assert findings.scan_architecture([("A", "add.py")], {}) == []


@pytest.mark.parametrize("status", ["invalid", "refused", "unavailable"])
def test_a_broken_model_is_one_architecture_invalid_finding(status):
    errors = "Expected: person <name> [description] [tags] at line 3: a = person\nsecond line"
    found = findings.scan_architecture([("A", "add.py")],
                                      _snapshot(status, errors=errors))

    assert len(found) == 1
    assert found[0].rule == findings.RULE_ARCH_INVALID
    assert found[0].path == WORKSPACE
    # the detail names the status and the first error line, never the rest
    assert status in found[0].text
    assert "Expected: person <name> [description] [tags] at line 3: a = person" \
        in found[0].text
    assert "second line" not in found[0].text


def test_a_broken_model_is_one_finding_however_many_files_moved():
    found = findings.scan_architecture(
        [("A", "one.py"), ("A", "two.py"), ("M", "three.py")],
        _snapshot("invalid", errors="the parser said no"))
    assert [finding.rule for finding in found] == [findings.RULE_ARCH_INVALID]


def test_a_missing_model_file_is_architecture_invalid():
    """``absent`` is a status of an opted-in project, not "not opted in"."""
    found = findings.scan_architecture(
        [], _snapshot("absent", errors=f"{WORKSPACE} is not in the starting commit"))
    assert len(found) == 1
    assert found[0].rule == findings.RULE_ARCH_INVALID
    assert found[0].path == WORKSPACE
    assert "missing" in found[0].text


# --- architecture-unmapped ------------------------------------------------------


def test_each_added_file_no_element_covers_is_unmapped():
    graph = _graph(_element("API", ["app/**"]), _element("Lib", ["lib/*.py"]))
    changes = [("A", "app/new.py"), ("A", "other/thing.py"), ("A", "lib/one.py")]

    found = findings.scan_architecture(changes, _snapshot("valid", graph=graph))

    assert [finding.rule for finding in found] == [findings.RULE_ARCH_UNMAPPED]
    assert found[0].path == "other/thing.py"


def test_modified_and_deleted_files_are_never_unmapped():
    graph = _graph(_element("API", ["app/**"]))
    changes = [("M", "other/thing.py"), ("D", "other/gone.py"),
               ("M", "app/one.py")]

    assert findings.scan_architecture(changes, _snapshot("valid", graph=graph)) == []


def test_a_test_file_the_model_does_not_cover_is_still_unmapped():
    """The rule is about the model, not the kind of file that moved."""
    graph = _graph(_element("API", ["app/**"]))

    found = findings.scan_architecture([("A", "tests/test_new.py")],
                                       _snapshot("valid", graph=graph))

    assert [finding.rule for finding in found] == [findings.RULE_ARCH_UNMAPPED]
    assert found[0].path == "tests/test_new.py"


def test_a_valid_model_that_covers_everything_new_is_silent():
    graph = _graph(_element("API", ["app/**"]), _element("Tests", ["tests/**"]))
    changes = [("A", "app/new.py"), ("A", "tests/test_new.py")]

    assert findings.scan_architecture(changes, _snapshot("valid", graph=graph)) == []


def test_the_scan_is_deterministic():
    graph = _graph(_element("API", ["app/**"]))
    changes = [("A", "one.py"), ("A", "two.py")]

    first = findings.scan_architecture(changes, _snapshot("valid", graph=graph))
    second = findings.scan_architecture(changes, _snapshot("valid", graph=graph))
    assert first == second
    assert [finding.path for finding in first] == ["one.py", "two.py"]


# --- the join: the existing rules, in the existing order, then these two --------


def test_the_architecture_findings_join_after_the_diff_findings(monkeypatch, tmp_path):
    """``carry._scan_findings`` appends them; it never reorders the diff rules."""
    base, head = tmp_path / "base", tmp_path / "head"
    base.mkdir()
    head.mkdir()
    (base / "lib.py").write_text(
        "def check(a):\n    assert a is not None\n    return a\n", encoding="utf-8")
    (head / "lib.py").write_text("def check(a):\n    return a\n", encoding="utf-8")
    (head / "new.py").write_text("x = 1\n", encoding="utf-8")
    directories = {"base": base, "head": head}

    @contextmanager
    def tree(checkout, ref):
        yield directories[ref]

    monkeypatch.setattr(carry, "_tree", tree)
    monkeypatch.setattr(carry, "_frozen", lambda facts: {})

    run = carry._Run(
        stage={"type": "implementation", "ordinal": 2},
        worker={"ordinal": 1}, profile={"name": "implementer-small"},
        attempt_id=1, start="base", head_sha="head",
        changes=[("M", "lib.py"), ("A", "new.py")])
    facts = SimpleNamespace(
        correlation={"project": 1, "task": 2, "epoch": 1},
        snapshot=_snapshot("valid", graph=_graph(_element("API", ["app/**"]))))

    carry._scan_findings(None, facts, run)

    assert [finding.rule for finding in run.findings] == [
        findings.RULE_ASSERTION_REMOVED, findings.RULE_ARCH_UNMAPPED]


def test_a_snapshot_that_is_not_there_joins_nothing(monkeypatch, tmp_path):
    base, head = tmp_path / "base", tmp_path / "head"
    base.mkdir()
    head.mkdir()
    (head / "new.py").write_text("x = 1\n", encoding="utf-8")
    directories = {"base": base, "head": head}

    @contextmanager
    def tree(checkout, ref):
        yield directories[ref]

    monkeypatch.setattr(carry, "_tree", tree)
    monkeypatch.setattr(carry, "_frozen", lambda facts: {})

    run = carry._Run(stage={"type": "implementation", "ordinal": 2},
                     worker={"ordinal": 1}, profile={"name": "implementer-small"},
                     attempt_id=1, start="base", head_sha="head",
                     changes=[("A", "new.py")])
    carry._scan_findings(None, SimpleNamespace(correlation={}, snapshot=None), run)

    assert run.findings == ()


# --- the pull request body: the heading, and the order --------------------------


def test_the_pull_request_body_lists_architecture_findings_after_the_existing_rules():
    existing = {"rule": findings.RULE_STUB_BODY, "path": "add.py", "line": 6,
                "text": "pass"}
    (unmapped,) = findings.scan_architecture(
        [("A", "other/thing.py")], _snapshot("valid", graph=_graph()))
    broken = findings.scan_architecture([("A", "add.py")],
                                        _snapshot("invalid", errors="no"))

    body = reports.success_report({
        "task_id": 7, "task_title": "Add the thing",
        "findings": [existing, *(finding.as_dict() for finding in broken),
                     unmapped.as_dict()]})

    assert HEADING in body
    assert body.index(f"- {findings.RULE_STUB_BODY}: add.py:6") < \
        body.index(f"- {findings.RULE_ARCH_INVALID}: {WORKSPACE}:") < \
        body.index(f"- {findings.RULE_ARCH_UNMAPPED}: other/thing.py:")


# --- architecture-orphaned, the element a change removed ------------------------


def test_a_deleted_file_an_element_covers_is_orphaned():
    graph = _graph(_element("API", ["app/**"]), _element("Lib", ["lib/*.py"]))
    changes = [("D", "app/gone.py")]

    found = findings.scan_architecture(changes, _snapshot("valid", graph=graph))

    assert [finding.rule for finding in found] == [findings.RULE_ARCH_ORPHANED]
    assert found[0].path == "app/gone.py"
    assert found[0].line == 0


def test_a_deleted_file_no_element_covers_is_not_orphaned():
    """The rule is about the model, not about deletion: a file no element ever
    mapped was never the model's, so removing it orphans nothing."""
    graph = _graph(_element("API", ["app/**"]))
    changes = [("D", "other/gone.py"), ("D", "tests/test_gone.py")]

    assert findings.scan_architecture(changes, _snapshot("valid", graph=graph)) == []


def test_a_modified_mapped_file_is_not_orphaned():
    """The rule reads the change's own status: editing mapped code is not losing it,
    and firing here would fire on nearly every attempt."""
    graph = _graph(_element("API", ["app/**"]))
    changes = [("M", "app/one.py"), ("M", "other/thing.py")]

    assert findings.scan_architecture(changes, _snapshot("valid", graph=graph)) == []


def test_an_added_file_is_unmapped_and_never_orphaned():
    graph = _graph(_element("API", ["app/**"]))
    changes = [("A", "other/new.py"), ("A", "app/new.py")]

    found = findings.scan_architecture(changes, _snapshot("valid", graph=graph))

    assert [finding.rule for finding in found] == [findings.RULE_ARCH_UNMAPPED]
    assert found[0].path == "other/new.py"


def test_both_rules_keep_the_change_lists_own_order():
    graph = _graph(_element("API", ["app/**"]))
    changes = [("D", "app/gone.py"), ("M", "app/edited.py"),
               ("A", "other/new.py")]

    found = findings.scan_architecture(changes, _snapshot("valid", graph=graph))

    assert [(finding.rule, finding.path) for finding in found] == [
        (findings.RULE_ARCH_ORPHANED, "app/gone.py"),
        (findings.RULE_ARCH_UNMAPPED, "other/new.py")]


def test_a_move_is_a_deletion_and_an_addition():
    """``changes()`` has no rename detection, and this rule reads its own status:
    the old path is orphaned, the new one is unmapped when no element covers it."""
    graph = _graph(_element("API", ["app/**"]))
    changes = [("D", "app/moved.py"), ("A", "other/moved.py")]

    found = findings.scan_architecture(changes, _snapshot("valid", graph=graph))

    assert [(finding.rule, finding.path) for finding in found] == [
        (findings.RULE_ARCH_ORPHANED, "app/moved.py"),
        (findings.RULE_ARCH_UNMAPPED, "other/moved.py")]


def test_a_snapshot_that_is_not_valid_orphans_nothing():
    """A model that is not valid has no graph to read, so exactly one Finding."""
    changes = [("D", "app/gone.py")]

    found = findings.scan_architecture(changes, _snapshot("invalid", errors="no"))

    assert [finding.rule for finding in found] == [findings.RULE_ARCH_INVALID]


def test_a_project_with_no_snapshot_gets_no_orphaned_finding():
    assert findings.scan_architecture([("D", "app/gone.py")], None) == []


def test_the_pull_request_body_lists_the_orphaned_finding_too():
    graph = _graph(_element("API", ["app/**"]))
    found = findings.scan_architecture(
        [("D", "app/gone.py"), ("A", "other/new.py")],
        _snapshot("valid", graph=graph))

    body = reports.success_report({
        "task_id": 7, "task_title": "Remove the thing",
        "findings": [finding.as_dict() for finding in found]})

    assert HEADING in body
    assert f"- {findings.RULE_ARCH_ORPHANED}: app/gone.py:" in body
    assert f"- {findings.RULE_ARCH_UNMAPPED}: other/new.py:" in body
    assert body.index(f"- {findings.RULE_ARCH_ORPHANED}:") < \
        body.index(f"- {findings.RULE_ARCH_UNMAPPED}:")


# --- the invariant, with real Sandboxes -----------------------------------------

OWNER = "tommy"
REPO_NAME = "arch-findings-demo"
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

#: The workspace the model file is seeded with. Everything the project owns is
#: ``app/**``, so the added ``add.py`` is under no element's paths.
DSL = (
    'workspace "Demo" {\n'
    '  model {\n'
    '    user = person "User" "A user"\n'
    '    sys = softwareSystem "Demo System" "The system" {\n'
    '      web = container "Web" "The web app" "Python"\n'
    '      properties {\n'
    '        "tomsquad.paths" "app/**"\n'
    '      }\n'
    '    }\n'
    '    user -> sys "Uses" "HTTPS"\n'
    '  }\n'
    '}\n'
)


def _write(root, rel: str, text: str) -> Path:
    path = Path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _parsed_document() -> dict:
    """The service's own parse answer: one system mapped to ``app/**``."""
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
                "properties": {"tomsquad.paths": "app/**"},
                "relationships": [],
                "containers": [{
                    "id": 3, "name": "Web", "technology": "Python",
                    "description": "The web app", "properties": {},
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


def always(reply):
    return lambda record: reply


# --- the harness: a real carry through real Sandboxes ---------------------------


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
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    work = Path(tempfile.mkdtemp(prefix="tsq-archfind-seed-"))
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


def _responder(files, reads=None):
    """A scripted Worker: read what it rewrites, write ``files[stage]``, stop."""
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


def _task(conn, slug="demo") -> int:
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task(%s, 'add a function', 'a goal', %s,"
        " %s::jsonb, 0, 'planner')",
        (slug, ACCEPTANCE, json.dumps(STAGES))).fetchone()[0]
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


def _attempt_row(conn, task_id, epoch, stage_type) -> dict:
    row = conn.execute(
        "SELECT a.id, a.evidence FROM attempts a JOIN task_stages s"
        " ON s.id = a.stage_id"
        " WHERE a.task_id = %s AND a.epoch = %s AND s.type = %s",
        (task_id, epoch, stage_type)).fetchone()
    return {"id": row[0], "evidence": row[1]}


def _state(conn, task_id) -> str:
    return conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()[0]


@requires_docker
def test_architecture_findings_change_no_verdict_retry_state_or_draft(
        conn, forge_root, tmp_path, image, model_server, fake, events, monkeypatch):
    """A Finding decides nothing. Two rules, one baseline.

    The signature is the Task's own record: its transition sequence, every gate
    verdict in order, the number of attempts, the final state and whether its
    pull request is a draft. A run whose model is invalid or whose added file is
    unmapped must produce exactly the baseline's.
    """
    project_id = _make_project(conn)
    project = _project_row(conn, project_id)
    _, model_url = model_server(_green())
    valid_service = fake(always(parsed_reply()))
    invalid_service = fake(always(tool_reply(
        "Expected: person <name> [description] [tags] at line 3: a = person")))

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]

    modelwriter = briefing.instructions(
        select_by_name(carry.MODEL_PROFILE))["prompt_sha256"]

    def one(*, enabled, path, files, remove, workspace_url):
        _commit_to_main(forge_root, files, remove=remove)
        conn.execute(
            "UPDATE projects SET architecture_enabled = %s, architecture_path = %s"
            " WHERE id = %s", (enabled, path, project_id))
        conn.commit()
        monkeypatch.setenv("STRUCTURIZR_URL",
                           workspace_url or f"http://127.0.0.1:{closed_port}/mcp")
        task_id = _task(conn)
        forge = FakeForgejo()
        first_event = len(events)
        claim = queue.claim(conn, project_id, "tester-1", 300, 1)
        outcome = carry.carry(conn, claim, project,
                              _deps(forge_root, tmp_path, model_url, forge))

        # The Model Worker, which a file no element covers starts, is counted
        # apart: whatever it does leaves the Task's own record as it was. Its
        # attempts are known by the prompt they pin.
        outside = {row[0] for row in conn.execute(
            "SELECT id FROM attempts WHERE task_id = %s AND epoch = %s"
            " AND prompt_sha256 = %s", (task_id, claim.epoch, modelwriter)).fetchall()}
        gates = [(fields.get("position"), fields.get("gate"), fields.get("passed"))
                 for _, kind, fields in events[first_event:]
                 if kind == "scheduler.gate" and fields.get("attempt") not in outside]
        transitions = [(fields.get("from"), fields.get("to"))
                       for _, kind, fields in events[first_event:]
                       if kind == "task.transition" and fields.get("task") == task_id]
        attempts = conn.execute(
            "SELECT count(*) FROM attempts WHERE task_id = %s AND epoch = %s"
            " AND prompt_sha256 IS DISTINCT FROM %s",
            (task_id, claim.epoch, modelwriter)).fetchone()[0]
        pull = forge.created[0]
        evidence = _attempt_row(conn, task_id, claim.epoch, "implementation")["evidence"]
        return {"outcome": outcome, "transitions": transitions, "gates": gates,
                "attempts": attempts, "state": _state(conn, task_id),
                "draft": pull["title"].startswith("WIP: "),
                "findings": (evidence or {}).get("findings"),
                "body": pull["body"]}

    baseline = one(enabled=False, path=None, files={}, remove=(WORKSPACE,),
                   workspace_url=None)
    unmapped = one(enabled=True, path=WORKSPACE, files={WORKSPACE: DSL}, remove=(),
                   workspace_url=_base_url(valid_service))
    invalid = one(enabled=True, path=WORKSPACE, files={WORKSPACE: DSL}, remove=(),
                  workspace_url=_base_url(invalid_service))

    signature = ("outcome", "transitions", "gates", "attempts", "state", "draft")
    for run in (unmapped, invalid):
        assert {key: run[key] for key in signature} == \
            {key: baseline[key] for key in signature}

    assert baseline["findings"] == []
    assert [entry["rule"] for entry in unmapped["findings"]] == \
        [findings.RULE_ARCH_UNMAPPED]
    assert unmapped["findings"][0]["path"] == IMPL_PATH
    assert [entry["rule"] for entry in invalid["findings"]] == \
        [findings.RULE_ARCH_INVALID]
    assert invalid["findings"][0]["path"] == WORKSPACE

    for run in (unmapped, invalid):
        assert HEADING in run["body"]
    assert f"- {findings.RULE_ARCH_UNMAPPED}: {IMPL_PATH}:" in unmapped["body"]
    assert f"- {findings.RULE_ARCH_INVALID}: {WORKSPACE}:" in invalid["body"]
    assert f"- {findings.RULE_ARCH_UNMAPPED}: {IMPL_PATH}:" not in baseline["body"]
    # The unmapped file started the Model Worker, which added nothing here: the
    # pull request says so at its top, and the Task is as green as the baseline.
    assert "**Architecture Model not updated:**" in unmapped["body"]
    assert "**Architecture Model not updated:**" not in invalid["body"]
