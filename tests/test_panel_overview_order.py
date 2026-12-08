"""tests/test_panel_overview_order.py — the board's overview, in one order.

The panel's overview has to answer a person's question in one
fixed order, and to keep its problems inside a closed taxonomy:

1. what needs you, 2. problems from a closed taxonomy, 3. the last day,
4. builder load.

Three properties hold this file together, and each is asserted on the route's
**own answer** — ``GET /api/board?project=<slug>``, dispatched through the panel's
router exactly as the browser's ``api.js`` calls it — never on the view:

- **the order is the route's.** ``board.SECTIONS`` names the four ids in the one
  order they may appear, the answer's sections are a subsequence of it, and an
  empty section is *absent*: never a heading with nothing under it (the rule
  "absence, not a greyed button", which is the same rule for a surface).
- **the problem kinds are closed.** ``board.PROBLEM_KINDS`` is the whole set, a
  problem item carries one of them, and a source that names a kind outside the
  set is refused **by name** rather than drawn — a view that draws an unknown
  kind is how one failing source becomes two problems.
- **the route writes nothing.** Its answer is a read of the queue: no Task, no
  event beyond its own read, no row anywhere else.

The kinds, and why these and no others: each is a fact of the queue or of the
builder's status row that no control in the panel reaches, so a person must act
on it — and none of them is a Task waiting on a person, which is section 1.
``builder-down`` (no status row, or a heartbeat older than the panel's own 30 s
threshold), ``loop-paused`` (the human's control row says paused or stopped and
the queue holds work), ``blocked-forever`` (a queued Task behind a cancelled
blocker, which ``workable_tasks`` can never admit). A failed Task is *not* a
kind: it is in "what needs you", and drawing it twice under two names is the
defect the closed set exists to prevent.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from planner_panel import app  # noqa: E402
from planner_panel.routes import board  # noqa: E402
from _support import (  # noqa: E402,F401 — the sink and its recorder
    _release_debug_sink, _reset_sink, events)

#: The whole closed taxonomy, spelled out here as well as in the route: a kind
#: added or removed without this test changing is the change this test forbids.
PROBLEM_KINDS = ("builder-down", "loop-paused", "blocked-forever")

#: The one order the overview may answer in.
SECTIONS = ("needs-you", "problems", "last-day", "builder-load")


# ---------------------------------------------------------------------------
# The route, dispatched as the frontend calls it
# ---------------------------------------------------------------------------


class Connections:
    """``deps.db()``'s context manager: the test's connection, never closed."""

    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self.connection

    def __exit__(self, *exc):
        return False


class Deps:
    """The route's dependencies, opening the test's own connection."""

    def __init__(self, connection):
        self.db = lambda: Connections(connection)


def answer(connection, project: str = "c214"):
    """``GET /api/board?project=<slug>`` through the panel's router."""
    router = app.Router()
    board.register(router, Deps(connection))
    return router.dispatch(app.Request(
        method="GET", path="/api/board", query={"project": project},
        session="test-session"))


def body_of(response) -> dict:
    return json.loads(response.body)


def section(body: dict, section_id: str) -> dict:
    found = [item for item in body["overview"] if item["id"] == section_id]
    assert found, [item["id"] for item in body["overview"]]
    return found[0]


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------


def a_project(conn, slug: str = "c214") -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]
    conn.commit()
    return project_id


def a_task(conn, project_id: int, *, state: str, title: str = "a task",
           days_old: int = 0) -> int:
    """One Task. ``days_old`` is its ``updated_at``, set at insert: the
    lifecycle trigger rewrites ``updated_at`` on every UPDATE, so a row that
    should be older than a day has to be born that way."""
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state,"
        " updated_at) VALUES (%s, %s, 'true', 'planner', %s,"
        " now() - make_interval(days => %s)) RETURNING id",
        (project_id, title, state, days_old)).fetchone()[0]
    conn.commit()
    return task_id


def blocked_by(conn, blocked: int, blocker: int) -> None:
    conn.execute("INSERT INTO task_dependencies (blocker_id, blocked_id)"
                 " VALUES (%s, %s)", (blocker, blocked))
    conn.commit()


def a_status(conn, project_id: int, *, heartbeat_age_s: float = 2.0,
             in_flight: int = 0, queue_depth: int = 0) -> None:
    """The builder's own status row, as it writes it."""
    entries = [{"task": 100 + number, "epoch": 1, "stage": "implementation",
                "worker": 1, "attempt": 1, "started_at": None}
               for number in range(in_flight)]
    conn.execute(
        "INSERT INTO builder_status (project_id, builder_id, state,"
        " heartbeat_at, in_flight, queue_depth)"
        " VALUES (%s, 'builder-1', 'building', now() - make_interval(secs => %s),"
        " %s::jsonb, %s)",
        (project_id, heartbeat_age_s, json.dumps(entries), queue_depth))
    conn.commit()


