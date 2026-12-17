"""tests/test_carry.py — the Scheduler on the queue.

``carry()`` takes a claimed Task through its Stages — each Worker's agent loop
in the builder, its tool calls in a Sandbox, its output imported into the
Scheduler's checkout, judged by the gates, committed only when it passes — and
ends it in exactly one pull request, a draft carrying a Failure Report when it
failed.

Only two things here are fakes: the Workers' model (``FakeModel``, on
127.0.0.1) and the forge (an in-memory client). The remote is a bare repository
in ``tmp_path``, the Sandbox is real, the gates are real, and every assertion
reads what git and PostgreSQL actually hold rather than what a mock was told.
Skipped unless ``TOMSQUAD_DOCKER == "1"``, which the check service sets.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import (  # noqa: E402
    attempt, builder, carry, config, db, debuglog, profiles, queue, replay,
    sandbox as sb,
)
from agentctl.agent.tools import TOOLS  # noqa: E402
from agentctl.agent.model import EndpointRefused, ModelClient  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import (  # noqa: E402,F401
    _branch,
    _claim,
    _git,
    _project_row,
    _release_debug_sink,
    _remote_file,
    _remote_paths,
    _stage_of,
    events,
    image,
    requires_docker,
    start_server,
)

REPO = Path(__file__).resolve().parent.parent

OWNER = "tommy"
REPO_NAME = "demo"
DEFAULT_BRANCH = "main"

ACCEPTANCE = "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT tests"

TEST_PATH = "tests/test_add.py"
# The import lives INSIDE the test function: the module still collects, so the
# red run is one failing test rather than a collection error.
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


# --- only two fakes: the forge and the model ----------------------------------


class FakeForgejo:
    """An in-memory `ForgejoClient`. The real client is exercised in
    tests/test_stack_smoke.py and the end-to-end tracer; here the point is what
    `carry()` asks it to do, and that it never touches an issue."""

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


def _responder(files, before=None):
    """A scripted Worker: write `files[stage]`, then stop.

    ``before``, when given, is called with the request before the reply — the
    seam the fencing test uses to lose the lease mid-run.
    """
    def respond(request):
        if before is not None:
            before(request)
        messages = request.get("messages") or []
        if any(message.get("role") == "tool" for message in messages):
            return {"content": "done"}
        writes = files.get(_stage_of(messages)) or []
        if not writes:
            return {"content": "nothing to do"}
        return {"tool_calls": [{"name": "write_file",
                                "arguments": {"path": path, "content": content}}
                               for path, content in writes]}
    return respond


@pytest.fixture
def model_server():
    servers = []

    def start(files, before=None):
        fake = FakeModel(_responder(files, before=before))
        url = fake.start()
        servers.append(fake)
        return fake, url

    yield start
    for fake in servers:
        fake.stop()


class RawModel:
    """An endpoint that answers one raw body, byte for byte.

    ``FakeModel`` builds valid JSON from a dict, so it cannot express the reply
    these tests are about: a 200 whose body is HTML, truncated JSON or not UTF-8.
    The real client, the real loop, the real gates and the real Sandbox run
    against this — only the endpoint is a double.
    """

    def __init__(self, body: bytes, status: int = 200):
        self.body = body
        self.status = status
        self.requests = 0
        self._httpd = None
        self._thread = None

    def start(self) -> str:
        endpoint = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # keep the test output clean
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                endpoint.requests += 1
                self.send_response(endpoint.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(endpoint.body)))
                self.end_headers()
                self.wfile.write(endpoint.body)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = start_server(self._httpd)
        return f"http://127.0.0.1:{self._httpd.server_address[1]}/v1"

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None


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


def _deps(forge_root, tmp_path, model_url, forge=None, *, git_token="bot-token",
          paused=None, lease_seconds=None):
    return carry.Deps(
        # The lease is shortened only where a test drives the real heartbeat
        # thread and needs a refusal to land inside the test's patience.
        engine=(config.EngineSettings() if lease_seconds is None
                else config.EngineSettings(lease_seconds=lease_seconds)),
        forge=forge if forge is not None else FakeForgejo(),
        model=ModelClient(config.ModelSettings(
            base_url=model_url, model_id="fake-model", api_key=None)),
        model_id="fake-model",
        git_user="tomsquad-bot",
        git_token=git_token,
        forge_url=str(forge_root),
        root=tmp_path / "checkouts",
        paused=paused if paused is not None else (lambda project_id: False),
        clock=time.monotonic,
    )


def _wait_until(predicate, timeout=30.0, step=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


def _execution(conn, fresh_db, project_id, deps, *, claimant="tester-1"):
    """The builder's own execution of one claim.

    ``carry()`` alone has no slot, no heartbeat and no Sandbox sweep; this is
    the thing ``ProjectLoop`` starts for a claim — its heartbeat thread on its
    own connection, its entry in ``InFlight``, and the destruction of its own
    Sandboxes when the carry comes back abandoned.
    """
    return builder.ProjectLoop(_project_row(conn, project_id), deps,
                               connect=lambda: db.connect_dsn(fresh_db),
                               claimant=claimant)


def _record_sweeps(monkeypatch) -> list:
    """Every Sandbox sweep this execution makes, by the labels it swept."""
    swept = []

    def sweep(labels, keep=frozenset()):
        swept.append(dict(labels))
        return 0

    monkeypatch.setattr(sb, "sweep", sweep)
    return swept


def _lose_the_lease(dsn, task_id) -> None:
    """Another claim takes the Task: this execution's renewals are refused.

    The claim epoch moves on its own connection, exactly as a reclaim by the
    reaper does it after the lease lapsed.
    """
    connection = psycopg.connect(dsn)
    try:
        connection.execute(
            "UPDATE tasks SET claim_epoch = claim_epoch + 1 WHERE id = %s",
            (task_id,))
        connection.commit()
    finally:
        connection.close()


def _status(conn, task_id) -> dict:
    row = conn.execute(
        "SELECT state, branch, base_sha, head_sha, pr_number, pr_url, failure_reason,"
        " claimed_by, claim_epoch FROM tasks WHERE id = %s", (task_id,)).fetchone()
    names = ("state", "branch", "base_sha", "head_sha", "pr_number", "pr_url",
             "failure_reason", "claimed_by", "claim_epoch")
    return dict(zip(names, row))


def _attempts(conn, task_id, epoch):
    rows = conn.execute(
        "SELECT a.attempt_no, s.type, a.outcome, a.reason, a.base_sha, a.head_sha,"
        " a.tests_total, a.tests_failed, a.tests_errors, a.tokens_in, a.tokens_out,"
        " a.model_id, a.exit_code, a.turns, a.failure_report"
        " FROM attempts a JOIN task_stages s ON s.id = a.stage_id"
        " WHERE a.task_id = %s AND a.epoch = %s ORDER BY a.id", (task_id, epoch)).fetchall()
    names = ("attempt_no", "stage", "outcome", "reason", "base_sha", "head_sha",
             "tests_total", "tests_failed", "tests_errors", "tokens_in", "tokens_out",
             "model_id", "exit_code", "turns", "failure_report")
    return [dict(zip(names, row)) for row in rows]


def _green(files=None):
    """The three Stages, all passing."""
    return files or {
        "test": [(TEST_PATH, TEST_SOURCE)],
        "implementation": [(IMPL_PATH, IMPL_SOURCE)],
        "report": [(".tomsquad/note.md", NOTE)],
    }


# --- three passing Stages ------------------------------------------------------


def test_three_passing_stages_reach_reviewing(conn, forge_root, tmp_path, image,
                                              model_server, events):
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server(_green())
    forge = FakeForgejo()
    deps = _deps(forge_root, tmp_path, url, forge)
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project, deps) == "reviewing"

    row = _status(conn, task_id)
    assert row["state"] == "reviewing"
    assert row["branch"] == _branch(task_id)
    assert row["pr_number"] == 1
    assert row["pr_url"]
    assert row["head_sha"]

    # exactly one pull request, and it is not a draft
    assert len(forge.created) == 1
    pull = forge.created[0]
    assert not pull["title"].startswith("WIP: ")
    assert pull["head"]["ref"] == _branch(task_id)
    assert pull["base"]["ref"] == DEFAULT_BRANCH
    assert f"Task {task_id}" in pull["title"]
    assert NOTE.strip() in pull["body"]

    # the branch holds both files, and the frozen hash is the branch's content
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    assert _remote_paths(remote, _branch(task_id)) == ["README.md", IMPL_PATH, TEST_PATH]
    assert _remote_file(remote, _branch(task_id), TEST_PATH) == TEST_SOURCE
    on_the_branch = _remote_file(remote, _branch(task_id), TEST_PATH).encode()
    frozen = queue.frozen(conn, task_id, claim.epoch)
    assert frozen == {TEST_PATH: hashlib.sha256(on_the_branch).hexdigest()}


def test_three_passing_stages_record_three_attempts(conn, forge_root, tmp_path, image,
                                                    model_server):
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server(_green())
    deps = _deps(forge_root, tmp_path, url)
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project, deps) == "reviewing"

    attempts = _attempts(conn, task_id, claim.epoch)
    assert [a["stage"] for a in attempts] == ["test", "implementation", "report"]
    assert [a["outcome"] for a in attempts] == ["pass", "pass", "pass"]
    assert all(a["model_id"] == "fake-model" for a in attempts)
    assert all(a["tokens_in"] and a["tokens_out"] for a in attempts)
    assert all(a["turns"] >= 1 for a in attempts)
    # the red run's counts, carried from the test gate: the import
    # fails inside the test, so pytest records a failure rather than an error
    red = attempts[0]
    assert (red["tests_total"], red["tests_failed"], red["tests_errors"]) == (1, 1, 0)
    green = attempts[1]
    assert (green["tests_total"], green["tests_failed"], green["tests_errors"]) == (1, 0, 0)
    assert green["exit_code"] == 0
    assert all(a["base_sha"] for a in attempts)


def test_a_run_that_ends_in_127_records_the_program_s_name(conn, forge_root, tmp_path,
                                                            image):
    """The test Worker asks its Sandbox for a program the image does not have.

    The attempt row records the program's name as the Sandbox's shell gave it —
    a fact of the Sandbox, read from the shell's message and never from the
    command the model sent — and the attempts that asked for nothing record
    nothing.
    """
    files = _green()

    def respond(request):
        messages = request.get("messages") or []
        if any(message.get("role") == "tool" for message in messages):
            return {"content": "done"}
        stage = _stage_of(messages)
        calls = [{"name": "write_file", "arguments": {"path": path, "content": content}}
                 for path, content in files.get(stage) or []]
        if stage == "test":
            # The command also mentions `ripgrep`, in a shell comment; only the
            # shell's own message decides what is recorded.
            calls.insert(0, {"name": "run", "arguments": {
                "command": "tomsquad-no-such-program --version # and ripgrep"}})
        return {"tool_calls": calls}

    fake = FakeModel(respond)
    url = fake.start()
    try:
        project_id = _project(conn)
        task_id = _task(conn)
        project = _project_row(conn, project_id)
        deps = _deps(forge_root, tmp_path, url)
        claim = _claim(conn, project_id)

        assert carry.carry(conn, claim, project, deps) == "reviewing"
    finally:
        fake.stop()

    rows = conn.execute(
        "SELECT s.type, a.outcome, a.missing_programs FROM attempts a"
        " JOIN task_stages s ON s.id = a.stage_id"
        " WHERE a.task_id = %s AND a.epoch = %s ORDER BY a.id",
        (task_id, claim.epoch)).fetchall()
    assert rows == [("test", "pass", ["tomsquad-no-such-program"]),
                    ("implementation", "pass", []),
                    ("report", "pass", [])]


def test_the_implementation_changes_are_computed_against_its_own_start(
        conn, forge_root, tmp_path, image, model_server):
    """The implementation's diff is against the test Stage's commit, not the
    base — otherwise the frozen test file would show up as an addition and the
    path gate would refuse it."""
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server(_green())
    deps = _deps(forge_root, tmp_path, url)
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project, deps) == "reviewing"

    test_attempt, impl_attempt, _report = _attempts(conn, task_id, claim.epoch)
    task = _status(conn, task_id)
    assert test_attempt["head_sha"] == impl_attempt["base_sha"]
    assert impl_attempt["base_sha"] != task["base_sha"]
    assert test_attempt["base_sha"] == task["base_sha"]


def test_the_briefing_carries_the_queue_acceptance_verbatim(
        conn, forge_root, tmp_path, image, model_server, monkeypatch):
    project_id = _project(conn)
    _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server(_green())
    deps = _deps(forge_root, tmp_path, url)
    claim = _claim(conn, project_id)

    briefings = []
    # The loop runs inside the one Attempt seam, so that is where a test
    # scripts what a Worker answers — the carry entry point, the Sandbox, the
    # gates and the queue around it stay real.
    real = attempt.run_worker

    def record(**kwargs):
        briefings.append(kwargs["briefing"])
        return real(**kwargs)

    monkeypatch.setattr(attempt, "run_worker", record)
    assert carry.carry(conn, claim, project, deps) == "reviewing"

    assert len(briefings) == 3
    for briefing in briefings:
        assert ACCEPTANCE in briefing
    # and the binding rules are the first thing a Worker reads
    assert "You are sealed" in briefings[0]


# --- a gate that refuses -------------------------------------------------------


def test_a_test_worker_outside_its_paths_ends_in_a_draft(conn, forge_root, tmp_path,
                                                         image, model_server):
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server({
        "test": [(TEST_PATH, TEST_SOURCE), (IMPL_PATH, IMPL_SOURCE)],
        "implementation": [(IMPL_PATH, IMPL_SOURCE)],
        "report": [(".tomsquad/note.md", NOTE)],
    })
    forge = FakeForgejo()
    deps = _deps(forge_root, tmp_path, url, forge)
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project, deps) == "failed"

    row = _status(conn, task_id)
    assert row["state"] == "failed"
    assert row["failure_reason"]
    assert "paths" in row["failure_reason"]

    assert len(forge.created) == 1
    pull = forge.created[0]
    assert pull["title"].startswith("WIP: ")  # a draft
    assert "add.py" in pull["body"]

    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    report = f"sorry/reports/{task_id}.md"
    assert _remote_file(remote, _branch(task_id), report)
    # the rejected file was never carried onto the branch
    assert IMPL_PATH not in _remote_paths(remote, _branch(task_id))


def test_a_refused_attempt_records_the_gate_and_its_evidence(
        conn, forge_root, tmp_path, image, model_server):
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server({
        "test": [(TEST_PATH, TEST_SOURCE), (IMPL_PATH, IMPL_SOURCE)],
    })
    deps = _deps(forge_root, tmp_path, url)
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project, deps) == "failed"

    attempts = _attempts(conn, task_id, claim.epoch)
    # A refused position spends its model budget before the Task ends, so
    # the same test Stage is attempted twice, both from the base commit.
    assert [a["outcome"] for a in attempts] == ["fail", "fail"]
    assert [a["attempt_no"] for a in attempts] == [1, 2]
    assert attempts[0]["base_sha"] == attempts[1]["base_sha"]
    assert all(a["reason"].startswith("paths: ") for a in attempts)
    assert all(a["failure_report"] for a in attempts)


def test_a_stop_that_is_not_done_is_a_budget_failure(conn, forge_root, tmp_path,
                                                     image, model_server, monkeypatch):
    """A Worker that ran out of turns or time is a gate failure, not a crash."""
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server(_green())
    deps = _deps(forge_root, tmp_path, url)
    claim = _claim(conn, project_id)

    real = attempt.run_worker

    def out_of_turns(**kwargs):
        result = real(**kwargs)
        return result.__class__(turns=result.turns, tokens_in=result.tokens_in,
                                tokens_out=result.tokens_out, finished=False,
                                stop_reason="max_turns")

    monkeypatch.setattr(attempt, "run_worker", out_of_turns)
    assert carry.carry(conn, claim, project, deps) == "failed"
    row = _attempts(conn, task_id, claim.epoch)[0]
    assert row["outcome"] == "fail"
    assert row["reason"].startswith("budget: ")


def test_the_gate_a_stop_is_recorded_under():
    """The recorded gate is chosen from the loop's own stop reason:
    only a stall is ``stalled``; running out of turns or time is the budget."""
    assert attempt.stop_gate("stalled") == "stalled"
    assert attempt.stop_gate("max_turns") == "budget"
    assert attempt.stop_gate("deadline") == "budget"


def test_a_stall_is_recorded_with_the_stalled_gate(conn, forge_root, tmp_path,
                                                   image, model_server, monkeypatch):
    """A stall is a model failure recorded under the gate ``stalled``, so the
    suggestion detector sees it. It still spends the
    model budget: both attempts fail as model failures, never as infrastructure,
    and no Task state changes."""
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server(_green())
    deps = _deps(forge_root, tmp_path, url)
    claim = _claim(conn, project_id)

    real = attempt.run_worker

    def stalls(**kwargs):
        result = real(**kwargs)
        return result.__class__(turns=result.turns, tokens_in=result.tokens_in,
                                tokens_out=result.tokens_out, finished=False,
                                stop_reason="stalled")

    monkeypatch.setattr(attempt, "run_worker", stalls)
    assert carry.carry(conn, claim, project, deps) == "failed"
    attempts = _attempts(conn, task_id, claim.epoch)
    # The stall spends the model budget (two attempts), as a model
    # failure: an infra failure would be `infra_error` and spend the other one.
    assert [a["outcome"] for a in attempts] == ["fail", "fail"]
    assert attempts[0]["reason"].startswith("stalled: stalled")
    assert attempts[0]["failure_report"]


def test_a_stall_s_kind_is_in_the_reason_and_the_failure_report(
        conn, forge_root, tmp_path, image, model_server, monkeypatch):
    """The kind stands beside the stop reason, which stays ``stalled``: in the
    attempt's reason and in its Failure Report, under the same gate."""
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server(_green())
    deps = _deps(forge_root, tmp_path, url)
    claim = _claim(conn, project_id)

    real = attempt.run_worker

    def rereads(**kwargs):
        result = real(**kwargs)
        return result.__class__(turns=result.turns, tokens_in=result.tokens_in,
                                tokens_out=result.tokens_out, finished=False,
                                stop_reason="stalled", stall_kind="re-read")

    monkeypatch.setattr(attempt, "run_worker", rereads)
    assert carry.carry(conn, claim, project, deps) == "failed"
    attempts = _attempts(conn, task_id, claim.epoch)
    assert [a["outcome"] for a in attempts] == ["fail", "fail"]
    assert attempts[0]["reason"] == "stalled: stalled (re-read)"
    assert "gate: stalled\ndetail: stalled (re-read)\n" in attempts[0]["failure_report"]


