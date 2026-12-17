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

What the matrix knows now: each test is new, changed or existing against the
base commit, by its definition. A new or changed test must be red at an
assertion; an existing one must be green before and after, and stay — one the
red run no longer holds is refused at the test gate by name, unless the
Specification names it under "Tests it may remove". The base run stands in an
empty file for a test file the Task adds. And a Task whose implementation
changes a test its Acceptance Command runs is refused when it is filed, with
the way that does prove a repaired test helper.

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

    assert _changes(new) == {"changed": [], "renamed": {}}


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

    assert _changes(new) == {"changed": [], "renamed": {
        "tests.test_geld::test_betrag": "tests.test_geld::test_k1_betrag",
        "tests.test_geld::test_betrag_aus_text": "tests.test_geld::test_k3_betrag_aus_text"}}


def test_a_file_that_does_not_parse_is_read_by_its_names():
    assert _changes("def test_k1_betrag(:\n") == {"changed": [], "renamed": {}}
    assert matrix.test_changes({"tests/x.js": "a"}, {"tests/x.js": "b"}) == {
        "changed": [], "renamed": {}}


# ---------------------------------------------------------------------------
# The Specification's list, and what it covers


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
        " the red run — it stays unless the Specification names it under"
        " \"Tests it may remove\""]


def test_an_existing_test_the_specification_names_may_go_at_red_and_at_green():
    base = {"tests.test_geld::test_k3_betrag_aus_text[eins]": PASS,
            "tests.test_geld::test_k1_betrag": PASS}
    red = {"tests.test_geld::test_k1_betrag": PASS, "tests.test_geld::test_k5_neu": ASSERT}
    green = {"tests.test_geld::test_k1_betrag": PASS, "tests.test_geld::test_k5_neu": PASS}
    rows = _rows(base, red, green, removable=matrix.removable(BODY))

    assert matrix.red_problems(rows) == []
    assert matrix.green_problems(rows) == []
    assert matrix.old_tests(rows) == {
        "removed": ["tests.test_geld::test_k3_betrag_aus_text[eins]"], "changed": []}
    assert matrix.summary(rows)["removed"] == 1


def test_an_unchanged_existing_test_needs_no_red_and_a_changed_one_does():
    base = {"tests.test_geld::test_k1_betrag": PASS,
            "tests.test_geld::test_k4_rest": PASS}
    red = {"tests.test_geld::test_k1_betrag": PASS,
           "tests.test_geld::test_k4_rest": PASS}
    changed = ["tests.test_geld::test_k4_rest"]

    rows = _rows(base, red, changed=changed)
    assert [row["kind"] for row in rows] == [matrix.EXISTING, matrix.CHANGED]
    assert matrix.red_problems(rows) == [
        "tests.test_geld::test_k4_rest was changed and passed before the"
        " implementation exists"]

    red["tests.test_geld::test_k4_rest"] = ASSERT
    green = {name: PASS for name in base}
    rows = _rows(base, red, green, changed=changed)
    assert matrix.red_problems(rows) == [] and matrix.green_problems(rows) == []
    assert matrix.old_tests(rows) == {"removed": [],
                                      "changed": ["tests.test_geld::test_k4_rest"]}


