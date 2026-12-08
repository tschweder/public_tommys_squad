"""tests/test_gates.py — the gates read the Scheduler's facts.

The unit tests cover the JUnit parser, the path matcher, the frozen-file check
and the verdicts; the Docker tests (skipped unless ``TOMSQUAD_DOCKER == "1"``,
which the check service sets) run the Acceptance Command and the parse check
against a real, sealed Sandbox holding a clean export.

Nothing here asks a model what it did: every verdict below is read from a
report, a tree or a change list the Scheduler itself holds.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import carry, gates, junit, reports, sandbox as sb  # noqa: E402
from _support import image, requires_docker  # noqa: E402,F401

REPO = Path(__file__).resolve().parent.parent

requires_docker = requires_docker

LABELS = {
    "tomsquad.role": "gate",
    "tomsquad.db": "tomsquad_test",
    "tomsquad.task": "42",
    "tomsquad.epoch": "3",
}

# The suite attributes lie on purpose: a report must be counted from its
# <testcase> elements, never from what a suite says about itself.
PYTEST_REPORT = b"""<?xml version="1.0" encoding="utf-8"?>
<testsuites tests="3" failures="7" errors="9" skipped="5">
  <testsuite name="pytest" tests="3" failures="7" errors="9" skipped="5">
    <testcase classname="tests.test_add" name="test_ok" time="0.01"/>
    <testcase classname="tests.test_add" name="test_broken" time="0.02">
      <failure message="assert 1 == 2">traceback</failure>
    </testcase>
    <testcase classname="tests.test_add" name="test_error" time="0.03">
      <error message="ImportError">traceback</error>
    </testcase>
    <testcase classname="tests.test_add" name="test_skip" time="0.0">
      <skipped message="not here"/>
    </testcase>
  </testsuite>
</testsuites>
"""

JEST_REPORT = b"""<testsuite name="jest" tests="99" failures="99">
  <testcase classname="add" name="adds"/>
  <testcase classname="add" name="fails"><failure/></testcase>
