"""tests/test_model_worker.py — the Model Worker inside a code Task.

In a project with an Architecture Model, a code Task whose change added a file
no element covers, or an import the model has no relationship for, gets one
more Worker on the ``modelwriter`` profile once its implementation is green,
after the Mutation Worker and before the docs Worker. Its path gate admits the
model's file and nothing else; its gate uses no model: the text passes the
pre-screen and parses, the change only adds — every element, path glob and
declared relationship of the model it started from is in the new one unchanged,
an Implied Relationship of it not held — and every file the Task added is
covered. Its failure, an exhausted budget or a refusal
never fails the Task: the model stays as it was, the Findings are reported as
they always were, and the pull request says at its top that the model was not
updated and why. When it passes, the pull request shows the model's diff.

The forge, the model and the Structurizr service are fakes — the service
answers the parse of each workspace text the test knows with the document the
real one would give, and any other text with the parser's own refusal; the
remote, the Sandbox, the gates and the queue are real. Skipped unless
``TOMSQUAD_DOCKER == "1"``.
"""

from __future__ import annotations

import http.server
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import (  # noqa: E402
    architecture, briefing, carry, config, evidence, projects, queue,
)
from agentctl.agent.model import ModelClient  # noqa: E402
from agentctl.profiles import select_by_name  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import (  # noqa: E402,F401
    _branch,
    _claim,
    _git,
    _project_row,
    _release_debug_sink,
    events,
    image,
    requires_docker,
    start_server,
)

pytestmark = requires_docker

OWNER = "tommy"
REPO_NAME = "demo"
DEFAULT_BRANCH = "main"
WORKSPACE = "docs/architecture/workspace.dsl"

ACCEPTANCE = "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT tests"

SEED_A = "def add(a, b):\n    return a - b\n"
SEED_B = "def sub(a, b):\n    return a - b\n"
IMPL_A = "def add(a, b):\n    return a + b\n"
TEST_A_PATH = "tests/test_a.py"
TEST_A = ("import sys\n"
          "sys.path.insert(0, 'src')\n"
          "\n"
          "def test_add():\n"
          "    import a\n"
          "    assert a.add(1, 2) == 3\n")
C_PATH = "src/c.py"
C_SOURCE = "def triple(n):\n    return n * 3\n"
TEST_C_PATH = "tests/test_c.py"
TEST_C = ("import sys\n"
          "sys.path.insert(0, 'src')\n"
          "\n"
          "def test_triple():\n"
          "    import c\n"
          "    assert c.triple(2) == 6\n")
NOTE = "Done.\n"

#: The model on the default branch: one system, two containers, one
#: relationship. The tests are the web container's.
BASE_DSL = (
    'workspace "Shop" {\n'
    '  model {\n'
    '    shop = softwareSystem "Shop" {\n'
    '      web = container "Web" "The web app" "Python" {\n'
    '        properties {\n'
    '          "tomsquad.paths" "src/a.py, tests/**"\n'
    '        }\n'
    '      }\n'
    '      store = container "Store" "The store" "Python" {\n'
    '        properties {\n'
    '          "tomsquad.paths" "src/b.py"\n'
    '        }\n'
    '      }\n'
    '      web -> store "Reads and writes"\n'
    '    }\n'
    '  }\n'
    '}\n'
)
#: The Model Worker's addition: a container for the new file, written above
#: the others, which renumbers them, and a relationship to it.
EXTENDED_DSL = BASE_DSL.replace(
    '      web = container "Web"',
    '      calc = container "Calc" "Calculates" "Python" {\n'
    '        properties {\n'
    '          "tomsquad.paths" "src/c.py"\n'
    '        }\n'
    '      }\n'
    '      web = container "Web"').replace(
    '      web -> store "Reads and writes"\n',
    '      web -> store "Reads and writes"\n'
    '      web -> calc "Calculates with"\n')
#: The same addition, with an existing container renamed: not only an addition.
ALTERED_DSL = EXTENDED_DSL.replace('container "Web"', 'container "Website"')
#: Text the parser refuses.
BROKEN_DSL = BASE_DSL.replace('softwareSystem "Shop" {', 'softwareSystem {')


def _container(id_, name, description, paths, relationships=()) -> dict:
    return {"id": id_, "name": name, "description": description,
            "technology": "Python", "properties": {"tomsquad.paths": paths},
            "relationships": list(relationships)}


def _document(*, extended=False, renamed=False) -> dict:
    """What the service answers for a workspace: ids in the order written."""
    web_name = "Website" if renamed else "Web"
    if not extended:
        containers = [
            _container("2", "Web", "The web app", "src/a.py, tests/**",
                       [{"id": "4", "sourceId": "2", "destinationId": "3",
                         "description": "Reads and writes"}]),
            _container("3", "Store", "The store", "src/b.py")]
    else:
        containers = [
            _container("2", "Calc", "Calculates", "src/c.py"),
            _container("3", web_name, "The web app", "src/a.py, tests/**",
                       [{"id": "5", "sourceId": "3", "destinationId": "4",
                         "description": "Reads and writes"},
                        {"id": "6", "sourceId": "3", "destinationId": "2",
                         "description": "Calculates with"}]),
            _container("4", "Store", "The store", "src/b.py")]
    return {"id": 1, "name": "Shop",
            "model": {"people": [], "softwareSystems": [{
                "id": "1", "name": "Shop", "description": "", "properties": {},
                "relationships": [], "containers": containers}]}}


#: The base with the relationship an import from the store to the web app
#: needs.
RELATED_DSL = BASE_DSL.replace('      web -> store "Reads and writes"\n',
                               '      web -> store "Reads and writes"\n'
                               '      store -> web "Adds with"\n')


def _related_document() -> dict:
    document = _document()
    containers = document["model"]["softwareSystems"][0]["containers"]
    containers[1]["relationships"] = [{"id": "5", "sourceId": "3", "destinationId": "2",
                                       "description": "Adds with"}]
    return document


DOCUMENTS = {BASE_DSL: _document(), EXTENDED_DSL: _document(extended=True),
             ALTERED_DSL: _document(extended=True, renamed=True),
             RELATED_DSL: _related_document()}


def _reply(text) -> dict:
    return {"jsonrpc": "2.0", "id": 1,
            "result": {"content": [{"type": "text", "text": text}], "isError": False}}


