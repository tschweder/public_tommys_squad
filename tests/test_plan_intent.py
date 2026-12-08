"""tests/test_plan_intent.py — create_task from a Task's intent.

``create_task`` used to make
the Planner hand-assemble Scheduler internals — three Stages, a profile per
Worker, per-Worker path ownership and a shell command — for a Target Project it
cannot see. The Planner should say **what** the Task is and **where** it works,
and the server should build the plan.

What this file asserts, and why each one is here:

- **The plan is built from the intent.** ``stages.plan_from_intent(intent, *,
  profiles_dir, convention=None)`` returns ``(plan, acceptance)``, where the two
  path lists become the test and implementation Workers' owned paths, ``size``
  chooses the ``-small`` or the plain profile *from the profiles that exist*,
  ``review`` puts the reviewer before the single Reporter, and a ``profiles``
  mapping overrides the size's own choice for the Stage it names. Every plan it
  returns is one ``validate_plan`` accepts, and the plan is the same plan the
  removed ``stages`` argument produced.
- **A refusal names every problem at once.** An empty path list, a path that
  belongs to both Workers, an unknown profile override and an unknown ``size``
  are collected by the validator rather than refused one at a time.
- **The body is one fixed layout.** ``stages.render_body(goal, criteria)`` is
  ``## Goal``, the goal, ``## Acceptance criteria`` and one ``- `` line per
  criterion, deterministic.
- **``create_task`` stores what the old form stored, and refuses the old form.**
  The rows are compared with a Task the old hand-built plan created through the
  same SQL function; the removed ``stages`` argument is refused with a pointer at
  the intent's own arguments.
- **The public-source pass pins in the new vocabulary.** ``planner_prompt`` names
  ``acceptance``, ``profiles`` and ``test_paths`` as pinned, and no longer speaks
  of Stages.

The database tests use the throwaway ``conn`` the suite gives every test; the
pure ones need nothing. Nothing here reaches a model, a repository or a
network.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import board_mcp, cases, debuglog, public_source, stages  # noqa: E402

PROFILES = ROOT / "profiles"

ACCEPTANCE = "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests/test_thing.py"

#: The plan the Planner used to hand-assemble for the same Task: one test Worker
#: owning ``tests/test_thing.py``, one implementation Worker owning
#: ``src/thing.py`` and one Reporter. The intent below must store exactly these
#: rows.
OLD_PLAN = [
    {"type": "test", "workers": [
        {"profile": "testwriter", "paths": ["tests/test_thing.py"]}]},
    {"type": "implementation", "workers": [
        {"profile": "implementer-small", "paths": ["src/thing.py"]}]},
    {"type": "report", "workers": [
        {"profile": "reporter", "paths": []}]},
]


@pytest.fixture(autouse=True)
def _reset_sink():
    """The event sink is process-wide: start and end every test pristine."""
    debuglog._reset_state()
    yield
    debuglog._reset_state()


def an_intent(**overrides) -> dict:
    """A complete code Task's intent, as the Planner gives it."""
    intent = {
        "goal": "Ship the thing",
        "acceptance_criteria": ["the thing works"],
        "test_paths": ["tests/test_thing.py"],
        "impl_paths": ["src/thing.py"],
        "size": "normal",
        "review": False,
        "acceptance": ACCEPTANCE,
    }
    intent.update(overrides)
    return intent


def profiles_of(plan) -> dict:
    """Each Stage's Worker profiles, in Stage order."""
    return {entry["type"]: [worker["profile"] for worker in entry["workers"]]
            for entry in plan}


def write_profiles(directory: Path, entries) -> Path:
    """One minimal Agent Profile per ``(name, stage)``, readable by the profile loader."""
    directory.mkdir(parents=True, exist_ok=True)
    for name, stage in entries:
        (directory / f"{name}.yaml").write_text(
            f"name: {name}\nstage: {stage}\n", encoding="utf-8")
    return directory


# ---------------------------------------------------------------------------
# plan_from_intent — the plan the server builds
# ---------------------------------------------------------------------------


def test_a_normal_intent_builds_the_three_stage_plan_the_validator_accepts():
    """The default size: the plain profiles, and the paths the intent names."""
    plan, acceptance = stages.plan_from_intent(an_intent(), profiles_dir=PROFILES)

    assert acceptance == ACCEPTANCE
    assert stages.validate_plan(plan, acceptance, profiles_dir=PROFILES) == plan
    assert [entry["type"] for entry in plan] == list(stages.PLAN_STAGE_TYPES)

    assert profiles_of(plan) == {"test": ["testwriter"],
                                 "implementation": ["implementer-small"],
                                 "report": ["reporter"]}
    assert plan[0]["workers"][0]["paths"] == ["tests/test_thing.py"]
    assert plan[1]["workers"][0]["paths"] == ["src/thing.py"]
    assert plan[2]["workers"][0]["paths"] == []


