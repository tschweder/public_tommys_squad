"""tests/test_worker_retirement.py — retirement as a named human act.

A skill is retired by a human function with a reason; a Worker
profile had no equivalent, so a profile that stopped earning its place was
either left in the folder or deleted by hand from git — and deleting it changes
what every parked Task naming it will do, silently. A retirement is the record:

- **a retirement is a row, written by the panel's role alone**. The
  function is ``SECURITY DEFINER``, EXECUTE is revoked from PUBLIC and granted
  to ``tomsquad_panel``; the builder and the Planner are refused by the
  database, never by a sentence in the route. ``tests/test_queue_roles.py``
  proves that half by connecting as each role that may not;
- **nothing is deleted and no state moved.** ``profiles/<name>.yaml`` and the
  prompt it names stay on disk and stay readable, and a Task already released
  runs to its end (the lifecycle is untouched);
- **a new plan is refused by name, with the reason** — ``create_task`` builds
  its plan through ``stages.plan_from_intent``, which asks
  ``worker_registry.retired_names`` through ``stages.refused_names`` and refuses
  the name with the human's own sentence;
- **the history is a sequence.** Un-retiring writes its own row with its own
  reason; no row is ever updated. ``retired_names`` answers the newest row per
  profile, so an un-retirement restores the name without erasing why it was
  retired;
- **a retirement needs a reason**, refused by the database in its own words and
  by the route with a 400;
- **the registry and the board report it** (the ``registry`` key and the
  ``profiles`` list): a retired name is in ``registry`` with its state and
  absent from the names a plan may use;
- **the panel route** answers the bit the view reads to decide whether to draw
  the control at all — absent, never disabled.

The route cases dispatch through the panel's own router with ``deps.db()``
pointed at the throwaway database, as ``tests/test_profile_editor.py`` does, so
the router's structural rules are exercised rather than restated. No test here
writes a file under the repository's own ``profiles/`` or ``prompts/``.
"""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import board_mcp, profiles, stages, worker_registry  # noqa: E402
from planner_panel import app as panel_app  # noqa: E402
from planner_panel import routes  # noqa: E402
from planner_panel.routes import profiles as profile_routes  # noqa: E402

#: The repository's own profiles tree. Read only: a retirement writes a row and
#: nothing under this directory.
PROFILES = ROOT / "profiles"

#: A built-in test profile, the one a plan's test Stage names by default.
NAME = "testwriter"

REASON = "it did not earn its place any more"
SECOND_REASON = "the replacement is ready"

ACCEPTANCE = "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests/test_thing.py"

PLANNER_ROLE = "tomsquad_planner"
BUILDER_ROLE = "tomsquad_builder"
PANEL_ROLE = "tomsquad_panel"


# --- the marker pattern, as tests/test_release_cli.py states it ------------------
#
# The suite's fresh database is session-scoped and xdist runs one per worker, so
# a whole-table count asserts something about that worker's history rather than
# about this test. Every count below starts from the highest id the table holds
# now, and only rows above it are this test's.


def newest_id(conn) -> int:
    found = conn.execute(
        "SELECT COALESCE(max(id), 0) FROM worker_retirements").fetchone()[0]
    conn.commit()
    return found


def rows_after(conn, marker: int) -> list[dict]:
    found = conn.execute(
        "SELECT id, profile, retired, reason, actor FROM worker_retirements"
        " WHERE id > %s ORDER BY id", (marker,)).fetchall()
    conn.commit()
    return [{"id": row[0], "profile": row[1], "retired": row[2],
             "reason": row[3], "actor": row[4]} for row in found]


def newest_task_id(conn) -> int:
    found = conn.execute("SELECT COALESCE(max(id), 0) FROM tasks").fetchone()[0]
    conn.commit()
    return found


# --- calling the human function --------------------------------------------------


def _as(conn, role: str) -> None:
    conn.rollback()
    conn.execute(f"SET ROLE {role}")
    conn.commit()