def paused(conn, project_id: int, desired: str = "paused") -> None:
    conn.execute("INSERT INTO builder_control (project_id, desired, updated_by)"
                 " VALUES (%s, %s, 'tester')", (project_id, desired))
    conn.commit()


# ---------------------------------------------------------------------------
# 1. the order, pinned on the route's answer
# ---------------------------------------------------------------------------


def test_the_overview_answers_in_one_fixed_order(conn):
    """One row in every section: the answer is the four sections, in the order
    the requirement names, and every problem item carries a kind from the set."""
    project_id = a_project(conn)
    parked = a_task(conn, project_id, state="parked", title="Release me")
    queued = a_task(conn, project_id, state="queued", title="Queued but dead")
    cancelled = a_task(conn, project_id, state="cancelled", title="the blocker",
                       days_old=2)
    blocked_by(conn, queued, cancelled)
    a_task(conn, project_id, state="done", title="finished today")
    a_status(conn, project_id, heartbeat_age_s=2.0, in_flight=1, queue_depth=1)

    response = answer(conn)

    assert response.status == 200, response.body
    body = body_of(response)

    # The order, and only the four ids: a section outside the tuple is a change
    # that altered the order without this file changing.
    assert [item["id"] for item in body["overview"]] == list(SECTIONS)
    assert board.SECTIONS == SECTIONS
    assert PROBLEM_KINDS == board.PROBLEM_KINDS

    # Every section says something: absence, never an empty heading.
    for item in body["overview"]:
        assert item["items"], item
        assert item["count"] == len(item["items"]), item
        assert item["title"], item

    # 1. what needs you: the parked Task, named by its own title and state.
    needs = section(body, "needs-you")
    assert needs["count"] == 1, needs
    assert needs["items"][0]["task"] == parked
    assert needs["items"][0]["label"] == "Release me"
    assert needs["items"][0]["detail"] == "parked"

    # 2. problems: the queued Task behind a cancelled blocker, refused a run.
    problems = section(body, "problems")
    assert [item["kind"] for item in problems["items"]] == ["blocked-forever"]
    assert problems["items"][0]["task"] == queued
    assert f"cancelled Task {cancelled}" in problems["items"][0]["detail"]
    for item in problems["items"]:
        assert item["kind"] in board.PROBLEM_KINDS, item

    # 3. the last day: the Task that finished today, and nothing else.
    last_day = section(body, "last-day")
    assert [item["label"] for item in last_day["items"]] == ["done"]
    assert last_day["items"][0]["detail"].startswith("1 ")

    # 4. builder load: the status row's own numbers.
    load = section(body, "builder-load")
    assert [item["label"] for item in load["items"]] == [
        "In flight", "Queued", "Heartbeat", "Control"], load
    assert [item["detail"] for item in load["items"]][:2] == ["1", "1"], load
    assert load["items"][2]["detail"].endswith(" s ago"), load
    assert load["items"][3]["detail"] == "running", load


def test_the_ordering_holds_with_no_open_work(conn):
    """A quiet project: nothing needs a person and nothing happened today, and
    the surviving section is still inside the one order."""
    project_id = a_project(conn)
    a_status(conn, project_id, heartbeat_age_s=1.0)

    body = body_of(answer(conn))

    assert [item["id"] for item in body["overview"]] == ["builder-load"]
    assert body["overview"][0]["items"], "a heading with nothing under it"
    assert body["groups"]["parked"] == [] and body["counts"]["parked"] == 0


def test_a_never_started_builder_is_a_problem_and_stays_in_second_place(conn):
    """No status row is the panel's own reading of down: the
    project has no Tasks at all, and the answer still says so in second place.
    Builder load has nothing to say without a row and without queued work, so
    its section is absent rather than a heading with "0" under it."""
    project_id = a_project(conn)
    a_task(conn, project_id, state="parked", title="waiting")

    body = body_of(answer(conn))

    assert [item["id"] for item in body["overview"]] == ["needs-you", "problems"]
    problems = section(body, "problems")
    assert [item["kind"] for item in problems["items"]] == ["builder-down"]
    assert "no status row" in problems["items"][0]["detail"]


