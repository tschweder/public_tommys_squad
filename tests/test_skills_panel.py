"""tests/test_skills_panel.py — skill review in the panel.

The panel is where the human decides about skills: the
Skills tab lists the suggestions with their evidence, the proposals with their
validation result and a diff against the current version, and the approved
skills with their immutable versions, and it offers approve, edit then approve,
reject with a reason, retire, dismiss and reopen. Every decision goes through
the queue's human functions with actor ``"panel"`` — nothing here writes a skill
table, and no model is called.

The one writer of the approved Planner skills is
``planner_panel/skills_volume.py``: it writes the current version of every
active Planner skill to ``<root>/<name>/SKILL.md``, byte for byte, after
checking its sha256 against the version's, and deletes every other entry under
the root. This suite proves the bytes on disk are the approved bytes, that a
pending proposal writes nothing, that a version whose bytes do not match its
recorded hash is never published, and that the panel rebuilds the volume when
it starts.

``fresh_db`` provides a migrated throwaway database; the panel server runs on
127.0.0.1 with an ephemeral port and a session, with ``deps.db()`` pointed at
that database, as test_task_view.py's does. ``tmp_path`` is the volume root.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import socket
import sys
import threading
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import config, debuglog, skill_detector, skills  # noqa: E402
from planner_panel import server, skills_volume  # noqa: E402
from planner_panel.routes import skills as skills_routes  # noqa: E402
from _support import _port, _raw_get, _reset_sink, start_server  # noqa: E402,F401

PASSWORD = "panel-pass-123"

# The keys of one suggestion, one suppression, one proposal and one skill
# of the panel views: exactly these.
SUGGESTION_KEYS = {"id", "project", "kind", "signature", "audience", "scope",
                   "evidence", "occurrences", "state", "raised_by",
                   "created_at", "updated_at", "reason"}
SUPPRESSION_KEYS = {"key", "reason", "by", "at"}
PROPOSAL_KEYS = {"id", "suggestion_id", "skill_id", "audience", "project",
                 "name", "stages", "state", "proposed_by", "created_at",
                 "decided_by", "decided_at", "reason"}
DETAIL_KEYS = {"proposal", "evidence", "validation", "reserved", "existing",
               "diff", "current_version", "cap_warning"}
SKILL_KEYS = {"id", "audience", "project", "name", "stages", "active",
              "current_version", "retired_reason", "versions"}
VERSION_KEYS = {"version", "sha256", "approved_by", "approved_at", "body",
                "health"}

# The body cap ``tomsquad_propose_skill`` enforces in SQL, which is a single
# skill's own limit and not the project's total.
MAX_BODY_BYTES = 16384

GATE = "green"
DETAIL = "tests 2 < red 5"
FAILURE_REASON = f"{GATE}: {DETAIL}"
NOTE = "Import the package, not the module path."


# --- the panel on an ephemeral port ---------------------------------------------


@pytest.fixture()
def volume(tmp_path, monkeypatch):
    """The two skill roots the panel reads and writes.

    ``root`` is the volume the rebuild owns — a directory of its own, because
    the rebuild deletes every entry under it that is not an approved skill —
    and ``manager`` is the Manager Repo's mount, empty unless a test seeds a
    reserved skill in it.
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


def start_panel(port: int = 0):
    """One panel server on an ephemeral port, serving in a daemon thread."""
    httpd = server.build(password=PASSWORD, port=port)
    thread = start_server(httpd)
    return httpd, thread


def stop_panel(httpd, thread) -> None:
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=5)


@pytest.fixture()
def panel(panel_env, volume):
    """The panel server, its deps.db() pointed at the throwaway database."""
    httpd, thread = start_panel()
    try:
        yield httpd
    finally:
        stop_panel(httpd, thread)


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


def _post(port, path, cookie, payload, *, csrf=True):
    return _request(port, "POST", path, cookie=cookie, payload=payload, csrf=csrf)


def assert_iso(value) -> None:
    assert isinstance(value, str), f"{value!r} is not an ISO 8601 string"
    datetime.fromisoformat(value)


# --- seeding the queue ----------------------------------------------------------


def make_project(conn, slug="skills") -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s) RETURNING id",
        (slug, "tommy", f"{slug}-repo"),
    ).fetchone()[0]
    conn.commit()
    return project_id


def make_task(conn, project_id, *, state="failed", title="a task") -> int:
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, %s, 'true', 'planner', %s) RETURNING id",
        (project_id, title, state),
    ).fetchone()[0]
    conn.commit()
    return task_id


def make_attempt(conn, task_id, *, epoch=1, attempt_no=1, outcome="fail",
                 reason=FAILURE_REASON, **facts) -> int:
    attempt_id = conn.execute(
        "INSERT INTO attempts (task_id, epoch, attempt_no, outcome, reason,"
        " failure_report, started_at, finished_at)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (task_id, epoch, attempt_no, outcome, reason,
         facts.pop("failure_report", "## Failure Report\n"),
         datetime.now(timezone.utc), datetime.now(timezone.utc)),
    ).fetchone()[0]
    conn.commit()
    return attempt_id


def raise_suggestion(conn, *, signature, slug=None, kind="gate_repeat",
                     scope="project", audience="worker", evidence=None,
                     actor="builder") -> int:
    """One suggestion through the queue's function, as the builder or the panel."""
    suggestion = conn.execute(
        "SELECT tomsquad_raise_suggestion(%s, %s, %s, %s, %s, %s::jsonb, %s)",
        (slug, kind, signature, audience, scope,
         json.dumps(evidence or {"attempts": 3, "tasks": 2}), actor),
    ).fetchone()[0]
    conn.commit()
    return suggestion


