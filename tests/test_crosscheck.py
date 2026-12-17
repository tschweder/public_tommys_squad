"""tests/test_crosscheck.py — the cross-check.

Tests and implementation come from one specification, and the implementation
is held to its tests: what the test Worker did not show, nobody is asked for.
In the bmd comparison of 2026-12-09 that cost every lost point — a Text-PDF
reader narrower than its contract, with every gate green — and measured again
the same Task read 8, 12 and 9 of 12 hidden documents, narrow somewhere else
each time, and no test noticed (bench-results/compare-bmd-2026-12-09).

A Task may therefore ask for a cross-check. In the plan it is one Worker of the
report Stage, named by its profile and standing before the reviewer and the
Reporter. Once the implementation is green it tries inputs the specification
allows against the running code and appends what the implementation gets
wrong, as tests, to the Task's test files. Each such test must fail at an
assertion; the files then freeze as they stand, and the implementation Stage's
Workers run once more. Measured as a prompt before it was built: the gap of
that comparison was found three times of three, and the round after it read
12 of 12 each time.

The plan, briefing and rule tests need nothing but the repository. The tests
that drive the real ``carry`` through real Sandboxes are skipped unless
``TOMSQUAD_DOCKER == "1"``, which the check service sets.
"""

from __future__ import annotations

import collections
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import (briefing, carry, evidence, gates, profiles, queue, settings,  # noqa: E402
                      stages, verify)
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
    _attempts,
    _deps,
    _project,
    forge_root,
)

REPO = Path(__file__).resolve().parent.parent
PROFILES = REPO / "profiles"

ACCEPTANCE = "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT tests"
TEST_PATH, IMPL_PATH = "tests/test_add.py", "add.py"

CROSSCHECK = {"profile": stages.CROSSCHECK_PROFILE, "paths": []}
REVIEWER = {"profile": stages.REVIEWER_PROFILE, "paths": []}
REPORTER = {"profile": "reporter", "paths": []}


