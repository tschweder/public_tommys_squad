"""tests/test_human_proposal.py — the human drafts a proposal.

Only the Planner drafts a skill, because a drafted skill is untrusted model
text and the Planner is the one model with board access. The human
is not a model. ``tomsquad_human_propose_skill`` lets the human
write a proposal's text in the panel through a panel-role function, validated
by the same rules the Planner's propose path enforces, and inert until the
human approves it by the ordinary function, ``tomsquad_approve_skill``.

``body`` is the **whole skill document**, front matter included — the reading
the rest of the flow already fixes. The panel validates a proposal's stored
text as a whole document (``skills.validate(text)``, and the front matter's
``name`` must be the proposal's ``name``), ``_approve_handler`` hands that same
text to ``tomsquad_approve_skill``, and ``propose_skill`` stores the
composed document for exactly that reason. ``name`` and ``stages`` therefore
travel beside the text for the proposal's own columns, and the route refuses a
text that names another skill or declares other stages than the columns say.

These tests use ``fresh_db`` (a migrated throwaway database) as
``tests/test_skills_panel.py`` does: the function is exercised on an owner
connection, and the panel's route runs on an ephemeral port with a session.
The role grants are proved in ``tests/test_queue_roles.py``, where ``SET ROLE``
works.
"""

from __future__ import annotations

import http.client
import json
import sys
import threading
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import config, debuglog, skills  # noqa: E402
from planner_panel import server  # noqa: E402
from planner_panel.routes import skills as skills_routes  # noqa: E402
from _support import _port, _reset_sink, start_server  # noqa: E402,F401

PASSWORD = "panel-pass-123"

# The body cap ``tomsquad_propose_skill`` and ``tomsquad_human_propose_skill``
# both enforce in SQL. It is not in ``agentctl/skills.py``: the validator
# enforces no size at all, because the per-project total is a warning at
# approval and never a refusal.
MAX_BODY_BYTES = 16384

CREDENTIAL = "Authorization: Bearer sk-live-abcdef123456\n"


# --- the panel on an ephemeral port ---------------------------------------------


@pytest.fixture()
def volume(tmp_path, monkeypatch):
    """The two skill mounts, rooted under ``tmp_path``.

    ``root`` is the volume the panel owns; a proposal must leave it empty. It
    is a directory of its own because the rebuild deletes every entry under it
    that is not an approved skill.
    """
    root = tmp_path / "planner"
    root.mkdir()
    manager = tmp_path / "manager"
    manager.mkdir()
    monkeypatch.setattr(skills_routes, "PLANNER_SKILLS_ROOT", str(root))
    monkeypatch.setattr(skills_routes, "MANAGER_SKILLS_ROOT", str(manager))
    return {"root": root, "manager": manager}


@pytest.fixture()
def panel_env(fresh_db, monkeypatch):
    """The panel's database and password, without a server yet."""
    monkeypatch.setattr(config, "db_dsn", lambda role: fresh_db)
    monkeypatch.setenv("PANEL_PASSWORD", PASSWORD)
    return fresh_db


@pytest.fixture()
def panel(panel_env, volume):
    """The panel server, its deps.db() pointed at the throwaway database."""
    httpd = server.build(password=PASSWORD, port=0)
    thread = start_server(httpd)
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _request(port, method, path, *, cookie=None, payload=None):
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {}
    if cookie:
        headers["Cookie"] = cookie
    if body is not None:
        headers["Content-Type"] = "application/json"
    if method != "GET":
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


def _post(port, path, cookie, payload):
    return _request(port, "POST", path, cookie=cookie, payload=payload)


# --- seeding the queue ----------------------------------------------------------


def make_project(conn, slug="alpha") -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s) RETURNING id",
        (slug, "tommy", f"{slug}-repo"),
    ).fetchone()[0]
    conn.commit()
    return project_id


def document(name, *, description="a lesson", audience="worker",
             stages=("implementation",), body="Run the gate before you push.\n"):
    """A skill as the one Markdown text it is: front matter and body."""
    lines = ["---", f"name: {name}", f"description: {description}"]
    if audience == "worker":
        lines.append("stages: [" + ", ".join(stages) + "]")
    lines.append("---")
    return "\n".join(lines) + "\n" + body


