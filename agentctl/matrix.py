"""agentctl/matrix.py — the red/green matrix of one Task, test by test.

The red and green verdicts count: at least one failure, then none. A count
cannot tell a test that failed at its assertion from a file that could not be
imported, a new test from one that was always there, or a suite that lost a
test from one that never had it. The matrix names every test instead: whether
the Task added it, and how it ended on the base commit, in the red run and in
the green run.

It is built from three JUnit reports the Scheduler read itself
(``junit.details``) and, where the plain red run could not reach an assertion,
from a fourth: the same run with the missing implementation stubbed. A test is
*new* when the base run did not have it, *retired* when the base run had it and
the Task changed it or removed it (:func:`test_changes`), and *existing* when
it is the base commit's test as it was. That is read case by case: of a
parametrized test, a case whose own entry and whose function read as on the
base commit is the existing test it was, whatever the Task did to the cases
beside it. The rules it is read by:

- **a new test, and a retired test in its new form, must be red** — collected
  by the plain run or the stubbed one and ended there in a failure or an
  error: at an assertion, or by a crash. A test that passed before the
  implementation exists asserts nothing about it, nor does one that passes on
  the stub; one that was skipped never ran, and neither did a file no run
  could collect;
- **a new test, and a retired test in its new form, must be green** after the
  implementation, and a test is changed in the test Stage only: one changed
  after its red run was never red as it now stands;
- **an existing test must be green after the implementation** — and before
  it, unless it failed on the base commit already: such a test, kept as it
  was, still failing in the red run — the plain one, where it holds the test
  — and passing after the implementation, is *repaired* (:func:`repaired`);
  one that still does not pass after it is
  refused, and the refusal names the way past it — its file left out of the
  Acceptance Command (:func:`red_before_sentence`). It is never removed;
- **only a Task of type ``change`` retires a test** — in every other Task an
  existing test that was changed, or that the red run no longer holds, is
  refused by name, with the type a Task that replaces a rule is filed with. No
  list in a Specification permits it.

A package sealed before that was read per function — one edited entry of a
parameter list changed every case — and by a list: an existing test could go
when the Specification named it under ``## Tests it may remove``
(:func:`removable`), and any Task could change one that was red first. Such a
package is still read by that rule (``per_case``). A package sealed before a
test that failed on the base commit could count as repaired was judged with
every existing test green before the Task, and with a Task of type ``change``
free to remove one that was not, on the proof run alone; it is read by that
rule (``repairs``).

Whether a failure is *an assertion* is the test runner's wording, so it is a
pattern: the default knows pytest and unittest, and a project names its own
(``gates.matrix.assertion``). Any other failure, and JUnit's ``<error>``, is a
*crash*. Both are red, and the matrix keeps which: where a crash came from —
the code under test or the test's own line — cannot be decided, so it is not
asked. A package sealed while only an assertion was red is read by that rule
(``crash_is_red``).

``flaky`` reads the same run made several times: a test that does not end the
same way every time is a proof of nothing, whichever way it ended first.

A retired test is held by one more run, the **proof run**: the base commit's
test files over the green commit. :func:`proof_entries` reads how each retired
test ended there — it must fail, unchanged, on the new implementation — and
:func:`old_tests_section` is what the pull request says of them. A test that
failed on the base commit already fails there whatever the Task changed, so
the run proves nothing of it: removed, it is refused; changed, its new form
holds it, red before the implementation and green after it.

Everything here is pure: no Sandbox, no queue, no model. ``carry`` decides what
a problem costs; ``verify`` rebuilds the matrix from the stored reports.
"""

# debug: exempt — pure computation

from __future__ import annotations

import ast
import collections
import hashlib
import re

#: What an assertion failure says, as pytest and unittest spell it: a bare
#: ``assert``, an ``AssertionError``, or pytest's own ``Failed`` (``pytest.fail``
#: and a ``pytest.raises`` block that nothing raised in).
ASSERTION = r"^(assert\b|AssertionError\b|Failed: )"

#: What a row is: a test the Task added, the base commit's test as it was, or
#: an existing test the Task retired — changed (it has a new form, which must be
#: red) or removed. ``changed`` is what a package sealed while the matrix was
#: read per function calls a test whose definition the Task changed.
NEW, CHANGED, EXISTING, RETIRED = "new", "changed", "existing", "retired"

#: How a test ended a run that failed it, beside ``passed``, ``skipped`` and
#: ``missing``: at an assertion, or by a crash — any other failure or error.
#: A package sealed while only an assertion was red names a crash ``error``.
ASSERTED, CRASHED, ERROR_BEFORE = "assertion", "crashed", "error"

#: The heading under which a Specification named the existing tests its Task
#: might remove — one per line, as the runner names it (``tests/test_x.py::test_y``,
#: ``tests.test_x::test_y[case]``), a test function with all its cases, or a
#: whole file. Nothing reads the section for a Task judged now; it is read for
#: a package sealed while it counted (:func:`removable`), and a Task filed with
#: it is warned that it has no effect (:func:`names_removals`).
REMOVALS = "Tests it may remove"

#: What a change that comes from no name is called: a bare statement at the
#: top of a test file, which every test of the file runs after.
TOP_LEVEL = "a statement at the top of the file"

#: How a test ended the base commit's run when it was red there: it failed, at
#: an assertion or by a crash (JUnit's ``failure`` and ``error``).
RED_ON_BASE = ("failure", "error")

#: The way past a test that failed on the base commit and that no
#: implementation can make pass — a test that pins a file the owner changed by
#: its hash is one. It is no Worker's: it is a Task whose Acceptance Command
#: does not run the test's file. Every sentence about such a test says what it
#: has to do and this, the way out before any name it lists, so that a reader
#: who sees only the beginning of a refusal — a re-plan quotes the reason of
#: each failed attempt bounded — sees it.
WAY_OUT = "its file is left out of the Acceptance Command"
MUST_PASS = "it must pass after the implementation, or " + WAY_OUT
_NEVER_REMOVED = "a test that failed on the base commit is never removed: " + MUST_PASS


def red_kind(detail, *, pattern: str = ASSERTION) -> str:
    """How one test ended a run: ``assertion``, ``crashed``, ``passed``,
    ``skipped`` or ``missing`` — for any run's ``junit.details`` entry, not only
    a red run's. A failure is ``assertion`` when its message or type matches
    ``pattern``; every other failure, and every JUnit ``<error>``, is
    ``crashed``."""
    if detail is None:
        return "missing"
    outcome = detail["outcome"]
    if outcome in ("passed", "skipped"):
        return outcome
    if outcome == "failure" and (
            re.search(pattern, detail.get("message") or "")
            or re.search(pattern, detail.get("type") or "")):
        return ASSERTED
    return CRASHED


def build(base, red, green, *, stubbed=None, pattern: str = ASSERTION,
          changed=(), altered=(), removable=(), renamed=None,
          crash_is_red: bool = True, per_case: bool = True, cases=None,
          why=None, retires: bool = False, task_type=None,
          repairs: bool = True) -> list:
    """One row per test, sorted by name.

    ``base``, ``red``, ``green`` and ``stubbed`` are ``junit.details`` of the
    four runs, or ``None`` for a run that was not made (``{}`` for one that
    wrote no tests). A test the base run had is *retired* when the Task changed
    it — its definition is one ``changed`` names (:func:`test_changes` between
    the base commit and the test commit), and it is not a case ``cases`` shows
    untouched — or when neither red run holds it any more; else it is
    *existing*. ``cases`` is believed only where the ids it computed are the
    ones the runs show: where a run names a function's cases otherwise, every
    case of a changed function is changed.

    The rest is read beside the rows and never stored in them: ``retires``
    says the Task is of type ``change`` and may retire a test, and
    ``task_type`` is the Task's type, for the words a Task that may not is
    refused in; ``why`` is what
    caused each change (:func:`test_changes`), for the sentence a refusal is
    written in; ``altered`` names the tests whose definition moved after the
    red run (between the test commit and the green one); and ``renamed`` maps
    a new test's definition to the existing one it is a copy of.

    ``crash_is_red``, ``per_case`` and ``repairs`` are the rules.
    ``crash_is_red=False`` builds the rows a package sealed before a crash was
    red holds — ``error`` where a crash is. ``per_case=False`` builds the rows
    a package sealed while the matrix was read per function holds — ``changed``
    for every case of a changed definition, ``existing`` for a test that is
    gone — and reads them with ``removable``, the Specification's list of
    tests it might remove (:func:`removable`), which nothing else reads.
    ``repairs=False`` reads the rows as a package sealed before a test that
    failed on the base commit could be repaired was judged: every existing test
    green before the Task, and a test retired by a Task of type ``change``
    held by the proof run alone. It builds the same rows, and only what they
    are read by differs; a package read per function is read by that rule too.
    Each reads the rows by the rule it names, so ``verify`` confirms what was
    judged then.
    """
    base, red = base or {}, red or {}
    changed = set(changed)

    def ended(detail):
        found = red_kind(detail, pattern=pattern)
        return ERROR_BEFORE if found == CRASHED and not crash_is_red else found

    names = set(base) | set(red) | set(green or {}) | set(stubbed or {})
    # A file the base run collected and the red run could not is not collected
    # elsewhere: the Task's own runs are what read its tests.
    ran = set(red) | set(green or {}) | set(stubbed or {})
    names -= _collected_elsewhere(ran | {name for name in names if name.startswith("::")})
    rows = Rows()
    rows.crash_is_red = crash_is_red
    rows.per_case = per_case
    rows.retires = bool(retires) and per_case
    rows.repairs = bool(repairs) and per_case
    rows.task_type = task_type
    rows.altered = set(altered)
    rows.removable = [] if per_case else list(removable)
    rows.renamed = dict(renamed or {})
    rows.why = dict(why or {}) if per_case else {}
    kept, misnamed = (_kept_cases(cases, base, red, stubbed) if per_case
                      else (set(), {}))
    # What a refusal says of a parametrized test: that its cases cannot be
    # told apart, and why — from its text, or because the runs name them
    # otherwise — and which entries run under another id than before.
    rows.unread = {**{target: found["unread"] for target, found in rows.why.items()
                      if found.get("unread")}, **misnamed}
    rows.by_case = set(cases or {}) - set(misnamed) if per_case else set()
    rows.shifted = {f"{target}[{now}]": f"{target}[{was}]"
                  for target, found in rows.why.items() if target not in misnamed
                  for now, was in (found.get("moved") or {}).items()}
    # The files no red run could collect, read from the red runs alone: what
    # a row is must not depend on whether the green run has been made yet.
    before = set(red) | set(stubbed or {})
    unread = {name[2:] for name in before - _collected_elsewhere(before)
              if name.startswith("::")}
    for name in sorted(names):
        kind = NEW
        if name in base:
            touched = definition(name) in changed and name not in kept
            if not per_case:
                kind = CHANGED if touched else EXISTING
            elif touched or (name not in red and name not in (stubbed or {})
                             and not _under(name, unread)):
                # Changed, or in neither red run — where its file was read:
                # the tests of a file no run could collect are not gone, the
                # file's own row says what is wrong.
                kind = RETIRED
            else:
                kind = EXISTING
        rows.append({
            "test": name,
            "kind": kind,
            "base": base[name]["outcome"] if name in base else None,
            "red": ended(red.get(name)),
            "stubbed": (None if stubbed is None or name not in stubbed
                        else ended(stubbed[name])),
            "green": (None if green is None
                      else green[name]["outcome"] if name in green else "missing")})
        rows.said[name] = _said(red.get(name))
        rows.stub_said[name] = _said((stubbed or {}).get(name))
    return rows


def _under(name: str, modules) -> bool:
    """Whether a test is of one of ``modules``, each a file's dotted name."""
    module = name.split("::", 1)[0]
    return any(module == found or module.startswith(found + ".") for found in modules)


#: Why a test whose text gives its cases' ids is still not read case by case.
MISNAMED = "the runs name its cases otherwise than its text does"


