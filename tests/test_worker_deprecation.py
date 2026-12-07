"""tests/test_worker_deprecation.py — deprecation, the softer human act.

**Retirement** is a recorded human act with a reason, and it is permanent:
the name comes back only by another named act recording why. A profile that is
being *replaced* rather than withdrawn needs the softer act — keep the plans that
exist, refuse the new ones:

- **a deprecation is a row written by the panel's role alone**. Its
  function is ``SECURITY DEFINER``, EXECUTE is revoked from PUBLIC and granted to
  ``tomsquad_panel``; the builder's and the Planner's roles are refused by the
  database, which is how a rule is proved rather than read. The table is
  insert-only for every role and the row carries the human's reason, the actor and
  the time;
- **it is reversible, and each act keeps its own row.** Un-deprecating writes its
  own row with its own reason; no row is ever updated, so "why was this
  deprecated?" and "why was it brought back?" are both answerable;
- **it is distinct from retirement.** Two tables, two functions and two rows: a
  deprecation writes nothing to ``worker_retirements`` and a retirement writes
  nothing to ``worker_deprecations``. Un-retiring a name that is also deprecated
  makes it *deprecated*, never active — each record stands on its own;
- **a deprecated name is refused for a new plan only.** ``create_task``'s plan is
  built through ``stages.plan_from_intent``, which reads the state through
  ``stages.refused_names``; a Task already released still runs to its end;
- **the surface shows the proposal's scope and Stage types**, and the name's
  deprecation and retirement history with each row's reason and actor. The
  route's own answer says whether the state allows a control at all, and the view
  renders exactly that one — absent, never disabled;
- **a refusal is named on the surface**: a bundle whose name shadows a built-in,
  or whose prompt is credential-shaped, is refused by name in the function's own
  words, on the read and again on approval;
- **an approved version is immutable.** A decided bundle is never silently
  overwritten: approving it again is a 409 and changes no byte of its row. A
  change to a Worker position is a new proposal, whose approval writes its own
  profile bytes and its own recorded prompt sha256 (the registry record) —
  this schema has no "version number", so the hash is the version identity the
  tree has, and the test says so rather than pretending to a column.

The route cases dispatch through the panel's own router with ``deps.db()``
pointed at the throwaway database, as ``tests/test_profile_editor.py`` does. No
test here writes a file under the repository's own ``profiles/`` or ``prompts/``;
the approval cases write a throwaway tree rooted through the profile editor's own
module attribute.
"""

from __future__ import annotations

import hashlib
import json
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import board_mcp, db, profiles, stages, worker_registry  # noqa: E402
from agentctl import worker_proposals  # noqa: E402
from planner_panel import app as panel_app  # noqa: E402
from planner_panel import routes  # noqa: E402
from planner_panel.routes import profiles as profile_routes  # noqa: E402

#: The repository's own profiles tree. Read only: a deprecation writes a row and
#: nothing under this directory.
PROFILES = ROOT / "profiles"

#: A built-in profile — the one a plan's test Stage names by default — so the
#: plan-time cases exercise the real tree the retirement cases use.
NAME = "testwriter"

DEPREASON = "being replaced by the specialist for this project"
UNDEPREASON = "the replacement was withdrawn"
RETIRE_REASON = "withdrawn for good"

ACCEPTANCE = "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests/test_thing.py"

PANEL_ROLE = "tomsquad_panel"
BUILDER_ROLE = "tomsquad_builder"
PLANNER_ROLE = "tomsquad_planner"

SLUG = "acme"
SCOPE = f"project:{SLUG}"

#: The review surface's own page.
PAGE = "/api/worker-proposals"


# --- the row shape, and the marker pattern the suite uses ------------------------
#
# The suite's fresh database is session-scoped and xdist runs one per worker, so
# a whole-table count asserts something about that worker's history rather than
# about this test. Every count below starts from the highest id the table holds
# now, and only rows above it are this test's.


def newest_id(conn) -> int:
    found = conn.execute(
        "SELECT COALESCE(max(id), 0) FROM worker_deprecations").fetchone()[0]
    conn.commit()
    return found


def rows_after(conn, marker: int) -> list[dict]:
    found = conn.execute(
        "SELECT id, profile, deprecated, reason, actor FROM worker_deprecations"
        " WHERE id > %s ORDER BY id", (marker,)).fetchall()
    conn.commit()
    return [{"id": row[0], "profile": row[1], "deprecated": row[2],
             "reason": row[3], "actor": row[4]} for row in found]


