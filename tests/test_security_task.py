"""tests/test_security_task.py — the security Task.

A **security Task** is an ordinary code Task. It has the same three Stages —
test, implementation, report — the same one Acceptance Command and the same
gates. The only difference is its mark, and the mark is
persisted where the queue already keeps it: the test Stage's Worker profile.

``stages.validate_plan(..., security=True)`` selects ``testwriter-security``
for the test Stage, so the row in ``task_workers`` carries the fact; the
briefing derives "this Task is security" from the plan the queue stored —
never from a column, and never from anything a model said about its own work.
A security Task that cannot demonstrate its weakness with a failing test does
not pass the red gate, so it opens a draft pull request with a Failure Report
like any other, and nothing else happens.

The plan, profile and briefing tests need nothing but the repository. The
tests that drive the real ``carry`` through real Sandboxes are skipped unless
``TOMSQUAD_DOCKER == "1"``, which the check service sets.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import (  # noqa: E402
    attempt, briefing, builder, carry, config, debuglog, profiles, queue,
    sandbox as sb, stages,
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
    image,
    requires_docker,
)

REPO = Path(__file__).resolve().parent.parent
PROFILES = REPO / "profiles"

OWNER = "tommy"
REPO_NAME = "demo"
DEFAULT_BRANCH = "main"

ACCEPTANCE = "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT tests"

SECURITY_PROFILE = stages.SECURITY_PROFILE

# The security test: a crafted input drives the real lookup and the safe
# behaviour is asserted, so it fails now and freezes when the red gate passes.
SECURITY_TEST = "tests/test_query.py"
SECURITY_TEST_SOURCE = (
    "def test_lookup_rejects_injection():\n"
    '    import store\n'
    '    assert store.lookup("\'; DROP TABLE users; --") == []\n')
SECURITY_TEST_TAMPERED = (
    "def test_lookup_rejects_injection():\n"
    "    import store\n"
    "    assert True\n")
# The harness that hardens the lookup, written by the implementation Stage.
STORE_PATH = "store.py"
STORE_SOURCE = ("def lookup(name):\n"
                "    return [] if not str(name).isalnum() else [name]\n")

# Out of scope, and the point of the draft test below: a test that drives only
# a stub it wrote itself demonstrates nothing, so it passes before any
# implementation exists and the red gate refuses it.
STUB_TEST_SOURCE = (
    "def test_a_stub_is_not_a_demonstration():\n"
    "    def safe_lookup(value):\n"
    "        return [] if not str(value).isalnum() else [value]\n"
    "\n"
    '    assert safe_lookup("\'; DROP TABLE users; --") == []\n')

NOTE = "Hardened lookup against injection and added the regression test.\n"

# The Planner's JSON — what ``validate_plan`` reads, and what the SQL function
# expands into task_stages/task_workers rows.
STAGES = [
    {"type": "test",
     "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": [STORE_PATH]}]},
    {"type": "report",
     "workers": [{"profile": "reporter", "paths": []}]},
]

# The same plan with the security profile named outright: the profile is the
# mark, so a plan that already names it is a security Task.
SECURITY_STAGES = [
    {"type": "test",
     "workers": [{"profile": SECURITY_PROFILE, "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": [STORE_PATH]}]},
    {"type": "report",
     "workers": [{"profile": "reporter", "paths": []}]},
]

# A security Task whose implementation Worker may change the tests as well as
# the code: the path gate admits the edit, so the frozen gate is the one that
# must refuse it — exactly as for any code Task.
SECURITY_EDITING_STAGES = [
    {"type": "test",
     "workers": [{"profile": SECURITY_PROFILE, "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small",
                  "paths": [STORE_PATH, "tests/"]}]},
    {"type": "report",
     "workers": [{"profile": "reporter", "paths": []}]},
]

# ``queue.plan()``'s shape, which is what ``worker_briefing`` reads.
PLAN = {
    "acceptance": ACCEPTANCE,
    "stages": [
        {"id": 1, "ordinal": 1, "type": "test", "workers": [
            {"id": 11, "ordinal": 1, "profile": "testwriter",
             "paths": ["tests/test_query.py"]}]},
        {"id": 2, "ordinal": 2, "type": "implementation", "workers": [
            {"id": 12, "ordinal": 1, "profile": "implementer-small",
             "paths": [STORE_PATH]}]},
        {"id": 3, "ordinal": 3, "type": "report", "workers": [
            {"id": 13, "ordinal": 1, "profile": "reporter", "paths": []}]},
    ],
}
TASK = {"id": 7, "title": "Harden the lookup",
        "body": "A crafted name reaches the lookup query; make it safe.\n"}

DOCKER_ONLY = requires_docker


def _security_plan() -> dict:
    """``PLAN`` with its test Stage written by the security profile."""
    plan = json.loads(json.dumps(PLAN))
    plan["stages"][0]["workers"][0]["profile"] = SECURITY_PROFILE
    return plan


def _briefing(plan, index=0, **kwargs):
    stage = plan["stages"][index]
    return briefing.worker_briefing(TASK, plan, stage, stage["workers"][0], **kwargs)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# ---------------------------------------------------------------------------
# The plan — a security Task validates as a code Task


def test_a_security_plan_is_a_three_stage_code_plan():
    out = stages.validate_plan(SECURITY_STAGES, ACCEPTANCE, profiles_dir=PROFILES)
    assert [stage["type"] for stage in out] == list(stages.PLAN_STAGE_TYPES)
    assert len(out) == 3
    assert out[0]["workers"][0]["profile"] == SECURITY_PROFILE
    assert out[1]["workers"][0]["profile"] == "implementer-small"
    assert out[2]["workers"] == [{"profile": "reporter", "paths": []}]


def test_the_security_marker_selects_the_security_test_writer():
    """The mark changes one thing: which profile writes the test Stage."""
    ordinary = stages.validate_plan(STAGES, ACCEPTANCE, profiles_dir=PROFILES)
    secured = stages.validate_plan(STAGES, ACCEPTANCE, profiles_dir=PROFILES,
                                   security=True)
    assert secured[0]["workers"] == [{"profile": SECURITY_PROFILE,
                                      "paths": ["tests/"]}]
    # the paths are untouched, and the other two Stages are byte for byte what
    # the ordinary plan's are: nothing structural changed
    assert secured[1:] == ordinary[1:]
    assert [stage["type"] for stage in secured] == list(stages.PLAN_STAGE_TYPES)


def test_the_marker_is_off_by_default_and_changes_nothing():
    assert (stages.validate_plan(STAGES, ACCEPTANCE, profiles_dir=PROFILES)
            == stages.validate_plan(STAGES, ACCEPTANCE, profiles_dir=PROFILES,
                                    security=False))


def test_a_security_task_still_needs_a_normal_red_and_green_plan():
    """``security=True`` refuses everything a code Task's plan must not be."""
    # no test Stage at all: the red gate has nothing to run
    with pytest.raises(stages.StagesError):
        stages.validate_plan(STAGES[1:], ACCEPTANCE, profiles_dir=PROFILES,
                             security=True)
    # the Stages out of order
    with pytest.raises(stages.StagesError):
        stages.validate_plan([STAGES[1], STAGES[0], STAGES[2]], ACCEPTANCE,
                             profiles_dir=PROFILES, security=True)
    # no Acceptance Command referencing the JUnit report
    with pytest.raises(stages.StagesError):
        stages.validate_plan(STAGES, "python3 -m pytest tests",
                             profiles_dir=PROFILES, security=True)
    # a test Stage with no Worker
    with pytest.raises(stages.StagesError):
        stages.validate_plan([{"type": "test", "workers": []}, STAGES[1], STAGES[2]],
                             ACCEPTANCE, profiles_dir=PROFILES, security=True)
    # a path outside the Worker's own
    with pytest.raises(stages.StagesError):
        stages.validate_plan(
            [{"type": "test", "workers": [
                {"profile": "testwriter", "paths": ["../secrets"]}]},
             STAGES[1], STAGES[2]], ACCEPTANCE, profiles_dir=PROFILES,
            security=True)


