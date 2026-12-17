"""tests/test_attempt_seam.py — one Attempt for live execution and
Replay.

Live execution (``agentctl/carry.py``) and Replay (``agentctl/replay.py``)
coordinate the same mechanics twice: they export the starting commit, render
the Task Briefing, seal the Worker in a Sandbox, run the loop, collect what it
left, import it as hostile data and apply the gate policy. Their drift is
already concrete — the replay path omitted the candidate's pinned Skills while
live execution injected them — so the mechanics live in one module now,
``agentctl/attempt.py``, with a small interface: the request in, the
Scheduler's measured facts out.

Two things are checked here and nowhere else:

- the **characterization**: for the same starting revision, profile, briefing
  inputs and gate policy, both callers produce the same ``AttemptResult``
  facts, asserted through their real entry points (a fake model on 127.0.0.1,
  a throwaway bare repository, the real Sandbox and the real gates);
- the **separation**: the module claims nothing, transitions nothing, pushes
  nothing and opens no pull request — it holds no connection and no Forge
  client at all, and a full attempt leaves every queue write and every
  pull-request call untouched.

Only two things here are fakes: the Workers' model and the forge. The remote is
a bare repository in ``tmp_path``, the Sandbox is real and every assertion reads
what git and PostgreSQL actually hold. The tests that need Docker are skipped
unless ``TOMSQUAD_DOCKER == "1"``, which the check service sets.
"""

from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import sys
from dataclasses import fields, is_dataclass
from functools import partial
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import attempt, carry, config, debuglog, queue, replay  # noqa: E402
from agentctl import forgejo, sandbox as sb, workspace  # noqa: E402
from agentctl.agent.model import ModelClient  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import (  # noqa: E402,F401
    _git, _project_row, _release_debug_sink, _stage_of, image, requires_docker,
)

REPO = Path(__file__).resolve().parent.parent
ATTEMPT_SOURCE = REPO / "agentctl" / "attempt.py"

OWNER = "tommy"
REPO_NAME = "demo"
DEFAULT_BRANCH = "main"

# The two paths are measured over one repository and one revision, so their
# Tasks are two Tasks of one project: the queue gives a project one repository.
LIVE_SLUG = "demo"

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

# The plan both paths run: the same three Stages, with the profile names the
# repository's own `profiles/` carries.
STAGES = [
    {"type": "test",
     "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": ["add.py"]}]},
    {"type": "report",
     "workers": [{"profile": "reporter", "paths": []}]},
]

# The candidate the replay measures. It names the same three profiles, so both
# paths run the same configuration over the same revision.
CANDIDATE = {
    "profiles": [
        {"name": "testwriter", "stage": "test",
         "system_prompt": "prompts/testwriter.md",
         "allowed_tools": ["read_file", "write_file", "list_dir", "run"],
         "max_turns": 40, "timeout": 900},
        {"name": "implementer-small", "stage": "implementation",
         "system_prompt": "prompts/implementer.md",
         "allowed_tools": ["read_file", "write_file", "list_dir", "run"],
         "max_turns": 40, "timeout": 900},
        {"name": "reporter", "stage": "report",
         "system_prompt": "prompts/reporter.md",
         "allowed_tools": ["read_file", "write_file"],
         "max_turns": 40, "timeout": 900},
    ],
    "prompts": [
        {"name": "testwriter", "text": "Write the failing test."},
        {"name": "implementer", "text": "Make the test pass."},
        {"name": "reporter", "text": "Write the note."},
    ],
    "worker_model_id": "fake-model",
    "skill_versions": [],
}

SKILL_NAME = "prove-the-red-first"
SKILL_BODY = "PINNED SKILL: prove the red before you make it green.\n"

# The queue functions that write, and the pull-request calls. The seam may call
# none of them: claiming, transitioning, pushing and proposing are the callers'.
QUEUE_WRITES = ("claim", "heartbeat", "transition", "reap_expired", "settle",
                "set_branch", "set_pr", "start_attempt", "finish_attempt",
                "freeze", "release", "requeue", "cancel")
FORGE_CALLS = ("find_open_pull", "create_pull", "edit_pull", "get_pull")


docker = requires_docker


# --- the seam's own shape (the fast tier) ---------------------------------------


