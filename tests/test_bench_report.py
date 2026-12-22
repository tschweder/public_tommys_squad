"""tests/test_bench_report.py — the report of an order-driven run, from the queue's own tables.

The report is what a benchmark is run for, and a wrong number in it is worse
than none. It is proved here, with no model, that every measure is computed
from what the queue recorded — `tasks`, `attempts`, `events`,
`planner_events` — and from the run's Action Log, and from nothing a model
said:

- **waste**: the share of Worker input tokens, and of Worker time, in attempts
  that did not pass, with every failed attempt counted under the gate or
  budget that ended it;
- **the limits table**: per profile and model the median, the 90th percentile
  and the most turns and seconds of passing attempts, and the attempts ended
  by each limit;
- **attempts refused for a crash**, the mutation score, the Holdout Suite,
  the documentation and the Architecture Model — read where the product
  records them today, and "not recorded by this version" where it does not;
- **cost and tokens per model, the Planner apart**, **Worker time** and
  **wall time without the owner's waiting**;
- **owner actions**, decisions and overhead apart, per plan;
- the whole report of a run, beside the baseline of 2026-12-14.
"""
from __future__ import annotations

import datetime as dt
import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import cost, debuglog  # noqa: E402
from scripts.bench import actions, facts, money, orders, record, report  # noqa: E402

STANDING = orders.load("standing")
BASE = dt.datetime(2026, 12, 17, 9, 0, 0, tzinfo=dt.timezone.utc)

PRICES = {
    "cheap": cost.Price(input_per_million=Decimal(1), output_per_million=Decimal(2),
                        currency="USD"),
    "strong": cost.Price(input_per_million=Decimal(10), output_per_million=Decimal(20),
                         currency="USD"),
}


def at(seconds: float) -> dt.datetime:
    return BASE + dt.timedelta(seconds=seconds)


@pytest.fixture(autouse=True)
def _reset_sink():
    debuglog._reset_state()
    yield
    debuglog._reset_state()


def attempt(outcome="pass", reason=None, *, profile="testwriter", model="cheap",
            tokens_in=1000, turns=10, seconds=100.0, stage="test", task=1, epoch=1,
            **more) -> dict:
    return {"id": more.pop("id", 0), "task": task, "epoch": epoch, "attempt_no": 1,
            "outcome": outcome, "reason": reason, "tokens_in": tokens_in,
            "tokens_out": 0, "turns": turns, "seconds": seconds, "model": model,
            "profile": profile, "stage": stage, "started": None, "finished": None,
            "failure_report": "", "holdout": False, **more}


# --- waste ------------------------------------------------------------------------------


def test_waste_is_the_share_of_input_tokens_and_time_in_attempts_that_did_not_pass():
    rows = [attempt(tokens_in=1000, seconds=100),
            attempt("fail", "matrix: x was changed", tokens_in=2000, seconds=50),
            attempt("fail", "budget: max_turns", tokens_in=1000, seconds=150),
            attempt("infra_error", "infra: OSError: gone", tokens_in=0, seconds=100)]
    waste = facts.waste(rows)
    assert waste["attempts"] == 4 and waste["failed"] == 3
    assert waste["tokens_in"] == 4000 and waste["tokens_in_failed"] == 3000
    assert waste["share_tokens"] == 0.75
    assert waste["worker_seconds"] == 400.0 and waste["worker_seconds_failed"] == 300.0
    assert waste["share_time"] == 0.75
    assert waste["target"] == 0.25
    assert waste["meets_target_tokens"] is False and waste["meets_target_time"] is False


def test_a_run_with_no_attempt_has_no_share_and_meets_no_target_by_default():
    waste = facts.waste([])
    assert waste["share_tokens"] is None and waste["share_time"] is None
    assert waste["meets_target_tokens"] is None


def test_an_attempt_that_is_still_running_is_not_counted_as_failed_or_passed():
    waste = facts.waste([attempt(), attempt("running", tokens_in=500, seconds=0)])
    assert waste["attempts"] == 1 and waste["failed"] == 0


def test_every_failed_attempt_is_counted_under_the_gate_or_budget_that_ended_it():
    rows = [attempt("fail", "matrix: a failed in the stubbed run, but not at an"
                            " assertion (TypeError)", tokens_in=700, seconds=7),
            attempt("fail", "matrix: b was changed and is not in the red run",
                    tokens_in=300, seconds=3),
            attempt("fail", "budget: max_turns", tokens_in=5000, seconds=50),
            attempt("fail", "budget: deadline", tokens_in=100, seconds=900),
            attempt("fail", "stalled: stalled", tokens_in=50, seconds=5),
            attempt("fail", "check:lint: exited 1 — ruff check .", tokens_in=20,
                    seconds=2),
            attempt("infra_error", "stopped: panel asked to stop the Task before"
                                   " Worker 2", tokens_in=0, seconds=0),
            attempt("fail", None, tokens_in=10, seconds=1),
            attempt()]
    listed = facts.failures(rows)
    assert [(row["cause"], row["attempts"], row["tokens_in"]) for row in listed] == [
        ("budget: max_turns", 1, 5000), ("matrix", 2, 1000),
        ("budget: deadline", 1, 100), ("stalled", 1, 50), ("check", 1, 20),
        ("no reason recorded", 1, 10), ("stopped", 1, 0)], (
        "the cause that costs most stands first: it is the next thing to repair")
    assert listed[1]["seconds"] == 10.0
    assert listed[0]["share_tokens"] == round(5000 / 6180, 4)


def test_the_stalls_of_a_run_are_counted_by_their_kind():
    """The engine writes a stall's kind after it in brackets."""
    rows = [attempt("fail", "stalled: stalled (re-read)", tokens_in=50),
            attempt("fail", "stalled: stalled (re-read)", tokens_in=30),
            attempt("fail", "stalled: stalled (same-call)", tokens_in=20),
            attempt("fail", "stalled: stalled", tokens_in=10)]
    assert [(row["cause"], row["attempts"]) for row in facts.failures(rows)] == [
        ("stalled (re-read)", 2), ("stalled (same-call)", 1), ("stalled", 1)]


# --- the limits table -------------------------------------------------------------------


def test_quantiles_interpolate_as_the_measured_baseline_did():
    assert facts.quantile([1, 2, 3, 4], 0.5) == 2.5
    assert facts.quantile([10], 0.9) == 10
    assert facts.quantile([], 0.5) is None
    assert facts.quantile(list(range(1, 11)), 0.9) == pytest.approx(9.1)


def test_the_limits_table_is_per_profile_and_model_over_passing_attempts():
    rows = ([attempt(turns=turns, seconds=turns * 10.0) for turns in (10, 20, 30, 40)]
            + [attempt("fail", "budget: max_turns", turns=80, seconds=500.0),
               attempt("fail", "budget: max_turns", turns=80, seconds=400.0),
               attempt("fail", "matrix: x", turns=12, seconds=60.0),
               attempt(profile="reviewer", model="strong", turns=7, seconds=101.0),
               attempt("fail", "budget: deadline", profile="reviewer",
                       model="strong", turns=3, seconds=600.0)])
    table, totals = facts.limits(rows)
    assert [(row["profile"], row["model"]) for row in table] == [
        ("reviewer", "strong"), ("testwriter", "cheap")]
    writer = table[1]
    assert writer["attempts"] == 7 and writer["passing"] == 4
    assert writer["turns"] == {"median": 25.0, "p90": 37.0, "most": 40}
    assert writer["seconds"] == {"median": 250.0, "p90": 370.0, "most": 400.0}
    assert writer["ended_max_turns"] == 2 and writer["ended_deadline"] == 0
    assert table[0]["ended_deadline"] == 1 and table[0]["turns"]["most"] == 7
    # The rule for the limits: about twice the 90th percentile of passing attempts.
    assert writer["rule"] == {"max_turns": 74, "timeout": 740}
    assert totals == {"attempts": 9, "ended_max_turns": 2, "ended_deadline": 1,
                      "share_at_a_limit": round(3 / 9, 4), "target": 0.05,
                      "meets_target": False}


def test_a_profile_no_attempt_of_which_passed_has_no_quantiles():
    table, _totals = facts.limits([attempt("fail", "budget: max_turns",
                                           profile="reviewer")])
    assert table[0]["passing"] == 0 and table[0]["turns"] == {
        "median": None, "p90": None, "most": None}
    assert table[0]["rule"] == {"max_turns": None, "timeout": None}


# --- crashes ----------------------------------------------------------------------------


def test_attempts_refused_for_a_crash_are_read_from_the_matrix_refusals_own_words():
    rows = [attempt("fail", "matrix: tests.t::a failed in the stubbed run, but not"
                            " at an assertion (TypeError: both arguments)",
                    tokens_in=700),
            attempt("fail", "matrix: tests.t::b failed, but not at an assertion"
                            " (FileNotFoundError)", tokens_in=300),
            attempt("fail", "matrix: tests.t::c passed before the implementation"
                            " exists", tokens_in=999),
            attempt("fail", "green: 2 failures, 0 errors", stage="implementation")]
    assert facts.crashes(rows) == {"attempts": 2, "tokens_in": 1000}


def _matrix_row(test, kind="new", red="crashed", stubbed="crashed", base="missing"):
    return {"test": test, "kind": kind, "base": base, "red": red,
            "stubbed": stubbed, "green": None}


