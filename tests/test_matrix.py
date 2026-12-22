"""tests/test_matrix.py — the red/green matrix: one line per test, never a count.

A count cannot tell a test that failed at its assertion from a file that could
not be imported, or a new test from one that was always there. The matrix can:
from the three reports of a Task — the base commit's, the red run's and the
green run's — it names every test, whether the Task added it, and how it ended
each time. These tests are the matrix's own rules, on reports written by hand.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import junit, matrix  # noqa: E402


def report(*cases) -> bytes:
    """A JUnit report: ``(name, end, message)`` per test, ``end`` as junit names it."""
    body = []
    for name, end, *rest in cases:
        message = rest[0] if rest else ""
        child = "" if end == "passed" else (
            f'<{end} message="{message}">trace</{end}>' if end != "skipped"
            else "<skipped/>")
        body.append(f'<testcase classname="tests.test_x" name="{name}">{child}</testcase>')
    return f"<testsuite>{''.join(body)}</testsuite>".encode()


def details(*cases) -> dict:
    return junit.details(report(*cases))


ASSERT = "assert 1 == 2"
IMPORT = "ModuleNotFoundError: No module named 'add'"


def by_test(rows) -> dict:
    return {row["test"].split("::")[1]: row for row in rows}


# --- reading how a test ended ---------------------------------------------------


def test_details_keeps_what_a_failure_said():
    found = details(("t", "failure", ASSERT), ("u", "passed"))

    assert found["tests.test_x::t"] == {"outcome": "failure", "message": ASSERT,
                                        "type": "", "raised": ""}
    assert found["tests.test_x::u"]["outcome"] == "passed"
    assert list(found) == list(junit.cases(report(("t", "failure", ASSERT),
                                                  ("u", "passed"))))


@pytest.mark.parametrize("message, kind", [
    ("assert 1 == 2", "assertion"),
    ("AssertionError: totals differ", "assertion"),
    ("Failed: DID NOT RAISE <class 'ValueError'>", "assertion"),
    ("AssertionError", "assertion"),
    ("ModuleNotFoundError: No module named 'add'", "crashed"),
    ("ImportError: cannot import name 'total'", "crashed"),
    ("AttributeError: module 'shop' has no attribute 'tax'", "crashed"),
    ("TypeError: unsupported operand", "crashed"),
    ("", "crashed"),
])
def test_a_failure_is_an_assertion_only_when_it_says_so(message, kind):
    assert matrix.red_kind({"outcome": "failure", "message": message, "type": ""}) == kind


def test_an_error_is_never_an_assertion():
    """JUnit's ``<error>`` is a test that did not reach its own body — a
    fixture or a collection failed — whatever it says: it crashed."""
    assert matrix.red_kind({"outcome": "error", "message": ASSERT, "type": ""}) == "crashed"
    assert matrix.red_kind({"outcome": "passed", "message": "", "type": ""}) == "passed"
    assert matrix.red_kind({"outcome": "skipped", "message": "", "type": ""}) == "skipped"
    assert matrix.red_kind(None) == "missing"


def test_a_project_may_spell_its_own_assertions():
    jest = {"outcome": "failure", "message": "expect(received).toBe(expected)", "type": ""}

    assert matrix.red_kind(jest) == "crashed"
    assert matrix.red_kind(jest, pattern=r"expect\(") == "assertion"


# --- the matrix -----------------------------------------------------------------


def test_the_matrix_names_every_test_new_or_existing_and_each_run():
    base = details(("old", "passed"))
    red = details(("old", "passed"), ("new", "failure", ASSERT))
    green = details(("old", "passed"), ("new", "passed"))

    rows = matrix.build(base, red, green)

    assert rows == [
        {"test": "tests.test_x::new", "kind": "new", "base": None,
         "red": "assertion", "stubbed": None, "green": "passed"},
        {"test": "tests.test_x::old", "kind": "existing", "base": "passed",
         "red": "passed", "stubbed": None, "green": "passed"},
    ]
    assert matrix.red_problems(rows) == []
    assert matrix.green_problems(rows) == []


def test_a_collected_new_test_that_crashed_is_red():
    """It was collected and ended in a failure that is not an assertion: red,
    by a crash. The matrix keeps the kind."""
    rows = matrix.build({}, details(("new", "failure", IMPORT)), None)

    assert by_test(rows)["new"]["red"] == "crashed"
    assert matrix.red_problems(rows) == []


def test_a_new_test_that_passes_before_the_implementation_is_not_red():
    rows = matrix.build({}, details(("fails", "failure", ASSERT), ("passes", "passed")),
                        None)

    (problem,) = matrix.red_problems(rows)
    assert "tests.test_x::passes" in problem and "passed before" in problem


def test_a_new_test_that_was_skipped_proves_nothing():
    rows = matrix.build({}, details(("new", "skipped")), None)

    assert "skipped" in matrix.red_problems(rows)[0]


def test_the_stubbed_run_may_prove_what_the_plain_run_could_not():
    """A test that cannot import the module fails at its assertion once the
    module is stubbed: that is red, and the matrix says which run showed it."""
    red = details(("new", "failure", IMPORT), ("still", "error", "collection failure"))
    stubbed = details(("new", "failure", ASSERT), ("still", "failure", "TypeError: x"))

    rows = matrix.build({}, red, None, stubbed=stubbed)

    assert by_test(rows)["new"]["red"] == "crashed"
    assert by_test(rows)["new"]["stubbed"] == "assertion"
    assert by_test(rows)["still"]["stubbed"] == "crashed"
    assert matrix.red_problems(rows) == []


def test_a_test_the_stub_satisfies_asserts_nothing_the_implementation_must_do():
    rows = matrix.build({}, details(("new", "failure", IMPORT)), None,
                        stubbed=details(("new", "passed")))

    (problem,) = matrix.red_problems(rows)
    assert "passes on an implementation that does nothing" in problem


def test_an_existing_test_red_before_the_task_must_pass_after_it():
    """It needs no green before the Task — an owner's commit may have turned it
    red — and it must pass after the implementation. Read by the rule before,
    which a package sealed then was judged by, it had to be green first."""
    base = details(("old", "failure", ASSERT))
    red = details(("old", "failure", ASSERT), ("new", "failure", ASSERT))

    assert matrix.red_problems(matrix.build(base, red, None)) == []
    (problem,) = matrix.green_problems(matrix.build(
        base, red, details(("old", "failure", ASSERT), ("new", "passed"))))
    assert problem.startswith("tests.test_x::old failed on the base commit")
    (problem,) = matrix.red_problems(matrix.build(base, red, None, repairs=False))
    assert "tests.test_x::old" in problem and "before the Task" in problem


def test_green_wants_every_test_to_pass_new_and_existing():
    base = details(("old", "passed"), ("gone", "passed"), ("was_skipped", "skipped"))
    red = details(("old", "passed"), ("gone", "passed"), ("was_skipped", "skipped"),
                  ("new", "failure", ASSERT))
    green = details(("old", "failure", ASSERT), ("was_skipped", "skipped"),
                    ("new", "passed"))

    problems = matrix.green_problems(matrix.build(base, red, green))

    assert len(problems) == 2
    assert any("tests.test_x::old" in problem and "failure" in problem
               for problem in problems)
    assert any("tests.test_x::gone" in problem and "missing" in problem
               for problem in problems)


def test_a_test_only_the_green_run_has_is_still_listed():
    rows = matrix.build({}, details(("new", "failure", ASSERT)),
                        details(("new", "passed"), ("late", "passed")))

    assert by_test(rows)["late"] == {
        "test": "tests.test_x::late", "kind": "new", "base": None,
        "red": "missing", "stubbed": None, "green": "passed"}
    # It was never red: green alone proves nothing about it.
    assert "tests.test_x::late" in matrix.green_problems(rows)[0]


def test_the_summary_counts_what_a_pull_request_states():
    base = details(("old", "passed"))
    red = details(("old", "passed"), ("a", "failure", ASSERT), ("b", "failure", IMPORT))
    stubbed = details(("old", "passed"), ("a", "failure", ASSERT),
                      ("b", "failure", ASSERT))
    green = details(("old", "passed"), ("a", "passed"), ("b", "passed"))

    summary = matrix.summary(matrix.build(base, red, green, stubbed=stubbed))

    assert summary == {"new": 2, "changed": 0, "existing": 1, "removed": 0,
                       "red_by_assertion": 2, "red_by_stub": 1, "red_by_crash": 0,
                       "green": 3, "problems": 0}


def test_the_table_for_a_pull_request_is_bounded():
    red = details(*[(f"t{number}", "failure", ASSERT) for number in range(60)])
    green = details(*[(f"t{number}", "passed") for number in range(60)])

    text = matrix.table(matrix.build({}, red, green), limit=10)

    assert text.count("\n| `tests.test_x::") == 10
    assert "50 more" in text


# --- the same run, made again ----------------------------------------------------


def test_runs_that_end_the_same_have_no_flaky_test():
    one = junit.cases(report(("a", "passed"), ("b", "passed")))

    assert matrix.flaky([one, dict(one), dict(one)]) == []


def test_a_test_that_ends_differently_is_named_with_each_end():
    first = junit.cases(report(("a", "passed"), ("b", "passed")))
    second = junit.cases(report(("a", "passed"), ("b", "failure", ASSERT)))
    third = junit.cases(report(("a", "passed")))

    assert matrix.flaky([first, second, third]) == [
        "tests.test_x::b ended passed, failure, missing in 3 runs"]


# --- the whole suite, before and after ------------------------------------------
#
# A refactor and a change to a Protected Path write no test of their own: what
# proves them is that every test that was there passed before and passes after.


def _ends(**ends) -> dict:
    return {name: {"outcome": end, "type": "", "message": ""}
            for name, end in ends.items()}


def test_a_green_suite_before_and_after_has_no_problem():
    base = _ends(a="passed", b="passed", c="skipped")
    assert matrix.suite_before_problems(base) == []
    assert matrix.suite_problems(base, dict(base)) == []


def test_a_suite_with_no_tests_proves_nothing():
    assert matrix.suite_before_problems({}) == [
        "the suite has no tests on the base commit — nothing says the behaviour stays"]


def test_a_test_that_already_failed_is_named_before_any_work():
    problems = matrix.suite_before_problems(_ends(a="passed", b="failure", c="error"))
    assert problems == ["b was not green before the Task (failure on the base commit)",
                        "c was not green before the Task (error on the base commit)"]


def test_a_test_that_is_gone_fails_or_is_newly_skipped_is_named_after():
    base = _ends(a="passed", b="passed", c="passed", d="skipped")
    after = _ends(a="passed", b="failure", d="skipped", e="passed")
    assert matrix.suite_problems(base, after) == [
        "b passed before the Task and ends in failure now",
        "c was in the suite before the Task and is gone"]
    assert matrix.suite_problems(_ends(a="passed"), _ends(a="skipped")) == [
        "a passed before the Task and is skipped now"]


def test_the_suite_s_counts_are_what_a_reader_compares():
    assert matrix.suite_summary(_ends(a="passed", b="failure", c="skipped")) == {
        "tests": 3, "passed": 1, "failed": 1, "skipped": 1}


# --- a module that could not be collected ---------------------------------------
#
# A test file whose top-level import names a module the implementation has not
# written yet cannot be collected in the plain red run; pytest reports the file
# as one pseudo-test, "::tests.test_x". The stubbed run collects it and runs
# its real tests. Found with the comparison of 2026-12-09: the pseudo-test
# stayed in the matrix as "failed, but not at an assertion", so an idiomatic
# test file was refused and the Workers wrapped their imports instead.

COLLECTION = {"outcome": "error", "message": "collection failure", "type": ""}


def test_a_module_the_stubbed_run_collected_is_no_test_of_its_own():
    plain = {"::tests.test_x": COLLECTION}
    stubbed = details(("test_adds", "failure", ASSERT),
                      ("test_refuses", "failure", "Failed: DID NOT RAISE"))

    rows = matrix.build({}, plain, None, stubbed=stubbed)

    assert [row["test"] for row in rows] == ["tests.test_x::test_adds",
                                             "tests.test_x::test_refuses"]
    assert matrix.red_problems(rows) == []


def test_the_green_run_reads_the_same_tests_without_the_pseudo_test():
    plain = {"::tests.test_x": COLLECTION}
    stubbed = details(("test_adds", "failure", ASSERT))
    green = details(("test_adds", "passed"))

    rows = matrix.build({}, plain, green, stubbed=stubbed)

    assert matrix.green_problems(rows) == []


def test_a_module_no_run_collected_stays_a_problem():
    """The stubbed run could not collect it either: the file is broken."""
    rows = matrix.build({}, {"::tests.test_x": COLLECTION}, None, stubbed={})

    assert [row["test"] for row in rows] == ["::tests.test_x"]
    assert "not at an assertion" in matrix.red_problems(rows)[0]


def test_a_collection_error_of_another_module_is_not_hidden():
    plain = {"::tests.test_y": COLLECTION}
    stubbed = details(("test_adds", "failure", ASSERT))     # tests.test_x only

    rows = matrix.build({}, plain, None, stubbed=stubbed)

    assert "::tests.test_y" in [row["test"] for row in rows]


def test_the_tests_of_a_red_attempt_are_read_from_both_runs():
    """What the criteria trace reads: every test the plain or the stubbed run
    held, without the pseudo-test of a file the stubbed run collected."""
    plain = {"::tests.test_x": COLLECTION, **details(("test_k3_old", "passed"))}
    stubbed = details(("test_k1_adds", "failure", ASSERT))

    tests = matrix.collected(plain, stubbed)

    assert sorted(tests) == ["tests.test_x::test_k1_adds", "tests.test_x::test_k3_old"]
    assert matrix.collected(plain, None) == plain


def test_pytest_fail_in_an_except_is_red_at_an_assertion():
    """A Worker need not catch an error any more, but one that does and calls
    pytest.fail has written an assertion ("Failed: …")."""
    failed = {"outcome": "failure", "message": "Failed: load raised KeyError: 'sku'",
              "type": ""}
    assert matrix.red_kind(failed) == "assertion"


# --- what the stubbed run said ----------------------------------------------------
#
# Found with the bmd comparison of 2026-12-09: five of fifteen test attempts were
# refused with "<test> is not in the red run". The tests *were* in the stubbed
# run and had ended there with a TypeError (`isinstance` and `dataclasses.fields`
# against a class that did not exist yet) or a FileNotFoundError. The Worker was
# told the one thing that was not the reason, and one Task needed a diagnosis
# from outside. The sentence now quotes the run that reached the test.

ISINSTANCE = "TypeError: isinstance() arg 2 must be a type, a tuple of types, or a union"


def test_a_test_only_the_stubbed_run_reached_and_that_crashed_there_is_red():
    """The stubbed run collected it, and it ended in a failure: red by a crash,
    as in the plain run."""
    plain = {"::tests.test_x": COLLECTION}
    stubbed = details(("test_reads", "failure", ASSERT),
                      ("test_kind", "failure", ISINSTANCE))

    rows = matrix.build({}, plain, None, stubbed=stubbed)

    assert by_test(rows)["test_kind"]["red"] == "missing"
    assert by_test(rows)["test_kind"]["stubbed"] == "crashed"
    assert matrix.red_problems(rows) == []


def _uncollected(raised: str) -> dict:
    """The pseudo-test of a file the run could not collect, as ``junit.details``
    reads pytest's report of it."""
    return {"::tests.test_x": {**COLLECTION, "raised": raised}}


