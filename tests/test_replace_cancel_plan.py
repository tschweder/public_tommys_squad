"""tests/test_replace_cancel_plan.py — a re-cut is a replacement the owner's
release carries out, and a plan is cancelled with one action.

The owner's logs of 2026-12-16 hold 25 failure actions. Five of them cancelled
a Task the Planner had already re-cut, three ended a dependent that started
without its prerequisite, and eight ended four waves the owner gave up on — each
Task by hand. What is pinned here:

- **A parked Task may name one Task of its project that it replaces**
  (``tasks.replaces``). The Planner's role names it through
  ``tomsquad_set_task_replaces`` and may do nothing more with it; the name is
  part of the Specification, so the owner approves it with the rest.
- **The release carries the replacement out, in its own transaction.** When the
  owner releases a Task that replaces another — alone or in the go for a plan —
  ``tomsquad_release`` cancels the replaced Task if it is parked, queued or
  failed, files a Stop Request for its current execution if it is claimed or
  building, and moves every Blocking Relation in which it is the blocker to
  every Task that replaces it. A replaced Task that is reviewing, needs a rebase
  or is done refuses the release with a sentence that says why.
- **Until that release nothing changes**, and no dependent is ever workable on
  the way.
- **Cancelling a plan** (``tomsquad_cancel_plan``) ends every Task of one
  Planner session that is not done, cancelled or waiting with a pull request:
  parked, queued and failed ones are cancelled, claimed and building ones get a
  Stop Request, and the ones with a pull request are named and left alone.
- **Both are human actions** (AGENTS.md §4): the panel's role may run them, the
  Planner's may not, and each cancel, Stop Request and moved relation writes its
  own ``events`` row in the same transaction.

Roles are assumed with ``SET ROLE``, as the other role tests do; the owner only
seeds.
"""

from __future__ import annotations

import sys
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import db, queue, spec  # noqa: E402
from test_edit_parked import (  # noqa: E402,F401
    OTHER_SESSION,
    SESSION,
    _reset_sink,
    as_owner,
    make_project,
    make_session,
    make_task,
)

MIGRATION = ROOT / "agentctl" / "migrations" / "0067_replace_and_cancel_plan.sql"

RELEASE = "tomsquad_release(bigint, text)"
REPLACE = "tomsquad_replace(bigint, text)"
CANCEL_PLAN = "tomsquad_cancel_plan(text, text)"
NAME_REPLACED = "tomsquad_set_task_replaces(bigint, bigint, text)"


# --- seeding --------------------------------------------------------------------


def _task(conn, project, *, state="parked", session=SESSION, title="a task",
          epoch=None) -> int:
    """One Task in ``state``, written as the owner; a running one carries a claim."""
    task_id = make_task(conn, project, state=state, session=session, title=title)
    if epoch is not None:
        conn.execute("UPDATE tasks SET claim_epoch = %s, claimed_by = 'builder-1'"
                     " WHERE id = %s", (epoch, task_id))
        conn.commit()
    return task_id


def _link(conn, blocked, blocker) -> None:
    conn.execute("INSERT INTO task_dependencies (blocker_id, blocked_id)"
                 " VALUES (%s, %s)", (blocker, blocked))
    conn.commit()


def _replaces(conn, task_id, replaced) -> None:
    """Name what ``task_id`` replaces, as the owner seeds it."""
    conn.execute("UPDATE tasks SET replaces = %s WHERE id = %s", (replaced, task_id))
    conn.commit()


def _approved_replacement(conn, project, replaced, *, title="the re-cut",
                          session=SESSION) -> int:
    task_id = _task(conn, project, title=title, session=session)
    _replaces(conn, task_id, replaced)
    queue.approve(conn, task_id, "panel")
    return task_id


def _done(conn, task_id) -> None:
    """Mark a Task done, as its merge would: the lifecycle's own edges to
    ``done`` pass through reviewing, which a fixture need not walk."""
    conn.execute("SET session_replication_role = replica")
    conn.execute("UPDATE tasks SET state = 'done' WHERE id = %s", (task_id,))
    conn.execute("RESET session_replication_role")
    conn.commit()


def _state(conn, task_id) -> str:
    state = conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()[0]
    conn.commit()
    return state