class _Service(http.server.BaseHTTPRequestHandler):
    """The sealed parser, as the facts pin its answers."""

    protocol_version = "HTTP/1.1"

    def do_POST(self):  # noqa: N802 — http.server's own spelling
        length = int(self.headers.get("Content-Length") or 0)
        request = json.loads(self.rfile.read(length).decode("utf-8"))
        dsl = request["params"]["arguments"]["dsl"]
        self.server.parsed.append(dsl)
        document = DOCUMENTS.get(dsl)
        reply = _reply(json.dumps(document) if document is not None
                       else "Expected: softwareSystem <name> at line 3")
        body = json.dumps(reply).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def service(monkeypatch):
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Service)
    httpd.parsed = []
    start_server(httpd)
    monkeypatch.setenv("STRUCTURIZR_URL", f"http://127.0.0.1:{httpd.server_address[1]}/mcp")
    yield httpd
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def remote(tmp_path):
    """The bare remote: two modules and the model that maps them."""
    root = tmp_path / "forge"
    path = root / OWNER / f"{REPO_NAME}.git"
    path.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "--bare", "-b", DEFAULT_BRANCH, str(path)],
                   capture_output=True, check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(path), str(seed)], capture_output=True,
                   check=True)
    for rel, text in (("src/a.py", SEED_A), ("src/b.py", SEED_B), (WORKSPACE, BASE_DSL)):
        target = seed / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed",
         "commit", "-m", "seed", cwd=seed)
    _git("push", "origin", DEFAULT_BRANCH, cwd=seed)
    return {"url": str(root), "path": path}


def _remote_file(remote, branch, path) -> str | None:
    proc = _git("cat-file", "-p", f"{branch}:{path}", cwd=remote["path"])
    return proc.stdout if proc.returncode == 0 else None


class FakeForgejo:
    def __init__(self):
        self.pulls = []
        self.created = []

    def find_open_pull(self, owner, repo, head):
        return next((pull for pull in self.pulls
                     if pull["state"] == "open" and pull["head"]["ref"] == head), None)

    def create_pull(self, owner, repo, *, base, head, title, body):
        pull = {"number": len(self.pulls) + 1, "state": "open", "title": title,
                "body": body, "head": {"ref": head}, "base": {"ref": base},
                "html_url": f"http://forge.test/{owner}/{repo}/pulls/1"}
        self.pulls.append(pull)
        self.created.append(pull)
        return pull

    def edit_pull(self, owner, repo, number, **fields):
        pull = self.get_pull(owner, repo, number)
        pull.update(fields)
        return pull

    def get_pull(self, owner, repo, number):
        return next(pull for pull in self.pulls if pull["number"] == number)


#: The heading only the Model Worker's briefing carries.
MODEL_BRIEFED = "## Files no element covers"


def _stage(messages) -> str | None:
    for message in messages:
        if message.get("role") != "user":
            continue
        text = message.get("content") or ""
        if MODEL_BRIEFED in text:
            return "model"
        if "Your tests must fail now" in text:
            return "test"
        if "Make the tests pass without changing them" in text:
            return "implementation"
        if ".tomsquad/facts.md" in text:
            return "report"
    return None


def _responder(files, seen, briefings):
    """A scripted Worker: for its Stage, read then write each listed file.

    ``files["model"]`` may be an int, which the fake model answers as an HTTP
    status: the Model Worker's request fails.
    """
    def respond(request):
        messages = request.get("messages") or []
        stage = _stage(messages)
        seen.append(stage)
        if stage == "model" and not any(m.get("role") == "tool" for m in messages):
            briefings.append(next(m["content"] for m in messages
                                  if m.get("role") == "user"))
        if any(message.get("role") == "tool" for message in messages):
            return {"content": "done"}
        writes = files.get(stage)
        if isinstance(writes, int):
            return writes
        if not writes:
            return {"content": "nothing to do"}
        calls = []
        for path, content in writes:
            calls.append({"name": "read_file", "arguments": {"path": path}})
            calls.append({"name": "write_file",
                          "arguments": {"path": path, "content": content}})
        return {"tool_calls": calls}
    return respond


@pytest.fixture
def model_server():
    servers = []

    def start(files):
        seen, briefings = [], []
        fake = FakeModel(_responder(files, seen, briefings))
        url = fake.start()
        servers.append(fake)
        return url, seen, briefings

    yield start
    for fake in servers:
        fake.stop()


def _project(conn, *, enabled=True) -> int:
    projects.sync_projects(conn, [{
        "slug": "demo", "owner": OWNER, "repo": REPO_NAME,
        "default_branch": DEFAULT_BRANCH, "concurrency_limit": 1,
        "worker_image": None, "protected_paths": [],
        "docs": {"enabled": False, "directory": "docs"},
        "architecture": {"enabled": enabled, "path": WORKSPACE if enabled else None},
    }])
    project_id = conn.execute("SELECT id FROM projects WHERE slug = 'demo'").fetchone()[0]
    conn.commit()
    return project_id


STAGES_C = [
    {"type": "test", "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": [C_PATH]}]},
    {"type": "report", "workers": [{"profile": "reporter", "paths": []}]},
]
STAGES_A = [
    {"type": "test", "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": ["src/a.py"]}]},
    {"type": "report", "workers": [{"profile": "reporter", "paths": []}]},
]


def _task(conn, stages_, body="a goal") -> int:
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task('demo', 'triple a number', %s, %s,"
        " %s::jsonb, 0, 'planner')", (body, ACCEPTANCE, json.dumps(stages_))).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    return task_id


def _deps(remote, tmp_path, url, forge):
    return carry.Deps(
        engine=config.EngineSettings(), forge=forge,
        model=ModelClient(config.ModelSettings(base_url=url, model_id="fake-model",
                                               api_key=None),
                          sleep=lambda seconds: None),
        model_id="fake-model", git_user="tomsquad-bot", git_token="bot-token",
        forge_url=remote["url"], root=tmp_path / "checkouts",
        paused=lambda project_id: False, clock=time.monotonic)


def _modelwriter_attempts(conn, task_id) -> list:
    """The attempts this Task ran on the ``modelwriter`` profile, by their pins."""
    prompt = briefing.instructions(select_by_name(carry.MODEL_PROFILE))["prompt_sha256"]
    rows = conn.execute(
        "SELECT outcome, stage_id, worker_id FROM attempts"
        " WHERE task_id = %s AND prompt_sha256 = %s ORDER BY id",
        (task_id, prompt)).fetchall()
    conn.commit()
    return rows


def _run(conn, remote, tmp_path, model_server, files, *, stages_=None, enabled=True,
         body="a goal"):
    project_id = _project(conn, enabled=enabled)
    task_id = _task(conn, stages_ or STAGES_C, body)
    url, seen, briefings = model_server(files)
    forge = FakeForgejo()
    outcome = carry.carry(conn, _claim(conn, project_id), _project_row(conn, project_id),
                          _deps(remote, tmp_path, url, forge))
    return {"outcome": outcome, "task": task_id, "project": project_id, "forge": forge,
            "seen": seen, "briefings": briefings}


def _green_c(model=None):
    files = {"test": [(TEST_C_PATH, TEST_C)], "implementation": [(C_PATH, C_SOURCE)],
             "report": [(".tomsquad/note.md", NOTE)]}
    if model is not None:
        files["model"] = model
    return files


def _top(body: str) -> str:
    """What the pull request says before its report begins."""
    return body.split("## ")[0]