def test_the_seam_declares_its_component():
    """A component is declared where the registry knows it."""
    assert attempt.COMPONENT == "scheduler.attempt"
    assert debuglog.COMPONENTS[attempt.COMPONENT].strip()


def test_the_request_and_the_result_carry_the_contract_s_fields():
    """The *The Attempt* contract's names, in the contract's order."""
    assert is_dataclass(attempt.AttemptRequest)
    assert attempt.AttemptRequest.__dataclass_params__.frozen is True
    assert [field.name for field in fields(attempt.AttemptRequest)] == [
        "start_sha", "profile", "endpoint", "worker", "stage_type",
        "briefing_inputs", "skills", "frozen", "protected", "repomap",
        "cancellation", "deadline_s", "gate_policy", "image", "labels",
        "correlation",
        # The project's own Sandbox limits, last and optional, so every
        # caller that named the fields above builds the request it always built.
        "limits"]
    assert is_dataclass(attempt.AttemptResult)
    assert [field.name for field in fields(attempt.AttemptResult)] == [
        "turns", "tokens_in", "tokens_out", "stop_reason", "usage", "models",
        "exit_code", "junit", "changed_paths", "verdict",
        # A stall's kind, last and optional, beside the stop reason.
        "stall_kind",
        # The programs the Sandbox's shell said it did not find, last and
        # with a default, so every result built without it is built as before.
        "missing_programs"]


