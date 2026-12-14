"""tests/test_verify_criteria.py — `verify` reads the criteria trace from the
reports the Scheduler read it from, in every package, a refused one included.

The fixture is Task 96's second Execution from the BMD comparison run
(``compare-bmd-v2-2026-12-13``, package ``p113/t96-e2``), trimmed to what the
criteria point reads: the manifest's ``tests``, the specification's body and
the three JUnit reports, their failure texts cut to one line. Its test files
import the module at the top, so the plain red run collected nothing (two
collection errors) and the Scheduler traced the ten criteria through the
stubbed run's 71 tests. Both implementation attempts were then refused at the
matrix, so the package kept no matrix — and the matrix was the only place that
named the stubbed report. `verify` traced the red run alone, found no test for
any criterion, and answered "refuted" for a trace the Scheduler had made right.
"""

from __future__ import annotations

import copy
import json
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import criteria, junit, matrix, verify  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "verify_criteria_t96"


@pytest.fixture()
def package(tmp_path):
    copied = tmp_path / "t96-e2"
    shutil.copytree(FIXTURE, copied)
    return copied


def _manifest(package):
    return json.loads((package / "manifest.json").read_text(encoding="utf-8"))


def _point(package, manifest):
    return verify._criteria(package, manifest, manifest["tests"]["criteria"])


def test_the_package_is_the_one_from_the_run():
    """The beleg as it was: refused, no matrix, a red run of two collection
    errors, and a trace of ten criteria over 71 tests."""
    manifest = _manifest(FIXTURE)
    tests = manifest["tests"]
    assert manifest["outcome"] == "refused"
    assert tests["matrix"] is None
    assert tests["red"]["summary"] == {"errors": 2, "failures": 0, "skipped": 0,
                                       "tests": 2}
    traced = tests["criteria"]
    assert "reports" not in traced
    assert len(traced["criteria"]) == 10
    assert sum(len(entry["tests"]) for entry in traced["criteria"].values()) == 71


def test_the_red_run_alone_gives_another_trace_than_the_scheduler_made():
    """Why `verify` refuted it: without the stubbed run not one criterion has
    a test, by either rule `verify` knew."""
    manifest = _manifest(FIXTURE)
    body = json.loads((FIXTURE / "files/spec.json").read_text(encoding="utf-8"))["body"]
    red = junit.details((FIXTURE / "files/junit/attempt-256.xml").read_bytes())
    again = criteria.trace(criteria.of_body(body), red)
    assert not any(entry["tests"] for entry in again["criteria"].values())
    assert again["criteria"] != manifest["tests"]["criteria"]["criteria"]


def test_a_package_refused_before_a_matrix_was_kept_is_confirmed(package):
    point = _point(package, _manifest(package))
    assert point.verdict == verify.CONFIRMED, point.detail
    assert point.detail == "10 criteria, each traced to its tests"


def test_without_its_stubbed_report_the_same_package_is_refuted(package):
    """The stubbed run is what confirms it, not a lenient rule."""
    (package / "files/junit/attempt-256-stubbed.xml").unlink()
    point = _point(package, _manifest(package))
    assert point.verdict == verify.REFUTED
    assert "not the one the specification and the red report give" in point.detail


def test_a_trace_that_moves_a_test_to_another_criterion_is_refuted(package):
    manifest = _manifest(package)
    traced = manifest["tests"]["criteria"]["criteria"]
    traced["K2"]["tests"].append(traced["K1"]["tests"].pop())
    assert _point(package, manifest).verdict == verify.REFUTED


def test_a_trace_that_names_its_reports_is_read_by_those(package):
    """What the Scheduler records now: the trace names the red, stubbed and
    base report it was read from, and `verify` reads exactly those."""
    stored = package / "files" / "junit"
    (stored / "attempt-256-stubbed.xml").rename(stored / "elsewhere.xml")
    manifest = _manifest(package)
    named = copy.deepcopy(manifest)
    named["tests"]["criteria"]["reports"] = {
        "red": manifest["tests"]["red"], "stubbed": {"file": "junit/elsewhere.xml"},
        "base": {"file": "junit/base.xml"}}
    assert _point(package, named).verdict == verify.CONFIRMED

    # A trace that says it read no stubbed run is held to the red run alone.
    named["tests"]["criteria"]["reports"]["stubbed"] = None
    assert _point(package, named).verdict == verify.REFUTED


def test_the_named_reports_make_the_scheduler_trace_again():
    """The same three reports, put together as the Scheduler did."""
    manifest = _manifest(FIXTURE)
    body = json.loads((FIXTURE / "files/spec.json").read_text(encoding="utf-8"))["body"]
    read = lambda name: junit.details((FIXTURE / "files/junit" / name).read_bytes())  # noqa: E731
    again = criteria.trace(
        criteria.of_body(body),
        matrix.collected(read("attempt-256.xml"), read("attempt-256-stubbed.xml")),
        existing=read("base.xml"))
    traced = manifest["tests"]["criteria"]
    assert all(again[key] == traced[key] for key in again)
