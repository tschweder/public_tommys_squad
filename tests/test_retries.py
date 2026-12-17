"""tests/test_retries.py — retries from the same commit, two budgets.

A Worker *position* is a bounded series of attempts, and every attempt starts
from the same commit: a failed attempt's changes stay on its attempt row as
evidence, its commit is discarded, and the next attempt reads the previous one's
Failure Report. Model failures and infrastructure failures spend separate,
finite budgets from ``EngineSettings``; exhausting either ends the Task in its
one draft pull request.

Only two things here are fakes: the Workers' model (``FakeModel``, on
127.0.0.1) and the forge (an in-memory client). The remote is a bare repository
in ``tmp_path``, the Sandbox is real, the gates are real, and every assertion
reads what git and PostgreSQL actually hold rather than what a mock was told.
Skipped unless ``TOMSQUAD_DOCKER == "1"``, which the check service sets.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import attempt, carry, config, debuglog, queue, sandbox as sb  # noqa: E402
from agentctl.agent.model import ModelClient  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import (  # noqa: E402,F401
    _branch,
    _claim,
    _git,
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

# The test Stage's two attempts are two different test files, so that an
# attempt which carried the other one's diff would fail its own path gate.
TEST_ONE = "tests/test_one.py"
TEST_TWO = "tests/test_two.py"
TEST_SOURCE = ("def test_add():\n"
               "    import add\n"
               "    assert add.add(1, 2) == 3\n")
TEST_TWO_SOURCE = ("def test_add_twice():\n"
                   "    import add\n"
                   "    assert add.add(2, 2) == 4\n")
# A test that passes before the implementation exists: the red gate refuses it,
# so it is exactly what a retried test Worker's first attempt writes.
TEST_PASSING_SOURCE = "def test_nothing():\n    assert True\n"
IMPL_PATH = "add.py"
IMPL_BAD = "def add(a, b):\n    return a - b\n"
IMPL_GOOD = "def add(a, b):\n    return a + b\n"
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


def _briefing_of(messages) -> str:
    """The one brief a Worker was handed, out of the request's messages."""
    for message in messages:
        if message.get("role") == "user":
            return message.get("content") or ""
    return ""


def _retried(messages_or_briefing) -> bool:
    """Is this the briefing of a second (or later) attempt?

    Only a retry after a *model* failure carries `## Previous attempt`,
    so the briefing itself tells the scripted Worker apart.
    """
    text = (messages_or_briefing if isinstance(messages_or_briefing, str)
            else _briefing_of(messages_or_briefing))
    return "## Previous attempt" in text


def _stage_of(messages_or_briefing) -> str | None:
    """Which Stage briefed this Worker, read from the briefing's own line."""
    text = (messages_or_briefing if isinstance(messages_or_briefing, str)
            else _briefing_of(messages_or_briefing))
    if "Your tests must fail now" in text:
        return "test"
    if "Make the tests pass without changing them" in text:
        return "implementation"
    if ".tomsquad/facts.md" in text:
        return "report"
    return None


def _responder(files, before=None):
    """A scripted Worker: write `files[stage]`, then stop.

    A value may be a list of writes or a dict keyed by `"retry"` / `"first"`,
    which is how one position is scripted to differ between its attempts.
    """
    def respond(request):
        if before is not None:
            before(request)
        messages = request.get("messages") or []
        if any(message.get("role") == "tool" for message in messages):
            return {"content": "done"}
        writes = files.get(_stage_of(messages)) or []
        if isinstance(writes, dict):
            writes = writes["retry" if _retried(messages) else "first"]
        if not writes:
            return {"content": "nothing to do"}
        return {"tool_calls": [{"name": "write_file",
                                "arguments": {"path": path, "content": content}}
                               for path, content in writes]}
    return respond


def _always(status):
    """A model endpoint that answers one HTTP status to every request."""
    return lambda request: status


@pytest.fixture
def model_server():
    servers = []

    def start(files, before=None):
        fake = FakeModel(files if callable(files) else _responder(files, before=before))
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


