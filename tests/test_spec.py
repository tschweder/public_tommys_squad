"""tests/test_spec.py — a specification is approved before it is released.

A Task's specification — its title, its body (the goal and the criteria with
their ids), its kind and type, its Acceptance Command, its skills and every
Worker's paths — is a draft until the owner approves it. The approval stores the
specification whole and its sha256 as one numbered version; a release is granted
only for the version in force, a change after the approval makes the Task a
draft again, and the next approval is the next version.

What this file asserts, against the real functions of
``0055_spec_versions.sql``:

- **The approval is the specification the queue holds.** ``spec.of`` (what the
  Scheduler hashes and stores in the Evidence Package) is what
  ``tomsquad_spec`` builds, so the hash approved is the hash executed.
- **No release without an approval**, and none of a specification that changed
  after it.
- **A change is a new version.** Versions are numbered from 1 and never
  rewritten.
- **An open question of the Planner refuses the approval.**
- **A Task that left ``parked`` is frozen**; ``revise`` brings a queued, failed
  or needs_rebase Task back as a draft, and never a running one.
- **Every attempt names the version it ran against.**
- **The roles.** The builder and the Planner may approve and revise nothing.
"""

import sys
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import db, queue, spec  # noqa: E402
from agentctl.tph import sessions  # noqa: E402

PLAN = [
    {"type": "test", "workers": [{"profile": "testwriter", "paths": ["tests/test_a.py"]}]},
    {"type": "implementation", "workers": [{"profile": "implementer", "paths": ["a.py"]}]},
    {"type": "report", "workers": [{"profile": "reporter", "paths": []}]},
]
BODY = "## Goal\n\nadd a\n\n## Acceptance criteria\n\n- K1: a() == 1\n"
ACCEPTANCE = "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests/test_a.py"


def make_project(conn, slug) -> int:
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s) RETURNING id",
        (slug, f"{slug}-repo")).fetchone()[0]


def make_task(conn, slug, *, session=None) -> int:
    make_project(conn, slug)
    task = conn.execute(
        "SELECT tomsquad_create_parked_task(%s, 'a task', %s, %s, %s, 0, 'planner', %s)",
        (slug, BODY, ACCEPTANCE, Jsonb(PLAN), session)).fetchone()[0]
    conn.commit()
    return task


def edit(conn, task, title) -> None:
    conn.execute("SELECT tomsquad_edit_parked(%s, %s, %s, %s, %s, 0, 'panel')",
                 (task, title, BODY, ACCEPTANCE, Jsonb(PLAN)))
    conn.commit()


def test_the_schema_version():
    assert db.EXPECTED_SCHEMA_VERSION == 55


def test_the_python_specification_is_the_one_the_queue_builds(conn):
    task = make_task(conn, "speca")
    mine = spec.of(queue.task(conn, task), queue.plan(conn, task))
    theirs = conn.execute("SELECT tomsquad_spec(%s)", (task,)).fetchone()[0]
    assert mine == theirs
    assert mine["type"] == "feature"
    assert mine["stages"][1]["workers"] == [{"profile": "implementer", "paths": ["a.py"]}]
    assert len(spec.digest(mine)) == 64


def test_a_draft_is_not_released_and_an_approved_one_is(conn):
    task = make_task(conn, "specb")
    assert spec.state(conn, task)["approved"] is False
    assert queue.release(conn, task, "panel") is False
    assert queue.task(conn, task)["state"] == "parked"

    assert queue.approve(conn, task, "panel") == 1
    state = spec.state(conn, task)
    assert state["approved"] is True and state["version"] == 1
    assert state["sha256"] == spec.digest(
        spec.of(queue.task(conn, task), queue.plan(conn, task)))
    assert state["approved_by"] == "panel"

    assert queue.release(conn, task, "panel") is True
    row = conn.execute(
        "SELECT spec_version, spec_sha256 FROM task_releases WHERE task_id = %s",
        (task,)).fetchone()
    assert row == (1, state["sha256"])


def test_approving_twice_is_one_version(conn):
    task = make_task(conn, "specc")
    assert queue.approve(conn, task, "panel") == 1
    assert queue.approve(conn, task, "cli") == 1
    assert [v["version"] for v in spec.state(conn, task)["versions"]] == [1]


def test_a_change_after_the_approval_is_a_draft_and_then_a_new_version(conn):
    task = make_task(conn, "specd")
    queue.approve(conn, task, "panel")
    first = spec.state(conn, task)["sha256"]
    edit(conn, task, "another title")

    state = spec.state(conn, task)
    assert state["approved"] is False
    assert state["sha256"] != first
    assert queue.release(conn, task, "panel") is False

    assert queue.approve(conn, task, "panel") == 2
    versions = spec.state(conn, task)["versions"]
    assert [v["version"] for v in versions] == [1, 2]
    assert versions[0]["sha256"] == first
    assert queue.release(conn, task, "panel") is True


