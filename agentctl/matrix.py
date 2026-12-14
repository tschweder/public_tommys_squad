"""agentctl/matrix.py — the red/green matrix of one Task, test by test.

The red and green verdicts count: at least one failure, then none. A count
cannot tell a test that failed at its assertion from a file that could not be
imported, a new test from one that was always there, or a suite that lost a
test from one that never had it. The matrix names every test instead: whether
the Task added it, and how it ended on the base commit, in the red run and in
the green run.

It is built from three JUnit reports the Scheduler read itself
(``junit.details``) and, where the plain red run could not reach an assertion,
from a fourth: the same run with the missing implementation stubbed. The rules
it is read by:

- **a new test must be red at an assertion** — in the plain run or the stubbed
  one. A test that passed before the implementation exists asserts nothing
  about it; one that only failed to import, or was skipped, never ran;
- **a new test must be green** after the implementation;
- **an existing test must be green before and after** — a Task proves its own
  change, and a suite that was already failing proves nothing about it.

Whether a failure is *an assertion* is the test runner's wording, so it is a
pattern: the default knows pytest and unittest, and a project names its own
(``gates.matrix.assertion``). JUnit's ``<error>`` is never one — it is a test
that did not run.

``flaky`` reads the same run made several times: a test that does not end the
same way every time is a proof of nothing, whichever way it ended first.

Everything here is pure: no Sandbox, no queue, no model. ``carry`` decides what
a problem costs; ``verify`` rebuilds the matrix from the stored reports.
"""

# debug: exempt — pure computation

from __future__ import annotations

import re

#: What an assertion failure says, as pytest and unittest spell it: a bare
#: ``assert``, an ``AssertionError``, or pytest's own ``Failed`` (``pytest.fail``
#: and a ``pytest.raises`` block that nothing raised in).
ASSERTION = r"^(assert\b|AssertionError\b|Failed: )"

NEW, EXISTING = "new", "existing"


def red_kind(detail, *, pattern: str = ASSERTION) -> str:
    """How one test ended a red run: ``assertion``, ``error``, ``passed``,
    ``skipped`` or ``missing``."""
    if detail is None:
        return "missing"
    outcome = detail["outcome"]
    if outcome in ("passed", "skipped"):
        return outcome
    if outcome == "failure" and (
            re.search(pattern, detail.get("message") or "")
            or re.search(pattern, detail.get("type") or "")):
        return "assertion"
    return "error"


