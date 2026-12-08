"""tests/test_docs_task.py — docs Tasks.

A stale unit is rewritten only when someone asks: by a **docs Task**,
which has a ``docs`` Stage and a ``report`` Stage and no test Stage, because its
path gate admits only the unit files it names and so it cannot change code.
The docs Worker writes unit bodies; the Scheduler writes the front
matter — ``covers``, a fresh stamp, ``status: fresh`` — and discards whatever
front matter the Worker wrote. A docs Task has no Acceptance Command and no red
or green verdict, and nothing creates one automatically.

Only two things here are fakes: the Workers' model (``FakeModel``, on
127.0.0.1) and the forge (an in-memory client). The remote is a bare repository
in ``tmp_path``, the Sandbox is real, the gates are real, and every assertion
reads what git and PostgreSQL actually hold. Skipped unless
``TOMSQUAD_DOCKER == "1"``, which the check service sets.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import (  # noqa: E402
    board_mcp, builder, carry, config, debuglog, pdocs, queue, sandbox as sb,
    stages,
)
from agentctl.agent.model import ModelClient  # noqa: E402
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

REPO = Path(__file__).resolve().parent.parent

OWNER = "tommy"
REPO_NAME = "demo"
DEFAULT_BRANCH = "main"
DOCS_DIR = "docs"

UNIT_A = "docs/a.md"
UNIT_B = "docs/b.md"
NEW_UNIT = "docs/new.md"
# Prose with no front matter: it is not a unit and covers nothing.
PLAIN_UNIT = "docs/plain.md"

BODY_A = "# a module\n\nIt adds two numbers.\n"
BODY_B = "# b module\n\nIt subtracts two numbers.\n"
REWRITTEN_A = "# a module\n\nIt adds two numbers, documented as they are now.\n"
REWRITTEN_B = "# b module\n\nIt subtracts two numbers, documented as they are now.\n"

SEED_A = "def add(a, b):\n    return a - b\n"
SEED_B = "def sub(a, b):\n    return a - b\n"

NOTE = "Rewrote the unit from the module as it is.\n"

# A code Task's plan, for the one test that proves no docs Task is created
# without being asked for (the plan contract).
ACCEPTANCE = "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT tests"
TEST_PATH = "tests/test_a.py"
TEST_SOURCE = ("import sys\n"
               "sys.path.insert(0, 'src')\n"
               "\n"
               "def test_add():\n"
               "    import a\n"
               "    assert a.add(1, 2) == 3\n")
IMPL_SOURCE = "def add(a, b):\n    return a + b\n"
CODE_STAGES = [
    {"type": "test",
     "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": ["src/a.py"]}]},
    {"type": "report",
     "workers": [{"profile": "reporter", "paths": []}]},
]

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
    """The bare remote: two modules, their two fresh units, and plain prose.

    ``units`` is the exact text of each unit on the default branch, so a test
    can assert what a docs Worker did not change. Both units start fresh,
    stamped against the module they cover (``pdocs.stamp``).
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

    (seed / PLAIN_UNIT).write_text("# plain prose\n\nNo front matter here.\n",
                                   encoding="utf-8")

    _git("add", "-A", cwd=seed)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed",
         "commit", "-m", "seed", cwd=seed)
    _git("push", "origin", DEFAULT_BRANCH, cwd=seed)
    return {"url": str(root), "path": path, "seed": seed,
            "head": _git("rev-parse", "HEAD", cwd=seed).stdout.strip(),
            "units": units}


def _branch_head(remote, branch) -> str | None:
    proc = _git("rev-parse", "--verify", f"refs/heads/{branch}", cwd=remote["path"])
    return proc.stdout.strip() if proc.returncode == 0 else None


def _remote_file(remote, branch, path) -> str | None:
    proc = _git("cat-file", "-p", f"{branch}:{path}", cwd=remote["path"])
    return proc.stdout if proc.returncode == 0 else None


def _branch_tree(remote, branch, tmp_path, files) -> Path:
    """The named files of ``branch`` as a tree on disk, for ``pdocs.stamp``."""
    root = tmp_path / f"tree-{branch.replace('/', '-')}"
    for path in files:
        text = _remote_file(remote, branch, path)
        assert text is not None, f"{path} is missing from {branch}"
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return root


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


# The docs briefing names its one unit and the globs that unit covers; the
# scripted Worker reads them back out of the briefing, which is also how these
# tests assert that it does.

