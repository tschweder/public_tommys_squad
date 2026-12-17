"""reports.py — the reports the Scheduler assembles from its own facts.

Both forms are templates in ``templates/`` — plain text, tuned there, not in
code — and both are rendered by the Scheduler, never by a model. Every factual
field of a pull request's body comes from facts the Scheduler holds; on the
success path the model contributes exactly one free-text line, the Reporter's
note, and on the failure path the Worker's note is the only text it wrote.
A Task whose plan named an independent reviewer also carries that
reviewer's note, marked as untrusted model text.

- ``failure_report(facts)`` — the body of the draft pull request a failed Task
  opens, from ``templates/report-failure.md``: the gate that failed, what the
  Acceptance Command printed, the files the attempt changed, the frozen files
  with the hashes they must still have, the advisory Findings and the
  independent review — and, when the Scheduler added it, the hint "possible
  Specification problem" in a section of its own, worded as a possibility.
- ``success_report(facts)`` — the body of the pull request a Task that reached
  ``reviewing`` opens, from ``templates/report-success.md``: the line that says
  which model wrote the tests and which the implementation, one table row per
  Worker, the frozen files, the advisory Findings, the independent review and
  the Reporter's note.

``read_first(findings=…, review=…, regressions=…)`` says in words what a pull
request carries for its reader to read first; the Scheduler puts it at the top
of the body and the panel's list of pull requests to merge shows it.

``findings`` are the advisory Findings of the Task's implementation
attempts, one line each — rule, path and line — or ``(none)``. They decide
nothing, so the section says so in its own heading.

``review`` is the independent reviewer's note, under *Independent
review — untrusted model text*, below the Findings and above the Reporter's
note. It is one model's text about the diff, graded by nothing; a plan with no
reviewer reads ``(none)``, and a reviewer that failed reads the Scheduler's own
line ``Independent review: failed (<reason>)``. Only the human merges.

A fact that is missing reads `—`; a missing note reads `(none)`, so a Reporter
that produced nothing still leaves a complete form.
"""

# debug: exempt — pure rendering
from __future__ import annotations

from pathlib import Path

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
DASH = "—"
NONE = "(none)"
TAIL_LINES = 50
WORKER_ROW = ("| {stage} | {worker} | {profile} | {attempts} | {tests} | "
              "{tokens_in} | {tokens_out} | {duration} |")


# --- the reports ----------------------------------------


def _counted(number: int, word: str) -> str:
    return f"{number} {word}" + ("" if number == 1 else "s")


def read_first(*, findings: int, review: bool, regressions: int) -> str:
    """What a pull request carries for its reader to read first, in words.

    ``2 advisory Findings, an Independent Review with a note and 1 reported
    regression``; ``""`` when it carries none of them. The pull request's first
    line and the panel's list of pull requests to merge say it in these words.
    """
    parts = []
    if findings:
        parts.append(_counted(findings, "advisory Finding"))
    if review:
        parts.append("an Independent Review with a note")
    if regressions:
        parts.append(_counted(regressions, "reported regression"))
    if len(parts) > 1:
        return ", ".join(parts[:-1]) + " and " + parts[-1]
    return "".join(parts)


def _text(facts: dict, key: str, default: str = DASH) -> str:
    """One fact, or `default` when it is absent or empty."""
    value = facts.get(key)
    if value is None or value == "":
        return default
    return str(value)


def tests_cell(total, failed, errors=None) -> str:
    """One attempt's test counts as a table cell: ``28 (0 failed)``.

    Errors are named when there are any — ``1 (0 failed, 1 error)`` — because a
    report with no failure and one error is a suite that could not be collected,
    and "0 failed" alone reads as a red step that showed nothing. No count at
    all (an attempt that ran no Acceptance Command) is the dash.
    """
    if total is None:
        return DASH
    counts = f"{failed} failed"
    if errors:
        counts += f", {errors} error" + ("" if errors == 1 else "s")
    return f"{total} ({counts})"


def _frozen_lines(frozen) -> str:
    if not frozen:
        return ""
    return "\n".join(f"- {path} {digest}"
                     for path, digest in sorted(dict(frozen).items()))


def _change_lines(changes) -> str:
    if not changes:
        return ""
    return "\n".join(f"- {status} {path}" for status, path in changes)