# --- a refused endpoint is configuration ----------


@pytest.mark.parametrize("status, reason", [(401, "auth"), (404, "model")])
def test_a_refused_endpoint_ends_the_task_at_once_and_records_config(
        conn, forge_root, tmp_path, image, events, status, reason):
    """A refused endpoint is configuration, never a model failure — and one
    that a second attempt cannot change is not tried again.

    Found in the comparison of 2026-12-09 (probe F2): a model that does not
    exist was refused correctly as `config`, then tried twice more from the
    infrastructure budget. A refused key, model, parameter or locality is the
    same on the next attempt: the position ends after the first, as an
    ``infra_error`` with the gate ``config``, the model budget untouched, and
    the Task ends in exactly one draft pull request carrying that reason.
    """
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    forge = FakeForgejo()
    fake = FakeModel(lambda request: status)   # the endpoint refuses every request
    url = fake.start()
    try:
        deps = _deps(forge_root, tmp_path, url, forge)
        claim = _claim(conn, project_id)
        assert carry.carry(conn, claim, project, deps) == "failed"
    finally:
        fake.stop()

    attempts = _attempts(conn, task_id, claim.epoch)
    assert [a["outcome"] for a in attempts] == ["infra_error"]
    assert attempts[0]["reason"].startswith("config: ")
    assert "for profile testwriter" in attempts[0]["reason"]
    assert fake.requests == 1     # one request, and no retry of a refusal

    row = _status(conn, task_id)
    assert row["state"] == "failed"
    assert row["failure_reason"].startswith("config: ")

    assert len(forge.created) == 1
    pull = forge.created[0]
    assert pull["title"].startswith("WIP: ")          # a draft
    assert "config" in pull["body"]

    refused = [fields for component, kind, fields in events
               if kind == "scheduler.endpoint_refused"]
    assert len(refused) == 1
    assert refused[0]["profile"] == "testwriter"
    assert refused[0]["reason"] == reason


