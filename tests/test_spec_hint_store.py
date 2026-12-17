"""tests/test_spec_hint_store.py — where the hint "possible Specification problem"
is kept and read.

The Scheduler stores it on the failed Task, with what it rests on, in the same
fenced way it writes the rest of the Task's build state. Everything else reads
it from there: the Planner's function (``spec_hint.of_task``), the answer to
"why did it fail", and the metrics, which count failed Tasks with the hint as
their own group beside model and infrastructure failures — without taking them
out of either.
"""

from __future__ import annotations

import sys
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import history, metrics, queue, spec_hint  # noqa: E402
from test_task_metrics import (  # noqa: E402
    at,
    make_attempt,
    make_project,
    make_stage,
    make_task,
    make_worker,
)

HINT = {"name": spec_hint.NAME, "pattern": spec_hint.EXISTING_RED,
        "tests": ["tests.test_pricing::test_gross_adds_the_tax"], "criteria": {},
        "attempts": [21, 22], "position": "2.1", "stage": "implementation",
        "epoch": 3, "spec_version": 1,
        "text": "Possibly a problem of the Specification, not of the Worker: …"
                " It may also be a mistake the Worker repeated."}


def _building(conn, project_id, *, claimant="builder-1", epoch=3) -> int:
    return make_task(conn, project_id, state="building", claimed_by=claimant,
                     claim_epoch=epoch)


def _stored(conn, task_id):
    value = conn.execute("SELECT specification_hint FROM tasks WHERE id = %s",
                         (task_id,)).fetchone()[0]
    conn.commit()
    return value


def test_the_builder_stores_the_hint_on_the_task_it_holds(conn):
    project_id = make_project(conn, "hint-store")
    task_id = _building(conn, project_id)

    conn.execute("SET ROLE tomsquad_builder")
    try:
        assert queue.set_specification_hint(conn, task_id, "builder-1", 3, HINT) is True
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")
        conn.commit()
    assert _stored(conn, task_id) == HINT


def test_the_write_is_fenced_by_the_claimant_and_the_epoch(conn):
    project_id = make_project(conn, "hint-fence")
    task_id = _building(conn, project_id)

    assert queue.set_specification_hint(conn, task_id, "builder-1", 2, HINT) is False
    assert queue.set_specification_hint(conn, task_id, "builder-2", 3, HINT) is False
    assert _stored(conn, task_id) is None


def test_a_failure_with_no_hint_clears_the_one_an_earlier_execution_left(conn):
    project_id = make_project(conn, "hint-clear")
    task_id = _building(conn, project_id)
    assert queue.set_specification_hint(conn, task_id, "builder-1", 3, HINT)
    assert queue.set_specification_hint(conn, task_id, "builder-1", 3, None)
    assert _stored(conn, task_id) is None


def test_no_other_role_writes_the_hint(conn):
    project_id = make_project(conn, "hint-roles")
    task_id = _building(conn, project_id)
    for role in ("tomsquad_panel", "tomsquad_planner"):
        conn.execute(f"SET ROLE {role}")
        with pytest.raises(psycopg.Error):
            conn.execute("UPDATE tasks SET specification_hint = %s WHERE id = %s",
                         (Jsonb(HINT), task_id))
        conn.rollback()
    conn.execute("RESET ROLE")
    conn.commit()


def test_the_planner_s_function_answers_the_hint_s_text_and_facts(conn):
    project_id = make_project(conn, "hint-planner")
    task_id = make_task(conn, project_id, state="failed", claim_epoch=3,
                        specification_hint=Jsonb(HINT))
    plain = make_task(conn, project_id, state="failed")
    # A hint an earlier execution left: the Task failed again since without one.
    stale = make_task(conn, project_id, state="failed", claim_epoch=4,
                      specification_hint=Jsonb(HINT))

    conn.execute("SET ROLE tomsquad_planner")
    try:
        found = spec_hint.of_task(conn, task_id)
        assert found == HINT
        assert found["text"].startswith("Possibly")
        assert spec_hint.of_task(conn, plain) is None
        assert spec_hint.of_task(conn, stale) is None
        assert spec_hint.of_task(conn, 987654) is None
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")
        conn.commit()


def test_why_a_task_failed_names_its_hint(conn):
    project_id = make_project(conn, "hint-why")
    task_id = make_task(conn, project_id, state="failed", claim_epoch=3,
                        failure_reason="green: 1 failures, 0 errors",
                        specification_hint=Jsonb(HINT))
    make_attempt(conn, task_id, epoch=3, outcome="fail",
                 reason="green: 1 failures, 0 errors", finished=at(30))
    plain = make_task(conn, project_id, state="failed", failure_reason="red: x")
    make_attempt(conn, plain, outcome="fail", reason="red: x", finished=at(30))

    assert history.why_failed(conn, task_id)["specification_hint"] == HINT
    assert history.why_failed(conn, plain)["specification_hint"] is None