def _project_row(conn, project_id):
    from agentctl import builder
    row = conn.execute(
        "SELECT id, slug, owner, repo, default_branch, concurrency_limit,"
        " worker_image, protected_paths FROM projects WHERE id = %s",
        (project_id,),
    ).fetchone()
    return builder.Project(id=row[0], slug=row[1], owner=row[2], repo=row[3],
                           default_branch=row[4], concurrency_limit=row[5],
                           worker_image=row[6], protected_paths=tuple(row[7] or ()))


def _deps(forge_root, tmp_path, model_url, forge=None, *, engine=None, sleep=None):
    return carry.Deps(
        engine=engine if engine is not None else config.EngineSettings(),
        forge=forge if forge is not None else FakeForgejo(),
        model=ModelClient(config.ModelSettings(
            base_url=model_url, model_id="fake-model", api_key=None), sleep=sleep),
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
        "SELECT s.type, a.attempt_no, a.outcome, a.reason, a.base_sha, a.head_sha,"
        " a.tests_total, a.tokens_in, a.tokens_out, a.failure_report"
        " FROM attempts a JOIN task_stages s ON s.id = a.stage_id"
        " WHERE a.task_id = %s AND a.epoch = %s ORDER BY a.id",
        (task_id, epoch)).fetchall()
    names = ("stage", "attempt_no", "outcome", "reason", "base_sha", "head_sha",
             "tests_total", "tokens_in", "tokens_out", "failure_report")
    return [dict(zip(names, row)) for row in rows]


def _implementation_attempts(conn, task_id, epoch) -> list:
    return [a for a in _attempts(conn, task_id, epoch) if a["stage"] == "implementation"]


@pytest.fixture
def briefings(monkeypatch):
    """Every briefing a Worker was handed, in attempt order."""
    records = []
    # The loop runs inside the one Attempt seam, so a test scripts what a
    # Worker answers there; carry(), the Sandbox and the gates stay real.
    real = attempt.run_worker

    def record(**kwargs):
        records.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(attempt, "run_worker", record)
    return records


def _green():
    return {
        "test": [(TEST_ONE, TEST_SOURCE)],
        "implementation": [(IMPL_PATH, IMPL_GOOD)],
        "report": [(".tomsquad/note.md", NOTE)],
    }


# --- a retry: model failure, then success --------------------------------------


def test_a_test_worker_whose_first_test_passes_is_retried_from_the_same_commit(
        conn, forge_root, tmp_path, image, model_server, briefings):
    """Attempt 1's test passes, so the run is not red and the gate refuses it;
    attempt 2 starts from the same commit, reads attempt 1's Failure Report, and
    is the only one of the two on the branch."""
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server({
        "test": {"first": [(TEST_ONE, TEST_PASSING_SOURCE)],
                 "retry": [(TEST_TWO, TEST_TWO_SOURCE)]},
        "implementation": [(IMPL_PATH, IMPL_GOOD)],
        "report": [(".tomsquad/note.md", NOTE)],
    })
    forge = FakeForgejo()
    deps = _deps(forge_root, tmp_path, url, forge)
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project, deps) == "reviewing"

    attempts = _attempts(conn, task_id, claim.epoch)
    assert [a["stage"] for a in attempts] == ["test", "test", "implementation",
                                              "report"]
    assert [a["outcome"] for a in attempts] == ["fail", "pass", "pass", "pass"]
    first, second = attempts[0], attempts[1]
    assert (first["attempt_no"], second["attempt_no"]) == (1, 2)

    # it was refused for not being red, and both attempts start from the same
    # commit — the Task's base
    assert first["reason"].startswith("red: ")
    assert first["base_sha"] == second["base_sha"] == _status(conn, task_id)["base_sha"]
    assert first["head_sha"] != second["head_sha"]

    # the retry's briefing carries attempt 1's Failure Report
    retry = [b for b in briefings if _retried(b["briefing"])]
    assert len(retry) == 1, "no briefing carried a previous attempt"
    assert first["failure_report"] in retry[0]["briefing"]

    # only attempt 2's test file is on the branch, and only it is frozen
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    assert _remote_file(remote, _branch(task_id), TEST_TWO) == TEST_TWO_SOURCE
    assert _remote_file(remote, _branch(task_id), TEST_ONE) is None
    assert set(queue.frozen(conn, task_id, claim.epoch)) == {TEST_TWO}