def newest_retirement_id(conn) -> int:
    found = conn.execute(
        "SELECT COALESCE(max(id), 0) FROM worker_retirements").fetchone()[0]
    conn.commit()
    return found


def retirement_rows_after(conn, marker: int) -> list[dict]:
    found = conn.execute(
        "SELECT id, profile, retired, reason, actor FROM worker_retirements"
        " WHERE id > %s ORDER BY id", (marker,)).fetchall()
    conn.commit()
    return [{"id": row[0], "profile": row[1], "retired": row[2],
             "reason": row[3], "actor": row[4]} for row in found]


def newest_task_id(conn) -> int:
    found = conn.execute("SELECT COALESCE(max(id), 0) FROM tasks").fetchone()[0]
    conn.commit()
    return found


# --- calling the human functions -------------------------------------------------


def _as(conn, role: str) -> None:
    conn.rollback()
    conn.execute(f"SET ROLE {role}")
    conn.commit()


def _owner(conn) -> None:
    conn.rollback()
    conn.execute("RESET ROLE")
    conn.commit()


def deprecate(conn, profile: str = NAME, reason: str = DEPREASON,
              actor: str = "panel") -> int:
    """Deprecate through the panel's own function, as the panel's role."""
    _as(conn, PANEL_ROLE)
    try:
        found = conn.execute("SELECT tomsquad_deprecate_worker(%s, %s, %s)",
                             (profile, reason, actor)).fetchone()[0]
        conn.commit()
        return found
    finally:
        _owner(conn)


def undeprecate(conn, profile: str = NAME, reason: str = UNDEPREASON,
                actor: str = "panel") -> int:
    """Un-deprecate through the panel's own function, as the panel's role."""
    _as(conn, PANEL_ROLE)
    try:
        found = conn.execute("SELECT tomsquad_undeprecate_worker(%s, %s, %s)",
                             (profile, reason, actor)).fetchone()[0]
        conn.commit()
        return found
    finally:
        _owner(conn)


def retire(conn, profile: str = NAME, reason: str = RETIRE_REASON) -> int:
    """Retire through the retirement function, which must still work."""
    _as(conn, PANEL_ROLE)
    try:
        found = conn.execute("SELECT tomsquad_retire_worker(%s, %s, 'panel')",
                             (profile, reason)).fetchone()[0]
        conn.commit()
        return found
    finally:
        _owner(conn)


def make_project(conn, slug: str = "deprecate-project") -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]
    conn.commit()
    return project_id


def planner_factory(conn):
    """A connection factory that re-applies the Planner's role per call.

    ``SET ROLE`` is transactional, so a rollback a tool performs reverts it;
    re-installing it before every call keeps each call exercising the Planner's
    role rather than the owner's — which is the role whose grant this file has to
    prove, because a silent ``refused_names`` failure would let the create
    through.
    """
    def factory():
        conn.rollback()
        conn.execute(f"SET ROLE {PLANNER_ROLE}")
        conn.commit()
        return conn

    return factory


def call_tool(factory, tool: str, **args) -> dict:
    """One ``tools/call`` through MCP's door, returning the JSON-RPC result."""
    response = board_mcp.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": tool, "arguments": args}},
        factory,
    )
    return response["result"]


# --- the review surface, through the panel's own router --------------------------


@pytest.fixture()
def tree(tmp_path, monkeypatch):
    """A throwaway ``profiles/`` and ``prompts/`` tree with two profiles."""
    (tmp_path / "profiles").mkdir()
    (tmp_path / "prompts").mkdir()
    for name, stage, scope in (("steady-worker", "implementation",
                                "scope: project:acme\n"),
                               ("quick-tester", "test",
                                "scope: project:acme\n")):
        (tmp_path / "prompts" / f"{name}.md").write_text(
            "You do the work.\n", encoding="utf-8")
        (tmp_path / "profiles" / f"{name}.yaml").write_text(
            f"name: {name}\n"
            f"stage: {stage}\n"
            f"{scope}"
            f"system_prompt: prompts/{name}.md\n"
            "allowed_tools: [read_file, write_file, run]\n"
            "max_turns: 40\n"
            "timeout: 900\n",
            encoding="utf-8")
    monkeypatch.setattr(profile_routes, "ROOT", str(tmp_path))
    return tmp_path


@contextmanager
def _db(connection):
    """``deps.db()`` around the test's own connection, as the panel's is."""
    yield connection


