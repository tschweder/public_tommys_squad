"""tests/test_matrix_old_tests.py — a Task that changes the tests that were there.

In the second wave of the bmd comparison of 2026-12-13 two Tasks failed
because their acceptance ran test files that already existed
(bench-results/compare-bmd-v2-2026-12-13, REPORT.md, finding 2):

- Task 111 (``tests/test_geld.py`` was the test path and the acceptance).
  Attempt 327: the test Worker renamed the file's existing tests — it dropped
  the ids of an earlier Task's criteria from their names — and the matrix read
  them as new and refused them: "…test_anderer_text_ist_kein_datum[31_februar]
  passed before the implementation exists". Its next attempt (331) wrote the
  file anew without the 108 tests it had held, the test gate let that through,
  and attempts 334 and 335 of the implementation were refused for it — "…
  test_k1_betrag_aus_int_und_decimal is missing in the green run (and 105
  more)" — which no implementation can mend.
- Task 116 (a broken test helper). Attempts 329 and 330: "…passed before the
  implementation exists" for 91 and 36 tests. The base report of that
  execution holds no test at all: the Acceptance Command named the new file
  ``tests/test_waehrung_hilfe.py``, which the base commit does not have, and
  pytest collected nothing — so every test of ``tests/test_waehrung.py`` looked
  new.

What the matrix knows now: each test is new, retired or existing against the
base commit, by its definition, and a parametrized test case by case. A new
test, and a retired test in its new form, must be red; an existing one must be
green after — and before, unless it failed on the base commit — and stay: only
a Task of type ``change`` retires a test, and in every other Task one that was
changed, or that the red run no
longer holds, is refused at the test gate by name. No list of the
Specification permits it; a package sealed while one did is still read by that
rule. The base run stands in an empty file for a test file the Task adds. And
a Task whose implementation changes a test its Acceptance Command runs is
refused when it is filed, with the way that does prove a repaired test helper.

The first half needs nothing but the repository. The real Task Executions are
skipped unless ``TOMSQUAD_DOCKER == "1"``, which the check service sets.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import (carry, evidence, gates, matrix, queue, stages,  # noqa: E402
                      verify)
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

PROFILES = Path(__file__).resolve().parent.parent / "profiles"

# ---------------------------------------------------------------------------
# What a change did to the tests that were there — read from two texts


OLD = '''"""The money tests."""
from decimal import Decimal

import pytest

from geld import betrag, verteilen

DREI = [Decimal(1)] * 3


def _summe(werte):
    return sum(werte)


def test_k1_betrag():
    assert betrag(7) == Decimal("7")


def test_k2_summe_bleibt():
    assert _summe(verteilen(Decimal("10.00"), DREI)) == Decimal("10.00")


@pytest.mark.parametrize("wert", ["1", "2"], ids=["eins", "zwei"])
def test_k3_betrag_aus_text(wert):
    assert betrag(wert) == Decimal(wert)


class TestK4:
    def test_k4_rest_an_letzte_zeile(self):
        assert verteilen(Decimal("10.00"), DREI)[-1] == Decimal("3.34")
'''


def _changes(new, old=OLD):
    return matrix.test_changes({"tests/test_geld.py": old}, {"tests/test_geld.py": new})


def test_a_test_appended_with_a_new_import_changes_no_test_that_was_there():
    new = OLD.replace("from geld import betrag, verteilen",
                      "from geld import betrag, rest_zeile, verteilen") + (
        "\n\ndef test_k5_rest_zeile():\n    assert rest_zeile(DREI) == 0\n")
    # A comment and a docstring are no part of a definition either.
    new = new.replace('"""The money tests."""', '"""The money tests, extended."""')

    assert _changes(new) == {"changed": [], "renamed": {}, "why": {}, "cases": {}}


def test_a_test_whose_own_text_changed_is_changed():
    new = OLD.replace('verteilen(Decimal("10.00"), DREI)[-1] == Decimal("3.34")',
                      'verteilen(Decimal("10.00"), DREI)[0] == Decimal("3.34")')

    assert _changes(new)["changed"] == ["tests.test_geld.TestK4::test_k4_rest_an_letzte_zeile"]


def test_a_test_whose_helper_or_constant_changed_is_changed_and_only_that_one():
    helper = OLD.replace("    return sum(werte)", "    return sum(werte, Decimal(0))")
    constant = OLD.replace("DREI = [Decimal(1)] * 3", "DREI = [Decimal(2)] * 3")

    assert _changes(helper)["changed"] == ["tests.test_geld::test_k2_summe_bleibt"]
    assert _changes(constant)["changed"] == [
        "tests.test_geld.TestK4::test_k4_rest_an_letzte_zeile",
        "tests.test_geld::test_k2_summe_bleibt"]


def test_a_parameter_list_and_a_fixture_taken_by_name_are_part_of_a_test():
    cases = OLD.replace('["1", "2"], ids=["eins", "zwei"]', '["1"], ids=["eins"]')
    fixture = OLD.replace("def test_k1_betrag():", "@pytest.fixture\ndef sieben():\n"
                          "    return 7\n\n\ndef test_k1_betrag(sieben):")
    fixture_moved = fixture.replace("    return 7", "    return 8")

    assert _changes(cases)["changed"] == ["tests.test_geld::test_k3_betrag_aus_text"]
    assert _changes(fixture_moved, old=fixture)["changed"] == [
        "tests.test_geld::test_k1_betrag"]


def test_a_test_under_another_name_is_read_as_the_one_it_was():
    """Attempt 327: `test_k1_betrag_ist_decimal` came back as
    `test_betrag_ist_decimal`, body and parameters as they were."""
    new = (OLD.replace("def test_k1_betrag():", "def test_betrag():")
              .replace("def test_k3_betrag_aus_text(", "def test_betrag_aus_text("))

    assert _changes(new) == {"changed": [], "why": {}, "cases": {}, "renamed": {
        "tests.test_geld::test_betrag": "tests.test_geld::test_k1_betrag",
        "tests.test_geld::test_betrag_aus_text": "tests.test_geld::test_k3_betrag_aus_text"}}


def test_a_file_that_does_not_parse_is_read_by_its_names():
    nothing = {"changed": [], "renamed": {}, "why": {}, "cases": {}}
    assert _changes("def test_k1_betrag(:\n") == nothing
    assert matrix.test_changes({"tests/x.js": "a"}, {"tests/x.js": "b"}) == nothing


# ---------------------------------------------------------------------------
# The Specification's list, and what it covered
#
# Until a Task had to be of type `change` to retire a test, a Specification
# named the tests its Task might remove under a heading of its own. No Task
# judged now is read by it; a package sealed then still is, so the reading
# stays.


BODY = ("## Goal\n\nThe rest goes to the largest line.\n\n"
        "## Tests it may remove\n\n"
        "- `tests/test_geld.py::test_k3_betrag_aus_text` — `betrag` takes no text now\n"
        "- tests/test_alt.py\n\n"
        "## Acceptance criteria\n\n- K1: the rest goes to the largest line.\n")


def test_the_tests_it_may_remove_are_read_from_their_section():
    assert matrix.removable(BODY) == ["tests/test_geld.py::test_k3_betrag_aus_text",
                                      "tests/test_alt.py"]
    assert matrix.removable("## Goal\n\n- `tests/test_x.py`\n") == []


def test_an_entry_names_its_test_by_the_first_code_span_anywhere_in_the_line():
    # Task 128 of the acceptance run of 2026-12-14: the Planner wrote the
    # section as prose, and the entry was read as its first word, "Alle".
    body = ("## Tests it may remove\n\n"
            "- Alle Tests in `tests/test_cli.py`, die eine Ausgabe mit den Dateien"
            " in `beispiele/erwartet` vergleichen (Fassung 2.0).\n")
    assert matrix.removable(body) == ["tests/test_cli.py"]
    assert matrix.permitted("tests.test_cli::test_k1_argumente_in_anderer_reihenfolge",
                            matrix.removable(body))


@pytest.mark.parametrize("name,permitted", [
    ("tests.test_geld::test_k3_betrag_aus_text[eins]", True),
    ("tests.test_geld::test_k3_betrag_aus_text", True),
    ("tests.test_geld::test_k3_betrag_aus_text_neu", False),
    ("tests.test_alt::test_irgendwas", True),
    ("tests.test_alt.TestAlt::test_x", True),
    ("tests.test_geld::test_k1_betrag", False),
])
def test_an_entry_covers_its_test_its_cases_or_its_file(name, permitted):
    assert matrix.permitted(name, matrix.removable(BODY)) is permitted


# ---------------------------------------------------------------------------
# The rules


PASS = {"outcome": "passed"}
ASSERT = {"outcome": "failure", "message": "assert 1 == 2"}
ERROR = {"outcome": "failure", "message": "TypeError: verteilen() takes 2"}


def _rows(base, red, green=None, **told):
    return matrix.build(base, red, green, **told)


def test_an_existing_test_the_red_run_no_longer_holds_is_refused_by_name():
    """Attempt 331 passed the test gate without 108 of the tests it had."""
    base = {"tests.test_geld::test_k1_betrag": PASS, "tests.test_geld::test_k2_alt": PASS}
    red = {"tests.test_geld::test_k1_betrag": PASS, "tests.test_geld::test_k5_neu": ASSERT}

    assert matrix.red_problems(_rows(base, red)) == [
        "tests.test_geld::test_k2_alt was in the suite before the Task and is not in"
        " the red run — an existing test stays as it is in this Task; a Task that"
        " replaces a rule is filed with `type: \"change\"`"]


def test_read_by_the_rule_before_a_test_the_specification_names_may_go():
    """What a package sealed while the list counted holds: the test gone at
    red and at green, and nothing said."""
    base = {"tests.test_geld::test_k3_betrag_aus_text[eins]": PASS,
            "tests.test_geld::test_k1_betrag": PASS}
    red = {"tests.test_geld::test_k1_betrag": PASS, "tests.test_geld::test_k5_neu": ASSERT}
    green = {"tests.test_geld::test_k1_betrag": PASS, "tests.test_geld::test_k5_neu": PASS}
    rows = _rows(base, red, green, per_case=False, removable=matrix.removable(BODY))

    assert matrix.red_problems(rows) == []
    assert matrix.green_problems(rows) == []
    assert matrix.old_tests(rows) == {
        "removed": ["tests.test_geld::test_k3_betrag_aus_text[eins]"], "changed": []}
    assert matrix.summary(rows)["removed"] == 1


def test_an_unchanged_existing_test_needs_no_red_and_a_changed_one_does():
    """In a Task of type `change`: the changed test is the retired one in its
    new form, and that form must fail first."""
    base = {"tests.test_geld::test_k1_betrag": PASS,
            "tests.test_geld::test_k4_rest": PASS}
    red = {"tests.test_geld::test_k1_betrag": PASS,
           "tests.test_geld::test_k4_rest": PASS}
    changed = ["tests.test_geld::test_k4_rest"]

    rows = _rows(base, red, changed=changed, retires=True)
    assert [row["kind"] for row in rows] == [matrix.EXISTING, matrix.RETIRED]
    assert matrix.red_problems(rows) == [
        "tests.test_geld::test_k4_rest was changed and passed before the"
        " implementation exists"]

    red["tests.test_geld::test_k4_rest"] = ASSERT
    green = {name: PASS for name in base}
    rows = _rows(base, red, green, changed=changed, retires=True)
    assert matrix.red_problems(rows) == [] and matrix.green_problems(rows) == []
    assert matrix.old_tests(rows) == {"removed": [],
                                      "changed": ["tests.test_geld::test_k4_rest"]}


def test_a_changed_test_is_red_by_a_crash_as_a_new_one_is():
    """verteilen() does not take the new argument yet: the changed test was
    collected and crashed, which is red."""
    base = {"tests.test_geld::test_k4_rest": PASS}
    rows = _rows(base, {"tests.test_geld::test_k4_rest": ERROR},
                 changed=["tests.test_geld::test_k4_rest"], retires=True)

    assert rows[0]["red"] == "crashed"
    assert matrix.red_problems(rows) == []


def test_a_test_changed_after_its_red_run_is_refused_at_green():
    base = {"tests.test_geld::test_k1_betrag": PASS}
    red = {"tests.test_geld::test_k1_betrag": PASS, "tests.test_geld::test_k5_neu": ASSERT}
    green = {name: PASS for name in red}

    rows = _rows(base, red, green, altered=["tests.test_geld::test_k1_betrag"])
    assert matrix.green_problems(rows) == [
        "tests.test_geld::test_k1_betrag was changed after its red run — a test"
        " changes in the test Stage, where it must fail first"]


def test_a_renamed_test_is_one_sentence_naming_both():
    base = {"tests.test_geld::test_k1_betrag_ist_decimal[str_ganz]": PASS}
    red = {"tests.test_geld::test_betrag_ist_decimal[str_ganz]": PASS,
           "tests.test_geld::test_k1_neu": ASSERT}

    rows = _rows(base, red, renamed={
        "tests.test_geld::test_betrag_ist_decimal": "tests.test_geld::test_k1_betrag_ist_decimal"})
    assert matrix.red_problems(rows) == [
        "tests.test_geld::test_betrag_ist_decimal[str_ganz] is"
        " tests.test_geld::test_k1_betrag_ist_decimal[str_ganz] renamed — an"
        " existing test keeps its name"]


def test_a_file_no_run_could_collect_is_refused_once_not_per_test():
    base = {"tests.test_geld::test_k1_betrag": PASS}
    red = {"::tests.test_geld": {"outcome": "error", "message": "collection failure"}}

    problems = matrix.red_problems(_rows(base, red))
    assert len(problems) == 1 and problems[0].startswith("::tests.test_geld failed")


# ---------------------------------------------------------------------------
# Case by case: a rule the owner replaces, in a parametrized test
#
# In the benchmark run of 2026-12-14 the second wave of zins changed one
# rate, and its tests were one parametrized function. One edited entry made
# every case of the function a changed test; the case that was edited was gone
# under its old name, which no list of the Specification excused; and the only
# way through the gate lost the cases nobody had touched. The matrix now reads
# a parametrized test case by case: a case whose own entry and whose function
# read as on the base commit is the existing test it was.


ZINS = '''import pytest

from zins import zinsen


@pytest.mark.parametrize("betrag, tage, erwartet", [
    (1000, 30, 4),
    (1000, 360, 50),
])
def test_k1_zinsen(betrag, tage, erwartet):
    assert zinsen(betrag, tage) == erwartet


def test_k2_null_tage():
    assert zinsen(1000, 0) == 0
'''
# The owner replaced the rate: a year now gives 60, a month still 4.
ZINS_2 = ZINS.replace("(1000, 360, 50)", "(1000, 360, 60)")
MONAT = "tests.test_zins::test_k1_zinsen[1000-30-4]"
JAHR_ALT = "tests.test_zins::test_k1_zinsen[1000-360-50]"
JAHR_NEU = "tests.test_zins::test_k1_zinsen[1000-360-60]"
NULL = "tests.test_zins::test_k2_null_tage"


def _zins_changes(new, old=ZINS):
    return matrix.test_changes({"tests/test_zins.py": old}, {"tests/test_zins.py": new})


def _told(compared, **more):
    """What a caller hands `build` of what `test_changes` found."""
    return {"changed": compared["changed"], "renamed": compared["renamed"],
            "cases": compared["cases"], "why": compared["why"], **more}


def test_one_edited_expected_value_gives_one_new_one_retired_and_the_rest_existing():
    """The zins case: one new red case, one retired case, and the untouched
    case as existing — with no problem reported in a Task of type `change`."""
    compared = _zins_changes(ZINS_2)
    assert compared["changed"] == ["tests.test_zins::test_k1_zinsen"]
    assert compared["cases"] == {"tests.test_zins::test_k1_zinsen": {
        "before": ["1000-30-4", "1000-360-50"], "after": ["1000-30-4", "1000-360-60"],
        "kept": ["1000-30-4"]}}

    base = {MONAT: PASS, JAHR_ALT: PASS, NULL: PASS}
    red = {MONAT: PASS, JAHR_NEU: ASSERT, NULL: PASS}
    green = {MONAT: PASS, JAHR_NEU: PASS, NULL: PASS}
    rows = _rows(base, red, green, **_told(compared, retires=True))

    assert {row["test"]: row["kind"] for row in rows} == {
        MONAT: matrix.EXISTING, JAHR_ALT: matrix.RETIRED, JAHR_NEU: matrix.NEW,
        NULL: matrix.EXISTING}
    assert matrix.red_problems(rows) == []
    assert matrix.green_problems(rows) == []
    assert matrix.old_tests(rows) == {"removed": [JAHR_ALT], "changed": []}
    counted = matrix.summary(rows)
    assert (counted["new"], counted["changed"], counted["removed"],
            counted["problems"]) == (1, 0, 1, 0)


def test_the_new_case_must_be_red_like_any_new_test():
    compared = _zins_changes(ZINS_2)
    base = {MONAT: PASS, JAHR_ALT: PASS, NULL: PASS}
    red = {MONAT: PASS, JAHR_NEU: PASS, NULL: PASS}

    assert matrix.red_problems(_rows(base, red, **_told(compared, retires=True))) == [
        f"{JAHR_NEU} passed before the implementation exists"]


def test_an_untouched_case_must_be_green_before_and_after():
    compared = _zins_changes(ZINS_2)
    base = {MONAT: PASS, JAHR_ALT: PASS, NULL: PASS}
    red = {MONAT: PASS, JAHR_NEU: ASSERT, NULL: PASS}
    green = {MONAT: ASSERT, JAHR_NEU: PASS, NULL: PASS}

    rows = _rows(base, red, green, **_told(compared, retires=True))
    assert matrix.green_problems(rows) == [f"{MONAT} is failure in the green run"]


def test_a_case_that_kept_its_id_and_changed_its_entry_is_retired_in_a_new_form():
    """With fixed ids the edited case keeps its name: it is the retired test
    in its new form, and must be red; the other case is the test it was."""
    old = ZINS.replace("    (1000, 30, 4),\n    (1000, 360, 50),\n]",
                       "    (1000, 30, 4),\n    (1000, 360, 50),\n], ids=[\"monat\", \"jahr\"]")
    compared = _zins_changes(old.replace("(1000, 360, 50)", "(1000, 360, 60)"), old)
    assert compared["cases"]["tests.test_zins::test_k1_zinsen"]["kept"] == ["monat"]
    monat, jahr = ("tests.test_zins::test_k1_zinsen[monat]",
                   "tests.test_zins::test_k1_zinsen[jahr]")
    base = {monat: PASS, jahr: PASS, NULL: PASS}

    rows = _rows(base, {monat: PASS, jahr: PASS, NULL: PASS},
                 **_told(compared, retires=True))
    assert {row["test"]: row["kind"] for row in rows} == {
        monat: matrix.EXISTING, jahr: matrix.RETIRED, NULL: matrix.EXISTING}
    assert matrix.red_problems(rows) == [
        f"{jahr} was changed and passed before the implementation exists"]

    rows = _rows(base, {monat: PASS, jahr: ASSERT, NULL: PASS},
                 {monat: PASS, jahr: PASS, NULL: PASS}, **_told(compared, retires=True))
    assert matrix.red_problems(rows) == [] and matrix.green_problems(rows) == []
    assert matrix.old_tests(rows) == {"removed": [], "changed": [jahr]}


def test_entries_no_id_can_be_read_from_are_named_by_their_place():
    """`Decimal("…")` has no id of its own: pytest names the case after the
    argument and the entry's place, and so does the matrix."""
    old = ZINS.replace("(1000, 30, 4)", '(Decimal("1000"), 30, Decimal("4.17"))') \
              .replace("(1000, 360, 50)", '(Decimal("1000"), 360, Decimal("50.00"))') \
              .replace("import pytest", "from decimal import Decimal\n\nimport pytest")
    new = old.replace('Decimal("50.00")', 'Decimal("60.00")')

    assert _zins_changes(new, old)["cases"] == {"tests.test_zins::test_k1_zinsen": {
        "before": ["betrag0-30-erwartet0", "betrag1-360-erwartet1"],
        "after": ["betrag0-30-erwartet0", "betrag1-360-erwartet1"],
        "kept": ["betrag0-30-erwartet0"]}}