def _section(messages, heading: str) -> str:
    for message in messages:
        if message.get("role") != "user":
            continue
        text = message.get("content") or ""
        if "docs — Worker" not in text:
            continue
        section = text.partition(f"## {heading}\n")[2].partition("\n## ")[0]
        return section
    return ""


def _bullets(section: str) -> list[str]:
    return [line[2:].strip() for line in section.splitlines()
            if line.startswith("- ")]


def _briefed_unit(messages) -> str | None:
    found = _bullets(_section(messages, "Unit"))
    return found[0] if found else None


def _briefed_covers(messages) -> list[str]:
    return _bullets(_section(messages, "Covers"))


def _docs_responder(writes: dict):
    """A scripted docs Worker: write ``writes[unit]`` for the unit it was given.

    ``writes`` maps the unit the briefing names to the ``(path, content)`` the
    Worker writes — usually the unit itself, and something else when a test
    needs a Worker that reaches for a file it may not change.
    """
    def respond(request):
        messages = request.get("messages") or []
        if any(message.get("role") == "tool" for message in messages):
            return {"content": "done"}
        unit = _briefed_unit(messages)
        if unit is None:
            if any(".tomsquad/facts.md" in (message.get("content") or "")
                   for message in messages):
                return {"tool_calls": [{"name": "write_file",
                                        "arguments": {"path": ".tomsquad/note.md",
                                                      "content": NOTE}}]}
            return {"content": "nothing to do"}
        write = writes.get(unit)
        if write is None:
            return {"content": "nothing to do"}
        path, content = write
        # A Worker may not overwrite a path it has not read.
        # A docs Worker rewrites a unit that already exists, so it reads it
        # first; a unit that is not there yet answers with a failed read.
        return {"tool_calls": [
            {"name": "read_file", "arguments": {"path": path}},
            {"name": "write_file",
             "arguments": {"path": path, "content": content}}]}
    return respond


def _code_stage(messages):
    """Which Stage briefed this Worker, read from the briefing's own line."""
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


def _code_responder(files):
    """A scripted code Worker: read each path, then write ``files[stage]``.

    A Worker may not overwrite a path it has not read, so the
    scripted Worker reads every path first — the unit it reaches for included.
    """
    def respond(request):
        messages = request.get("messages") or []
        if any(message.get("role") == "tool" for message in messages):
            return {"content": "done"}
        writes = files.get(_code_stage(messages)) or []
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

    def start(responder):
        fake = FakeModel(responder)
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
        " VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        (slug, OWNER, REPO_NAME, DEFAULT_BRANCH, docs, DOCS_DIR),
    ).fetchone()[0]


def _docs_task(conn, slug="demo", *, units, title="refresh the units",
               actor="planner", release=True) -> int:
    """A parked docs Task, created by the SQL function, and released."""
    task_id = conn.execute(
        "SELECT tomsquad_create_docs_task(%s, %s, %s, %s::jsonb, 0, %s)",
        (slug, title, "Document the covered modules as they are.",
         json.dumps(units), actor),
    ).fetchone()[0]
    if release:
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
        "SELECT state, kind, acceptance, branch, base_sha, head_sha, pr_number,"
        " pr_url, failure_reason, claimed_by, claim_epoch FROM tasks WHERE id = %s",
        (task_id,)).fetchone()
    names = ("state", "kind", "acceptance", "branch", "base_sha", "head_sha",
             "pr_number", "pr_url", "failure_reason", "claimed_by", "claim_epoch")
    return dict(zip(names, row))


def _doc_rows(conn, project_id) -> dict:
    """The project's ``doc_units`` rows, path -> (status, stale_since, stamp)."""
    return {
        path: (status, stale_since, stamp)
        for path, status, stale_since, stamp in conn.execute(
            "SELECT path, status, stale_since_task, stamp FROM doc_units"
            " WHERE project_id = %s ORDER BY path", (project_id,)).fetchall()
    }


def _plan_rows(conn, task_id) -> list:
    """(stage ordinal, stage type, worker ordinal, profile, paths)."""
    return conn.execute(
        "SELECT s.ordinal, s.type, w.ordinal, w.profile, w.paths"
        " FROM task_stages s JOIN task_workers w ON w.stage_id = s.id"
        " WHERE s.task_id = %s ORDER BY s.ordinal, w.ordinal",
        (task_id,)).fetchall()


def _declared_units(conn, task_id) -> list:
    return conn.execute(
        "SELECT path, covers FROM task_doc_units WHERE task_id = %s ORDER BY path",
        (task_id,)).fetchall()