def call(connection, method, path, *, body=None, session="test-session",
         csrf=True):
    """One request through the panel's own router."""
    headers = {"x-requested-with": "tomsquad"} if csrf else {}
    router = panel_app.Router()
    routes.register_all(router, routes.Deps(db=lambda: _db(connection)))
    if body is None:
        request = panel_app.Request(method=method, path=path, headers=headers,
                                    session=session)
    else:
        request = panel_app.Request(method=method, path=path, headers=headers,
                                    session=session,
                                    body=json.dumps(body).encode("utf-8"))
    return router.dispatch(request)


def payload(response) -> dict:
    return json.loads(response.body)


# --- seeding a bundle, and approving it through the route ------------------------


def plain_bundle(name: str = "cautious-builder",
                 prompt_text: str = "Do the smallest change that satisfies the test.\n") -> dict:
    return {
        "name": name,
        "scope": SCOPE,
        "stage": "implementation",
        "stages": ["implementation", "report"],
        "prompt_text": prompt_text,
        "allowed_tools": ["read_file", "write_file", "run"],
        "max_turns": 40,
        "timeout": 900,
        "skills": [],
        "endpoint_preference": "deepseek",
    }


def file_bundle(conn, bundle: dict | None = None, *, state: str = "pending") -> int:
    """The row the Planner is imagined to have filed, written as the owner.

    A fixture wears the filing; the decision it stands for is never taken here.
    """
    bundle = dict(bundle or plain_bundle())
    validated = worker_proposals.validate(bundle, existing_names=set())
    row = conn.execute(
        "INSERT INTO worker_proposals (name, scope, stage, stages, prompt_text,"
        " allowed_tools, max_turns, timeout, skills, state, created_by)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'planner')"
        " RETURNING id",
        (validated["name"], validated["scope"], validated["stage"],
         validated["stages"], validated["prompt_text"],
         validated["allowed_tools"], validated["max_turns"],
         validated["timeout"], json.dumps(validated["skills"]), state)
    ).fetchone()[0]
    conn.commit()
    return row


def seed_raw(conn, *, name: str, prompt_text: str, state: str = "pending") -> int:
    """A row written straight as the owner, past the filing door.

    The surface must survive a row the filing door would have refused — the
    Planner's door is not the only way a row can exist in a database that has
    been through a migration, and a surface that only handles well-filed rows is
    the one that has to trust them.
    """
    row = conn.execute(
        "INSERT INTO worker_proposals (name, scope, stage, stages, prompt_text,"
        " allowed_tools, max_turns, timeout, skills, state, created_by)"
        " VALUES (%s, %s, 'implementation', ARRAY['implementation', 'report'],"
        " %s, ARRAY['read_file', 'write_file', 'run'], 40, 900, '[]'::jsonb,"
        " %s, 'planner') RETURNING id",
        (name, SCOPE, prompt_text, state)).fetchone()[0]
    conn.commit()
    return row


def approve(conn, bundle_id: int) -> dict:
    """Approve through the surface, so both files and the row are real."""
    response = call(conn, "POST", f"{PAGE}/{bundle_id}/approve", body={})
    assert response.status == 200, payload(response)
    return payload(response)


def bundle_row(conn, bundle_id: int):
    return conn.execute(
        "SELECT state, reason, decided_by, decided_at, approval, prompt_text"
        " FROM worker_proposals WHERE id = %s", (bundle_id,)).fetchone()


def detail(conn, bundle_id: int) -> dict:
    response = call(conn, "GET", f"{PAGE}/{bundle_id}")
    assert response.status == 200, payload(response)
    return payload(response)


# --- 1. the act: one row, with its reason and its actor -------------------------


def test_deprecating_writes_one_row_and_leaves_the_profile_and_prompt_readable(
        conn):
    """One row with its reason and the actor; the two files are untouched."""
    marker = newest_id(conn)
    file_before = (PROFILES / f"{NAME}.yaml").read_bytes()
    profile = profiles.load_profile(PROFILES / f"{NAME}.yaml")
    prompt = ROOT / profile["system_prompt"]

    written = deprecate(conn)

    rows = rows_after(conn, marker)
    assert len(rows) == 1, rows
    assert rows[0]["id"] == written
    assert rows[0]["profile"] == NAME
    assert rows[0]["deprecated"] is True
    assert rows[0]["reason"] == DEPREASON
    assert rows[0]["actor"] == "panel"

    # Nothing is deleted and nothing is rewritten: deprecation keeps the plans
    # that exist, and it keeps the files those plans run.
    assert (PROFILES / f"{NAME}.yaml").read_bytes() == file_before
    assert prompt.is_file(), prompt
    assert profiles.load_profile(PROFILES / f"{NAME}.yaml")["name"] == NAME