@pytest.mark.parametrize("reason, turn, final", [
    ("key", None, True), ("auth", None, True), ("model", None, True),
    ("parameter", None, True), ("locality", None, True),
    # The first request is the system prompt, the briefing and the tools; the
    # next attempt sends the same and a Failure Report on top: it cannot fit.
    ("context", 1, True),
    # A history that grew is this attempt's path; another attempt may be shorter.
    ("context", 7, False),
    # A provider's own "prompt is too long" names no turn: tried again.
    ("context", None, False),
])
def test_which_refusal_a_second_attempt_cannot_change(reason, turn, final):
    error = EndpointRefused(reason, "detail")
    if turn is not None:
        error.turn = turn
    assert carry._refusal_is_final(error) is final


# --- an error status mid-attempt is the endpoint's, and it is on the record ---


def test_an_endpoint_error_mid_attempt_spends_the_infra_budget_and_is_recorded(
        conn, forge_root, tmp_path, image, events):
    """A 400 after two turns judged no work, and it did not cost nothing.

    Each attempt makes two requests that are answered and a third the endpoint
    answers with 400. That is the endpoint's failure: every attempt is an
    ``infra_error`` and the model budget is untouched. The attempt row keeps
    the turns and the tokens the two answered requests spent, and the Failure
    Report names the status, what the endpoint said and the shape of the
    request it refused — never a message's content.
    """
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    forge = FakeForgejo()

    def respond(request):
        answered = sum(1 for message in request["messages"]
                       if message.get("role") == "assistant")
        if answered >= 2:
            return 400
        return {"tool_calls": [{"name": "run",
                                "arguments": {"command": f"echo {answered}"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 7}}

    fake = FakeModel(respond)
    url = fake.start()
    try:
        deps = _deps(forge_root, tmp_path, url, forge)
        claim = _claim(conn, project_id)
        assert carry.carry(conn, claim, project, deps) == "failed"
    finally:
        fake.stop()

    attempts = _attempts(conn, task_id, claim.epoch)
    assert [a["outcome"] for a in attempts] == ["infra_error"] * 3
    assert all(a["reason"].startswith("infra: EndpointError: HTTP 400")
               for a in attempts)
    # What the answered requests spent is what the row says.
    assert all((a["tokens_in"], a["tokens_out"], a["turns"]) == (200, 14, 3)
               for a in attempts)
    usage = conn.execute(
        "SELECT model_usage FROM attempts WHERE task_id = %s ORDER BY id",
        (task_id,)).fetchall()
    assert all(sum(_pair(counts)[0] for counts in row[0].values()) == 200
               for row in usage)

    report = attempts[0]["failure_report"]
    assert "endpoint status: 400" in report
    assert "scripted failure" in report
    assert "system user assistant tool assistant tool" in report
    assert "echo 0" not in report          # the shape, never the content

    body = forge.created[0]["body"]
    assert "HTTP 400" in body and "scripted failure" in body
    assert "system user assistant tool assistant tool" in body

    errors = [fields for component, kind, fields in events
              if kind == "model.error"]
    assert len(errors) == 3 and errors[0]["status"] == 400


def _pair(counts) -> tuple:
    """One model's usage, whichever shape the row holds."""
    if isinstance(counts, dict):
        return counts.get("tokens_in"), counts.get("tokens_out")
    return counts[0], counts[1]


# --- a reply that cannot be decoded is a model failure ---


@pytest.mark.parametrize("body", [
    b"<!doctype html><html><body>502 Bad Gateway</body></html>",
    b'{"choices": [{"message": {"content": "hi"',        # truncated JSON
    b'{"choices": [{"message": {"content": "\xff\xfe"}}]}',  # not UTF-8
], ids=["html", "truncated-json", "invalid-utf8"])
def test_a_reply_that_cannot_be_decoded_ends_the_attempt_as_a_model_failure(
        conn, forge_root, tmp_path, image, body):
    """A 200 whose body cannot be decoded is a model failure, not a crash.

    The decode raises a ``ModelError``, not ``JSONDecodeError``/``UnicodeDecodeError``,
    which is none of the three failures ``carry`` classifies and would escape the
    execution, so that the Task is reaped and a later execution repeats already
    verified Stages: the position spends the *model*
    budget (two attempts), finishes with the gate ``model``, and the Task
    ends in its bounded draft pull request — with no provider body in the
    recorded reason or the Failure Report.
    """
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    forge = FakeForgejo()
    fake = RawModel(body)
    url = fake.start()
    try:
        deps = _deps(forge_root, tmp_path, url, forge)
        claim = _claim(conn, project_id)
        assert carry.carry(conn, claim, project, deps) == "failed"
    finally:
        fake.stop()

    attempts = _attempts(conn, task_id, claim.epoch)
    # The model budget is what runs out: two model failures, no infra_error.
    assert [a["outcome"] for a in attempts] == ["fail", "fail"]
    assert all(a["reason"].startswith("model: ") for a in attempts)
    assert fake.requests == 2      # one request per attempt; a malformed reply is not retried

    leaked = body.decode("utf-8", "replace")
    row = _status(conn, task_id)
    assert row["state"] == "failed"
    assert row["failure_reason"].startswith("model: ")
    assert leaked not in row["failure_reason"]
    assert all(leaked not in (a["reason"] or "") for a in attempts)
    assert all(leaked not in (a["failure_report"] or "") for a in attempts)

    assert len(forge.created) == 1          # exactly one, and a draft
    assert forge.created[0]["title"].startswith("WIP: ")
    assert "model" in forge.created[0]["body"]


# --- exactly one pull request -----------------------------


def test_an_open_pull_request_for_the_branch_is_edited_not_duplicated(
        conn, forge_root, tmp_path, image, model_server):
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server(_green())
    forge = FakeForgejo()
    existing = forge.create_pull(OWNER, REPO_NAME, base=DEFAULT_BRANCH,
                                 head=_branch(task_id), title="stale title",
                                 body="stale body")
    deps = _deps(forge_root, tmp_path, url, forge)
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project, deps) == "reviewing"

    assert forge.created == [existing], "a second pull request was opened"
    assert len(forge.edited) == 1
    number, fields = forge.edited[0]
    assert number == existing["number"]
    assert fields["title"].startswith(f"Task {task_id}")
    assert "body" in fields
    assert _status(conn, task_id)["pr_number"] == existing["number"]


# --- fencing --------------------------------------------------------


def test_a_lost_lease_abandons_the_task_without_touching_the_forge(
        conn, forge_root, tmp_path, image, model_server, fresh_db, events):
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    forge = FakeForgejo()

    bumped = []

    def lose_the_lease(_request):
        """Another claim takes the Task while this Worker is mid-run."""
        if bumped:
            return
        bumped.append(True)
        connection = psycopg.connect(fresh_db)
        try:
            connection.execute(
                "UPDATE tasks SET claim_epoch = claim_epoch + 1 WHERE id = %s",
                (task_id,))
            connection.commit()
        finally:
            connection.close()

    _, url = model_server(_green(), before=lose_the_lease)
    deps = _deps(forge_root, tmp_path, url, forge)
    claim = _claim(conn, project_id)
    assert bumped == []

    assert carry.carry(conn, claim, project, deps) == "abandoned"

    assert forge.created == [], "an abandoned Task opened a pull request"
    assert forge.edited == []
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    assert _branch_head(remote, _branch(task_id)) is None, "an abandoned Task pushed"
    assert any(kind == "scheduler.abandoned" for _c, kind, _f in events)
    assert bumped, "the lease was never lost"


# --- the gates' record ---------------------------------------------------------


def test_every_gate_verdict_is_emitted(conn, forge_root, tmp_path, image,
                                       model_server, events):
    project_id = _project(conn)
    _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server(_green())
    deps = _deps(forge_root, tmp_path, url)
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project, deps) == "reviewing"

    gates = [(fields.get("gate"), fields.get("passed"))
             for component, kind, fields in events
             if component == "scheduler" and kind == "scheduler.gate"]
    assert ("paths", True) in gates
    assert ("parse", True) in gates
    assert ("red", True) in gates
    assert ("frozen", True) in gates
    assert ("green", True) in gates
    assert ("report", True) in gates


