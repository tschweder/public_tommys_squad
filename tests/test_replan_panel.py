"""tests/test_replan_panel.py — the owner's re-plan, from the panel and the CLI.

``POST /api/tasks/<id>/replan`` and ``agentctl replan <task-id>`` call the same
function, ``agentctl.replan.request``: it asks TPH to start the turn and, once
TPH did, records the owner's decision ``human.replan`` of the kind "re-plan".
Pinned here, against a real TPH in a thread with a scripted model:

- the acceptance: on a failed Task of a plan the Task view offers re-plan, and
  the turn it starts opens with the gate's reason and the hint;
- one decision recorded per re-plan, and a refusal relayed in TPH's words;
- no offer for a Task that did not fail or that no Planner session filed;
- the panel's proxy does not let the browser reach TPH's route around the
  panel's, and an unreachable harness is a refusal with no decision;
- the command line, through the same function, and the one credential the
  `cli` service needs to reach TPH.
"""

from __future__ import annotations

import http.client
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import cli, config, debuglog, replan  # noqa: E402
from agentctl.agent.model import ModelClient  # noqa: E402
from agentctl.tph import server as tph_server  # noqa: E402
from planner_panel import server as panel_server  # noqa: E402
from _support import start_server  # noqa: E402,F401
from test_replan_message import (  # noqa: E402,F401
    HINT_TEXT,
    PASSWORD,
    REASON,
    _reset_sink,
    failed_task,
    make_project,
    make_session,
    make_task,
)
from test_replan_tph import _events, _finished, fake_model  # noqa: E402,F401
from test_tph_service import (  # noqa: E402,F401
    PROFILE,
    REPLIED,
    TOKEN,
    _done,
    _endpoint,
    wait_until,
)


# --- 4. the panel ---------------------------------------------------------------------


@pytest.fixture()
def tph_for_panel(fresh_db, monkeypatch, fake_model):
    """A real TPH the panel's route reaches at ``TPH_URL`` with ``TPH_PANEL_TOKEN``."""
    script, base_url = fake_model(_done("I read the failure."))

    def factory():
        connection = psycopg.connect(fresh_db)
        connection.execute("SET ROLE tomsquad_planner")
        connection.commit()
        return connection

    httpd = tph_server.build(token=TOKEN, conn_factory=factory, client=ModelClient(None),
                             endpoint_for=lambda: _endpoint(base_url), profile=PROFILE,
                             prompt_path=ROOT / "prompts" / "planner.md",
                             bind="127.0.0.1", port=0)
    thread = start_server(httpd)
    monkeypatch.setenv("TPH_URL", f"http://127.0.0.1:{httpd.server_address[1]}")
    monkeypatch.setenv("TPH_PANEL_TOKEN", TOKEN)
    try:
        yield SimpleNamespace(httpd=httpd, script=script)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.fixture()