def test_where_both_runs_failed_the_stubbed_run_is_the_one_quoted():
    """The plain run only says the module is missing; the stubbed run says why
    the file still could not be collected."""
    red = _uncollected("ModuleNotFoundError: No module named 'rules'")
    stubbed = _uncollected("FileNotFoundError: [Errno 2] No such file"
                           " or directory: '/workspace/rules.json'")

    (problem,) = matrix.red_problems(matrix.build({}, red, None, stubbed=stubbed))

    assert "failed in the stubbed run, but not at an assertion" in problem
    assert "FileNotFoundError" in problem and "/workspace/rules.json" in problem
    assert "collection failure" not in problem


def test_a_test_skipped_in_the_stubbed_run_alone_is_said_to_be_skipped():
    plain = {"::tests.test_x": COLLECTION}
    stubbed = details(("test_reads", "failure", ASSERT), ("test_later", "skipped"))

    (problem,) = matrix.red_problems(matrix.build({}, plain, None, stubbed=stubbed))

    assert "tests.test_x::test_later was skipped in the stubbed run" in problem


def test_a_test_no_red_run_reached_is_still_not_in_the_red_run():
    red = details(("there", "failure", ASSERT))
    green = details(("there", "passed"), ("late", "passed"))

    rows = matrix.build({}, red, green, stubbed=details(("there", "failure", ASSERT)))

    assert matrix.red_problems(rows) == ["tests.test_x::late is not in the red run"]


