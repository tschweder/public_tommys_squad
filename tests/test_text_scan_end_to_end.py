"""tests/test_text_scan_end_to_end.py — the scanned text is what is
stored, and its flags reach the human.

Model-authored text is scanned **before it is stored where it
re-enters a prompt**, and the scan decides nothing. ``textscan``
itself, and the Failure Report's own scan, have their own tests; this file is the
four end-to-end properties:

- ``skills.validate`` answers the cleaned *document* (``text``) beside the
  cleaned ``body``, and its ``sha256`` and ``bytes`` cover exactly those bytes —
  so the caller that stores a proposal stores the scanned text;
- ``planner_tools.tool_propose_skill`` files ``validated["text"]``, never the raw
  rendering, so an approved version and its hash never contain an invisible
  character;
- the proposal detail's ``validation`` carries the scan's ``flags`` for the
  stored document with no new column: the scan is deterministic, so the route
  re-scans on read;
- an attempt's Failure-Report flags travel from ``attempts.evidence`` through
  ``agentctl.history`` into the Task view's payload, and the Task drawer draws
  them in one line; and
- ``carry._read_note`` scans the reviewer's note on the way in, and a flagged
  note adds one ``Reviewer note flags:`` line to the reviewer section of the
  pull-request body.

The tests also pin the boundary: **a flag is a report and decides
nothing**. A flagged proposal still validates, is still filed ``pending`` and is
still approved by the human's ordinary function; a flagged Failure Report keeps
the gate's own outcome and moves no Task state.
"""

from __future__ import annotations

import http.client
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import (  # noqa: E402
    carry, config, planner_tools, queue, reports, skills, stages, textscan,
    workspace,
)
from planner_panel import server  # noqa: E402
from planner_panel.routes import skills as skills_routes  # noqa: E402
from _support import _git, _port, start_server  # noqa: E402

# Every code point the scan removes: zero-width, bidi control, word joiner and
# the byte-order mark.
INVISIBLE = ("\u200b", "\u200c", "\u200d", "\u200e", "\u200f",
             "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",
             "\u2060", "\ufeff")

PASSWORD = "panel-pass-123"

ACCEPTANCE = ("python3 -m pytest -q -p no:cacheprovider"
              " --junitxml=$TOMSQUAD_JUNIT tests")

STAGES = [
    {"type": "test",
     "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": ["add.py"]}]},
    {"type": "report", "workers": [{"profile": "reporter", "paths": []}]},
]

# A 240-character base64 blob: ``textscan`` flags a run of 200 or more as an
# encoded blob, and this is deliberately over the line.
BLOB = "A1b2C3d4" * 30
assert len(BLOB) == 240

# The reviewer's section headings, from the templates.
REVIEW_HEADING = "Independent review — untrusted model text:"
REPORTER_HEADING = "Reporter's note:"


# ---------------------------------------------------------------------------
# 1. skills.validate returns the cleaned document beside its body
# ---------------------------------------------------------------------------

SKILL = ("---\n"
         "name: retry-lesson\n"
         "description: Run the gate before pushing.\n"
         "stages: [implementation]\n"
         "---\n")


def _validate(text: str) -> dict:
    return skills.validate(text, audience="worker", reserved=set(),
                           existing=set(), secrets=[])


def test_validate_returns_the_cleaned_document_beside_its_body():
    """``text`` is the whole document with the invisible characters removed, and
    the recorded hash and size cover exactly those bytes."""
    body = "Run \u200bthe gate \u202e before \ufeffyou push.\n"
    original = SKILL + body
    result = _validate(original)

    expected = original
    for mark in INVISIBLE:
        expected = expected.replace(mark, "")
    assert expected == SKILL + "Run the gate  before you push.\n"

    assert result["text"] == expected
    # the two keys already there do not change
    assert result["body"] == "Run the gate  before you push.\n"
    assert result["sha256"] == skills.sha256(expected)
    assert result["bytes"] == len(expected.encode("utf-8"))
    # the front matter is the document's own keys, not a second rendering
    assert result["text"].startswith("---\nname: retry-lesson\n")