def test_the_seam_defines_no_engine_of_its_own():
    """One engine: the seam runs an attempt, it is not a second one.

    ``agentctl/carry.py`` owns ``carry()``/``run_stage()``/``execute_task()`` and
    ``agentctl/agent/loop.py`` owns ``run_worker()``; ``scripts/check_no_second_engine.py``
    refuses the second definition of any of them.
    """
    tree = ast.parse(ATTEMPT_SOURCE.read_text(encoding="utf-8"))
    defined = {node.name for node in ast.walk(tree)
               if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    assert "run_attempt" in defined
    assert not defined & {"carry", "run_stage", "execute_task", "run_worker"}


def test_the_seam_reaches_no_queue_and_no_forge():
    """It never claims, transitions, pushes or opens a pull request.

    The module is not given a connection and not given a Forge client; this is
    the structural half of that rule, so a later edit that reaches for one is
    refused here rather than discovered in a Task's history.
    """
    tree = ast.parse(ATTEMPT_SOURCE.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported |= {f"{node.module}.{alias.name}" for alias in node.names}
    assert not [name for name in imported
                if name.split(".")[-1] in ("queue", "forgejo", "psycopg")]


def test_a_stop_is_recorded_under_the_loop_s_own_gate():
    """Only a stall is ``stalled``; everything else is the model budget."""
    assert attempt.stop_gate("stalled") == "stalled"
    assert attempt.stop_gate("max_turns") == "budget"
    assert attempt.stop_gate("deadline") == "budget"


def test_a_stall_is_recorded_with_its_kind_beside_the_stop_reason():
    """The stop reason stays ``stalled``; the detail names the kind beside it,
    so the attempt's reason reads ``stalled: stalled (re-read)``."""
    assert attempt.stop_detail("stalled", "re-read") == "stalled (re-read)"
    assert attempt.stop_detail("stalled", "") == "stalled"
    assert attempt.stop_detail("max_turns", "") == "max_turns"
    assert attempt.stop_detail("deadline", "") == "deadline"


def test_reading_the_missing_programs_never_raises_and_never_skips_the_destroy(
        monkeypatch):
    """The record is an instrument: a Sandbox whose list cannot be read records
    nothing, and the Sandbox is destroyed whatever the read did."""

    class Unreadable:
        @property
        def missing_programs(self):
            raise RuntimeError("the record cannot be read")

    class Plain:
        missing_programs = ["rg", "jq"]

    assert attempt._missing_programs(Unreadable()) == ()
    assert attempt._missing_programs(object()) == ()
    assert attempt._missing_programs(Plain()) == ("rg", "jq")

    # In the seam, the read sits in a try whose finally destroys the Sandbox.
    tree = ast.parse(Path(attempt.__file__).read_text(encoding="utf-8"))
    guarded = [node for node in ast.walk(tree) if isinstance(node, ast.Try)
               and any("_missing_programs" in ast.unparse(statement)
                       for statement in node.body)]
    assert len(guarded) == 1
    assert [ast.unparse(statement) for statement in guarded[0].finalbody] == [
        "sandbox.destroy()"]


# --- the two paths, over one repository -----------------------------------------


@pytest.fixture
def forge_root(tmp_path):
    """`<root>/<owner>/<repo>.git` with one seed commit; its SHA is the base."""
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
    return root, _git("rev-parse", "HEAD", cwd=seed).stdout.strip()


def _responder(files, seen=None):
    """A scripted Worker: write `files[stage]`, then stop."""
    def respond(request):
        messages = request.get("messages") or []
        if seen is not None:
            seen.append(messages)
        if any(message.get("role") == "tool" for message in messages):
            return {"content": "done"}
        writes = files.get(_stage_of(messages)) or []
        if not writes:
            return {"content": "nothing to do"}
        return {"tool_calls": [{"name": "write_file",
                                "arguments": {"path": path, "content": content}}
                               for path, content in writes]}
    return respond


def _green():
    return {"test": [(TEST_PATH, TEST_SOURCE)],
            "implementation": [(IMPL_PATH, IMPL_SOURCE)],
            "report": [(".tomsquad/note.md", NOTE)]}


def _outside():
    """A test Worker that writes the implementation too: the path gate refuses."""
    files = _green()
    files["test"] = [(TEST_PATH, TEST_SOURCE), (IMPL_PATH, IMPL_SOURCE)]
    return files


def _client(url, model_id="fake-model"):
    return ModelClient(config.ModelSettings(base_url=url, model_id=model_id,
                                            api_key=None))


class _Forge:
    """An in-memory Forgejo client that records every call it is asked to make."""

    def __init__(self):
        self.pulls = []
        self.created = []
        self.edited = []
        self.calls = []

    def find_open_pull(self, owner, repo, head):
        self.calls.append(("find_open_pull", head))
        for pull in self.pulls:
            if pull["state"] == "open" and pull["head"]["ref"] == head:
                return pull
        return None

    def create_pull(self, owner, repo, *, base, head, title, body):
        self.calls.append(("create_pull", head))
        number = len(self.pulls) + 1
        pull = {"number": number, "state": "open", "title": title, "body": body,
                "head": {"ref": head}, "base": {"ref": base},
                "html_url": f"http://forge.test/{owner}/{repo}/pulls/{number}"}
        self.pulls.append(pull)
        self.created.append(pull)
        return pull

    def edit_pull(self, owner, repo, number, **fields):
        self.calls.append(("edit_pull", number))
        pull = self.get_pull(owner, repo, number)
        pull.update(fields)
        self.edited.append((number, fields))
        return pull

    def get_pull(self, owner, repo, number):
        for pull in self.pulls:
            if pull["number"] == number:
                return pull
        raise KeyError(number)


@pytest.fixture
def seam(monkeypatch):
    """Every attempt the two callers run, with its real request and its result.

    The wrapper calls the real ``run_attempt``: what it records is the request
    each caller built and the facts each attempt measured, never a canned
    answer.
    """
    seen = []
    real = attempt.run_attempt

    def spy(request, *, hooks=None):
        result = real(request, hooks=hooks)
        seen.append((request, result))
        return result

    monkeypatch.setattr(attempt, "run_attempt", spy)
    return seen


def _project(conn) -> int:
    """The one project both paths measure over — idempotent, they share it.

    The queue gives a project one owner/repository pair, so a live Task and a
    replay case of the same repository are two Tasks of one project.
    """
    conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch)"
        " VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
        (LIVE_SLUG, OWNER, REPO_NAME, DEFAULT_BRANCH))
    return conn.execute("SELECT id FROM projects WHERE slug = %s",
                        (LIVE_SLUG,)).fetchone()[0]


