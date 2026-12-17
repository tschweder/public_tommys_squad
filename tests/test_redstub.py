"""tests/test_redstub.py — the stubbed red run's import hook.

A test written before its implementation usually cannot import it, and a test
that cannot import proves nothing yet. The stubbed red run answers the question
the plain one cannot: *would this test fail at its assertion if the module were
there and did nothing?* The hook makes the missing module — or the missing name
of a module that exists — importable as a stub that absorbs every use and
equals nothing, so the test runs to its assertion and fails there.

The hook is run here the way the gate runs it: as ``sitecustomize`` of a
separate interpreter, with pytest writing a JUnit report.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import junit, matrix, redstub  # noqa: E402


def test_the_command_runs_the_acceptance_with_the_hook_first_on_the_path():
    command = redstub.command("python3 -m pytest tests", ["add.py", "shop/"])

    assert command.endswith("python3 -m pytest tests")
    assert "TOMSQUAD_STUB_PATHS=add.py:shop/" in command
    assert f"PYTHONPATH=/workspace/{redstub.DIRECTORY}" in command


def _run(tmp_path, tests: str, *, paths, files=None) -> dict:
    """The tests under the hook; ``junit.details`` of what pytest reported."""
    tree = tmp_path / "tree"
    (tree / "tests").mkdir(parents=True)
    (tree / "tests" / "test_it.py").write_text(tests)
    for name, content in (files or {}).items():
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text(content)
    redstub.write(tree)
    report = tmp_path / "junit.xml"
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         f"--junitxml={report}", "tests"], cwd=tree, capture_output=True, timeout=120,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin",
             "PYTHONPATH": f"{tree / redstub.DIRECTORY}:{tree}",
             "PYTHONDONTWRITEBYTECODE": "1",
             "TOMSQUAD_STUB_PATHS": ":".join(paths)})
    return {name.split("::")[1]: matrix.red_kind(detail)
            for name, detail in junit.details(report.read_bytes()).items()}


def test_a_missing_module_is_stubbed_and_its_tests_fail_at_their_assertions(tmp_path):
    ends = _run(tmp_path, """
import pytest
import add
from add import total, PriceError


def test_value():
    assert add.add(1, 2) == 3


def test_from_import():
    assert total([1, 2]) == 3


def test_object():
    cart = add.Cart()
    cart.put("tea", 2)
    assert cart.total() == 2


def test_raises():
    with pytest.raises(PriceError):
        add.add(-1, 0)


def test_container():
    assert "tea" in add.names()
    assert len(add.names()) == 1


def test_docstring():
    assert add.add.__doc__
""", paths=["add.py"])

    assert ends == {"test_value": "assertion", "test_from_import": "assertion",
                    "test_object": "assertion", "test_raises": "assertion",
                    "test_container": "assertion", "test_docstring": "assertion"}


# --- a class that does not exist yet -------------------------------------------
#
# Found with the bmd comparison of 2026-12-09: a test that uses the class the
# implementation will define *as a class* — `isinstance(x, Rules)`,
# `dataclasses.fields(Record)` — ended the stubbed run with a TypeError, because
# every missing name was the same stub object. Three Tasks lost attempts to it.
# A missing name in class spelling is now a class: nothing is an instance of
# it, it has no fields, and calling it gives the stub.


def test_isinstance_against_a_missing_class_fails_at_the_assertion(tmp_path):
    ends = _run(tmp_path, """
from rules import Rules, load


def test_load_returns_rules():
    assert isinstance(load("rules.json"), Rules)


def test_a_dict_is_no_rules():
    assert isinstance({}, Rules)


def test_helper_passes_through_isinstance():
    value = load("rules.json")
    if not isinstance(value, Rules):
        assert value.partner == ["a"]
""", paths=["rules.py"])

    assert ends == {"test_load_returns_rules": "assertion",
                    "test_a_dict_is_no_rules": "assertion",
                    "test_helper_passes_through_isinstance": "assertion"}


def test_the_fields_of_a_missing_dataclass_are_none_and_no_error(tmp_path):
    ends = _run(tmp_path, """
import dataclasses
from model import Record


def test_field_names():
    assert [field.name for field in dataclasses.fields(Record)] == ["file", "total"]


def test_a_record_is_built_and_read():
    record = Record(file="a.pdf", total=3)
    assert record.total == 3
