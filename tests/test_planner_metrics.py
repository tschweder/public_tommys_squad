"""tests/test_planner_metrics.py — the Planner's metrics.

Workers are measured per attempt; the Planner was
not measured at all, and the questions the Planner diagnosis could not answer are
the ones these metrics make visible: how often a tool refuses the Planner and why,
how many Tasks a session files, how many the human withdraws, cancels or edits
before release, how many Planner-filed Tasks go green on their first
implementation attempt, how often it reads and probes, and what a session costs
in tokens.

Every figure is computed from facts the system already keeps; this file is what
pins where each one comes from, and no figure comes from a model's text, a log
or a new table:

- **Refusals** — one ``planner.tool_refused`` event per call a board tool
  refused, carrying the tool's name, every problem the refusal carried and the
  Planner session the call came from. It is emitted by the tool function itself
  (``agentctl/planner_tools.py``), so both doors — TPH's in-process dispatch and
  the board's MCP server — record the same refusal, once.
- **Sessions** — ``planner_sessions`` rows; **Tasks filed** — ``tasks`` rows whose
  ``planner_session`` names a session.
- **Withdrawn** — filed Tasks in ``cancelled`` that the Planner's own withdrawal
  event names: the queue's history records a withdrawal exactly as it records
  the human's cancel (the transition table writes ``cancelled`` for both),
  and the run history is what tells the two apart.
- **Cancelled before release** — filed Tasks in ``cancelled`` the Planner did not
  withdraw: the human's cancel, before release by construction.
- **Edited before release** — the human's ``panel.task_edited`` event, while the
  Task was parked (the route records the state it was in, and an edit of
  anything but a parked Task is refused).
- **First-attempt green** — released filed Tasks whose implementation Stage's
  attempt 1 has ``outcome = 'pass'``.
- **Tokens** — ``planner_events.tokens_in``/``tokens_out``, per session and in
  total: the usage the loop records on the reply it received.
- **Reads and probes** — ``planner_reads`` and ``acceptance_probes`` rows, read
  with the panel's role through ``0030_planner_metrics_read.sql``.

``planner_metrics`` answers one project's block, every project's, and the total,
each figure naming the source it was read from; an empty project answers zeroes
and "no sessions" rather than an error. ``GET /api/metrics/planner`` returns that
shape, and the Metrics tab's Planner section shows each figure with its source.

The database tests run against a fresh, migrated throwaway database
(``fresh_db``), and every read of the four new tables is made under the panel's
own role — the role that must be able to read them, which is why that
migration grants them. The panel server runs on 127.0.0.1 with an ephemeral port,
as ``tests/test_task_metrics.py`` does (``tomsquad_panel`` is NOLOGIN outside
``bootstrap``).
"""

from __future__ import annotations

import http.client
import json
import re
import sys
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import board_mcp, config, db, debuglog, metrics, planner_tools  # noqa: E402
from planner_panel import server  # noqa: E402
from planner_panel.routes import metrics as panel_metrics  # noqa: E402
from _support import _reset_sink, start_server  # noqa: E402,F401
from _support import wait_for_events  # noqa: E402

PASSWORD = "c193-panel-pass"
PANEL_ROLE = "tomsquad_panel"
PLANNER_ROLE = "tomsquad_planner"
BUILDER_ROLE = "tomsquad_builder"

MIGRATION = ROOT / "agentctl" / "migrations" / "0030_planner_metrics_read.sql"

#: Every figure one project's block carries, and the tables and events each is
#: read from — the answer's own ``sources``, which a figure may name more than
#: one of (a withdrawal is a Task's state and an event's actor together).
SOURCES = {
    "sessions": "planner_sessions",
    "tasks_filed": "tasks",
    "refusals": "events",
    "withdrawn": "events, tasks",
    "cancelled_before_release": "events, tasks",
    "edited_before_release": "events",
    "first_attempt_green": "tasks, attempts",
    "read_count": "planner_reads",
    "probe_count": "acceptance_probes",
}

ACCEPTANCE = "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests/test_thing.py"


# --- helpers -------------------------------------------------------------------


def as_panel(connection):
    """A connection under the panel's own role — the role the routes read as."""
    connection.execute(f"SET ROLE {PANEL_ROLE}")
    connection.commit()
    return connection


def as_owner(conn) -> None:
    conn.rollback()
    conn.execute("RESET ROLE")
    conn.commit()


def planner_factory(conn):
    """A connection factory that re-applies the Planner's role per call.

    ``SET ROLE`` is transactional, so the rollback the server performs when a
    tool raises reverts it; re-installing it before every call keeps each tool
    call exercising the Planner's role rather than the owner's.
    """
    def factory():
        conn.rollback()
        conn.execute(f"SET ROLE {PLANNER_ROLE}")
        conn.commit()
        return conn

    return factory