# --- the two creation paths, and the role that is the lock ---------------------


def _planner_factory(conn):
    """The Planner's role, re-applied per call — ``SET ROLE`` is transactional."""
    def factory():
        conn.rollback()
        conn.execute("SET ROLE tomsquad_planner")
        conn.commit()
        return conn
    return factory


def _as_owner(conn) -> None:
    conn.rollback()
    conn.execute("RESET ROLE")
    conn.commit()


def _create_task(conn, **arguments) -> dict:
    response = board_mcp.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": "create_task", "arguments": arguments}},
        _planner_factory(conn),
    )
    return response["result"]


def test_the_planner_creates_a_parked_docs_task_and_cannot_release_it(conn):
    """Parked, with its units, and no way out."""
    project_id = _project(conn)
    conn.commit()

    result = _create_task(
        conn, kind="docs", project="demo", title="refresh a unit",
        body="Document src/a.py as it is.", priority=2,
        units=[{"path": UNIT_A, "covers": ["src/a.py"]}])

    assert result["isError"] is False, result
    _as_owner(conn)

    task_id = conn.execute(
        "SELECT id FROM tasks WHERE title = 'refresh a unit'").fetchone()[0]
    assert str(task_id) in result["content"][0]["text"]
    assert "parked" in result["content"][0]["text"]

    row = _status(conn, task_id)
    assert (row["state"], row["kind"], row["acceptance"]) == ("parked", "docs", "")
    created_by, priority = conn.execute(
        "SELECT created_by, priority FROM tasks WHERE id = %s", (task_id,)).fetchone()
    assert (created_by, priority) == ("planner", 2)

    # the Stages the SQL function builds: docs, then report — no test Stage
    assert [(ordinal, type_) for ordinal, type_, _w, _p, _paths
            in _plan_rows(conn, task_id)] == [(1, "docs"), (2, "report")]
    assert _plan_rows(conn, task_id) == [
        (1, "docs", 1, "docwriter", [UNIT_A]),
        (2, "report", 1, "reporter", []),
    ]
    assert _declared_units(conn, task_id) == [(UNIT_A, ["src/a.py"])]

    # the Planner's role can create it and cannot release it
    conn.execute("SET ROLE tomsquad_planner")
    with pytest.raises(psycopg.Error):
        conn.execute("SELECT tomsquad_release(%s, 'planner')", (task_id,))
    conn.rollback()
    conn.execute("RESET ROLE")
    conn.commit()
    assert _status(conn, task_id)["state"] == "parked"


def test_create_task_refuses_a_docs_task_for_a_project_without_docs(conn):
    """The opt-in is the lock, on the Planner's tool too."""
    project_id = _project(conn, "no-docs", docs=False)
    conn.commit()

    result = _create_task(
        conn, kind="docs", project="no-docs", title="nope", body="b",
        units=[{"path": UNIT_A, "covers": ["src/a.py"]}])

    assert result["isError"] is True, result
    assert "docs" in result["content"][0]["text"]
    _as_owner(conn)
    assert conn.execute("SELECT count(*) FROM tasks WHERE project_id = %s",
                        (project_id,)).fetchone()[0] == 0


def test_the_panel_creates_one_through_the_human_function(conn):
    """The panel's own function, and the human's release."""
    project_id = _project(conn)
    conn.commit()

    conn.execute("SET ROLE tomsquad_panel")
    task_id = conn.execute(
        "SELECT tomsquad_human_create_docs_task('demo', 'the human asks',"
        " 'Document both modules.', %s::jsonb, 0, 'panel')",
        (json.dumps([{"path": UNIT_A, "covers": ["src/a.py"]},
                     {"path": UNIT_B}]),),
    ).fetchone()[0]
    conn.commit()
    conn.execute("RESET ROLE")
    conn.commit()

    assert _status(conn, task_id)["state"] == "parked"
    assert _status(conn, task_id)["kind"] == "docs"
    # one docwriter Worker per unit, in the order the caller gave them, and the
    # second unit keeps its own covers (the column is NULL, not an empty list)
    assert _plan_rows(conn, task_id) == [
        (1, "docs", 1, "docwriter", [UNIT_A]),
        (1, "docs", 2, "docwriter", [UNIT_B]),
        (2, "report", 1, "reporter", []),
    ]
    assert _declared_units(conn, task_id) == [(UNIT_A, ["src/a.py"]), (UNIT_B, None)]

    # the human's own function releases it; only the human's action does
    queue.approve(conn, task_id, "panel")
    conn.execute("SET ROLE tomsquad_panel")
    released = conn.execute("SELECT tomsquad_release(%s, 'panel')",
                            (task_id,)).fetchone()[0]
    conn.commit()
    conn.execute("RESET ROLE")
    conn.commit()
    assert released is True
    assert _status(conn, task_id)["state"] == "queued"


