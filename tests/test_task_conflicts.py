"""tests/test_task_conflicts.py — two open Tasks that change the same file.

Every Task ends in its own pull request against the default branch, and a Task
starts from that branch as it is when it is claimed. Two Tasks that are open at
the same time and change the same file therefore produce two pull requests that
cannot both merge cleanly — and a requeue does not lift a pull request onto the
new ``main``. Three open Tasks of one benchmark all changed ``shop/pricing.py``
and the third collided at the merge.

The overlap is named where a Task is filed: ``preview_task``, ``create_task``,
``create_plan`` and ``update_parked_task`` compare the new ``impl_paths`` with
those of every Task that is not done or cancelled, with the path gate's own
``gates.matches``. It is a **warning**: the Task is filed, the answer names the
other Task, the path and what to do — block on it — and the panel's Task view
shows the same list. Two Tasks a Blocking Relation already orders are no
conflict: the blocked one starts only once the other is merged.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import board_mcp, conflicts, debuglog, gates  # noqa: E402

ACCEPTANCE = "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests/test_pricing.py"


@pytest.fixture(autouse=True)
def _reset_sink():
    debuglog._reset_state()
    yield
    debuglog._reset_state()


# ---------------------------------------------------------------------------
# The comparison: the path gate's own match, in both directions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mine, theirs, expected", [
    (["shop/pricing.py"], ["shop/pricing.py"], [("shop/pricing.py", "shop/pricing.py")]),
    (["shop/pricing.py"], ["shop/"], [("shop/pricing.py", "shop/")]),
    (["shop/"], ["shop/pricing.py"], [("shop/", "shop/pricing.py")]),
    (["shop/*.py"], ["shop/pricing.py"], [("shop/*.py", "shop/pricing.py")]),
    (["shop/"], ["shop/cart/"], [("shop/", "shop/cart/")]),
    (["shop/pricing.py"], ["shop/cart.py", "docs/"], []),
    (["shop/pricing.py"], ["shop/pricing.pyx"], []),
    ([], ["shop/"], []),
])
def test_two_path_lists_overlap_where_one_matches_the_other(mine, theirs, expected):
    assert conflicts.overlap(mine, theirs) == expected


def test_the_match_is_the_path_gates_own(monkeypatch):
    asked = []

    def matches(path, pattern):
        asked.append((path, pattern))
        return False

    monkeypatch.setattr(gates, "matches", matches)

    assert conflicts.overlap(["a.py"], ["b.py"]) == []
    assert asked == [("a.py", "b.py"), ("b.py", "a.py")]


# ---------------------------------------------------------------------------
# The tools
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


def a_task(title="Round prices", **overrides) -> dict:
    task = {"title": title, "goal": title,
            "acceptance_criteria": ["it works"],
            "test_paths": ["tests/test_pricing.py"],
            "impl_paths": ["shop/pricing.py"],
            "size": "normal", "review": False, "acceptance": ACCEPTANCE}
    task.update(overrides)
    return task


def file_task(conn, project, **overrides) -> int:
    result = call(planner_factory(conn), "create_task", project=project,
                  **a_task(**overrides))
    assert result["isError"] is False, text_of(result)
    as_owner(conn)
    return conn.execute("SELECT max(id) FROM tasks").fetchone()[0]


def seed_task(conn, project, state, *, title="Round prices",
              paths=("shop/pricing.py",)) -> int:
    """A Task already in ``state``, written as rows: the queue's lifecycle
    guard admits no shortcut from parked, and how a Task got there is not what
    is tested here."""
    as_owner(conn)
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " SELECT id, %s, 'true', 'planner', %s FROM projects WHERE slug = %s"
        " RETURNING id", (title, state, project)).fetchone()[0]
    stage_id = conn.execute(
        "INSERT INTO task_stages (task_id, ordinal, type)"
        " VALUES (%s, 2, 'implementation') RETURNING id", (task_id,)).fetchone()[0]
    conn.execute(
        "INSERT INTO task_workers (stage_id, ordinal, profile, paths)"
        " VALUES (%s, 1, 'implementer', %s)", (stage_id, list(paths)))
    conn.commit()
    return task_id


def test_preview_names_the_open_task_the_path_and_what_to_do(conn):
    make_project(conn, "shop")
    first = file_task(conn, "shop", title="Round prices")

    preview = json.loads(text_of(call(
        planner_factory(conn), "preview_task", project="shop",
        **a_task(title="Add a discount", test_paths=["tests/test_discount.py"]))))

    assert preview["valid"] is True, preview["problems"]
    (warning,) = preview["warnings"]
    assert (warning["task"], warning["title"], warning["state"]) == (
        first, "Round prices", "parked")
    assert (warning["path"], warning["their_path"]) == (
        "shop/pricing.py", "shop/pricing.py")
    assert f"#{first}" in warning["message"] and "shop/pricing.py" in warning["message"]
    assert f"block this Task on #{first}" in warning["message"]


def test_create_task_files_the_task_and_says_the_same(conn):
    """A warning, never a refusal: the Task exists, and the answer says so
    before it says what overlaps."""
    make_project(conn, "shop")
    first = file_task(conn, "shop")
    factory = planner_factory(conn)

    result = call(factory, "create_task", project="shop",
                  **a_task(title="Add a discount",
                           test_paths=["tests/test_discount.py"],
                           impl_paths=["shop/"]))

    assert result["isError"] is False, text_of(result)
    as_owner(conn)
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 2
    answer = text_of(result)
    assert answer.index("created in project shop") < answer.index("Warning")
    assert f"open Task #{first}" in answer and "shop/pricing.py" in answer


def test_a_task_with_its_own_files_is_filed_without_a_word(conn):
    make_project(conn, "shop")
    file_task(conn, "shop")

    result = call(planner_factory(conn), "create_task", project="shop",
                  **a_task(title="Add a cart", test_paths=["tests/test_cart.py"],
                           impl_paths=["shop/cart.py"]))
    preview = json.loads(text_of(call(
        planner_factory(conn), "preview_task", project="shop",
        **a_task(title="Add a basket", test_paths=["tests/test_basket.py"],
                 impl_paths=["shop/basket.py"]))))

    assert "Warning" not in text_of(result)
    assert preview["warnings"] == []


@pytest.mark.parametrize("state, warned", [
    ("parked", True), ("queued", True), ("building", True), ("reviewing", True),
    ("failed", True), ("done", False), ("cancelled", False)])
def test_only_a_task_that_is_not_merged_and_not_cancelled_conflicts(conn, state,
                                                                    warned):
    """A merged Task's change is on the default branch the next Task starts
    from, and a cancelled one's never will be: neither can collide."""
    make_project(conn, "shop")
    seed_task(conn, "shop", state)

    preview = json.loads(text_of(call(
        planner_factory(conn), "preview_task", project="shop",
        **a_task(title="Add a discount", test_paths=["tests/test_discount.py"]))))

    assert bool(preview["warnings"]) is warned


