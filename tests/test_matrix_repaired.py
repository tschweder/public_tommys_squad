"""tests/test_matrix_repaired.py — a test that was red before the Task.

An owner's commit can turn existing tests red before any Task begins: in the
benchmark runs of 2026-12-20 the commit that started a Wave replaced the
examples a data-driven test of the Wave before reads (``termine``,
``tests/test_ablauf.py``), and the matrix refused every attempt of the Task
that was to build the new rule, because an existing test "was not green before
the Task" — whatever the Task was about. In another run a test pinned one of
the owner's files by its hash (``tests/test_readme.py``): changed by the owner,
the file can never match again, and no implementation can make that test pass.

What the matrix asks now:

- an existing test that failed on the base commit, keeps its text, still fails
  before the implementation and passes after it is **repaired**: it counts for
  the Task, the Evidence Package lists it (``tests.repaired``) and the pull
  request names it at its top;
- one that still fails after the implementation is refused at the green gate,
  and the refusal says which tests and names the way out: leave their file out
  of the Acceptance Command;
- such a test is never removed — not at the test gate, and not on the proof
  run alone, which proves nothing of a test that failed before; changed, it is
  held like every changed test, red before the implementation and green after;
- a package sealed before this rule names no repaired tests, and ``verify`` and
  the merge queue read it by the rule it was judged by.

The first half needs nothing but the repository. The real Task Executions are
skipped unless ``TOMSQUAD_DOCKER == "1"``, which the check service sets.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import (carry, evidence, matrix, projects, queue,  # noqa: E402
                      replan, settings, spec_hint, verify)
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

PASS = {"outcome": "passed", "type": "", "message": ""}
SKIP = {"outcome": "skipped", "type": "", "message": ""}
FAIL = {"outcome": "failure", "type": "AssertionError", "message": "assert 30 == 45"}
CRASH = {"outcome": "error", "type": "", "message": "KeyError: 'lang'"}

# The two real shapes. A data-driven test of the Wave before, one case per
# example: the owner's commit changed the example "lang".
LANG = "tests.test_ablauf::test_k1_ablauf_schritt[lang]"
KURZ = "tests.test_ablauf::test_k1_ablauf_schritt[kurz]"
# A test that pins one of the owner's files by its hash, and one that pins a
# file the owner left alone.
VERTRAG = "tests.test_readme::test_k6_vertrag_unveraendert"
DECISIONS = "tests.test_readme::test_k6_decisions_unveraendert"
# The test this Task adds for its own rule.
NEW = "tests.test_dauer::test_k1_lang_dauert_45"

WAY_OUT = "its file is left out of the Acceptance Command"
MUST_PASS = "it must pass after the implementation, or " + WAY_OUT
NEVER_REMOVED = "a test that failed on the base commit is never removed: " + MUST_PASS
# What the test gate and the proof run say of such a test that was removed:
# what to do and the way out first, then the test. The same words in both: the
# proof run's reaches the test Worker of the next execution, which starts from
# the default branch, where the test is there.
REMOVED_AT_RED = f"{NEVER_REMOVED} — {VERTRAG} is not in the red run"
REMOVED_AT_PROOF = f"{NEVER_REMOVED} — {VERTRAG} was removed"
# What `verify` says of a package that names the rule in one place only.
MIXED_MARKS = ("the test results and the proof run do not name the same rule for a"
               " test that failed on the base commit: `tests.repaired` and the proof"
               " run's `repairs` are held together or not at all")


def _rows(base, red, green=None, **told):
    return matrix.build(base, red, green, **told)


# ---------------------------------------------------------------------------
# The matrix — no Docker, no database


@pytest.mark.parametrize("task_type", ["feature", "change"])
@pytest.mark.parametrize("before", [FAIL, CRASH])
def test_a_test_red_before_kept_and_green_after_counts_as_repaired(task_type, before):
    """The termine case: the owner's commit made one case of a data-driven test
    red; the Task builds the rule the new example asks for, and the case passes.
    It needs no green before the Task, in a `feature` and in a `change` Task."""
    base = {LANG: before, KURZ: PASS}
    red = {LANG: before, KURZ: PASS, NEW: FAIL}
    green = {LANG: PASS, KURZ: PASS, NEW: PASS}
    told = {"retires": task_type == "change", "task_type": task_type}

    assert matrix.red_problems(_rows(base, red, **told)) == []
    rows = _rows(base, red, green, **told)
    assert matrix.red_problems(rows) == [] and matrix.green_problems(rows) == []
    held = {row["test"]: row for row in rows}
    assert (held[LANG]["kind"], held[LANG]["base"], held[LANG]["green"]) == (
        "existing", before["outcome"], "passed")
    assert matrix.repaired(rows) == [LANG]
    counted = matrix.summary(rows)
    assert (counted["existing"], counted["problems"]) == (2, 0)


def test_read_by_the_rule_before_a_test_red_before_is_refused_at_red():
    """A package sealed before this rule was judged by the one before it: an
    existing test had to be green before the Task. Read by that rule, the same
    rows say so."""
    base, red = {LANG: FAIL, KURZ: PASS}, {LANG: FAIL, KURZ: PASS, NEW: FAIL}
    rows = _rows(base, red, {LANG: PASS, KURZ: PASS, NEW: PASS}, repairs=False)

    assert matrix.red_problems(rows) == [
        f"{LANG} was not green before the Task (failure on the base commit)"]
    assert list(rows) == list(_rows(base, red, {LANG: PASS, KURZ: PASS, NEW: PASS}))
    # A package read per function knew no repaired test either.
    assert matrix.red_problems(_rows(base, red, per_case=False)) == [
        f"{LANG} was not green before the Task (failure on the base commit)"]


def test_a_test_red_before_that_stays_red_is_refused_at_green_with_the_way_out():
    """The hash case: the owner changed the file, the test can never pass
    again. The green verdict refuses the run, and the refusal says which of its
    failing tests failed on the base commit already and how to get past them;
    a test the matrix reads as not green — skipped, gone — is refused in the
    same words."""
    base = {VERTRAG: FAIL, DECISIONS: PASS}
    red = {VERTRAG: FAIL, DECISIONS: PASS, NEW: FAIL}
    rows = _rows(base, red, {VERTRAG: FAIL, DECISIONS: PASS, NEW: PASS})

    assert matrix.red_problems(rows) == [] and matrix.repaired(rows) == []
    assert matrix.red_before(rows) == [VERTRAG]
    assert matrix.red_before_sentence(matrix.red_before(rows)) == (
        f"1 test that failed on the base commit still fails: {MUST_PASS} —"
        f" `tests/test_readme.py` (`test_k6_vertrag_unveraendert`)")
    assert matrix.green_problems(rows) == [
        f"{VERTRAG} failed on the base commit and is failure in the green run:"
        f" {MUST_PASS} (`tests/test_readme.py`)"]
    skipped = _rows(base, red, {VERTRAG: SKIP, DECISIONS: PASS, NEW: PASS})
    assert matrix.red_before(skipped) == []
    assert matrix.green_problems(skipped) == [
        f"{VERTRAG} failed on the base commit and is skipped in the green run:"
        f" {MUST_PASS} (`tests/test_readme.py`)"]
    # Read by the rule before, the sentence is the one it always was.
    assert matrix.green_problems(_rows(base, red, {VERTRAG: SKIP, DECISIONS: PASS,
                                                   NEW: PASS}, repairs=False)) == [
        f"{VERTRAG} is skipped in the green run"]


def test_the_way_out_names_each_file_once_with_its_tests():
    """Several such tests: each file once, with its tests by their short names,
    the first three of a file and how many more; a test whose name leads to no
    Python file is named whole."""
    names = [f"tests.test_ablauf::test_k1_ablauf_schritt[{case}]"
             for case in ("a", "b", "c", "d")] + [VERTRAG, "Suite price::gives a discount"]

    assert matrix.red_before_sentence(names) == (
        f"6 tests that failed on the base commit still fail: each must pass after"
        f" the implementation, or {WAY_OUT} —"
        " `tests/test_ablauf.py` (`test_k1_ablauf_schritt[a]`,"
        " `test_k1_ablauf_schritt[b]`, `test_k1_ablauf_schritt[c]` and 1 more),"
        " `tests/test_readme.py` (`test_k6_vertrag_unveraendert`),"
        " `Suite price::gives a discount`")
    assert matrix.red_before_sentence([]) == ""


def _green_run(**ends):
    """A refused green run of ``tests.test_readme``: a message per failing
    test, or ``None`` for one that passed."""
    from agentctl import gates, junit
    cases = "".join(
        f'<testcase classname="tests.test_readme" name="{name}">'
        + ("" if said is None else f'<failure message="{said}">trace</failure>')
        + "</testcase>" for name, said in ends.items())
    report = f"<testsuite>{cases}</testsuite>".encode()
    return gates.AcceptanceRun(1, junit.parse(report), "", report)


def test_the_words_the_green_gate_adds_never_raise(monkeypatch):
    """What the green gate's refusal says of tests that failed on the base
    commit is words beside its verdict: whatever they meet — facts they cannot
    read, a sentence that breaks — they raise nothing, add nothing, and say in
    the event `scheduler.hint_failed` what broke."""
    said = []
    monkeypatch.setattr(carry.debuglog, "emit",
                        lambda *args, **fields: said.append((args, fields)))
    green = _green_run(test_k6_vertrag_unveraendert="assert 'a' == 'b'",
                       test_k6_decisions_unveraendert=None)
    base, red = {VERTRAG: FAIL, DECISIONS: PASS}, {VERTRAG: FAIL, DECISIONS: PASS}
    facts = SimpleNamespace(matrix={"base": base, "red": red, "stubbed": None,
                                    "told": {"changed": [], "renamed": {}}},
                            correlation={"task": 7, "epoch": 2})

    assert carry._red_before_said(facts, green) == (
        f"1 test that failed on the base commit still fails: {MUST_PASS} —"
        f" `tests/test_readme.py` (`test_k6_vertrag_unveraendert`)")
    assert said == []
    # The matrix read no red run: nothing to say, and nothing broke.
    assert carry._red_before_said(SimpleNamespace(matrix={}), green) == ""
    assert said == []

    # Facts it cannot read: no record of what the Task did to its tests.
    torn = SimpleNamespace(matrix={"base": base, "red": red},
                           correlation={"task": 7, "epoch": 2})
    assert carry._red_before_said(torn, green) == ""
    # A sentence that breaks.
    def broken(names):
        raise RuntimeError("the words broke")
    monkeypatch.setattr(carry.matrix, "red_before_sentence", broken)
    assert carry._red_before_said(facts, green) == ""

    assert [(args[1], fields["hint"], fields["error"], fields["task"])
            for args, fields in said] == [
        ("scheduler.hint_failed", "red_before", "KeyError: 'told'", 7),
        ("scheduler.hint_failed", "red_before", "RuntimeError: the words broke", 7)]


def test_a_test_red_before_that_passes_before_the_implementation_is_refused_at_red():
    """What repairs it is the implementation: one the test Stage made pass —
    through a data file, a helper module beside it — or that it skipped is not
    red before the implementation, and proves nothing about it."""
    base = {LANG: FAIL, KURZ: PASS}

    for red, how in (({LANG: PASS, KURZ: PASS, NEW: FAIL}, "passed"),
                     ({LANG: SKIP, KURZ: PASS, NEW: FAIL}, "was skipped")):
        assert matrix.red_problems(_rows(base, red)) == [
            f"{LANG} failed on the base commit and {how} in the red run, before the"
            f" implementation exists — a test that was red before the Task stays as"
            f" it was and fails until the implementation makes it pass"]
        # A stubbed run beside it changes nothing: the plain run held it.
        stubbed = {LANG: FAIL, KURZ: PASS, NEW: FAIL}
        assert matrix.red_problems(_rows(base, red, stubbed=stubbed)) == [
            f"{LANG} failed on the base commit and {how} in the red run, before the"
            f" implementation exists — a test that was red before the Task stays as"
            f" it was and fails until the implementation makes it pass"]


# An owner's test that asks only that a name of the implementation exists: it
# fails on the base commit, where the name is missing, and in the plain red
# run, and may pass where the stubbed run puts a stub in the name's place.
EXPORT = "tests.test_export::test_k2_export_gibt_es"
NO_NAME = {"outcome": "error", "type": "",
           "message": "ImportError: cannot import name 'export' from 'termine'"}
EXPORT_NEW = "tests.test_dauer::test_k2_export_schreibt_termine"


@pytest.mark.parametrize("under_stub", [FAIL, NO_NAME, PASS, SKIP],
                         ids=["fails", "crashes", "passes", "skipped"])
def test_a_test_red_before_is_read_by_the_plain_red_run_beside_a_stubbed_one(under_stub):
    """The stubbed run is made when a new test crashed in the plain one, and it
    runs every test of the Acceptance Command with the implementation's missing
    names stubbed. What the test Stage left is the plain run's: an existing
    test that failed on the base commit and fails there is red before the
    implementation, however it ends under the stub, and repaired when it
    passes after the implementation."""
    base = {EXPORT: NO_NAME, KURZ: PASS}
    red = {EXPORT: NO_NAME, KURZ: PASS, EXPORT_NEW: NO_NAME}
    stubbed = {EXPORT: under_stub, KURZ: PASS, EXPORT_NEW: FAIL}
    green = {EXPORT: PASS, KURZ: PASS, EXPORT_NEW: PASS}

    assert matrix.red_problems(_rows(base, red, stubbed=stubbed)) == []
    rows = _rows(base, red, green, stubbed=stubbed)
    assert matrix.red_problems(rows) == [] and matrix.green_problems(rows) == []
    held = {row["test"]: row for row in rows}
    assert (held[EXPORT]["red"], held[EXPORT]["stubbed"]) == (
        "crashed", matrix.red_kind(under_stub))
    assert matrix.repaired(rows) == [EXPORT]
    # By the rule before it was not green before the Task, whatever the runs.
    assert matrix.red_problems(_rows(base, red, stubbed=stubbed, repairs=False)) == [
        f"{EXPORT} was not green before the Task (error on the base commit)"]


def test_a_test_red_before_only_the_stubbed_run_held_is_read_by_it():
    """Where the plain red run did not collect the test's file — the test
    Stage's change to it names a name the implementation has not written yet —
    the stubbed run is the only one that held it, and it is read by that run;
    the sentence says which run it was, and what the test Worker can do: keep
    the file collectable without the implementation, so that the plain run
    reads the test, and put a new test that imports what does not exist yet —
    as the briefing asks, at the top of its file — into a file of its own."""
    base = {EXPORT: NO_NAME, KURZ: PASS}
    # The new test stands in the same file, which no longer imports without
    # the implementation: the plain run holds the file's pseudo-test only.
    added = "tests.test_export::test_k2_export_schreibt_termine"
    red = {"::tests.test_export": {"outcome": "error", "type": "",
                                   "message": "collection failure"}, KURZ: PASS}

    for under_stub, how in ((PASS, "passed"), (SKIP, "was skipped")):
        stubbed = {EXPORT: under_stub, added: FAIL, KURZ: PASS}
        assert matrix.red_problems(_rows(base, red, stubbed=stubbed)) == [
            f"{EXPORT} failed on the base commit, was not collected by the plain red"
            f" run and {how} in the stubbed one, before the implementation exists —"
            f" a test that was red before the Task stays as it was and fails until"
            f" the implementation makes it pass: keep its file collectable without"
            f" the implementation, so that the plain red run reads it, and put a new"
            f" test that imports what does not exist yet into a file of its own"]
    stubbed = {EXPORT: NO_NAME, added: FAIL, KURZ: PASS}
    rows = _rows(base, red, {EXPORT: PASS, added: PASS, KURZ: PASS}, stubbed=stubbed)
    assert matrix.red_problems(rows) == [] and matrix.repaired(rows) == [EXPORT]


def test_only_a_test_that_held_to_the_rule_is_listed_as_repaired():
    """Where the matrix only reports, a test that failed on the base commit can
    end green although the red run passed or skipped it, or although the
    implementation changed it, through a helper, after its red run: the
    matrix's sentences report it, and neither the list of repaired tests nor
    the top of the pull request names it as repaired. A changed one whose new
    form did not fail first is named at the top without the claim that it
    did."""
    base = {LANG: FAIL, KURZ: PASS}
    green = {LANG: PASS, KURZ: PASS, NEW: PASS}
    for red in ({LANG: PASS, KURZ: PASS, NEW: FAIL}, {LANG: SKIP, KURZ: PASS, NEW: FAIL}):
        rows = _rows(base, red, green)
        assert matrix.red_problems(rows) and matrix.repaired(rows) == []
        assert carry._red_before_top(SimpleNamespace(matrix={"rows_read": rows})) == []
    altered = _rows(base, {LANG: FAIL, KURZ: PASS, NEW: FAIL}, green,
                    altered={matrix.definition(LANG)})
    assert matrix.green_problems(altered) and matrix.repaired(altered) == []

    told = {"changed": [matrix.definition(LANG)], "retires": True, "task_type": "change"}
    rows = _rows({LANG: FAIL}, {LANG: PASS}, {LANG: PASS}, **told)
    assert matrix.red_problems(rows) and matrix.changed_red(rows) == [LANG]
    assert carry._red_before_top(SimpleNamespace(matrix={"rows_read": rows})) == [
        f"**Changed tests that failed before:** the test Stage changed 1 existing"
        f" test that failed on the base commit: `{LANG}`. Its new form did not both"
        f" fail before the implementation and pass after it: the project's matrix"
        f" only reports, and its findings say so; the section *Existing tests"
        f" retired* shows the text before and after."]


@pytest.mark.parametrize("task_type", ["feature", "change"])
def test_a_test_red_before_that_is_removed_is_refused_at_the_test_gate(task_type):
    """Deleting such a test is refused, in a Task of type `change` too: the
    proof run would only show it failing, which it did before."""
    base = {VERTRAG: FAIL, DECISIONS: PASS}
    red = {DECISIONS: PASS, NEW: FAIL}
    told = {"retires": task_type == "change", "task_type": task_type}

    assert matrix.red_problems(_rows(base, red, **told)) == [REMOVED_AT_RED]
    # By the rule before a Task of type `change` could, and was held to the
    # proof run alone.
    assert matrix.red_problems(_rows(base, red, repairs=False, **told)) == (
        [] if task_type == "change" else
        [f"{VERTRAG} was in the suite before the Task and is not in the red run —"
         f" an existing test stays as it is in this Task; a Task that replaces a"
         f" rule is filed with `type: \"change\"`"])


# What pytest reports of a test file it could not collect: one pseudo-test with
# the file's module and no test in front, which fails.
ALT = "::tests.test_alt"
NOT_COLLECTED = {"outcome": "error", "type": "", "message": "collection failure"}
STAYS_IN_A_FEATURE = (f"{ALT} was in the suite before the Task and is not in the red"
                      f" run — an existing test stays as it is in this Task; a Task"
                      f" that replaces a rule is filed with `type: \"change\"`")


@pytest.mark.parametrize("task_type", ["feature", "change"])
def test_the_pseudo_test_of_a_file_the_base_run_could_not_collect_is_no_removed_test(
        task_type):
    """A test file the base commit's run could not collect is one pseudo-test
    there, and no test: the proof run reads it as none. The test gate agrees.
    Where the test Stage removes the file, or renames it, the rules that were
    there read it: a Task of type `change` may, and its proof run has nothing
    to prove of it; a `feature` is refused as before, with the type a Task that
    replaces a rule is filed with, and the hint says that type. A test that
    failed on the base commit and was removed beside it is still refused."""
    change = task_type == "change"
    base = {ALT: NOT_COLLECTED, DECISIONS: PASS}
    told = {"retires": change, "task_type": task_type}
    removed = {DECISIONS: PASS, NEW: FAIL}
    renamed = {**removed, "tests.test_alt_neu::test_k3_alt": FAIL}

    for red in (removed, renamed):
        rows = _rows(base, red, **told)
        assert [row["kind"] for row in rows if row["test"] == ALT] == ["retired"]
        assert matrix.red_problems(rows) == ([] if change else [STAYS_IN_A_FEATURE])
        assert matrix.red_problems(rows) == matrix.red_problems(
            _rows(base, red, repairs=False, **told))
        assert spec_hint.retired_fact(rows, task_type) == (
            None if change else {"pattern": spec_hint.RETIRED, "tests": [ALT]})

        # The proof run of what the test gate let through says the same.
        retired = _retired(*[(entry["test"], entry["how"])
                             for entry in matrix.retired(rows)])
        plain = {ALT: NOT_COLLECTED, DECISIONS: PASS}
        entries = matrix.proof_entries(retired, plain, base=base)
        assert [(entry["test"], entry["how"], entry["end"]) for entry in entries] == [
            (ALT, "removed", "no test")]
        assert not matrix.removed_red(entries[0])
        assert matrix.proof_problems(entries, plain, retired=retired) == []

    # Beside it, a test that failed on the base commit and was removed.
    both = _rows({**base, VERTRAG: FAIL}, removed, **told)
    assert matrix.red_problems(both) == (
        [REMOVED_AT_RED] if change else [STAYS_IN_A_FEATURE, REMOVED_AT_RED])


def test_a_test_red_before_that_is_changed_is_held_like_every_changed_test():
    """A Task of type `change` may change it: its new form must fail before the
    implementation and pass after it. A `feature` may not change it."""
    base = {LANG: FAIL, KURZ: PASS}
    told = {"changed": ["tests.test_ablauf::test_k1_ablauf_schritt"],
            "retires": True, "task_type": "change"}
    rows = _rows(base, {LANG: FAIL, KURZ: FAIL}, {LANG: PASS, KURZ: PASS}, **told)

    assert [row["kind"] for row in rows] == ["retired", "retired"]
    assert matrix.red_problems(rows) == [] and matrix.green_problems(rows) == []
    assert matrix.changed_red(rows) == [LANG]
    assert matrix.repaired(rows) == []
    assert matrix.red_problems(_rows(base, {LANG: PASS, KURZ: FAIL}, **told)) == [
        f"{LANG} was changed and passed before the implementation exists"]
    assert matrix.red_problems(_rows(
        base, {LANG: FAIL, KURZ: FAIL}, **{**told, "retires": False,
                                            "task_type": "feature"})) == [
        f"{name} is an existing test and was changed — an existing test stays as it"
        f" is in this Task; a Task that replaces a rule is filed with"
        f" `type: \"change\"`" for name in (KURZ, LANG)]


# ---------------------------------------------------------------------------
# The proof run proves nothing of a test that failed before the Task


def _retired(*tests):
    return {"base": "b" * 40, "commit": "c" * 40,
            "tests": [{"test": name, "how": how, "definition": matrix.definition(name)}
                      for name, how in tests],
            "definitions": {}}


def test_a_removed_test_that_failed_before_is_not_retired_on_the_proof_run_alone():
    """It fails unchanged on the new implementation, as it failed before: that
    is no proof, and the test is never removed. By the rule before it was."""
    retired = _retired((VERTRAG, "removed"))
    plain = {VERTRAG: FAIL, DECISIONS: PASS}
    entries = matrix.proof_entries(retired, plain, base={VERTRAG: FAIL, DECISIONS: PASS})

    assert [(entry["base"], entry["end"]) for entry in entries] == [("failure", "assertion")]
    sentence = REMOVED_AT_PROOF
    assert matrix.proof_problems(entries, plain, retired=retired) == [sentence]
    # What a later briefing carries is the same sentence: it quotes no run.
    # Its reader is the test Worker of the next execution, whose commit holds
    # the test: it is told the rule, not to put back what is there.
    assert matrix.proof_problems(entries, plain, retired=retired, quote=False) == [sentence]
    assert "put it back" not in sentence
    assert matrix.proof_problems(entries, plain, retired=retired, repairs=False) == []


def test_a_refused_removal_carries_the_way_out_within_what_a_re_plan_quotes():
    """A re-plan quotes each failed attempt's reason, bounded. What such a test
    has to do and the way out stand before the test's name, and the name
    within the bound too, at the test gate and in the proof run."""
    for reason in (f"matrix: {REMOVED_AT_RED}", f"proof-run: {REMOVED_AT_PROOF}"):
        quoted = replan.span(reason, replan.REASON_CHARS)
        assert WAY_OUT in quoted and VERTRAG in quoted, quoted
        assert quoted.index(WAY_OUT) < quoted.index(VERTRAG)


# The Failure Report's `attempt:` line of a final refusal of the proof run.
FROZEN = ("1 — no further attempt was made: the test files are frozen, and no"
          " implementation can ")
NEEDLESS = "mend a test that was retired without need"
PUT_BACK = "put back a removed test that failed on the base commit"


def test_the_failure_report_says_what_no_implementation_can_mend_after_a_refused_proof_run():
    """The proof run's refusal is final: no implementation can mend a test
    that was retired without need, nor put back a removed test that failed on
    the base commit, which was not retired without need — the run proved
    nothing of it. The `attempt:` line says which of the two it refused, or
    both; a proof run read by the rule before refused no removed test of that
    kind."""
    def line(*entries, repairs=True):
        run = SimpleNamespace(
            budget="model", gate=matrix.PROOF_GATE, final=True, attempt_no=1, counts={},
            proof_run={"tests": list(entries), **({"repairs": True} if repairs else {})})
        return carry._budget_status(run)

    still = {"test": KURZ, "how": "removed", "base": "passed", "end": "passed",
             "stubbed": False}
    unread = {"test": KURZ, "how": "changed", "base": "passed", "end": "uncollected",
              "stubbed": False}
    removed = {"test": VERTRAG, "how": "removed", "base": "failure", "end": "assertion",
               "stubbed": False}
    proven = {"test": LANG, "how": "changed", "base": "passed", "end": "assertion",
              "stubbed": False}

    assert line(still, proven) == FROZEN + NEEDLESS
    assert line(unread) == FROZEN + NEEDLESS
    assert line(removed, proven) == FROZEN + PUT_BACK
    assert line(still, removed) == FROZEN + f"{NEEDLESS} or {PUT_BACK}"
    assert line(still, removed, repairs=False) == FROZEN + NEEDLESS
    # A run with no record of its tests says what it always said.
    run = SimpleNamespace(budget="model", gate=matrix.PROOF_GATE, final=True,
                          attempt_no=1, counts={}, proof_run=None)
    assert carry._budget_status(run) == FROZEN + NEEDLESS


def test_the_proofs_say_what_no_implementation_can_mend_after_a_refused_proof_run():
    """`docs/PROOFS.md` describes a refused proof run in the words of the
    Failure Report: a removed test that failed on the base commit was not
    retired without need, and the draft shows it beside the tests that did not
    fail."""
    proofs = " ".join((ROOT / "docs" / "PROOFS.md").read_text(encoding="utf-8").split())
    assert ("no implementation can mend a test that was retired without need or put"
            " back a removed test that failed on the base commit") in proofs
    assert ("carries the same section, with the tests that did not fail and the"
            " removed ones that failed on the base commit") in proofs


def test_a_changed_test_that_failed_before_is_held_by_its_new_form():
    """Its failing in the proof run proves nothing, and asks for nothing: what
    holds it is its new form, red and then green. One whose old text passes on
    the new implementation was repaired, and is asked back as it was."""
    retired = _retired((LANG, "changed"))
    base = {LANG: FAIL, KURZ: PASS}

    failing = matrix.proof_entries(retired, {LANG: FAIL}, base=base)
    assert matrix.proof_problems(failing, {LANG: FAIL}, retired=retired) == []
    passing = matrix.proof_entries(retired, {LANG: PASS}, base=base)
    assert matrix.proof_problems(passing, {LANG: PASS}, retired=retired) == [
        f"{LANG} still passes unchanged on the new implementation — keep it as it was"]


def test_the_pull_request_says_what_holds_a_test_that_failed_before():
    """The section on the tests that were there: a removed one that failed
    before is why the Task was refused; the paragraph on tests that did not
    pass on the base commit says the rule that holds them — a changed one by
    its new form, none removed — and claims of no test that it held: the draft
    of a Task refused for removing one, and a green Task whose matrix only
    reports, show it beside tests that did not. A proof run read by the rule
    before reads as it always did."""
    retired = _retired((VERTRAG, "removed"), (LANG, "changed"))
    proof = {"repairs": True,
             "tests": [{"test": VERTRAG, "how": "removed", "base": "failure",
                        "end": "assertion", "stubbed": False},
                       {"test": LANG, "how": "changed", "base": "failure",
                        "end": "assertion", "stubbed": False}],
             "problems": ["the sentence of the gate"]}

    text = matrix.old_tests_section(retired, proof)
    assert ("**1 that failed on the base commit already was removed**, so the Task"
            " was refused. What the gate found, test by test:") in text
    assert "\n- the sentence of the gate\n" in text
    assert (f"2 of them did not pass on the base commit either (`{VERTRAG}`, `{LANG}`):"
            f" that such a test fails in the proof run says nothing about the change."
            f" A changed one is held by its new form, which must fail before the"
            f" implementation and pass after it, and none of them may be"
            f" removed.") in text
    # The rule, not a fact: one of them was removed, and nothing here says
    # how the new form of the changed one ended.
    assert "none of them is removed" not in text
    assert "which failed before the implementation and passes after it" not in text

    before = matrix.old_tests_section(retired, {**proof, "repairs": False, "problems": []})
    assert "was removed**" not in before and "A changed one is held" not in before
    assert "that such a test fails in the proof run says nothing about the change.\n" \
        in before


def test_the_pull_request_names_at_its_top_the_tests_that_failed_before():
    """A green Task's pull request opens with the existing tests that failed on
    the base commit: the ones it repaired, and the ones its test Stage changed,
    whose new form failed before the implementation and passes after it. Read
    by the rule before, nothing of the kind is said."""
    base = {LANG: FAIL, KURZ: FAIL, VERTRAG: FAIL, DECISIONS: PASS}
    red = {LANG: FAIL, KURZ: FAIL, VERTRAG: FAIL, DECISIONS: PASS, NEW: FAIL}
    green = {LANG: PASS, KURZ: PASS, VERTRAG: PASS, DECISIONS: PASS, NEW: PASS}
    told = {"changed": ["tests.test_ablauf::test_k1_ablauf_schritt"],
            "retires": True, "task_type": "change"}

    rows = _rows(base, red, green, **told)
    assert carry._red_before_top(SimpleNamespace(matrix={"rows_read": rows})) == [
        f"**Repaired tests:** 1 existing test that failed on the base commit passes"
        f" now, as it was: `{VERTRAG}`.",
        f"**Changed tests that failed before:** the test Stage changed 2 existing"
        f" tests that failed on the base commit: `{KURZ}`, `{LANG}`. Each new form"
        f" failed before the implementation and passes after it; the section"
        f" *Existing tests retired* shows the text before and after."]
    before = _rows(base, red, green, repairs=False, **told)
    assert carry._red_before_top(SimpleNamespace(matrix={"rows_read": before})) == []
    assert carry._red_before_top(SimpleNamespace(matrix={})) == []


# ---------------------------------------------------------------------------
# What `verify` asks of the two marks of the rule, without a stored run


def _package(tmp_path, tests: dict):
    """A package with an empty log and ``tests`` as its test results: enough
    for the points that read the manifest before any stored report."""
    (tmp_path / evidence.LOG).write_text("", encoding="utf-8")
    manifest = {"outcome": "green", "gates": {"verdicts": []}, "tests": tests}
    return {point.name: point for point in verify.record_points(tmp_path, manifest)}


def test_verify_refutes_a_package_that_names_repaired_tests_and_holds_no_matrix(tmp_path):
    """Which tests a Task repaired is read from its matrix: a package that names
    some and holds none says what nothing shows. One that names none — no
    matrix was read, or it was sealed before the rule — says nothing."""
    points = _package(tmp_path, {"matrix": None, "repaired": [LANG]})
    assert points["matrix"].verdict == verify.REFUTED
    assert points["matrix"].detail == ("the package names repaired tests and holds no"
                                       " matrix")
    for named in ({"repaired": None}, {"repaired": []}, {}):
        assert "matrix" not in _package(tmp_path, {"matrix": None, **named}), named


def test_verify_refutes_a_package_that_names_the_rule_in_one_place_only(tmp_path):
    """The Scheduler writes both marks of the rule or, before it, neither: the
    test results name the repaired tests, the proof run says `repairs`. One
    without the other would read the matrix by one rule and the proof run by
    the other."""
    retired = {"tests": [{"test": VERTRAG, "how": "removed"}]}
    for tests in ({"repaired": [], "retired": retired, "proof_run": {"tests": []}},
                  {"retired": retired, "proof_run": {"tests": [], "repairs": True}}):
        points = _package(tmp_path, {"matrix": None, **tests})
        assert points["proof-run"].verdict == verify.REFUTED, tests
        assert points["proof-run"].detail == MIXED_MARKS, tests


# ---------------------------------------------------------------------------
# What the glossary and the proofs say


def test_the_glossary_and_the_proofs_name_the_repaired_test():
    context = (ROOT / "CONTEXT.md").read_text(encoding="utf-8")
    proofs = (ROOT / "docs" / "PROOFS.md").read_text(encoding="utf-8")
    entry = context[context.index("**Repaired Test**:"):].split("\n\n", 1)[0]
    for said in ("failed on the base commit", "kept its text", "passes after",
                 "left out of the Acceptance Command", "never removed",
                 "_Avoid_:"):
        assert said in entry, said
    assert "Repaired Test" in context[context.index("**Red/Green Matrix**:"):
                                      context.index("**Retired Test**:")]
    section = proofs[proofs.index("**A test that was red before the Task.**"):]
    section = " ".join(section.split("\n\n**", 1)[0].split())
    for said in ("repaired", "left out of the Acceptance Command", "never removed",
                 "proves nothing", "`tests.repaired`", "rule before"):
        assert said in section, said


def test_the_glossary_and_the_proofs_say_where_a_repaired_test_counts():
    """The matrix accepts a repaired test in every Task it reads; a `refactor`
    and a `protected` Task still need the whole suite green on the base commit
    (the gate `suite`), so such a test ends them as before. Such a test is
    never removed where the matrix is read, which is not a `feature` of a
    project whose matrix is off. And `verify` asks the two marks of the rule
    to stand together only of a package with a proof run."""
    context = (ROOT / "CONTEXT.md").read_text(encoding="utf-8")
    proofs = (ROOT / "docs" / "PROOFS.md").read_text(encoding="utf-8")
    entry = context[context.index("**Repaired Test**:"):].split("\n\n", 1)[0]
    section = proofs[proofs.index("**A test that was red before the Task.**"):]
    section = " ".join(section.split("\n\n**", 1)[0].split())
    for text in (entry, section):
        assert "of any type" not in text
        for said in ("in every Task it reads", "`refactor`", "`protected`",
                     "the gate `suite`", "green on the base commit",
                     "never removed where the matrix is read"):
            assert said in text, said
    assert "one of the two marks without the other" not in section
    for said in ("whose proof run says `repairs` while its test results do not name"
                 " their repaired tests, or the other way round",
                 "A package that retired no test holds no proof run",
                 "whose matrix is `off` reads no matrix and makes no proof run",
                 "A file the base run could not collect is no such test",
                 "a Task of type `change` may remove or rename such a file"):
        assert said in section, said
    assert "whose suite holds such a test is still refused by the gate `suite`" in entry
    assert "The matrix accepts a repaired test in every Task it reads" in section
    assert "a file of its own" in section


# ---------------------------------------------------------------------------
# The real Task Executions: an appointment book and its tests

CODE_PATH, NEW_PATH = "termine.py", "tests/test_dauer.py"
ABLAUF_PATH, README_PATH = "tests/test_ablauf.py", "tests/test_readme.py"
CODE = '''DAUER = {"kurz": 15, "lang": 30}


def dauer(art):
    """Minutes an appointment of this kind takes."""
    return DAUER[art]
'''
CODE_NEW = CODE.replace('"lang": 30', '"lang": 45')
# The examples the owner's commit replaced: a long appointment takes 45 minutes.
BEISPIELE = json.dumps([{"name": "kurz", "art": "kurz", "minuten": 15},
                        {"name": "lang", "art": "lang", "minuten": 45}], indent=1) + "\n"
ABLAUF = '''import json
from pathlib import Path

import pytest

from termine import dauer

BEISPIELE = json.loads(
    (Path(__file__).resolve().parent.parent / "beispiele" / "ablauf.json")
    .read_text(encoding="utf-8"))


@pytest.mark.parametrize("beispiel", BEISPIELE, ids=[b["name"] for b in BEISPIELE])
def test_k1_ablauf_schritt(beispiel):
    assert dauer(beispiel["art"]) == beispiel["minuten"]
'''
NEW_TEST = '''from termine import dauer


def test_k1_lang_dauert_45():
    assert dauer("lang") == 45
'''
# The owner's contract as the Wave before pinned it, and as his commit left it.
VERTRAG_BEFORE = "# Vertrag\n\nEin langer Termin dauert 30 Minuten.\n"
VERTRAG_NOW = "# Vertrag\n\nEin langer Termin dauert 45 Minuten.\n"
ENTSCHEIDUNGEN = "# Entscheidungen\n"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


README_TESTS = f'''import hashlib
from pathlib import Path

WURZEL = Path(__file__).resolve().parent.parent


def _hash(datei):
    return hashlib.sha256((WURZEL / datei).read_bytes()).hexdigest()


def test_k6_vertrag_unveraendert():
    assert _hash("docs/VERTRAG.md") == "{_sha(VERTRAG_BEFORE)}"


def test_k6_decisions_unveraendert():
    assert _hash("DECISIONS.md") == "{_sha(ENTSCHEIDUNGEN)}"
'''
VERTRAG_TEST = f'''

def test_k6_vertrag_unveraendert():
    assert _hash("docs/VERTRAG.md") == "{_sha(VERTRAG_BEFORE)}"
'''
# The test file with the pinned contract's test taken out.
README_WITHOUT = README_TESTS.replace(VERTRAG_TEST, "")
assert VERTRAG_TEST in README_TESTS and "vertrag" not in README_WITHOUT

PYTEST = "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT"
BODY = ("## Goal\n\nA long appointment takes 45 minutes now, as the examples say.\n\n"
        "## Acceptance criteria\n\n- K1: a long appointment takes 45 minutes.\n")
NOTE = "Done.\n"
SEED_ABLAUF = {CODE_PATH: CODE, "beispiele/ablauf.json": BEISPIELE, ABLAUF_PATH: ABLAUF}
SEED_README = {CODE_PATH: CODE, "docs/VERTRAG.md": VERTRAG_NOW,
               "DECISIONS.md": ENTSCHEIDUNGEN, README_PATH: README_TESTS}


def _stage(messages):
    for message in messages:
        text = message.get("content") or "" if message.get("role") == "user" else ""
        if "Your tests must fail now" in text:
            return "test"
        if "Make the tests pass without changing them" in text:
            return "implementation"
        if ".tomsquad/facts.md" in text:
            return "report"
    return None


def _worker(script):
    """``script[stage]``: rounds of ``("read", path)`` / ``("write", path, text)``."""
    def respond(request):
        messages = request.get("messages") or []
        rounds = script.get(_stage(messages)) or []
        done = sum(1 for message in messages
                   if message.get("role") == "assistant" and message.get("tool_calls"))
        if done >= len(rounds):
            return {"content": "done"}
        return {"tool_calls": [
            {"name": "read_file", "arguments": {"path": call[1]}} if call[0] == "read"
            else {"name": "write_file", "arguments": {"path": call[1], "content": call[2]}}
            for call in rounds[done]]}
    return respond


def _script(*tests) -> dict:
    """The test Stage writes ``tests`` — ``(path, text)`` pairs, a file that is
    there read first — and the implementation builds the new rule."""
    there = [("read", path) for path, _text in tests if path != NEW_PATH]
    return {"test": ([there] if there else [])
            + [[("write", path, text) for path, text in tests]],
            "implementation": [[("read", CODE_PATH)], [("write", CODE_PATH, CODE_NEW)]],
            "report": [[("write", ".tomsquad/note.md", NOTE)]]}


def _seed(forge_root, tmp_path, files) -> None:
    """The base commit: the default branch as the owner's commit left it."""
    clone = tmp_path / "seeding"
    _git("clone", str(forge_root / OWNER / f"{REPO_NAME}.git"), str(clone))
    for path, text in files.items():
        (clone / path).parent.mkdir(parents=True, exist_ok=True)
        (clone / path).write_text(text, encoding="utf-8")
    _git("add", "-A", cwd=clone)
    _git("-c", "user.email=owner@localhost", "-c", "user.name=owner",
         "commit", "-m", "the owner's commit", cwd=clone)
    _git("push", "origin", "HEAD:main", cwd=clone)