def _kept_cases(cases, base, red, stubbed) -> tuple:
    """The cases of changed parametrized tests that are as they were, by
    name — and the definitions whose computed ids the runs do not show.

    ``cases`` is :func:`test_changes`' reading of the two texts: per
    definition, the ids of its cases before and after and the ones whose entry
    did not change. The ids are computed, not run, so they are believed only
    where they are the ones the base run and a red run show for the
    definition; anything else — a hook that names cases, a parameter whose id
    cannot be read from its text — leaves every case of it changed, and the
    second answer says so: ``{definition: {reason, was}}``, ``was`` true where
    the base run already named the cases otherwise.
    """
    kept, misnamed = set(), {}
    for target, found in (cases or {}).items():
        def named(key, target=target, found=found):
            return {f"{target}[{case}]" for case in found.get(key) or ()}

        def held(run, target=target):
            return {name for name in run or () if definition(name) == target}
        after = held(red) or held(stubbed)
        if held(base) == named("before") and after == named("after"):
            kept |= named("kept")
        else:
            misnamed[target] = {"reason": MISNAMED,
                                "was": held(base) != named("before")}
    return kept, misnamed


def _said(detail) -> str:
    """What a run's failure of one test is quoted by: the exception its report
    text ends in, else the failure's own message. A collection error's message
    is only "collection failure"; the reason is in the text."""
    detail = detail or {}
    return detail.get("raised") or detail.get("message") or ""


def _collected_elsewhere(names) -> set:
    """The pseudo-tests of files another run collected.

    A test file pytest cannot collect — its top-level import names a module
    the implementation has not written yet — is reported as one pseudo-test,
    ``::<module>``. When another run (the stubbed run, the green run) holds
    real tests of that module, the pseudo-test stands for nothing but the
    missing module: its tests are read row by row there. A module no run
    collected keeps its row, and its error.
    """
    collected = {name.split("::", 1)[0] for name in names if not name.startswith("::")}
    return {name for name in names if name.startswith("::")
            and any(module == name[2:] or module.startswith(name[2:] + ".")
                    for module in collected)}


def collected(red, stubbed) -> dict:
    """Every test the red attempt's two runs held: the plain run's, and the
    stubbed run's where there was one — without the pseudo-test of a file only
    the stubbed run could collect. What the criteria trace reads."""
    if stubbed is None:
        return red
    merged = {**(red or {}), **stubbed}
    for name in _collected_elsewhere(set(merged)):
        merged.pop(name)
    return merged


# --- the cross-check -----------------------------------------------------------------
#
# After the implementation is green, a cross-check Worker may append tests to
# the Task's test files: inputs the specification allows that the implementation
# handles against it. Such a test is red against real code, not against a stub
# — at an assertion or by a crash, as at the test gate — and the implementation
# is then made green once more. Two things follow for the matrix: the tests the
# cross-check added have their red run on the cross-check commit, and that run
# must leave every earlier test as green as the implementation had made it.


def cross_added(red, stubbed, cross, base=None) -> dict:
    """The tests the cross-check run holds that no earlier run of the Task did.

    ``red`` and ``stubbed`` are the test Stage's two runs, ``base`` the base
    commit's; what none of them held, the cross-check added.
    """
    earlier = set(collected(red or {}, stubbed)) | set(base or {})
    return {name: detail for name, detail in (cross or {}).items()
            if name not in earlier and not name.startswith("::")}


def with_cross(red, stubbed, cross, base=None) -> dict:
    """The red run the green matrix is read against, once a cross-check ran:
    the test Stage's own, and for each test the cross-check added, how it ended
    on the cross-check commit."""
    return {**(red or {}), **cross_added(red, stubbed, cross, base)}


def cross_problems(before, cross, added, *, pattern: str = ASSERTION) -> list:
    """Why a cross-check run does not show what it should; ``[]`` when it does.

    ``before`` is the green run of the implementation the cross-check was made
    against, ``cross`` the run on the cross-check commit, ``added``
    :func:`cross_added`'s answer. Three rules: it added a test; every test it
    added fails on the implementation as it is, at an assertion or by a crash
    — a crash on an input the Specification allows is what a cross-check is
    for, and one that passes or is skipped shows nothing; and every test that
    was green before is still there and still green — appending may not
    disturb what was proven.
    """
    problems = []
    if not added:
        problems.append("the cross-check changed a test file and added no test")
    for name in sorted(added):
        kind = red_kind(added[name], pattern=pattern)
        if kind == "passed":
            problems.append(f"{name} passes on the implementation as it is: it"
                            f" shows nothing the implementation gets wrong")
        elif kind == "skipped":
            problems.append(f"{name} was skipped, so it shows nothing")
    for name, detail in sorted((before or {}).items()):
        if detail["outcome"] != "passed" or name.startswith("::"):
            continue
        now = (cross or {}).get(name)
        if now is None:
            problems.append(f"{name} was green before the cross-check and is gone")
        elif now["outcome"] != "passed":
            problems.append(f"{name} was green before the cross-check and ends in"
                            f" {now['outcome']} now")
    return problems


# --- tests appended against surviving mutants ----------------------------------------
#
# After the mutation measurement, a Worker may append tests to the Task's test
# files that notice the mutants the suite let live. Such a test was never red
# before the implementation existed, like a cross-check's; unlike a
# cross-check's it passes on the implementation as it is. What it is red
# against is a mutant: the Acceptance Command run against a surviving mutant,
# with the test in the suite, is its red run, read by the rule every red run
# is read by — collected, and ended in a failure or an error, at an assertion
# or by a crash. Its green run is the run on the implementation with the
# appended tests, which must leave every earlier test as green as it was.


def appended(before, now) -> dict:
    """The tests a run holds that the green run before it did not.

    ``before`` is the green run of the implementation as it stood, ``now`` the
    run on the same implementation with the appended tests. The pseudo-test of
    a file that could not be collected is no test."""
    return {name: detail for name, detail in (now or {}).items()
            if name not in (before or {}) and not name.startswith("::")}


def appended_problems(before, now, added) -> list:
    """Why the run with the appended tests does not show what it should;
    ``[]`` when it does.

    Three rules: a test was added; every test that was green before is still
    there and still green; and every added test passes on the implementation
    as it is — one that fails there was not written for this code, and one
    that is skipped notices nothing. A file the run could not collect is named
    besides: its tests are then gone."""
    problems = []
    if not added:
        problems.append("a test file was changed and no test was added")
    for name in sorted(added):
        outcome = added[name]["outcome"]
        if outcome == "skipped":
            problems.append(f"{name} was skipped, so it notices nothing")
        elif outcome != "passed":
            problems.append(f"{name} fails on the implementation as it is: a test"
                            f" against a surviving mutant passes on the code it was"
                            f" written for")
    for name, detail in sorted((before or {}).items()):
        if detail["outcome"] != "passed" or name.startswith("::"):
            continue
        found = (now or {}).get(name)
        if found is None:
            problems.append(f"{name} was green before the tests were appended and"
                            f" is gone")
        elif found["outcome"] != "passed":
            problems.append(f"{name} was green before the tests were appended and"
                            f" ends in {found['outcome']} now")
    problems += [f"{name[2:]} cannot be collected with the appended tests"
                 for name in sorted(now or {}) if name.startswith("::")]
    return problems


def noticing(run, names, *, pattern: str = ASSERTION, counted=None) -> list:
    """The tests among ``names`` that fail in one run against a mutant, sorted.

    ``run`` is ``junit.details`` of that run, or ``None`` for a run that was
    not made or left no report. A test fails there as a new test is red: the
    run collected it and it ended in a failure or an error, at an assertion or
    by a crash. One that passed, was skipped, or sits in a file the run could
    not collect did not notice the mutant. ``counted``, where given, are the
    tests that passed the control run of the mutant's file (:func:`counted`):
    no other test is said to notice it."""
    return sorted(name for name in names
                  if (counted is None or name in counted)
                  and red_kind((run or {}).get(name), pattern=pattern)
                  in (ASSERTED, CRASHED))


def counted(added, files, controls) -> list:
    """For each run against a mutant, the appended tests that may count as
    noticing it: the ones that passed the control run of its file.

    ``files`` names each mutant's file (``None`` for one that was not run);
    ``controls`` is ``{file: junit.details of its control run, or None}``. The
    control run is the Acceptance Command with the file only rewritten from its
    syntax tree, unmutated, as every mutant of it is written: a test that does
    not pass there fails on how the file is written, not on what it does, and
    a file whose control run was not made or wrote no report counts no test."""
    passed = {name: {test for test in added
                     if ((run or {}).get(test) or {}).get("outcome") == "passed"}
              for name, run in (controls or {}).items()}
    return [passed.get(name, set()) for name in files]


def mutant_red(added, runs, *, pattern: str = ASSERTION, counted=None) -> dict:
    """``{test: how it ended}`` for each appended test, in the first of
    ``runs`` it fails in — its red run. ``runs`` are the runs against the
    surviving mutants, in the survivors' order, each ``junit.details`` or
    ``None``; ``counted``, where given, one set per run (:func:`counted`). A
    test that fails in none of them is not in the answer."""
    found = {}
    for index, run in enumerate(runs):
        allowed = (None if counted is None
                   else counted[index] if index < len(counted) else set())
        for name in noticing(run, added, pattern=pattern, counted=allowed):
            found.setdefault(name, run[name])
    return found


def unnoticed_problems(added, red, *, mutants: int, controls=None) -> list:
    """One sentence per appended test that fails against no surviving mutant:
    it passes with and without each of them, so it notices none — or it does
    not pass the control run of a file (``controls``, as :func:`counted` takes
    them), so what it fails on is how the file is written."""
    problems = []
    for name in sorted(added):
        if name in red:
            continue
        written = sorted(file for file, run in (controls or {}).items()
                         if run is not None
                         and ((run.get(name) or {}).get("outcome") != "passed"))
        if written:
            problems.append(
                f"{name} does not pass with {', '.join(written)} only rewritten from"
                f" its syntax tree, unmutated, as each of its mutants is written: it"
                f" notices how the file is written, not what it does")
        else:
            problems.append(f"{name} passes against each of the {mutants} surviving"
                            f" mutants: it notices none of them")
    return problems


def with_appended(red, mutants_red) -> dict:
    """The red run the matrix is read against once tests were appended against
    surviving mutants: every earlier test's own, and for each appended test how
    it ended against the first mutant it fails on (:func:`mutant_red`)."""
    return {**(red or {}), **(mutants_red or {})}


class Rows(list):
    """The rows, with what each red failure said kept beside them — in the plain
    run and in the stubbed one — for the sentence a refusal is written in, and
    never part of the stored matrix."""

    def __init__(self, rows=()):
        super().__init__(rows)
        self.said: dict = {}
        self.stub_said: dict = {}
        self.crash_is_red: bool = True
        self.per_case: bool = True
        self.retires: bool = False
        self.repairs: bool = False
        self.task_type = None
        self.altered: set = set()
        self.removable: list = []
        self.renamed: dict = {}
        self.why: dict = {}
        self.unread: dict = {}
        self.shifted: dict = {}
        self.by_case: set = set()


def _red_of(row, rows) -> str | None:
    """How a new or changed test was red before the implementation —
    ``assertion`` or ``crashed`` — or ``None`` when it was not.

    It was red when the plain run or the stubbed one collected it and it ended
    there in a failure or an error. A test that passed in either run asserts
    nothing the implementation has to provide, whatever the other said; one
    either run skipped, and a file no run could collect (its pseudo-test,
    ``::module``), never ran. A failure at an assertion in either run is
    ``assertion``, also after a crash in the other. Rows read by the rule
    before (``rows.crash_is_red`` false) are red at an assertion only.
    """
    ends = (row["red"], row["stubbed"])
    if not getattr(rows, "crash_is_red", True):
        return ASSERTED if ASSERTED in ends else None
    if "passed" in ends:
        return None
    if ASSERTED in ends:
        return ASSERTED
    if "skipped" in ends or row["test"].startswith("::"):
        return None
    return CRASHED if CRASHED in ends else None


def red_problems(rows) -> list:
    """Why the red run does not prove what it should; ``[]`` when it does."""
    return [sentence for _tests, sentence in _red_findings(rows)]


#: What a Task that may not retire a test is told, whatever it did to one: that
#: the test stays, and what to file instead. A Task of type `protected` is not
#: sent to the type `change`, which may name no Protected Path.
_STAYS_HERE = "an existing test stays as it is in this Task"
_FILED = "a Task that replaces a rule is filed with `type: \"change\"`"
_PROTECTED_STAYS = "a `protected` Task leaves existing tests as they are"
_PROTECTED_FILED = ("a rule change that also needs a Protected Path is filed as two"
                    " Tasks")