def _owner(conn) -> None:
    conn.rollback()
    conn.execute("RESET ROLE")
    conn.commit()


def retire(conn, profile: str = NAME, reason: str = REASON,
           actor: str = "panel") -> int:
    """Retire through the panel's own function, as the panel's role."""
    _as(conn, PANEL_ROLE)
    try:
        found = conn.execute("SELECT tomsquad_retire_worker(%s, %s, %s)",
                             (profile, reason, actor)).fetchone()[0]
        conn.commit()
        return found
    finally:
        _owner(conn)


def unretire(conn, profile: str = NAME, reason: str = SECOND_REASON,
             actor: str = "panel") -> int:
    """Un-retire through the panel's own function, as the panel's role."""
    _as(conn, PANEL_ROLE)
    try:
        found = conn.execute("SELECT tomsquad_unretire_worker(%s, %s, %s)",
                             (profile, reason, actor)).fetchone()[0]
        conn.commit()
        return found
    finally:
        _owner(conn)


def make_project(conn, slug: str = "retire-project") -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]
    conn.commit()
    return project_id


def planner_factory(conn):
    """A connection factory that re-applies the Planner's role per call.

    ``SET ROLE`` is transactional, so a rollback a tool performs reverts it;
    re-installing it before every call keeps each call exercising the Planner's
    role rather than the owner's — which is the role whose grant this file has
    to prove, because a silent ``retired_names`` failure would let the create
    through.
    """
    def factory():
        conn.rollback()
        conn.execute(f"SET ROLE {PLANNER_ROLE}")
        conn.commit()
        return conn

    return factory


def call_tool(factory, tool: str, **args) -> dict:
    """One ``tools/call`` through MCP's door, returning the JSON-RPC result."""
    response = board_mcp.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": tool, "arguments": args}},
        factory,
    )
    return response["result"]


# --- the panel's own router, with the throwaway database --------------------------


@pytest.fixture()
def tree(tmp_path, monkeypatch):
    """A throwaway ``profiles/`` and ``prompts/`` tree holding two profiles."""
    (tmp_path / "profiles").mkdir()
    (tmp_path / "prompts").mkdir()
    for name, stage, scope in ((NAME, "test", ""),
                               ("implementer", "implementation",
                                "scope: project:acme\n")):
        (tmp_path / "prompts" / f"{name}.md").write_text(
            "You do the work.\n", encoding="utf-8")
        (tmp_path / "profiles" / f"{name}.yaml").write_text(
            f"name: {name}\n"
            f"stage: {stage}\n"
            f"{scope}"
            f"system_prompt: prompts/{name}.md\n"
            "allowed_tools: [read_file, write_file, run]\n"
            "max_turns: 40\n"
            "timeout: 900\n",
            encoding="utf-8")
    monkeypatch.setattr(profile_routes, "ROOT", str(tmp_path))
    return tmp_path


@contextmanager
def _db(connection):
    """``deps.db()`` around the test's own connection, as the panel's is."""
    yield connection


def call(connection, method, path, *, body=None, session="test-session",
         csrf=True):
    """One request through the panel's own router."""
    headers = {"x-requested-with": "tomsquad"} if csrf else {}
    router = panel_app.Router()
    routes.register_all(router, routes.Deps(db=lambda: _db(connection)))
    if body is None:
        request = panel_app.Request(method=method, path=path, headers=headers,
                                    session=session)
    else:
        request = panel_app.Request(method=method, path=path, headers=headers,
                                    session=session,
                                    body=json.dumps(body).encode("utf-8"))
    return router.dispatch(request)


def payload(response) -> dict:
    return json.loads(response.body)


# --- 1. the row, the files, and the refusal --------------------------------------


