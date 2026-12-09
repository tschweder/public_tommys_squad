"""tests/test_frozen.py — frozen tests stay frozen.

A test file freezes when the test gate passes: its content hash is recorded in
the queue and no later Worker, retry or position may change it. The
frozen set is the queue's ``frozen_files`` rows for (task, epoch) and nothing
else — never a file, a pull request body or a list a model kept in memory.
Every check reads it fresh, and the check runs at each
implementation gate, at the report gate, before every push and before the
pull request is opened or edited, each time on a clean export of the commit
about to be judged, pushed or proposed.

Only two things here are fakes: the Workers' model (``FakeModel``, on
127.0.0.1) and the forge (an in-memory client). The remote is a bare repository
in ``tmp_path``, the Sandbox is real, the gates are real, and every assertion
reads what git and PostgreSQL actually hold rather than what a mock was told.
Skipped unless ``TOMSQUAD_DOCKER == "1"``, which the check service sets.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import (  # noqa: E402
    builder, carry, config, debuglog, queue, sandbox as sb,
)
from agentctl.agent.model import ModelClient  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import (  # noqa: E402,F401
    _branch,
    _claim,
    _git,
    _project_row,
    _release_debug_sink,
    _remote_file,
    _remote_paths,
    events,
    image,
    requires_docker,
)

REPO = Path(__file__).resolve().parent.parent

OWNER = "tommy"
REPO_NAME = "demo"
DEFAULT_BRANCH = "main"

ACCEPTANCE = "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT tests"

# The frozen file: written red by the test Worker, frozen when its gate passes.
TEST_PATH = "tests/test_add.py"
TEST_SOURCE = ("def test_add():\n"
               "    import add\n"
               "    assert add.add(1, 2) == 3\n")
# What an implementation Worker tries to write over it — the tampered edit that
# must never reach the branch.
TEST_TAMPERED = ("def test_add():\n"
                 "    assert True\n")
# A second test Worker's own new file; it freezes when *its* gate passes.
TEST_TWO = "tests/test_other.py"
TEST_TWO_SOURCE = ("def test_add_two():\n"
                   "    import add\n"
                   "    assert add.add(2, 2) == 4\n")
IMPL_PATH = "add.py"
IMPL_GOOD = "def add(a, b):\n    return a + b\n"
IMPL_BAD = "def add(a, b):\n    return a - b\n"
NOTE = "Added add() and the test that covers it.\n"

# One Worker per Stage: the shape every frozen test starts from.
STAGES = [
    {"type": "test",
     "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": ["add.py"]}]},
    {"type": "report",
     "workers": [{"profile": "reporter", "paths": []}]},
]

# An implementation Worker that may change the tests as well as the code: the
# path gate admits its edit, so the frozen gate is the one that refuses it.
EDITING_STAGES = [
    {"type": "test",
     "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": ["add.py", "tests/"]}]},
    {"type": "report",
     "workers": [{"profile": "reporter", "paths": []}]},
]

# Two implementation Workers: the second one is a separate position, and a
# frozen file is frozen for every position of the execution.
TWO_IMPL_STAGES = [
    {"type": "test",
     "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": ["add.py"]},
                 {"profile": "implementer-small", "paths": ["add.py", "tests/"]}]},
    {"type": "report",
     "workers": [{"profile": "reporter", "paths": []}]},
]

# Two test Workers: the second one's new file freezes when its own gate passes,
# and the first one's frozen file is frozen for it too.
TWO_TEST_STAGES = [
    {"type": "test",
     "workers": [{"profile": "testwriter", "paths": ["tests/"]},
                 {"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": ["add.py"]}]},
    {"type": "report",
     "workers": [{"profile": "reporter", "paths": []}]},
]

pytestmark = requires_docker


# --- the remote: a bare repository, as a forge would hold it -------------------


@pytest.fixture
def forge_root(tmp_path):
    """`<root>/<owner>/<repo>.git` — the shape `deps.forge_url` prefixes."""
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


def _branch_head(remote, branch) -> str | None:
    proc = _git("rev-parse", "--verify", f"refs/heads/{branch}", cwd=remote)
    return proc.stdout.strip() if proc.returncode == 0 else None


def _pushed(remote, branch, sha) -> bool:
    """Whether `sha` is reachable from the remote branch — i.e. it was pushed."""
    return _git("merge-base", "--is-ancestor", sha, branch,
                cwd=remote).returncode == 0


# --- only two fakes: the forge and the model ----------------------------------


class FakeForgejo:
    """An in-memory `ForgejoClient`; the point here is what `carry()` asks of it."""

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


_SLOT = re.compile(r"## Stage \d+ of \d+: (\w+) . Worker (\d+) of")


def _slot(messages) -> tuple:
    """Which position this Worker is, read from the briefing's own heading."""
    for message in messages or []:
        if message.get("role") != "user":
            continue
        found = _SLOT.search(message.get("content") or "")
        if found:
            return found.group(1), int(found.group(2))
    return None, None