def _manifest(conn, ran) -> dict:
    epoch = queue.task(conn, ran["task"])["claim_epoch"]
    return evidence.read_manifest(evidence.package_dir(ran["project"], ran["task"], epoch))


# --- an uncovered file: the model is extended ------------------------------------------


def test_a_task_that_adds_an_uncovered_file_ends_with_the_model_extended(
        conn, remote, tmp_path, image, model_server, service, events):
    ran = _run(conn, remote, tmp_path, model_server,
               _green_c(model=[(WORKSPACE, EXTENDED_DSL)]))

    assert ran["outcome"] == "reviewing"
    branch = _branch(ran["task"])
    # The model is extended, and the file the Task added is covered by it.
    assert _remote_file(remote, branch, WORKSPACE) == EXTENDED_DSL
    manifest = _manifest(conn, ran)
    head = architecture.Graph.from_json(manifest["model"]["head"]["graph"])
    assert [element.name for element in architecture.covering(head, C_PATH)] == ["Calc"]
    assert manifest["model"]["updated"] is True
    assert manifest["model"]["uncovered"] == [C_PATH]
    assert manifest["commits"]["model"] != manifest["commits"]["implementation"]

    # One modelwriter attempt, outside the plan, after the implementation and
    # before the Reporter.
    attempts = _modelwriter_attempts(conn, ran["task"])
    assert [(row[0], row[1], row[2]) for row in attempts] == [("pass", None, None)]
    seen = [stage for stage in ran["seen"] if stage]
    assert seen.index("model") > seen.index("implementation")
    assert seen.index("model") < seen.index("report")

    # Its briefing names the file no element covers and the model's path.
    assert f"- `{C_PATH}`" in ran["briefings"][0].split(MODEL_BRIEFED)[1]
    assert f"`{WORKSPACE}`" in ran["briefings"][0]

    # The model's diff is in the pull request, fenced, with what was added.
    body = ran["forge"].created[0]["body"]
    assert not ran["forge"].created[0]["title"].startswith("WIP: ")
    section = body.split(f"Architecture Model `{WORKSPACE}`, as the Model Worker"
                         f" added to it:")[1]
    assert "`Shop / Calc (container)`" in section
    assert "`Shop / Web -> Shop / Calc: Calculates with`" in section
    assert f"files this Task added that it now covers: `{C_PATH}`" in section
    diff = section.split("The model's diff:")[1]
    assert "```\n" in diff
    assert '+      calc = container "Calc" "Calculates" "Python" {' in diff
    assert "Architecture Model not updated" not in body

    # Its commit sits after the implementation commit.
    log = _git("log", "--format=%s", f"{DEFAULT_BRANCH}..{branch}",
               cwd=remote["path"]).stdout.splitlines()[::-1]
    assert f"Task {ran['task']}: architecture model" in log
    assert log.index(f"Task {ran['task']}: architecture model") > 1
    assert any(kind == "model.finished" for _c, kind, _f in events)


def test_a_task_whose_change_the_model_already_covers_runs_no_model_worker(
        conn, remote, tmp_path, image, model_server, service):
    ran = _run(conn, remote, tmp_path, model_server,
               {"test": [(TEST_A_PATH, TEST_A)], "implementation": [("src/a.py", IMPL_A)],
                "report": [(".tomsquad/note.md", NOTE)],
                "model": [(WORKSPACE, EXTENDED_DSL)]},
               stages_=STAGES_A)

    assert ran["outcome"] == "reviewing"
    assert _modelwriter_attempts(conn, ran["task"]) == []
    assert "model" not in ran["seen"]
    body = ran["forge"].created[0]["body"]
    assert "Architecture Model" not in body
    assert "model" not in _manifest(conn, ran)


def test_a_project_without_a_model_runs_no_model_worker(
        conn, remote, tmp_path, image, model_server, service):
    ran = _run(conn, remote, tmp_path, model_server,
               _green_c(model=[(WORKSPACE, EXTENDED_DSL)]), enabled=False)

    assert ran["outcome"] == "reviewing"
    assert _modelwriter_attempts(conn, ran["task"]) == []
    assert "Architecture Model" not in ran["forge"].created[0]["body"]


# --- an import the model has no relationship for ------------------------------------------

#: The store now imports the web app: both are covered, and the model has a
#: relationship only the other way.
B_IMPORTING = ("from src.a import add\n\n\ndef sub(a, b):\n    return a - b\n\n\n"
               "def plus(a, b):\n    return add(a, b)\n")
TEST_B_PATH = "tests/test_b.py"
TEST_B = ("import sys\n"
          "sys.path.insert(0, '.')\n"
          "\n"
          "def test_sub():\n"
          "    from src.b import plus, sub\n"
          "    assert sub(3, 1) == 2 and plus(1, 2) == -1\n")
STAGES_B = [
    {"type": "test", "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": ["src/b.py"]}]},
    {"type": "report", "workers": [{"profile": "reporter", "paths": []}]},
]


def _green_b(model):
    return {"test": [(TEST_B_PATH, TEST_B)], "implementation": [("src/b.py", B_IMPORTING)],
            "report": [(".tomsquad/note.md", NOTE)], "model": model}


def test_an_import_the_model_has_no_relationship_for_runs_the_model_worker(
        conn, remote, tmp_path, image, model_server, service):
    ran = _run(conn, remote, tmp_path, model_server,
               _green_b([(WORKSPACE, RELATED_DSL)]), stages_=STAGES_B)

    assert ran["outcome"] == "reviewing", conn.execute(
        "SELECT failure_reason FROM tasks WHERE id = %s", (ran["task"],)).fetchone()
    assert [row[0] for row in _modelwriter_attempts(conn, ran["task"])] == ["pass"]
    # Its briefing names the import, and no file: every added file is covered.
    briefed = ran["briefings"][0].split(MODEL_BRIEFED)[1]
    assert "(none)" in briefed.split("## Imports the model")[0]
    assert "`src/b.py` line 1" in briefed
    assert _remote_file(remote, _branch(ran["task"]), WORKSPACE) == RELATED_DSL
    body = ran["forge"].created[0]["body"]
    assert "`Shop / Store -> Shop / Web: Adds with`" in body
    assert "Architecture Model not updated" not in body


def test_a_model_worker_that_adds_no_relationship_leaves_the_model_and_says_so(
        conn, remote, tmp_path, image, model_server, service):
    ran = _run(conn, remote, tmp_path, model_server, _green_b([]), stages_=STAGES_B)

    assert ran["outcome"] == "reviewing"
    # Nothing was uncovered, so an unchanged model passes its gate.
    assert [row[0] for row in _modelwriter_attempts(conn, ran["task"])] == ["pass"]
    assert _remote_file(remote, _branch(ran["task"]), WORKSPACE) == BASE_DSL
    top = _top(ran["forge"].created[0]["body"])
    assert "**Architecture Model not updated:**" in top
    assert "`the Model Worker left the model unchanged`" in top


# --- a refused change: the Task stays green --------------------------------------------


