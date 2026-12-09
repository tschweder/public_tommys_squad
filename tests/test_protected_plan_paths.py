"""tests/test_protected_plan_paths.py — a Protected Path is refused at filing.

The ``protected`` gate refuses an implementation Worker's change to a runner
configuration file — ``conftest.py``, ``pyproject.toml`` and the rest of
``projects.DEFAULT_PROTECTED_PATHS``, plus the project's own list. A Task whose
``impl_paths`` names such a file can therefore only fail, and it used to be
found at the gate, after the tests were written and frozen, with a briefing
that listed the file under both "may change" and "may not change".

It is found where the intent is validated instead: ``stages.plan_from_intent``,
which ``preview_task``, ``create_task``, ``create_plan`` and
``update_parked_task`` all build their plan through, matches every
``impl_paths`` entry with the gate's own ``gates.matches``.

``test_paths`` is not matched: the test Stage's path gate does not apply the
project's protected paths (``carry`` hands it the documentation units only), so
a test Worker that owns ``tests/conftest.py`` passes its gate, and refusing the
plan would refuse a Task the Scheduler carries.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import (board_mcp, debuglog, gates, planner_tools,  # noqa: E402
                      projects, stages)

PROFILES = ROOT / "profiles"
ACCEPTANCE = "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests/test_thing.py"
DEFAULTS = tuple(projects.DEFAULT_PROTECTED_PATHS)


@pytest.fixture(autouse=True)
def _reset_sink():
    debuglog._reset_state()
    yield
    debuglog._reset_state()


def an_intent(**overrides) -> dict:
    intent = {
        "test_paths": ["tests/test_thing.py"],
        "impl_paths": ["src/thing.py"],
        "size": "normal",
        "review": False,
        "acceptance": ACCEPTANCE,
    }
    intent.update(overrides)
    return intent


def refused(intent, protected=DEFAULTS) -> list[str]:
    with pytest.raises(stages.StagesError) as error:
        stages.plan_from_intent(intent, profiles_dir=PROFILES, protected=protected)
    return error.value.problems


# ---------------------------------------------------------------------------
# plan_from_intent — the one validation the tools share
# ---------------------------------------------------------------------------


def test_a_protected_impl_path_is_a_problem_that_names_the_path_and_the_pattern():
    problems = refused(an_intent(impl_paths=["conftest.py", "src/thing.py"]))

    assert problems == [
        "`impl_paths`: conftest.py is a protected path (**/conftest.py) — no"
        " implementation Worker may change it; a Task the owner allows to is filed with `type: \"protected\"`"]


def test_every_protected_impl_path_is_named_at_once():
    problems = refused(an_intent(
        impl_paths=["conftest.py", "pyproject.toml", "src/thing.py"]))

    assert [problem.split(" is a protected path")[0] for problem in problems] == [
        "`impl_paths`: conftest.py", "`impl_paths`: pyproject.toml"]


@pytest.mark.parametrize("path", [
    "tests/conftest.py", "a/b/conftest.py", "pytest.ini", "setup.cfg", "tox.ini",
    "package.json", "jest.config.js", "vitest.config.ts", "Makefile"])
def test_each_default_protected_path_is_refused(path):
    assert len(refused(an_intent(impl_paths=[path]))) == 1


def test_a_path_that_only_holds_a_protected_file_is_not_refused():
    """A directory is a place a Worker works in; the file inside it stays the
    gate's business, exactly as it is today."""
    plan, _acceptance = stages.plan_from_intent(
        an_intent(impl_paths=["src/", "app/config.py"]), profiles_dir=PROFILES,
        protected=DEFAULTS)

    assert plan[1]["workers"][0]["paths"] == ["src/", "app/config.py"]


def test_the_projects_own_protected_paths_are_refused_too():
    problems = refused(an_intent(impl_paths=["migrations/0003_add.sql"]),
                       protected=projects.protected_paths(
                           {"protected_paths": ["migrations/"]}))

    assert problems == [
        "`impl_paths`: migrations/0003_add.sql is a protected path (migrations/) —"
        " no implementation Worker may change it; a Task the owner allows to is"
        " filed with `type: \"protected\"`"]


def test_a_protected_path_among_the_test_paths_is_the_test_gates_business():
    plan, _acceptance = stages.plan_from_intent(
        an_intent(test_paths=["tests/test_thing.py", "tests/conftest.py"]),
        profiles_dir=PROFILES, protected=DEFAULTS)

    assert plan[0]["workers"][0]["paths"] == ["tests/test_thing.py",
                                              "tests/conftest.py"]


def test_the_problem_is_collected_with_every_other_one():
    problems = refused(an_intent(impl_paths=["conftest.py"], size="huge"))

    assert any("`size` must be one of" in problem for problem in problems)
    assert any("conftest.py is a protected path" in problem for problem in problems)


def test_without_a_protected_list_a_plan_is_built_as_before():
    plan, _acceptance = stages.plan_from_intent(
        an_intent(impl_paths=["conftest.py"]), profiles_dir=PROFILES)

    assert plan[1]["workers"][0]["paths"] == ["conftest.py"]


def test_the_match_is_the_gates_own(monkeypatch):
    """One definition of "protected": the validator asks ``gates.matches``, so
    a path the gate would refuse and a path the filing refuses cannot differ."""
    asked = []

    def matches(path, pattern):
        asked.append((path, pattern))
        return pattern == "only-the-gate-knows"

    monkeypatch.setattr(gates, "matches", matches)

    problems = refused(an_intent(), protected=("only-the-gate-knows",))

    assert ("src/thing.py", "only-the-gate-knows") in asked
    assert problems == ["`impl_paths`: src/thing.py is a protected path"
                        " (only-the-gate-knows) — no implementation Worker may"
                        " change it; a Task the owner allows to is filed with `type: \"protected\"`"]