def _plan(report_workers):
    return [
        {"type": "test", "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
        {"type": "implementation",
         "workers": [{"profile": "implementer-small", "paths": [IMPL_PATH]}]},
        {"type": "report", "workers": list(report_workers)}]


def _intent(**fields) -> dict:
    return {"test_paths": [TEST_PATH], "impl_paths": [IMPL_PATH],
            "acceptance": ACCEPTANCE, **fields}


def _report_profiles(plan) -> list:
    return [worker["profile"] for worker in plan[-1]["workers"]]


# ---------------------------------------------------------------------------
# The plan — no Docker, no database


def test_a_task_that_asks_for_a_cross_check_has_its_worker_first_in_the_report_stage():
    plan, _ = stages.plan_from_intent(_intent(crosscheck=True), profiles_dir=PROFILES)

    assert [stage["type"] for stage in plan] == ["test", "implementation", "report"]
    assert _report_profiles(plan) == [stages.CROSSCHECK_PROFILE, "reporter"]
    # It takes no paths of its own: what it may change is the test Stage's.
    assert plan[-1]["workers"][0]["paths"] == []


def test_the_cross_check_stands_before_the_reviewer():
    plan, _ = stages.plan_from_intent(_intent(crosscheck=True, review=True),
                                      profiles_dir=PROFILES)

    assert _report_profiles(plan) == [stages.CROSSCHECK_PROFILE,
                                      stages.REVIEWER_PROFILE, "reporter"]


def test_a_task_that_does_not_say_takes_the_projects_word():
    asked = settings.resolve({"stages.crosscheck": True})
    plan, _ = stages.plan_from_intent(_intent(), profiles_dir=PROFILES, defaults=asked)
    assert _report_profiles(plan) == [stages.CROSSCHECK_PROFILE, "reporter"]

    plan, _ = stages.plan_from_intent(_intent(crosscheck=False), profiles_dir=PROFILES,
                                      defaults=asked)
    assert _report_profiles(plan) == ["reporter"]

    plan, _ = stages.plan_from_intent(_intent(), profiles_dir=PROFILES,
                                      defaults=settings.resolve({}))
    assert _report_profiles(plan) == ["reporter"]


def test_a_task_without_tests_of_its_own_cannot_ask_for_a_cross_check():
    refactor = {"type": "refactor", "impl_paths": [IMPL_PATH], "acceptance": ACCEPTANCE}

    with pytest.raises(stages.StagesError) as refused:
        stages.plan_from_intent({**refactor, "crosscheck": True}, profiles_dir=PROFILES)
    assert "`crosscheck` needs a Task with tests of its own" in str(refused.value)

    # The project's default alone is simply not applied to such a Task.
    plan, _ = stages.plan_from_intent(
        refactor, profiles_dir=PROFILES,
        defaults=settings.resolve({"stages.crosscheck": True}))
    assert _report_profiles(plan) == ["reporter"]


def test_crosscheck_is_true_or_false():
    with pytest.raises(stages.StagesError) as refused:
        stages.plan_from_intent(_intent(crosscheck="yes"), profiles_dir=PROFILES)
    assert "`crosscheck` must be true or false" in str(refused.value)


@pytest.mark.parametrize("workers,word", [
    ([REVIEWER, CROSSCHECK, REPORTER], "in that order"),
    ([CROSSCHECK, CROSSCHECK, REPORTER], "in that order"),
    ([CROSSCHECK], "ends with exactly one Reporter"),
    ([REPORTER, CROSSCHECK], "ends with exactly one Reporter"),
    ([CROSSCHECK, REVIEWER, REPORTER, REPORTER], "4 Workers"),
])
def test_a_report_stage_that_is_not_cross_check_reviewer_reporter_does_not_validate(
        workers, word):
    with pytest.raises(stages.StagesError) as refused:
        stages.validate_plan(_plan(workers), ACCEPTANCE, profiles_dir=PROFILES)
    assert word in str(refused.value)


def test_the_report_stage_is_read_back_as_roles():
    assert stages.report_roles(["reporter"]) == {
        "reporter": "reporter", "review": False, "crosscheck": False}
    assert stages.report_roles(["crosscheck", "reviewer", "reporter-small"]) == {
        "reporter": "reporter-small", "review": True, "crosscheck": True}
    assert stages.report_roles(["reviewer", "crosscheck", "reporter"]) is None
    assert stages.report_roles(["crosscheck"]) is None
    assert stages.report_roles([]) is None


def test_the_size_never_chooses_the_cross_check_as_the_reporter():
    """It is a profile of the report Stage, and first in the alphabet."""
    for size in ("normal", "small"):
        plan, _ = stages.plan_from_intent(_intent(size=size), profiles_dir=PROFILES)
        assert _report_profiles(plan)[-1] not in stages.BEFORE_REPORTER


def test_the_cross_check_profile_is_shipped_and_may_write():
    profile = profiles.load_profile(PROFILES / "crosscheck.yaml")

    assert profile["name"] == stages.CROSSCHECK_PROFILE
    assert profile["stage"] == "report"
    assert "write_file" in profile["allowed_tools"] and "run" in profile["allowed_tools"]
    assert profiles.is_builtin(stages.CROSSCHECK_PROFILE)


def test_the_cross_check_prompt_says_append_fail_now_and_quote():
    prompt = (REPO / "prompts" / "crosscheck.md").read_text(encoding="utf-8")

    for said in ("Append", "**fail now** on the implementation as it is, at an"
                 " assertion or by an error", "quotes, word for word",
                 "Do not test what they do not say", "Do not change the implementation",
                 "If you find nothing, change nothing"):
        assert said in prompt, said
    # Nothing in it names what the bmd comparison lost its points to: the
    # Worker is told how to look, never what to find.
    assert "EUR" not in prompt and "currency" not in prompt.lower()


def test_the_cross_check_appends_with_edit_file_so_the_frozen_text_stays_as_it_was():
    """A test file written back whole can lose or change a byte of what was
    frozen; an edit that replaces the file's last passage with itself followed
    by the new tests leaves everything before it exactly as it was."""
    prompt = (REPO / "prompts" / "crosscheck.md").read_text(encoding="utf-8")
    append = next(line for line in prompt.splitlines() if "**Append**" in line)

    assert "`edit_file`" in append
    assert "followed by your tests" in append
    assert "write it back whole" not in prompt
    assert "Change nothing that is already in the file, and add no file." in append


# ---------------------------------------------------------------------------
# The briefing


TASK = {"id": 7, "title": "Add the thing",
        "body": "## Goal\n\nadd() adds.\n\n## Acceptance criteria\n\n- K1: it adds.\n"}
BRIEFED_PLAN = {"acceptance": ACCEPTANCE, "stages": [
    {"id": 1, "ordinal": 1, "type": "test",
     "workers": [{"id": 1, "ordinal": 1, "profile": "testwriter", "paths": ["tests/"]}]},
    {"id": 2, "ordinal": 2, "type": "implementation",
     "workers": [{"id": 2, "ordinal": 1, "profile": "implementer-small",
                  "paths": [IMPL_PATH]}]},
    {"id": 3, "ordinal": 3, "type": "report",
     "workers": [{"id": 3, "ordinal": 1, "profile": "crosscheck", "paths": []},
                 {"id": 4, "ordinal": 2, "profile": "reporter", "paths": []}]}]}


def test_the_cross_check_is_briefed_to_append_tests_that_fail_now():
    worker = {**BRIEFED_PLAN["stages"][2]["workers"][0], "paths": ["tests/"]}
    stage = {**BRIEFED_PLAN["stages"][2], "type": carry.CROSSCHECK, "workers": [worker]}

    text = briefing.worker_briefing(TASK, BRIEFED_PLAN, stage, worker)

    assert briefing.STAGE_LINES["crosscheck"] in text
    assert briefing.CROSSCHECK_CRITERIA_NOTE in text
    may_change = text.partition("## You may change")[2].partition("## You may not change")[0]
    assert "- tests/" in may_change
    may_not = text.partition("## You may not change")[2]
    assert f"- {IMPL_PATH}" in may_not


def test_the_round_after_a_cross_check_is_told_what_it_finds():
    stage = BRIEFED_PLAN["stages"][1]

    after = briefing.worker_briefing(TASK, BRIEFED_PLAN, stage, stage["workers"][0],
                                     after_crosscheck=True)
    first = briefing.worker_briefing(TASK, BRIEFED_PLAN, stage, stage["workers"][0])

    assert briefing.AFTER_CROSSCHECK_LINE in after
    assert briefing.AFTER_CROSSCHECK_LINE not in first
    assert briefing.STAGE_LINES["implementation"] in first


# ---------------------------------------------------------------------------
# Appended, and nothing else


OLD = ("from add import add\n\n\n"
       "def test_k1_adds():\n"
       "    assert add(1, 2) == 3\n")
MORE = ("\n\n# K2: \"with or without surrounding spaces\" (the Task's goal)\n"
        "def test_k2_spaces_around_the_digits():\n"
        "    assert add(\" 1 \", \"2\") == 3\n")


class Blobs:
    """A Checkout that answers ``git cat-file blob <commit>:<path>`` from a dict."""

    def __init__(self, files):
        self.files = files

    def _run(self, *args, check=True):
        blob = self.files.get(args[-1])
        return SimpleNamespace(returncode=0 if blob is not None else 1,
                               stdout=(blob or "").encode("utf-8"))


def _append(new, *, status="M", path=TEST_PATH, frozen=None):
    checkout = Blobs({f"start:{TEST_PATH}": OLD, f"head:{path}": new})
    carry._appended_only(checkout, "start", "head", [(status, path)],
                         {TEST_PATH: "sha"} if frozen is None else frozen)


def test_tests_after_everything_the_file_held_are_an_append():
    _append(OLD + MORE)


@pytest.mark.parametrize("new,status,path,word", [
    (OLD.replace("== 3", "== 4") + MORE, "M", TEST_PATH, "changed above its end"),
    (MORE + OLD, "M", TEST_PATH, "changed above its end"),
    (OLD + "\n\n", "M", TEST_PATH, "nothing but white space"),
    (OLD + MORE, "A", "tests/test_more.py", "adds no file"),
    (OLD + MORE, "M", IMPL_PATH, "not one of the Task's frozen test files"),
    (OLD + "\n\ndef test_k1_adds():\n    assert True\n", "M", TEST_PATH,
     "defines test_k1_adds again"),
])
def test_anything_but_an_append_to_a_frozen_test_file_is_refused(new, status, path, word):
    with pytest.raises(gates.StageFailure) as refused:
        _append(new, status=status, path=path)
    assert word in str(refused.value)
    assert refused.value.facts["gate"] == "append"


def test_what_a_cross_check_test_rests_on_is_read_from_the_comment_above_it():
    appended = (MORE + "\n\n# K1 — \"it adds\"\n# (Acceptance criteria)\n"
                "@pytest.mark.parametrize('n', [1, 2])\n"
                "def test_k1_many(n):\n    assert add(n, n) == 2 * n\n"
                "\n\ndef test_k1_bare():\n    assert add(0, 0) == 1\n")

    rests = carry._rests_on_tests(appended)

    assert rests == {
        "test_k2_spaces_around_the_digits":
            "K2: \"with or without surrounding spaces\" (the Task's goal)",
        "test_k1_many": "K1 — \"it adds\" (Acceptance criteria)"}


# ---------------------------------------------------------------------------
# A real Task Execution — Docker


pytestmark_docker = requires_docker

BODY = ("## Goal\n\n`add(a, b)` adds two numbers.\n\n## Acceptance criteria\n\n"
        "- K1: add(a, b) returns the sum of two integers.\n"
        "- K2: A number given as a string of digits, with or without surrounding"
        " spaces, counts as that number.\n")

TESTS = ("from add import add\n\n\n"
         "def test_k1_adds():\n"
         "    assert add(1, 2) == 3\n\n\n"
         "def test_k2_digit_strings():\n"
         "    assert add(\"1\", \"2\") == 3\n")
# What the tests ask for, and no more: a string of digits, nothing around it.
NARROW = ("def _number(value):\n"
          "    if isinstance(value, str):\n"
          "        return int(value) if value.isdigit() else 0\n"
          "    return value\n\n\n"
          "def add(a, b):\n"
          "    return _number(a) + _number(b)\n")
FOUND = ("\n\n# K2: \"A number given as a string of digits, with or without surrounding"
         " spaces, counts as that number.\" (the Task's acceptance criteria)\n"
         "def test_k2_spaces_around_the_digits():\n"
         "    assert add(\" 1 \", \"2\") == 3\n")
WIDE = NARROW.replace("int(value) if value.isdigit() else 0", "int(value.strip())")
NOTE = "Added add() and its tests.\n"

CROSS_STAGES = _plan([CROSSCHECK, REPORTER])


def _stage(messages):
    """Which Worker this request briefs, read from the briefing's own line."""
    for message in messages:
        text = message.get("content") or "" if message.get("role") == "user" else ""
        if "Your tests must fail now" in text:
            return "test"
        if briefing.AFTER_CROSSCHECK_LINE in text:
            return "again"
        if "Make the tests pass without changing them" in text:
            return "implementation"
        if briefing.STAGE_LINES["crosscheck"] in text:
            return "crosscheck"
        if ".tomsquad/facts.md" in text:
            return "report"
    return None


def _worker(script):
    """A scripted Worker. ``script[stage]`` is a list of rounds; each round is
    a list of ``("read", path)`` and ``("write", path, content)`` calls. A file
    that exists is read before it is written, as the real tool asks."""
    asked = collections.Counter()

    def respond(request):
        messages = request.get("messages") or []
        stage = _stage(messages)
        asked[stage] += 1
        rounds = script.get(stage) or []
        done = sum(1 for message in messages
                   if message.get("role") == "assistant" and message.get("tool_calls"))
        if done >= len(rounds):
            return {"content": "done"}
        return {"tool_calls": [
            {"name": "read_file", "arguments": {"path": call[1]}} if call[0] == "read"
            else {"name": "write_file", "arguments": {"path": call[1], "content": call[2]}}
            for call in rounds[done]]}

    respond.asked = asked
    return respond


def _script(*, cross=FOUND, again=WIDE):
    return {
        "test": [[("write", TEST_PATH, TESTS)]],
        "implementation": [[("write", IMPL_PATH, NARROW)]],
        "crosscheck": ([] if cross is None else
                       [[("read", TEST_PATH)], [("write", TEST_PATH, TESTS + cross)]]),
        "again": [[("read", IMPL_PATH)], [("write", IMPL_PATH, again)]],
        "report": [[("write", ".tomsquad/note.md", NOTE)]]}


def _task(conn, stage_plan=None) -> int:
    import json
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task('demo', 'add a function', %s, %s,"
        " %s::jsonb, 0, 'planner')",
        (BODY, ACCEPTANCE, json.dumps(stage_plan or CROSS_STAGES))).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    return task_id


def _run(conn, forge_root, tmp_path, script, stage_plan=None):
    project_id = _project(conn)
    task_id = _task(conn, stage_plan)
    project = _project_row(conn, project_id)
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
        outcome=outcome, task=task_id, epoch=claim.epoch, forge=forge, asked=respond.asked,
        package=evidence.package_dir(project_id, task_id, claim.epoch),
        attempts=_attempts(conn, task_id, claim.epoch),
        remote=forge_root / OWNER / f"{REPO_NAME}.git")