def test_a_small_intent_picks_the_small_profiles_where_they_exist():
    """``size`` is the whole difference between the two profile sets."""
    plan, acceptance = stages.plan_from_intent(an_intent(size="small"),
                                               profiles_dir=PROFILES)

    assert profiles_of(plan) == {"test": ["testwriter-small"],
                                 "implementation": ["implementer-small"],
                                 "report": ["reporter-small"]}
    assert stages.validate_plan(plan, acceptance, profiles_dir=PROFILES) == plan


def test_a_size_with_no_profile_of_its_kind_falls_back_to_the_one_that_exists(tmp_path):
    """The choice is made *from the profiles that exist*, never from a name alone.

    A stage with no ``-small`` profile keeps the plain one when the size is
    small, and a stage whose only profile is a ``-small`` one is used for the
    normal size — otherwise neither size could be planned at all.
    """
    directory = write_profiles(tmp_path / "profiles",
                               [("writer", "test"),
                                ("builder-small", "implementation"),
                                ("narrator", "report")])

    for size in ("normal", "small"):
        plan, _ = stages.plan_from_intent(an_intent(size=size), profiles_dir=directory)
        assert profiles_of(plan) == {"test": ["writer"],
                                     "implementation": ["builder-small"],
                                     "report": ["narrator"]}, size


def test_review_puts_the_reviewer_before_the_single_reporter():
    """``review`` adds the reviewer, and the Reporter is still the last Worker."""
    plan, acceptance = stages.plan_from_intent(an_intent(review=True),
                                               profiles_dir=PROFILES)

    assert plan[2]["workers"] == [
        {"profile": stages.REVIEWER_PROFILE, "paths": []},
        {"profile": "reporter", "paths": []},
    ]
    assert stages.validate_plan(plan, acceptance, profiles_dir=PROFILES) == plan


def test_a_profiles_override_changes_only_the_stage_it_names():
    """``profiles`` is the pin the public-source pass needs: nothing else moves."""
    plan, acceptance = stages.plan_from_intent(
        an_intent(profiles={"test": "testwriter-security"}), profiles_dir=PROFILES)

    assert profiles_of(plan) == {"test": ["testwriter-security"],
                                 "implementation": ["implementer-small"],
                                 "report": ["reporter"]}
    assert stages.validate_plan(plan, acceptance, profiles_dir=PROFILES) == plan


# ---------------------------------------------------------------------------
# A refusal names every problem, not the first


def test_an_empty_test_paths_is_refused_with_the_validators_own_problem():
    with pytest.raises(stages.StagesError) as caught:
        stages.plan_from_intent(an_intent(test_paths=[]), profiles_dir=PROFILES)

    assert any(problem.startswith("stage 1 (test)") and "path" in problem
               for problem in caught.value.problems), caught.value.problems


def test_an_empty_impl_paths_is_refused_with_the_validators_own_problem():
    with pytest.raises(stages.StagesError) as caught:
        stages.plan_from_intent(an_intent(impl_paths=[]), profiles_dir=PROFILES)

    assert any(problem.startswith("stage 2 (implementation)") and "path" in problem
               for problem in caught.value.problems), caught.value.problems


def test_a_path_in_both_lists_is_refused_by_the_overlap_rule():
    """One path, one Worker: the validator's own rule, reached from the intent."""
    with pytest.raises(stages.StagesError) as caught:
        stages.plan_from_intent(
            an_intent(test_paths=["tests/test_thing.py"],
                      impl_paths=["tests/test_thing.py"]),
            profiles_dir=PROFILES)

    problems = caught.value.problems
    assert len(problems) == 1, problems
    assert "belongs to" in problems[0] and "tests/test_thing.py" in problems[0]


def test_every_problem_is_collected_into_one_refusal():
    """Two empty path lists and an unknown profile: three problems, one raise."""
    with pytest.raises(stages.StagesError) as caught:
        stages.plan_from_intent(
            an_intent(test_paths=[], impl_paths=[],
                      profiles={"test": "nobody"}),
            profiles_dir=PROFILES)

    problems = caught.value.problems
    assert len(problems) >= 3, problems
    assert str(caught.value) == "\n".join(problems)
    assert any("stage 1 (test)" in problem for problem in problems)
    assert any("stage 2 (implementation)" in problem for problem in problems)
    assert any("nobody" in problem for problem in problems)