def _blockers(conn, blocked) -> list[int]:
    rows = conn.execute("SELECT blocker_id FROM task_dependencies WHERE blocked_id = %s"
                        " ORDER BY blocker_id", (blocked,)).fetchall()
    conn.commit()
    return [row[0] for row in rows]


def _workable(conn, task_id) -> bool:
    found = conn.execute("SELECT EXISTS (SELECT 1 FROM workable_tasks WHERE id = %s)",
                         (task_id,)).fetchone()[0]
    conn.commit()
    return found


def _audit(conn, kind) -> list[dict]:
    rows = conn.execute("SELECT component, task_id, payload FROM events"
                        " WHERE kind = %s ORDER BY id", (kind,)).fetchall()
    conn.commit()
    return [{"component": row[0], "task": row[1], **row[2]} for row in rows]


def _as(dsn, role):
    connection = psycopg.connect(dsn)
    connection.execute(f"SET ROLE {role}")
    connection.commit()
    return connection


# --- the human's functions are the panel's, never the Planner's -------------------


def test_the_planners_role_cannot_run_the_release_the_replacement_or_the_cancel_plan(
        conn, fresh_db):
    """What is refused is the execution itself: each call would succeed for
    the panel, so a widened grant would show here as a changed queue."""
    project = make_project(conn, "rolesproj")
    make_session(conn, project)
    failed = _task(conn, project, state="failed")
    replacement = _approved_replacement(conn, project, failed)

    for role in ("tomsquad_planner", "tomsquad_builder", "tomsquad_client"):
        for function in (RELEASE, REPLACE, CANCEL_PLAN):
            granted = conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')",
                                   (role, function)).fetchone()[0]
            assert granted is False, (role, function)
    conn.commit()

    planner = _as(fresh_db, "tomsquad_planner")
    try:
        for call, params in (
                ("SELECT tomsquad_release(%s, %s)", (replacement, "planner")),
                ("SELECT tomsquad_replace(%s, %s)", (replacement, "planner")),
                ("SELECT tomsquad_cancel_plan(%s, %s)", (SESSION, "planner"))):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                planner.execute(call, params)
            planner.rollback()
            planner.execute("SET ROLE tomsquad_planner")
            planner.commit()
    finally:
        planner.close()

    assert _state(conn, failed) == "failed"
    assert _state(conn, replacement) == "parked"
    assert _audit(conn, "human.cancel") == []


def test_the_panel_may_release_and_cancel_a_plan_and_may_not_call_the_replacement_alone(
        conn):
    """The replacement has no door of its own: it runs inside a release."""
    for function in (RELEASE, CANCEL_PLAN):
        assert conn.execute("SELECT has_function_privilege('tomsquad_panel', %s,"
                            " 'EXECUTE')", (function,)).fetchone()[0] is True
    assert conn.execute("SELECT has_function_privilege('tomsquad_panel', %s,"
                        " 'EXECUTE')", (REPLACE,)).fetchone()[0] is False
    conn.commit()


def test_naming_what_a_task_replaces_is_the_planners_and_nobody_elses(conn):
    for role, expected in (("tomsquad_planner", True), ("tomsquad_panel", False),
                           ("tomsquad_builder", False), ("tomsquad_client", False)):
        assert conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')",
                            (role, NAME_REPLACED)).fetchone()[0] is expected, role
    conn.commit()


def test_the_planners_role_names_what_its_parked_task_replaces_and_nothing_moves(
        conn, fresh_db):
    """Naming is all the Planner's role does: the replaced Task keeps its state
    and its dependents keep waiting on it until the owner's release."""
    project = make_project(conn, "nameproj")
    make_session(conn, project)
    failed = _task(conn, project, state="failed")
    dependent = _task(conn, project, state="queued", title="the dependent")
    _link(conn, dependent, failed)
    recut = _task(conn, project, title="the re-cut")

    planner = _as(fresh_db, "tomsquad_planner")
    try:
        assert planner.execute("SELECT tomsquad_set_task_replaces(%s, %s, 'planner')",
                               (recut, failed)).fetchone()[0] is True
        planner.commit()
    finally:
        planner.close()

    assert conn.execute("SELECT replaces FROM tasks WHERE id = %s",
                        (recut,)).fetchone()[0] == failed
    conn.commit()
    assert _state(conn, failed) == "failed"
    assert _blockers(conn, dependent) == [failed]
    assert _audit(conn, "human.cancel") == [] and _audit(conn, "blocking.moved") == []