def _commits(world) -> list:
    return _git("log", "--format=%s", f"main..task/{world.task}", cwd=world.remote
                ).stdout.strip().splitlines()[::-1]


def _file(world, path) -> str:
    return _git("show", f"task/{world.task}:{path}", cwd=world.remote).stdout


@requires_docker
def test_a_cross_check_appends_a_test_and_the_implementation_runs_once_more(
        conn, forge_root, tmp_path, image):
    world = _run(conn, forge_root, tmp_path, _script())

    assert world.outcome == "reviewing", world.attempts[-1]
    # test, implementation, the cross-check (a Worker of the report Stage), the
    # implementation once more — numbered on from its first attempt — and the
    # Reporter.
    assert [(row["stage"], row["attempt_no"], row["outcome"]) for row in world.attempts] \
        == [("test", 1, "pass"), ("implementation", 1, "pass"), ("report", 1, "pass"),
            ("implementation", 2, "pass"), ("report", 1, "pass")]
    assert len(_commits(world)) == 4
    assert _file(world, TEST_PATH) == TESTS + FOUND
    assert _file(world, IMPL_PATH) == WIDE

    manifest = evidence.read_manifest(world.package)
    cross = manifest["tests"]["crosscheck"]
    assert cross["added"] == ["tests.test_add::test_k2_spaces_around_the_digits"]
    assert cross["files"] == [TEST_PATH]
    assert manifest["commits"]["crosscheck"] == cross["commit"]
    rows = {row["test"].split("::")[1]: row for row in manifest["tests"]["matrix"]["rows"]}
    assert rows["test_k2_spaces_around_the_digits"]["red"] == "assertion"
    assert rows["test_k2_spaces_around_the_digits"]["green"] == "passed"
    assert rows["test_k1_adds"]["green"] == "passed"

    body = world.forge.created[0]["body"]
    assert "Cross-check — tests appended against the green implementation" in body
    assert "1 tests appended to tests/test_add.py" in body
    assert "`tests.test_add::test_k2_spaces_around_the_digits` — K2: \"A number given" in body


