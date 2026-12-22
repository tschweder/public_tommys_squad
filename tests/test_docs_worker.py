"""tests/test_docs_worker.py — the docs Worker inside a code Task.

In a project with documentation, a code Task whose change moves the stamp of a
Documentation Unit, or that names a new unit in its body, gets one more Worker
on the ``docwriter`` profile once its implementation is green and before the
report Stage: the same Worker a docs Task runs, in another place. Its path gate
admits the stale units and the named new ones and nothing else, the Scheduler
stamps and writes the front matter itself, and its failure never fails the
Task: the units stay stale and the pull request says so at its top. A Task that
makes no unit stale and names none runs no such Worker.

The forge and the model are fakes; the remote, the Sandbox, the gates and the
queue are real. Skipped unless ``TOMSQUAD_DOCKER == "1"``.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import (  # noqa: E402
    attempt, briefing, carry, config, lifecycle, pdocs, queue, stages,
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
)

pytestmark = requires_docker

OWNER = "tommy"
REPO_NAME = "demo"
DEFAULT_BRANCH = "main"

ACCEPTANCE = "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT tests"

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
BODY_A = "# a module\n\nIt subtracts, by mistake.\n"
BODY_B = "# b module\n\nIt subtracts two numbers.\n"
#: What the docs Worker writes, with a front matter of its own the Scheduler
#: must discard.
REWRITTEN_A = ("---\ncovers:\n  - '**'\nstamp: forged\nstatus: fresh\n---\n"
               "# a module\n\nIt adds two numbers.\n")

C_PATH = "src/c.py"
C_SOURCE = "def triple(n):\n    return n * 3\n"
TEST_C_PATH = "tests/test_c.py"
TEST_C_SOURCE = ("import sys\n"
                 "sys.path.insert(0, 'src')\n"
                 "\n"
                 "def test_triple():\n"
                 "    import c\n"
                 "    assert c.triple(2) == 6\n")
UNIT_C = "docs/c.md"
BODY_C = "# c module\n\nIt triples a number.\n"

STAGES = [
    {"type": "test", "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": ["src/a.py"]}]},
    {"type": "report", "workers": [{"profile": "reporter", "paths": []}]},
]
STAGES_C = [
    {"type": "test", "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": ["src/c.py"]}]},
    {"type": "report", "workers": [{"profile": "reporter", "paths": []}]},
]

#: The phrase only the docs Worker's briefing carries.
DOCS_BRIEFED = "docs Worker"


def _unit_text(covers, stamp, body) -> str:
    lines = ["---", "covers:"] + [f"  - {cover}" for cover in covers]
    lines += [f"stamp: {stamp}", "status: fresh", "stale_since: null", "---"]
    return "\n".join(lines) + "\n" + body


@pytest.fixture
def remote(tmp_path):
    """The bare remote: two modules, each with its fresh unit."""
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
    (seed / "src" / "b.py").write_text(SEED_B, encoding="utf-8")
    units = {}
    for rel, covers, body in ((UNIT_A, ["src/a.py"], BODY_A),
                              (UNIT_B, ["src/b.py"], BODY_B)):
        target = seed / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        text = _unit_text(covers, pdocs.stamp(seed, covers), body)
        target.write_text(text, encoding="utf-8")
        units[rel] = text
    _git("add", "-A", cwd=seed)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed",
         "commit", "-m", "seed", cwd=seed)
    _git("push", "origin", DEFAULT_BRANCH, cwd=seed)
    return {"url": str(root), "path": path, "units": units}


def _remote_file(remote, branch, path) -> str | None:
    proc = _git("cat-file", "-p", f"{branch}:{path}", cwd=remote["path"])
    return proc.stdout if proc.returncode == 0 else None


def _branch_tree(remote, branch, target: Path) -> Path:
    """The files of ``branch`` on the remote, exported into ``target``."""
    target.mkdir(parents=True)
    archive = subprocess.run(["git", "archive", branch], cwd=remote["path"],
                             capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", str(target)], input=archive, check=True)
    return target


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


def _stage(messages) -> str | None:
    for message in messages:
        if message.get("role") != "user":
            continue
        text = message.get("content") or ""
        if DOCS_BRIEFED in text and "## Units to bring up to date" in text:
            return "docs"
        if "Your tests must fail now" in text:
            return "test"
        if "Make the tests pass without changing them" in text:
            return "implementation"
        if ".tomsquad/facts.md" in text:
            return "report"
    return None


def _responder(files, seen):
    """A scripted Worker: for its Stage, read then write each listed file.

    ``files["docs"]`` may be an int, which the fake model answers as an HTTP
    status: the docs Worker's request fails.
    """
    def respond(request):
        messages = request.get("messages") or []
        stage = _stage(messages)
        seen.append(stage)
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
        seen: list = []
        fake = FakeModel(_responder(files, seen))
        url = fake.start()
        servers.append(fake)
        return url, seen

    yield start
    for fake in servers:
        fake.stop()


def _project(conn, *, docs=True) -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch, docs_enabled, docs_dir)"
        " VALUES ('demo', %s, %s, %s, %s, 'docs') RETURNING id",
        (OWNER, REPO_NAME, DEFAULT_BRANCH, docs)).fetchone()[0]
    conn.commit()
    return project_id


def _task(conn, *, stages_=None, body="a goal") -> int:
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task('demo', 'add a function', %s, %s,"
        " %s::jsonb, 0, 'planner')",
        (body, ACCEPTANCE, json.dumps(stages_ or STAGES))).fetchone()[0]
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


def _docwriter_attempts(conn, task_id) -> list:
    """The attempts this Task ran on the ``docwriter`` profile, by their pins."""
    prompt = briefing.instructions(select_by_name(carry.DOCS_PROFILE))["prompt_sha256"]
    rows = conn.execute(
        "SELECT outcome, stage_id, worker_id FROM attempts"
        " WHERE task_id = %s AND prompt_sha256 = %s ORDER BY id",
        (task_id, prompt)).fetchall()
    conn.commit()
    return rows


def _doc_rows(conn, project_id) -> list:
    rows = conn.execute(
        "SELECT path, status, stale_since_task, stamp, body, read_commit FROM doc_units"
        " WHERE project_id = %s ORDER BY path", (project_id,)).fetchall()
    conn.commit()
    return rows


def _run(conn, remote, tmp_path, model_server, files, *, stages_=None, body="a goal",
         docs=True):
    project_id = _project(conn, docs=docs)
    task_id = _task(conn, stages_=stages_, body=body)
    url, seen = model_server(files)
    forge = FakeForgejo()
    outcome = carry.carry(conn, _claim(conn, project_id), _project_row(conn, project_id),
                          _deps(remote, tmp_path, url, forge))
    return outcome, task_id, project_id, forge, seen


def _green(**docs):
    return {"test": [(TEST_PATH, TEST_SOURCE)],
            "implementation": [("src/a.py", IMPL_SOURCE)],
            "report": [(".tomsquad/note.md", NOTE)], **docs}


def _top(body: str) -> str:
    """What the pull request says before its report begins."""
    return body.split("## ")[0]


# --- a unit the Task made stale ----------------------------------------------------


def test_a_code_task_that_changes_covered_code_ends_with_the_unit_rewritten_and_fresh(
        conn, remote, tmp_path, image, model_server, events):
    outcome, task_id, _project_id, forge, seen = _run(
        conn, remote, tmp_path, model_server, _green(docs=[(UNIT_A, REWRITTEN_A)]))

    assert outcome == "reviewing"
    branch = _branch(task_id)
    text = _remote_file(remote, branch, UNIT_A)
    unit = pdocs.load_unit(text)
    # The Worker's body, under the front matter the Scheduler wrote: the
    # unit's own globs, a stamp of the branch's covered file, fresh.
    assert text.endswith("# a module\n\nIt adds two numbers.\n")
    assert unit.covers == ("src/a.py",)
    assert unit.status == "fresh" and unit.stale_since is None
    tree = _branch_tree(remote, branch, tmp_path / "branch")
    assert unit.stamp == pdocs.stamp(tree, ["src/a.py"])
    assert "forged" not in text
    # The other unit is untouched.
    assert _remote_file(remote, branch, UNIT_B) == remote["units"][UNIT_B]

    # One docwriter attempt, outside the plan, after the implementation and
    # before the Reporter, which reads the documentation.
    attempts = _docwriter_attempts(conn, task_id)
    assert [(row[0], row[1], row[2]) for row in attempts] == [("pass", None, None)]
    stages_seen = [stage for stage in seen if stage]
    assert stages_seen.index("docs") > stages_seen.index("implementation")
    assert stages_seen.index("docs") < stages_seen.index("report")

    body = forge.created[0]["body"]
    assert "Documentation units the docs Worker brought up to date:" in body
    assert f"- {UNIT_A}" in body.split("brought up to date:")[1]
    stale = body.split("Stale documentation units:")[1].split("\n\n")[0]
    assert stale.strip() == "none"
    assert "Documentation not refreshed" not in body

    # Its commits sit after the implementation commit.
    log = _git("log", "--format=%s", f"{DEFAULT_BRANCH}..{branch}",
               cwd=remote["path"]).stdout.splitlines()[::-1]
    assert log[-3:] == [f"Task {task_id}: documentation",
                        f"Task {task_id}: documentation front matter",
                        "docs: changelog fragment and stale units"]


def test_a_task_that_touches_no_covered_path_runs_no_docs_worker(
        conn, remote, tmp_path, image, model_server):
    outcome, task_id, _project_id, forge, seen = _run(
        conn, remote, tmp_path, model_server,
        {"test": [(TEST_C_PATH, TEST_C_SOURCE)], "implementation": [(C_PATH, C_SOURCE)],
         "report": [(".tomsquad/note.md", NOTE)], "docs": [(UNIT_A, REWRITTEN_A)]},
        stages_=STAGES_C)

    assert outcome == "reviewing"
    assert _docwriter_attempts(conn, task_id) == []
    assert "docs" not in seen
    body = forge.created[0]["body"]
    assert "brought up to date" not in body
    # The files it added that no unit covers are listed at the top: advisory.
    top = _top(body)
    assert "**Files no documentation unit covers:**" in top
    assert f"`{C_PATH}`" in top and f"`{TEST_C_PATH}`" in top


def test_a_project_without_documentation_runs_no_docs_worker(
        conn, remote, tmp_path, image, model_server):
    outcome, task_id, _project_id, forge, seen = _run(
        conn, remote, tmp_path, model_server, _green(docs=[(UNIT_A, REWRITTEN_A)]),
        docs=False)

    assert outcome == "reviewing"
    assert _docwriter_attempts(conn, task_id) == []
    assert "covers" not in _top(forge.created[0]["body"])


def test_the_docs_worker_cannot_change_a_file_outside_the_stale_units(
        conn, remote, tmp_path, image, model_server):
    outcome, task_id, _project_id, forge, _seen = _run(
        conn, remote, tmp_path, model_server,
        _green(docs=[(UNIT_A, REWRITTEN_A), ("src/a.py", "def add(a, b):\n    return 0\n")]))

    # The Task stays green; the Worker's change never reached the branch.
    assert outcome == "reviewing"
    branch = _branch(task_id)
    assert _remote_file(remote, branch, "src/a.py") == IMPL_SOURCE
    unit = pdocs.load_unit(_remote_file(remote, branch, UNIT_A))
    assert (unit.status, unit.stale_since) == ("stale", task_id)
    assert {row[0] for row in _docwriter_attempts(conn, task_id)} == {"fail"}
    top = _top(forge.created[0]["body"])
    assert "**Documentation not refreshed:**" in top
    assert f"`{UNIT_A}`" in top and "paths" in top


def test_the_docs_worker_cannot_change_another_unit(
        conn, remote, tmp_path, image, model_server):
    outcome, task_id, _project_id, _forge, _seen = _run(
        conn, remote, tmp_path, model_server,
        _green(docs=[(UNIT_A, REWRITTEN_A), (UNIT_B, "# b\n\nrewritten\n")]))

    assert outcome == "reviewing"
    branch = _branch(task_id)
    assert _remote_file(remote, branch, UNIT_B) == remote["units"][UNIT_B]
    assert pdocs.load_unit(_remote_file(remote, branch, UNIT_A)).status == "stale"


def test_its_failure_leaves_the_task_green_and_the_unit_stale_with_the_line(
        conn, remote, tmp_path, image, model_server, events):
    outcome, task_id, _project_id, forge, _seen = _run(
        conn, remote, tmp_path, model_server, _green(docs=500))

    assert outcome == "reviewing"
    assert queue.task(conn, task_id)["state"] == "reviewing"
    branch = _branch(task_id)
    text = _remote_file(remote, branch, UNIT_A)
    unit = pdocs.load_unit(text)
    assert (unit.status, unit.stale_since) == ("stale", task_id)
    assert text.endswith(BODY_A)
    body = forge.created[0]["body"]
    assert not forge.created[0]["title"].startswith("WIP: ")
    top = _top(body)
    assert "**Documentation not refreshed:**" in top
    assert f"`{UNIT_A}` — the docs Worker failed (infra:" in top
    assert f"- {UNIT_A}" in body.split("Stale documentation units:")[1]
    assert any(kind == "docs.worker_unfinished" for _c, kind, _f in events)


def _docwriter_evidence(conn, task_id) -> list:
    """The ``evidence`` of the Task's docs Worker attempts, oldest first."""
    prompt = briefing.instructions(select_by_name(carry.DOCS_PROFILE))["prompt_sha256"]
    rows = conn.execute(
        "SELECT outcome, evidence FROM attempts WHERE task_id = %s"
        " AND prompt_sha256 = %s AND stage_id IS NULL ORDER BY id",
        (task_id, prompt)).fetchall()
    conn.commit()
    return rows


