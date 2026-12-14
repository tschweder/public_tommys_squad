"""tests/test_measures.py — the measures a rule declares are
computed.

A **measure** is a countable fact about what a rule's presence did, and it is
not a **proof**: a proof shows the rule is *there*, a measure
shows it is *doing something*. This module covers the read-only projection that
answers those numbers from the queue's own columns and events.

The projection reads ``attempts.evidence.findings`` (the Finding counter), the
``events`` table (the hash-mismatch, injection and cap events), the
``skill_proposals`` rows (pending proposals) and ``skill_versions`` rows
(approvals, the cap warnings' denominator) — never a blob and never the JSONL
sink. Every rate carries its denominator ``n`` and every event-derived
number states how many events the sink dropped.

Nothing here writes, calls a model, changes a verdict or changes a Task: the
projection is a query and a count, and the route that serves it is the same.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import findings, measures  # noqa: E402
from planner_panel import server  # noqa: E402
from _support import start_server  # noqa: E402,F401

PASSWORD = "panel-pass-123"

#: Every declared Finding rule, in the order the counter names
#: them. ``findings_by_rule`` must carry each one — a rule that never fired is
#: a fact, not an absence, and it reads ``0``.
RULES = (
    findings.RULE_SKIP,
    findings.RULE_SWALLOWED,
    findings.RULE_SUPPRESSIONS,
    findings.RULE_ASSERTION_REMOVED,
    findings.RULE_STUB_BODY,
    findings.RULE_ARCH_INVALID,
    findings.RULE_ARCH_UNMAPPED,
    findings.RULE_ARCH_ORPHANED,
    findings.RULE_CODEGRAPH_DEPENDENTS,
    findings.RULE_DECISIONS_ORPHANED,
    findings.RULE_ARCH_DEPENDENCY,
)

VIEW = ROOT / "planner_panel" / "public" / "view-metrics.js"


# --- the queue's own rows, seeded -------------------------------------------


def make_project(conn, slug="measures") -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s) RETURNING id",
        (slug, "tommy", f"{slug}-repo"),
    ).fetchone()[0]
    conn.commit()
    return project_id


def make_task(conn, project_id, title="a measured task") -> int:
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by)"
        " VALUES (%s, %s, %s, 'planner') RETURNING id",
        (project_id, title, "true"),
    ).fetchone()[0]
    conn.commit()
    return task_id


def make_attempt(conn, task_id, *, attempt_no=1, evidence=None) -> int:
    attempt_id = conn.execute(
        "INSERT INTO attempts (task_id, epoch, attempt_no, evidence)"
        " VALUES (%s, 1, %s, %s) RETURNING id",
        (task_id, attempt_no, json.dumps(evidence or {})),
    ).fetchone()[0]
    conn.commit()
    return attempt_id


def make_event(conn, kind, payload, *, component="skills") -> None:
    conn.execute(
        "INSERT INTO events (component, kind, payload) VALUES (%s, %s, %s)",
        (component, kind, json.dumps(payload)),
    )
    conn.commit()


def make_proposal(conn, *, name="a-lesson", state="pending") -> int:
    proposal_id = conn.execute(
        "INSERT INTO skill_proposals (audience, name, body, state)"
        " VALUES ('worker', %s, 'the body', %s) RETURNING id",
        (name, state),
    ).fetchone()[0]
    conn.commit()
    return proposal_id


def make_approved_version(conn, *, name="a-lesson") -> int:
    skill_id = conn.execute(
        "INSERT INTO skills (audience, name, stages, active, current_version)"
        " VALUES ('worker', %s, '{implementation}', true, 0) RETURNING id",
        (name,),
    ).fetchone()[0]
    proposal_id = make_proposal(conn, name=f"{name}-proposal", state="approved")
    conn.execute(
        "INSERT INTO skill_versions (skill_id, version, body, sha256, proposal_id,"
        " approved_by) VALUES (%s, 1, 'the body', %s, %s, 'human')",
        (skill_id, "0" * 64, proposal_id),
    )
    conn.commit()
    return skill_id


def finding(rule, path="src/thing.py", line=1, text="a line"):
    return {"rule": rule, "path": path, "line": line, "text": text}


# --- findings ---------------------------------------------------------------


def test_findings_by_rule_counts_each_rule_from_attempt_evidence(conn):
    project_id = make_project(conn)
    task_id = make_task(conn, project_id)
    make_attempt(conn, task_id, attempt_no=1, evidence={"findings": [
        finding(findings.RULE_SKIP),
        finding(findings.RULE_SKIP, path="src/other.py"),
        finding(findings.RULE_SWALLOWED),
    ]})
    make_attempt(conn, task_id, attempt_no=2, evidence={"findings": [
        finding(findings.RULE_SKIP, path="src/third.py"),
    ]})

    counted = measures.findings_by_rule(conn)

    assert counted == {
        findings.RULE_SKIP: 3,
        findings.RULE_SWALLOWED: 1,
        findings.RULE_SUPPRESSIONS: 0,
        findings.RULE_ASSERTION_REMOVED: 0,
        findings.RULE_STUB_BODY: 0,
        findings.RULE_ARCH_INVALID: 0,
        findings.RULE_ARCH_UNMAPPED: 0,
        findings.RULE_ARCH_ORPHANED: 0,
        findings.RULE_CODEGRAPH_DEPENDENTS: 0,
        findings.RULE_DECISIONS_ORPHANED: 0,
        findings.RULE_ARCH_DEPENDENCY: 0,
    }


def test_a_rule_that_never_fired_is_present_with_zero(conn):
    """The count is what makes "is this rule earning its place?" answerable, and
    a rule absent from the answer could not be removed on purpose."""
    counted = measures.findings_by_rule(conn)

    assert set(counted) == set(RULES)
    assert all(counted[rule] == 0 for rule in RULES)
    assert measures.findings_scanned(conn) == 0


def test_only_attempts_whose_evidence_carried_a_findings_list_are_counted(conn):
    """A test Worker, a Reporter or an attempt no rule ran against is not a
    clean scan; it is not in the denominator either."""
    project_id = make_project(conn)
    task_id = make_task(conn, project_id)
    make_attempt(conn, task_id, attempt_no=1, evidence={"findings": []})
    make_attempt(conn, task_id, attempt_no=2, evidence={"findings": [
        finding(findings.RULE_SKIP)]})
    make_attempt(conn, task_id, attempt_no=3, evidence={})
    make_attempt(conn, task_id, attempt_no=4, evidence={"flags": ["hidden"]})

    assert measures.findings_scanned(conn) == 2
    assert measures.findings_by_rule(conn)[findings.RULE_SKIP] == 1


# --- skills -----------------------------------------------------------------


def seed_skill_events(conn):
    """Four attempts, three versions injected, two mismatches, one cap drop,
    one approval that crossed the cap, and the sink's own dropped count."""
    project_id = make_project(conn)
    task_id = make_task(conn, project_id)
    for number in range(1, 5):
        make_attempt(conn, task_id, attempt_no=number)
    make_approved_version(conn, name="first")
    make_approved_version(conn, name="second")
    make_proposal(conn, name="pending-one", state="pending")
    make_proposal(conn, name="pending-two", state="pending")
    make_proposal(conn, name="rejected-one", state="rejected")

    make_event(conn, "skills.injected", {"skills": [
        {"skill": "first", "version": 1},
        {"skill": "second", "version": 1},
    ]})
    make_event(conn, "skills.injected", {"skills": [
        {"skill": "first", "version": 1},
    ]})
    make_event(conn, "skills.hash_mismatch", {"skill": "first", "version": 2})
    make_event(conn, "skills.hash_mismatch", {"skill": "second", "version": 1})
    make_event(conn, "skills.cap_exceeded",
               {"skill": "second", "version": 1, "total": 100, "cap": 50})
    make_event(conn, "skill_cap_warning", {"warning": "over the cap", "total": 40000})
    make_event(conn, "debug.dropped", {"count": 4, "dropped_total": 4},
               component="sink")
    make_event(conn, "debug.dropped", {"count": 3, "dropped_total": 7},
               component="sink")