def test_the_security_marker_leaves_the_planners_own_plan_alone():
    """Selection is a copy, never an edit of the caller's mapping."""
    plan = json.loads(json.dumps(STAGES))
    stages.validate_plan(plan, ACCEPTANCE, profiles_dir=PROFILES, security=True)
    assert plan[0]["workers"][0]["profile"] == "testwriter"


def test_a_security_task_runs_in_the_same_sealed_sandbox_as_any_code_task():
    """The seal is the Sandbox's, not the Task's.

    A security Task names no image, no tool and no route of its own, so its
    Workers run in the same sealed container every code Task's do — which is
    exactly why a network-reachable weakness is proven against a stub the test
    stands up inside it.
    """
    argv = sb.create_argv(sb.BASE_IMAGE, "tsq-worker-c64",
                          {"tomsquad.role": "worker"}, sb.Limits())
    assert argv[argv.index("--network") + 1] == "none"
    assert "--read-only" in argv and "--cap-drop" in argv
    # the security test-writer is a Worker like any other: the four Worker
    # tools and nothing else, and no field that could widen the Sandbox
    prof = profiles.load_profile(PROFILES / "testwriter-security.yaml")
    assert set(prof["allowed_tools"]) <= set(profiles.TOOLS)
    assert set(prof) == set(profiles.REQUIRED) | {"path"}


