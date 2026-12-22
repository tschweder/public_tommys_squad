"""tests/test_documentation_off.py — what "off" means for documentation and the model.

A benchmark runs the same seed in every Arm: the documentation files and the
Architecture Model stay in the repository, and an Arm switches the squad's own
work on them on or off (`docs.enabled`, `architecture.enabled`). With both
switched off in a project whose repository still holds a stamped unit and a
model, a code Task that changes covered code and adds a file no element covers
runs no docs Worker and no Model Worker, leaves both files as they were, takes
no Architecture Snapshot and gives no Worker an Architecture Excerpt — while
the Decision Record still goes into every Worker's briefing.

The forge and the model are fakes; the remote, the Sandbox, the gates and the
queue are real. Skipped unless ``TOMSQUAD_DOCKER == "1"``.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import briefing, carry, evidence, pdocs  # noqa: E402
from agentctl.profiles import select_by_name  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import (  # noqa: E402,F401
    _branch,
    _claim,
    _git,
    _project_row,
    _release_debug_sink,
    image,
    requires_docker,
)
from test_docs_worker import (  # noqa: E402
    DEFAULT_BRANCH,
    NOTE,
    OWNER,
    REPO_NAME,
    SEED_A,
    TEST_PATH,
    TEST_SOURCE,
    FakeForgejo,
    _deps,
    _remote_file,
    _stage,
    _task,
)

pytestmark = requires_docker

UNIT = "docs/a.md"
UNIT_BODY = "# a module\n\nIt subtracts, by mistake.\n"
MODEL = "docs/architecture/workspace.dsl"
#: The model maps the one module by its exact path, so a new module is covered
#: by no element: with the model switched on, the Model Worker would run.
MODEL_TEXT = (
    'workspace "Demo" {\n'
    '  model {\n'
    '    demo = softwareSystem "Demo" {\n'
    '      properties {\n'
    '        "tomsquad.paths" "tests/**, docs/**, DECISIONS.md"\n'
    '      }\n'
    '      a = container "A" "Adds two numbers." "Python" {\n'
    '        properties {\n'
    '          "tomsquad.paths" "src/a.py"\n'
    '        }\n'
    '      }\n'
    '    }\n'
    '  }\n'
    '}\n')
RECORD = ("# Decisions\n\n"
          "## D1 — The module is documented and modelled\n\n"
          "See [the unit](docs/a.md) and [the model](docs/architecture/workspace.dsl).\n")
IMPL_A = "def add(a, b):\n    return a + b\n"
NEW_MODULE = "src/c.py"
NEW_SOURCE = "def triple(n):\n    return n * 3\n"
STAGES = [
    {"type": "test", "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": ["src/a.py", NEW_MODULE]}]},
    {"type": "report", "workers": [{"profile": "reporter", "paths": []}]},
]
FILES = {
    "test": [(TEST_PATH, TEST_SOURCE)],
    "implementation": [("src/a.py", IMPL_A), (NEW_MODULE, NEW_SOURCE)],
    "report": [(".tomsquad/note.md", NOTE)],
    # What a docs Worker would write, if one ran.
    "docs": [(UNIT, "# a module\n\nIt adds.\n")],
}


@pytest.fixture
def remote(tmp_path):
    """The bare remote: one module with its fresh unit, a model and a record."""
    root = tmp_path / "forge"
    path = root / OWNER / f"{REPO_NAME}.git"
    path.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "--bare", "-b", DEFAULT_BRANCH, str(path)],
                   capture_output=True, check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(path), str(seed)], capture_output=True,
                   check=True)
    (seed / "src").mkdir()
    (seed / "src" / "a.py").write_text(SEED_A, encoding="utf-8")
    (seed / "docs" / "architecture").mkdir(parents=True)
    (seed / MODEL).write_text(MODEL_TEXT, encoding="utf-8")
    (seed / "DECISIONS.md").write_text(RECORD, encoding="utf-8")
    unit = pdocs.mark_fresh("---\ncovers:\n  - src/a.py\n---\n" + UNIT_BODY,
                            ["src/a.py"], pdocs.stamp(seed, ["src/a.py"]))
    (seed / UNIT).write_text(unit, encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed",
         "commit", "-m", "seed", cwd=seed)
    _git("push", "origin", DEFAULT_BRANCH, cwd=seed)
    return {"url": str(root), "path": path, "unit": unit}


def _responder(briefings: list):
    """A scripted Worker that keeps the briefing of every conversation."""
    def respond(request):
        messages = request.get("messages") or []
        first = next((message.get("content") or "" for message in messages
                      if message.get("role") == "user"), "")
        stage = _stage(messages)
        if not any(message.get("role") == "assistant" for message in messages):
            briefings.append((stage, first))
        if any(message.get("role") == "tool" for message in messages):
            return {"content": "done"}
        writes = FILES.get(stage)
        if not writes:
            return {"content": "nothing to do"}
        calls = []
        for path, content in writes:
            calls.append({"name": "read_file", "arguments": {"path": path}})
            calls.append({"name": "write_file",
                          "arguments": {"path": path, "content": content}})
        return {"tool_calls": calls}
    return respond


def _pinned(conn, task_id, profile: str) -> list:
    """The attempts this Task ran on ``profile``, by the instructions they pin."""
    prompt = briefing.instructions(select_by_name(profile))["prompt_sha256"]
    rows = conn.execute(
        "SELECT outcome FROM attempts WHERE task_id = %s AND prompt_sha256 = %s"
        " AND stage_id IS NULL", (task_id, prompt)).fetchall()
    conn.commit()
    return rows


def test_both_switched_off_the_squad_maintains_neither_and_briefs_no_excerpt(
        conn, remote, tmp_path, image):
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch, docs_enabled,"
        " docs_dir, architecture_enabled, architecture_path, decisions_path,"
        " protected_paths)"
        " VALUES ('demo', %s, %s, %s, false, 'docs', false, %s, 'DECISIONS.md',"
        " %s) RETURNING id",
        (OWNER, REPO_NAME, DEFAULT_BRANCH, MODEL, ["DECISIONS.md"])).fetchone()[0]
    conn.commit()
    task_id = _task(conn, stages_=STAGES)
    briefings: list = []
    fake = FakeModel(_responder(briefings))
    url = fake.start()
    forge = FakeForgejo()
    try:
        claim = _claim(conn, project_id)
        outcome = carry.carry(conn, claim, _project_row(conn, project_id),
                              _deps(remote, tmp_path, url, forge))
    finally:
        fake.stop()

    assert outcome == "reviewing"
    branch = _branch(task_id)
    # The Task changed the code the unit covers and added a module the model
    # does not cover: with the switches on, both Workers would have run.
    assert _remote_file(remote, branch, "src/a.py") == IMPL_A
    assert _remote_file(remote, branch, NEW_MODULE) == NEW_SOURCE
    # Off: neither Worker ran, and both files are as the seed left them.
    assert _pinned(conn, task_id, carry.DOCS_PROFILE) == []
    assert _pinned(conn, task_id, carry.MODEL_PROFILE) == []
    assert "docs" not in [stage for stage, _text in briefings]
    assert _remote_file(remote, branch, UNIT) == remote["unit"]
    assert _remote_file(remote, branch, MODEL) == MODEL_TEXT
    assert conn.execute("SELECT count(*) FROM architecture_snapshots"
                        " WHERE task_id = %s", (task_id,)).fetchone()[0] == 0
    conn.commit()
    manifest = evidence.read_manifest(evidence.package_dir(project_id, task_id,
                                                           claim.epoch))
    assert "docs" not in manifest and "model" not in manifest
    body = forge.created[0]["body"]
    assert "brought up to date" not in body
    assert "Architecture Model" not in body

    # No Worker is given an Architecture Excerpt; every Worker is given the
    # Decision Record.
    stages_briefed = {stage for stage, _text in briefings}
    assert {"test", "implementation", "report"} <= stages_briefed, stages_briefed
    for stage, text in briefings:
        assert briefing.ARCHITECTURE_HEADING not in text, stage
        assert briefing.DECISIONS_HEADING in text, stage
        assert "## D1 — The module is documented and modelled" in text, stage
