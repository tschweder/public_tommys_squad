"""tests/test_pdocs_task.py — documentation in every Task.

For a project that opted in, every code Task that reaches its pull request
leaves the documentation honest at no token cost: the Scheduler
writes the Task's changelog fragment and marks stale every unit whose covered
paths the Task changed, in the Task's own branch, lists them in the pull
request, and refuses any Worker that tries to write a unit itself. A project
that has not opted in is byte for byte the Task it always was.

Only two things here are fakes: the Workers' model (``FakeModel``, on
127.0.0.1) and the forge (an in-memory client). The remote is a bare repository
in ``tmp_path``, the Sandbox is real, the gates are real, and every assertion
reads what git and PostgreSQL actually hold. Skipped unless
``TOMSQUAD_DOCKER == "1"``, which the check service sets.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import (  # noqa: E402
    attempt, builder, carry, config, debuglog, pdocs, queue, sandbox as sb,
)
from agentctl.agent.model import ModelClient  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import (  # noqa: E402,F401
    _branch,
    _claim,
    _git,
    _project_row,
    _release_debug_sink,
    _stage_of,
    events,
    image,
    requires_docker,
)

REPO = Path(__file__).resolve().parent.parent

OWNER = "tommy"
REPO_NAME = "demo"
DEFAULT_BRANCH = "main"

ACCEPTANCE = "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT tests"

# The seed: two modules, and the one the Task will change is wrong on purpose,
# so the test Stage is red before the implementation Stage exists.
SEED_A = "def add(a, b):\n    return a - b\n"
SEED_B = "def sub(a, b):\n    return a - b\n"
IMPL_SOURCE = "def add(a, b):\n    return a + b\n"

TEST_PATH = "tests/test_a.py"
TEST_SOURCE = ("import sys\n"
               "sys.path.insert(0, 'src')\n"
               "\n"
               "def test_add():\n"
               "    import a\n"
               "    assert a.add(1, 2) == 3\n")
NOTE = "Fixed add() so the tests pass.\n"

UNIT_A = "docs/a.md"
UNIT_B = "docs/b.md"
BODY_A = "# a module\n\nIt adds two numbers.\n"
BODY_B = "# b module\n\nIt subtracts two numbers.\n"
NEW_UNIT = "docs/new.md"
NEW_UNIT_TEXT = ("---\n"
                 "covers:\n"
                 "  - src/b.py\n"
                 "stamp: ''\n"
                 "status: fresh\n"
                 "stale_since: null\n"
                 "---\n"
                 "# a unit a Worker tried to create\n")

# The plan a Task runs: the implementation Worker may change only the module.
STAGES = [
    {"type": "test",
     "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": ["src/a.py"]}]},
    {"type": "report",
     "workers": [{"profile": "reporter", "paths": []}]},
]

# The same plan, with the docs directory inside the implementation Worker's
# paths: what refuses its write there is the protected gate, not the path gate.
STAGES_WITH_DOCS = [
    {"type": "test",
     "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": ["src/", "docs/"]}]},
    {"type": "report",
     "workers": [{"profile": "reporter", "paths": []}]},
]

# A Task whose change no unit covers: a third module, and the test for it.
STAGES_UNCOVERED = [
    {"type": "test",
     "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": ["src/c.py"]}]},
    {"type": "report",
     "workers": [{"profile": "reporter", "paths": []}]},
]

TEST_C_PATH = "tests/test_c.py"
TEST_C_SOURCE = ("import sys\n"
                 "sys.path.insert(0, 'src')\n"
                 "\n"
                 "def test_triple():\n"
                 "    import c\n"
                 "    assert c.triple(2) == 6\n")
C_PATH = "src/c.py"
C_SOURCE = "def triple(n):\n    return n * 3\n"

pytestmark = requires_docker


# --- the remote: a bare repository, as a forge would hold it -------------------


def _unit_text(covers, stamp, *, status="fresh", stale_since="null", body=BODY_A) -> str:
    """A unit's text, with the four front matter keys in their fixed order."""
    lines = ["---", "covers:"]
    lines += [f"  - {cover}" for cover in covers]
    lines += [f"stamp: {stamp}", f"status: {status}",
              f"stale_since: {stale_since}", "---"]
    return "\n".join(lines) + "\n" + body