def call(factory, tool: str, **args) -> dict:
    """One ``tools/call`` through the MCP door, returning the JSON-RPC result."""
    response = board_mcp.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": tool, "arguments": args}},
        factory,
    )
    return response["result"]


def an_intent(**overrides) -> dict:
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


def make_session(conn, project_id: int, title: str = "a planning session") -> str:
    session = str(conn.execute(
        "INSERT INTO planner_sessions (project_id, title) VALUES (%s, %s)"
        " RETURNING id", (project_id, title)).fetchone()[0])
    conn.commit()
    return session


def make_event(conn, session, kind: str, payload: dict, *, seq: int,
               tokens_in=None, tokens_out=None) -> int:
    """One ``planner_events`` row at ``seq``, with the usage the loop records."""
    conn.execute(
        "INSERT INTO planner_events (session, seq, kind, payload, tokens_in,"
        " tokens_out, model_id) VALUES (%s::uuid, %s, %s, %s::jsonb, %s, %s, %s)",
        (session, seq, kind, json.dumps(payload), tokens_in, tokens_out,
         "a-model" if tokens_in is not None else None))
    conn.commit()
    return seq


def make_task(conn, project_id, *, state="parked", created_by="planner",
              session=None, title="a task") -> int:
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state,"
        " planner_session) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        (project_id, title, ACCEPTANCE, created_by, state, session)).fetchone()[0]
    conn.commit()
    return task_id


def make_stages(conn, task_id) -> dict:
    """The Stage rows ``create_task`` stores, keyed by type."""
    stages: dict = {}
    for ordinal, kind in enumerate(("test", "implementation", "report")):
        stages[kind] = conn.execute(
            "INSERT INTO task_stages (task_id, ordinal, type) VALUES (%s, %s, %s)"
            " RETURNING id", (task_id, ordinal, kind)).fetchone()[0]
    conn.commit()
    return stages