def _stays(rows) -> tuple:
    """The two halves of what a Task that may not retire a test is told, in
    the words of its type."""
    if getattr(rows, "task_type", None) == "protected":
        return _PROTECTED_STAYS, _PROTECTED_FILED
    return _STAYS_HERE, _FILED


def _red_findings(rows) -> list:
    """``(tests, sentence)`` for each thing the red run does not prove: the
    tests the sentence is about, and the sentence."""
    said = getattr(rows, "said", {})
    stub_said = getattr(rows, "stub_said", {})
    # A test the green run holds under another name is not missing from the
    # red run: green_problems says what it is, in one sentence.
    renamed = {name for _, found in _renamed(rows).values() for name in found}
    moved = _moved(rows)
    copies = set(moved.values())
    per_case = getattr(rows, "per_case", True)
    retires = getattr(rows, "retires", False)
    repairs = getattr(rows, "repairs", False)
    removable = getattr(rows, "removable", ())
    stays = "; ".join(_stays(rows))
    apart = renamed | copies | set(moved)
    # The tests one sentence about a parametrized test stands for: the cases
    # of a test that cannot be read case by case, and the entries that run
    # under another id than before — where they are a problem.
    unread, shifted = _behind_lists(rows, apart) if per_case else ({}, {})
    listed = {name for names in [*unread.values(), *shifted.values()] for name in names}
    # The retired tests a sentence about a helper stands for: the ones changed
    # only through it — all of them where no test may be retired, the ones
    # that were not red where one may.
    behind = _behind_helpers(rows, apart | listed) if per_case else {}
    why = getattr(rows, "why", {}) or {}
    new_helpers = {row["test"]: (why.get(definition(row["test"])) or {}).get("added") or ()
                   for row in rows}
    told: set = set()
    found = []

    def by_list(name) -> bool:
        target = definition(name)
        for group, sentence in ((unread, _unread_sentence), (shifted, _shifted_sentence)):
            if name in group.get(target, ()):
                if (sentence, target) not in told:
                    told.add((sentence, target))
                    found.append((group[target], sentence(target, group[target], rows)))
                return True
        return False

    def by_helper(name) -> bool:
        helpers = [helper for helper, names in behind.items() if name in names]
        for helper in helpers:
            if helper not in told:
                told.add(helper)
                found.append((behind[helper], _helper_sentence(
                    helper, behind[helper], retires,
                    added=helper in new_helpers.get(behind[helper][0], ()),
                    stays=_stays(rows))))
        return bool(helpers)

    for row in rows:
        name = row["test"]
        if name in renamed or name in copies:
            continue
        if name in moved:
            # An existing test under a new name is gone, and the new one was
            # never red: one sentence for both.
            found.append(([name], f"{name} is {moved[name]} renamed — an existing"
                                  f" test keeps its name"))
            continue
        if row["kind"] == EXISTING:
            if gone(row):
                # Read per function, by the list: a package sealed then.
                if not per_case and not permitted(name, removable) \
                        and not _uncollected(name, rows):
                    found.append(([name],
                        f"{name} was in the suite before the Task and is not in the"
                        f" red run — it stays unless the Specification names it"
                        f" under \"{REMOVALS}\""))
                continue
            if row["base"] in ("passed", "skipped"):
                continue
            if not repairs:
                # Read by the rule before: every existing test green first.
                found.append(([name], f"{name} was not green before the Task"
                                      f" ({row['base']} on the base commit)"))
            elif not _still_red(row):
                # Red before the Task, and what repairs it is the
                # implementation: one the test Stage made pass is not red
                # before the implementation, and proves nothing about it.
                # Read from the stubbed run, the test Worker kept the test
                # and the stub may be what passed it: the sentence says what
                # the Worker can do, so that the plain run reads it.
                found.append(([name], f"{name} failed on the base commit"
                                      f"{_where_not_red(row)}, before the"
                                      f" implementation exists — a test that was"
                                      f" red before the Task stays as it was and"
                                      f" fails until the implementation makes it"
                                      f" pass"
                                      + ("" if _red_end(row)[0] else
                                         ": keep its file collectable without the"
                                         " implementation, so that the plain red"
                                         " run reads it, and put a new test that"
                                         " imports what does not exist yet into a"
                                         " file of its own")))
            continue
        if row["kind"] == RETIRED:
            if gone(row):
                if repairs and removed_red_test(row):
                    # Removed, though it failed on the base commit: the
                    # proof run would show it failing, which says nothing.
                    # What to do and the way out come before the name.
                    found.append(([name], f"{_NEVER_REMOVED} — {name} is not in the"
                                          f" red run"))
                    continue
                # Removed. A Task of type `change` may; what holds the test
                # then is not the red run.
                if not retires:
                    found.append(([name],
                        f"{name} was in the suite before the Task and is not in the"
                        f" red run — {stays}"))
                continue
            if not retires:
                if not by_list(name) and not by_helper(name):
                    found.append(([name], f"{name} is an existing test and was"
                                          f" changed — {stays}"))
                continue
        if _red_of(row, rows):
            continue
        if by_list(name) or row["kind"] == RETIRED and by_helper(name):
            continue
        # A changed test is held like a new one, and named as one. What is
        # left is what proves nothing, in the order the rule names it.
        what = f"{name} was changed and" if row["kind"] in (CHANGED, RETIRED) else name
        if row["red"] == "passed":
            sentence = f"{what} passed before the implementation exists"
        elif row["stubbed"] == "passed":
            sentence = f"{what} passes on an implementation that does nothing"
        elif row["red"] == "skipped":
            sentence = f"{what} was skipped, so it proves nothing"
        elif row["stubbed"] == "skipped":
            sentence = f"{what} was skipped in the stubbed run, so it proves nothing"
        elif row["stubbed"] in (CRASHED, ERROR_BEFORE):
            # The stubbed run is the one that reached the test: what it said
            # is the reason, and the plain run's "missing" or "could not
            # import" is not. Under the red rule only a file no run could
            # collect is left here.
            sentence = (f"{what} failed in the stubbed run, but not at an"
                        f" assertion" + _quoted(stub_said.get(name)))
        elif row["red"] == "missing":
            sentence = f"{what} is not in the red run"
        else:
            sentence = f"{what} failed, but not at an assertion" + _quoted(said.get(name))
        found.append(([name], sentence))
    return found


def _behind_lists(rows, skipped) -> tuple:
    """``({definition: [tests]}, {definition: [tests]})`` — the cases one
    sentence about a parametrized test stands for, where they are a problem
    (each changed one where the Task may retire no test, the ones that were
    not red where it may): the cases of a test that cannot be read case by
    case (``rows.unread``), and the entries of one that can which run under
    another id than before (``rows.shifted``) — changed tests where the id was
    there before, new ones where it was not."""
    retires = getattr(rows, "retires", False)
    unread_of, shifted_to = getattr(rows, "unread", {}), getattr(rows, "shifted", {})
    unread: dict = {}
    shifted: dict = {}
    for row in rows:
        name = row["test"]
        if name in skipped or gone(row) or row["kind"] not in (NEW, RETIRED):
            continue
        if _red_of(row, rows) and (retires or row["kind"] == NEW):
            continue
        target = definition(name)
        if row["kind"] == RETIRED and target in unread_of:
            unread.setdefault(target, []).append(name)
        elif name in shifted_to:
            shifted.setdefault(target, []).append(name)
    return unread, shifted


def _shown(names) -> str:
    """The first three of some tests by their short names, and how many more."""
    short = [name.split("::", 1)[-1] for name in names]
    return ", ".join(f"`{name}`" for name in short[:3]) + (
        f" and {len(short) - 3} more" if len(short) > 3 else "")


#: What a Task of type `change` is told of a parametrized test whose cases the
#: gate cannot tell apart, on the base commit already. No edit of the test
#: Worker's retires one case of it: changed, every case must be red and the
#: untouched ones are not; left as it was, the case the new rule contradicts
#: stays an existing test and fails after the implementation.
_OWNER_HAS_TO = ("this Task cannot retire one case of this test: the owner has to"
                 " give it a shape the gate reads case by case — one `parametrize`,"
                 " its entries and ids written out — in a commit of his own, before"
                 " a Task can change one case of it")


def _unread_sentence(target, names, rows) -> str:
    """One sentence for the cases of a parametrized test that differs in
    nothing but its list and cannot be read case by case."""
    retires = getattr(rows, "retires", False)
    unread, shown, one = rows.unread[target], _shown(names), len(names) == 1
    if unread["was"]:
        head = f"the gate cannot tell the cases of {target} apart ({unread['reason']})"
        if retires:
            return (f"{head}, so changing one of them changes them all, and"
                    f" {len(names)} of them {'was' if one else 'were'} not red"
                    f" ({shown}) — {_OWNER_HAS_TO}")
        return (f"{head}, so a new or changed entry changes all of them ({shown}) —"
                f" leave the test and its list as they were and put a new case into"
                f" a test of its own; {', and '.join(_stays(rows))}")
    head = (f"{target} can no longer be read case by case as you left it"
            f" ({unread['reason']}), so every case of it counts as changed")
    if retires:
        return (f"{head}, and {len(names)} {'was' if one else 'were'} not red"
                f" ({shown}) — keep its parameter list written out as it was: change"
                f" an entry in its place and add a new one at the end")
    return (f"{head} ({shown}) — keep its parameter list written out as it was and"
            f" add a new entry at the end; {', and '.join(_stays(rows))}")


def _shifted_sentence(target, names, rows) -> str:
    """One sentence for the entries of a parameter list that read as they did
    and run under another id: an entry before them was taken out or put in."""
    def short(name):
        return name.split("::", 1)[-1]
    pairs = ", ".join(f"`{short(name)}` now runs what `{short(rows.shifted[name])}` ran"
                      for name in names[:3]) + (
        f" and {len(names) - 3} more" if len(names) > 3 else "")
    said = (f"the cases of {target} are named by their place in its list, and"
            f" {len(names)} moved ({pairs}) — keep every entry at its place: put a"
            f" new or changed entry in the place of the one it replaces and add"
            f" further ones at the end; an entry that is not the last cannot be"
            f" taken out without another in its place")
    if getattr(rows, "retires", False):
        return said
    return f"{said}; {', and '.join(_stays(rows))}"


def _behind_helpers(rows, skipped) -> dict:
    """``{helper: [tests]}`` for the retired tests that changed only through a
    module-level name they use (``rows.why``) and are a problem for it: each of
    them where the Task may retire no test, the ones that were not red where
    it may. One sentence per helper then stands for all of them."""
    why = getattr(rows, "why", {}) or {}
    retires = getattr(rows, "retires", False)
    by_case = getattr(rows, "by_case", ())
    behind: dict = {}
    for row in rows:
        name = row["test"]
        cause = why.get(definition(name)) or {}
        if row["kind"] != RETIRED or gone(row) or name in skipped \
                or cause.get("own") or not cause.get("through"):
            continue
        if definition(name) in by_case:
            # A case of a test that is read case by case changed in its own
            # entry: the list it stands in is no helper to be left as it was.
            continue
        if retires and _red_of(row, rows):
            continue
        for helper in cause["through"]:
            behind.setdefault(helper, []).append(name)
    return behind


def _helper_sentence(helper, names, retires, *, added: bool = False,
                     stays=(_STAYS_HERE, _FILED)) -> str:
    """One sentence for every test behind one changed helper — or behind one
    the Task added, which the base commit's file did not have."""
    shown = _shown(names)
    what = TOP_LEVEL.capitalize() if helper == TOP_LEVEL else f"`{helper}`"
    one = len(names) == 1
    count = f"{len(names)} existing test{'' if one else 's'}"
    if added:
        out = "take it out, and give a new test that needs it one of its own"
        if retires:
            return (f"{what} was added, and {count} it changes {'was' if one else 'were'}"
                    f" not red ({shown}) — a changed test must fail before the"
                    f" implementation; {out}")
        return (f"{what} was added, and it changes {count} ({shown}) — {out};"
                f" {', and '.join(stays)}")
    if retires:
        return (f"{what} was changed, and {count} that use{'s' if one else ''} it"
                f" {'was' if one else 'were'} not red ({shown}) — a changed test must"
                f" fail before the implementation; leave it as it was and add a new"
                f" helper beside it")
    return (f"{what} was changed, and {count} use{'s' if one else ''} it ({shown}) —"
            f" leave it as it was and add a new helper beside it;"
            f" {', and '.join(stays)}")