@pytest.fixture
def remote(tmp_path):
    """The bare remote, seeded with two modules and their two fresh units.

    ``units`` is the exact text of each unit on the default branch, so a test
    can assert what a Worker may not have changed. The stamp is the module's
    own (``pdocs.stamp``), so both units start fresh.
    """
    root = tmp_path / "forge"
    path = root / OWNER / f"{REPO_NAME}.git"
    path.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "--bare", "-b", DEFAULT_BRANCH, str(path)],
                   capture_output=True, check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(path), str(seed)],
                   capture_output=True, check=True)
    (seed / "README.md").write_text("hello\n", encoding="utf-8")
    (seed / "src").mkdir()
    (seed / "src" / "a.py").write_text(SEED_A, encoding="utf-8")
    (seed / "src" / "b.py").write_text(SEED_B, encoding="utf-8")

    units = {}
    for rel, covers, body in ((UNIT_A, ["src/a.py"], BODY_A),
                              (UNIT_B, ["src/b.py"], BODY_B)):
        target = seed / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        text = _unit_text(covers, pdocs.stamp(seed, covers), body=body)
        target.write_text(text, encoding="utf-8")
        units[rel] = text

    _git("add", "-A", cwd=seed)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed",
         "commit", "-m", "seed", cwd=seed)
    _git("push", "origin", DEFAULT_BRANCH, cwd=seed)
    return {"url": str(root), "path": path, "head": _git("rev-parse", "HEAD",
                                                         cwd=seed).stdout.strip(),
            "units": units}


def _branch_head(remote, branch) -> str | None:
    proc = _git("rev-parse", "--verify", f"refs/heads/{branch}", cwd=remote["path"])
    return proc.stdout.strip() if proc.returncode == 0 else None


def _remote_file(remote, branch, path) -> str | None:
    proc = _git("cat-file", "-p", f"{branch}:{path}", cwd=remote["path"])
    return proc.stdout if proc.returncode == 0 else None


# --- only two fakes: the forge and the model ----------------------------------


class FakeForgejo:
    """An in-memory `ForgejoClient`; what `carry()` asks it to do is the point."""

    def __init__(self):
        self.pulls = []
        self.created = []
        self.edited = []

    def find_open_pull(self, owner, repo, head):
        for pull in self.pulls:
            if pull["state"] == "open" and pull["head"]["ref"] == head:
                return pull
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
        pull = self.get_pull(owner, repo, number)
        pull.update(fields)
        self.edited.append((number, fields))
        return pull

    def get_pull(self, owner, repo, number):
        for pull in self.pulls:
            if pull["number"] == number:
                return pull
        raise KeyError(number)


def _responder(files):
    """A scripted Worker: read each path it writes, then write `files[stage]`.

    A Worker may not overwrite a path it has not read, so the
    scripted Worker reads every path first — exactly what the real one must do.
    A read of a path that is not there yet is an ordinary failed tool result.
    """
    def respond(request):
        messages = request.get("messages") or []
        if any(message.get("role") == "tool" for message in messages):
            return {"content": "done"}
        writes = files.get(_stage_of(messages)) or []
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
        fake = FakeModel(_responder(files))
        url = fake.start()
        servers.append(fake)
        return fake, url

    yield start
    for fake in servers:
        fake.stop()


# --- the queue's side of the setup --------------------------------------------


def _project(conn, slug="demo", *, docs=True) -> int:
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch, docs_enabled, docs_dir)"
        " VALUES (%s, %s, %s, %s, %s, 'docs') RETURNING id",
        (slug, OWNER, REPO_NAME, DEFAULT_BRANCH, docs),
    ).fetchone()[0]


def _task(conn, slug="demo", *, stages=None) -> int:
    import json
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task(%s, 'add a function', 'a goal', %s,"
        " %s::jsonb, 0, 'planner')",
        (slug, ACCEPTANCE, json.dumps(stages or STAGES)),
    ).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    return task_id