@pytest.mark.parametrize("reason", [None, "", "   "])
def test_the_database_refuses_a_deprecation_without_a_reason(conn, reason):
    marker = newest_id(conn)
    _as(conn, PANEL_ROLE)
    try:
        with pytest.raises(psycopg.Error) as caught:
            conn.execute("SELECT tomsquad_deprecate_worker(%s, %s, 'panel')",
                         (NAME, reason))
        conn.rollback()
    finally:
        _owner(conn)
    assert "a deprecation needs a reason" in str(caught.value)
    assert rows_after(conn, marker) == []


@pytest.mark.parametrize("reason", [None, "", "   "])
def test_the_database_refuses_an_un_deprecation_without_a_reason(conn, reason):
    deprecate(conn)
    marker = newest_id(conn)
    _as(conn, PANEL_ROLE)
    try:
        with pytest.raises(psycopg.Error) as caught:
            conn.execute("SELECT tomsquad_undeprecate_worker(%s, %s, 'panel')",
                         (NAME, reason))
        conn.rollback()
    finally:
        _owner(conn)
    assert "an un-deprecation needs a reason" in str(caught.value)
    assert rows_after(conn, marker) == []


def test_only_the_panels_role_may_execute_the_deprecation(conn):
    """Prove the may-not by connecting as the role that may not."""
    marker = newest_id(conn)
    for role in (BUILDER_ROLE, PLANNER_ROLE):
        for function in ("tomsquad_deprecate_worker",
                         "tomsquad_undeprecate_worker"):
            _as(conn, role)
            try:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(f"SELECT {function}(%s, %s, 'panel')",
                                 (NAME, DEPREASON))
            finally:
                _owner(conn)
    assert rows_after(conn, marker) == []


def test_no_role_writes_the_rows_except_through_the_functions(conn):
    """The absence is the proof: no role may INSERT, UPDATE or DELETE the rows."""
    for role in (PANEL_ROLE, PLANNER_ROLE, BUILDER_ROLE):
        for privilege in ("INSERT", "UPDATE", "DELETE"):
            allowed = conn.execute(
                "SELECT has_table_privilege(%s, 'worker_deprecations', %s)",
                (role, privilege)).fetchone()[0]
            conn.commit()
            assert allowed is False, (role, privilege)
    # And the roles that must read the seam may read it, and no one else.
    for role, expected in ((PANEL_ROLE, True), (PLANNER_ROLE, True),
                           (BUILDER_ROLE, False)):
        allowed = conn.execute(
            "SELECT has_table_privilege(%s, 'worker_deprecations', 'SELECT')",
            (role,)).fetchone()[0]
        conn.commit()
        assert allowed is expected, (role, expected)


# --- 2. reversible: its own row, and nothing is updated -------------------------


def test_un_deprecating_writes_its_own_row_and_the_history_keeps_both(conn):
    marker = newest_id(conn)
    deprecate(conn)
    first = rows_after(conn, marker)[0]
    assert first["deprecated"] is True

    undeprecate(conn)
    both = rows_after(conn, marker)
    assert len(both) == 2, both
    assert both[0] == first, "the deprecation row was rewritten"
    assert both[1]["profile"] == NAME
    assert both[1]["deprecated"] is False
    assert both[1]["reason"] == UNDEPREASON
    assert both[1]["actor"] == "panel"
    assert both[1]["id"] > first["id"]

    # The name is nameable again, and the seam says so.
    assert worker_registry.deprecated_names(conn) == {}
    assert NAME not in (stages.refused_names(conn) or {})
    names = stages.profile_names(str(PROFILES), conn=conn)
    assert NAME in names["test"], names


def test_deprecating_twice_and_un_deprecating_nothing_are_refused_in_the_functions_words(
        conn):
    deprecate(conn)
    marker = newest_id(conn)
    _as(conn, PANEL_ROLE)
    try:
        with pytest.raises(psycopg.Error) as caught:
            conn.execute("SELECT tomsquad_deprecate_worker(%s, %s, 'panel')",
                         (NAME, "again"))
        conn.rollback()
    finally:
        _owner(conn)
    assert "is already deprecated" in str(caught.value)
    assert rows_after(conn, marker) == []

    undeprecate(conn)
    _as(conn, PANEL_ROLE)
    try:
        with pytest.raises(psycopg.Error) as caught:
            conn.execute("SELECT tomsquad_undeprecate_worker(%s, %s, 'panel')",
                         (NAME, "again"))
        conn.rollback()
    finally:
        _owner(conn)
    assert "is not deprecated" in str(caught.value)


