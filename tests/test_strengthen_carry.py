"""tests/test_strengthen_carry.py — the Mutation Worker in a real Task Execution.

``carry()`` as in ``tests/test_crosscheck.py``: real Sandboxes, a real
repository, a scripted model. The implementation here has a bound no test
probes and a branch no test takes, so the mutation measurement leaves three
survivors, and what is asserted is what happens to them: one attempt on the
test writer's profile, tests appended to the Task's own test file, the gate
that reads them with no model, and what the pull request, the queue, the
Evidence Package, ``verify`` and the merge queue then hold.

The tests that need no Sandbox stand first; the others are skipped unless
``TOMSQUAD_DOCKER == "1"``, which the check service sets.
"""

from __future__ import annotations

import collections
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import (briefing, carry, evidence, merge, projects, queue,  # noqa: E402
                      settings, verify)
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import (  # noqa: E402,F401
    _claim,
    _git,
    _project_row,
    _release_debug_sink,
    events,
    image,
    requires_docker,
)
from test_carry import (  # noqa: E402,F401
    FakeForgejo,
    OWNER,
    REPO_NAME,
    _deps,
    _project,
    forge_root,
)

ACCEPTANCE = "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT tests"
TEST_PATH, IMPL_PATH = "tests/test_add.py", "add.py"

STAGES = [
    {"type": "test", "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": [IMPL_PATH]}]},
    {"type": "report", "workers": [{"profile": "reporter", "paths": []}]}]

BODY = ("## Goal\n\n`add(a, b)` adds two numbers; above one hundred it answers"
        " nothing.\n\n## Acceptance criteria\n\n"
        "- K1: add(a, b) returns the sum of two integers.\n")

TESTS = ("from add import add\n\n\n"
         "def test_k1_adds():\n"
         "    assert add(1, 2) == 3\n")
# Line 2 holds a bound no test probes, line 3 a branch no test takes: the
# measurement runs six mutants and three of them survive.
WEAK = ("def add(a, b):\n"
        "    if a > 100:\n"
        "        return 0\n"
        "    return a + b\n")
SURVIVORS = [(2, "100 → 101"), (3, "return … → return None"), (3, "0 → 1")]
# Kills `0 → 1` and leaves the other two: `not 0` and `not None` both hold.
FOUND = ("\n\ndef test_above_one_hundred_is_nothing():\n"
         "    assert not add(500, 1)\n")
NEW = "tests.test_add::test_above_one_hundred_is_nothing"
# Passes on the implementation and against every survivor: it notices none.
NOTICES_NOTHING = ("\n\ndef test_adds_again():\n"
                   "    assert add(2, 2) == 4\n")
# Asks for what the implementation does not do.
WRONG = ("\n\ndef test_above_one_hundred_adds():\n"
         "    assert add(500, 1) == 501\n")
# Passes once, and crashes in any later run that shares its Sandbox.
LEAVES_STATE = ("\n\ndef test_leaves_a_directory_behind():\n"
                "    import os\n"
                "    os.mkdir('left_behind')\n"
                "    assert add(1, 1) == 2\n")
# Nothing no test would notice is left in it.
STRONG = "def add(a, b):\n    return a + b\n"
NOTE = "Added add() and its tests.\n"


# ---------------------------------------------------------------------------
# When it acts — no Docker


MEASURED = {"generated": 6, "run": 6, "killed": 3, "timed_out": 0, "survived": 3,
            "score": 50.0, "stopped": "", "survivors": [
                {"file": IMPL_PATH, "line": 2, "mutation": "100 → 101",
                 "original": "if a > 100:", "changed": "if a > 101:"}]}
PLAN = {"acceptance": ACCEPTANCE, "stages": [
    {"id": 1, "ordinal": 1, "type": "test",
     "workers": [{"id": 1, "ordinal": 1, "profile": "testwriter", "paths": ["tests/"]}]},
    {"id": 2, "ordinal": 2, "type": "implementation",
     "workers": [{"id": 2, "ordinal": 1, "profile": "implementer-small",
                  "paths": [IMPL_PATH]}]},
    {"id": 3, "ordinal": 3, "type": "report",
     "workers": [{"id": 4, "ordinal": 1, "profile": "reporter", "paths": []}]}]}


def _facts(*, plan=PLAN, measured=MEASURED, task_type=None, **overrides):
    task = {"id": 7, "title": "t", "body": BODY,
            **({"task_type": task_type} if task_type else {})}
    facts = carry._Facts(task=task, project=None,
                         plan=plan, correlation={"task": 7, "epoch": 1},
                         connection=None, database="db", base="base")
    facts.settings = settings.resolve(overrides)
    if measured is not None:
        facts.matrix["mutation"] = measured
    facts.runs = [SimpleNamespace(stage={"type": "test"}),
                  SimpleNamespace(stage={"type": "implementation"})]
    return facts


def test_it_acts_when_the_built_in_mutator_left_survivors():
    assert carry._strengthen_skip(_facts()) == ""


@pytest.mark.parametrize("how,word", [
    ({"overrides": {"proof.mutation.strengthen": False}}, "proof.mutation.strengthen is off"),
    ({"measured": None}, "no mutation measurement was made"),
    ({"overrides": {"proof.mutation.mode": "off"}, "measured": None},
     "no mutation measurement was made"),
    ({"overrides": {"proof.mutation.command": "stryker run"}},
     "the project's own mutation command measured"),
    ({"measured": {**MEASURED, "survivors": [], "survived": 0}}, "no mutant survived"),
    # A measurement that ran out of its budget before it listed a survivor.
    ({"measured": {**MEASURED, "survivors": [], "run": 0, "killed": 0, "score": None,
                   "stopped": "the 30s budget ran out after 0 of 6 mutants"}},
     "no mutant survived"),
    # A refactor: no test Stage, and a measurement over whole files.
    ({"plan": {**PLAN, "stages": PLAN["stages"][1:]},
      "measured": {**MEASURED, "scope": "files"}}, "a refactor's measurement"),
    ({"plan": {**PLAN, "stages": PLAN["stages"][1:]}}, "no test Stage"),
    # A protected Task, also one whose plan has a test Stage: what it may
    # change is what its approval names.
    ({"task_type": "protected"}, "a protected Task changes what its approval allows"),
    # A foreign tool's survivors name no text to run them again by.
    ({"measured": {**MEASURED, "survivors": [
        {"file": "a.js", "line": 7, "mutation": "=== → !=="}]}}, "carry no text"),
])
def test_it_does_not_act_otherwise(how, word):
    facts = _facts(plan=how.get("plan", PLAN), measured=how.get("measured", MEASURED),
                   task_type=how.get("task_type"), **how.get("overrides", {}))

    assert word in carry._strengthen_skip(facts)


