"""tests/test_planner_replaces.py — the Planner names what a re-cut replaces.

A Task the Planner cuts again is filed as a new Task that names the one it
replaces (``replaces``), through ``create_task``, an entry of ``create_plan``
or ``update_parked_task``. That is all the Planner does with it: nothing
changes until the owner releases the new Task, and the release — the owner's
— ends the old one and moves its dependents (``tests/test_replace_cancel_plan.py``).

What is pinned here:

- the argument is optional in every filing call and required in none, so it is
  not in the table of required fields;
- a value that names no Task of the project is answered with the Tasks it may
  name, among every other problem of the call at once, and nothing is written;
- a Task that is done cannot be named, and an update cannot name the Task
  itself;
- the name is written by the Planner's own function, on the Task it filed.

Every database call runs under the Planner's role, because the role is the lock.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import planner_tools, queue, spec  # noqa: E402
from test_planner_plan import (  # noqa: E402,F401
    _reset_sink,
    an_entry,
    an_intent,
    as_owner,
    call,
    make_project,
    planner_factory,
)

FILING = ("create_task", "preview_task", "create_plan", "update_parked_task")


def _task(conn, project_id, *, state="failed", title="the old cut") -> int:
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, %s, 'true', 'planner', %s) RETURNING id",
        (project_id, title, state)).fetchone()[0]
    conn.commit()
    return task_id


def _text(result: dict) -> str:
    return result["content"][0]["text"]


def _replaces(conn, task_id):
    as_owner(conn)
    value = conn.execute("SELECT replaces FROM tasks WHERE id = %s",
                         (task_id,)).fetchone()[0]
    conn.commit()
    return value


def _count(conn) -> int:
    as_owner(conn)
    found = conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
    conn.commit()
    return found


def _new_id(text: str) -> int:
    return int(text.split("Task ", 1)[1].split()[0])


# --- the schema -----------------------------------------------------------------------


def _schema(name: str) -> dict:
    [found] = [entry for entry in planner_tools.definitions("planner")
               if entry["name"] == name]
    return found["inputSchema"]


@pytest.mark.parametrize("tool", FILING)
def test_every_filing_call_takes_replaces_and_none_requires_it(tool):
    schema = _schema(tool)
    properties = (schema["properties"]["tasks"]["items"]["properties"]
                  if tool == "create_plan" else schema["properties"])
    assert properties["replaces"]["type"] == "integer"
    # `preview_task` and a plan's entry take `create_task`'s arguments and say
    # so; `create_task` describes each one once, so a model reads it once.
    described = (_schema("create_task")["properties"]["replaces"]
                 if tool in ("preview_task", "create_plan")
                 else properties["replaces"])["description"]
    assert "replaces" in described or "replace" in described
    if tool in ("preview_task", "create_plan"):
        [entry] = [entry for entry in planner_tools.definitions("planner")
                   if entry["name"] == tool]
        assert "`create_task` describes each argument" in entry["description"]
    assert "replaces" not in schema.get("required", [])
    assert "replaces" not in planner_tools.REQUIREMENTS


# --- create_task -------------------------------------------------------------------------


def test_create_task_files_a_replacement_that_names_the_task_it_replaces(conn):
    project = make_project(conn, "recutproj")
    old = _task(conn, project)
    dependent = _task(conn, project, state="queued", title="waits on the old cut")
    conn.execute("INSERT INTO task_dependencies (blocker_id, blocked_id)"
                 " VALUES (%s, %s)", (old, dependent))
    conn.commit()

    result = call(planner_factory(conn), "create_task", project="recutproj",
                  replaces=old, **an_intent())

    assert result["isError"] is False, result
    text = _text(result)
    new = _new_id(text)
    assert f"replaces Task {old}" in text
    assert _replaces(conn, new) == old
    # Nothing else moved: the owner's release carries it out.
    as_owner(conn)
    assert queue.task(conn, old)["state"] == "failed"
    assert conn.execute("SELECT blocker_id FROM task_dependencies WHERE"
                        " blocked_id = %s", (dependent,)).fetchall() == [(old,)]
    conn.commit()
    assert spec.state(conn, new)["approved"] is False
    assert spec.of(queue.task(conn, new), queue.plan(conn, new))["replaces"] == old


def test_a_task_that_is_not_the_projects_is_answered_with_the_tasks_it_may_name(conn):
    project = make_project(conn, "nameproj")
    other = make_project(conn, "elsewhere")
    open_one = _task(conn, project, title="still open")
    _task(conn, project, state="done", title="merged long ago")
    foreign = _task(conn, other, title="another project's")
    before = _count(conn)

    result = call(planner_factory(conn), "create_task", project="nameproj",
                  replaces=foreign, **an_intent(impl_paths=[]))

    assert result["isError"] is True
    text = _text(result)
    assert f"`replaces`: Task {foreign} is not a Task of project nameproj" in text
    assert f"{open_one} (failed) still open" in text
    assert "merged long ago" not in text
    # Every problem at once: the empty `impl_paths` is refused beside it.
    assert planner_tools.required_refusal("impl_paths") in text
    assert _count(conn) == before


def test_a_task_that_does_not_exist_is_answered_with_the_tasks_it_may_name(conn):
    make_project(conn, "emptyproj")

    result = call(planner_factory(conn), "create_task", project="emptyproj",
                  replaces=987654, **an_intent())

    assert result["isError"] is True
    text = _text(result)
    assert "Task 987654 is not a Task of project emptyproj" in text
    assert "this project holds no Task you may name" in text


def test_a_task_that_is_done_cannot_be_replaced(conn):
    project = make_project(conn, "doneproj")
    done = _task(conn, project, state="done")

    result = call(planner_factory(conn), "create_task", project="doneproj",
                  replaces=done, **an_intent())

    assert result["isError"] is True
    assert f"`replaces`: Task {done} is done" in _text(result)


def test_a_value_that_is_not_an_id_is_refused(conn):
    make_project(conn, "shapeproj")

    result = call(planner_factory(conn), "create_task", project="shapeproj",
                  replaces="Task 12", **an_intent())

    assert result["isError"] is True
    assert "`replaces` must be the id of one Task of this project" in _text(result)


def test_preview_task_answers_what_it_would_replace_and_writes_nothing(conn):
    project = make_project(conn, "previewproj")
    old = _task(conn, project)
    before = _count(conn)

    result = call(planner_factory(conn), "preview_task", project="previewproj",
                  replaces=old, **an_intent())

    answer = json.loads(_text(result))
    assert answer["valid"] is True and answer["replaces"] == old
    assert _count(conn) == before


# --- create_plan -------------------------------------------------------------------------


def test_a_plan_cut_from_one_task_names_it_in_every_part(conn):
    project = make_project(conn, "partsproj")
    old = _task(conn, project)

    result = call(planner_factory(conn), "create_plan", project="partsproj",
                  tasks=[an_entry("a", replaces=old, impl_paths=["src/a.py"]),
                         an_entry("b", replaces=old, impl_paths=["src/b.py"],
                                  test_paths=["tests/test_b.py"])])

    assert result["isError"] is False, result
    answer = json.loads(_text(result))
    created = answer["created"]
    assert answer["replaces"] == {"a": old, "b": old}
    assert _replaces(conn, created["a"]) == old
    assert _replaces(conn, created["b"]) == old


def test_a_plan_entry_that_names_no_task_of_the_project_refuses_the_plan(conn):
    make_project(conn, "badplan")
    before = _count(conn)

    result = call(planner_factory(conn), "create_plan", project="badplan",
                  tasks=[an_entry("a"), an_entry("b", replaces=424242,
                                                 impl_paths=["src/b.py"])])

    assert result["isError"] is True
    assert "task 'b': `replaces`: Task 424242 is not a Task of project badplan" in (
        _text(result))
    assert _count(conn) == before


# --- update_parked_task ---------------------------------------------------------------------


def test_update_parked_task_names_what_the_task_replaces_and_makes_it_a_draft(conn):
    project = make_project(conn, "updproj")
    old = _task(conn, project)
    filed = call(planner_factory(conn), "create_task", project="updproj",
                 **an_intent())
    new = _new_id(_text(filed))
    as_owner(conn)
    queue.approve(conn, new, "panel")
    assert spec.state(conn, new)["approved"] is True

    result = call(planner_factory(conn), "update_parked_task", task=new,
                  replaces=old)

    assert result["isError"] is False, result
    assert f"replaces Task {old}" in _text(result)
    assert _replaces(conn, new) == old
    as_owner(conn)
    assert spec.state(conn, new)["approved"] is False


def test_update_parked_task_cannot_name_the_task_itself(conn):
    make_project(conn, "selfproj")
    filed = call(planner_factory(conn), "create_task", project="selfproj",
                 **an_intent())
    new = _new_id(_text(filed))

    result = call(planner_factory(conn), "update_parked_task", task=new, replaces=new)

    assert result["isError"] is True
    assert f"`replaces`: Task {new} cannot replace itself" in _text(result)
    assert _replaces(conn, new) is None
