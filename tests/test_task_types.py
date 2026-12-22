"""tests/test_task_types.py — feature, change, refactor, protected: what a Task is filed as.

A Task's type says what it must prove, and the plan follows from it:

- a ``feature`` is what a Task has always been — tests first, then the change;
- a ``change`` has the Stages of a feature and is the one type that may
  change or remove a test that was there, because it replaces a rule;
- a ``refactor`` has **no test Stage**: it names no ``test_paths`` and none of
  its ``impl_paths`` is a test file, because a refactor that may rewrite its
  own tests proves nothing;
- a ``protected`` Task is the only one whose ``impl_paths`` may name a
  Protected Path, and it must name one — its tests are optional.

The type is stored on the Task, is part of its specification, and is what the
Planner's tools, the preview and the human's edit all read and write.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import owner_words, queue, spec, stages  # noqa: E402
from test_plan_intent import (  # noqa: E402,F401
    as_owner,
    call,
    make_project,
    plan_rows,
    planner_factory,
    text_of,
)

PROFILES = ROOT / "profiles"
ACCEPTANCE = "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests"
PROTECTED = ("pyproject.toml", "conftest.py", "**/conftest.py")


def plan(**intent):
    intent.setdefault("acceptance", ACCEPTANCE)
    return stages.plan_from_intent(intent, profiles_dir=PROFILES,
                                   protected=PROTECTED)[0]


def problems(**intent) -> list[str]:
    with pytest.raises(stages.StagesError) as refused:
        plan(**intent)
    return list(refused.value.problems)


def test_a_feature_is_the_three_stages_it_always_was():
    built = plan(test_paths=["tests/test_a.py"], impl_paths=["a.py"])
    assert [stage["type"] for stage in built] == ["test", "implementation", "report"]
    assert plan(type="feature", test_paths=["tests/test_a.py"],
                impl_paths=["a.py"]) == built


def test_an_unknown_type_is_named():
    assert any("`type` must be one of feature, change, refactor, protected" in line
               for line in problems(type="chore", test_paths=["tests/test_a.py"],
                                    impl_paths=["a.py"]))


def test_a_change_is_accepted_and_has_the_stages_of_a_feature():
    assert "change" in stages.TASK_TYPES and spec.CHANGE in spec.TYPES
    feature = plan(test_paths=["tests/test_a.py"], impl_paths=["a.py"])
    built = plan(type="change", test_paths=["tests/test_a.py"], impl_paths=["a.py"])
    assert built == feature
    assert [stage["type"] for stage in built] == ["test", "implementation", "report"]
    assert stages.validate_plan(built, ACCEPTANCE, profiles_dir=PROFILES,
                                task_type="change")
    assert "existing test" in stages.TYPE_PROVES["change"]


def test_a_change_is_held_to_what_a_feature_is_when_it_is_filed():
    """Tests first: it names test paths, three Stages, no Protected Path, and
    no test file its implementation changes."""
    assert any("pyproject.toml is a protected path" in line for line in problems(
        type="change", test_paths=["tests/test_a.py"], impl_paths=["pyproject.toml"]))
    assert any("tests/test_b.py is a test file the Acceptance Command runs" in line
               for line in problems(type="change", test_paths=["tests/test_a.py"],
                                    impl_paths=["tests/test_b.py"]))
    two = [{"type": "implementation", "workers": [{"profile": "implementer-small",
                                                   "paths": ["a.py"]}]},
           {"type": "report", "workers": [{"profile": "reporter", "paths": []}]}]
    with pytest.raises(stages.StagesError, match="exactly three Stages"):
        stages.validate_plan(two, ACCEPTANCE, profiles_dir=PROFILES, task_type="change")
    with pytest.raises(stages.StagesError):
        plan(type="change", impl_paths=["a.py"])


def test_a_refactor_has_no_test_stage():
    built = plan(type="refactor", impl_paths=["shop/pricing.py"])
    assert [stage["type"] for stage in built] == ["implementation", "report"]
    assert built[0]["workers"][0]["paths"] == ["shop/pricing.py"]


def test_a_refactor_names_no_test_paths_and_no_test_file():
    found = problems(type="refactor", test_paths=["tests/test_pricing.py"],
                     impl_paths=["shop/pricing.py", "tests/test_other.py"])
    assert any("a refactor changes no test file — name no `test_paths`" in line
               for line in found)
    assert any("tests/test_other.py is a test file" in line for line in found)


def test_a_refactor_may_not_name_a_protected_path_either():
    assert any("pyproject.toml is a protected path" in line
               for line in problems(type="refactor", impl_paths=["pyproject.toml"]))


def test_a_protected_task_names_a_protected_path_and_its_tests_are_optional():
    without = plan(type="protected", impl_paths=["pyproject.toml"])
    assert [stage["type"] for stage in without] == ["implementation", "report"]
    with_tests = plan(type="protected", test_paths=["tests/test_build.py"],
                      impl_paths=["pyproject.toml", "build.py"])
    assert [stage["type"] for stage in with_tests] == [
        "test", "implementation", "report"]


def test_a_protected_task_that_names_no_protected_path_is_not_one():
    assert any("names no protected path" in line
               for line in problems(type="protected", impl_paths=["a.py"]))


def test_a_stored_plan_is_validated_for_its_type():
    two = [{"type": "implementation", "workers": [{"profile": "implementer-small",
                                                   "paths": ["a.py"]}]},
           {"type": "report", "workers": [{"profile": "reporter", "paths": []}]}]
    assert stages.validate_plan(two, ACCEPTANCE, profiles_dir=PROFILES,
                                task_type="refactor")
    with pytest.raises(stages.StagesError, match="exactly three Stages"):
        stages.validate_plan(two, ACCEPTANCE, profiles_dir=PROFILES)
    three = plan(test_paths=["tests/test_a.py"], impl_paths=["a.py"])
    with pytest.raises(stages.StagesError, match="implementation and report"):
        stages.validate_plan(three, ACCEPTANCE, profiles_dir=PROFILES,
                             task_type="refactor")


# --- the Planner's tools ----------------------------------------------------------


def _task_id(result: dict) -> int:
    import re
    return int(re.search(r"Task (\d+)", text_of(result)).group(1))


def test_create_task_stores_the_type_and_the_plan_it_implies(conn):
    make_project(conn, "types-create")
    result = call(planner_factory(conn), "create_task", project="types-create",
                  title="Tidy the pricing module", type="refactor",
                  goal="Split net() into two helpers.",
                  acceptance_criteria=["every existing test still passes"],
                  impl_paths=["shop/pricing.py"], acceptance=ACCEPTANCE)
    as_owner(conn)
    assert "isError" not in result or not result["isError"], text_of(result)
    task = _task_id(result)

    row = queue.task(conn, task)
    assert row["task_type"] == "refactor"
    assert [entry[1] for entry in plan_rows(conn, task)] == ["implementation", "report"]
    assert spec.of(row, queue.plan(conn, task))["type"] == "refactor"


#: A change Task's goal states the rule it replaces: as it is, as it shall
#: be, and where the owner said so.
RATE_RULE = ("The yearly rate was 5 percent; it is 6 percent now.\n\n"
             "## Rule it replaces\n\n- As it is: 5 percent a year.\n"
             "- As it shall be: 6 percent a year.\n"
             "- Where the owner said so: the order.")


def test_the_queue_admits_a_change_task_and_no_type_it_does_not_know(conn):
    """The migration that widens the constraint applies, and the value is
    stored, read back and part of the Specification."""
    import psycopg

    make_project(conn, "types-change")
    result = call(planner_factory(conn), "create_task", project="types-change",
                  title="The yearly rate is 6 percent", type="change",
                  goal=RATE_RULE,
                  acceptance_criteria=["a year at 1000 gives 60"],
                  test_paths=["tests/test_zins.py"], impl_paths=["zins.py"],
                  acceptance=ACCEPTANCE)
    as_owner(conn)
    assert not result.get("isError"), text_of(result)
    task = _task_id(result)

    row = queue.task(conn, task)
    assert row["task_type"] == "change"
    assert [entry[1] for entry in plan_rows(conn, task)] == [
        "test", "implementation", "report"]
    assert spec.of(row, queue.plan(conn, task))["type"] == "change"
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE tasks SET task_type = 'chore' WHERE id = %s", (task,))
    conn.rollback()


def test_preview_says_what_a_change_must_prove(conn):
    make_project(conn, "types-preview-change")
    result = call(planner_factory(conn), "preview_task", project="types-preview-change",
                  title="The yearly rate is 6 percent", type="change",
                  goal=RATE_RULE,
                  acceptance_criteria=["a year at 1000 gives 60"],
                  test_paths=["tests/test_zins.py"], impl_paths=["zins.py"],
                  acceptance=ACCEPTANCE)
    as_owner(conn)
    answer = json.loads(text_of(result))
    assert answer["valid"], answer["problems"]
    assert answer["type"] == "change"
    assert answer["proves"] == stages.TYPE_PROVES["change"]


def test_preview_says_the_type_and_what_it_must_prove(conn):
    make_project(conn, "types-preview")
    result = call(planner_factory(conn), "preview_task", project="types-preview",
                  title="Tidy", type="refactor", goal="Tidy.",
                  acceptance_criteria=["every existing test still passes"],
                  impl_paths=["shop/pricing.py"], acceptance=ACCEPTANCE)
    as_owner(conn)
    answer = json.loads(text_of(result))
    assert answer["type"] == "refactor"
    assert "no test file" in answer["proves"]


OLD_SECTION = ("The rest goes to the largest line.\n\n## Tests it may remove\n\n"
               "- `tests/test_geld.py::test_k3_alt`")
NO_EFFECT = ("the section \"Tests it may remove\" has no effect: no Task changes or"
             " removes an existing test on the word of a list. A Task that replaces"
             " a rule is filed with `type: \"change\"`")


def test_a_task_that_still_lists_tests_it_may_remove_is_filed_with_a_warning(conn):
    """The heading is no longer read. A Task that carries it is not refused:
    the preview and the filing both say that it does nothing, and how a Task
    that replaces a rule is filed."""
    make_project(conn, "types-section")
    intent = dict(project="types-section", title="The rest goes to the largest line",
                  goal=OLD_SECTION, acceptance_criteria=["the largest line gets it"],
                  test_paths=["tests/test_geld.py"], impl_paths=["geld.py"],
                  acceptance=ACCEPTANCE)
    # A Task without the heading is told nothing of it, whatever its type. This
    # `change` comes through the board's MCP door, which has no Planner session:
    # it is told that its quotation of the owner was not checked, and nothing
    # else.
    plain = dict(intent, goal="The rest goes to the largest line.\n\n## Rule it"
                  " replaces\n\n- As it is: the rest goes to the first line.\n- As it"
                  " shall be: to the largest.\n- Where the owner said so: the order.",
                 type="change")
    preview = json.loads(text_of(call(planner_factory(conn), "preview_task", **plain)))
    as_owner(conn)
    assert preview["valid"]
    assert preview["warnings"] == [{"message": owner_words.UNCHECKED}]

    preview = json.loads(text_of(call(planner_factory(conn), "preview_task", **intent)))
    as_owner(conn)
    assert preview["valid"], preview["problems"]
    assert [warning["message"] for warning in preview["warnings"]] == [NO_EFFECT]

    created = call(planner_factory(conn), "create_task", **intent)
    as_owner(conn)
    assert not created.get("isError"), text_of(created)
    assert f"\nWarning: {NO_EFFECT}" in text_of(created)
    assert "## Tests it may remove" in queue.task(conn, _task_id(created))["body"]

    # A plan's Tasks are filed through the same door: the warning names the
    # Task of the plan it is about.
    entry = {key: value for key, value in intent.items() if key != "project"}
    planned = call(planner_factory(conn), "create_plan", project="types-section",
                   tasks=[dict(entry, ref="a", impl_paths=["geld_neu.py"])])
    as_owner(conn)
    assert not planned.get("isError"), text_of(planned)
    assert {"ref": "a", "message": NO_EFFECT} in json.loads(text_of(planned))["warnings"]


def test_a_feature_task_still_refuses_a_protected_path_and_points_at_the_type(conn):
    make_project(conn, "types-refuse")
    result = call(planner_factory(conn), "create_task", project="types-refuse",
                  title="Bump", goal="Bump.", acceptance_criteria=["it builds"],
                  test_paths=["tests/test_a.py"], impl_paths=["pyproject.toml"],
                  acceptance=ACCEPTANCE)
    as_owner(conn)
    assert result.get("isError")
    assert "protected path" in text_of(result)
    assert '`type: "protected"`' in text_of(result)


def test_update_parked_task_changes_the_type_and_the_plan(conn):
    make_project(conn, "types-update")
    created = call(planner_factory(conn), "create_task", project="types-update",
                   title="Tidy", goal="Tidy.", acceptance_criteria=["it passes"],
                   test_paths=["tests/test_a.py"], impl_paths=["shop/pricing.py"],
                   acceptance=ACCEPTANCE)
    task = _task_id(created)
    updated = call(planner_factory(conn), "update_parked_task", task=task,
                   type="refactor", test_paths=[])
    as_owner(conn)
    assert not updated.get("isError"), text_of(updated)
    assert queue.task(conn, task)["task_type"] == "refactor"
    assert [entry[1] for entry in plan_rows(conn, task)] == ["implementation", "report"]

    # And a call that names no type keeps the one the Task has.
    again = call(planner_factory(conn), "update_parked_task", task=task,
                 title="Tidy the module")
    as_owner(conn)
    assert not again.get("isError"), text_of(again)
    assert queue.task(conn, task)["task_type"] == "refactor"
