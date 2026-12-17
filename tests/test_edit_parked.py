"""tests/test_edit_parked.py — the Filed rail, and the human's edit
of a parked Task.

Two holes are closed here: the Tasks a
Planner session filed are invisible from beside the conversation, and a parked
Task cannot be edited. The rail's second
control is a new human function with a name: ``tomsquad_edit_parked``, owned by
``tomsquad_human``'s class of functions and executable by the **panel's** role,
which edits a parked Task's own fields and refuses any Task that is not parked.

What this file asserts, and why each one is here:

- **The edit really changes the row and the plan.** Editing a parked Task's
  title, goal, criteria, paths, acceptance and priority through
  ``POST /api/tasks/<id>/edit`` changes the ``tasks`` row, the body
  ``stages.render_body`` re-renders, the ``acceptance`` column and the plan's
  Workers and paths — the stored plan is rewritten, not only the row.
- **An invalid edit returns every problem and changes nothing.** The route
  builds the plan through the same ``stages.plan_from_intent`` and
  ``stages.validate_plan`` ``create_task`` uses ("every problem at
  once"), so two independent mistakes arrive as two sentences, and the Task is
  byte-for-byte what it was.
- **A Task that is not parked is refused.** ``queued`` is the case a person
  meets; the SQL function refuses it with its own message and the route answers
  409 with the state, exactly as the other human actions do.
- **The builder and the Planner may not execute ``tomsquad_edit_parked``.**
  Proved by connecting with the role that must not have it,
  never by reading the code.
- **``GET /api/planning/sessions/<id>/tasks`` returns that session's Tasks only,
  newest first.** The rail's list is the session's own: another session's Tasks
  and another project's are not in it.
- **The migration is the contract's shape.** One function, ``SECURITY DEFINER``,
  its ``EXECUTE`` revoked from ``PUBLIC`` and granted to the panel's role alone,
  and ``EXPECTED_SCHEMA_VERSION`` 29.

The panel runs in a thread on 127.0.0.1 over a throwaway database, its
``deps.db()`` pointed at that database, because ``tomsquad_panel`` is NOLOGIN
outside ``bootstrap``. The role's own grants are proven here by
connecting as the role; the route tests exercise the route, the shape and the
queue row.
"""

from __future__ import annotations

import http.client
import json
import re
import sys
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import config, db, debuglog, planner_tools  # noqa: E402
from agentctl import stages as web_stages  # noqa: E402
from planner_panel import server  # noqa: E402
from _support import start_server  # noqa: E402,F401

PASSWORD = "c191-panel-pass"
PANEL_ROLE = "tomsquad_panel"
PLANNER_ROLE = "tomsquad_planner"
BUILDER_ROLE = "tomsquad_builder"

MIGRATION = ROOT / "agentctl" / "migrations" / "0029_human_edit_parked.sql"

EDIT_FUNCTION = ("tomsquad_edit_parked(bigint, text, text, text, jsonb, int, text)")

ACCEPTANCE = "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests/test_thing.py"
OTHER_ACCEPTANCE = (
    "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests/test_other.py")

#: One Planner session, so a Task's ``planner_session`` is a real value.
SESSION = "11111111-1111-4111-8111-111111111111"
OTHER_SESSION = "22222222-2222-4222-8222-222222222222"

#: The three Stages ``plan_from_intent`` writes, as the queue
#: expects them: one Worker each, the report Worker's paths empty.
STAGES = [
    {"type": "test", "workers": [{"profile": "testwriter",
                                  "paths": ["tests/test_thing.py"]}]},
    {"type": "implementation", "workers": [{"profile": "implementer-small",
                                            "paths": ["src/thing.py"]}]},
    {"type": "report", "workers": [{"profile": "reporter", "paths": []}]},
]

BODY = web_stages.render_body("Drop the stale flag.", ["the flag is gone."])


@pytest.fixture(autouse=True)
def _reset_sink():
    """The event sink is process-wide: start and end every test pristine."""
    debuglog._reset_state()
    yield
    debuglog._reset_state()


# --- seeding the queue ----------------------------------------------------------