</testsuite>"""


# --- the report parser --------------------------------------------------------


def test_parse_counts_testcases_not_suite_attributes():
    summary = junit.parse(PYTEST_REPORT)
    assert (summary.tests, summary.failures, summary.errors, summary.skipped) == (4, 1, 1, 1)


def test_cases_names_every_test_and_how_it_ended():
    """The matrix a proof is read from: one line per test, never a count."""
    assert junit.cases(PYTEST_REPORT) == {
        "tests.test_add::test_ok": "passed",
        "tests.test_add::test_broken": "failure",
        "tests.test_add::test_error": "error",
        "tests.test_add::test_skip": "skipped",
    }


def test_cases_keeps_two_tests_that_share_a_name_apart():
    report = (b'<testsuite><testcase classname="a" name="t"/>'
              b'<testcase classname="a" name="t"><failure/></testcase></testsuite>')
    assert junit.cases(report) == {"a::t": "passed", "a::t#2": "failure"}


def test_cases_refuses_what_parse_refuses():
    with pytest.raises(ValueError):
        junit.cases(b'<!DOCTYPE x><testsuite/>')


def test_parse_reads_a_testsuite_root():
    summary = junit.parse(JEST_REPORT)
    assert (summary.tests, summary.failures) == (2, 1)
    assert (summary.errors, summary.skipped) == (0, 0)


def test_parse_refuses_a_doctype():
    document = (b'<?xml version="1.0"?>'
                b'<!DOCTYPE testsuite [<!ENTITY boom "x">]><testsuite/>')
    with pytest.raises(ValueError):
        junit.parse(document)


def test_parse_refuses_an_entity_declaration():
    with pytest.raises(ValueError):
        junit.parse(b'<!ENTITY boom "x"><testsuite/>')


def test_parse_refuses_malformed_xml():
    with pytest.raises(ValueError):
        junit.parse(b"<testsuites><testsuite>")


def test_parse_refuses_another_root():
    with pytest.raises(ValueError):
        junit.parse(b"<coverage/>")


def test_parse_refuses_a_report_past_five_megabytes():
    with pytest.raises(ValueError):
        junit.parse(b"<testsuites>" + b" " * 5_000_000 + b"</testsuites>")


# --- the path matcher ---------------------------------------------------------


@pytest.mark.parametrize("path,pattern,expected", [
    ("conftest.py", "**/conftest.py", True),
    ("a/b/conftest.py", "**/conftest.py", True),
    ("tests/test_add.py", "tests/", True),
    ("testsuite/test_add.py", "tests/", False),
    ("src/add.py", "src/*.py", True),
    ("pytest.ini", "pytest.ini", True),
    ("sub/pytest.ini", "pytest.ini", False),
    ("sub/pytest.ini", "**/pytest.ini", True),
])
def test_matches(path, pattern, expected):
    assert gates.matches(path, pattern) is expected


# --- the change list ----------------------------------------------------------


def test_check_paths_accepts_an_allowed_change():
    gates.check_paths([("A", "tests/test_add.py"), ("M", "tests/conftest.py")],
                      ["tests/"])


def test_check_paths_refuses_a_path_outside_the_allowed_ones():
    with pytest.raises(gates.StageFailure) as caught:
        gates.check_paths([("A", "add.py")], ["tests/"])
    assert caught.value.facts["gate"] == "paths"
    assert caught.value.facts["detail"] == "add.py"


def test_check_paths_refuses_a_protected_path_inside_the_allowed_ones():
    with pytest.raises(gates.StageFailure) as caught:
        gates.check_paths([("M", "pytest.ini")], ["**"], protected=["pytest.ini"])
    assert caught.value.facts["gate"] == "protected"
    assert caught.value.facts["detail"] == "pytest.ini"


# --- the frozen set -----------------------------------------------------------


def _frozen(tmp_path, name="a.py", content="x = 1\n"):
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return {name: hashlib.sha256(path.read_bytes()).hexdigest()}


def test_check_frozen_accepts_an_intact_file(tmp_path):
    gates.check_frozen(tmp_path, _frozen(tmp_path))


def test_check_frozen_refuses_a_changed_file(tmp_path):
    frozen = _frozen(tmp_path)
    (tmp_path / "a.py").write_text("x = 2\n", encoding="utf-8")
    with pytest.raises(gates.StageFailure) as caught:
        gates.check_frozen(tmp_path, frozen)
    assert caught.value.facts["gate"] == "frozen"
    assert caught.value.facts["detail"] == "a.py"


def test_check_frozen_refuses_a_deleted_file(tmp_path):
    with pytest.raises(gates.StageFailure) as caught:
        gates.check_frozen(tmp_path, {"gone.py": "0" * 64})
    assert caught.value.facts["gate"] == "frozen"


# --- the verdicts -------------------------------------------------------------


def _run(*, exit_code=0, tests=0, failures=0, errors=0, skipped=0, report=True):
    summary = junit.JUnitSummary(tests, failures, errors, skipped) if report else None
    return gates.AcceptanceRun(exit_code, summary, "acceptance output")


def test_verdict_red_refuses_a_missing_report():
    with pytest.raises(gates.StageFailure) as caught:
        gates.verdict_red(_run(exit_code=1, report=False))
    assert caught.value.facts["gate"] == "red"


def test_verdict_red_refuses_a_run_with_no_tests():
    with pytest.raises(gates.StageFailure) as caught:
        gates.verdict_red(_run(exit_code=1))
    assert caught.value.facts["gate"] == "red"


def test_verdict_red_refuses_a_run_where_everything_passed():
    with pytest.raises(gates.StageFailure) as caught:
        gates.verdict_red(_run(tests=3))
    assert caught.value.facts["gate"] == "red"


def test_verdict_red_accepts_one_failure():
    assert gates.verdict_red(_run(exit_code=1, tests=2, failures=1)) is True


def test_verdict_red_accepts_one_error():
    # the exit code is not consulted: the report is the evidence
    assert gates.verdict_red(_run(exit_code=0, tests=2, errors=1)) is True


def test_verdict_green_refuses_a_non_zero_exit():
    with pytest.raises(gates.StageFailure) as caught:
        gates.verdict_green(_run(exit_code=1, tests=2), 2)
    assert caught.value.facts["gate"] == "green"


def test_verdict_green_refuses_a_failing_test():
    with pytest.raises(gates.StageFailure) as caught:
        gates.verdict_green(_run(tests=2, failures=1), 1)
    assert caught.value.facts["gate"] == "green"


def test_verdict_green_refuses_fewer_tests_than_the_red_run():
    with pytest.raises(gates.StageFailure) as caught:
        gates.verdict_green(_run(tests=1), 3)
    assert caught.value.facts["gate"] == "green"
    assert "fewer tests" in str(caught.value)


def test_verdict_green_refuses_a_missing_report():
    with pytest.raises(gates.StageFailure) as caught:
        gates.verdict_green(_run(tests=2, report=False), 1)
    assert caught.value.facts["gate"] == "green"


def test_verdict_green_accepts_a_clean_run():
    assert gates.verdict_green(_run(tests=3), 2) is True


# --- the report Stage ---------------------------------------------------------


def test_check_report_refuses_a_modified_tracked_file():
    with pytest.raises(gates.StageFailure) as caught:
        gates.check_report([("M", "add.py")])
    assert caught.value.facts["gate"] == "report"


def test_check_report_refuses_a_deleted_tracked_file():
    with pytest.raises(gates.StageFailure) as caught:
        gates.check_report([("D", "add.py")])
    assert caught.value.facts["gate"] == "report"


def test_check_report_accepts_an_added_file():
    gates.check_report([("A", "sorry/reports/7.md")])


# --- against a real daemon ----------------------------------------------------


def _tree(tmp_path, content, name="tests/test_add.py"):
    """A clean export: one file at a relative path, nothing else."""
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return tmp_path


ACCEPTANCE = "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT tests"


def _gate_containers(marker: str) -> set:
    """Every gate Sandbox the daemon still holds for this test, by name.

    Scoped by the test's own label: the suite runs in parallel and
    other tests' gates come and go on the same daemon meanwhile."""
    proc = subprocess.run(["docker", "ps", "-a", "--filter", f"label=tomsquad.test={marker}",
                           "--format", "{{.Names}}"],
                          capture_output=True, text=True, timeout=60, check=True)
    return {name for name in proc.stdout.split() if name.startswith("tsq-gate-")}