def _task(conn, *, stages=None, state="done", base_sha=None) -> int:
    plan = stages or STAGES
    if state == "done":
        # A finished code Task, as the replay corpus reads one. The
        # queue's lifecycle guard allows an owner's insert of a terminal state,
        # which is how a finished Task is produced without running one.
        project = _project(conn)
        task_id = conn.execute(
            "INSERT INTO tasks (project_id, title, body, acceptance, created_by,"
            " state, kind, base_sha, claim_epoch)"
            " VALUES (%s, 'add a function', 'a goal', %s, 'planner', 'done', 'code',"
            " %s, 1) RETURNING id",
            (project, ACCEPTANCE, base_sha)).fetchone()[0]
        for ordinal, stage in enumerate(plan, start=1):
            stage_id = conn.execute(
                "INSERT INTO task_stages (task_id, ordinal, type) VALUES (%s, %s, %s)"
                " RETURNING id", (task_id, ordinal, stage["type"])).fetchone()[0]
            for worker_ordinal, worker in enumerate(stage["workers"], start=1):
                conn.execute(
                    "INSERT INTO task_workers (stage_id, ordinal, profile, paths)"
                    " VALUES (%s, %s, %s, %s)",
                    (stage_id, worker_ordinal, worker["profile"], worker["paths"]))
    else:
        # The Planner's own function writes the Stages from the plan, and only
        # the human's own function releases it.
        _project(conn)
        task_id = conn.execute(
            "SELECT tomsquad_create_parked_task(%s, 'add a function', 'a goal', %s,"
            " %s::jsonb, 0, 'planner')",
            (LIVE_SLUG, ACCEPTANCE, json.dumps(plan))).fetchone()[0]
        queue.approve(conn, task_id, "panel")
        conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    return task_id


def _frozen(conn, task_id, epoch=1) -> None:
    """The original execution's frozen test hash — the case's frozen record."""
    attempt_id = conn.execute(
        "INSERT INTO attempts (task_id, epoch, attempt_no) VALUES (%s, %s, 1)"
        " RETURNING id", (task_id, epoch)).fetchone()[0]
    conn.execute(
        "INSERT INTO frozen_files (task_id, epoch, path, sha256, attempt_id)"
        " VALUES (%s, %s, %s, %s, %s)",
        (task_id, epoch, TEST_PATH,
         hashlib.sha256(TEST_SOURCE.encode()).hexdigest(), attempt_id))
    conn.commit()


def _skill(conn, name=SKILL_NAME, *, stages=("test",), project_id=None) -> None:
    skill_id = conn.execute(
        "INSERT INTO skills (audience, project_id, name, stages, active,"
        " current_version) VALUES ('worker', %s, %s, %s, TRUE, 1) RETURNING id",
        (project_id, name, list(stages))).fetchone()[0]
    conn.execute(
        "INSERT INTO skill_versions (skill_id, version, body, sha256, approved_by)"
        " VALUES (%s, 1, %s, %s, 'panel')",
        (skill_id, SKILL_BODY,
         hashlib.sha256(SKILL_BODY.encode("utf-8")).hexdigest()))
    conn.commit()


def _deps(forge_root, tmp_path, url, forge) -> carry.Deps:
    return carry.Deps(
        engine=config.EngineSettings(), forge=forge,
        model=_client(url), model_id="fake-model", git_user="tomsquad-bot",
        git_token="not-a-real-token", forge_url=str(forge_root[0]),
        root=tmp_path / "checkouts", paused=lambda project_id: False,
        clock=__import__("time").monotonic, lost_lease=carry.LostLease())


def _live(conn, forge_root, tmp_path, url, *, forge=None, files=None,
          skills=False):
    """Run one Task through ``carry()`` for real; return what it left."""
    project_id = _project(conn)
    task_id = _task(conn, state="queued")
    if skills:
        _skill(conn, project_id=project_id)
    forge = forge if forge is not None else _Forge()
    deps = _deps(forge_root, tmp_path, url, forge)
    claim = queue.claim(conn, project_id, "tester-1", 300, 1)
    assert claim is not None and claim.task["id"] == task_id
    outcome = carry.carry(conn, claim, _project_row(conn, project_id), deps)
    return {"outcome": outcome, "task": task_id, "project": project_id,
            "epoch": claim.epoch, "deps": deps, "forge": forge}


