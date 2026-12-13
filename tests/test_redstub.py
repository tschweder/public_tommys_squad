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


def test_a_data_file_the_implementation_will_write_is_named_in_the_refusal(tmp_path):
    """A file is not stubbed. The test ends in an error — and the matrix's
    sentence quotes it, so the Worker reads which file was missing."""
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

    (problem,) = matrix.red_problems(matrix.build({}, plain, None, stubbed=stubbed))

    assert "failed in the stubbed run, but not at an assertion" in problem
    assert "FileNotFoundError" in problem and "rules.example.json" in problem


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

    assert ends == {"test_other": "error"}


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

    assert ends == {"test_other": "error"}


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

    assert {matrix.red_kind(d) for d in plain.values()} <= {"error", "missing"}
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