def _matrix_reason(problems) -> str:
    """An attempt's reason as the Scheduler writes a refusal of the matrix:
    the gate, the first three problems, and how many more there are."""
    return "matrix: " + "; ".join(problems[:3]) + (
        f" (and {len(problems) - 3} more)" if len(problems) > 3 else "")


def test_the_crash_count_reads_the_sentences_the_matrix_itself_writes():
    """The count hangs on the matrix's wording. The sentences are produced by
    `agentctl.matrix` here, not copied: a rewording there fails this test
    instead of quietly turning the count into 0."""
    from agentctl import matrix

    # A crash of a collected test is red: no refusal, nothing to count.
    assert matrix.red_problems(matrix.Rows([_matrix_row("tests.t::d"),
                                            _matrix_row("tests.t::e", stubbed=None)])) == []
    # What is still refused for a crash: a test file no run could collect.
    crashed = matrix.Rows([_matrix_row("::tests.t"),
                           _matrix_row("::tests.u", stubbed=None)])
    crashed.stub_said = {"::tests.t": "TypeError: both arguments; really"}
    crashed.said = {"::tests.u": "FileNotFoundError: out.csv"}
    in_stub, plain = matrix.red_problems(crashed)
    # The runs before a crash was red were refused for every crash, in the
    # same words; the matrix writes them so for a package sealed then.
    before, = matrix.red_problems(matrix.build(
        {}, {"tests.t::f": {"outcome": "failure", "message": "TypeError: x"}}, None,
        crash_is_red=False))
    assert facts.refused_for_a_crash(_matrix_reason([before]))
    passed, = matrix.red_problems(matrix.Rows([_matrix_row("tests.t::c",
                                                           red="passed")]))
    changed, = matrix.red_problems(matrix.Rows([
        _matrix_row("tests.t::old", kind="changed", red="missing", stubbed=None,
                    base="passed")]))
    assert facts.CRASH_WORDS in in_stub and facts.CRASH_WORDS in plain
    assert facts.CRASH_WORDS not in passed and facts.CRASH_WORDS not in changed
    assert facts.refused_for_a_crash(_matrix_reason([in_stub]))
    assert facts.refused_for_a_crash(_matrix_reason([plain, passed]))
    # A quote that holds the separator does not hide the crash before it.
    assert facts.refused_for_a_crash(_matrix_reason([in_stub, changed, passed, plain]))
    # The baseline counted an attempt under its first problem: a crash that is
    # only the second or third is not this cause.
    assert not facts.refused_for_a_crash(_matrix_reason([changed, in_stub]))
    assert not facts.refused_for_a_crash(_matrix_reason([passed, changed, plain]))
    assert not facts.refused_for_a_crash("green: 2 failures, 0 errors")
    assert not facts.refused_for_a_crash(None)
    rows = [attempt("fail", _matrix_reason([in_stub, changed]), tokens_in=700),
            attempt("fail", _matrix_reason([changed, in_stub]), tokens_in=300)]
    assert facts.crashes(rows) == {"attempts": 1, "tokens_in": 700}


def test_a_holdout_worker_ended_by_a_limit_is_counted_in_the_limits_table():
    rows = [attempt(profile="holdout", stage="holdout", holdout=True, turns=12),
            attempt("fail", "holdout: the Worker stopped: max_turns",
                    profile="holdout", stage="holdout", holdout=True, turns=30),
            attempt("fail", "holdout: the Worker stopped: deadline",
                    profile="holdout", stage="holdout", holdout=True, turns=9),
            attempt("fail", "holdout: the Worker left no file in .tomsquad/holdout",
                    profile="holdout", stage="holdout", holdout=True)]
    table, totals = facts.limits(rows)
    assert (table[0]["profile"], table[0]["ended_max_turns"],
            table[0]["ended_deadline"]) == ("holdout", 1, 1)
    assert totals["ended_max_turns"] == 1 and totals["ended_deadline"] == 1
    assert facts.limit_of(attempt("fail", "budget: max_turns")) == "max_turns"
    assert facts.limit_of(attempt("fail", "budget: deadline")) == "deadline"
    assert facts.limit_of(attempt("fail", "matrix: x")) is None
    assert facts.limit_of(attempt()) is None


# --- executions ---------------------------------------------------------------------------


def test_a_failed_execution_is_one_that_did_not_end_in_a_pull_request_to_merge():
    tasks = [{"id": 1, "state": "done"}, {"id": 2, "state": "failed"},
             {"id": 3, "state": "cancelled"}]
    rows = [attempt(task=1, epoch=1, outcome="fail", reason="matrix: x"),
            attempt(task=1, epoch=2),
            attempt(task=2, epoch=1, outcome="fail", reason="budget: max_turns"),
            attempt(task=3, epoch=1, outcome="infra_error",
                    reason="stopped: panel asked to stop the Task before Worker 1")]
    assert facts.executions(tasks, rows) == {"executions": 4, "failed": 2,
                                             "stopped": 1, "running": 0}
    # An execution that is still running has not failed yet.
    rows.append(attempt(task=2, epoch=2, outcome="running"))
    assert facts.executions(tasks, rows) == {"executions": 5, "failed": 2,
                                             "stopped": 1, "running": 1}


# --- time -----------------------------------------------------------------------------------


def test_wall_time_without_the_owners_waiting_is_the_time_something_ran():
    intervals = [(at(0), at(100)), (at(50), at(150)), (at(1000), at(1060)),
                 (at(2000), at(2000))]
    assert facts.union_seconds(intervals) == 210.0
    assert facts.union_seconds([]) == 0.0


# --- the queue's own tables -----------------------------------------------------------------


def make_project(conn, slug, **fields) -> int:
    columns = {"slug": slug, "owner": "bench", "repo": slug, **fields}
    project_id = conn.execute(
        f"INSERT INTO projects ({', '.join(columns)}) VALUES"
        f" ({', '.join(['%s'] * len(columns))}) RETURNING id",
        tuple(columns.values())).fetchone()[0]
    conn.commit()
    return project_id


def make_session(conn, project_id, title="a plan") -> str:
    session = str(conn.execute(
        "INSERT INTO planner_sessions (project_id, title) VALUES (%s, %s)"
        " RETURNING id", (project_id, title)).fetchone()[0])
    conn.commit()
    return session


def planner_event(conn, session, seq, kind, payload, when, *, model=None,
                  tokens_in=None, tokens_out=None) -> None:
    conn.execute(
        "INSERT INTO planner_events (session, seq, kind, payload, tokens_in,"
        " tokens_out, model_id, created_at)"
        " VALUES (%s::uuid, %s, %s, %s::jsonb, %s, %s, %s, %s)",
        (session, seq, kind, json.dumps(payload), tokens_in, tokens_out, model, when))
    conn.commit()


def make_task(conn, project_id, session, state="done", **fields) -> int:
    columns = {"project_id": project_id, "title": "a task", "acceptance": "true",
               "created_by": "planner", "state": state, "planner_session": session,
               **fields}
    task_id = conn.execute(
        f"INSERT INTO tasks ({', '.join(columns)}) VALUES"
        f" ({', '.join(['%s'] * len(columns))}) RETURNING id",
        tuple(columns.values())).fetchone()[0]
    conn.commit()
    return task_id


def make_worker(conn, task_id, stage_type, profile, ordinal=1) -> tuple[int, int]:
    stage_id = conn.execute(
        "SELECT id FROM task_stages WHERE task_id = %s AND type = %s",
        (task_id, stage_type)).fetchone()
    if stage_id is None:
        stage_id = conn.execute(
            "INSERT INTO task_stages (task_id, ordinal, type) VALUES (%s,"
            " (SELECT count(*) FROM task_stages WHERE task_id = %s), %s) RETURNING id",
            (task_id, task_id, stage_type)).fetchone()
    worker_id = conn.execute(
        "INSERT INTO task_workers (stage_id, ordinal, profile, paths)"
        " VALUES (%s, (SELECT count(*) FROM task_workers WHERE stage_id = %s), %s, %s)"
        " RETURNING id", (stage_id[0], stage_id[0], profile, ["x"])).fetchone()[0]
    conn.commit()
    return stage_id[0], worker_id


def make_attempt(conn, task_id, worker, *, start, seconds, outcome="pass",
                 reason=None, epoch=1, attempt_no=1, tokens_in=1000, tokens_out=100,
                 turns=10, model="cheap", **facts_) -> int:
    stage_id, worker_id = worker if worker else (None, None)
    columns = {"task_id": task_id, "epoch": epoch, "stage_id": stage_id,
               "worker_id": worker_id, "attempt_no": attempt_no, "outcome": outcome,
               "reason": reason, "tokens_in": tokens_in, "tokens_out": tokens_out,
               "turns": turns, "model_id": model, "started_at": at(start),
               "finished_at": at(start + seconds), "duration_ms": int(seconds * 1000),
               **facts_}
    attempt_id = conn.execute(
        f"INSERT INTO attempts ({', '.join(columns)}) VALUES"
        f" ({', '.join(['%s'] * len(columns))}) RETURNING id",
        tuple(columns.values())).fetchone()[0]
    conn.execute(
        "INSERT INTO events (component, kind, task_id, attempt_id, payload)"
        " VALUES ('agent', 'model.response', %s, %s, %s::jsonb)",
        (task_id, attempt_id, json.dumps({"model": model, "tokens_in": tokens_in,
                                          "tokens_out": tokens_out})))
    # The reply's blob record carries the same kind and no tokens.
    conn.execute(
        "INSERT INTO events (component, kind, task_id, attempt_id, payload)"
        " VALUES ('agent', 'model.response', %s, %s, %s::jsonb)",
        (task_id, attempt_id, json.dumps({"blob_written": True})))
    conn.commit()
    return attempt_id