def test_it_runs_once():
    facts = _facts()
    facts.matrix["strengthen"] = {"added": [], "problem": "budget: max_turns"}

    assert carry._strengthen_skip(facts) == "it ran once already"


def test_the_order_of_the_workers_after_the_implementation_is_written_down_once():
    """The packages that add a Worker after this one add it to this tuple: the
    Model Worker stands after the Mutation Worker, and the docs Worker after it."""
    assert carry.AFTER_IMPLEMENTATION == (carry._strengthen, carry._model_worker,
                                          carry._docs_worker)
    source = (Path(carry.__file__)).read_text(encoding="utf-8")
    assert source.count("_after_implementation(conn, claim, project, deps, checkout,"
                        " facts)") == 1
    assert source.count("AFTER_IMPLEMENTATION = ") == 1


# ---------------------------------------------------------------------------
# The pull request's lines


def _found(**fields):
    return {"attempt": 9, "problem": "", "added": [NEW], "files": [TEST_PATH],
            "before": {"run": 6, "killed": 3, "survived": 3, "score": 50.0},
            "after": {"run": 6, "killed": 4, "survived": 2, "score": 66.7},
            "killed": [{"file": IMPL_PATH, "line": 3, "mutation": "0 → 1",
                        "tests": [NEW]}],
            "left": [{"file": IMPL_PATH, "line": 2, "mutation": "100 → 101"},
                     {"file": IMPL_PATH, "line": 3,
                      "mutation": "return … → return None"}],
            "stopped": "", **fields}


def test_the_pull_request_shows_the_score_before_and_after_the_killed_and_the_left():
    lines = carry._strengthen_lines(_found())

    assert lines == [
        "- tests against the surviving mutants, by a Worker that did not write the"
        f" implementation: 1 appended to {TEST_PATH}. The mutation score was 50 %"
        " before (3 of 6 mutants killed) and is 66.7 % after (4 of 6).",
        f"  - now killed: `{IMPL_PATH}:3` 0 → 1 — by `{NEW}`",
        f"  - left: `{IMPL_PATH}:2` 100 → 101",
        f"  - left: `{IMPL_PATH}:3` return … → return None"]


def test_a_worker_that_did_not_finish_is_said_in_one_line():
    lines = carry._strengthen_lines(_found(
        added=[], problem=f"mutants: {NEW} passes against each of the 3 surviving"
                          f" mutants: it notices none of them"))

    assert len(lines) == 1
    assert "none appended — mutants: " in lines[0]
    assert lines[0].endswith("The Task's tests are the ones its test Stage froze.")
    assert carry._strengthen_lines(_found(added=[])) == [
        "- tests against the surviving mutants, by a Worker that did not write the"
        " implementation: none appended — the Worker left every survivor."]
    assert carry._strengthen_lines(None) == []


def test_the_lines_stand_where_the_mutation_score_is_shown():
    facts = _facts()
    assert "tests against the surviving mutants" not in carry._proofs_section(facts)
    facts.matrix["strengthen"] = _found()

    section = carry._proofs_section(facts)

    score = section.index("- mutation of the changed lines: 50 %")
    survived = section.index(f"  - survived: `{IMPL_PATH}:2` 100 → 101")
    after = section.index("- tests against the surviving mutants")
    assert score < survived < after


# ---------------------------------------------------------------------------
# A real Task Execution — Docker


def _stage(messages):
    """Which Worker this request briefs, read from the briefing's own line."""
    for message in messages:
        text = message.get("content") or "" if message.get("role") == "user" else ""
        if "Your tests must fail now" in text:
            return "test"
        if "Make the tests pass without changing them" in text:
            return "implementation"
        if briefing.STAGE_LINES["strengthen"] in text:
            return "strengthen"
        if ".tomsquad/facts.md" in text:
            return "report"
    return None


def _worker(script):
    """A scripted Worker. ``script[stage]`` is a list of rounds; each round is
    a list of ``("read", path)`` and ``("write", path, content)`` calls. The
    string ``"forever"`` in place of the rounds reads the same file without
    end. Every request to the Mutation Worker is kept."""
    asked = collections.Counter()
    seen = []

    def respond(request):
        messages = request.get("messages") or []
        stage = _stage(messages)
        done = sum(1 for message in messages
                   if message.get("role") == "assistant" and message.get("tool_calls"))
        if done == 0:
            asked[stage] += 1
        if stage == "strengthen":
            seen.append(request)
        rounds = script.get(stage) or []
        if rounds == "forever":
            return {"tool_calls": [{"name": "list_dir", "arguments": {"path": f"d{done}"}}]}
        if done >= len(rounds):
            return {"content": "done"}
        return {"tool_calls": [
            {"name": "read_file", "arguments": {"path": call[1]}} if call[0] == "read"
            else {"name": "write_file", "arguments": {"path": call[1], "content": call[2]}}
            for call in rounds[done]]}

    respond.asked, respond.seen = asked, seen
    return respond


def _script(*, appended=FOUND, implementation=WEAK, tests=None):
    whole = TESTS + appended if tests is None and appended is not None else tests
    return {
        "test": [[("write", TEST_PATH, TESTS)]],
        "implementation": [[("write", IMPL_PATH, implementation)]],
        "strengthen": ([] if whole is None else
                       [[("read", TEST_PATH)], [("write", TEST_PATH, whole)]]),
        "report": [[("write", ".tomsquad/note.md", NOTE)]]}


def _task(conn, stages=STAGES) -> int:
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task('demo', 'add a function', %s, %s,"
        " %s::jsonb, 0, 'planner')",
        (BODY, ACCEPTANCE, json.dumps(stages))).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    return task_id


#: What the tests that are not about the defaults switch off, to be quicker:
#: the green run's repetitions, the whole suite and the coverage measurement.
QUICK = {"gates.green.repeat": 1, "gates.regression.mode": "off",
         "proof.coverage.mode": "off"}