def propose(conn, *, name, body, audience="planner", slug=None, stages=None,
            observation="the planner saw this", suggestion=None) -> int:
    """One proposal through the *planner* function, as the owner.

    Only ``tomsquad_propose_skill`` may file one, and only the Planner's role
    may execute it in the deployment; the test's connection is the owner, so
    the function itself is what is exercised. A proposal that cites no
    suggestion carries the Planner's observation, which the function records
    as a suggestion of its own.
    """
    proposal = conn.execute(
        "SELECT tomsquad_propose_skill(%s, %s, %s, %s::text[], %s, %s, %s,"
        " 'planner')",
        (slug, audience, name, list(stages or []), body, suggestion,
         None if suggestion is not None else observation),
    ).fetchone()[0]
    conn.commit()
    return proposal


def document(name, *, description="a lesson", audience="planner",
             stages=("implementation",), body="Run the gate before you push.\n"):
    """A skill as the one Markdown text it is: front matter and body."""
    lines = ["---", f"name: {name}", f"description: {description}"]
    if audience == "worker":
        lines.append("stages: [" + ", ".join(stages) + "]")
    else:
        lines.append("whenToUse: whenever you are about to push")
    lines.append("---")
    return "\n".join(lines) + "\n" + body


def held_document_overhead(name="held") -> int:
    """The bytes a worker ``document``'s front matter adds around its body."""
    return len(document(name, audience="worker",
                        stages=("implementation",), body="").encode("utf-8"))


def entries(root) -> list[str]:
    """Every top-level entry under the volume root, sorted."""
    return sorted(path.name for path in Path(root).iterdir())


def files_under(root) -> list[str]:
    """Every file under the volume root, as paths relative to it."""
    return sorted(path.relative_to(root).as_posix()
                  for path in Path(root).rglob("*") if path.is_file())


def version_rows(conn, name) -> list[tuple]:
    return conn.execute(
        "SELECT v.version, v.body, v.sha256, v.approved_by FROM skill_versions v"
        " JOIN skills s ON s.id = v.skill_id WHERE s.name = %s ORDER BY v.version",
        (name,)).fetchall()


# --- suggestions ----------------------------------------------------------------


def test_the_suggestions_route_answers_the_projects_and_the_globals(panel, conn):
    project_id = make_project(conn, "skills")
    make_project(conn, "other")
    mine = raise_suggestion(conn, slug="skills", signature="skills:gate_repeat:red:#")
    glob = raise_suggestion(conn, slug=None, signature="global:gate_repeat:red:#",
                            scope="global")
    raise_suggestion(conn, slug="other", signature="other:gate_repeat:red:#")
    conn.execute("INSERT INTO skill_suppressions (key, reason, \"by\")"
                 " VALUES ('skills:gate_repeat:red:#', 'not worth it', 'tommy')")
    conn.commit()
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), "/api/skills/suggestions?project=skills", cookie)

    assert status == 200
    assert set(data) == {"suggestions", "suppressions"}
    found = {row["id"]: row for row in data["suggestions"]}
    assert set(found) == {mine, glob}  # the project's and the global ones only
    for row in found.values():
        assert set(row) == SUGGESTION_KEYS
        assert_iso(row["created_at"])
        assert_iso(row["updated_at"])
    assert found[mine]["project"] == "skills"  # the slug, not the id
    assert found[mine]["scope"] == "project"
    assert found[mine]["kind"] == "gate_repeat"
    assert found[mine]["raised_by"] == "builder"
    assert found[mine]["occurrences"] == 1
    assert found[glob]["project"] is None
    assert found[glob]["scope"] == "global"
    assert project_id  # the project exists and another project's row is absent
    assert [row["key"] for row in data["suppressions"]] == ["skills:gate_repeat:red:#"]
    assert set(data["suppressions"][0]) == SUPPRESSION_KEYS
    assert data["suppressions"][0]["reason"] == "not worth it"
    assert data["suppressions"][0]["by"] == "tommy"
    assert_iso(data["suppressions"][0]["at"])


def test_a_suggestion_raised_from_an_attempt_carries_its_facts_and_the_note(
        panel, conn):
    project_id = make_project(conn, "skills")
    task_id = make_task(conn, project_id)
    attempt_id = make_attempt(conn, task_id)
    cookie = _login(_port(panel))

    status, data = _post(_port(panel), "/api/skills/suggest", cookie,
                         {"attempt": attempt_id, "note": NOTE})

    assert status == 200, data
    assert set(data) == {"ok", "suggestion"}
    assert data["ok"] is True
    suggestion = data["suggestion"]
    kind, signature, audience, scope, evidence, raised_by, state = conn.execute(
        "SELECT kind, signature, audience, scope, evidence, raised_by, state"
        " FROM skill_suggestions WHERE id = %s", (suggestion,)).fetchone()
    assert kind == "human"
    assert signature == skill_detector.signature("skills", "human", GATE, DETAIL)
    assert (audience, scope, raised_by, state) == ("worker", "project", "panel", "open")
    assert evidence == {"task": task_id, "attempt": attempt_id, "gate": GATE,
                        "detail": DETAIL, "note": NOTE}


def test_a_suggestion_raised_from_a_task_carries_the_task_and_its_failed_attempts(
        panel, conn):
    project_id = make_project(conn, "skills")
    task_id = make_task(conn, project_id)
    first = make_attempt(conn, task_id, attempt_no=1)
    second = make_attempt(conn, task_id, attempt_no=2, outcome="pass", reason=None)
    cookie = _login(_port(panel))

    status, data = _post(_port(panel), "/api/skills/suggest", cookie,
                         {"task": task_id, "note": NOTE})

    assert status == 200, data
    signature, evidence = conn.execute(
        "SELECT signature, evidence FROM skill_suggestions WHERE id = %s",
        (data["suggestion"],)).fetchone()
    assert signature == skill_detector.signature("skills", "human", "task",
                                                 str(task_id))
    assert evidence == {"task": task_id, "attempts": [first], "note": NOTE}
    assert second not in evidence["attempts"]  # only the failed ones