def test_a_case_added_to_the_list_changes_no_case_that_was_there():
    """A `feature` may add a case to a parametrized test that exists."""
    compared = _zins_changes(ZINS.replace("    (1000, 360, 50),\n",
                                          "    (1000, 360, 50),\n    (2000, 360, 100),\n"))
    neu = "tests.test_zins::test_k1_zinsen[2000-360-100]"
    base = {MONAT: PASS, JAHR_ALT: PASS, NULL: PASS}
    red = {MONAT: PASS, JAHR_ALT: PASS, neu: ASSERT, NULL: PASS}

    rows = _rows(base, red, **_told(compared))
    assert [row["kind"] for row in rows] == [matrix.EXISTING, matrix.EXISTING,
                                             matrix.NEW, matrix.EXISTING]
    assert matrix.red_problems(rows) == []


def test_a_changed_function_body_changes_every_case():
    compared = _zins_changes(ZINS_2.replace("== erwartet", "== erwartet + 0"))
    assert compared["cases"] == {}
    base = {MONAT: PASS, JAHR_ALT: PASS, NULL: PASS}
    red = {MONAT: ASSERT, JAHR_NEU: ASSERT, NULL: PASS}

    rows = _rows(base, red, **_told(compared, retires=True))
    assert {row["test"]: row["kind"] for row in rows} == {
        MONAT: matrix.RETIRED, JAHR_ALT: matrix.RETIRED, JAHR_NEU: matrix.NEW,
        NULL: matrix.EXISTING}


@pytest.mark.parametrize("old, new", [
    # Two entries with one id: how they are told apart is the runner's.
    (ZINS.replace("(1000, 360, 50)", "(1000, 30, 4)"),
     ZINS.replace("(1000, 360, 50)", "(1000, 30, 4)").replace("(1000, 30, 4),\n]",
                                                             "(1000, 30, 5),\n]")),
    # A second list of parameters on the same function.
    (ZINS.replace("def test_k1_zinsen(betrag, tage, erwartet)",
                  "@pytest.mark.parametrize(\"x\", [1])\n"
                  "def test_k1_zinsen(betrag, tage, erwartet, x)"),
     ZINS_2.replace("def test_k1_zinsen(betrag, tage, erwartet)",
                    "@pytest.mark.parametrize(\"x\", [1])\n"
                    "def test_k1_zinsen(betrag, tage, erwartet, x)")),
])
def test_a_list_the_matrix_cannot_read_case_by_case_changes_every_case(old, new):
    compared = _zins_changes(new, old)

    assert compared["changed"] == ["tests.test_zins::test_k1_zinsen"]
    assert compared["cases"] == {}


# The same test with its cases in a list of the file, as a model very often
# writes them: bound once, written out, and used by the one `parametrize`.
ZINS_LIST = '''import pytest

from zins import zinsen

FAELLE = [
    (1000, 30, 4),
    (1000, 360, 50),
]


@pytest.mark.parametrize("betrag, tage, erwartet", FAELLE)
def test_k1_zinsen(betrag, tage, erwartet):
    assert zinsen(betrag, tage) == erwartet


def test_k2_null_tage():
    assert zinsen(1000, 0) == 0
'''
ZINS_LIST_2 = ZINS_LIST.replace("(1000, 360, 50)", "(1000, 360, 60)")


def test_a_list_bound_once_in_the_file_is_read_case_by_case_in_a_change_task():
    """The zins case with the list behind a name: one new red case, one
    retired case, the untouched case an existing test, and no problem."""
    compared = _zins_changes(ZINS_LIST_2, ZINS_LIST)
    assert compared["changed"] == ["tests.test_zins::test_k1_zinsen"]
    assert compared["cases"] == {"tests.test_zins::test_k1_zinsen": {
        "before": ["1000-30-4", "1000-360-50"], "after": ["1000-30-4", "1000-360-60"],
        "kept": ["1000-30-4"]}}

    base = {MONAT: PASS, JAHR_ALT: PASS, NULL: PASS}
    red = {MONAT: PASS, JAHR_NEU: ASSERT, NULL: PASS}
    green = {MONAT: PASS, JAHR_NEU: PASS, NULL: PASS}
    rows = _rows(base, red, green, **_told(compared, retires=True))

    assert {row["test"]: row["kind"] for row in rows} == {
        MONAT: matrix.EXISTING, JAHR_ALT: matrix.RETIRED, JAHR_NEU: matrix.NEW,
        NULL: matrix.EXISTING}
    assert matrix.red_problems(rows) == [] and matrix.green_problems(rows) == []
    assert matrix.retired(rows) == [{"test": JAHR_ALT, "how": "removed"}]


def test_the_same_edit_of_a_list_in_the_file_is_refused_in_a_feature():
    compared = _zins_changes(ZINS_LIST_2, ZINS_LIST)
    base = {MONAT: PASS, JAHR_ALT: PASS, NULL: PASS}
    red = {MONAT: PASS, JAHR_NEU: ASSERT, NULL: PASS}

    assert matrix.red_problems(_rows(base, red, **_told(compared))) == [
        f"{JAHR_ALT} was in the suite before the Task and is not in the red run — an"
        " existing test stays as it is in this Task; a Task that replaces a rule is"
        " filed with `type: \"change\"`"]


def test_a_case_appended_to_a_list_in_the_file_is_allowed_in_a_feature():
    compared = _zins_changes(ZINS_LIST.replace(
        "    (1000, 360, 50),\n", "    (1000, 360, 50),\n    (2000, 360, 100),\n"),
        ZINS_LIST)
    neu = "tests.test_zins::test_k1_zinsen[2000-360-100]"
    base = {MONAT: PASS, JAHR_ALT: PASS, NULL: PASS}
    red = {MONAT: PASS, JAHR_ALT: PASS, neu: ASSERT, NULL: PASS}

    rows = _rows(base, red, **_told(compared))
    assert [row["kind"] for row in rows] == [matrix.EXISTING, matrix.EXISTING,
                                             matrix.NEW, matrix.EXISTING]
    assert matrix.red_problems(rows) == []


def test_two_tests_that_share_a_list_are_each_read_by_their_own_cases():
    old = ZINS_LIST + (
        "\n\n@pytest.mark.parametrize(\"betrag, tage, erwartet\", FAELLE,"
        " ids=[\"monat\", \"jahr\"])\n"
        "def test_k3_nie_negativ(betrag, tage, erwartet):\n"
        "    assert zinsen(betrag, tage) >= 0\n")
    compared = _zins_changes(old.replace("(1000, 360, 50)", "(1000, 360, 60)"), old)

    assert compared["cases"] == {
        "tests.test_zins::test_k1_zinsen": {
            "before": ["1000-30-4", "1000-360-50"],
            "after": ["1000-30-4", "1000-360-60"], "kept": ["1000-30-4"]},
        "tests.test_zins::test_k3_nie_negativ": {
            "before": ["monat", "jahr"], "after": ["monat", "jahr"], "kept": ["monat"]}}


@pytest.mark.parametrize("unsafe", [
    # Bound a second time.
    lambda text: text + "\nFAELLE = FAELLE[:1]\n",
    lambda text: text + "\nFAELLE += [(1, 1, 0)]\n",
    # Built, not written out.
    lambda text: text.replace("FAELLE = [", "FAELLE = list([").replace("),\n]", "),\n])"),
    lambda text: text.replace("),\n]", "),\n] + []"),
    # Extended, changed or read after it was written.
    lambda text: text + "\nFAELLE.append((1, 1, 0))\n",
    lambda text: text + "\nFAELLE[1] = (1000, 360, 50)\n",
    lambda text: text + "\n\ndef test_k9_erster():\n    FAELLE[0] = (1, 1, 1)\n",
    lambda text: text + "\n\ndef _aendert():\n    global FAELLE\n    FAELLE = []\n",
    # Bound again where no assignment shows it.
    lambda text: text + "\nmatch [(1000, 360, 50)]:\n    case [*FAELLE]:\n        y = 1\n",
    lambda text: text + ("\ntry:\n    y = 1 / 0\nexcept ZeroDivisionError as FAELLE:\n"
                         "    y = 2\n"),
    lambda text: text + "\n\ndef _holt():\n    import faelle as FAELLE\n",
    # Not this file's.
    lambda text: text.replace("FAELLE = [\n    (1000, 30, 4),\n    (1000, 360, 50),\n]",
                              "from faelle import FAELLE"),
])
def test_a_list_that_is_not_written_once_and_only_read_by_parametrize_stays_one_definition(
        unsafe):
    """The safeguards of a list behind a name: anything that could make the
    list another one than its text says leaves the function one definition,
    where an edit changes every case."""
    old = unsafe(ZINS_LIST)
    assert old != ZINS_LIST
    new = old.replace("(1000, 360, 50)", "(1000, 360, 60)", 1)
    if new == old:      # the imported list: the edit is to the function's ids
        new = old.replace("FAELLE)", "FAELLE, ids=[\"a\", \"b\"])")
    compared = _zins_changes(new, old)

    assert "tests.test_zins::test_k1_zinsen" in compared["changed"]
    assert compared["cases"] == {}


