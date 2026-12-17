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
*new* when the base run did not have it, *changed* when the base run had it and
the Task changed its definition (:func:`test_changes`), and *existing* when it
is the base commit's test as it was. The rules it is read by:

- **a new or changed test must be red** — collected by the plain run or the
  stubbed one and ended there in a failure or an error: at an assertion, or by a
  crash. A test that passed before the implementation exists asserts nothing
  about it, nor does one that passes on the stub; one that was skipped never
  ran, and neither did a file no run could collect;
- **a new or changed test must be green** after the implementation, and a test
  is changed in the test Stage only: one changed after its red run was never
  red as it now stands;
- **an existing test must be green before and after** — a Task proves its own
  change, and a suite that was already failing proves nothing about it;
- **an existing test stays** — one the red run no longer holds is refused by
  name, unless the Specification names it under ``## Tests it may remove``
  (:func:`removable`).

Whether a failure is *an assertion* is the test runner's wording, so it is a
pattern: the default knows pytest and unittest, and a project names its own
(``gates.matrix.assertion``). Any other failure, and JUnit's ``<error>``, is a
*crash*. Both are red, and the matrix keeps which: where a crash came from —
the code under test or the test's own line — cannot be decided, so it is not
asked. A package sealed while only an assertion was red is read by that rule
(``crash_is_red``).

``flaky`` reads the same run made several times: a test that does not end the
same way every time is a proof of nothing, whichever way it ended first.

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

NEW, CHANGED, EXISTING = "new", "changed", "existing"

#: How a test ended a run that failed it, beside ``passed``, ``skipped`` and
#: ``missing``: at an assertion, or by a crash — any other failure or error.
#: A package sealed while only an assertion was red names a crash ``error``.
ASSERTED, CRASHED, ERROR_BEFORE = "assertion", "crashed", "error"

#: The heading under which a Specification names the existing tests its Task
#: may remove — one per line, as the runner names it (``tests/test_x.py::test_y``,
#: ``tests.test_x::test_y[case]``), a test function with all its cases, or a
#: whole file. A test the red run no longer holds and this list does not name
#: is refused at the test gate.
REMOVALS = "Tests it may remove"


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
          crash_is_red: bool = True) -> list:
    """One row per test, sorted by name.

    ``base``, ``red``, ``green`` and ``stubbed`` are ``junit.details`` of the
    four runs, or ``None`` for a run that was not made (``{}`` for one that
    wrote no tests). A test is *existing* when the base run had it, and
    *changed* when, besides, its definition is one ``changed`` names
    (:func:`test_changes` between the base commit and the test commit).

    The rest is read beside the rows and never stored in them: ``altered``
    names the tests whose definition moved after the red run (between the
    test commit and the green one), ``removable`` is the Specification's list
    of tests it may remove (:func:`removable`), and ``renamed`` maps a new
    test's definition to the existing one it is a copy of, for the sentence a
    refusal is written in.

    ``crash_is_red`` is the rule: ``False`` builds the rows a package sealed
    before a crash was red holds — ``error`` where a crash is — and reads
    them by that rule, so ``verify`` confirms what was judged then.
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
    rows.altered = set(altered)
    rows.removable = list(removable)
    rows.renamed = dict(renamed or {})
    for name in sorted(names):
        kind = NEW
        if name in base:
            kind = CHANGED if definition(name) in changed else EXISTING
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


class Rows(list):
    """The rows, with what each red failure said kept beside them — in the plain
    run and in the stubbed one — for the sentence a refusal is written in, and
    never part of the stored matrix."""

    def __init__(self, rows=()):
        super().__init__(rows)
        self.said: dict = {}
        self.stub_said: dict = {}
        self.crash_is_red: bool = True
        self.altered: set = set()
        self.removable: list = []
        self.renamed: dict = {}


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
    said = getattr(rows, "said", {})
    stub_said = getattr(rows, "stub_said", {})
    # A test the green run holds under another name is not missing from the
    # red run: green_problems says what it is, in one sentence.
    renamed = {name for _, found in _renamed(rows).values() for name in found}
    moved = _moved(rows)
    copies = set(moved.values())
    removable = getattr(rows, "removable", ())
    problems = []
    for row in rows:
        name = row["test"]
        if name in renamed or name in copies:
            continue
        if name in moved:
            # An existing test under a new name is gone, and the new one was
            # never red: one sentence for both.
            problems.append(f"{name} is {moved[name]} renamed — an existing test"
                            f" keeps its name")
            continue
        if row["kind"] == EXISTING:
            if gone(row):
                if not permitted(name, removable) and not _uncollected(name, rows):
                    problems.append(
                        f"{name} was in the suite before the Task and is not in the"
                        f" red run — it stays unless the Specification names it"
                        f" under \"{REMOVALS}\"")
                continue
            if row["base"] not in ("passed", "skipped"):
                problems.append(f"{name} was not green before the Task"
                                f" ({row['base']} on the base commit)")
            continue
        if _red_of(row, rows):
            continue
        # A changed test is held like a new one, and named as one. What is
        # left is what proves nothing, in the order the rule names it.
        what = f"{name} was changed and" if row["kind"] == CHANGED else name
        if row["red"] == "passed":
            problems.append(f"{what} passed before the implementation exists")
        elif row["stubbed"] == "passed":
            problems.append(f"{what} passes on an implementation that does nothing")
        elif row["red"] == "skipped":
            problems.append(f"{what} was skipped, so it proves nothing")
        elif row["stubbed"] == "skipped":
            problems.append(f"{what} was skipped in the stubbed run, so it proves"
                            f" nothing")
        elif row["stubbed"] in (CRASHED, ERROR_BEFORE):
            # The stubbed run is the one that reached the test: what it said
            # is the reason, and the plain run's "missing" or "could not
            # import" is not. Under the red rule only a file no run could
            # collect is left here.
            problems.append(f"{what} failed in the stubbed run, but not at an"
                            f" assertion" + _quoted(stub_said.get(name)))
        elif row["red"] == "missing":
            problems.append(f"{what} is not in the red run")
        else:
            problems.append(f"{what} failed, but not at an assertion"
                            + _quoted(said.get(name)))
    return problems


def gone(row) -> bool:
    """Whether an existing test is in neither red run."""
    return (row["kind"] != NEW and row["red"] == "missing"
            and row["stubbed"] in (None, "missing"))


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
    for row in rows:
        name, green = row["test"], row["green"]
        if name in paired:
            continue
        if gone(row) and green == "missing" and permitted(name, removable):
            # Removed, and the Specification says it may be.
            continue
        allowed = ("passed", "skipped") if row["base"] == "skipped" else ("passed",)
        if green not in allowed:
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
    proving = [row for row in rows if row["kind"] != EXISTING]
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
            # Tests with a problem, not sentences: one test may have two.
            "problems": len({problem.split(" ", 1)[0] for problem in
                             red_problems(rows) + green_problems(rows)})}


def table(rows, *, limit: int = 40) -> str:
    """The matrix as a Markdown table, new tests first, cut to ``limit`` rows."""
    order = {NEW: 0, CHANGED: 1, EXISTING: 2}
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
# A Task may extend a test file that exists and change the tests in it that ask
# for a rule it replaces. Whether a test of the base run is the same test is a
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
    - ``renamed``: ``{new: old}`` for a definition only ``after`` has that is,
      but for its name, one only ``before`` has.

    A file either side cannot parse is not read: its tests are what their
    names say.
    """
    changed, renamed = set(), {}
    for path in sorted(set(before) | set(after)):
        if not path.endswith(".py"):
            continue
        old = _definitions(path, before.get(path))
        new = _definitions(path, after.get(path))
        if old is None or new is None:
            continue
        changed |= {key for key in set(old) & set(new) if old[key][0] != new[key][0]}
        gone = {old[key][1]: key for key in set(old) - set(new)}
        twins = collections.Counter(old[key][1] for key in set(old) - set(new))
        for key in sorted(set(new) - set(old)):
            shape = new[key][1]
            if shape in gone and twins[shape] == 1:
                renamed[key] = gone[shape]
    return {"changed": sorted(changed), "renamed": dict(sorted(renamed.items()))}