def test_retiring_writes_one_row_and_leaves_the_profile_and_prompt_readable(
        conn):
    """One row with its reason; the two files are still on disk and readable."""
    marker = newest_id(conn)
    file_before = (PROFILES / f"{NAME}.yaml").read_bytes()
    profile = profiles.load_profile(PROFILES / f"{NAME}.yaml")
    prompt = ROOT / profile["system_prompt"]

    written = retire(conn)

    rows = rows_after(conn, marker)
    assert len(rows) == 1, rows
    assert rows[0]["id"] == written
    assert rows[0]["profile"] == NAME
    assert rows[0]["retired"] is True
    assert rows[0]["reason"] == REASON
    assert rows[0]["actor"] == "panel"

    # Nothing is deleted and nothing is rewritten: the file is byte-identical,
    # the prompt is readable, and the loader still loads the profile.
    assert (PROFILES / f"{NAME}.yaml").read_bytes() == file_before
    assert prompt.is_file(), prompt
    assert prompt.read_text(encoding="utf-8").strip()
    assert yaml.safe_load((PROFILES / f"{NAME}.yaml").read_text(
        encoding="utf-8"))["name"] == NAME


def test_create_task_refuses_a_retired_profile_by_name_with_its_reason(conn):
    """The Planner's own ``create_task`` names the profile and the human's reason.

    The call runs as the Planner's role, which is the role that must be able to
    read the retirement: a grant that is missing would make ``retired_names``
    fail silently and the Task would be created.
    """
    make_project(conn, "retire-prop")
    before = newest_task_id(conn)
    retire(conn)

    result = call_tool(
        planner_factory(conn), "create_task", project="retire-prop",
        title="a thing", goal="do a thing", acceptance_criteria=["it works"],
        test_paths=["tests/test_thing.py"], impl_paths=["src/thing.py"],
        acceptance=ACCEPTANCE, profiles={"test": NAME})

    assert result["isError"] is True, result
    said = result["content"][0]["text"]
    assert NAME in said, said
    assert REASON in said, said
    assert "retired" in said, said

    _owner(conn)
    # No Task was created: the refusal is the create's, not a reported error
    # beside a row.
    created = conn.execute(
        "SELECT id FROM tasks WHERE id > %s", (before,)).fetchall()
    conn.commit()
    assert created == []


# --- 2. finishing is not planning ----------------------------------------


def _file_a_queued_task(conn, project_id: int) -> int:
    """A released Task whose plan names the profile, as the queue holds one."""
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, body, acceptance, created_by,"
        " state) VALUES (%s, 'a running task', 'body', %s, 'planner',"
        " 'queued') RETURNING id",
        (project_id, ACCEPTANCE)).fetchone()[0]
    stage_id = conn.execute(
        "INSERT INTO task_stages (task_id, ordinal, type)"
        " VALUES (%s, 1, 'test') RETURNING id", (task_id,)).fetchone()[0]
    conn.execute(
        "INSERT INTO task_workers (stage_id, ordinal, profile) VALUES (%s, 1, %s)",
        (stage_id, NAME))
    conn.commit()
    return task_id


def test_a_released_task_naming_a_retired_profile_runs_to_its_end(conn):
    """Retirement changes what may be planned, not what may finish."""
    project_id = make_project(conn, "retire-running")
    task_id = _file_a_queued_task(conn, project_id)
    assert conn.execute("SELECT state FROM tasks WHERE id = %s",
                        (task_id,)).fetchone()[0] == "queued"

    retire(conn)

    # The legal path a building Task takes, performed after the retirement.
    conn.execute("UPDATE tasks SET state = 'claimed', claimed_by = 'builder-1',"
                 " claim_epoch = 1 WHERE id = %s", (task_id,))
    for state in ("building", "reviewing", "done"):
        conn.execute("UPDATE tasks SET state = %s WHERE id = %s",
                     (state, task_id))
    conn.commit()

    assert conn.execute("SELECT state FROM tasks WHERE id = %s",
                        (task_id,)).fetchone()[0] == "done"
    # And the plan it ran still names the profile: nothing rewrote the Task.
    assert conn.execute(
        "SELECT w.profile FROM task_workers w JOIN task_stages s"
        " ON s.id = w.stage_id WHERE s.task_id = %s",
        (task_id,)).fetchone()[0] == NAME


