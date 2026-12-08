"""tests/test_worker_panel.py — the review surface for worker bundles.

A worker bundle is a multi-part decision, and a person must read it as one thing:
the profile it would write, the prompt, the
skills it wants, the endpoint it prefers, and — the part that makes approval
fast — how it differs from the nearest profile that already exists.

This file is the route half of that surface, and it follows the shapes the
*Panel views* contract pins:

- ``GET /api/worker-proposals`` lists the pending bundles first and the decided
  ones after, each with its own provenance — who filed it, in which Planner
  session and when — and carries no bundle body: a list is a list of decisions,
  not of prompts;
- ``GET /api/worker-proposals/<id>`` answers the bundle, **every part with its
  outcome** — ``writes now`` for the profile and the prompt, ``waits for your
  approval`` for each skill, ``shown only`` for the endpoint preference — and a
  unified diff against the nearest existing profile of the same Stage type;
- ``POST …/approve`` is ``worker_proposals.approve`` and answers what it
  wrote and what it filed; its optional ``prompt_text`` is the human's own edit,
  the same reading the Skills tab's "edit, then approve" has. A bundle that no
  longer validates — a name that appeared since filing — is refused with the
  function's own sentence and a 409;
- ``POST …/reject {"reason"}`` is ``tomsquad_reject_worker``, which
  refuses a blank reason in the database's own words; the route answers its own
  400 first, and a rejected row's reason survives a re-read.

**The panel writes no file itself**. ``approve`` is the
one writer, and the last case asserts the boundary where it now belongs: the
*route module's own code* opens nothing, imports no write primitive and names no
path under ``profiles/`` or ``prompts/``. It may — and does — call ``approve``.

The panel runs in a thread over a fresh, migrated throwaway database
(``fresh_db``), with ``deps.db()`` pointed at it, as test_skills_panel.py's does;
the tree the approval writes is a throwaway copy, rooted through the profile
editor's own module attribute so the Profiles tab and this route write one tree.
"""

from __future__ import annotations

import ast
import http.client
import json
import sys
from datetime import datetime
from pathlib import Path

import psycopg
import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import config, db, worker_proposals  # noqa: E402
from planner_panel import server  # noqa: E402
from planner_panel.routes import profiles as profile_routes  # noqa: E402
from _support import _port, start_server  # noqa: E402

PASSWORD = "panel-pass-123"
PAGE = "/api/worker-proposals"

SLUG = "acme"
SCOPE = f"project:{SLUG}"
NAME = "cautious-builder"
SESSION_TITLE = "the cautious builder session"

#: The four words a part's outcome is, exactly as the view states them.
WRITES_NOW = "writes now"
WAITS = "waits for your approval"
SHOWN_ONLY = "shown only"


def skill_document(name: str, *stages: str, body: str = "Be careful.\n") -> str:
    """One worker skill document, as the skill validator reads it."""
    listed = ", ".join(stages)
    return (f"---\nname: {name}\ndescription: a skill\nstages: [{listed}]\n"
            f"---\n\n{body}")


#: One bundle that passes every rule, carrying one skill and a preference.
BUNDLE = {
    "name": NAME,
    "scope": SCOPE,
    "stage": "implementation",
    "stages": ["implementation", "report"],
    "prompt_text": "Do the smallest change that satisfies the test.\n",
    "allowed_tools": ["read_file", "write_file", "run"],
    "max_turns": 40,
    "timeout": 900,
    "skills": [
        {"name": "careful-handling",
         "text": skill_document("careful-handling", "implementation")},
    ],
    "endpoint_preference": "deepseek",
}


# --- the panel on an ephemeral port ---------------------------------------------