# --- the units' validation and the function's own checks -----------------------


def test_validate_docs_units_accepts_a_unit_and_refuses_a_bad_one():
    """Only a .md file under the docs directory, once."""
    assert stages.validate_docs_units(
        [{"path": UNIT_A, "covers": ["src/a.py"]}], docs_dir=DOCS_DIR
    ) == [{"path": UNIT_A, "covers": ["src/a.py"]}]
    # covers absent keeps the unit's own: it is carried as None, not as []
    assert stages.validate_docs_units([{"path": UNIT_A}], docs_dir=DOCS_DIR) \
        == [{"path": UNIT_A, "covers": None}]

    for bad in ([],                                    # nothing to do
                [{"path": "src/a.py"}],                # outside the docs dir
                [{"path": "docs/changes/7.md"}],       # a changelog fragment
                [{"path": "docs/notes.txt"}],          # not Markdown
                [{"path": "../docs/a.md"}],            # escapes the tree
                [{"path": UNIT_A}, {"path": UNIT_A}],  # the same unit twice
                [{"path": UNIT_A, "covers": []}],      # covers that cover nothing
                [{"path": UNIT_A, "covers": ["/etc/passwd"]}],
                ["docs/a.md"]):                        # not a mapping
        with pytest.raises(stages.StagesError):
            stages.validate_docs_units(bad, docs_dir=DOCS_DIR)


def test_tomsquad_create_docs_task_refuses_a_bad_unit_directly(conn):
    """The function is the lock, not the Planner's tool."""
    _project(conn)
    conn.commit()

    conn.execute("SET ROLE tomsquad_planner")
    for units in ([{"path": "src/a.py", "covers": ["src/a.py"]}],
                  [{"path": "docs/changes/7.md"}],
                  [{"path": "docs/notes.txt"}],
                  []):
        with pytest.raises(psycopg.Error):
            conn.execute(
                "SELECT tomsquad_create_docs_task('demo', 't', 'b', %s::jsonb, 0,"
                " 'planner')", (json.dumps(units),))
        conn.rollback()
        conn.execute("SET ROLE tomsquad_planner")
    conn.execute("RESET ROLE")
    conn.commit()

    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM task_doc_units").fetchone()[0] == 0


# --- the docs Stage: one unit, one gate, and the front matter ------------------


def test_a_run_leaves_the_unit_fresh_with_the_stamp_of_its_covered_files(
        conn, remote, tmp_path, image, model_server):
    """The whole point."""
    project_id = _project(conn)
    task_id = _docs_task(conn, units=[{"path": UNIT_A, "covers": ["src/a.py"]}])
    project = _project_row(conn, project_id)
    _, url = model_server(_docs_responder({UNIT_A: (UNIT_A, REWRITTEN_A)}))
    forge = FakeForgejo()
    claim = _claim(conn, project_id)
    before = _branch_head(remote, DEFAULT_BRANCH)

    assert carry.carry(conn, claim, project, _deps(remote, tmp_path, url, forge)) \
        == "reviewing"

    branch = _branch(task_id)
    text = _remote_file(remote, branch, UNIT_A)
    unit = pdocs.load_unit(text)
    # the Task's covers, a fresh status and no stale_since — written by the
    # Scheduler, never by the model
    assert unit.covers == ("src/a.py",)
    assert unit.status == "fresh"
    assert unit.stale_since is None
    # the Worker's body, byte for byte
    assert unit.body == REWRITTEN_A
    # the stamp is the one the covered files' content hashes to
    tree = _branch_tree(remote, branch, tmp_path, ["src/a.py"])
    assert unit.stamp == pdocs.stamp(tree, ["src/a.py"])
    # a docs Task changes no code: the file the unit covers is byte for byte
    # the file it covered before
    assert _remote_file(remote, branch, "src/a.py") == SEED_A

    # the queue's row mirrors the unit
    assert _doc_rows(conn, project_id) == {UNIT_A: ("fresh", None, unit.stamp)}

    # the unit nobody asked about is byte for byte the unit the Task started from
    assert _remote_file(remote, branch, UNIT_B) == remote["units"][UNIT_B]
    # a docs Task writes no changelog fragment
    assert _remote_file(remote, branch, f"docs/changes/{task_id}.md") is None
    # and nothing reached the default branch
    assert _branch_head(remote, DEFAULT_BRANCH) == before
    assert _remote_file(remote, DEFAULT_BRANCH, UNIT_A) == remote["units"][UNIT_A]