# --- the metrics ------------------------------------------------------------------


def _failed(conn, project_id, outcome, *, hint=None) -> int:
    """A failed Task of one execution (epoch 1) and one failed attempt."""
    fields = {"specification_hint": Jsonb({**hint, "epoch": 1})} if hint else {}
    task_id = make_task(conn, project_id, state="failed", claimed_at=at(0),
                        claim_epoch=1, **fields)
    stage = make_stage(conn, task_id, stage_type="test")
    worker = make_worker(conn, stage)
    make_attempt(conn, task_id, stage_id=stage, worker_id=worker, outcome=outcome,
                 reason="matrix: x" if outcome == "fail" else "infra: y",
                 started=at(0), finished=at(10))
    return task_id


def test_failed_tasks_with_the_hint_are_counted_as_their_own_group(conn):
    project_id = make_project(conn, "hint-metrics")
    model = _failed(conn, project_id, "fail")
    hinted = _failed(conn, project_id, "fail", hint=HINT)
    infra = _failed(conn, project_id, "infra_error")
    done = make_task(conn, project_id, state="done", claimed_at=at(0),
                     specification_hint=Jsonb(HINT))

    rows = {row["id"]: row for row in metrics.task_metrics(conn, project="hint-metrics")}

    assert rows[model]["failure_class"] == "model"
    assert rows[hinted]["failure_class"] == "model"
    assert rows[infra]["failure_class"] == "infrastructure"
    assert rows[done]["failure_class"] is None
    assert rows[hinted]["specification_hint"] == spec_hint.EXISTING_RED
    assert rows[model]["specification_hint"] is None
    # A hint an earlier execution left on a Task that ended otherwise since is
    # no failure of it.
    assert rows[done]["specification_hint"] is None

    groups = metrics.failures(list(rows.values()))
    assert groups == {"failed": 3, "model": 2, "infrastructure": 1, "no_attempt": 0,
                      "possible_specification_problem": 1,
                      "names": metrics.FAILURE_GROUPS}
    assert metrics.FAILURE_GROUPS["possible_specification_problem"] == (
        "possible Specification problem")
    # The group is shown beside the classes and taken from neither: a failed
    # Task keeps the class it has.
    assert (groups["model"] + groups["infrastructure"] + groups["no_attempt"]
            == groups["failed"])


def test_a_failed_task_with_no_failed_attempt_is_a_group_of_its_own(conn):
    """Reaped before any attempt: no class, and the groups still add up."""
    project_id = make_project(conn, "hint-no-attempt")
    _failed(conn, project_id, "fail")
    bare = make_task(conn, project_id, state="failed", claimed_at=at(0), claim_epoch=1,
                     failure_reason="reclaimed 4 times: lease expired")

    rows = metrics.task_metrics(conn, project="hint-no-attempt")
    assert {row["id"]: row["failure_class"] for row in rows}[bare] is None
    groups = metrics.failures(rows)
    assert (groups["failed"], groups["model"], groups["infrastructure"],
            groups["no_attempt"]) == (2, 1, 0, 1)
    assert metrics.FAILURE_GROUPS["no_attempt"] == "no failed attempt"


def test_no_failed_task_is_a_group_of_zeroes():
    assert metrics.failures([]) == {"failed": 0, "model": 0, "infrastructure": 0,
                                    "no_attempt": 0,
                                    "possible_specification_problem": 0,
                                    "names": metrics.FAILURE_GROUPS}


# --- a hint belongs to the failure it was computed for ----------------------------


@pytest.fixture
def panel_view(conn):
    """What the Task view's route answers as the Task, for one id."""
    from planner_panel.routes import tasks as route

    return lambda task_id: route._task(queue.task(conn, task_id), "hint-life")


def _released(conn, project_id) -> int:
    from test_carry import _task
    return _task(conn, slug="hint-life")


def _claimed(conn, project_id, claimant="b-1"):
    claim = queue.claim(conn, project_id, claimant, 300, 1)
    assert claim is not None
    assert queue.transition(conn, claim.task["id"], "building", claimant=claimant,
                            epoch=claim.epoch)
    return claim