# --- 3. distinct from retirement: two acts, two tables, two rows ----------------


def test_deprecation_and_retirement_are_two_acts_and_neither_writes_the_other(
        conn):
    """Each has its own function and its own row; the records never merge."""
    deprecations = newest_id(conn)
    retirements = newest_retirement_id(conn)

    deprecate(conn)
    assert len(rows_after(conn, deprecations)) == 1
    assert retirement_rows_after(conn, retirements) == [], \
        "a deprecation wrote a retirement row"

    retire(conn)
    assert len(rows_after(conn, deprecations)) == 1, \
        "a retirement wrote a deprecation row"
    assert [row["retired"] for row in retirement_rows_after(conn, retirements)] \
        == [True]

    # The seam names the stronger state, and the retirement's reason is the one
    # a refusal carries.
    said = stages.refused_names(conn)[NAME]
    assert said.startswith("retired — "), said
    assert RETIRE_REASON in said

    # Un-retiring cannot clear a deprecation: each row stands on its own, which
    # is what "neither is folded into the other" means.
    _as(conn, PANEL_ROLE)
    try:
        conn.execute("SELECT tomsquad_unretire_worker(%s, %s, 'panel')",
                     (NAME, "brought back to finish its plans"))
        conn.commit()
    finally:
        _owner(conn)
    said = stages.refused_names(conn)[NAME]
    assert said.startswith("deprecated — "), said
    assert DEPREASON in said


def test_a_deprecated_name_is_refused_for_a_new_plan_by_name_with_its_reason(conn):
    """The Planner's own plan refusal names the profile and the human's reason."""
    deprecate(conn)
    intent = {
        "test_paths": ["tests/test_thing.py"],
        "impl_paths": ["src/thing.py"],
        "acceptance": ACCEPTANCE,
        "profiles": {"test": NAME},
    }

    _as(conn, PLANNER_ROLE)
    try:
        with pytest.raises(stages.StagesError) as caught:
            stages.plan_from_intent(intent, profiles_dir=str(PROFILES),
                                    conn=conn)
    finally:
        _owner(conn)

    said = str(caught.value)
    assert NAME in said, said
    assert DEPREASON in said, said
    assert "deprecated" in said, said


def test_create_task_refuses_a_deprecated_profile_and_creates_nothing(conn):
    """The board's own door runs as the Planner's role; the grant is the proof."""
    make_project(conn, "deprecate-prop")
    before = newest_task_id(conn)
    deprecate(conn)

    result = call_tool(
        planner_factory(conn), "create_task", project="deprecate-prop",
        title="a thing", goal="do a thing", acceptance_criteria=["it works"],
        test_paths=["tests/test_thing.py"], impl_paths=["src/thing.py"],
        acceptance=ACCEPTANCE, profiles={"test": NAME})

    assert result["isError"] is True, result
    said = result["content"][0]["text"]
    assert NAME in said, said
    assert DEPREASON in said, said

    _owner(conn)
    created = conn.execute(
        "SELECT id FROM tasks WHERE id > %s", (before,)).fetchall()
    conn.commit()
    assert created == []


def test_a_released_task_naming_a_deprecated_profile_runs_to_its_end(conn):
    """Deprecation changes what may be planned, not what may finish."""
    project_id = make_project(conn, "deprecate-running")
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, body, acceptance, created_by,"
        " state) VALUES (%s, 'a running task', 'body', %s, 'planner',"
        " 'queued') RETURNING id",
        (project_id, ACCEPTANCE)).fetchone()[0]
    stage_id = conn.execute(
        "INSERT INTO task_stages (task_id, ordinal, type)"
        " VALUES (%s, 1, 'test') RETURNING id", (task_id,)).fetchone()[0]
    conn.execute(
        "INSERT INTO task_workers (stage_id, ordinal, profile) VALUES (%s, 1, %s)",
        (stage_id, NAME))
    conn.commit()
    assert conn.execute("SELECT state FROM tasks WHERE id = %s",
                        (task_id,)).fetchone()[0] == "queued"

    deprecate(conn)

    conn.execute("UPDATE tasks SET state = 'claimed', claimed_by = 'builder-1',"
                 " claim_epoch = 1 WHERE id = %s", (task_id,))
    for state in ("building", "reviewing", "done"):
        conn.execute("UPDATE tasks SET state = %s WHERE id = %s",
                     (state, task_id))
    conn.commit()

    assert conn.execute("SELECT state FROM tasks WHERE id = %s",
                        (task_id,)).fetchone()[0] == "done"
    assert conn.execute(
        "SELECT w.profile FROM task_workers w JOIN task_stages s"
        " ON s.id = w.stage_id WHERE s.task_id = %s",
        (task_id,)).fetchone()[0] == NAME