def test_a_suggestion_needs_exactly_one_target_and_an_unknown_one_is_404(panel, conn):
    project_id = make_project(conn, "skills")
    task_id = make_task(conn, project_id)
    cookie = _login(_port(panel))

    status, data = _post(_port(panel), "/api/skills/suggest", cookie, {"note": NOTE})
    assert (status, data["ok"]) == (400, False)

    status, data = _post(_port(panel), "/api/skills/suggest", cookie,
                         {"task": task_id, "attempt": 1, "note": NOTE})
    assert (status, data["ok"]) == (400, False)

    status, data = _post(_port(panel), "/api/skills/suggest", cookie,
                         {"attempt": 987654, "note": NOTE})
    assert (status, data["ok"]) == (404, False)

    status, data = _post(_port(panel), "/api/skills/suggest", cookie,
                         {"task": 987654, "note": NOTE})
    assert (status, data["ok"]) == (404, False)
    assert conn.execute("SELECT count(*) FROM skill_suggestions").fetchone()[0] == 0


def test_a_suggestion_whose_signature_is_suppressed_is_refused(panel, conn):
    project_id = make_project(conn, "skills")
    task_id = make_task(conn, project_id)
    attempt_id = make_attempt(conn, task_id)
    signature = skill_detector.signature("skills", "human", GATE, DETAIL)
    conn.execute("INSERT INTO skill_suppressions (key, reason, \"by\")"
                 " VALUES (%s, 'refused once', 'tommy')", (signature,))
    conn.commit()
    cookie = _login(_port(panel))

    status, data = _post(_port(panel), "/api/skills/suggest", cookie,
                         {"attempt": attempt_id, "note": NOTE})

    assert status == 409
    assert data["ok"] is False
    assert "suppress" in data["error"]
    assert conn.execute("SELECT count(*) FROM skill_suggestions").fetchone()[0] == 0


# --- proposals, approval and the volume -----------------------------------------


def test_the_approval_creates_version_1_and_the_rebuild_writes_the_approved_bytes(
        panel, conn, volume):
    body = document("gate-first")
    proposal = propose(conn, name="gate-first", body=body)
    cookie = _login(_port(panel))
    root = volume["root"]

    # A pending proposal is a row and nothing else: no file, anywhere.
    assert files_under(root) == []

    status, data = _post(_port(panel), f"/api/skills/proposals/{proposal}/approve",
                         cookie, {})

    assert status == 200, data
    # ``warning`` is the cap report a skill that fits carries as ``None``
    # (an approval past the cap warns instead of refusing).
    assert set(data) == {"ok", "skill", "version", "warning"}
    assert (data["ok"], data["version"], data["warning"]) == (True, 1, None)
    skill_id = data["skill"]
    assert isinstance(skill_id, int)

    path = root / "gate-first" / "SKILL.md"
    assert files_under(root) == ["gate-first/SKILL.md"]
    written = path.read_bytes()
    assert written == body.encode("utf-8")  # exactly the approved bytes
    rows = version_rows(conn, "gate-first")
    assert len(rows) == 1
    version, stored, recorded, approved_by = rows[0]
    assert (version, stored, approved_by) == (1, body, "panel")
    assert recorded == hashlib.sha256(written).hexdigest()
    assert recorded == skills.sha256(body)
    assert conn.execute("SELECT active, current_version FROM skills WHERE id = %s",
                        (skill_id,)).fetchone() == (True, 1)


def test_an_edited_approval_stores_the_edit(panel, conn, volume):
    original = document("gate-first", description="the planner's words")
    edited = document("gate-first", description="the human's words")
    proposal = propose(conn, name="gate-first", body=original)
    cookie = _login(_port(panel))

    status, data = _post(_port(panel), f"/api/skills/proposals/{proposal}/approve",
                         cookie, {"body": edited})

    assert status == 200, data
    assert data["version"] == 1
    assert version_rows(conn, "gate-first")[0][1] == edited
    assert (volume["root"] / "gate-first" / "SKILL.md").read_text(
        encoding="utf-8") == edited
    # The proposal keeps the Planner's own text; only the version is the edit.
    assert conn.execute("SELECT body, state FROM skill_proposals WHERE id = %s",
                        (proposal,)).fetchone() == (original, "approved")


def test_an_update_shows_a_diff_and_creates_version_2(panel, conn, volume):
    first = document("gate-first", body="Run the gate before you push.\n")
    second = document("gate-first", body="Run the gate, and read its report.\n")
    first_proposal = propose(conn, name="gate-first", body=first)
    cookie = _login(_port(panel))
    assert _post(_port(panel), f"/api/skills/proposals/{first_proposal}/approve",
                 cookie, {})[0] == 200
    update = propose(conn, name="gate-first", body=second)

    status, data = _get(_port(panel), f"/api/skills/proposals/{update}", cookie)

    assert status == 200, data
    assert set(data) == DETAIL_KEYS
    assert data["current_version"] == 1
    assert data["diff"] is not None
    assert "-Run the gate before you push." in data["diff"]
    assert "+Run the gate, and read its report." in data["diff"]
    assert set(data["proposal"]) == PROPOSAL_KEYS | {"body"}
    assert data["proposal"]["body"] == second
    assert data["proposal"]["skill_id"] is not None
    # The detail also answers the stored document's scan flags — empty
    # here, because nothing in this text is a payload the scan names.
    assert data["validation"] == {"ok": True, "errors": [], "flags": []}
    assert data["evidence"]["observation"] == "the planner saw this"

    status, approved = _post(
        _port(panel), f"/api/skills/proposals/{update}/approve", cookie, {})

    assert status == 200, approved
    assert approved["version"] == 2
    assert approved["skill"] == data["proposal"]["skill_id"]
    assert version_rows(conn, "gate-first")[0][1] == first   # immutable
    assert version_rows(conn, "gate-first")[1][1] == second
    assert (volume["root"] / "gate-first" / "SKILL.md").read_text(
        encoding="utf-8") == second