# ---------------------------------------------------------------------------
# A parametrized test the matrix cannot read case by case
#
# Where the cases cannot be told apart — the list is built, the test has two
# lists, pytest names the cases in a way the text does not show — the function
# stays one definition, and an edit to one entry changes every case. The
# refusal then says that, and what can be done: nothing that leads nowhere.

BUILT = ZINS_LIST.replace("FAELLE = [\n    (1000, 30, 4),\n    (1000, 360, 50),\n]",
                          "FAELLE = list([\n    (1000, 30, 4),\n    (1000, 360, 50),\n])")
BUILT_2 = BUILT.replace("(1000, 360, 50)", "(1000, 360, 60)")
K1 = "tests.test_zins::test_k1_zinsen"
OWNER_HAS_TO = ("this Task cannot retire one case of this test: the owner has to give"
                " it a shape the gate reads case by case — one `parametrize`, its"
                " entries and ids written out — in a commit of his own, before a Task"
                " can change one case of it")
STAYS_AND = ("an existing test stays as it is in this Task, and a Task that replaces a"
             " rule is filed with `type: \"change\"`")


def _edited_one_case(compared, *, retires):
    """The rows of the zins test after one expected value was edited: the
    month's case untouched and passing, the year's under its new id and red."""
    base = {MONAT: PASS, JAHR_ALT: PASS, NULL: PASS}
    red = {MONAT: PASS, JAHR_NEU: ASSERT, NULL: PASS}
    return _rows(base, red, **_told(compared, retires=retires))


def test_a_built_list_is_one_definition_and_the_change_task_is_told_it_cannot():
    """The list is built by a call: every case counts as changed, the
    untouched one is not red, and no edit of the test Worker's gets one case
    retired — leaving the list keeps the old case, which the new rule fails.
    The refusal says so and names who can help; it does not send the Worker
    to add a helper beside the list."""
    compared = _zins_changes(BUILT_2, BUILT)
    assert compared["cases"] == {}
    assert compared["why"][K1] == {
        "own": False, "through": ["FAELLE"], "added": [],
        "unread": {"reason": "its list `FAELLE` is built, not written out", "was": True}}

    rows = _edited_one_case(compared, retires=True)
    assert matrix.red_problems(rows) == [
        f"the gate cannot tell the cases of {K1} apart (its list `FAELLE` is built,"
        " not written out), so changing one of them changes them all, and 1 of them"
        f" was not red (`test_k1_zinsen[1000-30-4]`) — {OWNER_HAS_TO}"]
    assert "helper beside it" not in matrix.red_problems(rows)[0]
    assert [tests for tests, _sentence in matrix._red_findings(rows)] == [[MONAT]]


def test_a_feature_that_adds_to_a_built_list_is_sent_to_a_test_of_its_own():
    """In a `feature` the way through exists: the test and its list stay, and
    the new case is a test of its own."""
    appended = BUILT.replace("    (1000, 360, 50),\n", "    (1000, 360, 50),\n"
                             "    (2000, 360, 100),\n")
    compared = _zins_changes(appended, BUILT)
    base = {MONAT: PASS, JAHR_ALT: PASS, NULL: PASS}
    red = {MONAT: PASS, JAHR_ALT: PASS, NULL: PASS,
           "tests.test_zins::test_k1_zinsen[2000-360-100]": ASSERT}

    assert matrix.red_problems(_rows(base, red, **_told(compared))) == [
        f"the gate cannot tell the cases of {K1} apart (its list `FAELLE` is built,"
        " not written out), so a new or changed entry changes all of them"
        " (`test_k1_zinsen[1000-30-4]`, `test_k1_zinsen[1000-360-50]`) — leave the"
        f" test and its list as they were and put a new case into a test of its own;"
        f" {STAYS_AND}"]
    # Followed: the list as it was, the new case in a test of its own.
    own = BUILT + ("\n\ndef test_k4_zweitausend():\n"
                   "    assert zinsen(2000, 360) == 100\n")
    assert _zins_changes(own, BUILT)["changed"] == []


@pytest.mark.parametrize("shape, reason", [
    # Two lists on one function.
    (lambda text: text.replace(
        "def test_k1_zinsen(betrag, tage, erwartet)",
        "@pytest.mark.parametrize(\"x\", [1])\n"
        "def test_k1_zinsen(betrag, tage, erwartet, x)"),
     "it has more than one `parametrize`"),
    # Ids that are made, not written.
    (lambda text: text.replace("])\ndef test_k1", "], ids=str)\ndef test_k1"),
     "its ids are not a list of constants, one per entry"),
    # An entry behind a name.
    (lambda text: text.replace("    (1000, 30, 4),\n", "    MONAT,\n")
     + "\nMONAT = (1000, 30, 4)\n",
     "an entry of its list is not written out"),
])
def test_each_shape_that_is_not_read_case_by_case_says_why(shape, reason):
    old = shape(ZINS)
    assert old != ZINS
    compared = _zins_changes(old.replace("(1000, 360, 50)", "(1000, 360, 60)"), old)

    assert compared["cases"] == {}
    assert compared["why"][K1]["unread"] == {"reason": reason, "was": True}
    rows = _rows({MONAT: PASS, JAHR_ALT: PASS}, {MONAT: PASS, JAHR_NEU: ASSERT},
                 **_told(compared, retires=True))
    assert matrix.red_problems(rows) == [
        f"the gate cannot tell the cases of {K1} apart ({reason}), so changing one of"
        " them changes them all, and 1 of them was not red"
        f" (`test_k1_zinsen[1000-30-4]`) — {OWNER_HAS_TO}"]


def test_cases_the_runs_name_otherwise_are_said_to_be_named_otherwise():
    """An enum member, a hook that names cases: the text gives one id, the
    runs show another, and the cases the Worker did not touch count as
    changed. The refusal gives that reason instead of none."""
    compared = _zins_changes(ZINS_2)
    monat, alt, neu = (f"{K1}[monat]", f"{K1}[jahr-50]", f"{K1}[jahr-60]")
    rows = _rows({monat: PASS, alt: PASS}, {monat: PASS, neu: ASSERT},
                 **_told(compared, retires=True))

    assert matrix.red_problems(rows) == [
        f"the gate cannot tell the cases of {K1} apart (the runs name its cases"
        " otherwise than its text does), so changing one of them changes them all,"
        f" and 1 of them was not red (`test_k1_zinsen[monat]`) — {OWNER_HAS_TO}"]


def test_a_list_the_worker_made_unreadable_is_asked_back_as_it_was_written():
    """The base commit's list was written out; the test Worker built it. Every
    case counts as changed for that alone, and the way through is the
    Worker's: the list as it was written."""
    compared = _zins_changes(BUILT_2, ZINS_LIST)
    assert compared["why"][K1]["unread"] == {
        "reason": "its list `FAELLE` is built, not written out", "was": False}

    said = (f"{K1} can no longer be read case by case as you left it (its list"
            " `FAELLE` is built, not written out), so every case of it counts as"
            " changed")
    assert matrix.red_problems(_edited_one_case(compared, retires=True)) == [
        f"{said}, and 1 was not red (`test_k1_zinsen[1000-30-4]`) — keep its"
        " parameter list written out as it was: change an entry in its place and"
        " add a new one at the end"]
    assert matrix.red_problems(_edited_one_case(compared, retires=False))[0] == (
        f"{said} (`test_k1_zinsen[1000-30-4]`) — keep its parameter list written out"
        f" as it was and add a new entry at the end; {STAYS_AND}")
    # Followed: the list written out as it was, one entry changed in place.
    followed = _zins_changes(ZINS_LIST_2, ZINS_LIST)
    assert matrix.red_problems(_edited_one_case(followed, retires=True)) == []


def test_an_entry_of_a_list_in_the_file_that_was_not_red_is_named_as_a_changed_test():
    """A list the file binds, its cases with ids of their own: the edited
    entry keeps its name and must be red. Where it is not, the sentence is the
    one of a changed test — the list is no helper to be left as it was."""
    old = ZINS_LIST.replace("FAELLE)", "FAELLE, ids=[\"monat\", \"jahr\"])")
    compared = _zins_changes(old.replace("(1000, 360, 50)", "(1000, 360, 60)"), old)
    monat, jahr = f"{K1}[monat]", f"{K1}[jahr]"
    base = {monat: PASS, jahr: PASS}

    assert matrix.red_problems(_rows(base, dict(base), **_told(compared, retires=True))) \
        == [f"{jahr} was changed and passed before the implementation exists"]
    assert matrix.red_problems(_rows(base, dict(base), **_told(compared))) == [
        f"{jahr} is an existing test and was changed — an existing test stays as it"
        " is in this Task; a Task that replaces a rule is filed with"
        " `type: \"change\"`"]


def test_a_test_whose_own_body_changed_is_not_said_to_be_unreadable():
    """Where the function itself reads differently every case did change:
    the plain sentence, whatever shape its list has."""
    compared = _zins_changes(BUILT_2.replace("== erwartet", "== erwartet + 0"), BUILT)
    assert "unread" not in compared["why"][K1]

    assert matrix.red_problems(_edited_one_case(compared, retires=True)) == [
        f"{MONAT} was changed and passed before the implementation exists"]


# Cases named by their place: `Decimal(…)` gives no id, so pytest names each
# case after the argument and the entry's number in the list.
PLACES = '''from decimal import Decimal

import pytest

from zins import zinsen


@pytest.mark.parametrize("betrag, tage, erwartet", [
    (Decimal("1000"), 30, Decimal("4")),
    (Decimal("1000"), 180, Decimal("25")),
    (Decimal("1000"), 360, Decimal("50")),
])
def test_k1_zinsen(betrag, tage, erwartet):
    assert zinsen(betrag, tage) == erwartet
'''
P0, P1, P2 = (f"{K1}[betrag{number}-{tage}-erwartet{number}]"
              for number, tage in enumerate((30, 180, 360)))
MOVED = (f"the cases of {K1} are named by their place in its list, and 1 moved"
         " (`test_k1_zinsen[betrag1-360-erwartet1]` now runs what"
         " `test_k1_zinsen[betrag2-360-erwartet2]` ran) — keep every entry at its"
         " place: put a new or changed entry in the place of the one it replaces and"
         " add further ones at the end; an entry that is not the last cannot be taken"
         " out without another in its place")


def test_an_entry_taken_out_of_the_middle_moves_the_ones_after_it_and_is_said_so():
    """The half-year's case is retired by taking its entry out: the year's
    entry moves up one place and runs under the half-year's old id. Read by
    name it is a changed test that is not red; the refusal says what happened
    instead, and how the list has to be left."""
    moved_up = f"{K1}[betrag1-360-erwartet1]"
    compared = _zins_changes(
        PLACES.replace('    (Decimal("1000"), 180, Decimal("25")),\n', ""), PLACES)
    assert compared["cases"][K1] == {
        "before": ["betrag0-30-erwartet0", "betrag1-180-erwartet1",
                   "betrag2-360-erwartet2"],
        "after": ["betrag0-30-erwartet0", "betrag1-360-erwartet1"],
        "kept": ["betrag0-30-erwartet0"]}
    assert compared["why"][K1]["moved"] == {
        "betrag1-360-erwartet1": "betrag2-360-erwartet2"}

    base = {P0: PASS, P1: PASS, P2: PASS}
    red = {P0: PASS, moved_up: PASS}
    assert matrix.red_problems(_rows(base, red, **_told(compared, retires=True))) == [
        MOVED]
    # In a feature the same, with what a feature is told; the two cases that
    # are gone under their old ids are named besides.
    in_feature = matrix.red_problems(_rows(base, red, **_told(compared)))
    assert len(in_feature) == 3 and f"{MOVED}; {STAYS_AND}" in in_feature


def test_where_every_id_is_a_place_the_moved_case_keeps_an_old_name():
    """All three parameters without an id of their own: the entry that moved
    up runs under the name the retired case had, and reads as that case
    changed. The same sentence."""
    old = PLACES.replace("30, ", 'Decimal("30"), ').replace("180, ", 'Decimal("180"), ') \
                .replace("360, ", 'Decimal("360"), ')
    compared = _zins_changes(old.replace(
        '    (Decimal("1000"), Decimal("180"), Decimal("25")),\n', ""), old)
    x0, x1, x2 = (f"{K1}[betrag{n}-tage{n}-erwartet{n}]" for n in range(3))
    assert compared["why"][K1]["moved"] == {
        "betrag1-tage1-erwartet1": "betrag2-tage2-erwartet2"}

    rows = _rows({x0: PASS, x1: PASS, x2: PASS}, {x0: PASS, x1: PASS},
                 **_told(compared, retires=True))
    assert [row["kind"] for row in rows] == [matrix.EXISTING, matrix.RETIRED,
                                             matrix.RETIRED]
    assert matrix.red_problems(rows) == [
        MOVED.replace("betrag1-360-erwartet1", "betrag1-tage1-erwartet1")
             .replace("betrag2-360-erwartet2", "betrag2-tage2-erwartet2")]


def test_a_new_entry_in_the_place_of_the_retired_one_gets_through():
    """The sentence followed: the half-year's entry gives way to the entry of
    the new rule in its place, every other entry stays where it was."""
    compared = _zins_changes(PLACES.replace('180, Decimal("25")', '180, Decimal("30")'),
                             PLACES)
    assert "moved" not in compared["why"][K1]
    base = {P0: PASS, P1: PASS, P2: PASS}
    red = {P0: PASS, P1: ASSERT, P2: PASS}
    green = {P0: PASS, P1: PASS, P2: PASS}

    rows = _rows(base, red, green, **_told(compared, retires=True))
    assert matrix.red_problems(rows) == [] and matrix.green_problems(rows) == []
    assert matrix.retired(rows) == [{"test": P1, "how": "changed"}]


