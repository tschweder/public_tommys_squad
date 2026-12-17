"""tests/test_matrix_carry.py — the red/green matrix in a real Task Execution.

``carry()`` as in ``tests/test_carry.py`` — a scripted model, an in-memory forge,
everything else real — and what is asserted is what the Scheduler read test by
test: which tests the Task added, whether each was red — at an assertion or by
a crash — and what a test costs that was not.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import briefing, carry, evidence, projects, settings, stages, verify  # noqa: E402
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
    IMPL_PATH,
    IMPL_SOURCE,
    NOTE,
    OWNER,
    REPO_NAME,
    TEST_PATH,
    _attempts,
    _deps,
    _project,
    _task,
    forge_root,
    model_server,
)

pytestmark = requires_docker

# One test that fails at its assertion once the module is stubbed, and one that
# would pass on an implementation that does nothing.
PROVEN = ("def test_add():\n"
          "    import add\n"
          "    assert add.add(1, 2) == 3\n")
UNPROVEN = PROVEN + ("\n\ndef test_nothing_is_negative():\n"
                     "    import add\n"
                     "    assert not add.is_negative(1)\n")
IMPL_BOTH = IMPL_SOURCE + "\n\ndef is_negative(a):\n    return a < 0\n"


def _run(conn, forge_root, tmp_path, model_server, files, *, mode=None, monkeypatch=None):
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    if mode is not None:
        resolved = settings.resolve({"gates.matrix.mode": mode})
        monkeypatch.setattr(projects, "settings_for",
                            lambda slug, directory=None, *, deployment=None:
                            (resolved, {"found": True, "refused": ""}))
    _, url = model_server(files)
    forge = FakeForgejo()
    claim = _claim(conn, project_id)
    outcome = carry.carry(conn, claim, project, _deps(forge_root, tmp_path, url, forge))
    return (outcome, evidence.package_dir(project_id, task_id, claim.epoch), forge,
            _attempts(conn, task_id, claim.epoch))


def _files(tests, implementation=IMPL_SOURCE) -> dict:
    return {"test": [(TEST_PATH, tests)], "implementation": [(IMPL_PATH, implementation)],
            "report": [(".tomsquad/note.md", NOTE)]}


def test_a_test_that_cannot_import_is_proven_red_by_the_stubbed_run(
        conn, forge_root, tmp_path, image, model_server):
    outcome, package, forge, _ = _run(conn, forge_root, tmp_path, model_server,
                                      _files(PROVEN))

    assert outcome == "reviewing"
    held = evidence.read_manifest(package)["tests"]["matrix"]
    assert held["rows"] == [{"test": "tests.test_add::test_add", "kind": "new",
                             "base": None, "red": "crashed", "stubbed": "assertion",
                             "green": "passed"}]
    assert held["summary"] == {"new": 1, "changed": 0, "existing": 0, "removed": 0,
                               "red_by_assertion": 1, "red_by_stub": 1,
                               "red_by_crash": 0, "green": 1, "problems": 0}
    assert held["crash_is_red"] is True
    assert held["stub_paths"] == [IMPL_PATH]
    assert held["stubbed"]["file"].endswith("-stubbed.xml")
    # The pull request shows it.
    body = forge.created[0]["body"]
    assert ("Red/green matrix — 1 new tests, 0 changed, 1 red at an assertion (1 of"
            " them with the implementation stubbed) and 0 red by a crash") in body
    assert ("| `tests.test_add::test_add` | new | — | crashed → assertion (stubbed) |"
            " passed |") in body


IDIOMATIC = ("import pytest\n"
             "from add import add\n"
             "\n\ndef test_add():\n"
             "    assert add(1, 2) == 3\n"
             "\n\ndef test_a_string_is_refused():\n"
             "    with pytest.raises(TypeError):\n"
             "        add(\"1\", 2)\n")


def test_an_idiomatic_test_file_with_a_top_level_import_is_accepted(
        conn, forge_root, tmp_path, image, model_server, events):
    """The import at the top of the file, pytest.raises for the error case —
    the plain red run cannot collect the file, the stubbed run reads both
    tests to their assertions, and the gate takes it at the first attempt."""
    outcome, package, forge, attempts = _run(conn, forge_root, tmp_path, model_server,
                                             _files(IDIOMATIC))

    assert outcome == "reviewing"
    assert [(row["stage"], row["outcome"]) for row in attempts][0] == ("test", "pass")
    held = evidence.read_manifest(package)["tests"]["matrix"]
    assert [(row["test"], row["red"], row["stubbed"]) for row in held["rows"]] == [
        ("tests.test_add::test_a_string_is_refused", "missing", "assertion"),
        ("tests.test_add::test_add", "missing", "assertion")]
    assert held["summary"]["problems"] == 0
    # The test Worker was told so: the default settings stub in Python.
    briefings = [evidence.read_blob(package, entry["blob"]).decode()
                 for entry in evidence.entries(package)
                 if entry["kind"] == "attempt.briefing"]
    assert briefing.ASSERTION_NOTE_STUBBED in briefings[0]
    assert briefing.ASSERTION_NOTE not in briefings[0]


def test_a_test_that_would_pass_on_nothing_refuses_the_test_attempt(
        conn, forge_root, tmp_path, image, model_server):
    """Required is the default: the attempt is refused at the gate `matrix`,
    and the Failure Report the next attempt reads names the test."""
    outcome, package, forge, attempts = _run(conn, forge_root, tmp_path, model_server,
                                             _files(UNPROVEN, IMPL_BOTH))

    assert outcome == "failed"
    assert [(row["stage"], row["outcome"]) for row in attempts] == [
        ("test", "fail"), ("test", "fail")]
    assert attempts[0]["reason"].startswith("matrix: ")
    assert ("test_nothing_is_negative passes on an implementation that does nothing"
            in attempts[0]["reason"])
    assert "test_nothing_is_negative" in attempts[0]["failure_report"]
    assert "matrix" in forge.created[0]["title"] or "matrix" in forge.created[0]["body"]
    verdicts = evidence.read_manifest(package)["gates"]["verdicts"]
    assert ("matrix", False) in [(gate["gate"], gate["passed"]) for gate in verdicts]


def test_advisory_reports_the_same_sentence_and_refuses_nothing(
        conn, forge_root, tmp_path, image, model_server, monkeypatch, events):
    outcome, package, _, attempts = _run(
        conn, forge_root, tmp_path, model_server, _files(UNPROVEN, IMPL_BOTH),
        mode="advisory", monkeypatch=monkeypatch)

    assert outcome == "reviewing"
    assert all(row["outcome"] == "pass" for row in attempts)
    advised = [fields for _component, kind, fields in events
               if kind == "scheduler.advisory" and fields["gate"] == "matrix"]
    assert [fields["passed"] for fields in advised] == [False, False]
    assert "passes on an implementation that does nothing" in advised[0]["problems"][0]
    held = evidence.read_manifest(package)["tests"]["matrix"]
    assert held["mode"] == "advisory"
    assert held["summary"]["problems"] == 1


def test_off_builds_no_matrix_and_says_so(conn, forge_root, tmp_path, image,
                                          model_server, monkeypatch, events):
    outcome, package, forge, _ = _run(
        conn, forge_root, tmp_path, model_server, _files(UNPROVEN, IMPL_BOTH),
        mode="off", monkeypatch=monkeypatch)

    assert outcome == "reviewing"
    assert evidence.read_manifest(package)["tests"]["matrix"] is None
    assert "Red/green matrix" not in forge.created[0]["body"]
    assert [fields["gate"] for _component, kind, fields in events
            if kind == "scheduler.gate_skipped"].count("matrix") == 2


def test_verify_rebuilds_the_matrix_and_runs_the_base_again(
        conn, forge_root, tmp_path, image, model_server):
    _, package, _, _ = _run(conn, forge_root, tmp_path, model_server, _files(PROVEN))
    manifest = evidence.read_manifest(package)
    remote = forge_root / OWNER / f"{REPO_NAME}.git"

    points = {point.name: point for point in verify.verify(
        package, repo=remote, root=manifest["chain"]["root"])}

    assert points["matrix"].verdict == verify.CONFIRMED
    assert "1 tests" in points["matrix"].detail
    assert points["stubbed run"].verdict == verify.CONFIRMED
    assert verify.overall(points.values()) == verify.CONFIRMED


def _as_sealed_before_the_red_rule(held) -> None:
    """A matrix as a package sealed while only an assertion was red holds it:
    no word of its rule, and `error` where a crash is."""
    del held["crash_is_red"]
    for row in held["rows"]:
        for run in ("red", "stubbed"):
            if row[run] == "crashed":
                row[run] = "error"


def test_verify_reads_a_package_sealed_under_the_rule_before_by_that_rule(
        conn, forge_root, tmp_path, image, model_server):
    """A recorded verdict stays verifiable: the package of a Task judged when
    only an assertion was red is rebuilt and read by that rule."""
    from test_evidence_carry import _reseal

    _, package, _, _ = _run(conn, forge_root, tmp_path, model_server, _files(PROVEN))
    manifest = evidence.read_manifest(package)
    _as_sealed_before_the_red_rule(manifest["tests"]["matrix"])
    assert manifest["tests"]["matrix"]["rows"][0]["red"] == "error"
    _reseal(package, manifest)
    remote = forge_root / OWNER / f"{REPO_NAME}.git"

    points = {point.name: point for point in verify.verify(
        package, repo=remote, rerun=False)}

    assert points["matrix"].verdict == verify.CONFIRMED, points["matrix"].detail


def test_a_package_cannot_claim_the_rule_it_was_not_read_by(
        conn, forge_root, tmp_path, image, model_server):
    """Rows of the red rule without its word, and the word without its rows,
    are not the matrix the stored reports give — where a cell is `crashed`,
    which is where the two rules write different rows. A package with no
    `crashed` cell rebuilds the same under both; its marker is kept by the
    seal (the manifest's hash in the chain, the root the pull request names),
    which this test does not reach: it reseals what it forges."""
    from test_evidence_carry import _reseal

    _, package, _, _ = _run(conn, forge_root, tmp_path, model_server, _files(PROVEN))
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    manifest = evidence.read_manifest(package)
    for forge in ("drop the word", "keep the word"):
        forged = json.loads(json.dumps(manifest))
        held = forged["tests"]["matrix"]
        if forge == "drop the word":
            del held["crash_is_red"]
        else:
            _as_sealed_before_the_red_rule(held)
            held["crash_is_red"] = True
        _reseal(package, forged)

        points = {point.name: point for point in verify.verify(
            package, repo=remote, rerun=False)}

        assert points["matrix"].verdict == verify.REFUTED, forge


# A test with a mistake of its own: it calls a function nobody defines. It is
# collected and crashes before the implementation exists — which is red — and
# crashes with the same words once the implementation is there.
BROKEN = PROVEN + ("\n\ndef test_add_twice():\n"
                   "    import add\n"
                   "    assert add_twice(1, 2) == 6\n")
SAME_WAY = ("this test fails the same way with and without the implementation;"
            " the test itself may be wrong")


def test_a_test_that_fails_the_same_way_with_and_without_the_implementation_is_named(
        conn, forge_root, tmp_path, image, model_server):
    """A broken test passes the test gate now and is found at the green gate:
    the Failure Report says so in one sentence, and the verdict is the gate's."""
    outcome, _, forge, attempts = _run(conn, forge_root, tmp_path, model_server,
                                       _files(BROKEN))

    assert outcome == "failed"
    assert [(row["stage"], row["outcome"]) for row in attempts][0] == ("test", "pass")
    refused = [row for row in attempts if row["stage"] == "implementation"]
    assert refused and all(row["outcome"] == "fail" for row in refused)
    assert all(row["reason"].startswith("green: ") for row in refused)
    assert f"tests.test_add::test_add_twice: {SAME_WAY}" in refused[0]["failure_report"]
    assert "tests.test_add::test_add:" not in refused[0]["failure_report"]
    assert f"tests.test_add::test_add_twice: {SAME_WAY}" in forge.created[0]["body"]


def _report(**ends) -> bytes:
    """A JUnit report of ``tests.test_x``: a message per failing test, or
    ``None`` for one that passed."""
    cases = "".join(
        f'<testcase classname="tests.test_x" name="{name}">'
        + ("" if said is None else f'<failure message="{said}">trace</failure>')
        + "</testcase>" for name, said in ends.items())
    return f"<testsuite>{cases}</testsuite>".encode()


def test_a_test_the_cross_check_appended_is_never_said_to_fail_alike():
    """Its red run was made with the implementation there, on the cross-check
    commit: failing as it did there is what the round after it is for, not a
    sign the test is wrong. A test of the test Stage that fails alike is still
    named."""
    from types import SimpleNamespace

    from agentctl import gates, junit

    red = junit.details(_report(k1="NameError: name 'x' is not defined"))
    cross = junit.details(_report(k1="NameError: name 'x' is not defined",
                                  k4_sign="assert '-3' == '3'"))
    facts = SimpleNamespace(matrix={
        "red": red, "stubbed": None, "base": {},
        "told": {"changed": [], "renamed": {}, "removable": []},
        "cross": {"added": ["tests.test_x::k4_sign"], "details": cross}})
    green = _report(k1="NameError: name 'x' is not defined",
                    k4_sign="assert '-3' == '3'")
    run = gates.AcceptanceRun(1, junit.parse(green), "", green)

    assert carry._failing_alike(facts, run) == ["tests.test_x::k1"]


def test_a_hint_that_fails_says_nothing_and_raises_nothing(monkeypatch):
    """Whatever the hint meets, it is a hint: it answers no test."""
    from types import SimpleNamespace

    from agentctl import gates, junit

    green = _report(k1="NameError: name 'x' is not defined")
    run = gates.AcceptanceRun(1, junit.parse(green), "", green)
    # Facts the hint cannot read: no record of what the Task did to its tests.
    torn = SimpleNamespace(matrix={"red": junit.details(green)})
    assert carry._failing_alike(torn, run) == []

    def broken(rows, green):
        raise RuntimeError("the hint broke")
    monkeypatch.setattr(carry.matrix, "failing_alike", broken)
    facts = SimpleNamespace(matrix={
        "red": junit.details(green), "stubbed": None, "base": {},
        "told": {"changed": [], "renamed": {}, "removable": []}})
    assert carry._failing_alike(facts, run) == []


def test_a_hint_that_fails_leaves_the_verdict_and_the_failure_report_as_they_are(
        conn, forge_root, tmp_path, image, model_server, monkeypatch):
    def broken(rows, green):
        raise RuntimeError("the hint broke")
    monkeypatch.setattr(carry.matrix, "failing_alike", broken)

    outcome, _, forge, attempts = _run(conn, forge_root, tmp_path, model_server,
                                       _files(BROKEN))

    assert outcome == "failed"
    refused = [row for row in attempts if row["stage"] == "implementation"]
    assert refused and all(row["reason"].startswith("green: ") for row in refused)
    assert refused[0]["failure_report"].startswith("gate: green\ndetail: ")
    assert SAME_WAY not in refused[0]["failure_report"]
    assert SAME_WAY not in forge.created[0]["body"]


def test_a_green_gate_that_fails_otherwise_says_nothing_of_the_kind(
        conn, forge_root, tmp_path, image, model_server):
    """The implementation is wrong, not the test: it fails another way."""
    wrong = IMPL_SOURCE.replace("return a + b", "return a - b")
    assert wrong != IMPL_SOURCE
    outcome, _, forge, attempts = _run(conn, forge_root, tmp_path, model_server,
                                       _files(PROVEN, wrong))

    assert outcome == "failed"
    refused = [row for row in attempts if row["stage"] == "implementation"]
    assert refused and refused[0]["reason"].startswith("green: ")
    assert SAME_WAY not in refused[0]["failure_report"]
    assert SAME_WAY not in forge.created[0]["body"]


def test_a_forged_matrix_row_is_refuted(conn, forge_root, tmp_path, image,
                                        model_server):
    from test_evidence_carry import _reseal

    _, package, _, _ = _run(conn, forge_root, tmp_path, model_server, _files(PROVEN))
    manifest = evidence.read_manifest(package)
    manifest["tests"]["matrix"]["rows"][0]["red"] = "assertion"
    manifest["tests"]["matrix"]["rows"][0]["stubbed"] = None
    _reseal(package, manifest)
    remote = forge_root / OWNER / f"{REPO_NAME}.git"

    points = {point.name: point for point in verify.verify(
        package, repo=remote, rerun=False)}

    assert points["matrix"].verdict == verify.REFUTED


# --- flaky: the green run, made again ---------------------------------------------

def test_the_green_run_is_repeated_and_every_report_is_kept(
        conn, forge_root, tmp_path, image, model_server):
    outcome, package, _, _ = _run(conn, forge_root, tmp_path, model_server,
                                  _files(PROVEN))

    assert outcome == "reviewing"
    manifest = evidence.read_manifest(package)
    repeats = manifest["tests"]["repeats"]
    assert repeats["runs"] == 3
    assert [report["summary"]["tests"] for report in repeats["reports"]] == [1, 1]
    assert ("flaky", True) in [(gate["gate"], gate["passed"])
                               for gate in manifest["gates"]["verdicts"]]


def test_a_test_that_does_not_repeat_itself_is_refused_as_flaky(
        conn, forge_root, tmp_path, image, model_server, monkeypatch):
    """The second green run ends differently from the first. The run is real;
    its report is swapped on the way back, because a test that is flaky on
    purpose is flaky in this suite too."""
    from agentctl import gates, junit

    real = gates.run_acceptance
    green = []

    def sometimes(tree, command, **kwargs):
        result = real(tree, command, **kwargs)
        if result.exit_code == 0:
            green.append(result)
            if len(green) == 2:
                failing = re.sub(
                    rb"<testcase ([^>]*?)\s*/>",
                    rb"<testcase \1><failure message='assert 0'/></testcase>",
                    result.report, count=1)
                assert failing != result.report
                return gates.AcceptanceRun(1, junit.parse(failing), result.output,
                                           failing)
        return result

    monkeypatch.setattr(carry.gates, "run_acceptance", sometimes)
    outcome, package, forge, attempts = _run(conn, forge_root, tmp_path, model_server,
                                             _files(PROVEN))

    # The attempt is refused with a reason of its own, and the retry — whose
    # runs all agree — carries the Task on.
    refused = [row for row in attempts if row["outcome"] == "fail"]
    assert [(row["stage"], row["reason"].split(":")[0]) for row in refused] == [
        ("implementation", "flaky")]
    assert ("tests.test_add::test_add ended passed, failure, passed in 3 runs"
            in refused[0]["reason"])
    assert "test_add ended passed, failure, passed" in refused[0]["failure_report"]
    assert outcome == "reviewing"


# --- criteria: a test per acceptance criterion ------------------------------------

BODY = stages.render_body("Add a function.", ["adds two numbers",
                                              "adds negative numbers"])
TRACED = ("def test_k1_adds():\n"
          "    import add\n"
          "    assert add.add(1, 2) == 3\n"
          "\n\ndef test_k2_adds_negative():\n"
          "    import add\n"
          "    assert add.add(-1, -2) == -3\n")


def _with_criteria(conn, task_id=1) -> None:
    conn.execute("UPDATE tasks SET body = %s WHERE id = %s", (BODY, task_id))
    conn.commit()


def _run_with_body(conn, forge_root, tmp_path, model_server, files):
    project_id = _project(conn)
    task_id = _task(conn)
    _with_criteria(conn, task_id)
    project = _project_row(conn, project_id)
    _, url = model_server(files)
    forge = FakeForgejo()
    claim = _claim(conn, project_id)
    outcome = carry.carry(conn, claim, project, _deps(forge_root, tmp_path, url, forge))
    return (outcome, evidence.package_dir(project_id, task_id, claim.epoch), forge,
            _attempts(conn, task_id, claim.epoch))


def test_every_criterion_is_traced_to_the_tests_that_name_it(
        conn, forge_root, tmp_path, image, model_server):
    outcome, package, forge, _ = _run_with_body(conn, forge_root, tmp_path,
                                                model_server, _files(TRACED))

    assert outcome == "reviewing"
    manifest = evidence.read_manifest(package)
    traced = manifest["tests"]["criteria"]
    assert traced["criteria"] == {
        "K1": {"text": "adds two numbers", "tests": ["tests.test_add::test_k1_adds"]},
        "K2": {"text": "adds negative numbers",
               "tests": ["tests.test_add::test_k2_adds_negative"]}}
    body = forge.created[0]["body"]
    assert "Acceptance criteria — 2 of 2 with a test" in body
    assert "| K2 | adds negative numbers | `tests.test_add::test_k2_adds_negative` |" in body
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    points = {point.name: point for point in verify.verify(
        package, repo=remote, root=manifest["chain"]["root"], rerun=False)}
    assert points["criteria"].verdict == verify.CONFIRMED


def test_a_criterion_without_a_test_refuses_the_test_attempt(
        conn, forge_root, tmp_path, image, model_server):
    """The Worker tested K1 and something the Task never asked for."""
    tests = TRACED.replace("test_k2_adds_negative", "test_k7_adds_negative")
    outcome, _, _, attempts = _run_with_body(conn, forge_root, tmp_path,
                                             model_server, _files(tests))

    assert outcome == "failed"
    assert attempts[0]["reason"].startswith("criteria: ")
    assert "criterion K2 (adds negative numbers) has no test" in attempts[0]["reason"]
    assert "test_k7_adds_negative names K7" in attempts[0]["failure_report"]


def test_a_package_refused_at_the_matrix_names_the_red_report_its_trace_came_from(
        conn, forge_root, tmp_path, image, model_server):
    """Found in the night trial: every criterion had its test, the matrix
    refused the attempt, and the package held the criteria trace but no red
    report — so `verify`, building the trace again from nothing, refuted it.
    The red report of the refused attempt is named beside its trace."""
    tests = TRACED + ("\n\ndef test_k2_nothing_is_negative():\n"
                      "    import add\n"
                      "    assert not add.is_negative(1)\n")
    outcome, package, _, attempts = _run_with_body(
        conn, forge_root, tmp_path, model_server,
        _files(tests, IMPL_BOTH))

    assert outcome == "failed"
    assert attempts[-1]["reason"].startswith("matrix: ")
    manifest = evidence.read_manifest(package)
    # The matrix is read before the criteria now, so a refused attempt may
    # leave no trace at all; a trace it leaves comes with its red report.
    if manifest["tests"]["criteria"] is not None:
        assert manifest["tests"]["red"] is not None
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    points = {point.name: point for point in verify.verify(
        package, repo=remote, root=manifest["chain"]["root"], rerun=False)}
    if "criteria" in points:
        assert points["criteria"].verdict == verify.CONFIRMED
    # `_with_criteria` rewrites the body after the fixture's approval, which
    # `approval` rightly refutes; every other point holds.
    assert not [point for point in points.values()
                if point.verdict == verify.REFUTED and point.name != "approval"]


IDIOMATIC_TRACED = ("from add import add\n"
                    "\n\ndef test_k1_adds():\n"
                    "    assert add(1, 2) == 3\n"
                    "\n\ndef test_k2_adds_negative():\n"
                    "    assert add(-1, -2) == -3\n")


def test_criteria_are_traced_through_a_file_only_the_stubbed_run_collected(
        conn, forge_root, tmp_path, image, model_server):
    """Found in the acceptance run of the idiomatic briefing: a new module's
    test file imports it at the top, the plain red run collects nothing, and
    every criterion was "without a test". The trace reads the stubbed run too."""
    outcome, package, forge, attempts = _run_with_body(
        conn, forge_root, tmp_path, model_server, _files(IDIOMATIC_TRACED))

    assert outcome == "reviewing", attempts[0]["reason"]
    traced = evidence.read_manifest(package)["tests"]["criteria"]
    assert traced["criteria"]["K1"]["tests"] == ["tests.test_add::test_k1_adds"]
    assert traced["criteria"]["K2"]["tests"] == ["tests.test_add::test_k2_adds_negative"]
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    manifest = evidence.read_manifest(package)
    points = {point.name: point for point in verify.verify(
        package, repo=remote, root=manifest["chain"]["root"], rerun=False)}
    assert points["criteria"].verdict == verify.CONFIRMED, points["criteria"].detail


# The case is a value the implementation computes, and pytest names a case by
# its value: `3` once `add` exists, `total0` while the stub's result stands in
# for it. The green run holds another test than the stubbed run, and the matrix
# refuses every implementation attempt.
RENAMED_BY_GREEN = ("import pytest\n"
                    "from add import add\n"
                    "\n\ndef test_k1_adds():\n"
                    "    assert add(1, 2) == 3\n"
                    "\n\n@pytest.mark.parametrize(\"total\", [add(1, 2)])\n"
                    "def test_k2_is_a_whole_number(total):\n"
                    "    assert isinstance(total, int)\n")


def test_a_trace_read_through_the_stubbed_run_is_confirmed_when_no_matrix_was_kept(
        conn, forge_root, tmp_path, image, model_server):
    """Found in the BMD comparison run (Task 96, its second Execution): the
    red run collected nothing, the trace read the stubbed run, and both
    implementation attempts were refused at the matrix — so the package kept
    no matrix, the only thing that had named the stubbed report, and `verify`
    traced the red run alone and refuted the trace. The trace names its own
    reports now (tests/test_verify_criteria.py holds the package itself)."""
    outcome, package, _, attempts = _run_with_body(
        conn, forge_root, tmp_path, model_server, _files(RENAMED_BY_GREEN))

    assert outcome == "failed"
    assert [(row["stage"], row["outcome"]) for row in attempts][0] == ("test", "pass")
    assert attempts[-1]["reason"].startswith("matrix: ")
    assert ("test_k2_is_a_whole_number holds the same tests under other names:"
            " total0 in the stubbed run, 3 in the green run") in attempts[-1]["reason"]
    manifest = evidence.read_manifest(package)
    assert manifest["tests"]["matrix"] is None
    assert manifest["tests"]["red"]["summary"]["errors"] == 1
    traced = manifest["tests"]["criteria"]
    assert traced["criteria"]["K2"]["tests"] == [
        "tests.test_add::test_k2_is_a_whole_number[total0]"]
    assert traced["reports"]["red"] == manifest["tests"]["red"]
    assert traced["reports"]["stubbed"]["file"].endswith("-stubbed.xml")
    assert traced["reports"]["base"]["file"] == "junit/base.xml"
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    points = {point.name: point for point in verify.verify(
        package, repo=remote, root=manifest["chain"]["root"], rerun=False)}
    assert points["criteria"].verdict == verify.CONFIRMED, points["criteria"].detail
    # `_with_criteria` rewrites the body after the fixture's approval, which
    # `approval` rightly refutes; every other point holds.
    assert not [point for point in points.values()
                if point.verdict == verify.REFUTED and point.name != "approval"]


def test_a_task_whose_criteria_carry_no_ids_is_not_traced(
        conn, forge_root, tmp_path, image, model_server, events):
    outcome, package, _, _ = _run(conn, forge_root, tmp_path, model_server,
                                  _files(PROVEN))

    assert outcome == "reviewing"
    assert evidence.read_manifest(package)["tests"]["criteria"] is None
    assert ("criteria", "(the Task's criteria carry no ids)") in [
        (fields["gate"], fields["setting"]) for _component, kind, fields in events
        if kind == "scheduler.gate_skipped"]


# Task 96 of the bmd comparison of 2026-12-13 (attempts 257 and 258): a test
# parametrized over the functions it tests. pytest names each case after the
# function's `__name__`; the stub had none, so the stubbed run's cases were
# `funktion0`, … and the green run's `betrag`, …, and a green implementation
# was refused twice. Now the stub carries the name it was imported by.
OVER_FUNCTIONS = ("import pytest\n"
                  "from add import add, add_twice\n"
                  "\n\n@pytest.mark.parametrize(\"function\", [add, add_twice])\n"
                  "def test_adds_two_and_two(function):\n"
                  "    assert function(2, 2) in (4, 8)\n")
IMPL_TWICE = IMPL_SOURCE + "\n\ndef add_twice(a, b):\n    return 2 * (a + b)\n"


def test_a_test_parametrized_over_functions_is_named_alike_in_both_runs(
        conn, forge_root, tmp_path, image, model_server):
    outcome, package, forge, attempts = _run(conn, forge_root, tmp_path, model_server,
                                             _files(OVER_FUNCTIONS, IMPL_TWICE))

    assert outcome == "reviewing", attempts[-1]
    assert [(row["stage"], row["outcome"]) for row in attempts][:2] == [
        ("test", "pass"), ("implementation", "pass")]
    held = evidence.read_manifest(package)["tests"]["matrix"]
    assert [(row["test"], row["red"], row["stubbed"], row["green"])
            for row in held["rows"]] == [
        ("tests.test_add::test_adds_two_and_two[add]", "missing", "assertion", "passed"),
        ("tests.test_add::test_adds_two_and_two[add_twice]", "missing", "assertion",
         "passed")]
    assert held["summary"]["problems"] == 0