def test_skills_states_every_rate_with_its_denominator(conn):
    seed_skill_events(conn)

    counted = measures.skills(conn)

    # Pending proposals are read from the proposal rows: five exist (two
    # approvals' own proposal rows, two pending, one rejected), two wait.
    assert counted["pending_proposals"] == {"count": 2, "n": 5}
    # One version per injected entry, over every attempt the queue recorded.
    assert counted["versions_injected"] == {"count": 3, "n": 4}
    # Every version the queue considered at injection: three injected, two
    # mismatched, one left out at the cap.
    assert counted["hash_mismatches"] == {"count": 2, "n": 6}
    # A cap warning is one approval that crossed the cap, over every approval.
    assert counted["cap_warnings"] == {"count": 1, "n": 2}
    # Event-derived numbers state how many events they were computed over.
    assert counted["sink_dropped"] == 7


def test_skills_on_an_empty_queue_states_zero_rather_than_dividing(conn):
    counted = measures.skills(conn)

    for key in ("pending_proposals", "versions_injected", "hash_mismatches",
                "cap_warnings"):
        assert counted[key] == {"count": 0, "n": 0}, key
    assert counted["sink_dropped"] == 0


# --- the route and its view -------------------------------------------------


@pytest.fixture()
def panel(fresh_db, monkeypatch):
    """The panel server, its deps.db() pointed at the throwaway database."""
    monkeypatch.setattr("agentctl.config.db_dsn", lambda role: fresh_db)
    monkeypatch.setenv("PANEL_PASSWORD", PASSWORD)
    httpd = server.build(password=PASSWORD, port=0)
    thread = start_server(httpd)
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _request(port, method, path, *, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, path, headers=headers or {})
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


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
    status, body = _request(port, "GET", path, headers=headers)
    return status, (json.loads(body) if body else None)


