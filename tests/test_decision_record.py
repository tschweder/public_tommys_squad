"""tests/test_decision_record.py — one file every agent is given.

A Target Project that opts in keeps its decisions in one Markdown file, each
entry with a link to where the decision lives (``agentctl/decisions.py`` reads
it; ``tests/test_decisions.py`` holds the reading). This file holds what makes
it the single source and not one more document nobody opens:

- **The project file opts in**, the path is a Protected Path for every Worker,
  and the Queue's cache carries it.
- **The builder records it** for every new default-branch head, with the
  Project Outline, because the Planner holds no repository.
- **The Planner's system message carries it**, and ``list_projects`` names it.
- **Every Worker's Task Briefing carries it**, read by the Scheduler at the
  commit the Task starts from; the Evidence Package holds what was carried.
- **A change that removes a file an entry links is an advisory Finding.**

The tests that drive the real ``carry`` through real Sandboxes are skipped
unless ``TOMSQUAD_DOCKER == "1"``, which the check service sets.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import (briefing, builder, carry, decision_store, decisions,  # noqa: E402
                      evidence, findings, outline_refresh, planner_tools, projects,
                      queue, verify)
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from agentctl.tph import prompt as tph_prompt  # noqa: E402
from agentctl.tph import server as tph_server  # noqa: E402
from _support import (  # noqa: E402,F401
    _claim,
    _git,
    _project_row,
    _release_debug_sink,
    events,
    image,
    requires_docker,
)
from agentctl.tph import sessions as tph_sessions  # noqa: E402
from test_tph_service import (  # noqa: E402,F401
    _endpoint,
    _reply,
    planner_conn_factory,
    tph_servers,
    wait_until,
)
from test_carry import (  # noqa: E402,F401
    DEFAULT_BRANCH,
    FakeForgejo,
    OWNER,
    REPO_NAME,
    _attempts,
    _deps,
    forge_root,
)

RECORD = """\
# Decisions

## D1 — The architecture is modelled in Structurizr

The model is [the workspace](docs/architecture/workspace.dsl).

## D2 — The old adder stays until the new one is proven