def test_a_paused_loop_with_work_waiting_is_a_problem(conn):
    """The human's own control row, with work the queue cannot hand out: the
    one kind that names the pause, and it appears after what needs you."""
    project_id = a_project(conn)
    a_task(conn, project_id, state="queued", title="waiting for a slot")
    a_status(conn, project_id, heartbeat_age_s=2.0)
    paused(conn, project_id, "paused")

    problems = section(body_of(answer(conn)), "problems")

    assert [item["kind"] for item in problems["items"]] == ["loop-paused"]
    assert problems["items"][0]["detail"].startswith("1 ")
    assert "paused" in problems["items"][0]["label"]


def test_a_draining_loop_with_work_waiting_is_named_as_such(conn):
    """A drain hands out nothing either — a deploy asked for it — and the
    board says which word the row holds rather than leaving the queue unexplained."""
    project_id = a_project(conn)
    a_task(conn, project_id, state="queued", title="waiting for the deploy")
    a_status(conn, project_id, heartbeat_age_s=2.0)
    paused(conn, project_id, "draining")

    problems = section(body_of(answer(conn)), "problems")

    assert [item["kind"] for item in problems["items"]] == ["loop-paused"]
    assert "draining" in problems["items"][0]["label"]


def test_one_row_per_section_is_enough_and_an_empty_section_is_absent(conn):
    """The same four sections with one row each; then a second project with only
    a parked Task and a live builder — its gaps are absent, never empty."""
    project_id = a_project(conn, "full")
    a_task(conn, project_id, state="parked", title="one")
    queued = a_task(conn, project_id, state="queued", title="two")
    blocker = a_task(conn, project_id, state="cancelled", title="three",
                     days_old=2)
    blocked_by(conn, queued, blocker)
    a_task(conn, project_id, state="done", title="four")
    a_status(conn, project_id)

    full = body_of(answer(conn, "full"))
    assert [item["id"] for item in full["overview"]] == list(SECTIONS)
    assert [item["count"] for item in full["overview"]] == [1, 1, 1, 4]

    quiet = a_project(conn, "quiet")
    a_task(conn, quiet, state="parked", title="only this one waits")
    a_status(conn, quiet)

    item_ids = [item["id"] for item in body_of(answer(conn, "quiet"))["overview"]]
    assert item_ids == ["needs-you", "builder-load"]
    assert "problems" not in item_ids and "last-day" not in item_ids


# ---------------------------------------------------------------------------
# 2. the closed taxonomy: a kind outside it is refused, by name
# ---------------------------------------------------------------------------


def test_a_problem_kind_outside_the_closed_set_is_refused_by_name(conn,
                                                                  monkeypatch):
    """A source that invents a kind is refused rather than drawn, and the
    refusal names the kind: the route is where the taxonomy closes, not the
    view — a view that drew an unknown kind is how one failing source becomes
    two problems."""
    a_project(conn)

    def an_unknown_kind(**_facts):
        return [{"kind": "mystery", "label": "Something new",
                 "detail": "a source nobody closed"}]

    monkeypatch.setattr(board, "PROBLEM_SOURCES",
                        board.PROBLEM_SOURCES + (an_unknown_kind,))

    response = answer(conn)
    body = body_of(response)

    assert response.status == 500, body
    assert body["ok"] is False
    assert "'mystery'" in body["error"], body
    assert "not in the closed set" in body["error"], body
    # The refusal is the whole answer: nothing was drawn for the unknown kind.
    assert "overview" not in body, body


# ---------------------------------------------------------------------------
# 3. the route writes nothing
# ---------------------------------------------------------------------------


TABLES = ("projects", "tasks", "task_dependencies", "attempts", "events",
          "builder_control", "builder_status", "board_messages")


def row_counts(conn) -> dict:
    counts = {}
    for table in TABLES:
        counts[table] = conn.execute(
            f"SELECT count(*) FROM {table}").fetchone()[0]
        conn.commit()
    return counts


def test_the_route_writes_nothing(conn, events):
    """One read of the queue: no row anywhere, and no event of the route's own
    beyond ``board.read`` (the overview reads the board, it decides
    nothing)."""
    project_id = a_project(conn)
    a_task(conn, project_id, state="parked", title="read me")
    a_status(conn, project_id)
    before = row_counts(conn)

    response = answer(conn)

    assert response.status == 200, response.body
    assert row_counts(conn) == before
    asked = [kind for component, kind, _fields in events
             if component == "panel" and kind.startswith("board.")]
    assert asked == ["board.read"], asked