def _attempts(conn, task_id, epoch) -> list:
    """Every attempt of the execution, the ones outside the plan included."""
    rows = conn.execute(
        "SELECT s.type, a.attempt_no, a.outcome, a.reason, a.evidence, a.tokens_in,"
        " a.prompt_sha256, a.stage_id, a.worker_id, a.tests_total"
        " FROM attempts a LEFT JOIN task_stages s ON s.id = a.stage_id"
        " WHERE a.task_id = %s AND a.epoch = %s ORDER BY a.id", (task_id, epoch)).fetchall()
    conn.commit()
    names = ("stage", "attempt_no", "outcome", "reason", "evidence", "tokens_in",
             "prompt", "stage_id", "worker_id", "tests_total")
    return [dict(zip(names, row)) for row in rows]


def _run(conn, forge_root, tmp_path, script, monkeypatch=None, *, stages=STAGES,
         **overrides):
    project_id = _project(conn)
    task_id = _task(conn, stages)
    project = _project_row(conn, project_id)
    if monkeypatch is not None:
        resolved = settings.resolve(overrides)
        monkeypatch.setattr(projects, "settings_for",
                            lambda slug, directory=None, *, deployment=None:
                            (resolved, {"found": True, "refused": ""}))
    respond = _worker(script)
    fake = FakeModel(respond)
    url = fake.start()
    forge = FakeForgejo()
    try:
        claim = _claim(conn, project_id)
        outcome = carry.carry(conn, claim, project, _deps(forge_root, tmp_path, url, forge))
    finally:
        fake.stop()
    return SimpleNamespace(
        outcome=outcome, task=task_id, epoch=claim.epoch, forge=forge,
        asked=respond.asked, seen=respond.seen, project=project_id,
        package=evidence.package_dir(project_id, task_id, claim.epoch),
        attempts=_attempts(conn, task_id, claim.epoch),
        remote=forge_root / OWNER / f"{REPO_NAME}.git")


def _commits(world) -> list:
    return _git("log", "--format=%s", f"main..task/{world.task}", cwd=world.remote
                ).stdout.strip().splitlines()[::-1]


def _file(world, path, ref=None) -> str:
    return _git("show", f"{ref or 'task/' + str(world.task)}:{path}",
                cwd=world.remote).stdout


def _mine(world) -> list:
    """The Mutation Worker's attempts: the ones that name no Stage."""
    return [row for row in world.attempts if row["stage"] is None]


@requires_docker
def test_survivors_lead_to_one_attempt_that_appends_tests_and_both_scores_are_shown(
        conn, forge_root, tmp_path, image, events):
    """Under the defaults: nothing is switched on for it."""
    world = _run(conn, forge_root, tmp_path, _script())

    assert world.outcome == "reviewing", world.attempts[-1]
    # test, implementation, the Mutation Worker — outside the plan, so its
    # attempt names no Stage — and the Reporter. The implementation Stage does
    # not run again.
    assert [(row["stage"], row["attempt_no"], row["outcome"]) for row in world.attempts] \
        == [("test", 1, "pass"), ("implementation", 1, "pass"), (None, 1, "pass"),
            ("report", 1, "pass")]
    assert world.asked["strengthen"] == 1 and world.asked["implementation"] == 1
    assert _commits(world) == [f"Task {world.task}: test 1 tests",
                               f"Task {world.task}: implementation 1",
                               f"Task {world.task}: tests against surviving mutants"]
    assert _file(world, TEST_PATH) == TESTS + FOUND
    assert _file(world, IMPL_PATH) == WEAK

    manifest = evidence.read_manifest(world.package)
    measured = manifest["tests"]["mutation"]
    assert [(found["line"], found["mutation"]) for found in measured["survivors"]] \
        == SURVIVORS
    assert measured["survivors"][0]["original"] == "if a > 100:"
    assert measured["survivors"][0]["changed"] == "if a > 101:"
    found = manifest["tests"]["strengthen"]
    assert found["problem"] == "" and found["added"] == [NEW]
    assert found["files"] == [TEST_PATH]
    assert found["before"] == {"run": 6, "killed": 3, "survived": 3, "score": 50.0}
    assert found["after"] == {"run": 6, "killed": 4, "survived": 2, "score": 66.7}
    assert [(entry["line"], entry["mutation"], entry["tests"])
            for entry in found["killed"]] == [(3, "0 → 1", [NEW])]
    assert [(entry["line"], entry["mutation"]) for entry in found["left"]] == SURVIVORS[:2]
    # The commit the tests were appended in is not the implementation's.
    commits = manifest["commits"]
    assert commits["strengthen"] == found["commit"] == commits["head"]
    assert found["against"] == commits["implementation"] != commits["strengthen"]
    # In the matrix the appended test is new, red against a mutant and green.
    rows = {row["test"]: row for row in manifest["tests"]["matrix"]["rows"]}
    assert rows[NEW] == {"test": NEW, "kind": "new", "base": None, "red": "assertion",
                         "stubbed": None, "green": "passed"}
    assert rows["tests.test_add::test_k1_adds"]["green"] == "passed"
    position = manifest["positions"][-1]
    assert (position["stage"], position["profile"], position["paths"]) == (
        "strengthen", "testwriter", ["tests/"])
    assert position["changes"] == [["M", TEST_PATH]]

    body = world.forge.created[0]["body"]
    assert "- mutation of the changed lines: 50 % (3 of 6 mutants killed)" in body
    assert f"  - survived: `{IMPL_PATH}:2` 100 → 101" in body
    assert (f"1 appended to {TEST_PATH}. The mutation score was 50 % before (3 of 6"
            f" mutants killed) and is 66.7 % after (4 of 6).") in body
    assert f"  - now killed: `{IMPL_PATH}:3` 0 → 1 — by `{NEW}`" in body
    assert f"  - left: `{IMPL_PATH}:2` 100 → 101" in body

    # The same numbers on the attempt, which costs like any attempt.
    (mine,) = _mine(world)
    assert mine["evidence"]["strengthen"] == {
        "before": found["before"], "after": found["after"], "added": [NEW],
        "files": [TEST_PATH], "killed": 1, "left": 2}
    assert mine["tokens_in"] > 0 and mine["worker_id"] is None
    finished = [fields for _component, kind, fields in events
                if kind == "strengthen.finished"]
    assert [(said["added"], said["killed"], said["left"], said["before"], said["after"])
            for said in finished] == [(1, 1, 2, 50.0, 66.7)]
    passed = [fields["gate"] for _component, kind, fields in events
              if kind == "scheduler.gate" and fields.get("attempt") == found["attempt"]
              and fields["passed"]]
    assert passed == ["paths", "append", "frozen", "parse", "strengthen", "green", "flaky",
                      "mutants", "matrix", "frozen"]