def build(base, red, green, *, stubbed=None, pattern: str = ASSERTION) -> list:
    """One row per test, sorted by name.

    ``base``, ``red``, ``green`` and ``stubbed`` are ``junit.details`` of the
    four runs, or ``None`` for a run that was not made (``{}`` for one that
    wrote no tests). A test is *existing* when the base run had it.
    """
    base, red = base or {}, red or {}
    names = set(base) | set(red) | set(green or {}) | set(stubbed or {})
    names -= _collected_elsewhere(names)
    rows = Rows()
    for name in sorted(names):
        rows.append({
            "test": name,
            "kind": EXISTING if name in base else NEW,
            "base": base[name]["outcome"] if name in base else None,
            "red": red_kind(red.get(name), pattern=pattern),
            "stubbed": (None if stubbed is None or name not in stubbed
                        else red_kind(stubbed[name], pattern=pattern)),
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
# handles against it. Such a test is red against real code, not against a stub,
# and the implementation is then made green once more. Two things follow for
# the matrix: the tests the cross-check added have their red run on the
# cross-check commit, and that run must leave every earlier test as green as
# the implementation had made it.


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
    added fails at an assertion on the implementation as it is — one that
    passes shows nothing the implementation gets wrong; and every test that
    was green before is still there and still green — appending may not
    disturb what was proven.
    """
    problems = []
    if not added:
        problems.append("the cross-check changed a test file and added no test")
    for name in sorted(added):
        kind = red_kind(added[name], pattern=pattern)
        if kind == "assertion":
            continue
        if kind == "passed":
            problems.append(f"{name} passes on the implementation as it is: it"
                            f" shows nothing the implementation gets wrong")
        elif kind == "skipped":
            problems.append(f"{name} was skipped, so it shows nothing")
        else:
            problems.append(f"{name} failed, but not at an assertion"
                            + _quoted(_said(added[name])))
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


def _proven_red(row) -> bool:
    return row["red"] == "assertion" or row["stubbed"] == "assertion"


def red_problems(rows) -> list:
    """Why the red run does not prove what it should; ``[]`` when it does."""
    said = getattr(rows, "said", {})
    stub_said = getattr(rows, "stub_said", {})
    # A test the green run holds under another name is not missing from the
    # red run: green_problems says what it is, in one sentence.
    renamed = {name for _, found in _renamed(rows).values() for name in found}
    problems = []
    for row in rows:
        name = row["test"]
        if name in renamed:
            continue
        if row["kind"] == EXISTING:
            if row["base"] not in ("passed", "skipped"):
                problems.append(f"{name} was not green before the Task"
                                f" ({row['base']} on the base commit)")
            continue
        if _proven_red(row):
            continue
        if row["red"] == "passed":
            problems.append(f"{name} passed before the implementation exists")
        elif row["stubbed"] == "passed":
            problems.append(f"{name} passes on an implementation that does nothing")
        elif row["red"] == "skipped":
            problems.append(f"{name} was skipped, so it proves nothing")
        elif row["stubbed"] == "skipped":
            problems.append(f"{name} was skipped in the stubbed run, so it proves"
                            f" nothing")
        elif row["stubbed"] == "error":
            # The stubbed run is the one that reached the test: what it said
            # is the reason, and the plain run's "missing" or "could not
            # import" is not.
            problems.append(f"{name} failed in the stubbed run, but not at an"
                            f" assertion" + _quoted(stub_said.get(name)))
        elif row["red"] == "missing":
            problems.append(f"{name} is not in the red run")
        else:
            problems.append(f"{name} failed, but not at an assertion"
                            + _quoted(said.get(name)))
    return problems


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
        if row["green"] == "missing" and _proven_red(row):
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
        where = ("red run" if all(red[name] == "assertion" for name in lost)
                 else "stubbed run")
        problems.append(
            f"{family} holds the same tests under other names:"
            f" {', '.join(map(_case, lost))} in the {where},"
            f" {', '.join(map(_case, found))} in the green run — give each"
            f" parameter a fixed id (`pytest.param(…, id=…)` or `ids=`)")
    paired = {name for pair in renamed.values() for names in pair for name in names}
    for row in rows:
        name, green = row["test"], row["green"]
        if name in paired:
            continue
        allowed = ("passed", "skipped") if row["base"] == "skipped" else ("passed",)
        if green not in allowed:
            problems.append(f"{name} is {green} in the green run")
        elif row["kind"] == NEW and not _proven_red(row):
            problems.append(f"{name} is green but was never red at an assertion")
    return problems


def summary(rows) -> dict:
    """The matrix in six numbers; ``problems`` counts tests, not sentences."""
    new = [row for row in rows if row["kind"] == NEW]
    return {"new": len(new), "existing": len(rows) - len(new),
            "red_by_assertion": sum(1 for row in new if _proven_red(row)),
            "red_by_stub": sum(1 for row in new if row["red"] != "assertion"
                               and row["stubbed"] == "assertion"),
            "green": sum(1 for row in rows if row["green"] == "passed"),
            # Tests with a problem, not sentences: one test may have two.
            "problems": len({problem.split(" ", 1)[0] for problem in
                             red_problems(rows) + green_problems(rows)})}


def table(rows, *, limit: int = 40) -> str:
    """The matrix as a Markdown table, new tests first, cut to ``limit`` rows."""
    ordered = sorted(rows, key=lambda row: (row["kind"] != NEW, row["test"]))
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