def test_the_docs_workers_passing_attempt_says_whose_it_is_and_what_it_did(
        conn, remote, tmp_path, image, model_server):
    """Its attempt names no Stage and no Worker, as the Model Worker's does;
    its evidence says that it is the docs Worker's, with the units it was given
    and what it refreshed and wrote — what the benchmark's report reads it by."""
    outcome, task_id, _project_id, _forge, _seen = _run(
        conn, remote, tmp_path, model_server, _green(docs=[(UNIT_A, REWRITTEN_A)]))

    assert outcome == "reviewing"
    assert _docwriter_evidence(conn, task_id) == [
        ("pass", {"docs": {"units": [UNIT_A], "refreshed": [UNIT_A], "written": []}})]


@pytest.mark.parametrize("docs, ended", [
    ([(UNIT_A, REWRITTEN_A), ("src/a.py", "def add(a, b):\n    return 0\n")], "fail"),
    (500, "infra_error")])
def test_a_refused_docs_worker_attempt_says_whose_it_is_too(
        conn, remote, tmp_path, image, model_server, docs, ended):
    outcome, task_id, _project_id, _forge, _seen = _run(
        conn, remote, tmp_path, model_server, _green(docs=docs))

    assert outcome == "reviewing"
    found = _docwriter_evidence(conn, task_id)
    assert found and {row[0] for row in found} == {ended}
    for _outcome, kept in found:
        assert kept["docs"] == {"units": [UNIT_A]}


