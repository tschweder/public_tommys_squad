"""tests/test_spec_hint.py — the hint "possible Specification problem".

A failed Task may carry it when every failed attempt of the position whose
budget ran out shows the same one of three patterns, read from the gates' own
results and from nothing a model wrote: a `feature` whose test attempt changed
or removed an existing test; an implementation attempt in which every test the
Task added or changed is green and the same existing tests are red; the criteria
gate naming the same criterion without a test. It is a possibility, worded as
one everywhere, and it changes no retry, budget, state or class.

These are the pure parts: what one attempt shows, what a series of attempts
adds up to, and the words. ``tests/test_spec_hint_carry.py`` runs them in a real
Task Execution.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import briefing, criteria, matrix, reports, spec_hint  # noqa: E402

PASS = {"outcome": "passed"}
ASSERT = {"outcome": "failure", "message": "assert 120 == 125"}
ERROR = {"outcome": "error", "message": "ImportError: no module named shop"}

OLD = "tests.test_pricing::test_gross_adds_the_tax"
OTHER = "tests.test_pricing::test_net"
NEW = "tests.test_rates::test_k1_quarter_rate"


# --- what one attempt shows -------------------------------------------------------


def test_a_feature_that_changed_an_existing_test_shows_the_first_pattern():
    base = {OLD: PASS, OTHER: PASS}
    red = {OLD: ASSERT, OTHER: PASS, NEW: ASSERT}
    rows = matrix.build(base, red, None, changed={OLD})

    assert spec_hint.retired_fact(rows, "feature") == {
        "pattern": spec_hint.RETIRED, "tests": [OLD]}


def test_a_removed_existing_test_shows_it_too():
    base = {OLD: PASS, OTHER: PASS}
    red = {OTHER: PASS, NEW: ASSERT}
    rows = matrix.build(base, red, None)

    assert spec_hint.retired_fact(rows, "feature") == {
        "pattern": spec_hint.RETIRED, "tests": [OLD]}


def test_only_a_feature_shows_the_first_pattern():
    """A `change` Task may retire a test, and a `protected` Task is not sent to
    the type `change`: neither is said to be one."""
    base = {OLD: PASS}
    red = {OLD: ASSERT, NEW: ASSERT}
    for task_type in ("change", "protected", "refactor"):
        rows = matrix.build(base, red, None, changed={OLD},
                            retires=task_type == "change", task_type=task_type)
        assert spec_hint.retired_fact(rows, task_type) is None, task_type


def test_a_feature_that_removed_a_test_red_before_is_not_sent_to_the_type_change():
    """A test that failed on the base commit is never removed where the matrix
    is read, and the refusal says so: the hint does not say that the type
    `change` would have allowed it. A test that passed on the base commit and
    was removed beside it is still named, and so is one red before that was
    changed, which a `change` Task may do. Read by the rule before, a `change`
    Task could remove it, and the hint named it. The pseudo-test of a file the
    base run could not collect is no such test: a `change` Task may remove the
    file, and the hint names it as it did before."""
    base = {OLD: ASSERT, OTHER: PASS}
    removed = matrix.build(base, {OTHER: PASS, NEW: ASSERT}, None, task_type="feature")
    assert matrix.red_problems(removed) and spec_hint.retired_fact(removed, "feature") is None

    both = matrix.build(base, {NEW: ASSERT}, None, task_type="feature")
    assert spec_hint.retired_fact(both, "feature") == {
        "pattern": spec_hint.RETIRED, "tests": [OTHER]}
    changed = matrix.build(base, {OLD: ASSERT, OTHER: PASS, NEW: ASSERT}, None,
                           changed={OLD}, task_type="feature")
    assert spec_hint.retired_fact(changed, "feature") == {
        "pattern": spec_hint.RETIRED, "tests": [OLD]}
    before = matrix.build(base, {OTHER: PASS, NEW: ASSERT}, None, task_type="feature",
                          repairs=False)
    assert spec_hint.retired_fact(before, "feature") == {
        "pattern": spec_hint.RETIRED, "tests": [OLD]}
    unread = matrix.build({"::tests.test_alt": ERROR, OTHER: PASS},
                          {OTHER: PASS, NEW: ASSERT}, None, task_type="feature")
    assert spec_hint.retired_fact(unread, "feature") == {
        "pattern": spec_hint.RETIRED, "tests": ["::tests.test_alt"]}


def test_a_feature_that_left_every_existing_test_shows_nothing():
    rows = matrix.build({OTHER: PASS}, {OTHER: PASS, NEW: ASSERT}, None)
    assert spec_hint.retired_fact(rows, "feature") is None


def test_every_test_of_the_task_green_and_existing_ones_red_shows_the_second():
    base = {OLD: PASS, OTHER: PASS}
    red = {OLD: PASS, OTHER: PASS, NEW: ASSERT}
    green = {OLD: ASSERT, OTHER: PASS, NEW: PASS}
    rows = matrix.build(base, red, green)

    assert spec_hint.red_existing_fact(rows) == {
        "pattern": spec_hint.EXISTING_RED, "tests": [OLD]}


def test_a_test_of_the_task_that_is_not_green_shows_nothing_of_the_kind():
    base = {OLD: PASS}
    red = {OLD: PASS, NEW: ASSERT}
    for ended in (ASSERT, ERROR, {"outcome": "skipped"}):
        rows = matrix.build(base, red, {OLD: ASSERT, NEW: ended})
        assert spec_hint.red_existing_fact(rows) is None, ended


def test_an_existing_test_that_was_red_before_the_task_is_not_named():
    """A test the base commit already failed proves nothing about the criteria."""
    base = {OLD: ASSERT}
    red = {OLD: ASSERT, NEW: ASSERT}
    rows = matrix.build(base, red, {OLD: ASSERT, NEW: PASS})
    assert spec_hint.red_existing_fact(rows) is None


def test_a_green_run_with_no_existing_test_red_shows_nothing():
    rows = matrix.build({OLD: PASS}, {OLD: PASS, NEW: ASSERT}, {OLD: PASS, NEW: ASSERT})
    assert spec_hint.red_existing_fact(rows) is None


def test_a_criterion_without_a_test_shows_the_third():
    known = {"K1": "adds two numbers", "K2": "adds negative numbers"}
    traced = criteria.trace(known, ["tests.test_add::test_k1_adds",
                                    "tests.test_add::test_k7_other"])

    assert spec_hint.untested_fact(traced) == {
        "pattern": spec_hint.UNTESTED, "criteria": {"K2": "adds negative numbers"}}


def test_a_trace_whose_only_problem_is_an_unknown_id_shows_nothing():
    known = {"K1": "adds two numbers"}
    traced = criteria.trace(known, ["tests.test_add::test_k1_adds",
                                    "tests.test_add::test_k7_other"])
    assert spec_hint.untested_fact(traced) is None


def test_a_fact_counts_only_for_the_gate_that_refused_the_attempt():
    fact = {"pattern": spec_hint.RETIRED, "tests": [OLD]}
    assert spec_hint.shown("matrix", fact) == fact
    assert spec_hint.shown("criteria", fact) is None
    assert spec_hint.shown("green", {"pattern": spec_hint.EXISTING_RED,
                                     "tests": [OLD]})["tests"] == [OLD]
    assert spec_hint.shown("criteria", {"pattern": spec_hint.UNTESTED,
                                        "criteria": {"K2": "x"}}) is not None
    # A gate this module does not know — a later one's — shows nothing.
    assert spec_hint.shown("proof", fact) is None
    assert spec_hint.shown("matrix", None) is None


# --- what a series of attempts adds up to -------------------------------------------


def _attempt(number, fact, outcome="fail"):
    return {"id": number, "outcome": outcome, "fact": fact}


def _decide(*attempts, ending=None):
    """The series as the Scheduler reads it; by default the attempt that ended
    the Task is the last one of it."""
    if ending is None and attempts:
        ending = attempts[-1]["id"]
    return spec_hint.decide(list(attempts), ending=ending, position="1.1",
                            stage="test", epoch=1, spec_version=4)


def test_the_first_pattern_in_every_failed_attempt_is_a_hint_naming_the_tests():
    fact = {"pattern": spec_hint.RETIRED, "tests": [OLD]}
    hint = _decide(_attempt(11, fact), _attempt(12, fact))

    assert hint["pattern"] == spec_hint.RETIRED
    assert hint["tests"] == [OLD]
    assert hint["attempts"] == [11, 12]
    assert (hint["position"], hint["stage"], hint["epoch"]) == ("1.1", "test", 1)
    # The Specification version the hint was computed on.
    assert hint["spec_version"] == 4
    assert hint["name"] == "possible Specification problem"
    assert OLD in hint["text"]
    assert "type `change`" in hint["text"]


def test_the_first_pattern_names_every_test_the_attempts_changed():
    hint = _decide(_attempt(11, {"pattern": spec_hint.RETIRED, "tests": [OLD]}),
                   _attempt(12, {"pattern": spec_hint.RETIRED, "tests": [OLD, OTHER]}))
    assert hint["tests"] == [OLD, OTHER]


def test_the_second_pattern_needs_the_same_existing_tests_red_every_time():
    same = {"pattern": spec_hint.EXISTING_RED, "tests": [OLD]}
    hint = _decide(_attempt(21, same), _attempt(22, same))
    assert hint["pattern"] == spec_hint.EXISTING_RED and hint["tests"] == [OLD]
    assert "contradict" in hint["text"]

    other = {"pattern": spec_hint.EXISTING_RED, "tests": [OTHER]}
    assert _decide(_attempt(21, same), _attempt(22, other)) is None


def test_the_third_pattern_needs_the_same_criterion_every_time():
    k2 = {"pattern": spec_hint.UNTESTED, "criteria": {"K2": "adds negative numbers"}}
    hint = _decide(_attempt(31, k2), _attempt(32, k2))
    assert hint["pattern"] == spec_hint.UNTESTED
    assert hint["criteria"] == {"K2": "adds negative numbers"}
    assert "K2 (adds negative numbers)" in hint["text"]
    assert "testable" in hint["text"]

    k1 = {"pattern": spec_hint.UNTESTED, "criteria": {"K1": "adds two numbers"}}
    assert _decide(_attempt(31, k2), _attempt(32, k1)) is None


def test_a_pattern_shown_once_and_then_a_different_failure_is_no_hint():
    fact = {"pattern": spec_hint.RETIRED, "tests": [OLD]}
    assert _decide(_attempt(11, fact), _attempt(12, None)) is None
    assert _decide(_attempt(11, None), _attempt(12, fact)) is None
    other = {"pattern": spec_hint.UNTESTED, "criteria": {"K2": "x"}}
    assert _decide(_attempt(11, fact), _attempt(12, other)) is None


def test_an_infrastructure_failure_in_the_series_is_no_hint():
    """Every failed attempt must show the pattern; one that judged no work
    shows none."""
    fact = {"pattern": spec_hint.RETIRED, "tests": [OLD]}
    assert _decide(_attempt(11, fact), _attempt(12, None, "infra_error"),
                   _attempt(13, fact)) is None


def test_a_task_ended_by_a_run_that_is_not_the_last_of_the_series_has_no_hint():
    """Two refusals of the same pattern, and then the Task ended elsewhere — at
    a run of its own that a gate this module does not know made: no hint."""
    fact = {"pattern": spec_hint.RETIRED, "tests": [OLD]}
    assert _decide(_attempt(11, fact), _attempt(12, fact), ending=13) is None
    assert _decide(_attempt(11, fact), _attempt(12, fact), ending=11) is None
    assert _decide(_attempt(11, fact), _attempt(12, fact), ending=12) is not None


def test_one_failed_attempt_alone_is_no_hint():
    """A pattern is repeated or it is not one."""
    fact = {"pattern": spec_hint.RETIRED, "tests": [OLD]}
    assert _decide(_attempt(11, fact)) is None
    assert _decide() is None


# --- the words --------------------------------------------------------------------


def _every_hint():
    return [
        _decide(_attempt(1, {"pattern": spec_hint.RETIRED, "tests": [OLD]}),
                _attempt(2, {"pattern": spec_hint.RETIRED, "tests": [OLD]})),
        _decide(_attempt(1, {"pattern": spec_hint.EXISTING_RED, "tests": [OLD]}),
                _attempt(2, {"pattern": spec_hint.EXISTING_RED, "tests": [OLD]})),
        _decide(_attempt(1, {"pattern": spec_hint.UNTESTED, "criteria": {"K2": "x"}}),
                _attempt(2, {"pattern": spec_hint.UNTESTED, "criteria": {"K2": "x"}})),
    ]


def test_every_hint_is_worded_as_a_possibility_with_its_alternative():
    for hint in _every_hint():
        text = hint["text"]
        assert text.startswith("Possibly a problem of the Specification, not of the"
                               " Worker: "), text
        assert text.endswith("It may also be a mistake the Worker repeated."), text
        assert "2 failed attempts" in text and "Worker 1.1" in text
        assert spec_hint.text(hint) == text


def test_a_long_list_of_tests_is_cut_and_counted():
    tests = [f"tests.test_x::test_{number}" for number in range(9)]
    fact = {"pattern": spec_hint.EXISTING_RED, "tests": tests}
    text = _decide(_attempt(1, fact), _attempt(2, fact))["text"]
    assert "tests.test_x::test_4" in text and "tests.test_x::test_5" not in text
    assert "and 4 more" in text


def test_a_long_list_of_criteria_is_cut_and_counted():
    criteria = {f"K{number}": "x" * 500 for number in range(1, 8)}
    fact = {"pattern": spec_hint.UNTESTED, "criteria": criteria}
    hint = _decide(_attempt(1, fact), _attempt(2, fact))
    text = hint["text"]
    shown = spec_hint.SHOWN_CRITERIA
    assert all(f"K{number} (" in text for number in range(1, shown + 1))
    assert f"K{shown + 1} (" not in text
    assert f"and {7 - shown} more" in text
    assert "x" * (spec_hint.CRITERION_CHARS + 1) not in text
    assert len(text) < 1000
    # The facts keep every criterion whole; only the words are cut.
    assert hint["criteria"] == criteria


# --- where it appears ----------------------------------------------------------------


FAILURE = {"task_id": 7, "task_title": "Add the thing", "gate": "matrix",
           "detail": "an existing test was changed"}


def test_the_failure_report_carries_the_hint_in_a_section_of_its_own():
    hint = _every_hint()[0]
    body = reports.failure_report({**FAILURE, "specification_hint": hint["text"]})

    assert reports.SPECIFICATION_HINT_HEADING in body
    assert hint["text"] in body
    # Between the Scheduler's facts and the model's words.
    assert (body.index("## The Scheduler's facts") < body.index(hint["text"])
            < body.index("## The model's words"))


def test_a_failure_report_without_the_hint_is_the_one_it_always_was():
    assert reports.failure_report(FAILURE) == reports.failure_report(
        {**FAILURE, "specification_hint": ""})
    assert reports.SPECIFICATION_HINT_HEADING not in reports.failure_report(FAILURE)


def _briefing(index=0, **kwargs):
    plan = {"acceptance": "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests",
            "stages": [
                {"id": 1, "ordinal": 1, "type": "test", "workers": [
                    {"id": 11, "ordinal": 1, "profile": "testwriter",
                     "paths": ["tests/test_add.py"]}]},
                {"id": 2, "ordinal": 2, "type": "implementation", "workers": [
                    {"id": 12, "ordinal": 1, "profile": "implementer",
                     "paths": ["add.py"]}]}]}
    task = {"id": 7, "title": "Add the thing", "body": "Implement add().\n"}
    stage = plan["stages"][index]
    return briefing.worker_briefing(task, plan, stage, stage["workers"][0], **kwargs)


def test_a_requeued_task_s_briefing_carries_the_hint_of_its_earlier_execution():
    hint = _every_hint()[0]
    for index in (0, 1):
        for compact in (False, True):
            text = _briefing(index, earlier=hint["text"], compact=compact)
            assert briefing.EARLIER_HEADING in text
            assert briefing.EARLIER_NOTE in text
            assert hint["text"] in text


def test_the_compact_briefing_cuts_the_earlier_hint_to_its_bound():
    long = "Possibly " + "y" * 5000
    text = _briefing(0, earlier=long, compact=True)
    assert briefing.EARLIER_HEADING in text
    assert "y" * (briefing.COMPACT_EARLIER_CHARS + 1) not in text
    assert "chars elided" in text
    # The full form carries it whole.
    assert long in _briefing(0, earlier=long)


def test_a_briefing_with_no_earlier_hint_is_byte_for_byte_the_one_it_was():
    assert _briefing(0, earlier=None) == _briefing(0) == _briefing(0, earlier="")
    assert briefing.EARLIER_HEADING not in _briefing(0)


def test_the_earlier_hint_stands_before_the_previous_attempt_s_report():
    hint = _every_hint()[2]
    text = _briefing(0, earlier=hint["text"], failure="gate: criteria\ndetail: x")
    assert text.index(briefing.EARLIER_HEADING) < text.index("## Previous attempt")


def test_the_briefing_note_says_it_is_a_possibility_and_decides_nothing():
    assert "possibility" in briefing.EARLIER_NOTE
    assert "gates" in briefing.EARLIER_NOTE
