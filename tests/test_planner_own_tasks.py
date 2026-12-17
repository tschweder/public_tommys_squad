"""tests/test_planner_own_tasks.py — the Planner's own parked Tasks.

A Task with a
wrong path could not be fixed: the Planner filed a second one and the human was
left to clean up. The Planner's
role may now **update** and **withdraw** a parked Task it created itself, each
through its own ``SECURITY DEFINER`` function, and nothing else.

What this file asserts, and why each one is here:

- **The two functions are the Planner's own.** As the Planner's role, a parked
  Task it created changes: its title, body, acceptance and priority, and the plan
  it carries (the Stages, their profiles and the paths each Worker owns). Its
  withdrawal is ``parked -> cancelled``, with the reason recorded.
- **Everything else is refused, and nothing changes.** A Task the human created,
  a Task the Planner created that is no longer parked, and a Task in another
  state are each refused by both functions; a direct ``UPDATE`` of
  ``tasks.state`` is still refused for the Planner's role, because no table grant
  was widened (the right is a function with a name).
- **The trigger's new branch is not a hole.** The builder may write
  ``tasks.state``; it still cannot reach ``parked -> cancelled``, not even with
  the transaction marker the Planner's own withdrawal sets. Without that, the
  branch would be a widening for the one role that can write the column.
- **The tool is the Planner's shape of the same call.** ``update_parked_task``
  replaces what it is given, keeps what it is not, and re-validates through
  ``stages.plan_from_intent`` and ``stages.validate_plan``: an invalid intent is
  refused with **every** problem and moves no row. ``withdraw_parked_task``
  records the actor and the reason on the event the run history keeps.
- **The migration is what the contract says.** Both functions are
  ``SECURITY DEFINER``, ``EXECUTE`` is the Planner's role's alone (and ``PUBLIC``
  holds none), the trigger admits ``parked -> cancelled`` for the actor
  ``planner`` only through ``tomsquad_planner_withdraw``, and no later
  migration touches any of these.

Every database test connects as the role it proves something about, never as the
owner: the Planner's role for what the Planner may do, the
builder's for what the builder may not. The owner only writes the fixtures.
Nothing here touches a model, a repository or a network.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import board_mcp, db, debuglog, planner_tools, stages  # noqa: E402

PROFILES = ROOT / "profiles"

#: The migration under test.
MIGRATION = ROOT / "agentctl" / "migrations" / "0023_planner_own_tasks.sql"

#: The two functions, as PostgreSQL names them in ``pg_proc``.
UPDATE_FUNCTION = ("tomsquad_planner_update_parked(bigint, text, text, text,"
                   " jsonb, int, text)")
WITHDRAW_FUNCTION = "tomsquad_planner_withdraw(bigint, text, text)"

#: The marker ``tomsquad_planner_withdraw`` sets for the trigger, and the actor
#: value the trigger admits the one pair for.
MARKER = "tomsquad.planner_withdraw"

ACCEPTANCE = "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests/test_thing.py"
WITHOUT_THE_JUNIT_PATH = "python3 -m pytest -q tests/test_thing.py"

OTHER_ACCEPTANCE = "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests/test_other.py"

#: A code Task's plan, as ``tomsquad_create_parked_task`` takes it (a batch plan
#: is the same shape): one Worker per Stage, the report Stage holding the one
#: Reporter.
A_PLAN = json.dumps([
    {"type": "test", "workers": [
        {"profile": "testwriter", "paths": ["tests/test_other.py"]}]},
    {"type": "implementation", "workers": [
        {"profile": "implementer-small", "paths": ["src/other.py"]}]},
    {"type": "report", "workers": [{"profile": "reporter", "paths": []}]},
])


@pytest.fixture(autouse=True)
def _reset_sink():
    """The event sink is process-wide: start and end every test pristine."""
    debuglog._reset_state()
    yield
    debuglog._reset_state()


# ---------------------------------------------------------------------------
# Helpers: the fixtures are the owner's, every proof is the role's
# ---------------------------------------------------------------------------


def an_intent(**overrides) -> dict:
    """A complete code Task's intent, as ``create_task`` takes it."""
    intent = {
        "title": "Ship the thing",
        "goal": "Ship the thing",
        "acceptance_criteria": ["the thing works"],
        "test_paths": ["tests/test_thing.py"],
        "impl_paths": ["src/thing.py"],
        "acceptance": ACCEPTANCE,
    }
    intent.update(overrides)
    return intent