def test_a_gate_that_raises_on_the_workers_text_leaves_the_task_green_and_the_unit_stale(
        conn, remote, tmp_path, image, model_server, events):
    """Front matter the Worker wrote that the reader cannot parse — nested so
    deep that reading it raises — refuses the attempt, never the Task."""
    nested = "---\ncovers: " + "[" * 5000 + "\n---\n# a module\n\nIt adds.\n"
    outcome, task_id, _project_id, forge, _seen = _run(
        conn, remote, tmp_path, model_server, _green(docs=[(UNIT_A, nested)]))

    assert outcome == "reviewing"
    assert queue.task(conn, task_id)["state"] == "reviewing"
    branch = _branch(task_id)
    text = _remote_file(remote, branch, UNIT_A)
    unit = pdocs.load_unit(text)
    assert (unit.status, unit.stale_since) == ("stale", task_id)
    assert text.endswith(BODY_A)
    assert {row[0] for row in _docwriter_attempts(conn, task_id)} == {"fail"}
    top = _top(forge.created[0]["body"])
    assert "**Documentation not refreshed:**" in top
    assert f"`{UNIT_A}` — the docs Worker failed (docs: the gate could not judge" in top
    assert any(kind == "docs.worker_unfinished" for _c, kind, _f in events)


def test_a_unit_the_worker_leaves_unchanged_stays_stale_and_is_named(
        conn, remote, tmp_path, image, model_server):
    outcome, task_id, _project_id, forge, _seen = _run(
        conn, remote, tmp_path, model_server, _green())

    assert outcome == "reviewing"
    assert [row[0] for row in _docwriter_attempts(conn, task_id)] == ["pass"]
    assert pdocs.load_unit(_remote_file(remote, _branch(task_id), UNIT_A)).status \
        == "stale"
    assert (f"`{UNIT_A}` — the docs Worker left it unchanged"
            in _top(forge.created[0]["body"]))