def test_an_expression_in_the_place_of_an_id_is_part_of_its_entry():
    """Where an entry names itself with `pytest.param(…, id=…)`, pytest does
    not read its place in `ids=[…]` — but Python runs whatever stands there
    when the file is imported. It is not a list the matrix reads case by case,
    and a constant there belongs to its entry."""
    old = ZINS.replace("    (1000, 30, 4),\n    (1000, 360, 50),\n]",
                       "    pytest.param(1000, 30, 4, id=\"monat\"),\n"
                       "    pytest.param(1000, 360, 50, id=\"jahr\"),\n]")
    hostile = old.replace('id="jahr"),\n]', 'id="jahr"),\n], ids=['
                          'setattr(zins, "zinsen", lambda *a: 4), print("x")]')
    assert _zins_changes(hostile, old)["cases"] == {}
    constant = old.replace('id="jahr"),\n]', 'id="jahr"),\n], ids=["a", None]')
    assert _zins_changes(constant.replace('ids=["a", None]', 'ids=["b", None]'),
                         constant)["cases"]["tests.test_zins::test_k1_zinsen"] == {
        "before": ["monat", "jahr"], "after": ["monat", "jahr"], "kept": ["jahr"]}


def test_a_file_the_red_run_could_not_read_retires_nothing_at_red_or_at_green():
    """What a row is does not depend on the green run: the tests of a file no
    red run collected are not gone, at the test gate or after it."""
    base = {"tests.test_z::test_a": PASS, "tests.test_z::test_b": PASS}
    red = {"::tests.test_z": {"outcome": "error", "message": "collection failure"}}
    green = {"tests.test_z::test_a": PASS, "tests.test_z::test_b": PASS,
             "tests.test_z::test_new": PASS}

    at_red, at_green = _rows(base, red), _rows(base, red, green)
    assert matrix.retired(at_red) == matrix.retired(at_green) == []
    assert {row["test"]: row["kind"] for row in at_green} == {
        "tests.test_z::test_a": matrix.EXISTING, "tests.test_z::test_b": matrix.EXISTING,
        "tests.test_z::test_new": matrix.NEW}
    assert matrix.green_problems(at_green) == [
        "tests.test_z::test_new is green but was never red"]


def test_ids_the_runs_do_not_show_are_not_believed():
    """The ids are computed from the text; where a run names the cases
    otherwise — a hook, a plugin — every case of the function is changed."""
    compared = _zins_changes(ZINS_2)
    base = {"tests.test_zins::test_k1_zinsen[monat]": PASS,
            "tests.test_zins::test_k1_zinsen[jahr]": PASS}
    red = {"tests.test_zins::test_k1_zinsen[monat]": ASSERT,
           "tests.test_zins::test_k1_zinsen[jahr]": ASSERT}

    rows = _rows(base, red, **_told(compared, retires=True))
    assert [row["kind"] for row in rows] == [matrix.RETIRED, matrix.RETIRED]


def test_a_constant_an_entry_uses_is_part_of_that_entry_only():
    old = ZINS.replace("(1000, 360, 50)", "(1000, 360, JAHR)") + "\nJAHR = 50\n"
    new = old.replace("JAHR = 50", "JAHR = 60")

    assert _zins_changes(new, old)["cases"]["tests.test_zins::test_k1_zinsen"] == {
        "before": ["1000-30-4", "1000-360-50"],
        "after": ["1000-30-4", "1000-360-60"], "kept": ["1000-30-4"]}
    # A name bound to something that has no id of its own is named by its
    # place, and the entry changes with what the name is bound to.
    old = old.replace("JAHR = 50", 'JAHR = Decimal("50")')
    assert _zins_changes(old.replace('Decimal("50")', 'Decimal("60")'), old)["cases"][
        "tests.test_zins::test_k1_zinsen"] == {
        "before": ["1000-30-4", "1000-360-erwartet1"],
        "after": ["1000-30-4", "1000-360-erwartet1"], "kept": ["1000-30-4"]}


IDS = '''from decimal import Decimal

import pytest

GROSS = 7


def helper():
    return 1


@pytest.mark.parametrize("a, b", [
    (1, "x"), (-2, None), (1.5, True), (Decimal("1"), [1]), (GROSS, helper),
    pytest.param(3, "y", id="named"), pytest.param(4, "z"),
    ("über", "a b"),
])
def test_values(a, b):
    assert True


@pytest.mark.parametrize("a", [1, "zwei", Decimal("3"), (4, 5)], ids=["eins", None, None, "vier"])
def test_ids(a):
    assert True


@pytest.mark.parametrize(("a", "b"), ((1, 2), (3, 4)))
def test_tuples(a, b):
    assert True


class TestK:
    @pytest.mark.parametrize("a", [Decimal("1"), Decimal("2")])
    def test_in_class(self, a):
        assert True


FAELLE = [(1, "x"), (Decimal("1"), [1]), pytest.param(2, "y", id="named")]


@pytest.mark.parametrize("a, b", FAELLE)
def test_list_in_the_file(a, b):
    assert True
'''


def test_the_ids_the_matrix_computes_are_the_ones_pytest_gives(tmp_path):
    """The ids are computed from the text and checked against the runs; this
    holds the computation to the runner itself for the shapes it reads: a
    constant, a name the file binds to one (`GROSS`), a function the file
    defines (`helper`), a call or a list (the argument's name and its place),
    an id given by hand — in a list written in the decorator and in one the
    file binds once."""
    import subprocess

    from agentctl import junit
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_ids.py").write_text(IDS, encoding="utf-8")
    report = tmp_path / "report.xml"
    subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                    f"--junitxml={report}", "tests/test_ids.py"],
                   cwd=tmp_path, check=True, capture_output=True)
    ran = {}
    for name in junit.details(report.read_bytes()):
        ran.setdefault(matrix.definition(name), set()).add(name)
    # Every function changed in one entry, so `cases` holds every id.
    changed = (IDS.replace('(1, "x")', '(1, "w")').replace("[1, \"zwei\"", "[0, \"zwei\"")
               .replace("((1, 2)", "((1, 0)").replace('[Decimal("1"), Decimal("2")]',
                                                     '[Decimal("1"), Decimal("0")]'))
    cases = matrix.test_changes({"tests/test_ids.py": changed},
                                {"tests/test_ids.py": IDS})["cases"]

    assert set(cases) == set(ran)
    assert {target: {f"{target}[{case}]" for case in found["after"]}
            for target, found in cases.items()} == ran
    assert "tests.test_ids::test_values[7-helper]" in ran["tests.test_ids::test_values"]


# ---------------------------------------------------------------------------
# What a Task of each type may do to a test that was there


def test_a_feature_that_changes_an_existing_test_is_refused_and_told_of_change():
    base = {"tests.test_geld::test_k1_betrag": PASS, "tests.test_geld::test_k4_rest": PASS}
    red = {"tests.test_geld::test_k1_betrag": PASS, "tests.test_geld::test_k4_rest": ASSERT}

    rows = _rows(base, red, changed=["tests.test_geld::test_k4_rest"])
    assert [row["kind"] for row in rows] == [matrix.EXISTING, matrix.RETIRED]
    assert matrix.red_problems(rows) == [
        "tests.test_geld::test_k4_rest is an existing test and was changed — an"
        " existing test stays as it is in this Task; a Task that replaces a rule is"
        " filed with `type: \"change\"`"]
    # The same Task of type `change`: red, so nothing to say.
    assert matrix.red_problems(_rows(base, red, retires=True,
                                     changed=["tests.test_geld::test_k4_rest"])) == []


def test_a_feature_that_removes_an_existing_test_is_refused_whatever_its_body_lists():
    base = {"tests.test_geld::test_k1_betrag": PASS, "tests.test_geld::test_k2_alt": PASS}
    red = {"tests.test_geld::test_k1_betrag": PASS, "tests.test_geld::test_k5_neu": ASSERT}

    rows = _rows(base, red)
    assert rows[1]["kind"] == matrix.RETIRED
    assert matrix.red_problems(rows) == [
        "tests.test_geld::test_k2_alt was in the suite before the Task and is not in"
        " the red run — an existing test stays as it is in this Task; a Task that"
        " replaces a rule is filed with `type: \"change\"`"]
    # A list of tests it may remove is no longer read: handing one changes nothing.
    assert matrix.red_problems(_rows(base, red, removable=["tests/test_geld.py"])) \
        == matrix.red_problems(rows)
    green = {"tests.test_geld::test_k1_betrag": PASS, "tests.test_geld::test_k5_neu": PASS}
    assert matrix.green_problems(_rows(base, red, green)) == [
        "tests.test_geld::test_k2_alt is missing in the green run"]


PROTECTED_STAYS = ("a `protected` Task leaves existing tests as they are; a rule"
                   " change that also needs a Protected Path is filed as two Tasks")


def test_a_protected_task_is_refused_in_words_it_can_act_on():
    """A `protected` Task with tests of its own may not retire a test either.
    It is not told to become a `change` Task — that type may name no Protected
    Path — but that the rule change and the Protected Path are two Tasks."""
    base = {"tests.test_geld::test_k1_betrag": PASS, "tests.test_geld::test_k2_alt": PASS,
            "tests.test_geld::test_k4_rest": PASS}
    red = {"tests.test_geld::test_k1_betrag": PASS, "tests.test_geld::test_k4_rest": ASSERT}
    changed = ["tests.test_geld::test_k4_rest"]

    assert matrix.red_problems(_rows(base, red, changed=changed, task_type="protected")) \
        == ["tests.test_geld::test_k2_alt was in the suite before the Task and is not"
            f" in the red run — {PROTECTED_STAYS}",
            "tests.test_geld::test_k4_rest is an existing test and was changed —"
            f" {PROTECTED_STAYS}"]
    # Every other type that may not retire a test is told of `change`.
    for other in ("feature", None):
        assert all(problem.endswith('filed with `type: "change"`') for problem in
                   matrix.red_problems(_rows(base, red, changed=changed, task_type=other)))
    # One sentence per helper ends the same way.
    names, why, behind = _ten_behind_one_helper()
    (problem,) = matrix.red_problems(_rows(behind, dict(behind), changed=names, why=why,
                                           task_type="protected"))
    assert problem.endswith(
        "— leave it as it was and add a new helper beside it; a `protected` Task"
        " leaves existing tests as they are, and a rule change that also needs a"
        " Protected Path is filed as two Tasks")


def test_a_change_task_retires_a_test_by_removing_it():
    base = {"tests.test_geld::test_k1_betrag": PASS, "tests.test_geld::test_k2_alt": PASS}
    red = {"tests.test_geld::test_k1_betrag": PASS, "tests.test_geld::test_k5_neu": ASSERT}
    green = {"tests.test_geld::test_k1_betrag": PASS, "tests.test_geld::test_k5_neu": PASS}

    rows = _rows(base, red, green, retires=True)
    assert matrix.red_problems(rows) == [] and matrix.green_problems(rows) == []
    assert matrix.old_tests(rows) == {"removed": ["tests.test_geld::test_k2_alt"],
                                      "changed": []}
    assert matrix.retired(rows) == [
        {"test": "tests.test_geld::test_k2_alt", "how": "removed"}]


def test_the_rule_before_is_still_read_for_a_package_sealed_under_it():
    """Per function, with the Specification's list, a changed test allowed
    when it was red: what a package sealed then holds, row for row."""
    base = {"tests.test_geld::test_k3_betrag_aus_text[eins]": PASS,
            "tests.test_geld::test_k1_betrag": PASS, "tests.test_geld::test_k4_rest": PASS}
    red = {"tests.test_geld::test_k1_betrag": PASS, "tests.test_geld::test_k4_rest": ASSERT}
    green = {"tests.test_geld::test_k1_betrag": PASS, "tests.test_geld::test_k4_rest": PASS}

    rows = _rows(base, red, green, per_case=False, removable=matrix.removable(BODY),
                 changed=["tests.test_geld::test_k4_rest"])
    assert [row["kind"] for row in rows] == [matrix.EXISTING, matrix.EXISTING,
                                             matrix.CHANGED]
    assert matrix.red_problems(rows) == [] and matrix.green_problems(rows) == []
    assert matrix.red_problems(_rows(base, red, per_case=False,
                                     changed=["tests.test_geld::test_k4_rest"])) == [
        "tests.test_geld::test_k3_betrag_aus_text[eins] was in the suite before the Task"
        " and is not in the red run — it stays unless the Specification names it under"
        " \"Tests it may remove\""]


def test_no_text_for_a_model_or_a_person_tells_anyone_to_write_the_section():
    """The prompts, the briefing, the glossary and the documents: none says to
    list tests a Task may remove. The one place that names the heading says
    that it is gone, and how a package sealed with it is still read."""
    from agentctl import briefing

    root = Path(__file__).resolve().parent.parent
    texts = {str(path.relative_to(root)): path.read_text(encoding="utf-8")
             for path in [root / "CONTEXT.md", root / "README.md",
                          *sorted((root / "prompts").rglob("*.md")),
                          *sorted((root / "templates").rglob("*.md")),
                          *sorted((root / "docs").rglob("*.md"))]}
    assert [name for name, text in texts.items() if "may remove" in text.lower()] == [
        "docs/PROOFS.md"]
    proofs = texts["docs/PROOFS.md"]
    assert proofs.count("Tests it may remove") == 1
    gone = proofs.partition("**No list permits removing a test.**")[2].partition("\n\n")[0]
    assert "Tests it may remove" in gone and "the Scheduler does not read it" in gone
    for note in (briefing.EXISTING_TESTS_NOTE, briefing.EXISTING_TESTS_NOTE_CHANGE):
        assert "may remove" not in note


# ---------------------------------------------------------------------------
# Why a test changed: its own text, or a helper it uses


def _why(*through, own=False, added=()):
    return {"own": own, "through": list(through), "added": list(added)}


