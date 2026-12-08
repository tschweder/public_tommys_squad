"""tests/test_matrix_carry.py — the red/green matrix in a real Task Execution.

``carry()`` as in ``tests/test_carry.py`` — a scripted model, an in-memory forge,
everything else real — and what is asserted is what the Scheduler read test by
test: which tests the Task added, whether each was red *at an assertion*, and
what a test costs that was not.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import carry, evidence, projects, settings, verify  # noqa: E402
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
                             "base": None, "red": "error", "stubbed": "assertion",
                             "green": "passed"}]
    assert held["summary"] == {"new": 1, "existing": 0, "red_by_assertion": 1,
                               "red_by_stub": 1, "green": 1, "problems": 0}
    assert held["stub_paths"] == [IMPL_PATH]
    assert held["stubbed"]["file"].endswith("-stubbed.xml")
    # The pull request shows it.
    body = forge.created[0]["body"]
    assert "Red/green matrix — 1 new tests, 1 red at an assertion" in body
    assert "| `tests.test_add::test_add` | new | — | error → assertion (stubbed) | passed |" in body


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