def _tail(output) -> str:
    """The last `TAIL_LINES` lines of the Acceptance Command's own output."""
    if not output:
        return ""
    return "\n".join(str(output).splitlines()[-TAIL_LINES:])


def _finding_lines(findings) -> str:
    """One line per Finding — its rule, its path and its line.

    The Findings are advisory and read by a human: they name where to look, and
    they change no verdict. No Findings renders `(none)`, so a report
    of a clean diff says so under the same heading rather than leaving it
    dangling.
    """
    return "\n".join(f"- {item.get('rule')}: {item.get('path')}:{item.get('line')}"
                     for item in findings or ())


def failure_report(facts: dict) -> str:
    """The body of the draft pull request a failed Task opens.

    Rendered only from facts the Scheduler holds: the gate that failed, what
    the Acceptance Command printed, the files the attempt changed, and the
    frozen files with the hashes they must still have. The Worker's note and
    the reviewer's note are the only text a model wrote.
    """
    return (TEMPLATES / "report-failure.md").read_text().format(
        task_id=_text(facts, "task_id"),
        task_title=_text(facts, "task_title"),
        stage=_text(facts, "stage"),
        stage_type=_text(facts, "stage_type"),
        worker=_text(facts, "worker"),
        worker_count=_text(facts, "worker_count"),
        profile=_text(facts, "profile"),
        attempt=_text(facts, "attempt"),
        gate=_text(facts, "gate"),
        detail=_text(facts, "detail"),
        endpoint=facts.get("endpoint") or DASH,
        exit_code=_text(facts, "exit_code"),
        tests_total=_text(facts, "tests_total"),
        tests_failed=_text(facts, "tests_failed"),
        tests_errors=_text(facts, "tests_errors"),
        duration=_text(facts, "duration"),
        acceptance=_text(facts, "acceptance"),
        failing_alike=_alike_lines(facts.get("failing_alike")),
        specification_hint=_hint_section(facts.get("specification_hint")),
        output_tail=_tail(facts.get("output")) or DASH,
        changes=_change_lines(facts.get("changes")) or DASH,
        frozen=_frozen_lines(facts.get("frozen")) or DASH,
        findings=_finding_lines(facts.get("findings")) or NONE,
        review=_text(facts, "review", NONE),
        note=_text(facts, "note", NONE),
    )


#: The heading the hint "possible Specification problem" stands under in the
#: Failure Report — and so in the draft pull request, whose body it is.
SPECIFICATION_HINT_HEADING = ("## Possible Specification problem — the Scheduler's"
                              " hint, not a finding")

#: What the section says of itself, below the hint's own words.
SPECIFICATION_HINT_NOTE = ("The Scheduler added this from the gates' own results,"
                           " with no model, because every failed attempt of the"
                           " Worker whose budget ran out repeated it. It changes"
                           " no verdict, retry, budget or state.")


def _hint_section(text) -> str:
    """The hint's own section, between the Scheduler's facts and the model's
    words; ``""`` when the Task carries none, so the report reads as it always
    did."""
    if not text:
        return ""
    return f"\n{SPECIFICATION_HINT_HEADING}\n\n{text}\n\n{SPECIFICATION_HINT_NOTE}\n"


#: What the Failure Report says of a test of the Task that ended the green run
#: with the very text it failed with in its red run.
SAME_FAILURE = ("this test fails the same way with and without the implementation;"
                " the test itself may be wrong")


#: How many of those tests the report names; the rest are counted.
SAME_FAILURE_SHOWN = 5


def same_failure_lines(names) -> list:
    """One sentence per test that fails the same way with and without the
    implementation, the first :data:`SAME_FAILURE_SHOWN` of them, and a line
    that counts the rest — what the attempt's Failure Report and the draft
    pull request both carry."""
    names = list(names or ())
    lines = [f"{name}: {SAME_FAILURE}" for name in names[:SAME_FAILURE_SHOWN]]
    if len(names) > SAME_FAILURE_SHOWN:
        lines.append(f"… and {len(names) - SAME_FAILURE_SHOWN} more tests that fail"
                     f" the same way")
    return lines


def _alike_lines(names) -> str:
    """:func:`same_failure_lines` set apart by blank lines; ``""`` when there
    is none, so the report reads as it always did."""
    lines = same_failure_lines(names)
    return "\n" + "\n".join(lines) + "\n" if lines else ""


