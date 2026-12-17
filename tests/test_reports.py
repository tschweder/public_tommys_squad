"""tests/test_reports.py — the Failure and Success Reports.

Both are rendered by the Scheduler from facts it holds. A missing fact reads
`—`, a missing note reads `(none)`, so a Worker that said nothing still leaves
a complete form.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import reports  # noqa: E402

FAILURE_FACTS = {
    "task_id": 7,
    "task_title": "Add the thing",
    "stage": 2,
    "stage_type": "implementation",
    "worker": 1,
    "worker_count": 1,
    "profile": "implementer",
    "attempt": 1,
    "gate": "green",
    "detail": "tests 3 < red 5",
    "exit_code": 1,
    "tests_total": 3,
    "tests_failed": 1,
    "tests_errors": 0,
    "duration": "12.5s",
    "acceptance": "python3 -m pytest -q --junitxml=$TOMSQUAD_JUNIT tests",
    "output": "\n".join(f"line {number}" for number in range(1, 61)),
    "changes": [("M", "add.py"), ("A", "tests/test_add.py")],
    "frozen": {"tests/test_add.py": "a" * 64},
    "note": "I could not make the last test pass.",
}


def test_the_failure_report_renders_every_fact():
    body = reports.failure_report(FAILURE_FACTS)
    for expected in (
        "# Task 7 — Add the thing",
        "Stage: 2 (implementation)",
        "Worker: 1 of 1",
        "Profile: implementer",
        "Attempt: 1",
        "Gate: green",
        "Detail: tests 3 < red 5",
        "Exit code: 1",
        "Tests: 3 total, 1 failed, 0 errors",
        "Duration: 12.5s",
        "Acceptance command: python3 -m pytest -q --junitxml=$TOMSQUAD_JUNIT tests",
        "- M add.py",
        "- A tests/test_add.py",
        f"- tests/test_add.py {'a' * 64}",
        "I could not make the last test pass.",
    ):
        assert expected in body, expected


def test_the_failure_report_keeps_the_last_fifty_lines():
    body = reports.failure_report(FAILURE_FACTS)
    assert "line 60" in body
    assert "line 11" in body       # 60 - 50 = 10, so line 11 is the first kept
    assert "line 10\n" not in body


def test_the_failure_report_reads_missing_facts_as_dash():
    body = reports.failure_report({"task_id": 7, "task_title": "Add the thing"})
    assert "Gate: —" in body
    assert "Tests: — total, — failed, — errors" in body
    assert "Acceptance command: —" in body
    assert body.count("—") >= 8
    # A Worker that said nothing still leaves a complete form.
    assert "Worker's note:" in body


def test_the_failure_report_reads_a_missing_note_as_none():
    facts = dict(FAILURE_FACTS)
    facts["note"] = None
    assert "(none)" in reports.failure_report(facts)


def test_the_success_report_renders_a_row_per_worker():
    body = reports.success_report({
        "task_id": 7,
        "task_title": "Add the thing",
        "acceptance": "python3 -m pytest -q --junitxml=$TOMSQUAD_JUNIT tests",
        "workers": [
            {"stage": 1, "worker": 1, "profile": "testwriter", "attempts": 1,
             "tests": 4, "tokens_in": 1200, "tokens_out": 300, "duration": "9.0s"},
            {"stage": 2, "worker": 1, "profile": "implementer", "attempts": 2,
             "tests": 4, "tokens_in": 2400, "tokens_out": 700, "duration": "14.0s"},
        ],
        "frozen": {"tests/test_add.py": "b" * 64},
        "note": "the acceptance output looks right",
    })
    assert "# Task 7 — Add the thing" in body
    assert "Acceptance command: python3 -m pytest -q --junitxml=$TOMSQUAD_JUNIT tests" in body
    assert "| 1 | 1 | testwriter | 1 | 4 | 1200 | 300 | 9.0s |" in body
    assert "| 2 | 1 | implementer | 2 | 4 | 2400 | 700 | 14.0s |" in body
    assert f"- tests/test_add.py {'b' * 64}" in body
    assert "the acceptance output looks right" in body


def test_the_success_report_reads_missing_facts_as_dash():
    body = reports.success_report({"task_id": 7, "task_title": "Add the thing"})
    assert "Acceptance command: —" in body
    # no Worker facts: the header stands and the rows read as one missing fact
    assert "| Stage | Worker | Profile | Attempts | Tests | Tokens in | Tokens out | Duration |" in body
    assert "\n—\n" in body
    assert "Frozen files:" in body


def test_the_success_report_reads_a_missing_note_as_none():
    body = reports.success_report({"task_id": 7, "task_title": "Add", "note": None})
    assert "(none)" in body


# --- The fact block and the note are labelled apart ----------------------------

FACT_HEADING = "## The Scheduler's facts — verified, not the Worker's word"
NOTE_HEADING = "## The model's words — unverified, they change no verdict"


def test_the_failure_report_labels_its_scheduler_block_and_its_note():
    body = reports.failure_report(FAILURE_FACTS)
    assert body.count(FACT_HEADING) == 1
    assert body.count(NOTE_HEADING) == 1
    assert body.index(FACT_HEADING) < body.index("Gate: green")
    assert body.index(NOTE_HEADING) < body.index("Worker's note:")
    # Every Scheduler fact sits above the note heading, and the note below it.
    assert body.index("Gate: green") < body.index(NOTE_HEADING)
    assert body.index("I could not make the last test pass.") > body.index(NOTE_HEADING)


def test_the_two_labels_name_what_they_hold_and_never_swap():
    body = reports.failure_report(FAILURE_FACTS)
    facts = body[body.index(FACT_HEADING):body.index(NOTE_HEADING)]
    note = body[body.index(NOTE_HEADING):]
    assert "Gate: green" in facts and "Exit code: 1" in facts
    assert "I could not make the last test pass." in note
    assert "I could not make the last test pass." not in facts
    assert "Gate: green" not in note
    assert "Scheduler" in FACT_HEADING and "unverified" in NOTE_HEADING.lower()


def test_the_model_written_text_all_sits_under_the_unverified_label():
    """The reviewer's text and the Worker's note are both model text."""
    body = reports.failure_report(dict(FAILURE_FACTS, review="looks fine"))
    note = body[body.index(NOTE_HEADING):]
    assert "looks fine" in note


def test_the_failure_report_still_renders_on_a_minimal_facts_dict():
    """The template is a .format() template: every literal brace is escaped."""
    body = reports.failure_report({"task_id": 7, "task_title": "Add the thing"})
    assert FACT_HEADING in body and NOTE_HEADING in body
    assert "{" not in body.replace("{{", "").replace("}}", "")


# ---------------------------------------------------------------------------
# The Tests cell says an error, because a red that is an error is not a red
# that is a failed assertion
# ---------------------------------------------------------------------------
#
# A test Stage whose tests cannot be collected — the module they import does not
# exist yet — reports one test, no failure and one error. Printed as
# "1 (0 failed)" that reads as a red step that showed nothing, in the pull
# request's table and in the facts the Reporter is given.


@pytest.mark.parametrize("counts, cell", [
    ((28, 0, 0), "28 (0 failed)"),
    ((5, 2, 0), "5 (2 failed)"),
    ((1, 0, 1), "1 (0 failed, 1 error)"),
    ((5, 2, 3), "5 (2 failed, 3 errors)"),
    ((7, 0, None), "7 (0 failed)"),
    ((None, None, None), "—"),
])
def test_the_tests_cell_names_errors_beside_failures(counts, cell):
    assert reports.tests_cell(*counts) == cell


def test_the_pull_requests_row_carries_the_errors_of_a_collection_error():
    from types import SimpleNamespace

    from agentctl import carry

    run = SimpleNamespace(
        stage={"ordinal": 1, "type": "test", "workers": [{}]},
        worker={"ordinal": 1}, profile={"name": "testwriter"},
        tests=(1, 0, 1, 0), tokens_in=10, tokens_out=5, duration="1.0s")

    assert carry._worker_row(run, 1)["tests"] == "1 (0 failed, 1 error)"


def test_the_reporters_facts_carry_the_errors_too(tmp_path, monkeypatch):
    """`.tomsquad/facts.md` is what the Reporter reads the attempts from."""
    from types import SimpleNamespace

    from agentctl import carry

    class Rows:
        def __init__(self):
            self.sql = ""

        def execute(self, sql, params=()):
            self.sql = sql
            return self

        def fetchall(self):
            # stage no, stage, worker, attempt, outcome, reason, total, failed,
            # errors, tokens in, tokens out
            return [(1, "test", 1, 1, "pass", None, 1, 0, 1, 10, 5),
                    (2, "implementation", 1, 1, "pass", None, 28, 0, 0, 20, 9),
                    (3, "report", 1, 1, "running", None, None, None, None, None, None)]

    connection = Rows()
    monkeypatch.setattr(carry, "_diff_stat", lambda checkout, base: "")
    facts = SimpleNamespace(task={"id": 7, "title": "Add a thing"}, base="abc",
                            plan={"acceptance": "true"}, connection=connection,
                            correlation={"epoch": 1})

    carry._write_facts(tmp_path, facts, checkout=None)

    table = (tmp_path / ".tomsquad" / "facts.md").read_text(encoding="utf-8")
    assert "a.tests_errors" in connection.sql
    assert "| 1 test | 1 | 1 | pass | — | 1 (0 failed, 1 error) | 10 | 5 |" in table
    assert "| 2 implementation | 1 | 1 | pass | — | 28 (0 failed) | 20 | 9 |" in table
    assert "| 3 report | 1 | 1 | running | — | — | — | — |" in table
    # The red run's collection error is expected, and the Reporter is told:
    # seven Reporters of one benchmark reported it as an anomaly.
    assert carry.RED_ERRORS_NOTE in table


def test_the_red_run_note_is_only_written_where_a_red_run_had_errors(tmp_path,
                                                                     monkeypatch):
    from types import SimpleNamespace

    from agentctl import carry

    class Rows:
        def execute(self, sql, params=()):
            return self

        def fetchall(self):
            return [(1, "test", 1, 1, "pass", None, 3, 3, 0, 10, 5),
                    (2, "implementation", 1, 1, "fail", "green: 1 error", 3, 0, 1,
                     20, 9)]

    monkeypatch.setattr(carry, "_diff_stat", lambda checkout, base: "")
    facts = SimpleNamespace(task={"id": 7, "title": "Add a thing"}, base="abc",
                            plan={"acceptance": "true"}, connection=Rows(),
                            correlation={"epoch": 1})

    carry._write_facts(tmp_path, facts, checkout=None)

    table = (tmp_path / ".tomsquad" / "facts.md").read_text(encoding="utf-8")
    assert carry.RED_ERRORS_NOTE not in table


# --- A test that fails the same way with and without the implementation -------


def test_the_failure_report_names_a_test_that_failed_alike_in_one_sentence():
    """A crash before the implementation is red, so a broken test is found at
    the green gate: the Scheduler's facts name it, among themselves."""
    body = reports.failure_report({**FAILURE_FACTS,
                                   "failing_alike": ["tests.test_add::test_twice"]})
    facts, words = body.split(NOTE_HEADING)

    assert ("tests.test_add::test_twice: this test fails the same way with and"
            " without the implementation; the test itself may be wrong") in facts
    assert "itself may be wrong" not in words