def gate_event(conn, task_id, kind, **payload) -> None:
    conn.execute(
        "INSERT INTO events (component, kind, task_id, epoch, payload)"
        " VALUES ('gates', %s, %s, 1, %s::jsonb)", (kind, task_id, json.dumps(payload)))
    conn.commit()


class Seeded:
    """One plan in a real queue: zins, wave 1, as a run could have left it.

    Task A was delivered after one refused test attempt; Task B failed at the
    turn limit, was requeued and failed again; the Planner asked one question.
    """

    def __init__(self, conn):
        self.conn = conn
        self.project = make_project(conn, "bd-zins")
        self.session = make_session(conn, self.project)
        s = self.session
        planner_event(conn, s, 1, "user", {"content": "the order"}, at(0))
        planner_event(conn, s, 2, "assistant", {"content": "reading"}, at(30),
                      model="strong", tokens_in=20_000, tokens_out=1_000)
        planner_event(conn, s, 3, "question", {"id": "call_1_0", "arguments": {}},
                      at(60))
        planner_event(conn, s, 4, "answer", {"id": "call_1_0", "content": "two"},
                      at(600))
        planner_event(conn, s, 5, "assistant", {"content": "filed two Tasks"},
                      at(660), model="strong", tokens_in=30_000, tokens_out=2_000)
        self.a = make_task(conn, self.project, s, "done", pr_number=1)
        self.b = make_task(conn, self.project, s, "failed",
                           failure_reason="budget: max_turns")
        writer_a = make_worker(conn, self.a, "test", "testwriter")
        impl_a = make_worker(conn, self.a, "implementation", "implementer-small")
        make_attempt(conn, self.a, writer_a, start=1000, seconds=100, outcome="fail",
                     reason="matrix: tests.t::k1 failed in the stubbed run, but not"
                            " at an assertion (TypeError)",
                     tokens_in=40_000, turns=30)
        make_attempt(conn, self.a, writer_a, start=1100, seconds=200, attempt_no=2,
                     tokens_in=30_000, turns=20)
        make_attempt(conn, self.a, impl_a, start=1300, seconds=100,
                     tokens_in=10_000, turns=10)
        writer_b = make_worker(conn, self.b, "test", "testwriter")
        make_attempt(conn, self.b, writer_b, start=1050, seconds=300, outcome="fail",
                     reason="budget: max_turns", tokens_in=60_000, turns=80)
        make_attempt(conn, self.b, writer_b, start=5000, seconds=300, outcome="fail",
                     reason="budget: max_turns", epoch=2, tokens_in=60_000, turns=80)
        gate_event(conn, self.a, "gate.mutation", run=10, killed=7, survived=3,
                   score=70.0)


def test_the_tasks_and_attempts_of_a_plan_are_read_with_profile_model_and_stage(conn):
    seeded = Seeded(conn)
    tasks = facts.tasks_of(conn, [seeded.session])
    assert [(task["id"], task["state"], task["pr_number"]) for task in tasks] == [
        (seeded.a, "done", 1), (seeded.b, "failed", None)]
    rows = facts.attempts_of(conn, [seeded.a, seeded.b])
    assert len(rows) == 5
    first = rows[0]
    assert (first["profile"], first["model"], first["stage"], first["turns"],
            first["seconds"], first["tokens_in"]) == (
        "testwriter", "cheap", "test", 30, 100.0, 40_000)
    assert facts.tasks_of(conn, []) == [] and facts.attempts_of(conn, []) == []
    waste = facts.waste(rows)
    assert waste["share_tokens"] == 0.8 and waste["failed"] == 3


def test_tokens_and_cost_are_per_model_with_the_planner_apart(conn):
    seeded = Seeded(conn)
    tasks = facts.task_usage(conn, [seeded.a, seeded.b], PRICES)
    assert tasks["by_model"] == {"cheap": {
        "requests": 5, "tokens_in": 200_000, "tokens_out": 500,
        "usd": Decimal("0.201"), "priced": True}}
    assert tasks["usd"] == Decimal("0.201") and tasks["unpriced"] == []
    planner = facts.planner_usage(conn, [seeded.session], PRICES)
    assert planner["by_model"] == {"strong": {
        "requests": 2, "tokens_in": 50_000, "tokens_out": 3_000,
        "usd": Decimal("0.56"), "priced": True}}


def test_a_model_without_a_price_is_named_and_counted_as_nothing(conn):
    seeded = Seeded(conn)
    usage = facts.task_usage(conn, [seeded.a], {})
    assert usage["unpriced"] == ["cheap"] and usage["usd"] == 0
    assert usage["by_model"]["cheap"]["priced"] is False
    assert usage["by_model"]["cheap"]["tokens_in"] == 80_000


def test_a_planner_turn_runs_from_the_owners_message_to_the_planners_last_word(conn):
    seeded = Seeded(conn)
    assert facts.planner_turns(conn, [seeded.session]) == [
        (at(0), at(60)), (at(600), at(660))], (
        "the nine minutes the question waited for the owner are in no turn")


def _refused(conn, session, tool) -> None:
    conn.execute(
        "INSERT INTO events (component, kind, payload) VALUES ('planner.tools',"
        " 'planner.tool_refused', %s::jsonb)",
        (json.dumps({"tool": tool, "session": session, "problems": ["x"]}),))
    conn.commit()


def test_the_planners_notices_retries_and_refused_filing_calls_are_counted(conn):
    """The two counts the Planner's harness makes countable — the nudge after a
    plain reply and the request sent once more — and the share of its filing
    calls the board refused, read from the session's rows and the refusal
    events, of these sessions only."""
    project = make_project(conn, "bd-numbers")
    session = make_session(conn, project)
    other = make_session(conn, project, "another plan")
    planner_event(conn, session, 1, "user", {"content": "the order"}, at(0))
    planner_event(conn, session, 2, "assistant", {"content": "done?"}, at(1))
    planner_event(conn, session, 3, "notice", {"content": "You ended without a tool"
                                                          " call.",
                                                "cause": "no_tool_call"}, at(2))
    planner_event(conn, session, 4, "notice", {"content": "the model's reply could"
                                                          " not be read",
                                                "cause": "retried"}, at(3))
    planner_event(conn, session, 5, "notice", {"content": "12 steps ended this turn"},
                  at(4))
    for seq, name in enumerate(("create_plan", "create_task", "create_task",
                                "update_parked_task", "board_status"), 6):
        planner_event(conn, session, seq, "tool_call",
                      {"id": f"call_{seq}_0", "name": name, "arguments": {}}, at(seq))
    planner_event(conn, other, 1, "tool_call",
                  {"id": "call_1_0", "name": "create_task", "arguments": {}}, at(1))
    _refused(conn, session, "create_task")
    _refused(conn, session, "create_plan")
    _refused(conn, session, "read_file")
    _refused(conn, other, "create_task")

    assert facts.planner_numbers(conn, [session]) == {
        "plain_reply_notices": 1, "retried_replies": 1, "filing_calls": 4,
        "refused_filing_calls": 2, "refused_share": 0.5}
    assert facts.planner_numbers(conn, []) == {
        "plain_reply_notices": 0, "retried_replies": 0, "filing_calls": 0,
        "refused_filing_calls": 0, "refused_share": None}


def _filing(conn, session, seq, name, arguments, result) -> None:
    """One filing call of the Planner and the result that answered it, as the
    Planner's harness records both."""
    call = f"call_{seq}_0"
    planner_event(conn, session, seq, "tool_call",
                  {"id": call, "name": name, "arguments": arguments}, at(seq))
    planner_event(conn, session, seq + 1, "tool_result",
                  {"id": call, "content": result}, at(seq + 1))


class FiledForARule:
    """The Planner's filings of one plan whose order replaces a rule.

    It filed Task A as a `change`; then a plan with B (no type: a feature),
    C (a `change`) and D (a docs Task); then updated B to a `change`, so B's
    type now is `change` and its first was not. Task E sits in the session
    with no filing call that created it. A refused call and a duplicate
    created nothing.
    """

    def __init__(self, conn, slug="bd-first"):
        self.project = make_project(conn, slug)
        self.session = s = make_session(conn, self.project)
        self.a = make_task(conn, self.project, s, "done", task_type="change")
        self.b = make_task(conn, self.project, s, "done", task_type="change")
        self.c = make_task(conn, self.project, s, "failed", task_type="change")
        self.d = make_task(conn, self.project, s, "done")
        self.e = make_task(conn, self.project, s, "done")
        planner_event(conn, s, 1, "user", {"content": "the order"}, at(0))
        _filing(conn, s, 2, "create_task", {"title": "x", "type": "feature"},
                "error: the board refused the Task")
        _filing(conn, s, 4, "create_task", {"title": "a", "type": "change"},
                f"Task {self.a} created in project {slug} — it stays parked.")
        _filing(conn, s, 6, "create_plan", {"project": slug, "tasks": [
            {"ref": "b", "title": "b"},
            {"ref": " c ", "title": "c", "type": "change"},
            {"ref": "d", "kind": "docs", "title": "d"}]},
            json.dumps({"project": slug, "created": {"b": self.b, "c": self.c,
                                                      "d": self.d},
                        "blocking": []}))
        _filing(conn, s, 8, "update_parked_task", {"task": self.b, "type": "change"},
                f"Task {self.b} updated in project {slug} — it stays parked.")
        _filing(conn, s, 10, "create_task",
                {"title": "a", "type": "feature", "planner_key": "k"},
                f"Task {self.a} already exists in project {slug} — it was filed"
                f" for planner_key 'k', so this call created nothing.")


