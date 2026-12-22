"""tests/test_bench_hints.py — the hint "possible Specification problem" in a
benchmark run's report.

The report lists every hint a run's Tasks carried — the Task, the pattern and
the tests or the criterion it names — so that the person who writes the report
can mark each one right or wrong, and it shows what the failed attempts of
those Tasks spent beside the waste, which still counts them. A Task's stored
hint is one of the places a run names the test an Expected Refusal
contradicts.
"""

from __future__ import annotations

import sys
from pathlib import Path

from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from scripts.bench import facts, report  # noqa: E402
from test_bench_report import (  # noqa: E402,F401
    PRICES,
    STANDING,
    Seeded,
    _reset_sink,
    a_run,
)

CONFLICT = "test_close_books_result_to_equity"
HINT = {"name": "possible Specification problem", "pattern": "existing-tests-red",
        "tests": [f"tests.test_periods::{CONFLICT}"], "criteria": {},
        "attempts": [1, 2], "position": "2.1", "stage": "implementation", "epoch": 2,
        "text": "Possibly a problem of the Specification, not of the Worker: …"
                " It may also be a mistake the Worker repeated."}


def _hinted(conn) -> Seeded:
    seeded = Seeded(conn)
    conn.execute("UPDATE tasks SET specification_hint = %s, claim_epoch = 2"
                 " WHERE id = %s", (Jsonb(HINT), seeded.b))
    conn.commit()
    return seeded


def test_a_hint_an_earlier_execution_left_is_not_listed(conn):
    """The Task failed again later without one: the hint is not its failure's."""
    seeded = Seeded(conn)
    conn.execute("UPDATE tasks SET specification_hint = %s, claim_epoch = 3"
                 " WHERE id = %s", (Jsonb(HINT), seeded.b))
    conn.commit()
    rows = facts.attempts_of(conn, [seeded.a, seeded.b])
    assert facts.hints(conn, [seeded.a, seeded.b], rows)["hints"] == []


def test_a_stored_hint_names_the_contradicted_test(conn):
    seeded = Seeded(conn)
    assert facts.named(conn, [], [seeded.a, seeded.b], CONFLICT) == []
    conn.execute("UPDATE tasks SET specification_hint = %s WHERE id = %s",
                 (Jsonb(HINT), seeded.b))
    conn.commit()

    assert facts.named(conn, [], [seeded.a, seeded.b], CONFLICT) == [
        f"the possible Specification problem hint of Task {seeded.b}"]


def test_every_hint_is_listed_with_its_task_pattern_and_tests(conn):
    seeded = _hinted(conn)
    rows = facts.attempts_of(conn, [seeded.a, seeded.b])

    found = facts.hints(conn, [seeded.a, seeded.b], rows)

    assert found["hints"] == [{
        "task": seeded.b, "project": "bd-zins", "title": "a task", "state": "failed",
        "pattern": "existing-tests-red", "tests": HINT["tests"], "criteria": {},
        "attempts": [1, 2], "text": HINT["text"], "right": None}]
    # The failed attempts of the hinted Tasks, shown apart and still counted in
    # the waste: Task B's two attempts at the turn limit.
    assert found["waste"] == {"tasks": 1, "attempts": 2, "tokens_in": 120_000,
                              "seconds": 600.0, "share_tokens": 0.75}
    assert facts.waste(rows)["tokens_in_failed"] == 160_000


def test_a_run_without_a_hint_says_so(conn):
    seeded = Seeded(conn)
    rows = facts.attempts_of(conn, [seeded.a, seeded.b])
    assert facts.hints(conn, [seeded.a, seeded.b], rows) == {
        "hints": [], "waste": {"tasks": 0, "attempts": 0, "tokens_in": 0,
                               "seconds": 0.0, "share_tokens": 0.0}}


def test_the_arm_s_document_records_the_hints_in_their_place(conn, tmp_path):
    seeded = _hinted(conn)
    arm = facts.arm_document(conn, a_run(tmp_path, seeded), STANDING, PRICES)

    entry = arm["later"]["specification_problem_hints"]
    assert entry["what"] == facts.later()["specification_problem_hints"]["what"]
    assert [hint["task"] for hint in entry["value"]["hints"]] == [seeded.b]
    # Every other measure of a later version is recorded by the run's
    # attempts too: the proof run's refusals, the Mutation Worker, planned
    # against built, the docs Worker and the Model Worker.
    assert set(arm["later"]) == {
        "specification_problem_hints", "proof_run_refusals", "mutation_worker",
        "planned_against_built", "docs_worker_in_code_tasks", "model_worker"}
    assert all(value["value"] != facts.NOT_RECORDED
               for value in arm["later"].values())


def test_the_report_lists_every_hint_to_be_marked_right_or_wrong(conn, tmp_path):
    seeded = _hinted(conn)
    doc = report.run_document(STANDING, [facts.arm_document(
        conn, a_run(tmp_path, seeded), STANDING, PRICES)],
        generated_at="2026-12-17T12:00:00Z")
    text = report.run_markdown(doc)

    section = text.split('## "Possible Specification problem" hints', 1)[1]
    section = section.split("\n## ", 1)[0]
    assert f"Task {seeded.b}" in section and "`bd-zins`" in section
    assert f"`tests.test_periods::{CONFLICT}`" in section
    assert "the same existing tests red" in section
    assert "right or wrong: ____" in section
    assert "120000 input tokens" in section and "75 %" in section
    assert "not recorded by this version" not in section


def test_a_report_with_no_hint_says_there_was_none(conn, tmp_path):
    seeded = Seeded(conn)
    doc = report.run_document(STANDING, [facts.arm_document(
        conn, a_run(tmp_path, seeded), STANDING, PRICES)],
        generated_at="2026-12-17T12:00:00Z")
    section = report.run_markdown(doc).split(
        '## "Possible Specification problem" hints', 1)[1].split("\n## ", 1)[0]
    assert "no Task carried the hint" in section