def test_a_new_proposal_shows_no_diff(panel, conn):
    proposal = propose(conn, name="gate-first", body=document("gate-first"))
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), f"/api/skills/proposals/{proposal}", cookie)

    assert status == 200
    assert data["diff"] is None
    assert data["current_version"] == 0
    assert data["proposal"]["skill_id"] is None


def test_the_proposals_route_answers_the_projects_and_the_globals(panel, conn):
    make_project(conn, "skills")
    make_project(conn, "other")
    mine = propose(conn, name="worker-lesson",
                   body=document("worker-lesson", audience="worker",
                                 stages=("implementation",)),
                   audience="worker", slug="skills", stages=["implementation"])
    glob = propose(conn, name="planner-lesson", body=document("planner-lesson"))
    propose(conn, name="other-lesson", body=document("other-lesson"), audience="worker",
            slug="other", stages=["implementation"])
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), "/api/skills/proposals?project=skills", cookie)

    assert status == 200
    assert set(data) == {"proposals"}
    rows = {row["id"]: row for row in data["proposals"]}
    assert set(rows) == {mine, glob}  # the project's and the global ones only
    for row in rows.values():
        assert set(row) == PROPOSAL_KEYS
        assert_iso(row["created_at"])
        assert row["state"] == "pending"
        assert row["proposed_by"] == "planner"
        assert row["suggestion_id"] is not None
        assert "body" not in row  # the list carries no text; the detail does
    assert rows[mine]["project"] == "skills"
    assert rows[mine]["stages"] == ["implementation"]
    assert rows[glob]["project"] is None


def test_a_text_naming_another_skill_is_refused(panel, conn):
    """The front matter's name is what the Planner loads the skill as, so
    text that would be published under another name is never approved."""
    proposal = propose(conn, name="gate-first", body=document("something-else"))
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), f"/api/skills/proposals/{proposal}", cookie)
    assert status == 200
    assert data["validation"]["ok"] is False
    assert "not 'gate-first'" in data["validation"]["errors"][0]

    status, refused = _post(_port(panel),
                            f"/api/skills/proposals/{proposal}/approve", cookie, {})
    assert status == 409
    assert refused["ok"] is False
    assert conn.execute("SELECT count(*) FROM skill_versions").fetchone()[0] == 0


def test_the_detail_route_answers_the_reserved_and_existing_names(panel, conn, volume):
    (volume["manager"] / "adr-discipline").mkdir()
    (volume["manager"] / "adr-discipline" / "SKILL.md").write_text(
        document("adr-discipline"), encoding="utf-8")
    proposal = propose(conn, name="gate-first", body=document("gate-first"))
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), f"/api/skills/proposals/{proposal}", cookie)

    assert status == 200
    assert data["reserved"] == ["adr-discipline"]
    assert data["existing"] == []


def test_a_proposal_naming_a_reserved_skill_cannot_be_approved(panel, conn, volume):
    (volume["manager"] / "adr-discipline").mkdir()
    (volume["manager"] / "adr-discipline" / "SKILL.md").write_text(
        document("adr-discipline"), encoding="utf-8")
    proposal = propose(conn, name="adr-discipline", body=document("adr-discipline"))
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), f"/api/skills/proposals/{proposal}", cookie)
    assert status == 200
    assert data["validation"]["ok"] is False
    assert "reserved" in data["validation"]["errors"][0]

    status, refused = _post(_port(panel),
                            f"/api/skills/proposals/{proposal}/approve", cookie, {})
    assert status == 409
    assert refused["ok"] is False
    assert "reserved" in refused["error"]
    assert conn.execute("SELECT count(*) FROM skills").fetchone()[0] == 0
    assert files_under(volume["root"]) == []


def test_a_proposal_clashing_with_an_approved_name_in_another_scope_is_refused(
        panel, conn, volume):
    """A name is unique within an audience and a scope, and a proposal may not
    take a name an active global skill already holds."""
    global_body = document("shared-lesson", audience="worker",
                           stages=("implementation",))
    first = propose(conn, name="shared-lesson", body=global_body, audience="worker")
    cookie = _login(_port(panel))
    assert _post(_port(panel), f"/api/skills/proposals/{first}/approve", cookie, {})[0] == 200
    make_project(conn, "skills")
    project_proposal = propose(conn, name="shared-lesson", body=global_body,
                               audience="worker", slug="skills",
                               stages=["implementation"])

    status, data = _get(_port(panel), f"/api/skills/proposals/{project_proposal}",
                        cookie)

    assert status == 200
    assert data["validation"]["ok"] is False
    assert "already exists" in data["validation"]["errors"][0]
    status, refused = _post(_port(panel),
                            f"/api/skills/proposals/{project_proposal}/approve",
                            cookie, {})
    assert status == 409
    assert refused["ok"] is False


def test_a_proposal_holding_a_configured_secret_cannot_be_approved(
        panel, conn, volume, monkeypatch):
    body = document("leaky-skill",
                    body="The value hunter2-secret is never written down.\n")
    proposal = propose(conn, name="leaky-skill", body=body)
    monkeypatch.setattr(config, "secret_values", lambda: ["hunter2-secret"])
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), f"/api/skills/proposals/{proposal}", cookie)
    assert status == 200
    assert data["validation"]["ok"] is False
    assert "secret" in data["validation"]["errors"][0]

    status, refused = _post(_port(panel),
                            f"/api/skills/proposals/{proposal}/approve", cookie, {})
    assert status == 409
    assert refused["ok"] is False
    assert conn.execute("SELECT count(*) FROM skill_versions").fetchone()[0] == 0
    assert files_under(volume["root"]) == []


