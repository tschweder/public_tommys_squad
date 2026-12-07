"""tests/browser/test_browser_proof.py — the browser pass, recorded.

A green browser run says the panel renders today. It does not say which views
were walked, which controls were clicked or which text was asserted, and a
browser suite that quietly covers two views is indistinguishable from one that
covers eleven unless something records it. The session's run record is that
something, and this file tests it.

Every case here runs **without a browser** and over a run record written to
``tmp_path``. That is deliberate twice over: the record's own logic is
then part of the ordinary gate rather than only of the browser service, and no
case in this file can perturb the repository while the suite runs — which
``tests/test_board_mcp.py::test_neither_skill_tool_writes_a_file_anywhere``
forbids.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.browser.conftest import RunRecord  # noqa: E402

def a_step(name, *, view=None, control=None, text=None, ok=True, artefact=None,
           reason=None, test="tests/browser/test_panel_walk.py::test_something"):
    """One step of a run, in the shape the session records it."""
    return {
        "name": name, "view": view or name.split("-", 1)[0], "control": control,
        "text": text, "ok": ok, "artefact": artefact, "reason": reason,
        "test": test,
    }


# --- the run record itself --------------------------------------------------------------


def test_the_record_carries_one_row_per_step_and_the_tests_own_outcome():
    """The conftest's record is the run's own results, not a summary of a green
    suite: one row per ``walked`` block, each carrying the test that made it and
    that test's outcome."""
    record = RunRecord()
    for step, outcome in ((a_step("board"), "passed"),
                          (a_step("skills-suggestions"), "passed"),
                          (a_step("metrics"), "failed")):
        record.note(test="tests/browser/test_panel_walk.py::test_one",
                    step=step)
        record.outcome("tests/browser/test_panel_walk.py::test_one", outcome)

    assert [row["name"] for row in record.rows] == ["board", "skills-suggestions",
                                                    "metrics"]
    assert record.rows[0]["test"] == "tests/browser/test_panel_walk.py::test_one"
    assert [row["outcome"] for row in record.tests] == ["failed"]


def test_a_run_that_performed_no_step_writes_no_record(tmp_path):
    """The ``check`` service collects this directory with an image that has no
    browser, so every step is skipped there. A record must then be **nothing at
    all** — a file appearing under ``.browser-shots/`` while the gate runs fails
    ``test_neither_skill_tool_writes_a_file_anywhere``."""
    record = RunRecord()
    target = tmp_path / ".browser-shots" / "last-run.json"

    assert record.save(target) is None
    assert not target.exists()
    assert not target.parent.exists()


def test_a_run_that_performed_a_step_writes_its_record(tmp_path):
    record = RunRecord()
    record.note(test="tests/browser/test_panel_walk.py::test_one",
                step=a_step("board"), chromium="Chromium 140.0.7339.16")
    record.outcome("tests/browser/test_panel_walk.py::test_one", "passed")
    target = tmp_path / "shots" / "last-run.json"

    assert record.save(target) == target
    read = json.loads(target.read_text(encoding="utf-8"))
    assert read["steps"][0]["name"] == "board"
    assert read["chromium"] == "Chromium 140.0.7339.16"
    assert read["tests"][0]["outcome"] == "passed"


# --- the gate's own step ---------------------------------------------------------------


def test_the_gate_runs_the_browser_pass_as_a_step_of_its_own():
    """It is a step rather than a service Compose starts: ``docker compose up
    -d`` must never bring Chromium up — and it is a step only a
    human asks for, so ``--browser`` is what carries it."""
    from scripts import run_checks

    assert run_checks.browser_step() == ["docker", "compose", "run", "--rm",
                                         "browser"]
    assert run_checks.browser_steps(enabled=True) == [run_checks.browser_step()]
    assert run_checks.browser_steps(enabled=False) == []


def test_no_switch_but_browser_starts_the_pass(monkeypatch):
    """Neither the default gate, nor ``--full``,
    nor the service's own ``TOMSQUAD_BROWSER`` switch starts the pass. Only
    ``--browser`` does."""
    from scripts import run_checks

    step = run_checks.browser_step()
    monkeypatch.setenv("TOMSQUAD_BROWSER", "1")

    assert step not in run_checks.steps([]), "the default gate must not run it"
    assert step not in run_checks.steps(["--full"]), "--full must not imply it"
    assert step in run_checks.steps(["--browser"]), "--browser is the switch"


def test_the_browser_pass_runs_only_when_a_human_asks_for_it(monkeypatch):
    """``--browser`` is the only switch that runs it. ``--full`` does not
    imply it: the slow pass must not run on every pre-merge run whether the human
    wanted it or not — which is not what a human's switch is for."""
    from scripts import run_checks

    monkeypatch.setenv("CHECK_WORKERS", "0")
    step = run_checks.browser_step()

    assert step not in run_checks.full_steps(), "--full must not run the browser pass"
    assert step in run_checks.full_steps(browser=True)
    assert step not in run_checks.steps([]), "the default gate must not run it"
    assert step not in run_checks.steps(["--full"])
    assert step in run_checks.steps(["--full", "--browser"])
    assert step in run_checks.steps(["--browser"])
    assert run_checks.steps(["--full"]) == run_checks.full_steps()
    assert run_checks.steps(["--full", "--browser"]) == \
        run_checks.full_steps(browser=True)