@pytest.fixture()
def tree(tmp_path, monkeypatch):
    """A throwaway ``profiles/`` and ``prompts/`` tree, with a profile in each.

    The bundle's Stage type is ``implementation``, so the tree holds one profile
    of that Stage — the *nearest* profile the detail's diff is computed against.
    The route reads the editor's own root, so the Profiles tab and this route
    write one tree (the editor's module attribute).
    """
    (tmp_path / "profiles").mkdir()
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "steady-worker.md").write_text(
        "Stay steady.\n", encoding="utf-8")
    (tmp_path / "prompts" / "quick-tester.md").write_text(
        "Test quickly.\n", encoding="utf-8")
    (tmp_path / "profiles" / "steady-worker.yaml").write_text(
        "name: steady-worker\n"
        "scope: project:acme\n"
        "stage: implementation\n"
        "stages: [implementation]\n"
        "system_prompt: prompts/steady-worker.md\n"
        "allowed_tools: [read_file]\n"
        "max_turns: 20\n"
        "timeout: 600\n",
        encoding="utf-8")
    (tmp_path / "profiles" / "quick-tester.yaml").write_text(
        "name: quick-tester\n"
        "scope: project:acme\n"
        "stage: test\n"
        "stages: [test]\n"
        "system_prompt: prompts/quick-tester.md\n"
        "allowed_tools: [read_file, run]\n"
        "max_turns: 30\n"
        "timeout: 900\n",
        encoding="utf-8")
    monkeypatch.setattr(profile_routes, "ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture()
def panel(fresh_db, tree, monkeypatch):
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


def _request(port, method, path, *, cookie=None, payload=None, csrf=True):
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {}
    if cookie:
        headers["Cookie"] = cookie
    if body is not None:
        headers["Content-Type"] = "application/json"
    if method != "GET" and csrf:
        headers["X-Requested-With"] = "tomsquad"
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        raw = response.read()
        return response.status, (json.loads(raw) if raw else None)
    finally:
        connection.close()


def _login(port) -> str:
    """The session cookie, obtained the way the frontend obtains it."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("POST", "/api/login",
                           body=json.dumps({"password": PASSWORD}).encode(),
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


def _get(port, path, cookie):
    return _request(port, "GET", path, cookie=cookie)


def _post(port, path, cookie, payload):
    return _request(port, "POST", path, cookie=cookie, payload=payload)


def assert_iso(value) -> None:
    assert isinstance(value, str), f"{value!r} is not an ISO 8601 string"
    datetime.fromisoformat(value)


# --- seeding the queue ----------------------------------------------------------


def make_project(conn, slug=SLUG) -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s)"
        " RETURNING id", (slug, "tommy", f"{slug}-repo")).fetchone()[0]
    conn.commit()
    return project_id


def make_session(conn, project_id, title=SESSION_TITLE) -> str:
    session = conn.execute(
        "INSERT INTO planner_sessions (project_id, title) VALUES (%s, %s)"
        " RETURNING id", (project_id, title)).fetchone()[0]
    conn.commit()
    return str(session)


def record_call(conn, session, arguments: dict, *, seq: int = 1) -> int:
    """The Planner's own ``tool_call`` event, exactly as its loop writes one.

    ``agentctl/tph/loop.py`` appends ``{"id", "name", "arguments"}`` for every
    call it runs, after the tool's own row is committed. It is the only place
    the session a bundle was filed in — and the endpoint preference the bundle
    carried — was ever written, so this is the fixture that puts them there.
    """
    event = conn.execute(
        "INSERT INTO planner_events (session, seq, kind, payload)"
        " VALUES (%s, %s, 'tool_call', %s) RETURNING id",
        (session, seq, json.dumps({"id": f"call_{seq}_0",
                                   "name": "propose_worker",
                                   "arguments": arguments}))).fetchone()[0]
    conn.commit()
    return event


def file_bundle(conn, bundle: dict | None = None, *, state: str = "pending") -> int:
    """The row the Planner filed, written as the owner (a fixture, not the act).

    The skills are stored in the shape ``worker_proposals.validate`` returns, as
    the Planner's own tool stores them — the normalised Stage types included.
    """
    bundle = dict(bundle or BUNDLE)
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


def bundle_row(conn, bundle_id: int):
    return conn.execute(
        "SELECT state, reason, decided_by, decided_at, approval"
        " FROM worker_proposals WHERE id = %s", (bundle_id,)).fetchone()


# --- 1. the list: pending first, provenance, no body -----------------------------


def test_the_list_puts_pending_first_and_carries_provenance_and_no_body(
        panel, conn):
    """Pending first, then decided; each row says who, which session and when.

    The body — the prompt and the skill documents — is not in a list: the view
    asks one bundle's detail before it shows any text a model wrote.
    """
    project_id = make_project(conn)
    session = make_session(conn, project_id)
    pending = file_bundle(conn)
    record_call(conn, session, dict(BUNDLE))
    approved = file_bundle(conn, {**BUNDLE, "name": "approved-one"}, state="approved")
    rejected = file_bundle(conn, {**BUNDLE, "name": "rejected-one"}, state="rejected")
    conn.commit()

    cookie = _login(_port(panel))
    status, answer = _get(_port(panel), PAGE, cookie)

    assert status == 200, answer
    rows = {row["id"]: row for row in answer["bundles"]}
    mine = {pending, approved, rejected}
    assert set(rows) >= mine

    order = [row["id"] for row in answer["bundles"] if row["id"] in mine]
    states = [rows[bundle]["state"] for bundle in order]
    # The pending one comes before every decided one, whatever its id.
    assert states.index("pending") < states.index("approved")
    assert states.index("pending") < states.index("rejected")

    provenance = rows[pending]["provenance"]
    assert provenance["filed_by"] == "planner"
    assert provenance["session"] == session
    assert provenance["session_title"] == SESSION_TITLE
    assert_iso(provenance["filed_at"])

    # No bundle body: a list of decisions carries no prompt and no skill text.
    for row in answer["bundles"]:
        assert "prompt_text" not in row, row
        assert isinstance(row["skills"], int), row
        assert "skill_documents" not in row, row

    # A decided row carries the decision it got, and an undecided one carries none.
    assert rows[pending]["decision"] is None
    assert rows[rejected]["decision"]["state"] == "rejected"


def test_a_bundle_filed_through_the_door_with_no_session_says_so(panel, conn):
    """The MCP door records no session, and the answer says nothing it lacks.

    ``board_mcp`` runs with no session (its ``ToolContext``), so a bundle it
    filed has no ``tool_call`` event to read and answers a null session — the
    view says "through the board's door" rather than inventing one.
    """
    make_project(conn)
    bundle = file_bundle(conn)

    cookie = _login(_port(panel))
    status, answer = _get(_port(panel), PAGE, cookie)

    assert status == 200, answer
    row = next(item for item in answer["bundles"] if item["id"] == bundle)
    assert row["provenance"]["session"] is None
    assert row["provenance"]["session_title"] is None


# --- 2. the detail: every part, its outcome, and the diff -----------------------


def test_one_bundle_names_every_part_with_its_outcome_and_the_diff(panel, conn):
    """Every part is named and its outcome is one of the three there are.

    The profile and the prompt *write now*; each skill *waits for your approval*
    and files as an ordinary pending proposal; the endpoint preference is
    *shown only* and written nowhere. The diff is a unified diff against
    the nearest existing profile of the same Stage type.
    """
    project_id = make_project(conn)
    session = make_session(conn, project_id)
    bundle = file_bundle(conn)
    record_call(conn, session, dict(BUNDLE))

    cookie = _login(_port(panel))
    status, answer = _get(_port(panel), f"{PAGE}/{bundle}", cookie)

    assert status == 200, answer
    # The detail carries the name's history and the one control the state
    # allows — a pending bundle has written no profile yet, so it is absent.
    assert answer["history"]["deprecated"] is False
    assert answer["history"]["retired"] is False
    assert answer["history"]["deprecations"] == []
    assert answer["history"]["retirements"] == []
    assert answer["history"]["control"] is None
    assert answer["refusals"] == []
    outcomes = {part["part"]: part["outcome"] for part in answer["parts"]}
    assert outcomes["profile"] == WRITES_NOW
    assert outcomes["prompt"] == WRITES_NOW
    assert outcomes["skill"] == WAITS
    assert outcomes["endpoint"] == SHOWN_ONLY

    profile_part = next(p for p in answer["parts"] if p["part"] == "profile")
    assert profile_part["fields"]["name"] == NAME
    assert profile_part["fields"]["scope"] == SCOPE
    assert profile_part["fields"]["stages"] == ["implementation", "report"]

    skill_part = next(p for p in answer["parts"] if p["part"] == "skill")
    assert skill_part["name"] == "careful-handling"
    assert skill_part["stages"] == ["implementation"]
    assert "careful-handling" in skill_part["text"]

    endpoint_part = next(p for p in answer["parts"] if p["part"] == "endpoint")
    assert endpoint_part["preference"] == "deepseek"

    # The nearest existing profile is the `implementation` one, not the `test`
    # one beside it, and the diff is the unified diff against it.
    assert answer["nearest"]["name"] == "steady-worker"
    assert answer["nearest"]["stage"] == "implementation"
    assert answer["diff"].startswith("--- steady-worker")
    assert "\n+++ " + NAME in answer["diff"]
    assert "-max_turns: 20" in answer["diff"] or "+max_turns: 40" in answer["diff"]

    # The bundle's own text is here — the one place it is shown.
    assert answer["bundle"]["prompt_text"] == BUNDLE["prompt_text"]
    assert answer["bundle"]["skills"][0]["name"] == "careful-handling"


def test_a_stage_with_no_profile_answers_no_diff_rather_than_an_empty_one(
        panel, conn):
    """A diff needs a profile to differ from; none of that Stage is no diff."""
    make_project(conn)
    bundle = file_bundle(conn, {**BUNDLE, "name": "reporter-proposal",
                                "stage": "report", "stages": ["report"]})

    cookie = _login(_port(panel))
    status, answer = _get(_port(panel), f"{PAGE}/{bundle}", cookie)

    assert status == 200, answer
    assert answer["nearest"] is None
    assert answer["diff"] is None


def test_an_unknown_bundle_is_a_404(panel, conn):
    """A bundle that does not exist is the route's own 404, not a 500."""
    cookie = _login(_port(panel))
    status, answer = _get(_port(panel), f"{PAGE}/999999", cookie)

    assert status == 404, answer
    assert answer["ok"] is False
    assert "999999" in answer["error"]


# --- 3. approve: the one function, and what it wrote and filed -------------------


def test_approve_writes_the_profile_and_prompt_and_files_each_skill(panel, conn,
                                                                    tree):
    """The click is one function: two files, one pending proposal each."""
    project_id = make_project(conn)
    session = make_session(conn, project_id)
    bundle = file_bundle(conn)
    record_call(conn, session, dict(BUNDLE))

    cookie = _login(_port(panel))
    status, answer = _post(_port(panel), f"{PAGE}/{bundle}/approve", cookie, {})

    assert status == 200, answer
    assert answer["ok"] is True
    assert answer["profile"].endswith(f"profiles/{NAME}.yaml")
    assert answer["prompt"].endswith(f"prompts/{NAME}.md")
    # What it filed: one ordinary pending skill proposal, with its Stage types.
    assert [entry["name"] for entry in answer["skills"]] == ["careful-handling"]
    assert answer["skills"][0]["stages"] == ["implementation"]
    # And the endpoint it was shown and did not write.
    assert answer["endpoint"] == "deepseek"

    assert (tree / "profiles" / f"{NAME}.yaml").is_file()
    assert (tree / "prompts" / f"{NAME}.md").read_text(encoding="utf-8") == (
        BUNDLE["prompt_text"])
    written = yaml.safe_load((tree / "profiles" / f"{NAME}.yaml").read_text())
    assert written["scope"] == SCOPE
    assert written["stages"] == ["implementation", "report"]

    state, _reason, decided_by, decided_at, approval = bundle_row(conn, bundle)
    assert state == "approved"
    assert decided_by == "panel"
    assert decided_at is not None
    assert approval["profile"]["outcome"] == "written"
    assert approval["endpoint"]["outcome"] == "shown, not written"

    proposals = conn.execute(
        "SELECT name, state, stages FROM skill_proposals").fetchall()
    assert ("careful-handling", "pending", ["implementation"]) in proposals


def test_approve_carries_the_humans_edit_and_writes_that_text(panel, conn, tree):
    """"Edit, then approve" is the same approval with the human's own prompt.

    The Skills tab's approval takes the human's edited text the same way; here
    the text is the bundle's prompt, and the file written holds the edit.
    """
    make_project(conn)
    bundle = file_bundle(conn)
    edited = "Do the smallest change, and read the test first.\n"

    cookie = _login(_port(panel))
    status, answer = _post(_port(panel), f"{PAGE}/{bundle}/approve", cookie,
                           {"prompt_text": edited})

    assert status == 200, answer
    assert (tree / "prompts" / f"{NAME}.md").read_text(encoding="utf-8") == edited


def test_approve_refuses_a_name_that_appeared_since_filing_with_the_functions_words(
        panel, conn, tree):
    """Re-validation is the guard: a name that appeared since filing is a 409.

    The refusal is ``profiles.py``'s own sentence, carried through
    ``worker_proposals.validate`` — not a second wording written by the route —
    and the bundle stays pending with no file written.
    """
    make_project(conn)
    bundle = file_bundle(conn)
    (tree / "prompts" / f"{NAME}.md").write_text("Someone else.\n", encoding="utf-8")
    (tree / "profiles" / f"{NAME}.yaml").write_text(
        "name: " + NAME + "\n"
        "scope: project:acme\n"
        "stage: implementation\n"
        "stages: [implementation]\n"
        f"system_prompt: prompts/{NAME}.md\n"
        "allowed_tools: [read_file]\n"
        "max_turns: 20\n"
        "timeout: 600\n", encoding="utf-8")

    cookie = _login(_port(panel))
    status, answer = _post(_port(panel), f"{PAGE}/{bundle}/approve", cookie, {})

    assert status == 409, answer
    assert answer["ok"] is False
    assert f"name {NAME!r} is already taken by a profile or an approved skill" in (
        answer["error"])
    assert bundle_row(conn, bundle)[0] == "pending"


def test_approving_a_decided_bundle_is_a_409_and_changes_nothing(panel, conn):
    """A decided bundle stays decided: the function's own sentence, twice safe."""
    make_project(conn)
    bundle = file_bundle(conn)
    cookie = _login(_port(panel))
    assert _post(_port(panel), f"{PAGE}/{bundle}/approve", cookie, {})[0] == 200

    status, answer = _post(_port(panel), f"{PAGE}/{bundle}/approve", cookie, {})
    assert status == 409, answer
    assert "not pending" in answer["error"] or "already" in answer["error"]


def test_an_unknown_bundle_cannot_be_approved(panel, conn):
    cookie = _login(_port(panel))
    status, answer = _post(_port(panel), f"{PAGE}/999999/approve", cookie, {})
    assert status == 404, answer


# --- 4. reject: a reason, recorded, and it survives a re-read --------------------


def test_reject_needs_a_reason_and_records_it_and_it_survives_a_reread(panel, conn):
    """The human's refusal is a row with its reason, and the surface shows it."""
    make_project(conn)
    bundle = file_bundle(conn)
    cookie = _login(_port(panel))

    status, answer = _post(_port(panel), f"{PAGE}/{bundle}/reject", cookie,
                           {"reason": "not the specialist I wanted"})
    assert status == 200, answer
    assert answer == {"ok": True}

    state, reason, decided_by, decided_at, _approval = bundle_row(conn, bundle)
    assert state == "rejected"
    assert reason == "not the specialist I wanted"
    assert decided_by == "panel"
    assert decided_at is not None

    # Re-read: the list and the detail both carry the reason the next reader
    # needs ("why was this refused?"), and the detail offers nothing to decide.
    _status, listing = _get(_port(panel), PAGE, cookie)
    row = next(item for item in listing["bundles"] if item["id"] == bundle)
    assert row["decision"]["reason"] == "not the specialist I wanted"

    _status, detail = _get(_port(panel), f"{PAGE}/{bundle}", cookie)
    assert detail["bundle"]["decision"]["reason"] == "not the specialist I wanted"


def test_an_empty_reason_is_a_400_in_the_route_and_the_databases_own_refusal(
        panel, conn):
    """Two refusals, and each is where it belongs.

    The route refuses a blank reason before a query runs (400), and the function
    refuses one in the database's own words — the message ``0005``'s
    ``tomsquad_reject_skill`` uses for the same fact, so the surface and the
    function agree.
    """
    make_project(conn)
    bundle = file_bundle(conn)
    cookie = _login(_port(panel))

    for payload in ({}, {"reason": ""}, {"reason": "   "}):
        status, answer = _post(_port(panel), f"{PAGE}/{bundle}/reject", cookie,
                               payload)
        assert status == 400, (payload, answer)
        assert answer["ok"] is False
        assert "reason" in answer["error"]

    with pytest.raises(psycopg.Error) as caught:
        conn.execute("SELECT tomsquad_reject_worker(%s, %s, %s)",
                     (bundle, "   ", "panel"))
    conn.rollback()
    assert "a rejection needs a reason" in str(caught.value)

    # The function records the refusal, and a second one says so.
    assert conn.execute("SELECT tomsquad_reject_worker(%s, %s, %s)",
                        (bundle, "it is not right", "panel")).fetchone()[0] is True
    conn.commit()
    with pytest.raises(psycopg.Error) as caught:
        conn.execute("SELECT tomsquad_reject_worker(%s, %s, %s)",
                     (bundle, "a second thought", "panel"))
    conn.rollback()
    assert "already rejected" in str(caught.value)


def test_only_the_panels_role_may_execute_the_rejection(conn):
    """Prove the may-not by connecting as the role that may not."""
    make_project(conn)
    bundle = file_bundle(conn)

    for role in ("tomsquad_planner", "tomsquad_builder"):
        conn.rollback()
        conn.execute(f"SET ROLE {role}")
        try:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT tomsquad_reject_worker(%s, %s, %s)",
                             (bundle, "not for you", "panel"))
        finally:
            conn.rollback()
            conn.execute("RESET ROLE")
            conn.rollback()