def test_a_proposal_that_is_not_a_skill_document_cannot_be_approved(panel, conn):
    proposal = propose(conn, name="no-front-matter", body="Just advice.\n")
    cookie = _login(_port(panel))

    status, data = _post(_port(panel),
                         f"/api/skills/proposals/{proposal}/approve", cookie, {})

    assert status == 409
    assert data["ok"] is False
    assert "front matter" in data["error"] or "name" in data["error"]


def test_a_worker_skill_over_the_cap_is_approved_with_a_warning(panel, conn, volume):
    """The size cap warns; it does not refuse.

    The approval answers ``warning`` — the database's own sentence — and creates
    the version normally. A skill that fits carries no warning.
    """
    make_project(conn, "skills")
    make_project(conn, "other")
    # Two full-sized (16384-byte) project skills on `implementation`, approved
    # through the ordinary function — 26070 bytes' worth of text — and then a
    # 10 KiB one: the Stage's total passes the cap, exactly rather than by luck.
    # `fits` is proposed in `other`, which holds nothing, so it fits.
    assert 2 * MAX_BODY_BYTES + 10000 + 3 * held_document_overhead() > skills.WORKER_SKILL_CAP_BYTES
    for name, letter in (("held", "y"), ("also-held", "z")):
        held = propose(conn, name=name, body=document(
            name, audience="worker", stages=("implementation",),
            body=letter * (MAX_BODY_BYTES - held_document_overhead(name))),
            audience="worker", slug="skills", stages=["implementation"])
        conn.execute("SELECT tomsquad_approve_skill(%s, NULL, 'panel')", (held,))
    conn.commit()
    proposal = propose(conn, name="over-cap", body=document(
        "over-cap", audience="worker", stages=("implementation",),
        body="x" * 10000), audience="worker", slug="skills",
        stages=["implementation"])
    fits = propose(conn, name="fits", body=document(
        "fits", audience="worker", stages=("implementation",)),
        audience="worker", slug="other", stages=["implementation"])
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), f"/api/skills/proposals/{proposal}", cookie)
    assert status == 200
    assert data["validation"]["ok"] is True  # no validation refuses on size

    status, approved = _post(_port(panel),
                             f"/api/skills/proposals/{proposal}/approve", cookie, {})

    assert status == 200, approved
    assert approved["ok"] is True
    assert approved["skill"]
    warning = approved["warning"]
    assert warning is not None, approved
    assert warning["cap"] == skills.WORKER_SKILL_CAP_BYTES
    assert warning["stage"] == "implementation"
    assert warning["total"] > skills.WORKER_SKILL_CAP_BYTES
    assert str(skills.WORKER_SKILL_CAP_BYTES) in warning["detail"]
    # The row carries the sentence on its own, without its fields.
    assert warning["detail"].startswith("approving over-cap puts project")
    assert files_under(volume["root"]) == []  # a Worker skill writes no file
    assert conn.execute("SELECT count(*) FROM skills").fetchone()[0] == 3

    status, plain = _post(_port(panel), f"/api/skills/proposals/{fits}/approve",
                          cookie, {})
    assert status == 200, plain
    assert plain["warning"] is None


def test_the_proposals_tab_says_when_an_approval_would_cross_the_cap(panel, conn):
    make_project(conn, "skills")
    # `other` holds no skill, so a small proposal filed there fits it.
    make_project(conn, "other")
    for name, letter in (("held", "y"), ("also-held", "z")):
        held = propose(conn, name=name, body=document(
            name, audience="worker", stages=("implementation",),
            body=letter * (MAX_BODY_BYTES - held_document_overhead(name))),
            audience="worker", slug="skills", stages=["implementation"])
        conn.execute("SELECT tomsquad_approve_skill(%s, NULL, 'panel')", (held,))
    conn.commit()
    over = propose(conn, name="over-cap", body=document(
        "over-cap", audience="worker", stages=("implementation",),
        body="x" * 10000), audience="worker", slug="skills",
        stages=["implementation"])
    small = propose(conn, name="small", body=document(
        "small", audience="worker", stages=("implementation",)),
        audience="worker", slug="other", stages=["implementation"])
    planner = propose(conn, name="plan-first", body=document("plan-first"))
    cookie = _login(_port(panel))

    def detail(proposal):
        status, data = _get(_port(panel), f"/api/skills/proposals/{proposal}", cookie)
        assert status == 200, data
        return data["cap_warning"]

    warning = detail(over)
    assert warning is not None
    assert warning["cap"] == skills.WORKER_SKILL_CAP_BYTES
    assert warning["stage"] == "implementation"
    assert warning["project"] == "skills"
    assert warning["total"] > skills.WORKER_SKILL_CAP_BYTES
    # The briefing keeps the two that fit, whole, and drops one: the warning
    # says so before the human decides.
    assert warning["dropped"] == 1
    assert warning["detail"].startswith("approving over-cap would put project skills")
    assert detail(small) is None
    assert detail(planner) is None


def test_an_unknown_proposal_is_404(panel):
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), "/api/skills/proposals/987654", cookie)
    assert (status, data["ok"]) == (404, False)

    status, data = _post(_port(panel), "/api/skills/proposals/987654/approve",
                         cookie, {})
    assert (status, data["ok"]) == (404, False)


