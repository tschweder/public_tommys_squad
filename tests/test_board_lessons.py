"""tests/test_board_lessons.py — the Planner's read-only lessons tool.

The Planner reads a pass's lessons, with their evidence, through
one read-only tool on the board MCP server, in a session the human started.
The tool creates and changes nothing: the
Planner's existing ``propose_skill`` remains the only way it turns one into a
proposal, and nothing here turns a lesson into a Task.

The tool is a reader of the ``lessons`` table under the Planner's role, which
may select it and nothing more: no INSERT, no UPDATE and no
DELETE. Its answer is capped between lessons — like the architecture tool's
``EXCERPT_LIMIT`` — so a thousand lessons cannot answer a model with an
unbounded prompt. Evidence is data: it is rendered as text and never parsed.

The schema is asserted inside the JSON Schema subset an MCP client accepts, by
the board's own rule (``test_board_mcp.assert_inside_supported_subset``) rather than
assumed, and it carries no write.
"""

from __future__ import annotations

import sys
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import architecture, board_mcp, lessons  # noqa: E402
from _support import _release_debug_sink, _reset_sink  # noqa: E402,F401
from test_board_mcp import (  # noqa: E402
    as_owner,
    assert_inside_supported_subset,
    call,
    no_database,
    planner_factory,
    text_of,
)

PASS = "click-3487"
CASE = "click-3487"
REASON = "3 tests, 1 failure"
EVIDENCE = "red: 3 tests, 1 failure"
GATE = "red"


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------


def a_project(conn, slug: str) -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]
    conn.commit()
    return project_id


def a_task(conn, project_id: int, title: str = "a task") -> int:
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, %s, 'true', 'planner', 'failed') RETURNING id",
        (project_id, title)).fetchone()[0]
    conn.commit()
    return task_id


def a_lesson(conn, *, pass_id: str = PASS, case_slug: str = CASE,
             task_id: int | None = None, gate: str = GATE,
             reason: str = REASON, evidence: str = EVIDENCE,
             stage: str = "implementation", epoch: int = 1) -> int:
    """One lesson, through the module's own writer."""
    return lessons.record(conn, pass_id=pass_id, case_slug=case_slug,
                          task_id=task_id, epoch=epoch, stage=stage, gate=gate,
                          reason=reason, evidence=evidence)


def answer(conn, *, project: str, pass_id: str | None = None) -> tuple:
    """One tool call, with the contract's own ``pass`` argument (a keyword)."""
    arguments = {"project": project}
    if pass_id is not None:
        arguments["pass"] = pass_id
    result = call(planner_factory(conn), "lessons", **arguments)
    return text_of(result), bool(result["isError"])


def a_many_lessons(conn, task_id: int, count: int = 400) -> None:
    """Enough lessons that the default answer cannot fit the cap."""
    for number in range(count):
        a_lesson(conn, pass_id=f"pass-{number:03d}", case_slug=f"case-{number:03d}",
                 task_id=task_id, gate="unknown",
                 reason=f"failure number {number:03d} with a long evidence line "
                        + "x" * 80,
                 evidence="x" * 120)


# ---------------------------------------------------------------------------
# The tool and its schema (the supported subset)
# ---------------------------------------------------------------------------


def lessons_schema() -> dict:
    response = board_mcp.handle(
        {"jsonrpc": "2.0", "id": 5, "method": "tools/list"}, no_database)
    schemas = {tool["name"]: tool["inputSchema"]
               for tool in response["result"]["tools"]}
    return schemas["lessons"]


def test_tools_list_includes_lessons_with_its_arguments():
    """The Planner discovers the tool and what it accepts."""
    schema = lessons_schema()
    assert schema["type"] == "object"
    assert schema["required"] == ["project"]
    assert set(schema["properties"]) == {"project", "pass"}
    # A schema that carried a write would be the one thing this tool may not do.
    assert not {"write", "create", "update", "delete"} & set(schema["properties"])


def test_the_lessons_schema_stays_inside_the_harness_supported_subset():
    assert_inside_supported_subset(lessons_schema())


# ---------------------------------------------------------------------------
# The answer
# ---------------------------------------------------------------------------


def test_the_tool_lists_the_projects_lessons_with_their_evidence(conn):
    project_id = a_project(conn, "lesson-read")
    task_id = a_task(conn, project_id)
    a_lesson(conn, task_id=task_id)
    a_lesson(conn, task_id=task_id, gate="size",
             reason="the diff changed 12 files", evidence="size: 12 files")

    text, is_error = answer(conn, project="lesson-read")

    assert is_error is False, text
    assert PASS in text and CASE in text
    assert GATE in text and REASON in text and EVIDENCE in text
    assert "size" in text and "the diff changed 12 files" in text
    assert lessons.signature(GATE, REASON) in text