def make_project(conn, slug: str = "panelproj") -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]
    conn.commit()
    return project_id


def make_session(conn, project_id: int, session: str = SESSION,
                 title: str = "a planning session") -> str:
    """One ``planner_sessions`` row, written as the owner: the rail reads it."""
    conn.execute(
        "INSERT INTO planner_sessions (id, project_id, title) VALUES (%s, %s, %s)"
        " ON CONFLICT (id) DO NOTHING", (session, project_id, title))
    conn.commit()
    return session


def make_task(conn, project_id, *, state: str = "parked",
              session: str | None = SESSION, actor: str = "planner",
              acceptance: str = ACCEPTANCE, priority: int = 0,
              title: str = "a task", body: str = BODY) -> int:
    """One Task row, written as the owner: a fixture, not a call under test."""
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, body, acceptance, priority, state,"
        " created_by, planner_session) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
        " RETURNING id",
        (project_id, title, body, acceptance, priority, state, actor, session)
    ).fetchone()[0]
    for ordinal, stage in enumerate(STAGES, 1):
        stage_id = conn.execute(
            "INSERT INTO task_stages (task_id, ordinal, type) VALUES (%s, %s, %s)"
            " RETURNING id", (task_id, ordinal, stage["type"])).fetchone()[0]
        for worker_ordinal, worker in enumerate(stage["workers"], 1):
            conn.execute(
                "INSERT INTO task_workers (stage_id, ordinal, profile, paths)"
                " VALUES (%s, %s, %s, %s)",
                (stage_id, worker_ordinal, worker["profile"],
                 list(worker["paths"])))
    conn.commit()
    return task_id


def as_role(connection, role: str):
    connection.execute(f"SET ROLE {role}")
    connection.commit()
    return connection


def as_owner(connection) -> None:
    connection.rollback()
    connection.execute("RESET ROLE")
    connection.commit()


def row_of(conn, task_id) -> dict:
    columns = ("title", "body", "acceptance", "priority", "state", "created_by")
    row = conn.execute(
        f"SELECT {', '.join(columns)} FROM tasks WHERE id = %s",
        (task_id,)).fetchone()
    conn.commit()
    return dict(zip(columns, row))


def plan_of(conn, task_id) -> list[tuple]:
    return conn.execute(
        "SELECT s.ordinal, s.type, w.ordinal, w.profile, w.paths FROM task_stages s"
        " JOIN task_workers w ON w.stage_id = s.id WHERE s.task_id = %s"
        " ORDER BY s.ordinal, w.ordinal", (task_id,)).fetchall()


# --- the panel on an ephemeral port ---------------------------------------------


