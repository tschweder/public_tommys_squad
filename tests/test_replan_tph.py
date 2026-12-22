"""tests/test_replan_tph.py — TPH starts the owner's re-plan turn.

``POST /tasks/<id>/replan`` is TPH's route for the owner's re-plan of a failed
Task: it takes nothing but the Task's id, reads the Queue under the Planner's
role, writes the message itself (``agentctl/replan.py``) and starts one turn.
Pinned here:

- the turn it starts, whose first event is a ``user`` event marked as written
  by the system, carrying the gate's reason and the hint;
- a turn that ends with a parked draft naming the Task it replaces, filed with
  no yes asked first, while the failed Task stays failed;
- the tools of a re-plan turn are the tools of any other turn;
- every refusal, with nothing appended — a Task that is not failed (a cancelled
  plan's Task among them), one no Planner session filed, an unknown one, a
  Replacement already waiting for the owner's go, an open question of the
  Planner, a turn already running — and a new session for an archived one;
- the Planner's role still cannot release, requeue or cancel.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl.testing.fake_model import FakeModel  # noqa: E402
from agentctl.tph import sessions  # noqa: E402
from test_planner_plan import ACCEPTANCE  # noqa: E402
from test_replan_message import (  # noqa: E402,F401
    HINT_TEXT,
    REASON,
    _reset_sink,
    failed_task,
    make_project,
    make_session,
    make_task,
    planner,
)
from test_tph_service import (  # noqa: E402,F401
    REPLIED,
    _done,
    _endpoint,
    planner_conn_factory,
    tph_servers,
    wait_until,
)


# --- 2. TPH's route ------------------------------------------------------------------


class Script:
    """A FakeModel responder: the requests it was sent, and one reply per call."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests: list[dict] = []

    def __call__(self, request):
        self.requests.append(request)
        if self.replies:
            return self.replies.pop(0)
        return _done("done")


@pytest.fixture()
def fake_model():
    made = []

    def make(*replies):
        script = Script(*replies)
        model = FakeModel(script)
        base_url = model.start()
        made.append(model)
        return script, base_url

    yield make
    for model in made:
        model.stop()


def _replan(server, task_id):
    return server.request("POST", f"/tasks/{task_id}/replan", body=b"{}")


def _events(fresh_db, session) -> list[dict]:
    reader = planner(fresh_db)
    try:
        return sessions.events(reader, session)
    finally:
        reader.close()


def _finished(fresh_db, session, kinds_tail) -> bool:
    kinds = [row["kind"] for row in _events(fresh_db, session)]
    return kinds[-len(kinds_tail):] == list(kinds_tail)


def _replied(fresh_db, session, replies: int) -> bool:
    """Whether the session's last event is the Planner's ``replies``-th reply
    to the owner: the `tool_result` marked delivered, which only the step that
    ends a turn with `reply` writes."""
    rows = _events(fresh_db, session)
    delivered = [row for row in rows if row["kind"] == "tool_result"
                 and row["payload"].get("delivered") is True]
    return (len(delivered) == replies and rows[-1] is delivered[-1]
            and [row["kind"] for row in rows[-len(REPLIED):]] == REPLIED)


def _turn_ended(server, fresh_db, session, *, replies: int, what: str,
                timeout: float = 15) -> None:
    """Wait for the true end of a turn: its reply, the session's
    ``replies``-th, is delivered, and TPH no longer counts the turn as running.

    The kinds of the last events do not say it: a step that runs a tool, such
    as a filing the tool refuses, ends with the same three kinds as the step
    that replies. Nor does the reply's event alone: the turn's thread writes
    it, returns, closes its connection and only then frees the session, so a
    message sent at once can still be refused 409. The message route refuses
    while TPH's running flag of the session is set; the stop route reads the
    same flag and answers 409 exactly when it is free. It is asked only once
    the reply is delivered, when the turn reads its stop flag no more, so the
    asking changes nothing."""
    wait_until(lambda: _replied(fresh_db, session, replies), what=what,
               timeout=timeout)
    wait_until(lambda: server.request("POST", f"/sessions/{session}/stop",
                                      body=b"{}")[0] == 409,
               what=f"TPH to free the session after {what}", timeout=timeout)