def test_what_the_stubbed_run_said_is_cut_to_one_bounded_line():
    plain = {"::tests.test_x": COLLECTION}
    stubbed = _uncollected("TypeError: " + "x" * 400)

    (problem,) = matrix.red_problems(matrix.build({}, plain, None, stubbed=stubbed))

    assert len(problem) < 260


def test_what_a_run_said_is_no_part_of_the_stored_matrix():
    """`verify` rebuilds the rows from the stored reports; the sentences come
    from the same reports, never from a stored row."""
    rows = matrix.build({}, {"::tests.test_x": COLLECTION}, None,
                        stubbed=details(("new", "failure", ISINSTANCE)))

    assert all(set(row) == {"test", "kind", "base", "red", "stubbed", "green"}
               for row in rows)


# --- the cross-check -----------------------------------------------------------------
#
# Decided after the bmd comparison of 2026-12-09: the Text-PDF reader was
# narrower than its contract and no test noticed, because the tests showed only
# what the examples showed. A cross-check Worker tries inputs against the green
# implementation and appends what it gets wrong as tests. Those tests are red
# on the cross-check commit and green after one more implementation round.


def test_the_tests_a_cross_check_added_are_the_ones_no_earlier_run_held():
    red = details(("k1", "failure", ASSERT))
    cross = details(("k1", "passed"), ("k4_prefix", "failure", ASSERT),
                    ("k7_code", "failure", ASSERT))

    added = matrix.cross_added(red, None, cross)

    assert sorted(name.split("::")[1] for name in added) == ["k4_prefix", "k7_code"]