# ---------------------------------------------------------------------------
# A project's list, read from its file
# ---------------------------------------------------------------------------


def test_protected_for_is_the_defaults_plus_the_files_own(tmp_path):
    (tmp_path / "shop.yaml").write_text(
        "slug: shop\nowner: o\nrepo: r\ndefault_branch: main\n"
        "concurrency_limit: 1\nworker_image: null\n"
        "protected_paths:\n  - migrations/\n", encoding="utf-8")

    assert projects.protected_for("shop", tmp_path) == [*DEFAULTS, "migrations/"]


def test_protected_for_a_project_with_no_file_is_the_defaults(tmp_path):
    assert projects.protected_for("nobody", tmp_path) == list(DEFAULTS)


# ---------------------------------------------------------------------------
# The tools: preview_task, create_task, create_plan, update_parked_task
# ---------------------------------------------------------------------------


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


def make_project(conn, slug: str) -> None:
    conn.execute("INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)",
                 (slug, f"{slug}-repo"))
    conn.commit()


def call(factory, tool: str, **args) -> dict:
    response = board_mcp.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": tool, "arguments": args}}, factory)
    return response["result"]


def text_of(result: dict) -> str:
    return result["content"][0]["text"]


def a_task(**overrides) -> dict:
    task = {"title": "Ship the thing", "goal": "Ship the thing",
            "acceptance_criteria": ["the thing works"], **an_intent()}
    task.update(overrides)
    return task


def tasks_in(conn) -> int:
    as_owner(conn)
    return conn.execute("SELECT count(*) FROM tasks").fetchone()[0]


PROBLEM = "`impl_paths`: conftest.py is a protected path (**/conftest.py)"


def test_preview_task_says_the_plan_is_not_valid(conn):
    make_project(conn, "protected-preview")

    result = call(planner_factory(conn), "preview_task", project="protected-preview",
                  **a_task(impl_paths=["conftest.py", "pyproject.toml"]))

    preview = json.loads(text_of(result))
    assert preview["valid"] is False
    assert any(PROBLEM in problem for problem in preview["problems"])
    assert any("pyproject.toml is a protected path" in problem
               for problem in preview["problems"])


def test_create_task_refuses_and_writes_nothing(conn):
    make_project(conn, "protected-create")

    result = call(planner_factory(conn), "create_task", project="protected-create",
                  **a_task(impl_paths=["conftest.py"]))

    assert result["isError"] is True
    assert PROBLEM in text_of(result)
    assert tasks_in(conn) == 0


def test_create_plan_refuses_the_whole_plan_and_writes_nothing(conn):
    make_project(conn, "protected-plan")

    result = call(planner_factory(conn), "create_plan", project="protected-plan",
                  tasks=[{"ref": "a", **a_task()},
                         {"ref": "b", **a_task(
                             title="Wire the runner",
                             test_paths=["tests/test_runner.py"],
                             impl_paths=["conftest.py"],
                             acceptance=ACCEPTANCE.replace("test_thing", "test_runner"))}],
                  blocking=[{"blocked": "b", "blocker": "a"}])

    assert result["isError"] is True
    assert PROBLEM in text_of(result)
    assert tasks_in(conn) == 0


def test_update_parked_task_refuses_a_protected_path_and_keeps_the_plan(conn):
    make_project(conn, "protected-update")
    factory = planner_factory(conn)
    created = call(factory, "create_task", project="protected-update", **a_task())
    assert created["isError"] is False, text_of(created)
    as_owner(conn)
    task_id = conn.execute("SELECT id FROM tasks").fetchone()[0]

    result = call(factory, "update_parked_task", task=task_id,
                  impl_paths=["conftest.py"])

    assert result["isError"] is True
    assert PROBLEM in text_of(result)
    as_owner(conn)
    assert conn.execute(
        "SELECT w.paths FROM task_stages s JOIN task_workers w ON w.stage_id = s.id"
        " WHERE s.task_id = %s AND s.type = 'implementation'",
        (task_id,)).fetchone()[0] == ["src/thing.py"]


def test_a_task_with_ordinary_paths_is_still_created(conn):
    make_project(conn, "protected-ordinary")

    result = call(planner_factory(conn), "create_task", project="protected-ordinary",
                  **a_task())

    assert result["isError"] is False, text_of(result)
    assert tasks_in(conn) == 1


# ---------------------------------------------------------------------------
# What the Planner is told, so it does not plan one
# ---------------------------------------------------------------------------


def _bare(pattern: str) -> str:
    return pattern[3:] if pattern.startswith("**/") else pattern


@pytest.mark.parametrize("tool", ["create_task", "preview_task", "create_plan",
                                  "update_parked_task"])
def test_the_tools_impl_paths_names_every_default_protected_path(tool):
    definition = next(entry for entry in planner_tools.definitions("planner")
                      if entry["name"] == tool)
    schema = definition["inputSchema"]["properties"]
    if tool == "create_plan":
        schema = schema["tasks"]["items"]["properties"]
    described = schema["impl_paths"]["description"]

    for pattern in DEFAULTS:
        assert _bare(pattern) in described, (tool, pattern)


def test_the_planners_prompt_names_every_default_protected_path():
    prompt = (ROOT / "prompts" / "planner.md").read_text(encoding="utf-8")

    for pattern in DEFAULTS:
        assert _bare(pattern) in prompt, pattern