def test_front_matter_the_worker_wrote_is_replaced(
        conn, remote, tmp_path, image, model_server):
    """Only the Scheduler writes covers, stamp, status, stale_since."""
    project_id = _project(conn)
    task_id = _docs_task(conn, units=[{"path": UNIT_A, "covers": ["src/a.py"]}])
    project = _project_row(conn, project_id)
    forged = ("---\n"
              "covers:\n"
              "  - src/b.py\n"
              "stamp: deadbeef\n"
              "status: stale\n"
              "stale_since: 424242\n"
              "---\n" + REWRITTEN_A)
    _, url = model_server(_docs_responder({UNIT_A: (UNIT_A, forged)}))
    forge = FakeForgejo()

    assert carry.carry(conn, _claim(conn, project_id), project,
                       _deps(remote, tmp_path, url, forge)) == "reviewing"

    unit = pdocs.load_unit(_remote_file(remote, _branch(task_id), UNIT_A))
    assert unit.covers == ("src/a.py",)      # the Task's, not the Worker's
    assert unit.status == "fresh"
    assert unit.stale_since is None
    assert unit.stamp != "deadbeef"
    assert unit.body == REWRITTEN_A
    assert _doc_rows(conn, project_id) == {UNIT_A: ("fresh", None, unit.stamp)}


def test_a_new_unit_gets_the_covers_its_task_declared(
        conn, remote, tmp_path, image, model_server):
    """Units are created only by a docs Task."""
    project_id = _project(conn)
    task_id = _docs_task(conn, units=[{"path": NEW_UNIT, "covers": ["src/b.py"]}])
    project = _project_row(conn, project_id)
    body = "# b module\n\nIt subtracts two numbers.\n"
    _, url = model_server(_docs_responder({NEW_UNIT: (NEW_UNIT, body)}))
    forge = FakeForgejo()

    assert carry.carry(conn, _claim(conn, project_id), project,
                       _deps(remote, tmp_path, url, forge)) == "reviewing"

    branch = _branch(task_id)
    unit = pdocs.load_unit(_remote_file(remote, branch, NEW_UNIT))
    assert unit.covers == ("src/b.py",)
    assert unit.status == "fresh" and unit.stale_since is None
    assert unit.body == body
    assert unit.stamp == pdocs.stamp(
        _branch_tree(remote, branch, tmp_path, ["src/b.py"]), ["src/b.py"])
    assert _doc_rows(conn, project_id) == {NEW_UNIT: ("fresh", None, unit.stamp)}
    # the units the Task did not name are untouched
    assert _remote_file(remote, branch, UNIT_A) == remote["units"][UNIT_A]
    assert _remote_file(remote, branch, UNIT_B) == remote["units"][UNIT_B]


def test_a_docs_worker_editing_a_source_file_fails_the_paths_gate(
        conn, remote, tmp_path, image, model_server):
    """Its path gate admits only the unit it names — never code."""
    project_id = _project(conn)
    task_id = _docs_task(conn, units=[{"path": UNIT_A, "covers": ["src/a.py"]}])
    project = _project_row(conn, project_id)
    _, url = model_server(_docs_responder(
        {UNIT_A: ("src/a.py", "def add(a, b):\n    return 0\n")}))
    forge = FakeForgejo()
    before = _branch_head(remote, DEFAULT_BRANCH)

    assert carry.carry(conn, _claim(conn, project_id), project,
                       _deps(remote, tmp_path, url, forge)) == "failed"

    row = _status(conn, task_id)
    assert row["state"] == "failed"
    assert row["failure_reason"].startswith("paths: "), row["failure_reason"]
    assert "src/a.py" in row["failure_reason"]

    branch = _branch(task_id)
    # the refused attempt's change never reached the branch
    assert _remote_file(remote, branch, "src/a.py") == SEED_A
    assert _remote_file(remote, branch, UNIT_A) == remote["units"][UNIT_A]
    assert _doc_rows(conn, project_id) == {}
    assert _remote_file(remote, branch, f"docs/changes/{task_id}.md") is None
    assert len(forge.created) == 1
    assert forge.created[0]["title"].startswith("WIP: ")
    assert _branch_head(remote, DEFAULT_BRANCH) == before