def _deps(remote, tmp_path, model_url, forge=None):
    return carry.Deps(
        engine=config.EngineSettings(),
        forge=forge if forge is not None else FakeForgejo(),
        model=ModelClient(config.ModelSettings(
            base_url=model_url, model_id="fake-model", api_key=None)),
        model_id="fake-model",
        git_user="tomsquad-bot",
        git_token="bot-token",
        forge_url=remote["url"],
        root=tmp_path / "checkouts",
        paused=lambda project_id: False,
        clock=time.monotonic,
    )


def _status(conn, task_id) -> dict:
    row = conn.execute(
        "SELECT state, branch, base_sha, head_sha, pr_number, pr_url, failure_reason,"
        " claimed_by, claim_epoch FROM tasks WHERE id = %s", (task_id,)).fetchone()
    names = ("state", "branch", "base_sha", "head_sha", "pr_number", "pr_url",
             "failure_reason", "claimed_by", "claim_epoch")
    return dict(zip(names, row))


def _doc_rows(conn, project_id) -> dict:
    """The project's ``doc_units`` rows, path -> (status, stale_since, stamp)."""
    return {
        path: (status, stale_since, stamp)
        for path, status, stale_since, stamp in conn.execute(
            "SELECT path, status, stale_since_task, stamp FROM doc_units"
            " WHERE project_id = %s ORDER BY path", (project_id,)).fetchall()
    }


def _green():
    """The three Stages, all passing."""
    return {
        "test": [(TEST_PATH, TEST_SOURCE)],
        "implementation": [("src/a.py", IMPL_SOURCE)],
        "report": [(".tomsquad/note.md", NOTE)],
    }


def _briefings(monkeypatch):
    """Every briefing this Task rendered, in order.

    The loop runs inside the one Attempt seam — for a docs Worker too,
    whose briefing that seam renders through the caller's own renderer.
    """
    captured = []
    real = attempt.run_worker

    def record(**kwargs):
        captured.append(kwargs["briefing"])
        return real(**kwargs)

    monkeypatch.setattr(attempt, "run_worker", record)
    return captured


# --- a code Task of an opted-in project ----------------------------------------


def test_an_opted_in_project_gets_its_fragment_and_flags_the_unit_it_made_stale(
        conn, remote, tmp_path, image, model_server, events, monkeypatch):
    project_id = _project(conn, docs=True)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server(_green())
    forge = FakeForgejo()
    claim = _claim(conn, project_id)
    before = _branch_head(remote, DEFAULT_BRANCH)
    briefings = _briefings(monkeypatch)

    assert carry.carry(conn, claim, project, _deps(remote, tmp_path, url, forge)) \
        == "reviewing"

    branch = _branch(task_id)

    # 1. the changelog fragment, rendered by the Scheduler from its own facts
    fragment = _remote_file(remote, branch, f"docs/changes/{task_id}.md")
    assert fragment is not None, "the Task reached its pull request with no fragment"
    assert f"Task {task_id} — add a function" in fragment
    assert "M src/a.py" in fragment
    assert "A tests/test_a.py" in fragment
    assert "Note (model text)" in fragment
    assert NOTE.strip() in fragment

    # 2. the unit whose covered path the Task changed is stale, with the Task's
    #    id, and only its front matter moved: the body and the stamp it recorded
    #    are the ones it started with (a stale unit still describes the revision
    #    it was stamped against)
    unit = pdocs.load_unit(_remote_file(remote, branch, UNIT_A))
    seed = pdocs.load_unit(remote["units"][UNIT_A])
    assert (unit.status, unit.stale_since) == ("stale", task_id)
    assert unit.covers == ("src/a.py",)
    assert unit.stamp == seed.stamp
    assert _remote_file(remote, branch, UNIT_A).endswith(BODY_A)

    # ... and the recomputation is what flagged it: the branch's own src/a.py no
    # longer hashes to the stamp the unit carries
    on_the_branch = _remote_file(remote, branch, "src/a.py").encode()
    assert unit.stamp != hashlib.sha256(
        f"src/a.py\0{hashlib.sha256(on_the_branch).hexdigest()}\n".encode()).hexdigest()

    # 3. the other unit is byte for byte the unit the Task started from
    assert _remote_file(remote, branch, UNIT_B) == remote["units"][UNIT_B]

    # 4. the pull request lists the stale unit, and only it
    assert len(forge.created) == 1
    body = forge.created[0]["body"]
    assert not forge.created[0]["title"].startswith("WIP: ")
    assert "Stale documentation units:" in body
    assert f"- {UNIT_A}" in body
    assert UNIT_B not in body

    # 5. the queue's own record, for every unit the pass read: the one
    #    this Task made stale carries the Task's id and the stamp it started
    #    with, and the one it did not touch carries its own declaration
    unit_b = pdocs.load_unit(remote["units"][UNIT_B])
    assert _doc_rows(conn, project_id) == {
        UNIT_A: ("stale", task_id, seed.stamp),
        UNIT_B: ("fresh", None, unit_b.stamp)}

    # 6. every code Worker of the Task was told the units and the fragment are
    #    off limits; the one more Worker a stale unit brings — the docs Worker,
    #    which this scripted model leaves doing nothing — was given that unit
    code = [text for text in briefings if "## Units to bring up to date" not in text]
    assert len(briefings) == 4 and len(code) == 3
    assert f"- {UNIT_A} — covers `src/a.py`" in briefings[2]
    for briefing in code:
        assert f"- {UNIT_A}" in briefing
        assert f"- {UNIT_B}" in briefing
        assert "- docs/changes/**" in briefing

    # 7. nothing reached the default branch
    assert _branch_head(remote, DEFAULT_BRANCH) == before
    assert _remote_file(remote, DEFAULT_BRANCH,
                        f"docs/changes/{task_id}.md") is None

    # 8. the two events the Scheduler records
    flagged = [fields for component, kind, fields in events
               if component == "scheduler" and kind == "docs.flagged"]
    assert flagged and flagged[0]["units"] == [UNIT_A]
    fragments = [fields for component, kind, fields in events
                 if component == "scheduler" and kind == "docs.fragment"]
    assert fragments and fragments[0]["path"] == f"docs/changes/{task_id}.md"