def _fail_with_hint(conn, claim, claimant="b-1") -> dict:
    """End the execution failed, with a hint computed on its own facts."""
    fact = {"pattern": spec_hint.EXISTING_RED, "tests": ["tests.t::test_old"]}
    hint = spec_hint.decide(
        [{"id": 1, "outcome": "fail", "fact": fact},
         {"id": 2, "outcome": "fail", "fact": fact}], ending=2,
        position="2.1", stage="implementation", epoch=claim.epoch,
        spec_version=claim.task["spec_version"])
    assert queue.set_specification_hint(conn, claim.task["id"], claimant,
                                        claim.epoch, hint)
    assert queue.transition(conn, claim.task["id"], "failed", claimant=claimant,
                            epoch=claim.epoch, reason="green: 1 failures, 0 errors")
    return hint


def _told(claim):
    from types import SimpleNamespace

    from agentctl import carry
    return carry._earlier_hint(SimpleNamespace(task=claim.task,
                                               correlation={"epoch": claim.epoch}))


def _project_life(conn) -> int:
    from test_carry import _project
    return _project(conn, slug="hint-life")


def test_the_next_execution_after_the_hinted_failure_is_told_the_hint(conn):
    project_id = _project_life(conn)
    task_id = _released(conn, project_id)
    hint = _fail_with_hint(conn, _claimed(conn, project_id))
    assert queue.requeue(conn, task_id, "human")

    assert _told(_claimed(conn, project_id)) == hint["text"]


def test_a_requeue_after_a_green_execution_tells_no_stale_hint(conn):
    """Execution 1 failed with a hint; execution 2 went green, then the pull
    request needed a rebase and the human requeued: execution 3 is told
    nothing of execution 1."""
    project_id = _project_life(conn)
    task_id = _released(conn, project_id)
    _fail_with_hint(conn, _claimed(conn, project_id))
    assert queue.requeue(conn, task_id, "human")
    second = _claimed(conn, project_id)
    assert queue.transition(conn, task_id, "reviewing", claimant="b-1",
                            epoch=second.epoch)
    conn.execute("UPDATE tasks SET state = 'needs_rebase' WHERE id = %s", (task_id,))
    conn.commit()
    assert queue.requeue(conn, task_id, "human")

    third = _claimed(conn, project_id)
    assert third.epoch == second.epoch + 1
    assert third.task["specification_hint"] is not None
    assert _told(third) is None


def test_a_release_after_a_revision_tells_no_hint_about_the_old_specification(conn):
    project_id = _project_life(conn)
    task_id = _released(conn, project_id)
    first = _claimed(conn, project_id)
    _fail_with_hint(conn, first)
    assert queue.revise(conn, task_id, "panel")
    queue.approve(conn, task_id, "panel")
    assert queue.release(conn, task_id, "panel")

    again = _claimed(conn, project_id)
    assert again.epoch == first.epoch + 1
    assert again.task["spec_version"] != first.task["spec_version"]
    assert _told(again) is None


def test_a_task_the_reaper_failed_carries_no_hint_of_an_earlier_failure(conn, panel_view):
    """Execution 1 failed with a hint and a model failure; execution 2 lost its
    lease and the reaper failed the Task. The hint is not this failure's: no
    metrics group, no why-failed answer, no Task view; and the class is read
    from the execution that ended the Task, which has no failed attempt."""
    project_id = _project_life(conn)
    task_id = _released(conn, project_id)
    first = _claimed(conn, project_id)
    conn.execute(
        "INSERT INTO attempts (task_id, epoch, attempt_no, outcome, reason, started_at,"
        " finished_at) VALUES (%s, %s, 1, 'fail', 'green: 1 failures, 0 errors',"
        " now(), now())", (task_id, first.epoch))
    conn.commit()
    _fail_with_hint(conn, first)
    assert queue.requeue(conn, task_id, "human")
    second = _claimed(conn, project_id)
    conn.execute("UPDATE tasks SET lease_expires_at = now() - interval '1 minute'"
                 " WHERE id = %s", (task_id,))
    conn.commit()
    assert queue.reap_expired(conn, 0) == [(task_id, "failed")]
    assert queue.task(conn, task_id)["claim_epoch"] == second.epoch

    row = next(row for row in metrics.task_metrics(conn, project="hint-life")
               if row["id"] == task_id)
    assert row["specification_hint"] is None
    assert row["failure_class"] is None
    assert metrics.failures([row])["possible_specification_problem"] == 0
    assert history.why_failed(conn, task_id)["specification_hint"] is None
    assert panel_view(task_id)["specification_hint"] is None


def test_the_hint_belongs_only_to_the_failure_of_its_own_execution():
    hint = {"epoch": 2, "text": "Possibly …"}
    assert spec_hint.current(hint, state="failed", claim_epoch=2) == hint
    assert spec_hint.current(hint, state="failed", claim_epoch=3) is None
    assert spec_hint.current(hint, state="queued", claim_epoch=2) is None
    assert spec_hint.current(None, state="failed", claim_epoch=2) is None