def test_a_model_failure_is_retried_into_a_pass(conn, forge_root, tmp_path, image,
                                                model_server, briefings):
    """Attempt 1's gate refuses it; attempt 2 starts from the same commit,
    reads attempt 1's Failure Report, and passes."""
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server({
        "test": [(TEST_ONE, TEST_SOURCE)],
        "implementation": {"first": [(IMPL_PATH, IMPL_BAD)],
                           "retry": [(IMPL_PATH, IMPL_GOOD)]},
        "report": [(".tomsquad/note.md", NOTE)],
    })
    forge = FakeForgejo()
    deps = _deps(forge_root, tmp_path, url, forge)
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project, deps) == "reviewing"

    attempts = _attempts(conn, task_id, claim.epoch)
    assert [a["stage"] for a in attempts] == ["test", "implementation",
                                              "implementation", "report"]
    assert [a["outcome"] for a in attempts] == ["pass", "fail", "pass", "pass"]
    first, second = attempts[1], attempts[2]
    assert (first["attempt_no"], second["attempt_no"]) == (1, 2)

    # both attempts of the position start from the same commit
    assert first["base_sha"] == second["base_sha"]
    assert first["base_sha"] == attempts[0]["head_sha"]
    # the failed attempt kept its evidence, its diff and its Failure Report
    assert first["reason"].startswith("green: ")
    assert first["failure_report"]

    # the retry's briefing carries attempt 1's Failure Report
    retry = [b for b in briefings if _retried(b["briefing"])]
    assert len(retry) == 1, "no briefing carried a previous attempt"
    impl = [b for b in briefings if _stage_of(b["briefing"]) == "implementation"]
    assert len(impl) == 2
    # the first attempt is briefed with no Failure Report: there is none yet
    assert "## Previous attempt" not in impl[0]["briefing"]
    assert impl[1]["briefing"].count("## Previous attempt") == 1
    assert first["failure_report"] in impl[1]["briefing"]

    # exactly one pull request, and the branch holds attempt 2's file only
    assert len(forge.created) == 1
    assert not forge.created[0]["title"].startswith("WIP: ")
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    assert _remote_file(remote, _branch(task_id), IMPL_PATH) == IMPL_GOOD


def test_a_compact_retry_reads_the_gate_the_first_assertion_and_the_diff_stat(
        conn, forge_root, tmp_path, image, model_server, briefings, monkeypatch):
    """In the compact briefing the previous attempt's report is the gate's lines,
    the first failing assertion the Scheduler's own run printed, and the diff
    stat of what the refused attempt changed — computed in the Scheduler's own
    checkout before the attempt's commit was discarded."""
    monkeypatch.setattr(attempt, "briefing_form", lambda endpoint_for: True)
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server({
        "test": [(TEST_ONE, TEST_SOURCE)],
        "implementation": {"first": [(IMPL_PATH, IMPL_BAD)],
                           "retry": [(IMPL_PATH, IMPL_GOOD)]},
        "report": [(".tomsquad/note.md", NOTE)],
    })
    deps = _deps(forge_root, tmp_path, url, FakeForgejo())
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project, deps) == "reviewing"

    first = _attempts(conn, task_id, claim.epoch)[1]
    assert first["reason"].startswith("green: ")
    impl = [b for b in briefings if _stage_of(b["briefing"]) == "implementation"]
    retry = impl[1]["briefing"]
    section = retry[retry.index("## Previous attempt"):]
    assert "gate: green" in section
    assert "assert -1 == 3" in section          # add(1, 2) with a - b
    assert f" {IMPL_PATH} |" in section            # git's own diff stat line
    assert "file changed" in section
    # The rest of the stored report stays out of the compact briefing.
    assert first["failure_report"] not in section
    assert "stage: implementation" not in section