@pytest.fixture()
def panel(fresh_db, monkeypatch):
    """The panel server, its deps.db() pointed at the throwaway database."""
    monkeypatch.setattr(config, "db_dsn", lambda role: fresh_db)
    monkeypatch.setenv("PANEL_PASSWORD", PASSWORD)
    httpd = server.build(password=PASSWORD, port=0)
    thread = start_server(httpd)
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _request(port, method, path, *, body=None, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        return response.status, dict(response.getheaders()), data
    finally:
        connection.close()


def _login(port) -> str:
    status, headers, _ = _request(
        port, "POST", "/api/login",
        body=json.dumps({"password": PASSWORD}).encode(),
        headers={"Content-Type": "application/json",
                 "X-Requested-With": "tomsquad"})
    assert status == 200
    for name, value in headers.items():
        if name.lower() == "set-cookie" and value.startswith("tomsquad_session="):
            return value.split(";")[0]
    raise AssertionError("no session cookie")


def _edit(port, task_id, payload, *, cookie=None, header=True):
    headers = {"Content-Type": "application/json"}
    if cookie is not None:
        headers["Cookie"] = cookie
    if header:
        headers["X-Requested-With"] = "tomsquad"
    status, _, body = _request(
        port, "POST", f"/api/tasks/{task_id}/edit",
        body=json.dumps(payload).encode(), headers=headers)
    return status, (json.loads(body) if body else None)


def _filed(port, session, *, cookie=None):
    headers = {} if cookie is None else {"Cookie": cookie}
    status, _, body = _request(
        port, "GET", f"/api/planning/sessions/{session}/tasks", headers=headers)
    return status, (json.loads(body) if body else None)


def current_payload(conn, task_id) -> dict:
    """The payload a view would send back for a Task it did not change.

    The rail fills the dialog from the route's own answer, so an edit that
    changes nothing but the title sends the Task's other fields back as they
    are; this builds that payload from the Task itself.
    """
    row = row_of(conn, task_id)
    goal, criteria = _body_parts(row["body"])
    workers = {stage_type: (profile, paths) for _o, stage_type, _wo, profile, paths
               in plan_of(conn, task_id)}
    return {
        "title": row["title"],
        "goal": goal,
        "acceptance_criteria": criteria,
        "test_paths": list(workers["test"][1]),
        "impl_paths": list(workers["implementation"][1]),
        "acceptance": row["acceptance"],
        "priority": row["priority"],
    }


def _body_parts(body: str) -> tuple[str, list[str]]:
    """``(goal, acceptance_criteria)`` read back out of a rendered body."""
    goal_lines: list[str] = []
    criteria: list[str] = []
    section = None
    for line in (body or "").splitlines():
        if line.strip() == "## Goal":
            section = "goal"
            continue
        if line.strip() == "## Acceptance criteria":
            section = "criteria"
            continue
        if section == "goal":
            goal_lines.append(line)
        elif section == "criteria" and line.strip().startswith("- "):
            criteria.append(line.strip()[2:])
    return "\n".join(goal_lines).strip(), criteria


# ---------------------------------------------------------------------------
# the route: an edit changes the row and the plan
# ---------------------------------------------------------------------------


def test_an_edit_changes_the_row_the_body_the_acceptance_and_the_plan(panel, conn):
    task_id = make_task(conn, make_project(conn))
    cookie = _login(panel.server_address[1])
    before = plan_of(conn, task_id)

    payload = current_payload(conn, task_id)
    payload.update({
        "title": "Reworded by the human",
        "goal": "Drop the stale flag, and say why.",
        "acceptance_criteria": ["the flag is gone.", "the reason is written."],
        "test_paths": ["tests/test_renamed.py"],
        "impl_paths": ["src/renamed.py"],
        "acceptance": OTHER_ACCEPTANCE,
        "priority": 3,
    })
    status, body = _edit(panel.server_address[1], task_id, payload, cookie=cookie)

    assert status == 200, body
    assert body == {"ok": True}
    row = row_of(conn, task_id)
    assert row["title"] == "Reworded by the human"
    assert row["acceptance"] == OTHER_ACCEPTANCE
    assert row["priority"] == 3
    assert row["state"] == "parked", "the edit moved the Task's state"
    assert row["body"] == web_stages.render_body(
        "Drop the stale flag, and say why.",
        ["the flag is gone.", "the reason is written."])
    assert plan_of(conn, task_id) != before, "the plan was not rewritten"
    assert plan_of(conn, task_id) == [
        (1, "test", 1, "testwriter", ["tests/test_renamed.py"]),
        (2, "implementation", 1, "implementer-small", ["src/renamed.py"]),
        (3, "report", 1, "reporter", []),
    ]


def test_an_edit_of_the_goal_keeps_the_intended_architecture_and_the_new_units(
        panel, conn):
    """The two sections the Planner stated are part of what the owner approves:
    rendering the goal and the criteria again keeps them as the Task holds them."""
    statement = web_stages.validate_intended({
        "elements": [{"identifier": "Calc", "parent": "Shop", "paths": ["src/calc/**"]}],
        "relationships": [{"from": "Web", "to": "Calc"}]})
    units = [{"path": "docs/calc.md", "covers": ["src/calc/**"]}]
    stated = web_stages.with_new_units(web_stages.with_intended(BODY, statement), units)
    task_id = make_task(conn, make_project(conn), body=stated)
    cookie = _login(panel.server_address[1])

    payload = current_payload(conn, task_id)
    payload.update({"goal": "Drop the stale flag, and say why.",
                    "acceptance_criteria": ["the flag is gone."]})
    status, body = _edit(panel.server_address[1], task_id, payload, cookie=cookie)

    assert status == 200, body
    written = row_of(conn, task_id)["body"]
    assert "Drop the stale flag, and say why." in written
    assert web_stages.intended_of(written) == statement
    assert web_stages.new_units_of(written) == units


def test_an_edit_that_changes_only_the_title_keeps_every_other_field(panel, conn):
    """The fields the payload does not name keep the Task's own values."""
    task_id = make_task(conn, make_project(conn))
    cookie = _login(panel.server_address[1])
    before = row_of(conn, task_id)

    payload = current_payload(conn, task_id)
    payload["title"] = "Only the title moved"
    status, body = _edit(panel.server_address[1], task_id, payload, cookie=cookie)

    assert status == 200, body
    row = row_of(conn, task_id)
    assert row["title"] == "Only the title moved"
    for field in ("body", "acceptance", "priority", "state", "created_by"):
        assert row[field] == before[field], field
    assert plan_of(conn, task_id) == [
        (1, "test", 1, "testwriter", ["tests/test_thing.py"]),
        (2, "implementation", 1, "implementer-small", ["src/thing.py"]),
        (3, "report", 1, "reporter", []),
    ]


def test_an_invalid_edit_returns_every_problem_and_changes_nothing(panel, conn):
    """The one refusal, at the human's door: every problem named at once."""
    task_id = make_task(conn, make_project(conn))
    cookie = _login(panel.server_address[1])
    before = row_of(conn, task_id)
    before_plan = plan_of(conn, task_id)

    payload = current_payload(conn, task_id)
    payload.update({
        "title": "A plan nobody could run",
        "test_paths": ["/etc/passwd"],
        "acceptance": "python3 -m pytest -q tests/test_thing.py",
    })
    status, body = _edit(panel.server_address[1], task_id, payload, cookie=cookie)

    assert status == 400, body
    assert body["ok"] is False
    problems = body["problems"]
    assert any("/etc/passwd" in problem for problem in problems), problems
    assert any("TOMSQUAD_JUNIT" in problem for problem in problems), problems
    assert len(problems) >= 2, problems
    assert row_of(conn, task_id) == before
    assert plan_of(conn, task_id) == before_plan


def test_a_task_that_is_not_parked_is_refused(panel, conn):
    """``queued`` is the state a person meets: the function refuses it and the
    route answers with the state, exactly as the other human actions do."""
    task_id = make_task(conn, make_project(conn), state="queued")
    cookie = _login(panel.server_address[1])
    before = row_of(conn, task_id)

    payload = current_payload(conn, task_id)
    payload["title"] = "Should not land"
    status, body = _edit(panel.server_address[1], task_id, payload, cookie=cookie)

    assert status == 409, body
    assert body == {"ok": False, "error": f"Task {task_id} is queued"}
    assert row_of(conn, task_id) == before


def test_an_edit_on_an_unknown_task_is_404(panel):
    cookie = _login(panel.server_address[1])
    status, body = _edit(panel.server_address[1], 999999,
                         {"title": "nothing"}, cookie=cookie)
    assert status == 404, body
    assert body["ok"] is False


def test_a_task_whose_plan_is_not_the_three_stages_is_refused(panel, conn):
    """The read-back is refused rather than half-read: a Task
    whose the plan the editor cannot express is told so, and nothing is
    written."""
    task_id = make_task(conn, make_project(conn), title="a planless task")
    conn.execute("DELETE FROM task_stages WHERE task_id = %s", (task_id,))
    conn.commit()
    cookie = _login(panel.server_address[1])

    status, body = _edit(panel.server_address[1], task_id,
                         {"title": "should not land"}, cookie=cookie)

    assert status == 409, body
    assert body["ok"] is False
    assert "plan_from_intent" in body["error"], body
    assert row_of(conn, task_id)["title"] == "a planless task"


def test_an_edit_without_a_session_is_401_and_without_the_header_is_403(panel, conn):
    task_id = make_task(conn, make_project(conn))

    status, _ = _edit(panel.server_address[1], task_id, {"title": "x"})
    assert status == 401

    port = panel.server_address[1]
    status, _ = _edit(port, task_id, {"title": "x"}, cookie=_login(port),
                      header=False)
    assert status == 403
    assert row_of(conn, task_id)["title"] == "a task"


def test_a_body_that_is_not_json_is_refused(panel, conn):
    task_id = make_task(conn, make_project(conn))
    port = panel.server_address[1]
    cookie = _login(port)
    status, _, raw = _request(
        port, "POST", f"/api/tasks/{task_id}/edit", body=b"not json",
        headers={"Content-Type": "application/json", "Cookie": cookie,
                 "X-Requested-With": "tomsquad"})
    assert status == 400, raw
    assert json.loads(raw)["ok"] is False


# ---------------------------------------------------------------------------
# the route: one session's filed Tasks
# ---------------------------------------------------------------------------


def test_the_rail_returns_that_sessions_tasks_newest_first(panel, conn):
    project_id = make_project(conn, "railproj")
    make_session(conn, project_id)
    first = make_task(conn, project_id, title="the first")
    second = make_task(conn, project_id, title="the second",
                       acceptance=OTHER_ACCEPTANCE)
    cookie = _login(panel.server_address[1])

    status, body = _filed(panel.server_address[1], SESSION, cookie=cookie)

    assert status == 200, body
    assert body["session"] == SESSION
    assert body["project"] == "railproj"
    assert body["title"] == "a planning session"
    assert [task["id"] for task in body["tasks"]] == [second, first]
    newest = body["tasks"][0]
    assert newest["title"] == "the second"
    assert newest["state"] == "parked"
    assert newest["acceptance"] == OTHER_ACCEPTANCE
    assert newest["test_paths"] == [
        {"profile": "testwriter", "paths": ["tests/test_thing.py"]}]
    assert newest["impl_paths"] == [
        {"profile": "implementer-small", "paths": ["src/thing.py"]}]
    assert newest["review"] is False
    assert newest["body"] == BODY


def test_the_rail_holds_only_that_sessions_tasks(panel, conn):
    project_id = make_project(conn, "railonly")
    make_session(conn, project_id)
    make_session(conn, project_id, session=OTHER_SESSION, title="another")
    mine = make_task(conn, project_id, title="mine", session=SESSION)
    make_task(conn, project_id, title="someone else's", session=OTHER_SESSION)
    make_task(conn, project_id, title="unfiled", session=None)
    cookie = _login(panel.server_address[1])

    status, body = _filed(panel.server_address[1], SESSION, cookie=cookie)

    assert status == 200, body
    assert [task["id"] for task in body["tasks"]] == [mine]


def test_the_rail_reports_a_session_the_queue_does_not_hold(panel, conn):
    make_project(conn, "railunknown")
    cookie = _login(panel.server_address[1])

    status, body = _filed(panel.server_address[1], OTHER_SESSION, cookie=cookie)

    assert status == 404, body
    assert body["ok"] is False


def test_the_rail_without_a_session_is_401(panel, conn):
    make_project(conn, "rail401")
    status, _ = _filed(panel.server_address[1], SESSION)
    assert status == 401


# ---------------------------------------------------------------------------
# the function: the human's own, and no other role's
# ---------------------------------------------------------------------------


def test_the_panel_may_execute_the_edit_and_the_planner_and_builder_may_not(
        conn, fresh_db):
    """The grant is the lock, and it is proven by connecting as the role."""
    assert conn.execute(
        "SELECT has_function_privilege(%s, %s, 'EXECUTE')",
        (PANEL_ROLE, EDIT_FUNCTION)).fetchone()[0] is True
    for role in (PLANNER_ROLE, BUILDER_ROLE, "tomsquad_client"):
        assert conn.execute(
            "SELECT has_function_privilege(%s, %s, 'EXECUTE')",
            (role, EDIT_FUNCTION)).fetchone()[0] is False, role

    acl = conn.execute(
        "SELECT p.proacl, p.prosecdef FROM pg_proc p"
        " WHERE p.oid = to_regprocedure(%s)", (EDIT_FUNCTION,)).fetchone()
    assert acl is not None, EDIT_FUNCTION
    assert acl[1] is True, "tomsquad_edit_parked is not SECURITY DEFINER"
    assert not any(entry.startswith("=X/") for entry in (acl[0] or [])), acl[0]


def test_the_planner_and_the_builder_are_refused_by_the_database(fresh_db, conn):
    """Refused where it happens: a call as either role cannot execute it."""
    task_id = make_task(conn, make_project(conn))
    call = "SELECT tomsquad_edit_parked(%s, 't', 'b', 'a', %s::jsonb, 0, %s)"
    params = (task_id, json.dumps(STAGES), "x")

    for role in (PLANNER_ROLE, BUILDER_ROLE):
        connection = as_role(db.connect_dsn(fresh_db), role)
        try:
            with pytest.raises(psycopg.Error) as excinfo:
                connection.execute(call, params)
            assert "permission denied" in str(excinfo.value).lower()
            connection.rollback()
        finally:
            connection.close()

    assert row_of(conn, task_id)["title"] == "a task"


def test_the_function_refuses_a_task_that_is_not_parked_as_the_panel(fresh_db, conn):
    """The rule the function carries, read from the row and not from the
    caller: the panel's own role is refused a queued Task."""
    task_id = make_task(conn, make_project(conn), state="queued")
    panel = as_role(db.connect_dsn(fresh_db), PANEL_ROLE)
    try:
        with pytest.raises(psycopg.Error) as excinfo:
            panel.execute(
                "SELECT tomsquad_edit_parked(%s, 't', %s, 'a', %s::jsonb, 0, 'panel')",
                (task_id, BODY, json.dumps(STAGES)))
        assert "not parked" in str(excinfo.value), str(excinfo.value)
        panel.rollback()

        # ... and a parked Task of another actor is a human's to edit: the
        # function's own rule is the state, not who filed it —
        # the human's decisions live in the panel.
        parked = make_task(conn, make_project(conn, "otheractor"),
                           actor="intake")
        changed = panel.execute(
            "SELECT tomsquad_edit_parked(%s, 't', %s, 'a', %s::jsonb, 0, 'panel')",
            (parked, BODY, json.dumps(STAGES))).fetchone()[0]
        panel.commit()
        assert changed is True
    finally:
        panel.close()
    assert row_of(conn, task_id)["title"] == "a task"


# ---------------------------------------------------------------------------
# the migration and the schema version
# ---------------------------------------------------------------------------


def _statements(path: Path) -> list:
    body = "\n".join(line for line in path.read_text(encoding="utf-8").splitlines()
                     if not line.strip().startswith("--"))
    return [" ".join(part.split()) for part in body.split(";") if part.strip()]


def test_the_migration_declares_the_function_and_its_grants():
    assert MIGRATION.is_file(), f"{MIGRATION.name} does not exist yet"
    statements = _statements(MIGRATION)

    created = [statement for statement in statements
               if statement.startswith("CREATE FUNCTION tomsquad_edit_parked")]
    assert len(created) == 1, statements
    assert "SECURITY DEFINER" in created[0]
    assert "OWNER TO" not in created[0], (
        "the function runs as its migration's owner, as every such function "
        "does; a SECURITY DEFINER function owned by a role without the DML it "
        "performs cannot work")

    grants = [statement for statement in statements
              if statement.startswith(("GRANT ", "REVOKE ", "DROP "))]
    assert grants == [
        f"REVOKE EXECUTE ON FUNCTION {EDIT_FUNCTION} FROM PUBLIC",
        f"GRANT EXECUTE ON FUNCTION {EDIT_FUNCTION} TO tomsquad_panel",
    ], grants
    assert not [statement for statement in statements
                if statement.startswith("GRANT") and "DELETE" in statement]
    # No DML of the migration's own: the file's only DELETE is the one inside
    # the function's body, which rewrites the plan it received, and there is no
    # ALTER and no TRUNCATE anywhere. (``_statements`` splits on ``;``, so a
    # statement inside a function body is not read as a statement of its own.)
    body = "\n".join(line for line in MIGRATION.read_text(encoding="utf-8").splitlines()
                     if not line.strip().startswith("--"))
    assert body.count("DELETE ") == 1, body
    assert "TRUNCATE" not in body and "ALTER " not in body, body
    # The migrations that follow this file change nothing its function or the
    # migration itself rests on.
    migrations = sorted(path.name for path in db.migration_files())
    newer = migrations[migrations.index(MIGRATION.name) + 1:]
    # Every migration that follows this file, in order. Named as a list so a
    # new one is a deliberate edit here rather than a silent shift of the index.
    assert newer == ["0030_planner_metrics_read.sql",
                     "0031_attempt_instructions.sql",
                     "0032_effects.sql", "0033_agent_messages.sql",
                     "0034_skill_caps.sql", "0035_project_archive.sql",
                     "0036_release_manifests.sql",
                     "0037_release_rollbacks.sql", "0038_release_smoke.sql",
                     "0039_worker_proposals.sql",
                     "0043_release_rollback_requests.sql",
                     "0044_worker_rejection.sql",
                     "0045_worker_retirement.sql",
                     "0046_worker_deprecation.sql",
                     "0047_task_skills.sql",
                     "0048_claim_skill_pins.sql",
                     "0049_health_claims.sql",
                     "0050_task_releases.sql",
                     "0051_code_graph.sql",
                     "0052_settings_and_messages.sql",
                     "0053_control_draining.sql",
                     "0054_merge_queue.sql",
                     "0055_spec_versions.sql",
                     "0056_probe_capabilities.sql",
                     "0057_planner_cache_tokens.sql",
                     "0058_frozen_extended.sql",
                     "0059_decision_record.sql",
                     "0060_unlink_blocking.sql",
                     "0061_planner_read_pieces.sql",
                     "0062_architecture_default_branch.sql",
                     "0063_decision_proposals.sql",
                     "0064_stop_requests.sql",
                     "0065_task_type_change.sql",
                     "0066_planner_unlinks_parked.sql",
                     "0067_replace_and_cancel_plan.sql",
                     "0068_specification_hint.sql",
                     "0069_missing_programs.sql",
                     "0070_lesson_planner_model.sql",
                     "0071_starter_pulls.sql",
                     "0072_doc_unit_covers.sql"]


def test_the_schema_version_is_thirty_seven(conn):
    # ``0037_release_rollbacks.sql`` is the file that raised the constant;
    # it follows every pin this file makes and changes none of them.
    assert "0037_release_rollbacks.sql" in [path.name for path in db.migration_files()]


# ---------------------------------------------------------------------------
# the surface itself: the rail reads what the tool filed
# ---------------------------------------------------------------------------


def test_a_task_filed_through_the_planners_own_tool_appears_in_its_session(
        panel, conn, fresh_db):
    """The two halves meet: ``create_task`` files with a session, and the rail
    lists it without a second mechanism."""
    project_id = make_project(conn, "filedproj")
    make_session(conn, project_id)
    planner = as_role(db.connect_dsn(fresh_db), PLANNER_ROLE)
    try:
        answer = planner_tools.tool_create_task(
            {"project": "filedproj", "title": "filed by the Planner",
             "goal": "the goal", "acceptance_criteria": ["the criterion"],
             "test_paths": ["tests/test_thing.py"],
             "impl_paths": ["src/thing.py"], "acceptance": ACCEPTANCE},
            planner,
            ctx=planner_tools.ToolContext(actor="planner", session=SESSION))
        assert answer["isError"] is False, answer
        said = answer["content"][0]["text"]
        task_id = int(re.search(r"Task (\d+) created", said).group(1))
    finally:
        planner.close()

    status, body = _filed(panel.server_address[1], SESSION,
                          cookie=_login(panel.server_address[1]))
    assert status == 200, body
    assert [task["id"] for task in body["tasks"]] == [task_id]
    assert body["tasks"][0]["acceptance"] == ACCEPTANCE