@requires_docker
def test_run_acceptance_reads_a_failing_report(image, tmp_path):
    tree = _tree(tmp_path, "def test_broken():\n    assert 1 == 2\n")
    run = gates.run_acceptance(tree, ACCEPTANCE, image=image, labels=LABELS, timeout=300)
    assert run.exit_code != 0
    assert run.junit is not None
    assert (run.junit.tests, run.junit.failures, run.junit.errors) == (1, 1, 0)
    assert gates.verdict_red(run) is True
    # The report itself is kept, byte for byte: the Evidence Package holds it.
    assert junit.parse(run.report) == run.junit
    assert list(junit.cases(run.report).values()) == ["failure"]


@requires_docker
def test_run_acceptance_reads_a_passing_report(image, tmp_path):
    tree = _tree(tmp_path, "def test_ok():\n    assert 1 == 1\n")
    run = gates.run_acceptance(tree, ACCEPTANCE, image=image, labels=LABELS, timeout=300)
    assert run.exit_code == 0
    assert run.junit is not None
    assert (run.junit.tests, run.junit.failures, run.junit.errors) == (1, 0, 0)
    assert gates.verdict_green(run, 1) is True


@requires_docker
def test_run_acceptance_says_when_there_is_no_report(image, tmp_path):
    tree = _tree(tmp_path, "def test_ok():\n    assert True\n")
    run = gates.run_acceptance(tree, "true", image=image, labels=LABELS, timeout=120)
    assert run.junit is None
    assert run.report is None
    assert "no JUnit report" in run.output


@requires_docker
def test_check_parse_refuses_a_file_that_does_not_parse(image, tmp_path):
    tree = _tree(tmp_path, "def broken(:\n", name="broken.py")
    with pytest.raises(gates.StageFailure) as caught:
        gates.check_parse(tree, ["broken.py"], image=image, labels=LABELS)
    assert caught.value.facts["gate"] == "parse"
    assert caught.value.facts["detail"] == "broken.py"


@requires_docker
def test_check_parse_accepts_a_parsing_file_and_skips_the_rest(image, tmp_path):
    tree = _tree(tmp_path, "def ok():\n    return 1\n", name="ok.py")
    gates.check_parse(tree, ["ok.py", "README.md"], image=image, labels=LABELS)


@requires_docker
def test_a_gate_sandbox_is_destroyed_even_when_the_gate_fails(image, tmp_path):
    tree = _tree(tmp_path, "def broken(:\n", name="broken.py")
    marker = uuid.uuid4().hex
    labels = dict(LABELS, **{"tomsquad.test": marker})
    with pytest.raises(gates.StageFailure):
        gates.check_parse(tree, ["broken.py"], image=image, labels=labels)
    assert _gate_containers(marker) == set()


# --- the acceptance lifecycle is bounded --------------------------------------