def test_an_unknown_size_is_refused_by_name():
    with pytest.raises(stages.StagesError) as caught:
        stages.plan_from_intent(an_intent(size="huge"), profiles_dir=PROFILES)

    assert any("size" in problem and "huge" in problem
               for problem in caught.value.problems), caught.value.problems


# ---------------------------------------------------------------------------
# render_body — one fixed layout for every Planner Task


def test_render_body_is_the_goal_then_the_acceptance_criteria():
    body = stages.render_body("Make it work.\n", ["first criterion", "second criterion"])

    assert body == ("## Goal\n\nMake it work.\n\n## Acceptance criteria\n\n"
                    "- K1: first criterion\n- K2: second criterion\n")


def test_render_body_is_deterministic_and_keeps_an_empty_criteria_list():
    assert stages.render_body("g", ["a", "b"]) == stages.render_body("g", ["a", "b"])
    assert stages.render_body("g", []) == "## Goal\n\ng\n\n## Acceptance criteria\n\n"


# ---------------------------------------------------------------------------
# create_task — a parked Task from the intent, through the Planner's role


class StubConnection:
    """A connection the refusal tests never reach.

    The old-form refusal happens before any SQL runs, so a call that reaches
    SQL here is the defect this makes loud.
    """

    def rollback(self) -> None:
        pass

    def commit(self) -> None:
        pass

    def execute(self, *args, **kwargs):
        raise AssertionError("the stub is not a database")


def stub_factory():
    return StubConnection()


def planner_factory(conn):
    """A connection factory that re-applies the Planner's role per call.

    ``SET ROLE`` is transactional, so a rollback (which the server performs when
    a tool raises) reverts it; re-installing it before every call keeps each tool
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


def make_project(conn, slug: str) -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]
    conn.commit()
    return project_id


def call(factory, tool: str, **args) -> dict:
    response = board_mcp.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": tool, "arguments": args}},
        factory,
    )
    return response["result"]


def text_of(result: dict) -> str:
    return result["content"][0]["text"]


def plan_rows(conn, task_id: int) -> list[tuple]:
    """One Task's stages and workers, in order, as the queue stored them."""
    return conn.execute(
        "SELECT s.ordinal, s.type, w.ordinal, w.profile, w.paths"
        " FROM task_stages s JOIN task_workers w ON w.stage_id = s.id"
        " WHERE s.task_id = %s ORDER BY s.ordinal, w.ordinal",
        (task_id,)).fetchall()


def test_create_task_stores_the_plan_the_old_stages_argument_stored(conn):
    """The stored plan is unchanged: the same rows the hand-built plan makes."""
    make_project(conn, "intent-create")

    old_id = conn.execute(
        "SELECT tomsquad_create_parked_task(%s, %s, %s, %s, %s::jsonb, 0, %s)",
        ("intent-create", "the old form", "old body", ACCEPTANCE,
         json.dumps(OLD_PLAN), "planner")).fetchone()[0]
    conn.commit()

    result = call(planner_factory(conn), "create_task", project="intent-create",
                  title="Ship the thing", goal="Ship the thing",
                  acceptance_criteria=["the thing works"],
                  test_paths=["tests/test_thing.py"],
                  impl_paths=["src/thing.py"], acceptance=ACCEPTANCE)
    assert result["isError"] is False, result

    as_owner(conn)
    new_id = conn.execute(
        "SELECT id FROM tasks WHERE title = 'Ship the thing'").fetchone()[0]
    assert str(new_id) in text_of(result)

    state, created_by, acceptance = conn.execute(
        "SELECT state, created_by, acceptance FROM tasks WHERE id = %s",
        (new_id,)).fetchone()
    assert (state, created_by) == ("parked", "planner")
    assert acceptance == ACCEPTANCE

    assert plan_rows(conn, new_id) == plan_rows(conn, old_id)
    assert plan_rows(conn, new_id) == [
        (1, "test", 1, "testwriter", ["tests/test_thing.py"]),
        (2, "implementation", 1, "implementer-small", ["src/thing.py"]),
        (3, "report", 1, "reporter", []),
    ]