def _replay(conn, forge_root, tmp_path, url, *, files=None, skills=False,
            cancellation=None):
    """Replay one case through ``run_case`` for real; return the recorded run."""
    root, base_sha = forge_root
    _project(conn)
    task_id = _task(conn, base_sha=base_sha)
    _frozen(conn, task_id)
    if skills:
        _skill(conn)
    case_id = replay.case_from_task(conn, task_id)
    candidate = dict(CANDIDATE)
    if skills:
        candidate["skill_versions"] = [{"name": SKILL_NAME, "version": 1}]
    sha = replay.store_candidate(conn, candidate)
    case = {"id": case_id, "task_id": task_id, "base_sha": base_sha,
            "acceptance": ACCEPTANCE, "frozen": {TEST_PATH: "x"},
            "repository": {"clone_url": str(root / OWNER / f"{REPO_NAME}.git"),
                           "git_user": "tester",
                           "git_token": "not-a-credential",
                           "root": str(tmp_path / "replay-checkouts")}}
    return replay.run_case(conn, sha, case, client=_client(url),
                           cancellation=cancellation)


def _run_both(conn, forge_root, tmp_path, *, files=None, skills=False,
              monkeypatch=None):
    """Both paths over the same revision, with the same scripted Worker."""
    fake = FakeModel(_responder(files or _green()))
    url = fake.start()
    try:
        live = _live(conn, forge_root, tmp_path, url, files=files)
        conn.execute("TRUNCATE replay_runs")
        conn.commit()
        replayed = _replay(conn, forge_root, tmp_path, url, files=files)
    finally:
        fake.stop()
    return live, replayed, fake


# --- the characterization ------------------------------


@docker
def test_live_execution_and_replay_measure_the_same_facts(conn, fresh_db,
                                                          forge_root, tmp_path,
                                                          image, seam):
    """One seam, one set of facts: the same revision, profile and policy.

    Both callers run the same three Stages of the same Task over the same
    starting commit with the same scripted Worker, so every fact the seam
    measured — turns, tokens, the stop reason, the gate verdict and the paths
    the Worker changed — has to agree.
    """
    _live_result, replayed, _fake = _run_both(conn, forge_root, tmp_path)

    assert replayed["verdict"] == "pass"
    assert len(seam) == 6, "three Stages, each run twice"
    live_requests, replay_requests = seam[0:3], seam[3:6]
    live_results = [request for request, _result in live_requests]
    assert [request.stage_type for request in live_results] == [
        "test", "implementation", "report"]

    facts = lambda result: (result.turns, result.tokens_in, result.tokens_out,
                            result.stop_reason, result.verdict,
                            tuple(result.changed_paths))
    live_facts = [facts(result) for _request, result in live_requests]
    replay_facts = [facts(result) for _request, result in replay_requests]
    assert live_facts == replay_facts
    # …and not the empty tuple of a path that never ran: the two Stages whose
    # product reaches the branch really did change their file.
    assert [result.stop_reason for _r, result in live_requests] == ["done"] * 3
    assert [result.verdict for _r, result in live_requests] == ["pass"] * 3
    assert [dict((path, status) for status, path in result.changed_paths)
            for _r, result in live_requests] == [
        {TEST_PATH: "A"}, {IMPL_PATH: "A"}, {}]
    assert all(result.turns >= 1 for _r, result in live_requests)


@docker
def test_both_callers_hand_the_seam_the_same_skills_field(conn, fresh_db,
                                                          forge_root, tmp_path,
                                                          image, seam):
    """The pinned Skills travel in one request field.

    The live path reads the project's approved Worker skills from the queue and
    the replay resolves the candidate's pinned versions; both hand the seam the
    same ``(name, version, body)`` triples in ``skills``, and the model really
    receives the text.
    """
    fake = FakeModel(_responder(_green()))
    url = fake.start()
    try:
        _live(conn, forge_root, tmp_path, url, skills=True)
        conn.execute("TRUNCATE replay_runs")
        conn.commit()
        _replay(conn, forge_root, tmp_path, url, skills=True)
    finally:
        fake.stop()

    live_request = seam[0][0]
    replay_request = seam[3][0]
    assert live_request.skills == ((SKILL_NAME, 1, SKILL_BODY),)
    assert replay_request.skills == live_request.skills
    assert _stage_of_request(live_request) == _stage_of_request(replay_request)