# --- 3. a reason is required, in the database's own words -------------------------


@pytest.mark.parametrize("reason", [None, "", "   "])
def test_the_database_refuses_a_retirement_without_a_reason(conn, reason):
    marker = newest_id(conn)
    _as(conn, PANEL_ROLE)
    try:
        with pytest.raises(psycopg.Error) as caught:
            conn.execute("SELECT tomsquad_retire_worker(%s, %s, 'panel')",
                         (NAME, reason))
        conn.rollback()
    finally:
        _owner(conn)
    assert "a retirement needs a reason" in str(caught.value)
    assert rows_after(conn, marker) == []


@pytest.mark.parametrize("reason", [None, "", "   "])
def test_the_database_refuses_an_un_retirement_without_a_reason(conn, reason):
    retire(conn)
    marker = newest_id(conn)
    _as(conn, PANEL_ROLE)
    try:
        with pytest.raises(psycopg.Error) as caught:
            conn.execute("SELECT tomsquad_unretire_worker(%s, %s, 'panel')",
                         (NAME, reason))
        conn.rollback()
    finally:
        _owner(conn)
    assert "an un-retirement needs a reason" in str(caught.value)
    assert rows_after(conn, marker) == []


# --- 4. the history is a sequence ------------------------------------------------


def test_un_retiring_writes_its_own_row_and_the_history_keeps_both(conn):
    marker = newest_id(conn)
    retire(conn)
    first = rows_after(conn, marker)[0]
    assert first["retired"] is True

    unretire(conn)
    both = rows_after(conn, marker)
    assert len(both) == 2, both
    assert both[0] == first, "the retirement row was rewritten"
    assert both[1]["profile"] == NAME
    assert both[1]["retired"] is False
    assert both[1]["reason"] == SECOND_REASON
    assert both[1]["actor"] == "panel"
    assert both[1]["id"] > first["id"]

    # The name is nameable again, and the seam says so.
    assert worker_registry.retired_names(conn) == {}
    names = stages.profile_names(str(PROFILES), conn=conn)
    assert NAME in names["test"], names


def test_un_retiring_a_profile_that_is_not_retired_is_refused(conn):
    _as(conn, PANEL_ROLE)
    try:
        with pytest.raises(psycopg.Error) as caught:
            conn.execute("SELECT tomsquad_unretire_worker(%s, %s, 'panel')",
                         (NAME, SECOND_REASON))
        conn.rollback()
    finally:
        _owner(conn)
    assert "is not retired" in str(caught.value)


# --- 5. the projection and the board report it ------------------------------------


def test_the_registry_and_board_status_report_the_retirement(conn):
    """The ``registry`` names it with its state; the ``profiles`` list omits it."""
    make_project(conn, "retire-board")
    retire(conn)

    records = {record["name"]: record
               for record in worker_registry.registry(ROOT, conn=conn)}
    assert records[NAME]["status"] == "retired"
    # The file is still a profile: the record exists and the prompt is named.
    assert records[NAME]["prompt"] == "prompts/testwriter.md"

    names = stages.profile_names(str(PROFILES), conn=conn)
    assert NAME not in names["test"]

    result = call_tool(planner_factory(conn), "board_status",
                       project="retire-board")
    assert result["isError"] is False, result
    answer = json.loads(result["content"][0]["text"])
    registry = {record["name"]: record for record in answer["registry"]}
    assert registry[NAME]["status"] == "retired"
    offered = [entry["name"] for entry in answer["profiles"]["test"]]
    assert NAME not in offered, offered
    _owner(conn)


def test_the_seam_answers_nothing_without_a_connection():
    assert worker_registry.retired_names(None) == {}
    # A connection that cannot answer is not a retirement: the files' verdict
    # stands rather than the projection failing into a refusal.
    assert worker_registry.retired_names(object()) == {}