def test_without_such_a_test_the_failure_report_reads_as_it_did():
    plain = reports.failure_report(FAILURE_FACTS)

    assert plain == reports.failure_report({**FAILURE_FACTS, "failing_alike": []})
    assert "itself may be wrong" not in plain
    assert ("Acceptance command: python3 -m pytest -q --junitxml=$TOMSQUAD_JUNIT tests"
            "\n\nLast 50 lines of output:") in plain


def test_the_tests_that_failed_alike_are_named_up_to_a_bound():
    """A Worker reads the list; a suite of crashing tests does not flood it."""
    names = [f"tests.test_add::test_{number}" for number in range(12)]
    lines = reports.same_failure_lines(names)

    assert len(lines) == reports.SAME_FAILURE_SHOWN + 1
    assert lines[0] == f"tests.test_add::test_0: {reports.SAME_FAILURE}"
    assert lines[-1] == (f"… and {12 - reports.SAME_FAILURE_SHOWN} more tests that"
                         " fail the same way")
    body = reports.failure_report({**FAILURE_FACTS, "failing_alike": names})
    assert body.count(reports.SAME_FAILURE) == reports.SAME_FAILURE_SHOWN
    assert reports.same_failure_lines(names[:2]) == [
        f"{name}: {reports.SAME_FAILURE}" for name in names[:2]]
    assert reports.same_failure_lines([]) == []