# --- a lost lease stops the execution that lost it -----------------
#
# ``queue.heartbeat`` returning False is a fact about the *Task Execution*, not
# about one write: the heartbeat thread sets that execution's own signal, and the
# Scheduler reads it at its next dispatch, gate or pause boundary. The proof here
# drives the real seam — a real claim, the builder's own heartbeat thread on the
# real queue, the real Sandbox and the real gates — never a friendly fake that
# cannot express the loss.


def test_a_lost_lease_stops_the_execution_at_the_gate_boundary(
        conn, fresh_db, forge_root, tmp_path, image, model_server, events):
    """F03: an execution whose lease renewal is refused while its Worker runs
    stops at the boundary after that Worker.

    The Worker here is blocked for longer than one heartbeat interval while its
    lease is taken by another claim, so the refusal has landed before the
    attempt's own boundary is reached: the Scheduler judges nothing, commits
    nothing, pushes nothing and opens no pull request.
    """
    project_id = _project(conn)
    task_id = _task(conn)
    taken = []

    def lose_the_lease_mid_run(_request):
        """One tool call's worth of work, with the lease taken in the middle."""
        if taken:
            return
        taken.append(True)
        _lose_the_lease(fresh_db, task_id)
        time.sleep(3.0)   # three heartbeat intervals: the refusal has landed

    fake, url = model_server(_green(), before=lose_the_lease_mid_run)
    forge = FakeForgejo()
    deps = _deps(forge_root, tmp_path, url, forge, lease_seconds=3)
    claim = _claim(conn, project_id)
    loop = _execution(conn, fresh_db, project_id, deps)

    finished = threading.Event()

    def drive():
        loop._run_carry(claim)
        finished.set()

    thread = threading.Thread(target=drive, daemon=True)
    thread.start()
    try:
        assert finished.wait(180), "the execution never ended"
    finally:
        thread.join(timeout=60)
    assert not thread.is_alive()
    assert taken, "the Worker never ran"
    assert fake.requests >= 1

    # The whole point of the boundary: the gate never judged an attempt whose
    # execution had already lost its lease.
    assert not any(kind == "scheduler.gate" for _c, kind, _f in events), \
        "a gate judged work whose execution had lost its lease"

    conn.rollback()
    row = _status(conn, task_id)
    assert row["state"] == "building", "the abandoned execution moved the Task's state"
    assert forge.created == [] and forge.edited == []
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    assert _branch_head(remote, _branch(task_id)) is None, "the execution pushed"
    assert loop.in_flight.snapshot(project_id) == [], "the slot was not freed"