def test_tph_starts_one_turn_whose_first_message_the_system_wrote(
        conn, fresh_db, planner_conn_factory, tph_servers, fake_model):
    project = make_project(conn)
    session = make_session(conn, project)
    task_id = failed_task(conn, project, session)
    script, base_url = fake_model(_done("I will re-cut it."))
    server = tph_servers(conn_factory=planner_conn_factory,
                         endpoint_for=lambda: _endpoint(base_url))

    status, answer = _replan(server, task_id)

    assert status == 200, answer
    assert answer == {"ok": True, "task": task_id, "session": session,
                      "created": False, "project": project}
    wait_until(lambda: _finished(fresh_db, session, REPLIED), what="the turn")
    first = _events(fresh_db, session)[0]
    assert first["kind"] == "user"
    assert first["payload"]["by"] == "system"
    assert first["payload"]["action"] == "re-plan"
    assert first["payload"]["task"] == task_id
    assert REASON in first["payload"]["content"]
    assert HINT_TEXT in first["payload"]["content"]
    # The model read exactly that message as the owner's turn.
    sent = script.requests[0]["messages"]
    assert sent[-1]["role"] == "user" and REASON in sent[-1]["content"]


def test_the_turn_may_end_with_parked_drafts_that_name_the_task_they_replace(
        conn, fresh_db, planner_conn_factory, tph_servers, fake_model):
    """The Planner files the re-cut in the same turn, with no yes asked first,
    and the drafts wait for the owner's go: nothing else moved. The re-cut is
    of the type the failed Task had: only the owner says that a rule is
    replaced (the test below)."""
    project = make_project(conn)
    session = make_session(conn, project)
    task_id = failed_task(conn, project, session)
    intent = {"project": "replanproj", "title": "Round the net to cents",
              "goal": "Round the net to cents.",
              "acceptance_criteria": ["K1 cents"],
              "test_paths": ["tests/test_net.py"], "impl_paths": ["src/net.py"],
              "acceptance": ACCEPTANCE, "replaces": task_id, "type": "feature"}
    script, base_url = fake_model(
        {"content": None, "tool_calls": [{"name": "create_task", "arguments": intent}]},
        _done("Filed Task as a draft that replaces the failed one; give go when ready."))
    server = tph_servers(conn_factory=planner_conn_factory,
                         endpoint_for=lambda: _endpoint(base_url))

    status, _answer = _replan(server, task_id)

    assert status == 200
    _turn_ended(server, fresh_db, session, replies=1, what="the turn")
    kinds = [row["kind"] for row in _events(fresh_db, session)]
    assert "question" not in kinds
    drafts = conn.execute(
        "SELECT id, state, replaces, planner_session FROM tasks WHERE replaces = %s",
        (task_id,)).fetchall()
    conn.commit()
    assert len(drafts) == 1
    assert drafts[0][1:] == ("parked", task_id, session)
    # The replaced Task is still failed: only the owner's go on the draft ends it.
    state = conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()
    conn.commit()
    assert state == ("failed",)


