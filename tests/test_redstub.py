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