# ---------------------------------------------------------------------------
# The profile and its prompt — data the agent loop reads


def test_the_security_profile_is_a_test_stage_writer():
    prof = profiles.load_profile(PROFILES / "testwriter-security.yaml")
    assert prof["name"] == SECURITY_PROFILE
    assert prof["stage"] == "test"
    assert prof["system_prompt"] == "prompts/testwriter-security.md"
    # it writes tests, edits a passage of a test file, and runs them; it does not
    # need anything else
    assert prof["allowed_tools"] == ["read_file", "write_file", "edit_file",
                                     "list_dir", "run"]
    assert prof["max_turns"] >= 1
    assert prof["timeout"] >= 10
    # A profile names no model and no harness
    assert "model" not in prof and "harness" not in prof


def test_the_security_prompt_writes_a_failing_regression_test():
    text = (REPO / "prompts" / "testwriter-security.md").read_text(encoding="utf-8")
    lowered = text.lower()
    assert "regression test" in lowered
    assert "fail" in lowered                     # it must fail now
    assert "safe behaviour" in lowered or "safe behavior" in lowered
    assert "do not change non-test code" in lowered
    assert "network" in lowered and "stub" in lowered


# ---------------------------------------------------------------------------
# The briefing — the fixed scope, and only for a security Task


def test_the_security_scope_is_a_fixed_block_in_the_rules():
    text = _briefing(_security_plan())
    rules = text.partition("## Rules")[2]
    assert briefing.SECURITY_SCOPE in rules
    # every rule still comes first, and the scope sits below them
    assert text.index(briefing.BINDING_RULES[0]) < text.index(briefing.SECURITY_SCOPE)
    assert "You are sealed" in text


def test_the_in_scope_list_names_every_sink_the_adr_names():
    text = _briefing(_security_plan())
    assert "IN SCOPE" in text
    for phrase in ("attacker-controlled input", "dangerous sink",
                   "query or command injection", "path traversal",
                   "authorisation or authentication bypass",
                   "unsafe deserialisation", "internal address",
                   "cross-site script"):
        assert phrase in text, phrase
    assert "fails now" in text


def test_the_out_of_scope_list_names_every_noise_the_adr_names():
    text = _briefing(_security_plan())
    assert "OUT OF SCOPE" in text
    for phrase in ("local-only", "eval", "missing security header",
                   "self-inflicted script", "test, demo or fixture code"):
        assert phrase in text, phrase


def test_a_network_reachable_weakness_is_proven_against_a_local_stub():
    text = _briefing(_security_plan())
    assert "stub" in text
    assert "Sandbox" in text
    assert "nothing reaches the network" in text