def _assert_not_updated(conn, remote, ran, *words):
    assert ran["outcome"] == "reviewing"
    assert queue.task(conn, ran["task"])["state"] == "reviewing"
    # The model stays as it was.
    assert _remote_file(remote, _branch(ran["task"]), WORKSPACE) == BASE_DSL
    pull = ran["forge"].created[0]
    assert not pull["title"].startswith("WIP: ")
    top = _top(pull["body"])
    assert "**Architecture Model not updated:**" in top
    assert f"`{WORKSPACE}` stays as it was" in top
    for word in words:
        assert word in top, top
    # The Findings are reported as they always were.
    assert "architecture-unmapped" in pull["body"]
    assert C_PATH in pull["body"].split("architecture-unmapped")[1][:400]
    # No diff is shown.
    assert "The model's diff:" not in pull["body"]
    manifest = _manifest(conn, ran)
    assert manifest["model"]["updated"] is False
    assert "model" not in manifest["commits"]


def test_a_change_that_alters_an_existing_element_is_refused_and_the_task_stays_green(
        conn, remote, tmp_path, image, model_server, service):
    ran = _run(conn, remote, tmp_path, model_server,
               _green_c(model=[(WORKSPACE, ALTERED_DSL)]))

    _assert_not_updated(conn, remote, ran, "model-additive", "Shop / Web")
    assert {row[0] for row in _modelwriter_attempts(conn, ran["task"])} == {"fail"}


def test_a_model_that_does_not_parse_is_refused_and_the_task_stays_green(
        conn, remote, tmp_path, image, model_server, service):
    ran = _run(conn, remote, tmp_path, model_server,
               _green_c(model=[(WORKSPACE, BROKEN_DSL)]))

    _assert_not_updated(conn, remote, ran, "model-parse", "does not parse")
    assert BROKEN_DSL in service.parsed


def test_a_model_the_prescreen_refuses_never_reaches_the_service(
        conn, remote, tmp_path, image, model_server, service):
    refused = BASE_DSL.replace("  model {\n", '  !include "other.dsl"\n  model {\n')
    ran = _run(conn, remote, tmp_path, model_server, _green_c(model=[(WORKSPACE, refused)]))

    _assert_not_updated(conn, remote, ran, "model-prescreen", "!include")
    assert refused not in service.parsed


def test_the_model_worker_may_change_no_other_file(
        conn, remote, tmp_path, image, model_server, service):
    ran = _run(conn, remote, tmp_path, model_server,
               _green_c(model=[(WORKSPACE, EXTENDED_DSL),
                               (C_PATH, "def triple(n):\n    return 0\n")]))

    _assert_not_updated(conn, remote, ran, "paths")
    assert _remote_file(remote, _branch(ran["task"]), C_PATH) == C_SOURCE


def test_a_model_worker_that_leaves_the_file_uncovered_is_refused(
        conn, remote, tmp_path, image, model_server, service):
    ran = _run(conn, remote, tmp_path, model_server, _green_c(model=[]))

    _assert_not_updated(conn, remote, ran, "model-covers", C_PATH)


def test_its_failure_leaves_the_task_green_with_the_line(
        conn, remote, tmp_path, image, model_server, service, events):
    ran = _run(conn, remote, tmp_path, model_server, _green_c(model=500))

    _assert_not_updated(conn, remote, ran, "infra")
    assert any(kind == "model.unfinished" for _c, kind, _f in events)


# --- verify and the merge queue -------------------------------------------------------


def test_verify_accepts_a_package_that_holds_the_model_commit(
        conn, remote, tmp_path, image, model_server, service):
    from agentctl import verify
    ran = _run(conn, remote, tmp_path, model_server,
               _green_c(model=[(WORKSPACE, EXTENDED_DSL)]))
    assert ran["outcome"] == "reviewing"
    epoch = queue.task(conn, ran["task"])["claim_epoch"]
    package = evidence.package_dir(ran["project"], ran["task"], epoch)
    manifest = evidence.read_manifest(package)

    points = verify.verify(package, repo=remote["path"], root=manifest["chain"]["root"])

    assert verify.overall(points) == verify.CONFIRMED, [
        (point.name, point.detail) for point in points
        if point.verdict != verify.CONFIRMED]
    named = {point.name: point for point in points}
    model_paths = [name for name in named if name.startswith(f"paths {carry.MODEL_KIND} ")]
    assert model_paths and all(named[name].verdict == verify.CONFIRMED
                               for name in model_paths)
    assert named["model"].verdict == verify.CONFIRMED
    assert named["model commit"].verdict == verify.CONFIRMED


def test_verify_refutes_a_model_commit_that_does_more_than_add(
        conn, remote, tmp_path, image, model_server, service):
    from agentctl import verify
    ran = _run(conn, remote, tmp_path, model_server,
               _green_c(model=[(WORKSPACE, EXTENDED_DSL)]))
    assert ran["outcome"] == "reviewing"
    manifest = _manifest(conn, ran)

    def judged(change):
        changed = json.loads(json.dumps(manifest))
        change(changed)
        with tempfile.TemporaryDirectory() as scratch:
            repository = verify.Repository(scratch)
            assert not repository.fetch(remote["path"], "repo")
            points = verify.static_points(changed, repository)
        return {point.name: point for point in points}

    assert judged(lambda m: None)["model"].verdict == verify.CONFIRMED

    # A model commit that changed another file than the model's.
    def other_file(m):
        for position in m["positions"]:
            if position["stage"] == carry.MODEL_KIND:
                position["start"] = _git(
                    "rev-parse", f"{m['commits']['implementation']}~1",
                    cwd=remote["path"]).stdout.strip()
    point = next(point for name, point in judged(other_file).items()
                 if name.startswith(f"paths {carry.MODEL_KIND} "))
    assert point.verdict == verify.REFUTED and C_PATH in point.detail

    # A new graph that lost an element of the old one.
    def removed(m):
        graph = m["model"]["head"]["graph"]
        graph["elements"] = [element for element in graph["elements"]
                             if element["name"] != "Store"]
    point = judged(removed)["model"]
    assert point.verdict == verify.REFUTED and "Shop / Store" in point.detail

    # A new graph that leaves a file the Task added uncovered.
    def uncovered(m):
        graph = m["model"]["head"]["graph"]
        for element in graph["elements"]:
            if element["name"] == "Calc":
                element["paths"] = ["src/elsewhere.py"]
    point = judged(uncovered)["model"]
    assert point.verdict == verify.REFUTED and C_PATH in point.detail

    # A graph that is not the parse of the text the commit holds.
    def forged(m):
        m["model"]["head"]["sha256"] = "0" * 64
    point = judged(forged)["model"]
    assert point.verdict == verify.REFUTED and "sha256" in point.detail