# --- a new unit the Task names ------------------------------------------------------


def _named_body(*units) -> str:
    return stages.with_new_units(stages.render_body("triple a number", []),
                                 list(units))


def test_a_named_unit_is_written_stamped_and_listed(
        conn, remote, tmp_path, image, model_server):
    outcome, task_id, _project_id, forge, seen = _run(
        conn, remote, tmp_path, model_server,
        {"test": [(TEST_C_PATH, TEST_C_SOURCE)], "implementation": [(C_PATH, C_SOURCE)],
         "report": [(".tomsquad/note.md", NOTE)], "docs": [(UNIT_C, BODY_C)]},
        stages_=STAGES_C,
        body=_named_body({"path": UNIT_C, "covers": [C_PATH]}))

    assert outcome == "reviewing"
    branch = _branch(task_id)
    text = _remote_file(remote, branch, UNIT_C)
    unit = pdocs.load_unit(text)
    assert text.endswith(BODY_C)
    assert unit.covers == (C_PATH,) and unit.status == "fresh"
    tree = _branch_tree(remote, branch, tmp_path / "branch")
    assert unit.stamp == pdocs.stamp(tree, [C_PATH])
    assert [row[0] for row in _docwriter_attempts(conn, task_id)] == ["pass"]
    body = forge.created[0]["body"]
    assert f"- {UNIT_C}" in body.split("New documentation units the docs Worker wrote:")[1]
    # The new unit covers the module: only the test file is uncovered now.
    top = _top(body)
    assert f"`{TEST_C_PATH}`" in top and f"`{C_PATH}`" not in top