def test_the_type_of_a_tasks_first_filing_is_read_from_the_call_that_created_it(conn):
    """The type a Task has now may come from a later update; the type of its
    first filing is the one the call that created it gave, and only that call
    records it."""
    filed = FiledForARule(conn)
    other = make_session(conn, filed.project, "another plan")
    _filing(conn, other, 1, "create_task", {"title": "e", "type": "change"},
            f"Task {filed.e} created in project bd-first — it stays parked.")
    types = facts.first_types(conn, [filed.session])
    assert types == {filed.a: "change", filed.b: "feature", filed.c: "change",
                     filed.d: "docs"}
    tasks = facts.tasks_of(conn, [filed.session])
    assert facts.first_filing(tasks, types) == {
        "tasks": 3, "change": 2, "not_recorded": 1, "share": 0.6667}
    assert facts.first_types(conn, []) == {}
    assert facts.first_filing([], {}) == {"tasks": 0, "change": 0,
                                          "not_recorded": 0, "share": None}


def test_the_suite_marks_the_waves_whose_order_replaces_a_rule():
    marked = {(project.key, wave.number) for project in STANDING.projects
              for wave in project.waves if wave.replaces_rule}
    assert marked == {("zins", 2), ("abgleich", 2), ("termine", 2)}


def test_the_first_filing_of_a_rule_replacing_wave_is_in_the_report(conn, tmp_path):
    seeded = Seeded(conn)
    run = a_run(tmp_path, seeded)
    filed = FiledForARule(conn, "bd-zins-w2")
    actions.append(run.actions, kind="order", project="zins", wave=2,
                   session=filed.session, at=BASE.timestamp() + 6000)
    arm = facts.arm_document(conn, run, STANDING, PRICES)
    plans = {(plan["project"], plan["wave"]): plan for plan in arm["plans"]}
    assert plans[("zins", 2)]["first_filing"] == {
        "tasks": 3, "change": 2, "not_recorded": 1, "share": 0.6667}
    assert plans[("zins", 1)]["first_filing"] is None, "wave 1 replaces no rule"
    assert arm["totals"]["first_filing"] == {
        "tasks": 3, "change": 2, "not_recorded": 1, "share": 0.6667}
    text = report.run_markdown(report.run_document(
        STANDING, [arm], generated_at="2026-12-17T12:00:00Z"))
    assert "| Code Tasks filed | Filed as `change` | Not recorded | Share |" in text
    assert "| zins | 2 | 3 | 2 | 1 | 67 % |" in text
    assert "| **all** |  | 3 | 2 | 1 | 67 % |" in text


def test_the_mutation_score_is_read_where_the_scheduler_records_it(conn):
    seeded = Seeded(conn)
    other = make_task(conn, seeded.project, seeded.session)
    gate_event(conn, other, "gate.mutation", run=4, killed=1, survived=3, score=25.0)
    gate_event(conn, other, "gate.mutation", run=4, killed=4, survived=0, score=100.0)
    found = facts.mutation(conn, [seeded.a, seeded.b, other])
    assert found["scored_tasks"] == 2, "a Task's last measurement counts"
    assert found["median"] == 85.0 and found["lowest"] == 70.0 and found["below_80"] == 1
    # The Mutation Worker ran in none of these Tasks.
    assert found["mutation_worker"] == {
        "tasks": 0, "appended_in": 0, "median_before": None, "median_after": None,
        "tokens_in_per_task": None, "tokens_out_per_task": None}
    assert facts.mutation(conn, [])["scored_tasks"] == 0


def test_the_mutation_worker_is_read_from_its_attempts(conn):
    """The score before and after it, and its tokens per Task, from the
    evidence the Scheduler writes on its attempts — a refused one included."""
    seeded = Seeded(conn)
    third = make_task(conn, seeded.project, seeded.session)
    before = {"run": 10, "killed": 6, "survived": 4, "score": 60.0}
    make_attempt(conn, seeded.a, None, start=900, seconds=30, tokens_in=4_000,
                 tokens_out=400, attempt_no=1, evidence=json.dumps({"strengthen": {
                     "before": before, "added": ["tests.t::a"], "files": ["tests/t.py"],
                     "after": {"run": 10, "killed": 9, "survived": 1, "score": 90.0},
                     "killed": 3, "left": 1}}))
    # Refused: nothing appended, its score after is the one before.
    make_attempt(conn, seeded.b, None, start=900, seconds=30, tokens_in=2_000,
                 tokens_out=200, outcome="fail", reason="mutants: tests.t::b passes",
                 attempt_no=1, evidence=json.dumps({"strengthen": {
                     "before": {"run": 4, "killed": 3, "survived": 1, "score": 75.0}}}))
    make_attempt(conn, third, None, start=900, seconds=30, tokens_in=6_000,
                 tokens_out=600, attempt_no=1, evidence=json.dumps({"strengthen": {
                     "before": {"run": 5, "killed": 4, "survived": 1, "score": 80.0},
                     "added": []}}))

    found = facts.mutation_worker(conn, [seeded.a, seeded.b, third])

    assert found == {"tasks": 3, "appended_in": 1, "median_before": 75.0,
                     "median_after": 80.0, "tokens_in_per_task": 4_000,
                     "tokens_out_per_task": 400}
    assert facts.mutation(conn, [seeded.a, seeded.b, third])["mutation_worker"] == found
    words = facts.later([], found)["mutation_worker"]["value"]
    assert words == ("it ran in 3 Tasks and appended tests in 1; the median score was"
                     " 75 % before it and 80 % after it; it spent 4000 input and 400"
                     " output tokens per Task")
    assert facts.later([], facts.mutation_worker(conn, []))["mutation_worker"][
        "value"] == "it ran in no Task"
    # The Worker's attempt names no Stage: it is not counted as the Holdout's.
    assert all(not row["holdout"] for row in facts.attempts_of(conn, [third]))


def test_the_holdout_suite_is_read_from_its_attempts(conn):
    seeded = Seeded(conn)
    make_attempt(conn, seeded.a, None, start=1500, seconds=60, tokens_in=9_000,
                 evidence=json.dumps({"holdout": True}), tests_total=6, tests_failed=2,
                 attempt_no=9)
    rows = facts.attempts_of(conn, [seeded.a])
    held = [row for row in rows if row["holdout"]]
    assert len(held) == 1 and held[0]["profile"] == "holdout"
    found = facts.holdout(rows)
    assert found == {"runs": 1, "tasks": 1, "with_failing_tests": 1,
                     "tokens_in": 9_000, "seconds": 60.0}
    # The Holdout Suite's Worker is no Stage's Worker: it is not in the waste.
    assert facts.waste(rows)["attempts"] == 3
    assert facts.holdout(facts.attempts_of(conn, [seeded.b]))["runs"] == 0


def test_documentation_and_the_architecture_model_are_read_per_project(conn):
    off = make_project(conn, "bd-zins")
    on = make_project(conn, "big", docs_enabled=True, architecture_enabled=True,
                      architecture_path="docs/architecture/workspace.dsl")
    for path, status in (("docs/a.md", "fresh"), ("docs/b.md", "stale"),
                         ("docs/c.md", "stale")):
        conn.execute("INSERT INTO doc_units (project_id, path, status, stamp)"
                     " VALUES (%s, %s, %s, 'x')", (on, path, status))
    for status in ("invalid", "valid"):
        conn.execute("INSERT INTO architecture_snapshots (project_id, commit_sha,"
                     " dsl_sha256, status) VALUES (%s, 'c', 'd', %s)", (on, status))
    conn.commit()
    found = facts.documentation(conn, ["bd-zins", "big", "missing"])
    assert found["bd-zins"] == {
        "documentation": "off for this project",
        "architecture_model": "off for this project"}
    assert found["big"] == {
        "documentation": {"units": 3, "fresh": 1, "stale": 2},
        "architecture_model": {"latest_snapshot": "valid"}}
    assert "missing" not in found and off


def test_where_a_contradicted_test_was_named_is_found_in_the_queues_own_text(conn):
    seeded = Seeded(conn)
    name = "test_close_books_result_to_equity"
    assert facts.named(conn, [seeded.session], [seeded.a, seeded.b], name) == []
    planner_event(conn, seeded.session, 6, "question",
                  {"id": "call_2_0", "arguments": {"questions": [
                      {"question": f"Die Kriterien widersprechen {name}."}]}}, at(700))
    conn.execute("UPDATE attempts SET failure_report = %s WHERE task_id = %s",
                 (f"matrix: tests/test_periods.py::{name} was changed", seeded.b))
    conn.commit()
    assert facts.named(conn, [seeded.session], [seeded.a, seeded.b], name) == [
        "the Planner (session event 6)", f"a Failure Report of Task {seeded.b}"]