# --- 6. the panel's routes --------------------------------------------------------


def test_the_route_retires_and_un_retires_with_a_reason(tree, conn):
    marker = newest_id(conn)

    before = payload(call(conn, "GET", f"/api/profiles/{NAME}"))
    assert before["retired"] is False, before
    assert before["retirement"] is None, before

    response = call(conn, "POST", f"/api/profiles/{NAME}/retire",
                    body={"reason": REASON})
    assert response.status == 200, payload(response)
    answered = payload(response)
    assert answered["ok"] is True, answered
    assert answered["profile"] == NAME
    assert answered["retired"] is True
    assert answered["reason"] == REASON

    rows = rows_after(conn, marker)
    assert [row["retired"] for row in rows] == [True], rows

    after = payload(call(conn, "GET", f"/api/profiles/{NAME}"))
    assert after["retired"] is True, after
    assert after["retirement"]["reason"] == REASON, after
    assert after["retirement"]["actor"] == "panel", after
    assert after["profile"]["name"] == NAME
    # The file and its prompt are still there, still readable.
    assert (tree / "profiles" / f"{NAME}.yaml").is_file()
    assert (tree / "prompts" / f"{NAME}.md").is_file()

    response = call(conn, "POST", f"/api/profiles/{NAME}/unretire",
                    body={"reason": SECOND_REASON})
    assert response.status == 200, payload(response)
    answered = payload(response)
    assert answered["ok"] is True and answered["retired"] is False, answered
    assert [row["retired"] for row in rows_after(conn, marker)] == [True, False]

    final = payload(call(conn, "GET", f"/api/profiles/{NAME}"))
    assert final["retired"] is False, final
    assert final["retirement"] is None, final


@pytest.mark.parametrize("body", [{}, {"reason": ""}, {"reason": "   "}])
def test_the_route_refuses_a_missing_or_blank_reason(tree, conn, body):
    marker = newest_id(conn)
    for path in (f"/api/profiles/{NAME}/retire",
                 f"/api/profiles/{NAME}/unretire"):
        response = call(conn, "POST", path, body=body)
        assert response.status == 400, (path, payload(response))
        answered = payload(response)
        assert answered["ok"] is False
        assert "reason" in answered["error"]
    assert rows_after(conn, marker) == []


def test_the_route_refuses_an_unknown_profile(tree, conn):
    marker = newest_id(conn)
    response = call(conn, "POST", "/api/profiles/absent/retire",
                    body={"reason": REASON})
    assert response.status == 404, payload(response)
    answered = payload(response)
    assert answered["ok"] is False
    assert "absent" in answered["error"]
    assert rows_after(conn, marker) == []


def test_a_database_refusal_is_a_409_in_its_own_words(tree, conn):
    call(conn, "POST", f"/api/profiles/{NAME}/retire", body={"reason": REASON})

    response = call(conn, "POST", f"/api/profiles/{NAME}/retire",
                    body={"reason": REASON})
    assert response.status == 409, payload(response)
    answered = payload(response)
    assert answered["ok"] is False
    assert "already retired" in answered["error"]

    # And an un-retirement of a profile that never was one is the function's
    # own sentence too.
    response = call(conn, "POST", "/api/profiles/implementer/unretire",
                    body={"reason": SECOND_REASON})
    assert response.status == 409, payload(response)
    assert "is not retired" in payload(response)["error"]


def test_the_route_needs_the_session_and_the_custom_header(tree, conn):
    marker = newest_id(conn)
    response = call(conn, "POST", f"/api/profiles/{NAME}/retire",
                    body={"reason": REASON}, session=None)
    assert response.status == 401, payload(response)
    response = call(conn, "POST", f"/api/profiles/{NAME}/retire",
                    body={"reason": REASON}, csrf=False)
    assert response.status == 403, payload(response)
    assert rows_after(conn, marker) == []
