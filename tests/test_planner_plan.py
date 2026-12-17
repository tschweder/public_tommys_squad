"""tests/test_planner_plan.py — preview, a batch plan and the
duplicate guard.

Three holes the Planner diagnosis
named: a Task cannot be seen before it is filed, a feature split into three
Tasks costs three calls plus the links (with ids the Planner learns only
afterwards), and a retried call files a second Task.

What this file asserts, and why each one is here:

- **``preview_task`` writes nothing.** A valid intent answers the normalised
  plan, the Acceptance Command and the rendered body; an invalid one answers
  **every** problem and still moves no row. It is the same validation
  ``create_task`` runs, so the two cannot drift.
- **``create_plan`` is all or nothing.** Three Tasks with local references and
  their Blocking Relations become three parked Tasks and two links in one
  transaction, and the answer maps each ref to the id the queue gave it. One
  invalid Task, a ref used twice, a blocking entry naming an unknown ref, Tasks
  for two projects, or a link that would close a cycle creates nothing at all.
- **A repeated ``planner_key`` cannot file a second Task.** The second call
  returns the first Task's id and says so; the same key in another project is a
  new Task; a null key never collides — and the queue's own partial unique index
  is the lock behind it, not the tool's arithmetic.
- **The migration is what the contract says.** Both columns, the partial unique
  index, ``tomsquad_create_parked_task``'s two trailing defaulted arguments, and
  no grant widened: ``EXECUTE`` stays with the Planner's role alone.

Every database test connects as the Planner's role, because the role is the
lock: a tool that writes something must do it through the functions the
Planner may execute, and a tool that writes nothing must reach none of them.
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

ACCEPTANCE = "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests/test_thing.py"

#: The migration under test.
MIGRATION = ROOT / "agentctl" / "migrations" / "0022_planner_key.sql"

#: The function's new signature, as PostgreSQL names it: the seven arguments it
#: always had, plus the session and the key.
NEW_FUNCTION = ("tomsquad_create_parked_task(text, text, text, text, jsonb, int,"
                " text, text, text)")

OLD_FUNCTION = ("tomsquad_create_parked_task(text, text, text, text, jsonb, int,"
                " text)")


@pytest.fixture(autouse=True)
def _reset_sink():
    """The event sink is process-wide: start and end every test pristine."""
    debuglog._reset_state()
    yield
    debuglog._reset_state()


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


def an_entry(ref: str, **overrides) -> dict:
    """One ``create_plan`` entry: an intent with the plan's local ``ref``."""
    entry = an_intent(**overrides)
    entry["ref"] = ref
    return entry


def expected_plan():
    """The plan and command ``create_task`` builds from :func:`an_intent`'s intent."""
    return stages.plan_from_intent(
        {"test_paths": ["tests/test_thing.py"], "impl_paths": ["src/thing.py"],
         "size": None, "review": None, "profiles": None, "acceptance": ACCEPTANCE},
        profiles_dir=PROFILES)


