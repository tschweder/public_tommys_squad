"""tests/test_plan_actions.py — one approval and one release for a whole plan.

A plan is the Tasks one Planner session filed (``tasks.planner_session``). The
owner approves and releases a plan of N Tasks with two actions instead of 2 × N:

- **``POST /api/planning/sessions/<id>/approve``** names every parked draft of
  the plan with the hash of the specification that was read. One draft left
  out, one hash that is no longer the queue's, one open question of the Planner
  or one `protected` Task refuses the whole approval, and nothing is approved.
- **``POST /api/planning/sessions/<id>/release``** releases every approved
  parked Task of the plan, and refuses while one of them is still a draft.
- **The rail's read carries what both need**: each Task's hash, whether it is
  approved, its type and the Tasks it waits on.

Both go through ``queue.approve`` and ``queue.release``, the human's own
functions, once per Task — so every Task's approval and release is in the
audit exactly as a single one is.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import queue, spec  # noqa: E402
from agentctl.tph import sessions  # noqa: E402
from test_edit_parked import (  # noqa: E402,F401
    OTHER_SESSION,
    SESSION,
    _login,
    _request,
    _reset_sink,
    make_project,
    make_session,
    make_task,
    panel,
)


def _port(panel) -> int:
    return panel.server_address[1]


def _post(port, path, cookie, payload=None):
    status, _, body = _request(
        port, "POST", path,
        body=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json", "Cookie": cookie,
                 "X-Requested-With": "tomsquad"})
    return status, (json.loads(body) if body else None)


def _rail(port, cookie, session=SESSION) -> dict:
    status, _, body = _request(port, "GET",
                               f"/api/planning/sessions/{session}/tasks",
                               headers={"Cookie": cookie})
    assert status == 200
    return json.loads(body)


def _plan(conn, count=3):
    """A plan of ``count`` parked drafts, each waiting on the one before it."""
    project = make_project(conn)
    make_session(conn, project)
    tasks = [make_task(conn, project, title=f"task {index}")
             for index in range(1, count + 1)]
    for blocker, blocked in zip(tasks, tasks[1:]):
        conn.execute("INSERT INTO task_dependencies (blocker_id, blocked_id)"
                     " VALUES (%s, %s)", (blocker, blocked))
    conn.commit()
    return project, tasks


def _read(port, cookie, session=SESSION) -> dict:
    """What the owner read: every draft's hash, as the approval names them."""
    return {str(task["id"]): task["spec"]["sha256"]
            for task in _rail(port, cookie, session)["tasks"]
            if task["state"] == "parked" and not task["spec"]["approved"]}


# --- the rail's read ---------------------------------------------------------


def test_the_rail_carries_each_tasks_hash_type_and_blockers(panel, conn):
    _, tasks = _plan(conn)
    cookie = _login(_port(panel))

    listed = {task["id"]: task for task in _rail(_port(panel), cookie)["tasks"]}

    assert set(listed) == set(tasks)
    for task_id in tasks:
        assert listed[task_id]["spec"] == {
            "sha256": spec.state(conn, task_id)["sha256"], "approved": False}
        assert listed[task_id]["type"] == "feature"
    assert listed[tasks[0]]["blockers"] == []
    assert listed[tasks[1]]["blockers"] == [tasks[0]]
    assert listed[tasks[2]]["blockers"] == [tasks[1]]


# --- one approval ------------------------------------------------------------


def test_one_approval_approves_every_draft_of_the_plan(panel, conn):
    _, tasks = _plan(conn)
    port = _port(panel)
    cookie = _login(port)
    read = _read(port, cookie)

    status, body = _post(port, f"/api/planning/sessions/{SESSION}/approve",
                         cookie, {"specs": read})

    assert (status, body["ok"]) == (200, True)
    assert [entry["task"] for entry in body["approved"]] == tasks
    for entry in body["approved"]:
        assert entry["version"] == 1
        assert entry["sha256"] == read[str(entry["task"])]
    for task_id in tasks:
        state = spec.state(conn, task_id)
        assert state["approved"] is True and state["approved_by"] == "panel"


