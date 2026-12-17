"""tests/test_planner_skills.py — the Planner names a Task's skills.

The approved skills form
a library; a Task carries the set the **Planner** chose from it, and the Planner
names that set when it files the Task. A Task naming none keeps the default rule: it
takes every active Worker skill for its project and Stage type. No Worker gains
anything — no tool, no file where a skill is read, and no way to add a name to
its own briefing.

What this file asserts, and why each one is here:

- **A named set is stored, in the order given.** ``create_task`` with
  ``skills: ["a", "b"]`` stores both, as given, on the Task's own row.
- **One refusal names every problem.** An unknown name, an inactive approval and
  a name declaring a Stage type the Task does not run are refused together, in
  one message, and no Task is written.
- **Naming none is still the default rule.** The Task stores the empty list and the
  injection seam still carries the active skills for its project and Stage type.
- **The three tools agree.** ``update_parked_task`` and ``preview_task`` refuse
  in the same words ``create_task`` uses, so a Planner reads one sentence for one
  mistake whichever door it used.
- **The refusal is the database's too.** The Planner's role filing through SQL
  rather than through the tool is refused with the same sentences: the tool is
  the Planner's wording, the function is the lock.
- **No Worker gains anything.** No tool result carries a skill's body, no file is
  written anywhere by the call, and the approved tool lists still hold only the
  Worker tools.

``_load_skills`` is called directly — with the claim's own pins, which are
the only set an attempt loads — to prove the injected set is unchanged for
a Task that names none: it is still the default rule, now resolved at the claim.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import psycopg
import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import (  # noqa: E402
    board_mcp, carry, db, debuglog, planner_tools, queue, skills,
)
from planner_panel.routes import tasks as task_route  # noqa: E402

ACCEPTANCE = "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests/test_thing.py"

#: The migration, named by its amended prefix (the original 0041 was
#: stale; 0043-0046 are taken, so this is the next free prefix above 0046).
MIGRATION = ROOT / "agentctl" / "migrations" / "0047_task_skills.sql"

#: The Planner's skill-writing function, as PostgreSQL names it.
SKILLS_FUNCTION = "tomsquad_planner_set_task_skills(bigint, text[], text)"

#: A code Task's plan, as ``validate_plan`` takes it: one Worker per Stage.
PLAN = [
    {"type": "test",
     "workers": [{"profile": "testwriter", "paths": ["tests/test_thing.py"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": ["src/thing.py"]}]},
    {"type": "report", "workers": [{"profile": "reporter", "paths": []}]},
]

CREATE_PARKED = ("SELECT tomsquad_create_parked_task(%s, %s, %s, %s, %s::jsonb,"
                 " %s, %s)")


@pytest.fixture(autouse=True)
def _reset_sink():
    """The event sink is process-wide: start and end every test pristine."""
    debuglog._reset_state()
    yield
    debuglog._reset_state()


# ---------------------------------------------------------------------------
# Fixtures: the owner writes them, the Planner's role performs each call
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


def make_project(conn, slug: str) -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]
    conn.commit()
    return project_id


def add_skill(conn, project_id, name, stages_declared, *, active=True,
              body=None, version=1) -> int:
    """One approved Worker skill, as ``tomsquad_approve_skill`` stores it.

    The body's sha256 is the hash approval records, so ``_load_skills`` carries
    it rather than reporting a mismatch.
    """
    body = body if body is not None else f"The {name} guidance.\n"
    skill_id = conn.execute(
        "INSERT INTO skills (audience, project_id, name, stages, active,"
        " current_version) VALUES ('worker', %s, %s, %s, %s, %s) RETURNING id",
        (project_id, name, stages_declared, active, version)).fetchone()[0]
    if version >= 1:
        conn.execute(
            "INSERT INTO skill_versions (skill_id, version, body, sha256,"
            " approved_by) VALUES (%s, %s, %s, %s, 'tommy')",
            (skill_id, version, body, skills.sha256(body)))
    conn.commit()
    return skill_id


def planner_factory(conn):
    """A connection factory that re-applies the Planner's role per call."""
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
    conn.rollback()
    conn.execute("SET ROLE tomsquad_planner")
    conn.commit()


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


def stored_skills(conn, slug: str) -> list[str]:
    """The newest Task of ``slug``, as the skills its own row carries."""
    as_owner(conn)
    row = conn.execute(
        "SELECT t.skills FROM tasks t JOIN projects p ON p.id = t.project_id"
        " WHERE p.slug = %s ORDER BY t.id DESC LIMIT 1", (slug,)).fetchone()
    assert row is not None, f"no Task was filed in {slug}"
    return list(row[0])


def newest_task(conn, slug: str) -> int:
    as_owner(conn)
    return conn.execute(
        "SELECT t.id FROM tasks t JOIN projects p ON p.id = t.project_id"
        " WHERE p.slug = %s ORDER BY t.id DESC LIMIT 1", (slug,)).fetchone()[0]