def test_a_test_only_the_stubbed_run_held_was_not_added_by_the_cross_check():
    plain = {"::tests.test_x": COLLECTION}
    stubbed = details(("k1", "failure", ASSERT))
    cross = details(("k1", "passed"), ("k4_prefix", "failure", ASSERT))

    assert list(matrix.cross_added(plain, stubbed, cross)) == ["tests.test_x::k4_prefix"]


def test_a_cross_check_test_is_red_on_the_cross_check_commit_and_green_after():
    red = details(("k1", "failure", ASSERT))
    cross = details(("k1", "passed"), ("k4_prefix", "failure", ASSERT))
    green = details(("k1", "passed"), ("k4_prefix", "passed"))

    rows = matrix.build({}, matrix.with_cross(red, None, cross), green)

    assert matrix.red_problems(rows) == [] and matrix.green_problems(rows) == []
    assert by_test(rows)["k4_prefix"]["red"] == "assertion"


def test_without_the_cross_check_run_its_tests_were_never_red():
    """What `verify` would say of a package that left the run out."""
    red = details(("k1", "failure", ASSERT))
    green = details(("k1", "passed"), ("k4_prefix", "passed"))

    problems = matrix.green_problems(matrix.build({}, red, green))

    assert problems == ["tests.test_x::k4_prefix is green but was never red"]