def test_an_approval_of_a_specification_that_moved_is_refused(conn):
    task = make_task(conn, "spece")
    stale = spec.of(queue.task(conn, task), queue.plan(conn, task))
    edit(conn, task, "moved")
    with pytest.raises(psycopg.Error, match="changed"):
        conn.execute("SELECT tomsquad_approve_spec(%s, %s, %s, 'panel')",
                     (task, Jsonb(stale), spec.digest(stale)))
    conn.rollback()
    assert spec.state(conn, task)["versions"] == []


def test_a_version_is_never_rewritten(conn):
    task = make_task(conn, "specf")
    queue.approve(conn, task, "panel")
    for statement in ("UPDATE task_specs SET sha256 = repeat('0', 64) WHERE task_id = %s",
                      "DELETE FROM task_specs WHERE task_id = %s"):
        with pytest.raises(psycopg.Error, match="insert-only"):
            conn.execute(statement, (task,))
        conn.rollback()


def _session(conn, slug) -> str:
    return str(sessions.create(conn, slug, "a plan"))


def test_an_open_question_refuses_the_approval(conn):
    make_project(conn, "specg")
    session = _session(conn, "specg")
    task = conn.execute(
        "SELECT tomsquad_create_parked_task('specg', 'a task', %s, %s, %s, 0, 'planner', %s)",
        (BODY, ACCEPTANCE, Jsonb(PLAN), session)).fetchone()[0]
    conn.commit()
    sessions.append(conn, session, "question", {
        "id": "call_1_0", "name": "ask_user_question",
        "arguments": {"questions": [{"id": "q1", "question": "Rounding up or down?"}]}})

    assert spec.open_questions(conn, task) == ["Rounding up or down?"]
    with pytest.raises(queue.SpecRefused, match="open question"):
        queue.approve(conn, task, "panel")
    assert spec.state(conn, task)["approved"] is False

    sessions.append(conn, session, "answer", {"id": "call_1_0", "content": "down"})
    assert spec.open_questions(conn, task) == []
    assert queue.approve(conn, task, "panel") == 1


def test_a_question_in_an_archived_session_is_closed(conn):
    make_project(conn, "spech")
    session = _session(conn, "spech")
    task = conn.execute(
        "SELECT tomsquad_create_parked_task('spech', 'a task', %s, %s, %s, 0, 'planner', %s)",
        (BODY, ACCEPTANCE, Jsonb(PLAN), session)).fetchone()[0]
    sessions.append(conn, session, "question", {
        "id": "call_1_0", "name": "ask_user_question",
        "arguments": {"questions": [{"id": "q1", "question": "Which?"}]}})
    conn.execute("UPDATE planner_sessions SET archived_at = now() WHERE id = %s",
                 (session,))
    conn.commit()
    assert spec.open_questions(conn, task) == []
    assert queue.approve(conn, task, "panel") == 1


def test_only_a_parked_task_is_approved(conn):
    task = make_task(conn, "speci")
    queue.approve(conn, task, "panel")
    queue.release(conn, task, "panel")
    with pytest.raises(queue.SpecRefused, match="not parked"):
        queue.approve(conn, task, "panel")


@pytest.mark.parametrize("state", ["queued", "failed", "needs_rebase"])
def test_revise_brings_a_task_back_as_a_draft(conn, state):
    task = make_task(conn, f"specj{state.replace('_', '')}")
    queue.approve(conn, task, "panel")
    queue.release(conn, task, "panel")
    if state != "queued":
        conn.execute("UPDATE tasks SET state = 'claimed' WHERE id = %s", (task,))
        conn.execute("UPDATE tasks SET state = 'building' WHERE id = %s", (task,))
        if state == "failed":
            conn.execute("UPDATE tasks SET state = 'failed' WHERE id = %s", (task,))
        else:
            conn.execute("UPDATE tasks SET state = 'reviewing' WHERE id = %s", (task,))
            conn.execute("UPDATE tasks SET state = 'needs_rebase' WHERE id = %s", (task,))
        conn.commit()

    assert queue.revise(conn, task, "panel") is True
    assert queue.task(conn, task)["state"] == "parked"
    assert spec.state(conn, task)["approved"] is False
    assert queue.release(conn, task, "panel") is False

    # The same words approved again are still the next version: the approval
    # is of this release, and the one before it stays on the record.
    assert queue.approve(conn, task, "panel") == 2
    assert queue.release(conn, task, "panel") is True
    rows = conn.execute(
        "SELECT spec_version FROM task_releases WHERE task_id = %s ORDER BY 1",
        (task,)).fetchall()
    assert rows == [(1,), (2,)]