@pytest.mark.parametrize("case", ["itself", "another project", "done", "not parked",
                                  "not the planners"])
def test_naming_what_a_task_replaces_refuses_what_cannot_be_replaced(conn, fresh_db,
                                                                     case):
    project = make_project(conn, "refuseproj")
    other = make_project(conn, "otherproj")
    make_session(conn, project)
    recut = _task(conn, project, title="the re-cut")
    replaced = _task(conn, project, state="failed")
    if case == "itself":
        replaced = recut
    elif case == "another project":
        replaced = _task(conn, other, state="failed", session=None)
    elif case == "done":
        replaced = _task(conn, project, state="done")
    elif case == "not parked":
        conn.execute("UPDATE tasks SET state = 'cancelled' WHERE id = %s", (recut,))
        conn.commit()
    elif case == "not the planners":
        conn.execute("UPDATE tasks SET created_by = 'panel' WHERE id = %s", (recut,))
        conn.commit()

    planner = _as(fresh_db, "tomsquad_planner")
    try:
        with pytest.raises(psycopg.errors.RaiseException) as refused:
            planner.execute("SELECT tomsquad_set_task_replaces(%s, %s, 'planner')",
                            (recut, replaced))
        planner.rollback()
    finally:
        planner.close()
    assert f"Task {recut}" in str(refused.value) or f"Task {replaced}" in str(
        refused.value)
    assert conn.execute("SELECT replaces FROM tasks WHERE id = %s",
                        (recut,)).fetchone()[0] is None
    conn.commit()


# --- what the owner approves --------------------------------------------------------


def test_what_a_task_replaces_is_part_of_its_specification_and_its_hash(conn):
    """The owner approves the name with the rest, and a name changed after the
    approval makes the Specification a draft again. A Task that names nothing
    keeps the specification — and the hash — it always had."""
    project = make_project(conn, "specproj")
    make_session(conn, project)
    first = _task(conn, project, state="failed")
    second = _task(conn, project, state="failed")
    recut = _task(conn, project, title="the re-cut")
    before = spec.state(conn, recut)["sha256"]
    as_queue = conn.execute("SELECT tomsquad_spec(%s)", (recut,)).fetchone()[0]
    conn.commit()
    assert "replaces" not in as_queue
    assert "replaces" not in spec.of(queue.task(conn, recut), queue.plan(conn, recut))

    _replaces(conn, recut, first)
    named = spec.of(queue.task(conn, recut), queue.plan(conn, recut))
    assert named["replaces"] == first
    assert conn.execute("SELECT tomsquad_spec(%s)", (recut,)).fetchone()[0] == named
    conn.commit()
    assert spec.state(conn, recut)["sha256"] != before

    queue.approve(conn, recut, "panel")
    assert spec.state(conn, recut)["approved"] is True
    _replaces(conn, recut, second)
    assert spec.state(conn, recut)["approved"] is False
    assert queue.release(conn, recut, "panel") is False
    assert _state(conn, first) == "failed" and _state(conn, second) == "failed"


# --- the release carries the replacement out ------------------------------------------


