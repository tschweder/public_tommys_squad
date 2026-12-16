"""tests/test_plan_go.py — one "go" approves and releases a whole plan (D7).

A plan is the Tasks one Planner session filed (``tasks.planner_session``). The
owner's **go** is one action for it:

- **``POST /api/planning/sessions/<id>/go``** names every parked draft of the
  plan with the hash of the specification that was read, as the plan's
  approval does, approves those drafts and releases every parked Task of the
  plan — in one transaction. One draft left out, one hash that is no longer
  the queue's, one open question of the Planner or one `protected` draft
  refuses all of it, and nothing is approved or released.
- **It merges nothing.** Every Task ends queued; each pull request waits for the
  owner's own merge of it.
- **Approve-only and release-only stay** (``tests/test_plan_actions.py``).

The writes are ``queue.go``'s: ``tomsquad_approve_spec`` and
``tomsquad_release``, the functions a single approval and a single release
call, which the panel's role may execute and the Planner's may not.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import merge, queue, spec  # noqa: E402
from agentctl.tph import sessions  # noqa: E402
from test_edit_parked import (  # noqa: E402,F401
    OTHER_SESSION,
    SESSION,
    _login,
    _reset_sink,
    as_owner,
    as_role,
    make_project,
    make_session,
    make_task,
    panel,
)
from test_plan_actions import _plan, _post, _read  # noqa: E402


def _port(panel) -> int:
    return panel.server_address[1]


def _go(port, cookie, specs, session=SESSION):
    return _post(port, f"/api/planning/sessions/{session}/go", cookie,
                 {"specs": specs})


def _states(conn, tasks) -> list[str]:
    return [queue.task(conn, task_id)["state"] for task_id in tasks]


def _approved(conn, task_id) -> bool:
    return spec.state(conn, task_id)["approved"]


def _releases(conn, tasks) -> int:
    count = conn.execute("SELECT count(*) FROM task_releases WHERE task_id = ANY(%s)",
                         (list(tasks),)).fetchone()[0]
    conn.commit()
    return count


def _untouched(conn, tasks) -> None:
    """Nothing of the plan moved: every Task parked, no version, no release."""
    assert _states(conn, tasks) == ["parked"] * len(tasks)
    assert not any(_approved(conn, task_id) for task_id in tasks)
    versions = conn.execute("SELECT count(*) FROM task_specs WHERE task_id = ANY(%s)",
                            (list(tasks),)).fetchone()[0]
    conn.commit()
    assert versions == 0
    assert _releases(conn, tasks) == 0


# --- the acceptance: one go, every Task approved and queued, nothing merged ---------


def test_one_go_leaves_every_task_of_the_plan_approved_and_queued_and_merges_nothing(
        panel, conn, monkeypatch):
    merges = []
    monkeypatch.setattr(merge, "merge", lambda *a, **k: merges.append(a))
    monkeypatch.setattr(merge, "follow", lambda *a, **k: merges.append(a))
    monkeypatch.setattr(merge, "_merge_request", lambda *a, **k: merges.append(a))
    _, tasks = _plan(conn)
    port = _port(panel)
    cookie = _login(port)
    read = _read(port, cookie)

    status, body = _go(port, cookie, read)

    assert (status, body["ok"]) == (200, True)
    assert [entry["task"] for entry in body["approved"]] == tasks
    for entry in body["approved"]:
        assert entry["version"] == 1
        assert entry["sha256"] == read[str(entry["task"])]
    assert body["released"] == tasks
    for task_id in tasks:
        standing = spec.state(conn, task_id)
        assert standing["approved"] is True and standing["approved_by"] == "panel"
    assert _states(conn, tasks) == ["queued"] * 3
    # Merges nothing: no merge was asked for, no Task has a pull request or is
    # done, and the Blocking Relations still hold the second and third back.
    assert merges == []
    rows = conn.execute("SELECT state, pr_number, branch FROM tasks WHERE id = ANY(%s)",
                        (tasks,)).fetchall()
    assert rows == [("queued", None, None)] * 3
    workable = {row[0] for row in conn.execute(
        "SELECT id FROM workable_tasks WHERE id = ANY(%s)", (tasks,)).fetchall()}
    conn.commit()
    assert workable == {tasks[0]}
    # Each release names the version the go approved.
    basis = conn.execute("SELECT task_id, actor, spec_version, spec_sha256"
                         " FROM task_releases WHERE task_id = ANY(%s) ORDER BY task_id",
                         (tasks,)).fetchall()
    conn.commit()
    assert basis == [(task_id, "panel", 1, read[str(task_id)]) for task_id in tasks]


def test_go_releases_the_tasks_already_approved_with_the_drafts(panel, conn):
    _, tasks = _plan(conn)
    queue.approve(conn, tasks[0], "panel")
    port = _port(panel)
    cookie = _login(port)
    read = _read(port, cookie)
    assert set(read) == {str(tasks[1]), str(tasks[2])}

    status, body = _go(port, cookie, read)

    assert status == 200
    assert [entry["task"] for entry in body["approved"]] == tasks[1:]
    assert body["released"] == tasks
    assert spec.state(conn, tasks[0])["version"] == 1
    assert _states(conn, tasks) == ["queued"] * 3


def test_go_on_a_plan_with_no_draft_releases_it_and_names_nothing(panel, conn):
    _, tasks = _plan(conn)
    for task_id in tasks:
        queue.approve(conn, task_id, "panel")
    port = _port(panel)
    cookie = _login(port)

    status, body = _go(port, cookie, {})

    assert (status, body["approved"], body["released"]) == (200, [], tasks)
    assert _states(conn, tasks) == ["queued"] * 3


# --- a refusal of one part refuses all of it -----------------------------------------


def test_a_draft_the_go_does_not_name_refuses_all_of_it(panel, conn):
    _, tasks = _plan(conn)
    port = _port(panel)
    cookie = _login(port)
    read = _read(port, cookie)
    del read[str(tasks[1])]

    status, body = _go(port, cookie, read)

    assert status == 409 and body["ok"] is False
    assert any(f"Task {tasks[1]}" in problem and "not named" in problem
               for problem in body["problems"])
    _untouched(conn, tasks)


def test_a_specification_that_moved_since_it_was_read_refuses_the_go(panel, conn):
    _, tasks = _plan(conn)
    port = _port(panel)
    cookie = _login(port)
    read = _read(port, cookie)
    conn.execute("UPDATE tasks SET title = 'another thing' WHERE id = %s", (tasks[2],))
    conn.commit()

    status, body = _go(port, cookie, read)

    assert status == 409
    assert body["problems"] == [f"the specification of Task {tasks[2]} changed since"
                                f" it was read — read it again"]
    _untouched(conn, tasks)


def test_an_open_question_of_the_planner_refuses_the_go(panel, conn):
    _, tasks = _plan(conn)
    sessions.append(conn, SESSION, "question", {
        "id": "call_1_0", "name": "ask_user_question",
        "arguments": {"questions": [{"id": "q1", "question": "Which currency?"}]}})
    port = _port(panel)
    cookie = _login(port)

    status, body = _go(port, cookie, _read(port, cookie))

    assert status == 409
    assert any("Which currency?" in problem for problem in body["problems"])
    _untouched(conn, tasks)


def test_a_protected_draft_refuses_the_go(panel, conn):
    _, tasks = _plan(conn)
    conn.execute("UPDATE tasks SET task_type = 'protected' WHERE id = %s", (tasks[0],))
    conn.commit()
    port = _port(panel)
    cookie = _login(port)

    status, body = _go(port, cookie, _read(port, cookie))

    assert status == 409
    assert any(f"Task {tasks[0]}" in problem and "protected" in problem
               for problem in body["problems"])
    _untouched(conn, tasks)


def test_the_go_names_no_task_of_another_plan_and_moves_none(panel, conn):
    project, tasks = _plan(conn)
    make_session(conn, project, OTHER_SESSION)
    stranger = make_task(conn, project, session=OTHER_SESSION)
    port = _port(panel)
    cookie = _login(port)
    read = _read(port, cookie)
    read[str(stranger)] = spec.state(conn, stranger)["sha256"]

    status, body = _go(port, cookie, read)

    assert status == 409
    assert any(f"Task {stranger}" in problem and "not a parked draft of this plan"
               in problem for problem in body["problems"])
    _untouched(conn, tasks + [stranger])


def test_a_go_with_nothing_parked_or_a_malformed_body_is_refused(panel, conn):
    project = make_project(conn)
    make_session(conn, project)
    make_task(conn, project, state="cancelled")
    port = _port(panel)
    cookie = _login(port)

    status, body = _go(port, cookie, {})
    assert status == 409 and "nothing to approve or release" in body["error"]

    status, body = _go(port, cookie, "all")
    assert status == 400 and "specs" in body["error"]

    status, body = _post(port, f"/api/planning/sessions/{SESSION}/go", cookie, {})
    assert status == 400 and "specs" in body["error"]

    status, _ = _go(port, cookie, {}, session="nope")
    assert status == 404


def test_a_second_go_finds_nothing_parked(panel, conn):
    _, tasks = _plan(conn)
    port = _port(panel)
    cookie = _login(port)
    assert _go(port, cookie, _read(port, cookie))[0] == 200

    status, body = _go(port, cookie, {})

    assert status == 409 and "nothing to approve or release" in body["error"]
    assert _states(conn, tasks) == ["queued"] * 3


# --- one transaction ------------------------------------------------------------------


def test_a_release_the_queue_refuses_rolls_the_approvals_back(conn):
    """The release step refuses a Task that is no longer parked: the approvals
    made before it in the same go are rolled back with it, so nothing moved."""
    _, tasks = _plan(conn)
    gone = make_task(conn, queue.task(conn, tasks[0])["project_id"], state="queued")
    read = {task_id: spec.state(conn, task_id)["sha256"] for task_id in tasks}

    with pytest.raises(queue.GoRefused) as refused:
        queue.go(conn, read, tasks + [gone], "panel")

    assert refused.value.task == gone
    _untouched(conn, tasks)
    assert queue.task(conn, gone)["state"] == "queued"


def test_an_approval_the_queue_refuses_rolls_the_go_back(conn):
    """A hash the queue no longer holds is refused before anything is written,
    and a Task the queue's own function refuses rolls the whole go back."""
    _, tasks = _plan(conn)
    read = {task_id: spec.state(conn, task_id)["sha256"] for task_id in tasks}

    with pytest.raises(queue.GoRefused) as moved:
        queue.go(conn, {**read, tasks[1]: "0" * 64}, tasks, "panel")
    assert moved.value.task == tasks[1]
    assert "changed since it was read" in str(moved.value)
    _untouched(conn, tasks)

    sessions.append(conn, SESSION, "question", {
        "id": "call_1_0", "name": "ask_user_question",
        "arguments": {"questions": [{"id": "q1", "question": "Which currency?"}]}})
    with pytest.raises(queue.GoRefused) as asked:
        queue.go(conn, read, tasks, "panel")
    assert "open question" in str(asked.value)
    _untouched(conn, tasks)