def _answers_within(seconds, call):
    """Run `call`, or fail after `seconds` instead of hanging.

    The defect guarded against is an unbounded block, so a test that simply called
    `run_acceptance` over a FIFO would hang the suite rather than fail it — and a
    hang is not an assertion. This turns it into the failure it is.
    """
    box: dict = {}

    def run() -> None:
        try:
            box["value"] = call()
        except BaseException as error:  # noqa: BLE001 — re-raised for the caller
            box["error"] = error

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), f"it did not answer within {seconds}s"
    if "error" in box:
        raise box["error"]
    return box["value"]


@requires_docker
def test_run_acceptance_refuses_a_fifo_at_the_report_path(image, tmp_path):
    """A Worker-written FIFO must not hold the gate open.

    The command exits zero having left a FIFO where the report belongs, and the
    path is written by the code under judgment. The report is refused by name
    inside the gate's lifecycle, the caller's deadline is honoured, and the
    Sandbox is destroyed on that path like every other.
    """
    tree = _tree(tmp_path, "def test_ok():\n    assert True\n")
    marker = uuid.uuid4().hex
    labels = dict(LABELS, **{"tomsquad.test": marker})
    timeout = 60

    started = time.monotonic()
    run = _answers_within(45, lambda: gates.run_acceptance(
        tree, "mkfifo /tmp/tomsquad/junit.xml", image=image, labels=labels,
        timeout=timeout))
    elapsed = time.monotonic() - started

    assert run.exit_code == 0
    assert run.junit is None
    assert "refused" in run.output, run.output
    assert "junit.xml" in run.output, run.output
    assert "fifo" in run.output, run.output
    assert elapsed < timeout, f"the caller's deadline must be honoured ({elapsed:.1f}s)"
    assert _gate_containers(marker) == set()


@requires_docker
def test_run_acceptance_is_bounded_when_the_command_never_exits(image, tmp_path):
    """The whole lifecycle — run, read, destroy — has a bound at every step.

    A command that never exits is killed by the Acceptance Timeout, and the FIFO
    it left behind is refused straight after. The gate's own bound is the
    caller's timeout plus the report read's; today the read that follows blocks
    for ever, which is exactly what the bound exists to prevent.
    """
    tree = _tree(tmp_path, "def test_ok():\n    assert True\n")
    marker = uuid.uuid4().hex
    labels = dict(LABELS, **{"tomsquad.test": marker})
    timeout = 20

    started = time.monotonic()
    run = _answers_within(timeout + gates.REPORT_READ_TIMEOUT + 15,
                          lambda: gates.run_acceptance(
                              tree, "mkfifo /tmp/tomsquad/junit.xml && sleep 300",
                              image=image, labels=labels, timeout=timeout))
    elapsed = time.monotonic() - started

    assert run.exit_code != 0            # the command was killed at its own timeout
    assert run.junit is None
    assert "refused" in run.output, run.output
    assert elapsed < timeout + gates.REPORT_READ_TIMEOUT, \
        f"the gate must not be held past its bound ({elapsed:.1f}s)"
    assert _gate_containers(marker) == set()


@requires_docker
def test_the_acceptance_timeout_path_leaves_no_sandbox_behind(image, tmp_path):
    """On the acceptance timeout path too, the container is gone."""
    tree = _tree(tmp_path, "def test_ok():\n    assert True\n")
    marker = uuid.uuid4().hex
    labels = dict(LABELS, **{"tomsquad.test": marker})

    run = gates.run_acceptance(tree, "sleep 300", image=image, labels=labels, timeout=10)

    assert run.exit_code != 0
    assert run.junit is None
    assert "no JUnit report" in run.output
    assert _gate_containers(marker) == set()


# --- the project's own file cap ------------------------------------------------
#
# A project file may name `max_changed_files`; `sync_projects` copies it into the
# queue, the Scheduler reads it there, and an implementation attempt whose diff
# against its starting commit is larger fails with the gate `size`. Absent or
# null is no limit at all, which is every project that sets none,
# and the test Stage is untouched: a regression test must not eat the budget.
# The refusal is an ordinary failed attempt — no lifecycle state, no
# transition — and its Failure Report names the cap, the count and the
# files, so the draft pull request IS the question the human answers.


def _changes(count):
    """`count` changed paths, as `Checkout.changes()` reports them."""
    return [("A", f"src/file_{index:02d}.py") for index in range(count)]


class _NoCheckout:
    """A checkout the gate must not reach when the size gate refuses first."""

    def __getattr__(self, name):
        raise AssertionError(f"the gate went past the size check (reached {name})")


