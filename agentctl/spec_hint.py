"""agentctl/spec_hint.py — the hint "possible Specification problem".

A Task whose Specification cannot be met fails like any other: each refused
attempt is a model failure, its position spends the model budget, and the
failed Task keeps that class. Nothing here changes any of it. What this module
adds is a hint beside the class, computed without a model from the gates' own
results, when every failed attempt of the position whose budget ran out shows
the same one of three patterns:

- **a** (:data:`RETIRED`) — a Task of type `feature` whose test attempt changed
  or removed an existing test, which the Red/Green Matrix refuses by name: the
  Task may replace a rule and belong to type `change`;
- **b** (:data:`EXISTING_RED`) — an implementation attempt in which every test
  the Task added or changed is green and the same existing tests are red: the
  criteria may contradict what those tests demand;
- **c** (:data:`UNTESTED`) — the criteria gate naming the same criterion without
  a test: it may not be testable as it is written.

Each pattern can repeat for a Worker's own reasons — a test Worker that edits a
shared helper every time, an implementer that breaks the same test three times —
so the hint is a possibility and never a finding, and every place it appears
says so in the same words (:func:`text`): "Possibly a problem of the
Specification, not of the Worker: … It may also be a mistake the Worker
repeated." A Worker's own words are model text and decide nothing here.

The Scheduler records what one attempt shows at the gate that reads it
(:func:`retired_fact`, :func:`red_existing_fact`, :func:`untested_fact`) and keeps
it with the attempt only when that gate refused the attempt (:func:`shown`). When
the Task ends failed it reads the facts of the position's failed attempts back
and asks :func:`decide`. An attempt ended by a gate this module does not know
shows no pattern, so a Task that ended at such a gate carries no hint.

The hint is stored on the Task (``tasks.specification_hint``) with what it rests
on; :func:`of_task` reads it back for whoever asks — the Planner among them.
"""

# debug: exempt — pure computation and one read-only query; the Scheduler emits
# what it decides with the hint (`scheduler.specification_hint`)
from __future__ import annotations

from . import matrix

#: The hint's name, as the product says it.
NAME = "possible Specification problem"

#: The three patterns, as the stored hint names them.
RETIRED = "changed-existing-tests"
EXISTING_RED = "existing-tests-red"
UNTESTED = "criterion-without-test"

#: The gate that reads each pattern. An attempt shows a pattern only when this
#: gate refused it.
GATES = {RETIRED: "matrix", EXISTING_RED: "green", UNTESTED: "criteria"}

#: How a pattern is said in a list, for a reader who marks a hint right or wrong.
WORDS = {RETIRED: "a `feature` changed or removed existing tests",
         EXISTING_RED: "every test of the Task green, the same existing tests red",
         UNTESTED: "the same criterion without a test"}

#: How many failed attempts a pattern must be repeated in at the least: one
#: attempt repeats nothing.
MIN_ATTEMPTS = 2

#: The words every hint opens and ends with.
OPENING = "Possibly a problem of the Specification, not of the Worker:"
ALTERNATIVE = "It may also be a mistake the Worker repeated."

#: How many tests a hint's sentence names; the rest are counted.
SHOWN = 5

#: How many criteria a hint's sentence names, and how much of each one's text;
#: the rest are counted. The stored facts keep every criterion whole.
SHOWN_CRITERIA = 3
CRITERION_CHARS = 120


# --- what one attempt shows -----------------------------------------------------------


def retired_fact(rows, task_type) -> dict | None:
    """Pattern a, from the red run's matrix rows of one test attempt.

    The existing tests the attempt retired — changed, or gone from the red runs
    — in a Task of type `feature`, which may retire none. A `change` Task may;
    a `protected` Task and a `refactor` are not sent to the type `change`.
    A test that failed on the base commit and is gone is not one of them: it
    is never removed where the matrix is read, and the refusal says so — the
    type `change` would not have allowed it either. Rows read by the rule
    before (``rows.repairs`` false) knew no such test. The pseudo-test of a
    file the base run could not collect is no such test: a `change` Task may
    remove the file, and it is named (:func:`matrix.removed_red_test`).
    """
    if task_type != "feature":
        return None
    never = getattr(rows, "repairs", False)
    tests = sorted(row["test"] for row in rows if row["kind"] == matrix.RETIRED
                   and not (never and matrix.removed_red_test(row)))
    return {"pattern": RETIRED, "tests": tests} if tests else None


def _own(row) -> bool:
    """Whether a row is a test this Task added or changed (in its new form)."""
    return row["kind"] in (matrix.NEW, matrix.CHANGED) or (
        row["kind"] == matrix.RETIRED and not matrix.gone(row))


def red_existing_fact(rows) -> dict | None:
    """Pattern b, from the matrix rows of a refused green run.

    Every test this Task added or changed passed, and existing tests that
    passed on the base commit failed or crashed: those are named.
    """
    own = [row for row in rows if _own(row)]
    if not own or any(row["green"] != "passed" for row in own):
        return None
    tests = sorted(row["test"] for row in rows
                   if row["kind"] == matrix.EXISTING and row["base"] == "passed"
                   and row["green"] in ("failure", "error"))
    return {"pattern": EXISTING_RED, "tests": tests} if tests else None


def untested_fact(traced) -> dict | None:
    """Pattern c, from the criteria gate's trace: the criteria without a test."""
    missing = {key: entry["text"] for key, entry in (traced or {}).get(
        "criteria", {}).items() if not entry["tests"]}
    return {"pattern": UNTESTED, "criteria": missing} if missing else None