def file_proposal(conn, *, slug, audience, name, stages, body,
                  actor="panel") -> int:
    """One proposal through the human's function, as the panel's role would."""
    proposal = conn.execute(
        "SELECT tomsquad_human_propose_skill(%s, %s, %s, %s::text[], %s, %s)",
        (slug, audience, name, list(stages), body, actor),
    ).fetchone()[0]
    conn.commit()
    return proposal


def proposal_row(conn, proposal) -> tuple:
    return conn.execute(
        "SELECT suggestion_id, skill_id, audience, project_id, name, stages,"
        " body, state, proposed_by FROM skill_proposals WHERE id = %s",
        (proposal,)).fetchone()


def files_under(root) -> list[str]:
    return sorted(path.relative_to(root).as_posix()
                  for path in Path(root).rglob("*") if path.is_file())


# --- the function ---------------------------------------------------------------


def test_the_human_function_files_a_pending_proposal_and_nothing_loads(conn):
    project_id = make_project(conn, "alpha")
    body = document("paste-from-elsewhere")

    proposal = file_proposal(conn, slug="alpha", audience="worker",
                             name="paste-from-elsewhere",
                             stages=["implementation"], body=body)

    (suggestion_id, skill_id, audience, row_project, name, stages, stored,
     state, proposed_by) = proposal_row(conn, proposal)
    assert skill_id is None  # a new name, so not an update
    assert (audience, row_project, name) == ("worker", project_id,
                                             "paste-from-elsewhere")
    assert stages == ["implementation"]
    assert stored == body  # the whole document, front matter and all
    assert (state, proposed_by) == ("pending", "panel")

    kind, signature, s_audience, scope, evidence, s_state, raised_by = conn.execute(
        "SELECT kind, signature, audience, scope, evidence, state, raised_by"
        " FROM skill_suggestions WHERE id = %s", (suggestion_id,)).fetchone()
    assert kind == "human"
    assert signature == "alpha:human:paste-from-elsewhere"
    assert (s_audience, scope, s_state, raised_by) == (
        "worker", "project", "proposed", "panel")
    assert isinstance(evidence, dict) and evidence.get("label")

    # Inert: a proposal is a row and nothing else.
    assert conn.execute("SELECT count(*) FROM skills").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM skill_versions").fetchone()[0] == 0


def test_the_human_function_records_an_update_to_a_name_that_already_exists(conn):
    """A proposal for a name the scope already holds is an update, not a
    second skill — the same rule the Planner's function follows."""
    make_project(conn, "alpha")
    body = document("existing-lesson")
    first = file_proposal(conn, slug="alpha", audience="worker",
                          name="existing-lesson", stages=["implementation"],
                          body=body)
    skill_id = conn.execute("SELECT tomsquad_approve_skill(%s, NULL, 'panel')",
                            (first,)).fetchone()[0]
    conn.commit()

    again = file_proposal(conn, slug="alpha", audience="worker",
                          name="existing-lesson", stages=["implementation"],
                          body=body)

    assert proposal_row(conn, again)[1] == skill_id


def test_the_ordinary_approval_turns_a_human_proposal_into_an_immutable_version(conn):
    make_project(conn, "alpha")
    body = document("paste-from-elsewhere")
    proposal = file_proposal(conn, slug="alpha", audience="worker",
                             name="paste-from-elsewhere",
                             stages=["implementation"], body=body)

    skill_id = conn.execute("SELECT tomsquad_approve_skill(%s, NULL, 'panel')",
                            (proposal,)).fetchone()[0]
    conn.commit()

    version, stored, digest, approved_by = conn.execute(
        "SELECT version, body, sha256, approved_by FROM skill_versions"
        " WHERE skill_id = %s", (skill_id,)).fetchone()
    assert (version, stored, digest, approved_by) == (
        1, body, skills.sha256(body), "panel")
    assert conn.execute("SELECT current_version, active FROM skills WHERE id = %s",
                        (skill_id,)).fetchone() == (1, True)
    assert conn.execute("SELECT state FROM skill_proposals WHERE id = %s",
                        (proposal,)).fetchone()[0] == "approved"

    # An approved version never changes, and a second approval is refused.
    with pytest.raises(psycopg.Error):
        conn.execute("UPDATE skill_versions SET body = 'rewritten' WHERE skill_id = %s",
                     (skill_id,))
    conn.rollback()
    with pytest.raises(psycopg.Error):
        conn.execute("SELECT tomsquad_approve_skill(%s, NULL, 'panel')", (proposal,))
    conn.rollback()