@requires_docker
def test_the_file_as_the_cross_check_left_it_is_the_frozen_one(
        conn, forge_root, tmp_path, image):
    world = _run(conn, forge_root, tmp_path, _script())

    records = conn.execute(
        "SELECT sha256 FROM frozen_files WHERE task_id = %s AND path = %s"
        " ORDER BY attempt_id", (world.task, TEST_PATH)).fetchall()
    conn.commit()
    assert len(records) == 2 and records[0] != records[1]
    # Every reader takes the newer record: the file as it stands at the head.
    frozen = queue.frozen(conn, world.task, world.epoch)
    head = _git("rev-parse", f"task/{world.task}:{TEST_PATH}", cwd=world.remote)
    import hashlib
    assert frozen[TEST_PATH] == hashlib.sha256(
        _file(world, TEST_PATH).encode("utf-8")).hexdigest(), head.stdout


@requires_docker
def test_verify_confirms_a_package_with_a_cross_check_and_runs_its_red_again(
        conn, forge_root, tmp_path, image):
    world = _run(conn, forge_root, tmp_path, _script())
    manifest = evidence.read_manifest(world.package)

    points = verify.verify(world.package, repo=world.remote,
                           root=manifest["chain"]["root"])

    refuted = [(point.name, point.detail) for point in points
               if point.verdict == verify.REFUTED]
    assert refuted == []
    names = {point.name: point.verdict for point in points}
    assert names["append crosscheck 3.1"] == verify.CONFIRMED
    assert names["paths crosscheck 3.1"] == verify.CONFIRMED
    assert names["matrix"] == verify.CONFIRMED
    assert names["cross run"] == verify.CONFIRMED