def test_another_projects_task_is_no_conflict(conn):
    make_project(conn, "shop")
    make_project(conn, "other")
    file_task(conn, "other")

    preview = json.loads(text_of(call(
        planner_factory(conn), "preview_task", project="shop", **a_task())))

    assert preview["warnings"] == []


def test_create_plan_warns_about_the_board_and_about_its_own_tasks(conn):
    """Inside one plan the Tasks are named by their refs; a Blocking Relation
    between two of them is the answer to the overlap and silences it."""
    make_project(conn, "shop")
    first = file_task(conn, "shop")
    tasks = [{"ref": "a", **a_task(title="A", test_paths=["tests/test_a.py"])},
             {"ref": "b", **a_task(title="B", test_paths=["tests/test_b.py"])},
             {"ref": "c", **a_task(title="C", test_paths=["tests/test_c.py"])}]

    result = call(planner_factory(conn), "create_plan", project="shop", tasks=tasks,
                  blocking=[{"blocked": "b", "blocker": "a"}])

    assert result["isError"] is False, text_of(result)
    answer = json.loads(text_of(result))
    assert len(answer["created"]) == 3
    messages = [warning["message"] for warning in answer["warnings"]]
    # Each of the three against the Task already on the board …
    assert sum(f"open Task #{first}" in message for message in messages) == 3
    # … and a with c, b with c — but not a with b, which the plan orders.
    inside = sorted((warning["ref"], warning["other_ref"])
                    for warning in answer["warnings"] if warning.get("other_ref"))
    assert inside == [("c", "a"), ("c", "b")]