def test_the_merge_queue_replays_the_model_commit_and_its_gate(
        conn, fresh_db, remote, tmp_path, image, model_server, service):
    import psycopg

    from agentctl import reprove, verify
    ran = _run(conn, remote, tmp_path, model_server,
               _green_c(model=[(WORKSPACE, EXTENDED_DSL)]))
    assert ran["outcome"] == "reviewing"
    first = _manifest(conn, ran)

    # The default branch moves: another change is merged first.
    clone = tmp_path / "elsewhere"
    _git("clone", str(remote["path"]), str(clone))
    (clone / "CHANGES.md").write_text("another change\n", encoding="utf-8")
    _git("add", "-A", cwd=clone)
    _git("-c", "user.email=owner@localhost", "-c", "user.name=owner",
         "commit", "-m", "another change", cwd=clone)
    _git("push", "origin", "HEAD:main", cwd=clone)
    parsed = len(service.parsed)

    assert queue.request_proof(conn, ran["task"], "panel") is not None
    prover = reprove.Prover(lambda: psycopg.connect(fresh_db),
                            _deps(remote, tmp_path / "prover", "http://unused",
                                  ran["forge"]))
    assert prover.run_once() == 1
    answer = queue.proofs(conn, ran["task"])[-1]
    assert answer["result"] == "proven", answer

    epoch = queue.task(conn, ran["task"])["claim_epoch"]
    package = evidence.package_dir(ran["project"], ran["task"], epoch, 1)
    manifest = evidence.read_manifest(package)
    # Carried, not written again, and its gate made again: both versions of
    # the model were parsed once more.
    assert manifest["commits"]["model"] != first["commits"]["model"]
    assert _remote_file(remote, _branch(ran["task"]), WORKSPACE) == EXTENDED_DSL
    assert service.parsed[parsed:].count(EXTENDED_DSL) >= 1
    assert service.parsed[parsed:].count(BASE_DSL) >= 1
    assert manifest["model"]["updated"] is True
    points = verify.verify(package, repo=remote["path"], root=manifest["chain"]["root"])
    assert verify.overall(points) == verify.CONFIRMED, [
        (point.name, point.detail) for point in points
        if point.verdict != verify.CONFIRMED]


def test_the_merge_queue_ends_in_an_error_when_the_parser_cannot_be_reached(
        conn, fresh_db, remote, tmp_path, image, model_server, service, monkeypatch):
    """No refusal: the gate could not be judged, so the proof is an error, nothing
    is pushed and the Task stays as it was."""
    import socket

    import psycopg

    from agentctl import reprove
    ran = _run(conn, remote, tmp_path, model_server,
               _green_c(model=[(WORKSPACE, EXTENDED_DSL)]))
    assert ran["outcome"] == "reviewing"
    before = _git("rev-parse", _branch(ran["task"]), cwd=remote["path"]).stdout.strip()

    clone = tmp_path / "elsewhere"
    _git("clone", str(remote["path"]), str(clone))
    (clone / "CHANGES.md").write_text("another change\n", encoding="utf-8")
    _git("add", "-A", cwd=clone)
    _git("-c", "user.email=owner@localhost", "-c", "user.name=owner",
         "commit", "-m", "another change", cwd=clone)
    _git("push", "origin", "HEAD:main", cwd=clone)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed = probe.getsockname()[1]
    monkeypatch.setenv("STRUCTURIZR_URL", f"http://127.0.0.1:{closed}/mcp")

    assert queue.request_proof(conn, ran["task"], "panel") is not None
    prover = reprove.Prover(lambda: psycopg.connect(fresh_db),
                            _deps(remote, tmp_path / "prover", "http://unused",
                                  ran["forge"]))
    assert prover.run_once() == 1
    answer = queue.proofs(conn, ran["task"])[-1]

    assert answer["result"] == reprove.ERROR, answer
    assert "ArchitectureUnavailable" in (answer.get("detail") or "")
    assert queue.task(conn, ran["task"])["state"] == "reviewing"
    assert _git("rev-parse", _branch(ran["task"]),
                cwd=remote["path"]).stdout.strip() == before
    assert "Not proven" not in ran["forge"].pulls[0]["body"]


def test_the_merge_queue_refuses_a_model_commit_that_no_longer_only_adds(
        tmp_path, service):
    """The default branch's own model changed under the replayed commit: the
    gate is made again against it, and refuses."""
    from agentctl import reprove

    class Checkout:
        def export_tree(self, tree, commit):
            text = {"start": ALTERED_DSL, "head": EXTENDED_DSL}[commit]
            target = Path(tree) / WORKSPACE
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")

    class Judged:
        correlation = {"project": 1, "task": 1, "epoch": 1}

        def check(self, name, judge, *, detail=""):
            try:
                judge()
            except Exception as error:
                raise reprove.Refused(name, str(error)) from None

    position = {"stage": carry.MODEL_KIND, "position": f"{carry.MODEL_KIND} 1",
                "paths": [WORKSPACE], "start": "start", "head": "head",
                "changes": [["M", WORKSPACE]]}
    previous = {"model": {"path": WORKSPACE, "updated": True, "added_files": [C_PATH],
                          "uncovered": [C_PATH]}}

    with pytest.raises(reprove.Refused) as refused:
        reprove._model_again(Judged(), Checkout(), previous, [position], added=[C_PATH])
    assert refused.value.gate == "model-additive"
    assert "Shop / Website" in refused.value.detail


def test_an_unexpected_error_in_its_gate_refuses_the_attempt_and_never_the_task(
        monkeypatch):
    """The model text the gate reads is a model's: whatever goes wrong while it
    is judged refuses the attempt, as a gate does, and the Task goes on."""
    from types import SimpleNamespace

    from agentctl import gates

    def broken(*args):
        raise ValueError("an unexpected shape")
    monkeypatch.setattr(carry, "_model_gate", broken)
    facts = SimpleNamespace(correlation={"project": 1, "task": 1, "epoch": 1})
    run = SimpleNamespace(attempt_id=1, position=f"{carry.MODEL_KIND} 1")

    with pytest.raises(gates.StageFailure) as refused:
        carry._judge_model(None, None, facts, run)
    assert refused.value.facts["gate"] == carry.MODEL_KIND
    assert "ValueError: an unexpected shape" in refused.value.facts["detail"]

    def unreachable(*args):
        raise carry.InfraError("the architecture service could not judge the model")
    monkeypatch.setattr(carry, "_model_gate", unreachable)
    with pytest.raises(carry.InfraError):
        carry._judge_model(None, None, facts, run)


def test_the_lists_the_pull_request_names_are_bounded_and_data():
    from types import SimpleNamespace

    names = [f"Shop / C{number} `x` (container)" for number in range(carry.MODEL_LISTED + 7)]
    facts = SimpleNamespace(model_worker={
        "path": WORKSPACE, "updated": True, "uncovered": [],
        "added": {"elements": names, "relationships": []}, "diff": "+ a\n"})

    section = carry._model_section(facts)

    assert "and 7 more" in section
    assert f"C{carry.MODEL_LISTED}" not in section
    assert "`Shop / C0 'x' (container)`" in section

    facts = SimpleNamespace(model_worker={
        "path": WORKSPACE, "updated": False,
        "problem": "model-parse: [a link](http://x) `ends` here"})
    top = carry._model_top(facts)[0]
    assert "`model-parse: [a link](http://x) 'ends' here`" in top