def test_the_planners_role_cannot_go(conn):
    """Release is the human's action (AGENTS.md §4): the go's functions are the
    panel's, and the Planner's role is refused them, with nothing written."""
    _, tasks = _plan(conn)
    read = {task_id: spec.state(conn, task_id)["sha256"] for task_id in tasks}
    as_role(conn, "tomsquad_planner")
    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            queue.go(conn, read, tasks, "planner")
    finally:
        as_owner(conn)
    _untouched(conn, tasks)


# --- the audit, and the go's one caller -----------------------------------------------


def test_each_approval_and_release_of_a_go_is_in_the_audit(panel, conn, monkeypatch):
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
    read = _read(port, cookie)
    assert _go(port, cookie, read)[0] == 200

    approvals = [fields for seen, fields in records
                 if seen == "human.approve" and fields["result"]]
    assert [fields["task"] for fields in approvals] == tasks
    assert [fields["spec_sha256"] for fields in approvals] == [
        read[str(task_id)] for task_id in tasks]
    releases = [fields for seen, fields in records
                if seen == "human.release" and fields["result"]]
    assert [fields["task"] for fields in releases] == tasks
    assert all(fields["spec_version"] == 1 for fields in releases)
    go = [fields for seen, fields in records
          if seen == "panel.action" and fields.get("action") == "plan_go"]
    assert [(fields["session"], fields["ok"], fields["tasks"]) for fields in go] == [
        (SESSION, True, tasks)]


def test_the_go_is_reached_only_from_the_panels_plan_route():
    """A text scan, as ``tests/test_release.py`` makes for release: no loop,
    timer or agent module calls ``queue.go``."""
    callers = set()
    pattern = re.compile(r"queue\.go\(")
    for package in ("agentctl", "planner_panel"):
        for path in sorted((ROOT / package).rglob("*.py")):
            if pattern.search(path.read_text(encoding="utf-8", errors="replace")):
                callers.add(path.relative_to(ROOT).as_posix())
    assert callers == {"planner_panel/routes/tasks.py"}