def _plan(test_paths):
    return [{"type": "test", "workers": [{"profile": "testwriter", "paths": test_paths}]},
            {"type": "implementation",
             "workers": [{"profile": "implementer-small", "paths": [CODE_PATH]}]},
            {"type": "report", "workers": [{"profile": "reporter", "paths": []}]}]


def _run(conn, forge_root, tmp_path, *, seed, acceptance, test_paths, script,
         task_type=None):
    _seed(forge_root, tmp_path, seed)
    project_id = _project(conn)
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task('demo', 'a long appointment takes 45',"
        " %s, %s, %s::jsonb, 0, 'planner')",
        (BODY, acceptance, json.dumps(_plan(test_paths)))).fetchone()[0]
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


def _repaired_world(conn, forge_root, tmp_path):
    """The termine case: the examples changed, the data-driven test of the
    Wave before fails on the base commit, and the Task builds the new rule."""
    return _run(conn, forge_root, tmp_path, seed=SEED_ABLAUF,
                acceptance=f"{PYTEST} {ABLAUF_PATH} {NEW_PATH}", test_paths=[NEW_PATH],
                script=_script((NEW_PATH, NEW_TEST)), task_type="change")


def _readme_world(conn, forge_root, tmp_path, tests, *, task_type=None):
    """The hash case: the owner changed the contract a test pins by its hash."""
    return _run(conn, forge_root, tmp_path, seed=SEED_README,
                acceptance=f"{PYTEST} {README_PATH} {NEW_PATH}",
                test_paths=[README_PATH, NEW_PATH], script=_script(*tests),
                task_type=task_type)