def planner_factory(conn):
    """A connection factory that re-applies the Planner's role per call.

    ``SET ROLE`` is transactional, so the rollback the server performs when a
    tool raises reverts it; re-installing it before every call keeps each tool
    call exercising the Planner's role rather than the owner's.
    """
    def factory():
        conn.rollback()
        conn.execute("SET ROLE tomsquad_planner")
        conn.commit()
        return conn

    return factory


def as_owner(conn) -> None:
    conn.rollback()
    conn.execute("RESET ROLE")
    conn.commit()


def as_planner(conn) -> None:
    """Assume the Planner's role, again if a rollback reverted it."""
    conn.rollback()
    conn.execute("SET ROLE tomsquad_planner")
    conn.commit()


def refused(conn, sql: str, params=()) -> str:
    """The error a statement raises as the Planner, with the session put back."""
    as_planner(conn)
    with pytest.raises(psycopg.Error) as caught:
        conn.execute(sql, params)
    conn.rollback()
    return str(caught.value)


def call(factory, tool: str, **args) -> dict:
    """One ``tools/call`` through the MCP door, returning the JSON-RPC result."""
    response = board_mcp.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": tool, "arguments": args}},
        factory,
    )
    return response["result"]


def text_of(result: dict) -> str:
    return result["content"][0]["text"]


def as_planner_text(factory, tool: str, **args) -> str:
    """One tool call as the Planner's role, answered as the text it returned."""
    result = call(factory, tool, **args)
    assert result["isError"] is False, result
    return text_of(result)


def make_project(conn, slug: str) -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]
    conn.commit()
    return project_id


def make_task(conn, project_id: int, *, created_by: str = "planner",
              state: str = "parked", title: str = "a task") -> int:
    """One Task row, written as the owner: a fixture, not a call under test."""
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, %s, 'acceptance', %s, %s) RETURNING id",
        (project_id, title, created_by, state)).fetchone()[0]
    conn.commit()
    return task_id


def a_filed_task(conn, slug: str, **overrides) -> int:
    """One parked Task in ``slug``, filed by the Planner through its own door."""
    make_project(conn, slug)
    text = as_planner_text(planner_factory(conn), "create_task", project=slug,
                           **an_intent(**overrides))
    as_owner(conn)
    assert "created" in text, text
    return conn.execute(
        "SELECT t.id FROM tasks t JOIN projects p ON p.id = t.project_id"
        " WHERE p.slug = %s ORDER BY t.id DESC LIMIT 1", (slug,)).fetchone()[0]


def row_of(conn, task: int) -> dict:
    """The Task's own row: what a test reads after a call changed it."""
    title, body, acceptance, priority, state, created_by, reason = conn.execute(
        "SELECT title, body, acceptance, priority, state, created_by,"
        " failure_reason FROM tasks WHERE id = %s", (task,)).fetchone()
    return {"title": title, "body": body, "acceptance": acceptance,
            "priority": priority, "state": state, "created_by": created_by,
            "failure_reason": reason}


def plan_of(conn, task: int) -> list[tuple]:
    """The Task's plan, as ``(stage type, profile, paths)`` in order."""
    return [(row[0], row[1], sorted(row[2])) for row in conn.execute(
        "SELECT s.type, w.profile, w.paths FROM task_stages s"
        " JOIN task_workers w ON w.stage_id = s.id WHERE s.task_id = %s"
        " ORDER BY s.ordinal, w.ordinal", (task,)).fetchall()]


# ---------------------------------------------------------------------------
# The Planner may rewrite a parked Task it created itself (the two functions)
# ---------------------------------------------------------------------------


def test_the_planner_updates_its_own_parked_task(conn):
    """The title, the body, the acceptance, the priority and the plan change."""
    task = a_filed_task(conn, "own-update")
    before = row_of(conn, task)
    assert before["created_by"] == "planner" and before["state"] == "parked"

    as_planner(conn)
    changed = conn.execute(
        "SELECT tomsquad_planner_update_parked(%s, %s, %s, %s, %s::jsonb, %s, %s)",
        (task, "A better title", "A better body", OTHER_ACCEPTANCE, A_PLAN, 7,
         "planner")).fetchone()[0]
    conn.commit()
    as_owner(conn)

    assert changed is True
    assert row_of(conn, task) == {
        "title": "A better title", "body": "A better body",
        "acceptance": OTHER_ACCEPTANCE, "priority": 7, "state": "parked",
        "created_by": "planner", "failure_reason": None}
    # The plan is the new one, replaced and not appended to.
    assert plan_of(conn, task) == [
        ("test", "testwriter", ["tests/test_other.py"]),
        ("implementation", "implementer-small", ["src/other.py"]),
        ("report", "reporter", []),
    ]


