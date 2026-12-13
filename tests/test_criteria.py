"""tests/test_criteria.py — acceptance criteria with stable ids, and their tests.

A criterion nobody can point at cannot be traced: "the second bullet" changes
when a bullet is added above it. Every criterion of a Task therefore has an id
— K1, K2, … — given when the Task is filed and kept for as long as the
criterion exists, and a test says which criterion it proves by carrying that
id in its name. These tests are the numbering, the reading back, and the two
rules a gate reads the red run by.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import criteria, stages  # noqa: E402


# --- numbering -----------------------------------------------------------------


def test_criteria_are_numbered_in_the_order_given():
    assert criteria.number(["adds two numbers", "refuses a string"]) == [
        ("K1", "adds two numbers"), ("K2", "refuses a string")]


def test_a_criterion_that_names_its_id_keeps_it_and_a_new_one_never_reuses_one():
    """An update sends the criteria back: the ones that stay keep their ids,
    and a new one is numbered past every id the Task ever had — K2 was removed
    here, and stays the removed criterion's for good."""
    numbered = criteria.number(["K1: adds two numbers", "k3 : rounds half up",
                                "refuses a string"], taken=("K1", "K2", "K3"))

    assert numbered == [("K1", "adds two numbers"), ("K3", "rounds half up"),
                        ("K4", "refuses a string")]


def test_a_criterion_sent_back_word_for_word_keeps_its_id_without_naming_it():
    """A caller that never saw the ids — the panel's form, an older client —
    sends the texts alone: what did not change is still the same criterion."""
    had = {"K1": "adds two numbers", "K2": "refuses a string"}

    assert criteria.number(["refuses a string", "rounds half up"], taken=had) == [
        ("K2", "refuses a string"), ("K3", "rounds half up")]


def test_an_id_given_twice_is_refused_by_name():
    with pytest.raises(stages.StagesError) as refused:
        criteria.number(["K1: a", "K1: b"])

    assert "K1" in str(refused.value) and "twice" in str(refused.value)


def test_a_criterion_that_is_only_an_id_is_refused():
    with pytest.raises(stages.StagesError):
        criteria.number(["K1:"])


def test_the_body_carries_the_ids_and_reads_back():
    body = stages.render_body("Make it work.", ["adds two numbers", "refuses a string"])

    assert body == ("## Goal\n\nMake it work.\n\n## Acceptance criteria\n\n"
                    "- K1: adds two numbers\n- K2: refuses a string\n")
    assert criteria.of_body(body) == {"K1": "adds two numbers", "K2": "refuses a string"}
    # Rendering what was read back changes nothing.
    assert stages.render_body("Make it work.", ["K1: adds two numbers",
                                                "K2: refuses a string"]) == body


def test_a_body_without_ids_has_no_criteria_to_trace():
    assert criteria.of_body("## Goal\n\ng\n\n## Acceptance criteria\n\n- plain\n") == {}
    assert criteria.of_body("a goal") == {}
    assert criteria.of_body(None) == {}


def test_an_update_keeps_what_the_old_body_had_taken():
    old = stages.render_body("g", ["one", "two", "three"])

    new = stages.render_body("g", ["K1: one", "K3: three", "four"], previous=old)

    assert criteria.of_body(new) == {"K1": "one", "K3": "three", "K4": "four"}


# --- which test proves which criterion -------------------------------------------


@pytest.mark.parametrize("test, ids", [
    ("tests.test_add::test_k1_adds_two_numbers", ["K1"]),
    ("tests.test_add::test_K2_refuses_a_string", ["K2"]),
    ("tests.test_add::test_add__k1_k3", ["K1", "K3"]),
    ("tests.test_add::TestK12::test_it", ["K12"]),
    ("suite::K4 rounds half up", ["K4"]),
    ("tests.test_add::test_adds", []),
    ("tests.test_add::test_risk1_is_low", []),        # `k1` inside a word
    ("tests.test_park::test_parking", []),
])
def test_a_test_names_its_criteria_in_its_own_name(test, ids):
    assert criteria.references(test) == ids


def test_a_project_may_spell_the_reference_its_own_way():
    assert criteria.references("it::[AC-3] rounds", pattern=r"\[AC-(\d+)\]") == ["K3"]


def test_the_trace_lists_every_criterion_with_its_tests():
    known = {"K1": "adds", "K2": "refuses a string", "K3": "rounds"}
    tests = ["t::test_k1_adds", "t::test_k1_adds_negative", "t::test_k3_rounds",
             "t::test_k9_what", "t::test_helper"]

    trace = criteria.trace(known, tests)

    assert trace["criteria"] == {
        "K1": {"text": "adds", "tests": ["t::test_k1_adds", "t::test_k1_adds_negative"]},
        "K2": {"text": "refuses a string", "tests": []},
        "K3": {"text": "rounds", "tests": ["t::test_k3_rounds"]}}
    assert trace["unknown"] == {"t::test_k9_what": ["K9"]}
    assert trace["untraced"] == ["t::test_helper"]
    problems = criteria.problems(trace)
    assert len(problems) == 2
    assert any("K2" in problem and "no test" in problem for problem in problems)
    assert any("test_k9_what" in problem and "K9" in problem for problem in problems)


def test_a_complete_trace_has_no_problem_and_a_table():
    trace = criteria.trace({"K1": "adds"}, ["t::test_k1_adds"])

    assert criteria.problems(trace) == []
    assert "| K1 | adds | `t::test_k1_adds` |" in criteria.table(trace)


# --- the tests a Task did not write --------------------------------------------------
#
# Found on the test bench of the bmd comparison (2026-12-10, Tasks 85 and 86): the
# Acceptance Command ran the whole suite, and the criteria gate refused both Tasks
# twice with "tests.test_regeln::test_k10_… names K10, which the Task does not
# have". The tests were an earlier Task's, written for that Task's own K10.


def test_a_test_that_was_there_before_the_task_is_no_part_of_its_trace():
    known = {"K1": "reads the total", "K2": "reads the date"}
    tests = ["tests.test_reader::test_k1_total", "tests.test_reader::test_k2_date",
             "tests.test_rules::test_k10_uid_wins", "tests.test_rules::test_k1_loads",
             "tests.test_format::test_rounding"]
    existing = ["tests.test_rules::test_k10_uid_wins", "tests.test_rules::test_k1_loads",
                "tests.test_format::test_rounding"]

    traced = criteria.trace(known, tests, existing=existing)

    assert traced["unknown"] == {} and traced["untraced"] == []
    # An earlier Task's K1 is not this Task's K1 either.
    assert traced["criteria"]["K1"]["tests"] == ["tests.test_reader::test_k1_total"]
    assert criteria.problems(traced) == []


def test_a_new_test_still_may_not_name_an_id_the_task_does_not_have():
    traced = criteria.trace({"K1": "reads the total"},
                            ["tests.test_reader::test_k1_total",
                             "tests.test_reader::test_k9_extra"],
                            existing=["tests.test_rules::test_k10_uid_wins"])

    assert criteria.problems(traced) == [
        "tests.test_reader::test_k9_extra names K9, which the Task does not have"]


def test_an_existing_test_cannot_stand_in_for_a_criterion_no_new_test_proves():
    traced = criteria.trace({"K1": "reads the total"},
                            ["tests.test_rules::test_k1_loads"],
                            existing=["tests.test_rules::test_k1_loads"])

    assert criteria.problems(traced) == ["criterion K1 (reads the total) has no test"]