def _stages(world):
    return [(row["stage"], row["attempt_no"], row["outcome"]) for row in world.attempts]


def _points(package, remote, **told):
    return {point.name: point for point in verify.verify(package, repo=remote, **told)}


def _confirmed(package, remote, **told):
    told.setdefault("root", evidence.read_manifest(package)["chain"]["root"])
    points = _points(package, remote, **told)
    assert verify.overall(points.values()) == verify.CONFIRMED, [
        (point.name, point.detail) for point in points.values()
        if point.verdict != verify.CONFIRMED]
    return points


def _prove_again(conn, fresh_db, forge_root, tmp_path, world):
    """The merge queue's proof of the reviewing Task on a default branch that
    moved on; the queue's answer."""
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
    return queue.proofs(conn, world.task)[-1]


@requires_docker
def test_a_test_the_owners_commit_turned_red_is_repaired_by_the_task(
        conn, fresh_db, forge_root, tmp_path, image):
    """Red on the base commit, unchanged, green after: the Task is green, the
    package lists the repaired test, the pull request names it at its top, and
    `verify` and the merge queue read it by the rule it was judged by."""
    from test_evidence_carry import _reseal

    world = _repaired_world(conn, forge_root, tmp_path)

    assert world.outcome == "reviewing", world.attempts
    assert _stages(world) == [("test", 1, "pass"), ("implementation", 1, "pass"),
                              ("report", 1, "pass")]
    manifest = evidence.read_manifest(world.package)
    tests = manifest["tests"]
    rows = {row["test"]: row for row in tests["matrix"]["rows"]}
    assert rows[LANG] == {"test": LANG, "kind": "existing", "base": "failure",
                          "red": "assertion", "stubbed": None, "green": "passed"}
    assert rows[KURZ]["base"] == "passed"
    assert tests["repaired"] == [LANG]
    assert tests["retired"] is None and tests["proof_run"] is None

    # At the top of the pull request, above the Success Report's heading.
    body = world.forge.created[0]["body"]
    top = body[:body.index(f"# Task {world.task} — ")]
    assert (f"**Repaired tests:** 1 existing test that failed on the base commit"
            f" passes now, as it was: `{LANG}`.") in top

    points = _confirmed(world.package, world.remote)
    assert points["matrix"].verdict == verify.CONFIRMED

    answer = _prove_again(conn, fresh_db, forge_root, tmp_path, world)
    assert (answer["state"], answer["result"]) == ("done", "proven"), answer
    again = evidence.package_dir(world.project, world.task, world.epoch, 1)
    renewed = evidence.read_manifest(again)["tests"]
    assert renewed["repaired"] == [LANG]
    assert renewed["matrix"]["rows"] == tests["matrix"]["rows"]
    _confirmed(again, world.remote)

    # The same package, claiming the rule before — it names no repaired test:
    # read by that rule, an existing test was not green before the Task, and
    # a package recorded as green under `required` with that is refuted.
    before = json.loads(json.dumps(manifest))
    del before["tests"]["repaired"]
    _reseal(world.package, before)
    found = _points(world.package, world.remote, rerun=False)
    assert found["matrix"].verdict == verify.REFUTED
    assert found["matrix"].detail == (
        f"recorded as green, but: {LANG} was not green before the Task (failure on"
        f" the base commit)")
    # And one that names other repaired tests than its matrix gives.
    forged = json.loads(json.dumps(manifest))
    forged["tests"]["repaired"] = []
    _reseal(world.package, forged)
    found = _points(world.package, world.remote, rerun=False)
    assert found["matrix"].verdict == verify.REFUTED
    assert found["matrix"].detail == ("the repaired tests the package names are not"
                                      " the ones its matrix gives")
    # And one that names them and holds no matrix to show them.
    bare = json.loads(json.dumps(manifest))
    bare["tests"]["matrix"] = None
    _reseal(world.package, bare)
    found = _points(world.package, world.remote, rerun=False)
    assert found["matrix"].verdict == verify.REFUTED
    assert found["matrix"].detail == ("the package names repaired tests and holds no"
                                      " matrix")