def _code(text) -> str:
    """``text`` as an inline code span it cannot leave, on one line.

    A model id is any non-empty text its Endpoint Settings name. Every
    character that is not printable — a newline, a tab, a line separator — is
    shown as its escape (``\\n``), so the id cannot end the line; the fence is
    one backtick longer than the longest run of backticks inside, and an id
    that starts or ends with a backtick is padded with a space, so the id
    cannot end its code span. What renders is the id; HTML inside a code span
    is shown as text.
    """
    shown = "".join(char if char.isprintable()
                    else char.encode("unicode_escape").decode("ascii")
                    for char in str(text))
    longest = run = 0
    for char in shown:
        run = run + 1 if char == "`" else 0
        longest = max(longest, run)
    fence = "`" * (longest + 1)
    pad = " " if shown.startswith("`") or shown.endswith("`") else ""
    return f"{fence}{pad}{shown}{pad}{fence}"


def _named(models) -> str:
    """Models as a sentence lists them, each in a code span: one, two joined
    by "and", more by commas and a last "and"."""
    names = [_code(model) if model else "an unrecorded model" for model in models]
    if len(names) < 2:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def same_model(tests, implementation) -> bool:
    """Whether one recorded model wrote both the tests and the implementation.

    True only when each side names a single model and it is the same recorded
    id: two attempts with no recorded model are not known to be one model.
    """
    tests, implementation = set(tests or ()), set(implementation or ())
    return len(tests) == 1 and tests == implementation and None not in tests \
        and "" not in tests


def authors_line(tests, implementation) -> str:
    """Who wrote what: the line a code Task's pull request carries.

    ``tests`` and ``implementation`` are the model ids of the attempts that
    wrote each, in the order they ran, as the attempt rows record them; each
    model is named once. The words "the same model wrote both" are kept for
    the one case they describe — one recorded model on each side, and it is the
    same one (``same_model``). A recorded model among several on both sides is
    named as having written part of both; an unrecorded one is never said to
    be one model. Either side empty — a Task with no test Stage — is no line:
    ``""``.
    """
    tests = list(dict.fromkeys(tests or ()))
    implementation = list(dict.fromkeys(implementation or ()))
    if not tests or not implementation:
        return ""
    line = (f"Who wrote what: the tests were written by {_named(tests)},"
            f" the implementation by {_named(implementation)}")
    if same_model(tests, implementation):
        return line + "; the same model wrote both."
    shared = [model for model in tests if model and model in implementation]
    if shared:
        verb = "wrote" if len(shared) == 1 else "each wrote"
        return line + f"; {_named(shared)} {verb} part of both."
    return line + "."


def _authors_block(authors) -> str:
    """The line as the form places it, or nothing at all when there is none."""
    line = (authors or {}).get("line") if isinstance(authors, dict) else None
    return f"\n{line}\n" if line else ""


def _worker_rows(workers) -> str:
    rows = []
    for worker in workers or []:
        rows.append(WORKER_ROW.format(
            stage=_text(worker, "stage"),
            worker=_text(worker, "worker"),
            profile=_text(worker, "profile"),
            attempts=_text(worker, "attempts"),
            tests=_text(worker, "tests"),
            tokens_in=_text(worker, "tokens_in"),
            tokens_out=_text(worker, "tokens_out"),
            duration=_text(worker, "duration", _text(worker, "duration_ms")),
        ))
    return "\n".join(rows)


def success_report(facts: dict) -> str:
    """The body of the pull request a Task that reached `reviewing` opens.

    The line naming the models that wrote the tests and the implementation,
    when the facts carry one; one table row per Worker, from the attempt facts
    the Scheduler recorded;
    the frozen files with their hashes; and the Reporter's note — the single
    line of free text the model was ever allowed to contribute. The reviewer's
    note is one model's text about the diff and sits above it.
    """
    return (TEMPLATES / "report-success.md").read_text().format(
        task_id=_text(facts, "task_id"),
        task_title=_text(facts, "task_title"),
        acceptance=_text(facts, "acceptance"),
        authors=_authors_block(facts.get("authors")),
        rows=_worker_rows(facts.get("workers")) or DASH,
        frozen=_frozen_lines(facts.get("frozen")) or DASH,
        findings=_finding_lines(facts.get("findings")) or NONE,
        review=_text(facts, "review", NONE),
        note=_text(facts, "note", NONE),
    )