def gone(row) -> bool:
    """Whether an existing test is in neither red run."""
    return (row["kind"] != NEW and row["red"] == "missing"
            and row["stubbed"] in (None, "missing"))


#: How a test that failed on the base commit ended a red run it did not fail.
_HOW_IT_ENDED = {"passed": "passed", "skipped": "was skipped"}


def _red_end(row) -> tuple:
    """``(plain, end)``: the red run an existing test is read by before the
    implementation, and how it ended there. It is the plain run wherever that
    run held the test: the test commit as the test Stage left it, nothing
    stubbed. The stubbed run is made for the Task's new tests and stubs every
    name the implementation has yet to write — a name an owner's test may ask
    for — so it is read only for a test the plain run did not hold, in a file
    that run could not collect."""
    if row["red"] not in (None, "missing"):
        return True, row["red"]
    return False, row["stubbed"]


def _still_red(row) -> bool:
    """Whether an existing test that failed on the base commit still failed
    before the implementation, in the red run it is read by (:func:`_red_end`):
    at an assertion or by a crash."""
    return _red_end(row)[1] in (ASSERTED, CRASHED, ERROR_BEFORE)


def _where_not_red(row) -> str:
    """Where and how such a test did not fail before the implementation, as
    the refusal says it."""
    plain, end = _red_end(row)
    how = _HOW_IT_ENDED.get(end, "did not fail")
    if plain:
        return f" and {how} in the red run"
    return f", was not collected by the plain red run and {how} in the stubbed one"


def repaired(rows) -> list:
    """The tests a Task repaired, by name, in the rows' order: existing tests
    that failed on the base commit, kept their text — not changed after the
    red run either — still failed in the red run they are read by and pass in
    the green run. What a package lists under ``tests.repaired`` and the pull
    request names at its top; a package sealed before such a test counted
    lists none. Where the matrix only reports, a test that ends green without
    holding to all of it is not listed: the matrix's sentences report it."""
    altered = getattr(rows, "altered", set())
    return [row["test"] for row in rows
            if row["kind"] == EXISTING and row["base"] in RED_ON_BASE
            and _still_red(row) and row["green"] == "passed"
            and definition(row["test"]) not in altered]


def new_form_held(row, rows) -> bool:
    """Whether a retired test's new form held to the rule of every changed
    test: red before the implementation, green after it, and not changed after
    its red run. Under ``required`` a green Task's every one did; where the
    matrix only reports, its sentences name the ones that did not."""
    return (_red_of(row, rows) is not None and row["green"] == "passed"
            and definition(row["test"]) not in getattr(rows, "altered", set()))


def red_before(rows) -> list:
    """The existing tests that failed on the base commit and fail in the green
    run too, by name: what the implementation did not make pass. The tests of
    a file no run could collect are left out — its own row says what is
    wrong."""
    return [row["test"] for row in rows
            if row["kind"] == EXISTING and row["base"] in RED_ON_BASE
            and not gone(row) and row["green"] in RED_ON_BASE]


def no_test(name: str, base) -> bool:
    """Whether an entry of the base commit's run is no test: the pseudo-test
    of a file that run could not collect — a name with no module in front that
    did not pass or skip there. A runner that names its tests with no module
    names tests that passed, and those are tests."""
    return name.startswith("::") and base in RED_ON_BASE


def removed_red_test(row) -> bool:
    """Whether a row is a test that failed on the base commit and that the
    test Stage removed: what the test gate refuses where a test that failed
    before can be repaired, as the proof run refuses it (:func:`removed_red`).
    The pseudo-test of a file the base run could not collect is no test
    (:func:`no_test`), and is not one of them: the rules that were there read
    it, and a Task of type ``change`` may remove or rename such a file."""
    return (row["kind"] == RETIRED and gone(row) and row["base"] in RED_ON_BASE
            and not no_test(row["test"], row["base"]))


def changed_red(rows) -> list:
    """The tests a Task changed that failed on the base commit, by name:
    retired tests in a new form, which the pull request names at its top."""
    return [row["test"] for row in rows
            if row["kind"] == RETIRED and row["base"] in RED_ON_BASE and not gone(row)]


def listed(names, limit: int) -> str:
    """The first ``limit`` of some tests by name, each a code span, and how
    many more — the way a line at the top of a pull request names them."""
    names = list(names)
    more = len(names) - limit
    return (", ".join(_code(name) for name in names[:limit])
            + (f" and {more} more" if more > 0 else ""))


def file_of_test(name: str) -> str | None:
    """The path of a test's file, read from its name as pytest writes it into
    a JUnit report — ``tests.test_x.TestZ::test_y[a]`` is in ``tests/test_x.py``
    — or ``None`` for a name that is not of that shape (another runner's)."""
    if "::" not in name or name.startswith("::"):
        return None
    parts = _file_of(name).split(".")
    if not all(part.isidentifier() for part in parts):
        return None
    return "/".join(parts) + ".py"


#: How many tests of one file the way out names by their short names.
WAY_OUT_TESTS = 3


def red_before_sentence(names) -> str:
    """What the green gate adds to its refusal when tests that failed on the
    base commit still fail in its run (:func:`red_before`): how many, what such
    a test has to do, the way past it, and the files with their tests — each
    file once, its tests by their short names, the first :data:`WAY_OUT_TESTS`
    and how many more; a test whose name leads to no Python file is named
    whole. The way out comes before the names, so a reader that sees only the
    beginning of the refusal sees it. ``""`` for no test."""
    names = list(names or ())
    if not names:
        return ""
    files: dict = {}
    for name in names:
        files.setdefault(file_of_test(name), []).append(name)
    parts = []
    for path, tests in files.items():
        if path is None:
            parts += [_code(name) for name in tests]
            continue
        short = [_code(name.split("::", 1)[1]) for name in tests]
        more = len(short) - WAY_OUT_TESTS
        parts.append(f"{_code(path)} ({', '.join(short[:WAY_OUT_TESTS])}"
                     f"{f' and {more} more' if more > 0 else ''})")
    if len(names) == 1:
        head = f"1 test that failed on the base commit still fails: {MUST_PASS}"
    else:
        head = (f"{len(names)} tests that failed on the base commit still fail: each"
                f" must pass after the implementation, or {WAY_OUT}")
    return f"{head} — {', '.join(parts)}"


def _uncollected(name, rows) -> bool:
    """Whether the test's file is one no run could collect: its pseudo-test is
    a row of its own and refused as one, so its tests are not named again."""
    module = name.split("::", 1)[0]
    return any(row["test"].startswith("::")
               and (module == row["test"][2:] or module.startswith(row["test"][2:] + "."))
               for row in rows)


def _moved(rows) -> dict:
    """``{new test: existing test}`` for each new test whose definition is a
    gone existing test's under another name (``rows.renamed``), case by case."""
    renamed = getattr(rows, "renamed", {}) or {}
    if not renamed:
        return {}
    by_name = {row["test"]: row for row in rows}
    moved = {}
    for row in rows:
        if row["kind"] != NEW:
            continue
        old = renamed.get(definition(row["test"]))
        if old is None:
            continue
        twin = old + row["test"][len(definition(row["test"])):]
        if twin in by_name and gone(by_name[twin]):
            moved[row["test"]] = twin
    return moved


def _quoted(message) -> str:
    """The first line of what a run said, bounded, in brackets — or nothing."""
    words = (message or "").splitlines()[0:1]
    return f" ({words[0][:160]})" if words else ""


def _renamed(rows) -> dict:
    """The parametrized tests the red runs and the green run name differently.

    pytest names a case after its parameter — after an object's ``__name__``,
    else the argument's name and an index. A parameter the implementation
    provides may be named one way while it is missing and another once it is
    there, and the matrix then holds a test that is missing in the green run
    beside one that was never red. Where one test's cases lost in the green run
    and found there are as many, they are the same cases under other names:
    ``{test: (lost, found)}``, each a sorted list of row names.
    """
    families: dict = {}
    for row in rows:
        name = row["test"]
        if row["kind"] != NEW or row["green"] is None or not name.endswith("]") \
                or "[" not in name:
            continue
        lost, found = families.setdefault(name.split("[", 1)[0], ([], []))
        if row["green"] == "missing" and _red_of(row, rows):
            lost.append(name)
        elif row["green"] == "passed" and row["red"] == "missing" \
                and row["stubbed"] in (None, "missing"):
            found.append(name)
    return {family: (sorted(lost), sorted(found))
            for family, (lost, found) in families.items()
            if lost and len(lost) == len(found)}


def _case(name) -> str:
    return name.split("[", 1)[1][:-1]


def green_problems(rows) -> list:
    """Why the green run does not prove what it should; ``[]`` when it does."""
    problems = []
    renamed = _renamed(rows)
    red = {row["test"]: row["red"] for row in rows}
    for family, (lost, found) in sorted(renamed.items()):
        where = ("red run" if all(red[name] in (ASSERTED, CRASHED) for name in lost)
                 else "stubbed run")
        problems.append(
            f"{family} holds the same tests under other names:"
            f" {', '.join(map(_case, lost))} in the {where},"
            f" {', '.join(map(_case, found))} in the green run — give each"
            f" parameter a fixed id (`pytest.param(…, id=…)` or `ids=`)")
    paired = {name for pair in renamed.values() for names in pair for name in names}
    altered = getattr(rows, "altered", set())
    removable = getattr(rows, "removable", ())
    per_case = getattr(rows, "per_case", True)
    retires = getattr(rows, "retires", False)
    repairs = getattr(rows, "repairs", False)
    for row in rows:
        name, green = row["test"], row["green"]
        if name in paired:
            continue
        if gone(row) and green == "missing" and (
                row["kind"] == RETIRED and retires if per_case
                else permitted(name, removable)):
            # Removed, by a Task that may retire a test — or, read by the
            # rule before, removed and named by the Specification's list.
            continue
        allowed = ("passed", "skipped") if row["base"] == "skipped" else ("passed",)
        if green not in allowed and repairs and row["kind"] == EXISTING \
                and row["base"] in RED_ON_BASE:
            # Red before the Task and not repaired: the way past a test no
            # implementation can make pass is named with it.
            path = file_of_test(name)
            problems.append(f"{name} failed on the base commit and is {green} in the"
                            f" green run: {MUST_PASS}"
                            + (f" ({_code(path)})" if path else ""))
        elif green not in allowed:
            problems.append(f"{name} is {green} in the green run")
        elif row["kind"] != EXISTING and not _red_of(row, rows):
            problems.append(f"{name} is green but was never red")
        if definition(name) in altered:
            problems.append(f"{name} was changed after its red run — a test"
                            f" changes in the test Stage, where it must fail first")
    return problems


def failing_alike(rows, green) -> list:
    """The new and changed tests that end ``green`` as they ended a red run.

    ``green`` is ``junit.details`` of a run of the implementation. A test of
    the Task that fails or errs there with the very text it failed with in the
    plain red run or the stubbed one fails the same way with and without the
    implementation: the test itself may be wrong. Since a crash is red, a
    broken test passes the test gate and is found here. It is a hint for the
    Failure Report and decides nothing.
    """
    said = getattr(rows, "said", {})
    stub_said = getattr(rows, "stub_said", {})
    found = []
    for row in rows:
        name = row["test"]
        detail = (green or {}).get(name)
        if row["kind"] == EXISTING or not detail \
                or detail["outcome"] not in ("failure", "error"):
            continue
        now = _said(detail)
        if now and now in (said.get(name), stub_said.get(name)):
            found.append(name)
    return found


def summary(rows) -> dict:
    """The matrix in numbers; ``problems`` counts tests, not sentences.

    Both kinds of red are counted: ``red_by_assertion`` (``red_by_stub`` of
    them at an assertion only in the stubbed run) and ``red_by_crash``."""
    proving = [row for row in rows if _proving(row)]
    new = [row for row in proving if row["kind"] == NEW]
    reds = [_red_of(row, rows) for row in proving]
    return {"new": len(new), "changed": len(proving) - len(new),
            "existing": len(rows) - len(proving),
            "removed": sum(1 for row in rows if gone(row)),
            "red_by_assertion": reds.count(ASSERTED),
            "red_by_stub": sum(1 for row, red in zip(proving, reds) if red == ASSERTED
                               and row["red"] != ASSERTED),
            "red_by_crash": reds.count(CRASHED),
            "green": sum(1 for row in rows if row["green"] == "passed"),
            # Tests with a problem, not sentences: one test may have two, and
            # one sentence about a helper stands for every test behind it.
            "problems": len({test for tests, _ in _red_findings(rows) for test in tests}
                            | {problem.split(" ", 1)[0]
                               for problem in green_problems(rows)})}