def shown(gate: str, fact) -> dict | None:
    """The fact an attempt refused at ``gate`` shows, or None.

    A fact counts only for the gate that reads its pattern: an attempt refused
    anywhere else — a gate this module does not know included — shows none.
    """
    if not fact or GATES.get(fact.get("pattern")) != gate:
        return None
    return fact


# --- what a series of attempts adds up to ------------------------------------------------


def decide(attempts, *, ending, position: str, stage: str, epoch,
           spec_version=None) -> dict | None:
    """The hint a position's failed attempts add up to, or None.

    ``attempts`` are every failed attempt of the position whose budget ran out,
    in order: ``{"id", "outcome", "fact"}``, ``fact`` being what the attempt
    showed (:func:`shown`) or None. ``ending`` is the attempt that ended the
    Task: it must be the last of the series, so a Task ended by any other run —
    one a gate this module does not know made — gets no hint. Every attempt
    must show the same pattern, and patterns b and c the same tests or the same
    criteria; one attempt alone repeats nothing. ``spec_version`` is the
    Specification version the attempts ran under, kept with the hint.
    """
    attempts = list(attempts)
    if len(attempts) < MIN_ATTEMPTS or attempts[-1].get("id") != ending:
        return None
    facts = [attempt.get("fact") for attempt in attempts]
    if any(not fact for fact in facts):
        return None
    patterns = {fact["pattern"] for fact in facts}
    if len(patterns) != 1:
        return None
    pattern = patterns.pop()
    tests: list = []
    found: dict = {}
    if pattern == RETIRED:
        # Pattern a is the refusal itself, in every attempt; the hint names
        # every existing test those attempts changed or removed.
        tests = sorted({test for fact in facts for test in fact["tests"]})
    elif pattern == EXISTING_RED:
        sets = {tuple(sorted(fact["tests"])) for fact in facts}
        if len(sets) != 1:
            return None
        tests = list(sets.pop())
    else:
        sets = {tuple(sorted(fact["criteria"])) for fact in facts}
        if len(sets) != 1:
            return None
        found = dict(sorted(facts[-1]["criteria"].items()))
    hint = {"name": NAME, "pattern": pattern, "tests": tests, "criteria": found,
            "attempts": [attempt["id"] for attempt in attempts],
            "position": position, "stage": stage, "epoch": epoch,
            "spec_version": spec_version}
    hint["text"] = text(hint)
    return hint


# --- the words --------------------------------------------------------------------------


def _shown(tests) -> str:
    named = ", ".join(f"`{test}`" for test in tests[:SHOWN])
    if len(tests) > SHOWN:
        named += f" and {len(tests) - SHOWN} more"
    return named


def _cut(value) -> str:
    value = str(value)
    return value if len(value) <= CRITERION_CHARS else value[:CRITERION_CHARS - 1] + "…"


def text(hint: dict) -> str:
    """The hint in words: what repeated, what it may mean, and the alternative."""
    count = len(hint.get("attempts") or ())
    where = f"each of the {count} failed attempts of Worker {hint.get('position')}"
    pattern = hint.get("pattern")
    tests = list(hint.get("tests") or ())
    if pattern == RETIRED:
        what = (f"in {where}, the test Worker changed or removed existing tests, which"
                f" a Task of type `feature` may not do ({_shown(tests)})")
        meaning = "The Task may replace a rule and belong to type `change`."
    elif pattern == EXISTING_RED:
        what = (f"in {where}, every test this Task added or changed passed and the"
                f" same existing tests failed ({_shown(tests)})")
        meaning = "The criteria may contradict what those tests demand."
    else:
        criteria = hint.get("criteria") or {}
        named = ", ".join(f"{key} ({_cut(value)})" for key, value
                          in list(criteria.items())[:SHOWN_CRITERIA])
        if len(criteria) > SHOWN_CRITERIA:
            named += f" and {len(criteria) - SHOWN_CRITERIA} more"
        one = len(criteria) == 1
        what = (f"in {where}, the criteria gate found no test for the same"
                f" criteri{'on' if one else 'a'}: {named}")
        meaning = ("It may not be testable as it is written." if one
                   else "They may not be testable as they are written.")
    return f"{OPENING} {what}. {meaning} {ALTERNATIVE}"


# --- reading it back ----------------------------------------------------------------------


def current(hint, *, state, claim_epoch) -> dict | None:
    """The hint, when it belongs to the failure that ended the Task: the Task is
    ``failed`` and the hint was computed in the execution it ended in. A hint an
    earlier execution left — on a Task the lease reaper failed since, or one
    requeued — is None here."""
    if not isinstance(hint, dict) or state != "failed":
        return None
    if hint.get("epoch") is None or claim_epoch is None \
            or int(hint["epoch"]) != int(claim_epoch):
        return None
    return hint


def of_task(conn, task_id) -> dict | None:
    """The hint the failure that ended the Task carried — its words and every
    fact it rests on — or None: for no Task, for a Task that is not failed, and
    for a hint an earlier execution left (:func:`current`). Read-only; the
    Planner's role may call it."""
    row = conn.execute(
        "SELECT specification_hint, state, claim_epoch FROM tasks WHERE id = %s",
        (task_id,)).fetchone()
    conn.commit()
    if row is None:
        return None
    return current(row[0], state=row[1], claim_epoch=row[2])
