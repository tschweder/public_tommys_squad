"""tests/test_proofs.py — coverage and mutation of the lines a Task changed.

Green says the tests pass; these two say whether the tests look at the change.
Here: which lines a diff changed, which mutants those lines have, what the
coverage hook records when a real interpreter runs under it, and how a result
that came out of a Sandbox is read — as hostile data. The Sandbox runs
themselves are in ``tests/test_proofs_carry.py``.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import proofs  # noqa: E402

DIFF = b"""diff --git a/shop/pricing.py b/shop/pricing.py
index 111..222 100644
--- a/shop/pricing.py
+++ b/shop/pricing.py
@@ -3,0 +4,2 @@ def net(x):
+def gross(x):
+    return x * 1.2
@@ -9 +11 @@ def old():
-    return 1
+    return 2
diff --git a/gone.py b/gone.py
deleted file mode 100644
--- a/gone.py
+++ /dev/null
@@ -1,2 +0,0 @@
-x = 1
-y = 2
diff --git a/new.py b/new.py
new file mode 100644
--- /dev/null
+++ b/new.py
@@ -0,0 +1 @@
+z = 3
"""


def test_the_changed_lines_are_the_ones_the_diff_added_or_rewrote():
    assert proofs.changed_lines(DIFF) == {"shop/pricing.py": [4, 5, 11], "new.py": [1]}


# --- mutants ------------------------------------------------------------------

SOURCE = '''def price(net, rate):
    """The gross price."""
    if net < 0 or rate == 0:
        return None
    return net + net * rate
'''


def test_every_mutant_changes_one_thing_on_a_wanted_line():
    found = proofs.mutants(SOURCE, [3, 5])

    assert [(mutant["line"], mutant["mutation"]) for mutant in found] == [
        (3, "or → and"), (3, "< → >="), (3, "0 → 1"), (3, "== → !="), (3, "0 → 1"),
        (5, "return … → return None"), (5, "+ → -"), (5, "* → //")]
    assert "if net >= 0 or rate == 0" in found[1]["source"]
    assert "return net - net * rate" in found[6]["source"]
    # Every mutant is the whole file with exactly that one change.
    for mutant in found:
        compile(mutant["source"], "price.py", "exec")
        assert mutant["source"] != SOURCE


def test_a_docstring_is_not_mutated_and_a_broken_file_has_no_mutants():
    assert proofs.mutants(SOURCE, [2]) == []
    assert proofs.mutants("def broken(:\n", [1]) == []


def test_not_is_unwrapped():
    (mutant,) = [m for m in proofs.mutants("def f(x):\n    return not x\n", [2])
                 if m["mutation"] == "not x → x"]
    assert "return x" in mutant["source"]


def test_a_sample_is_bounded_spread_and_the_same_every_time():
    items = list(range(100))

    assert proofs._sample(items, 5) == [0, 20, 40, 60, 80]
    assert proofs._sample(items, 5) == proofs._sample(items, 5)
    assert proofs._sample(items[:3], 5) == [0, 1, 2]


def test_the_score_is_what_was_killed_of_what_was_run():
    result = proofs.mutation_result(6, [{"file": "a.py", "line": 3, "mutation": "+ → -"},
                                        {"file": "a.py", "line": 4, "mutation": "0 → 1"}],
                                    generated=20, stopped="8 of 20 mutants were run")

    assert (result["run"], result["killed"], result["survived"], result["score"]) == (
        8, 6, 2, 75.0)
    assert proofs.mutation_result(0, [], generated=0)["score"] is None


def test_a_foreign_tool_s_result_is_read_as_hostile_data():
    good = json.dumps({"killed": 3, "survivors": [
        {"file": "a.js", "line": 7, "mutation": "=== → !=="}, "nonsense",
        {"file": "b.js", "line": "x", "mutation": 5}]}).encode()

    result = proofs._foreign_mutation(good)

    assert (result["killed"], result["survived"], result["score"]) == (3, 2, 60.0)
    assert result["survivors"][1] == {"file": "b.js", "line": None, "mutation": "5"}
    for bad in (None, b"", b"not json", b"[1, 2]"):
        assert proofs._foreign_mutation(bad)["stopped"] == (
            "the mutation command wrote no result")


# --- coverage -----------------------------------------------------------------


def _covered(tmp_path, module: str, test: str, changed: dict) -> dict:
    """Run pytest under the hook, as the gate does; the result for ``changed``."""
    tree = tmp_path / "tree"
    (tree / "tests").mkdir(parents=True)
    (tree / "calc.py").write_text(module)
    (tree / "tests" / "test_calc.py").write_text(test)
    proofs.write_cover_hook(tree)
    out = tmp_path / "coverage.jsonl"
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
        cwd=tree, capture_output=True, timeout=120,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin",
             "PYTHONPATH": f"{tree / proofs.DIRECTORY}:{tree}",
             "PYTHONDONTWRITEBYTECODE": "1",
             "TOMSQUAD_COVER_FILES": ":".join(changed), "TOMSQUAD_COVERAGE": str(out)})
    return proofs.coverage_result(out.read_bytes() if out.exists() else None, changed)


MODULE = '''def sign(x):
    """The sign of x."""
    # negative first
    if x < 0:
        return -1
    if x == 0:
        return 0
    return 1
'''


def test_the_hook_records_which_changed_lines_the_tests_run(tmp_path):
    result = _covered(tmp_path, MODULE, """
import calc


def test_positive():
    assert calc.sign(5) == 1
""", {"calc.py": [2, 3, 4, 5, 6, 7, 8]})

    # The docstring and the comment are not executable and are not counted.
    assert result["files"]["calc.py"] == {"measured": True, "lines": 5, "covered": 3,
                                          "uncovered": [5, 7]}
    assert (result["lines"], result["covered"], result["percent"]) == (5, 3, 60.0)


def test_a_changed_file_no_test_loads_is_uncovered(tmp_path):
    result = _covered(tmp_path, MODULE, "def test_nothing():\n    assert True\n",
                      {"calc.py": [4, 5]})

    assert result["percent"] == 0.0
    assert result["files"]["calc.py"]["uncovered"] == [4, 5]


def test_a_result_that_is_not_what_was_asked_for_is_ignored():
    raw = b"\n".join([b"not json", json.dumps({
        "calc.py": {"executed": [4, "5", True, 99], "executable": [4, 5, 6]},
        "/etc/passwd": {"executed": [1], "executable": [1]}}).encode()])

    result = proofs.coverage_result(raw, {"calc.py": [4, 5]})

    assert list(result["files"]) == ["calc.py"]
    assert result["files"]["calc.py"]["covered"] == 1
    assert proofs.coverage_result(None, {"a.py": [1]})["files"]["a.py"]["measured"] is False
    assert proofs.coverage_result(None, {})["percent"] is None