def test_a_draft_the_approval_does_not_name_refuses_all_of_it(panel, conn):
    _, tasks = _plan(conn)
    port = _port(panel)
    cookie = _login(port)
    read = _read(port, cookie)
    del read[str(tasks[1])]

    status, body = _post(port, f"/api/planning/sessions/{SESSION}/approve",
                         cookie, {"specs": read})

    assert status == 409 and body["ok"] is False
    assert any(f"Task {tasks[1]}" in problem and "not named" in problem
               for problem in body["problems"])
    assert not any(spec.state(conn, task_id)["approved"] for task_id in tasks)


def test_a_specification_that_moved_since_it_was_read_refuses_all_of_it(panel, conn):
    _, tasks = _plan(conn)
    port = _port(panel)
    cookie = _login(port)
    read = _read(port, cookie)
    conn.execute("UPDATE tasks SET title = 'another thing' WHERE id = %s",
                 (tasks[2],))
    conn.commit()

    status, body = _post(port, f"/api/planning/sessions/{SESSION}/approve",
                         cookie, {"specs": read})

    assert status == 409
    assert any(f"Task {tasks[2]}" in problem and "changed" in problem
               for problem in body["problems"])
    assert len(body["problems"]) == 1
    assert not any(spec.state(conn, task_id)["approved"] for task_id in tasks)


def test_an_open_question_of_the_planner_refuses_the_approval(panel, conn):
    _, tasks = _plan(conn)
    sessions.append(conn, SESSION, "question", {
        "id": "call_1_0", "name": "ask_user_question",
        "arguments": {"questions": [{"id": "q1", "question": "Which currency?"}]}})
    port = _port(panel)
    cookie = _login(port)

    status, body = _post(port, f"/api/planning/sessions/{SESSION}/approve",
                         cookie, {"specs": _read(port, cookie)})

    assert status == 409
    assert any("Which currency?" in problem for problem in body["problems"])
    assert not any(spec.state(conn, task_id)["approved"] for task_id in tasks)


def test_a_protected_task_is_approved_by_itself_never_in_a_plan(panel, conn):
    _, tasks = _plan(conn)
    conn.execute("UPDATE tasks SET task_type = 'protected' WHERE id = %s",
                 (tasks[0],))
    conn.commit()
    port = _port(panel)
    cookie = _login(port)

    status, body = _post(port, f"/api/planning/sessions/{SESSION}/approve",
                         cookie, {"specs": _read(port, cookie)})

    assert status == 409
    assert any(f"Task {tasks[0]}" in problem and "protected" in problem
               for problem in body["problems"])
    assert not any(spec.state(conn, task_id)["approved"] for task_id in tasks)


def test_the_approval_names_no_task_of_another_plan(panel, conn):
    project, tasks = _plan(conn)
    make_session(conn, project, OTHER_SESSION)
    stranger = make_task(conn, project, session=OTHER_SESSION)
    port = _port(panel)
    cookie = _login(port)
    read = _read(port, cookie)
    read[str(stranger)] = spec.state(conn, stranger)["sha256"]

    status, body = _post(port, f"/api/planning/sessions/{SESSION}/approve",
                         cookie, {"specs": read})

    assert status == 409
    assert any(f"Task {stranger}" in problem and "not a parked draft of this plan"
               in problem for problem in body["problems"])
    assert spec.state(conn, stranger)["approved"] is False
    assert not any(spec.state(conn, task_id)["approved"] for task_id in tasks)


def test_an_approval_with_nothing_to_approve_is_refused(panel, conn):
    project = make_project(conn)
    make_session(conn, project)
    port = _port(panel)
    cookie = _login(port)

    status, body = _post(port, f"/api/planning/sessions/{SESSION}/approve",
                         cookie, {"specs": {}})
    assert status == 409 and "nothing to approve" in body["error"]

    status, body = _post(port, f"/api/planning/sessions/{SESSION}/approve",
                         cookie, {"specs": "all"})
    assert status == 400 and "specs" in body["error"]

    status, _ = _post(port, "/api/planning/sessions/nope/approve", cookie,
                      {"specs": {}})
    assert status == 404