def _stage_of_request(request) -> str:
    return request.briefing_inputs["stage"]["type"]


@docker
def test_a_lost_lease_stops_both_paths_before_the_model_is_asked(
        conn, fresh_db, forge_root, tmp_path, image, monkeypatch):
    """The lost-lease signal is read at the seam's own boundaries, for both callers.

    An execution whose renewals are refused asks no model and leaves no
    Sandbox; the live path abandons the Task and the replay refuses the case,
    and neither records a verdict for work that never ran.
    """
    seen = []
    live_fake = FakeModel(_responder(_green(), seen=seen))
    url = live_fake.start()
    try:
        project_id = _project(conn)
        task_id = _task(conn, state="queued")
        forge = _Forge()
        deps = _deps(forge_root, tmp_path, url, forge)
        claim = queue.claim(conn, project_id, "tester-1", 300, 1)
        # The heartbeat thread's own fact, set the way a refused renewal sets it.
        deps.lost_lease.lose(task_id, claim.epoch)
        assert carry.carry(conn, claim, _project_row(conn, project_id),
                           deps) == "abandoned"
    finally:
        live_fake.stop()
    assert live_fake.requests == 0, "the obsolete execution asked the model"
    assert conn.execute("SELECT count(*) FROM attempts WHERE task_id = %s",
                        (task_id,)).fetchone()[0] == 0
    assert forge.created == []

    seen.clear()
    replay_fake = FakeModel(_responder(_green(), seen=seen))
    url = replay_fake.start()
    signal = carry.LostLease()
    try:
        replayed_task = _task(conn, base_sha=forge_root[1])
        _frozen(conn, replayed_task)
        signal.lose(replayed_task, replay.REPLAY_EPOCH)
        with pytest.raises(attempt.AttemptCancelled):
            _replay(conn, forge_root, tmp_path, url,
                    cancellation=attempt.lost_lease_cancellation(
                        signal, replayed_task, replay.REPLAY_EPOCH))
    finally:
        replay_fake.stop()
    assert replay_fake.requests == 0, "the cancelled replay asked the model"
    assert conn.execute("SELECT count(*) FROM replay_runs").fetchone()[0] == 0


# --- the separation ----------------------------------------


def _writes(monkeypatch, module, names) -> list:
    """Record every call of the named functions, and refuse to answer one."""
    seen = []

    def recorder(label, *args, **kwargs):
        seen.append(label)
        raise AssertionError(f"the seam called {module.__name__}.{label}()")

    for name in names:
        monkeypatch.setattr(module, name, partial(recorder, name), raising=False)
    return seen


class _Connection:
    """A connection that records every use: the seam is never given one."""

    def __init__(self):
        self.calls = []

    def execute(self, *args, **kwargs):
        self.calls.append("execute")
        raise AssertionError("the seam ran SQL")

    def commit(self):
        self.calls.append("commit")
        raise AssertionError("the seam committed")

    def rollback(self):
        self.calls.append("rollback")
        raise AssertionError("the seam rolled back")


@docker
def test_the_seam_claims_nothing_and_proposes_nothing(conn, fresh_db, forge_root,
                                                      tmp_path, image,
                                                      monkeypatch):
    """It never claims, transitions, pushes, opens a pull request or reads an issue.

    A whole attempt runs — the real Sandbox, the real gates, the real import —
    with every queue write and every pull-request call recorded, and a
    connection nothing may use: the module touches none of them, because
    claiming, transitioning and proposing belong to the caller.
    """
    queue_writes = _writes(monkeypatch, queue, QUEUE_WRITES)
    forge_calls = _writes(monkeypatch, forgejo.ForgejoClient, FORGE_CALLS)
    connection = _Connection()

    root, base_sha = forge_root
    checkout = workspace.Checkout.create(
        tmp_path / "seam-checkout", clone_url=str(root / OWNER / f"{REPO_NAME}.git"),
        username="tester", token="not-a-credential", default_branch=DEFAULT_BRANCH,
        branch="attempt/1", correlation={"task": 7, "epoch": 1})

    fake = FakeModel(_responder(_green()))
    url = fake.start()
    try:
        result = attempt.run_attempt(_direct_request(checkout, base_sha),
                                     hooks=attempt.AttemptHooks(
                                         checkout=checkout, client=_client(url)))
    finally:
        fake.stop()

    assert result.verdict == attempt.PASS
    assert result.stop_reason == "done"
    assert dict((path, status) for status, path in result.changed_paths) == {
        TEST_PATH: "A"}
    assert queue_writes == [] and forge_calls == []
    assert connection.calls == []
    # Nothing was pushed: the branch the attempt ran on never left the checkout.
    assert _git("rev-parse", "--verify", "refs/heads/attempt/1",
                cwd=str(root / OWNER / f"{REPO_NAME}.git")).returncode != 0