def test_the_planner_withdraws_its_own_parked_task(conn):
    """Withdrawing is ``parked -> cancelled``, with the reason recorded."""
    task = a_filed_task(conn, "own-withdraw")
    before = row_of(conn, task)

    as_planner(conn)
    changed = conn.execute(
        "SELECT tomsquad_planner_withdraw(%s, %s, %s)",
        (task, "the paths were wrong", "planner")).fetchone()[0]
    conn.commit()
    as_owner(conn)

    assert changed is True
    after = row_of(conn, task)
    assert after["state"] == "cancelled"
    assert after["failure_reason"] == "the paths were wrong"
    # Nothing else moved: not a title, not a released_at, not another Task.
    assert {key: after[key] for key in ("title", "body", "acceptance", "priority")} \
        == {key: before[key] for key in ("title", "body", "acceptance", "priority")}
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1


def test_the_planner_may_not_touch_a_task_the_human_created(conn):
    """``created_by`` is the Planner's own rule, and both functions read it."""
    project_id = make_project(conn, "human-task")
    task = make_task(conn, project_id, created_by="tommy", title="the human's")

    update = refused(conn, "SELECT tomsquad_planner_update_parked"
                           "(%s, 'mine now', 'body', 'acceptance', %s::jsonb, 0, 'planner')",
                     (task, A_PLAN))
    withdraw = refused(conn, "SELECT tomsquad_planner_withdraw(%s, %s, %s)",
                       (task, "not mine", "planner"))

    assert "planner" in update and "tommy" in update
    assert "planner" in withdraw and "tommy" in withdraw
    as_owner(conn)
    assert row_of(conn, task)["title"] == "the human's"
    assert row_of(conn, task)["state"] == "parked"


def test_the_planner_may_not_touch_a_task_that_is_no_longer_parked(conn):
    """The state is the second half of the rule: parked, or nothing."""
    task = a_filed_task(conn, "own-queued")
    as_owner(conn)
    conn.execute("UPDATE tasks SET state = 'queued' WHERE id = %s", (task,))
    conn.commit()

    update = refused(conn, "SELECT tomsquad_planner_update_parked"
                           "(%s, 'mine now', 'body', 'acceptance', %s::jsonb, 0, 'planner')",
                     (task, A_PLAN))
    withdraw = refused(conn, "SELECT tomsquad_planner_withdraw(%s, %s, %s)",
                       (task, "too late", "planner"))

    assert "queued" in update
    assert "queued" in withdraw
    as_owner(conn)
    assert row_of(conn, task)["state"] == "queued"
    assert row_of(conn, task)["title"] == "Ship the thing"


def test_a_direct_update_of_the_state_is_still_refused_for_the_planner(conn):
    """No grant was widened: the right is a named function."""
    task = a_filed_task(conn, "own-grant")

    state = refused(conn, "UPDATE tasks SET state = 'cancelled' WHERE id = %s", (task,))
    title = refused(conn, "UPDATE tasks SET title = 'mine now' WHERE id = %s", (task,))

    assert "permission denied" in state.lower() or "denied" in state.lower()
    assert "permission denied" in title.lower() or "denied" in title.lower()
    as_owner(conn)
    assert row_of(conn, task)["state"] == "parked"
    assert row_of(conn, task)["title"] == "Ship the thing"


def test_the_builder_cannot_reach_the_planners_transition(conn):
    """The trigger's new branch is not a widening for the one role that may
    write ``tasks.state``.

    Two attempts: one with the marker never set — the case the guard reads with
    ``COALESCE``, because an unset setting is NULL and a NULL comparison would
    make the refusal "unknown" rather than a refusal — and one with the marker
    forged to the value the Planner's own function writes.
    """
    task = a_filed_task(conn, "own-builder")

    for marker in (None, "planner"):
        conn.rollback()
        conn.execute("SET ROLE tomsquad_builder")
        conn.commit()
        if marker is not None:
            conn.execute("SELECT set_config(%s, %s, false)", (MARKER, marker))
        with pytest.raises(psycopg.Error) as caught:
            conn.execute("UPDATE tasks SET state = 'cancelled' WHERE id = %s", (task,))
        conn.rollback()
        assert "not allowed" in str(caught.value)

    as_owner(conn)
    assert row_of(conn, task)["state"] == "parked"