def test_verify_hashes_a_model_text_as_the_scheduler_reads_it(tmp_path):
    import hashlib

    from agentctl import verify

    path = tmp_path / "workspace.dsl"
    path.write_bytes(b"workspace {\r\n}\r\n")
    read = hashlib.sha256(path.read_text(encoding="utf-8").encode("utf-8")).hexdigest()

    assert verify._text_sha256(path.read_bytes()) == read
    assert verify._text_sha256(b"\xff") is None


# --- when no Model Worker runs though the model does not cover the change --------------


def _skipped(tmp_path, monkeypatch, *, task_type="feature", on_branch=BASE_DSL):
    """``_model_worker`` on a stand-in Task whose change added a file no element
    covers; the position must never be run."""
    import hashlib
    from types import SimpleNamespace

    target = tmp_path / WORKSPACE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(on_branch, encoding="utf-8")

    class Checkout:
        path = str(tmp_path)

        def changes(self, base):
            return [("A", C_PATH)]

        def head(self):
            return "head"

    def refuse(*args, **kwargs):
        raise AssertionError("no Model Worker may run here")
    monkeypatch.setattr(carry, "_position", refuse)
    monkeypatch.setattr(carry, "_model_dependencies", lambda *args: [])
    graph = architecture.normalise(_document())
    facts = SimpleNamespace(
        snapshot={"status": "valid", "path": WORKSPACE, "graph": graph.to_json(),
                  "dsl_sha256": hashlib.sha256(BASE_DSL.encode("utf-8")).hexdigest()},
        task={"id": 1, "kind": "code", "task_type": task_type},
        plan={"stages": [{"type": "report", "ordinal": 3, "workers": []}]},
        runs=[SimpleNamespace(stage={"type": "implementation"})],
        correlation={"project": 1, "task": 1, "epoch": 1}, base="base",
        model_worker=None)
    carry._model_worker(None, None, None, None, Checkout(), facts)
    return facts


def test_a_protected_task_runs_no_model_worker_and_says_why(tmp_path, monkeypatch):
    facts = _skipped(tmp_path, monkeypatch, task_type="protected")

    assert facts.model_worker["updated"] is False
    assert facts.model_worker["uncovered"] == [C_PATH]
    top = carry._model_top(facts)[0]
    assert top.startswith("**Architecture Model not updated:**")
    assert "a protected Task changes what its approval allows" in top


def test_a_model_on_the_branch_that_is_not_the_snapshots_runs_no_model_worker(
        tmp_path, monkeypatch):
    facts = _skipped(tmp_path, monkeypatch, on_branch=EXTENDED_DSL)

    assert facts.model_worker["updated"] is False
    top = carry._model_top(facts)[0]
    assert top.startswith("**Architecture Model not updated:**")
    assert "the model on the Task's branch is not the one its starting commit holds" \
        in top


def test_the_same_stand_in_with_the_snapshots_model_would_run_the_worker(
        tmp_path, monkeypatch):
    """The control of the two above: only the skip keeps the position from
    running."""
    with pytest.raises(AssertionError, match="no Model Worker may run here"):
        _skipped(tmp_path, monkeypatch)


# --- the intended architecture, and planned against built --------------------------------

#: What the Task states it is meant to add: the calculator the Model Worker
#: adds, a relationship to it, and an audit log nobody builds.
STATED = {"elements": [{"identifier": "Calc", "parent": "Shop", "paths": ["src/c.py"]},
                       {"identifier": "Audit", "parent": "Shop",
                        "paths": ["src/audit/**"]}],
          "relationships": [{"from": "Web", "to": "Calc"}]}


def _stated_body(statement=STATED) -> str:
    from agentctl import stages
    # The goal alone, as the other Tasks here have it: a criterion would ask
    # the tests' names for its id.
    return stages.with_intended("a goal\n", stages.validate_intended(statement))


def _planned_block(body: str) -> str:
    top = _top(body)
    assert "**Planned against built**" in top, top
    return top.split("**Planned against built**")[1]


def _model_evidence(conn, task_id) -> list:
    """The ``model`` evidence of this Task's modelwriter attempts, in order."""
    prompt = briefing.instructions(select_by_name(carry.MODEL_PROFILE))["prompt_sha256"]
    rows = conn.execute(
        "SELECT evidence -> 'model' FROM attempts WHERE task_id = %s"
        " AND prompt_sha256 = %s ORDER BY id", (task_id, prompt)).fetchall()
    conn.commit()
    return [row[0] for row in rows]


def test_planned_against_built_stands_at_the_top_of_the_pull_request(
        conn, remote, tmp_path, image, model_server, service):
    ran = _run(conn, remote, tmp_path, model_server,
               _green_c(model=[(WORKSPACE, EXTENDED_DSL)]), body=_stated_body())

    assert ran["outcome"] == "reviewing"
    expected = {
        "planned_and_built": {"elements": ["Calc"], "relationships": ["Web -> Calc"]},
        "built_not_planned": {"elements": [], "relationships": []},
        "planned_not_built": {"elements": ["Audit"], "relationships": []}}
    # The briefing carries the identifiers the Task stated, so the Worker
    # uses them.
    stated = ran["briefings"][0].split("## The architecture this Task states")[1]
    assert "- element `Calc` in `Shop` covering `src/c.py`" in stated
    assert "- relationship `Web` -> `Calc`" in stated

    # The three lists stand at the top of the pull request, above the model's
    # diff.
    body = ran["forge"].created[0]["body"]
    block = _planned_block(body)
    assert "- planned and built: elements `Calc`; relationships `Web -> Calc`" in block
    assert "- built but not planned: none" in block
    assert "- planned but not built: elements `Audit`" in block
    assert body.index("**Planned against built**") < body.index("The model's diff:")

    # They are data: kept with the attempt in the queue and in the package.
    assert _model_evidence(conn, ran["task"]) == [{"updated": True, "planned": expected}]
    assert _manifest(conn, ran)["model"]["planned"] == expected


def test_without_a_statement_every_addition_is_built_but_not_planned(
        conn, remote, tmp_path, image, model_server, service):
    ran = _run(conn, remote, tmp_path, model_server,
               _green_c(model=[(WORKSPACE, EXTENDED_DSL)]))

    assert ran["outcome"] == "reviewing"
    expected = {
        "planned_and_built": {"elements": [], "relationships": []},
        "built_not_planned": {"elements": ["Calc"], "relationships": ["Web -> Calc"]},
        "planned_not_built": {"elements": [], "relationships": []}}
    assert _manifest(conn, ran)["model"]["planned"] == expected
    assert "(none: the Task states no intended architecture)" in ran["briefings"][0]
    block = _planned_block(ran["forge"].created[0]["body"])
    assert "- planned and built: none" in block
    assert ("- built but not planned: elements `Calc`; relationships `Web -> Calc`"
            in block)
    assert "- planned but not built: none" in block