def test_the_human_function_mirrors_the_planners_refusals(conn):
    """Every check ``tomsquad_propose_skill`` makes in SQL, made here too."""
    make_project(conn, "alpha")
    good = document("fine")

    def refuse(*, slug, audience, name, stages, body):
        with pytest.raises(psycopg.Error):
            conn.execute(
                "SELECT tomsquad_human_propose_skill(%s, %s, %s, %s::text[], %s,"
                " 'panel')", (slug, audience, name, list(stages), body))
        conn.rollback()

    # A name that is not kebab-case, and one over 64 characters.
    refuse(slug="alpha", audience="worker", name="Not_Kebab",
           stages=["implementation"], body=good)
    refuse(slug="alpha", audience="worker", name="x" * 65,
           stages=["implementation"], body=good)
    # A body over the byte cap.
    oversized = document("too-big", body="x" * (MAX_BODY_BYTES + 1))
    assert len(oversized.encode("utf-8")) > MAX_BODY_BYTES
    refuse(slug="alpha", audience="worker", name="too-big",
           stages=["implementation"], body=oversized)
    # An unknown audience and an unknown project.
    refuse(slug="alpha", audience="nobody", name="fine",
           stages=["implementation"], body=good)
    refuse(slug="no-such-project", audience="worker", name="fine",
           stages=["implementation"], body=good)
    # A planner skill is global.
    refuse(slug="alpha", audience="planner", name="fine", stages=[], body=good)

    # A suppressed name stays refused, and so does a suppressed signature.
    conn.execute("INSERT INTO skill_suppressions (key, reason, \"by\")"
                 " VALUES ('name:project:blocked', 'no', 'tommy')")
    conn.commit()
    refuse(slug="alpha", audience="worker", name="blocked",
           stages=["implementation"], body=good)
    conn.execute("INSERT INTO skill_suppressions (key, reason, \"by\")"
                 " VALUES ('alpha:human:blocked-signature', 'no', 'tommy')")
    conn.commit()
    refuse(slug="alpha", audience="worker", name="blocked-signature",
           stages=["implementation"], body=good)

    # The same pending-proposal cap: the project already holds twenty.
    project_id = conn.execute("SELECT id FROM projects WHERE slug = 'alpha'"
                              ).fetchone()[0]
    for index in range(20):
        conn.execute(
            "INSERT INTO skill_proposals (audience, project_id, name, stages,"
            " body, state, proposed_by) VALUES ('worker', %s, %s,"
            " ARRAY['implementation'], %s, 'pending', 'panel')",
            (project_id, f"held-{index}", good))
    conn.commit()
    refuse(slug="alpha", audience="worker", name="one-more",
           stages=["implementation"], body=good)

    assert conn.execute("SELECT count(*) FROM skill_proposals WHERE state = 'pending'"
                        ).fetchone()[0] == 20
    assert conn.execute("SELECT count(*) FROM skills").fetchone()[0] == 0


# --- the route ------------------------------------------------------------------


def test_the_human_route_files_a_validated_proposal_and_never_approves(
        panel, conn, volume):
    make_project(conn, "alpha")
    cookie = _login(_port(panel))
    body = document("hand-written")

    status, data = _post(_port(panel), "/api/skills/proposals/human", cookie,
                         {"project": "alpha", "audience": "worker",
                          "name": "hand-written", "stages": ["implementation"],
                          "body": body})

    assert status == 200, data
    assert set(data) == {"ok", "proposal"}
    assert data["ok"] is True
    (skill_id, audience, name, stages, stored, state, proposed_by, suggestion_id
     ) = conn.execute(
        "SELECT skill_id, audience, name, stages, body, state, proposed_by,"
        " suggestion_id FROM skill_proposals WHERE id = %s",
        (data["proposal"],)).fetchone()
    assert skill_id is None
    assert (audience, name) == ("worker", "hand-written")
    assert stages == ["implementation"]  # the document's own stages
    assert stored == body
    assert (state, proposed_by) == ("pending", "panel")
    assert conn.execute("SELECT kind FROM skill_suggestions WHERE id = %s",
                        (suggestion_id,)).fetchone()[0] == "human"

    # The route files and stops: no skill, no version, no file.
    assert conn.execute("SELECT count(*) FROM skills").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM skill_versions").fetchone()[0] == 0
    assert files_under(volume["root"]) == []