def _proving(row) -> bool:
    """Whether a row must be red and then green: a new test, and a changed one
    — a retired test in its new form. A retired test that is gone proves
    nothing and has nothing to prove here."""
    return row["kind"] in (NEW, CHANGED) or (row["kind"] == RETIRED and not gone(row))


def table(rows, *, limit: int = 40) -> str:
    """The matrix as a Markdown table, new tests first, cut to ``limit`` rows."""
    order = {NEW: 0, CHANGED: 1, RETIRED: 1, EXISTING: 2}
    ordered = sorted(rows, key=lambda row: (order[row["kind"]], row["test"]))
    lines = ["| Test | | Base | Red | Green |", "|---|---|---|---|---|"]
    for row in ordered[:limit]:
        red = row["red"] if row["stubbed"] in (None, row["red"]) else (
            f"{row['red']} → {row['stubbed']} (stubbed)")
        lines.append(f"| `{row['test']}` | {row['kind']} | {row['base'] or '—'} |"
                     f" {red} | {row['green'] or '—'} |")
    if len(ordered) > limit:
        lines.append(f"| … {len(ordered) - limit} more | | | | |")
    return "\n".join(lines)


def flaky(runs) -> list:
    """The tests that did not end the same way in every run, a sentence each.

    ``runs`` are ``junit.cases`` of the same command on the same commit. A test
    one run does not have is ``missing`` there — a suite that changes its own
    size between runs is as unstable as a test that changes its end.
    """
    names = sorted(set().union(*runs)) if runs else []
    problems = []
    for name in names:
        ends = [run.get(name, "missing") for run in runs]
        if len(set(ends)) > 1:
            problems.append(f"{name} ended {', '.join(ends)} in {len(runs)} runs")
    return problems


# --- the whole suite, before and after ------------------------------------------
#
# A Task that writes no tests of its own — a refactor, a change to a Protected
# Path — is proven by the tests that were there: every one of them green on the
# base commit, and every one of them still there and green afterwards.


def suite_before_problems(base) -> list:
    """Why the base run cannot stand for "the behaviour before"; ``[]`` when it can."""
    base = base or {}
    if not base:
        return ["the suite has no tests on the base commit — nothing says the"
                " behaviour stays"]
    return [f"{name} was not green before the Task ({detail['outcome']} on the"
            f" base commit)"
            for name, detail in sorted(base.items())
            if detail["outcome"] not in ("passed", "skipped")]


def suite_problems(base, after) -> list:
    """Why the suite is not what it was; ``[]`` when every test of the base run
    is still there and ends as well as it did."""
    problems = suite_before_problems(base)
    after = after or {}
    for name, detail in sorted((base or {}).items()):
        if detail["outcome"] not in ("passed", "skipped"):
            continue
        now = (after.get(name) or {}).get("outcome")
        if now is None:
            problems.append(f"{name} was in the suite before the Task and is gone")
        elif now == "skipped" and detail["outcome"] == "passed":
            problems.append(f"{name} passed before the Task and is skipped now")
        elif now not in ("passed", "skipped"):
            problems.append(f"{name} passed before the Task and ends in {now} now")
    return problems


def suite_summary(details) -> dict:
    """One run of the suite in four numbers."""
    ends = [detail["outcome"] for detail in (details or {}).values()]
    return {"tests": len(ends), "passed": ends.count("passed"),
            "failed": ends.count("failure") + ends.count("error"),
            "skipped": ends.count("skipped")}


# --- the tests that were there ----------------------------------------------------
#
# A Task may extend a test file that exists, and a Task of type ``change`` may
# change the tests in it that ask for the rule it replaces. Whether a test of
# the base run is the same test is a
# question about its definition, not its name: a test is *changed* when its
# own text, or a module-level name it uses, reads differently than on the base
# commit. Read with ``ast`` from both commits — nothing is imported, nothing
# runs — so ``verify`` and the merge queue read it again from git. Python only:
# in another language a test that kept its name is the test it was.


def definition(name: str) -> str:
    """The definition a row stands for: its name without a parameter case or a
    duplicate's number — ``tests.test_x::test_y[a]`` is ``tests.test_x::test_y``."""
    return name.split("#", 1)[0].split("[", 1)[0]


def test_changes(before: dict, after: dict) -> dict:
    """What a change did to the test definitions of some Python files.

    ``before`` and ``after`` map a path to its text on each commit (``None``
    where the file is not there). The answer names definitions as the JUnit
    report names their tests — ``tests.test_x::test_y``,
    ``tests.test_x.TestZ::test_y``:

    - ``changed``: those on both sides that read differently — the test's own
      text, its class's, a module-level name it uses (followed through the
      names that one uses), a fixture it takes by name from the same file, an
      autouse fixture, ``pytestmark``, a bare statement at the top of the file.
      A new name in an existing ``from … import`` line changes no test that
      does not use it;
    - ``why``: for each of them what caused it — ``own``, whether its own text
      differs, and ``through``, the module-level names whose text differs: the
      helper, constant or fixture itself, not what uses it; a class for the
      rest of its body, and :data:`TOP_LEVEL` for a bare statement. ``added``
      names those of ``through`` the file did not have before. Of a
      parametrized test two more things, where they are so: ``unread`` — it
      differs in nothing but its parameter list and cannot be read case by
      case, with the ``reason`` and whether the base commit's text ``was``
      like that already — and ``moved``, ``{case now: case before}`` for an
      entry that reads as it did and runs under another id;
    - ``cases``: for each of them that is a parametrized test and differs in
      nothing but the entries of its parameter list, the ids of its cases
      ``before`` and ``after`` and the ones ``kept`` — on both sides with the
      same entry. Only a list written out in one ``parametrize`` decorator of
      the function is read so; an id is computed as pytest does, and
      :func:`build` checks it against the runs;
    - ``renamed``: ``{new: old}`` for a definition only ``after`` has that is,
      but for its name, one only ``before`` has.

    A file either side cannot parse is not read: its tests are what their
    names say.
    """
    changed, renamed, why, cases = set(), {}, {}, {}
    for path in sorted(set(before) | set(after)):
        if not path.endswith(".py"):
            continue
        old = _definitions(path, before.get(path))
        new = _definitions(path, after.get(path))
        if old is None or new is None:
            continue
        for key in sorted(set(old) & set(new)):
            if old[key].fingerprint == new[key].fingerprint:
                continue
            changed.add(key)
            why[key] = _why(old[key], new[key])
            found = _cases(old[key], new[key])
            if found:
                cases[key] = found
                moved = _moved_cases(old[key], new[key])
                if moved:
                    why[key]["moved"] = moved
            elif old[key].frame is not None and old[key].frame == new[key].frame \
                    and (old[key].unread or new[key].unread):
                # Nothing but its parameter list differs, and the list cannot
                # be read case by case: on the base commit already, or as the
                # Task left it.
                why[key]["unread"] = {"reason": old[key].unread or new[key].unread,
                                      "was": bool(old[key].unread)}
        gone = {old[key].shape: key for key in set(old) - set(new)}
        twins = collections.Counter(old[key].shape for key in set(old) - set(new))
        for key in sorted(set(new) - set(old)):
            shape = new[key].shape
            if shape in gone and twins[shape] == 1:
                renamed[key] = gone[shape]
    return {"changed": sorted(changed), "renamed": dict(sorted(renamed.items())),
            "why": dict(sorted(why.items())), "cases": dict(sorted(cases.items()))}


def definition_texts(before: dict, after: dict, definitions) -> dict:
    """The text of some test definitions on two commits.

    ``before`` and ``after`` are as for :func:`test_changes`. For each of
    ``definitions`` the files ``before`` hold: its ``path``, the text it had
    there (``old`` — its decorators and its body, as the file has them) and the
    text it has ``after`` (``new``, ``None`` where it is gone). What the proof
    of a retired test starts from; a definition no file of ``before`` holds is
    left out.
    """
    wanted, found = set(definitions), {}
    for path in sorted(set(before) | set(after)):
        if not path.endswith(".py"):
            continue
        old = _definitions(path, before.get(path)) or {}
        new = _definitions(path, after.get(path)) or {}
        for key in sorted(wanted & set(old)):
            found[key] = {"path": path, "old": old[key].text,
                          "new": new[key].text if key in new else None}
    return found


class _Module:
    """One test file's module level: what each name is bound to, and what
    every test of the file depends on without naming it."""

    def __init__(self, tree):
        self.tree = tree
        self.bound: dict = {}
        self.implicit: list = []
        for number, statement in enumerate(tree.body):
            if number == 0 and _is_docstring(statement):
                continue
            names = _binds(statement)
            for name, part in names.items():
                self.bound.setdefault(name, []).append((part, statement))
            if not names or "pytestmark" in names or _autouse(statement):
                self.implicit.append(statement)

    def parts(self, name):
        """What ``name`` is bound to, binding by binding; ``None`` when the
        module binds no such name."""
        return [part for part, _statement in self.bound[name]] \
            if name in self.bound else None

    def uses(self, name) -> set:
        """The names the statements that bind ``name`` read. An import reads
        none: what it brings is another file's."""
        return set().union(*[
            _used([statement]) for part, statement in self.bound.get(name, ())
            if not part.startswith(("from ", "import "))])

    def written_list(self, name: str) -> tuple:
        """``(the list, None)`` where ``name`` is a parameter list the file
        writes out — bound exactly once, at module level, by a plain
        assignment of a list or a tuple display, and read by nothing but
        ``parametrize`` — else ``(None, why not)``.

        Everything that could make the list another one than its text says
        refuses it: a second binding (``+=`` is one), a call or a comprehension
        that builds it, an import, and any other mention of the name in the
        file — a function that reads it could change it, or one of its
        entries, before a test runs.
        """
        bound = self.bound.get(name)
        if not bound:
            return None, f"its list `{name}` is not written in this file"
        if len(bound) > 1:
            return None, f"its list `{name}` is bound more than once"
        statement = bound[0][1]
        plain = (isinstance(statement, ast.Assign) and len(statement.targets) == 1
                 and isinstance(statement.targets[0], ast.Name)
                 or isinstance(statement, ast.AnnAssign)
                 and isinstance(statement.target, ast.Name))
        if not plain or not isinstance(statement.value, (ast.List, ast.Tuple)):
            return None, (f"its list `{name}` is not written in this file"
                          if isinstance(statement, (ast.Import, ast.ImportFrom))
                          else f"its list `{name}` is built, not written out")
        mentions = uses = 0
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Name) and node.id == name:
                mentions += 1
            elif isinstance(node, (ast.Global, ast.Nonlocal)) and name in node.names:
                mentions += 2
            elif name in (getattr(node, "name", None), getattr(node, "rest", None),
                          getattr(node, "asname", None)):
                # Bound where no assignment shows it: an `except … as`, a
                # capture of a `match`, an import under that name, a `def`.
                mentions += 2
            elif _is_parametrize(node) and len(node.args) >= 2 \
                    and isinstance(node.args[1], ast.Name) and node.args[1].id == name:
                uses += 1
        if mentions != uses + 1:
            return None, f"its list `{name}` is used outside a `parametrize`"
        return statement.value, None

    def labelled(self) -> dict:
        """The dependencies every test has, by what a reader calls them: an
        autouse fixture by its name, ``pytestmark``, and :data:`TOP_LEVEL`."""
        found: dict = {}
        for statement in self.implicit:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                label = statement.name
            elif "pytestmark" in _binds(statement):
                label = "pytestmark"
            else:
                label = TOP_LEVEL
            found.setdefault(label, []).append(ast.dump(statement))
        return found


class _Definition:
    """One test definition of one file, as :func:`test_changes` compares it."""

    def __init__(self, test, roots, module, lines, klass=None):
        self.module, self.klass = module, klass
        self.fingerprint, self.shape = _fingerprint(test, roots, module)
        self.own = ast.dump(test)
        self.shell = ast.dump(roots[1]) if len(roots) > 1 else ""
        self.reads = _used(roots + module.implicit)
        first = min([test.lineno] + [node.lineno for node in test.decorator_list])
        self.text = "\n".join(lines[first - 1:test.end_lineno])
        self.frame, self.entries, self.unread = _case_entries(test, roots, module)