@requires_docker
def test_a_matrix_without_the_cross_check_run_is_refuted(conn, forge_root, tmp_path, image):
    """The cross-check's tests are green at the end; what proves them is the
    run on the cross-check commit. A package that does not hold it proves them
    by nothing."""
    world = _run(conn, forge_root, tmp_path, _script())
    manifest = evidence.read_manifest(world.package)
    held = manifest["tests"]["matrix"]

    point = verify._matrix(world.package, manifest, {**held, "cross": None})

    assert point.verdict == verify.REFUTED


@requires_docker
def test_a_cross_check_that_finds_nothing_adds_no_commit_and_no_round(
        conn, forge_root, tmp_path, image):
    world = _run(conn, forge_root, tmp_path, _script(cross=None))

    assert world.outcome == "reviewing", world.attempts[-1]
    assert [(row["stage"], row["attempt_no"]) for row in world.attempts] == [
        ("test", 1), ("implementation", 1), ("report", 1), ("report", 1)]
    assert len(_commits(world)) == 2
    assert world.asked["again"] == 0
    assert "- no test added: the cross-check found nothing." in world.forge.created[0]["body"]
    manifest = evidence.read_manifest(world.package)
    assert manifest["tests"]["crosscheck"]["added"] == []
    assert "crosscheck" not in manifest["commits"]