def test_a_lost_lease_at_the_paused_boundary_unwinds_the_execution(
        conn, fresh_db, forge_root, tmp_path, image, model_server, monkeypatch,
        events):
    """F03's second half: a *paused* execution whose lease is refused stops too.

    The human's pause holds the execution at the Worker boundary; the heartbeat
    thread keeps renewing the claim for as long as the Scheduler legitimately
    holds it, and here another claim takes the Task instead. The execution
    unwinds, frees its slot and destroys only the Sandboxes carrying its own
    Task and epoch — never the newer execution's.
    """
    project_id = _project(conn)
    task_id = _task(conn)
    fake, url = model_server(_green())
    forge = FakeForgejo()
    swept = _record_sweeps(monkeypatch)
    held = threading.Event()
    held.set()

    def paused(project_id):
        if not held.is_set():
            # Only a red run reaches this: it releases the boundary so an
            # execution that ignored the loss cannot outlive the test — and
            # cannot leave its connection behind when the session drops the
            # test database.
            raise RuntimeError("the test released the boundary")
        return True

    deps = _deps(forge_root, tmp_path, url, forge, paused=paused, lease_seconds=3)
    claim = _claim(conn, project_id)
    loop = _execution(conn, fresh_db, project_id, deps)

    finished = threading.Event()

    def drive():
        loop._run_carry(claim)
        finished.set()

    thread = threading.Thread(target=drive, daemon=True)
    thread.start()
    try:
        assert _wait_until(lambda: any(kind == "builder.paused_at_boundary"
                                       for _c, kind, _f in events), timeout=60), \
            "the execution never reached the paused boundary"
        _lose_the_lease(fresh_db, task_id)
        assert finished.wait(30), (
            "the execution kept waiting after its lease renewal was refused")
    finally:
        held.clear()
        thread.join(timeout=60)
    assert not thread.is_alive(), "the execution never ended"

    conn.rollback()
    row = _status(conn, task_id)
    assert row["state"] == "building", "the abandoned execution moved the Task's state"
    assert forge.created == [] and forge.edited == []
    assert fake.requests == 0, "a model was asked after the lease was lost"
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    assert _branch_head(remote, _branch(task_id)) is None, "the execution pushed"
    assert loop.in_flight.snapshot(project_id) == [], "the slot was not freed"
    assert swept == [{"tomsquad.task": str(task_id),
                      "tomsquad.epoch": str(claim.epoch),
                      "tomsquad.db": conn.info.dbname}], swept