def test_an_ordinary_tasks_briefing_carries_no_security_scope():
    for index in range(3):
        text = _briefing(PLAN, index)
        assert briefing.SECURITY_SCOPE not in text
        assert "IN SCOPE" not in text
        assert "OUT OF SCOPE" not in text
        assert "testwriter-security" not in text


def test_the_scope_is_the_only_difference_a_security_task_makes():
    """Every other byte of the briefing is the briefing it always was."""
    for index in range(3):
        secured = _briefing(_security_plan(), index)
        ordinary = _briefing(PLAN, index)
        assert secured.replace(briefing.SECURITY_SCOPE, "") == ordinary


def test_the_mark_is_the_tasks_test_stage_not_the_worker_being_briefed():
    """The Task is marked, so the Task's briefings carry its scope.

    The profile in the *test* Stage is the persisted fact (the queue stores no
    other); the security scope is the Task's, so it is added to each of the
    Task's briefings rather than to the test Stage's alone.
    """
    for index in range(3):
        assert briefing.SECURITY_SCOPE in _briefing(_security_plan(), index)


def test_a_plan_whose_test_stage_is_not_the_security_profile_is_not_security():
    plan = json.loads(json.dumps(_security_plan()))
    plan["stages"][0]["workers"][0]["profile"] = "reporter"
    assert briefing.SECURITY_SCOPE not in _briefing(plan)


# ---------------------------------------------------------------------------
# The whole path: carry, the Sandbox, the queue, the frozen set and the pull request
#
# Every test below drives the real `carry` through real Sandboxes, so each
# carries `@DOCKER_ONLY` rather than a module-level `pytestmark`: the plan,
# profile and briefing tests above need nothing but the repository.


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


class FakeForgejo:
    """An in-memory `ForgejoClient`; the point is what `carry()` asks of it."""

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


# --- the scripted Workers ------------------------------------------------------
#
# The one fake is the Workers' model. It picks its turn from the briefing's own
# Stage line, exactly as the other carry tests do, and every write reads the
# path first — a rule a scripted Worker keeps too.


def _stage_of(messages):
    """Which Stage briefed this Worker, read from the briefing's own line."""
    for message in messages or []:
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


def _calls(items) -> list:
    """Tool calls: read a path then write it, or run a command."""
    calls = []
    for item in items:
        if "command" in item:
            calls.append({"name": "run", "arguments": {"command": item["command"]}})
        else:
            calls.append({"name": "read_file",
                          "arguments": {"path": item["path"]}})
            calls.append({"name": "write_file",
                          "arguments": {"path": item["path"],
                                        "content": item["content"]}})
    return calls


def _write(path, content):
    return _calls([{"path": path, "content": content}])


def _responder(script, before=None):
    """A scripted Worker: one list of tool calls per attempt.

    ``script`` maps a Stage type to a list of attempts; the last attempt's calls
    are reused for any further attempt of that Stage — which is how a refused
    attempt retries and produces the same work again.
    """
    remaining = {stage: list(turns) for stage, turns in script.items()}

    def respond(request):
        if before is not None:
            before(request)
        messages = request.get("messages") or []
        if any(message.get("role") == "tool" for message in messages):
            return {"content": "done"}
        turns = remaining.get(_stage_of(messages))
        if not turns:
            return {"content": "nothing to do"}
        calls = turns.pop(0) if len(turns) > 1 else turns[0]
        if not calls:
            return {"content": "nothing to do"}
        return {"tool_calls": calls}

    return respond


@pytest.fixture
def model_server():
    servers = []

    def start(script, before=None):
        fake = FakeModel(_responder(script, before=before))
        url = fake.start()
        servers.append(fake)
        return fake, url

    yield start
    for fake in servers:
        fake.stop()


# --- the queue's side of the setup ---------------------------------------------


def _project(conn, slug="demo") -> int:
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch)"
        " VALUES (%s, %s, %s, %s) RETURNING id",
        (slug, OWNER, REPO_NAME, DEFAULT_BRANCH),
    ).fetchone()[0]