def test_releasing_a_replacement_cancels_a_failed_task_and_moves_its_dependents_in_one_transaction(
        conn, fresh_db):
    """One transaction: the release, the cancel and the moved relation are
    written together, and no reader ever sees the dependent workable — not
    before the commit, when it waits on the failed Task, and not after it, when
    it waits on the replacement, which is queued and not done."""
    project = make_project(conn, "txproj")
    make_session(conn, project)
    failed = _task(conn, project, state="failed")
    dependent = _task(conn, project, state="queued", title="the dependent")
    _link(conn, dependent, failed)
    recut = _approved_replacement(conn, project, failed)
    assert _workable(conn, dependent) is False

    panel = _as(fresh_db, "tomsquad_panel")
    try:
        assert panel.execute("SELECT tomsquad_release(%s, 'panel')",
                             (recut,)).fetchone()[0] is True
        # Not committed yet: every other reader sees the queue as it was.
        assert _state(conn, failed) == "failed"
        assert _blockers(conn, dependent) == [failed]
        assert _workable(conn, dependent) is False
        panel.commit()
    finally:
        panel.close()

    assert _state(conn, recut) == "queued"
    assert _state(conn, failed) == "cancelled"
    assert _blockers(conn, dependent) == [recut]
    assert _workable(conn, dependent) is False
    # The same transaction wrote all three rows.
    xids = conn.execute(
        "SELECT (SELECT xmin::text FROM tasks WHERE id = %s),"
        " (SELECT xmin::text FROM tasks WHERE id = %s),"
        " (SELECT xmin::text FROM task_dependencies"
        "   WHERE blocked_id = %s AND blocker_id = %s)",
        (recut, failed, dependent, recut)).fetchone()
    conn.commit()
    assert len(set(xids)) == 1, xids
    [cancelled] = _audit(conn, "human.cancel")
    assert (cancelled["component"], cancelled["task"]) == ("queue", failed)
    assert cancelled["replacement"] == recut and cancelled["from"] == "failed"
    assert cancelled["actor"] == "panel" and cancelled["by"] == "replace"
    [moved] = _audit(conn, "blocking.moved")
    assert (moved["task"], moved["blocked"], moved["from"], moved["to"]) == (
        dependent, dependent, failed, [recut])
    # The dependent starts only when the replacement is done.
    _done(conn, recut)
    assert _workable(conn, dependent) is True


def test_a_task_replaced_by_two_moves_each_dependent_to_both_parts(conn):
    """A Task cut into parts: its dependent waits on every part, whichever part
    the owner releases first, and the second release finds nothing left to do."""
    project = make_project(conn, "twoproj")
    make_session(conn, project)
    failed = _task(conn, project, state="failed")
    dependent = _task(conn, project, state="queued", title="the dependent")
    _link(conn, dependent, failed)
    first = _approved_replacement(conn, project, failed, title="part one")
    second = _approved_replacement(conn, project, failed, title="part two")

    assert queue.release(conn, second, "panel") is True
    assert _state(conn, failed) == "cancelled"
    assert _blockers(conn, dependent) == [first, second]
    assert _workable(conn, dependent) is False

    assert queue.release(conn, first, "panel") is True
    assert _blockers(conn, dependent) == [first, second]
    assert len(_audit(conn, "human.cancel")) == 1
    assert len(_audit(conn, "blocking.moved")) == 1

    _done(conn, second)
    assert _workable(conn, dependent) is False
    _done(conn, first)
    assert _workable(conn, dependent) is True


@pytest.mark.parametrize("state", ["reviewing", "needs_rebase", "done"])
def test_a_replaced_task_with_a_pull_request_refuses_the_release(conn, state):
    """A pull request the owner may still merge is not cancelled behind his
    back: the release is refused with a sentence that says so, and nothing of it
    is written."""
    project = make_project(conn, "prproj")
    make_session(conn, project)
    replaced = _task(conn, project, state=state)
    dependent = _task(conn, project, state="queued", title="the dependent")
    _link(conn, dependent, replaced)
    recut = _approved_replacement(conn, project, replaced)

    with pytest.raises(queue.ReleaseRefused) as refused:
        queue.release(conn, recut, "panel")

    sentence = str(refused.value)
    assert f"Task {recut} replaces Task {replaced}, which is {state}" in sentence
    assert "pull request" in sentence
    # Every step it names works: once the old Task's pull request is merged the
    # Replacement is not needed as it stands, and it is cancelled — a release
    # after that merge would be refused again; to go on with the Replacement
    # the owner cancels the old Task and releases it again.
    assert f"cancel Task {recut}" in sentence
    assert "as a Task of its own" in sentence
    assert ("release Task" not in sentence if state == "done"
            else f"cancel Task {replaced} yourself" in sentence
            and f"release Task {recut} again" in sentence)
    assert "then release" not in sentence
    assert _state(conn, recut) == "parked" and _state(conn, replaced) == state
    assert _blockers(conn, dependent) == [replaced]
    releases = conn.execute("SELECT count(*) FROM task_releases WHERE task_id = %s",
                            (recut,)).fetchone()[0]
    conn.commit()
    assert releases == 0
    assert _audit(conn, "human.cancel") == [] and _audit(conn, "blocking.moved") == []