@pytest.mark.parametrize("state", ["claimed", "building", "reviewing", "done"])
def test_a_running_or_finished_task_is_not_revised(conn, state):
    task = make_task(conn, f"speck{state}")
    queue.approve(conn, task, "panel")
    queue.release(conn, task, "panel")
    for step in ("claimed", "building", "reviewing", "done"):
        conn.execute("UPDATE tasks SET state = %s WHERE id = %s", (step, task))
        if step == state:
            break
    conn.commit()
    assert queue.revise(conn, task, "panel") is False
    assert queue.task(conn, task)["state"] == state


def test_an_attempt_names_the_version_it_ran_against(conn):
    task = make_task(conn, "specl")
    queue.approve(conn, task, "panel")
    edit(conn, task, "again")
    queue.approve(conn, task, "panel")
    queue.release(conn, task, "panel")
    plan = queue.plan(conn, task)
    stage = plan["stages"][0]
    attempt = queue.start_attempt(
        conn, task_id=task, epoch=1, stage_id=stage["id"],
        worker_id=stage["workers"][0]["id"], attempt_no=1, base_sha="0" * 40,
        model_id="m")
    assert conn.execute("SELECT spec_version FROM attempts WHERE id = %s",
                        (attempt,)).fetchone()[0] == 2


@pytest.mark.parametrize("role", ["tomsquad_builder", "tomsquad_planner"])
def test_the_builder_and_the_planner_approve_and_revise_nothing(conn, role):
    task = make_task(conn, f"specm{role[-7:]}")
    current = spec.of(queue.task(conn, task), queue.plan(conn, task))
    for statement, args in (
            ("SELECT tomsquad_approve_spec(%s, %s, %s, 'panel')",
             (task, Jsonb(current), spec.digest(current))),
            ("SELECT tomsquad_revise(%s, 'panel')", (task,)),
            ("INSERT INTO task_specs (task_id, version, sha256, spec, approved_by)"
             " VALUES (%s, 1, repeat('0', 64), '{}', 'panel')", (task,))):
        conn.execute(f"SET ROLE {role}")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(statement, args)
        conn.rollback()
        conn.execute("RESET ROLE")


def test_the_panel_role_may_approve_and_revise(conn):
    task = make_task(conn, "specn")
    current = spec.of(queue.task(conn, task), queue.plan(conn, task))
    conn.execute("SET ROLE tomsquad_panel")
    try:
        assert conn.execute(
            "SELECT tomsquad_approve_spec(%s, %s, %s, 'panel')",
            (task, Jsonb(current), spec.digest(current))).fetchone()[0] == 1
        assert conn.execute("SELECT tomsquad_release(%s, 'panel')",
                            (task,)).fetchone()[0] is True
        assert conn.execute("SELECT tomsquad_revise(%s, 'panel')",
                            (task,)).fetchone()[0] is True
        conn.commit()
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")


# --- the CLI -------------------------------------------------------------------


@pytest.fixture()
def run_cli(fresh_db, capsys):
    from agentctl import cli

    def run(*argv):
        code = cli.main(list(argv), connect=lambda: psycopg.connect(fresh_db))
        return code, capsys.readouterr().out

    return run


def test_the_cli_approves_then_releases(run_cli, conn):
    task = make_task(conn, "speccli")

    code, out = run_cli("release", str(task))
    assert code == 1 and "not approved" in out

    code, out = run_cli("approve", str(task))
    assert code == 0
    assert "version 1" in out and spec.state(conn, task)["sha256"] in out

    assert run_cli("release", str(task))[0] == 0
    assert queue.task(conn, task)["state"] == "queued"


def test_the_cli_revises_a_queued_task(run_cli, conn):
    task = make_task(conn, "specclr")
    queue.approve(conn, task, "panel")
    queue.release(conn, task, "panel")

    code, out = run_cli("revise", str(task))

    assert code == 0 and "revised" in out
    assert queue.task(conn, task)["state"] == "parked"


def test_the_cli_says_why_an_approval_was_refused(run_cli, conn):
    task = make_task(conn, "specclx")
    queue.approve(conn, task, "panel")
    queue.release(conn, task, "panel")

    code, out = run_cli("approve", str(task))

    assert code == 1 and "not parked" in out