def test_the_human_route_refuses_a_clash_bad_keys_a_big_body_and_a_credential(
        panel, conn, volume):
    make_project(conn, "alpha")
    # An active *global* skill of this name: the project-scoped proposal clashes
    # with it, because a name is unique within an audience and a scope.
    shared = document("shared-lesson")
    first = file_proposal(conn, slug=None, audience="worker",
                          name="shared-lesson", stages=["implementation"],
                          body=shared)
    conn.execute("SELECT tomsquad_approve_skill(%s, NULL, 'panel')", (first,))
    conn.commit()
    cookie = _login(_port(panel))

    def post(**overrides):
        payload = {"project": "alpha", "audience": "worker", "name": "good-name",
                   "stages": ["implementation"],
                   "body": document("good-name")}
        payload.update(overrides)
        return _post(_port(panel), "/api/skills/proposals/human", cookie, payload)

    clash = post(name="shared-lesson", body=shared)
    bad_key = post(body="---\nname: good-name\ndescription: d\n"
                        "whenToUse: whenever\n---\nAdvice.\n")
    oversized = post(name="too-big",
                     body=document("too-big", body="x" * (MAX_BODY_BYTES + 1)))
    credential = post(name="leaky",
                      body=document("leaky", body=CREDENTIAL))

    for response in (clash, bad_key, oversized, credential):
        status, data = response
        assert status == 400, data
        assert data["ok"] is False
        assert data["error"]

    assert "already exists" in clash[1]["error"]
    assert "credential" in credential[1]["error"]
    assert "16384" in oversized[1]["error"]
    # Nothing was filed for any of the four.
    assert conn.execute("SELECT count(*) FROM skill_proposals WHERE state = 'pending'"
                        ).fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM skills").fetchone()[0] == 1


def test_the_human_route_files_a_global_planner_skill(panel, conn, volume):
    cookie = _login(_port(panel))
    body = document("plan-first", audience="planner")

    status, data = _post(_port(panel), "/api/skills/proposals/human", cookie,
                         {"project": "global", "audience": "planner",
                          "name": "plan-first", "stages": [], "body": body})

    assert status == 200, data
    audience, project_id, stages, state = conn.execute(
        "SELECT audience, project_id, stages, state FROM skill_proposals"
        " WHERE id = %s", (data["proposal"],)).fetchone()
    assert (audience, project_id, stages, state) == ("planner", None, [], "pending")
    assert files_under(volume["root"]) == []


def test_the_human_route_refuses_a_planner_skill_with_a_project(panel, conn):
    make_project(conn, "alpha")
    cookie = _login(_port(panel))

    status, data = _post(_port(panel), "/api/skills/proposals/human", cookie,
                         {"project": "alpha", "audience": "planner",
                          "name": "plan-first", "stages": [],
                          "body": document("plan-first", audience="planner")})

    assert status == 400
    assert data["ok"] is False
    assert "global" in data["error"]
    assert conn.execute("SELECT count(*) FROM skill_proposals").fetchone()[0] == 0


def test_the_human_route_refuses_a_text_that_does_not_match_its_columns(panel, conn):
    """``name`` and ``stages`` ride beside the text for the proposal's columns,
    so a text that disagrees with them is refused rather than filed."""
    make_project(conn, "alpha")
    cookie = _login(_port(panel))

    other_name = _post(_port(panel), "/api/skills/proposals/human", cookie,
                       {"project": "alpha", "audience": "worker",
                        "name": "named-here",
                        "stages": ["implementation"],
                        "body": document("named-there")})
    other_stages = _post(_port(panel), "/api/skills/proposals/human", cookie,
                         {"project": "alpha", "audience": "worker",
                          "name": "stage-mismatch", "stages": ["test"],
                          "body": document("stage-mismatch",
                                           stages=("implementation",))})

    for status, data in (other_name, other_stages):
        assert status == 400, data
        assert data["ok"] is False
    assert "named-there" in other_name[1]["error"]
    assert "stages" in other_stages[1]["error"]
    assert conn.execute("SELECT count(*) FROM skill_proposals").fetchone()[0] == 0


def test_the_human_route_needs_a_session(panel, conn):
    make_project(conn, "alpha")

    status, data = _post(_port(panel), "/api/skills/proposals/human", None,
                         {"project": "alpha", "audience": "worker",
                          "name": "good-name", "stages": ["implementation"],
                          "body": document("good-name")})

    assert status == 401
    assert conn.execute("SELECT count(*) FROM skill_proposals").fetchone()[0] == 0