def test_a_task_that_changes_no_covered_path_lists_none(
        conn, remote, tmp_path, image, model_server):
    """The fragment is every code Task's; the list says so when the
    Task made no unit stale."""
    project_id = _project(conn, docs=True)
    task_id = _task(conn, stages=STAGES_UNCOVERED)
    project = _project_row(conn, project_id)
    _, url = model_server({
        "test": [(TEST_C_PATH, TEST_C_SOURCE)],
        "implementation": [(C_PATH, C_SOURCE)],
        "report": [(".tomsquad/note.md", NOTE)],
    })
    forge = FakeForgejo()
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project, _deps(remote, tmp_path, url, forge)) \
        == "reviewing"

    branch = _branch(task_id)
    assert _remote_file(remote, branch, f"docs/changes/{task_id}.md") is not None
    assert _remote_file(remote, branch, UNIT_A) == remote["units"][UNIT_A]
    assert _remote_file(remote, branch, UNIT_B) == remote["units"][UNIT_B]
    # A Task that flagged nothing still makes the directory readable —
    # both units are recorded, with the status and the stamp their own front
    # matter declares.
    assert _doc_rows(conn, project_id) == {
        UNIT_A: ("fresh", None, pdocs.load_unit(remote["units"][UNIT_A]).stamp),
        UNIT_B: ("fresh", None, pdocs.load_unit(remote["units"][UNIT_B]).stamp)}

    body = forge.created[0]["body"]
    assert "Stale documentation units:" in body
    # The list is followed by the matrix and the Evidence Package's section.
    stale = body.split("Stale documentation units:")[1].split("Red/green matrix")[0]
    assert stale.strip() == "none"


def test_an_implementation_worker_writing_a_unit_fails_the_protected_gate(
        conn, remote, tmp_path, image, model_server):
    """Only the Scheduler and a docs Task write a unit."""
    project_id = _project(conn, docs=True)
    task_id = _task(conn, stages=STAGES_WITH_DOCS)
    project = _project_row(conn, project_id)
    _, url = model_server({
        "test": [(TEST_PATH, TEST_SOURCE)],
        "implementation": [(UNIT_A, "# a rewritten unit\n")],
        "report": [(".tomsquad/note.md", NOTE)],
    })
    forge = FakeForgejo()
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project, _deps(remote, tmp_path, url, forge)) \
        == "failed"

    row = _status(conn, task_id)
    assert row["state"] == "failed"
    assert row["failure_reason"].startswith("protected: "), row["failure_reason"]
    assert UNIT_A in row["failure_reason"]

    branch = _branch(task_id)
    # the Worker's write never reached the branch
    assert _remote_file(remote, branch, UNIT_A) == remote["units"][UNIT_A]
    # the failure path writes neither a fragment nor a flag
    assert _remote_file(remote, branch, f"docs/changes/{task_id}.md") is None
    assert _doc_rows(conn, project_id) == {}
    assert len(forge.created) == 1
    assert forge.created[0]["title"].startswith("WIP: ")
    assert "Stale documentation units:" not in forge.created[0]["body"]