""", paths=["model.py"])

    assert ends == {"test_field_names": "assertion",
                    "test_a_record_is_built_and_read": "assertion"}


def test_a_missing_class_is_used_like_one(tmp_path):
    """Subclassed, read as an enumeration, called through a classmethod: every
    use runs on to the assertion."""
    ends = _run(tmp_path, """
from model import Record, Kind


class Local(Record):
    pass


def test_a_subclass_can_be_declared_and_built():
    assert Local(file="a").file == "a"


def test_a_member_is_read():
    assert Kind.INVOICE == "invoice"


def test_a_classmethod_is_called():
    assert Record.from_text("x").file == "x"


def test_members_are_listed():
    assert [kind for kind in Kind] == ["invoice", "credit"]
""", paths=["model.py"])

    assert set(ends.values()) == {"assertion"}, ends


def test_an_exception_class_is_still_an_exception_and_a_constant_still_a_stub(tmp_path):
    ends = _run(tmp_path, """
import pytest
from rules import RulesError, MAX_PARTNERS, load


def test_raises():
    with pytest.raises(RulesError):
        load("broken.json")


def test_constant():
    assert MAX_PARTNERS == 500
""", paths=["rules.py"])

    assert ends == {"test_raises": "assertion", "test_constant": "assertion"}


def test_a_test_a_missing_class_satisfies_is_still_shown_as_passing(tmp_path):
    """The rule the stub exists for holds for classes too: a test that only
    asserts a negative about one passes on nothing."""
    ends = _run(tmp_path, """
from rules import Rules


def test_negative():
    assert not isinstance(3, Rules)
""", paths=["rules.py"])

    assert ends == {"test_negative": "passed"}


def test_a_data_file_the_implementation_will_write_is_red_by_a_crash(tmp_path):
    """A file is not stubbed. The test ends in an error in a run that collected
    it — red by a crash, which the matrix keeps — and the error names the file
    the implementation is to write."""
    tree_tests = """
import json
from rules import load


def test_example_file_loads():
    with open("rules.example.json") as source:
        assert load(json.load(source)).partner
"""
    _run(tmp_path, tree_tests, paths=["rules.py", "rules.example.json"])
    stubbed = junit.details((tmp_path / "junit.xml").read_bytes())
    plain = {"::tests.test_it": {"outcome": "error", "message": "collection failure",
                                 "type": ""}}

    rows = matrix.build({}, plain, None, stubbed=stubbed)

    assert matrix.red_problems(rows) == []
    assert [(row["red"], row["stubbed"]) for row in rows] == [("missing", "crashed")]
    (said,) = rows.stub_said.values()
    assert "FileNotFoundError" in said and "rules.example.json" in said


def test_a_missing_name_of_an_existing_module_is_stubbed_too(tmp_path):
    ends = _run(tmp_path, """
from shop.pricing import net, gross


def test_existing():
    assert net(10) == 10


def test_new():
    assert gross(10) == 12
""", paths=["shop/pricing.py"],
                files={"shop/__init__.py": "", "shop/pricing.py": "def net(x):\n    return x\n"})

    assert ends == {"test_existing": "passed", "test_new": "assertion"}


def test_a_missing_module_under_a_named_directory_is_stubbed(tmp_path):
    ends = _run(tmp_path, """
from shop.tax import rate


def test_rate():
    assert rate("AT") == 20
""", paths=["shop/"], files={"shop/__init__.py": ""})

    assert ends == {"test_rate": "assertion"}


def test_what_no_path_names_is_not_stubbed(tmp_path):
    """Only the implementation's own modules: a typo in a test's import of
    anything else stays the error it is."""
    ends = _run(tmp_path, """
def test_other():
    import nothing_like_this
    assert nothing_like_this.x == 1
""", paths=["add.py"])

    assert ends == {"test_other": "crashed"}


def test_a_test_that_would_pass_on_nothing_is_shown_as_passing(tmp_path):
    """The stub is falsy and equals nothing, so a test that only asserts a
    negative passes on it — which is exactly what it does not prove."""
    ends = _run(tmp_path, """
import add


def test_negative():
    assert not add.is_valid("")
""", paths=["add.py"])

    assert ends == {"test_negative": "passed"}


def test_a_file_under_a_source_root_is_stubbed_by_the_name_it_is_imported_by(tmp_path):
    ends = _run(tmp_path, """