@requires_docker
def test_a_cross_check_test_that_passes_is_refused_and_the_task_stays_green(
        conn, forge_root, tmp_path, image):
    """Its own failure is its own: an implementation that was green is not
    refused because the cross-check wrote a test that shows nothing."""
    shows_nothing = ("\n\n# K1: \"returns the sum\"\n"
                     "def test_k1_adds_again():\n    assert add(2, 2) == 4\n")
    world = _run(conn, forge_root, tmp_path, _script(cross=shows_nothing))

    assert world.outcome == "reviewing", world.attempts[-1]
    cross = [row for row in world.attempts if row["stage"] == "report"][:2]
    assert [row["outcome"] for row in cross] == ["fail", "fail"]
    assert cross[0]["reason"].startswith("crosscheck: ")
    assert "passes on the implementation as it is" in cross[0]["reason"]
    # The branch is the implementation its own tests accepted.
    assert len(_commits(world)) == 2
    assert _file(world, TEST_PATH) == TESTS
    assert world.asked["again"] == 0
    body = world.forge.created[0]["body"]
    assert "- not finished: crosscheck: " in body


@requires_docker
def test_a_cross_check_that_rewrites_a_test_is_refused_at_the_append_gate(
        conn, forge_root, tmp_path, image):
    script = _script()
    script["crosscheck"] = [[("read", TEST_PATH)],
                            [("write", TEST_PATH, TESTS.replace("== 3", "== 4") + FOUND)]]
    world = _run(conn, forge_root, tmp_path, script)

    assert world.outcome == "reviewing"
    refused = [row for row in world.attempts if row["outcome"] == "fail"]
    assert refused and all(row["reason"].startswith("append: ") for row in refused)
    assert "changed above its end" in refused[0]["reason"]
    assert _file(world, TEST_PATH) == TESTS


@requires_docker
def test_a_cross_check_test_that_names_no_criterion_is_refused(
        conn, forge_root, tmp_path, image):
    unnamed = FOUND.replace("test_k2_spaces_around_the_digits", "test_spaces")
    world = _run(conn, forge_root, tmp_path, _script(cross=unnamed))

    refused = [row for row in world.attempts if row["outcome"] == "fail"]
    assert refused and refused[0]["reason"].startswith("criteria: ")
    assert "names no criterion" in refused[0]["reason"]
    assert world.outcome == "reviewing"