def _definitions(path: str, text):
    """``{definition: _Definition}`` of one file's tests; ``{}`` for a file
    that is not there, ``None`` for one that does not parse."""
    if text is None:
        return {}
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    name = path[:-3].replace("/", ".")
    module, lines = _Module(tree), text.splitlines()
    found = {}
    for statement in tree.body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and statement.name.startswith("test"):
            found[f"{name}::{statement.name}"] = _Definition(
                statement, [statement], module, lines)
        elif isinstance(statement, ast.ClassDef) and statement.name.startswith("Test"):
            shell = ast.ClassDef(
                name=statement.name, bases=statement.bases,
                keywords=statement.keywords, decorator_list=statement.decorator_list,
                body=[item for item in statement.body if not _is_test(item)])
            for item in statement.body:
                if _is_test(item):
                    found[f"{name}.{statement.name}::{item.name}"] = _Definition(
                        item, [item, shell], module, lines, klass=statement.name)
    return found


def _why(old, new) -> dict:
    """What made a definition read differently: its own text (``own``), and
    the module-level names whose text differs (``through``).

    The names are followed on both sides together, from what both texts read:
    a name bound differently is a cause and is not followed further — what it
    uses now is its own consequence — and a name bound the same is followed
    into what it uses. So a helper behind a helper is the one named.
    """
    through, added = set(), set()
    if old.shell != new.shell and old.klass:
        through.add(old.klass)
    before, after = old.module.labelled(), new.module.labelled()
    for label in set(before) | set(after):
        if before.get(label) != after.get(label):
            through.add(label)
            if label not in before:
                added.add(label)
    seen, waiting = set(), sorted(old.reads & new.reads)
    while waiting:
        name = waiting.pop()
        if name in seen:
            continue
        seen.add(name)
        was, now = old.module.parts(name), new.module.parts(name)
        if was is None and now is None:
            continue
        if was != now:
            through.add(name)
            if was is None:
                added.add(name)
            continue
        waiting.extend(sorted(old.module.uses(name) - seen))
    return {"own": old.own != new.own, "through": sorted(through),
            "added": sorted(added)}


def _cases(old, new):
    """The cases of a changed parametrized test, or ``None`` when it cannot be
    read case by case: it differs in more than the entries of its list, or a
    side's list is not one whose ids can be computed."""
    if old.entries is None or new.entries is None or old.frame != new.frame:
        return None
    return {"before": list(old.entries), "after": list(new.entries),
            "kept": [case for case, entry in old.entries.items()
                     if new.entries.get(case) == entry]}


def _moved_cases(old, new) -> dict:
    """``{case id now: case id before}`` for each entry of a parameter list
    that reads as it did on the base commit and has another id now — an
    entry named by its place in the list, after one before it was taken out
    or put in."""
    before: dict = {}
    for case, entry in old.entries.items():
        if new.entries.get(case) != entry:
            before.setdefault(entry, case)
    return {case: before[entry] for case, entry in new.entries.items()
            if old.entries.get(case) != entry and entry in before}


def _is_test(node) -> bool:
    return (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test"))


def _is_docstring(statement) -> bool:
    return (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str))


def _binds(statement) -> dict:
    """``{name: what it is bound to}`` for one top-level statement. An import
    binds each of its names to its own source, so a line that imports one more
    name changes no other; anything else binds to the whole statement."""
    if isinstance(statement, (ast.Import, ast.ImportFrom)):
        source = (f"from {'.' * statement.level}{statement.module or ''}"
                  if isinstance(statement, ast.ImportFrom) else "import")
        return {(alias.asname or alias.name.split(".")[0]): f"{source} {alias.name}"
                for alias in statement.names if alias.name != "*"}
    whole = ast.dump(statement)
    names = {}
    for node in ast.walk(statement):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names[node.name] = whole
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names[node.id] = whole
        elif isinstance(node, ast.alias) and node.name != "*":
            names[node.asname or node.name.split(".")[0]] = whole
        if node is not statement and isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) \
                and isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef,
                                           ast.ClassDef)):
            # What a definition holds inside is its own, not the module's.
            names.pop(node.name, None)
    if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return {statement.name: whole}
    return names


def _autouse(statement) -> bool:
    """Whether a top-level function is a fixture pytest uses for every test."""
    if not isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    return any(isinstance(decorator, ast.Call)
               and any(keyword.arg == "autouse" and isinstance(keyword.value, ast.Constant)
                       and keyword.value.value is True for keyword in decorator.keywords)
               for decorator in statement.decorator_list)


def _used(nodes) -> set:
    """The names some nodes read, and the parameters of the functions among
    them — a fixture is asked for by a parameter's name."""
    names = set()
    for node in nodes:
        for inner in ast.walk(node):
            if isinstance(inner, ast.Name) and isinstance(inner.ctx, ast.Load):
                names.add(inner.id)
            elif isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                arguments = inner.args
                names |= {argument.arg for argument in
                          arguments.posonlyargs + arguments.args + arguments.kwonlyargs}
    return names


def _followed(names, module) -> list:
    """What some names are bound to at module level, followed through the names
    those bindings read: ``name=part`` for each binding reached."""
    parts, seen, waiting = [], set(), sorted(names)
    while waiting:
        name = waiting.pop()
        if name in seen or name not in module.bound:
            continue
        seen.add(name)
        for part, statement in module.bound[name]:
            parts.append(f"{name}={part}")
            if not part.startswith(("from ", "import ")):
                waiting.extend(sorted(_used([statement]) - seen))
    return parts


def _digest(parts) -> str:
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _fingerprint(test, roots, module) -> tuple:
    """A test's fingerprint — its roots, what every test of the file depends
    on, and every module-level name they use, followed — and its shape: its own
    text without its name, which is what a renamed copy shares."""
    parts = [ast.dump(root) for root in roots] + [ast.dump(node)
                                                  for node in module.implicit]
    parts += _followed(_used(roots + module.implicit), module)
    shape = ast.dump(test).replace(f"name='{test.name}'", "name=''", 1)
    return _digest(parts), _digest([shape])


# --- a parametrized test, case by case -----------------------------------------
#
# One function with a list of parameters is as many tests as the list has
# entries, and a rule the owner replaces usually changes one of them. A case
# is the test it was when the function around the list reads as it did (its
# *frame*: the function with the list's entries taken out) and its own entry
# does. Which entry a report's `test_x[1000-30-4]` is, is pytest's naming; it
# is computed here from the text for the plain shapes — one `parametrize`
# decorator on the function, its entries written out in the decorator or in a
# list the file binds once and only `parametrize` reads — and left alone for
# every other, where the function stays one definition as before and the
# reason is kept for the sentence a refusal is written in.


def _is_parametrize(node) -> bool:
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "parametrize")


def _case_entries(test, roots, module) -> tuple:
    """``(frame, {case id: entry fingerprint}, None)`` of a parametrized test
    whose cases can be read from its text; ``(frame, None, why not)`` of one
    whose cases cannot; ``(None, None, None)`` of a test with no parameters.

    The frame is the function as it reads without the entries of its
    parameter lists and their ids — also where the cases cannot be read, so a
    change to nothing but the lists can be told from a change to the test.
    """
    lists = [number for number, decorator in enumerate(test.decorator_list)
             if _is_parametrize(decorator)]
    if not lists:
        return None, None, None
    decorators = list(test.decorator_list)
    for number in lists:
        call = decorators[number]
        decorators[number] = ast.Call(
            func=call.func,
            args=[*call.args[:1], ast.Constant(value=None), *call.args[2:]],
            keywords=[keyword for keyword in call.keywords if keyword.arg != "ids"])
    frame = type(test)(**{**{field: getattr(test, field) for field in test._fields},
                          "decorator_list": decorators})
    parts = [ast.dump(root) for root in [frame] + roots[1:]] + [
        ast.dump(node) for node in module.implicit]
    parts += _followed(_used([frame] + roots[1:] + module.implicit), module)
    if len(lists) > 1:
        return _digest(parts), None, "it has more than one `parametrize`"
    found, unread = _read_cases(test.decorator_list[lists[0]], module)
    if found is None:
        return _digest(parts), None, unread
    entries = {case: _digest([ast.dump(node) for node in nodes]
                             + _followed(_used(nodes), module))
               for case, nodes in found}
    return _digest(parts), entries, None


def _read_cases(call, module) -> tuple:
    """``([(case id, [the entry's nodes])], None)`` of one ``parametrize``
    call, in the list's order, or ``(None, why not)`` where the ids cannot be
    computed from the text: the names or the list are not written out, ``ids``
    is not a list of constants, an entry does not fit the names, or two
    entries share an id. The list may stand in the call or behind a name the
    file binds once (:meth:`_Module.written_list`)."""
    if len(call.args) < 2 or any(isinstance(node, ast.Starred) for node in call.args):
        return None, "its entries are built, not written out"
    names, values = _argnames(call.args[0]), call.args[1]
    if not names:
        return None, "its argument names are not written out"
    if isinstance(values, ast.Name):
        values, unread = module.written_list(values.id)
        if values is None:
            return None, unread
    if not isinstance(values, (ast.List, ast.Tuple)):
        return None, "its entries are built, not written out"
    ids = None
    for keyword in call.keywords:
        if keyword.arg == "ids":
            if not isinstance(keyword.value, (ast.List, ast.Tuple)) \
                    or len(keyword.value.elts) != len(values.elts):
                return None, "its ids are not a list of constants, one per entry"
            ids = keyword.value.elts
        elif keyword.arg in (None, "argnames", "argvalues"):
            return None, "its entries are built, not written out"
    found = []
    for index, entry in enumerate(values.elts):
        given = None
        if isinstance(entry, ast.Call) and (
                isinstance(entry.func, ast.Attribute) and entry.func.attr == "param"
                or isinstance(entry.func, ast.Name) and entry.func.id == "param"):
            parts = entry.args
            for keyword in entry.keywords:
                if keyword.arg == "id":
                    given = keyword.value
                elif keyword.arg is None:
                    return None, "an entry of its list is not written out"
        elif len(names) == 1:
            parts = [entry]
        elif isinstance(entry, (ast.Tuple, ast.List)):
            parts = entry.elts
        else:
            return None, "an entry of its list is not written out"
        if len(parts) != len(names) \
                or any(isinstance(node, ast.Starred) for node in parts):
            return None, "an entry of its list is not written out"
        # An id given in the entry wins over its place in `ids=[…]`, but
        # that place is still code the file runs: it must be a constant too,
        # and it is part of the entry whether or not pytest reads it.
        case, nodes = None, [entry]
        for node in (given, ids[index] if ids is not None else None):
            if node is None:
                continue
            if not isinstance(node, ast.Constant):
                return None, "its ids are not a list of constants, one per entry"
            nodes.append(node)
            if case is None and node.value is not None:
                case = _given_id(node.value)
                if case is None:
                    return None, "an id of its cases cannot be computed"
        if case is None:
            pieces = [_value_id(part, name, index, module)
                      for part, name in zip(parts, names)]
            if None in pieces:
                return None, "an id of its cases cannot be computed"
            case = "-".join(pieces)
        found.append((case, nodes))
    if len({case for case, _nodes in found}) != len(found):
        return None, "two of its entries have one id"
    return found, None