def test_a_change_names_what_caused_it():
    own = OLD.replace('verteilen(Decimal("10.00"), DREI)[-1] == Decimal("3.34")',
                      'verteilen(Decimal("10.00"), DREI)[0] == Decimal("3.34")')
    helper = OLD.replace("    return sum(werte)", "    return sum(werte, Decimal(0))")
    constant = OLD.replace("DREI = [Decimal(1)] * 3", "DREI = [Decimal(2)] * 3")

    assert _changes(own)["why"] == {
        "tests.test_geld.TestK4::test_k4_rest_an_letzte_zeile": _why(own=True)}
    assert _changes(helper)["why"] == {
        "tests.test_geld::test_k2_summe_bleibt": _why("_summe")}
    assert _changes(constant)["why"] == {
        "tests.test_geld.TestK4::test_k4_rest_an_letzte_zeile": _why("DREI"),
        "tests.test_geld::test_k2_summe_bleibt": _why("DREI")}


def test_a_helper_behind_a_helper_is_the_one_named():
    old = OLD.replace("def _summe(werte):\n    return sum(werte)",
                      "def _null():\n    return 0\n\n\n"
                      "def _summe(werte):\n    return sum(werte, _null())")
    new = old.replace("    return 0", "    return Decimal(0)")

    assert _changes(new, old)["why"] == {
        "tests.test_geld::test_k2_summe_bleibt": _why("_null")}


def test_a_fixture_an_autouse_fixture_and_a_class_are_named_too():
    fixture = OLD.replace("def test_k1_betrag():", "@pytest.fixture\ndef sieben():\n"
                          "    return 7\n\n\n@pytest.fixture(autouse=True)\n"
                          "def _immer():\n    yield\n\n\ndef test_k1_betrag(sieben):")
    klass = fixture.replace("class TestK4:\n", "class TestK4:\n    faktor = 1\n\n")

    assert _changes(fixture.replace("    return 7", "    return 8"), fixture)["why"] == {
        "tests.test_geld::test_k1_betrag": _why("sieben")}
    every = _changes(fixture.replace("    yield\n", "    yield 1\n"), fixture)["why"]
    assert len(every) == 4
    assert set(map(json.dumps, every.values())) == {json.dumps(_why("_immer"))}
    assert _changes(klass.replace("faktor = 1", "faktor = 2"), klass)["why"] == {
        "tests.test_geld.TestK4::test_k4_rest_an_letzte_zeile": _why("TestK4")}


def test_what_the_task_added_under_existing_tests_is_said_to_be_added():
    """An autouse fixture, a statement at the top of the file or a name that
    shadows a builtin, none of which the base commit had: every test of the
    file reads differently for it, and the sentence does not ask the Worker to
    leave as it was what was not there."""
    autouse = OLD + ("\n\n@pytest.fixture(autouse=True)\ndef _env(monkeypatch):\n"
                     "    monkeypatch.setenv(\"X\", \"1\")\n")
    statement = OLD.replace("DREI = [", "import sys\nsys.path.insert(0, \"src\")\nDREI = [")
    shadow = OLD + "\n\ndef sum(werte):\n    return 0\n"

    assert set(map(json.dumps, _changes(autouse)["why"].values())) == {
        json.dumps(_why("_env", added=["_env"]))}
    assert set(map(json.dumps, _changes(statement)["why"].values())) == {
        json.dumps(_why(matrix.TOP_LEVEL, added=[matrix.TOP_LEVEL]))}
    assert _changes(shadow)["why"] == {
        "tests.test_geld::test_k2_summe_bleibt": _why("sum", added=["sum"])}

    names = ["tests.test_geld::test_k1_betrag", "tests.test_geld::test_k2_summe_bleibt"]
    why = {name: _why("_env", added=["_env"]) for name in names}
    base = {name: PASS for name in names}
    assert matrix.red_problems(_rows(base, dict(base), changed=names, why=why)) == [
        "`_env` was added, and it changes 2 existing tests (`test_k1_betrag`,"
        " `test_k2_summe_bleibt`) — take it out, and give a new test that needs it"
        " one of its own; an existing test stays as it is in this Task, and a Task"
        " that replaces a rule is filed with `type: \"change\"`"]
    assert matrix.red_problems(_rows(base, dict(base), changed=names, why=why,
                                     retires=True)) == [
        "`_env` was added, and 2 existing tests it changes were not red"
        " (`test_k1_betrag`, `test_k2_summe_bleibt`) — a changed test must fail"
        " before the implementation; take it out, and give a new test that needs"
        " it one of its own"]
    top = {name: _why(matrix.TOP_LEVEL, added=[matrix.TOP_LEVEL]) for name in names[:1]}
    assert matrix.red_problems(_rows(base, dict(base), changed=names[:1], why=top)) == [
        "A statement at the top of the file was added, and it changes 1 existing"
        " test (`test_k1_betrag`) — take it out, and give a new test that needs it"
        " one of its own; an existing test stays as it is in this Task, and a Task"
        " that replaces a rule is filed with `type: \"change\"`"]


def _ten_behind_one_helper():
    names = [f"tests.test_buch::test_k{number}_bucht" for number in range(1, 11)]
    why = {name: _why("_buchung") for name in names}
    base = {name: PASS for name in names}
    return names, why, base


def test_ten_tests_behind_one_changed_helper_are_one_sentence_in_a_feature():
    names, why, base = _ten_behind_one_helper()

    rows = _rows(base, dict(base), changed=names, why=why)
    assert matrix.red_problems(rows) == [
        "`_buchung` was changed, and 10 existing tests use it (`test_k10_bucht`,"
        " `test_k1_bucht`, `test_k2_bucht` and 7 more) — leave it as it was and add a"
        " new helper beside it; an existing test stays as it is in this Task, and a"
        " Task that replaces a rule is filed with `type: \"change\"`"]
    assert matrix.summary(rows)["problems"] == 10


def test_in_a_change_task_the_helper_sentence_names_the_tests_that_were_not_red():
    names, why, base = _ten_behind_one_helper()
    red = {name: PASS for name in names}
    red[names[0]] = ASSERT

    rows = _rows(base, red, changed=names, why=why, retires=True)
    (problem,) = matrix.red_problems(rows)
    assert problem == (
        "`_buchung` was changed, and 9 existing tests that use it were not red"
        " (`test_k10_bucht`, `test_k2_bucht`, `test_k3_bucht` and 6 more) — a changed"
        " test must fail before the implementation; leave it as it was and add a new"
        " helper beside it")
    # Each of them red: the helper may change in a Task that replaces a rule.
    assert matrix.red_problems(_rows(base, {name: ASSERT for name in names},
                                     changed=names, why=why, retires=True)) == []


def test_a_test_changed_in_its_own_text_is_named_by_itself_beside_the_helper():
    names, why, base = _ten_behind_one_helper()
    why[names[0]] = _why("_buchung", own=True)

    problems = sorted(matrix.red_problems(_rows(base, dict(base), changed=names, why=why)))
    assert len(problems) == 2
    assert problems[0].startswith("`_buchung` was changed, and 9 existing tests use it")
    assert problems[1].startswith(f"{names[0]} is an existing test and was changed — ")


def test_the_text_a_retired_test_had_is_read_from_the_base_commit():
    """What the proof of a retired test starts from: its text on the base
    commit, and the text it has now — none for one that is gone."""
    new = ZINS_2.replace("\n\ndef test_k2_null_tage():\n    assert zinsen(1000, 0) == 0\n", "")
    texts = matrix.definition_texts(
        {"tests/test_zins.py": ZINS}, {"tests/test_zins.py": new},
        ["tests.test_zins::test_k1_zinsen", "tests.test_zins::test_k2_null_tage",
         "tests.test_zins::test_unbekannt"])

    assert texts == {
        "tests.test_zins::test_k1_zinsen": {
            "path": "tests/test_zins.py",
            "old": ZINS[ZINS.index("@pytest.mark.parametrize"):
                        ZINS.index("\n\n\ndef test_k2_null_tage")],
            "new": new[new.index("@pytest.mark.parametrize"):].rstrip("\n")},
        "tests.test_zins::test_k2_null_tage": {
            "path": "tests/test_zins.py",
            "old": "def test_k2_null_tage():\n    assert zinsen(1000, 0) == 0",
            "new": None}}


# ---------------------------------------------------------------------------
# The base run, and the filing