def tree_digest() -> dict[str, str]:
    """Every file under the paths a skill is read or validated from, hashed.

    A tool call that wrote one byte here — a skill file, a profile, a config
    list — would change its digest. Caches are not files the system wrote for a
    model to read, so ``__pycache__`` is left out.
    """
    roots = ("agentctl", "config", "profiles", "prompts", ".agents")
    digest = {}
    for name in roots:
        base = ROOT / name
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                digest[str(path.relative_to(ROOT))] = hashlib.sha256(
                    path.read_bytes()).hexdigest()
    return digest


# ---------------------------------------------------------------------------
# A named set is stored, in the order given
# ---------------------------------------------------------------------------


def test_create_task_stores_the_names_in_the_order_given(conn):
    project_id = make_project(conn, "naming")
    add_skill(conn, project_id, "retry-lesson", ["implementation"])
    add_skill(conn, project_id, "type-first", ["test"])

    result = call(planner_factory(conn), "create_task", project="naming",
                  skills=["retry-lesson", "type-first"], **an_intent())
    assert result["isError"] is False, text_of(result)

    # Both, in the order the Planner gave them — not sorted, not reversed.
    assert stored_skills(conn, "naming") == ["retry-lesson", "type-first"]
    # The answer names the set; it never carries a skill's text.
    assert "retry-lesson" in text_of(result)


# ---------------------------------------------------------------------------
# One refusal names every problem
# ---------------------------------------------------------------------------


def test_an_unknown_an_inactive_and_a_wrong_stage_skill_are_one_refusal(conn):
    project_id = make_project(conn, "refusals")
    add_skill(conn, project_id, "old-lesson", ["implementation"], active=False)
    add_skill(conn, project_id, "docs-only", ["docs"])

    result = call(planner_factory(conn), "create_task", project="refusals",
                  skills=["no-such-skill", "old-lesson", "docs-only"],
                  **an_intent())

    assert result["isError"] is True, text_of(result)
    refusal = text_of(result)
    for problem in ("unknown skill 'no-such-skill'",
                    "skill 'old-lesson' is inactive",
                    "skill 'docs-only' declares no Stage this Task runs"):
        assert problem in refusal, refusal
    # One message, every problem: the three sentences are separated, not three
    # round trips.
    assert refusal.count(";") >= 2, refusal
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# Naming none is still the default rule
# ---------------------------------------------------------------------------


def test_a_task_naming_none_stores_the_empty_list_and_keeps_c47s_rule(conn):
    project_id = make_project(conn, "unnamed")
    add_skill(conn, project_id, "implementation-lesson", ["implementation"])

    result = call(planner_factory(conn), "create_task", project="unnamed",
                  **an_intent())
    assert result["isError"] is False, text_of(result)

    assert stored_skills(conn, "unnamed") == []
    # The default rule, unchanged: the active skill for the Stage type reaches the
    # Worker even though the Task named none. That set is pinned at the claim,
    # so the loader is handed the claim's own pins.
    as_owner(conn)
    task_id = conn.execute(
        "SELECT t.id FROM tasks t JOIN projects p ON p.id = t.project_id"
        " WHERE p.slug = %s ORDER BY t.id DESC LIMIT 1", ("unnamed",)).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    claim = queue.claim(conn, project_id, "tester-1", 300, 1)
    assert claim is not None and claim.task["id"] == task_id
    carried = carry._load_skills(conn, claim.task["skill_pins"], project_id,
                                 "implementation", {})
    assert [name for name, _version, _body in carried] == [
        "implementation-lesson"]


# ---------------------------------------------------------------------------
# The three tools agree, and the database is the lock
# ---------------------------------------------------------------------------


def test_update_and_preview_refuse_with_create_tasks_words(conn):
    project_id = make_project(conn, "same-words")
    add_skill(conn, project_id, "old-lesson", ["implementation"], active=False)
    add_skill(conn, project_id, "docs-only", ["docs"])
    bad = ["no-such-skill", "old-lesson", "docs-only"]

    created = call(planner_factory(conn), "create_task", project="same-words",
                   skills=bad, **an_intent())
    assert created["isError"] is True
    words = text_of(created)

    filed = call(planner_factory(conn), "create_task", project="same-words",
                 **an_intent())
    assert filed["isError"] is False, text_of(filed)
    task_id = newest_task(conn, "same-words")

    updated = call(planner_factory(conn), "update_parked_task", task=task_id,
                   skills=bad)
    assert updated["isError"] is True, text_of(updated)
    assert text_of(updated) == words

    previewed = call(planner_factory(conn), "preview_task", project="same-words",
                     skills=bad, **an_intent())
    assert previewed["isError"] is False, text_of(previewed)
    answer = json.loads(text_of(previewed))
    assert answer["valid"] is False
    assert answer["problems"] == [words]