def _argnames(node):
    """The argument names of a ``parametrize`` call — ``"a, b"`` or a list of
    strings — or ``None`` when they are not written out."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [name.strip() for name in node.value.split(",") if name.strip()]
    if isinstance(node, (ast.List, ast.Tuple)) and all(
            isinstance(item, ast.Constant) and isinstance(item.value, str)
            for item in node.elts):
        return [item.value for item in node.elts]
    return None


def _escaped(text: str) -> str:
    """A string as pytest writes it into a test id."""
    return text.encode("unicode_escape").decode("ascii")


def _given_id(value):
    """An id given by hand (``ids=[…]``, ``pytest.param(…, id=…)``)."""
    if isinstance(value, str):
        return _escaped(value)
    if isinstance(value, (bool, int, float)):
        return str(value)
    return None


def _value_id(node, name: str, index: int, module=None):
    """The part of a case's id one parameter gives, as pytest computes it: a
    string, a number, a truth value and ``None`` name themselves, and so does
    a function or a class; anything else — a call, a list — is the argument's
    name and the entry's place. A name the file binds once, to such a constant
    or by a plain ``def`` or ``class``, is read as what it is bound to.
    Whether a call or another name gives a string after all cannot be read
    here; :func:`build` finds out from the runs. ``None`` for bytes, which
    this does not compute."""
    if isinstance(node, ast.Name) and module is not None:
        bound = module.bound.get(node.id) or ()
        statement = bound[0][1] if len(bound) == 1 else None
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) \
                and not statement.decorator_list:
            return statement.name
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1 \
                and isinstance(statement.targets[0], ast.Name) \
                and isinstance(statement.value, (ast.Constant, ast.UnaryOp)):
            return _value_id(statement.value, name, index)
        return f"{name}{index}"
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)) \
            and isinstance(node.operand, ast.Constant) \
            and type(node.operand.value) in (int, float, complex):
        value = node.operand.value
        return str(-value if isinstance(node.op, ast.USub) else +value)
    if isinstance(node, ast.Constant):
        value = node.value
        if isinstance(value, str):
            return _escaped(value)
        if value is None or isinstance(value, (bool, int, float, complex)):
            return str(value)
        if isinstance(value, bytes):
            return None
    return f"{name}{index}"


def names_removals(body) -> bool:
    """Whether a Task's body carries the heading ``Tests it may remove``
    (:data:`REMOVALS`), at any level. The section has no effect; whoever files
    such a Task is told so."""
    return any(line.strip().startswith("#")
               and line.strip().lstrip("#").strip().rstrip(":").lower() == REMOVALS.lower()
               for line in (body or "").splitlines())


def removable(body) -> list:
    """The tests a Specification named as ones its Task might remove: each list
    item under its heading ``Tests it may remove`` (:data:`REMOVALS`), the
    first code span of the line or else its first word. The heading's level
    does not matter; the next heading ends the list. Read only for a package
    sealed while the list counted (``per_case`` false)."""
    entries, inside = [], False
    for line in (body or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            inside = stripped.lstrip("#").strip().rstrip(":").lower() == REMOVALS.lower()
            continue
        if not inside or not stripped.startswith(("- ", "* ")):
            continue
        item = stripped[2:].strip()
        span = re.search(r"`([^`]+)`", item)
        entry = span.group(1).strip() if span else (item.split() or [""])[0]
        if entry:
            entries.append(entry)
    return entries


def _dotted(entry: str) -> str:
    """A test as ``tests.test_x.TestZ.test_y[a]`` — a path or a report's name."""
    head, _, rest = entry.partition("::")
    head = head.strip().rstrip("/")
    if head.endswith(".py"):
        head = head[:-3]
    head = head.replace("/", ".")
    return ".".join([head] + [part for part in rest.split("::") if part]) if rest else head


def permitted(name: str, entries) -> bool:
    """Whether one of a Specification's entries names this test: the test, its
    function with every case, its class, or its file — for a package sealed
    while the list counted."""
    test = _dotted(name.split("#", 1)[0])
    for entry in entries or ():
        wanted = _dotted(entry)
        if wanted and (test == wanted or test.startswith(wanted + ".")
                       or test.startswith(wanted + "[")):
            return True
    return False


def old_tests(rows) -> dict:
    """The existing tests a Task removed and the ones it changed, by name —
    what a pull request shows apart from everything else."""
    return {"removed": [row["test"] for row in rows
                        if row["kind"] in (EXISTING, RETIRED) and gone(row)],
            "changed": [row["test"] for row in rows if row["kind"] == CHANGED
                        or (row["kind"] == RETIRED and not gone(row))]}


def retired(rows) -> list:
    """The tests a Task retired, case by case, in the rows' order: each with
    how — ``changed`` (it is still there, in a new form) or ``removed``."""
    return [{"test": row["test"], "how": "removed" if gone(row) else "changed"}
            for row in rows if row["kind"] == RETIRED]


def retired_record(rows, before: dict, after: dict, *, base, commit):
    """The tests a Task retired as the queue and an Evidence Package keep
    them, or ``None`` when it retired none.

    ``before`` and ``after`` are the Python files changed between the base
    commit and the test commit, as for :func:`test_changes`. ``tests`` names
    each retired case with how it was retired (:func:`retired`) and the
    definition it is a case of. ``definitions`` holds, per definition, its
    file, the text it had on the base commit (``old``), the text it has on the
    test commit (``new``, ``None`` where it is gone) and, for one that reads
    differently, what changed it (``why``). A definition none of the files
    holds — its test left the run for another reason than its own file — has
    no entry there. Everything in it is read from the rows and from git, so
    ``verify`` builds it again.
    """
    return retired_again(retired(rows), before, after, base=base, commit=commit)


def retired_again(found, before: dict, after: dict, *, base, commit):
    """:func:`retired_record` for tests that are already known to be retired:
    ``found`` names each with how (``test``, ``how``), and the texts are read
    from ``before`` and ``after``. What the merge queue writes where it reads
    no rows — the matrix is off at the replay — so that the package it seals
    says no less about what was retired than the one it renews."""
    found = [{"test": entry["test"], "how": entry["how"]} for entry in found or ()]
    if not found:
        return None
    tests = [{**entry, "definition": definition(entry["test"])} for entry in found]
    why = test_changes(before, after)["why"]
    texts = definition_texts(before, after, {entry["definition"] for entry in tests})
    return {"base": base, "commit": commit, "tests": tests,
            "definitions": {name: {**text, **({"why": why[name]} if name in why else {})}
                            for name, text in sorted(texts.items())}}


# --- the proof run ---------------------------------------------------------------
#
# A Task of type ``change`` may retire an existing test, and the test gate
# cannot tell a test the new rule contradicts from one the Worker would rather
# not see fail. One more run can: the Acceptance Command on the green commit,
# with the base commit's version of every test file it ran on the base commit
# put over it. A retired test that fails there, unchanged, is contradicted by
# the change; one that still passes was retired without need. What is read
# here is that run's report, and — for a test it could not collect — the report
# of the same run made once more with the missing names stubbed
# (``agentctl/redstub.py``). ``carry`` makes the runs and decides what a
# problem costs; ``verify`` and the merge queue read the reports again.

#: The gate that refuses a Task whose retired test is not proven. Not the row
#: kind ``retired``, and not ``change`` — the gate that refuses a Task without
#: tests of its own that changed no file.
PROOF_GATE = "proof-run"

#: How a retired test ended the proof run, beside ``assertion``, ``crashed``,
#: ``passed`` and ``skipped``: no run collected it. And what stands there for
#: an entry that is no test — the pseudo-test of a file the base commit's run
#: could not collect, which has nothing to prove.
UNCOLLECTED, NO_TEST = "uncollected", "no test"

#: What every sentence about a test that was retired without need ends in.
KEEP_IT = "keep it as it was"
_MUST_RUN = "a retired test must run unchanged on the new implementation and fail there"
_UNDER_STUB = " (with the names its file no longer finds there stubbed)"


def run_files(details, files) -> list:
    """The Python test files a run read, sorted.

    ``details`` is ``junit.details`` of the run and ``files`` the paths its
    commit holds. A report names a test by its module and its classes
    (``tests.test_x.TestZ::test_y``), and a file it could not collect as one
    pseudo-test (``::tests.test_x``): the file is the longest front part of
    that name the commit holds as a Python file. A name that leads to no such
    file — another language's — names none.
    """
    held, found = set(files), set()
    for name in details or ():
        module = name[2:] if name.startswith("::") else name.split("::", 1)[0]
        parts = [part for part in module.split(".") if part]
        for count in range(len(parts), 0, -1):
            path = "/".join(parts[:count]) + ".py"
            if path in held:
                found.add(path)
                break
    return sorted(found)


def proof_files(details, files, changed) -> list:
    """The files of the base commit the proof run puts over the green commit,
    sorted: every test file the Acceptance Command ran on the base commit.

    ``details`` is ``junit.details`` of the base run, ``files`` the paths the
    base commit holds and ``changed`` the paths the test Stage changed or
    removed. They are the files the base run's report names its tests by
    (:func:`run_files`), and the files the test Stage changed that the base
    commit holds: a module the tests import ran with them and is named by no
    report, and a report in another language names no file at all. A file the
    test Stage added is not the base commit's and stays as the Task has it.
    """
    return sorted(set(run_files(details, files)) | (set(files) & set(changed)))


def proof_entries(retired, plain, stubbed=None, *, base=None,
                  pattern: str = ASSERTION) -> list:
    """How each retired test ended the proof run, in the record's order.

    ``retired`` is the record of what the Task retired (:func:`retired_record`),
    ``plain`` and ``stubbed`` are ``junit.details`` of the proof run and of the
    stubbed one (``None`` where none was made), ``base`` of the base commit's
    run. Per test: ``end`` is ``assertion`` or ``crashed`` when a run collected
    it and it failed there — that is the proof, and the kind is kept as the red
    run keeps it — ``passed`` or ``skipped`` when it did not fail, and
    ``uncollected`` when no run held it. A test the plain run collected is read
    from the plain run, whatever the stubbed one says; ``stubbed`` is true for
    a test only the stubbed run collected. ``base`` is how the test ended on
    the base commit, kept beside it for the reader: a test that failed there
    already fails here whatever the Task changed. An entry that is no test —
    the pseudo-test of a file the base run could not collect: a name with no
    module in front that did not pass or skip there — ends ``no test`` and
    has nothing to prove. A runner that names its tests with no module names
    tests that passed, and those are held like any other.
    """
    entries = []
    for entry in (retired or {}).get("tests") or ():
        name = entry["test"]
        before = ((base or {}).get(name) or {}).get("outcome")
        end, by_stub = _proof_end((plain or {}).get(name), pattern), False
        if no_test(name, before):
            end = NO_TEST
        elif end == UNCOLLECTED and stubbed is not None:
            end = _proof_end(stubbed.get(name), pattern)
            by_stub = end != UNCOLLECTED
        entries.append({"test": name, "how": entry["how"], "base": before,
                        "end": end, "stubbed": by_stub})
    return entries


def _proof_end(detail, pattern: str) -> str:
    found = red_kind(detail, pattern=pattern)
    return UNCOLLECTED if found == "missing" else found


def proof_uncollected(entries) -> bool:
    """Whether a retired test is in no run read so far — the one reason the
    proof run is made once more with the stub."""
    return any(entry["end"] == UNCOLLECTED for entry in entries)


def proven(entry) -> bool:
    """Whether a retired test failed, unchanged, on the new implementation —
    or is no test, and has nothing to prove."""
    return entry["end"] in (ASSERTED, CRASHED, NO_TEST)


def removed_red(entry) -> bool:
    """Whether a retired test was removed though it failed on the base commit
    already: its failing in the proof run proves nothing, and nothing else
    holds a test that is gone. The pseudo-test of a file the base run could not
    collect is no test (:func:`no_test`), and is not one of them; the test gate
    reads it the same way (:func:`removed_red_test`)."""
    return (entry["how"] == "removed" and entry["base"] in RED_ON_BASE
            and entry["end"] != NO_TEST)


def proof_refused(entries, *, repairs: bool) -> tuple:
    """``(needless, removed)`` — the entries the proof run refused, by why:
    retired tests that did not fail, unchanged, on the new implementation —
    retired without need, or not collected — and, where the run was read by the
    rule that a test that failed on the base commit is not retired on it alone
    (``repairs``), tests that failed there and were removed
    (:func:`removed_red`). Both empty when the run proves what it should."""
    entries = list(entries or ())
    removed = [entry for entry in entries if repairs and removed_red(entry)]
    needless = [entry for entry in entries
                if not proven(entry) and not (repairs and removed_red(entry))]
    return needless, removed