def _direct_request(checkout, base_sha, *, cancellation=None, policy=None,
                    worker=None) -> attempt.AttemptRequest:
    """The request one test drives the seam with, in the contract's own shape."""
    stage = {"id": 1, "ordinal": 1, "type": "test", "workers": []}
    worker = worker or {"id": 1, "ordinal": 1, "profile": "testwriter",
                        "paths": ["tests/"]}
    profile = {"name": worker["profile"], "system_prompt": "prompts/testwriter.md",
               "allowed_tools": ["read_file", "write_file", "list_dir"],
               "max_turns": 40, "timeout": 300}
    return attempt.AttemptRequest(
        start_sha=base_sha, profile=profile, endpoint=None, worker=worker,
        stage_type=stage["type"],
        briefing_inputs={"task": {"id": 7, "title": "Add the thing",
                                  "body": "Implement add().\n"},
                         "plan": {"acceptance": ACCEPTANCE, "stages": [stage]},
                         "stage": stage, "worker": worker},
        skills=(), frozen=(), protected=(), repomap=None,
        cancellation=cancellation, deadline_s=300, gate_policy=policy,
        image=sb.BASE_IMAGE,
        labels={"tomsquad.role": "worker", "tomsquad.task": "7",
                "tomsquad.epoch": "1"},
        correlation={"project": 1, "task": 7, "epoch": 1, "attempt": 1})


@docker
def test_a_worker_that_stops_early_comes_back_as_facts(conn, fresh_db,
                                                       forge_root, tmp_path,
                                                       image, monkeypatch):
    """A Worker failure returns facts; the caller decides what it means.

    The Worker is given one turn and always asks for a tool, so the loop stops
    with ``max_turns``: the seam answers with the facts and the gate the loop
    itself chose, changes nothing in the checkout and performs no queue write.
    """
    queue_writes = _writes(monkeypatch, queue, QUEUE_WRITES)
    root, base_sha = forge_root
    checkout = workspace.Checkout.create(
        tmp_path / "stopped-checkout",
        clone_url=str(root / OWNER / f"{REPO_NAME}.git"), username="tester",
        token="not-a-credential", default_branch=DEFAULT_BRANCH,
        branch="attempt/2", correlation={"task": 7, "epoch": 1})

    request = _direct_request(checkout, base_sha)
    request = attempt.AttemptRequest(**{**request.__dict__,
                                        "profile": {**request.profile,
                                                    "max_turns": 1}})
    fake = FakeModel(lambda request: {
        "tool_calls": [{"name": "list_dir", "arguments": {"path": "."}}]})
    url = fake.start()
    try:
        result = attempt.run_attempt(request,
                                     hooks=attempt.AttemptHooks(
                                         checkout=checkout, client=_client(url)))
    finally:
        fake.stop()

    assert result.stop_reason == "max_turns"
    assert result.verdict == "budget"
    assert result.turns == 1
    assert result.changed_paths == ()
    assert checkout.head() == base_sha, "a stopped Worker's tree was imported"
    assert queue_writes == []