@pytest.mark.parametrize("state", ["reviewing", "needs_rebase"])
def test_the_way_on_that_the_refusal_names_works(conn, state):
    """Cancel the old Task yourself, then release the Replacement again."""
    project = make_project(conn, f"on{state}")
    make_session(conn, project)
    replaced = _task(conn, project, state=state, session=OTHER_SESSION)
    dependent = _task(conn, project, state="queued", title="the dependent",
                      session=OTHER_SESSION)
    _link(conn, dependent, replaced)
    recut = _approved_replacement(conn, project, replaced)
    with pytest.raises(queue.ReleaseRefused):
        queue.release(conn, recut, "panel")

    assert queue.cancel(conn, replaced, "panel") is True
    assert queue.release(conn, recut, "panel") is True
    assert _blockers(conn, dependent) == [recut]


@pytest.mark.parametrize("state", ["parked", "queued"])
def test_a_parked_or_queued_replaced_task_is_cancelled(conn, state):
    project = make_project(conn, f"{state}proj")
    make_session(conn, project)
    replaced = _task(conn, project, state=state)
    recut = _approved_replacement(conn, project, replaced)

    assert queue.release(conn, recut, "panel") is True

    assert _state(conn, replaced) == "cancelled"
    [cancelled] = _audit(conn, "human.cancel")
    assert cancelled["from"] == state


@pytest.mark.parametrize("state", ["claimed", "building"])
def test_a_running_replaced_task_gets_a_stop_request_for_its_epoch_and_the_rest_is_the_schedulers(
        conn, state):
    project = make_project(conn, f"{state}run")
    make_session(conn, project)
    running = _task(conn, project, state=state, epoch=3)
    dependent = _task(conn, project, state="queued", title="the dependent")
    _link(conn, dependent, running)
    recut = _approved_replacement(conn, project, running)

    assert queue.release(conn, recut, "panel") is True

    assert _state(conn, running) == state
    [request] = queue.stop_requests(conn, running)
    assert (request["epoch"], request["granted"], request["requested_by"]) == (
        3, True, "panel")
    [stopped] = _audit(conn, "human.stop")
    assert (stopped["task"], stopped["epoch"], stopped["request"]) == (
        running, 3, request["id"])
    assert stopped["replacement"] == recut and stopped["by"] == "replace"
    assert _blockers(conn, dependent) == [recut]


def test_a_cancelled_replaced_task_only_hands_its_dependents_over(conn):
    """The owner cancelled it already; the release moves the relations it left
    behind, so its dependent is no longer a Stalled Task."""
    project = make_project(conn, "deadproj")
    make_session(conn, project)
    cancelled = _task(conn, project, state="cancelled")
    dependent = _task(conn, project, state="queued", title="the dependent")
    _link(conn, dependent, cancelled)
    recut = _approved_replacement(conn, project, cancelled)

    assert queue.release(conn, recut, "panel") is True

    assert _blockers(conn, dependent) == [recut]
    assert _audit(conn, "human.cancel") == []
    assert len(_audit(conn, "blocking.moved")) == 1


def test_a_relation_that_would_close_a_cycle_is_not_moved_onto_it(conn):
    """A replacement that itself waited on the Task it replaces does not come to
    wait on itself: that relation ends with the Task it named."""
    project = make_project(conn, "cycleproj")
    make_session(conn, project)
    failed = _task(conn, project, state="failed")
    recut = _approved_replacement(conn, project, failed)
    _link(conn, recut, failed)
    queue.approve(conn, recut, "panel")

    assert queue.release(conn, recut, "panel") is True

    assert _blockers(conn, recut) == []
    [moved] = _audit(conn, "blocking.moved")
    assert (moved["blocked"], moved["to"]) == (recut, [])


def _waits_on_its_dependent(conn, slug):
    """A queued dependent D waits on a failed X; the Replacement R of X waits on
    D. Moving D's relation to R would close a cycle and leave D with none."""
    project = make_project(conn, slug)
    make_session(conn, project)
    failed = _task(conn, project, state="failed", session=OTHER_SESSION)
    dependent = _task(conn, project, state="queued", title="the dependent",
                      session=OTHER_SESSION)
    _link(conn, dependent, failed)
    recut = _task(conn, project, title="the re-cut")
    _replaces(conn, recut, failed)
    _link(conn, recut, dependent)
    return failed, dependent, recut


