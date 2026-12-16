"""tests/test_unlink_blocking.py — a cancelled blocker must not stall its
dependents in silence.

The case from the run of 2026-12-13 (bench-results/compare-bmd-v2-2026-12-13,
``eingriffe.jsonl`` 20:50 and 22:54): Task 113 waited on Task 111. 111 was
cancelled and filed again as 117; the Planner linked 113 to 117, and the old
link stayed. 117 was merged, 113 stood ``queued`` for two hours, and the only
way out was to cancel 113, 114 and 115 and file them again — neither the
Planner nor the panel could remove a link, and nothing said that 113 waited on
a Task that would never be done.

What is pinned here:

- a Task that waits on a cancelled or failed blocker is **stalled**
  (``status.stalled``), and ``board_status``, the board's card and a cancel's
  answer (panel route, CLI, the Planner's withdrawal) all name it with the
  blocker; the cancelled blocker does **not** release it by itself;
- the person unlinks any relation from the Task view
  (``POST /api/tasks/<id>/unlink``), the Planner through ``unlink_blocking``
  only while the blocked Task is parked — the role is read by
  ``tomsquad_unlink_blocking``, never from the actor text. A queued Task is
  refused to the Planner (D33.1): on 2026-12-16 the Planner unlinked Task 149
  from its cancelled blocker 148 and Task 151 from its failed blocker 150, and
  both queued Tasks started at once;
- every unlink is one ``events`` row (``queue`` / ``blocking.unlinked``) written
  by the function itself, and a refused one writes none.

Roles are assumed with ``SET ROLE``, as the other role tests do; the owner only
seeds.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import board_mcp, cli, planner_tools, queue, status  # noqa: E402
from planner_panel import app  # noqa: E402
from planner_panel.routes import board, tasks  # noqa: E402

MIGRATION = ROOT / "agentctl" / "migrations" / "0060_unlink_blocking.sql"
#: The migration that replaced the function: the Planner unlinks only a parked Task.
PARKED_ONLY = ROOT / "agentctl" / "migrations" / "0071_planner_unlinks_parked.sql"
FUNCTION = "tomsquad_unlink_blocking(bigint, bigint, text)"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_project(conn, slug: str) -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s) RETURNING id",
        (slug, f"{slug}-repo")).fetchone()[0]
    conn.commit()
    return project_id


def make_task(conn, project_id: int, title: str, *, state: str = "queued",
              created_by: str = "planner") -> int:
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, %s, 'true', %s, %s) RETURNING id",
        (project_id, title, created_by, state)).fetchone()[0]
    conn.commit()
    return task_id


def link(conn, blocked: int, blocker: int) -> None:
    conn.execute("INSERT INTO task_dependencies (blocker_id, blocked_id) VALUES (%s, %s)",
                 (blocker, blocked))
    conn.commit()


def as_role(conn, role: str) -> None:
    conn.rollback()
    conn.execute(f"SET ROLE {role}")
    conn.commit()


def as_owner(conn) -> None:
    conn.rollback()
    conn.execute("RESET ROLE")
    conn.commit()


def planner_factory(conn):
    def factory():
        as_role(conn, "tomsquad_planner")
        return conn
    return factory


def call(conn, tool: str, **args) -> dict:
    response = board_mcp.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": tool, "arguments": args}},
        planner_factory(conn))
    as_owner(conn)
    return response["result"]


def text_of(result: dict) -> str:
    return result["content"][0]["text"]


def relations(conn, blocked: int) -> list[int]:
    return [row[0] for row in conn.execute(
        "SELECT blocker_id FROM task_dependencies WHERE blocked_id = %s ORDER BY blocker_id",
        (blocked,)).fetchall()]


def audit(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT component, task_id, payload FROM events"
        " WHERE kind = 'blocking.unlinked' ORDER BY id").fetchall()
    conn.commit()
    return [{"component": row[0], "task": row[1], **row[2]} for row in rows]


def workable_ids(conn, project_id: int) -> list[int]:
    return [task["id"] for task in queue.workable(conn, project_id)]


class _Connections:
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self.connection

    def __exit__(self, *exc):
        return False


class _Deps:
    def __init__(self, connection):
        self.db = lambda: _Connections(connection)


def panel(conn, method: str, path: str, *, body=None, query=None, module=tasks):
    """One panel request, dispatched as the frontend sends it, as the panel's role."""
    router = app.Router()
    module.register(router, _Deps(conn))
    as_role(conn, "tomsquad_panel")
    try:
        response = router.dispatch(app.Request(
            method=method, path=path, query=query or {},
            body=b"" if body is None else json.dumps(body).encode("utf-8"),
            headers={app.REQUIRED_HEADER.lower(): app.REQUIRED_HEADER_VALUE},
            session="test-session"))
    finally:
        as_owner(conn)
    return response.status, json.loads(response.body)