@requires_docker
def test_an_implementation_that_cannot_pass_the_cross_check_s_tests_refuses_the_task(
        conn, forge_root, tmp_path, image):
    """The round after the cross-check is the implementation's own: tests it
    cannot make pass refuse the Task like any red green gate."""
    world = _run(conn, forge_root, tmp_path, _script(again=NARROW + "\n# no better\n"))

    assert world.outcome == "failed"
    last = [row for row in world.attempts if row["stage"] == "implementation"]
    assert [row["attempt_no"] for row in last] == [1, 2, 3]
    assert [row["outcome"] for row in last] == ["pass", "fail", "fail"]
    assert last[-1]["reason"].startswith("green: ")


@requires_docker
def test_a_task_without_a_cross_check_runs_as_it_always_did(
        conn, forge_root, tmp_path, image):
    world = _run(conn, forge_root, tmp_path, _script(), _plan([REPORTER]))

    assert world.outcome == "reviewing"
    assert [(row["stage"], row["attempt_no"]) for row in world.attempts] == [
        ("test", 1), ("implementation", 1), ("report", 1)]
    assert world.asked["crosscheck"] == 0 and world.asked["again"] == 0
    assert "Cross-check" not in world.forge.created[0]["body"]
    manifest = evidence.read_manifest(world.package)
    assert manifest["tests"]["crosscheck"] is None
    assert manifest["tests"]["matrix"]["cross"] is None


@requires_docker
def test_the_merge_queue_proves_a_cross_check_task_again_on_a_new_default_branch(
        conn, fresh_db, forge_root, tmp_path, image):
    """Four commits are replayed, the cross-check's tests are red again on the
    commit they were appended in, and a third party confirms the new package."""
    import psycopg

    from agentctl import reprove

    world = _run(conn, forge_root, tmp_path, _script())
    assert world.outcome == "reviewing", world.attempts[-1]
    first = evidence.read_manifest(world.package)

    # The default branch moves on: somebody else's change is merged first.
    clone = tmp_path / "elsewhere"
    _git("clone", str(world.remote), str(clone))
    (clone / "CHANGES.md").write_text("another change\n", encoding="utf-8")
    _git("add", "-A", cwd=clone)
    _git("-c", "user.email=owner@localhost", "-c", "user.name=owner",
         "commit", "-m", "another change", cwd=clone)
    _git("push", "origin", "HEAD:main", cwd=clone)
    main = _git("rev-parse", "refs/heads/main", cwd=world.remote).stdout.strip()

    assert queue.request_proof(conn, world.task, "panel") is not None
    prover = reprove.Prover(lambda: psycopg.connect(fresh_db),
                            _deps(forge_root, tmp_path / "prover", "http://unused",
                                  world.forge))
    assert prover.run_once() == 1
    answer = queue.proofs(conn, world.task)[-1]

    assert (answer["state"], answer["result"]) == ("done", "proven"), answer
    package = evidence.package_dir(_project_id(conn), world.task, world.epoch, 1)
    manifest = evidence.read_manifest(package)
    assert manifest["outcome"] == "green"
    assert manifest["commits"]["base"] == main
    assert manifest["commits"]["crosscheck"] != first["commits"]["crosscheck"]
    assert manifest["tests"]["crosscheck"]["added"] == first["tests"]["crosscheck"]["added"]
    rows = {row["test"].split("::")[1]: row for row in manifest["tests"]["matrix"]["rows"]}
    assert rows["test_k2_spaces_around_the_digits"]["red"] == "assertion"
    assert rows["test_k2_spaces_around_the_digits"]["green"] == "passed"

    points = verify.verify(package, repo=world.remote, root=manifest["chain"]["root"])
    assert verify.overall(points) == verify.CONFIRMED, [
        (point.name, point.detail) for point in points
        if point.verdict == verify.REFUTED]


def _project_id(conn) -> int:
    row = conn.execute("SELECT id FROM projects WHERE slug = 'demo'").fetchone()
    conn.commit()
    return row[0]