def _writes(*items) -> list:
    """Tool calls: `{"path", "content"}` reads then writes a file, `{"command"}` runs.

    A Worker may not overwrite a path it has not read, so the
    scripted Worker reads every path before it writes it — the frozen file it
    tampers with included. A read of a path that is not there yet is an
    ordinary failed tool result.
    """
    calls = []
    for item in items:
        if "command" in item:
            calls.append({"name": "run", "arguments": {"command": item["command"]}})
        else:
            calls.append({"name": "read_file", "arguments": {"path": item["path"]}})
            calls.append({"name": "write_file",
                          "arguments": {"path": item["path"],
                                        "content": item["content"]}})
    return calls


def _responder(script, before=None):
    """A scripted Worker: one list of tool calls per position.

    ``script`` maps ``(stage type, worker ordinal)`` to a list of attempt
    scripts; the last one is reused for any further attempt of that position.
    """
    remaining = {key: list(value) for key, value in script.items()}

    def respond(request):
        if before is not None:
            before(request)
        messages = request.get("messages") or []
        if any(message.get("role") == "tool" for message in messages):
            return {"content": "done"}
        attempts = remaining.get(_slot(messages))
        if not attempts:
            return {"content": "nothing to do"}
        calls = attempts.pop(0) if len(attempts) > 1 else attempts[0]
        if not calls:
            return {"content": "nothing to do"}
        return {"tool_calls": calls}

    return respond


@pytest.fixture
def model_server():
    servers = []

    def start(script, before=None):
        fake = FakeModel(script if callable(script) else _responder(script, before=before))
        url = fake.start()
        servers.append(fake)
        return fake, url

    yield start
    for fake in servers:
        fake.stop()


# --- the queue's side of the setup --------------------------------------------


def _project(conn, slug="demo") -> int:
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch)"
        " VALUES (%s, %s, %s, %s) RETURNING id",
        (slug, OWNER, REPO_NAME, DEFAULT_BRANCH),
    ).fetchone()[0]


def _task(conn, slug="demo", *, acceptance=ACCEPTANCE, stages=None) -> int:
    import json
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task(%s, 'add a function', 'a goal', %s,"
        " %s::jsonb, 0, 'planner')",
        (slug, acceptance, json.dumps(stages or STAGES)),
    ).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    return task_id