def test_a_human_pause_with_a_healthy_lease_is_not_a_lost_lease(
        conn, fresh_db, forge_root, tmp_path, image, model_server, events):
    """A pause is a pause.

    The execution waits at the Worker boundary, is never terminated, and runs
    when the project runs again — a pause never sets the lost-lease signal, so
    the new boundary check must change nothing here.
    """
    project_id = _project(conn)
    task_id = _task(conn)
    fake, url = model_server(_green())
    forge = FakeForgejo()
    held = threading.Event()
    held.set()
    deps = _deps(forge_root, tmp_path, url, forge,
                 paused=lambda project_id: held.is_set())
    claim = _claim(conn, project_id)
    loop = _execution(conn, fresh_db, project_id, deps)

    thread = threading.Thread(target=loop._run_carry, args=(claim,), daemon=True)
    thread.start()
    try:
        assert _wait_until(lambda: any(kind == "builder.paused_at_boundary"
                                       for _c, kind, _f in events), timeout=60), \
            "the pause never landed at the Worker boundary"
        time.sleep(0.5)
        assert fake.requests == 0, "a Worker started while the project was paused"
        held.clear()          # the human starts the project again
    finally:
        held.clear()
        thread.join(timeout=180)
    assert not thread.is_alive(), "the paused execution never resumed"

    conn.rollback()
    assert _status(conn, task_id)["state"] == "reviewing"
    assert len(forge.created) == 1 and forge.edited == []
    assert fake.requests >= 3, "the resumed execution never ran its Workers"
    assert not any(kind == "scheduler.lease_lost" for _c, kind, _f in events), \
        "a human pause set the lost-lease signal"
    assert loop.in_flight.snapshot(project_id) == []