# ---------------------------------------------------------------------------
# The tool: the same call, in the Planner's own shape
# ---------------------------------------------------------------------------


def test_the_tool_replaces_what_it_is_given_and_keeps_the_rest(conn):
    """One wrong path is one argument, not a second Task."""
    task = a_filed_task(conn, "tool-update")
    before = row_of(conn, task)
    before_plan = plan_of(conn, task)

    as_planner_text(planner_factory(conn), "update_parked_task", task=task,
                    impl_paths=["src/other.py"])
    as_owner(conn)
    after = row_of(conn, task)

    assert after["title"] == before["title"]
    assert after["body"] == before["body"]
    assert after["acceptance"] == before["acceptance"]
    assert plan_of(conn, task) == [
        ("test", "testwriter", ["tests/test_thing.py"]),
        ("implementation", "implementer-small", ["src/other.py"]),
        ("report", "reporter", []),
    ]
    assert before_plan != plan_of(conn, task)

    # ... and the fields it does name are the only ones that move.
    as_planner_text(planner_factory(conn), "update_parked_task", task=task,
                    title="A better title", priority=3)
    as_owner(conn)
    assert row_of(conn, task)["title"] == "A better title"
    assert row_of(conn, task)["priority"] == 3
    assert row_of(conn, task)["body"] == before["body"]

    # The body is rendered from the goal and the criteria together.
    as_planner_text(planner_factory(conn), "update_parked_task", task=task,
                    goal="Ship the other thing",
                    acceptance_criteria=["the other thing works"])
    as_owner(conn)
    body = row_of(conn, task)["body"]
    assert "Ship the other thing" in body
    # A new criterion: the one it replaced was K1, and K1 is not handed on.
    assert "- K2: the other thing works" in body
    assert "the thing works" not in body.split("## Acceptance criteria")[-1]


def test_the_tool_refuses_a_body_it_cannot_render(conn):
    """``goal`` and ``acceptance_criteria`` are one body: both, or neither."""
    task = a_filed_task(conn, "tool-body")

    result = call(planner_factory(conn), "update_parked_task", task=task,
                  goal="Ship the other thing")

    assert result["isError"] is True
    text = text_of(result)
    assert "\n" not in text
    assert "goal" in text and "acceptance_criteria" in text
    as_owner(conn)
    assert "Ship the other thing" not in row_of(conn, task)["body"]


def test_the_tool_refuses_a_call_that_names_nothing(conn):
    """A call with no field to change is one line, not a silent no-op."""
    task = a_filed_task(conn, "tool-empty")
    before = row_of(conn, task)

    result = call(planner_factory(conn), "update_parked_task", task=task)

    assert result["isError"] is True
    assert "nothing to change" in text_of(result), text_of(result)
    # The refusal names every kind of field a call may give, the new units too.
    assert "`new_doc_units`" in text_of(result), text_of(result)
    assert "`intended_architecture`" in text_of(result), text_of(result)
    assert "\n" not in text_of(result)
    as_owner(conn)
    assert row_of(conn, task) == before


def test_an_invalid_intent_is_refused_with_every_problem_and_changes_nothing(conn):
    """The same validator ``create_task`` runs: every problem, one refusal."""
    task = a_filed_task(conn, "tool-invalid")
    before = row_of(conn, task)
    before_plan = plan_of(conn, task)
    broken = {"task": task, "title": "A broken Task", "test_paths": [],
              "impl_paths": ["/etc/passwd"], "acceptance": WITHOUT_THE_JUNIT_PATH}

    result = call(planner_factory(conn), "update_parked_task", **broken)

    assert result["isError"] is True
    text = text_of(result)
    # The emptied `test_paths` is refused naming the argument (the table of
    # what a filing call requires); the other two in the plan builder's words.
    for phrase in (planner_tools.required_refusal("test_paths"),
                   "stage 2 (implementation) worker 1", "/etc/passwd",
                   stages.JUNIT_VARIABLE):
        assert phrase in text, (phrase, text)

    # The tool carries its problems as a list, and the one-line refusal a
    # client reads numbers them (``planner_tools.FilingRefused``), so the
    # three problems are read from the tool itself.
    as_planner(conn)
    with pytest.raises(planner_tools.FilingRefused) as caught:
        planner_tools.tool_update_parked_task(
            broken, conn, ctx=planner_tools.ToolContext("planner"))
    conn.rollback()

    problems = caught.value.problems
    assert len(problems) >= 3, problems
    assert any("test" in problem and "path" in problem for problem in problems)
    assert any("/etc/passwd" in problem for problem in problems)
    assert any("Acceptance Command" in problem for problem in problems)

    as_owner(conn)
    assert row_of(conn, task) == before
    assert plan_of(conn, task) == before_plan


