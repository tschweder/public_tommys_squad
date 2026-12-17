"""agentctl/regression.py — the project's whole suite, before and after a Task.

Every Task runs its own Acceptance Command, and nothing else: a Task that
breaks a test it never named is green. In the bmd comparison of 2026-12-13
Task 110 (malformed XML is refused) broke two tests of Task 109
(``tests/test_waehrung.py``, the ``4p3`` cases) and reached ``reviewing``; the
default branch was red until the Planner ran the whole folder by hand a wave
later (1122 tests, 2 failures).

The whole suite is the project's Acceptance convention with its selector left
empty — the command every Task's own Acceptance Command is cut from, narrowed
to nothing. A project that declares no convention has no suite here. It is run
on the Task's base commit once per execution and on each green implementation
commit, and judged against the base: a test that passed there and does not
pass now is a **regression**. A test that was already red there is not one —
it says nothing about this Task. A test the Task added is its own Acceptance
Command's business.

``gates.regression.mode`` says what a regression costs: ``required`` refuses
the implementation attempt with the names, ``advisory`` (the default) records
them for the pull request, the Evidence Package and ``verify``, and ``off``
does not run the suite.

What is here is pure, except :func:`reported` and :func:`reported_count`, one
read-only query: which regressions a Task's execution reported, and how many.
The panel's list of pull requests to merge reads the count.
"""

# debug: exempt — pure functions and one read-only query; carry, verify and the
# panel, which call them, emit

from __future__ import annotations

from . import stages

#: The project setting, and the gate's name in every verdict and event.
SETTING = "gates.regression.mode"
GATE = "regression"

#: What a project without an Acceptance convention records instead of a run.
NO_CONVENTION = "the project declares no Acceptance convention, so it has no suite"

#: How many regressed tests an attempt's ``evidence`` and a pull request name;
#: the count is always whole.
NAMES_LIMIT = 50


def suite_command(convention) -> str | None:
    """The project's whole suite: its Acceptance convention without a selector.

    ``convention`` is the ``projects.acceptance`` cache (``runner``,
    ``test_dir``, ``command``). ``None`` for a project that declares none, or a
    template without the placeholder the loader requires.
    """
    if not isinstance(convention, dict):
        return None
    command = convention.get("command")
    if not isinstance(command, str) or stages.CONVENTION_PLACEHOLDER not in command:
        return None
    return command.replace(stages.CONVENTION_PLACEHOLDER, "").strip() or None


def regressions(base, after) -> list:
    """The tests that passed on the base commit and do not pass now, by name.

    ``base`` and ``after`` are ``junit.details`` of the two runs. A test that is
    gone counts: a Task that deletes a failing test hides it. A test that was
    not green on the base commit is never one.
    """
    after = after or {}
    return sorted(name for name, detail in (base or {}).items()
                  if detail["outcome"] == "passed"
                  and (after.get(name) or {}).get("outcome") != "passed")


def already_red(base) -> list:
    """The tests that did not pass on the base commit — never a regression."""
    return sorted(name for name, detail in (base or {}).items()
                  if detail["outcome"] in ("failure", "error"))


def problems(names, after) -> list:
    """One sentence per regression, as a refusal and an event say it."""
    after = after or {}
    said = []
    for name in names:
        now = (after.get(name) or {}).get("outcome")
        said.append(f"{name} passed on the base commit and "
                    + ("is gone now" if now is None else f"ends in {now} now"))
    return said


def summary(details) -> dict:
    """One run of the suite in four numbers."""
    ends = [detail["outcome"] for detail in (details or {}).values()]
    return {"tests": len(ends), "passed": ends.count("passed"),
            "failed": ends.count("failure") + ends.count("error"),
            "skipped": ends.count("skipped")}


def attempt_fact(held: dict) -> dict:
    """What an implementation attempt's ``evidence`` column keeps of the check."""
    names = held.get("regressions") or []
    return {"mode": held.get("mode"), "count": len(names), "tests": names[:NAMES_LIMIT]}


def section(held) -> str:
    """The check as the pull request shows it; ``""`` when it was off."""
    if not held:
        return ""
    mode = held.get("mode")
    head = (f"\n\nWhole suite against the base commit — {mode}: the project's"
            f" Acceptance convention without a selector, run on the base commit"
            f" and on the implementation:\n\n")
    if held.get("problem"):
        return head + f"- not run: {held['problem']}\n"
    before, after = held["before"], held["after"]
    names = held.get("regressions") or []
    lines = [f"- `{held['command']}`",
             f"- {before['passed']} of {before['tests']} passed on the base commit,"
             f" {after['passed']} of {after['tests']} on the implementation"]
    red = held.get("already_red") or 0
    if red:
        lines.append(f"- {red} already red on the base commit — not counted")
    if not names:
        lines.append("- no regression: every test that passed before passes now")
        return head + "\n".join(lines) + "\n"
    lines.append(f"- **{len(names)} regressions** — passed on the base commit and"
                 f" not now:")
    lines += [f"  - `{name}`" for name in names[:NAMES_LIMIT]]
    if len(names) > NAMES_LIMIT:
        lines.append(f"  - … {len(names) - NAMES_LIMIT} more")
    return head + "\n".join(lines) + "\n"


_REPORTED = """
    SELECT evidence->'regression' FROM attempts
    WHERE task_id = %s
      AND epoch = coalesce(%s, (SELECT claim_epoch FROM tasks WHERE id = %s))
      AND outcome = 'pass'
      AND jsonb_typeof(evidence->'regression') = 'object'
    ORDER BY id DESC LIMIT 1
"""


def reported(conn, task_id, epoch=None) -> list:
    """The regressions a Task's execution reported, by name; ``[]`` for none.

    Read from the last passed implementation attempt of the execution
    (``epoch``, the Task's current one when omitted) — the attempt whose
    commit the pull request proposes. An execution that never ran the check
    (``off``, a project before this check, a docs Task) reports none.
    """
    held = _reported(conn, task_id, epoch)
    names = list(held.get("tests") or [])
    missing = int(held.get("count") or 0) - len(names)
    return names + ([f"… {missing} more"] if missing > 0 else [])


def reported_count(conn, task_id, epoch=None) -> int:
    """How many regressions a Task's execution reported — the whole count,
    also where :func:`reported` names only the first of them."""
    held = _reported(conn, task_id, epoch)
    return max(int(held.get("count") or 0), len(held.get("tests") or ()))


def _reported(conn, task_id, epoch) -> dict:
    """The check as the execution's last passed implementation attempt kept
    it; ``{}`` for none."""
    row = conn.execute(_REPORTED, (task_id, epoch, task_id)).fetchone()
    conn.commit()
    return row[0] if row is not None and row[0] else {}