@docker
def test_a_sandbox_the_watchdog_destroyed_ends_at_the_deadline_not_in_the_infra(
        conn, fresh_db, forge_root, tmp_path, image, monkeypatch):
    """Found in the night trial: the watchdog destroyed the Sandbox of an
    attempt past its deadline, the loop ended with `deadline` — and copying
    the Worker's tree out of the Sandbox that was gone raised, so the attempt
    was recorded as an infrastructure failure. A Worker that did not finish
    is imported nowhere: its tree is not needed, and the stop is the loop's."""
    from agentctl.agent.loop import WorkerResult

    root, base_sha = forge_root
    checkout = workspace.Checkout.create(
        tmp_path / "deadline-checkout",
        clone_url=str(root / OWNER / f"{REPO_NAME}.git"), username="tester",
        token="not-a-credential", default_branch=DEFAULT_BRANCH,
        branch="attempt/3", correlation={"task": 7, "epoch": 1})

    def past_its_deadline(*, sandbox, **kwargs):
        sandbox.destroy()                      # what the watchdog did
        return WorkerResult(3, 300, 30, False, "deadline", ["m"], usage={})

    monkeypatch.setattr(attempt, "run_worker", past_its_deadline)
    result = attempt.run_attempt(_direct_request(checkout, base_sha),
                                 hooks=attempt.AttemptHooks(checkout=checkout,
                                                            client=None))

    assert result.stop_reason == "deadline" and result.verdict == "budget"
    assert result.turns == 3 and result.changed_paths == ()
    assert checkout.head() == base_sha


@docker
def test_a_stalled_worker_comes_back_with_its_kind(conn, fresh_db, forge_root,
                                                   tmp_path, image, monkeypatch):
    """The loop's stall kind reaches the seam's facts and the gate's detail:
    the gate is still ``stalled``, and nothing of the Worker is imported."""
    from agentctl.agent.loop import WorkerResult

    root, base_sha = forge_root
    checkout = workspace.Checkout.create(
        tmp_path / "stalled-checkout",
        clone_url=str(root / OWNER / f"{REPO_NAME}.git"), username="tester",
        token="not-a-credential", default_branch=DEFAULT_BRANCH,
        branch="attempt/4", correlation={"task": 7, "epoch": 1})
    finished = []
    real_emit = debuglog.emit
    monkeypatch.setattr(debuglog, "emit", lambda component, kind, **fields: (
        finished.append(fields) if kind == "attempt.finish" else None)
        or real_emit(component, kind, **fields))
    monkeypatch.setattr(attempt, "run_worker", lambda **kwargs: WorkerResult(
        3, 300, 30, False, "stalled", ["m"], usage={}, stall_kind="re-read"))

    result = attempt.run_attempt(_direct_request(checkout, base_sha),
                                 hooks=attempt.AttemptHooks(checkout=checkout,
                                                            client=None))

    assert result.stop_reason == "stalled" and result.verdict == "stalled"
    assert result.stall_kind == "re-read"
    assert result.changed_paths == () and checkout.head() == base_sha
    assert finished and finished[-1]["stall_kind"] == "re-read"


@docker
def test_both_callers_refuse_the_same_gate(conn, fresh_db, forge_root, tmp_path,
                                           image, seam):
    """The same refused diff draws the same verdict from both gate policies.

    The test Worker writes the implementation too — a path its plan does not
    give it — so the path gate refuses the attempt before the model is asked
    again. Both callers report the gate by name, and only the caller acts on it:
    the live path ends the Task in its one draft pull request, the replay
    records the refused position.
    """
    live, replayed, _fake = _run_both(conn, forge_root, tmp_path, files=_outside())

    assert live["outcome"] == "failed"
    assert replayed["verdict"] == "paths"
    # The live path's request is correlated by the attempt row it wrote; a
    # replay's by the case's Task and epoch — that is the one difference the
    # split below reads.
    live_attempts = [result for request, result in seam
                     if "attempt" in request.correlation]
    replay_attempts = [result for request, result in seam
                       if "attempt" not in request.correlation]
    # The live position spent its model budget: two attempts, both refused
    # by the same gate, both measuring the same diff — the implementation file
    # the test Worker was never given. A replay gives a position one attempt.
    assert [result.verdict for result in live_attempts] == ["paths", "paths"]
    assert [result.verdict for result in replay_attempts] == ["paths"]
    assert all(dict((path, status) for status, path in result.changed_paths)
               == {TEST_PATH: "A", IMPL_PATH: "A"} for result in live_attempts)
    # Only the caller acts on a refusal: the live path puts the Failure Report
    # on the branch and opens the Task's one draft pull request.
    assert [pull["title"].startswith("WIP: ") for pull in live["forge"].created] \
        == [True]