def test_in_the_re_plan_turn_a_re_cut_becomes_a_change_only_on_the_owners_word(
        conn, fresh_db, planner_conn_factory, tph_servers, fake_model):
    """The failed Task is a `feature`. The re-plan turn's re-cut as a `change`
    is refused — the system wrote the turn's message, and no word of the owner
    stands after it — and nothing is filed. Once the owner answered, the same
    re-cut, quoting that answer, is filed."""
    project = make_project(conn)
    session = make_session(conn, project)
    task_id = failed_task(conn, project, session)
    answer = "Ja, das Netto wird ab jetzt auf Cent gerundet."
    intent = {"project": "replanproj", "title": "Round the net to cents",
              "goal": ("Round the net to cents.\n\n## Rule it replaces\n\n"
                       "- As it is: the net is not rounded.\n- As it shall be:"
                       " to cents.\n- Where the owner said so: the owner answered"
                       f" \"{answer}\""),
              "acceptance_criteria": ["K1 cents"],
              "test_paths": ["tests/test_net.py"], "impl_paths": ["src/net.py"],
              "acceptance": ACCEPTANCE, "replaces": task_id, "type": "change"}
    filing = {"content": None, "tool_calls": [{"name": "create_task", "arguments": intent}]}
    script, base_url = fake_model(filing, _done("May the rule change?"),
                                  filing, _done("Filed the re-cut as a change."))
    server = tph_servers(conn_factory=planner_conn_factory,
                         endpoint_for=lambda: _endpoint(base_url))

    assert _replan(server, task_id)[0] == 200
    _turn_ended(server, fresh_db, session, replies=1, what="the re-plan turn")
    results = [row["payload"]["content"] for row in _events(fresh_db, session)
               if row["kind"] == "tool_result"]
    assert f"Task {task_id} failed as a `feature`" in results[0]
    assert "only on the owner's word" in results[0]
    assert conn.execute("SELECT count(*) FROM tasks WHERE replaces = %s",
                        (task_id,)).fetchone() == (0,)
    conn.commit()

    assert server.request("POST", f"/sessions/{session}/messages",
                          body=json.dumps({"content": answer}).encode())[0] == 200
    _turn_ended(server, fresh_db, session, replies=2, what="the owner's turn")
    assert len(script.requests) == 4
    drafts = conn.execute("SELECT state, task_type FROM tasks WHERE replaces = %s",
                          (task_id,)).fetchall()
    conn.commit()
    assert drafts == [("parked", "change")]


def test_a_re_plan_turn_offers_the_planner_the_tools_of_any_other_turn(
        conn, fresh_db, planner_conn_factory, tph_servers, fake_model):
    project = make_project(conn)
    session = make_session(conn, project)
    task_id = failed_task(conn, project, session)
    script, base_url = fake_model(_done("one"), _done("two"))
    server = tph_servers(conn_factory=planner_conn_factory,
                         endpoint_for=lambda: _endpoint(base_url))

    assert _replan(server, task_id)[0] == 200
    _turn_ended(server, fresh_db, session, replies=1, what="the re-plan turn")
    assert server.request("POST", f"/sessions/{session}/messages",
                          body=json.dumps({"content": "and now?"}).encode())[0] == 200
    _turn_ended(server, fresh_db, session, replies=2, what="the plain turn")
    assert len(script.requests) == 2

    def names(request):
        return sorted(tool["function"]["name"] for tool in request.get("tools") or [])

    assert names(script.requests[0]) == names(script.requests[1])
    assert names(script.requests[0])


@pytest.mark.parametrize("state", ["parked", "queued", "reviewing", "done", "cancelled"])
def test_tph_refuses_a_task_that_is_not_failed(conn, planner_conn_factory, tph_servers,
                                               state):
    """A cancelled plan's failed Task is cancelled too, so it is refused here."""
    project = make_project(conn)
    session = make_session(conn, project)
    task_id = make_task(conn, project, state=state, session=session)
    server = tph_servers(conn_factory=planner_conn_factory)

    status, answer = _replan(server, task_id)

    assert status == 409
    assert f"Task {task_id} is {state}" in answer["error"]
    assert sessions.events(conn, session) == []


def test_tph_refuses_a_failed_task_no_planner_session_filed(conn, planner_conn_factory,
                                                            tph_servers):
    project = make_project(conn)
    task_id = make_task(conn, project, session=None, created_by="human")
    server = tph_servers(conn_factory=planner_conn_factory)

    status, answer = _replan(server, task_id)

    assert status == 409
    assert "no Planner session filed" in answer["error"]
    assert "requeue" in answer["error"]


def test_tph_refuses_a_task_whose_session_the_queue_does_not_hold(
        conn, planner_conn_factory, tph_servers):
    project = make_project(conn)
    task_id = make_task(conn, project, session="33333333-3333-4333-8333-000000000000")
    server = tph_servers(conn_factory=planner_conn_factory)

    status, answer = _replan(server, task_id)

    assert status == 409
    assert "not in the Queue any more" in answer["error"]


def test_tph_answers_an_unknown_task_404(conn, planner_conn_factory, tph_servers):
    server = tph_servers(conn_factory=planner_conn_factory)
    status, answer = _replan(server, 999_999)
    assert status == 404 and "999999" in answer["error"]