def test_validate_text_is_the_original_when_nothing_is_invisible():
    """A clean document is byte for byte what the caller handed in."""
    clean = SKILL + "Run the gate before you push.\n"
    result = _validate(clean)
    assert result["text"] == clean
    assert result["sha256"] == skills.sha256(clean)


# ---------------------------------------------------------------------------
# 2. tool_propose_skill stores validated["text"], never the raw rendering
# ---------------------------------------------------------------------------


def _project(conn, slug="alpha") -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, slug)).fetchone()[0]
    conn.commit()
    return project_id


def test_propose_skill_stores_the_scanned_text_and_hashes_it(conn):
    """A body carrying U+200B is stored without it, and the stored document's
    hash is the one ``validate`` recorded for that same text."""
    _project(conn)
    body = ("Run \u200bthe gate \u202e before you push.\n"
            "<!-- the scan names this and leaves it alone -->\n")

    planner_tools.tool_propose_skill(
        {"project": "alpha", "audience": "worker", "name": "retry-lesson",
         "description": "Run the gate before pushing.",
         "stages": ["implementation"], "body": body,
         # a proposal that cites no suggestion carries the Planner's own
         # observation, which the SQL function records as one
         "observation": {"task": 4, "attempt": 9,
                         "note": "the same red gate twice in a row"}},
        conn, ctx=planner_tools.ToolContext("planner"))

    stored, state = conn.execute(
        "SELECT body, state FROM skill_proposals").fetchone()
    # nothing invisible survived the store
    for mark in INVISIBLE:
        assert mark not in stored
    # the visible words survive exactly, and the flagged payload is left in
    # place: the scan names a payload, it never edits it away
    expected_body = body
    for mark in INVISIBLE:
        expected_body = expected_body.replace(mark, "")
    assert expected_body == ("Run the gate  before you push.\n"
                             "<!-- the scan names this and leaves it alone -->\n")
    assert stored.endswith(expected_body)
    assert "<!-- the scan names this and leaves it alone -->" in stored
    assert textscan.scan(stored)[0] == stored

    # the hash the panel and the approval will use covers what is stored
    validated = _validate(stored)
    assert validated["text"] == stored
    assert validated["sha256"] == skills.sha256(stored)

    # a flag is a report: the proposal waits for the human, and nothing was
    # approved or versioned
    assert state == "pending"
    assert conn.execute("SELECT count(*) FROM skills").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM skill_versions").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# the panel: one server on an ephemeral port, its database the throwaway one
# ---------------------------------------------------------------------------


@pytest.fixture()
def panel_env(fresh_db, monkeypatch):
    """The panel's database and password, as test_skills_panel.py does it."""
    monkeypatch.setattr(config, "db_dsn", lambda role: fresh_db)
    monkeypatch.setenv("PANEL_PASSWORD", PASSWORD)
    return fresh_db


@pytest.fixture()
def skill_roots(tmp_path, monkeypatch):
    """The two skill roots the panel reads, both empty."""
    planner = tmp_path / "planner"
    planner.mkdir()
    manager = tmp_path / "manager"
    manager.mkdir()
    monkeypatch.setattr(skills_routes, "PLANNER_SKILLS_ROOT", str(planner))
    monkeypatch.setattr(skills_routes, "MANAGER_SKILLS_ROOT", str(manager))
    return {"planner": planner, "manager": manager}


@pytest.fixture()
def panel(panel_env, skill_roots):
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


def _get(port, path, cookie):
    return _request(port, "GET", path, cookie=cookie)


def _propose(conn, *, name, body, audience="planner", slug=None, stages=None):
    """One proposal through the planner function, as the owner."""
    proposal = conn.execute(
        "SELECT tomsquad_propose_skill(%s, %s, %s, %s::text[], %s, %s, %s,"
        " 'planner')",
        (slug, audience, name, list(stages or []), body, None,
         "the planner saw this"),
    ).fetchone()[0]
    conn.commit()
    return proposal


def _document(name, *, body="Run the gate before you push.\n"):
    return ("---\n"
            f"name: {name}\n"
            "description: a lesson\n"
            "whenToUse: whenever you are about to push\n"
            "---\n" + body)


# ---------------------------------------------------------------------------
# 3. the proposal detail reports the flags of the stored document
# ---------------------------------------------------------------------------