def test_a_cross_check_that_shows_what_it_should_has_no_problem():
    before = details(("k1", "passed"), ("k2", "passed"))
    cross = details(("k1", "passed"), ("k2", "passed"), ("k4_prefix", "failure", ASSERT))
    added = matrix.cross_added(details(("k1", "failure", ASSERT),
                                       ("k2", "failure", ASSERT)), None, cross)

    assert matrix.cross_problems(before, cross, added) == []


def test_a_cross_check_test_that_passes_shows_nothing():
    before = details(("k1", "passed"))
    cross = details(("k1", "passed"), ("k4_fine", "passed"),
                    ("k4_typo", "failure", "NameError: name 'aus_txt' is not defined"))
    added = matrix.cross_added(details(("k1", "failure", ASSERT)), None, cross)

    problems = matrix.cross_problems(before, cross, added)

    # A crash is red here as at the test gate: k4_typo is not refused.
    assert problems == [
        "tests.test_x::k4_fine passes on the implementation as it is: it shows"
        " nothing the implementation gets wrong"]


def test_a_cross_check_may_not_disturb_a_test_that_was_green():
    before = details(("k1", "passed"), ("k2", "passed"))
    cross = details(("k1", "failure", ASSERT), ("k4_prefix", "failure", ASSERT))
    added = matrix.cross_added(details(("k1", "failure", ASSERT),
                                       ("k2", "failure", ASSERT)), None, cross)

    problems = matrix.cross_problems(before, cross, added)

    assert problems == [
        "tests.test_x::k1 was green before the cross-check and ends in failure now",
        "tests.test_x::k2 was green before the cross-check and is gone"]


def test_a_cross_check_that_changed_a_file_and_added_no_test_is_refused():
    before = details(("k1", "passed"))

    assert matrix.cross_problems(before, details(("k1", "passed")), {}) == [
        "the cross-check changed a test file and added no test"]



# --- the bmd comparison of 2026-12-13: Task 96 ----------------------------------
#
# Twelve of sixteen failed attempts of that run were the matrix gate's, and
# Task 96 got through only with two diagnoses of its owner. The reports below
# are the run's own (tests/fixtures/matrix/, trimmed to the tests these read):
# attempt 255 was refused with "(collection failure)" while the stubbed run's
# report said why, and attempts 257 and 258 were refused for six tests that
# were three — a test parametrized over function objects, named funktion0, …
# in the stubbed run and betrag, … in the green one.

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "matrix"