def test_the_docs_worker_cannot_create_a_unit_the_task_does_not_name(
        conn, remote, tmp_path, image, model_server):
    other = "docs/other.md"
    outcome, task_id, _project_id, forge, _seen = _run(
        conn, remote, tmp_path, model_server,
        {"test": [(TEST_C_PATH, TEST_C_SOURCE)], "implementation": [(C_PATH, C_SOURCE)],
         "report": [(".tomsquad/note.md", NOTE)],
         "docs": [(UNIT_C, BODY_C), (other, "# other\n")]},
        stages_=STAGES_C,
        body=_named_body({"path": UNIT_C, "covers": [C_PATH]}))

    assert outcome == "reviewing"
    branch = _branch(task_id)
    assert _remote_file(remote, branch, other) is None
    assert _remote_file(remote, branch, UNIT_C) is None
    assert {row[0] for row in _docwriter_attempts(conn, task_id)} == {"fail"}
    assert f"`{UNIT_C}` — the docs Worker failed (paths:" in _top(
        forge.created[0]["body"])


# --- the record follows the default branch ------------------------------------------


def test_doc_units_is_unchanged_after_a_tasks_pull_request_is_closed_unmerged(
        conn, remote, tmp_path, image, model_server):
    project_id = _project(conn)
    # The record as the default branch has it.
    conn.execute(
        "INSERT INTO doc_units (project_id, path, status, stamp, title, body,"
        " read_commit) VALUES (%s, %s, 'fresh', %s, 'a module', %s, 'seed')",
        (project_id, UNIT_A, pdocs.load_unit(remote["units"][UNIT_A]).stamp, BODY_A))
    conn.commit()
    before = _doc_rows(conn, project_id)
    task_id = _task(conn)
    url, _seen = model_server(_green(docs=[(UNIT_A, REWRITTEN_A)]))
    forge = FakeForgejo()

    assert carry.carry(conn, _claim(conn, project_id), _project_row(conn, project_id),
                       _deps(remote, tmp_path, url, forge)) == "reviewing"
    # The Task's branch holds the refreshed unit; the record is the default
    # branch's still, between the Task's end and any merge.
    assert pdocs.load_unit(_remote_file(remote, _branch(task_id), UNIT_A)).status \
        == "fresh"
    assert _doc_rows(conn, project_id) == before

    # The owner closes the pull request unmerged.
    forge.pulls[0]["state"] = "closed"
    reconciler = lifecycle.Reconciler(_Unclosable(conn), forge)
    assert reconciler.run_once() == 1
    assert queue.task(conn, task_id)["state"] == "cancelled"
    assert _doc_rows(conn, project_id) == before