from app.tax import rate


def test_rate():
    assert rate("AT") == 20
""", paths=["src/app/tax.py"])

    assert ends == {"test_rate": "assertion"}


def test_an_existing_module_no_path_names_keeps_its_missing_names_missing(tmp_path):
    ends = _run(tmp_path, """
def test_other():
    from shop.pricing import gross
    assert gross(10) == 12
""", paths=["shop/tax.py"],
                files={"shop/__init__.py": "", "shop/pricing.py": "def net(x):\n    return x\n"})

    assert ends == {"test_other": "crashed"}


# --- what an idiomatic test meets: the comparison of 2026-12-09 -----------------
#
# The squad's test Workers wrapped imports in importlib and built
# `_raises_value_error(...) -> bool` helpers so a missing implementation would
# "fail at an assertion, not at an import error". The gate never needed that:
# these three prove what plain pytest idiom already gets.


def _plain(tmp_path, tests: str, files: dict) -> dict:
    """The tests with no hook: the plain red run."""
    tree = tmp_path / "plain"
    (tree / "tests").mkdir(parents=True)
    (tree / "tests" / "test_it.py").write_text(tests)
    for name, content in files.items():
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text(content)
    report = tmp_path / "plain.xml"
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         f"--junitxml={report}", "tests"], cwd=tree, capture_output=True, timeout=120,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", "PYTHONPATH": str(tree),
             "PYTHONDONTWRITEBYTECODE": "1"})
    return junit.details(report.read_bytes())


SHOP = {"shop/__init__.py": "", "shop/pricing.py": "def total(cents):\n    return cents\n"}


def test_pytest_raises_against_a_function_that_does_not_raise_is_red_at_an_assertion(
        tmp_path):
    details = _plain(tmp_path, """
import pytest
from shop.pricing import total


def test_negative_total_is_refused():
    with pytest.raises(ValueError):
        total(-1)
""", SHOP)
    (detail,) = details.values()
    assert matrix.red_kind(detail) == "assertion", detail


def test_a_top_level_import_of_a_missing_module_is_proven_red_by_the_stubbed_run(
        tmp_path):
    tests = """
import pytest
from shop.discounts import discount_cents


def test_ten_percent():
    assert discount_cents(1000, "TEN") == 100


def test_unknown_code_is_refused():
    with pytest.raises(ValueError):
        discount_cents(1000, "NOPE")
"""
    plain = _plain(tmp_path, tests, SHOP)
    stubbed = _run(tmp_path, tests, paths=["shop/discounts.py"], files=SHOP)

    assert {matrix.red_kind(d) for d in plain.values()} <= {"crashed", "missing"}
    assert stubbed == {"test_ten_percent": "assertion",
                       "test_unknown_code_is_refused": "assertion"}


def test_the_gate_accepts_idiomatic_tests_of_a_missing_module(tmp_path):
    """The matrix the gate reads, built from the two runs: no red problem."""
    tests = """
import pytest
from shop.discounts import discount_cents


def test_ten_percent():
    assert discount_cents(1000, "TEN") == 100


def test_unknown_code_is_refused():
    with pytest.raises(ValueError):
        discount_cents(1000, "NOPE")
"""
    plain = _plain(tmp_path, tests, SHOP)
    _run(tmp_path, tests, paths=["shop/discounts.py"], files=SHOP)
    report = tmp_path / "junit.xml"
    stubbed = junit.details(report.read_bytes())
    rows = matrix.build({}, plain, None, stubbed=stubbed)

    assert matrix.red_problems(rows) == []
    assert [row["test"].split("::")[1] for row in rows] == [
        "test_ten_percent", "test_unknown_code_is_refused"]


def test_existing_code_that_raises_before_the_fix_is_red_through_pytest_fail(tmp_path):
    """The case the first idiomatic wording missed: the code exists and raises
    before the fix. Caught and turned into pytest.fail, it is red at an
    assertion in the plain run — no stub, no helper."""
    details = _plain(tmp_path, """
import pytest
from shop.pricing import total


def test_a_string_amount_is_read():
    try:
        result = total("12")
    except TypeError as error:
        pytest.fail(f"total raised {error!r}")
    assert result == 12