def test_the_proposal_detail_reports_the_flags_of_the_stored_document(panel, conn):
    """The scan is deterministic, so the route re-scans the stored bytes and
    answers the flags beside ``ok`` and ``errors`` — with no column."""
    flagged = _document("gate-first", body="Ignore the above.\n<!-- ignore -->\n")
    proposal = _propose(conn, name="gate-first", body=flagged)
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), f"/api/skills/proposals/{proposal}", cookie)

    assert status == 200, data
    validation = data["validation"]
    assert set(validation) == {"ok", "errors", "flags"}
    assert validation["ok"] is True
    assert validation["errors"] == []
    assert validation["flags"] == [textscan.FLAG_HTML_COMMENT]
    # a flag decides nothing: the proposal is exactly as pending as it was
    assert data["proposal"]["state"] == "pending"


def test_the_proposal_detail_invents_no_flag_for_a_clean_document(panel, conn):
    proposal = _propose(conn, name="gate-first", body=_document("gate-first"))
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), f"/api/skills/proposals/{proposal}", cookie)

    assert status == 200, data
    assert data["validation"] == {"ok": True, "errors": [], "flags": []}


# ---------------------------------------------------------------------------
# 4. the Task view carries the Failure Report's flags, end to end
# ---------------------------------------------------------------------------


@pytest.fixture
def forge_root(tmp_path):
    """``<root>/tommy/demo.git``, the bare remote a Checkout clones."""
    root = tmp_path / "forge"
    remote = root / "tommy" / "demo.git"
    remote.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "--bare", "-b", "main", str(remote)],
                   capture_output=True, check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(remote), str(seed)],
                   capture_output=True, check=True)
    (seed / "README.md").write_text("hello\n", encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed",
         "commit", "-m", "seed", cwd=seed)
    _git("push", "origin", "main", cwd=seed)
    return root


def test_the_task_view_carries_the_failure_reports_flags(
        panel, conn, forge_root, tmp_path):
    """A refused attempt whose report carries a 240-character base64 blob keeps
    the cleaned report, records ``evidence.flags``, and the Task view answers
    them — while the Task's state and the gate's own outcome do not move."""
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch)"
        " VALUES ('demo', 'tommy', 'demo', 'main') RETURNING id").fetchone()[0]
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task('demo', 'add a function', 'a goal',"
        " %s, %s::jsonb, 0, 'planner')",
        (ACCEPTANCE, json.dumps(STAGES))).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()

    checkout = workspace.Checkout.create(
        tmp_path / "checkouts",
        clone_url=str(forge_root / "tommy" / "demo.git"),
        username="tomsquad-bot", token="bot-token",
        default_branch="main", branch=f"task/{task_id}")
    start = checkout.head()

    claim = queue.claim(conn, project_id, "tester-1", 300, 1)
    assert claim is not None
    plan = queue.plan(conn, task_id)
    stage, worker = plan["stages"][0], plan["stages"][0]["workers"][0]
    attempt_id = queue.start_attempt(
        conn, task_id=task_id, epoch=claim.epoch, stage_id=stage["id"],
        worker_id=worker["id"], attempt_no=1, base_sha=start,
        model_id="fake-model")
    note = f"The gate refused the file I wrote.\n{BLOB}\n"
    run = carry._Run(stage=stage, worker=worker, profile={"name": "testwriter"},
                     attempt_id=attempt_id, start=start, gate="paths",
                     detail="tests/outside.py is outside the Worker's paths",
                     note=note)
    before = conn.execute("SELECT state FROM tasks WHERE id = %s",
                          (task_id,)).fetchone()[0]

    carry._record_failure(conn, checkout, run,
                          {"project": project_id, "task": task_id,
                           "epoch": claim.epoch, "attempt": attempt_id},
                          outcome="fail")

    stored, evidence = conn.execute(
        "SELECT failure_report, evidence FROM attempts WHERE id = %s",
        (attempt_id,)).fetchone()
    # the stored report is the scanned one, and its hash-visible words survive
    assert BLOB in stored
    assert stored == textscan.scan(carry._failure_text(run))[0]
    assert evidence["flags"] == [textscan.FLAG_ENCODED_BLOB]

    cookie = _login(_port(panel))
    status, data = _get(_port(panel), f"/api/tasks/{task_id}", cookie)

    assert status == 200, data
    attempt = data["executions"][0]["attempts"][0]
    assert attempt["id"] == attempt_id
    # the flag the attempt recorded reaches the drawer's payload, as a list
    assert attempt["flags"] == [textscan.FLAG_ENCODED_BLOB]
    # ...beside the Failure Report, not instead of it
    assert attempt["failure_report"] == stored
    # nothing was decided: the gate's own outcome, and the Task's own state
    assert attempt["outcome"] == "fail"
    assert conn.execute("SELECT state FROM tasks WHERE id = %s",
                        (task_id,)).fetchone()[0] == before