def test_update_parked_task_warns_and_never_about_itself(conn):
    make_project(conn, "shop")
    first = file_task(conn, "shop")
    second = file_task(conn, "shop", title="Add a cart",
                       test_paths=["tests/test_cart.py"],
                       impl_paths=["shop/cart.py"])
    factory = planner_factory(conn)

    same = call(factory, "update_parked_task", task=second, title="Add the cart")
    moved = call(factory, "update_parked_task", task=second,
                 impl_paths=["shop/cart.py", "shop/pricing.py"])

    assert "Warning" not in text_of(same)
    assert moved["isError"] is False
    assert f"open Task #{first}" in text_of(moved)
    assert f"open Task #{second}" not in text_of(moved)


def test_a_conflict_is_one_event_with_the_tasks_it_names(conn, monkeypatch):
    make_project(conn, "shop")
    first = file_task(conn, "shop")
    events = []
    monkeypatch.setattr(
        debuglog, "emit",
        lambda component, kind, **fields: events.append((kind, fields)))

    call(planner_factory(conn), "create_task", project="shop",
         **a_task(title="Add a discount", test_paths=["tests/test_discount.py"]))

    (found,) = [fields for kind, fields in events if kind == "mcp.task_conflicts"]
    assert found["with_tasks"] == [first] and found["slug"] == "shop"


# ---------------------------------------------------------------------------
# What the panel reads: one Task's conflicts
# ---------------------------------------------------------------------------


def test_a_tasks_conflicts_are_read_from_the_queue_both_ways(conn):
    make_project(conn, "shop")
    first = file_task(conn, "shop")
    second = file_task(conn, "shop", title="Add a discount",
                       test_paths=["tests/test_discount.py"])
    as_owner(conn)

    of_first = conflicts.for_task(conn, first)
    of_second = conflicts.for_task(conn, second)

    assert [warning["task"] for warning in of_first] == [second]
    assert [warning["task"] for warning in of_second] == [first]
    assert conflicts.for_task(conn, 999_999) == []


def test_a_blocking_relation_between_two_tasks_is_the_answer(conn):
    """Directly or through a chain: the blocked Task starts only when the other
    is merged, so there is nothing left to warn about."""
    make_project(conn, "shop")
    first = file_task(conn, "shop")
    middle = file_task(conn, "shop", title="Add a cart",
                       test_paths=["tests/test_cart.py"],
                       impl_paths=["shop/cart.py"])
    last = file_task(conn, "shop", title="Add a discount",
                     test_paths=["tests/test_discount.py"])
    as_owner(conn)
    conn.execute("INSERT INTO task_dependencies (blocker_id, blocked_id)"
                 " VALUES (%s, %s), (%s, %s)", (first, middle, middle, last))
    conn.commit()

    assert conflicts.for_task(conn, last) == []
    assert conflicts.for_task(conn, first) == []


def test_a_task_that_is_done_shows_no_conflicts(conn):
    make_project(conn, "shop")
    first = seed_task(conn, "shop", "done")
    second = file_task(conn, "shop", title="Add a discount",
                       test_paths=["tests/test_discount.py"])
    as_owner(conn)

    assert conflicts.for_task(conn, first) == []
    assert conflicts.for_task(conn, second) == []


# ---------------------------------------------------------------------------
# What the Planner is told
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tool", ["create_task", "preview_task", "create_plan"])
def test_the_tools_say_that_an_overlap_is_a_warning(tool):
    from agentctl import planner_tools

    definition = next(entry for entry in planner_tools.definitions("planner")
                      if entry["name"] == tool)

    assert conflicts.TOOL_NOTE in definition["description"]