def test_the_briefing_carries_the_queue_acceptance_verbatim_every_attempt(
        conn, forge_root, tmp_path, image, model_server, briefings, monkeypatch):
    """The Acceptance Command is the queue's, and every attempt is judged with
    it — the Worker sees it in its briefing, verbatim."""
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server({
        "test": [(TEST_ONE, TEST_SOURCE)],
        "implementation": {"first": [(IMPL_PATH, IMPL_BAD)],
                           "retry": [(IMPL_PATH, IMPL_GOOD)]},
        "report": [(".tomsquad/note.md", NOTE)],
    })
    deps = _deps(forge_root, tmp_path, url)
    claim = _claim(conn, project_id)

    # the Scheduler's own runs, as they happened: the command it was handed
    judged = []
    real_acceptance = carry.gates.run_acceptance

    def record(tree, command, **kwargs):
        judged.append(command)
        return real_acceptance(tree, command, **kwargs)

    monkeypatch.setattr(carry.gates, "run_acceptance", record)
    assert carry.carry(conn, claim, project, deps) == "reviewing"

    assert len(briefings) == 4, "an attempt was not briefed"
    for handed in briefings:
        assert ACCEPTANCE in handed["briefing"]
    # and it is the queue's own text, not a Worker's copy of it: every judged
    # attempt — the red run and both implementation attempts — used it
    assert queue.plan(conn, task_id)["acceptance"] == ACCEPTANCE
    # …and so did the runs the proofs add: the base commit's, the two
    # repetitions of the green run, and the red run again with the
    # implementation stubbed.
    assert [command for command in judged if command == ACCEPTANCE] == [ACCEPTANCE] * 6
    (stubbed,) = [command for command in judged if command != ACCEPTANCE]
    assert stubbed.endswith(f" && {ACCEPTANCE}")


# --- the model budget ----------------------------------------------------------


def test_the_model_budget_is_finite_and_ends_in_one_draft(conn, forge_root, tmp_path,
                                                          image, model_server):
    """RETRY_MAX_ATTEMPTS=2 with both attempts refused: the Task ends failed
    with exactly one draft pull request whose body names the model budget."""
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server({
        "test": [(TEST_ONE, TEST_SOURCE)],
        "implementation": [(IMPL_PATH, IMPL_BAD)],
    })
    forge = FakeForgejo()
    deps = _deps(forge_root, tmp_path, url, forge,
                 engine=config.EngineSettings(retry_max_attempts=2))
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project, deps) == "failed"

    attempts = _attempts(conn, task_id, claim.epoch)
    assert [a["stage"] for a in attempts] == ["test", "implementation",
                                              "implementation"]
    assert [a["outcome"] for a in attempts] == ["pass", "fail", "fail"]
    impl = _implementation_attempts(conn, task_id, claim.epoch)
    assert [a["attempt_no"] for a in impl] == [1, 2]
    assert impl[0]["base_sha"] == impl[1]["base_sha"]

    row = _status(conn, task_id)
    assert row["state"] == "failed"
    assert len(forge.created) == 1, "not exactly one pull request"
    body = forge.created[0]["body"]
    assert forge.created[0]["title"].startswith("WIP: ")
    assert "Gate: green" in body
    assert "Attempt: 2 — the model budget ran out" in body
    assert "attempts: model 2, infra 0" in body
    # the refused changes never reached the branch
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    assert IMPL_PATH not in _remote_paths(remote, _branch(task_id))


def test_the_failure_report_says_which_budget_ran_out(conn, forge_root, tmp_path,
                                                      image, model_server, events):
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server({
        "test": [(TEST_ONE, TEST_SOURCE)],
        "implementation": [(IMPL_PATH, IMPL_BAD)],
    })
    deps = _deps(forge_root, tmp_path, url,
                 engine=config.EngineSettings(retry_max_attempts=2))
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project, deps) == "failed"

    impl = _implementation_attempts(conn, task_id, claim.epoch)
    text = impl[-1]["failure_report"]
    assert "attempt: 2 — the model budget ran out" in text
    assert "attempts: model 2, infra 0" in text

    kinds = [(fields.get("budget_kind"), fields.get("attempts"),
              fields.get("position"))
             for component, kind, fields in events
             if component == "scheduler" and kind == "attempt.exhausted"]
    assert kinds and kinds[0][0] == "model"
    assert kinds[0][1] == 2

    retries = [(fields.get("budget_kind"), fields.get("attempt_no"),
                fields.get("position"))
               for component, kind, fields in events
               if component == "scheduler" and kind == "attempt.retrying"]
    # attempt 1 was refused and retried; attempt 2 is the one that ran out
    assert ("model", 1, "2.1") in retries
    assert not [fields for component, kind, fields in events
                if component == "scheduler" and kind == "attempt.retrying"
                and fields.get("attempt_no") == 2]