# --- 4. rejected rows too --------------------------------------------------------


def test_a_rejected_proposal_is_a_refused_name_with_its_reason(conn):
    """The third state: a rejected name is refused, with the reason it kept."""
    rejection = conn.execute(
        "SELECT tomsquad_reject_worker(%s, %s, 'panel')",
        (file_bundle(conn, plain_bundle(name="refused-one")),
         "not the specialist I wanted")).fetchone()[0]
    conn.commit()
    assert rejection is True

    refused = stages.refused_names(conn)
    assert refused["refused-one"] == "rejected — not the specialist I wanted"


# --- 5. the surface: scope, Stage types, history and the one control ------------


def test_the_reads_carry_the_scope_and_the_stage_types(tree, conn):
    """A person deciding on a bundle reads what it is scoped to and what it serves."""
    bundle = file_bundle(conn)
    response = call(conn, "GET", PAGE)
    assert response.status == 200, payload(response)
    row = next(item for item in payload(response)["bundles"]
               if item["id"] == bundle)
    assert row["scope"] == SCOPE
    assert row["stage"] == "implementation"
    assert row["stages"] == ["implementation", "report"]

    answer = detail(conn, bundle)
    assert answer["bundle"]["scope"] == SCOPE
    assert answer["bundle"]["stage"] == "implementation"
    assert answer["bundle"]["stages"] == ["implementation", "report"]
    fields = next(part for part in answer["parts"]
                  if part["part"] == "profile")["fields"]
    assert fields["scope"] == SCOPE
    assert fields["stages"] == ["implementation", "report"]


def test_the_route_deprecates_and_un_deprecates_and_the_history_reads_both(
        tree, conn):
    """Two recorded acts, each with its reason and actor, and the row untouched."""
    bundle = file_bundle(conn)
    written = approve(conn, bundle)
    name = written["profile"].rsplit("/", 1)[-1].removesuffix(".yaml")

    before = bundle_row(conn, bundle)
    answer = detail(conn, bundle)
    assert answer["history"]["deprecated"] is False
    assert answer["history"]["deprecations"] == []
    assert answer["history"]["retirements"] == []
    assert answer["history"]["control"] == "deprecate"

    response = call(conn, "POST", f"{PAGE}/{bundle}/deprecate",
                    body={"reason": DEPREASON})
    assert response.status == 200, payload(response)
    answered = payload(response)
    assert answered["ok"] is True
    assert answered["profile"] == name
    assert answered["deprecated"] is True
    assert answered["reason"] == DEPREASON

    answer = detail(conn, bundle)
    history = answer["history"]
    assert history["deprecated"] is True
    assert history["control"] == "undeprecate"
    assert len(history["deprecations"]) == 1, history
    assert history["deprecations"][0]["reason"] == DEPREASON
    assert history["deprecations"][0]["actor"] == "panel"
    assert isinstance(history["deprecations"][0]["at"], str)
    datetime.fromisoformat(history["deprecations"][0]["at"])

    # The decided bundle's own row is not touched by the softer act.
    assert bundle_row(conn, bundle) == before

    response = call(conn, "POST", f"{PAGE}/{bundle}/undeprecate",
                    body={"reason": UNDEPREASON})
    assert response.status == 200, payload(response)
    assert payload(response)["deprecated"] is False

    history = detail(conn, bundle)["history"]
    assert history["deprecated"] is False
    assert history["control"] == "deprecate"
    assert [row["deprecated"] for row in history["deprecations"]] == [True, False]
    assert [row["reason"] for row in history["deprecations"]] == [
        DEPREASON, UNDEPREASON]
    assert bundle_row(conn, bundle) == before


def test_the_detail_reports_a_retirement_beside_the_deprecation_history(tree, conn):
    """A retirement is on this surface too, with its reason and actor."""
    bundle = file_bundle(conn)
    written = approve(conn, bundle)
    name = written["profile"].rsplit("/", 1)[-1].removesuffix(".yaml")
    retire(conn, name)

    history = detail(conn, bundle)["history"]
    assert history["retired"] is True
    assert history["control"] is None, "a retired name offers no deprecate control"
    assert len(history["retirements"]) == 1, history
    assert history["retirements"][0]["reason"] == RETIRE_REASON
    assert history["retirements"][0]["actor"] == "panel"

    for path, reason in ((f"{PAGE}/{bundle}/deprecate", DEPREASON),
                         (f"{PAGE}/{bundle}/undeprecate", UNDEPREASON)):
        response = call(conn, "POST", path, body={"reason": reason})
        assert response.status == 409, (path, payload(response))
        said = payload(response)["error"]
        assert name in said and "retired" in said, said
        assert "two acts" in said, said