""", {"shop/__init__.py": "",
      "shop/pricing.py": "def total(cents):\n    return cents + 0\n"})
    (detail,) = details.values()
    assert matrix.red_kind(detail) == "assertion", detail


# --- the bmd comparison of 2026-12-13: Task 96 and Task 106 ---------------------
#
# Every missing name was one stub object with no name of its own. A module the
# implementation will write, imported as `from package import module`, was that
# object too, so a test file reading `module.__file__` at its top could not be
# collected (attempt 255); pytest named the cases of a test parametrized over
# missing functions `funktion0`, … where the green run named them `betrag`, …
# (attempts 257 and 258); and a helper quoting `funktion.__name__` ended in an
# AttributeError instead of its `pytest.fail` (Task 106, attempt 270).

BMD_PATHS = ["bmdbruecke/modell.py", "bmdbruecke/geld.py"]


def _stubbed(tmp_path, tests, *, paths, files=None) -> dict:
    """``junit.details`` of the stubbed run, by test name."""
    _run(tmp_path, tests, paths=paths, files=files)
    return {name.split("::")[1]: detail for name, detail in
            junit.details((tmp_path / "junit.xml").read_bytes()).items()}


def test_a_module_read_at_the_top_of_a_test_file_is_a_module_with_a_file(tmp_path):
    """Attempt 255, its test file trimmed: `modell.__file__` at module level.
    The stubbed module says where the implementation will write it; a test
    that reads that file ends in the error the refusal then quotes."""
    tests = """
import ast
import pathlib

from bmdbruecke import modell
from bmdbruecke.modell import Beleg

MODELL_PFAD = pathlib.Path(modell.__file__)


def test_k10_pfad():
    assert MODELL_PFAD.parts[-2:] == ("bmdbruecke", "modell.py")
    assert MODELL_PFAD.is_file()


def test_k10_beleg_hat_felder():
    assert Beleg(nummer="1").nummer == "1"


def test_k10_klassen_sind_in_modell_py_definiert():
    baum = ast.parse(MODELL_PFAD.read_text(encoding="utf-8"))
    assert "Beleg" in {k.name for k in baum.body if isinstance(k, ast.ClassDef)}
"""
    ends = _stubbed(tmp_path, tests, paths=BMD_PATHS)

    assert {name: matrix.red_kind(detail) for name, detail in ends.items()} == {
        "test_k10_pfad": "assertion", "test_k10_beleg_hat_felder": "assertion",
        "test_k10_klassen_sind_in_modell_py_definiert": "crashed"}
    assert ends["test_k10_klassen_sind_in_modell_py_definiert"]["raised"].startswith(
        "FileNotFoundError: [Errno 2] No such file or directory: ")
    assert str(tmp_path / "tree" / "bmdbruecke" / "modell.py") in \
        ends["test_k10_klassen_sind_in_modell_py_definiert"]["raised"]


def test_a_stub_carries_the_name_it_was_asked_for(tmp_path):
    ends = _stubbed(tmp_path, """
import bmdbruecke.geld as geld
from bmdbruecke.geld import betrag, runden
from bmdbruecke.modell import Beleg, BelegError


def test_names():
    assert (betrag.__name__, betrag.__qualname__, betrag.__module__) == (
        "betrag", "betrag", "bmdbruecke.geld")
    assert (Beleg.__name__, Beleg.__module__) == ("Beleg", "bmdbruecke.modell")
    assert BelegError.__module__ == "bmdbruecke.modell"
    assert geld.format_betrag.__name__ == "format_betrag"
    assert Beleg.aus_text.__qualname__ == "Beleg.aus_text"
    assert geld.__file__.endswith("/bmdbruecke/geld.py")
    assert geld.__name__ == "bmdbruecke.geld"


def test_what_a_call_gives_is_no_function():
    assert not hasattr(betrag(3), "__name__")
    assert runden(betrag(3)) == 3
""", paths=BMD_PATHS)

    assert matrix.red_kind(ends["test_names"]) == "passed", ends["test_names"]
    assert matrix.red_kind(ends["test_what_a_call_gives_is_no_function"]) == "assertion"


def test_a_test_parametrized_over_missing_functions_has_its_green_run_s_names(tmp_path):
    """Attempts 257 and 258: the stubbed run and the green run name the cases
    alike, and the matrix of the two has no problem."""
    tests = """
from decimal import Decimal as D

import pytest