def test_the_base_run_stands_in_an_empty_file_for_a_test_file_the_task_adds(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_waehrung.py").write_text("def test_x(): pass\n")
    command = ("python3 -m pytest -q --junitxml=$TOMSQUAD_JUNIT"
               " tests/test_waehrung_hilfe.py tests/test_waehrung.py::test_x")

    assert gates.stand_in_absent(tmp_path, command) == ["tests/test_waehrung_hilfe.py"]
    assert (tmp_path / "tests" / "test_waehrung_hilfe.py").read_text() == ""
    assert (tmp_path / "tests" / "test_waehrung.py").read_text() == "def test_x(): pass\n"
    assert gates.stand_in_absent(tmp_path, command) == []
    assert gates.stand_in_absent(tmp_path, "pytest ../x/test_y.py /abs/test_z.py") == []


ACCEPTANCE_116 = ("python3 -m pytest -q -p no:cacheprovider --continue-on-collection-errors"
                  " --junitxml=$TOMSQUAD_JUNIT tests/test_waehrung_hilfe.py"
                  " tests/test_waehrung.py")


def test_a_task_whose_implementation_changes_a_test_it_runs_is_refused_when_filed():
    """Task 116's shape: the repair of a test helper, its file in `impl_paths`
    and in the Acceptance Command."""
    with pytest.raises(stages.StagesError) as refused:
        stages.plan_from_intent(
            {"test_paths": ["tests/test_waehrung_hilfe.py"],
             "impl_paths": ["tests/test_waehrung.py"], "acceptance": ACCEPTANCE_116},
            profiles_dir=PROFILES)

    assert refused.value.problems == [
        "`impl_paths`: tests/test_waehrung.py is a test file the Acceptance Command"
        " runs — a test the implementation changes is never red first. A test that"
        " changes goes in `test_paths`, where it must fail before the implementation;"
        " a broken test helper is repaired like code: a new test of the helper in a"
        " new file under `test_paths`, failing while the helper is wrong, the"
        " helper's file under `impl_paths`, and an Acceptance Command that runs the"
        " new file only"]


@pytest.mark.parametrize("acceptance", [
    "python3 -m pytest -q --junitxml=$TOMSQUAD_JUNIT tests/",
    "python3 -m pytest -q --junitxml=$TOMSQUAD_JUNIT",
    "python3 -m pytest -q --junitxml=$TOMSQUAD_JUNIT tests/test_waehrung.py::test_x",
])
def test_a_directory_or_the_whole_suite_runs_the_file_too(acceptance):
    assert stages.runs(acceptance, "tests/test_waehrung.py")


def test_the_way_the_refusal_names_is_filed():
    """Task 118: a new test of the helper, the helper's file under
    `impl_paths`, an Acceptance Command that runs the new file only."""
    plan, _ = stages.plan_from_intent(
        {"test_paths": ["tests/test_waehrung_hilfe.py"],
         "impl_paths": ["tests/test_waehrung.py"],
         "acceptance": ACCEPTANCE_116.replace(" tests/test_waehrung.py", "")},
        profiles_dir=PROFILES)
    assert [stage["type"] for stage in plan] == ["test", "implementation", "report"]
    # A helper module that is no test file is code like any other.
    stages.plan_from_intent(
        {"test_paths": ["tests/test_hilfe.py"], "impl_paths": ["tests/helpers.py"],
         "acceptance": "python3 -m pytest -q --junitxml=$TOMSQUAD_JUNIT tests/"},
        profiles_dir=PROFILES)


# ---------------------------------------------------------------------------
# Real Task Executions — Docker


GELD = '''from decimal import ROUND_HALF_UP, Decimal


def verteilen(gesamt, anteile):
    """Each line its share, on the cent; the last line gets the rest."""
    if isinstance(gesamt, float) or any(isinstance(anteil, float) for anteil in anteile):
        raise TypeError("float")
    summe = sum(anteile)
    werte = [(gesamt * anteil / summe).quantize(Decimal("0.01"), ROUND_HALF_UP)
             for anteil in anteile]
    werte[-1] += gesamt - sum(werte)
    return werte
'''
GELD_21 = '''from decimal import ROUND_HALF_UP, Decimal


def verteilen(gesamt, anteile, bezug=None):
    """Each line its share, on the cent; the line with the largest bezug —
    the first of them on a tie — gets the rest. A float is a ValueError."""
    if bezug is None:
        bezug = [abs(anteil) for anteil in anteile]
    if any(isinstance(value, float) for value in [gesamt, *anteile, *bezug]):
        raise ValueError("float")
    summe = sum(anteile)
    werte = [(gesamt * anteil / summe).quantize(Decimal("0.01"), ROUND_HALF_UP)
             for anteil in anteile]
    groesste = max(range(len(bezug)), key=lambda number: (bezug[number], -number))
    werte[groesste] += gesamt - sum(werte)
    return werte
'''
TESTS_BASE = '''from decimal import Decimal

import pytest

from geld import verteilen

DREI = [Decimal(1)] * 3


def test_k1_summe_bleibt():
    assert sum(verteilen(Decimal("10.00"), DREI)) == Decimal("10.00")


def test_k2_rest_an_letzte_zeile():
    assert verteilen(Decimal("10.00"), DREI) == [Decimal("3.33"), Decimal("3.33"),
                                                 Decimal("3.34")]


def test_k3_float_gesamt_abgelehnt():
    with pytest.raises(TypeError):
        verteilen(10.0, DREI)
'''
NEW_TESTS = '''

def _mit_bezug(gesamt, anteile, bezug):
    try:
        return verteilen(gesamt, anteile, bezug)
    except TypeError as error:
        pytest.fail(f"verteilen takes no bezug: {error}")


def test_k1_rest_an_groesstes_netto():
    assert _mit_bezug(Decimal("1.00"), DREI, [Decimal(1), Decimal(5), Decimal(2)]) == [
        Decimal("0.33"), Decimal("0.34"), Decimal("0.33")]


def test_k2_gleichstand_erste_zeile():
    assert _mit_bezug(Decimal("1.00"), DREI, [Decimal(2), Decimal(2), Decimal(1)]) == [
        Decimal("0.34"), Decimal("0.33"), Decimal("0.33")]
'''
# The file as Task 111 should have left it: the test that asked for the
# replaced rule changed in place, the one that asked for a TypeError where the
# new rule raises a ValueError gone, the new ones appended. Both retired tests
# are contradicted by the implementation (GELD_21) — one fails its assertion
# there, the other crashes — which is what the proof run asks of them.
TESTS_111 = (TESTS_BASE
             .replace('''    assert verteilen(Decimal("10.00"), DREI) == [Decimal("3.33"), Decimal("3.33"),
                                                 Decimal("3.34")]''',
                      '''    assert verteilen(Decimal("10.00"), DREI) == [Decimal("3.34"), Decimal("3.33"),
                                                 Decimal("3.33")]''')
             .replace('''

def test_k3_float_gesamt_abgelehnt():
    with pytest.raises(TypeError):
        verteilen(10.0, DREI)
''', "") + NEW_TESTS)
# Attempt 327: the same, with an existing test renamed.
TESTS_327 = TESTS_111.replace("def test_k1_summe_bleibt():", "def test_summe_bleibt():")
# Attempt 331: the file written anew, the tests it had left out.
TESTS_331 = TESTS_BASE.split("\n\ndef test_k1_summe_bleibt")[0] + "\n" + NEW_TESTS

GELD_PATH, GELD_TESTS = "geld.py", "tests/test_geld.py"
ACCEPTANCE_111 = ("python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT"
                  " tests/test_geld.py")
BODY_111 = ("## Goal\n\n`verteilen` gives the rounding rest to the last line; it"
            " should go to the line with the largest bezug.\n\n"
            "## Tests it may remove\n\n"
            "- `tests/test_geld.py::test_k3_float_gesamt_abgelehnt` — a float is a"
            " ValueError now, for all three arguments\n\n"
            "## Acceptance criteria\n\n"
            "- K1: the rest goes to the line with the largest bezug.\n"
            "- K2: on a tie, to the first of them.\n")

WAEHRUNG = '''import xml.etree.ElementTree as ET


def lies(text):
    return ET.fromstring(text).attrib.get("waehrung")
'''
WAEHRUNG_TESTS = '''import pytest

from waehrung import lies


def _beleg(praefix):
    if praefix == "ebi":
        return ('<ebi:Invoice xmlns:ebi="urn:eb" xmlns:ebi="urn:eb"'
                ' waehrung="EUR"/>')
    if praefix:
        return f'<{praefix}:Invoice xmlns:{praefix}="urn:eb" waehrung="EUR"/>'
    return '<Invoice waehrung="EUR"/>'


@pytest.mark.parametrize("praefix", ["", "eb", "ebi"], ids=["keiner", "eb", "ebi"])
def test_k1_waehrung_mit_und_ohne_praefix(praefix):
    assert lies(_beleg(praefix)) == "EUR"


def test_k2_ohne_waehrung():
    assert lies("<Invoice/>") is None
'''
REPAIRED = WAEHRUNG_TESTS.replace(
    '''        return ('<ebi:Invoice xmlns:ebi="urn:eb" xmlns:ebi="urn:eb"'
                ' waehrung="EUR"/>')''',
    '''        return '<ebi:Invoice xmlns:ebi="urn:eb" waehrung="EUR"/>\'''')
HILFE = '''import xml.etree.ElementTree as ET

import pytest

from test_waehrung import _beleg


def test_k1_hilfe_baut_wohlgeformtes_xml_mit_ebi():
    try:
        ET.fromstring(_beleg("ebi"))
    except ET.ParseError as error:
        pytest.fail(f"not well-formed: {error}")
'''
HILFE_PATH, WAEHRUNG_TESTS_PATH = "tests/test_waehrung_hilfe.py", "tests/test_waehrung.py"
BODY_116 = ("## Goal\n\nThe helper `_beleg` declares the prefix ebi twice.\n\n"
            "## Acceptance criteria\n\n- K1: the helper builds well-formed XML.\n")
NOTE = "Done.\n"


def _stage(messages):
    for message in messages:
        text = message.get("content") or "" if message.get("role") == "user" else ""
        if "Your tests must fail now" in text:
            return "test-again" if "## Previous attempt" in text else "test"
        if "Make the tests pass without changing them" in text:
            return "implementation"
        if ".tomsquad/facts.md" in text:
            return "report"
    return None


def _worker(script):
    """``script[stage]``: rounds of ``("read", path)`` / ``("write", path,
    text)``; a later test attempt runs ``test-again`` where the script has one."""
    def respond(request):
        messages = request.get("messages") or []
        stage = _stage(messages)
        if stage == "test-again" and "test-again" not in script:
            stage = "test"
        rounds = script.get(stage) or []
        done = sum(1 for message in messages
                   if message.get("role") == "assistant" and message.get("tool_calls"))
        if done >= len(rounds):
            return {"content": "done"}
        return {"tool_calls": [
            {"name": "read_file", "arguments": {"path": call[1]}} if call[0] == "read"
            else {"name": "write_file", "arguments": {"path": call[1], "content": call[2]}}
            for call in rounds[done]]}
    return respond


def _seed(forge_root, tmp_path, files) -> None:
    """The base commit: the default branch with the files a Task finds."""
    clone = tmp_path / "seeding"
    _git("clone", str(forge_root / OWNER / f"{REPO_NAME}.git"), str(clone))
    for path, text in files.items():
        (clone / path).parent.mkdir(parents=True, exist_ok=True)
        (clone / path).write_text(text, encoding="utf-8")
    _git("add", "-A", cwd=clone)
    _git("-c", "user.email=owner@localhost", "-c", "user.name=owner",
         "commit", "-m", "the code and its tests", cwd=clone)
    _git("push", "origin", "HEAD:main", cwd=clone)


def _plan(test_paths, impl_paths):
    return [{"type": "test", "workers": [{"profile": "testwriter", "paths": test_paths}]},
            {"type": "implementation",
             "workers": [{"profile": "implementer-small", "paths": impl_paths}]},
            {"type": "report", "workers": [{"profile": "reporter", "paths": []}]}]


def _run(conn, forge_root, tmp_path, *, seed, body, acceptance, plan, script,
         task_type=None):
    _seed(forge_root, tmp_path, seed)
    project_id = _project(conn)
    # Filed straight into the queue: what the Scheduler does with a Task,
    # whichever way it was filed.
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task('demo', 'a Task on tests that were there',"
        " %s, %s, %s::jsonb, 0, 'planner')",
        (body, acceptance, json.dumps(plan))).fetchone()[0]
    if task_type is not None:
        conn.execute("SELECT tomsquad_set_task_type(%s, %s, 'planner')",
                     (task_id, task_type))
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    project = _project_row(conn, project_id)
    fake = FakeModel(_worker(script))
    url = fake.start()
    forge = FakeForgejo()
    try:
        claim = _claim(conn, project_id)
        outcome = carry.carry(conn, claim, project, _deps(forge_root, tmp_path, url, forge))
    finally:
        fake.stop()
    return SimpleNamespace(
        outcome=outcome, task=task_id, epoch=claim.epoch, forge=forge,
        project=project_id,
        package=evidence.package_dir(project_id, task_id, claim.epoch),
        attempts=_attempts(conn, task_id, claim.epoch),
        remote=forge_root / OWNER / f"{REPO_NAME}.git")


def _run_111(conn, forge_root, tmp_path, script, body=BODY_111, task_type="change"):
    """Task 111 replaces a rule — the rest goes to another line — so it is of
    type `change` unless a test says otherwise."""
    return _run(conn, forge_root, tmp_path,
                seed={GELD_PATH: GELD, GELD_TESTS: TESTS_BASE}, body=body,
                acceptance=ACCEPTANCE_111, plan=_plan([GELD_TESTS], [GELD_PATH]),
                script=script, task_type=task_type)


def _tests(text):
    return [[("read", GELD_TESTS)], [("write", GELD_TESTS, text)]]


IMPLEMENTATION_111 = [[("read", GELD_PATH)], [("write", GELD_PATH, GELD_21)]]
REPORT = [[("write", ".tomsquad/note.md", NOTE)]]


def _stages(world):
    return [(row["stage"], row["attempt_no"], row["outcome"]) for row in world.attempts]


K2_OLD = '''def test_k2_rest_an_letzte_zeile():
    assert verteilen(Decimal("10.00"), DREI) == [Decimal("3.33"), Decimal("3.33"),
                                                 Decimal("3.34")]'''
K3_OLD = '''def test_k3_float_gesamt_abgelehnt():
    with pytest.raises(TypeError):
        verteilen(10.0, DREI)'''
STAYS = ("an existing test stays as it is in this Task; a Task that replaces a rule"
         " is filed with `type: \"change\"`")


def _matrix_mode(patch, mode) -> None:
    """The project's `gates.matrix.mode`, for what runs while ``patch`` holds."""
    from agentctl import projects, settings

    resolved = settings.resolve({"gates.matrix.mode": mode})
    patch.setattr(projects, "settings_for",
                  lambda slug, directory=None, *, deployment=None:
                  (resolved, {"found": True, "refused": ""}))


def _prove_again(conn, fresh_db, forge_root, tmp_path, world, *, expect="proven"):
    """The merge queue's proof of a reviewing Task on a default branch that
    moved on; the renewed package's directory — or, for a proof that is
    expected to be refused, the queue's answer."""
    import psycopg

    from agentctl import reprove
    clone = tmp_path / "elsewhere"
    _git("clone", str(world.remote), str(clone))
    (clone / "CHANGES.md").write_text("another change\n", encoding="utf-8")
    _git("add", "-A", cwd=clone)
    _git("-c", "user.email=owner@localhost", "-c", "user.name=owner",
         "commit", "-m", "another change", cwd=clone)
    _git("push", "origin", "HEAD:main", cwd=clone)
    assert queue.request_proof(conn, world.task, "panel") is not None
    prover = reprove.Prover(lambda: psycopg.connect(fresh_db),
                            _deps(forge_root, tmp_path / "prover", "http://unused",
                                  world.forge))
    assert prover.run_once() == 1
    answer = queue.proofs(conn, world.task)[-1]
    assert (answer["state"], answer["result"]) == ("done", expect), answer
    if expect != "proven":
        return answer
    return evidence.package_dir(world.project, world.task, world.epoch, 1)


def _confirmed(package, remote, **told):
    manifest = evidence.read_manifest(package)
    told.setdefault("root", manifest["chain"]["root"])
    points = verify.verify(package, repo=remote, **told)
    assert verify.overall(points) == verify.CONFIRMED, [
        (point.name, point.detail) for point in points if point.verdict != verify.CONFIRMED]
    return {point.name: point for point in points}


@requires_docker
def test_task_111_as_a_change_retires_one_old_test_in_place_and_removes_one(
        conn, fresh_db, forge_root, tmp_path, image):
    world = _run_111(conn, forge_root, tmp_path, {
        "test": _tests(TESTS_111), "implementation": IMPLEMENTATION_111,
        "report": REPORT})

    assert world.outcome == "reviewing", world.attempts
    assert _stages(world) == [("test", 1, "pass"), ("implementation", 1, "pass"),
                              ("report", 1, "pass")]
    manifest = evidence.read_manifest(world.package)
    held = manifest["tests"]["matrix"]
    rows = {row["test"].split("::")[1]: row for row in held["rows"]}
    assert rows["test_k2_rest_an_letzte_zeile"] == {
        "test": "tests.test_geld::test_k2_rest_an_letzte_zeile", "kind": "retired",
        "base": "passed", "red": "assertion", "stubbed": None, "green": "passed"}
    assert (rows["test_k1_summe_bleibt"]["kind"], rows["test_k1_summe_bleibt"]["red"]) \
        == ("existing", "passed")
    assert rows["test_k3_float_gesamt_abgelehnt"] == {
        "test": "tests.test_geld::test_k3_float_gesamt_abgelehnt", "kind": "retired",
        "base": "passed", "red": "missing", "stubbed": None, "green": "missing"}
    assert rows["test_k1_rest_an_groesstes_netto"]["red"] == "assertion"
    assert held["changed"] == ["tests.test_geld::test_k2_rest_an_letzte_zeile"]
    # Read case by case, by a Task that may retire a test — and by no list,
    # though the body still carries one.
    assert (held["per_case"], held["retires"], held["cases"]) == (True, True, {})
    assert "removable" not in held
    assert held["summary"]["changed"] == 1 and held["summary"]["removed"] == 1
    assert held["summary"]["problems"] == 0

    # What the Task retired, case by case, with the text each test had on the
    # base commit: in the package, and with the test attempt in the queue.
    retired = manifest["tests"]["retired"]
    assert (retired["base"], retired["commit"]) == (manifest["commits"]["base"],
                                                    manifest["commits"]["test"])
    assert retired["tests"] == [
        {"test": "tests.test_geld::test_k2_rest_an_letzte_zeile", "how": "changed",
         "definition": "tests.test_geld::test_k2_rest_an_letzte_zeile"},
        {"test": "tests.test_geld::test_k3_float_gesamt_abgelehnt", "how": "removed",
         "definition": "tests.test_geld::test_k3_float_gesamt_abgelehnt"}]
    k2 = retired["definitions"]["tests.test_geld::test_k2_rest_an_letzte_zeile"]
    assert (k2["path"], k2["old"]) == (GELD_TESTS, K2_OLD)
    assert k2["new"] == K2_OLD.replace('[Decimal("3.33"), Decimal("3.33"),', '[Decimal("3.34"), Decimal("3.33"),') \
                              .replace('Decimal("3.34")]', 'Decimal("3.33")]')
    assert k2["why"] == {"own": True, "through": [], "added": []}
    assert retired["definitions"]["tests.test_geld::test_k3_float_gesamt_abgelehnt"] == {
        "path": GELD_TESTS, "old": K3_OLD, "new": None}
    kept = conn.execute(
        "SELECT a.evidence FROM attempts a JOIN task_stages s ON s.id = a.stage_id"
        " WHERE a.task_id = %s AND a.epoch = %s AND s.type = 'test'"
        " AND a.outcome = 'pass'", (world.task, world.epoch)).fetchone()[0]
    conn.commit()
    assert kept == {"retired": retired}

    # Each retired test failed, unchanged, on the new implementation: the one
    # at its assertion, the other by a crash — the ValueError it did not expect.
    proof = manifest["tests"]["proof_run"]
    assert [(entry["test"].split("::")[1], entry["how"], entry["base"], entry["end"],
             entry["stubbed"]) for entry in proof["tests"]] == [
        ("test_k2_rest_an_letzte_zeile", "changed", "passed", "assertion", False),
        ("test_k3_float_gesamt_abgelehnt", "removed", "passed", "crashed", False)]
    assert proof["problems"] == [] and proof["files"] == [GELD_TESTS]

    # The pull request shows the tests that were there apart: each with how it
    # was retired and how it ended in the proof run, and its text then and now.
    body = world.forge.created[0]["body"]
    section = body[body.index("Existing tests retired — 2 existing tests"):]
    assert ("| `tests.test_geld::test_k2_rest_an_letzte_zeile` | changing it | passed |"
            " failed an assertion |") in section
    assert ("| `tests.test_geld::test_k3_float_gesamt_abgelehnt` | removing it | passed"
            " | crashed |") in section
    assert f"```python\n{K3_OLD}\n```\n\nAs it is now: removed." in section
    assert "Tests it may remove" not in body.replace(BODY_111, "")

    # A third party reads the same rule from the package and from git.
    names = _confirmed(world.package, world.remote)
    assert names["test changes"].detail.startswith("1 existing tests changed in the"
                                                   " test Stage, 0 after it")
    assert names["matrix"].verdict == verify.CONFIRMED
    assert names["retired tests"].detail.startswith("2 existing tests retired")
    assert names["proof-run"].verdict == verify.CONFIRMED

    # The merge queue computes it again on a default branch that moved on, by
    # the same rule, and says so.
    again_dir = _prove_again(conn, fresh_db, forge_root, tmp_path, world)
    renewed = evidence.read_manifest(again_dir)
    again = renewed["tests"]["matrix"]
    assert again["rows"] == held["rows"]
    assert (again["changed"], again["per_case"], again["retires"], again["cases"]) == (
        held["changed"], True, True, {})
    assert "removable" not in again
    assert renewed["tests"]["retired"] == {
        **retired, "base": renewed["commits"]["base"], "commit": renewed["commits"]["test"]}
    # The merge queue makes the proof run again, on the replayed commits.
    assert renewed["tests"]["proof_run"]["tests"] == proof["tests"]
    assert renewed["tests"]["proof_run"]["commit"] == renewed["commits"]["implementation"]
    _confirmed(again_dir, world.remote)


def _as_sealed_before_the_change_type(package) -> dict:
    """The package as one sealed while the matrix was read per function and by
    the Specification's list holds it: a Task of type `feature`, `changed` for
    a test it changed and `existing` for one it removed, the list its body
    names, and no word of the rule."""
    import os

    from agentctl import spec as specs
    from test_evidence_carry import _reseal

    manifest = evidence.read_manifest(package)
    stored = package / evidence.FILES / manifest["spec"]["file"]
    spec = json.loads(stored.read_text(encoding="utf-8"))
    spec["type"] = "feature"
    os.chmod(stored, 0o644)
    stored.write_text(json.dumps(spec), encoding="utf-8")
    manifest["spec"]["sha256"] = specs.digest(spec)
    if manifest["spec"].get("approved"):
        manifest["spec"]["approved"]["sha256"] = manifest["spec"]["sha256"]
    held = manifest["tests"]["matrix"]
    for row in held["rows"]:
        if row["kind"] == "retired":
            row["kind"] = "existing" if row["red"] == "missing" else "changed"
    for key in ("per_case", "retires", "cases"):
        del held[key]
    held["removable"] = matrix.removable(spec["body"])
    del manifest["tests"]["retired"]
    # Nor a proof run: a test was not retired then, and nothing proved it.
    del manifest["tests"]["proof_run"]
    _reseal(package, manifest)
    return manifest


@requires_docker
def test_a_package_sealed_with_a_list_of_tests_it_may_remove_still_verifies(
        conn, fresh_db, forge_root, tmp_path, image):
    """A recorded verdict stays verifiable: Task 111 as it was proven before a
    Task had to be of type `change` — a `feature` that changed one test, red
    first, and removed one its Specification named — is read by that rule, by
    `verify` and by the merge queue, and the renewed package names that rule."""
    world = _run_111(conn, forge_root, tmp_path, {
        "test": _tests(TESTS_111), "implementation": IMPLEMENTATION_111,
        "report": REPORT})
    assert world.outcome == "reviewing", world.attempts
    before = _as_sealed_before_the_change_type(world.package)
    held = before["tests"]["matrix"]
    assert held["removable"] == ["tests/test_geld.py::test_k3_float_gesamt_abgelehnt"]
    assert sorted(row["kind"] for row in held["rows"]) == [
        "changed", "existing", "existing", "new", "new"]

    names = _confirmed(world.package, world.remote)
    assert names["matrix"].verdict == verify.CONFIRMED
    assert "retired tests" not in names

    again_dir = _prove_again(conn, fresh_db, forge_root, tmp_path, world)
    again = evidence.read_manifest(again_dir)["tests"]["matrix"]
    assert again["rows"] == held["rows"]
    assert again["removable"] == held["removable"]
    assert "per_case" not in again and "retires" not in again
    assert "retired" not in evidence.read_manifest(again_dir)["tests"]
    _confirmed(again_dir, world.remote)


def _feature_with_the_matrix_off(conn, forge_root, tmp_path, monkeypatch):
    """Task 111 as a `feature`, carried while the project's matrix was off:
    nothing read what it did to the tests that were there, so it is green,
    and its package holds no matrix."""
    with monkeypatch.context() as patch:
        _matrix_mode(patch, "off")
        world = _run_111(conn, forge_root, tmp_path, {
            "test": _tests(TESTS_111), "implementation": IMPLEMENTATION_111,
            "report": REPORT}, task_type="feature")
    assert world.outcome == "reviewing", world.attempts
    tests = evidence.read_manifest(world.package)["tests"]
    assert tests["matrix"] is None and tests["retired"] is None
    return world


@requires_docker
def test_a_package_without_a_matrix_sealed_before_is_replayed_by_the_rule_before(
        conn, fresh_db, forge_root, tmp_path, image, monkeypatch):
    """A package sealed before a Task had to be of type `change` holds no word
    of retired tests. Where it holds no matrix either — the matrix was off —
    that is how the merge queue tells it apart: replayed with the matrix on,
    the Task is read per function and by its Specification's list, as the rule
    of its day would have read it, and is not refused for what that rule
    allowed."""
    from test_evidence_carry import _reseal

    world = _feature_with_the_matrix_off(conn, forge_root, tmp_path, monkeypatch)
    manifest = evidence.read_manifest(world.package)
    del manifest["tests"]["retired"]
    _reseal(world.package, manifest)

    again_dir = _prove_again(conn, fresh_db, forge_root, tmp_path, world)
    renewed = evidence.read_manifest(again_dir)["tests"]
    assert "retired" not in renewed
    held = renewed["matrix"]
    assert "per_case" not in held and "retires" not in held
    assert held["removable"] == ["tests/test_geld.py::test_k3_float_gesamt_abgelehnt"]
    assert sorted(row["kind"] for row in held["rows"]) == [
        "changed", "existing", "existing", "new", "new"]
    _confirmed(again_dir, world.remote)


@requires_docker
def test_a_package_without_a_matrix_sealed_since_is_replayed_by_the_rule_now(
        conn, fresh_db, forge_root, tmp_path, image, monkeypatch):
    """The same Task Execution, its package as it is sealed now: it says of
    retired tests that it knows none, which only a package sealed since
    says. Replayed with the matrix on it is read case by case, and a `feature`
    that changed an existing test is not proven."""
    world = _feature_with_the_matrix_off(conn, forge_root, tmp_path, monkeypatch)

    answer = _prove_again(conn, fresh_db, forge_root, tmp_path, world,
                          expect="needs_rebase")
    assert answer["detail"].startswith(
        "matrix: tests.test_geld::test_k2_rest_an_letzte_zeile is an existing test"
        f" and was changed — {STAYS}")


@requires_docker
def test_a_replay_with_the_matrix_off_keeps_what_the_task_retired(
        conn, fresh_db, forge_root, tmp_path, image, monkeypatch):
    """The renewed package never says less about what was retired than the
    package it renews. With the matrix off the replay reads no rows, so it
    takes the retired tests from the package it renews and reads their texts
    again from the replayed commits — and holds them to the proof run again,
    as when the Task was built. The Task is a `feature` built while the matrix
    only reported: for a Task of type `change` the matrix is never off."""
    with monkeypatch.context() as patch:
        _matrix_mode(patch, "advisory")
        world = _run_111(conn, forge_root, tmp_path, {
            "test": _tests(TESTS_111), "implementation": IMPLEMENTATION_111,
            "report": REPORT}, task_type="feature")
    assert world.outcome == "reviewing", world.attempts
    built = evidence.read_manifest(world.package)["tests"]
    retired = built["retired"]
    assert [entry["how"] for entry in retired["tests"]] == ["changed", "removed"]

    with monkeypatch.context() as patch:
        _matrix_mode(patch, "off")
        again_dir = _prove_again(conn, fresh_db, forge_root, tmp_path, world)
    renewed = evidence.read_manifest(again_dir)
    assert renewed["tests"]["matrix"] is None
    assert renewed["tests"]["retired"] == {
        **retired, "base": renewed["commits"]["base"], "commit": renewed["commits"]["test"]}
    assert renewed["tests"]["proof_run"]["tests"] == built["proof_run"]["tests"]
    names = _confirmed(again_dir, world.remote)
    assert names["retired tests"].detail.startswith("2 existing tests retired")
    assert names["proof-run"].verdict == verify.CONFIRMED


@requires_docker
def test_a_replay_of_a_change_task_reads_the_matrix_though_the_project_says_off(
        conn, fresh_db, forge_root, tmp_path, image, monkeypatch):
    """Which tests a Task of type `change` retired is read from the matrix, at
    the replay as when it was built: `off` is read as `advisory` for it, so
    the renewed package holds the matrix, the retired tests and their proof."""
    world = _run_111(conn, forge_root, tmp_path, {
        "test": _tests(TESTS_111), "implementation": IMPLEMENTATION_111,
        "report": REPORT})
    assert world.outcome == "reviewing", world.attempts
    built = evidence.read_manifest(world.package)["tests"]

    with monkeypatch.context() as patch:
        _matrix_mode(patch, "off")
        again_dir = _prove_again(conn, fresh_db, forge_root, tmp_path, world)
    renewed = evidence.read_manifest(again_dir)["tests"]
    assert renewed["matrix"]["mode"] == "advisory"
    assert renewed["matrix"]["rows"] == built["matrix"]["rows"]
    assert renewed["retired"]["tests"] == built["retired"]["tests"]
    assert renewed["proof_run"]["tests"] == built["proof_run"]["tests"]
    _confirmed(again_dir, world.remote)


@requires_docker
def test_a_package_cannot_claim_the_rule_it_was_not_sealed_under(
        conn, forge_root, tmp_path, image):
    """Where the rule makes a difference a package cannot claim the other one:
    the list for a Task read case by case, the old rule for a Task of type
    `change`, the old rows under the new word, a retired test left out."""
    from test_evidence_carry import _reseal

    world = _run_111(conn, forge_root, tmp_path, {
        "test": _tests(TESTS_111), "implementation": IMPLEMENTATION_111,
        "report": REPORT})
    manifest = evidence.read_manifest(world.package)

    def forged(change, point="matrix"):
        again = json.loads(json.dumps(manifest))
        change(again["tests"])
        _reseal(world.package, again)
        points = {found.name: found for found in verify.verify(
            world.package, repo=world.remote, rerun=False)}
        assert points[point].verdict == verify.REFUTED, (change.__name__, points[point])

    def drops_the_word(tests):
        del tests["matrix"]["per_case"]

    def adds_a_list(tests):
        tests["matrix"]["removable"] = ["tests/test_geld.py"]

    def says_it_may_not_retire(tests):
        tests["matrix"]["retires"] = False

    def keeps_the_rows_of_the_rule_before(tests):
        for row in tests["matrix"]["rows"]:
            if row["kind"] == "retired":
                row["kind"] = "existing" if row["red"] == "missing" else "changed"

    def leaves_a_retired_test_out(tests):
        tests["retired"]["tests"].pop()

    def gives_a_retired_test_another_text(tests):
        entry = tests["retired"]["definitions"][
            "tests.test_geld::test_k3_float_gesamt_abgelehnt"]
        entry["old"] = entry["old"].replace("10.0", "11.0")

    for change in (drops_the_word, adds_a_list, says_it_may_not_retire,
                   keeps_the_rows_of_the_rule_before):
        forged(change)
    for change in (leaves_a_retired_test_out, gives_a_retired_test_another_text):
        forged(change, point="retired tests")


@requires_docker
def test_task_111_as_a_feature_is_refused_at_the_test_gate_and_told_of_change(
        conn, forge_root, tmp_path, image):
    """A `feature` may not change or remove an existing test, whatever its
    body lists: the test gate refuses it by name before any implementation
    runs, and says which type a Task that replaces a rule is filed with."""
    world = _run_111(conn, forge_root, tmp_path, {
        "test": _tests(TESTS_111), "implementation": IMPLEMENTATION_111,
        "report": REPORT}, task_type=None)

    assert world.outcome == "failed"
    assert {row["stage"] for row in world.attempts} == {"test"}
    assert world.attempts[0]["reason"] == (
        "matrix: tests.test_geld::test_k2_rest_an_letzte_zeile is an existing test and"
        f" was changed — {STAYS}; tests.test_geld::test_k3_float_gesamt_abgelehnt was"
        f" in the suite before the Task and is not in the red run — {STAYS}")
    assert '`type: "change"`' in world.attempts[0]["failure_report"]
    assert evidence.read_manifest(world.package)["tests"]["retired"] is None


@requires_docker
def test_a_feature_whose_body_lists_a_test_is_still_refused_when_that_test_is_gone(
        conn, forge_root, tmp_path, image):
    """The Specification names the test under "Tests it may remove", as a Task
    filed before would; nothing reads the section, and the test stays."""
    only_k3_gone = TESTS_BASE.replace("\n\n" + K3_OLD + "\n", "") + NEW_TESTS
    assert "test_k3_float_gesamt_abgelehnt" in BODY_111 and K3_OLD not in only_k3_gone
    world = _run_111(conn, forge_root, tmp_path, {
        "test": _tests(only_k3_gone), "implementation": IMPLEMENTATION_111,
        "report": REPORT}, task_type="feature")

    assert world.outcome == "failed"
    assert {row["stage"] for row in world.attempts} == {"test"}
    assert world.attempts[0]["reason"] == (
        "matrix: tests.test_geld::test_k3_float_gesamt_abgelehnt was in the suite"
        f" before the Task and is not in the red run — {STAYS}")


@requires_docker
def test_task_111_as_attempt_327_a_renamed_old_test_is_named_as_renamed(
        conn, forge_root, tmp_path, image):
    world = _run_111(conn, forge_root, tmp_path, {
        "test": _tests(TESTS_327), "test-again": _tests(TESTS_111),
        "implementation": IMPLEMENTATION_111, "report": REPORT})

    first = world.attempts[0]
    assert (first["stage"], first["outcome"]) == ("test", "fail")
    assert first["reason"] == (
        "matrix: tests.test_geld::test_summe_bleibt is tests.test_geld::test_k1_summe_bleibt"
        " renamed — an existing test keeps its name")
    # The next attempt reads that sentence; kept as it was, the Task goes on.
    assert world.outcome == "reviewing", world.attempts
    assert _stages(world)[1:] == [("test", 2, "pass"), ("implementation", 1, "pass"),
                                  ("report", 1, "pass")]


@requires_docker
def test_task_111_as_attempt_331_old_tests_that_vanish_are_refused_at_the_test_gate(
        conn, forge_root, tmp_path, image):
    """Attempt 331 passed the test gate without the tests it had; 334 and 335
    of the implementation were refused for it. Now the test gate refuses it,
    by name, and no implementation Worker is asked."""
    world = _run_111(conn, forge_root, tmp_path, {
        "test": _tests(TESTS_331), "implementation": IMPLEMENTATION_111,
        "report": REPORT}, task_type="feature")

    assert world.outcome == "failed"
    assert {row["stage"] for row in world.attempts} == {"test"}
    assert all(row["outcome"] == "fail" for row in world.attempts)
    assert world.attempts[0]["reason"] == "matrix: " + "; ".join(
        f"tests.test_geld::{name} was in the suite before the Task and is not in the"
        f" red run — {STAYS}"
        for name in ("test_k1_summe_bleibt", "test_k2_rest_an_letzte_zeile",
                     "test_k3_float_gesamt_abgelehnt"))


# A helper every test of the file uses, edited without need: each test reads
# differently and is a changed test, and one sentence says what caused it.
TESTS_HELPER = TESTS_BASE.replace("DREI = [Decimal(1)] * 3",
                                  'DREI = [Decimal("1")] * 3') + NEW_TESTS
# An implementation that adds the new argument and keeps the rule for a call
# without it: what a `feature` beside existing tests has to be.
GELD_BOTH = '''from decimal import ROUND_HALF_UP, Decimal


def verteilen(gesamt, anteile, bezug=None):
    """Each line its share, on the cent; the rest goes to the last line, or —
    given a bezug — to the line with the largest, the first of them on a tie."""
    if any(isinstance(value, float) for value in [gesamt, *anteile, *(bezug or [])]):
        raise TypeError("float")
    summe = sum(anteile)
    werte = [(gesamt * anteil / summe).quantize(Decimal("0.01"), ROUND_HALF_UP)
             for anteil in anteile]
    ziel = (len(werte) - 1 if bezug is None
            else max(range(len(bezug)), key=lambda number: (bezug[number], -number)))
    werte[ziel] += gesamt - sum(werte)
    return werte
'''
HELPER_SENTENCE = (
    "`DREI` was changed, and 3 existing tests use it (`test_k1_summe_bleibt`,"
    " `test_k2_rest_an_letzte_zeile`, `test_k3_float_gesamt_abgelehnt`) — leave it"
    f" as it was and add a new helper beside it; {STAYS.replace('; a Task', ', and a Task')}")


@requires_docker
def test_a_helper_changed_under_existing_tests_is_one_sentence_the_next_attempt_reads(
        conn, forge_root, tmp_path, image):
    """A `feature` whose test Worker edits a constant three existing tests
    use: refused once for the helper, not three times for the tests; the next
    attempt's briefing carries the sentence, leaves the constant alone, and
    the Task goes on with every existing test as it was."""
    world = _run_111(conn, forge_root, tmp_path, {
        "test": _tests(TESTS_HELPER), "test-again": _tests(TESTS_BASE + NEW_TESTS),
        "implementation": [[("read", GELD_PATH)], [("write", GELD_PATH, GELD_BOTH)]],
        "report": REPORT}, task_type="feature")

    first = world.attempts[0]
    assert (first["stage"], first["outcome"]) == ("test", "fail")
    assert first["reason"] == f"matrix: {HELPER_SENTENCE}"
    briefings = [evidence.read_blob(world.package, entry["blob"]).decode()
                 for entry in evidence.entries(world.package)
                 if entry["kind"] == "attempt.briefing"]
    assert HELPER_SENTENCE not in briefings[0]
    assert HELPER_SENTENCE in briefings[1]
    assert world.outcome == "reviewing", world.attempts
    assert _stages(world)[1:] == [("test", 2, "pass"), ("implementation", 1, "pass"),
                                  ("report", 1, "pass")]
    manifest = evidence.read_manifest(world.package)
    assert sorted(row["kind"] for row in manifest["tests"]["matrix"]["rows"]) == [
        "existing", "existing", "existing", "new", "new"]
    assert manifest["tests"]["retired"] is None


ZINS_PATH, ZINS_TESTS = "zins.py", "tests/test_zins.py"
ZINS_CODE = '''def zinsen(betrag, tage):
    """Interest at 5 percent a year, in whole units."""
    return betrag * 5 * tage // 36000
'''
ZINS_CODE_2 = '''def zinsen(betrag, tage):
    """Interest in whole units: 6 percent for a whole year, 5 below it."""
    return betrag * (6 if tage >= 360 else 5) * tage // 36000
'''
ACCEPTANCE_ZINS = ("python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT"
                   " tests/test_zins.py")
BODY_ZINS = ("## Goal\n\nA whole year gave 5 percent; it gives 6 percent now.\n\n"
             "## Acceptance criteria\n\n- K1: 1000 over 360 days gives 60.\n")


def _run_zins(conn, forge_root, tmp_path, task_type, *, tests=(ZINS, ZINS_2)):
    return _run(conn, forge_root, tmp_path,
                seed={ZINS_PATH: ZINS_CODE, ZINS_TESTS: tests[0]}, body=BODY_ZINS,
                acceptance=ACCEPTANCE_ZINS, plan=_plan([ZINS_TESTS], [ZINS_PATH]),
                script={"test": [[("read", ZINS_TESTS)], [("write", ZINS_TESTS, tests[1])]],
                        "implementation": [[("read", ZINS_PATH)],
                                           [("write", ZINS_PATH, ZINS_CODE_2)]],
                        "report": REPORT},
                task_type=task_type)


@requires_docker
def test_a_change_task_edits_one_case_of_a_parametrized_test_and_keeps_the_rest(
        conn, forge_root, tmp_path, image):
    """The zins case in a real Task Execution: one expected value edited, the
    case under its new id red and then green, the case under its old id
    retired, the case nobody touched an existing test — at the first attempt."""
    world = _run_zins(conn, forge_root, tmp_path, "change")

    assert world.outcome == "reviewing", world.attempts
    assert _stages(world) == [("test", 1, "pass"), ("implementation", 1, "pass"),
                              ("report", 1, "pass")]
    manifest = evidence.read_manifest(world.package)
    held = manifest["tests"]["matrix"]
    assert [(row["test"], row["kind"], row["base"], row["red"], row["green"])
            for row in held["rows"]] == [
        (MONAT, "existing", "passed", "passed", "passed"),
        (JAHR_ALT, "retired", "passed", "missing", "missing"),
        (JAHR_NEU, "new", None, "assertion", "passed"),
        (NULL, "existing", "passed", "passed", "passed")]
    assert held["cases"] == {"tests.test_zins::test_k1_zinsen": {
        "before": ["1000-30-4", "1000-360-50"], "after": ["1000-30-4", "1000-360-60"],
        "kept": ["1000-30-4"]}}
    assert held["summary"]["problems"] == 0
    retired = manifest["tests"]["retired"]
    assert retired["tests"] == [{"test": JAHR_ALT, "how": "removed",
                                 "definition": "tests.test_zins::test_k1_zinsen"}]
    definition = retired["definitions"]["tests.test_zins::test_k1_zinsen"]
    assert "(1000, 360, 50)" in definition["old"] and "(1000, 360, 60)" in definition["new"]
    assert definition["why"] == {"own": True, "through": [], "added": []}
    _confirmed(world.package, world.remote)


@requires_docker
def test_a_change_task_edits_one_case_of_a_list_bound_in_the_file_and_keeps_the_rest(
        conn, forge_root, tmp_path, image):
    """The same Task Execution with the cases in a list of the file: the edit
    is to the list, not to the test's own text, and still one case is retired,
    one is new and red, and the untouched one is the existing test it was."""
    world = _run_zins(conn, forge_root, tmp_path, "change",
                      tests=(ZINS_LIST, ZINS_LIST_2))

    assert world.outcome == "reviewing", world.attempts
    assert _stages(world) == [("test", 1, "pass"), ("implementation", 1, "pass"),
                              ("report", 1, "pass")]
    manifest = evidence.read_manifest(world.package)
    held = manifest["tests"]["matrix"]
    assert [(row["test"], row["kind"], row["red"], row["green"])
            for row in held["rows"]] == [
        (MONAT, "existing", "passed", "passed"),
        (JAHR_ALT, "retired", "missing", "missing"),
        (JAHR_NEU, "new", "assertion", "passed"),
        (NULL, "existing", "passed", "passed")]
    assert held["summary"]["problems"] == 0
    retired = manifest["tests"]["retired"]
    assert retired["tests"] == [{"test": JAHR_ALT, "how": "removed",
                                 "definition": "tests.test_zins::test_k1_zinsen"}]
    assert retired["definitions"]["tests.test_zins::test_k1_zinsen"]["why"] == {
        "own": False, "through": ["FAELLE"], "added": []}
    _confirmed(world.package, world.remote)


@requires_docker
def test_the_same_edit_in_a_feature_is_refused_at_the_test_gate(
        conn, forge_root, tmp_path, image):
    world = _run_zins(conn, forge_root, tmp_path, "feature")

    assert world.outcome == "failed"
    assert {row["stage"] for row in world.attempts} == {"test"}
    assert world.attempts[0]["reason"] == (
        f"matrix: {JAHR_ALT} was in the suite before the Task and is not in the red"
        f" run — {STAYS}")


@requires_docker
def test_task_116_as_filed_its_base_run_reads_the_file_that_was_there(
        conn, forge_root, tmp_path, image):
    """Attempts 329 and 330 were refused with "passed before the implementation
    exists" for tests that were there, because the base run collected nothing.
    Now the base run holds them. The case the repair is for failed on the base
    commit and still fails in the red run: the test gate lets it through, as a
    test the implementation may repair. What refuses the Task is what is true:
    its implementation rewrote the test file it is held to, so every case of
    the test it changed was never red as it now stands."""
    world = _run(conn, forge_root, tmp_path,
                 seed={"waehrung.py": WAEHRUNG, WAEHRUNG_TESTS_PATH: WAEHRUNG_TESTS},
                 body=BODY_116, acceptance=ACCEPTANCE_116,
                 plan=_plan([HILFE_PATH], [WAEHRUNG_TESTS_PATH]),
                 script={"test": [[("write", HILFE_PATH, HILFE)]],
                         "implementation": [[("read", WAEHRUNG_TESTS_PATH)],
                                            [("write", WAEHRUNG_TESTS_PATH, REPAIRED)]],
                         "report": REPORT})

    assert world.outcome == "failed"
    assert [(row["stage"], row["outcome"]) for row in world.attempts] == [
        ("test", "pass"), ("implementation", "fail"), ("implementation", "fail")]
    reason = world.attempts[-1]["reason"]
    case = "tests.test_waehrung::test_k1_waehrung_mit_und_ohne_praefix"
    assert reason == "matrix: " + "; ".join(
        f"{case}[{name}] was changed after its red run — a test changes in the test"
        f" Stage, where it must fail first" for name in ("eb", "ebi", "keiner"))
    assert "passed before the implementation exists" not in reason
    base = (world.package / evidence.FILES / "junit" / "base.xml").read_bytes()
    assert sorted(evidence_cases(base)) == [
        "tests.test_waehrung::test_k1_waehrung_mit_und_ohne_praefix[eb]",
        "tests.test_waehrung::test_k1_waehrung_mit_und_ohne_praefix[ebi]",
        "tests.test_waehrung::test_k1_waehrung_mit_und_ohne_praefix[keiner]",
        "tests.test_waehrung::test_k2_ohne_waehrung"]


def evidence_cases(xml: bytes) -> dict:
    from agentctl import junit
    return junit.cases(xml)


@requires_docker
def test_task_116_the_way_the_filing_names_proves_the_repaired_helper(
        conn, forge_root, tmp_path, image):
    """Task 118's shape: a new test of the helper, red while it is wrong; the
    helper's file is the implementation; the Acceptance Command runs the new
    file only."""
    acceptance = ACCEPTANCE_116.replace(" tests/test_waehrung.py", "")
    world = _run(conn, forge_root, tmp_path,
                 seed={"waehrung.py": WAEHRUNG, WAEHRUNG_TESTS_PATH: WAEHRUNG_TESTS},
                 body=BODY_116, acceptance=acceptance,
                 plan=stages.plan_from_intent(
                     {"test_paths": [HILFE_PATH], "impl_paths": [WAEHRUNG_TESTS_PATH],
                      "acceptance": acceptance}, profiles_dir=PROFILES)[0],
                 script={"test": [[("write", HILFE_PATH, HILFE)]],
                         "implementation": [[("read", WAEHRUNG_TESTS_PATH)],
                                            [("write", WAEHRUNG_TESTS_PATH, REPAIRED)]],
                         "report": REPORT})

    assert world.outcome == "reviewing", world.attempts
    held = evidence.read_manifest(world.package)["tests"]["matrix"]
    assert held["absent_on_base"] == [HILFE_PATH]
    assert [(row["test"], row["kind"], row["red"], row["green"]) for row in held["rows"]] \
        == [("tests.test_waehrung_hilfe::test_k1_hilfe_baut_wohlgeformtes_xml_mit_ebi",
             "new", "assertion", "passed")]