def planner_factory(conn):
    """A connection factory that re-applies the Planner's role per call.

    ``SET ROLE`` is transactional, so the rollback a tool or the server performs
    reverts it; re-installing it before every call keeps each call exercising the
    Planner's role rather than the owner's.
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


def make_project(conn, slug: str) -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]
    conn.commit()
    return project_id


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


def answer_of(result: dict) -> dict:
    """The JSON object a tool answered with."""
    assert result["isError"] is False, result
    return json.loads(text_of(result))


def count_of(conn, table: str = "tasks") -> int:
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def tasks_of(conn, slug: str) -> list[tuple]:
    return conn.execute(
        "SELECT t.id, t.title, t.state, t.created_by, t.planner_key"
        " FROM tasks t JOIN projects p ON p.id = t.project_id"
        " WHERE p.slug = %s ORDER BY t.id", (slug,)).fetchall()


# ---------------------------------------------------------------------------
# preview_task — create_task's validation, and no write
# ---------------------------------------------------------------------------


def test_preview_answers_the_plan_the_acceptance_and_the_body(conn):
    """A valid intent: the normalised plan, the command and the rendered body."""
    make_project(conn, "plan-preview")
    before = count_of(conn)

    result = call(planner_factory(conn), "preview_task", project="plan-preview",
                  **an_intent())

    answer = answer_of(result)
    plan, acceptance = expected_plan()
    assert answer["valid"] is True
    assert answer["problems"] == []
    assert answer["plan"] == plan
    assert answer["acceptance"] == acceptance == ACCEPTANCE
    assert answer["body"] == stages.render_body("Ship the thing",
                                                ["the thing works"])
    assert count_of(conn) == before


def test_preview_answers_every_problem_of_an_invalid_intent(conn):
    """One refusal naming every problem, and still no row."""
    make_project(conn, "plan-preview-bad")
    before = count_of(conn)

    result = call(planner_factory(conn), "preview_task", project="plan-preview-bad",
                  title="t", goal="g", acceptance_criteria=["c"],
                  test_paths=[], impl_paths=["/etc/passwd"],
                  acceptance="python3 -m pytest -q tests/test_thing.py")

    answer = answer_of(result)
    assert answer["valid"] is False
    problems = answer["problems"]
    # The empty `test_paths` is refused naming the argument it leaves out.
    assert planner_tools.required_refusal("test_paths") in problems, problems
    assert any("/etc/passwd" in problem for problem in problems), problems
    assert any(stages.JUNIT_VARIABLE in problem for problem in problems), problems
    assert answer["plan"] is None and answer["body"] is None
    assert count_of(conn) == before


def test_preview_answers_a_missing_argument_as_a_problem_tool_too(conn):
    """``create_task`` says ``goal`` is required; the preview says the same."""
    make_project(conn, "plan-preview-missing")

    result = call(planner_factory(conn), "preview_task", project="plan-preview-missing",
                  title="t", test_paths=["tests/a.py"], impl_paths=["src/a.py"],
                  acceptance=ACCEPTANCE)

    answer = answer_of(result)
    assert answer["valid"] is False
    assert any("goal" in problem for problem in answer["problems"]), answer


def test_preview_answers_an_unknown_project_as_a_problem(conn):
    """A project the queue does not hold is a preview that cannot be valid."""
    result = call(planner_factory(conn), "preview_task", project="no-such-project",
                  **an_intent())

    answer = answer_of(result)
    assert answer["valid"] is False
    assert any("no-such-project" in problem for problem in answer["problems"]), answer
    assert count_of(conn) == 0


# ---------------------------------------------------------------------------
# create_plan — all of them, or none
# ---------------------------------------------------------------------------


def test_create_plan_creates_three_tasks_and_two_links_and_answers_ref_to_id(conn):
    """The case the diagnosis names: one feature, three Tasks, two links."""
    make_project(conn, "plan-create")

    result = call(planner_factory(conn), "create_plan", project="plan-create",
                  tasks=[an_entry("a", title="A"), an_entry("b", title="B"),
                         an_entry("c", title="C")],
                  blocking=[{"blocked": "c", "blocker": "a"},
                            {"blocked": "c", "blocker": "b"}])

    answer = answer_of(result)
    ids = answer["created"]
    assert set(ids) == {"a", "b", "c"}
    assert len(set(ids.values())) == 3

    as_owner(conn)
    rows = tasks_of(conn, "plan-create")
    assert [row[1] for row in rows] == ["A", "B", "C"]
    assert all(row[2] == "parked" and row[3] == "planner" for row in rows)
    assert [row[0] for row in rows] == [ids["a"], ids["b"], ids["c"]]

    links = conn.execute(
        "SELECT blocker_id, blocked_id FROM task_dependencies ORDER BY blocker_id"
    ).fetchall()
    assert links == [(ids["a"], ids["c"]), (ids["b"], ids["c"])]


# Found with the bmd comparison of 2026-12-13 (vm/squad/turn2.json, event 70):
# the Planner wrote the whole plan — thirteen Tasks — into one create_plan call
# despite the prompt's rule to file more than four in parts. The reply was cut
# off at 32,000 output tokens, nothing ran, and the tokens were paid. In the
# next turn it filed them two at a time (turn4.json). The limit is now the
# schema's, and the tool refuses a larger plan naming the way.


def test_the_schema_says_how_many_tasks_one_call_takes():
    (schema,) = [tool for tool in planner_tools.definitions()
                 if tool["name"] == "create_plan"]
    tasks = schema["inputSchema"]["properties"]["tasks"]
    assert tasks["maxItems"] == planner_tools.PLAN_TASKS_PER_CALL == 4
    assert "link_blocking" in schema["description"]
    assert str(planner_tools.PLAN_TASKS_PER_CALL) in schema["description"]


def test_a_plan_of_thirteen_tasks_is_refused_naming_the_way_and_creates_nothing(
        conn):
    make_project(conn, "plan-large")

    result = call(planner_factory(conn), "create_plan", project="plan-large",
                  tasks=[an_entry(f"A{n}", title=f"T{n}") for n in range(1, 14)],
                  blocking=[{"blocked": "A2", "blocker": "A1"}])

    assert result["isError"] is True
    text = text_of(result)
    assert "13" in text and "at most 4" in text
    assert "create_plan" in text and "create_task" in text
    assert "link_blocking" in text and "nothing was created" in text
    as_owner(conn)
    assert count_of(conn, "tasks") == 0
    assert count_of(conn, "task_dependencies") == 0


def test_a_plan_of_exactly_the_limit_is_created(conn):
    make_project(conn, "plan-four")

    result = call(planner_factory(conn), "create_plan", project="plan-four",
                  tasks=[an_entry(f"A{n}", title=f"T{n}") for n in range(1, 5)],
                  blocking=[{"blocked": "A4", "blocker": "A1"}])

    assert set(answer_of(result)["created"]) == {"A1", "A2", "A3", "A4"}


def test_an_invalid_task_in_a_plan_creates_nothing(conn):
    """The third Task's path is refused: no Task, no link, no partial plan."""
    make_project(conn, "plan-bad")

    result = call(planner_factory(conn), "create_plan", project="plan-bad",
                  tasks=[an_entry("a"), an_entry("b"),
                         an_entry("c", impl_paths=["/etc/passwd"])],
                  blocking=[{"blocked": "c", "blocker": "a"}])

    assert result["isError"] is True
    text = text_of(result)
    assert "/etc/passwd" in text and "c" in text
    as_owner(conn)
    assert count_of(conn, "tasks") == 0
    assert count_of(conn, "task_dependencies") == 0