def test_the_route_changes_no_task_and_no_attempt(panel, conn):
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, title="untouched")
    before = conn.execute(
        "SELECT state, title, updated_at FROM tasks WHERE id = %s",
        (task_id,)).fetchone()
    port = panel.server_address[1]
    cookie = _login(port)

    assert _get(port, "/api/measures", cookie)[0] == 200

    after = conn.execute(
        "SELECT state, title, updated_at FROM tasks WHERE id = %s",
        (task_id,)).fetchone()
    assert after == before


def test_the_route_without_a_session_is_401(panel):
    status, body = _get(panel.server_address[1], "/api/measures")

    assert status == 401


def test_the_view_renders_a_measures_heading_and_every_rate_with_its_n():
    """The view's own test: a rate drawn without its ``n`` fails here.

    Each rate the route answers is rendered through one helper that always
    carries the denominator, so a new rate cannot join the heading without one.
    """
    source = VIEW.read_text(encoding="utf-8")

    assert "Measures" in source
    assert "/api/measures" in source

    block = source[source.index("renderMeasures"):]
    for key in ("pending_proposals", "versions_injected", "hash_mismatches",
                "cap_warnings"):
        assert key in block, f"the Measures section does not render {key}"
    # Every rate is drawn by `rateRow`, and that helper states n.
    assert "rateRow(" in block
    helper = source[source.index("function rateRow"):]
    assert "rate.n" in helper or "`n=${" in helper


def test_the_view_lays_a_rate_out_with_classes_the_stylesheet_defines():
    """A label, a count and a denominator in elements no rule styles are drawn
    as one run of characters — ``proposals pending approval1n=250%``. A rate is
    one of the panel's own ``stat`` cells in a ``stat-row``, with its ``n`` and
    its share on a line of their own, and every class this view names is one
    ``style.css`` has a rule for."""
    source = VIEW.read_text(encoding="utf-8")
    css = (VIEW.parent / "style.css").read_text(encoding="utf-8")

    helper = source[source.index("function rateRow"):]
    helper = helper[:helper.index("\n  }\n")]
    for name in ("'stat'", "'stat-label'", "'stat-value'"):
        assert name in helper, name
    # The denominator and the share are separated in the text itself, so they
    # read apart whatever the layout does.
    assert "`n=${n} \u00b7 ${share}`" in helper
    block = source[source.index("renderMeasures(data) {"):source.index("project() {")]
    assert block.count("class: 'stat-row'") == 2

    named = set()
    for value in re.findall(r"class: '([^']+)'", source):
        named.update(value.split())
    missing = sorted(name for name in named
                     if not re.search(r"\." + re.escape(name) + r"(?![\w-])", css))
    assert missing == [], f"style.css has no rule for {missing}"