class _Unclosable:
    """A connection factory that hands out the test's own connection and keeps
    it open when the reconciler closes it."""

    def __init__(self, conn):
        self.conn = conn

    def __call__(self):
        conn = self.conn

        class Handle:
            def __getattr__(self, name):
                return getattr(conn, name)

            def close(self):
                pass
        return Handle()


# --- verify and the merge queue -------------------------------------------------------


def _package(conn, project_id, task_id):
    from agentctl import evidence
    epoch = queue.task(conn, task_id)["claim_epoch"]
    return evidence.package_dir(project_id, task_id, epoch)


def test_verify_accepts_a_package_that_holds_the_docs_commit(
        conn, remote, tmp_path, image, model_server):
    from agentctl import evidence, verify
    outcome, task_id, project_id, _forge, _seen = _run(
        conn, remote, tmp_path, model_server, _green(docs=[(UNIT_A, REWRITTEN_A)]))
    assert outcome == "reviewing"
    package = _package(conn, project_id, task_id)
    manifest = evidence.read_manifest(package)
    assert manifest["commits"]["docs"] != manifest["commits"]["implementation"]
    assert manifest["docs"]["refreshed"] == [UNIT_A]

    points = verify.verify(package, repo=remote["path"], root=manifest["chain"]["root"])

    assert verify.overall(points) == verify.CONFIRMED, [
        (point.name, point.detail) for point in points
        if point.verdict != verify.CONFIRMED]
    named = {point.name: point for point in points}
    docs = [name for name in named if name.startswith("paths docs-refresh")]
    assert docs and all(named[name].verdict == verify.CONFIRMED for name in docs)
    assert named["docs commit"].verdict == verify.CONFIRMED
    assert named["green run"].verdict == verify.CONFIRMED


def test_verify_refutes_a_docs_commit_that_changed_a_file_it_was_not_given(
        conn, remote, tmp_path, image, model_server):
    from agentctl import evidence, verify
    outcome, task_id, project_id, _forge, _seen = _run(
        conn, remote, tmp_path, model_server, _green(docs=[(UNIT_A, REWRITTEN_A)]))
    assert outcome == "reviewing"
    manifest = evidence.read_manifest(_package(conn, project_id, task_id))
    def judged(paths):
        changed = json.loads(json.dumps(manifest))
        for position in changed["positions"]:
            if position["stage"] == carry.DOCS_REFRESH:
                position["paths"] = paths
        with __import__("tempfile").TemporaryDirectory() as scratch:
            repository = verify.Repository(scratch)
            assert not repository.fetch(remote["path"], "repo")
            points = verify.static_points(changed, repository)
        named = {point.name: point for point in points}
        return [named[name] for name in named if name.startswith("paths docs-refresh")][0]

    # The unit it changed was not among the ones it was given.
    assert judged([UNIT_A]).verdict == verify.CONFIRMED
    # A wider list than the execution earned: the other unit was not stale and
    # no Specification names it new — read again from git, not from the package.
    wider = judged([UNIT_A, UNIT_B])
    assert wider.verdict == verify.REFUTED and UNIT_B in wider.detail
    narrower = judged([])
    assert narrower.verdict == verify.REFUTED and UNIT_A in narrower.detail