def test_create_task_stores_the_body_rendered_from_the_goal_and_the_criteria(conn):
    """The Task body the Workers read is the fixed layout, not a free string."""
    make_project(conn, "intent-body")

    result = call(planner_factory(conn), "create_task", project="intent-body",
                  title="Ship the thing", goal="Ship the thing",
                  acceptance_criteria=["the thing works", "and it is tested"],
                  test_paths=["tests/test_thing.py"],
                  impl_paths=["src/thing.py"], acceptance=ACCEPTANCE)
    assert result["isError"] is False, result

    as_owner(conn)
    body = conn.execute("SELECT body FROM tasks WHERE title = 'Ship the thing'"
                        ).fetchone()[0]
    assert body == stages.render_body("Ship the thing",
                                      ["the thing works", "and it is tested"])


def test_create_task_refuses_the_old_stages_argument_and_names_the_intent():
    """The old form is gone, and the refusal says what to send instead."""
    result = call(stub_factory, "create_task", project="any", title="t",
                  body="b", acceptance=ACCEPTANCE, stages=OLD_PLAN)

    assert result["isError"] is True
    text = text_of(result)
    assert "\n" not in text
    for argument in ("stages", "goal", "acceptance_criteria", "test_paths",
                     "impl_paths", "acceptance", "profiles"):
        assert argument in text, (argument, text)


def test_create_task_refuses_an_intent_with_no_profiles_directory(conn, tmp_path,
                                                                monkeypatch):
    """A deployment that has not mounted profiles/ refuses rather than guesses."""
    make_project(conn, "intent-noprofiles")
    monkeypatch.setattr("agentctl.planner_tools.PROFILES_DIR",
                        str(tmp_path / "absent"))

    result = call(planner_factory(conn), "create_task", project="intent-noprofiles",
                  title="Ship the thing", goal="Ship the thing",
                  acceptance_criteria=["the thing works"],
                  test_paths=["tests/test_thing.py"],
                  impl_paths=["src/thing.py"], acceptance=ACCEPTANCE)

    assert result["isError"] is True
    assert "profile" in text_of(result)


# ---------------------------------------------------------------------------
# The public-source pass's prompt pins in the new vocabulary

CASE_SLUG = "example-case"


def a_case() -> dict:
    return cases.load_case(ROOT / "config" / "cases" / "_example.yaml")


def test_the_planner_prompt_names_acceptance_profiles_and_test_paths_as_pinned():
    case = a_case()
    prompt = public_source.planner_prompt(case, CASE_SLUG)

    for argument in ("acceptance", "profiles", "test_paths"):
        assert argument in prompt, argument
    assert case["test_command"] in prompt, "the Acceptance Command is given, verbatim"
    for stage, profile in case["profiles"].items():
        assert stage in prompt and profile in prompt, (stage, profile)
    for path in case["test_paths"]:
        assert path in prompt, path


def test_the_planner_prompt_no_longer_speaks_of_stages():
    """The pinned facts are the new arguments, and nothing describes a plan."""
    case = a_case()
    prompt = public_source.planner_prompt(case, CASE_SLUG)

    begin = prompt.index(public_source.ISSUE_BEGIN)
    end = prompt.index(public_source.ISSUE_END)
    template = prompt[:begin] + prompt[end + len(public_source.ISSUE_END):]
    assert "stage" not in template.lower(), template


# ---------------------------------------------------------------------------
# The project's Acceptance convention fills the command
#
# The Acceptance Command is the one field where a guess decides whether a Task
# can ever go green. The project file declares how its tests run once, and the
# Planner gives a `selector` instead of inventing a command.
# An explicit `acceptance` still wins, and a selector that carries a
# shell metacharacter is refused where it would be filled into the command.
# ---------------------------------------------------------------------------

#: The convention ``config/projects/<slug>.yaml``'s block loads to.
CONVENTION_COMMAND = "pytest {selector} --junitxml=$TOMSQUAD_JUNIT"
CONVENTION = {"runner": "pytest", "test_dir": "tests", "command": CONVENTION_COMMAND}


def test_a_selector_fills_the_projects_command_template():
    """The one command the Task is graded by, built from the selector given."""
    plan, acceptance = stages.plan_from_intent(
        an_intent(selector="tests/test_x.py", acceptance=None),
        profiles_dir=PROFILES, convention=CONVENTION)

    assert acceptance == "pytest tests/test_x.py --junitxml=$TOMSQUAD_JUNIT"
    assert stages.validate_plan(plan, acceptance, profiles_dir=PROFILES) == plan


def test_an_explicit_acceptance_wins_over_the_convention():
    """A command the Planner gives is used verbatim, whatever the project holds."""
    plan, acceptance = stages.plan_from_intent(
        an_intent(selector="tests/test_x.py"),
        profiles_dir=PROFILES, convention=CONVENTION)

    assert acceptance == ACCEPTANCE