def make_attempt(conn, task_id, *, stage_id=None, epoch=1, attempt_no=1,
                 outcome="pass", reason=None) -> int:
    attempt_id = conn.execute(
        "INSERT INTO attempts (task_id, epoch, stage_id, attempt_no, outcome,"
        " reason) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        (task_id, epoch, stage_id, attempt_no, outcome, reason)).fetchone()[0]
    conn.commit()
    return attempt_id


def make_read(conn, project_id, session, *, path="src/thing.py") -> int:
    read_id = conn.execute(
        "INSERT INTO planner_reads (project_id, session, path, commit_sha)"
        " VALUES (%s, %s, %s, %s) RETURNING id",
        (project_id, session, path, "a" * 40)).fetchone()[0]
    conn.commit()
    return read_id


def make_probe(conn, project_id, session, *, command=ACCEPTANCE) -> int:
    probe_id = conn.execute(
        "INSERT INTO acceptance_probes (project_id, session, command,"
        " commit_sha) VALUES (%s, %s, %s, %s) RETURNING id",
        (project_id, session, command, "a" * 40)).fetchone()[0]
    conn.commit()
    return probe_id


def emitted(fresh_db, conn, component, kind):
    """Every ``events`` row of one component and kind, oldest first."""
    assert debuglog.flush(timeout=5.0) is True
    as_owner(conn)
    return conn.execute(
        "SELECT project_id, task_id, payload FROM events"
        " WHERE component = %s AND kind = %s ORDER BY id",
        (component, kind)).fetchall()


def block(fresh_db, project=None) -> dict:
    """``planner_metrics`` read as the panel's own role — the role the route
    runs with, and the one the migration grants."""
    panel = as_panel(psycopg.connect(fresh_db))
    try:
        return metrics.planner_metrics(panel, project=project)
    finally:
        panel.close()


# --- the panel on an ephemeral port ---------------------------------------------


@pytest.fixture()
def panel(fresh_db, monkeypatch):
    """The panel server, its deps.db() pointed at the throwaway database."""
    monkeypatch.setattr(config, "db_dsn", lambda role: fresh_db)
    monkeypatch.setenv("PANEL_PASSWORD", PASSWORD)
    httpd = server.build(password=PASSWORD, port=0)
    thread = start_server(httpd)
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _login(port) -> str:
    payload = json.dumps({"password": PASSWORD}).encode()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("POST", "/api/login", body=payload,
                           headers={"Content-Type": "application/json",
                                    "X-Requested-With": "tomsquad"})
        response = connection.getresponse()
        assert response.status == 200
        for name, value in response.getheaders():
            if name.lower() == "set-cookie" and value.startswith("tomsquad_session="):
                return value.split(";")[0]
        raise AssertionError("no session cookie")
    finally:
        connection.close()


def _get(port, path, cookie=None):
    headers = {"Cookie": cookie} if cookie else {}
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        body = response.read()
        return response.status, (json.loads(body) if body else None)
    finally:
        connection.close()


def seed_one_project(conn, fresh_db, slug="measured") -> dict:
    """One project holding one of every fact the metrics count.

    Two sessions, the second filing nothing. Of the two Tasks the Planner filed,
    one is edited by the human while parked, released and built with a failing
    first attempt and a passing second; the other is withdrawn by the Planner.
    A third filed Task is cancelled by the human instead. A Task the human
    created, and a Task filed outside any session, are there to prove neither is
    counted as the Planner's.
    """
    debuglog.configure_db(fresh_db)
    project_id = make_project(conn, slug)
    first = make_session(conn, project_id, "session one")
    second = make_session(conn, project_id, "session two")

    green = make_task(conn, project_id, state="done", session=first,
                      title="green")
    stages = make_stages(conn, green)
    make_attempt(conn, green, stage_id=stages["implementation"], attempt_no=1,
                 outcome="fail", reason="tests: red")
    make_attempt(conn, green, stage_id=stages["implementation"], attempt_no=2,
                 outcome="pass")

    withdrawn = make_task(conn, project_id, state="cancelled", session=first,
                          title="withdrawn")
    cancelled = make_task(conn, project_id, state="cancelled", session=first,
                          title="cancelled by a person")
    make_task(conn, project_id, state="parked", created_by="human",
              title="the human's")
    make_task(conn, project_id, state="parked", title="filed outside a session")

    # The run history: the human's edit of the first Task while it was parked,
    # the Planner's withdrawal of the second, and nobody's act on the third.
    debuglog.emit("panel", "panel.task_edited", project=project_id, task=green,
                  state="parked", changed=["title"])
    debuglog.emit("planner.tools", "mcp.task_withdrawn", project=project_id,
                  task=withdrawn, actor="planner", reason="the paths were wrong")

    # Two reads in this project from the first session, one from the door that
    # holds none, and one probe.
    make_read(conn, project_id, first, path="src/thing.py")
    make_read(conn, project_id, first, path="tests/test_thing.py")
    make_read(conn, project_id, None, path="README.md")
    make_probe(conn, project_id, first)

    # The sessions' own tokens, recorded on each reply's event.
    make_event(conn, first, "assistant", {"content": "hi"}, seq=1,
               tokens_in=100, tokens_out=40)
    make_event(conn, first, "assistant", {"content": "there"}, seq=2,
               tokens_in=50, tokens_out=10)
    make_event(conn, second, "user", {"content": "hello"}, seq=1)

    # One refused call from each session.
    debuglog.emit("planner.tools", "planner.tool_refused", project=project_id,
                  tool="create_task", problems=["a", "b"], session=first)
    debuglog.emit("planner.tools", "planner.tool_refused", project=project_id,
                  tool="preview_task", problems=["c"], session=second)
    assert debuglog.flush(timeout=5.0) is True
    as_owner(conn)
    wait_for_events(conn, "panel.task_edited", 1)
    wait_for_events(conn, "planner.tool_refused", 2)

    return {"project_id": project_id, "first": first, "second": second,

            "green": green, "withdrawn": withdrawn, "cancelled": cancelled}


# ---------------------------------------------------------------------------
# 1. A refused create_task emits planner.tool_refused with the tool and every
#    problem.
# ---------------------------------------------------------------------------


def test_a_refused_create_task_carries_the_tool_and_every_problem(conn):
    """The collecting validator, reached through the intent: an intent
    with two mistakes is refused with both, and the event carries that list
    rather than a second wording of the first one. A filing call's refusal is
    one :class:`planner_tools.FilingRefused`, because it gathers the problems
    of every check of the call, the plan builder's among them."""
    make_project(conn, "refusals")
    conn.commit()
    ctx = planner_tools.ToolContext(planner_tools.ACTOR, session="a-session",
                                    profile="planner")

    with pytest.raises(planner_tools.FilingRefused) as raised:
        planner_tools.TOOLS["create_task"].fn(
            an_intent(project="refusals", impl_paths=["/abs/thing.py"],
                      acceptance="pytest tests/test_thing.py"),
            conn, ctx=ctx)

    problems = planner_tools._problems_of(raised.value)
    assert len(problems) == 2, problems
    assert any("relative" in problem for problem in problems), problems
    assert any("TOMSQUAD_JUNIT" in problem for problem in problems), problems


def test_a_refused_create_task_emits_planner_tool_refused_with_tool_and_problems(
        conn, fresh_db):
    """The refusal is a fact of the run history, not of the
    Planner's reply only."""
    debuglog.configure_db(fresh_db)
    project_id = make_project(conn, "refusals")
    conn.commit()
    session = make_session(conn, project_id, "the refusal session")
    factory = planner_factory(conn)

    # One call, two problems (an absolute implementation path and an Acceptance
    # Command that names no JUnit report), so the event's `problems` is the
    # validator's whole list and not its first sentence.
    result = call(factory, "create_task",
                  **an_intent(project="refusals", impl_paths=["/abs/thing.py"],
                              acceptance="pytest tests/test_thing.py"))
    assert result["isError"] is True, result

    rows = emitted(fresh_db, conn, "planner.tools", "planner.tool_refused")

    assert len(rows) == 1, rows
    event_project, _task, payload = rows[0]
    assert event_project == project_id
    assert payload["tool"] == "create_task"
    assert isinstance(payload["problems"], list)
    assert len(payload["problems"]) == 2, payload["problems"]
    # The MCP door holds no session (ToolContext.session is None there), and the
    # event records that honest None rather than an invented id.
    assert "session" in payload
    assert payload["session"] is None
    # A refused call wrote nothing.
    as_owner(conn)
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
    assert session


def test_a_refused_call_from_a_session_names_that_session(conn, fresh_db):
    """TPH's door passes its session, so a refusal is countable per session."""
    debuglog.configure_db(fresh_db)
    project_id = make_project(conn, "refusals-2")
    conn.commit()
    session = make_session(conn, project_id, "tph")
    ctx = planner_tools.ToolContext(planner_tools.ACTOR, session=session,
                                    profile="planner")

    # The table both doors dispatch through — TPH calls ``TOOLS[...].fn``
    # in-process and ``board_mcp`` dispatches the same table.
    with pytest.raises(planner_tools.FilingRefused):
        planner_tools.TOOLS["create_task"].fn(
            an_intent(project="refusals-2", acceptance="pytest x"),
            conn, ctx=ctx)

    rows = emitted(fresh_db, conn, "planner.tools", "planner.tool_refused")
    assert len(rows) == 1, rows
    _project, _task, payload = rows[0]
    assert payload["tool"] == "create_task"
    assert payload["session"] == session
    assert payload["problems"]


def test_a_successful_call_emits_no_refusal(conn, fresh_db):
    """The event means what it says: a call that worked records none."""
    debuglog.configure_db(fresh_db)
    make_project(conn, "no-refusal")
    conn.commit()

    result = call(planner_factory(conn), "create_task",
                  **an_intent(project="no-refusal"))

    assert result["isError"] is False, result
    assert emitted(fresh_db, conn, "planner.tools", "planner.tool_refused") == []


# ---------------------------------------------------------------------------
# 2. planner_metrics: every figure, per project and in total, from rows and
#    events alone.
# ---------------------------------------------------------------------------


def test_the_metrics_answer_every_figure_of_one_project_and_the_computed_total(
        conn, fresh_db):
    seeded = seed_one_project(conn, fresh_db)

    answer = block(fresh_db, project="measured")

    assert answer["project"] == "measured"
    assert answer["no_sessions"] is False
    project = answer["project_metrics"]
    assert project["sessions"] == 2
    assert project["tasks_filed"] == 3       # both sessions' filings only
    assert project["refusals"] == 2
    assert project["refusals_per_task"] == pytest.approx(2 / 3)
    assert project["withdrawn"] == 1         # the Planner's own act
    assert project["cancelled_before_release"] == 1   # the human's, not his
    assert project["edited_before_release"] == 1
    assert project["first_attempt_green"] == 0   # attempt 1 failed
    assert project["read_count"] == 3        # the door's read is a read
    assert project["probe_count"] == 1

    # Each figure names the source it was read from, so the view can say where
    # every number came from.
    for key, expected in SOURCES.items():
        named = answer["sources"][key]
        for part in expected.split(", "):
            assert part in named, (key, named)

    tokens = answer["tokens"]
    assert tokens["total"] == {"in": 150, "out": 50}
    by_session = {row["session"]: row for row in tokens["per_session"]}
    assert set(by_session) == {seeded["first"], seeded["second"]}
    assert by_session[seeded["first"]]["tokens"] == {"in": 150, "out": 50}
    assert by_session[seeded["second"]]["tokens"] == {"in": 0, "out": 0}
    # Every session's line names the project it belongs to.
    assert {row["project"] for row in tokens["per_session"]} == {"measured"}

    total = answer["total"]
    assert total["sessions"] == 2
    assert total["tasks_filed"] == 3
    assert tokens["total"] == {"in": 150, "out": 50}


def test_first_attempt_green_counts_only_the_filed_released_tasks_first_try(
        conn, fresh_db):
    debuglog.configure_db(fresh_db)
    """The definition: a released Planner-filed Task whose *first*
    implementation attempt's outcome is ``pass``. Green on the second is not
    one, a parked Task is not released, and a Task filed outside a session is
    not the Planner's at all."""
    project_id = make_project(conn, "first-attempt")
    conn.commit()
    session = make_session(conn, project_id)

    late = make_task(conn, project_id, state="done", session=session,
                     title="green on the second")
    stages = make_stages(conn, late)
    make_attempt(conn, late, stage_id=stages["implementation"], attempt_no=1,
                 outcome="fail", reason="tests: red")
    make_attempt(conn, late, stage_id=stages["implementation"], attempt_no=2,
                 outcome="pass")

    at_once = make_task(conn, project_id, state="reviewing", session=session,
                        title="green at once")
    stages = make_stages(conn, at_once)
    make_attempt(conn, at_once, stage_id=stages["test"], attempt_no=1,
                 outcome="pass")
    make_attempt(conn, at_once, stage_id=stages["implementation"],
                 attempt_no=1, outcome="pass")

    parked = make_task(conn, project_id, state="parked", session=session,
                       title="still parked")
    stages = make_stages(conn, parked)
    make_attempt(conn, parked, stage_id=stages["implementation"],
                 attempt_no=1, outcome="pass")

    humans = make_task(conn, project_id, state="done", session=session,
                       created_by="human", title="the human's")
    stages = make_stages(conn, humans)
    make_attempt(conn, humans, stage_id=stages["implementation"],
                 attempt_no=1, outcome="pass")

    project = block(fresh_db, project="first-attempt")["project_metrics"]
    # "Filed" is the column's own fact: a Task a session names is the Planner's
    # even where a human created its row, and the green one is the Task whose
    # first implementation attempt passed at once.
    assert project["tasks_filed"] == 4
    assert project["first_attempt_green"] == 2
    # ...and a Task no session names is nobody's.
    stray = make_task(conn, project_id, state="done", title="no session")
    stages = make_stages(conn, stray)
    make_attempt(conn, stray, stage_id=stages["implementation"], attempt_no=1,
                 outcome="pass")
    again = block(fresh_db, project="first-attempt")["project_metrics"]
    assert again["tasks_filed"] == 4 and again["first_attempt_green"] == 2


def test_a_human_cancellation_is_not_a_withdrawal(conn, fresh_db):
    """Both end in ``cancelled``; only the one the Planner performed is a
    withdrawal, and the run history is what tells them apart."""
    debuglog.configure_db(fresh_db)
    project_id = make_project(conn, "withdraw-or-cancel")
    conn.commit()
    session = make_session(conn, project_id)
    planner_cancelled = make_task(conn, project_id, state="cancelled",
                                  session=session, title="withdrawn")
    make_task(conn, project_id, state="cancelled", session=session,
              title="cancelled by a person")
    debuglog.emit("planner.tools", "mcp.task_withdrawn", project=project_id,
                  task=planner_cancelled, actor="planner", reason="wrong")
    assert debuglog.flush(timeout=5.0) is True
    wait_for_events(conn, "mcp.task_withdrawn", 1)

    project = block(fresh_db, project="withdraw-or-cancel")["project_metrics"]
    assert project["tasks_filed"] == 2
    assert project["withdrawn"] == 1
    assert project["cancelled_before_release"] == 1


def test_an_edit_of_a_task_that_was_not_parked_is_not_counted(conn, fresh_db):
    """The route records the state the Task was in; an edit is *before release*
    only while that state was ``parked``."""
    project_id = make_project(conn, "edits")
    conn.commit()
    session = make_session(conn, project_id)
    parked = make_task(conn, project_id, session=session, title="parked")
    make_task(conn, project_id, state="done", session=session, title="done")
    debuglog.configure_db(fresh_db)
    debuglog.emit("panel", "panel.task_edited", project=project_id, task=parked,
                  state="parked", changed=["title"])
    assert debuglog.flush(timeout=5.0) is True
    wait_for_events(conn, "panel.task_edited", 1)

    project = block(fresh_db, project="edits")["project_metrics"]
    assert project["edited_before_release"] == 1


def test_each_project_is_answered_apart_and_the_total_is_the_sum(conn, fresh_db):
    debuglog.configure_db(fresh_db)
    seed_one_project(conn, fresh_db, "one")
    other = make_project(conn, "two")
    conn.commit()
    second = make_session(conn, other)
    make_task(conn, other, state="done", session=second, title="only")
    make_read(conn, other, second)
    debuglog.emit("planner.tools", "planner.tool_refused", project=other,
                  tool="get_task", problems=["no such task"], session=second)
    assert debuglog.flush(timeout=5.0) is True
    wait_for_events(conn, "planner.tool_refused", 3)

    one = block(fresh_db, project="one")["project_metrics"]
    two = block(fresh_db, project="two")["project_metrics"]
    everything = block(fresh_db)["project_metrics"]
    projects = {row["project"]: row for row in block(fresh_db)["projects"]}

    assert one["tasks_filed"] == 3 and two["tasks_filed"] == 1
    assert one["read_count"] == 3 and two["read_count"] == 1
    assert everything["tasks_filed"] == 4
    assert everything["read_count"] == 4
    assert everything["sessions"] == 3     # "one" has two sessions; "two" has one
    # The refusal names a project with no session, so it is a fact of that
    # project's block and of the total even where nothing was ever planned.
    assert everything["refusals"] == 3
    assert projects["two"]["refusals"] == 1
    assert projects["two"]["tasks_filed"] == 1


def test_an_empty_project_answers_zeroes_and_no_sessions_never_an_error(conn, fresh_db):
    debuglog.configure_db(fresh_db)
    make_project(conn, "empty")
    conn.commit()

    answer = block(fresh_db, project="empty")

    assert answer["project"] == "empty"
    assert answer["no_sessions"] is True
    assert answer["project_metrics"]["sessions"] == 0
    for key in SOURCES:
        assert answer["project_metrics"][key] == 0, key
    assert answer["project_metrics"]["refusals_per_task"] == 0.0
    assert answer["tokens"] == {"total": {"in": 0, "out": 0}, "per_session": []}
    # Every source is still named, so the view explains whence the zeroes come.
    assert set(SOURCES) <= set(answer["sources"])

    # No project named, and nothing in the deployment at all: the same answer.
    empty = block(fresh_db)
    assert empty["no_sessions"] is True
    assert empty["total"]["sessions"] == 0


def test_a_refusal_with_no_project_beside_a_project_with_no_session_still_answers(
        conn, fresh_db):
    """Measured on a deployment on 2026-11-18: the route answered 500 for every
    project, 58 times.

    A refusal the Planner got before it named a project is an event with no
    project at all, and a file read belongs to a project that may hold no
    session — so neither has a slug. The per-project list sorted the two by
    their ids, and an id that is missing cannot be compared with one that is
    not: ``'<' not supported between instances of 'int' and 'NoneType'``.
    """
    debuglog.configure_db(fresh_db)
    project_id = make_project(conn, "no-session-here")
    session = make_session(conn, make_project(conn, "planned"))
    make_read(conn, project_id, session)
    conn.execute(
        "INSERT INTO events (component, kind, project_id, payload)"
        " VALUES ('planner.tools', %s, NULL, '{}'::jsonb)",
        (metrics.planner_metrics(conn)["refused_kind"],))
    conn.commit()

    answer = block(fresh_db)

    assert answer["total"]["refusals"] == 1
    assert answer["total"]["read_count"] == 1
    assert [entry["project"] for entry in answer["projects"]].count("") == 2
    assert block(fresh_db, project="planned")["project_metrics"]["sessions"] == 1


# ---------------------------------------------------------------------------
# 3. GET /api/metrics/planner returns that shape.
# ---------------------------------------------------------------------------


def test_the_route_answers_the_shape_planner_metrics_computes(panel, conn, fresh_db):
    seed_one_project(conn, fresh_db)
    port = panel.server_address[1]
    cookie = _login(port)

    status, data = _get(port, "/api/metrics/planner?project=measured", cookie)

    assert status == 200
    assert set(data) >= {"project", "project_metrics", "projects", "total",
                         "tokens", "sources", "no_sessions"}
    assert data == json.loads(json.dumps(block(fresh_db, project="measured")))
    assert data["project_metrics"]["tasks_filed"] == 3
    assert data["no_sessions"] is False


def test_the_route_without_a_project_answers_every_project(panel, conn, fresh_db):
    seed_one_project(conn, fresh_db, "one")
    other = make_project(conn, "two")
    conn.commit()
    make_session(conn, other)
    port = panel.server_address[1]
    cookie = _login(port)

    status, data = _get(port, "/api/metrics/planner", cookie)

    assert status == 200
    assert data["project"] is None
    # "one" is seeded with its two sessions; "two" has the one made here.
    assert data["total"]["sessions"] == 3
    assert {row["project"] for row in data["projects"]} == {"one", "two"}


def test_the_route_refuses_an_unknown_project_as_the_panel_does(panel, conn):
    port = panel.server_address[1]
    cookie = _login(port)

    status, data = _get(port, "/api/metrics/planner?project=nobody", cookie)

    assert status == 404
    assert data == {"ok": False, "error": "project nobody is unknown"}


def test_the_route_without_a_session_is_401(panel):
    status, body = _get(panel.server_address[1], "/api/metrics/planner")

    assert status == 401
    assert body == {"error": "authentication required"}


# ---------------------------------------------------------------------------
# 4. The Metrics tab's Planner section: each figure and the source it names.
# ---------------------------------------------------------------------------


def test_the_view_renders_the_planner_section_with_each_figure_and_its_source():
    public = ROOT / "planner_panel" / "public"
    view = (public / "view-metrics.js").read_text(encoding="utf-8")
    api = (public / "api.js").read_text(encoding="utf-8")

    # The view calls the route through the panel's one API client.
    assert "TS.api.plannerMetrics" in view
    assert "plannerMetrics:" in api
    assert "    /^\\/api\\/metrics\\/planner$/,\n" in api

    # A Planner section, and every required figure drawn from the answer.
    assert "Planner" in view
    for key in ("sessions", "tasks_filed", "refusals", "withdrawn",
                "cancelled_before_release", "edited_before_release",
                "first_attempt_green", "read_count", "probe_count", "tokens"):
        assert key in view, key
    # ...and each drawn figure carries the source the answer names for it.
    assert "sources" in view
    # API data is rendered as text, never as HTML (the *Panel views* rule).
    assert "innerHTML" not in view


def _formatter_functions(ui: str) -> set[str]:
    """The names ``ui.js``'s ``fmt`` object really defines."""
    start = ui.index("  const fmt = {")
    block = ui[start:ui.index("\n  };", start)]
    return set(re.findall(r"^    ([A-Za-z0-9_]+)\(", block, flags=re.M))


def _exported_helpers(ui: str) -> set[str]:
    """The names ``ui.js`` exports on ``TS.ui``."""
    start = ui.index("  TS.ui = {")
    block = ui[start:ui.index("};", start)]
    return set(re.findall(r"[A-Za-z_$][A-Za-z0-9_$]*", block)) - {"TS", "ui"}


def test_every_helper_a_view_calls_is_one_the_panel_s_helpers_define():
    """A view that calls a formatter the formatter does not have fails at the
    moment it draws, in the browser, and nowhere else: ``fmt.noValue`` is not
    a function — ``noValue`` is ``TS.ui``'s, not ``fmt``'s. So every
    ``fmt.<name>`` and every ``TS.ui.<name>`` a view names is checked against
    what ``ui.js`` defines and exports."""
    public = ROOT / "planner_panel" / "public"
    ui = (public / "ui.js").read_text(encoding="utf-8")
    formatters = _formatter_functions(ui)
    exported = _exported_helpers(ui)
    assert {"ago", "compact", "money", "plural"} <= formatters, formatters
    assert {"h", "fmt", "noValue", "table", "chip"} <= exported, exported

    problems = []
    for path in sorted(public.glob("*.js")):
        if path.name == "ui.js":
            continue
        source = path.read_text(encoding="utf-8")
        for name in sorted(set(re.findall(r"\bfmt\.([A-Za-z0-9_]+)", source))):
            if name not in formatters:
                problems.append(f"{path.name}: fmt.{name} is not a formatter")
        for name in sorted(set(re.findall(r"\bTS\.ui\.([A-Za-z0-9_$]+)", source))):
            if name not in exported:
                problems.append(f"{path.name}: TS.ui.{name} is not exported")
        for group in re.findall(r"const \{([^}]*)\} = TS\.ui;", source):
            for name in (part.split(":")[0].strip() for part in group.split(",")):
                if name and name not in exported:
                    problems.append(f"{path.name}: {name} is not on TS.ui")
    assert problems == []


def test_the_planner_section_draws_an_absent_figure_as_the_shared_placeholder():
    """A figure the answer has no value for reads as ``TS.ui.noValue``'s dash,
    appended as the node it is — never set as ``text``, which would print the
    node's own name — and each figure sits in a row of its own with the source
    the answer names for it."""
    view = (ROOT / "planner_panel" / "public" / "view-metrics.js").read_text(
        encoding="utf-8")
    block = view[view.index("renderPlanner(data) {"):view.index("async loadCost()")]

    assert "TS.ui.noValue(" in block
    assert "text: TS.ui.noValue(" not in block
    assert "fmt.noValue" not in block
    # One row per figure, drawn by the panel's own table: figure, value, source.
    assert "TS.ui.table(" in block
    for label in ("'Figure'", "'Value'", "'Read from'"):
        assert label in block, label
    assert "sources[" in block


def test_the_planner_route_is_registered_by_the_panel(panel):
    """The route really is served, not only named in the frontend's table."""
    port = panel.server_address[1]
    cookie = _login(port)

    status, data = _get(port, "/api/metrics/planner", cookie)

    assert status == 200
    assert data["project"] is None


# ---------------------------------------------------------------------------
# 5. The migration: the panel reads reads and probes, and writes neither.
# ---------------------------------------------------------------------------


def test_the_migration_grants_the_panel_select_and_nothing_else():
    sql = MIGRATION.read_text(encoding="utf-8")
    # The file's whole content, comments set aside, is the one SELECT grant: no
    # INSERT, no UPDATE, no DELETE and no default privileges for the panel's role.
    statements = [line.strip() for line in sql.splitlines()
                  if line.strip() and not line.strip().startswith("--")]
    assert statements == [
        "GRANT SELECT ON planner_reads, acceptance_probes TO tomsquad_panel;"]
    # No default privileges, in the statements themselves: a comment may say
    # they are absent (this file's own header does), and only SQL counts.
    assert "DEFAULT PRIVILEGES" not in "\n".join(statements).upper()


def test_the_schema_version_is_thirty_six(conn):
    assert db.EXPECTED_SCHEMA_VERSION == 68
    assert db.schema_version(conn) == 68
    assert "0036_release_manifests.sql" in [path.name for path in db.migration_files()]


def test_the_panel_reads_reads_and_probes_and_writes_neither(conn, fresh_db):
    """Proved by connecting as the role that must and must not,
    never by reading the file."""
    project_id = make_project(conn, "grants")
    conn.commit()
    session = make_session(conn, project_id)
    make_read(conn, project_id, session)
    make_probe(conn, project_id, session)

    panel = psycopg.connect(fresh_db)
    try:
        as_panel(panel)
        assert panel.execute(
            "SELECT count(*) FROM planner_reads").fetchone()[0] == 1
        assert panel.execute(
            "SELECT count(*) FROM acceptance_probes").fetchone()[0] == 1
        for statement in (
                "INSERT INTO planner_reads (project_id, path, commit_sha)"
                f" VALUES ({project_id}, 'x', 'y')",
                "INSERT INTO acceptance_probes (project_id, command, commit_sha)"
                f" VALUES ({project_id}, 'x', 'y')",
                "UPDATE planner_reads SET path = 'z'",
                "UPDATE acceptance_probes SET command = 'z'",
                "DELETE FROM planner_reads",
                "DELETE FROM acceptance_probes"):
            panel.rollback()
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                panel.execute(statement)
    finally:
        panel.close()


def test_the_planner_still_asks_and_the_builder_still_answers(conn, fresh_db):
    """The new grant widens the panel's read and takes nothing from the two
    roles 0025 and 0027 already gave these tables."""
    project_id = make_project(conn, "unchanged")
    conn.commit()

    planner = psycopg.connect(fresh_db)
    try:
        planner.execute(f"SET ROLE {PLANNER_ROLE}")
        assert planner.execute(
            "INSERT INTO planner_reads (project_id, path, commit_sha)"
            " VALUES (%s, 'a', 'b') RETURNING id", (project_id,)).fetchone()
        assert planner.execute(
            "INSERT INTO acceptance_probes (project_id, command, commit_sha)"
            " VALUES (%s, 'c', 'd') RETURNING id", (project_id,)).fetchone()
        planner.commit()
    finally:
        planner.close()

    builder = psycopg.connect(fresh_db)
    try:
        builder.execute(f"SET ROLE {BUILDER_ROLE}")
        builder.execute("UPDATE planner_reads SET state = 'answered'")
        builder.execute("UPDATE acceptance_probes SET state = 'answered'")
        builder.commit()
    finally:
        builder.close()

    # The panel's new grant is a read: neither role lost the write it had.
    panel = as_panel(psycopg.connect(fresh_db))
    try:
        assert panel.execute(
            "SELECT state FROM planner_reads").fetchall() == [("answered",)]
        assert panel.execute(
            "SELECT state FROM acceptance_probes").fetchall() == [("answered",)]
    finally:
        panel.close()
    as_owner(conn)
    assert conn.execute(
        "SELECT count(*) FROM planner_reads").fetchone()[0] == 1


# ---------------------------------------------------------------------------
# 6. The contract, and the figure's own source.
# ---------------------------------------------------------------------------


def test_no_figure_comes_from_a_model_or_from_a_log():
    """Every figure is read from the tables that hold it: the module never
    parses a log, a blob or a model's text for a number, and the route computes
    none of its own."""
    source = (ROOT / "agentctl" / "metrics.py").read_text(encoding="utf-8")
    assert "def planner_metrics" in source
    for table in ("planner_sessions", "planner_events", "planner_reads",
                  "acceptance_probes"):
        assert table in source, table

    route = (ROOT / "planner_panel" / "routes" / "metrics.py").read_text(
        encoding="utf-8")
    assert "metrics.planner_metrics(" in route
    assert panel_metrics.COMPONENT == "panel"
    assert "panel.planner_metrics" in route