def panel(fresh_db, monkeypatch, tph_for_panel):
    monkeypatch.setattr(config, "db_dsn", lambda role: fresh_db)
    monkeypatch.setenv("PANEL_PASSWORD", PASSWORD)
    httpd = panel_server.build(password=PASSWORD, port=0)
    thread = start_server(httpd)
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _http(port, method, path, *, body=None, cookie=None):
    headers = {"X-Requested-With": "tomsquad"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if cookie:
        headers["Cookie"] = cookie
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        raw = response.read()
        return response.status, response.getheader("Set-Cookie"), (
            json.loads(raw) if raw else None)
    finally:
        connection.close()


def _login(port) -> str:
    status, cookie, _ = _http(port, "POST", "/api/login",
                              body=json.dumps({"password": PASSWORD}).encode())
    assert status == 200
    return cookie.split(";", 1)[0]


def test_the_panels_action_starts_a_turn_whose_first_message_carries_the_reason_and_the_hint(
        panel, conn, fresh_db):
    """The acceptance: on a failed Task of a plan, the panel offers re-plan, and
    the turn it starts opens with the gate's reason and the hint."""
    project = make_project(conn)
    session = make_session(conn, project)
    task_id = failed_task(conn, project, session)
    port = panel.server_address[1]
    cookie = _login(port)

    status, _c, view = _http(port, "GET", f"/api/tasks/{task_id}", cookie=cookie)
    assert status == 200
    assert view["replan"] == {"offered": True, "session": session, "why": None}

    status, _c, answer = _http(port, "POST", f"/api/tasks/{task_id}/replan",
                               cookie=cookie)

    assert status == 200, answer
    assert answer["ok"] is True and answer["session"] == session
    assert answer["created"] is False
    wait_until(lambda: _finished(fresh_db, session, REPLIED), what="the turn")
    first = _events(fresh_db, session)[0]
    assert first["payload"]["by"] == "system"
    assert REASON in first["payload"]["content"]
    assert HINT_TEXT in first["payload"]["content"]


def test_the_panel_records_the_re_plan_as_one_decision_of_the_owner(panel, conn,
                                                                    monkeypatch):
    project = make_project(conn)
    session = make_session(conn, project)
    task_id = failed_task(conn, project, session)
    seen = []
    real = debuglog.emit

    def recording(component, kind, **fields):
        seen.append((component, kind, fields))
        return real(component, kind, **fields)

    monkeypatch.setattr(debuglog, "emit", recording)
    port = panel.server_address[1]
    cookie = _login(port)

    status, _c, _answer = _http(port, "POST", f"/api/tasks/{task_id}/replan",
                                cookie=cookie)

    assert status == 200
    decisions = [fields for component, kind, fields in seen
                 if (component, kind) == ("replan", "human.replan")]
    assert len(decisions) == 1
    assert decisions[0]["task"] == task_id and decisions[0]["actor"] == "panel"
    assert decisions[0]["decision"] == "re-plan"
    assert decisions[0]["session"] == session


def test_the_panel_relays_a_refusal_and_offers_nothing_for_a_task_no_session_filed(
        panel, conn):
    project = make_project(conn)
    task_id = make_task(conn, project, session=None, created_by="human")
    port = panel.server_address[1]
    cookie = _login(port)

    status, _c, view = _http(port, "GET", f"/api/tasks/{task_id}", cookie=cookie)
    assert view["replan"]["offered"] is False
    assert "no Planner session filed" in view["replan"]["why"]

    status, _c, answer = _http(port, "POST", f"/api/tasks/{task_id}/replan",
                               cookie=cookie)
    assert status == 409 and answer["ok"] is False
    assert "no Planner session filed" in answer["error"]


def test_the_task_view_offers_no_re_plan_for_a_task_that_did_not_fail(panel, conn):
    project = make_project(conn)
    session = make_session(conn, project)
    task_id = make_task(conn, project, state="queued", session=session)
    cookie = _login(panel.server_address[1])
    _status, _c, view = _http(panel.server_address[1], "GET", f"/api/tasks/{task_id}",
                              cookie=cookie)
    assert view["replan"] == {"offered": False, "session": session, "why": None}


def test_the_browser_cannot_reach_tphs_route_around_the_panels(panel, conn, fresh_db):
    """Through the proxy the route is refused: the re-plan is the owner's
    decision, recorded by the panel's own route."""
    project = make_project(conn)
    session = make_session(conn, project)
    task_id = failed_task(conn, project, session)
    cookie = _login(panel.server_address[1])

    status, _c, answer = _http(panel.server_address[1], "POST",
                               f"/tph/tasks/{task_id}/replan", body=b"{}",
                               cookie=cookie)

    assert status == 403
    assert f"/api/tasks/{task_id}/replan" in answer["error"] or \
        "/api/tasks/<id>/replan" in answer["error"]
    assert _events(fresh_db, session) == []


@pytest.mark.parametrize("prefix", ["/tph//", "/tph///", "/tph/./"])
def test_no_spelling_of_the_path_reaches_tphs_route_around_the_panels(
        panel, conn, fresh_db, prefix):
    """The proxy refuses by the path as TPH reads it, not as it was written:
    doubled slashes and a dot segment are refused the same way, and nothing is
    appended to the session."""
    project = make_project(conn)
    session = make_session(conn, project)
    task_id = failed_task(conn, project, session)
    cookie = _login(panel.server_address[1])

    status, _c, answer = _http(panel.server_address[1], "POST",
                               f"{prefix}tasks/{task_id}/replan", body=b"{}",
                               cookie=cookie)

    assert status in (403, 404), answer
    assert _events(fresh_db, session) == []


def test_the_proxy_relays_the_path_tph_reads():
    """What is relayed is the normalised path, so the path the proxy judged is
    the path TPH routes."""
    from planner_panel import proxy
    assert proxy.normalised("//sessions//abc/events") == "/sessions/abc/events"
    assert proxy.normalised("///tasks/4/replan") == "/tasks/4/replan"
    assert proxy.normalised("/./tasks/4/replan") == "/tasks/4/replan"
    assert proxy.normalised("") == "/"
    assert proxy.refused_upstream("//tasks/4/replan")
    assert proxy.refused_upstream("/tasks")
    assert not proxy.refused_upstream("/sessions/abc/messages")


def test_an_unreachable_harness_is_a_refusal_and_no_decision(monkeypatch):
    monkeypatch.setenv("TPH_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("TPH_PANEL_TOKEN", TOKEN)
    with pytest.raises(replan.Refused) as refused:
        replan.request(7, "panel")
    assert refused.value.status == 502
    assert "unreachable" in str(refused.value)


# --- 5. the command line ----------------------------------------------------------------


def test_the_cli_re_plans_through_the_same_function(monkeypatch, capsys):
    calls = []

    def request(task_id, actor, **kwargs):
        calls.append((task_id, actor))
        return {"ok": True, "task": task_id, "session": "s-1", "created": False}

    monkeypatch.setattr(replan, "request", request)
    assert cli.main(["replan", "41"]) == 0
    assert calls == [(41, "cli")]
    out = capsys.readouterr().out
    assert "Task 41" in out and "s-1" in out


def test_the_cli_says_a_refusal_and_fails(monkeypatch, capsys):
    def request(task_id, actor, **kwargs):
        raise replan.Refused(f"Task {task_id} is queued: re-plan is for a failed Task",
                             409)

    monkeypatch.setattr(replan, "request", request)
    assert cli.main(["replan", "41"]) == 1
    assert "Task 41 is queued" in capsys.readouterr().out


def test_the_cli_says_when_the_re_plan_opened_a_new_session(monkeypatch, capsys):
    monkeypatch.setattr(replan, "request", lambda task_id, actor, **kwargs: {
        "ok": True, "task": task_id, "session": "s-2", "created": True})
    assert cli.main(["replan", "41"]) == 0
    assert "archived" in capsys.readouterr().out


def test_the_cli_service_reaches_tph_with_the_one_shared_token():
    """`agentctl replan` asks TPH as the panel's route does, over the network
    the `cli` service already shares with it."""
    import yaml
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    env = services["cli"]["environment"]
    assert env["TPH_PANEL_TOKEN"] == services["panel"]["environment"]["TPH_PANEL_TOKEN"]
    assert "tomsquad" in services["cli"]["networks"]
    assert "tomsquad" in services["tph"]["networks"]