def test_tph_refuses_while_a_replacement_waits_for_the_owners_go(
        conn, planner_conn_factory, tph_servers):
    project = make_project(conn)
    session = make_session(conn, project)
    task_id = failed_task(conn, project, session)
    draft = make_task(conn, project, state="parked", session=session, replaces=task_id)
    server = tph_servers(conn_factory=planner_conn_factory)

    status, answer = _replan(server, task_id)

    assert status == 409
    assert f"Task {draft}" in answer["error"] and "go" in answer["error"]
    assert sessions.events(conn, session) == []


def test_tph_refuses_while_a_question_of_the_planner_is_open(
        conn, planner_conn_factory, tph_servers):
    """The re-plan would answer a question the owner has not read."""
    project = make_project(conn)
    session = make_session(conn, project)
    task_id = failed_task(conn, project, session)
    sessions.append(conn, session, "question", {
        "id": "call_1_0", "name": "ask_user_question",
        "arguments": {"questions": [{"question": "Cents or whole euros?"}]}})
    server = tph_servers(conn_factory=planner_conn_factory)

    status, answer = _replan(server, task_id)

    assert status == 409
    assert "Cents or whole euros?" in answer["error"]
    assert [row["kind"] for row in sessions.events(conn, session)] == ["question"]


def test_tph_refuses_while_a_turn_runs_in_the_session(
        conn, fresh_db, planner_conn_factory, tph_servers):
    project = make_project(conn)
    session = make_session(conn, project)
    task_id = failed_task(conn, project, session)
    released, entered = threading.Event(), threading.Event()

    def slow(request):
        entered.set()
        released.wait(timeout=10)
        return _done("done")

    model = FakeModel(slow)
    base_url = model.start()
    try:
        server = tph_servers(conn_factory=planner_conn_factory,
                             endpoint_for=lambda: _endpoint(base_url))
        assert server.request("POST", f"/sessions/{session}/messages",
                              body=json.dumps({"content": "hi"}).encode())[0] == 200
        assert entered.wait(timeout=10)

        status, answer = _replan(server, task_id)

        assert status == 409
        assert "turn is running" in answer["error"]
        released.set()
        wait_until(lambda: _finished(fresh_db, session, REPLIED), what="the turn")
        assert [row["kind"] for row in _events(fresh_db, session)] == ["user", *REPLIED]
    finally:
        released.set()
        model.stop()


def test_an_archived_session_gets_a_new_one_for_the_re_plan(
        conn, fresh_db, planner_conn_factory, tph_servers, fake_model):
    project = make_project(conn)
    old = make_session(conn, project, archived=True)
    task_id = failed_task(conn, project, old)
    _script, base_url = fake_model(_done("looking"))
    server = tph_servers(conn_factory=planner_conn_factory,
                         endpoint_for=lambda: _endpoint(base_url))

    status, answer = _replan(server, task_id)

    assert status == 200 and answer["created"] is True
    new = answer["session"]
    assert new != old
    row = conn.execute("SELECT project_id, title, archived_at FROM planner_sessions"
                       " WHERE id = %s", (new,)).fetchone()
    conn.commit()
    assert row[0] == project and row[2] is None
    assert str(task_id) in row[1]
    wait_until(lambda: _finished(fresh_db, new, REPLIED), what="the turn")
    assert _events(fresh_db, new)[0]["payload"]["by"] == "system"
    assert sessions.events(conn, old) == []


# --- 3. who may do what -------------------------------------------------------------


@pytest.mark.parametrize("function", ["tomsquad_release", "tomsquad_requeue",
                                      "tomsquad_cancel"])
def test_the_planners_role_still_cannot_release_requeue_or_cancel(conn, fresh_db,
                                                                  function):
    project = make_project(conn)
    session = make_session(conn, project)
    task_id = failed_task(conn, project, session)
    reader = planner(fresh_db)
    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            reader.execute(f"SELECT {function}(%s, 'planner')", (task_id,))
    finally:
        reader.close()
    state = conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()
    conn.commit()
    assert state == ("failed",)