class _Forge:
    """What the merge guard reads of a forge, answered from the bare remote."""

    def __init__(self, world, head):
        self.world, self.head = world, head

    def get_pull(self, owner, repo, number):
        return {**self.world.forge.get_pull(owner, repo, number),
                "head": {"sha": self.head}}

    def pull_files(self, owner, repo, number):
        return [{"filename": TEST_PATH}, {"filename": IMPL_PATH}]

    def file_at(self, owner, repo, path, ref):
        shown = _git("show", f"{ref}:{path}", cwd=self.world.remote)
        return shown.stdout.encode("utf-8") if shown.returncode == 0 else None


@requires_docker
def test_the_frozen_record_holds_the_extended_file_and_the_merge_guard_accepts_it(
        conn, forge_root, tmp_path, image, monkeypatch):
    world = _run(conn, forge_root, tmp_path, _script(), monkeypatch, **QUICK)
    assert world.outcome == "reviewing", world.attempts[-1]

    records = conn.execute(
        "SELECT sha256 FROM frozen_files WHERE task_id = %s AND path = %s"
        " ORDER BY attempt_id", (world.task, TEST_PATH)).fetchall()
    conn.commit()
    # Two records: the test gate's, and the file as the Mutation Worker left it.
    assert [row[0] for row in records] == [
        hashlib.sha256(TESTS.encode("utf-8")).hexdigest(),
        hashlib.sha256((TESTS + FOUND).encode("utf-8")).hexdigest()]
    # Every reader takes the newer one, the file as it stands at the head.
    assert queue.frozen(conn, world.task, world.epoch) == {TEST_PATH: records[1][0]}
    manifest = evidence.read_manifest(world.package)
    assert manifest["gates"]["config"]["frozen"] == {TEST_PATH: records[1][0]}
    assert manifest["tests"]["strengthen"]["frozen_before"] == {TEST_PATH: records[0][0]}

    project = {"slug": "demo", "owner": OWNER, "repo": REPO_NAME}
    number = world.forge.created[0]["number"]
    head = manifest["commits"]["head"]
    assert merge.guard(conn, _Forge(world, head), project, number)["number"] == number
    # The guard reads the extended record: the file as the test Stage froze it
    # is no longer the frozen one.
    with pytest.raises(merge.MergeRefused) as refused:
        merge.guard(conn, _Forge(world, manifest["commits"]["implementation"]),
                    project, number)
    assert f"changes the frozen test file {TEST_PATH}" in str(refused.value)


@requires_docker
def test_it_is_an_attempt_of_its_own_on_the_test_writer_s_profile(
        conn, forge_root, tmp_path, image, monkeypatch):
    """Never the Worker that wrote the implementation: its conversation begins
    with its own briefing and holds nothing of the implementation Worker's, on
    the profile the Task's first test writer ran on."""
    world = _run(conn, forge_root, tmp_path, _script(), monkeypatch, **QUICK)
    assert world.outcome == "reviewing", world.attempts[-1]

    first = world.seen[0]["messages"]
    assert [message["role"] for message in first] == ["system", "user"]
    assert "# Test writer" in first[0]["content"]
    said = first[1]["content"]
    assert briefing.STAGE_LINES["strengthen"] in said
    assert "Stage 3 of 3: strengthen" in said
    # The three survivors, each with its file, its line and both texts.
    section = said.partition(briefing.SURVIVORS_HEADING)[2]
    for line, mutation in SURVIVORS:
        assert f"### `{IMPL_PATH}`, line {line} ({mutation})" in section
    assert "```\nif a > 100:\n```" in section and "```\nif a > 101:\n```" in section
    # It may change the test files and reads the implementation it may not change.
    may_not = said.partition("## You may not change")[2].partition("## Acceptance")[0]
    assert f"- {IMPL_PATH}" in may_not and f"- {TEST_PATH}" not in may_not
    for request in world.seen:
        for message in request["messages"]:
            assert "Make the tests pass without changing them" not in (
                message.get("content") or "")
    # The row pins the test writer's instructions, not the implementer's.
    test, implementation, mine = world.attempts[0], world.attempts[1], _mine(world)[0]
    assert mine["prompt"] == test["prompt"] != implementation["prompt"]