def test_a_pending_bundle_offers_no_deprecation_control_and_the_route_refuses(
        tree, conn):
    """The state allows no control, so there is none — absent, not disabled."""
    bundle = file_bundle(conn)
    marker = newest_id(conn)

    assert detail(conn, bundle)["history"]["control"] is None

    for path, reason in ((f"{PAGE}/{bundle}/deprecate", DEPREASON),
                         (f"{PAGE}/{bundle}/undeprecate", UNDEPREASON)):
        response = call(conn, "POST", path, body={"reason": reason})
        assert response.status == 409, (path, payload(response))
        assert "not approved" in payload(response)["error"]
    assert rows_after(conn, marker) == []


@pytest.mark.parametrize("body", [{}, {"reason": ""}, {"reason": "   "}])
def test_the_route_refuses_a_missing_or_blank_reason(tree, conn, body):
    bundle = file_bundle(conn)
    approve(conn, bundle)
    marker = newest_id(conn)
    for path in (f"{PAGE}/{bundle}/deprecate", f"{PAGE}/{bundle}/undeprecate"):
        response = call(conn, "POST", path, body=body)
        assert response.status == 400, (path, payload(response))
        answered = payload(response)
        assert answered["ok"] is False
        assert "reason" in answered["error"]
    assert rows_after(conn, marker) == []


def test_the_route_refuses_an_unknown_bundle(tree, conn):
    marker = newest_id(conn)
    response = call(conn, "POST", f"{PAGE}/999999/deprecate",
                    body={"reason": DEPREASON})
    assert response.status == 404, payload(response)
    assert "999999" in payload(response)["error"]
    assert rows_after(conn, marker) == []


def test_a_function_refusal_is_a_409_in_its_own_words(tree, conn):
    bundle = file_bundle(conn)
    approve(conn, bundle)
    assert call(conn, "POST", f"{PAGE}/{bundle}/deprecate",
                body={"reason": DEPREASON}).status == 200

    response = call(conn, "POST", f"{PAGE}/{bundle}/deprecate",
                    body={"reason": "again"})
    assert response.status == 409, payload(response)
    assert "is already deprecated" in payload(response)["error"]

    assert call(conn, "POST", f"{PAGE}/{bundle}/undeprecate",
                body={"reason": UNDEPREASON}).status == 200
    response = call(conn, "POST", f"{PAGE}/{bundle}/undeprecate",
                    body={"reason": "again"})
    assert response.status == 409, payload(response)
    assert "is not deprecated" in payload(response)["error"]


def test_the_route_needs_the_session_and_the_custom_header(tree, conn):
    bundle = file_bundle(conn)
    approve(conn, bundle)
    marker = newest_id(conn)
    for session, csrf, expected in ((None, True, 401), ("test-session", False,
                                                        403)):
        response = call(conn, "POST", f"{PAGE}/{bundle}/deprecate",
                        body={"reason": DEPREASON}, session=session, csrf=csrf)
        assert response.status == expected, payload(response)
    assert rows_after(conn, marker) == []


# --- 6. a refusal is named on the surface ---------------------------------------


def test_a_shadowing_name_is_refused_by_name_on_the_surface(tree, conn):
    """A bundle naming a built-in is refused in the function's own words."""
    bundle = seed_raw(conn, name="testwriter",
                      prompt_text="Do the smallest change.\n")

    answer = detail(conn, bundle)
    refusals = answer["refusals"]
    assert any("is built-in" in said for said in refusals), refusals
    assert any("may not take a" in said and "built-in's name" in said
               for said in refusals), refusals

    response = call(conn, "POST", f"{PAGE}/{bundle}/approve", body={})
    assert response.status == 409, payload(response)
    said = payload(response)["error"]
    assert "is built-in" in said, said
    assert "built-in's name" in said, said
    assert not (tree / "profiles" / "testwriter.yaml").exists()


def test_a_credential_shaped_prompt_is_refused_by_name_on_the_surface(tree, conn):
    """A prompt carrying credential-shaped text is refused where it is read."""
    bundle = seed_raw(
        conn, name="leaky-worker",
        prompt_text="Run the gate before you push.\ntoken: abc123\n")

    answer = detail(conn, bundle)
    refusals = answer["refusals"]
    assert any("prompt" in said and "credential-shaped" in said
               for said in refusals), refusals

    response = call(conn, "POST", f"{PAGE}/{bundle}/approve", body={})
    assert response.status == 409, payload(response)
    said = payload(response)["error"]
    assert "credential-shaped" in said, said
    assert not (tree / "profiles" / "leaky-worker.yaml").exists()
    assert not (tree / "prompts" / "leaky-worker.md").exists()