# --- the infrastructure budget -------------------------------------------------


def test_the_infrastructure_budget_does_not_spend_the_model_budget(
        conn, forge_root, tmp_path, image, model_server, events):
    """A model endpoint that keeps answering 503: three infra_error attempts,
    then failed — and a model budget of 1 does not shorten it."""
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    # no sleeping through the client's own backoff (2 + 4 + 8 seconds a call)
    _, url = model_server(_always(503))
    forge = FakeForgejo()
    deps = _deps(forge_root, tmp_path, url, forge, sleep=lambda _seconds: None,
                 engine=config.EngineSettings(retry_max_attempts=1))
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project, deps) == "failed"

    attempts = _attempts(conn, task_id, claim.epoch)
    assert [a["stage"] for a in attempts] == ["test"] * 3
    assert [a["outcome"] for a in attempts] == ["infra_error"] * 3
    assert [a["attempt_no"] for a in attempts] == [1, 2, 3]
    assert all(a["reason"].startswith("infra: ") for a in attempts)
    # an infra attempt keeps its own evidence row, but no Failure Report of it
    # is ever handed to a retry: no model attempt was spent
    assert all("the infrastructure budget" not in (a["failure_report"] or "")
               for a in attempts[:2])
    assert "attempt: 3 — the infrastructure budget ran out" in \
        attempts[-1]["failure_report"]

    row = _status(conn, task_id)
    assert row["state"] == "failed"
    assert "infra" in row["failure_reason"]
    assert len(forge.created) == 1
    body = forge.created[0]["body"]
    assert "Attempt: 3 — the infrastructure budget ran out" in body
    assert "attempts: model 0, infra 3" in body

    exhausted = [fields for component, kind, fields in events
                 if component == "scheduler" and kind == "attempt.exhausted"]
    assert [f["budget_kind"] for f in exhausted] == ["infra"]
    assert exhausted[0]["attempts"] == 3
    assert not [f for _c, k, f in events
                if k == "attempt.retrying" and f["budget_kind"] == "model"]


def test_an_infrastructure_retry_gets_no_previous_attempt(
        conn, forge_root, tmp_path, image, model_server, briefings, events):
    """The retry after an infrastructure failure gets no Failure Report — the
    Worker's own work was never judged."""
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    # The client makes one call plus three retries before it raises InfraError,
    # so a 503 that ends an attempt must answer all four of them; the second
    # attempt then works normally.
    calls = []
    _writes = {"test": [(TEST_ONE, TEST_SOURCE)],
               "implementation": [(IMPL_PATH, IMPL_GOOD)],
               "report": [(".tomsquad/note.md", NOTE)]}
    works = _responder(_writes)

    def flaky(request):
        calls.append(request)
        if len(calls) <= 4:
            return 503
        return works(request)

    _, url = model_server(flaky)
    deps = _deps(forge_root, tmp_path, url, sleep=lambda _seconds: None)
    claim = _claim(conn, project_id)

    assert carry.carry(conn, claim, project, deps) == "reviewing"

    attempts = _attempts(conn, task_id, claim.epoch)
    assert [a["outcome"] for a in attempts] == ["infra_error", "pass", "pass",
                                                "pass"]
    assert attempts[0]["base_sha"] == attempts[1]["base_sha"]

    # the retry is a fresh Worker: no Failure Report, because nothing judged
    # attempt 1
    assert len(briefings) == 4
    for handed in briefings:
        assert "## Previous attempt" not in handed["briefing"]

    # the first attempt spent the infrastructure budget, never the model one
    retries = [(fields.get("budget_kind"), fields.get("attempt_no"))
               for component, kind, fields in events
               if component == "scheduler" and kind == "attempt.retrying"]
    assert retries == [("infra", 1)]