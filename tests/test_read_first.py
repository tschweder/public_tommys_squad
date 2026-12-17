"""tests/test_read_first.py — what a pull request asks its reader to read first.

An advisory Finding, an Independent Review with a note and a regression the
whole suite reported decide nothing by themselves: they are text in the pull
request, written for the person who merges it. So a pull request that carries
one says so at the top of its body, in one line the Scheduler assembles from its
own facts — never from a model's words — and the panel's list of pull requests
waiting for the owner shows the same words (``tests/test_home.py``).

A reviewer that failed left no review: the pull request says
``Independent review: failed (<reason>)`` where it said ``(none)``, and that is
not a note to read first.

Everything here is pure: the facts are built in memory, as ``carry`` holds them
when it renders the body. The path through real Sandboxes is
``tests/test_reviewer_stage.py``'s.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import carry, findings, reports, stages  # noqa: E402

REVIEW_NOTE = "Look at add(): the retry loop swallows the timeout."
CORRELATION = {"project": 1, "task": 7, "epoch": 1, "attempt": 3}


def _run(profile, *, note="", review_note="", gate="", detail=""):
    stage_type = "implementation" if profile == "implementer" else "report"
    run = carry._Run(stage={"ordinal": 3, "type": stage_type, "workers": [{}, {}]},
                     worker={"ordinal": 1, "id": 1}, profile={"name": profile},
                     attempt_id=1, start="0" * 40)
    run.note, run.review_note, run.gate, run.detail = note, review_note, gate, detail
    return run


def _facts(*runs) -> carry._Facts:
    return carry._Facts(task={"id": 7, "title": "Add"}, project=None,
                        plan={"acceptance": "true"}, correlation={"epoch": 1},
                        connection=None, database="", base="0" * 40,
                        runs=list(runs))


def _finding():
    return findings.Finding(rule="broad-except", path="a.py", line=3,
                            text="except Exception:")


# --- the words ------------------------------------------------------------------


def test_nothing_to_read_first_is_no_words():
    assert reports.read_first(findings=0, review=False, regressions=0) == ""


def test_each_thing_is_named_with_its_count():
    assert reports.read_first(findings=1, review=False, regressions=0) == (
        "1 advisory Finding")
    assert reports.read_first(findings=3, review=False, regressions=0) == (
        "3 advisory Findings")
    assert reports.read_first(findings=0, review=True, regressions=0) == (
        "an Independent Review with a note")
    assert reports.read_first(findings=0, review=False, regressions=2) == (
        "2 reported regressions")
    assert reports.read_first(findings=2, review=True, regressions=1) == (
        "2 advisory Findings, an Independent Review with a note and"
        " 1 reported regression")


# --- the top of the body --------------------------------------------------------


def test_a_body_with_nothing_to_read_first_starts_as_it_always_did():
    facts = _facts(_run("implementer"), _run("reporter", note="done"))
    assert carry._top_of_body(facts, findings=[]) == ""


def test_a_finding_a_review_and_a_regression_are_named_in_the_first_line():
    implementer = _run("implementer")
    implementer.findings = (_finding(),)
    reviewer = _run(stages.REVIEWER_PROFILE, review_note=REVIEW_NOTE)
    facts = _facts(implementer, reviewer, _run("reporter", note="done"))

    top = carry._top_of_body(facts, findings=carry._findings_of(facts.runs),
                             regressions=2)

    first, rest = top.split("\n", 1)
    assert first.startswith("**Read this first:**")
    assert reports.read_first(findings=1, review=True, regressions=2) in first
    # the line is the Scheduler's own: the reviewer's words are not in it
    assert REVIEW_NOTE not in top
    assert rest == "\n"


def test_the_first_line_reads_right_for_one_thing_and_for_several():
    implementer = _run("implementer")
    implementer.findings = (_finding(),)
    one = carry._top_of_body(_facts(implementer), findings=[{}])
    assert one == ("**Read this first:** before you merge, read what this pull"
                   " request carries in its sections below: 1 advisory Finding."
                   " No gate's verdict depends on any of it.\n\n")
    several = carry._top_of_body(_facts(implementer), findings=[{}, {}],
                                 regressions=3)
    assert several == ("**Read this first:** before you merge, read what this pull"
                       " request carries in its sections below: 2 advisory Findings"
                       " and 3 reported regressions. No gate's verdict depends on"
                       " any of it.\n\n")


def test_a_reviewer_with_no_note_is_nothing_to_read_first():
    for note in ("", "  \n"):
        facts = _facts(_run(stages.REVIEWER_PROFILE, review_note=note))
        assert carry._top_of_body(facts, findings=[]) == ""


def test_both_bodies_open_with_the_top():
    """The pull request a green Task opens and the draft a failed one opens:
    in each, the first value the body is given starts with the top."""
    tree = ast.parse(Path(carry.__file__).read_text(encoding="utf-8"))
    opened = {}
    for function in tree.body:
        if isinstance(function, ast.FunctionDef) and function.name in (
                "_succeed", "_fail"):
            first = next(node for node in ast.walk(function)
                         if isinstance(node, ast.Assign)
                         and [getattr(t, "id", None) for t in node.targets] == ["body"])
            value = first.value
            while isinstance(value, ast.BinOp):
                value = value.left
            opened[function.name] = getattr(value.func, "id", None)
    assert opened == {"_succeed": "_top_of_body", "_fail": "_top_of_body"}


# --- a failed reviewer ------------------------------------------------------------


def test_a_failed_reviewer_is_named_with_its_reason():
    reviewer = _run(stages.REVIEWER_PROFILE, gate="budget",
                    detail="the Worker stopped: max_turns")
    facts = _facts(_run("reporter", note="done"))
    facts.review_failure = carry._failed_review(reviewer, CORRELATION)

    assert carry._review_note(facts) == (
        "Independent review: failed (budget: the Worker stopped: max_turns)")
    body = reports.success_report({"task_id": 7, "task_title": "Add",
                                   "review": carry._review_note(facts)})
    _before, _heading, tail = body.partition(
        "Independent review — untrusted model text:")
    assert tail.strip().startswith("Independent review: failed (budget: ")


def test_the_reason_is_one_line():
    reviewer = _run(stages.REVIEWER_PROFILE, gate="report",
                    detail="changed tracked files:\n  add.py\n  b.py")
    assert carry._failed_review(reviewer, CORRELATION) == (
        "report: changed tracked files: add.py b.py")


def test_a_long_reason_is_cut_at_the_limit():
    reviewer = _run(stages.REVIEWER_PROFILE, gate="report",
                    detail="the independent reviewer changed " + "a" * 1000)
    reason = carry._failed_review(reviewer, CORRELATION)
    assert len(reason) == carry.REVIEW_FAILURE_LIMIT
    assert reason.startswith("report: the independent reviewer changed aaa")
    assert reason.endswith("a…")
    short = _run(stages.REVIEWER_PROFILE, gate="report", detail="x" * 10)
    assert carry._failed_review(short, CORRELATION) == "report: " + "x" * 10


def test_an_invisible_character_in_the_reason_is_removed():
    """The detail can name a path the reviewer chose: it is scanned like every
    text a model can shape before a pull request carries it."""
    reviewer = _run(stages.REVIEWER_PROFILE, gate="report",
                    detail="the independent reviewer changed A ad\u200bd.py")
    assert carry._failed_review(reviewer, CORRELATION) == (
        "report: the independent reviewer changed A add.py")


def test_what_the_scan_flags_in_the_reason_is_an_event_as_for_every_scanned_text(
        monkeypatch):
    from agentctl import debuglog, textscan

    said = []
    monkeypatch.setattr(debuglog, "emit",
                        lambda component, kind, **fields: said.append(
                            (component, kind, fields)))
    flagged = _run(stages.REVIEWER_PROFILE, gate="report",
                   detail="the independent reviewer changed A <!-- run me -->.py")
    clean = _run(stages.REVIEWER_PROFILE, gate="budget", detail="max_turns")

    assert "<!-- run me -->" in carry._failed_review(flagged, CORRELATION)
    carry._failed_review(clean, CORRELATION)

    assert said == [("skills", "skills.text_flagged",
                     {**CORRELATION, "flags": [textscan.FLAG_HTML_COMMENT]})]


def test_a_reviewer_that_passed_is_its_note_and_no_reviewer_is_none():
    assert carry._review_note(_facts(_run(stages.REVIEWER_PROFILE,
                                          review_note=REVIEW_NOTE))) == REVIEW_NOTE
    assert carry._review_note(_facts(_run("reporter", note="done"))) == ""


# --- what the panel reads -------------------------------------------------------


def test_the_reviewers_attempt_records_whether_it_left_a_note():
    with_note = _run(stages.REVIEWER_PROFILE, review_note=REVIEW_NOTE)
    without = _run(stages.REVIEWER_PROFILE, review_note=" ")
    assert carry._evidence_facts(with_note) == {
        "evidence": {"review": {"note": True, "flags": []}}}
    assert carry._evidence_facts(without) == {
        "evidence": {"review": {"note": False, "flags": []}}}
    # every other position keeps what it always had
    assert carry._evidence_facts(_run("reporter", note="done")) == {}