def test_a_link_that_would_close_a_cycle_creates_nothing(conn):
    """Two links in opposite directions are one cycle, and one refusal."""
    make_project(conn, "plan-cycle")

    result = call(planner_factory(conn), "create_plan", project="plan-cycle",
                  tasks=[an_entry("a"), an_entry("b")],
                  blocking=[{"blocked": "b", "blocker": "a"},
                            {"blocked": "a", "blocker": "b"}])

    assert result["isError"] is True
    assert "cycle" in text_of(result)
    as_owner(conn)
    assert count_of(conn, "tasks") == 0
    assert count_of(conn, "task_dependencies") == 0


def test_a_ref_used_twice_is_refused(conn):
    make_project(conn, "plan-dupe-ref")

    result = call(planner_factory(conn), "create_plan", project="plan-dupe-ref",
                  tasks=[an_entry("a"), an_entry("a", title="the second one")],
                  blocking=[])

    assert result["isError"] is True
    assert "used twice" in text_of(result)
    as_owner(conn)
    assert count_of(conn, "tasks") == 0


def test_a_blocking_entry_naming_an_unknown_ref_is_refused(conn):
    make_project(conn, "plan-unknown-ref")

    result = call(planner_factory(conn), "create_plan", project="plan-unknown-ref",
                  tasks=[an_entry("a"), an_entry("b")],
                  blocking=[{"blocked": "c", "blocker": "a"}])

    assert result["isError"] is True
    text = text_of(result)
    # A refusal this tool wrote, not the door's "unknown tool" (which would
    # carry the letter 'c' inside the word `create_plan`).
    assert "unknown tool" not in text
    assert "no Task in this plan" in text and "'c'" in text
    as_owner(conn)
    assert count_of(conn, "tasks") == 0