# --- 7. an approved version is immutable ----------------------------------------


def test_a_decided_bundle_is_never_overwritten_and_a_change_is_a_new_version(
        tree, conn):
    """A decided version is a 409, not an edit; a change is a new proposal.

    The schema records one approved bundle per name and no version number, so the
    immutable version is the profile the approval wrote, whose bytes the
    registry reports by sha256. A change to a Worker position is therefore a new
    proposal with its own profile and its own hash — never an overwrite of the
    decided row, which no role may UPDATE.
    """
    first = file_bundle(conn, plain_bundle(
        name="cautious-builder",
        prompt_text="Do the smallest change that satisfies the test.\n"))
    approve(conn, first)
    decided = bundle_row(conn, first)

    response = call(conn, "POST", f"{PAGE}/{first}/approve", body={})
    assert response.status == 409, payload(response)
    assert "not pending" in payload(response)["error"] or \
        "already" in payload(response)["error"]
    assert bundle_row(conn, first) == decided

    # No role may rewrite the decided row either.
    _as(conn, PANEL_ROLE)
    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE worker_proposals SET prompt_text = 'changed'"
                         " WHERE id = %s", (first,))
    finally:
        _owner(conn)

    records = {record["name"]: record
               for record in worker_registry.registry(tree, conn=conn)}
    original = records["cautious-builder"]
    expected = hashlib.sha256(
        (tree / "prompts" / "cautious-builder.md").read_bytes()).hexdigest()
    assert original["prompt_sha256"] == expected

    # A change is a new proposal: its own profile, its own prompt, its own hash.
    second = file_bundle(conn, plain_bundle(
        name="cautious-builder-two",
        prompt_text="Read the test first, then make the smallest change.\n"))
    approve(conn, second)
    records = {record["name"]: record
               for record in worker_registry.registry(tree, conn=conn)}
    changed = records["cautious-builder-two"]
    assert changed["prompt_sha256"] != original["prompt_sha256"]
    assert changed["prompt_sha256"] == hashlib.sha256(
        (tree / "prompts" / "cautious-builder-two.md").read_bytes()).hexdigest()
    assert bundle_row(conn, first) == decided, \
        "the first decision changed when the second was made"


# --- 8. absence, not a greyed control -------------------------------------------
#
# The route answers which one control the state allows, and the view draws exactly
# that. The gate has no browser, so the assertion the browser pass would make is
# made here at the two places a bug could sit: the route's `control` answer (a
# behaviour, above) and the view's own rendering (its source, below).


VIEW = ROOT / "planner_panel" / "public" / "view-workers.js"
API = ROOT / "planner_panel" / "public" / "api.js"


def test_the_view_draws_the_one_control_the_route_allows_and_never_a_disabled_one():
    """The view renders `history.control`, and disables nothing."""
    text = VIEW.read_text(encoding="utf-8")

    assert "history.control" in text, \
        "the view computes the state the route already decided"
    for greyed in ("disabled:", ".disabled", "aria-disabled"):
        assert greyed not in text, \
            "a control the state does not allow is absent, not disabled"
    # The two acts are named for the person, and the reasons are asked for.
    assert "Deprecate" in text and "Un-deprecate" in text
    assert "deprecateWorker" in text and "undeprecateWorker" in text


def test_the_frontend_names_both_routes_and_the_census_card_is_this_one():
    """The frontend calls both routes and its route table lists them."""
    text = API.read_text(encoding="utf-8")
    assert "/deprecate" in text and "/undeprecate" in text
    assert "/^\\/api\\/worker-proposals\\/\\d+\\/(deprecate|undeprecate)$/," in text


# --- 9. the schema the migration raises ------------------------------------------


def test_the_deprecation_migration_is_this_cards_and_the_constant_matches_it(conn):
    names = [path.name for path in db.migration_files()]
    assert "0046_worker_deprecation.sql" in names, names[-3:]
    assert db.EXPECTED_SCHEMA_VERSION == 52
    assert db.schema_version(conn) == 52
    columns = [row[0] for row in conn.execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_name = 'worker_deprecations'").fetchall()]
    for column in ("id", "profile", "deprecated", "reason", "actor", "at"):
        assert column in columns, columns