def the_runs_case(conn, slug: str = "bmd2") -> dict:
    """113 waits on 111 and on its replacement 117; 117 is done, 111 cancelled.

    111 was queued when the human cancelled it (``queued -> cancelled``), and
    117 was merged — the state the queue held at 22:54.
    """
    project_id = make_project(conn, slug)
    t111 = make_task(conn, project_id, "Regel E9 umsetzen")
    t113 = make_task(conn, project_id, "Journal schreiben")
    t117 = make_task(conn, project_id, "Regel E9 umsetzen (neu)", state="done")
    link(conn, t113, t111)
    queue.cancel(conn, t111, "panel")
    link(conn, t113, t117)  # the Planner's link to the replacement
    return {"project": project_id, "111": t111, "113": t113, "117": t117}


# ---------------------------------------------------------------------------
# 1. The run's case: stalled, visible, and released only by an unlink
# ---------------------------------------------------------------------------


def test_a_task_waiting_on_a_cancelled_blocker_is_stalled_and_named_everywhere(conn):
    case = the_runs_case(conn)
    t111, t113, t117 = case["111"], case["113"], case["117"]

    # The cancelled blocker does not release its dependent by itself.
    assert relations(conn, t113) == [t111, t117]
    assert t113 not in workable_ids(conn, case["project"])

    # The one definition: 113 waits on cancelled 111, and only on it.
    stalled = status.stalled(conn, project_id=case["project"])
    conn.commit()
    assert stalled == [{"id": t113, "title": "Journal schreiben", "state": "queued",
                        "project_id": case["project"],
                        "blockers": [{"id": t111, "title": "Regel E9 umsetzen",
                                      "state": "cancelled"}]}]

    # The Planner's board names it with its blocker.
    answer = json.loads(text_of(call(conn, "board_status", project="bmd2")))
    assert answer["stalled"] == [{"id": t113, "title": "Journal schreiben",
                                  "state": "queued",
                                  "waits_on": [{"id": t111, "title": "Regel E9 umsetzen",
                                                "state": "cancelled"}]}]

    # The board's card says so, with the blocker.
    code, body = panel(conn, "GET", "/api/board", query={"project": "bmd2"},
                       module=board)
    assert code == 200, body
    card = next(c for c in body["groups"]["queued"] if c["id"] == t113)
    assert card["waits_on_dead"] == [{"id": t111, "title": "Regel E9 umsetzen",
                                      "state": "cancelled"}]
    assert card["workable"] is False
    problems = [item for section in body["overview"] if section["id"] == "problems"
                for item in section["items"]]
    assert [(p["kind"], p["task"]) for p in problems if p["kind"] == "blocked-forever"] \
        == [("blocked-forever", t113)]


def test_unlinking_the_cancelled_blocker_makes_the_task_workable(conn):
    case = the_runs_case(conn)
    t111, t113, t117 = case["111"], case["113"], case["117"]

    code, body = panel(conn, "POST", f"/api/tasks/{t113}/unlink", body={"blocker": t111})

    assert (code, body) == (200, {"ok": True, "workable": True})
    assert relations(conn, t113) == [t117]  # the link to the replacement stays
    assert t113 in workable_ids(conn, case["project"])
    assert status.stalled(conn, project_id=case["project"]) == []
    conn.commit()
    assert audit(conn) == [{"component": "queue", "task": t113, "blocked": t113,
                            "blocker": t111, "blocked_state": "queued",
                            "blocker_state": "cancelled", "actor": "panel",
                            "role": "panel"}]


def test_a_failed_blocker_stalls_its_dependent_too(conn):
    project_id = make_project(conn, "failing")
    blocker = make_task(conn, project_id, "the blocker", state="failed")
    parked = make_task(conn, project_id, "a parked dependent", state="parked")
    queued = make_task(conn, project_id, "a queued dependent")
    building = make_task(conn, project_id, "already past its relations", state="building")
    for blocked in (parked, queued, building):
        link(conn, blocked, blocker)

    stalled = status.stalled(conn, project_id=project_id)
    conn.commit()
    # A Task past `queued` was released past its relations: not stalled.
    assert [(e["id"], [b["state"] for b in e["blockers"]]) for e in stalled] == [
        (parked, ["failed"]), (queued, ["failed"])]