def _deps(forge_root, tmp_path, model_url, forge=None):
    return carry.Deps(
        engine=config.EngineSettings(),
        forge=forge if forge is not None else FakeForgejo(),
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


def _status(conn, task_id) -> dict:
    row = conn.execute(
        "SELECT state, branch, base_sha, head_sha, pr_number, pr_url, failure_reason,"
        " claimed_by, claim_epoch FROM tasks WHERE id = %s", (task_id,)).fetchone()
    names = ("state", "branch", "base_sha", "head_sha", "pr_number", "pr_url",
             "failure_reason", "claimed_by", "claim_epoch")
    return dict(zip(names, row))


def _attempts(conn, task_id, epoch) -> list:
    rows = conn.execute(
        "SELECT s.type, w.ordinal, a.attempt_no, a.outcome, a.reason, a.base_sha,"
        " a.head_sha, a.failure_report"
        " FROM attempts a JOIN task_stages s ON s.id = a.stage_id"
        " LEFT JOIN task_workers w ON w.id = a.worker_id"
        " WHERE a.task_id = %s AND a.epoch = %s ORDER BY a.id", (task_id, epoch)).fetchall()
    names = ("stage", "worker", "attempt_no", "outcome", "reason", "base_sha",
             "head_sha", "failure_report")
    return [dict(zip(names, row)) for row in rows]


def _frozen_rows(conn, task_id, epoch) -> int:
    return conn.execute(
        "SELECT count(*) FROM frozen_files WHERE task_id = %s AND epoch = %s",
        (task_id, epoch)).fetchone()[0]


def _evidence(conn, task_id, epoch) -> list:
    """The last attempt's own evidence: the change list it was judged on."""
    row = conn.execute(
        "SELECT evidence FROM attempts WHERE task_id = %s AND epoch = %s"
        " ORDER BY id DESC LIMIT 1", (task_id, epoch)).fetchone()
    return (row[0] or {}).get("changes", [])


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _setup(conn, model_server, forge_root, tmp_path, script, *, stages=None,
           before=None, forge=None):
    """One project, one Task, one claim, one scripted model — the shared start."""
    project_id = _project(conn)
    task_id = _task(conn, stages=stages)
    project = _project_row(conn, project_id)
    claim = _claim(conn, project_id)
    _, url = model_server(script, before=before)
    deps = _deps(forge_root, tmp_path, url, forge if forge is not None else FakeForgejo())
    return task_id, project, claim, deps, deps.forge


# --- the implementation Worker may not touch a frozen file ---------------------


def test_an_implementation_worker_that_edits_a_frozen_test_fails_frozen(
        conn, forge_root, tmp_path, image, model_server):
    """Its paths admit the edit, so the frozen gate is the one that refuses it;
    the edit is discarded and never reaches the branch."""
    task_id, project, claim, deps, forge = _setup(conn, model_server, forge_root,
                                                  tmp_path, {
        ("test", 1): [_writes({"path": TEST_PATH, "content": TEST_SOURCE})],
        ("implementation", 1): [_writes({"path": IMPL_PATH, "content": IMPL_GOOD},
                                        {"path": TEST_PATH, "content": TEST_TAMPERED})],
    }, stages=EDITING_STAGES)

    assert carry.carry(conn, claim, project, deps) == "failed"

    row = _status(conn, task_id)
    assert row["state"] == "failed"
    assert row["failure_reason"].startswith("frozen: ")

    attempts = _attempts(conn, task_id, claim.epoch)
    assert [(a["stage"], a["outcome"]) for a in attempts] == [
        ("test", "pass"), ("implementation", "fail"), ("implementation", "fail")]
    assert all(a["reason"].startswith("frozen: ") for a in attempts[1:])

    # the frozen file is still the frozen content, and the refused edit's own
    # file never landed either
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    assert _remote_file(remote, _branch(task_id), TEST_PATH) == TEST_SOURCE
    assert IMPL_PATH not in _remote_paths(remote, _branch(task_id))

    # the Failure Report lists the frozen files with their hashes, from the queue
    assert len(forge.created) == 1
    pull = forge.created[0]
    assert pull["title"].startswith("WIP: ")
    assert f"{TEST_PATH} {_digest(TEST_SOURCE)}" in pull["body"]


def test_an_implementation_worker_that_deletes_a_frozen_test_fails_frozen(
        conn, forge_root, tmp_path, image, model_server):
    """A missing frozen file is the same refusal as a changed one."""
    task_id, project, claim, deps, forge = _setup(conn, model_server, forge_root,
                                                  tmp_path, {
        ("test", 1): [_writes({"path": TEST_PATH, "content": TEST_SOURCE})],
        ("implementation", 1): [
            _writes({"path": IMPL_PATH, "content": IMPL_GOOD},
                    {"command": f"rm {TEST_PATH}"})],
    }, stages=EDITING_STAGES)

    assert carry.carry(conn, claim, project, deps) == "failed"

    row = _status(conn, task_id)
    assert row["state"] == "failed"
    # the same gate as an edit — the record is compared by hash, and a file the
    # commit no longer holds cannot match it
    assert row["failure_reason"] == f"frozen: {TEST_PATH}"
    assert f"D {TEST_PATH}" in _evidence(conn, task_id, claim.epoch)

    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    assert _remote_file(remote, _branch(task_id), TEST_PATH) == TEST_SOURCE


def test_the_second_implementation_worker_editing_a_frozen_test_fails(
        conn, forge_root, tmp_path, image, model_server):
    """The frozen set spans the whole execution, not one position: the second
    implementation Worker is refused exactly as the first would be, and the
    first Worker's passing commit stays on the branch."""
    task_id, project, claim, deps, forge = _setup(conn, model_server, forge_root,
                                                  tmp_path, {
        ("test", 1): [_writes({"path": TEST_PATH, "content": TEST_SOURCE})],
        ("implementation", 1): [_writes({"path": IMPL_PATH, "content": IMPL_GOOD})],
        ("implementation", 2): [_writes({"path": TEST_PATH, "content": TEST_TAMPERED})],
    }, stages=TWO_IMPL_STAGES)

    assert carry.carry(conn, claim, project, deps) == "failed"

    assert _status(conn, task_id)["failure_reason"].startswith("frozen: ")
    attempts = _attempts(conn, task_id, claim.epoch)
    assert [(a["stage"], a["worker"], a["outcome"]) for a in attempts] == [
        ("test", 1, "pass"), ("implementation", 1, "pass"),
        ("implementation", 2, "fail"), ("implementation", 2, "fail")]

    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    # the first implementation Worker's commit was pushed and stays
    assert _remote_file(remote, _branch(task_id), IMPL_PATH) == IMPL_GOOD
    assert _remote_file(remote, _branch(task_id), TEST_PATH) == TEST_SOURCE


# --- a later test Worker: add yes, change no ----------------------------------


def test_a_second_test_worker_that_changes_a_frozen_file_fails_and_freezes_its_own(
        conn, forge_root, tmp_path, image, model_server):
    """The second test Worker's first attempt changes the first one's frozen
    file: refused, and its commit discarded. Its retry adds a new test file,
    which freezes when that gate passes; the first file keeps its hash."""
    task_id, project, claim, deps, forge = _setup(conn, model_server, forge_root,
                                                  tmp_path, {
        ("test", 1): [_writes({"path": TEST_PATH, "content": TEST_SOURCE})],
        ("test", 2): [
            _writes({"path": TEST_TWO, "content": TEST_TWO_SOURCE},
                    {"path": TEST_PATH, "content": TEST_TAMPERED}),
            _writes({"path": TEST_TWO, "content": TEST_TWO_SOURCE}),
        ],
        ("implementation", 1): [_writes({"path": IMPL_PATH, "content": IMPL_GOOD})],
        ("report", 1): [_writes({"path": ".tomsquad/note.md", "content": NOTE})],
    }, stages=TWO_TEST_STAGES)

    assert carry.carry(conn, claim, project, deps) == "reviewing"

    attempts = _attempts(conn, task_id, claim.epoch)
    assert [(a["stage"], a["worker"], a["outcome"]) for a in attempts] == [
        ("test", 1, "pass"), ("test", 2, "fail"), ("test", 2, "pass"),
        ("implementation", 1, "pass"), ("report", 1, "pass")]
    assert attempts[1]["reason"].startswith("frozen: ")

    frozen = queue.frozen(conn, task_id, claim.epoch)
    assert frozen == {TEST_PATH: _digest(TEST_SOURCE),
                      TEST_TWO: _digest(TEST_TWO_SOURCE)}

    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    assert _remote_file(remote, _branch(task_id), TEST_PATH) == TEST_SOURCE
    assert _remote_file(remote, _branch(task_id), TEST_TWO) == TEST_TWO_SOURCE

    assert len(forge.created) == 1
    body = forge.created[0]["body"]
    assert f"{TEST_PATH} {_digest(TEST_SOURCE)}" in body
    assert f"{TEST_TWO} {_digest(TEST_TWO_SOURCE)}" in body


# --- the check runs again before the push -------------------------------------


def test_a_frozen_file_altered_after_the_implementation_gate_is_caught_before_the_push(
        conn, forge_root, tmp_path, image, model_server, monkeypatch):
    """The implementation gate passed on its commit; a later step changes the
    frozen file. The check before the push reads the queue again, on a clean
    export of the commit about to be pushed, and refuses it."""
    task_id, project, claim, deps, forge = _setup(conn, model_server, forge_root,
                                                  tmp_path, {
        ("test", 1): [_writes({"path": TEST_PATH, "content": TEST_SOURCE})],
        ("implementation", 1): [_writes({"path": IMPL_PATH, "content": IMPL_GOOD})],
    })

    real_judge = carry._judge
    tampered = []

    def judge_then_tamper(conn, view, facts, run):
        # The gate policy is applied inside the Attempt seam, so it sees
        # the seam's own view of the attempt — the checkout, the position and
        # the Scheduler's change list.
        real_judge(conn, view, facts, run)
        if view.stage_type == "implementation":
            (Path(view.checkout.path) / TEST_PATH).write_text(TEST_TAMPERED,
                                                              encoding="utf-8")
            tampered.append(view.checkout.commit("a later step changes the frozen file"))

    monkeypatch.setattr(carry, "_judge", judge_then_tamper)

    assert carry.carry(conn, claim, project, deps) == "failed"

    assert _status(conn, task_id)["failure_reason"].startswith("frozen: ")
    attempts = _attempts(conn, task_id, claim.epoch)
    assert [(a["stage"], a["outcome"]) for a in attempts] == [
        ("test", "pass"), ("implementation", "fail"), ("implementation", "fail")]
    assert all(a["reason"].startswith("frozen: ") for a in attempts[1:])

    # the tampered commit was discarded: the branch holds the frozen content and
    # never the implementation's file
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    assert tampered, "the frozen file was never altered"
    assert not any(_pushed(remote, _branch(task_id), sha) for sha in tampered), \
        "the tampered commit was pushed"
    assert _remote_file(remote, _branch(task_id), TEST_PATH) == TEST_SOURCE
    assert _remote_paths(remote, _branch(task_id)) == [
        "README.md", f"sorry/reports/{task_id}.md", TEST_PATH]


# --- the same check immediately before the push and the pull request ----------


def test_a_frozen_file_altered_before_the_push_is_never_pushed(
        conn, forge_root, tmp_path, image, model_server, monkeypatch, events):
    """Every position passed its gates; a later step then changes the frozen
    file in the commit about to be published. The check immediately before the
    push reads the queue again, on a clean export of that commit, and refuses:
    the tampered commit is never pushed and no pull request is opened."""
    task_id, project, claim, deps, forge = _setup(conn, model_server, forge_root,
                                                  tmp_path, {
        ("test", 1): [_writes({"path": TEST_PATH, "content": TEST_SOURCE})],
        ("implementation", 1): [_writes({"path": IMPL_PATH, "content": IMPL_GOOD})],
        ("report", 1): [_writes({"path": ".tomsquad/note.md", "content": NOTE})],
    })

    checkouts = []
    real_now = carry._frozen_now

    def record_the_checkout(checkout, facts, run):
        checkouts.append(checkout)
        return real_now(checkout, facts, run)

    tampered = []
    real_success_facts = carry._success_facts

    def green_then_a_later_step(facts):
        """The Task is green; a later step now edits the frozen file."""
        checkout = checkouts[-1]
        (Path(checkout.path) / TEST_PATH).write_text(TEST_TAMPERED, encoding="utf-8")
        tampered.append(checkout.commit("a later step changes the frozen file"))
        return real_success_facts(facts)

    monkeypatch.setattr(carry, "_frozen_now", record_the_checkout)
    monkeypatch.setattr(carry, "_success_facts", green_then_a_later_step)

    assert carry.carry(conn, claim, project, deps) == "abandoned"

    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    assert tampered, "the frozen file was never altered"
    assert not any(_pushed(remote, _branch(task_id), sha) for sha in tampered), \
        "the tampered commit was pushed"
    assert _remote_file(remote, _branch(task_id), TEST_PATH) == TEST_SOURCE
    assert _remote_paths(remote, _branch(task_id)) == [
        "README.md", IMPL_PATH, TEST_PATH]
    assert forge.created == [] and forge.edited == [], "a pull request was opened"

    reasons = [fields.get("reason", "") for _component, kind, fields in events
               if kind == "scheduler.abandoned"]
    assert any("frozen at push" in reason for reason in reasons), reasons


def test_a_frozen_file_altered_after_the_push_is_never_proposed(
        conn, forge_root, tmp_path, image, model_server, monkeypatch, events):
    """The finish line: the Task's own push has published its commit, and a later
    step then changes the frozen file under it. The check before the pull request
    reads the queue again and refuses, so the tampered commit is never proposed:
    the Scheduler abandons the Task rather than propose a
    commit the record refuses — the reaper then makes it a new execution."""
    task_id, project, claim, deps, forge = _setup(conn, model_server, forge_root,
                                                  tmp_path, {
        ("test", 1): [_writes({"path": TEST_PATH, "content": TEST_SOURCE})],
        ("implementation", 1): [_writes({"path": IMPL_PATH, "content": IMPL_GOOD})],
        ("report", 1): [_writes({"path": ".tomsquad/note.md", "content": NOTE})],
    })

    pushed, tampered = [], []
    real_push = carry.Checkout.push

    def push_then_a_later_step(self):
        head = self.head()
        real_push(self)
        # The Task's own final push republishes the commit nothing was committed
        # on top of; a later step then changes the frozen file under it.
        if pushed and head == pushed[-1]:
            (Path(self.path) / TEST_PATH).write_text(TEST_TAMPERED, encoding="utf-8")
            tampered.append(self.commit("a later step changes the frozen file"))
        pushed.append(head)

    monkeypatch.setattr(carry.Checkout, "push", push_then_a_later_step)

    assert carry.carry(conn, claim, project, deps) == "abandoned"

    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    assert tampered, "the frozen file was never altered"
    # what the Task pushed is still the frozen content, and the tampered commit
    # was never proposed
    assert _branch_head(remote, _branch(task_id)) == pushed[-1]
    assert _remote_file(remote, _branch(task_id), TEST_PATH) == TEST_SOURCE
    assert not _pushed(remote, _branch(task_id), tampered[0])
    assert forge.created == [] and forge.edited == [], "a pull request was opened"

    reasons = [fields.get("reason", "") for _component, kind, fields in events
               if kind == "scheduler.abandoned"]
    assert any("frozen at pull request" in reason for reason in reasons), reasons


def test_the_frozen_set_is_read_from_the_queue_at_every_gate(
        conn, fresh_db, forge_root, tmp_path, image, model_server, events):
    """Each gate reads the queue's record fresh, and says what it read: the
    frozen gate's own events name the files and their hashes."""
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    claim = _claim(conn, project_id)

    frozen_at_the_implementation = []

    def snapshot(request):
        """What the queue holds when the implementation Worker is briefed."""
        if frozen_at_the_implementation or _slot(request.get("messages")) != ("implementation", 1):
            return
        connection = psycopg.connect(fresh_db)
        try:
            found = queue.frozen(connection, task_id, claim.epoch)
        finally:
            connection.close()
        frozen_at_the_implementation.append(found)

    _, url = model_server({
        ("test", 1): [_writes({"path": TEST_PATH, "content": TEST_SOURCE})],
        ("implementation", 1): [_writes({"path": IMPL_PATH, "content": IMPL_GOOD})],
        ("report", 1): [_writes({"path": ".tomsquad/note.md", "content": NOTE})],
    }, before=snapshot)
    deps = _deps(forge_root, tmp_path, url)

    assert carry.carry(conn, claim, project, deps) == "reviewing"

    # read fresh during the implementation: the test gate had already frozen it
    assert frozen_at_the_implementation == [{TEST_PATH: _digest(TEST_SOURCE)}]

    verdicts = [fields for component, kind, fields in events
                if component == "scheduler" and kind == "scheduler.gate"
                and fields.get("gate") == "frozen"]
    assert len(verdicts) >= 2, "the frozen gate recorded too few verdicts"
    assert all(v["passed"] for v in verdicts)
    # the test gate read an empty record; the check before the push read the
    # file the test gate had just frozen — the same execution, read twice
    assert verdicts[0]["detail"] == "(none)"
    assert verdicts[1]["detail"] == f"{TEST_PATH} {_digest(TEST_SOURCE)}"


# --- a retry keeps the first freeze, exactly ----------------------------------


def test_after_a_retry_the_stored_hashes_are_exactly_the_first_freeze(
        conn, fresh_db, forge_root, tmp_path, image, model_server):
    """A refused implementation attempt freezes nothing and changes nothing: the
    record stays the test gate's own, one row per frozen file."""
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    claim = _claim(conn, project_id)

    first_freeze = []

    def snapshot(request):
        """What the queue holds when the implementation Worker is briefed."""
        if first_freeze or _slot(request.get("messages")) != ("implementation", 1):
            return
        connection = psycopg.connect(fresh_db)
        try:
            first_freeze.append(queue.frozen(connection, task_id, claim.epoch))
        finally:
            connection.close()

    _, url = model_server({
        ("test", 1): [_writes({"path": TEST_PATH, "content": TEST_SOURCE})],
        ("implementation", 1): [_writes({"path": IMPL_PATH, "content": IMPL_BAD}),
                                _writes({"path": IMPL_PATH, "content": IMPL_GOOD})],
        ("report", 1): [_writes({"path": ".tomsquad/note.md", "content": NOTE})],
    }, before=snapshot)
    deps = _deps(forge_root, tmp_path, url)

    assert carry.carry(conn, claim, project, deps) == "reviewing"

    assert first_freeze == [{TEST_PATH: _digest(TEST_SOURCE)}]
    assert queue.frozen(conn, task_id, claim.epoch) == first_freeze[0]
    assert _frozen_rows(conn, task_id, claim.epoch) == 1

    attempts = _attempts(conn, task_id, claim.epoch)
    assert [(a["stage"], a["attempt_no"], a["outcome"]) for a in attempts] == [
        ("test", 1, "pass"), ("implementation", 1, "fail"),
        ("implementation", 2, "pass"), ("report", 1, "pass")]
    assert attempts[1]["reason"].startswith("green: ")


# --- a new execution has its own record ---------------------------------------


def test_a_reclaim_starts_a_new_empty_record_and_leaves_the_old_one_alone(
        conn, forge_root, tmp_path, image, model_server):
    """The record is per (task, epoch): a reclaimed Task is a new execution with
    an empty frozen set, the earlier epoch's rows stay as evidence, and the
    insert-only guard still holds for the builder."""
    task_id, project, claim, deps, forge = _setup(conn, model_server, forge_root,
                                                  tmp_path, {
        ("test", 1): [_writes({"path": TEST_PATH, "content": TEST_SOURCE})],
        ("implementation", 1): [_writes({"path": IMPL_PATH, "content": IMPL_BAD})],
    })

    assert carry.carry(conn, claim, project, deps) == "failed"
    epoch = claim.epoch
    before = queue.frozen(conn, task_id, epoch)
    assert before == {TEST_PATH: _digest(TEST_SOURCE)}

    # the human requeues the failed Task: the next claim is a new execution
    assert queue.requeue(conn, task_id, "human") is True
    requeued = _claim(conn, project.id, "tester-2")
    assert requeued is not None
    assert requeued.epoch == epoch + 1
    assert queue.frozen(conn, task_id, requeued.epoch) == {}

    # and a lease that expires is reclaimed the same way
    conn.execute("UPDATE tasks SET lease_expires_at = now() - interval '1 minute'"
                 " WHERE id = %s", (task_id,))
    conn.commit()
    assert queue.reap_expired(conn, 3) == [(task_id, "queued")]
    reclaimed = _claim(conn, project.id, "tester-3")
    assert reclaimed is not None
    assert reclaimed.epoch == requeued.epoch + 1
    assert queue.frozen(conn, task_id, reclaimed.epoch) == {}

    # the earlier execution's record is untouched, row for row
    assert queue.frozen(conn, task_id, epoch) == before
    assert _frozen_rows(conn, task_id, epoch) == 1

    # and the builder still cannot change or delete a frozen hash
    conn.execute("SET ROLE tomsquad_builder")
    with pytest.raises(psycopg.Error):
        conn.execute("UPDATE frozen_files SET sha256 = 'tampered'"
                     " WHERE task_id = %s AND epoch = %s", (task_id, epoch))
    conn.rollback()
    conn.execute("SET ROLE tomsquad_builder")
    with pytest.raises(psycopg.Error):
        conn.execute("DELETE FROM frozen_files WHERE task_id = %s AND epoch = %s",
                     (task_id, epoch))
    conn.rollback()
    conn.execute("RESET ROLE")

    assert queue.frozen(conn, task_id, epoch) == before
    assert _frozen_rows(conn, task_id, epoch) == 1