def test_the_merge_queue_carries_the_docs_commit_unchanged(
        conn, fresh_db, remote, tmp_path, image, model_server):
    import psycopg

    from agentctl import evidence, reprove, verify
    outcome, task_id, project_id, forge, _seen = _run(
        conn, remote, tmp_path, model_server, _green(docs=[(UNIT_A, REWRITTEN_A)]))
    assert outcome == "reviewing"
    first = evidence.read_manifest(_package(conn, project_id, task_id))

    # The default branch moves: another change is merged first.
    clone = tmp_path / "elsewhere"
    _git("clone", str(remote["path"]), str(clone))
    (clone / "CHANGES.md").write_text("another change\n", encoding="utf-8")
    _git("add", "-A", cwd=clone)
    _git("-c", "user.email=owner@localhost", "-c", "user.name=owner",
         "commit", "-m", "another change", cwd=clone)
    _git("push", "origin", "HEAD:main", cwd=clone)

    assert queue.request_proof(conn, task_id, "panel") is not None
    prover = reprove.Prover(lambda: psycopg.connect(fresh_db),
                            _deps(remote, tmp_path / "prover", "http://unused", forge))
    assert prover.run_once() == 1
    answer = queue.proofs(conn, task_id)[-1]
    assert answer["result"] == "proven", answer

    epoch = queue.task(conn, task_id)["claim_epoch"]
    package = evidence.package_dir(project_id, task_id, epoch, 1)
    manifest = evidence.read_manifest(package)
    # Carried, not written again: the replayed docs commit holds the same unit.
    assert manifest["commits"]["docs"] != first["commits"]["docs"]
    assert manifest["docs"]["moved"] == []
    assert _remote_file(remote, _branch(task_id), UNIT_A) == _git(
        "cat-file", "-p", f"{first['commits']['docs']}:{UNIT_A}",
        cwd=remote["path"]).stdout
    points = verify.verify(package, repo=remote["path"], root=manifest["chain"]["root"])
    assert verify.overall(points) == verify.CONFIRMED, [
        (point.name, point.detail) for point in points
        if point.verdict != verify.CONFIRMED]


def test_the_merge_queue_names_a_refreshed_unit_whose_covered_file_main_moved(
        tmp_path):
    """Advisory: the unit is named in the renewed package and refuses nothing."""
    from agentctl import reprove

    class Checkout:
        def export_tree(self, tree, commit):
            for path, text in {"src/a.py": "moved on main\n",
                               UNIT_A: _unit_text(["src/a.py"], "stamped-before", "x\n"),
                               "src/b.py": SEED_B,
                               UNIT_B: _unit_text(["src/b.py"], "", "y\n")}.items():
                (Path(tree) / path).parent.mkdir(parents=True, exist_ok=True)
                (Path(tree) / path).write_text(text, encoding="utf-8")

    class Judged:
        correlation = {"project": 1, "task": 1, "epoch": 1}

        def check(self, name, judge, *, detail=""):
            judge()

    found = reprove._docs_again(
        Judged(), Checkout(),
        {"docs": {"refreshed": [UNIT_A], "written": [], "covers": {UNIT_A: ["src/a.py"]}}},
        [], "head")

    assert found["docs"]["moved"] == [UNIT_A]
    assert reprove._docs_again(Judged(), Checkout(), {}, [], "head") == {}


def test_verify_reads_a_named_new_unit_from_the_approved_specification(
        conn, remote, tmp_path, image, model_server):
    """A new unit the docs Worker wrote is entitled by the Specification the
    package stores; without that Specification it is entitled by nothing."""
    from agentctl import evidence, verify
    outcome, task_id, project_id, _forge, _seen = _run(
        conn, remote, tmp_path, model_server,
        {"test": [(TEST_C_PATH, TEST_C_SOURCE)], "implementation": [(C_PATH, C_SOURCE)],
         "report": [(".tomsquad/note.md", NOTE)], "docs": [(UNIT_C, BODY_C)]},
        stages_=STAGES_C, body=_named_body({"path": UNIT_C, "covers": [C_PATH]}))
    assert outcome == "reviewing"
    package = _package(conn, project_id, task_id)
    manifest = evidence.read_manifest(package)
    assert manifest["docs"]["written"] == [UNIT_C]

    points = verify.verify(package, repo=remote["path"], root=manifest["chain"]["root"])

    assert verify.overall(points) == verify.CONFIRMED, [
        (point.name, point.detail) for point in points
        if point.verdict != verify.CONFIRMED]
    named = {point.name: point for point in points}
    docs = [name for name in named if name.startswith("paths docs-refresh")]
    assert docs and named[docs[0]].verdict == verify.CONFIRMED
    assert named["docs commit"].verdict == verify.CONFIRMED

    # The same package read without its Specification: nothing names the unit.
    with __import__("tempfile").TemporaryDirectory() as scratch:
        repository = verify.Repository(scratch)
        assert not repository.fetch(remote["path"], "repo")
        alone = {point.name: point for point in verify.static_points(manifest, repository)}
    refused = alone[docs[0]]
    assert refused.verdict == verify.REFUTED and UNIT_C in refused.detail