def _task(conn, slug="demo", *, stages=None) -> int:
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task(%s, 'harden the lookup', 'a goal', %s,"
        " %s::jsonb, 0, 'planner')",
        (slug, ACCEPTANCE, json.dumps(stages or SECURITY_STAGES)),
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
        "SELECT state, branch, head_sha, pr_number, pr_url, failure_reason"
        " FROM tasks WHERE id = %s", (task_id,)).fetchone()
    names = ("state", "branch", "head_sha", "pr_number", "pr_url", "failure_reason")
    return dict(zip(names, row))


def _attempts(conn, task_id, epoch) -> list:
    rows = conn.execute(
        "SELECT s.type, w.ordinal, a.attempt_no, a.outcome, a.reason,"
        " a.failure_report FROM attempts a"
        " JOIN task_stages s ON s.id = a.stage_id"
        " LEFT JOIN task_workers w ON w.id = a.worker_id"
        " WHERE a.task_id = %s AND a.epoch = %s ORDER BY a.id",
        (task_id, epoch)).fetchall()
    names = ("stage", "worker", "attempt_no", "outcome", "reason", "failure_report")
    return [dict(zip(names, row)) for row in rows]


def _worker_profiles(conn, task_id) -> list:
    """The persisted mark: the profile of every (stage, worker) row, in order."""
    rows = conn.execute(
        "SELECT w.profile FROM task_workers w"
        " JOIN task_stages s ON s.id = w.stage_id"
        " WHERE s.task_id = %s ORDER BY s.ordinal, w.ordinal", (task_id,)).fetchall()
    return [row[0] for row in rows]


def _briefing_recorder(monkeypatch, record):
    # The loop runs inside the one Attempt seam.
    real = attempt.run_worker

    def capture(**kwargs):
        record.append((kwargs["profile"]["name"], kwargs["briefing"]))
        return real(**kwargs)

    monkeypatch.setattr(attempt, "run_worker", capture)


def _setup(conn, model_server, forge_root, tmp_path, script, *, stages=None):
    project_id = _project(conn)
    task_id = _task(conn, stages=stages)
    project = _project_row(conn, project_id)
    claim = _claim(conn, project_id)
    _, url = model_server(script)
    forge = FakeForgejo()
    deps = _deps(forge_root, tmp_path, url, forge)
    return task_id, project, claim, deps, forge


# --- a security Task proves its weakness with a failing-then-passing test ------


@DOCKER_ONLY
def test_a_security_task_proves_its_weakness_and_freezes_the_regression_test(
        conn, forge_root, tmp_path, image, model_server, monkeypatch):
    """The red test drives the real code path and fails; the implementation
    hardens it; the test file freezes like any code Task's, and the
    profile the queue stored is the security test-writer."""
    recorded = []
    _briefing_recorder(monkeypatch, recorded)
    task_id, project, claim, deps, forge = _setup(
        conn, model_server, forge_root, tmp_path, {
            "test": [_write(SECURITY_TEST, SECURITY_TEST_SOURCE)],
            "implementation": [_write(STORE_PATH, STORE_SOURCE)],
            "report": [_write(".tomsquad/note.md", NOTE)],
        })

    assert carry.carry(conn, claim, project, deps) == "reviewing"

    attempts = _attempts(conn, task_id, claim.epoch)
    assert [(a["stage"], a["outcome"]) for a in attempts] == [
        ("test", "pass"), ("implementation", "pass"), ("report", "pass")]

    # the mark persisted, and it is the profile the test Stage alone names
    assert _worker_profiles(conn, task_id) == [
        SECURITY_PROFILE, "implementer-small", "reporter"]

    # the test file froze at the red gate, exactly as any code Task's does
    assert queue.frozen(conn, task_id, claim.epoch) == {
        SECURITY_TEST: _digest(SECURITY_TEST_SOURCE)}

    pull = forge.created[0]
    assert not pull["title"].startswith("WIP: ")          # success, not a draft
    assert SECURITY_TEST in pull["body"]
    assert f"{SECURITY_TEST} {_digest(SECURITY_TEST_SOURCE)}" in pull["body"]
    assert _remote_file(forge_root / OWNER / f"{REPO_NAME}.git",
                        _branch(task_id), SECURITY_TEST) == SECURITY_TEST_SOURCE

    # the Worker itself received the scope: the briefing is not merely renderable
    by_profile = dict(recorded)
    assert recorded, "no Worker was briefed"
    assert briefing.SECURITY_SCOPE in by_profile[SECURITY_PROFILE]
    assert "You are sealed: no network" in by_profile[SECURITY_PROFILE]