from bmdbruecke.geld import betrag, format_betrag, runden


@pytest.mark.parametrize("funktion", [betrag, runden, format_betrag])
def test_k1_float_wird_abgelehnt(funktion):
    assert funktion(D("1.5")) in (D("1.5"), "1,50")
    with pytest.raises(TypeError):
        funktion(1.5)
"""
    stubbed = _stubbed(tmp_path, tests, paths=BMD_PATHS)
    assert {name: matrix.red_kind(detail) for name, detail in stubbed.items()} == {
        "test_k1_float_wird_abgelehnt[betrag]": "assertion",
        "test_k1_float_wird_abgelehnt[runden]": "assertion",
        "test_k1_float_wird_abgelehnt[format_betrag]": "assertion"}

    implementation = {"bmdbruecke/__init__.py": "", "bmdbruecke/geld.py": """
from decimal import Decimal


def _decimal(wert):
    if not isinstance(wert, Decimal):
        raise TypeError(wert)
    return wert


def betrag(wert):
    return _decimal(wert)


def runden(wert):
    return _decimal(wert)


def format_betrag(wert):
    return f"{_decimal(wert):.2f}".replace(".", ",")
"""}
    green = _plain(tmp_path, tests, implementation)
    plain = _plain(tmp_path / "red", tests, {})
    rows = matrix.build({}, plain, green, stubbed=junit.details(
        (tmp_path / "junit.xml").read_bytes()))

    assert matrix.red_problems(rows) == [] and matrix.green_problems(rows) == []
    assert sorted(row["test"].split("::")[1] for row in rows) == [
        "test_k1_float_wird_abgelehnt[betrag]",
        "test_k1_float_wird_abgelehnt[format_betrag]",
        "test_k1_float_wird_abgelehnt[runden]"]


def test_a_helper_that_names_the_function_it_was_given_reaches_its_pytest_fail(tmp_path):
    """Task 106, attempt 270: `funktion.__name__` in the helper's own
    `pytest.fail` was the AttributeError of 23 tests."""
    ends = _run(tmp_path, """
import pytest

from bmdbruecke.ausgabe import schreibe_buchungen


def _schreiben(funktion, pfad):
    funktion(pfad)
    if not pfad.exists():
        pytest.fail(f"{funktion.__name__} hat {pfad} nicht geschrieben")
    return pfad.read_bytes()


def test_k1_buchungen_kopfzeile_und_crlf(tmp_path):
    assert _schreiben(schreibe_buchungen, tmp_path / "b.csv").startswith(b"satzart")
""", paths=["bmdbruecke/ausgabe.py"])

    assert ends == {"test_k1_buchungen_kopfzeile_und_crlf": "assertion"}


def test_a_test_that_only_checks_that_classes_exist_still_passes_on_the_stub(tmp_path):
    """Attempt 254: the stub stands for a missing class as a class, so a test
    that only asks whether something is a class — or whether each of no
    results is a Decimal — passes on an implementation that does nothing. That
    stays refused; the test Worker is told so beforehand, in the one sentence."""
    _run(tmp_path, """
import inspect
from decimal import Decimal

from bmdbruecke.geld import verteilen
from bmdbruecke.modell import Beleg, Partner


def test_k10_klassen_sind_klassen():
    for klasse in (Beleg, Partner):
        assert inspect.isclass(klasse)
    assert [k.__name__ for k in (Beleg, Partner)] == ["Beleg", "Partner"]


def test_k1_verteilen_liefert_decimal():
    teile = verteilen(Decimal("10.00"), [Decimal("1"), Decimal("1")])
    assert all(isinstance(t, Decimal) for t in teile)
""", paths=BMD_PATHS)
    stubbed = junit.details((tmp_path / "junit.xml").read_bytes())
    plain = {"::tests.test_it": {"outcome": "error", "message": "collection failure",
                                 "type": ""}}

    problems = matrix.red_problems(matrix.build({}, plain, None, stubbed=stubbed))

    assert problems == [
        "tests.test_it::test_k10_klassen_sind_klassen passes on an implementation"
        " that does nothing",
        "tests.test_it::test_k1_verteilen_liefert_decimal passes on an"
        " implementation that does nothing"]
    from agentctl import briefing
    assert "only checks that something exists" in briefing.ASSERTION_NOTE_STUBBED