def test_the_suggestions_route_needs_a_known_project(panel):
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), "/api/skills/suggestions", cookie)
    assert (status, data["ok"]) == (400, False)

    status, data = _get(_port(panel), "/api/skills/suggestions?project=nope", cookie)
    assert (status, data["ok"]) == (404, False)


# --- reject, dismiss and reopen --------------------------------------------------


def test_a_reject_without_a_reason_is_400_and_with_one_it_suppresses(panel, conn):
    make_project(conn, "skills")
    suggestion = raise_suggestion(conn, slug="skills", signature="skills:gate_repeat:red:#")
    proposal = propose(conn, name="gate-first",
                       body=document("gate-first", audience="worker",
                                     stages=("implementation",)),
                       slug="skills", audience="worker", stages=["implementation"],
                       suggestion=suggestion)
    cookie = _login(_port(panel))

    for payload in ({}, {"reason": ""}, {"reason": "   "}):
        status, data = _post(_port(panel),
                             f"/api/skills/proposals/{proposal}/reject", cookie,
                             payload)
        assert (status, data["ok"]) == (400, False), payload

    status, data = _post(_port(panel), f"/api/skills/proposals/{proposal}/reject",
                         cookie, {"reason": "not a rule, a preference"})

    assert status == 200, data
    assert data == {"ok": True}
    state, reason, decided_by = conn.execute(
        "SELECT state, reason, decided_by FROM skill_proposals WHERE id = %s",
        (proposal,)).fetchone()
    assert (state, reason, decided_by) == ("rejected", "not a rule, a preference",
                                           "panel")
    suppressed = dict(conn.execute(
        "SELECT key, reason FROM skill_suppressions").fetchall())
    assert suppressed["skills:gate_repeat:red:#"] == "not a rule, a preference"
    assert suppressed["name:project:gate-first"] == "not a rule, a preference"
    assert conn.execute("SELECT count(*) FROM skill_versions").fetchone()[0] == 0


def test_a_dismissed_suggestion_needs_a_reason_and_a_reopen_lifts_it(panel, conn):
    make_project(conn, "skills")
    suggestion = raise_suggestion(conn, slug="skills", signature="skills:gate_repeat:red:#")
    cookie = _login(_port(panel))

    status, data = _post(_port(panel),
                         f"/api/skills/suggestions/{suggestion}/dismiss", cookie, {})
    assert (status, data["ok"]) == (400, False)

    status, data = _post(_port(panel),
                         f"/api/skills/suggestions/{suggestion}/dismiss", cookie,
                         {"reason": "we know"})
    assert (status, data) == (200, {"ok": True})
    assert conn.execute("SELECT state, reason FROM skill_suggestions WHERE id = %s",
                        (suggestion,)).fetchone() == ("dismissed", "we know")

    key = "name:project:gate-first"
    conn.execute("INSERT INTO skill_suppressions (key, reason, \"by\")"
                 " VALUES (%s, 'no', 'tommy')", (key,))
    conn.commit()

    status, data = _post(_port(panel), "/api/skills/reopen", cookie, {})
    assert (status, data["ok"]) == (400, False)

    status, data = _post(_port(panel), "/api/skills/reopen", cookie, {"key": key})
    assert (status, data) == (200, {"ok": True})
    assert conn.execute("SELECT count(*) FROM skill_suppressions WHERE key = %s",
                        (key,)).fetchone()[0] == 0

    status, data = _post(_port(panel), "/api/skills/reopen", cookie, {"key": key})
    assert (status, data["ok"]) == (409, False)


# --- the approved skills, retiring, and the volume -------------------------------


def test_the_skills_route_answers_every_key_the_contract_lists(panel, conn, volume):
    planner_body = document("planner-lesson")
    worker_body = document("worker-lesson", audience="worker",
                           stages=("test", "implementation"))
    planner = propose(conn, name="planner-lesson", body=planner_body)
    make_project(conn, "skills")
    worker = propose(conn, name="worker-lesson", body=worker_body, audience="worker",
                     slug="skills", stages=["test", "implementation"])
    cookie = _login(_port(panel))
    assert _post(_port(panel), f"/api/skills/proposals/{planner}/approve", cookie, {})[0] == 200
    assert _post(_port(panel), f"/api/skills/proposals/{worker}/approve", cookie, {})[0] == 200

    status, data = _get(_port(panel), "/api/skills", cookie)

    assert status == 200
    assert set(data) == {"skills"}
    rows = {row["name"]: row for row in data["skills"]}
    assert set(rows) == {"planner-lesson", "worker-lesson"}
    for row in rows.values():
        assert set(row) == SKILL_KEYS
        assert row["active"] is True
        assert row["current_version"] == 1
        assert row["retired_reason"] is None
        assert len(row["versions"]) == 1
        assert set(row["versions"][0]) == VERSION_KEYS
        assert row["versions"][0]["approved_by"] == "panel"
        assert_iso(row["versions"][0]["approved_at"])
    assert rows["planner-lesson"]["audience"] == "planner"
    assert rows["planner-lesson"]["project"] is None
    assert rows["planner-lesson"]["stages"] == []
    assert rows["worker-lesson"]["audience"] == "worker"
    assert rows["worker-lesson"]["project"] == "skills"
    assert rows["worker-lesson"]["stages"] == ["test", "implementation"]
    # Only the Planner skills are written to the volume TPH reads.
    assert files_under(volume["root"]) == ["planner-lesson/SKILL.md"]