def _unchanged(conn, failed, dependent, recut) -> None:
    assert _state(conn, failed) == "failed" and _state(conn, recut) == "parked"
    assert _blockers(conn, dependent) == [failed]
    assert _blockers(conn, recut) == [dependent]
    assert _workable(conn, dependent) is False
    assert _audit(conn, "human.cancel") == [] and _audit(conn, "blocking.moved") == []
    releases = conn.execute("SELECT count(*) FROM task_releases WHERE task_id = %s",
                            (recut,)).fetchone()[0]
    conn.commit()
    assert releases == 0


def test_a_release_that_would_leave_a_dependent_without_its_relation_is_refused(conn):
    """The Replacement waits on a queued dependent of the Task it replaces: the
    relation cannot move without closing a cycle, and dropping it would start
    the dependent at once. The release is refused, says which Task waits on
    which and what to do, and changes nothing."""
    failed, dependent, recut = _waits_on_its_dependent(conn, "cyclerel")
    queue.approve(conn, recut, "panel")

    with pytest.raises(queue.ReleaseRefused) as refused:
        queue.release(conn, recut, "panel")

    sentence = str(refused.value)
    assert f"Task {recut} waits on Task {dependent}" in sentence
    assert f"Task {dependent} waits on Task {failed}" in sentence
    assert "unlink" in sentence and "without" in sentence
    _unchanged(conn, failed, dependent, recut)


def test_the_go_refuses_a_replacement_that_would_leave_a_dependent_without_its_relation(
        conn):
    failed, dependent, recut = _waits_on_its_dependent(conn, "cyclego")
    read = {recut: spec.state(conn, recut)["sha256"]}

    with pytest.raises(queue.GoRefused) as refused:
        queue.go(conn, read, [recut], "panel")

    assert refused.value.stated is True and refused.value.task == recut
    assert f"Task {recut} waits on Task {dependent}" in str(refused.value)
    _unchanged(conn, failed, dependent, recut)
    assert spec.state(conn, recut)["approved"] is False


def test_the_go_carries_out_a_replacement_inside_its_one_transaction(conn):
    """The go releases the plan and carries out every replacement it holds; a
    replaced Task that is itself a parked draft of the plan is cancelled by its
    replacement and not released first."""
    project = make_project(conn, "goproj")
    make_session(conn, project)
    failed = _task(conn, project, state="failed", session=OTHER_SESSION)
    dependent = _task(conn, project, state="queued", title="the dependent",
                      session=OTHER_SESSION)
    _link(conn, dependent, failed)
    draft = _task(conn, project, title="a draft the re-cut replaces too")
    recut = _task(conn, project, title="the re-cut")
    _replaces(conn, recut, failed)
    other = _task(conn, project, title="cut from the draft")
    _replaces(conn, other, draft)
    read = {task_id: spec.state(conn, task_id)["sha256"]
            for task_id in (draft, recut, other)}

    outcome = queue.go(conn, read, [draft, recut, other], "panel")

    assert outcome["released"] == [recut, other]
    assert _state(conn, failed) == "cancelled" and _state(conn, draft) == "cancelled"
    assert _blockers(conn, dependent) == [recut]
    assert [(entry["task"], entry["replaced"], entry["outcome"])
            for entry in outcome["replaced"]] == [
        (recut, failed, "cancelled"), (other, draft, "cancelled")]


def test_a_go_whose_replacement_is_refused_leaves_the_queue_as_it_was(conn):
    project = make_project(conn, "gorefused")
    make_session(conn, project)
    reviewing = _task(conn, project, state="reviewing", session=OTHER_SESSION)
    plain = _task(conn, project, title="a plain draft")
    recut = _task(conn, project, title="the re-cut")
    _replaces(conn, recut, reviewing)
    read = {task_id: spec.state(conn, task_id)["sha256"] for task_id in (plain, recut)}

    with pytest.raises(queue.GoRefused) as refused:
        queue.go(conn, read, [plain, recut], "panel")

    assert refused.value.task == recut and refused.value.step == "release"
    assert refused.value.stated is True
    assert f"which is reviewing" in str(refused.value)
    assert _state(conn, plain) == "parked" and _state(conn, recut) == "parked"
    assert _state(conn, reviewing) == "reviewing"
    assert spec.state(conn, plain)["approved"] is False


# --- cancelling a plan ----------------------------------------------------------------