def test_tasks_for_two_projects_are_refused(conn):
    """A plan is one project's: a Task naming another project stops all of it."""
    make_project(conn, "plan-one")
    make_project(conn, "plan-two")

    result = call(planner_factory(conn), "create_plan", project="plan-one",
                  tasks=[an_entry("a"), an_entry("b", project="plan-two")],
                  blocking=[])

    assert result["isError"] is True
    assert "plan-two" in text_of(result)
    as_owner(conn)
    assert count_of(conn, "tasks") == 0


def test_a_plan_records_the_session_it_came_from(conn):
    """``ToolContext.session`` is stored as the Task's ``planner_session``."""
    make_project(conn, "plan-session")
    connection = planner_factory(conn)()

    result = planner_tools.tool_create_plan(
        {"project": "plan-session", "tasks": [an_entry("a"), an_entry("b")],
         "blocking": [{"blocked": "b", "blocker": "a"}]},
        connection,
        ctx=planner_tools.ToolContext("planner", session="session-9"))

    assert result["isError"] is False, result
    as_owner(conn)
    sessions = {row[0] for row in conn.execute(
        "SELECT planner_session FROM tasks").fetchall()}
    assert sessions == {"session-9"}


# ---------------------------------------------------------------------------
# The duplicate guard — a repeated planner_key files no second Task
# ---------------------------------------------------------------------------


def test_a_repeated_planner_key_returns_the_first_task_and_files_no_second(conn):
    make_project(conn, "key-one")
    before = count_of(conn)

    first = call(planner_factory(conn), "create_task", project="key-one",
                 planner_key="ship-1", **an_intent())
    assert first["isError"] is False, first
    as_owner(conn)
    task_id = conn.execute("SELECT id FROM tasks WHERE planner_key = 'ship-1'"
                           ).fetchone()[0]
    assert count_of(conn) == before + 1

    second = call(planner_factory(conn), "create_task", project="key-one",
                  planner_key="ship-1", **an_intent())
    assert second["isError"] is False, second
    text = text_of(second)
    assert str(task_id) in text
    assert "already" in text
    assert text != text_of(first)

    as_owner(conn)
    assert count_of(conn) == before + 1
    assert tasks_of(conn, "key-one") == [
        (task_id, "Ship the thing", "parked", "planner", "ship-1")]


def test_the_same_key_in_another_project_is_a_new_task(conn):
    make_project(conn, "key-a")
    make_project(conn, "key-b")

    for slug in ("key-a", "key-b"):
        result = call(planner_factory(conn), "create_task", project=slug,
                      planner_key="shared", **an_intent())
        assert result["isError"] is False, result

    as_owner(conn)
    rows = conn.execute(
        "SELECT p.slug, t.id, t.planner_key FROM tasks t JOIN projects p"
        " ON p.id = t.project_id ORDER BY p.slug").fetchall()
    assert [row[0] for row in rows] == ["key-a", "key-b"]
    assert [row[2] for row in rows] == ["shared", "shared"]
    assert rows[0][1] != rows[1][1]
    assert count_of(conn) == 2


def test_a_null_key_never_collides(conn):
    make_project(conn, "key-null")

    for _ in range(2):
        result = call(planner_factory(conn), "create_task", project="key-null",
                      **an_intent())
        assert result["isError"] is False, result

    as_owner(conn)
    assert count_of(conn) == 2
    assert [row[0] for row in conn.execute(
        "SELECT planner_key FROM tasks ORDER BY id").fetchall()] == [None, None]