def test_retiring_a_skill_removes_it_from_the_volume(panel, conn, volume):
    proposal = propose(conn, name="gate-first", body=document("gate-first"))
    cookie = _login(_port(panel))
    status, approved = _post(
        _port(panel), f"/api/skills/proposals/{proposal}/approve", cookie, {})
    assert status == 200, approved
    skill_id = approved["skill"]
    assert files_under(volume["root"]) == ["gate-first/SKILL.md"]

    status, data = _post(_port(panel), f"/api/skills/{skill_id}/retire", cookie, {})
    assert (status, data["ok"]) == (400, False)

    status, data = _post(_port(panel), f"/api/skills/{skill_id}/retire", cookie,
                         {"reason": "superseded by the binding rules"})

    assert (status, data) == (200, {"ok": True})
    assert files_under(volume["root"]) == []
    assert conn.execute("SELECT active, retired_reason FROM skills WHERE id = %s",
                        (skill_id,)).fetchone() == (False,
                                                    "superseded by the binding rules")

    status, data = _post(_port(panel), f"/api/skills/{skill_id}/retire", cookie,
                         {"reason": "again"})
    assert (status, data["ok"]) == (409, False)

    status, data = _post(_port(panel), "/api/skills/987654/retire", cookie,
                         {"reason": "unknown"})
    assert (status, data["ok"]) == (404, False)


def test_a_stray_entry_in_the_volume_is_gone_after_a_rebuild(panel, conn, volume):
    root = volume["root"]
    (root / "stray.md").write_text("not a skill\n", encoding="utf-8")
    (root / "old-skill").mkdir()
    (root / "old-skill" / "SKILL.md").write_text("stale\n", encoding="utf-8")
    (root / "old-skill" / "extra.txt").write_text("junk\n", encoding="utf-8")
    proposal = propose(conn, name="gate-first", body=document("gate-first"))
    cookie = _login(_port(panel))

    status, data = _post(_port(panel), f"/api/skills/proposals/{proposal}/approve",
                         cookie, {})

    assert status == 200, data
    assert files_under(root) == ["gate-first/SKILL.md"]
    assert entries(root) == ["gate-first"]


def test_the_panel_rebuilds_the_volume_when_it_starts(panel_env, volume, conn):
    """A restart republishes the approved skills and nothing else."""
    root = volume["root"]
    httpd, thread = start_panel()
    try:
        cookie = _login(_port(httpd))
        proposal = propose(conn, name="gate-first", body=document("gate-first"))
        status, _data = _post(_port(httpd),
                              f"/api/skills/proposals/{proposal}/approve",
                              cookie, {})
        assert status == 200
    finally:
        stop_panel(httpd, thread)
    # Something a previous version left behind, and the panel stopped.
    (root / "stray.md").write_text("not a skill\n", encoding="utf-8")
    (root / "gate-first" / "SKILL.md").write_text("tampered\n", encoding="utf-8")

    restarted, thread = start_panel()
    try:
        assert files_under(root) == ["gate-first/SKILL.md"]
        assert (root / "gate-first" / "SKILL.md").read_text(
            encoding="utf-8") == document("gate-first")
    finally:
        stop_panel(restarted, thread)


def test_the_volume_is_rebuilt_only_from_versions_whose_hash_matches(
        panel_env, volume, conn):
    """A body that does not hash to its recorded sha256 is never published."""
    root = volume["root"]
    skill_id = conn.execute(
        "INSERT INTO skills (audience, name, active, current_version)"
        " VALUES ('planner', 'corrupt', true, 1) RETURNING id").fetchone()[0]
    conn.execute(
        "INSERT INTO skill_versions (skill_id, version, body, sha256, approved_by)"
        " VALUES (%s, 1, %s, %s, 'panel')",
        (skill_id, document("corrupt"), "0" * 64))
    conn.commit()
    (root / "corrupt").mkdir()
    (root / "corrupt" / "SKILL.md").write_text("old bytes\n", encoding="utf-8")

    written = skills_volume.rebuild(conn, root)

    assert written == 0
    assert files_under(root) == []


def test_the_rebuild_reports_what_it_wrote(panel, panel_env, conn, volume):
    """The rebuild emits ``skills.volume_rebuilt`` with its count."""
    body = document("gate-first")
    proposal = propose(conn, name="gate-first", body=body)
    debuglog.configure_db(panel_env)
    cookie = _login(_port(panel))

    status, _data = _post(_port(panel), f"/api/skills/proposals/{proposal}/approve",
                         cookie, {})
    assert status == 200
    assert debuglog.flush(timeout=5.0) is True

    conn.rollback()
    payload = conn.execute(
        "SELECT payload FROM events WHERE component = 'panel'"
        " AND kind = 'skills.volume_rebuilt' ORDER BY id DESC LIMIT 1").fetchone()
    assert payload is not None, "the rebuild emitted no event"
    assert payload[0]["count"] == 1


# --- the routes' refusals and their honesty --------------------------------------


def test_every_skills_route_needs_a_session(panel):
    for method, path, payload in (
            ("GET", "/api/skills/suggestions?project=skills", None),
            ("GET", "/api/skills/proposals?project=skills", None),
            ("GET", "/api/skills/proposals/1", None),
            ("GET", "/api/skills", None),
            ("POST", "/api/skills/proposals/1/approve", {}),
            ("POST", "/api/skills/proposals/1/reject", {"reason": "no"}),
            ("POST", "/api/skills/1/retire", {"reason": "no"}),
            ("POST", "/api/skills/suggestions/1/dismiss", {"reason": "no"}),
            ("POST", "/api/skills/reopen", {"key": "x"}),
            ("POST", "/api/skills/suggest", {"task": 1, "note": ""})):
        status, data = _request(_port(panel), method, path, payload=payload)
        assert status == 401, path
        assert data == {"error": "authentication required"}