def test_the_planner_role_filing_through_sql_is_refused_with_the_same_words(conn):
    project_id = make_project(conn, "sql-door")
    add_skill(conn, project_id, "old-lesson", ["implementation"], active=False)
    add_skill(conn, project_id, "docs-only", ["docs"])

    as_planner(conn)
    task = conn.execute(
        CREATE_PARKED,
        ("sql-door", "Ship the thing", "body", ACCEPTANCE, json.dumps(PLAN), 0,
         "planner")).fetchone()[0]
    with pytest.raises(psycopg.Error) as caught:
        conn.execute("SELECT tomsquad_planner_set_task_skills(%s, %s, %s)",
                     (task, ["no-such-skill", "old-lesson", "docs-only"],
                      "planner"))
    conn.rollback()
    words = str(caught.value)
    for problem in ("unknown skill 'no-such-skill'",
                    "skill 'old-lesson' is inactive",
                    "skill 'docs-only' declares no Stage this Task runs"):
        assert problem in words, words
    as_owner(conn)
    # The refusal rolled the filing back: no Task exists.
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# No Worker gains anything
# ---------------------------------------------------------------------------


def test_no_tool_result_reaches_a_worker_and_no_file_is_written(conn):
    project_id = make_project(conn, "inert")
    body = "The retry-lesson guidance: retry once, then stop.\n"
    add_skill(conn, project_id, "retry-lesson", ["implementation"], body=body)

    before = tree_digest()
    result = call(planner_factory(conn), "create_task", project="inert",
                  skills=["retry-lesson"], **an_intent())
    assert result["isError"] is False, text_of(result)

    answer = text_of(result)
    assert "retry-lesson" in answer
    assert body.strip() not in answer
    # Nothing was written where a skill, a profile or a tool list is read.
    assert tree_digest() == before

    # No Worker tool was added anywhere: every tool the approved list names is one
    # of the Worker profiles' own tools, and no tool is named for skills — a skill
    # is text, never a capability.
    approved = yaml.safe_load(
        (ROOT / "config" / "tool_lists.yaml").read_text(encoding="utf-8"))
    worker_tools = set()
    for entry in approved["stage_types"].values():
        worker_tools.update(entry)
    from agentctl import profiles as profiles_module
    assert worker_tools <= set(profiles_module.TOOLS)
    assert not any("skill" in tool for tool in worker_tools)
    for path in sorted((ROOT / "profiles").glob("*.yaml")):
        profile = yaml.safe_load(path.read_text(encoding="utf-8"))
        allowed = set(profile.get("allowed_tools") or ())
        assert allowed <= set(profiles_module.TOOLS), path.name
        assert not any("skill" in tool for tool in allowed), path.name


def test_the_task_view_lists_the_chosen_names_and_says_what_none_means(conn):
    row = {
        "id": 7, "title": "Ship the thing", "body": "", "state": "parked",
        "kind": "code", "priority": 0, "created_by": "planner",
        "created_at": None, "released_at": None, "updated_at": None,
        "branch": None, "pr_number": None, "pr_url": None,
        "failure_reason": None, "skills": ["retry-lesson", "type-first"],
    }
    assert task_route._task(row, "demo")["skills"] == [
        "retry-lesson", "type-first"]
    row["skills"] = []
    assert task_route._task(row, "demo")["skills"] == []

    # The Task view draws the names, and an unnamed Task says what it takes.
    view = (ROOT / "planner_panel" / "public" / "view-board.js").read_text(
        encoding="utf-8")
    assert "task.skills" in view
    assert "every active skill for its Stage" in view


def test_validate_plan_refuses_a_malformed_skill_name():
    from agentctl import stages

    with pytest.raises(stages.StagesError) as caught:
        stages.validate_plan(PLAN, ACCEPTANCE,
                             skills=["Not-Kebab", "Not-Kebab"])
    message = str(caught.value)
    assert "not kebab-case" in message
    assert "named twice" in message

    # A plan with no skills, or a valid set, validates exactly as before.
    assert stages.validate_plan(PLAN, ACCEPTANCE) == stages.validate_plan(
        PLAN, ACCEPTANCE, skills=["retry-lesson"])


def test_parse_skill_list_refuses_every_problem_in_one_message():
    with pytest.raises(planner_tools.ToolError) as caught:
        planner_tools.parse_skill_list(["retry-lesson", "retry-lesson", 7])
    message = str(caught.value)
    assert "skill 'retry-lesson' is named twice" in message
    assert "a skill name must be a non-empty string, got 7" in message
    # Absent and empty are the same: a Task naming none.
    assert planner_tools.parse_skill_list(None) == []
    assert planner_tools.parse_skill_list([]) == []