@requires_docker
def test_on_the_implementation_s_own_profile_it_is_still_a_worker_of_its_own(
        conn, forge_root, tmp_path, image, monkeypatch):
    """A project whose test writer and implementer are the same profile: the
    Mutation Worker then runs on the implementation's model, and is still not
    the Worker that wrote the implementation — an attempt of its own, with a
    Sandbox of its own, whose conversation begins with its own briefing and
    holds no message of the implementation attempt's."""
    same = [{**STAGES[0], "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
            {**STAGES[1], "workers": [{"profile": "testwriter", "paths": [IMPL_PATH]}]},
            STAGES[2]]
    world = _run(conn, forge_root, tmp_path, _script(), monkeypatch, stages=same, **QUICK)
    assert world.outcome == "reviewing", world.attempts[-1]

    test, implementation, mine = world.attempts[0], world.attempts[1], _mine(world)[0]
    assert test["prompt"] == implementation["prompt"] == mine["prompt"]
    assert (mine["stage_id"], mine["worker_id"]) == (None, None)
    assert mine["outcome"] == "pass" and world.asked["strengthen"] == 1
    first = world.seen[0]["messages"]
    assert [message["role"] for message in first] == ["system", "user"]
    for request in world.seen:
        for message in request["messages"]:
            said = message.get("content") or ""
            assert "Make the tests pass without changing them" not in said
            # What the implementation attempt wrote reached it only as the
            # file in its tree, never as a message of that conversation.
            assert json.dumps(WEAK)[1:-1] not in json.dumps(message)
    assert _file(world, TEST_PATH) == TESTS + FOUND


REFUSED = [
    (WRONG, None, "strengthen: ", "fails on the implementation as it is"),
    (NOTICES_NOTHING, None, "mutants: ",
     "passes against each of the 3 surviving mutants: it notices none of them"),
    (None, TESTS.replace("== 3", "== 3  # same") + FOUND, "append: ",
     "was changed above its end — the Mutation Worker appends"),
    (None, TESTS + FOUND + "\n\ndef test_k1_adds():\n    assert True\n", "append: ",
     "defines test_k1_adds again"),
    # Passes in a fresh Sandbox and crashes wherever an earlier run left its
    # directory behind: each run against a mutant starts as fresh as the green
    # run, so it notices none of them.
    (LEAVES_STATE, None, "mutants: ",
     "passes against each of the 3 surviving mutants: it notices none of them"),
]


@requires_docker
@pytest.mark.parametrize("appended,whole,gate,word", REFUSED,
                         ids=["fails-on-the-implementation", "kills-no-mutant",
                              "rewrites-a-test", "defines-a-test-again",
                              "leaves-state-behind"])
def test_a_refused_attempt_appends_nothing_and_leaves_the_task_green_and_unchanged(
        conn, forge_root, tmp_path, image, monkeypatch, events, appended, whole, gate,
        word):
    world = _run(conn, forge_root, tmp_path, _script(appended=appended, tests=whole),
                 monkeypatch, **QUICK)

    assert world.outcome == "reviewing", world.attempts[-1]
    # One attempt, refused, and no second one: the model budget is two.
    (mine,) = _mine(world)
    assert mine["outcome"] == "fail" and mine["reason"].startswith(gate), mine["reason"]
    assert word in mine["reason"]
    assert world.asked["strengthen"] == 1
    assert mine["evidence"]["strengthen"] == {
        "before": {"run": 6, "killed": 3, "survived": 3, "score": 50.0}}
    # The branch is the one the implementation's own gate accepted.
    assert _commits(world) == [f"Task {world.task}: test 1 tests",
                               f"Task {world.task}: implementation 1"]
    assert _file(world, TEST_PATH) == TESTS and _file(world, IMPL_PATH) == WEAK
    assert queue.frozen(conn, world.task, world.epoch) == {
        TEST_PATH: hashlib.sha256(TESTS.encode("utf-8")).hexdigest()}
    manifest = evidence.read_manifest(world.package)
    assert manifest["outcome"] == "green"
    found = manifest["tests"]["strengthen"]
    assert found["added"] == [] and found["problem"].startswith(gate)
    assert "strengthen" not in manifest["commits"]
    assert manifest["tests"]["matrix"]["strengthen"] is None
    assert NEW not in {row["test"] for row in manifest["tests"]["matrix"]["rows"]}
    assert [position["stage"] for position in manifest["positions"]] == [
        "test", "implementation"]
    body = world.forge.created[0]["body"]
    assert "- mutation of the changed lines: 50 % (3 of 6 mutants killed)" in body
    assert f"none appended — {gate}" in body
    assert "The Task's tests are the ones its test Stage froze." in body
    assert not body.startswith("WIP") and "Failure" not in world.forge.created[0]["title"]
    assert [fields["reason"][:len(gate)] for _component, kind, fields in events
            if kind == "strengthen.unfinished"] == [gate]
    # A third party confirms the package of the Task as it stands.
    points = verify.verify(world.package, repo=world.remote,
                           root=manifest["chain"]["root"])
    assert verify.overall(points) == verify.CONFIRMED, [
        (point.name, point.detail) for point in points
        if point.verdict != verify.CONFIRMED]


@requires_docker
def test_a_worker_that_runs_out_of_turns_appends_nothing_and_is_not_asked_again(
        conn, forge_root, tmp_path, image, monkeypatch):
    script = {**_script(), "strengthen": "forever"}
    world = _run(conn, forge_root, tmp_path, script, monkeypatch, **QUICK,
                 **{"roles.testwriter.max_turns": 4})

    assert world.outcome == "reviewing", world.attempts[-1]
    (mine,) = _mine(world)
    assert (mine["outcome"], mine["reason"]) == ("fail", "budget: max_turns")
    assert world.asked["strengthen"] == 1
    assert _file(world, TEST_PATH) == TESTS
    assert "none appended — budget: max_turns." in world.forge.created[0]["body"]


@requires_docker
def test_a_worker_that_changes_nothing_left_every_survivor(
        conn, forge_root, tmp_path, image, monkeypatch):
    world = _run(conn, forge_root, tmp_path, _script(appended=None), monkeypatch, **QUICK)

    assert world.outcome == "reviewing", world.attempts[-1]
    (mine,) = _mine(world)
    assert mine["outcome"] == "pass"
    assert mine["evidence"]["strengthen"] == {
        "before": {"run": 6, "killed": 3, "survived": 3, "score": 50.0}, "added": []}
    assert len(_commits(world)) == 2
    assert "none appended — the Worker left every survivor." in \
        world.forge.created[0]["body"]
    manifest = evidence.read_manifest(world.package)
    assert manifest["tests"]["strengthen"]["added"] == []
    assert "strengthen" not in manifest["commits"]


FOREIGN = ("python3 -c \"import json, os; json.dump({'killed': 1, 'survivors':"
           " [{'file': 'add.py', 'line': 2, 'mutation': 'bound'}]},"
           " open(os.environ['TOMSQUAD_MUTATION'], 'w'))\"")


@requires_docker
@pytest.mark.parametrize("implementation,overrides,why", [
    (STRONG, {}, "no mutant survived"),
    (WEAK, {"proof.mutation.strengthen": False}, "proof.mutation.strengthen is off"),
    (WEAK, {"proof.mutation.command": FOREIGN},
     "the project's own mutation command measured"),
], ids=["no-survivors", "the-setting-off", "a-foreign-mutator"])
def test_no_survivors_the_setting_off_or_a_foreign_mutator_no_attempt(
        conn, forge_root, tmp_path, image, monkeypatch, events, implementation,
        overrides, why):
    world = _run(conn, forge_root, tmp_path, _script(implementation=implementation),
                 monkeypatch, **QUICK, **overrides)

    assert world.outcome == "reviewing", world.attempts[-1]
    assert _mine(world) == [] and world.asked["strengthen"] == 0
    assert [row["stage"] for row in world.attempts] == ["test", "implementation", "report"]
    assert _file(world, TEST_PATH) == TESTS
    manifest = evidence.read_manifest(world.package)
    assert manifest["tests"]["strengthen"] is None
    # The measurement is made and shown as before.
    assert manifest["tests"]["mutation"] is not None
    body = world.forge.created[0]["body"]
    assert "- mutation of the changed lines: " in body
    assert "tests against the surviving mutants" not in body
    skipped = [fields["reason"] for _component, kind, fields in events
               if kind == "strengthen.skipped"]
    assert len(skipped) == 1 and why in skipped[0]


# ---------------------------------------------------------------------------
# What the gate holds the appended tests to besides — Docker


# The same implementation with a comment above it: every mutant of it, written
# from its syntax tree, loses the comment, and `def add` moves up a line.
COMMENTED = "# What adds two numbers.\n" + WEAK
# Passes on the implementation, and fails on how the file is written: in the
# control run as against every mutant.
READS_LINES = ("\n\ndef test_add_starts_on_its_line():\n"
               "    assert add.__code__.co_firstlineno == 2\n")
READS_SOURCE = ("\n\ndef test_add_reads_as_written():\n"
                "    import inspect\n"
                "    import add as module\n"
                "    assert inspect.getsource(module).startswith('# What adds')\n")


@requires_docker
@pytest.mark.parametrize("appended,test", [
    (READS_LINES, "tests.test_add::test_add_starts_on_its_line"),
    (READS_SOURCE, "tests.test_add::test_add_reads_as_written"),
], ids=["a-line-number", "the-source-text"])
def test_a_test_that_reads_how_the_file_is_written_notices_no_mutant(
        conn, forge_root, tmp_path, image, monkeypatch, appended, test):
    """It fails against every mutant, and in the control run too: the file
    only rewritten from its syntax tree, unmutated. It notices nothing."""
    world = _run(conn, forge_root, tmp_path,
                 _script(appended=appended, implementation=COMMENTED), monkeypatch,
                 **QUICK)

    assert world.outcome == "reviewing", world.attempts[-1]
    (mine,) = _mine(world)
    assert mine["outcome"] == "fail" and mine["reason"].startswith("mutants: ")
    assert (f"{test} does not pass with {IMPL_PATH} only rewritten from its syntax"
            f" tree, unmutated") in mine["reason"]
    assert _file(world, TEST_PATH) == TESTS
    assert evidence.read_manifest(world.package)["tests"]["strengthen"]["added"] == []


@requires_docker
def test_a_test_of_behaviour_still_kills_and_the_control_run_is_kept(
        conn, forge_root, tmp_path, image, monkeypatch):
    world = _run(conn, forge_root, tmp_path, _script(implementation=COMMENTED),
                 monkeypatch, **QUICK)

    assert world.outcome == "reviewing", world.attempts[-1]
    manifest = evidence.read_manifest(world.package)
    found = manifest["tests"]["strengthen"]
    assert found["added"] == [NEW]
    assert [(entry["line"], entry["mutation"], entry["tests"])
            for entry in found["killed"]] == [(4, "0 → 1", [NEW])]
    (control,) = found["controls"]
    assert control["file"] == IMPL_PATH
    assert control["report"]["file"].endswith("-control-1.xml")
    assert (world.package / evidence.FILES / control["report"]["file"]).is_file()
    assert manifest["tests"]["matrix"]["strengthen"]["controls"] == found["controls"]
    named, points = _verified(world)
    assert verify.overall(points) == verify.CONFIRMED, [
        (point.name, point.detail) for point in points
        if point.verdict != verify.CONFIRMED]
    assert named["control 1 run"].verdict == verify.CONFIRMED


@requires_docker
def test_an_appended_test_that_does_not_repeat_itself_is_refused_as_flaky(
        conn, forge_root, tmp_path, image, monkeypatch):
    """The second green run of the appended tests ends differently. The run is
    real; its report is swapped on the way back."""
    import re

    from agentctl import gates, junit

    real = gates.run_acceptance
    seen = []

    def sometimes(tree, command, **kwargs):
        result = real(tree, command, **kwargs)
        if (result.exit_code == 0 and result.report
                and b"test_above_one_hundred_is_nothing" in result.report):
            seen.append(result)
            if len(seen) == 2:
                failing = re.sub(
                    rb'<testcase ([^>]*name="test_above_one_hundred_is_nothing"[^>]*?)'
                    rb'\s*/>',
                    rb"<testcase \1><failure message='assert 0'/></testcase>",
                    result.report, count=1)
                assert failing != result.report
                return gates.AcceptanceRun(1, junit.parse(failing), result.output,
                                           failing)
        return result

    monkeypatch.setattr(gates, "run_acceptance", sometimes)
    world = _run(conn, forge_root, tmp_path, _script(), monkeypatch,
                 **{**QUICK, "gates.green.repeat": 3})

    assert world.outcome == "reviewing", world.attempts[-1]
    (mine,) = _mine(world)
    assert mine["outcome"] == "fail" and mine["reason"].startswith("flaky: "), mine
    assert f"{NEW} ended passed, failure, passed in 3 runs" in mine["reason"]
    assert _file(world, TEST_PATH) == TESTS


CHECKS = [{"name": "no-hundred", "stage": "test", "timeout": 60,
           "command": "! grep -q one_hundred tests/test_add.py"}]


@requires_docker
def test_the_project_s_checks_of_the_test_stage_run_on_its_commit(
        conn, forge_root, tmp_path, image, monkeypatch):
    """Its briefing names them, and one that refuses its commit refuses the
    attempt; the Task stays green."""
    world = _run(conn, forge_root, tmp_path, _script(), monkeypatch,
                 **{**QUICK, "gates.checks": CHECKS})

    assert world.outcome == "reviewing", world.attempts[-1]
    said = world.seen[0]["messages"][1]["content"]
    assert "- no-hundred: `! grep -q one_hundred tests/test_add.py`" in said
    (mine,) = _mine(world)
    assert mine["outcome"] == "fail" and mine["reason"].startswith("check:no-hundred")
    assert _file(world, TEST_PATH) == TESTS
    assert [row["outcome"] for row in world.attempts if row["stage"] == "test"] == ["pass"]


@requires_docker
def test_it_hears_no_note_of_the_implementation_s_workers(
        conn, forge_root, tmp_path, image, monkeypatch):
    """It judges the tests against the implementation; what the implementer
    says of its own work does not reach it. The test writer's note does."""
    script = _script()
    script["test"] = [[("write", TEST_PATH, TESTS),
                       ("write", ".tomsquad/message.md", "NOTE-OF-THE-TEST-WRITER")]]
    script["implementation"] = [[("write", IMPL_PATH, WEAK),
                                 ("write", ".tomsquad/message.md",
                                  "NOTE-OF-THE-IMPLEMENTER")]]
    world = _run(conn, forge_root, tmp_path, script, monkeypatch, **QUICK)

    assert world.outcome == "reviewing", world.attempts[-1]
    said = json.dumps(world.seen)
    assert "NOTE-OF-THE-TEST-WRITER" in said
    assert "NOTE-OF-THE-IMPLEMENTER" not in said
    passed_on = conn.execute(
        "SELECT body FROM agent_messages WHERE owner_id = %s AND kind = 'note'",
        (world.task,)).fetchall()
    conn.commit()
    assert "NOTE-OF-THE-IMPLEMENTER" in [row[0] for row in passed_on]


# ---------------------------------------------------------------------------
# verify


def _verified(world, manifest=None):
    manifest = manifest or evidence.read_manifest(world.package)
    points = verify.verify(world.package, repo=world.remote,
                           root=manifest["chain"]["root"])
    return {point.name: point for point in points}, points


@requires_docker
def test_verify_confirms_the_package_and_makes_the_runs_again(
        conn, forge_root, tmp_path, image, monkeypatch):
    world = _run(conn, forge_root, tmp_path, _script(), monkeypatch, **QUICK)
    assert world.outcome == "reviewing", world.attempts[-1]

    named, points = _verified(world)

    assert verify.overall(points) == verify.CONFIRMED, [
        (point.name, point.detail) for point in points
        if point.verdict != verify.CONFIRMED]
    for name in ("diff strengthen 3.1", "paths strengthen 3.1", "append strengthen 3.1",
                 "frozen at implementation", "frozen at head", "matrix", "strengthen",
                 # Made again in a Sandbox: the run with the appended tests, and
                 # the run against the mutant they kill.
                 "strengthen run", "mutant 3 run", "green run"):
        assert named[name].verdict == verify.CONFIRMED, (name, sorted(named))
    assert "1 appended tests, each passes on the implementation and fails against" \
        " a surviving mutant" in named["strengthen"].detail


def _rewrite(world, manifest) -> None:
    """Write a changed manifest back, as someone who edits a package would."""
    (world.package / evidence.MANIFEST).write_text(json.dumps(manifest),
                                                   encoding="utf-8")


@requires_docker
def test_verify_refutes_changed_numbers_and_a_test_that_kills_no_mutant(
        conn, forge_root, tmp_path, image, monkeypatch):
    world = _run(conn, forge_root, tmp_path, _script(), monkeypatch, **QUICK)
    assert world.outcome == "reviewing", world.attempts[-1]
    honest = evidence.read_manifest(world.package)

    def refuted(change) -> dict:
        manifest = json.loads(json.dumps(honest))
        change(manifest["tests"]["strengthen"], manifest)
        points = verify.record_points(world.package, manifest)
        return {point.name: point for point in points}

    # A better score than the runs give.
    def better(found, _manifest):
        found["after"] = {"run": 6, "killed": 6, "survived": 0, "score": 100.0}
    assert refuted(better)["strengthen"].verdict == verify.REFUTED
    assert "the numbers are not the ones the stored runs give" in \
        refuted(better)["strengthen"].detail

    # A mutant said to be killed that the package holds no run against.
    def one_more(found, _manifest):
        found["killed"].append({**found["left"].pop(), "tests": [NEW], "report": None})
    assert refuted(one_more)["strengthen"].verdict == verify.REFUTED

    # A lower score before, so that the gain looks larger.
    def worse_before(found, _manifest):
        found["before"]["killed"], found["before"]["score"] = 2, 33.3
    assert refuted(worse_before)["strengthen"].verdict == verify.REFUTED

    # Survivors and a score before with no measurement they came from, in a
    # package that renews none.
    def unmeasured(_found, manifest):
        manifest["tests"]["mutation"] = None
    assert refuted(unmeasured)["strengthen"].verdict == verify.REFUTED
    assert "holds no mutation measurement" in refuted(unmeasured)["strengthen"].detail

    # An appended test with no run in which it fails: it kills no mutant.
    def kills_nothing(found, manifest):
        found["left"] += [{key: value for key, value in entry.items()
                           if key not in ("tests", "report")}
                          for entry in found["killed"]]
        found["killed"] = []
        found["after"] = dict(found["before"])
        manifest["tests"]["matrix"]["strengthen"]["mutants"] = []
    named = refuted(kills_nothing)
    assert named["strengthen"].verdict == verify.REFUTED
    assert f"{NEW} fails against no surviving mutant" in named["strengthen"].detail
    assert named["matrix"].verdict == verify.REFUTED

    # And a report that says the test failed where it does not: the run, made
    # again, ends otherwise than the package says.
    forged = json.loads(json.dumps(honest))
    found = forged["tests"]["strengthen"]
    kept = found["left"][0]
    stored = world.package / evidence.FILES / found["killed"][0]["report"]["file"]
    found["killed"] = [{**kept, "tests": [NEW], "report": found["killed"][0]["report"]}]
    found["left"] = [entry for entry in honest["tests"]["strengthen"]["left"][1:]] + [
        {key: value for key, value in honest["tests"]["strengthen"]["killed"][0].items()
         if key not in ("tests", "report")}]
    assert stored.is_file()
    points = verify.rerun_points(world.package, forged,
                                 _repository(world, forged, tmp_path / "scratch"))
    named = {point.name: point for point in points}
    assert named["mutant 1 run"].verdict == verify.REFUTED
    assert NEW in named["mutant 1 run"].detail

    # A package that names no commit for the appended tests cannot have their
    # run made again: not checked, and so not confirmed.
    unnamed = json.loads(json.dumps(honest))
    del unnamed["commits"]["strengthen"]
    points = verify.rerun_points(world.package, unnamed,
                                 _repository(world, unnamed, tmp_path / "scratch-2"))
    named = {point.name: point for point in points}
    assert named["strengthen run"].verdict == verify.NOT_CHECKED


def _repository(world, manifest, directory):
    directory.mkdir()
    repository = verify.Repository(directory)
    verify.commit_points(world.package, manifest, repository, repo=world.remote)
    return repository


# ---------------------------------------------------------------------------
# The merge queue


def _project_id(conn) -> int:
    row = conn.execute("SELECT id FROM projects WHERE slug = 'demo'").fetchone()
    conn.commit()
    return row[0]


def _move_main(world, tmp_path, path="CHANGES.md", text="another change\n",
               name="elsewhere") -> str:
    """The default branch moves on: somebody else's change is merged first."""
    clone = tmp_path / name
    _git("clone", str(world.remote), str(clone))
    target = clone / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git("add", "-A", cwd=clone)
    _git("-c", "user.email=owner@localhost", "-c", "user.name=owner",
         "commit", "-m", "another change", cwd=clone)
    _git("push", "origin", "HEAD:main", cwd=clone)
    return _git("rev-parse", "refs/heads/main", cwd=world.remote).stdout.strip()


def _prove(conn, fresh_db, forge_root, tmp_path, world):
    import psycopg

    from agentctl import reprove

    assert queue.request_proof(conn, world.task, "panel") is not None
    prover = reprove.Prover(lambda: psycopg.connect(fresh_db),
                            _deps(forge_root, tmp_path / "prover", "http://unused",
                                  world.forge))
    assert prover.run_once() == 1
    return queue.proofs(conn, world.task)[-1]


@requires_docker
def test_the_merge_queue_proves_the_appended_tests_again_on_a_new_default_branch(
        conn, fresh_db, forge_root, tmp_path, image, monkeypatch):
    """Three commits are replayed; the run with the appended tests and the run
    against the mutant they kill are made again, and a third party confirms
    the new package. The green run of the appended tests is repeated there as
    in the Task, and the control run is made again."""
    world = _run(conn, forge_root, tmp_path, _script(), monkeypatch,
                 **{**QUICK, "gates.green.repeat": 3})
    assert world.outcome == "reviewing", world.attempts[-1]
    first = evidence.read_manifest(world.package)
    assert first["tests"]["strengthen"]["repeats"]["runs"] == 3
    main = _move_main(world, tmp_path)

    answer = _prove(conn, fresh_db, forge_root, tmp_path, world)

    assert (answer["state"], answer["result"]) == ("done", "proven"), answer
    package = evidence.package_dir(_project_id(conn), world.task, world.epoch, 1)
    manifest = evidence.read_manifest(package)
    assert manifest["outcome"] == "green"
    assert manifest["commits"]["base"] == main
    assert manifest["commits"]["strengthen"] != first["commits"]["strengthen"]
    assert manifest["commits"]["strengthen"] == manifest["commits"]["head"]
    found, before = manifest["tests"]["strengthen"], first["tests"]["strengthen"]
    assert found["added"] == before["added"] == [NEW]
    assert (found["before"], found["after"]) == (before["before"], before["after"])
    assert [(entry["line"], entry["mutation"], entry["tests"])
            for entry in found["killed"]] == [(3, "0 → 1", [NEW])]
    assert [(entry["line"], entry["mutation"]) for entry in found["left"]] == SURVIVORS[:2]
    assert found["commit"] == manifest["commits"]["strengthen"]
    # The measurement itself is not made again: its numbers are the proven
    # package's, and the renewed one says so.
    assert manifest["tests"]["mutation"] is None
    assert found["measured"] == "in the package this one renews"
    rows = {row["test"]: row for row in manifest["tests"]["matrix"]["rows"]}
    assert (rows[NEW]["red"], rows[NEW]["green"]) == ("assertion", "passed")
    # The frozen record is the extended file's on the replayed branch too.
    assert _file(world, TEST_PATH) == TESTS + FOUND

    points = verify.verify(package, repo=world.remote, root=manifest["chain"]["root"])
    assert verify.overall(points) == verify.CONFIRMED, [
        (point.name, point.detail) for point in points
        if point.verdict != verify.CONFIRMED]
    named = {point.name: point.verdict for point in points}
    assert named["strengthen run"] == named["mutant 3 run"] == verify.CONFIRMED
    assert named["control 1 run"] == named["strengthen"] == verify.CONFIRMED
    assert found["repeats"]["runs"] == 3 and len(found["repeats"]["reports"]) == 2
    assert [control["file"] for control in found["controls"]] == [IMPL_PATH]

    # A renewed package holds no measurement: its score before and its
    # survivors are held to the package it renews, beside it.
    forged = json.loads(json.dumps(manifest))
    from agentctl import proofs
    lower = {"run": 6, "killed": 2, "survived": 4, "score": 33.3}
    forged["tests"]["strengthen"].update(before=lower,
                                         after=proofs.score_after(lower, 1))
    said = {point.name: point for point in verify.record_points(package, forged)}
    assert said["strengthen"].verdict == verify.REFUTED
    assert "not the ones of the package this one renews" in said["strengthen"].detail


@requires_docker
def test_the_merge_queue_refuses_a_branch_whose_appended_test_no_longer_kills_a_mutant(
        conn, fresh_db, forge_root, tmp_path, image, monkeypatch):
    """The default branch gained a file that makes the appended test pass
    whatever the implementation answers: the test still passes, and it no
    longer fails against the mutant. Nothing is pushed."""
    world = _run(conn, forge_root, tmp_path, _script(), monkeypatch, **QUICK)
    assert world.outcome == "reviewing", world.attempts[-1]
    head = _git("rev-parse", f"refs/heads/task/{world.task}", cwd=world.remote).stdout
    # A conftest that answers nothing above one hundred whatever add.py says
    # is contrived; what it stands for is any change on the default branch
    # that takes the appended test's power away. Where add.py is not there
    # yet — the test commit — it does nothing.
    _move_main(world, tmp_path, path="tests/conftest.py", text=(
        "try:\n    import add as module\nexcept ImportError:\n    module = None\n\n"
        "if module is not None:\n"
        "    _real = module.add\n\n"
        "    def _capped(a, b):\n"
        "        return 0 if a > 100 else _real(a, b)\n\n"
        "    module.add = _capped\n"))

    answer = _prove(conn, fresh_db, forge_root, tmp_path, world)

    assert answer["result"] == "needs_rebase", answer
    assert answer["detail"].startswith("mutants: "), answer
    assert f"{NEW} passes against each of the 3 surviving mutants" in answer["detail"]
    assert _git("rev-parse", f"refs/heads/task/{world.task}",
                cwd=world.remote).stdout == head