# --- The project's own image, built before its loop claims --------------
#
# A project whose dependencies are not in the base image names an overlay, and
# the attempt's image is that overlay's content address (`image_for`). Nothing
# built it, so the first Task of such a project would have had to build inside
# its own deadline — or, worse, run in an image that cannot import the package
# under test. The build happens in the builder, before the loop claims anything,
# and a build that fails is infrastructure: it is recorded with the project's
# slug and the loop does not start.


def _overlay(tmp_path) -> Path:
    overlay = tmp_path / "worker" / "demo.Dockerfile"
    overlay.parent.mkdir(parents=True, exist_ok=True)
    overlay.write_text(f"FROM {sb.BASE_IMAGE}\n", encoding="utf-8")
    return overlay


def _overlay_project(overlay) -> builder.Project:
    return builder.Project(id=1, slug="demo", owner=OWNER, repo=REPO_NAME,
                           default_branch=DEFAULT_BRANCH, concurrency_limit=1,
                           worker_image=str(overlay), protected_paths=())


class _StopAtConnect(RuntimeError):
    """Stops the loop at its first connection, which is the claim's own boundary."""


@requires_docker
def test_the_project_image_is_built_before_its_loop_claims(monkeypatch, tmp_path):
    """The overlay is built before the loop opens the connection it
    claims on, so no Task ever waits for a build inside its own deadline."""
    order = []
    monkeypatch.setattr(
        builder.sandbox, "ensure_project_image",
        lambda project: order.append(("build", project.slug))
        or "tomsquad-worker-demo:000000000000")

    def connect():
        order.append(("connect", "demo"))
        raise _StopAtConnect()

    loop = builder.ProjectLoop(_overlay_project(_overlay(tmp_path)),
                               _deps(tmp_path, tmp_path, "http://127.0.0.1:1"),
                               connect=connect)
    with pytest.raises(_StopAtConnect):
        loop.run(threading.Event())

    assert order and order[0] == ("build", "demo"), \
        "the loop reached its claim boundary before it built the project's image"
    assert order[1][0] == "connect"


@requires_docker
def test_a_failed_image_build_leaves_the_project_loop_unstarted(
        monkeypatch, tmp_path, events):
    """The failure is infrastructure, with the project's slug, and the
    loop never claims — there is no Task to blame for it."""
    def refuse(project):
        raise sb.SandboxError("docker build tomsquad-worker-demo:000000000000 failed")

    monkeypatch.setattr(builder.sandbox, "ensure_project_image", refuse)
    monkeypatch.setattr(builder.queue, "claim",
                        lambda *a, **k: pytest.fail("the loop claimed with no image"))
    loop = builder.ProjectLoop(_overlay_project(_overlay(tmp_path)),
                               _deps(tmp_path, tmp_path, "http://127.0.0.1:1"),
                               connect=lambda: pytest.fail("the loop started with no image"))

    loop.run(threading.Event())

    failures = [fields for _component, kind, fields in events
                if kind == "project_loop.image_failed"]
    assert len(failures) == 1, failures
    assert failures[0]["slug"] == "demo"
    assert "docker build" in failures[0]["error"]


# --- The attempt row pins the instructions it ran under -------------------

PROFILE_FILES = {"testwriter": "testwriter.yaml",
                 "implementer-small": "implementer-small.yaml",
                 "reporter": "reporter.yaml"}