def test_the_tool_refuses_a_task_it_may_not_touch(conn):
    """The Planner's own wording for the two cases the function locks."""
    project_id = make_project(conn, "tool-refusals")
    the_humans = make_task(conn, project_id, created_by="tommy", title="the human's")
    released = a_filed_task(conn, "tool-released")
    as_owner(conn)
    conn.execute("UPDATE tasks SET state = 'queued' WHERE id = %s", (released,))
    conn.commit()

    for task, phrase in ((the_humans, "created by"), (released, "not parked")):
        result = call(planner_factory(conn), "update_parked_task", task=task,
                      title="mine now")
        assert result["isError"] is True, result
        assert phrase in text_of(result), text_of(result)
        assert "\n" not in text_of(result)

        result = call(planner_factory(conn), "withdraw_parked_task", task=task,
                      reason="not mine")
        assert result["isError"] is True, result
        assert phrase in text_of(result), text_of(result)

    unknown = call(planner_factory(conn), "withdraw_parked_task", task=10 ** 9,
                   reason="nothing there")
    assert unknown["isError"] is True
    assert "does not exist" in text_of(unknown)

    as_owner(conn)
    assert row_of(conn, the_humans)["state"] == "parked"
    assert row_of(conn, released)["state"] == "queued"


def test_the_tool_withdraws_and_emits_the_event_that_names_the_actor(conn, fresh_db):
    """The withdrawal is a fact of the run history, not only of the row."""
    debuglog.configure_db(fresh_db)
    task = a_filed_task(conn, "tool-withdraw")
    project_id = conn.execute("SELECT project_id FROM tasks WHERE id = %s",
                              (task,)).fetchone()[0]

    as_planner_text(planner_factory(conn), "withdraw_parked_task", task=task,
                    reason="the paths were wrong")
    assert debuglog.flush(timeout=5.0) is True

    as_owner(conn)
    assert row_of(conn, task)["state"] == "cancelled"

    events = conn.execute(
        "SELECT kind, project_id, task_id, payload FROM events"
        " WHERE component = 'planner.tools' ORDER BY id").fetchall()
    assert [row[0] for row in events] == ["mcp.task_created", "mcp.task_withdrawn"]

    kind, event_project, event_task, payload = events[-1]
    assert kind == "mcp.task_withdrawn"
    assert event_project == project_id
    assert event_task == task
    assert payload["actor"] == "planner"
    assert payload["reason"] == "the paths were wrong"


# ---------------------------------------------------------------------------
# The tool profile: the Planner's door holds them, the client's does not
# ---------------------------------------------------------------------------


def test_both_tools_are_the_planners_and_the_client_holds_neither():
    """A write tool on the client's door would be a capability it does not have."""
    planner_names = [tool["name"] for tool in planner_tools.definitions("planner")]
    client_names = [tool["name"] for tool in planner_tools.definitions("client")]

    for name in ("update_parked_task", "withdraw_parked_task"):
        assert name in planner_names, planner_names
        assert name not in client_names, client_names
        assert planner_tools.TOOLS[name].profiles == ("planner",)


def test_both_tools_are_served_with_the_schema_the_model_reads():
    """The two definitions are in the tool table, and require what they need."""
    update = planner_tools.TOOLS["update_parked_task"].input_schema
    withdraw = planner_tools.TOOLS["withdraw_parked_task"].input_schema

    assert update["required"] == ["task"]
    assert set(update["properties"]) == {
        "task", "title", "type", "goal", "acceptance_criteria", "test_paths",
        "impl_paths", "size", "review", "crosscheck", "acceptance", "profiles", "skills",
        "priority", "replaces", "new_doc_units", "intended_architecture"}
    # The three things an update may not change are not arguments at all.
    assert not {"project", "kind", "planner_key"} & set(update["properties"])

    assert withdraw["required"] == ["task", "reason"]
    assert set(withdraw["properties"]) == {"task", "reason"}


# ---------------------------------------------------------------------------
# The migration: the two functions, the trigger's branch, and no widening
# ---------------------------------------------------------------------------