It lives in [legacy.py](legacy.py).
"""

FILES = {
    "DECISIONS.md": RECORD,
    "docs/architecture/workspace.dsl": "workspace {}\n",
    "legacy.py": "def old_add(a, b):\n    return a + b\n",
}


def tree_with(root: Path, files: dict) -> Path:
    for name, content in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return root


# --- the project file --------------------------------------------------------


def project_file(tmp_path, extra: str = "") -> Path:
    path = tmp_path / "demo.yaml"
    path.write_text(
        "slug: demo\nowner: tommy\nrepo: demo-repo\ndefault_branch: main\n"
        "concurrency_limit: 1\nworker_image: null\nprotected_paths: []\n" + extra,
        encoding="utf-8")
    return path


def test_a_project_that_says_nothing_keeps_no_record(tmp_path):
    project = projects.load_project(project_file(tmp_path))

    assert project["decisions"] == {"enabled": False, "path": None}
    assert "DECISIONS.md" not in projects.protected_paths(project)


def test_an_opted_in_project_keeps_it_at_decisions_md_unless_it_names_a_path(tmp_path):
    default = projects.load_project(project_file(
        tmp_path, "decisions:\n  enabled: true\n"))
    named = projects.load_project(project_file(
        tmp_path, "decisions:\n  enabled: true\n  path: docs/decisions.md\n"))

    assert default["decisions"] == {"enabled": True, "path": "DECISIONS.md"}
    assert named["decisions"] == {"enabled": True, "path": "docs/decisions.md"}


def test_the_record_is_a_protected_path_for_every_worker(tmp_path):
    project = projects.load_project(project_file(
        tmp_path, "decisions:\n  enabled: true\n  path: docs/decisions.md\n"))

    assert "docs/decisions.md" in projects.protected_paths(project)


@pytest.mark.parametrize("section,word", [
    ("decisions: yes\n", "must be a mapping"),
    ("decisions:\n  enabled: true\n  file: x.md\n", "keys outside"),
    ("decisions:\n  enabled: maybe\n", "must be true or false"),
    ("decisions:\n  enabled: true\n  path: /etc/decisions.md\n", "relative path"),
    ("decisions:\n  enabled: true\n  path: ../decisions.md\n", "relative path"),
])
def test_a_decisions_section_the_loader_cannot_read_is_refused(tmp_path, section, word):
    with pytest.raises(ValueError) as refused:
        projects.load_project(project_file(tmp_path, section))
    assert word in str(refused.value)


def test_the_queue_caches_the_path_and_forgets_it_when_the_project_opts_out(
        conn, tmp_path):
    opted_in = projects.load_project(project_file(
        tmp_path, "decisions:\n  enabled: true\n"))
    projects.sync_projects(conn, [opted_in])
    row = conn.execute("SELECT id, decisions_path, protected_paths FROM projects"
                       " WHERE slug = 'demo'").fetchone()
    assert row[1] == "DECISIONS.md" and "DECISIONS.md" in row[2]
    assert decision_store.config(conn, row[0]) == {"path": "DECISIONS.md",
                                                   "expected": []}

    projects.sync_projects(conn, [projects.load_project(project_file(tmp_path))])
    assert decision_store.config(conn, row[0]) is None


def test_a_project_with_an_architecture_model_expects_its_record_to_link_it(
        conn, tmp_path):
    project = projects.load_project(project_file(
        tmp_path, "decisions:\n  enabled: true\narchitecture:\n  enabled: true\n"
                  "  path: docs/architecture/workspace.dsl\n"))
    projects.sync_projects(conn, [project])
    project_id = conn.execute("SELECT id FROM projects WHERE slug = 'demo'"
                              ).fetchone()[0]

    assert decision_store.config(conn, project_id) == {
        "path": "DECISIONS.md", "expected": ["docs/architecture/workspace.dsl"]}


# --- the builder records it for every head -----------------------------------

HEAD_ONE, HEAD_TWO = "a" * 40, "b" * 40


@pytest.fixture()
def _no_remembered_heads():
    outline_refresh._attempted.clear()
    yield
    outline_refresh._attempted.clear()


def make_project(conn, *, record: str | None = "DECISIONS.md") -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, decisions_path)"
        " VALUES ('demo', 'tommy', 'demo-repo', %s) RETURNING id",
        (record,)).fetchone()[0]
    conn.commit()
    return project_id


def builder_project(project_id: int):
    return builder.Project(id=project_id, slug="demo", owner="tommy",
                           repo="demo-repo", default_branch="main",
                           concurrency_limit=1, worker_image=None,
                           protected_paths=())


def exporting(files):
    calls = []

    def export(project, commit, work):
        calls.append(commit)
        return tree_with(Path(work) / "tree", files)

    export.calls = calls
    return export


def stored(conn, project_id) -> list:
    conn.rollback()
    return conn.execute(
        "SELECT commit_sha, path, status, sha256, body, facts FROM decision_records"
        " WHERE project_id = %s ORDER BY id", (project_id,)).fetchall()


def outlines(conn, project_id) -> int:
    conn.rollback()
    return conn.execute("SELECT count(*) FROM project_outlines WHERE project_id = %s",
                        (project_id,)).fetchone()[0]


def test_a_new_head_records_the_record_beside_the_outline(
        conn, monkeypatch, tmp_path, _no_remembered_heads):
    project_id = make_project(conn)
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export", exporting(FILES))

    assert outline_refresh.refresh(conn, builder_project(project_id), tmp_path)

    (commit, path, status, sha256, body, facts), = stored(conn, project_id)
    assert (commit, path, status, body) == (HEAD_ONE, "DECISIONS.md", "valid", RECORD)
    assert sha256 == decisions.read(tree_with(tmp_path / "t", FILES))["sha256"]
    assert [entry["id"] for entry in facts["entries"]] == ["D1", "D2"]
    assert facts["broken"] == []

    latest = decision_store.latest(conn, project_id)
    assert latest["commit"] == HEAD_ONE
    assert decisions.carried(latest["record"]).startswith("# Decisions")


def test_a_head_already_recorded_is_not_read_again_and_a_new_one_is(
        conn, monkeypatch, tmp_path, _no_remembered_heads):
    project_id = make_project(conn)
    export = exporting(FILES)
    head = [HEAD_ONE]
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: head[0])
    monkeypatch.setattr(outline_refresh, "export", export)
    project = builder_project(project_id)

    outline_refresh.refresh(conn, project, tmp_path)
    assert outline_refresh.refresh(conn, project, tmp_path) is None
    assert len(export.calls) == 1 and len(stored(conn, project_id)) == 1

    head[0] = HEAD_TWO
    broken = {name: text for name, text in FILES.items() if name != "legacy.py"}
    monkeypatch.setattr(outline_refresh, "export", exporting(broken))
    outline_refresh.refresh(conn, project, tmp_path)

    rows = stored(conn, project_id)
    assert [row[0] for row in rows] == [HEAD_ONE, HEAD_TWO]
    assert rows[1][5]["broken"] == ["legacy.py"]


def test_a_project_that_opts_in_later_gets_its_record_without_a_second_outline(
        conn, monkeypatch, tmp_path, _no_remembered_heads):
    project_id = make_project(conn, record=None)
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export", exporting(FILES))
    project = builder_project(project_id)
    outline_refresh.refresh(conn, project, tmp_path)
    assert (outlines(conn, project_id), stored(conn, project_id)) == (1, [])

    conn.execute("UPDATE projects SET decisions_path = 'DECISIONS.md' WHERE id = %s",
                 (project_id,))
    conn.commit()
    outline_refresh.refresh(conn, project, tmp_path)

    assert outlines(conn, project_id) == 1
    assert [row[0] for row in stored(conn, project_id)] == [HEAD_ONE]


def test_a_project_that_keeps_no_record_gets_no_row(
        conn, monkeypatch, tmp_path, _no_remembered_heads):
    project_id = make_project(conn, record=None)
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export", exporting(FILES))

    outline_refresh.refresh(conn, builder_project(project_id), tmp_path)

    assert stored(conn, project_id) == []
    assert decision_store.latest(conn, project_id) is None


def test_a_head_without_the_file_is_recorded_as_absent(
        conn, monkeypatch, tmp_path, _no_remembered_heads):
    project_id = make_project(conn)
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export", exporting({"README.md": "x\n"}))

    outline_refresh.refresh(conn, builder_project(project_id), tmp_path)

    (_commit, _path, status, sha256, body, _facts), = stored(conn, project_id)
    assert (status, sha256, body) == ("absent", None, "")


# --- the Planner ----------------------------------------------------------------


def test_the_planners_system_message_carries_the_record(tmp_path):
    prompt = tmp_path / "planner.md"
    prompt.write_text("You are the Planner.\n", encoding="utf-8")
    record = decisions.read(tree_with(tmp_path / "tree", FILES))

    rendered = tph_prompt.system_message(
        prompt, project="demo",
        record={"path": "DECISIONS.md", "commit": HEAD_ONE, "record": record})

    assert rendered.startswith("You are the Planner.")
    assert "## Decision Record of demo" in rendered
    assert f"`DECISIONS.md` at commit {HEAD_ONE[:12]}" in rendered
    assert "## D1 — The architecture is modelled in Structurizr" in rendered
    # How an entry gets in: the human, or a `protected` Task that changes only it.
    assert "`protected` Task" in rendered


def test_a_project_without_a_record_leaves_the_system_message_as_it_was(tmp_path):
    prompt = tmp_path / "planner.md"
    prompt.write_text("You are the Planner.\n", encoding="utf-8")

    assert tph_prompt.system_message(prompt) == "You are the Planner.\n"
    assert tph_prompt.system_message(prompt, project="demo", record=None) \
        == "You are the Planner.\n"


def test_a_record_the_builder_has_not_read_yet_is_named_not_passed_over(tmp_path):
    prompt = tmp_path / "planner.md"
    prompt.write_text("You are the Planner.\n", encoding="utf-8")

    rendered = tph_prompt.system_message(
        prompt, project="demo",
        record={"path": "DECISIONS.md", "commit": None, "record": None})

    assert "keeps a Decision Record at `DECISIONS.md`" in rendered
    assert "`read_file`" in rendered


def test_a_turn_reads_the_record_of_its_sessions_project(
        conn, monkeypatch, tmp_path, _no_remembered_heads):
    project_id = make_project(conn)
    session = conn.execute(
        "INSERT INTO planner_sessions (project_id, title) VALUES (%s, 'a plan')"
        " RETURNING id", (project_id,)).fetchone()[0]
    conn.commit()

    slug, found = tph_server._decision_record(conn, session)
    assert slug == "demo"
    assert found == {"path": "DECISIONS.md", "commit": None, "record": None}

    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export", exporting(FILES))
    outline_refresh.refresh(conn, builder_project(project_id), tmp_path)

    slug, found = tph_server._decision_record(conn, session)
    assert found["commit"] == HEAD_ONE
    assert found["record"]["text"] == RECORD

    conn.execute("UPDATE projects SET decisions_path = NULL WHERE id = %s",
                 (project_id,))
    conn.commit()
    assert tph_server._decision_record(conn, session) == ("demo", None)


def test_a_real_turn_under_the_planners_own_role_is_briefed_with_the_record(
        conn, planner_conn_factory, tph_servers, monkeypatch, tmp_path,
        _no_remembered_heads):
    """The whole way: the builder's row, read by the Planner's database role —
    which the migration must have granted — into the system message the model
    is sent."""
    project_id = make_project(conn)
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export", exporting(FILES))
    outline_refresh.refresh(conn, builder_project(project_id), tmp_path)
    sent = []

    def responder(request):
        sent.append(request["messages"][0])
        return _reply(tool_calls=[{"name": "reply",
                                   "arguments": {"message": "understood"}}])

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        server = tph_servers(conn_factory=planner_conn_factory,
                             endpoint_for=lambda: endpoint)
        session = server.request(
            "POST", "/sessions",
            body=json.dumps({"project": "demo", "title": "t"}).encode())[1]["id"]
        status, _ = server.request(
            "POST", f"/sessions/{session}/messages",
            body=json.dumps({"content": "plan the adder"}).encode())
        assert status == 200
        wait_until(lambda: bool(sent), what="the model request", timeout=10)
        probe = planner_conn_factory()
        try:
            wait_until(lambda: [row["kind"] for row in
                                tph_sessions.events(probe, session)]
                       == ["user", "assistant", "tool_call", "tool_result"],
                       what="the turn to finish",
                       timeout=10)
        finally:
            probe.close()
    finally:
        fake.stop()

    system = sent[0]
    assert system["role"] == "system"
    assert "## Decision Record of demo" in system["content"]
    assert "## D2 — The old adder stays until the new one is proven" in system["content"]


def test_list_projects_names_the_record_of_a_project_that_keeps_one(conn):
    make_project(conn)
    conn.execute("INSERT INTO projects (slug, owner, repo)"
                 " VALUES ('plain', 'tommy', 'plain-repo')")
    conn.commit()

    answer = planner_tools.tool_list_projects(
        {}, conn, ctx=planner_tools.ToolContext(actor="planner"))
    listed = {entry["slug"]: entry["decisions"]
              for entry in json.loads(answer["content"][0]["text"])["projects"]}

    assert listed == {"demo": "DECISIONS.md", "plain": False}


# --- the Worker's briefing -----------------------------------------------------

TASK = {"id": 7, "title": "add a function", "body": "## Goal\n\nadd.\n",
        "task_type": "feature"}
PLAN = {"acceptance": "true", "stages": [
    {"ordinal": 1, "type": "test",
     "workers": [{"ordinal": 1, "profile": "testwriter", "paths": ["tests/"]}]},
    {"ordinal": 2, "type": "implementation",
     "workers": [{"ordinal": 1, "profile": "implementer", "paths": ["add.py"]}]},
    {"ordinal": 3, "type": "report",
     "workers": [{"ordinal": 1, "profile": "reporter", "paths": []}]}]}


def brief(stage_no: int, **fields) -> str:
    stage = PLAN["stages"][stage_no - 1]
    return briefing.worker_briefing(TASK, PLAN, stage, stage["workers"][0], **fields)


def test_every_stages_briefing_carries_the_record(tmp_path):
    record = decisions.read(tree_with(tmp_path, FILES))

    for stage_no in (1, 2, 3):
        text = brief(stage_no, record=record)
        assert briefing.DECISIONS_HEADING in text
        assert "`DECISIONS.md`, as it stands at the commit you start from" in text
        assert "## D2 — The old adder stays until the new one is proven" in text
        assert "You may not change the file." in text


def test_a_briefing_without_a_record_is_byte_for_byte_what_it_was():
    assert brief(2) == brief(2, record=None)
    assert briefing.DECISIONS_HEADING not in brief(2)


def test_the_compact_briefing_keeps_the_record_and_cuts_it(tmp_path):
    files = {**FILES, "DECISIONS.md": RECORD + "\n## D3 — long\n" + "word " * 2000}
    record = decisions.read(tree_with(tmp_path, files))

    full = brief(2, record=record)
    compact = brief(2, record=record, compact=True)

    assert briefing.DECISIONS_HEADING in compact
    assert f"[cut at {decisions.COMPACT_CHARS} characters" in compact
    assert len(compact) < len(full)


def test_a_docs_workers_briefing_carries_the_record_too(tmp_path):
    record = decisions.read(tree_with(tmp_path, FILES))
    docs_plan = {"acceptance": "", "stages": [
        {"ordinal": 1, "type": "docs", "workers": [
            {"ordinal": 1, "profile": "docwriter", "paths": ["docs/adder.md"]}]}]}
    stage = docs_plan["stages"][0]

    def docs_brief(**fields):
        return carry._docs_briefing(TASK, docs_plan, stage, stage["workers"][0],
                                    "docs/adder.md", ["add.py"], **fields)

    assert briefing.DECISIONS_HEADING in docs_brief(record=record)
    assert "## D1 — The architecture is modelled in Structurizr" in docs_brief(
        record=record)
    assert docs_brief() == docs_brief(record=None)
    assert briefing.DECISIONS_HEADING not in docs_brief()


def test_a_broken_link_is_said_in_the_briefing(tmp_path):
    tree = tree_with(tmp_path, FILES)
    (tree / "legacy.py").unlink()

    text = brief(2, record=decisions.read(tree))

    assert "name no file at this commit: `legacy.py`" in text


# --- the Finding ---------------------------------------------------------------


def test_removing_a_file_an_entry_links_is_one_advisory_finding(tmp_path):
    record = decisions.read(tree_with(tmp_path, FILES))
    changes = [("M", "add.py"), ("D", "legacy.py"), ("D", "unrelated.py"),
               ("A", "new.py")]

    found = findings.scan_decisions(changes, record)

    assert [(item.rule, item.path, item.line) for item in found] == [
        ("decisions-orphaned", "legacy.py", 0)]
    assert "entry D2" in found[0].text
    assert findings.RULE_DECISIONS_ORPHANED in findings.RULES


def test_a_project_without_a_record_has_no_such_finding():
    assert findings.scan_decisions([("D", "legacy.py")], None) == []


# --- a real Task Execution — Docker --------------------------------------------

ACCEPTANCE = "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT tests"
BODY = ("## Goal\n\n`add(a, b)` adds two numbers.\n\n## Acceptance criteria\n\n"
        "- K1: add(a, b) returns the sum of two integers.\n")
TESTS = "from add import add\n\n\ndef test_k1_adds():\n    assert add(1, 2) == 3\n"
IMPL = "def add(a, b):\n    return a + b\n"
STAGES = [
    {"type": "test", "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": ["add.py", "legacy.py"]}]},
    {"type": "report", "workers": [{"profile": "reporter", "paths": []}]}]


def _seed_record(forge_root, tmp_path) -> None:
    """Commit the record and what it links onto the default branch."""
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    clone = tmp_path / "record-seed"
    subprocess.run(["git", "clone", str(remote), str(clone)],
                   capture_output=True, check=True)
    tree_with(clone, FILES)
    _git("add", "-A", cwd=clone)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed",
         "commit", "-m", "the decision record", cwd=clone)
    _git("push", "origin", DEFAULT_BRANCH, cwd=clone)


def _stage_of(text: str) -> str | None:
    if "Your tests must fail now" in text:
        return "test"
    if "Make the tests pass without changing them" in text:
        return "implementation"
    if ".tomsquad/facts.md" in text:
        return "report"
    return None


def _worker(*, remove_linked: bool):
    """A scripted Worker that keeps the briefing each Stage was given."""
    briefings: dict = {}
    script = {
        "test": [[{"name": "write_file",
                   "arguments": {"path": "tests/test_add.py", "content": TESTS}}]],
        "implementation": [[{"name": "write_file",
                             "arguments": {"path": "add.py", "content": IMPL}}]
                           + ([{"name": "run", "arguments": {"command": "rm legacy.py"}}]
                              if remove_linked else [])],
        "report": [[{"name": "write_file",
                     "arguments": {"path": ".tomsquad/note.md",
                                   "content": "Added add().\n"}}]]}

    def respond(request):
        messages = request.get("messages") or []
        stage = None
        for message in messages:
            if message.get("role") == "user":
                stage = _stage_of(message.get("content") or "")
                if stage:
                    briefings.setdefault(stage, message["content"])
                    break
        rounds = script.get(stage) or []
        done = sum(1 for message in messages
                   if message.get("role") == "assistant" and message.get("tool_calls"))
        if done >= len(rounds):
            return {"content": "done"}
        return {"tool_calls": rounds[done]}

    respond.briefings = briefings
    return respond


def _run(conn, forge_root, tmp_path, *, record="DECISIONS.md", remove_linked=False):
    _seed_record(forge_root, tmp_path)
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch, decisions_path,"
        " protected_paths) VALUES ('demo', %s, %s, %s, %s, %s) RETURNING id",
        (OWNER, REPO_NAME, DEFAULT_BRANCH, record,
         [record] if record else [])).fetchone()[0]
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task('demo', 'add a function', %s, %s,"
        " %s::jsonb, 0, 'planner')",
        (BODY, ACCEPTANCE, json.dumps(STAGES))).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    respond = _worker(remove_linked=remove_linked)
    fake = FakeModel(respond)
    url = fake.start()
    forge = FakeForgejo()
    try:
        claim = _claim(conn, project_id)
        outcome = carry.carry(conn, claim, _project_row(conn, project_id),
                              _deps(forge_root, tmp_path, url, forge))
    finally:
        fake.stop()
    return SimpleNamespace(
        outcome=outcome, task=task_id, briefings=respond.briefings, forge=forge,
        remote=forge_root / OWNER / f"{REPO_NAME}.git",
        package=evidence.package_dir(project_id, task_id, claim.epoch),
        attempts=_attempts(conn, task_id, claim.epoch))


@requires_docker
def test_every_worker_of_a_task_is_given_the_record_and_the_package_holds_it(
        conn, forge_root, tmp_path, image, events):
    world = _run(conn, forge_root, tmp_path)

    assert world.outcome == "reviewing", world.attempts[-1]
    assert set(world.briefings) == {"test", "implementation", "report"}
    for stage, text in world.briefings.items():
        assert briefing.DECISIONS_HEADING in text, stage
        assert "## D1 — The architecture is modelled in Structurizr" in text, stage
    # The record is a Protected Path: the Worker is told it may not change it.
    assert "- DECISIONS.md" in world.briefings["implementation"]

    held = json.loads((world.package / "files" / "config" / "decisions.json"
                       ).read_text(encoding="utf-8"))
    assert held["status"] == "valid" and held["path"] == "DECISIONS.md"
    assert held["sha256"] == decisions.read(tree_with(tmp_path / "t", FILES))["sha256"]
    assert (world.package / "files" / "config" / "decisions.md"
            ).read_text(encoding="utf-8") == RECORD
    read = [fields for _component, kind, fields in events
            if kind == "decisions.read"]
    assert read and read[-1]["status"] == "valid" and read[-1]["task"] == world.task

    # `verify` reads the same file from the repository at the base commit.
    manifest = evidence.read_manifest(world.package)
    assert manifest["decisions"] == {"path": "DECISIONS.md", "status": "valid",
                                     "sha256": held["sha256"]}
    points = verify.verify(world.package, repo=world.remote,
                           root=manifest["chain"]["root"])
    # The pull request names the record its Workers got: path and hash.
    (pull,) = world.forge.created
    assert "Decision Record given to every Worker of this Task" in pull["body"]
    assert "`DECISIONS.md` at base commit" in pull["body"]
    assert f"sha256 `{held['sha256']}`" in pull["body"]
    by_name = {point.name: point for point in points}
    assert by_name["decision record"].verdict == verify.CONFIRMED, [
        (point.name, point.verdict, point.detail) for point in points]
    assert verify.overall(points) == verify.CONFIRMED, [
        (point.name, point.verdict, point.detail) for point in points
        if point.verdict != verify.CONFIRMED]


@requires_docker
def test_a_package_that_names_another_record_than_the_commit_holds_is_refuted(
        conn, forge_root, tmp_path, image):
    world = _run(conn, forge_root, tmp_path)
    manifest = evidence.read_manifest(world.package)
    forged = {**manifest, "decisions": {**manifest["decisions"], "sha256": "0" * 64}}

    scratch = tmp_path / "scratch.git"
    scratch.mkdir()
    repository = verify.Repository(scratch)
    assert repository.fetch(world.remote, "repo") == ""

    point = verify._decisions(forged, repository)

    assert point.verdict == verify.REFUTED
    assert "not the record" in point.detail


@requires_docker
def test_an_implementation_that_removes_a_linked_file_carries_the_finding(
        conn, forge_root, tmp_path, image):
    world = _run(conn, forge_root, tmp_path, remove_linked=True)

    assert world.outcome == "reviewing", world.attempts[-1]
    found = [finding for (evidence_of,) in conn.execute(
                 "SELECT evidence FROM attempts WHERE task_id = %s ORDER BY id",
                 (world.task,)).fetchall()
             for finding in (evidence_of or {}).get("findings") or []]
    assert [(item["rule"], item["path"]) for item in found] == [
        ("decisions-orphaned", "legacy.py")]


@requires_docker
def test_a_task_of_a_project_without_a_record_runs_as_it_always_did(
        conn, forge_root, tmp_path, image):
    world = _run(conn, forge_root, tmp_path, record=None)

    assert world.outcome == "reviewing", world.attempts[-1]
    assert "Decision Record" not in world.forge.created[-1]["body"]
    for text in world.briefings.values():
        assert briefing.DECISIONS_HEADING not in text
    assert not (world.package / "files" / "config" / "decisions.json").exists()