# --- 5. the boundary: the route module writes no file itself --------------------


def route_module() -> Path:
    return ROOT / "planner_panel" / "routes" / "worker_proposals.py"


def test_the_route_module_imports_no_writer_and_opens_no_profile_path():
    """The panel writes no file itself.

    ``worker_proposals.approve`` is the one writer, so the route *may*
    call it — and this asserts the boundary where it belongs:
    the route's own code opens no file, calls no write primitive, imports no
    atomic writer, and names no path under ``profiles/`` or ``prompts/``. The
    syntax tree is read so a helper added later cannot hide behind a docstring.
    """
    path = route_module()
    assert path.is_file(), f"{path} does not exist — the route is not built"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

    writers = {"open", "write_text", "write_bytes", "mkstemp", "fdopen",
               "replace", "rename", "unlink", "makedirs", "mkdir"}
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
    assert "_atomic_write" not in imported, "the route imports a writer"
    assert "_write_pair" not in imported, "the route imports a writer"

    called = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            target = node.func
            if isinstance(target, ast.Name):
                called.add(target.id)
            elif isinstance(target, ast.Attribute):
                called.add(target.attr)
                called.add(f"{getattr(target.value, 'id', '')}.{target.attr}")
    assert not (called & writers), f"the route writes a file: {called & writers}"

    docstrings = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                                 ast.AsyncFunctionDef)):
            continue
        body = node.body
        if (body and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)):
            docstrings.add(id(body[0].value))
    literals = [node.value for node in ast.walk(tree)
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
                and id(node) not in docstrings]
    for literal in literals:
        assert "profiles/" not in literal, literal
        assert "prompts/" not in literal, literal


# --- 6. the schema the migration raises ------------------------------------------


def test_the_rejection_migration_is_this_cards_and_the_constant_matches_it(conn):
    """0044 is above the recorded maximum, so the constant rises with it."""
    names = [path.name for path in db.migration_files()]
    assert "0044_worker_rejection.sql" in names, names[-3:]
    assert db.EXPECTED_SCHEMA_VERSION == 53
    assert db.schema_version(conn) == 53
    columns = [row[0] for row in conn.execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_name = 'worker_proposals'").fetchall()]
    assert "reason" in columns
