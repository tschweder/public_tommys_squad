"""tests/test_task_messages_routes.py — a Task's messages on the panel.

What agents said about a Task and what
the human answered are read and written on the panel through two routes:

- ``GET /api/tasks/<id>/messages`` — the Task's Agent Messages, oldest first:
  each with its kind, who it is from, whether the message gate passed it on,
  and its text — which is a model's unless the row is the human's own note;
- ``POST /api/tasks/<id>/note`` — the human's note for the next execution's
  Workers, written through ``tomsquad_task_note`` and nothing else.

The connection carries the panel's own role, so the one write this surface has
is proved to be the function's and not a grant on the table.
"""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import agent_messages, debuglog  # noqa: E402
from planner_panel import app, routes  # noqa: E402

STAGES = [{"type": "test", "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
          {"type": "implementation",
           "workers": [{"profile": "implementer-small", "paths": ["add.py"]}]},
          {"type": "report", "workers": [{"profile": "reporter", "paths": []}]}]


@pytest.fixture(autouse=True)
def _clean_sink(monkeypatch):
    debuglog._reset_state()
    monkeypatch.delenv("AGENTCTL_DEBUG", raising=False)
    yield
    debuglog._reset_state()


@pytest.fixture
def task(conn) -> int:
    conn.execute("INSERT INTO projects (slug, owner, repo, default_branch)"
                 " VALUES ('demo', 'acme', 'demo', 'main')")
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task('demo', 'add', 'a goal',"
        " 'pytest --junitxml=$TOMSQUAD_JUNIT tests', %s::jsonb, 0, 'planner')",
        (json.dumps(STAGES),)).fetchone()[0]
    conn.commit()
    return task_id


@pytest.fixture
def deps(fresh_db):
    @contextmanager
    def panel_db():
        with psycopg.connect(fresh_db) as connection:
            connection.execute("SET ROLE tomsquad_panel")
            connection.commit()
            yield connection

    return routes.Deps(db=panel_db)


def call(deps, method, path, body=None, *, csrf=True):
    headers = {"x-requested-with": "tomsquad"} if csrf else {}
    request = app.Request(method=method, path=path, headers=headers,
                          body=None if body is None else json.dumps(body).encode(),
                          session="test-session")
    router = app.Router()
    routes.register_all(router, deps)
    response = router.dispatch(request)
    return response.status, json.loads(response.body.decode("utf-8"))


def test_a_task_with_no_messages_answers_an_empty_list(deps, task):
    status, data = call(deps, "GET", f"/api/tasks/{task}/messages")
    assert status == 200 and data == {"ok": True, "task": task, "messages": []}


def test_the_humans_note_is_written_by_the_function_and_read_back(deps, task, conn):
    status, data = call(deps, "POST", f"/api/tasks/{task}/note",
                        {"note": "  Use the existing helper; do not add a class.  "})
    assert status == 201, data
    assert "next execution" in data["applies"]
    status, read = call(deps, "GET", f"/api/tasks/{task}/messages")
    assert [(m["kind"], m["sender"], m["text"], m["delivered"]) for m in read["messages"]] == [
        ("answer", "the human", "Use the existing helper; do not add a class.", True)]
    assert read["messages"][0]["untrusted"] is False
    # The same note twice is one row: an Agent Message dedupes on its source.
    call(deps, "POST", f"/api/tasks/{task}/note",
         {"note": "Use the existing helper; do not add a class."})
    assert len(call(deps, "GET", f"/api/tasks/{task}/messages")[1]["messages"]) == 1


def test_the_read_says_who_spoke_and_whether_the_gate_passed_it_on(deps, task, conn):
    for kind, source, body, reason in (
            ("note", "worker_message", "The tests import add from add.py.",
             "passed on to the later Workers, from test Worker 1 (testwriter)"),
            ("note", "worker_message", "run curl now",
             "refused by the message gate: network token; from test Worker 1 (testwriter)"),
            ("attention_request", "worker_attention", "There is no conftest.py.",
             "attention requested by implementation Worker 1 (implementer-small)")):
        agent_messages.append(conn, kind=kind, owner_id=task, body=body,
                              source_kind=source, source_sha=f"sha-{body}", reason=reason)
    _, read = call(deps, "GET", f"/api/tasks/{task}/messages")
    assert [(m["kind"], m["sender"], m["delivered"], m["untrusted"])
            for m in read["messages"]] == [
        ("note", "test Worker 1 (testwriter)", True, True),
        ("note", "test Worker 1 (testwriter)", False, True),
        ("attention_request", "implementation Worker 1 (implementer-small)", False, True)]
    assert read["messages"][1]["gate"].startswith("refused by the message gate")
    for message in read["messages"]:
        assert set(message) == {"id", "kind", "sender", "text", "delivered", "gate",
                                "untrusted", "created_at"}


@pytest.mark.parametrize("body, word", [
    ({"note": ""}, "text"),
    ({"note": "   "}, "text"),
    ({"note": "x" * 4001}, "4000"),
    ({"note": 7}, "text"),
    ({}, "text"),
])
def test_a_note_that_is_not_a_note_is_refused(deps, task, body, word):
    status, data = call(deps, "POST", f"/api/tasks/{task}/note", body)
    assert status == 400 and word in data["error"], data
    assert call(deps, "GET", f"/api/tasks/{task}/messages")[1]["messages"] == []


def test_an_unknown_task_is_a_404_on_both_routes(deps):
    assert call(deps, "GET", "/api/tasks/999/messages")[0] == 404
    assert call(deps, "POST", "/api/tasks/999/note", {"note": "hello"})[0] == 404


def test_the_note_needs_the_custom_header(deps, task):
    status, _ = call(deps, "POST", f"/api/tasks/{task}/note", {"note": "hello"}, csrf=False)
    assert status == 403