def test_an_already_approved_task_is_left_alone(panel, conn):
    _, tasks = _plan(conn)
    queue.approve(conn, tasks[0], "panel")
    port = _port(panel)
    cookie = _login(port)
    read = _read(port, cookie)
    assert set(read) == {str(tasks[1]), str(tasks[2])}

    status, body = _post(port, f"/api/planning/sessions/{SESSION}/approve",
                         cookie, {"specs": read})

    assert status == 200
    assert [entry["task"] for entry in body["approved"]] == tasks[1:]
    assert spec.state(conn, tasks[0])["version"] == 1


# --- one release -------------------------------------------------------------


def _states(conn, tasks) -> list[str]:
    return [queue.task(conn, task_id)["state"] for task_id in tasks]


def test_one_release_releases_every_approved_task_of_the_plan(panel, conn):
    _, tasks = _plan(conn)
    port = _port(panel)
    cookie = _login(port)
    _post(port, f"/api/planning/sessions/{SESSION}/approve", cookie,
          {"specs": _read(port, cookie)})

    status, body = _post(port, f"/api/planning/sessions/{SESSION}/release", cookie)

    assert (status, body["ok"], body["released"]) == (200, True, tasks)
    assert _states(conn, tasks) == ["queued"] * 3


def test_a_release_is_refused_while_the_plan_holds_a_draft(panel, conn):
    _, tasks = _plan(conn)
    queue.approve(conn, tasks[0], "panel")
    port = _port(panel)
    cookie = _login(port)

    status, body = _post(port, f"/api/planning/sessions/{SESSION}/release", cookie)

    assert status == 409 and body["ok"] is False
    assert str(tasks[1]) in body["error"] and str(tasks[2]) in body["error"]
    assert "approve" in body["error"]
    assert _states(conn, tasks) == ["parked"] * 3


def test_a_release_leaves_other_plans_and_other_states_alone(panel, conn):
    project, tasks = _plan(conn)
    make_session(conn, project, OTHER_SESSION)
    stranger = make_task(conn, project, session=OTHER_SESSION)
    queue.approve(conn, stranger, "panel")
    cancelled = make_task(conn, project, state="cancelled")
    port = _port(panel)
    cookie = _login(port)
    _post(port, f"/api/planning/sessions/{SESSION}/approve", cookie,
          {"specs": _read(port, cookie)})

    status, body = _post(port, f"/api/planning/sessions/{SESSION}/release", cookie)

    assert status == 200 and body["released"] == tasks
    assert _states(conn, [stranger, cancelled]) == ["parked", "cancelled"]

    # A second release finds nothing parked, and says so.
    status, body = _post(port, f"/api/planning/sessions/{SESSION}/release", cookie)
    assert status == 409 and "nothing to release" in body["error"]


def test_each_approval_and_release_of_a_plan_is_in_the_audit(panel, conn, monkeypatch):
    from agentctl import debuglog

    records = []
    original = debuglog.emit

    def sink(component, kind, **fields):
        records.append((kind, fields))
        return original(component, kind, **fields)

    monkeypatch.setattr(debuglog, "emit", sink)
    _, tasks = _plan(conn)
    port = _port(panel)
    cookie = _login(port)
    _post(port, f"/api/planning/sessions/{SESSION}/approve", cookie,
          {"specs": _read(port, cookie)})
    _post(port, f"/api/planning/sessions/{SESSION}/release", cookie)

    for kind in ("human.approve", "human.release"):
        assert [fields["task"] for seen, fields in records
                if seen == kind and fields["result"]] == tasks
    plan_actions = [fields for seen, fields in records
                    if seen == "panel.action"
                    and fields.get("action") in ("plan_approve", "plan_release")]
    assert [(fields["action"], fields["session"], fields["ok"])
            for fields in plan_actions] == [("plan_approve", SESSION, True),
                                           ("plan_release", SESSION, True)]