@requires_docker
def test_a_test_red_before_that_no_implementation_can_mend_names_the_way_out(
        conn, forge_root, tmp_path, image):
    """The hash case: the test Stage leaves the pinned contract's test as it
    was, which the test gate accepts; the implementation cannot make it pass,
    and the green gate refuses each attempt in words that name the test and the
    way out. The words reach the Failure Report, the draft pull request and the
    message a re-plan hands the Planner."""
    world = _readme_world(conn, forge_root, tmp_path, [(NEW_PATH, NEW_TEST)])

    assert world.outcome == "failed", world.attempts
    assert _stages(world) == [("test", 1, "pass"), ("implementation", 1, "fail"),
                              ("implementation", 2, "fail")]
    said = (f"1 test that failed on the base commit still fails: {MUST_PASS} —"
            f" `tests/test_readme.py` (`test_k6_vertrag_unveraendert`)")
    for refused in world.attempts[1:]:
        assert refused["reason"] == f"green: exit code 1; {said}"
        assert f"detail: exit code 1; {said}" in refused["failure_report"]
    body = world.forge.created[0]["body"]
    assert said in body
    # A re-plan quotes each failed attempt's reason, bounded: the way out and
    # the file stand within the bound, before the names of the tests.
    message = replan.message(replan.facts(conn, world.task))
    assert f"{WAY_OUT} — `tests/test_readme.py`" in replan.span(
        world.attempts[-1]["reason"], replan.REASON_CHARS)
    assert f"{WAY_OUT} — `tests/test_readme.py`" in message