def _definitions(path: str, text):
    """``{definition: (fingerprint, shape)}`` of one file's tests; ``{}`` for a
    file that is not there, ``None`` for one that does not parse."""
    if text is None:
        return {}
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    module = path[:-3].replace("/", ".")
    bound: dict = {}
    implicit: list = []
    for number, statement in enumerate(tree.body):
        if number == 0 and _is_docstring(statement):
            continue
        names = _binds(statement)
        for name, part in names.items():
            bound.setdefault(name, []).append((part, statement))
        if not names or "pytestmark" in names or _autouse(statement):
            implicit.append(statement)
    found = {}
    for statement in tree.body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and statement.name.startswith("test"):
            found[f"{module}::{statement.name}"] = _fingerprint(
                statement, [statement], implicit, bound)
        elif isinstance(statement, ast.ClassDef) and statement.name.startswith("Test"):
            shell = ast.ClassDef(
                name=statement.name, bases=statement.bases,
                keywords=statement.keywords, decorator_list=statement.decorator_list,
                body=[item for item in statement.body if not _is_test(item)])
            for item in statement.body:
                if _is_test(item):
                    found[f"{module}.{statement.name}::{item.name}"] = _fingerprint(
                        item, [item, shell], implicit, bound)
    return found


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


def _fingerprint(test, roots, implicit, bound) -> tuple:
    """A test's fingerprint — its roots, what every test of the file depends
    on, and every module-level name they use, followed — and its shape: its own
    text without its name, which is what a renamed copy shares."""
    parts = [ast.dump(root) for root in roots] + [ast.dump(node) for node in implicit]
    seen, waiting = set(), sorted(_used(roots + implicit))
    while waiting:
        name = waiting.pop()
        if name in seen or name not in bound:
            continue
        seen.add(name)
        for part, statement in bound[name]:
            parts.append(f"{name}={part}")
            if not part.startswith(("from ", "import ")):
                waiting.extend(sorted(_used([statement]) - seen))
    shape = ast.dump(test).replace(f"name='{test.name}'", "name=''", 1)
    return (hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest(),
            hashlib.sha256(shape.encode("utf-8")).hexdigest())


def removable(body) -> list:
    """The tests a Specification may remove: each list item under its heading
    ``Tests it may remove`` (:data:`REMOVALS`), the first code span of the
    line or else its first word. The heading's level does not matter; the next
    heading ends the list."""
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
    function with every case, its class, or its file."""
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
    return {"removed": [row["test"] for row in rows if row["kind"] == EXISTING and gone(row)],
            "changed": [row["test"] for row in rows if row["kind"] == CHANGED]}