def _fixture(name) -> dict:
    return junit.details((FIXTURES / name).read_bytes())


def test_a_collection_failure_in_the_stubbed_run_is_quoted_from_its_exception():
    """Attempt 255: the refusal quoted the error's ``message`` attribute,
    "collection failure"; the exception was only in the report's text."""
    rows = matrix.build({}, _fixture("task96-attempt255-red.xml"), None,
                        stubbed=_fixture("task96-attempt255-stubbed.xml"))

    assert matrix.red_problems(rows) == [
        "::tests.test_modell failed in the stubbed run, but not at an assertion"
        " (AttributeError: __file__. Did you mean: '__le__'?)"]


def test_an_error_quotes_the_last_exception_of_its_report_text():
    """The text's last ``E`` block is the exception that ended the collection;
    its first line is what the refusal quotes, bounded like every quote."""
    xml = (b'<testsuite><testcase classname="" name="tests.test_x">'
           b'<error message="collection failure">tests/test_x.py:3: in &lt;module&gt;\n'
           b"E   ModuleNotFoundError: No module named 'shop'\n"
           b"During handling of the above exception, another exception occurred:\n"
           b"E   ValueError: the rules file is empty\n"
           b"E   (second line of its message)</error></testcase></testsuite>")

    (detail,) = junit.details(xml).values()
    (problem,) = matrix.red_problems(matrix.build({}, junit.details(xml), None))

    assert detail["raised"] == "ValueError: the rules file is empty"
    assert problem == ("::tests.test_x failed, but not at an assertion"
                       " (ValueError: the rules file is empty)")
    long = xml.replace(b"the rules file is empty", b"x" * 400)
    (problem,) = matrix.red_problems(matrix.build({}, junit.details(long), None))
    assert len(problem) < 250


def test_tests_the_stubbed_and_the_green_run_name_differently_are_named_so():
    """Attempts 257 and 258, from the run's reports: the stubbed run named the
    three cases funktion0, funktion1, funktion2, the green run betrag, runden,
    format_betrag. The refusal said six things that were one."""
    rows = matrix.build({}, _fixture("task96-attempt256-red.xml"),
                        _fixture("task96-attempt257-green.xml"),
                        stubbed=_fixture("task96-attempt256-stubbed.xml"))

    problems = matrix.green_problems(rows)

    assert problems == [
        "tests.test_geld::test_k1_float_wird_abgelehnt holds the same tests under"
        " other names: funktion0, funktion1, funktion2 in the stubbed run, betrag,"
        " format_betrag, runden in the green run — give each parameter a fixed id"
        " (`pytest.param(…, id=…)` or `ids=`)"]
    assert not any("is missing in the green run" in problem
                   or "never red" in problem for problem in problems)
    # Still refused: the rule is not relaxed, the sentence is one.
    assert matrix.red_problems(rows) == []
    assert matrix.summary(rows)["problems"] == 1


def test_a_family_whose_cases_do_not_pair_keeps_its_sentences():
    """A renamed family is one whose lost and found cases are as many; any
    other loss is what it always was."""
    stubbed = details(("k1[f0]", "failure", ASSERT), ("k1[f1]", "failure", ASSERT))
    green = details(("k1[add]", "passed"))

    problems = matrix.green_problems(matrix.build({}, {}, green, stubbed=stubbed))

    assert problems == ["tests.test_x::k1[add] is green but was never red",
                        "tests.test_x::k1[f0] is missing in the green run",
                        "tests.test_x::k1[f1] is missing in the green run"]


# --- the red rule: a crash of a collected test is red --------------------------
#
# Twelve of the 46 test attempts the matrix refused in the benchmark runs read
# on 2026-12-16 were tests that crashed instead of failing an assertion, and about
# ten of them were ordinary tests: a parameter existing code did not have yet,
# a stub used as a value before the assertion. Whether a crash comes from the
# code under test cannot be decided — a wrong argument raises at the test's own
# line — so a new or changed test is red when a red run collected it and it
# ended in a failure or an error. What is still refused is what proves nothing:
# a test that passed, one that passes on the stub, one that was skipped, and a
# file no run could collect.

CRASH = "TypeError: balance() got an unexpected keyword argument 'currency'"