def test_a_stated_intended_architecture_runs_the_model_worker_on_its_own(
        conn, remote, tmp_path, image, model_server, service):
    """A Task whose change the model already describes, but that states an
    intended architecture, gets the Model Worker; what it did not add is
    planned but not built."""
    ran = _run(conn, remote, tmp_path, model_server,
               {"test": [(TEST_A_PATH, TEST_A)], "implementation": [("src/a.py", IMPL_A)],
                "report": [(".tomsquad/note.md", NOTE)], "model": []},
               stages_=STAGES_A, body=_stated_body())

    assert ran["outcome"] == "reviewing"
    assert [row[0] for row in _modelwriter_attempts(conn, ran["task"])] == ["pass"]
    briefed = ran["briefings"][0].split(MODEL_BRIEFED)[1]
    assert "(none)" in briefed.split("## Imports the model")[0]
    expected = {
        "planned_and_built": {"elements": [], "relationships": []},
        "built_not_planned": {"elements": [], "relationships": []},
        "planned_not_built": {"elements": ["Calc", "Audit"],
                              "relationships": ["Web -> Calc"]}}
    assert _model_evidence(conn, ran["task"]) == [{"updated": False,
                                                   "planned": expected}]
    body = ran["forge"].created[0]["body"]
    assert "`the Model Worker left the model unchanged`" in _top(body)
    assert ("- planned but not built: elements `Calc`, `Audit`; relationships"
            " `Web -> Calc`" in _planned_block(body))


def test_a_refused_model_worker_built_nothing_of_the_statement(
        conn, remote, tmp_path, image, model_server, service):
    ran = _run(conn, remote, tmp_path, model_server,
               _green_c(model=[(WORKSPACE, ALTERED_DSL)]), body=_stated_body())

    assert ran["outcome"] == "reviewing"
    nothing = {
        "planned_and_built": {"elements": [], "relationships": []},
        "built_not_planned": {"elements": [], "relationships": []},
        "planned_not_built": {"elements": ["Calc", "Audit"],
                              "relationships": ["Web -> Calc"]}}
    evidence_ = _model_evidence(conn, ran["task"])
    assert evidence_ and all(entry == {"updated": False, "planned": nothing}
                             for entry in evidence_)
    assert _manifest(conn, ran)["model"]["planned"] == nothing


def test_verify_computes_planned_against_built_again(
        conn, remote, tmp_path, image, model_server, service):
    """From the two graphs, bound to the model's texts in git, and the
    statement in the Specification the package stores."""
    from agentctl import verify
    ran = _run(conn, remote, tmp_path, model_server,
               _green_c(model=[(WORKSPACE, EXTENDED_DSL)]), body=_stated_body())
    assert ran["outcome"] == "reviewing"
    epoch = queue.task(conn, ran["task"])["claim_epoch"]
    package = evidence.package_dir(ran["project"], ran["task"], epoch)
    manifest = evidence.read_manifest(package)

    points = verify.verify(package, repo=remote["path"], root=manifest["chain"]["root"])
    assert verify.overall(points) == verify.CONFIRMED, [
        (point.name, point.detail) for point in points
        if point.verdict != verify.CONFIRMED]
    assert {point.name: point for point in points}[
        "planned against built"].verdict == verify.CONFIRMED

    def judged(change, *, with_package=True):
        changed = json.loads(json.dumps(manifest))
        change(changed)
        with tempfile.TemporaryDirectory() as scratch:
            repository = verify.Repository(scratch)
            assert not repository.fetch(remote["path"], "repo")
            points = verify.static_points(changed, repository,
                                          package if with_package else None)
        return {point.name: point for point in points}["planned against built"]

    assert judged(lambda m: None).verdict == verify.CONFIRMED
    # Lists that hide what was planned and not built are refuted.
    def hidden(m):
        m["model"]["planned"]["planned_not_built"]["elements"] = []
    point = judged(hidden)
    assert point.verdict == verify.REFUTED and "planned but not built" in point.detail
    # Lists forged to claim more was built: the two graphs say otherwise.
    def claimed(m):
        m["model"]["planned"]["planned_and_built"]["elements"] = ["Calc", "Audit"]
        m["model"]["planned"]["planned_not_built"]["elements"] = []
    assert judged(claimed).verdict == verify.REFUTED
    # Read without the Specification, nothing was planned.
    assert judged(lambda m: None, with_package=False).verdict == verify.REFUTED


def test_the_merge_queue_computes_planned_against_built_again(tmp_path, service):
    """The replay parses both models again: the lists are made from those
    graphs and the Specification's statement."""
    from agentctl import reprove

    class Checkout:
        def export_tree(self, tree, commit):
            text = {"start": BASE_DSL, "head": EXTENDED_DSL}[commit]
            target = Path(tree) / WORKSPACE
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")

    class Judged:
        correlation = {"project": 1, "task": 1, "epoch": 1}

        def check(self, name, judge, *, detail=""):
            judge()

    position = {"stage": carry.MODEL_KIND, "position": f"{carry.MODEL_KIND} 1",
                "paths": [WORKSPACE], "start": "start", "head": "head",
                "changes": [["M", WORKSPACE]]}
    previous = {"model": {"path": WORKSPACE, "updated": True, "added_files": [C_PATH],
                          "uncovered": [C_PATH], "planned": {}},
                "spec_body": _stated_body()}

    renewed = reprove._model_again(Judged(), Checkout(), previous, [position],
                                   added=[C_PATH])["model"]
    assert renewed["planned"] == {
        "planned_and_built": {"elements": ["Calc"], "relationships": ["Web -> Calc"]},
        "built_not_planned": {"elements": [], "relationships": []},
        "planned_not_built": {"elements": ["Audit"], "relationships": []}}


# --- an Implied Relationship: the gate and the lists read what the model declares ----

#: The model on the default branch with a person: the person's relationship to
#: the web app implies one with the system, which the model's text never shows.
PERSON_DSL = BASE_DSL.replace(
    '  model {\n', '  model {\n    user = person "User"\n').replace(
    '    }\n  }\n}\n', '    }\n    user -> web "Uses"\n  }\n}\n')
#: The Model Worker's addition to it: a container for the new file and the
#: person's relationship to it, written above the person's first one, so the
#: relationship the parser implies with the system takes its description.
PERSON_EXTENDED_DSL = PERSON_DSL.replace(
    '      web = container "Web"',
    '      calc = container "Calc" "Calculates" "Python" {\n'
    '        properties {\n'
    '          "tomsquad.paths" "src/c.py"\n'
    '        }\n'
    '      }\n'
    '      web = container "Web"').replace(
    '    user -> web "Uses"\n', '    user -> calc "Calculates"\n    user -> web "Uses"\n')