def test_proof_run_refusals_are_counted_from_the_reasons_the_queue_records():
    """An implementation attempt the gate `proof-run` refused, read by the
    gate's name in front of its reason — the name the Scheduler writes, and
    the sentences its own function gives."""
    from agentctl import matrix

    assert facts.PROOF_RUN_GATE == matrix.PROOF_GATE
    retired = {"tests": [{"test": "tests.t::a", "how": "removed",
                          "definition": "tests.t::a"}]}
    plain = {"tests.t::a": {"outcome": "passed"}}
    said = matrix.proof_problems(matrix.proof_entries(retired, plain), plain)
    assert said == ["tests.t::a still passes unchanged on the new implementation —"
                    " keep it as it was"]
    reason = f"{matrix.PROOF_GATE}: {said[0]}"
    rows = [attempt("fail", reason, stage="implementation", tokens_in=4000, task=1),
            attempt("fail", reason, stage="implementation", tokens_in=6000, task=2,
                    epoch=1),
            # The same Task, requeued and refused again: a second refusal.
            attempt("fail", reason, stage="implementation", tokens_in=5000, task=2,
                    epoch=2),
            attempt("fail", "green: 2 failures, 0 errors", stage="implementation"),
            attempt("fail", "matrix: tests.t::a was changed"),
            attempt("pass", None, stage="implementation")]

    assert facts.proof_run_refusals(rows) == {"refusals": 3, "tasks": 2,
                                              "tokens_in": 15_000}
    assert facts.proof_run_refusals([]) == {"refusals": 0, "tasks": 0, "tokens_in": 0}
    counted = facts.later(rows)["proof_run_refusals"]
    assert counted == {"what": "proof-run refusals",
                       "value": "3 refusals in 2 Tasks, 15000 input tokens in the"
                                " implementation attempts they ended"}
    assert facts.later([])["proof_run_refusals"]["value"].startswith("0 refusals in 0 Tasks")
    # Nothing else of what a later version records is filled by it.
    assert all(entry["value"] == facts.NOT_RECORDED
               for key, entry in facts.later(rows).items() if key != "proof_run_refusals")


def _planned_lists(planned_and_built=((), ()), built_not_planned=((), ()),
                   planned_not_built=((), ())) -> dict:
    def one(pair):
        return {"elements": list(pair[0]), "relationships": list(pair[1])}
    return {"planned_and_built": one(planned_and_built),
            "built_not_planned": one(built_not_planned),
            "planned_not_built": one(planned_not_built)}


def test_planned_against_built_is_read_from_the_model_workers_attempts(conn):
    """Each Task's last Model Worker attempt keeps the three lists; the report
    counts the Tasks and what each list holds, elements and relationships
    together."""
    seeded = Seeded(conn)
    third = make_task(conn, seeded.project, seeded.session)
    # Refused first, then passed: the Task's last lists count.
    make_attempt(conn, seeded.a, None, start=900, seconds=30, outcome="fail",
                 reason="model-additive: x", attempt_no=1, evidence=json.dumps({
                     "model": {"updated": False, "planned": _planned_lists(
                         planned_not_built=(["Calc"], ["Web -> Calc"]))}}))
    make_attempt(conn, seeded.a, None, start=960, seconds=30, attempt_no=2,
                 evidence=json.dumps({"model": {"updated": True, "planned": _planned_lists(
                     planned_and_built=(["Calc"], ["Web -> Calc"]),
                     built_not_planned=(["Cache"], []))}}))
    make_attempt(conn, third, None, start=900, seconds=30, attempt_no=1,
                 evidence=json.dumps({"model": {"updated": False, "planned": _planned_lists(
                     planned_not_built=(["Audit"], []))}}))

    found = facts.planned_against_built(conn, [seeded.a, seeded.b, third])

    assert found == {"tasks": 2, "planned_and_built": 2, "built_not_planned": 1,
                     "planned_not_built": 1}
    words = facts.later([], None, found)["planned_against_built"]["value"]
    assert words == ("the Model Worker kept the lists in 2 Tasks: 2 planned and built,"
                     " 1 built but not planned, 1 planned but not built, elements and"
                     " relationships together")
    assert facts.later([], None, facts.planned_against_built(conn, []))[
        "planned_against_built"]["value"] == "the Model Worker kept no lists"


def test_the_measures_documentation_says_every_later_place_is_filled_when_a_run_is_reported():
    """`docs/BENCH.md` says where each place `facts.later` keeps is filled from:
    given nothing to read, five places say "not recorded by this version", and
    a run's report fills each of them from the queue — the hints from the
    Tasks, the Mutation Worker, planned against built, the docs Worker and the
    Model Worker from their attempts — so the document names no measure as
    left to a later version, and the proof run's refusals stand among the
    measures."""
    text = (ROOT / "docs" / "BENCH.md").read_text(encoding="utf-8")
    start = text.index("(`facts.later`)")
    paragraph = text[text.rindex("\n\n", 0, start):text.index("\n\n", start)]
    unrecorded = [entry for entry in facts.later([]).values()
                  if entry["value"] == facts.NOT_RECORDED]
    assert len(unrecorded) == 5
    assert "Two measures" not in paragraph
    for named in ("Mutation Worker", "planned against built", "docs Worker",
                  "Model Worker"):
        assert named in paragraph, named
    assert "proof-run" not in paragraph
    assert "| Proof-run refusals:" in text


def test_the_two_workers_outside_the_plan_are_known_by_the_marks_the_scheduler_writes():
    from agentctl import carry
    assert facts.OUTSIDE_WORKERS == {
        "docs_worker": ("docs", carry.DOCS_PROFILE, carry.DOCS_REFRESH),
        "model_worker": ("model", carry.MODEL_PROFILE, carry.MODEL_KIND)}


def _outside_attempts(conn, seeded) -> int:
    """Task A ran a docs Worker refused once and then passed, and a Model
    Worker that passed; a third Task ran a Model Worker that ended in an
    infrastructure failure on a model without a price, and a Mutation Worker,
    which is neither. Returns the third Task."""
    third = make_task(conn, seeded.project, seeded.session)
    make_attempt(conn, seeded.a, None, start=1400, seconds=20, outcome="fail",
                 reason="paths: src/a.py is not yours", tokens_in=3_000,
                 tokens_out=300, attempt_no=1,
                 evidence=json.dumps({"docs": {"units": ["docs/a.md"]}}))
    make_attempt(conn, seeded.a, None, start=1420, seconds=30, tokens_in=5_000,
                 tokens_out=500, attempt_no=2, evidence=json.dumps({"docs": {
                     "units": ["docs/a.md"], "refreshed": ["docs/a.md"],
                     "written": []}}))
    make_attempt(conn, seeded.a, None, start=1380, seconds=10, tokens_in=2_000,
                 tokens_out=200, attempt_no=1, model="strong",
                 evidence=json.dumps({"model": {"updated": True,
                                                "planned": _planned_lists()}}))
    make_attempt(conn, third, None, start=900, seconds=40, tokens_in=1_000,
                 tokens_out=100, attempt_no=1, model="unpriced-model",
                 outcome="infra_error", reason="infra: the endpoint answered 500",
                 evidence=json.dumps({"model": {"updated": False,
                                                "planned": _planned_lists()}}))
    make_attempt(conn, third, None, start=960, seconds=30, tokens_in=7_000,
                 tokens_out=700, attempt_no=1, evidence=json.dumps({"strengthen": {
                     "before": {"run": 4, "killed": 3, "survived": 1, "score": 75.0}}}))
    return third


def test_the_docs_worker_and_the_model_worker_are_read_from_their_attempts(conn):
    """Both run outside the plan, so their attempts name no Stage and no
    Worker; their evidence says whose they are. Each one's figure: its attempts
    passed and failed, their tokens, seconds and money at the price list's
    prices, in all and per Task — and a model without a price is named, never
    counted as 0."""
    seeded = Seeded(conn)
    third = _outside_attempts(conn, seeded)

    found = facts.docs_and_model_workers(conn, [seeded.a, seeded.b, third], PRICES)

    docs = found["docs_worker"]
    assert (docs["profile"], docs["tasks"], docs["attempts"], docs["passed"],
            docs["failed"]) == ("docwriter", 1, 2, 1, 1)
    assert (docs["tokens_in"], docs["tokens_out"], docs["seconds"]) == (8_000, 800, 50.0)
    # 8,000 input tokens at 1 USD and 800 output tokens at 2 USD per million.
    assert docs["usd"] == 0.0096 and docs["unpriced"] == []
    assert docs["by_task"] == [{
        "task": seeded.a, "project": "bd-zins", "attempts": 2, "passed": 1,
        "failed": 1, "tokens_in": 8_000, "tokens_out": 800, "seconds": 50.0,
        "usd": 0.0096, "unpriced": []}]
    model = found["model_worker"]
    assert (model["profile"], model["tasks"], model["attempts"], model["passed"],
            model["failed"]) == ("modelwriter", 2, 2, 1, 1)
    assert (model["tokens_in"], model["tokens_out"], model["seconds"]) == (3_000, 300, 50.0)
    assert model["usd"] == 0.024 and model["unpriced"] == ["unpriced-model"]
    assert [(entry["task"], entry["passed"], entry["failed"], entry["usd"],
             entry["unpriced"]) for entry in model["by_task"]] == [
        (seeded.a, 1, 0, 0.024, []), (third, 0, 1, 0.0, ["unpriced-model"])]

    later = facts.later([], None, None, found)
    assert later["docs_worker_in_code_tasks"]["value"] == (
        "it ran in 1 Task: 2 attempts, 1 passed and 1 failed; 8000 input and 800"
        " output tokens; 50 s; 0.0096 USD")
    assert later["model_worker"]["value"] == (
        "it ran in 2 Tasks: 2 attempts, 1 passed and 1 failed; 3000 input and 300"
        " output tokens; 50 s; 0.0240 USD and not priced: `unpriced-model`")
    assert facts.spent_words(model["by_task"][1]) == (
        "1 attempt, 0 passed and 1 failed; 1000 input and 100 output tokens; 40 s;"
        " not priced: `unpriced-model`")
    nothing = facts.docs_and_model_workers(conn, [], PRICES)
    assert facts.later([], None, None, nothing)["model_worker"]["value"] == (
        "it ran in no Task")
    assert nothing["docs_worker"]["by_task"] == []

    # In the table of limits they stand under their own profiles, and the
    # Mutation Worker, which names no Stage either, under none.
    rows = facts.attempts_of(conn, [seeded.a, third])
    named = sorted({(row["profile"], row["stage"]) for row in rows
                    if row["profile"] in ("docwriter", "modelwriter", "unknown")})
    assert named == [("docwriter", "docs-refresh"), ("modelwriter", "architecture"),
                     ("unknown", "other")]
    table, _totals = facts.limits(rows)
    docwriter = next(row for row in table if row["profile"] == "docwriter")
    assert (docwriter["attempts"], docwriter["passing"]) == (2, 1)


