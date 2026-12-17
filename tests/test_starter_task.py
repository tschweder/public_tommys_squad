"""tests/test_starter_task.py — a Task of a project whose starter pull request waits.

A project created from now on keeps documentation and an Architecture Model,
and its starter pull request adds their files. Until the owner merges it, the
project works as one without either: its Tasks run no Model Worker and no Docs
Worker, write no changelog fragment, take no Architecture Snapshot and so list
no architecture Finding. Once the files are on the default branch the next
Task runs with both. A project that never asked for a starter pull request is
exactly what it was: a model it opted into and does not hold is reported as
missing, as before.

The forge, the model and the Structurizr service are the fakes of
``tests/test_model_worker.py``; the remote, the Sandbox, the gates and the queue
are real. Skipped unless ``TOMSQUAD_DOCKER == "1"``.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import briefing, carry, projects, queue, stages, starter  # noqa: E402
from agentctl.profiles import select_by_name  # noqa: E402
from _support import (  # noqa: E402,F401
    _branch,
    _claim,
    _git,
    _project_row,
    _release_debug_sink,
    events,
    image,
    requires_docker,
)
from test_model_worker import (  # noqa: E402,F401
    BASE_DSL,
    DEFAULT_BRANCH,
    EXTENDED_DSL,
    OWNER,
    REPO_NAME,
    SEED_A,
    SEED_B,
    STAGES_C,
    WORKSPACE,
    FakeForgejo,
    _deps,
    _green_c,
    _modelwriter_attempts,
    _remote_file,
    _task,
    model_server,
    service,
)

pytestmark = requires_docker


def _seed(tmp_path, files: dict) -> dict:
    root = tmp_path / "forge"
    path = root / OWNER / f"{REPO_NAME}.git"
    path.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "--bare", "-b", DEFAULT_BRANCH, str(path)],
                   capture_output=True, check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(path), str(seed)], capture_output=True,
                   check=True)
    for rel, text in files.items():
        target = seed / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed",
         "commit", "-m", "seed", cwd=seed)
    _git("push", "origin", DEFAULT_BRANCH, cwd=seed)
    return {"url": str(root), "path": path}


#: What a new project's repository holds before its starter pull request is merged.
NEW = {"src/a.py": SEED_A, "src/b.py": SEED_B}
#: The same once it is merged, with the owner's model on top of the empty one.
MERGED = {**NEW, WORKSPACE: BASE_DSL, "docs/README.md": starter.DOCS_README}
#: The owner committed the model, and the docs directory holds nothing else.
MODEL_ONLY = {**NEW, WORKSPACE: BASE_DSL}
#: A new Documentation Unit a code Task names, covering the file it adds.
NEW_UNIT = {"path": "docs/calc.md", "covers": ["src/c.py"]}


def _project(conn, *, asked: bool) -> int:
    projects.sync_projects(conn, [{
        "slug": "demo", "owner": OWNER, "repo": REPO_NAME,
        "default_branch": DEFAULT_BRANCH, "concurrency_limit": 1,
        "worker_image": None, "protected_paths": [],
        "docs": {"enabled": True, "directory": "docs"},
        "architecture": {"enabled": True, "path": WORKSPACE},
    }])
    project_id = conn.execute("SELECT id FROM projects WHERE slug = 'demo'").fetchone()[0]
    if asked:
        starter.request(conn, project_id)
    conn.commit()
    return project_id


def _named_task(conn, units) -> int:
    """A released code Task whose Specification names new units."""
    body = stages.with_new_units(stages.render_body("triple a number", []), units)
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task('demo', 'triple a number', %s,"
        " 'python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT tests',"
        " %s::jsonb, 0, 'planner')", (body, json.dumps(STAGES_C))).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    return task_id


def _run(conn, remote, tmp_path, model_server, *, asked: bool, units=None):
    project_id = _project(conn, asked=asked)
    task_id = _named_task(conn, units) if units else _task(conn, STAGES_C)
    url, seen, _briefings = model_server(_green_c(model=[(WORKSPACE, EXTENDED_DSL)]))
    forge = FakeForgejo()
    outcome = carry.carry(conn, _claim(conn, project_id), _project_row(conn, project_id),
                          _deps(remote, tmp_path, url, forge))
    return {"outcome": outcome, "task": task_id, "project": project_id,
            "forge": forge, "seen": seen}


def _docwriter_attempts(conn, task_id) -> list:
    prompt = briefing.instructions(select_by_name(carry.DOCS_PROFILE))["prompt_sha256"]
    rows = conn.execute("SELECT outcome FROM attempts WHERE task_id = %s"
                        " AND prompt_sha256 = %s", (task_id, prompt)).fetchall()
    conn.commit()
    return rows


def _paths(remote, ref, prefix) -> list:
    proc = _git("ls-tree", "-r", "--name-only", ref, "--", prefix, cwd=remote["path"])
    return sorted(line for line in proc.stdout.splitlines() if line)


def _snapshots(conn, task_id) -> int:
    count = conn.execute("SELECT count(*) FROM architecture_snapshots"
                         " WHERE task_id = %s", (task_id,)).fetchone()[0]
    conn.commit()
    return count


def test_a_task_of_a_project_whose_starter_pull_request_waits_runs_without_both(
        conn, tmp_path, image, model_server, service, events):
    remote = _seed(tmp_path, NEW)
    ran = _run(conn, remote, tmp_path, model_server, asked=True)

    assert ran["outcome"] == "reviewing"
    branch = _branch(ran["task"])
    # No Model Worker, though the Task added a file no model covers.
    assert _modelwriter_attempts(conn, ran["task"]) == []
    assert "model" not in ran["seen"]
    assert _remote_file(remote, branch, WORKSPACE) is None
    # No Architecture Snapshot, so no excerpt and no architecture Finding.
    assert _snapshots(conn, ran["task"]) == 0
    body = ran["forge"].created[0]["body"]
    assert "architecture-" not in body
    assert "Architecture Model" not in body
    # No documentation: no Docs Worker and no changelog fragment.
    assert _docwriter_attempts(conn, ran["task"]) == []
    assert _paths(remote, branch, "docs") == []
    waited = [fields for _c, kind, fields in events if kind == "starter.waiting"]
    assert waited and waited[0]["docs"] is True and waited[0]["architecture"] is True
    # The Task's own work is what it always was.
    assert _remote_file(remote, branch, "src/c.py") is not None
    assert queue.task(conn, ran["task"])["state"] == "reviewing"


def test_once_the_files_are_merged_the_next_task_runs_with_both(
        conn, tmp_path, image, model_server, service):
    remote = _seed(tmp_path, MERGED)
    ran = _run(conn, remote, tmp_path, model_server, asked=True)

    assert ran["outcome"] == "reviewing"
    branch = _branch(ran["task"])
    assert _snapshots(conn, ran["task"]) == 1
    assert [row[0] for row in _modelwriter_attempts(conn, ran["task"])] == ["pass"]
    assert _remote_file(remote, branch, WORKSPACE) == EXTENDED_DSL
    assert _paths(remote, branch, "docs/changes") != []


def test_a_project_that_never_asked_is_what_it_was(
        conn, tmp_path, image, model_server, service):
    """The same new repository, opted in by its file but with no starter
    request: the missing model is snapshotted and reported as it always was,
    and the changelog fragment is written."""
    remote = _seed(tmp_path, NEW)
    ran = _run(conn, remote, tmp_path, model_server, asked=False)

    assert ran["outcome"] == "reviewing"
    assert _snapshots(conn, ran["task"]) == 1
    assert "architecture-invalid" in ran["forge"].created[0]["body"]
    assert _paths(remote, _branch(ran["task"]), "docs/changes") != []


def test_a_waiting_task_that_names_a_new_unit_writes_none(
        conn, tmp_path, image, model_server, service):
    """The one trigger of the Docs Worker that a new repository can have."""
    remote = _seed(tmp_path, NEW)
    ran = _run(conn, remote, tmp_path, model_server, asked=True, units=[NEW_UNIT])

    assert ran["outcome"] == "reviewing"
    branch = _branch(ran["task"])
    assert _docwriter_attempts(conn, ran["task"]) == []
    assert _remote_file(remote, branch, NEW_UNIT["path"]) is None
    assert _paths(remote, branch, "docs") == []


def test_the_same_task_with_documentation_runs_the_docs_worker(
        conn, tmp_path, image, model_server, service):
    """The control: a project that never asked runs the Docs Worker for it."""
    remote = _seed(tmp_path, NEW)
    ran = _run(conn, remote, tmp_path, model_server, asked=False, units=[NEW_UNIT])

    assert ran["outcome"] == "reviewing"
    assert _docwriter_attempts(conn, ran["task"]) != []


def test_with_only_documentation_waiting_the_model_still_runs(
        conn, tmp_path, image, model_server, service):
    """The sections wait one by one: the owner's model is on the default
    branch, the docs directory holds nothing but it."""
    remote = _seed(tmp_path, MODEL_ONLY)
    ran = _run(conn, remote, tmp_path, model_server, asked=True, units=[NEW_UNIT])

    assert ran["outcome"] == "reviewing"
    branch = _branch(ran["task"])
    assert _snapshots(conn, ran["task"]) == 1
    assert [row[0] for row in _modelwriter_attempts(conn, ran["task"])] == ["pass"]
    assert _remote_file(remote, branch, WORKSPACE) == EXTENDED_DSL
    assert _docwriter_attempts(conn, ran["task"]) == []
    assert _paths(remote, branch, "docs/changes") == []
    assert _remote_file(remote, branch, NEW_UNIT["path"]) is None


def _docs_task(conn, units) -> int:
    task_id = conn.execute(
        "SELECT tomsquad_create_docs_task('demo', 'document the code', %s,"
        " %s::jsonb, 0, 'planner')",
        ("Document the covered modules as they are.", json.dumps(units))).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    return task_id


def test_a_docs_task_claimed_while_documentation_waits_is_refused_with_the_reason(
        conn, tmp_path, image, model_server, service):
    """A Docs Task already in the queue — filed before, or by the human — asks
    no model and writes no unit: it ends in its draft pull request saying
    why."""
    remote = _seed(tmp_path, NEW)
    project_id = _project(conn, asked=True)
    task_id = _docs_task(conn, [NEW_UNIT])
    url, seen, _briefings = model_server({})
    forge = FakeForgejo()

    outcome = carry.carry(conn, _claim(conn, project_id), _project_row(conn, project_id),
                          _deps(remote, tmp_path, url, forge))

    assert outcome == "failed"
    assert seen == []
    assert _remote_file(remote, _branch(task_id), NEW_UNIT["path"]) is None
    reason = queue.task(conn, task_id)["failure_reason"] or ""
    assert "starter pull request" in reason, reason
    assert forge.created and forge.created[0]["title"].startswith("WIP: ")