def _person_document(*, extended=False) -> dict:
    """What the service answers for the model with a person, ids in the order
    written: the implied relationship carries ``linkedRelationshipId`` and no
    tags, as the pinned parser gives it."""
    if not extended:
        containers = [
            _container("3", "Web", "The web app", "src/a.py, tests/**",
                       [{"id": "5", "sourceId": "3", "destinationId": "4",
                         "description": "Reads and writes", "tags": "Relationship"}]),
            _container("4", "Store", "The store", "src/b.py")]
        people = [{"id": "6", "sourceId": "1", "destinationId": "3",
                   "description": "Uses", "tags": "Relationship"},
                  {"id": "7", "sourceId": "1", "destinationId": "2",
                   "description": "Uses", "linkedRelationshipId": "6"}]
    else:
        containers = [
            _container("3", "Calc", "Calculates", "src/c.py"),
            _container("4", "Web", "The web app", "src/a.py, tests/**",
                       [{"id": "6", "sourceId": "4", "destinationId": "5",
                         "description": "Reads and writes", "tags": "Relationship"}]),
            _container("5", "Store", "The store", "src/b.py")]
        people = [{"id": "7", "sourceId": "1", "destinationId": "3",
                   "description": "Calculates", "tags": "Relationship"},
                  {"id": "8", "sourceId": "1", "destinationId": "2",
                   "description": "Calculates", "linkedRelationshipId": "7"},
                  {"id": "9", "sourceId": "1", "destinationId": "4",
                   "description": "Uses", "tags": "Relationship"}]
    return {"id": 1, "name": "Shop", "model": {
        "people": [{"id": "1", "name": "User", "description": "", "properties": {},
                    "relationships": people}],
        "softwareSystems": [{"id": "2", "name": "Shop", "description": "",
                             "properties": {}, "relationships": [],
                             "containers": containers}]}}


DOCUMENTS.update({PERSON_DSL: _person_document(),
                  PERSON_EXTENDED_DSL: _person_document(extended=True)})


def _owner_writes_the_model(remote, tmp_path, text: str) -> None:
    """The owner's own commit on the default branch: the model becomes ``text``."""
    clone = tmp_path / "owner"
    _git("clone", str(remote["path"]), str(clone))
    (clone / WORKSPACE).write_text(text, encoding="utf-8")
    _git("add", "-A", cwd=clone)
    _git("-c", "user.email=owner@localhost", "-c", "user.name=owner",
         "commit", "-m", "the model names its user", cwd=clone)
    _git("push", "origin", "HEAD:main", cwd=clone)


def _implied(graph) -> list:
    names = {str(element.id): element.name for element in graph.elements}
    return [(names[str(item.source)], names[str(item.destination)], item.description)
            for item in graph.relationships if item.implied]


def test_a_person_s_relationship_written_above_the_first_passes_the_model_workers_gate(
        conn, remote, tmp_path, image, model_server, service):
    """Through the whole Task: the Model Worker writes the person's
    relationship to the new container above the person's first one, which
    gives the implied relationship with the system another description. The
    gate holds what the model it started from declares, so the model is
    updated; the implied relationship is in none of the lists and not among
    what was added; `verify` confirms the package."""
    from agentctl import verify
    assert PERSON_DSL.count('user -> web "Uses"') == 1
    _owner_writes_the_model(remote, tmp_path, PERSON_DSL)
    ran = _run(conn, remote, tmp_path, model_server,
               _green_c(model=[(WORKSPACE, PERSON_EXTENDED_DSL)]))

    assert ran["outcome"] == "reviewing"
    assert [row[0] for row in _modelwriter_attempts(conn, ran["task"])] == ["pass"]
    assert _remote_file(remote, _branch(ran["task"]), WORKSPACE) == PERSON_EXTENDED_DSL
    manifest = _manifest(conn, ran)
    assert manifest["model"]["updated"] is True
    base = architecture.Graph.from_json(manifest["model"]["base"]["graph"])
    head = architecture.Graph.from_json(manifest["model"]["head"]["graph"])
    assert _implied(base) == [("User", "Shop", "Uses")]
    assert _implied(head) == [("User", "Shop", "Calculates")]
    assert manifest["model"]["added"] == {
        "elements": ["Shop / Calc (container)"],
        "relationships": ["User -> Shop / Calc: Calculates"]}
    assert manifest["model"]["planned"]["built_not_planned"] == {
        "elements": ["Calc"], "relationships": ["User -> Calc"]}
    assert _model_evidence(conn, ran["task"])[-1]["planned"] == manifest["model"]["planned"]
    body = ran["forge"].created[0]["body"]
    assert "Architecture Model not updated" not in body
    assert "User -> Shop:" not in body

    epoch = queue.task(conn, ran["task"])["claim_epoch"]
    package = evidence.package_dir(ran["project"], ran["task"], epoch)
    points = verify.verify(package, repo=remote["path"], root=manifest["chain"]["root"])
    assert verify.overall(points) == verify.CONFIRMED, [
        (point.name, point.detail) for point in points
        if point.verdict != verify.CONFIRMED]


def test_the_merge_queue_reads_a_marked_graph_as_the_scheduler_does(tmp_path, service):
    """The replay parses both models again, so both carry the mark: the
    person's relationship written above the first is no alteration there
    either, and the lists leave the implied relationship out."""
    from agentctl import reprove

    class Checkout:
        def export_tree(self, tree, commit):
            text = {"start": PERSON_DSL, "head": PERSON_EXTENDED_DSL}[commit]
            target = Path(tree) / WORKSPACE
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")

    judged = []

    class Judged:
        correlation = {"project": 1, "task": 1, "epoch": 1}

        def check(self, name, judge, *, detail=""):
            judge()
            judged.append(name)

    position = {"stage": carry.MODEL_KIND, "position": f"{carry.MODEL_KIND} 1",
                "paths": [WORKSPACE], "start": "start", "head": "head",
                "changes": [["M", WORKSPACE]]}
    previous = {"model": {"path": WORKSPACE, "updated": True, "added_files": [C_PATH],
                          "uncovered": [C_PATH], "planned": {}},
                "spec_body": _stated_body({"elements": [], "relationships": [
                    {"from": "User", "to": "Calc"}, {"from": "User", "to": "Shop"}]})}

    renewed = reprove._model_again(Judged(), Checkout(), previous, [position],
                                   added=[C_PATH])["model"]
    assert "model-additive" in judged and "model-covers" in judged
    assert _implied(architecture.Graph.from_json(renewed["base"]["graph"])) == [
        ("User", "Shop", "Uses")]
    assert renewed["added"]["relationships"] == ["User -> Shop / Calc: Calculates"]
    assert renewed["planned"] == {
        "planned_and_built": {"elements": [], "relationships": ["User -> Calc"]},
        "built_not_planned": {"elements": ["Calc"], "relationships": []},
        "planned_not_built": {"elements": [], "relationships": ["User -> Shop"]}}