# ---------------------------------------------------------------------------
# 2. A cancel says who now waits on the cancelled Task
# ---------------------------------------------------------------------------


def test_the_panels_cancel_names_the_tasks_now_waiting(conn):
    project_id = make_project(conn, "cancelling")
    blocker = make_task(conn, project_id, "to be cancelled")
    waiting = make_task(conn, project_id, "waits on it")
    unrelated = make_task(conn, project_id, "waits on nothing")
    link(conn, waiting, blocker)

    code, body = panel(conn, "POST", f"/api/tasks/{blocker}/cancel")

    assert code == 200, body
    assert body == {"ok": True, "waiting": [{"id": waiting, "title": "waits on it",
                                             "state": "queued"}]}
    assert unrelated not in [w["id"] for w in body["waiting"]]


def test_the_clis_cancel_names_the_tasks_now_waiting(conn, fresh_db, capsys):
    project_id = make_project(conn, "cli-cancel")
    blocker = make_task(conn, project_id, "to be cancelled")
    waiting = make_task(conn, project_id, "waits on it")
    link(conn, waiting, blocker)

    code = cli._human(argparse.Namespace(task=blocker),
                      lambda: psycopg.connect(fresh_db), "cancel")

    assert code == 0
    out = capsys.readouterr().out
    assert f"cancelled Task {blocker}" in out
    assert f"Task {waiting} (queued) now waits on cancelled Task {blocker}" in out


def test_the_planners_withdrawal_names_the_tasks_now_waiting(conn):
    project_id = make_project(conn, "withdrawing")
    filed = make_task(conn, project_id, "filed by the Planner", state="parked")
    waiting = make_task(conn, project_id, "waits on it", state="parked")
    link(conn, waiting, filed)

    result = call(conn, "withdraw_parked_task", task=filed, reason="cut differently")

    assert result["isError"] is False, result
    assert f"Task {waiting} (parked)" in text_of(result)
    assert "unlink_blocking" in text_of(result)


# ---------------------------------------------------------------------------
# 3. The Planner's tool: only before the build, and as the Planner
# ---------------------------------------------------------------------------


def test_the_planner_unlinks_a_parked_task(conn):
    project_id = make_project(conn, "planner-parked")
    blocker = make_task(conn, project_id, "cancelled blocker", state="cancelled")
    blocked = make_task(conn, project_id, "the dependent", state="parked")
    link(conn, blocked, blocker)

    result = call(conn, "unlink_blocking", blocked=blocked, blocker=blocker)

    assert result["isError"] is False, result
    assert text_of(result) == (f"Task {blocked} no longer waits on Task {blocker};"
                               " it waits on nothing else.")
    assert relations(conn, blocked) == []
    assert audit(conn) == [{"component": "queue", "task": blocked, "blocked": blocked,
                            "blocker": blocker, "blocked_state": "parked",
                            "blocker_state": "cancelled", "actor": "planner",
                            "role": "planner"}]


#: D33.1's refusal for a queued Task, word for word.
QUEUED_REFUSAL = ("Task {task} is queued — unlinking its last blocker would start it;"
                  " file a replacement that names what it replaces, or leave the"
                  " relation to the owner")


@pytest.mark.parametrize("blocker_state", ["cancelled", "failed"])
def test_the_planner_cannot_start_a_queued_task_by_unlinking_its_blocker(
        conn, blocker_state):
    """Tasks 149 and 151 of 2026-12-16: the unlink that started them is refused."""
    project_id = make_project(conn, f"queued-{blocker_state}")
    blocker = make_task(conn, project_id, "the dead blocker", state=blocker_state)
    blocked = make_task(conn, project_id, "the queued dependent")
    link(conn, blocked, blocker)

    result = call(conn, "unlink_blocking", blocked=blocked, blocker=blocker)

    assert result["isError"] is True, result
    assert QUEUED_REFUSAL.format(task=blocked) in text_of(result)
    assert "\n" not in text_of(result)
    assert relations(conn, blocked) == [blocker]
    assert blocked not in workable_ids(conn, project_id)  # it did not start
    assert audit(conn) == []


def test_a_queued_task_is_refused_to_the_planner_even_when_another_blocker_remains(conn):
    """The Planner's role unlinks only while the blocked Task is parked — no other test."""
    project_id = make_project(conn, "queued-two")
    dead = make_task(conn, project_id, "cancelled", state="cancelled")
    alive = make_task(conn, project_id, "still to come")
    blocked = make_task(conn, project_id, "waits on both")
    link(conn, blocked, dead)
    link(conn, blocked, alive)

    result = call(conn, "unlink_blocking", blocked=blocked, blocker=dead)

    assert result["isError"] is True, result
    assert QUEUED_REFUSAL.format(task=blocked) in text_of(result)
    assert relations(conn, blocked) == sorted([dead, alive])
    assert audit(conn) == []