@requires_docker
def test_a_test_red_before_that_the_test_stage_removes_is_refused_at_the_test_gate(
        conn, forge_root, tmp_path, image):
    """Removed by a Task of type `change`: refused by name before any
    implementation runs, with what to do instead."""
    world = _readme_world(conn, forge_root, tmp_path,
                          [(README_PATH, README_WITHOUT), (NEW_PATH, NEW_TEST)],
                          task_type="change")

    assert world.outcome == "failed", world.attempts
    assert {row["stage"] for row in world.attempts} == {"test"}, [
        (row["stage"], row["outcome"], row["reason"]) for row in world.attempts]
    assert world.attempts[0]["reason"] == f"matrix: {REMOVED_AT_RED}"


@requires_docker
def test_while_the_matrix_only_reports_the_proof_run_refuses_the_removal(
        conn, forge_root, tmp_path, image, monkeypatch):
    """Where the matrix's sentences refuse nothing, the proof run, which
    follows no setting, still does not retire such a test: the refusal is final
    for the execution."""
    resolved = settings.resolve({"gates.matrix.mode": "advisory"})
    monkeypatch.setattr(projects, "settings_for",
                        lambda slug, directory=None, *, deployment=None:
                        (resolved, {"found": True, "refused": ""}))
    world = _readme_world(conn, forge_root, tmp_path,
                          [(README_PATH, README_WITHOUT), (NEW_PATH, NEW_TEST)],
                          task_type="change")

    assert world.outcome == "failed", world.attempts
    assert _stages(world) == [("test", 1, "pass"), ("implementation", 1, "fail")]
    assert world.attempts[-1]["reason"] == f"proof-run: {REMOVED_AT_PROOF}"
    # Why no further attempt follows: not a test retired without need.
    report = world.attempts[-1]["failure_report"]
    assert f"attempt: {FROZEN}{PUT_BACK}\n" in report
    assert "retired without need" not in report
    proof = evidence.read_manifest(world.package)["tests"]["proof_run"]
    assert proof["repairs"] is True
    assert [(entry["test"], entry["how"], entry["base"], entry["end"])
            for entry in proof["tests"]] == [(VERTRAG, "removed", "failure", "assertion")]
    body = world.forge.created[0]["body"]
    assert ("**1 that failed on the base commit already was removed**, so the Task"
            " was refused.") in body
    assert f"Attempt: {FROZEN}{PUT_BACK}" in body
    assert "retired without need" not in body
    # Further down, the same draft says the rule, and not that none was removed.
    assert "none of them may be removed." in body
    assert "none of them is removed" not in body
    points = _points(world.package, world.remote, rerun=False)
    assert points["proof-run"].verdict == verify.CONFIRMED, points["proof-run"].detail