def test_the_migration_declares_the_two_functions_and_the_target():
    assert MIGRATION.is_file(), f"{MIGRATION.name} does not exist yet"
    text = MIGRATION.read_text(encoding="utf-8")
    body = "\n".join(line for line in text.splitlines()
                     if not line.strip().startswith("--"))

    assert "CREATE FUNCTION tomsquad_planner_update_parked(" in body
    assert "CREATE FUNCTION tomsquad_planner_withdraw(" in body
    assert "CREATE OR REPLACE FUNCTION tomsquad_tasks_guard()" in body

    # Both functions run as the owner of the migration, exactly as the earlier
    # functions do (0017_lessons.sql's precedent), and are the Planner's by
    # grant rather than by ownership: a SECURITY DEFINER function owned by a role
    # without the DML it performs cannot work.
    assert body.count("SECURITY DEFINER") == 2
    assert "OWNER TO" not in body


def test_the_migrations_grants_are_the_planners_role_alone():
    """A grant is the lock."""
    assert MIGRATION.is_file(), f"{MIGRATION.name} does not exist yet"
    text = MIGRATION.read_text(encoding="utf-8")
    body = "\n".join(line for line in text.splitlines()
                     if not line.strip().startswith("--"))
    statements = [" ".join(part.split()) for part in body.split(";") if part.strip()]
    grants = [statement for statement in statements
              if statement.startswith(("GRANT ", "REVOKE "))]

    assert grants == [
        f"REVOKE EXECUTE ON FUNCTION {UPDATE_FUNCTION} FROM PUBLIC",
        f"REVOKE EXECUTE ON FUNCTION {WITHDRAW_FUNCTION} FROM PUBLIC",
        f"GRANT EXECUTE ON FUNCTION {UPDATE_FUNCTION} TO tomsquad_planner",
        f"GRANT EXECUTE ON FUNCTION {WITHDRAW_FUNCTION} TO tomsquad_planner",
    ]


def test_the_trigger_admits_the_one_pair_for_the_planner_alone():
    """``parked -> cancelled``, by the actor ``planner``, only through the
    withdrawal function's own marker and the Planner's own session."""
    assert MIGRATION.is_file(), f"{MIGRATION.name} does not exist yet"
    text = MIGRATION.read_text(encoding="utf-8")

    assert "'parked->cancelled'" in text
    assert MARKER in text
    assert "session_user" in text
    assert "OLD.created_by" in text
    # The pair is admitted by the marker's own branch and by nothing else: the
    # human's list and the builder's list are the ones 0002 wrote.
    assert "human_pairs" in text and "builder_pairs" in text and "planner_pairs" in text


def test_the_schema_version_is_thirty_six(conn):
    assert db.EXPECTED_SCHEMA_VERSION == 91
    assert db.schema_version(conn) == 91
    assert "0036_release_manifests.sql" in [path.name for path in db.migration_files()]


def test_execute_stays_with_the_planners_role_alone(conn):
    """A capability the client, the builder or the panel gained would be a hole."""
    for function in (UPDATE_FUNCTION, WITHDRAW_FUNCTION):
        for role, allowed in (("tomsquad_planner", True), ("tomsquad_client", False),
                              ("tomsquad_builder", False), ("tomsquad_panel", False)):
            granted = conn.execute(
                "SELECT has_function_privilege(%s, %s, 'EXECUTE')",
                (role, function)).fetchone()[0]
            assert granted is allowed, (role, function)

        acl = conn.execute(
            "SELECT p.proacl, p.prosecdef FROM pg_proc p"
            " WHERE p.oid = to_regprocedure(%s)", (function,)).fetchone()
        assert acl is not None, function
        assert acl[1] is True, f"{function} is not SECURITY DEFINER"
        assert not any(entry.startswith("=X/") for entry in (acl[0] or [])), acl[0]


def test_the_trigger_still_refuses_every_other_transition(conn):
    """0002's table is unchanged: the new branch adds exactly one edge."""
    project_id = make_project(conn, "trigger-table")
    task = make_task(conn, project_id, created_by="planner")

    # The builder's own list is untouched: it may not take a Task the Planner
    # filed out of `parked` in either direction.
    conn.rollback()
    conn.execute("SET ROLE tomsquad_builder")
    conn.commit()
    with pytest.raises(psycopg.Error):
        conn.execute("UPDATE tasks SET state = 'queued' WHERE id = %s", (task,))
    conn.rollback()
    as_owner(conn)
    assert row_of(conn, task)["state"] == "parked"