def _size_facts(conn, project_id, task_id=7):
    """The small slice of ``_Facts`` the gate and the reports read."""
    return SimpleNamespace(
        task={"id": task_id, "title": "add the thing"},
        project=SimpleNamespace(id=project_id),
        plan={"acceptance": ACCEPTANCE, "stages": []},
        correlation={"project": project_id, "task": task_id, "epoch": 1},
        connection=conn, database="tomsquad_test", base="0" * 40,
        runs=[], docs={"enabled": False, "directory": "docs"},
        protected=(), docs_protected=(), snapshot=None)


def _implementation_run(changes):
    """One implementation attempt's position, as ``_Run`` holds it."""
    stage = {"ordinal": 2, "type": "implementation",
             "workers": [{"ordinal": 1, "id": 1, "paths": ["**"]}]}
    run = carry._Run(stage=stage, worker=stage["workers"][0],
                     profile={"name": "implementer"}, attempt_id=1, start="0" * 40)
    run.changes = list(changes)
    return run


def _capped_project(conn, slug, limit):
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, max_changed_files)"
        " VALUES (%s, 'tommy', %s, %s) RETURNING id",
        (slug, f"{slug}-repo", limit)).fetchone()[0]
    conn.commit()
    return project_id


def test_check_size_returns_at_once_without_a_limit():
    """No limit means no limit: 200 files is exactly as before."""
    gates.check_size(_changes(200), None)


def test_check_size_accepts_a_diff_exactly_at_the_limit():
    gates.check_size(_changes(10), 10)


def test_check_size_refuses_a_diff_over_the_limit():
    with pytest.raises(gates.StageFailure) as caught:
        gates.check_size(_changes(14), 10)
    facts = caught.value.facts
    assert facts["gate"] == "size"
    assert facts["limit"] == 10
    assert facts["changed"] == 14
    # one sentence naming the count and the limit
    assert "14" in str(caught.value) and "10" in str(caught.value)


def test_check_size_records_only_the_first_ten_paths():
    with pytest.raises(gates.StageFailure) as caught:
        gates.check_size(_changes(14), 10)
    assert caught.value.facts["paths"] == _changes(10)


def test_the_gate_reads_the_limit_from_the_project_row(conn):
    capped = _capped_project(conn, "capped", 2)
    unlimited = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES ('free', 'tommy', 'free-repo')"
        " RETURNING id").fetchone()[0]
    nulled = _capped_project(conn, "nulled", None)
    assert carry._size_limit(conn, capped) == 2
    assert carry._size_limit(conn, unlimited) is None
    assert carry._size_limit(conn, nulled) is None


def test_the_implementation_gate_applies_the_project_s_size_limit(conn):
    """A capped project's implementation attempt fails with gate `size`."""
    project_id = _capped_project(conn, "capped", 2)
    view = SimpleNamespace(checkout=_NoCheckout(), stage_type="implementation",
                           image=sb.BASE_IMAGE)
    with pytest.raises(gates.StageFailure) as caught:
        carry._judge(conn, view, _size_facts(conn, project_id),
                     _implementation_run(_changes(3)))
    assert caught.value.facts["gate"] == "size"
    assert caught.value.facts["limit"] == 2
    assert caught.value.facts["changed"] == 3


def test_an_attempt_within_the_limit_is_judged_as_before(conn):
    """Under the cap the size gate lets the attempt through untouched."""
    project_id = _capped_project(conn, "capped", 10)
    view = SimpleNamespace(checkout=_NoCheckout(), stage_type="implementation",
                           image=sb.BASE_IMAGE)
    with pytest.raises(AssertionError, match="went past the size check"):
        carry._judge(conn, view, _size_facts(conn, project_id),
                     _implementation_run(_changes(3)))


def test_the_failure_report_names_the_cap_the_count_and_the_ten_files(conn):
    """PART 3: the draft pull request is the question, in the gate's own facts."""
    run = _implementation_run(_changes(14))
    with pytest.raises(gates.StageFailure) as caught:
        gates.check_size(run.changes, 10)
    carry._classify(run, caught.value)
    assert run.gate == "size"

    body = reports.failure_report(carry._failure_facts(_size_facts(conn, 1), run))
    assert "Gate: size" in body
    assert "14" in body and "10" in body          # the count and the cap
    assert "src/file_09.py" in body               # … and the ten files it kept
    assert "src/file_10.py" not in body           # the eleventh is not in the record