def proof_problems(entries, plain, stubbed=None, *, retired=None,
                   quote: bool = True, repairs: bool = True) -> list:
    """Why the proof run does not prove what it should; ``[]`` when it does.

    One sentence per retired test that did not fail: one that still passes or
    is skipped was retired without need, and the sentence asks for it back as
    it was; one no run collected is refused with what its file's collection
    said — in the stubbed run where one was made, else in the plain one.

    A test that failed on the base commit fails here whatever the Task
    changed, so it is not retired on this run alone (``repairs``): one that was
    removed is refused, however it ended (:func:`removed_red`); one that was
    changed is held by its new form, red before the implementation and green
    after it, and is read here like any other — one whose old text passes now
    was repaired, and is asked back as it was. ``repairs=False`` reads the run
    as a package sealed before that rule was judged.

    ``retired`` is the record the entries were read for. Where it says that a
    passing test is a case of a parametrized test the gate could not read case
    by case (``why.unread``, :func:`test_changes`), "keep it as it was" is
    nothing a test Worker can do while it changes the case beside it: those
    cases are one sentence per test, which says what the test gate says of the
    same test — who can give it a shape that is read case by case.

    ``quote`` is whether a sentence may quote a run. A collection error is the
    word of a run that executed a Worker's files: with it, the sentence quotes
    the error and says whose words they are — what a Failure Report and a pull
    request carry, for the owner. Without it, the sentence says that the test
    was not collected and that the error stands in the Failure Report — what a
    later execution's Task Briefing carries. Every other sentence is the same
    in both.
    """
    unread = {name: held["why"]["unread"]
              for name, held in ((retired or {}).get("definitions") or {}).items()
              if (held.get("why") or {}).get("unread")}
    behind: dict = {}
    for entry in entries:
        if entry["end"] == "passed" and definition(entry["test"]) in unread \
                and not (repairs and removed_red(entry)):
            behind.setdefault(definition(entry["test"]), []).append(entry)
    problems, told = [], set()
    for entry in entries:
        name, end = entry["test"], entry["end"]
        if repairs and removed_red(entry):
            # It fails here whatever the Task changed, so the run proves
            # nothing of it. The test gate's words: the reader who acts on
            # them is the test Worker of the next execution, whose commit,
            # cut from the default branch, holds the test.
            problems.append(f"{_NEVER_REMOVED} — {name} was removed")
            continue
        if proven(entry):
            continue
        target = definition(name)
        if target in behind and end == "passed":
            if target not in told:
                told.add(target)
                problems.append(_unread_proof_sentence(target, behind[target],
                                                       unread[target]))
            continue
        stub = _UNDER_STUB if entry["stubbed"] else ""
        if end == "passed":
            problems.append(f"{name} still passes unchanged on the new implementation"
                            f"{stub} — {KEEP_IT}")
        elif end == "skipped":
            problems.append(f"{name} is skipped unchanged on the new implementation"
                            f"{stub}, so nothing contradicts it — {KEEP_IT}")
        else:
            again = ", nor with the missing names stubbed" if stubbed is not None else ""
            problems.append(
                f"{name} was not collected in the proof run{again}"
                f"{_why_uncollected(name, plain if stubbed is None else stubbed, quote)}"
                f" — {_MUST_RUN}")
    return problems


def _unread_proof_sentence(target: str, entries, unread: dict) -> str:
    """One sentence for the cases of a parametrized test that still pass in
    the proof run and were retired only because the gate could not tell the
    test's cases apart: every one by its short name, and the way out the test
    gate names for the same test."""
    one = len(entries) == 1
    names = ", ".join(f"`{entry['test'].split('::', 1)[-1]}`" for entry in entries)
    stub = _UNDER_STUB if any(entry["stubbed"] for entry in entries) else ""
    head = (f"{len(entries)} case{'' if one else 's'} of {target} still"
            f" pass{'es' if one else ''} unchanged on the new implementation{stub}"
            f" ({names})")
    if unread.get("was"):
        return (f"{head} — the gate cannot tell the cases of this test apart"
                f" ({unread.get('reason')}): {_OWNER_HAS_TO}")
    return (f"{head} — keep its parameter list written out as it was: change an"
            f" entry in its place and add a new one at the end")


def _file_of(name: str) -> str:
    """The dotted name of a test's file: what its id names before ``::``,
    without the classes the test stands in (a part that begins with a capital
    letter)."""
    parts = name.split("::", 1)[0].split(".")
    while len(parts) > 1 and parts[-1][:1].isupper():
        parts.pop()
    return ".".join(parts)


#: Where a sentence that may quote no run sends its reader for the error.
_IN_THE_REPORT = "; what the run said of its file stands in the Failure Report"


def _why_uncollected(name: str, details, quote: bool = True) -> str:
    """Why a run did not collect a test, as the sentence about it goes on: the
    run reported no test at all; or it reported the test's file as one
    pseudo-test, and then what it said of the file — the first line, bounded,
    marked as the run's own words, or where ``quote`` is false only where
    those words stand; or it collected other tests of the file, and the test
    is not among them; or it never ran the file."""
    details = details or {}
    if not details:
        return " (the run reported no test)"
    for found, detail in sorted(details.items()):
        if found.startswith("::") and _under(name, [found[2:]]):
            words = _said(detail).splitlines()[0:1]
            if not words:
                return " (its file could not be collected)"
            return f" (the run said: {words[0][:160]})" if quote else _IN_THE_REPORT
    if any(not found.startswith("::") and _file_of(found) == _file_of(name)
           for found in details):
        return " (its file was collected and does not hold it)"
    return " (the run did not run its file)"


def proof_phrase(entry) -> str:
    """How one retired test ended the proof run, as a pull request says it."""
    end = entry["end"]
    if end == NO_TEST:
        return "is a file the base commit's run could not collect, and no test"
    if proven(entry):
        return (("failed an assertion" if end == ASSERTED else "crashed")
                + (" (read from the stubbed run)" if entry["stubbed"] else ""))
    if end == UNCOLLECTED:
        return "was not collected"
    return (f"{'still passed' if end == 'passed' else 'was skipped'}"
            f" — the change does not contradict it")


#: How much of the retired tests a pull request shows: so many rows of the list,
#: so many definitions with their texts, so many lines of one text. The
#: Evidence Package holds all of it (``tests.retired``, ``tests.proof_run``).
OLD_TESTS_ROWS, OLD_TESTS_TEXTS, OLD_TEST_LINES = 40, 12, 40

_HOW = {"changed": "changing it", "removed": "removing it"}
_ON_BASE = {"passed": "passed", "skipped": "was skipped", "failure": "failed",
            "error": "failed", None: "—"}


def old_tests_section(retired, proof=None) -> str:
    """The pull request's section for the tests a Task retired; ``""`` when it
    retired none.

    ``retired`` is the record of what the Task retired (:func:`retired_record`)
    and ``proof`` what the proof run found (``tests`` as :func:`proof_entries`
    gives them, ``problems`` as :func:`proof_problems`), or ``None`` where none
    was made. It names the commit the test Stage left the tests in, lists each
    retired test with how it was retired, how it ended on the base commit and
    how it ended in the proof run — a failed assertion or a crash, and whether
    that was read from the stubbed run — and shows, per definition, the text
    it had on the base commit and the text it has now, or that it is removed.
    A test changed only through a helper has the text it had: the helper is
    named instead.

    The proof run says by which rule it was read (``repairs``): where a test
    that failed on the base commit is not retired on it alone, a removed one is
    a reason the Task was refused, and the section says the rule that holds
    such tests — a changed one by its new form, none removed — as a rule, not
    as what each of them did.
    """
    tests = (retired or {}).get("tests") or []
    if not tests:
        return ""
    ended = {entry["test"]: entry for entry in (proof or {}).get("tests") or ()}
    repairs = bool((proof or {}).get("repairs"))
    needless, removed = proof_refused(ended.values(), repairs=repairs)
    count = f"{len(tests)} existing test{'' if len(tests) == 1 else 's'}"
    lines = ["", f"Existing tests retired — {count}, changed or removed by the test"
                 f" Stage. The Scheduler ran each once more as it was on the base"
                 f" commit, against the finished implementation (the proof run): a"
                 f" test the change contradicts fails there."
             if proof else
             f"Existing tests retired — {count}, changed or removed by the test"
             f" Stage. No proof run was made of them.", ""]
    if needless or removed:
        why = [f"{len(needless)} of them did not fail there"] if needless else []
        if removed:
            why.append(f"{len(removed)} that failed on the base commit already"
                       f" {'was' if len(removed) == 1 else 'were'} removed")
        lines += [f"**{' and '.join(why)}**, so the Task was"
                  f" refused. What the gate found, test by test:", "",
                  *[f"- {sentence}" for sentence in (proof or {}).get("problems") or ()],
                  "", "Requeue the Task, and the test Workers of its next execution"
                      " read these sentences before they start.", ""]
    lines += [f"The tests as the test Stage left them: commit {retired.get('commit')}",
              "", "| Test | Retired by | On the base commit | In the proof run |",
              "|---|---|---|---|"]
    for entry in tests[:OLD_TESTS_ROWS]:
        found = ended.get(entry["test"])
        lines.append(f"| {_code(entry['test'], cell=True)} |"
                     f" {_HOW.get(entry['how'], entry['how'])} |"
                     f" {_ON_BASE.get(found['base'], found['base']) if found else '—'} |"
                     f" {proof_phrase(found) if found else '—'} |")
    if len(tests) > OLD_TESTS_ROWS:
        lines.append(f"| … {len(tests) - OLD_TESTS_ROWS} more | | | |")
    red_before = [entry["test"] for entry in ended.values()
                  if entry["base"] in RED_ON_BASE and entry["end"] != NO_TEST]
    if red_before:
        lines += ["", f"{len(red_before)} of them did not pass on the base commit"
                      f" either ({', '.join(_code(name) for name in red_before[:5])}"
                      f"{' and more' if len(red_before) > 5 else ''}): that such a"
                      f" test fails in the proof run says nothing about the change."
                      # The rule that holds them, not how they ended: the draft
                      # of a Task refused for removing one shows it here too,
                      # and where the matrix only reports a new form may not
                      # have held — its findings say so.
                      + (" A changed one is held by its new form, which must fail"
                         " before the implementation and pass after it, and none"
                         " of them may be removed." if repairs else "")]
    definitions = retired.get("definitions") or {}
    shown = [name for name in dict.fromkeys(entry["definition"] for entry in tests)
             if name in definitions]
    for name in shown[:OLD_TESTS_TEXTS]:
        lines += _definition_lines(name, definitions[name])
    left = len(shown) - OLD_TESTS_TEXTS
    unread = len({entry["definition"] for entry in tests} - set(definitions))
    if left > 0:
        lines += ["", f"… and the texts of {left} more, in the Evidence Package"
                      f" (`tests.retired`)."]
    if unread:
        lines += ["", f"No text is shown for {unread} of them: the test Stage changed"
                      f" no Python file that defines {'it' if unread == 1 else 'them'}."]
    return "\n".join(lines) + "\n"


def _definition_lines(name: str, held: dict) -> list:
    """One retired definition as the section shows it: before, and now."""
    lines = ["", f"{_code(name)} in {_code(held.get('path') or '')} — as it was on the"
                 f" base commit:", "",
             *_fenced(held.get("old") or "")]
    through = (held.get("why") or {}).get("through") or []
    if held.get("new") is None:
        lines += ["", "As it is now: removed."]
    elif held["new"] == held.get("old"):
        cause = ", ".join(_code(helper) if helper != TOP_LEVEL else helper
                          for helper in through)
        lines += ["", "As it is now: the same text"
                      + (f"; it reads differently through {cause}, which the test"
                         f" Stage changed." if cause else ".")]
    else:
        lines += ["", "As it is now:", "", *_fenced(held["new"])]
    return lines


def _longest_backticks(text: str) -> int:
    """The longest run of backticks in a text."""
    return max((len(run) for run in re.findall(r"`+", text)), default=0)


def _code(text, *, cell: bool = False) -> str:
    """A text that is not the Scheduler's — a test's id, a file's path — as
    one Markdown code span: on one line, fenced by more backticks than its
    longest run of them, so that it cannot end the span; and in a table's
    cell with each ``|`` escaped, so that it cannot end the cell."""
    text = " ".join(str(text).splitlines())
    fence = "`" * (_longest_backticks(text) + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    if cell:
        text = text.replace("|", "\\|")
    return f"{fence}{pad}{text}{pad}{fence}"


def _fenced(text: str) -> list:
    """A text as a Markdown code block, cut to :data:`OLD_TEST_LINES` lines,
    fenced by more backticks than its longest run of them, so that no line of
    it can close the block."""
    body = text.splitlines()
    more = len(body) - OLD_TEST_LINES
    fence = "`" * max(3, _longest_backticks(text) + 1)
    return [f"{fence}python", *body[:OLD_TEST_LINES],
            *([f"# … {more} more lines"] if more > 0 else []), fence]