def test_a_state_changing_skills_route_needs_the_custom_header(panel):
    cookie = _login(_port(panel))

    for path, payload in (("/api/skills/proposals/1/approve", {}),
                          ("/api/skills/proposals/1/reject", {"reason": "no"}),
                          ("/api/skills/1/retire", {"reason": "no"}),
                          ("/api/skills/suggestions/1/dismiss", {"reason": "no"}),
                          ("/api/skills/reopen", {"key": "x"}),
                          ("/api/skills/suggest", {"task": 1, "note": ""})):
        status, data = _post(_port(panel), path, cookie, payload, csrf=False)
        assert status == 403, path
        assert data == {"error": "missing X-Requested-With"}


def test_the_skills_routes_make_no_outbound_request(panel, conn, monkeypatch):
    """The panel reads the queue and the filesystem, never a model (HARD RULES):
    with urllib and http.client unable to open anything, the routes still answer."""
    make_project(conn, "skills")
    proposal = propose(conn, name="gate-first", body=document("gate-first"))
    port = _port(panel)
    cookie = _login(port)

    def refuse(*args, **kwargs):
        raise AssertionError("a skill route made an outbound request")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(http.client, "HTTPConnection", refuse)
    monkeypatch.setattr(http.client, "HTTPSConnection", refuse)

    for path in ("/api/skills", f"/api/skills/proposals/{proposal}",
                 "/api/skills/suggestions?project=skills"):
        status, body = _raw_get(port, path, cookie)
        assert status == 200, path
        assert json.loads(body)


def test_the_view_draws_counted_evidence_as_counts_and_listed_evidence_as_ids():
    """The detector records how many attempts and Tasks a pattern covers —
    ``{"attempts": 3, "tasks": 2}`` — and the human's own suggestion lists which
    attempts. A number is a count and a list is ids: drawing the count ``2`` as
    the Task link ``#2`` names a Task the evidence never mentioned."""
    view = (ROOT / "planner_panel" / "public" / "view-skills.js").read_text(
        encoding="utf-8")
    block = view[view.index("function evidenceView(ev) {"):]
    block = block[:block.index("\n  }\n")]

    # Ids come from lists (and the one-id keys) only.
    assert "[].concat(ev.tasks || []" not in block
    assert "[].concat(ev.attempts || []" not in block
    assert "Array.isArray(many)" in block
    # A number is drawn as a count, in words, through the shared formatter.
    assert "typeof ev.attempts === 'number'" in block
    assert "typeof ev.tasks === 'number'" in block
    assert "fmt.plural(ev.attempts, 'attempt')" in block
    assert "fmt.plural(ev.tasks, 'Task')" in block
    # Still labelled, and still text: nothing here parses a string as HTML.
    assert "text: 'Evidence:'" in block
    assert "innerHTML" not in view


def test_a_missing_program_suggestion_says_what_the_owner_does_himself():
    """A program Workers kept calling and did not find is a suggestion of its
    own kind. There is no Skill to draft for it and accepting it installs
    nothing: the card says the owner adds the program to the project's overlay
    image himself, offers no request for the Planner, and its dismissal says
    that the program is not suggested again until the owner reopens it."""
    view = (ROOT / "planner_panel" / "public" / "view-skills.js").read_text(
        encoding="utf-8")
    kinds = view[view.index("const KIND = {"):]
    kinds = kinds[:kinds.index("};")]
    assert "missing_program: { label: 'Missing program'" in kinds

    card = view[view.index("suggestionCard(s) {"):]
    card = card[:card.index("\n    },\n")]
    assert "s.kind === 'missing_program'" in card
    assert "overlay image" in card
    assert "This suggestion installs nothing" in card
    assert "Accepting" not in card       # the card offers no accept action
    # A project on the base image has no overlay yet: the card says what to do.
    assert "worker_image is null" in card
    assert "FROM tomsquad-worker-base:1" in card
    # The Planner's request is offered for the kinds a Skill can come from only.
    assert "!missing && s.state === 'open'" in card or \
        "s.state === 'open' && !missing" in card

    dismiss = view[view.index("async dismiss(s) {"):]
    dismiss = dismiss[:dismiss.index("\n    },\n")]
    assert "until you reopen" in dismiss

    # The dismissal sends the owner to the Suppressed tab, which says why the
    # program's signature is there.
    suppressed = view[view.index("renderSuppressed() {"):]
    suppressed = suppressed[:suppressed.index("\n    },\n")]
    assert "Dismissing a missing-program suggestion keeps its signature here" in suppressed
    manual = (ROOT / "manual" / "index.html").read_text(encoding="utf-8")
    assert "the missing programs whose suggestion you dismissed" in manual

    evidence = view[view.index("function evidenceView(ev) {"):]
    evidence = evidence[:evidence.index("\n  }\n")]
    for key in ("'program'", "'task_ids'", "'flags'"):
        assert key in evidence, key
    assert "ev.program" in evidence and "ev.task_ids" in evidence


def test_the_suggestions_route_answers_a_missing_program_with_its_evidence(panel, conn):
    make_project(conn, "skills")
    task = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by)"
        " SELECT id, 't', 'true', 'tommy' FROM projects WHERE slug = 'skills'"
        " RETURNING id").fetchone()[0]
    conn.commit()
    evidence = {"program": "rg", "attempts": 3, "tasks": 2, "task_ids": [task]}
    suggestion = conn.execute(
        "SELECT tomsquad_raise_suggestion('skills', 'missing_program', %s, 'worker',"
        " 'project', %s::jsonb, 'builder')",
        (skill_detector.program_signature("skills", "rg"), json.dumps(evidence))
    ).fetchone()[0]
    conn.commit()
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), "/api/skills/suggestions?project=skills", cookie)

    assert status == 200, data
    row = next(s for s in data["suggestions"] if s["id"] == suggestion)
    assert row["kind"] == "missing_program"
    assert row["signature"] == "skills:missing_program:run:rg"
    assert row["evidence"] == evidence