def test_a_fixed_convention_command_is_used_as_it_stands():
    """A template with no placeholder needs no selector and is not rewritten."""
    plan, acceptance = stages.plan_from_intent(
        an_intent(selector="tests/test_x.py", acceptance=None),
        profiles_dir=PROFILES,
        convention={"runner": "pytest", "test_dir": "tests",
                    "command": "pytest --junitxml=$TOMSQUAD_JUNIT"})

    assert acceptance == "pytest --junitxml=$TOMSQUAD_JUNIT"


def test_a_selector_with_no_convention_is_refused():
    """The project has none, so the Planner must give the command itself."""
    with pytest.raises(stages.StagesError) as caught:
        stages.plan_from_intent(an_intent(selector="tests/test_x.py", acceptance=None),
                                profiles_dir=PROFILES)

    problems = caught.value.problems
    assert any("selector" in problem and "none" in problem
               and "must be given" in problem for problem in problems), problems


def test_a_convention_that_needs_a_selector_and_names_none_is_refused():
    with pytest.raises(stages.StagesError) as caught:
        stages.plan_from_intent(an_intent(acceptance=None),
                                profiles_dir=PROFILES, convention=CONVENTION)

    problems = caught.value.problems
    assert any("selector" in problem and "{selector}" in problem
               for problem in problems), problems


@pytest.mark.parametrize("metacharacter", [";", "|", "&", "`", "$", "\n"])
def test_a_selector_with_a_shell_metacharacter_is_refused(metacharacter):
    """A selector is a path, never a shell fragment: it is filled, not run."""
    with pytest.raises(stages.StagesError) as caught:
        stages.plan_from_intent(
            an_intent(acceptance=None, selector=f"tests/test{metacharacter}x.py"),
            profiles_dir=PROFILES, convention=CONVENTION)

    problems = caught.value.problems
    assert any("selector" in problem and "metacharacter" in problem
               for problem in problems), problems


def _project_with_convention(conn, slug: str, command=CONVENTION_COMMAND) -> int:
    """A project row with a convention, written as the owner (a fixture)."""
    project_id = make_project(conn, slug)
    if command is not None:
        conn.execute("UPDATE projects SET acceptance = %s WHERE id = %s",
                     (Jsonb(CONVENTION if command == CONVENTION_COMMAND
                            else {"runner": "pytest", "test_dir": "tests",
                                  "command": command}), project_id))
    conn.commit()
    return project_id


def test_create_task_builds_the_command_from_the_projects_convention(conn):
    """`create_task` with a selector and no acceptance stores the filled command."""
    _project_with_convention(conn, "intent-convention")

    result = call(planner_factory(conn), "create_task", project="intent-convention",
                  title="Ship the thing", goal="Ship the thing",
                  acceptance_criteria=["the thing works"],
                  test_paths=["tests/test_x.py"], impl_paths=["src/x.py"],
                  selector="tests/test_x.py")
    assert result["isError"] is False, result

    as_owner(conn)
    acceptance = conn.execute(
        "SELECT acceptance FROM tasks WHERE title = 'Ship the thing'").fetchone()[0]
    assert acceptance == "pytest tests/test_x.py --junitxml=$TOMSQUAD_JUNIT"


def test_create_task_with_a_selector_and_no_convention_is_refused_and_writes_nothing(conn):
    make_project(conn, "intent-noconvention")

    result = call(planner_factory(conn), "create_task", project="intent-noconvention",
                  title="Ship the thing", goal="Ship the thing",
                  acceptance_criteria=["the thing works"],
                  test_paths=["tests/test_x.py"], impl_paths=["src/x.py"],
                  selector="tests/test_x.py")

    assert result["isError"] is True, result
    text = text_of(result)
    assert "selector" in text and "none" in text, text

    as_owner(conn)
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


def test_preview_task_builds_the_command_from_the_convention_without_writing(conn):
    _project_with_convention(conn, "intent-preview-convention")

    answer = json.loads(text_of(call(
        planner_factory(conn), "preview_task", project="intent-preview-convention",
        title="Ship the thing", goal="Ship the thing",
        acceptance_criteria=["the thing works"],
        test_paths=["tests/test_x.py"], impl_paths=["src/x.py"],
        selector="tests/test_x.py")))

    assert answer["valid"] is True, answer
    assert answer["acceptance"] == "pytest tests/test_x.py --junitxml=$TOMSQUAD_JUNIT"

    as_owner(conn)
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