def test_what_a_later_version_records_has_its_place_and_says_so_today():
    later = facts.later()
    assert set(later) == {"proof_run_refusals", "mutation_worker", "model_worker",
                          "docs_worker_in_code_tasks", "planned_against_built",
                          "specification_problem_hints"}
    assert all(entry["value"] == "not recorded by this version"
               for entry in later.values())
    assert all(set(entry) == {"what", "value"} and entry["what"]
               for entry in later.values()), "each names its measure in words"


# --- the whole report -----------------------------------------------------------------------


def a_run(tmp_path, seeded) -> record.Run:
    run = record.create(
        tmp_path, run_id="cp1", suite="standing",
        arm={"name": "all-cheap", "kind": "squad", "shape": "all-cheap"},
        projects={project.key: {"slug": f"bd-{project.key}", "owner": "bench",
                                "repo": f"bd-{project.key}"}
                  for project in STANDING.projects},
        clock=lambda: BASE.timestamp())
    for seconds, kind, fields in (
            (0, "order", {}), (600, "answer", {}), (700, "yes", {}), (900, "go", {}),
            (1500, "merge", {"task": seeded.a, "pull": 1}),
            (4900, "requeue", {"task": seeded.b}),
            (5400, "carry-failure", {"task": seeded.b,
                                     "via": "harness: the product has no re-plan"}),
            (5500, "cancel-plan", {"detail": {"gave_up": True,
                                              "cause": "budget: max_turns"}})):
        actions.append(run.actions, kind=kind, project="zins", wave=1,
                       session=seeded.session, at=BASE.timestamp() + seconds, **fields)
    run.grades.mkdir()
    (run.grades / "zins-w1.json").write_text(json.dumps(
        {"project": "zins", "wave": 1, "points": 40, "max_points": 66,
         "passed": False, "refusals": {}, "seed_tests": None, "note": ""}))
    run.money.write_text(json.dumps({"steps": [{
        "name": "checkpoint-1", "go": {"by": "Thomas", "at": "2026-12-17T08:00:00Z",
                                       "note": ""},
        "caps": {"openrouter": "8"}, "sources": {"openrouter": ["key"]},
        "opened_at": "2026-12-17T08:59:00Z", "before": {"openrouter": "1.00"},
        "after": {"openrouter": "1.90"}, "spent": {"openrouter": "0.90"},
        "closed_at": "2026-12-17T11:00:00Z", "stopped": None, "refused": [],
        "paused": []}]}))
    return run


def test_one_arms_document_holds_every_measure_of_the_plan(conn, tmp_path):
    seeded = Seeded(conn)
    run = a_run(tmp_path, seeded)
    arm = facts.arm_document(conn, run, STANDING, PRICES)
    assert arm["run"] == "cp1" and arm["arm"]["name"] == "all-cheap"
    assert arm["policy"] == run.doc["policy"]
    plan = next(plan for plan in arm["plans"]
                if (plan["project"], plan["wave"]) == ("zins", 1))
    assert plan["ordered"] is True
    assert plan["hidden"] == {"points": 40, "max_points": 66}
    assert plan["baseline"] == [66, 66]
    assert plan["tasks"] == {"filed": 2, "merged": 1, "failed": 1, "cancelled": 0,
                             "open": 0}
    owner = plan["owner"]
    assert (owner["decisions"], owner["overhead"], owner["answers"]) == (7, 1, 1)
    # order, yes, go + one merge + two for each of the two failed executions.
    assert owner["target_decisions"] == 3 + 1 + 2 * 2
    assert owner["decisions_against_target"] == 6 and owner["owners_commits"] == 0
    assert (owner["against_target"], owner["difference"]) == ("under", -2)
    assert owner["gave_up"] == ["budget: max_turns"]
    assert plan["waste"]["share_tokens"] == 0.8
    assert [row["cause"] for row in plan["failures"]] == ["budget: max_turns", "matrix"]
    assert plan["cost"]["tasks"]["usd"] == 0.201 and plan["cost"]["planner"]["usd"] == 0.56
    assert plan["cost"]["usd"] == 0.761
    # The Planner's own numbers: this plan's Planner filed nothing through a
    # door that counts and was never nudged or retried.
    assert plan["planner"] == {"plain_reply_notices": 0, "retried_replies": 0,
                               "filing_calls": 0, "refused_filing_calls": 0,
                               "refused_share": None}
    time = plan["time"]
    assert time["worker_seconds"] == 1000.0
    # Two Planner turns of 60 s; one execution from 1000 to 1400 with another
    # inside it; the requeued one from 5000 to 5300.
    assert time["wall_seconds_without_owner"] == 60 + 60 + 400 + 300
    assert time["wall_seconds"] == 5500.0
    untouched = next(plan for plan in arm["plans"]
                     if (plan["project"], plan["wave"]) == ("abgleich", 1))
    assert untouched["ordered"] is False and untouched["hidden"] is None
    totals = arm["totals"]
    assert totals["hidden"]["1"] == {"points": 40, "max_points": 268, "graded": 1,
                                     "plans": 5}
    # The Wave the suite gained after the baseline run is in no total that
    # stands beside the baseline: 221, not 223.
    assert totals["hidden"]["2"] == {"points": 0, "max_points": 221, "graded": 0,
                                     "plans": 4}
    added = next(plan for plan in arm["plans"]
                 if (plan["project"], plan["wave"]) == ("ledger-refactor", 2))
    assert added["in_baseline"] is False and added["max_points"] == 2
    assert totals["time"] == {"worker_seconds": 1000.0, "wall_seconds": 5500.0,
                              "wall_seconds_without_owner": 820.0}
    assert totals["owner"]["decisions"] == 7 and totals["owner"]["overhead"] == 1
    assert totals["planner"]["refused_share"] is None
    assert totals["tasks"]["merged"] == 1
    assert totals["crashes"] == {"attempts": 1, "tokens_in": 40_000}
    assert totals["limits_totals"]["ended_max_turns"] == 2
    assert totals["cost_per_delivered_task"] == 0.761
    assert totals["worker_seconds_per_delivered_task"] == 1000.0
    assert arm["mutation"]["scored_tasks"] == 1
    assert arm["money"][0]["go"]["by"] == "Thomas"
    assert arm["configuration"] == {
        "planner": ["strong"], "implementer-small": ["cheap"], "testwriter": ["cheap"]}
    json.dumps(arm), "the document is plain JSON"


