"""tests/test_spec_view.py — the panel's approval of a specification.

The owner approves a parked Task's specification in the panel, and only then
releases it. What this file asserts about the routes:

- **The Task view says where the specification stands**: its hash, the version
  in force, whether that approval is of the text as it is now, every version so
  far and the Planner's open questions.
- **``POST /api/tasks/<id>/approve``** approves exactly the specification the
  human read: a hash that is no longer the queue's is refused (409), and so is
  a Task with an open question — in the queue's own words.
- **``release`` says why it refused a draft.**
- **``POST /api/tasks/<id>/revise``** brings a failed Task back as a draft.
- **The board's card carries ``spec_approved``**, so the panel offers the one
  control that can work.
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


def _view(port, cookie, task_id) -> dict:
    status, _, body = _request(port, "GET", f"/api/tasks/{task_id}",
                               headers={"Cookie": cookie})
    assert status == 200
    return json.loads(body)


def test_the_task_view_says_where_the_specification_stands(panel, conn):
    task = make_task(conn, make_project(conn), session=None)
    cookie = _login(_port(panel))

    view = _view(_port(panel), cookie, task)
    assert view["task"]["type"] == "feature"
    draft = view["spec"]
    assert draft["approved"] is False and draft["version"] is None
    assert draft["versions"] == [] and draft["open_questions"] == []
    assert len(draft["sha256"]) == 64

    status, body = _post(_port(panel), f"/api/tasks/{task}/approve", cookie,
                         {"sha256": draft["sha256"]})
    assert (status, body["ok"], body["version"]) == (200, True, 1)

    approved = _view(_port(panel), cookie, task)["spec"]
    assert approved["approved"] is True and approved["version"] == 1
    assert approved["approved_by"] == "panel"
    assert [entry["sha256"] for entry in approved["versions"]] == [draft["sha256"]]


def test_an_approval_of_a_text_that_moved_is_refused(panel, conn):
    task = make_task(conn, make_project(conn), session=None)
    cookie = _login(_port(panel))

    status, body = _post(_port(panel), f"/api/tasks/{task}/approve", cookie,
                         {"sha256": "0" * 64})

    assert status == 409 and body["ok"] is False
    assert "changed" in body["error"]
    assert spec.state(conn, task)["approved"] is False


def test_an_approval_names_the_hash_it_is_of(panel, conn):
    task = make_task(conn, make_project(conn), session=None)
    cookie = _login(_port(panel))
    status, body = _post(_port(panel), f"/api/tasks/{task}/approve", cookie, {})
    assert status == 400 and "sha256" in body["error"]


def test_an_open_question_refuses_the_approval_in_the_queue_s_words(panel, conn):
    project = make_project(conn)
    session = make_session(conn, project)
    task = make_task(conn, project, session=session)
    sessions.append(conn, session, "question", {
        "id": "call_1_0", "name": "ask_user_question",
        "arguments": {"questions": [{"id": "q1", "question": "Which currency?"}]}})
    cookie = _login(_port(panel))

    view = _view(_port(panel), cookie, task)
    assert view["spec"]["open_questions"] == ["Which currency?"]
    status, body = _post(_port(panel), f"/api/tasks/{task}/approve", cookie,
                         {"sha256": view["spec"]["sha256"]})

    assert status == 409
    assert "open question" in body["error"] and "Which currency?" in body["error"]


def test_release_says_why_it_refused_a_draft(panel, conn):
    task = make_task(conn, make_project(conn), session=None)
    cookie = _login(_port(panel))

    status, body = _post(_port(panel), f"/api/tasks/{task}/release", cookie)
    assert status == 409
    assert "not approved" in body["error"]

    queue.approve(conn, task, "panel")
    status, body = _post(_port(panel), f"/api/tasks/{task}/release", cookie)
    assert (status, body) == (200, {"ok": True})


def test_revise_brings_a_failed_task_back_as_a_draft(panel, conn):
    task = make_task(conn, make_project(conn), session=None, state="failed")
    cookie = _login(_port(panel))

    status, body = _post(_port(panel), f"/api/tasks/{task}/revise", cookie)

    assert (status, body) == (200, {"ok": True})
    assert queue.task(conn, task)["state"] == "parked"
    building = make_task(conn, make_project(conn, "other"), session=None,
                         state="building")
    assert _post(_port(panel), f"/api/tasks/{building}/revise", cookie)[0] == 409


def test_the_board_card_says_whether_the_specification_is_approved(panel, conn):
    project = make_project(conn)
    draft = make_task(conn, project, session=None, title="draft")
    approved = make_task(conn, project, session=None, title="approved")
    queue.approve(conn, approved, "panel")
    cookie = _login(_port(panel))

    status, _, body = _request(_port(panel), "GET", "/api/board?project=panelproj",
                               headers={"Cookie": cookie})
    assert status == 200
    cards = {card["id"]: card for group in json.loads(body)["groups"].values()
             for card in group}
    assert cards[draft]["spec_approved"] is False
    assert cards[approved]["spec_approved"] is True


def _edit(port, task_id, cookie, payload):
    return _post(port, f"/api/tasks/{task_id}/edit", cookie, payload)


def test_the_human_s_edit_changes_the_type_and_the_plan_with_it(panel, conn):
    task = make_task(conn, make_project(conn), session=None)
    cookie = _login(_port(panel))

    status, body = _edit(_port(panel), task, cookie,
                         {"type": "refactor", "test_paths": []})

    assert (status, body) == (200, {"ok": True})
    assert queue.task(conn, task)["task_type"] == "refactor"
    assert [stage["type"] for stage in queue.plan(conn, task)["stages"]] == [
        "implementation", "report"]
    assert _view(_port(panel), cookie, task)["task"]["type"] == "refactor"

    # A refactor that names tests is refused with the problem, and nothing moves.
    status, body = _edit(_port(panel), task, cookie,
                         {"test_paths": ["tests/test_thing.py"]})
    assert status == 400 and any("no `test_paths`" in line for line in body["problems"])

    # And back: a feature needs its test Stage again.
    status, body = _edit(_port(panel), task, cookie,
                         {"type": "feature", "test_paths": ["tests/test_thing.py"]})
    assert status == 200
    assert [stage["type"] for stage in queue.plan(conn, task)["stages"]] == [
        "test", "implementation", "report"]


def test_a_protected_task_is_approved_only_with_its_paths_named(panel, conn):
    task = make_task(conn, make_project(conn), session=None)
    cookie = _login(_port(panel))
    status, body = _edit(_port(panel), task, cookie,
                         {"type": "protected", "test_paths": [],
                          "impl_paths": ["pyproject.toml", "src/thing.py"]})
    assert status == 200, body

    view = _view(_port(panel), cookie, task)["spec"]
    assert view["protected_named"] == ["pyproject.toml"]
    status, body = _post(_port(panel), f"/api/tasks/{task}/approve", cookie,
                         {"sha256": view["sha256"]})
    assert status == 409 and "pyproject.toml" in body["error"]

    status, body = _post(_port(panel), f"/api/tasks/{task}/approve", cookie,
                         {"sha256": view["sha256"],
                          "protected_paths": ["pyproject.toml"]})
    assert status == 200, body
    approved = _view(_port(panel), cookie, task)["spec"]
    assert approved["approved"] is True
    assert approved["protected_paths"] == ["pyproject.toml"]