def _one(red, stubbed=None, *, base=None, changed=(), retires=False):
    """The one row of a new test ``t`` (or a changed one), and the red problems."""
    rows = matrix.build(base or {}, red, None, stubbed=stubbed, changed=changed,
                        retires=retires)
    return {row["test"]: row for row in rows}, matrix.red_problems(rows)


@pytest.mark.parametrize("end, kind", [
    (("t", "failure", ASSERT), "assertion"),
    (("t", "failure", CRASH), "crashed"),
    (("t", "error", "fixture 'ledger' not found"), "crashed"),
    (("t", "passed"), "passed"),
    (("t", "skipped"), "skipped"),
])
def test_red_kind_reads_any_junit_outcome(end, kind):
    """Asked of any run's report, not only inside the red rule."""
    (detail,) = details(end).values()
    assert matrix.red_kind(detail) == kind
    assert matrix.red_kind(None) == "missing"


def test_a_new_test_red_at_an_assertion_is_red():
    rows, problems = _one(details(("t", "failure", ASSERT)))
    assert rows["tests.test_x::t"]["red"] == "assertion" and problems == []


def test_a_new_test_that_crashed_in_a_collected_run_is_red():
    rows, problems = _one(details(("t", "failure", CRASH)))
    assert rows["tests.test_x::t"]["red"] == "crashed" and problems == []
    rows, problems = _one(details(("t", "error", "fixture 'ledger' not found")))
    assert rows["tests.test_x::t"]["red"] == "crashed" and problems == []


def test_a_new_test_that_passed_before_the_implementation_is_still_refused():
    _, problems = _one(details(("t", "passed")))
    assert problems == ["tests.test_x::t passed before the implementation exists"]


def test_a_new_test_that_was_skipped_is_still_refused():
    _, problems = _one(details(("t", "skipped")))
    assert problems == ["tests.test_x::t was skipped, so it proves nothing"]


def test_a_file_no_run_collected_is_still_refused():
    _, problems = _one({"::tests.test_x": COLLECTION},
                       _uncollected("ImportError: cannot import name 'Zeile'"))
    assert problems == ["::tests.test_x failed in the stubbed run, but not at an"
                        " assertion (ImportError: cannot import name 'Zeile')"]
    _, problems = _one(_uncollected("ModuleNotFoundError: No module named 'shop'"))
    assert problems == ["::tests.test_x failed, but not at an assertion"
                        " (ModuleNotFoundError: No module named 'shop')"]


def test_a_crash_that_fails_an_assertion_under_the_stub_is_an_assertion():
    rows, problems = _one(details(("t", "failure", IMPORT)),
                          details(("t", "failure", ASSERT)))
    row = rows["tests.test_x::t"]

    assert (row["red"], row["stubbed"]) == ("crashed", "assertion") and problems == []
    counted = matrix.summary(matrix.build({}, details(("t", "failure", IMPORT)), None,
                                          stubbed=details(("t", "failure", ASSERT))))
    assert (counted["red_by_assertion"], counted["red_by_stub"],
            counted["red_by_crash"]) == (1, 1, 0)


def test_a_test_that_passes_in_the_stubbed_run_is_refused_whatever_the_plain_run_said():
    """It asserts nothing the implementation has to provide."""
    for plain in (("t", "failure", CRASH), ("t", "failure", ASSERT)):
        _, problems = _one(details(plain), details(("t", "passed")))
        assert problems == ["tests.test_x::t passes on an implementation that does"
                            " nothing"]


def test_a_crash_the_stubbed_run_skipped_is_refused_as_skipped():
    _, problems = _one(details(("t", "failure", CRASH)), details(("t", "skipped")))
    assert problems == ["tests.test_x::t was skipped in the stubbed run, so it"
                        " proves nothing"]


# The cells where the two runs disagree, each pinned by name: a pass in either
# run refuses, an assertion in either run is red, a skip refuses only where no
# assertion was reached.


def test_cell_passed_in_the_plain_run_and_an_assertion_under_the_stub_is_refused():
    _, problems = _one(details(("t", "passed")), details(("t", "failure", ASSERT)))
    assert problems == ["tests.test_x::t passed before the implementation exists"]


def test_cell_skipped_in_the_plain_run_and_an_assertion_under_the_stub_is_red():
    rows, problems = _one(details(("t", "skipped")), details(("t", "failure", ASSERT)))
    assert problems == []
    assert matrix.summary(matrix.Rows(rows.values()))["red_by_assertion"] == 1