def test_the_pass_argument_narrows_the_answer(conn):
    project_id = a_project(conn, "lesson-pass")
    task_id = a_task(conn, project_id)
    a_lesson(conn, task_id=task_id)
    a_lesson(conn, pass_id="click-2447", case_slug="click-2447", task_id=task_id)

    text, is_error = answer(conn, project="lesson-pass", pass_id="click-2447")

    assert is_error is False, text
    assert "click-2447" in text and PASS not in text


def test_an_unknown_project_is_a_one_line_error(conn):
    result = call(planner_factory(conn), "lessons", project="no-such-project")
    assert result["isError"] is True
    assert "no-such-project" in text_of(result)
    assert "\n" not in text_of(result)


def test_a_project_with_no_lessons_says_so(conn):
    a_project(conn, "lesson-empty")

    text, is_error = answer(conn, project="lesson-empty")

    assert is_error is False, text
    assert "no lesson" in text.lower()


def test_a_pass_with_no_lessons_says_so(conn):
    project_id = a_project(conn, "lesson-none")
    a_task(conn, project_id)

    text, is_error = answer(conn, project="lesson-none", pass_id="nothing-ran")

    assert is_error is False, text
    assert "nothing-ran" in text


def test_the_answer_is_capped_between_lessons(conn):
    project_id = a_project(conn, "lesson-cap")
    task_id = a_task(conn, project_id)
    a_many_lessons(conn, task_id)

    text, is_error = answer(conn, project="lesson-cap")

    assert is_error is False, text
    assert len(text.encode("utf-8")) <= architecture.EXCERPT_LIMIT
    assert "capped at" in text


# ---------------------------------------------------------------------------
# Read-only: the Planner's role is the lock
# ---------------------------------------------------------------------------


def test_the_planner_role_reads_the_lessons_and_cannot_write_them(conn):
    project_id = a_project(conn, "lesson-roles")
    task_id = a_task(conn, project_id)
    a_lesson(conn, task_id=task_id)

    text, is_error = answer(conn, project="lesson-roles")
    assert is_error is False, text

    conn.execute("SET ROLE tomsquad_planner")
    assert conn.execute("SELECT count(*) FROM lessons").fetchone()[0] == 1
    conn.commit()
    conn.execute("RESET ROLE")
    conn.commit()

    writes = (
        "INSERT INTO lessons (pass, case_slug, gate, reason, signature)"
        " VALUES ('p', 'c', 'red', 'r', 's')",
        "UPDATE lessons SET reason = 'x'",
        "DELETE FROM lessons",
    )
    for statement in writes:
        conn.execute("SET ROLE tomsquad_planner")
        conn.commit()
        with pytest.raises(psycopg.Error):
            conn.execute(statement)
        conn.rollback()
    as_owner(conn)

    assert conn.execute("SELECT reason FROM lessons").fetchone()[0] == REASON


def test_the_tool_creates_nothing_and_changes_nothing(conn):
    """A read that wrote a row, a Task or a file would not be a read."""
    project_id = a_project(conn, "lesson-quiet")
    task_id = a_task(conn, project_id)
    a_lesson(conn, task_id=task_id)
    before = {
        table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in ("projects", "tasks", "lessons", "skill_proposals",
                      "skill_suggestions")
    }

    text, is_error = answer(conn, project="lesson-quiet")

    assert is_error is False, text
    after = {
        table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in before
    }
    assert after == before


def test_nothing_this_tool_does_turns_a_lesson_into_a_task():
    """The human files the work, or asks the Planner; no tool here creates work.

    Asserted on the module's own source: the lessons tool names neither
    ``create_task`` nor the intake function, so there is no code path from a
    lesson to a Task. The tool functions live in
    ``planner_tools``, so the source read is that module's.
    """
    source = (ROOT / "agentctl" / "planner_tools.py").read_text(encoding="utf-8")
    body = source.split("def tool_lessons", 1)[1].split("\ndef ", 1)[0]
    assert "create_task" not in body
    assert "tomsquad_create_parked_task" not in body
    assert "propose_skill" not in body


def test_the_answer_names_each_lesson_it_read(conn):
    """The text is the lessons the queue holds, and nothing invented."""
    project_id = a_project(conn, "lesson-shape")
    task_id = a_task(conn, project_id)
    a_lesson(conn, task_id=task_id)

    result = call(planner_factory(conn), "lessons", project="lesson-shape")
    assert result["isError"] is False
    text = text_of(result)
    assert PASS in text
    assert lessons.signature(GATE, REASON) in text