def queue_unlink(conn, role: str, blocked: int, blocker: int):
    """``queue.unlink_blocking`` as one role: True/False for workable, or the refusal."""
    as_role(conn, role)
    try:
        return queue.unlink_blocking(conn, blocked, blocker, role.removeprefix("tomsquad_"))
    except queue.UnlinkRefused as refused:
        return refused
    finally:
        as_owner(conn)


@pytest.mark.parametrize("role, state, granted", [
    ("tomsquad_planner", "parked", True),
    ("tomsquad_planner", "queued", False),
    ("tomsquad_panel", "parked", True),
    ("tomsquad_panel", "queued", True),
])
def test_the_queue_grants_the_planner_a_parked_task_and_the_panel_both(
        conn, role, state, granted):
    project_id = make_project(conn, f"queue-{role[9:]}-{state}")
    blocker = make_task(conn, project_id, "cancelled blocker", state="cancelled")
    blocked = make_task(conn, project_id, "the dependent", state=state)
    link(conn, blocked, blocker)

    answer = queue_unlink(conn, role, blocked, blocker)

    if granted:
        assert not isinstance(answer, queue.UnlinkRefused), answer
        # Only a queued Task with no blocker left is workable at once.
        assert answer is (state == "queued")
        assert relations(conn, blocked) == []
        assert [(r["role"], r["blocked_state"]) for r in audit(conn)] == [
            (role.removeprefix("tomsquad_"), state)]
    else:
        assert isinstance(answer, queue.UnlinkRefused)
        assert str(answer) == QUEUED_REFUSAL.format(task=blocked)
        assert relations(conn, blocked) == [blocker]
        assert blocked not in workable_ids(conn, project_id)
        assert audit(conn) == []


@pytest.mark.parametrize("state", ["claimed", "building", "reviewing",
                                   "needs_rebase", "failed", "done", "cancelled"])
def test_the_planner_cannot_unlink_a_relation_of_a_task_being_built(conn, state):
    project_id = make_project(conn, f"built-{state.replace('_', '-')}")
    blocker = make_task(conn, project_id, "the blocker", state="cancelled")
    blocked = make_task(conn, project_id, "the running one", state=state)
    link(conn, blocked, blocker)

    result = call(conn, "unlink_blocking", blocked=blocked, blocker=blocker)

    assert result["isError"] is True
    assert f"Task {blocked} is {state}" in text_of(result)
    assert "\n" not in text_of(result)
    assert relations(conn, blocked) == [blocker]
    assert audit(conn) == []


def test_the_planner_cannot_claim_the_humans_rights_through_the_actor_text(conn):
    """The role is the function's to read: an actor named "panel" is still the Planner."""
    project_id = make_project(conn, "forged")
    blocker = make_task(conn, project_id, "the blocker", state="cancelled")
    blocked = make_task(conn, project_id, "building", state="building")
    link(conn, blocked, blocker)

    as_role(conn, "tomsquad_planner")
    with pytest.raises(psycopg.errors.RaiseException, match="the Planner may unlink"):
        conn.execute("SELECT tomsquad_unlink_blocking(%s, %s, 'panel')", (blocked, blocker))
    as_owner(conn)
    assert relations(conn, blocked) == [blocker]
    assert audit(conn) == []


def test_the_person_may_unlink_any_relation_even_of_a_running_task(conn):
    project_id = make_project(conn, "human-any")
    blocker = make_task(conn, project_id, "the blocker", state="done")
    blocked = make_task(conn, project_id, "building", state="building")
    link(conn, blocked, blocker)

    code, body = panel(conn, "POST", f"/api/tasks/{blocked}/unlink",
                       body={"blocker": blocker})

    assert (code, body) == (200, {"ok": True, "workable": False})
    assert relations(conn, blocked) == []
    assert [entry["role"] for entry in audit(conn)] == ["panel"]


