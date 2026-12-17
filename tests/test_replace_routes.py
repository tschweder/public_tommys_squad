"""tests/test_replace_routes.py — the owner's replace, stop and cancel-plan, as the
panel and the command line offer them.

- **The release of a Replacement** answers what it did to the Task it replaces,
  and a replaced Task with a pull request refuses it with the queue's own
  sentence — through the single release, the plan's release and the go alike.
- **A running Task is stopped, not cancelled.** The owner's cancel of a claimed
  or building Task no longer answers with a bare refusal: the panel says so and
  offers the Stop Request for the epoch it shows, and the command line names the
  command that files one (``agentctl stop <id> --epoch <n>``).
- **Cancelling a plan** is one route, ``POST /api/planning/sessions/<id>/cancel``,
  and one command, ``agentctl cancel-plan <session>``: what was cancelled, what
  was stopped, and what was left because it waits with a pull request.
- **What a Task replaces is shown** where the owner approves it: the Filed
  rail and the Task view.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import cli, queue, spec  # noqa: E402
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
from test_plan_actions import _post, _read  # noqa: E402
from test_replace_cancel_plan import (  # noqa: E402
    _blockers,
    _link,
    _replaces,
    _state,
    _task,
)


def _port(panel) -> int:
    return panel.server_address[1]


def _get(port, path, cookie):
    import json

    status, _, body = _request(port, "GET", path, headers={"Cookie": cookie})
    return status, json.loads(body)


def _cli(fresh_db):
    return lambda: psycopg.connect(fresh_db)


# --- the release ---------------------------------------------------------------------


def test_the_release_of_a_replacement_answers_what_it_did_to_the_replaced_task(
        panel, conn):
    project = make_project(conn)
    make_session(conn, project)
    failed = _task(conn, project, state="failed", session=OTHER_SESSION)
    dependent = _task(conn, project, state="queued", session=OTHER_SESSION,
                      title="the dependent")
    _link(conn, dependent, failed)
    recut = _task(conn, project, title="the re-cut")
    _replaces(conn, recut, failed)
    queue.approve(conn, recut, "panel")
    cookie = _login(_port(panel))

    status, body = _post(_port(panel), f"/api/tasks/{recut}/release", cookie, {})

    assert (status, body["ok"]) == (200, True)
    assert body["replaced"] == {"task": failed, "state": "cancelled",
                                "stopping": False, "epoch": None}
    assert _blockers(conn, dependent) == [recut]


def test_a_replaced_task_with_a_pull_request_refuses_the_release_in_the_queues_words(
        panel, conn):
    project = make_project(conn)
    make_session(conn, project)
    reviewing = _task(conn, project, state="reviewing", session=OTHER_SESSION)
    recut = _task(conn, project, title="the re-cut")
    _replaces(conn, recut, reviewing)
    queue.approve(conn, recut, "panel")
    port = _port(panel)
    cookie = _login(port)

    status, body = _post(port, f"/api/tasks/{recut}/release", cookie, {})
    assert status == 409
    assert f"Task {recut} replaces Task {reviewing}, which is reviewing" in body["error"]

    status, body = _post(port, f"/api/planning/sessions/{SESSION}/release", cookie, {})
    assert status == 409
    assert f"which is reviewing" in body["error"]

    status, body = _post(port, f"/api/planning/sessions/{SESSION}/go", cookie,
                         {"specs": {}})
    assert status == 409
    assert body["problems"] == [body["error"]]
    assert f"Task {recut} replaces Task {reviewing}, which is reviewing" in body["error"]
    assert _state(conn, recut) == "parked" and _state(conn, reviewing) == "reviewing"


def test_the_go_answers_the_replacements_it_carried_out(panel, conn):
    project = make_project(conn)
    make_session(conn, project)
    failed = _task(conn, project, state="failed", session=OTHER_SESSION)
    recut = _task(conn, project, title="the re-cut")
    _replaces(conn, recut, failed)
    port = _port(panel)
    cookie = _login(port)

    status, body = _post(port, f"/api/planning/sessions/{SESSION}/go", cookie,
                         {"specs": _read(port, cookie)})

    assert (status, body["released"]) == (200, [recut])
    [entry] = body["replaced"]
    assert (entry["task"], entry["replaced"], entry["outcome"]) == (
        recut, failed, "cancelled")


def test_the_plans_release_does_not_queue_a_task_another_task_of_the_plan_replaces(
        panel, conn):
    """Released one by one, the old cut would be queued — and workable — before
    its re-cut's release cancels it. It is not released at all: the re-cut's
    release cancels it, and the answer names it under `replaced`."""
    project = make_project(conn)
    make_session(conn, project)
    old = _task(conn, project, title="the old cut")
    recut = _task(conn, project, title="the re-cut")
    _replaces(conn, recut, old)
    queue.approve(conn, old, "panel")
    queue.approve(conn, recut, "panel")
    cookie = _login(_port(panel))

    status, body = _post(_port(panel), f"/api/planning/sessions/{SESSION}/release",
                         cookie, {})

    assert (status, body["ok"]) == (200, True)
    assert body["released"] == [recut]
    assert body["replaced"] == [{"task": recut, "replaced": old,
                                 "state": "cancelled"}]
    assert _state(conn, old) == "cancelled"
    releases = conn.execute("SELECT count(*) FROM task_releases WHERE task_id = %s",
                            (old,)).fetchone()[0]
    conn.commit()
    assert releases == 0


def test_the_release_of_a_replacement_says_that_a_running_replaced_task_is_stopped(
        panel, conn, fresh_db, capsys):
    project = make_project(conn)
    make_session(conn, project)
    building = _task(conn, project, state="building", session=OTHER_SESSION, epoch=3)
    recut = _task(conn, project, title="the re-cut")
    _replaces(conn, recut, building)
    queue.approve(conn, recut, "panel")
    cookie = _login(_port(panel))

    status, body = _post(_port(panel), f"/api/tasks/{recut}/release", cookie, {})

    assert status == 200
    assert body["replaced"] == {"task": building, "state": "building",
                                "stopping": True, "epoch": 3}

    other = _task(conn, project, state="claimed", session=OTHER_SESSION, epoch=2)
    second = _task(conn, project, title="another re-cut")
    _replaces(conn, second, other)
    queue.approve(conn, second, "cli")
    assert cli.main(["release", str(second)], connect=_cli(fresh_db)) == 0
    out = capsys.readouterr().out
    assert (f"it replaces Task {other}, which is claimed: a Stop Request for"
            f" execution e2 ends it at its next Worker boundary") in out


# --- a running Task is stopped, not cancelled ---------------------------------------------


def test_the_panels_cancel_of_a_building_task_offers_the_stop_for_its_epoch(panel, conn):
    project = make_project(conn)
    building = _task(conn, project, state="building", epoch=4)
    cookie = _login(_port(panel))

    status, body = _post(_port(panel), f"/api/tasks/{building}/cancel", cookie, {})

    assert status == 409 and body["ok"] is False
    assert body["stop"] == {"epoch": 4}
    assert "a running Task is stopped, not cancelled" in body["error"]
    assert "e4" in body["error"]
    assert _state(conn, building) == "building"


def test_the_clis_cancel_of_a_running_task_names_the_stop_command(conn, fresh_db,
                                                                  capsys):
    project = make_project(conn)
    claimed = _task(conn, project, state="claimed", epoch=2)

    code = cli._human(argparse.Namespace(task=claimed), _cli(fresh_db), "cancel")

    assert code == 1
    out = capsys.readouterr().out
    assert f"Task {claimed} is claimed" in out
    assert "a running Task is stopped, not cancelled" in out
    assert f"agentctl stop {claimed} --epoch 2" in out
    assert _state(conn, claimed) == "claimed"


def test_the_clis_stop_files_a_stop_request_for_the_epoch_it_names(conn, fresh_db,
                                                                    capsys):
    project = make_project(conn)
    building = _task(conn, project, state="building", epoch=5)

    assert cli.main(["stop", str(building), "--epoch", "4"],
                    connect=_cli(fresh_db)) == 1
    assert "runs execution e5, not e4" in capsys.readouterr().out

    assert cli.main(["stop", str(building), "--epoch", "5"],
                    connect=_cli(fresh_db)) == 0
    assert f"stop requested for Task {building}, execution e5" in (
        capsys.readouterr().out)
    [_refused, granted] = queue.stop_requests(conn, building)
    assert (granted["epoch"], granted["granted"], granted["requested_by"]) == (
        5, True, "cli")


def test_the_clis_release_says_why_a_replacement_is_refused(conn, fresh_db, capsys):
    project = make_project(conn)
    make_session(conn, project)
    done = _task(conn, project, state="needs_rebase", session=OTHER_SESSION)
    recut = _task(conn, project, title="the re-cut")
    _replaces(conn, recut, done)
    queue.approve(conn, recut, "cli")

    code = cli.main(["release", str(recut)], connect=_cli(fresh_db))

    assert code == 1
    assert f"Task {recut} replaces Task {done}, which is needs_rebase" in (
        capsys.readouterr().out)


# --- cancelling a plan ------------------------------------------------------------------------


def _plan(conn):
    project = make_project(conn)
    make_session(conn, project)
    return {state: _task(conn, project, state=state, title=state,
                         epoch=1 if state == "building" else None)
            for state in ("parked", "failed", "building", "reviewing", "done")}


def test_one_route_cancels_a_plan_and_answers_what_it_ended_and_left(panel, conn):
    tasks = _plan(conn)
    cookie = _login(_port(panel))

    status, body = _post(_port(panel), f"/api/planning/sessions/{SESSION}/cancel",
                         cookie, {})

    assert (status, body["ok"]) == (200, True)
    assert body["cancelled"] == [tasks["parked"], tasks["failed"]]
    assert [entry["task"] for entry in body["stopped"]] == [tasks["building"]]
    assert body["left"] == [{"task": tasks["reviewing"], "state": "reviewing"}]
    assert _state(conn, tasks["parked"]) == "cancelled"
    assert _state(conn, tasks["done"]) == "done"


def test_cancelling_a_plan_of_a_session_the_queue_does_not_hold_is_404(panel, conn):
    cookie = _login(_port(panel))
    status, _body = _post(_port(panel), f"/api/planning/sessions/{OTHER_SESSION}/cancel",
                          cookie, {})
    assert status == 404
    status, _body = _post(_port(panel), "/api/planning/sessions/not-a-uuid/cancel",
                          cookie, {})
    assert status == 404


def test_the_clis_cancel_plan_names_what_it_ended_and_left(conn, fresh_db, capsys):
    tasks = _plan(conn)

    code = cli.main(["cancel-plan", SESSION], connect=_cli(fresh_db))

    assert code == 0
    out = capsys.readouterr().out
    assert f"cancelled Task {tasks['parked']}" in out
    assert f"stop requested for Task {tasks['building']}, execution e1" in out
    assert f"left Task {tasks['reviewing']} (reviewing)" in out
    assert _state(conn, tasks["failed"]) == "cancelled"


# --- what a Task replaces is shown --------------------------------------------------------------


def test_the_rail_and_the_task_view_show_what_a_task_replaces(panel, conn):
    project = make_project(conn)
    make_session(conn, project)
    failed = _task(conn, project, state="failed", session=OTHER_SESSION,
                   title="the old cut")
    recut = _task(conn, project, title="the re-cut")
    _replaces(conn, recut, failed)
    port = _port(panel)
    cookie = _login(port)

    _status, rail = _get(port, f"/api/planning/sessions/{SESSION}/tasks", cookie)
    [listed] = rail["tasks"]
    assert listed["replaces"] == {"id": failed, "title": "the old cut",
                                  "state": "failed"}

    _status, view = _get(port, f"/api/tasks/{recut}", cookie)
    assert view["task"]["replaces"] == {"id": failed, "title": "the old cut",
                                        "state": "failed"}
    _status, view = _get(port, f"/api/tasks/{failed}", cookie)
    assert view["task"]["replaces"] is None
    assert view["task"]["replaced_by"] == [{"id": recut, "title": "the re-cut",
                                            "state": "parked"}]
    assert spec.state(conn, recut)["approved"] is False