def _by_the_rule_before(patch) -> None:
    """The Scheduler as it judged before this rule: a test red on the base
    commit was refused at the test gate unless a Task of type `change` retired
    it, and the proof run alone held what it retired."""
    build, problems = matrix.build, matrix.proof_problems
    patch.setattr(matrix, "build",
                  lambda *args, **told: build(*args, **{**told, "repairs": False}))
    patch.setattr(matrix, "proof_problems",
                  lambda *args, **told: problems(*args, **{**told, "repairs": False}))


@requires_docker
def test_a_package_sealed_by_the_rule_before_is_read_by_it(
        conn, fresh_db, forge_root, tmp_path, image, monkeypatch):
    """A Task of type `change` that removed a test red on the base commit was
    green by the rule before: the proof run showed it failing. Its package
    names no repaired tests and no rule of its proof run, and `verify` and the
    merge queue read it by that rule; the renewed package says the same rule.
    The same package claiming the rule now is refuted where it differs."""
    from test_evidence_carry import _reseal

    with monkeypatch.context() as patch:
        _by_the_rule_before(patch)
        world = _readme_world(conn, forge_root, tmp_path,
                              [(README_PATH, README_WITHOUT), (NEW_PATH, NEW_TEST)],
                              task_type="change")
    assert world.outcome == "reviewing", world.attempts
    manifest = evidence.read_manifest(world.package)
    assert [entry["end"] for entry in manifest["tests"]["proof_run"]["tests"]] == [
        "assertion"]

    # Sealed by the Scheduler of this day, it says the rule now, which it was
    # not judged by.
    found = _points(world.package, world.remote, rerun=False)
    assert found["matrix"].verdict == verify.REFUTED
    assert found["matrix"].detail == f"recorded as green, but: {REMOVED_AT_RED}"
    assert found["proof-run"].verdict == verify.REFUTED

    # One of the two marks without the other says two rules at once.
    for drop in ("repaired", "repairs"):
        mixed = json.loads(json.dumps(manifest))
        if drop == "repaired":
            del mixed["tests"]["repaired"]
        else:
            del mixed["tests"]["proof_run"]["repairs"]
        _reseal(world.package, mixed)
        found = _points(world.package, world.remote, rerun=False)
        assert found["proof-run"].verdict == verify.REFUTED, drop
        assert found["proof-run"].detail == MIXED_MARKS, drop

    # As the Scheduler before this rule sealed it.
    before = json.loads(json.dumps(manifest))
    del before["tests"]["repaired"]
    del before["tests"]["proof_run"]["repairs"]
    _reseal(world.package, before)
    _confirmed(world.package, world.remote)

    answer = _prove_again(conn, fresh_db, forge_root, tmp_path, world)
    assert (answer["state"], answer["result"]) == ("done", "proven"), answer
    again = evidence.package_dir(world.project, world.task, world.epoch, 1)
    renewed = evidence.read_manifest(again)["tests"]
    assert "repaired" not in renewed and "repairs" not in renewed["proof_run"]
    assert renewed["proof_run"]["problems"] == []
    _confirmed(again, world.remote)