def _plan_of_every_state(conn, slug):
    project = make_project(conn, slug)
    make_session(conn, project)
    tasks = {state: _task(conn, project, state=state, title=state,
                          epoch=2 if state in ("claimed", "building") else None)
             for state in ("parked", "queued", "failed", "claimed", "building",
                           "reviewing", "needs_rebase", "done", "cancelled")}
    elsewhere = _task(conn, project, state="queued", session=OTHER_SESSION,
                      title="another plan's")
    return project, tasks, elsewhere


def test_cancelling_a_plan_ends_what_runs_or_waits_and_leaves_reviewing_and_done_tasks_alone(
        conn):
    _project, tasks, elsewhere = _plan_of_every_state(conn, "cpproj")

    answer = queue.cancel_plan(conn, SESSION, "panel")

    assert answer["cancelled"] == [tasks["parked"], tasks["queued"], tasks["failed"]]
    assert [(entry["task"], entry["epoch"]) for entry in answer["stopped"]] == [
        (tasks["claimed"], 2), (tasks["building"], 2)]
    assert all(entry["request"] for entry in answer["stopped"])
    assert answer["left"] == [{"task": tasks["reviewing"], "state": "reviewing"},
                              {"task": tasks["needs_rebase"], "state": "needs_rebase"}]
    for state in ("parked", "queued", "failed"):
        assert _state(conn, tasks[state]) == "cancelled"
    for state in ("claimed", "building", "reviewing", "needs_rebase", "done",
                  "cancelled"):
        assert _state(conn, tasks[state]) == state
    assert _state(conn, elsewhere) == "queued"
    for state in ("claimed", "building"):
        [request] = queue.stop_requests(conn, tasks[state])
        assert (request["epoch"], request["granted"]) == (2, True)
    cancels = _audit(conn, "human.cancel")
    assert [entry["task"] for entry in cancels] == answer["cancelled"]
    assert all(entry["by"] == "cancel_plan" and entry["session"] == SESSION
               for entry in cancels)
    assert [entry["task"] for entry in _audit(conn, "human.stop")] == [
        tasks["claimed"], tasks["building"]]


def test_the_panels_role_cancels_a_plan_and_the_planners_cannot(conn, fresh_db):
    _project, tasks, _elsewhere = _plan_of_every_state(conn, "cprole")

    planner = _as(fresh_db, "tomsquad_planner")
    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            planner.execute("SELECT tomsquad_cancel_plan(%s, 'planner')", (SESSION,))
        planner.rollback()
    finally:
        planner.close()
    assert _state(conn, tasks["queued"]) == "queued"

    panel = _as(fresh_db, "tomsquad_panel")
    try:
        answer = queue.cancel_plan(panel, SESSION, "panel")
    finally:
        panel.close()
    assert tasks["queued"] in answer["cancelled"]
    assert _state(conn, tasks["queued"]) == "cancelled"


def test_cancelling_a_plan_with_nothing_left_to_end_changes_nothing(conn):
    project = make_project(conn, "cpempty")
    make_session(conn, project)
    done = _task(conn, project, state="done")

    answer = queue.cancel_plan(conn, SESSION, "panel")

    assert answer == {"cancelled": [], "stopped": [], "left": []}
    assert _state(conn, done) == "done"


# --- the migration ----------------------------------------------------------------------


def test_the_migration_grants_the_human_functions_to_the_panel_and_the_naming_to_the_planner():
    text = MIGRATION.read_text(encoding="utf-8")
    body = "\n".join(line for line in text.splitlines()
                     if not line.strip().startswith("--"))
    assert "OWNER TO" not in body
    for function in (REPLACE, CANCEL_PLAN, NAME_REPLACED):
        assert f"REVOKE EXECUTE ON FUNCTION {function} FROM PUBLIC" in " ".join(
            body.split()), function
    grants = [" ".join(line.split()) for line in body.split(";")
              if line.strip().startswith("GRANT")]
    assert sorted(grants) == sorted([
        f"GRANT EXECUTE ON FUNCTION {CANCEL_PLAN} TO tomsquad_panel",
        f"GRANT EXECUTE ON FUNCTION {NAME_REPLACED} TO tomsquad_planner",
    ]), grants


def test_the_schema_version_is_seventy_two(conn):
    assert db.EXPECTED_SCHEMA_VERSION == 72
    assert db.schema_version(conn) == 72