def _profile_hashes(conn, task_id):
    """``{stage ordinal: (prompt, profile, tool contract)}`` the rows pinned."""
    rows = conn.execute(
        "SELECT s.ordinal, a.prompt_sha256, a.profile_sha256, a.tool_contract_sha256"
        " FROM attempts a JOIN task_stages s ON s.id = a.stage_id"
        " WHERE a.task_id = %s ORDER BY a.id", (task_id,)).fetchall()
    return {ordinal: (prompt, profile, contract)
            for ordinal, prompt, profile, contract in rows}


def _profiles_by_ordinal(conn, task_id):
    rows = conn.execute(
        "SELECT s.ordinal, w.profile FROM task_stages s"
        " JOIN task_workers w ON w.stage_id = s.id WHERE s.task_id = %s"
        " ORDER BY s.ordinal", (task_id,)).fetchall()
    return dict(rows)


def test_an_attempt_row_pins_the_instructions_the_worker_ran_under(
        conn, forge_root, tmp_path, image, model_server):
    """The real claim-and-run path records the three hashes of the bytes it read.

    Every attempt row the Scheduler wrote carries the sha256 of the prompt
    file the Worker read, of the profile it ran with — its canonical fields,
    the same normalisation a Replay candidate stores — and of the tool
    contract the loop offered it. The row's values are compared
    with hashes taken here from the files, not with anything the code under
    test produced.
    """
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _fake, url = model_server(_green())
    deps = _deps(forge_root, tmp_path, url)
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project, deps) == "reviewing"

    pinned = _profile_hashes(conn, task_id)
    assert sorted(pinned) == [1, 2, 3]
    for ordinal, profile_name in _profiles_by_ordinal(conn, task_id).items():
        profile = profiles.load_profile(REPO / "profiles" / PROFILE_FILES[profile_name])
        prompt_sha, profile_sha, contract_sha = pinned[ordinal]
        assert prompt_sha == hashlib.sha256(
            (REPO / profile["system_prompt"]).read_bytes()).hexdigest()
        body = {key: value for key, value in profile.items() if key != "name"}
        body["allowed_tools"] = sorted(body["allowed_tools"])
        expected = hashlib.sha256(json.dumps(
            body, sort_keys=True, separators=(",", ":"),
            ensure_ascii=False).encode("utf-8")).hexdigest()
        assert profile_sha == expected, f"stage {ordinal}'s profile hash"
        offered = [schema for schema in TOOLS
                   if schema["function"]["name"] in profile["allowed_tools"]]
        assert contract_sha == hashlib.sha256(json.dumps(
            offered, sort_keys=True, separators=(",", ":"),
            ensure_ascii=False).encode("utf-8")).hexdigest()
    # The pinned values are real hashes, not placeholders.
    assert all(value and len(value) == 64 for trio in pinned.values()
               for value in trio)


def test_the_briefing_a_worker_received_names_its_row_s_values(
        conn, forge_root, tmp_path, image, model_server, monkeypatch):
    """What the Worker was sent names the same values its row carries.

    The loop runs inside the one seam, so the briefing is captured
    where the seam hands it over — the text a Worker really received, not a
    renderer's opinion — and its three values are the row's three.
    """
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _fake, url = model_server(_green())
    deps = _deps(forge_root, tmp_path, url)
    claim = _claim(conn, project_id)

    briefings = []
    real = attempt.run_worker

    def record(**kwargs):
        briefings.append(kwargs["briefing"])
        return real(**kwargs)

    monkeypatch.setattr(attempt, "run_worker", record)
    assert carry.carry(conn, claim, project, deps) == "reviewing"

    assert len(briefings) == 3
    # The ordinals' values as tuples, in ordinal order: a Worker's briefing
    # names its own position's three, and no other position's.
    pinned = _profile_hashes(conn, task_id)
    named = []
    for text in briefings:
        [line] = [line for line in text.splitlines() if "prompt_sha256=" in line]
        found = dict(re.findall(
            r"\b(prompt_sha256|profile_sha256|tool_contract_sha256)=([^\s,]+)", line))
        named.append(tuple(found[key] for key in
                           ("prompt_sha256", "profile_sha256",
                            "tool_contract_sha256")))
        assert "skills" not in line, "the skills stay on the row, not the line"
    assert list(named) == [pinned[ordinal] for ordinal in sorted(pinned)]
    assert len(set(named)) == len(named), "each position pinned its own values"


def test_a_replay_candidate_stores_the_profile_hash_the_row_pinned(
        conn, forge_root, tmp_path, image, model_server):
    """A finished Task's row and its Replay candidate name the same profile.

    A candidate stores each profile in ``replay``'s canonical form; the row
    pinned the same normalisation for the profile the Task ran with, so a
    reader resolving the row and a reader resolving the candidate get one
    answer.
    """
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _fake, url = model_server(_green())
    deps = _deps(forge_root, tmp_path, url)
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project, deps) == "reviewing"

    pinned = _profile_hashes(conn, task_id)
    ordinals = _profiles_by_ordinal(conn, task_id)
    for ordinal, profile_name in ordinals.items():
        profile = profiles.load_profile(REPO / "profiles" / PROFILE_FILES[profile_name])
        [entry] = replay._profiles([profile])
        name, body = entry
        assert name == profile_name
        candidate_sha = hashlib.sha256(json.dumps(
            body, sort_keys=True, separators=(",", ":"),
            ensure_ascii=False).encode("utf-8")).hexdigest()
        assert candidate_sha == pinned[ordinal][1]
        # ...and the prompt it carries is the prompt file's exact bytes.
        text = (REPO / profile["system_prompt"]).read_text(encoding="utf-8")
        assert hashlib.sha256(text.encode("utf-8")).hexdigest() == pinned[ordinal][0]
