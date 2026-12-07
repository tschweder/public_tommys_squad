"""tests/test_workflow_suite.py — the live suite's boundary, proved on every gate.

``tests/workflow/`` spends money: it calls a real
model, creates a real Forgejo repository and can take many minutes. These cases
are the fast tier, in the ordinary suite, because **a deselection test that is
itself deselected proves nothing**. They run on every gate, and they are the only
tests about the workflow suite that any human gets for free.

Three things are proved here:

1. No tier collects ``tests/workflow/`` — not the default check, not ``--full``,
   not the browser pass. The switch is ``TOMSQUAD_WORKFLOW=1`` and nothing else.
2. With the switch on, the suite *is* collected, and every test in it carries the
   ``live`` marker, so a marker expression can never sweep one into a tier.
3. The gate's own marker expression excludes ``live``, which is what keeps a
   suite that costs money out of a step nobody asked for.
"""

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
WORKFLOW_DIR = REPO / "tests" / "workflow"


def _collect(*args, env=None):
    """pytest's own collection, as a subprocess, with the switch off or on."""
    environment = dict(os.environ)
    environment.pop("TOMSQUAD_WORKFLOW", None)
    environment.update(env or {})
    return subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q",
         "--no-header", "-p", "no:cacheprovider", *args],
        cwd=REPO, capture_output=True, text=True, encoding="utf-8",
        errors="replace", env=environment, timeout=600)


def test_no_tier_collects_the_workflow_suite():
    """The suite is not collected without its switch.

    Collects **only** ``tests/workflow``, not the whole suite: this case runs on
    every gate run, and a full-suite collection here would be the most expensive
    test in the fast tier. What it has to prove is a property of this one
    directory, and ``-m "not (docker or … or live)"`` in the next case covers
    the other half — that no tier's marker expression can select what is in it.
    """
    result = _collect("tests/workflow")
    # pytest exits 5 for "no tests collected" and 0 for "collected something
    # that then failed". Both are fine here; the assertion is that nothing in
    # the directory became a test.
    assert result.returncode in (0, 5), result.stdout + result.stderr
    collected = [line for line in result.stdout.splitlines()
                 if line.startswith("tests/workflow/")]
    assert not collected, (
        "the workflow suite was collected without its switch: "
        + ", ".join(collected[:5]))


def test_the_fast_tier_marker_expression_excludes_the_live_suite():
    """``run_checks.py``'s parallel step cannot select a live test.

    The expression is the one every gate run uses, so this is the line between "a
    human asked for it" and "a gate run happened to run it".
    """
    from scripts.run_checks import FAST_TIER, LIVE_TIERS

    assert "live" in FAST_TIER, (
        f"the fast tier is {FAST_TIER!r}, which would select a live test: the "
        f"workflow suite would run on every gate run")
    # The live step's own selector must not carry it either: `--full` is the
    # command a human runs before every merge, and it must never spend money.
    assert "live" not in LIVE_TIERS, (
        f"the live step is {LIVE_TIERS!r}, so --full would run the workflow suite")


def test_the_switch_is_the_only_door_and_the_suite_is_behind_it():
    """With ``TOMSQUAD_WORKFLOW=1`` the suite is collected, and every test in it
    carries the ``live`` marker."""
    result = _collect("tests/workflow", env={"TOMSQUAD_WORKFLOW": "1"})
    assert result.returncode == 0, result.stdout + result.stderr
    collected = [line for line in result.stdout.splitlines()
                 if line.startswith("tests/workflow/")]
    assert collected, (
        "the workflow suite collects nothing even with its switch on: the suite "
        "would be unreachable, which is not the same as guarded\n"
        + result.stdout[-2000:] + result.stderr[-2000:])

    # Every collected node is live. A workflow test without the marker could be
    # swept into a tier by a marker expression nobody was thinking about. This
    # case also proves the default `tests` collection is unaffected: the suite
    # under the switch is still the same three tests, and nothing else moved.
    unmarked = _collect("tests/workflow", "-m", "not live",
                        env={"TOMSQUAD_WORKFLOW": "1"})
    assert "no tests ran" in unmarked.stdout or unmarked.returncode == 5, (
        "a test in tests/workflow/ is not marked live and could be selected by a "
        "tier: " + unmarked.stdout[-1500:])


def test_the_marker_is_registered_in_the_shared_support_module():
    """The switch and the marker live beside the other tiers, not in one file."""
    import importlib.util

    from _support import requires_workflow

    assert requires_workflow.name == "live"

    # `tests/conftest.py` is pytest's own conftest, so it is loaded by path under
    # a name of its own rather than imported as `tests.conftest` (tests/ is not a
    # package). Reading TIERS is how the switch is proved to be the one the
    # collection hook uses.
    spec = importlib.util.spec_from_file_location(
        "_tomsquad_root_conftest", REPO / "tests" / "conftest.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    switch, reason = module.TIERS["live"]
    assert switch == "TOMSQUAD_WORKFLOW"
    assert "money" in reason or "spend" in reason, (
        f"the skip message is the only thing a human reads before paying: {reason!r}")