def test_an_implementation_worker_creating_a_unit_fails_the_protected_gate(
        conn, remote, tmp_path, image, model_server):
    """No code Task creates a unit."""
    project_id = _project(conn, docs=True)
    task_id = _task(conn, stages=STAGES_WITH_DOCS)
    project = _project_row(conn, project_id)
    _, url = model_server({
        "test": [(TEST_PATH, TEST_SOURCE)],
        "implementation": [(NEW_UNIT, NEW_UNIT_TEXT)],
        "report": [(".tomsquad/note.md", NOTE)],
    })
    forge = FakeForgejo()
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project, _deps(remote, tmp_path, url, forge)) \
        == "failed"

    row = _status(conn, task_id)
    assert row["failure_reason"].startswith("protected: "), row["failure_reason"]
    assert NEW_UNIT in row["failure_reason"]

    branch = _branch(task_id)
    assert _remote_file(remote, branch, NEW_UNIT) is None
    assert _remote_file(remote, branch, f"docs/changes/{task_id}.md") is None
    assert _doc_rows(conn, project_id) == {}


def test_a_failed_task_draft_carries_neither_a_fragment_nor_a_flag(
        conn, remote, tmp_path, image, model_server):
    """The failure path writes neither."""
    project_id = _project(conn, docs=True)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server({
        "test": [(TEST_PATH, TEST_SOURCE), ("src/a.py", IMPL_SOURCE)],
        "implementation": [("src/a.py", IMPL_SOURCE)],
        "report": [(".tomsquad/note.md", NOTE)],
    })
    forge = FakeForgejo()
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project, _deps(remote, tmp_path, url, forge)) \
        == "failed"

    assert _status(conn, task_id)["failure_reason"].startswith("paths: ")
    branch = _branch(task_id)
    assert _remote_file(remote, branch, f"docs/changes/{task_id}.md") is None
    assert _remote_file(remote, branch, UNIT_A) == remote["units"][UNIT_A]
    assert _doc_rows(conn, project_id) == {}
    assert len(forge.created) == 1
    assert forge.created[0]["title"].startswith("WIP: ")
    assert "Stale documentation units:" not in forge.created[0]["body"]


def test_a_project_without_docs_gets_no_fragment_and_no_protected_docs_paths(
        conn, remote, tmp_path, image, model_server, events, monkeypatch):
    """A project that has not opted in gets nothing written into its
    repository, and its briefings are the ones they always were."""
    project_id = _project(conn, docs=False)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server(_green())
    forge = FakeForgejo()
    claim = _claim(conn, project_id)
    before = _branch_head(remote, DEFAULT_BRANCH)
    briefings = _briefings(monkeypatch)

    assert carry.carry(conn, claim, project, _deps(remote, tmp_path, url, forge)) \
        == "reviewing"

    branch = _branch(task_id)
    assert _remote_file(remote, branch, f"docs/changes/{task_id}.md") is None
    assert _remote_file(remote, branch, UNIT_A) == remote["units"][UNIT_A]
    assert _remote_file(remote, branch, UNIT_B) == remote["units"][UNIT_B]
    assert _doc_rows(conn, project_id) == {}
    assert _branch_head(remote, DEFAULT_BRANCH) == before

    assert len(briefings) == 3
    for briefing in briefings:
        assert f"- {UNIT_A}" not in briefing
        assert f"- {UNIT_B}" not in briefing
        assert "- docs/changes/**" not in briefing

    assert forge.created[0]["body"]
    assert "Stale documentation units:" not in forge.created[0]["body"]
    assert [kind for _c, kind, _f in events if kind.startswith("docs.")] == []