def test_the_report_names_every_measure_beside_the_baseline(conn, tmp_path):
    seeded = Seeded(conn)
    run = a_run(tmp_path, seeded)
    doc = report.run_document(STANDING, [facts.arm_document(conn, run, STANDING,
                                                            PRICES)],
                              generated_at="2026-12-17T12:00:00Z")
    text = report.run_markdown(doc)
    for heading in (
            "## Known unequal conditions", "## Hidden checks", "## Expected Refusals",
            "## Owner actions", "## Cost and tokens", "## Time", "## Waste",
            "## Cost and time per delivered Task",
            "## Turns and seconds of passing attempts", "## Attempts refused for a crash",
            "## Proof-run refusals", "## Mutation score",
            "## Documentation and the Architecture Model", "## Planned against built",
            '## "Possible Specification problem" hints', "## Holdout Suite",
            "## Blind review", "## Money", "## Samples", "## The Planner"):
        assert heading in text, heading
    lines = text.splitlines()
    # The policy, by name and hash.
    assert any("OWNER-POLICY.md" in line and run.doc["policy"]["sha256"] in line
               for line in lines)
    # The baseline of 2026-12-14 beside the run.
    assert "268 of 268" in text and "128 of 221" in text
    assert "142" in text and "about 53" in text and "67 %" in text
    assert "23 attempts" in text and "102 of 175" in text
    # The run's own numbers.
    assert "| zins | 1 | 40 of 66 | 66 of 66 |" in text
    assert "80 %" in text and "target: at most 25 %" in text
    # The target as it is written, the plan against it, and no id of a decision.
    assert "| zins | 1 | 6 | 8 (3 + 1 + 2 × 2) | under by 2 | 0 | 1 | 1 |" in text
    assert "3 + N, and 1 owner's commit" in text
    assert "| **all projects of the baseline** | 2 | 0 of 221 (0 of 4 graded) |" in text
    assert "| ledger-refactor | 2 | not run | — | — |" in text
    import re
    assert not re.search(r"\(D\d+\)|\bD\d{1,2}\b", text), "no id of a decision"
    assert "Money Guard" in text and "money guard" not in text
    assert "| `budget: max_turns` | 2 | 120000 |" in text
    assert "| `testwriter` | `cheap` | 4 | 1 |" in text
    assert "carry-failure" in text and "filed as a defect" in text
    assert "Thomas" in text and "cap 8 USD" in text
    # The proof run's refusals, the hints, the Mutation Worker, planned against
    # built and the docs Worker and the Model Worker are recorded.
    assert "not recorded by this version" not in text
    assert "- what the docs Worker cost inside code Tasks: it ran in no Task." in text
    assert "- what the Model Worker cost: it ran in no Task." in text
    assert ": the Model Worker kept no lists." in text
    assert ("- the mutation score before and after the mutation Worker, and its"
            " tokens: it ran in no Task." in text)
    # The proof run's refusals are recorded by this version, per run.
    assert ("- " in text and "0 refusals in 0 Tasks, 0 input tokens in the"
            " implementation attempts they ended." in text)
    assert "nobody answers questions" in text and "no turn limit" in text
    assert "One run per Arm is one sample" in text
    assert "no Claude Code Arm in this report" in text


def test_the_report_shows_every_attempt_of_the_two_workers_by_its_task(conn, tmp_path):
    """One passing `docwriter` attempt and one passing `modelwriter` attempt
    of a Task can be read from `report.json` and `report.md`: under their
    profiles in the table of limits, and in the figure of each Worker, in all
    and per Task."""
    seeded = Seeded(conn)
    third = _outside_attempts(conn, seeded)
    run = a_run(tmp_path, seeded)
    arm = facts.arm_document(conn, run, STANDING, PRICES)

    workers = arm["docs_and_model_workers"]
    assert [(entry["task"], entry["passed"]) for entry in
            workers["docs_worker"]["by_task"]] == [(seeded.a, 1)]
    assert [(entry["task"], entry["passed"], entry["failed"]) for entry in
            workers["model_worker"]["by_task"]] == [(seeded.a, 1, 0), (third, 0, 1)]
    assert arm["configuration"]["docwriter"] == ["cheap"]
    assert arm["configuration"]["modelwriter"] == ["strong", "unpriced-model"]
    # The Mutation Worker's attempt names no Stage and no Worker either, and
    # its evidence names neither of the two: it stays where it was.
    assert arm["configuration"]["unknown"] == ["cheap"]
    assert arm["later"]["model_worker"]["value"].startswith(
        "it ran in 2 Tasks: 2 attempts, 1 passed and 1 failed;")
    json.dumps(arm)

    text = report.run_markdown(report.run_document(
        STANDING, [arm], generated_at="2026-12-17T12:00:00Z"))
    assert "| `docwriter` | `cheap` | 2 | 1 |" in text
    assert "| `modelwriter` | `strong` | 1 | 1 |" in text
    assert "| `modelwriter` | `unpriced-model` | 1 | 0 |" in text
    section = text.split("## Documentation and the Architecture Model")[1].split(
        "\n## ")[0]
    assert ("  - what the docs Worker cost inside code Tasks: it ran in 1 Task:"
            " 2 attempts, 1 passed and 1 failed; 8000 input and 800 output tokens;"
            " 50 s; 0.0096 USD.") in section
    assert (f"    - Task {seeded.a} (`bd-zins`): 2 attempts, 1 passed and 1 failed;"
            " 8000 input and 800 output tokens; 50 s; 0.0096 USD.") in section
    assert (f"    - Task {seeded.a} (`bd-zins`): 1 attempt, 1 passed and 0 failed;"
            " 2000 input and 200 output tokens; 10 s; 0.0240 USD.") in section
    assert (f"    - Task {third} (`bd-zins`): 1 attempt, 0 passed and 1 failed;"
            " 1000 input and 100 output tokens; 40 s; not priced:"
            " `unpriced-model`.") in section


def test_a_report_of_an_older_document_has_no_task_lines_for_the_two_workers():
    """A document written before the figures existed still reads: the two
    places say what it held, and no Task is listed under them."""
    arm = {"later": facts.later([]), "documentation": {}}
    assert report._outside_worker_lines(arm) == [
        "  - what the docs Worker cost inside code Tasks: not recorded by this version.",
        "  - what the Model Worker cost: not recorded by this version."]


def test_two_arms_stand_side_by_side_with_the_ratio_to_claude_code(conn, tmp_path):
    seeded = Seeded(conn)
    squad = facts.arm_document(conn, a_run(tmp_path, seeded), STANDING, PRICES)
    other = record.create(
        tmp_path, run_id="cc1", suite="standing",
        arm={"name": "claude-code", "kind": "claude-code"},
        projects={project.key: {"slug": f"cc-{project.key}", "owner": "bench",
                                "repo": f"cc-{project.key}"}
                  for project in STANDING.projects},
        clock=lambda: BASE.timestamp())
    actions.append(other.actions, kind="order", project="zins", wave=1,
                   at=BASE.timestamp())
    other.claude_code.mkdir()
    (other.claude_code / "zins-w1.json").write_text(json.dumps(
        {"project": "zins", "wave": 1, "wall_s": 304.6, "reported_usd": 1.0657,
         "turns": 18, "subtype": "success", "final": "done"}))
    other.grades.mkdir()
    (other.grades / "zins-w1.json").write_text(json.dumps(
        {"project": "zins", "wave": 1, "points": 66, "max_points": 66,
         "passed": True, "refusals": {}, "seed_tests": None, "note": ""}))
    (other.claude_code / "termine-w1.json").write_text(json.dumps(
        {"project": "termine", "wave": 1, "wall_s": 1800.0, "reported_usd": 3.0,
         "estimated": True, "turns": None, "subtype": None, "final": ""}))
    actions.append(other.actions, kind="order", project="termine", wave=1,
                   at=BASE.timestamp())
    claude = facts.arm_document(None, other, STANDING, PRICES)
    cut = next(plan for plan in claude["plans"]
               if (plan["project"], plan["wave"]) == ("termine", 1))
    assert cut["cost"] == {"usd": 3.0, "estimated": True, "by_model": {}}
    plan = next(plan for plan in claude["plans"]
                if (plan["project"], plan["wave"]) == ("zins", 1))
    assert plan["cost"]["estimated"] is False
    assert plan["cost"]["usd"] == 1.0657 and plan["time"]["wall_seconds"] == 304.6
    assert plan["owner"]["decisions"] == 1 and plan["baseline"] == [66, 66]
    doc = report.run_document(STANDING, [squad, claude],
                              generated_at="2026-12-17T12:00:00Z")
    ratio = doc["comparison"]["all-cheap"]
    assert ratio["plans_both_ran"] == 1
    assert ratio["cost_ratio"] == round(0.761 / 1.0657, 2)
    assert ratio["time_ratio"] == round(820 / 304.6, 2)
    text = report.run_markdown(doc)
    assert "| zins | 1 | 40 of 66 | 66 of 66 | 66 of 66 |" in text
    assert "0.71 times" in text and "2.69 times" in text
    assert "| termine | 1 | 3.0000 (estimated) |" in text
    assert "1 sessions of it estimated" in text


def test_an_arm_that_was_run_twice_stands_twice_and_the_conditions_are_in_the_json(
        conn, tmp_path):
    seeded = Seeded(conn)
    arm = facts.arm_document(conn, a_run(tmp_path, seeded), STANDING, PRICES)
    again = {**arm, "run": "cp1-b"}
    doc = report.run_document(STANDING, [arm, again],
                              generated_at="2026-12-17T12:00:00Z")
    assert doc["labels"] == ["all-cheap (cp1)", "all-cheap (cp1-b)"]
    assert len(doc["unequal_conditions"]) == 2
    assert "nobody answers questions" in doc["unequal_conditions"][0]
    text = report.run_markdown(doc)
    assert "| zins | 1 | 40 of 66 | 40 of 66 | 66 of 66 |" in text
    assert "### all-cheap (cp1-b)" in text
    json.dumps(doc)


def test_the_blind_review_is_in_the_report_when_it_was_scored(conn, tmp_path):
    seeded = Seeded(conn)
    arm = facts.arm_document(conn, a_run(tmp_path, seeded), STANDING, PRICES)
    doc = report.run_document(
        STANDING, [arm], generated_at="2026-12-17T12:00:00Z",
        review={"max_points": 175, "arms": {"all-cheap": 110, "claude-code": 150},
                "projects": {"zins": {"all-cheap": 21, "claude-code": 33}},
                "prompt": "review-prompt.txt",
                "criteria": ["a", "b", "c", "d", "e", "f", "g"]})
    text = report.run_markdown(doc)
    assert "| all-cheap | 110 of 175 |" in text
    assert "review prompt `review-prompt.txt` (7 criteria, 1 to 5 each)" in text
    assert "not run for this report" not in text