def test_cell_an_assertion_in_the_plain_run_and_skipped_under_the_stub_is_red():
    rows, problems = _one(details(("t", "failure", ASSERT)), details(("t", "skipped")))
    assert problems == []
    assert matrix.summary(matrix.Rows(rows.values()))["red_by_assertion"] == 1


def test_cell_skipped_in_the_plain_run_and_a_crash_under_the_stub_is_refused_as_skipped():
    _, problems = _one(details(("t", "skipped")), details(("t", "failure", CRASH)))
    assert problems == ["tests.test_x::t was skipped, so it proves nothing"]


def test_a_changed_test_that_crashed_is_red():
    """In a Task of type `change`, which may change a test that was there."""
    base = details(("t", "passed"))
    rows, problems = _one(details(("t", "failure", CRASH)), base=base,
                          changed=["tests.test_x::t"], retires=True)
    assert rows["tests.test_x::t"]["kind"] == "retired" and problems == []


def test_the_summary_and_the_table_name_both_kinds_of_red():
    red = details(("a", "failure", ASSERT), ("b", "failure", CRASH))
    green = details(("a", "passed"), ("b", "passed"))
    rows = matrix.build({}, red, green)

    assert matrix.summary(rows) == {
        "new": 2, "changed": 0, "existing": 0, "removed": 0, "red_by_assertion": 1,
        "red_by_stub": 0, "red_by_crash": 1, "green": 2, "problems": 0}
    assert "| `tests.test_x::b` | new | — | crashed | passed |" in matrix.table(rows)
    assert matrix.green_problems(rows) == []


def test_a_test_the_cross_check_appends_is_red_by_an_assertion_or_a_crash():
    """A crash on an input the Specification allows is what a cross-check is for."""
    before = details(("k1", "passed"))
    cross = details(("k1", "passed"), ("k4_sign", "failure", ASSERT),
                    ("k4_empty", "failure", "IndexError: list index out of range"),
                    ("k4_later", "skipped"))
    added = matrix.cross_added(details(("k1", "failure", ASSERT)), None, cross)

    assert matrix.cross_problems(before, cross, added) == [
        "tests.test_x::k4_later was skipped, so it shows nothing"]


# --- a package sealed before the rule ------------------------------------------
#
# A package's matrix is rebuilt by `verify` from its stored reports and compared
# row by row. One sealed while only an assertion was red holds `error` where a
# crash is, and was judged by that rule; it is read by it still.


def test_the_rule_before_writes_error_and_counts_only_an_assertion():
    red = details(("crash", "failure", CRASH), ("asserted", "failure", ASSERT))
    stubbed = details(("crash", "failure", CRASH), ("asserted", "passed"))

    rows = matrix.build({}, red, None, stubbed=stubbed, crash_is_red=False)

    assert [(row["red"], row["stubbed"]) for row in rows] == [
        ("assertion", "passed"), ("error", "error")]
    assert matrix.red_problems(rows) == [
        "tests.test_x::crash failed in the stubbed run, but not at an assertion"
        f" ({CRASH})"]


# --- the same failure with and without the implementation ------------------------
#
# Since a crash is red, a broken test — a call with a wrong argument, a name it
# never defined — passes the test gate and is found at the green gate. Where a
# test of the Task ends the green run with the very exception text it had in a
# red run, the implementation changed nothing about it: the test may be wrong.


def test_a_test_that_fails_the_same_way_with_and_without_the_implementation_is_named():
    base = details(("old", "passed"))
    red = details(("old", "passed"), ("broken", "failure", "NameError: name 'x'"),
                  ("fixed", "failure", "NameError: name 'y'"),
                  ("asserts", "failure", ASSERT))
    green = details(("old", "failure", "NameError: name 'x'"),
                    ("broken", "failure", "NameError: name 'x'"),
                    ("fixed", "passed"), ("asserts", "failure", "assert 2 == 3"))

    rows = matrix.build(base, red, green)

    assert matrix.failing_alike(rows, green) == ["tests.test_x::broken"]


def test_the_stubbed_run_s_text_counts_as_the_red_run_s():
    plain = {"::tests.test_x": COLLECTION}
    stubbed = details(("broken", "failure", "FileNotFoundError: rules.json"))
    green = details(("broken", "failure", "FileNotFoundError: rules.json"))

    rows = matrix.build({}, plain, green, stubbed=stubbed)

    assert matrix.failing_alike(rows, green) == ["tests.test_x::broken"]
    assert matrix.failing_alike(rows, details(("broken", "passed"))) == []