def test_a_changed_test_is_red_by_a_crash_as_a_new_one_is():
    """verteilen() does not take the new argument yet: the changed test was
    collected and crashed, which is red."""
    base = {"tests.test_geld::test_k4_rest": PASS}
    rows = _rows(base, {"tests.test_geld::test_k4_rest": ERROR},
                 changed=["tests.test_geld::test_k4_rest"])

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
    the first of them on a tie — gets the rest."""
    if bezug is None:
        bezug = [abs(anteil) for anteil in anteile]
    if any(isinstance(value, float) for value in [gesamt, *anteile, *bezug]):
        raise TypeError("float")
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
# replaced rule changed in place, the one the Specification lets go gone, the
# new ones appended.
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
            "- `tests/test_geld.py::test_k3_float_gesamt_abgelehnt` — the float rule"
            " is the one for all three arguments now\n\n"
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


def _run(conn, forge_root, tmp_path, *, seed, body, acceptance, plan, script):
    _seed(forge_root, tmp_path, seed)
    project_id = _project(conn)
    # Filed straight into the queue: what the Scheduler does with a Task,
    # whichever way it was filed.
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task('demo', 'a Task on tests that were there',"
        " %s, %s, %s::jsonb, 0, 'planner')",
        (body, acceptance, json.dumps(plan))).fetchone()[0]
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


def _run_111(conn, forge_root, tmp_path, script, body=BODY_111):
    return _run(conn, forge_root, tmp_path,
                seed={GELD_PATH: GELD, GELD_TESTS: TESTS_BASE}, body=body,
                acceptance=ACCEPTANCE_111, plan=_plan([GELD_TESTS], [GELD_PATH]),
                script=script)


def _tests(text):
    return [[("read", GELD_TESTS)], [("write", GELD_TESTS, text)]]


IMPLEMENTATION_111 = [[("read", GELD_PATH)], [("write", GELD_PATH, GELD_21)]]
REPORT = [[("write", ".tomsquad/note.md", NOTE)]]


def _stages(world):
    return [(row["stage"], row["attempt_no"], row["outcome"]) for row in world.attempts]


@requires_docker
def test_task_111_extends_its_test_file_changes_one_old_test_and_removes_one(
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
        "test": "tests.test_geld::test_k2_rest_an_letzte_zeile", "kind": "changed",
        "base": "passed", "red": "assertion", "stubbed": None, "green": "passed"}
    assert (rows["test_k1_summe_bleibt"]["kind"], rows["test_k1_summe_bleibt"]["red"]) \
        == ("existing", "passed")
    assert (rows["test_k3_float_gesamt_abgelehnt"]["red"],
            rows["test_k3_float_gesamt_abgelehnt"]["green"]) == ("missing", "missing")
    assert rows["test_k1_rest_an_groesstes_netto"]["red"] == "assertion"
    assert held["changed"] == ["tests.test_geld::test_k2_rest_an_letzte_zeile"]
    assert held["removable"] == ["tests/test_geld.py::test_k3_float_gesamt_abgelehnt"]
    assert held["summary"]["changed"] == 1 and held["summary"]["removed"] == 1
    assert held["summary"]["problems"] == 0

    # The pull request shows the tests that were there apart: removed, changed.
    body = world.forge.created[0]["body"]
    removed = body.index("Existing tests removed — the Specification names each")
    changed = body.index("Existing tests changed — each red, then green")
    assert "`tests.test_geld::test_k3_float_gesamt_abgelehnt`" in body[removed:changed]
    assert "`tests.test_geld::test_k2_rest_an_letzte_zeile`" in body[changed:]

    # A third party reads the same rule from the package and from git.
    points = verify.verify(world.package, repo=world.remote,
                           root=manifest["chain"]["root"])
    assert verify.overall(points) == verify.CONFIRMED, [
        (point.name, point.detail) for point in points if point.verdict != verify.CONFIRMED]
    names = {point.name: point for point in points}
    assert names["test changes"].detail.startswith("1 existing tests changed in the"
                                                   " test Stage, 0 after it")
    assert names["matrix"].verdict == verify.CONFIRMED

    # The merge queue computes it again on a default branch that moved on.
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
    assert (answer["state"], answer["result"]) == ("done", "proven"), answer
    renewed = evidence.read_manifest(
        evidence.package_dir(world.project, world.task, world.epoch, 1))
    again = renewed["tests"]["matrix"]
    assert again["rows"] == held["rows"]
    assert (again["changed"], again["removable"]) == (held["changed"], held["removable"])
    points = verify.verify(evidence.package_dir(world.project, world.task, world.epoch, 1),
                           repo=world.remote, root=renewed["chain"]["root"])
    assert verify.overall(points) == verify.CONFIRMED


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
    body = BODY_111.replace(
        "## Tests it may remove\n\n- `tests/test_geld.py::test_k3_float_gesamt_abgelehnt`"
        " — the float rule is the one for all three arguments now\n\n", "")
    world = _run_111(conn, forge_root, tmp_path, {
        "test": _tests(TESTS_331), "implementation": IMPLEMENTATION_111,
        "report": REPORT}, body=body)

    assert world.outcome == "failed"
    assert {row["stage"] for row in world.attempts} == {"test"}
    assert all(row["outcome"] == "fail" for row in world.attempts)
    assert world.attempts[0]["reason"] == (
        "matrix: tests.test_geld::test_k1_summe_bleibt was in the suite before the Task"
        " and is not in the red run — it stays unless the Specification names it under"
        " \"Tests it may remove\"; tests.test_geld::test_k2_rest_an_letzte_zeile was in"
        " the suite before the Task and is not in the red run — it stays unless the"
        " Specification names it under \"Tests it may remove\";"
        " tests.test_geld::test_k3_float_gesamt_abgelehnt was in the suite before the"
        " Task and is not in the red run — it stays unless the Specification names it"
        " under \"Tests it may remove\"")


@requires_docker
def test_task_116_as_filed_its_base_run_reads_the_file_that_was_there(
        conn, forge_root, tmp_path, image):
    """Attempts 329 and 330 were refused with "passed before the implementation
    exists" for tests that were there, because the base run collected nothing.
    Now the base run holds them, and the refusal names what is true: the test
    the repair is for was not green before the Task."""
    world = _run(conn, forge_root, tmp_path,
                 seed={"waehrung.py": WAEHRUNG, WAEHRUNG_TESTS_PATH: WAEHRUNG_TESTS},
                 body=BODY_116, acceptance=ACCEPTANCE_116,
                 plan=_plan([HILFE_PATH], [WAEHRUNG_TESTS_PATH]),
                 script={"test": [[("write", HILFE_PATH, HILFE)]],
                         "implementation": [[("read", WAEHRUNG_TESTS_PATH)],
                                            [("write", WAEHRUNG_TESTS_PATH, REPAIRED)]],
                         "report": REPORT})

    assert world.outcome == "failed"
    reason = world.attempts[0]["reason"]
    assert reason == ("matrix: tests.test_waehrung::test_k1_waehrung_mit_und_ohne_praefix"
                      "[ebi] was not green before the Task (failure on the base commit)")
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