def test_an_unlink_of_a_relation_that_does_not_exist_is_refused(conn):
    project_id = make_project(conn, "missing")
    one = make_task(conn, project_id, "one")
    other = make_task(conn, project_id, "other")

    code, body = panel(conn, "POST", f"/api/tasks/{one}/unlink", body={"blocker": other})
    assert code == 409
    assert body == {"ok": False, "error": f"Task {one} is not blocked by Task {other}"}

    code, body = panel(conn, "POST", f"/api/tasks/{one}/unlink", body={"blocker": "x"})
    assert code == 400 and body["ok"] is False

    code, body = panel(conn, "POST", "/api/tasks/999999/unlink", body={"blocker": other})
    assert code == 404 and body["ok"] is False

    result = call(conn, "unlink_blocking", blocked=one, blocker=999999)
    assert result["isError"] is True
    assert audit(conn) == []


# ---------------------------------------------------------------------------
# 4. The function: who holds it, and the audit it writes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["tomsquad_builder", "tomsquad_client",
                                  "tomsquad_intake", "tomsquad_human"])
def test_no_other_role_may_unlink(conn, role):
    project_id = make_project(conn, "others")
    blocker = make_task(conn, project_id, "the blocker", state="cancelled")
    blocked = make_task(conn, project_id, "the blocked")
    link(conn, blocked, blocker)

    as_role(conn, role)
    with pytest.raises(psycopg.Error):
        conn.execute("SELECT tomsquad_unlink_blocking(%s, %s, 'x')", (blocked, blocker))
    as_owner(conn)
    assert relations(conn, blocked) == [blocker]
    assert audit(conn) == []


def test_execute_is_the_panels_and_the_planners_alone(conn):
    acl, definer = conn.execute(
        "SELECT p.proacl::text[], p.prosecdef FROM pg_proc p"
        " WHERE p.oid = %s::regprocedure", (FUNCTION,)).fetchone()
    conn.commit()
    grantees = sorted(entry.split("=")[0] for entry in acl
                      if "X" in entry.split("=")[1].split("/")[0])
    owner = conn.execute("SELECT pg_get_userbyid(proowner) FROM pg_proc"
                         " WHERE oid = %s::regprocedure", (FUNCTION,)).fetchone()[0]
    conn.commit()
    assert definer is True
    assert sorted(g for g in grantees if g != owner) == ["tomsquad_panel",
                                                         "tomsquad_planner"]
    assert "" not in grantees  # PUBLIC holds no EXECUTE


def test_every_unlink_is_one_audit_row_and_a_refusal_is_none(conn):
    project_id = make_project(conn, "audited")
    a = make_task(conn, project_id, "a", state="cancelled")
    b = make_task(conn, project_id, "b", state="parked")
    c = make_task(conn, project_id, "c", state="building")
    link(conn, b, a)
    link(conn, c, a)

    assert call(conn, "unlink_blocking", blocked=b, blocker=a)["isError"] is False
    assert call(conn, "unlink_blocking", blocked=c, blocker=a)["isError"] is True
    assert panel(conn, "POST", f"/api/tasks/{c}/unlink", body={"blocker": a})[0] == 200

    rows = audit(conn)
    assert [(r["blocked"], r["blocker"], r["role"], r["blocked_state"]) for r in rows] == [
        (b, a, "planner", "parked"), (c, a, "panel", "building")]
    projects = conn.execute("SELECT DISTINCT project_id FROM events"
                            " WHERE kind = 'blocking.unlinked'").fetchall()
    conn.commit()
    assert projects == [(project_id,)]


def test_the_tool_is_the_planners_and_the_client_does_not_hold_it():
    assert "unlink_blocking" in planner_tools.PROFILE_TOOLS["planner"]
    assert "unlink_blocking" not in planner_tools.PROFILE_TOOLS["client"]
    schema = planner_tools.TOOLS["unlink_blocking"].input_schema
    assert set(schema["required"]) == {"blocked", "blocker"}


@pytest.mark.parametrize("migration", [MIGRATION, PARKED_ONLY], ids=lambda p: p.name)
def test_the_migration_grants_by_name_and_revokes_public(migration):
    text = migration.read_text(encoding="utf-8")
    assert "SECURITY DEFINER" in text
    assert f"REVOKE EXECUTE ON FUNCTION {FUNCTION} FROM PUBLIC" in text
    assert "TO tomsquad_panel, tomsquad_planner;" in text


def test_the_function_is_replaced_by_a_new_migration_and_0060_is_unchanged():
    """D33.1: a new migration replaces the function; 0060 still says what it said."""
    replaced = PARKED_ONLY.read_text(encoding="utf-8")
    assert "CREATE OR REPLACE FUNCTION tomsquad_unlink_blocking(" in replaced
    original = MIGRATION.read_text(encoding="utf-8")
    assert "blocked_state NOT IN ('parked', 'queued')" in original