def test_a_unit_with_no_covers_anywhere_fails_the_docs_gate(
        conn, remote, tmp_path, image, model_server):
    """A unit that covers nothing is not a unit the Task can stamp."""
    project_id = _project(conn)
    # the Task declares no covers and docs/plain.md has no front matter of its own
    task_id = _docs_task(conn, units=[{"path": PLAIN_UNIT}])
    project = _project_row(conn, project_id)
    _, url = model_server(_docs_responder({PLAIN_UNIT: (PLAIN_UNIT, "# prose\n")}))
    forge = FakeForgejo()

    assert carry.carry(conn, _claim(conn, project_id), project,
                       _deps(remote, tmp_path, url, forge)) == "failed"

    row = _status(conn, task_id)
    assert row["state"] == "failed"
    assert row["failure_reason"].startswith("docs: "), row["failure_reason"]
    assert PLAIN_UNIT in row["failure_reason"]
    assert _remote_file(remote, _branch(task_id), PLAIN_UNIT) == \
        _remote_file(remote, DEFAULT_BRANCH, PLAIN_UNIT)
    assert _doc_rows(conn, project_id) == {}


def test_the_docs_task_ends_in_exactly_one_pull_request(
        conn, remote, tmp_path, image, model_server):
    """Two units, two Workers, one Stage — and one pull request."""
    project_id = _project(conn)
    task_id = _docs_task(conn, units=[{"path": UNIT_A, "covers": ["src/a.py"]},
                                      {"path": UNIT_B, "covers": ["src/b.py"]}])
    project = _project_row(conn, project_id)
    _, url = model_server(_docs_responder({UNIT_A: (UNIT_A, REWRITTEN_A),
                                           UNIT_B: (UNIT_B, REWRITTEN_B)}))
    forge = FakeForgejo()

    assert carry.carry(conn, _claim(conn, project_id), project,
                       _deps(remote, tmp_path, url, forge)) == "reviewing"

    branch = _branch(task_id)
    assert pdocs.load_unit(_remote_file(remote, branch, UNIT_A)).body == REWRITTEN_A
    assert pdocs.load_unit(_remote_file(remote, branch, UNIT_B)).body == REWRITTEN_B
    assert _doc_rows(conn, project_id) == {
        UNIT_A: ("fresh", None, pdocs.load_unit(_remote_file(remote, branch, UNIT_A)).stamp),
        UNIT_B: ("fresh", None, pdocs.load_unit(_remote_file(remote, branch, UNIT_B)).stamp),
    }

    assert len(forge.created) == 1
    pull = forge.created[0]
    assert pull["title"] == f"Task {task_id} — refresh the units"
    assert pull["head"]["ref"] == branch
    # a docs Task's body is the ordinary Success Report: no stale-unit section,
    # because it flags nothing
    assert "Stale documentation units:" not in pull["body"]
    assert "Reporter's note:" in pull["body"]
    assert NOTE.strip() in pull["body"]

    row = _status(conn, task_id)
    assert row["state"] == "reviewing"
    assert row["pr_number"] == pull["number"]
    assert row["head_sha"] == _branch_head(remote, branch)
    # exactly one docs Task exists: nothing created another
    assert conn.execute("SELECT count(*) FROM tasks WHERE kind = 'docs'"
                        ).fetchone()[0] == 1


def test_a_code_task_creates_no_docs_task(conn, remote, tmp_path, image,
                                          model_server):
    """Nothing creates a docs Task automatically."""
    project_id = _project(conn)
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task('demo', 'fix add', 'a goal', %s,"
        " %s::jsonb, 0, 'planner')",
        (ACCEPTANCE, json.dumps(CODE_STAGES))).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    project = _project_row(conn, project_id)
    _, url = model_server(_code_responder({
        "test": [(TEST_PATH, TEST_SOURCE)],
        "implementation": [("src/a.py", IMPL_SOURCE)],
        "report": [(".tomsquad/note.md", NOTE)],
    }))
    forge = FakeForgejo()

    assert carry.carry(conn, _claim(conn, project_id), project,
                       _deps(remote, tmp_path, url, forge)) == "reviewing"

    assert _status(conn, task_id)["kind"] == "code"
    assert conn.execute("SELECT count(*) FROM tasks WHERE kind = 'docs'"
                        ).fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM task_doc_units").fetchone()[0] == 0
    # the code Task is the one that was created, and it is the one that ran
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1
