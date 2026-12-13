"""agentctl/criteria.py — acceptance criteria with stable ids, and their tests.

A Task's acceptance criteria are what its pull request has to prove, and a
criterion nobody can point at cannot be traced: "the second bullet" is another
criterion as soon as one is added above it. Every criterion therefore has an
id — ``K1``, ``K2``, … — given when the Task is filed, written into the Task's
body (``- K1: …``) and kept for as long as the criterion exists. An update
that sends a criterion back with its id keeps it; a new criterion is numbered
past every id the Task has ever had, so a removed criterion's id is never
handed to another.

A test says which criterion it proves by carrying the id in its own name —
``test_k1_adds_two_numbers`` — because a name is what every runner writes into
its JUnit report, whatever the language. A project whose tests are named
otherwise gives its own pattern (``gates.criteria.pattern``).

``trace`` puts the two together and ``problems`` reads the result by two
rules: every criterion has at least one test, and no test names a criterion
the Task does not have. A test that names none is listed and is no problem — a
suite has helpers.

Pure: no queue, no Sandbox, no model.
"""

# debug: exempt — pure computation

from __future__ import annotations

import re

#: A criterion's own id at the start of its line: `K3: text`.
_GIVEN = re.compile(r"^\s*[Kk](\d+)\s*:\s*(.*)$", re.S)

#: The id in a test's name: `k1` or `K12` standing on its own between
#: non-alphanumeric characters — `test_k1_adds`, `TestK12`, `K4 rounds`.
REFERENCE = r"(?<![A-Za-z0-9])[Kk](\d+)(?![A-Za-z0-9])|(?<=[a-z])K(\d+)(?![A-Za-z0-9])"

_BULLET = re.compile(r"^- [Kk](\d+): (.*)$")


def number(texts, *, taken=()) -> list:
    """``[(id, text)]`` for a Task's criteria, in the order given.

    A text that starts with an id (``K3: …``) keeps it, and so does one that
    is word for word a criterion the Task already had: ``taken`` is those —
    ``{id: text}`` — or just their ids. Every other one gets the next number
    past the highest id given or taken. An id given twice, or a criterion that
    is nothing but its id, is refused with every such problem at once.
    """
    from .stages import StagesError

    given, problems = [], []
    seen = set()
    for raw in texts or ():
        text = str(raw).strip()
        match = _GIVEN.match(text)
        if match is None:
            given.append((None, text))
            continue
        key, rest = f"K{int(match.group(1))}", match.group(2).strip()
        if not rest:
            problems.append(f"criterion {key} has no text")
        if key in seen:
            problems.append(f"the criterion id {key} is given twice")
        seen.add(key)
        given.append((key, rest))
    if problems:
        raise StagesError("; ".join(problems), problems)
    highest = max([int(key[1:]) for key in (*seen, *taken)], default=0)
    had = {text: key for key, text in (taken.items() if isinstance(taken, dict) else ())
           if key not in seen}
    numbered = []
    for key, text in given:
        if key is None and text in had:
            key = had.pop(text)
        elif key is None:
            highest += 1
            key = f"K{highest}"
        numbered.append((key, text))
    return numbered


def of_body(body) -> dict:
    """``{id: text}`` read back out of a rendered Task body, in its order.

    Only ``- K<n>: …`` lines under ``## Acceptance criteria`` count. A body
    written before criteria had ids — or by hand, without them — has none, and
    a Task with none is not traced.
    """
    found: dict[str, str] = {}
    inside = False
    for line in (body or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("## "):
            inside = stripped == "## Acceptance criteria"
            continue
        match = _BULLET.match(stripped) if inside else None
        if match is not None:
            found[f"K{int(match.group(1))}"] = match.group(2)
    return found


def references(test: str, *, pattern: str | None = None) -> list:
    """The criterion ids one test's name carries, in the order they appear.

    ``pattern`` is the project's own; its first group that matched is the
    criterion's number.
    """
    found = []
    for match in re.finditer(pattern or REFERENCE, test):
        digits = next((group for group in match.groups() if group), None)
        if digits and digits.isdigit():
            key = f"K{int(digits)}"
            if key not in found:
                found.append(key)
    return found


def trace(known: dict, tests, *, pattern: str | None = None, existing=()) -> dict:
    """Which tests prove which criterion.

    ``criteria`` lists every known criterion with its text and its tests;
    ``unknown`` the tests that name an id the Task does not have; ``untraced``
    the tests that name none.

    ``existing`` are the tests the base run already held. They are no part of
    the trace: an id in an earlier Task's test names *that* Task's criterion,
    so it neither proves one of this Task's nor is it one this Task "does not
    have". Without it, a project whose Acceptance Command runs the whole suite
    had every later Task refused by the ids of the Tasks before it.
    """
    proven = {key: {"text": text, "tests": []} for key, text in known.items()}
    unknown: dict[str, list] = {}
    untraced = []
    before = set(existing or ())
    for test in sorted(tests):
        if test in before:
            continue
        ids = references(test, pattern=pattern)
        if not ids:
            untraced.append(test)
        for key in ids:
            if key in proven:
                proven[key]["tests"].append(test)
            else:
                unknown.setdefault(test, []).append(key)
    return {"criteria": proven, "unknown": unknown, "untraced": untraced}


def problems(traced: dict) -> list:
    """Why the trace is not complete, a sentence each; ``[]`` when it is."""
    found = [f"criterion {key} ({entry['text'][:80]}) has no test"
             for key, entry in traced["criteria"].items() if not entry["tests"]]
    found += [f"{test} names {', '.join(ids)}, which the Task does not have"
              for test, ids in traced["unknown"].items()]
    return found


def table(traced: dict) -> str:
    """The trace as a Markdown table: criterion, text, its tests."""
    lines = ["| | Criterion | Tests |", "|---|---|---|"]
    for key, entry in traced["criteria"].items():
        tests = ", ".join(f"`{test}`" for test in entry["tests"]) or "— none —"
        lines.append(f"| {key} | {entry['text']} | {tests} |")
    return "\n".join(lines)