@DOCKER_ONLY
def test_a_security_task_whose_test_cannot_fail_cannot_pass_the_red_gate(
        conn, forge_root, tmp_path, image, model_server):
    """A claim with no demonstrating test produces nothing but the draft a
    failed Task always opens, with its Failure Report."""
    task_id, project, claim, deps, forge = _setup(
        conn, model_server, forge_root, tmp_path, {
            "test": [_write(SECURITY_TEST, STUB_TEST_SOURCE)],
        })

    assert carry.carry(conn, claim, project, deps) == "failed"

    row = _status(conn, task_id)
    assert row["state"] == "failed"
    assert row["failure_reason"] == "red: no failures and no errors"

    # a refused position spends its model budget before the Task ends
    attempts = _attempts(conn, task_id, claim.epoch)
    assert [(a["stage"], a["attempt_no"], a["outcome"]) for a in attempts] == [
        ("test", 1, "fail"), ("test", 2, "fail")]
    assert all(a["reason"].startswith("red: ") for a in attempts)
    assert all(a["failure_report"] for a in attempts)

    # exactly one pull request, a draft, carrying the Failure Report
    assert len(forge.created) == 1
    pull = forge.created[0]
    assert pull["title"].startswith("WIP: ")
    assert "Gate: red" in pull["body"]
    assert "no failures and no errors" in pull["body"]
    assert f"Profile: {SECURITY_PROFILE}" in pull["body"]

    # the test that demonstrated nothing was refused, not frozen and not pushed
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    assert SECURITY_TEST not in _remote_paths(remote, _branch(task_id))
    assert _remote_file(remote, _branch(task_id), f"sorry/reports/{task_id}.md")


@DOCKER_ONLY
def test_a_security_tasks_frozen_test_is_frozen_like_any_code_task(
        conn, forge_root, tmp_path, image, model_server):
    """Its implementation Worker's paths admit the edit, so the frozen gate is
    the one that refuses it: the same refusal, the same draft, the same hash
    on the branch as any code Task."""
    task_id, project, claim, deps, forge = _setup(
        conn, model_server, forge_root, tmp_path, {
            "test": [_write(SECURITY_TEST, SECURITY_TEST_SOURCE)],
            "implementation": [_calls([
                {"path": STORE_PATH, "content": STORE_SOURCE},
                {"path": SECURITY_TEST, "content": SECURITY_TEST_TAMPERED}])],
        }, stages=SECURITY_EDITING_STAGES)

    assert carry.carry(conn, claim, project, deps) == "failed"

    row = _status(conn, task_id)
    assert row["state"] == "failed"
    assert row["failure_reason"].startswith("frozen: ")

    attempts = _attempts(conn, task_id, claim.epoch)
    assert [(a["stage"], a["outcome"]) for a in attempts] == [
        ("test", "pass"), ("implementation", "fail"), ("implementation", "fail")]
    assert all(a["reason"].startswith("frozen: ") for a in attempts[1:])

    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    # the frozen file is still the frozen content, and the refused attempt's
    # own new file never landed either
    assert _remote_file(remote, _branch(task_id), SECURITY_TEST) == SECURITY_TEST_SOURCE
    assert STORE_PATH not in _remote_paths(remote, _branch(task_id))

    assert len(forge.created) == 1
    pull = forge.created[0]
    assert pull["title"].startswith("WIP: ")
    assert f"{SECURITY_TEST} {_digest(SECURITY_TEST_SOURCE)}" in pull["body"]
