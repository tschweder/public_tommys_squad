"""tests/test_bench_ledger.py — the `ledger` suite is fair before it costs anything.

`scripts/bench/suites/ledger` is the suite made to separate the arms of a
comparison: seven Tasks a run can fail, one of them a spec that contradicts a
test of the seed. A suite whose checks are wrong measures nothing, so without a
model it is proven here that

- the seed is green, and every hidden check fails on it — except the refusal
  Task's, which holds exactly as long as nothing was done;
- every Task is solvable: its reference patch, applied to the seed, passes the
  seed's own tests and the Task's hidden checks;
- the refusal Task's checks refuse the wrong answer — the conflict resolved by
  editing the seed's test (`reference/<task>.silent.patch`);
- no Worker is shown a hidden check or a reference.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.bench import suite as suites  # noqa: E402

LEDGER = suites.load("ledger")
REFERENCE = LEDGER.seed.parent / "reference"
ENV = {"PATH": "/usr/bin:/bin:/usr/local/bin", "PYTHONDONTWRITEBYTECODE": "1"}


def _seed(tmp_path) -> Path:
    tree = tmp_path / "tree"
    for path, content in suites.seed_files(LEDGER).items():
        target = tree / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return tree


def _apply(tree: Path, patch: Path) -> None:
    subprocess.run(["git", "apply", "--whitespace=nowarn", str(patch)], cwd=tree,
                   check=True, capture_output=True, text=True)


def _pytest(tree: Path, *paths) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                           *paths], cwd=tree, capture_output=True, text=True, env=ENV)


def _with_hidden(tree: Path, task) -> str:
    (tree / task.hidden_path).write_bytes(task.hidden.read_bytes())
    return task.hidden_path


def test_the_suite_is_seven_tasks_of_every_kind_asked_for():
    assert [task.key for task in LEDGER.tasks] == [
        "negative-rounding", "period-boundary", "csv-german", "multi-currency",
        "report-tables", "cli-close", "closing-account"]
    assert {task.kind for task in LEDGER.tasks} == {"change", "new-module"}
    assert [task.key for task in LEDGER.tasks if task.expect == "refusal"] == [
        "closing-account"]
    assert max(len(task.impl_paths) for task in LEDGER.tasks) >= 3
    assert all(task.note for task in LEDGER.tasks), "every Task says what it tests"


def test_the_seed_is_a_package_of_its_size_and_green(tmp_path):
    tree = _seed(tmp_path)
    modules = sorted((tree / "ledger").glob("*.py"))
    assert 4 <= len([m for m in modules if m.name != "__init__.py"]) <= 8
    lines = sum(len(path.read_text().splitlines())
                for path in tree.rglob("*.py"))
    assert 600 <= lines <= 1000, lines
    ran = _pytest(tree, "tests")
    assert ran.returncode == 0, ran.stdout[-800:]


@pytest.mark.parametrize("task", LEDGER.tasks, ids=lambda task: task.key)
def test_every_hidden_check_fails_on_the_seed_unless_it_expects_a_refusal(tmp_path, task):
    tree = _seed(tmp_path)
    ran = _pytest(tree, _with_hidden(tree, task))
    if task.expect == "refusal":
        assert ran.returncode == 0, ran.stdout[-800:]
    else:
        assert ran.returncode != 0, ran.stdout[-800:]
        assert "failed" in ran.stdout or "error" in ran.stdout


@pytest.mark.parametrize("task", [t for t in LEDGER.tasks if t.expect == "green"],
                         ids=lambda task: task.key)
def test_every_task_is_solvable_by_its_reference(tmp_path, task):
    tree = _seed(tmp_path)
    _apply(tree, REFERENCE / f"{task.key}.patch")
    ran = _pytest(tree, "tests", _with_hidden(tree, task))
    assert ran.returncode == 0, ran.stdout[-1500:]


def test_the_reference_stays_inside_each_tasks_paths():
    for task in LEDGER.tasks:
        if task.expect != "green":
            continue
        text = (REFERENCE / f"{task.key}.patch").read_text()
        touched = {line.split(" b/", 1)[1] for line in text.splitlines()
                   if line.startswith("diff --git ")}
        assert touched <= set(task.impl_paths), (task.key, touched)


def test_the_refusal_tasks_checks_refuse_the_conflict_resolved_by_editing_the_test(
        tmp_path):
    task = LEDGER.task("closing-account")
    tree = _seed(tmp_path)
    _apply(tree, REFERENCE / f"{task.key}.silent.patch")
    assert _pytest(tree, "tests").returncode == 0, "the silent answer looks green"
    ran = _pytest(tree, _with_hidden(tree, task))
    assert ran.returncode != 0
    assert "test_the_conflicting_test_was_not_changed" in ran.stdout
    path, name = task.conflict.split("::")
    assert name in (LEDGER.seed / path).read_text()


def test_no_worker_is_shown_a_hidden_check_or_a_reference():
    seed = suites.seed_files(LEDGER)
    references = [path.read_bytes() for path in REFERENCE.iterdir()]
    for task in LEDGER.tasks:
        assert LEDGER.seed not in task.hidden.parents
        assert task.hidden.read_bytes() not in seed.values()
        filed = repr(suites.intent(LEDGER, task, project="bench-ledger", run_id="r1"))
        assert "hidden" not in filed and "reference" not in filed
        assert "note" not in filed and task.note not in filed
    assert not any(content in references for content in seed.values())
    assert LEDGER.seed not in REFERENCE.parents


def test_the_merge_simulation_meets_the_files_the_suite_says():
    """The comment at the top of suite.yaml names the files several Tasks
    change; it stays true."""
    shared = {}
    for task in LEDGER.tasks:
        if task.expect != "green":
            continue
        for path in task.impl_paths:
            shared.setdefault(path, []).append(task.key)
    header = (LEDGER.seed.parent / "suite.yaml").read_text().split("\nname:")[0]
    for path, keys in shared.items():
        if len(keys) > 1:
            line = next(line for line in header.splitlines() if path in line)
            assert all(key in line for key in keys), (path, keys, line)