def test_the_queue_itself_refuses_a_second_row_with_the_same_key(conn):
    """The partial unique index is the lock; the tool's lookup is not."""
    project_id = make_project(conn, "key-index")
    insert = ("INSERT INTO tasks (project_id, title, acceptance, created_by,"
              " planner_key) VALUES (%s, 't', 'acceptance', 'planner', 'dup')"
              " RETURNING id")
    conn.execute(insert, (project_id,))
    conn.commit()

    with pytest.raises(psycopg.errors.UniqueViolation) as caught:
        conn.execute(insert, (project_id,))
    conn.rollback()

    assert "planner_key" in str(caught.value)
    assert count_of(conn) == 1


# ---------------------------------------------------------------------------
# The migration: the two columns, the index, the signature, and no new grant
# ---------------------------------------------------------------------------


def test_the_migration_declares_the_columns_the_index_and_the_signature():
    text = MIGRATION.read_text(encoding="utf-8")

    assert "ALTER TABLE tasks" in text
    assert "planner_session text" in text
    assert "planner_key text" in text
    assert "CREATE UNIQUE INDEX" in text
    assert "(project_id, planner_key)" in text
    assert "planner_key IS NOT NULL" in text

    # The same function, with the two trailing defaulted arguments: the old
    # seven-argument signature is dropped, so a seven-argument call is not
    # ambiguous between an old and a new overload.
    assert f"DROP FUNCTION {OLD_FUNCTION};" in text
    assert "planner_session text DEFAULT NULL" in text
    assert "planner_key text DEFAULT NULL" in text


def test_the_migration_changes_no_grant_either_way():
    """A grant is the lock: the Planner keeps the same two functions."""
    text = MIGRATION.read_text(encoding="utf-8")
    body = "\n".join(line for line in text.splitlines()
                     if not line.strip().startswith("--"))
    statements = [" ".join(part.split()) for part in body.split(";") if part.strip()]
    grants = [statement for statement in statements
              if statement.startswith(("GRANT ", "REVOKE "))]

    assert grants == [
        f"REVOKE EXECUTE ON FUNCTION {NEW_FUNCTION} FROM PUBLIC",
        f"GRANT EXECUTE ON FUNCTION {NEW_FUNCTION} TO tomsquad_planner",
    ]


def test_the_schema_version_is_thirty_six(conn):
    # Later migrations raised the constant; none of them adds a column to the
    # tasks table or changes either of the two columns below.
    assert db.EXPECTED_SCHEMA_VERSION == 66
    assert db.schema_version(conn) == 66
    assert "0036_release_manifests.sql" in [path.name for path in db.migration_files()]


def test_the_queue_carries_the_two_columns_and_the_index(conn):
    columns = {row[0] for row in conn.execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = 'public' AND table_name = 'tasks'").fetchall()}
    assert {"planner_session", "planner_key"} <= columns

    definitions = [row[0] for row in conn.execute(
        "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public'"
        " AND tablename = 'tasks'").fetchall()]
    assert any("UNIQUE" in definition and "planner_key" in definition
               and "project_id" in definition for definition in definitions), \
        definitions


def test_the_old_seven_argument_signature_is_gone(conn):
    """No overload survives: one function, with the two arguments defaulted."""
    assert conn.execute(
        "SELECT to_regprocedure(%s)", (NEW_FUNCTION,)).fetchone()[0] is not None
    assert conn.execute(
        "SELECT to_regprocedure(%s)", (OLD_FUNCTION,)).fetchone()[0] is None


def test_execute_stays_with_the_planners_role_alone(conn):
    """A capability the client, the builder or the panel gained would be a hole."""
    for role, allowed in (("tomsquad_planner", True), ("tomsquad_client", False),
                          ("tomsquad_builder", False), ("tomsquad_panel", False)):
        granted = conn.execute(
            "SELECT has_function_privilege(%s, %s, 'EXECUTE')",
            (role, NEW_FUNCTION)).fetchone()[0]
        assert granted is allowed, role

    acl = conn.execute(
        "SELECT p.proacl FROM pg_proc p WHERE p.oid = to_regprocedure(%s)",
        (NEW_FUNCTION,)).fetchone()
    assert acl is not None, NEW_FUNCTION
    assert not any(entry.startswith("=X/") for entry in (acl[0] or [])), acl[0]