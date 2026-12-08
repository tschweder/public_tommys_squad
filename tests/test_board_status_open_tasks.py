"""tests/test_board_status_open_tasks.py — the board names the work not merged yet.

The Planner reads a project's code from its default branch: the Project Outline
and ``read_file`` show what is merged and nothing else. A Task that is parked,
queued, in work, under review or failed is work the default branch does not hold
yet, so a Planner that looked only there specified the same logic twice — an
amount parser in one Task, and again inside another filed before the first was
merged.

``board_status`` therefore lists every such Task under ``open``, with its title
and the paths its implementation Worker owns: what is being written, and where.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import board_mcp, debuglog, planner_tools  # noqa: E402

ACCEPTANCE = "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests/test_thing.py"


@pytest.fixture(autouse=True)
def _reset_sink():
    debuglog._reset_state()
    yield
    debuglog._reset_state()


def planner_factory(conn):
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


def call(factory, tool: str, **args) -> dict:
    response = board_mcp.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": tool, "arguments": args}}, factory)
    return response["result"]


def answer_of(result: dict) -> dict:
    assert result["isError"] is False, result["content"][0]["text"]
    return json.loads(result["content"][0]["text"])


def make_project(conn, slug: str) -> None:
    conn.execute("INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)",
                 (slug, f"{slug}-repo"))
    conn.commit()


def file_task(conn, project, title, impl_paths, test="tests/test_thing.py") -> int:
    result = call(planner_factory(conn), "create_task", project=project, title=title,
                  goal=title, acceptance_criteria=["it works"], test_paths=[test],
                  impl_paths=impl_paths,
                  acceptance=ACCEPTANCE.replace("tests/test_thing.py", test))
    assert result["isError"] is False, result["content"][0]["text"]
    as_owner(conn)
    task_id = conn.execute("SELECT max(id) FROM tasks").fetchone()[0]
    conn.commit()
    return task_id


def set_state(conn, task_id, *states) -> None:
    """Walk a Task along the lifecycle as the owner, one legal step at a time."""
    as_owner(conn)
    for state in states:
        conn.execute("UPDATE tasks SET state = %s WHERE id = %s", (state, task_id))
        conn.commit()


def test_board_status_lists_every_open_task_with_its_title_and_impl_paths(conn):
    make_project(conn, "open-board")
    parser = file_task(conn, "open-board", "Parse amounts",
                       ["expenses/amounts.py"], "tests/test_amounts.py")
    report = file_task(conn, "open-board", "Render the report",
                       ["expenses/report.py", "expenses/templates/"],
                       "tests/test_report.py")
    set_state(conn, report, "queued", "claimed", "building", "reviewing")

    board = answer_of(call(planner_factory(conn), "board_status", project="open-board"))

    assert board["open"] == [
        {"id": parser, "title": "Parse amounts", "state": "parked",
         "impl_paths": ["expenses/amounts.py"]},
        {"id": report, "title": "Render the report", "state": "reviewing",
         "impl_paths": ["expenses/report.py", "expenses/templates/"]}]


@pytest.mark.parametrize("walk, listed", [
    ((), True),                                                  # parked
    (("queued",), True),
    (("queued", "claimed", "building"), True),
    (("queued", "claimed", "building", "failed"), True),
    (("queued", "claimed", "building", "reviewing", "done"), False),
    (("cancelled",), False),
])
def test_a_task_is_open_until_it_is_done_or_cancelled(conn, walk, listed):
    make_project(conn, "open-states")
    task_id = file_task(conn, "open-states", "Ship the thing", ["src/thing.py"])
    set_state(conn, task_id, *walk)

    board = answer_of(call(planner_factory(conn), "board_status", project="open-states"))

    assert ([task["id"] for task in board["open"]] == [task_id]) is listed


def test_another_projects_open_tasks_are_not_listed(conn):
    make_project(conn, "open-mine")
    make_project(conn, "open-theirs")
    file_task(conn, "open-theirs", "Their work", ["theirs.py"])

    board = answer_of(call(planner_factory(conn), "board_status", project="open-mine"))

    assert board["open"] == []


def test_the_description_says_what_open_is_for():
    description = next(entry["description"]
                       for entry in planner_tools.definitions("planner")
                       if entry["name"] == "board_status")

    assert "`open`" in description
    assert "impl_paths" in description
    assert "not merged" in description