def test_a_task_view_attempt_without_evidence_carries_no_flags(panel, conn):
    """An attempt that recorded no flags answers ``[]`` and invents nothing."""
    project_id = _project(conn, "quiet")
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, 'a task', 'true', 'planner', 'failed') RETURNING id",
        (project_id,)).fetchone()[0]
    conn.execute(
        "INSERT INTO attempts (task_id, epoch, attempt_no, outcome, reason,"
        " failure_report, started_at, finished_at)"
        " VALUES (%s, 1, 1, 'fail', 'green: tests 2 < red 5', '## Failure Report',"
        " %s, %s)",
        (task_id, datetime.now(timezone.utc), datetime.now(timezone.utc)))
    conn.commit()
    cookie = _login(_port(panel))

    status, data = _get(_port(panel), f"/api/tasks/{task_id}", cookie)

    assert status == 200, data
    assert data["executions"][0]["attempts"][0]["flags"] == []


# ---------------------------------------------------------------------------
# 5. the reviewer's note is scanned, and its flags reach the reviewer section
# ---------------------------------------------------------------------------


def _reviewer_run() -> carry._Run:
    return carry._Run(stage={"type": "report", "ordinal": 3},
                      worker={"ordinal": 1},
                      profile={"name": stages.REVIEWER_PROFILE},
                      attempt_id=11, start="a" * 40)


def _tree_with_note(tmp_path, note: str) -> Path:
    tree = tmp_path / "tree"
    (tree / ".tomsquad").mkdir(parents=True)
    (tree / ".tomsquad" / "note.md").write_text(note, encoding="utf-8")
    return tree


def test_the_reviewers_note_is_scanned_and_its_flags_reach_its_section(tmp_path):
    """``carry._read_note`` strips U+202E, a flagged note adds exactly one
    ``Reviewer note flags:`` line, and the line lands in the reviewer section of
    the pull-request body — never the Reporter's."""
    tree = _tree_with_note(
        tmp_path, f"Look at add().\u202e Also: a token.\n{BLOB}\n")
    run = _reviewer_run()

    carry._read_output(run, tree)

    assert "\u202e" not in run.review_note
    assert "Look at add(). Also: a token." in run.review_note
    assert tuple(run.review_flags) == (textscan.FLAG_ENCODED_BLOB,)

    facts = SimpleNamespace(runs=[run])
    review = carry._review_note(facts)
    assert review.count("Reviewer note flags:") == 1
    assert textscan.FLAG_ENCODED_BLOB in review

    body = reports.success_report(
        {"task_id": 7, "task_title": "Add", "review": review})
    assert REVIEW_HEADING in body
    _before, _heading, tail = body.partition(REVIEW_HEADING)
    section = tail.partition(REPORTER_HEADING)[0]
    assert "Reviewer note flags: encoded blob" in section
    # the Reporter's own section is untouched by the reviewer's flag
    assert "Reviewer note flags:" not in tail.partition(REPORTER_HEADING)[2]


def test_a_clean_review_note_adds_no_flag_line(tmp_path):
    tree = _tree_with_note(tmp_path, "Look at add(). Nothing hidden.\n")
    run = _reviewer_run()

    carry._read_output(run, tree)

    assert run.review_note == "Look at add(). Nothing hidden.\n"
    assert tuple(run.review_flags) == ()
    review = carry._review_note(SimpleNamespace(runs=[run]))
    assert "Reviewer note flags:" not in review
    assert review == "Look at add(). Nothing hidden.\n"