# --- the money of a step, as the report says it ---------------------------------------------


def _step(**changes):
    step = {"name": "checkpoint-1",
            "go": {"by": "Thomas", "at": "2026-12-17T08:00:00Z", "note": ""},
            "caps": {"openrouter": "8"}, "sources": {"openrouter": ["key"]},
            "allowances": {"openrouter": "1.20"},
            "allowance_set": {"openrouter": "default: 15 % of the cap"},
            "opened_at": "2026-12-17T08:59:00Z", "before": {"openrouter": "1.00"},
            "after": {"openrouter": "5.00"}, "spent": {"openrouter": "4.00"},
            "closed_at": "2026-12-17T11:00:00Z", "stopped": None, "refused": [],
            "paused": []}
    step.update(changes)
    return step


def _money_text(*steps) -> str:
    doc = {"labels": ["all-cheap"], "arms": [{"money": list(steps)}]}
    return "\n".join(report._money_section(doc))


def test_the_report_names_each_steps_allowance_and_how_it_was_set():
    text = _money_text(_step())
    assert "allowance 1.20 USD for openrouter (default: 15 % of the cap)" in text
    assert "over its cap" not in text


def test_the_report_says_in_words_by_how_much_a_closed_step_overran_its_cap():
    """The first paid checkpoint: 8.0027 at the stop, 8.0458 at the close."""
    text = _money_text(_step(
        after={"openrouter": "9.0458"}, spent={"openrouter": "8.0458"},
        stopped={"provider": "openrouter", "spent": "8.0027", "cap": "8",
                 "allowance": "0", "at": "2026-12-17T10:40:00Z",
                 "when": "after-task"}))
    assert ("**Over its cap:** openrouter spent 8.0458 USD, 0.0458 USD more than its"
            " cap of 8 USD") in text
    assert "what was in flight when the step stopped" in text


def test_the_report_says_why_a_step_was_halted():
    """A halt for a figure that could not be read, and one for a provider's
    answer that the account has no money left, are told apart; a halt recorded
    before the second existed is the first."""
    empty = money.empty_reason("the last attempt of Task 256",
                               "infra: EndpointError: HTTP 400: Your credit balance"
                               " is too low")
    text = _money_text(_step(
        halts=[{"at": "2026-12-17T09:30:00Z", "reason": "HTTP 503",
                "resumed_at": "2026-12-17T09:40:00Z"}],
        halted={"at": "2026-12-17T10:10:00Z", "cause": money.EMPTY_CAUSE,
                "reason": empty}))
    assert ("Halted at 2026-12-17T09:30:00Z because a figure could not be read"
            " (HTTP 503); resumed at 2026-12-17T09:40:00Z.") in text
    assert ("Halted at 2026-12-17T10:10:00Z because a provider answered that the"
            " account has no money left (the last attempt of Task 256: infra:"
            " EndpointError: HTTP 400: Your credit balance is too low); the work that"
            " would start next could not succeed — top the account up, or raise the"
            " spent limit or wait until it resets, before `resume`; not resumed.") in text


def test_a_step_recorded_before_allowances_is_reported_without_one():
    step = _step()
    for name in ("allowances", "allowance_set"):
        step.pop(name)
    text = _money_text(step)
    assert "no allowance" in text


# --- what the cost columns say when they cannot add up -----------------------------------


def test_plans_whose_spans_cross_are_named_as_overlapping():
    spans = {("zins", 1): (at(0), at(100)), ("abgleich", 1): (at(50), at(200)),
             ("termine", 1): (at(300), at(400)), ("zins", 2): (at(400), at(500))}
    assert facts.overlapping(spans) == {
        ("zins", 1): [("abgleich", 1)], ("abgleich", 1): [("zins", 1)],
        ("termine", 1): [], ("zins", 2): []}, "touching ends do not overlap"


def _side_by_side(conn, tmp_path, prices=PRICES):
    """zins and abgleich, Wave 1, ordered at the same time, with readings of
    the provider's figure for both."""
    seeded = Seeded(conn)
    run = a_run(tmp_path, seeded)
    project = make_project(conn, "bd-abgleich")
    session = make_session(conn, project)
    planner_event(conn, session, 1, "user", {"content": "the order"}, at(10))
    planner_event(conn, session, 2, "assistant", {"content": "filed"}, at(400),
                  model="strong", tokens_in=1_000, tokens_out=100)
    actions.append(run.actions, kind="order", project="abgleich", wave=1,
                   session=session, at=BASE.timestamp() + 10)
    with run.usage.open("w") as out:
        for figure, project_key in (("1.00", "zins"), ("1.10", "abgleich"),
                                    ("1.60", "zins"), ("1.90", "abgleich")):
            out.write(json.dumps({"step": "checkpoint-1", "when": "after-task",
                                  "provider": "openrouter", "usage": figure,
                                  "project": project_key, "wave": 1}) + "\n")
    return run, facts.arm_document(conn, run, STANDING, prices)


def test_the_providers_figures_of_plans_that_ran_side_by_side_are_marked_overlapping(
        conn, tmp_path):
    _run, arm = _side_by_side(conn, tmp_path)
    plans = {(plan["project"], plan["wave"]): plan for plan in arm["plans"]}
    assert plans[("zins", 1)]["cost"]["overlaps"] == [["abgleich", 1]]
    assert plans[("abgleich", 1)]["cost"]["overlaps"] == [["zins", 1]]
    text = report.run_markdown(report.run_document(
        STANDING, [arm], generated_at="2026-12-17T12:00:00Z"))
    assert "openrouter 0.6000 (overlaps abgleich 1)" in text
    assert "openrouter 0.8000 (overlaps zins 1)" in text
    assert "are not added up" in text
    # The cost of the run is the step's own figure.
    assert ("The cost of the run, as the provider counts it, is each paid step's"
            " own figure") in text
    assert "Step `checkpoint-1`: openrouter 1.00 USD before, 1.90 USD after," \
           " 0.90 USD spent." in text


def test_a_model_without_a_price_reads_not_priced_and_never_0(conn, tmp_path):
    _run, arm = _side_by_side(conn, tmp_path, prices={})
    text = report.run_markdown(report.run_document(
        STANDING, [arm], generated_at="2026-12-17T12:00:00Z"))
    assert "| zins | 1 | not priced | not priced | not priced |" in text
    assert "| Workers | `cheap` | 5 | 200000 | 500 | not priced |" in text
    assert "0.0000 (not priced)" not in text


def test_aged_tool_results_and_warnings_before_a_stall_are_counted_from_the_events(
        conn, tmp_path):
    seeded = Seeded(conn)
    for task, kind, payload in ((seeded.a, "agent.aged", {"results": 3}),
                                (seeded.b, "agent.aged", {"results": 2}),
                                (seeded.b, "agent.warned", {"tool": "read_file"}),
                                (seeded.b, "agent.warned", {"tool": "read_file"})):
        conn.execute("INSERT INTO events (component, kind, task_id, payload)"
                     " VALUES ('agent', %s, %s, %s::jsonb)",
                     (kind, task, json.dumps(payload)))
    conn.commit()
    assert facts.agent_events(conn, [seeded.a, seeded.b]) == {
        "aged_results": 5, "aged_events": 2, "warned": 2}
    assert facts.agent_events(conn, []) == {"aged_results": 0, "aged_events": 0,
                                            "warned": 0}
    arm = facts.arm_document(conn, a_run(tmp_path, seeded), STANDING, PRICES)
    assert arm["totals"]["agent"] == {"aged_results": 5, "aged_events": 2,
                                      "warned": 2}
    text = report.run_markdown(report.run_document(
        STANDING, [arm], generated_at="2026-12-17T12:00:00Z"))
    assert ("- Tool results aged out of a Worker's context: 5, in 2 agings"
            " (`agent.aged`).") in text
    assert "- Warnings given before a stall: 2 (`agent.warned`)." in text


def test_a_stop_below_the_cap_is_not_said_to_be_at_the_cap():
    text = _money_text(_step(stopped={
        "provider": "openrouter", "spent": "6.80", "cap": "8", "allowance": "1.20",
        "at": "2026-12-17T10:40:00Z", "when": "interval"}))
    assert "stopped at the cap" not in text
    assert ("**stopped** with 6.80 USD spent of the cap of 8 USD for openrouter,"
            " the allowance of 1.20 USD kept for what was still in flight"
            " (interval, 2026-12-17T10:40:00Z)") in text


def test_a_stop_at_the_cap_is_said_to_be_at_the_cap():
    text = _money_text(_step(stopped={
        "provider": "openrouter", "spent": "8.0027", "cap": "8",
        "at": "2026-12-17T10:40:00Z", "when": "after-task"}))
    assert ("**stopped at the cap** of openrouter (8.0027 USD, after-task,"
            " 2026-12-17T10:40:00Z)") in text


def test_an_overrun_of_a_step_that_was_never_stopped_says_so():
    text = _money_text(_step(after={"openrouter": "9.10"},
                             spent={"openrouter": "8.10"}))
    assert "when the step stopped" not in text
    assert ("**Over its cap:** openrouter spent 8.10 USD, 0.10 USD more than its cap"
            " of 8 USD, and the step was never stopped: the figure passed the stop"
            " line between two readings, or after the last of them, and the close"
            " read it") in text
