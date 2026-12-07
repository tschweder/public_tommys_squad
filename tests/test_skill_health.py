"""tests/test_skill_health.py — skill exposure tracking and health.

Skills are measured: the attempt record answers whether a
skill earns its place: for each approved skill version the panel shows the
gate pass rate of the attempts that carried it against the rate of attempts on
the same project and Stage type that named no version of that skill, over a
trailing window, and marks a version whose rate is falling. The numbers come
from the queue's own attempt rows; nothing is written, no model is called, and
nothing acts on them — a retirement is still the human's act.

This suite proves the comparison, not just the arithmetic:

- a version carried by attempts that passed more often than their baseline is
  not declining, and a version that fell behind its baseline is;
- the baseline is attempts on the **same project and Stage type**, and a
  different project or a different Stage type is not in it;
- an attempt naming another version of the same skill is not a baseline
  attempt ("name no version of this skill");
- a version whose sample is too small is not called declining, and the route
  serves ``null`` for it (``/api/skills`` with its ``health`` block);
- ``health`` reads and writes nothing: no table changes and no skill is
  retired, and it makes no outbound request;
- the measurement is emitted as ``skills.health``.
"""

from __future__ import annotations

import http.client
import json
import sys
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import debuglog, skill_health, skills  # noqa: E402
from planner_panel import app  # noqa: E402
from planner_panel.routes import Deps  # noqa: E402
from planner_panel.routes import skills as skills_routes  # noqa: E402
from _support import _reset_sink  # noqa: E402,F401

# The five keys of the health block the contract names, and the keys of one
# version and one skill in the /api/skills answer: exactly these.
HEALTH_KEYS = {"with_rate", "without_rate", "with_n", "without_n", "declining"}
VERSION_KEYS = {"version", "sha256", "approved_by", "approved_at", "body",
                "health"}
SKILL_KEYS = {"id", "audience", "project", "name", "stages", "active",
              "current_version", "retired_reason", "versions"}

HELPER = "gate-first"
VERSION = 1

# Every table the health read must leave untouched.
READ_ONLY_TABLES = ("attempts", "skills", "skill_versions", "skill_proposals",
                    "skill_suggestions", "skill_suppressions")


# --- a pristine sink per test ----------------------------------------------------


# --- seeding the queue -----------------------------------------------------------


def make_project(conn, slug="health") -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s)"
        " RETURNING id", (slug, "tommy", f"{slug}-repo")).fetchone()[0]
    conn.commit()
    return project_id


def make_task(conn, project_id, *, state="failed", title="a task") -> int:
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, %s, 'true', 'planner', %s) RETURNING id",
        (project_id, title, state)).fetchone()[0]
    conn.commit()
    return task_id


def make_stage(conn, task_id, stage_type, *, ordinal=1) -> int:
    stage_id = conn.execute(
        "INSERT INTO task_stages (task_id, ordinal, type) VALUES (%s, %s, %s)"
        " RETURNING id", (task_id, ordinal, stage_type)).fetchone()[0]
    conn.commit()
    return stage_id


def make_attempt(conn, task_id, stage_id, *, outcome="pass", carried=None,
                 epoch=1, attempt_no=1) -> int:
    """One attempt, as the Scheduler writes it: ``skills`` is the version it carried."""
    entries = [] if carried is None else [
        {"skill": carried[0], "version": carried[1]}]
    attempt_id = conn.execute(
        "INSERT INTO attempts (task_id, epoch, stage_id, attempt_no, outcome,"
        " skills, started_at, finished_at)"
        " VALUES (%s, %s, %s, %s, %s, %s, now(), now()) RETURNING id",
        (task_id, epoch, stage_id, attempt_no, outcome, Jsonb(entries)),
    ).fetchone()[0]
    conn.commit()
    return attempt_id


def seed(conn, task_id, stage_id, *, n, outcome, carried=None, epoch=1,
         start=1) -> list[int]:
    """``n`` attempts with one outcome, numbered from ``start``."""
    return [make_attempt(conn, task_id, stage_id, outcome=outcome,
                         carried=carried, epoch=epoch, attempt_no=start + offset)
            for offset in range(n)]


def make_skill(conn, *, name=HELPER, project_id=None, version=VERSION,
               active=True, audience="worker",
               stages=("implementation",)) -> int:
    """An approved skill with versions ``1..version``, as the approval function writes."""
    skill_id = conn.execute(
        "INSERT INTO skills (audience, project_id, name, stages, active,"
        " current_version) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        (audience, project_id, name, list(stages), active, version)).fetchone()[0]
    for number in range(1, version + 1):
        body = (f"---\nname: {name}\ndescription: a lesson\n---\n"
                f"Version {number} of the lesson.\n")
        conn.execute(
            "INSERT INTO skill_versions (skill_id, version, body, sha256,"
            " approved_by) VALUES (%s, %s, %s, %s, 'panel')",
            (skill_id, number, body, skills.sha256(body)))
    conn.commit()
    return skill_id


def one(conn, *, entry=0):
    """The measured entry for one approved version."""
    measured = skill_health.health(conn)
    assert len(measured) > entry, f"only {len(measured)} version(s) measured"
    return measured[entry]


# --- the comparison ---------------------------------------------------


def test_a_helping_version_reads_a_higher_rate_than_its_baseline(conn):
    project = make_project(conn)
    task = make_task(conn, project)
    stage = make_stage(conn, task, "implementation")
    make_skill(conn, project_id=project)
    seed(conn, task, stage, n=4, outcome="pass", carried=(HELPER, VERSION))
    seed(conn, task, stage, n=1, outcome="fail", carried=(HELPER, VERSION),
         start=5)
    seed(conn, task, stage, n=2, outcome="pass", start=6)
    seed(conn, task, stage, n=3, outcome="fail", start=8)

    entry = one(conn)

    assert entry["skill_id"] > 0
    assert entry["version"] == VERSION
    assert (entry["with_n"], entry["without_n"]) == (5, 5)
    assert entry["with_rate"] == 0.8
    assert entry["without_rate"] == 0.4
    assert entry["declining"] is False


def test_a_version_behind_its_baseline_is_declining(conn):
    project = make_project(conn)
    task = make_task(conn, project)
    stage = make_stage(conn, task, "implementation")
    make_skill(conn, project_id=project)
    seed(conn, task, stage, n=1, outcome="pass", carried=(HELPER, VERSION))
    seed(conn, task, stage, n=4, outcome="fail", carried=(HELPER, VERSION),
         start=2)
    seed(conn, task, stage, n=5, outcome="pass", start=6)

    entry = one(conn)

    assert (entry["with_rate"], entry["without_rate"]) == (0.2, 1.0)
    assert entry["declining"] is True


def test_the_baseline_is_the_same_project_and_stage_type_only(conn):
    """Another project's attempts and another Stage type's are not the
    comparison: the rate is controlled for both."""
    project = make_project(conn, "health")
    other_project = make_project(conn, "other")
    task = make_task(conn, project)
    implementation = make_stage(conn, task, "implementation")
    test_stage = make_stage(conn, task, "test", ordinal=2)
    other_task = make_task(conn, other_project, title="another project's task")
    other_stage = make_stage(conn, other_task, "implementation")
    make_skill(conn, name="scoped", project_id=project,
               stages=("implementation", "test"))

    seed(conn, task, implementation, n=5, outcome="pass",
         carried=("scoped", VERSION))
    seed(conn, task, implementation, n=2, outcome="pass", start=6)
    seed(conn, task, implementation, n=3, outcome="fail", start=8)
    seed(conn, task, test_stage, n=5, outcome="pass")   # another Stage type
    seed(conn, other_task, other_stage, n=5, outcome="pass")  # another project

    entry = one(conn)

    assert (entry["with_n"], entry["without_n"]) == (5, 5)
    assert entry["with_rate"] == 1.0
    assert entry["without_rate"] == 0.4
    assert entry["declining"] is False


def test_an_attempt_naming_another_version_is_not_a_baseline_attempt(conn):
    """"name no version of this skill": a version of the same skill is not
    part of the comparison, whichever number it carries."""
    project = make_project(conn)
    task = make_task(conn, project)
    stage = make_stage(conn, task, "implementation")
    make_skill(conn, name="pair", project_id=project, version=2)
    seed(conn, task, stage, n=5, outcome="fail", carried=("pair", 1))
    seed(conn, task, stage, n=5, outcome="pass", carried=("pair", 2), start=6)

    first, second = skill_health.health(conn)

    assert (first["version"], second["version"]) == (1, 2)
    for entry in (first, second):
        assert entry["without_n"] == 0
        assert entry["without_rate"] is None
        assert entry["declining"] is False


def test_a_running_attempt_has_no_verdict_and_an_infra_error_is_not_a_pass(conn):
    """The pass rate is over attempts that have a verdict: an attempt still
    running is not evidence it failed, and an infrastructure failure is a
    concluded attempt that did not pass."""
    project = make_project(conn)
    task = make_task(conn, project)
    stage = make_stage(conn, task, "implementation")
    make_skill(conn, project_id=project)
    seed(conn, task, stage, n=4, outcome="pass", carried=(HELPER, VERSION))
    seed(conn, task, stage, n=1, outcome="fail", carried=(HELPER, VERSION),
         start=5)
    seed(conn, task, stage, n=1, outcome="infra_error",
         carried=(HELPER, VERSION), start=6)
    seed(conn, task, stage, n=3, outcome="running", carried=(HELPER, VERSION),
         start=7)
    seed(conn, task, stage, n=5, outcome="pass", start=10)

    entry = one(conn)

    assert entry["with_n"] == 6            # the running attempts are not scored
    assert entry["with_rate"] == 4 / 6     # and the infra error is not a pass
    assert entry["without_n"] == 5


def test_a_thin_sample_is_measured_but_not_called_declining(conn):
    """Fewer than five samples on either side is not a verdict: the numbers
    are still reported with their sizes, and ``declining`` is false."""
    project = make_project(conn)
    task = make_task(conn, project)
    stage = make_stage(conn, task, "implementation")
    make_skill(conn, project_id=project)
    seed(conn, task, stage, n=1, outcome="pass", carried=(HELPER, VERSION))
    seed(conn, task, stage, n=1, outcome="fail", carried=(HELPER, VERSION),
         start=2)
    seed(conn, task, stage, n=5, outcome="pass", start=3)

    entry = one(conn)

    assert entry["with_n"] == 2
    assert entry["with_rate"] == 0.5
    assert entry["declining"] is False


# --- nothing acts on a number (HARD RULES) ---------------------------------------


def _counts(conn) -> dict[str, int]:
    return {table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in READ_ONLY_TABLES}


def test_health_writes_nothing_and_retires_nothing(conn):
    """Health is evidence for the human: a declining version is a
    number in an answer, never a retirement and never a write."""
    project = make_project(conn)
    task = make_task(conn, project)
    stage = make_stage(conn, task, "implementation")
    skill_id = make_skill(conn, project_id=project)
    seed(conn, task, stage, n=5, outcome="fail", carried=(HELPER, VERSION))
    seed(conn, task, stage, n=5, outcome="pass", start=6)
    before = _counts(conn)

    entry = one(conn)

    assert entry["declining"] is True
    assert _counts(conn) == before
    assert conn.execute(
        "SELECT active, retired_by, retired_reason FROM skills WHERE id = %s",
        (skill_id,)).fetchone() == (True, None, None)
    assert conn.execute("SELECT count(*) FROM skill_proposals").fetchone()[0] == 0


def test_health_makes_no_outbound_request(conn, monkeypatch):
    """The numbers come from the queue's own rows and spend no tokens: with
    urllib and http.client unable to open anything, health still answers."""
    project = make_project(conn)
    task = make_task(conn, project)
    stage = make_stage(conn, task, "implementation")
    make_skill(conn, project_id=project)
    seed(conn, task, stage, n=5, outcome="pass", carried=(HELPER, VERSION))

    def refuse(*args, **kwargs):
        raise AssertionError("skill health made an outbound request")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(http.client, "HTTPConnection", refuse)
    monkeypatch.setattr(http.client, "HTTPSConnection", refuse)

    entry = one(conn)

    assert entry["with_n"] == 5


def test_health_reports_what_it_measured(conn, fresh_db):
    """One ``skills.health`` event carries the measurement's own counts."""
    debuglog.configure_db(fresh_db)
    project = make_project(conn)
    task = make_task(conn, project)
    stage = make_stage(conn, task, "implementation")
    make_skill(conn, project_id=project)
    seed(conn, task, stage, n=5, outcome="pass", carried=(HELPER, VERSION))
    seed(conn, task, stage, n=5, outcome="pass", start=6)

    skill_health.health(conn)
    assert debuglog.flush(timeout=5.0) is True

    conn.rollback()
    row = conn.execute(
        "SELECT payload FROM events WHERE component = 'skills'"
        " AND kind = 'skills.health' ORDER BY id DESC LIMIT 1").fetchone()
    assert row is not None, "health emitted no event"
    payload = row[0]
    assert payload["window_days"] == 30
    assert payload["versions"] == 1
    assert payload["compared"] == 1
    assert payload["declining"] == 0


# --- the route (Panel views, /api/skills with the health block) -----------------


@contextmanager
def _db(connection):
    """``deps.db()`` around the test's own connection, as the panel's is."""
    yield connection


def _router(connection, tmp_path, monkeypatch):
    """The skills routes on a router, with the Planner volume root absent so
    ``register``'s rebuild is a no-op."""
    monkeypatch.setattr(skills_routes, "PLANNER_SKILLS_ROOT",
                        str(tmp_path / "no-volume"))
    router = app.Router()
    skills_routes.register(router, Deps(db=lambda: _db(connection)))
    return router


def _skills(router):
    response = router.dispatch(app.Request(method="GET", path="/api/skills",
                                           session="health-test"))
    assert response.status == 200, response.body
    return json.loads(response.body)


def test_the_route_serves_the_comparison_for_a_measured_version(
        conn, tmp_path, monkeypatch):
    project = make_project(conn)
    task = make_task(conn, project)
    stage = make_stage(conn, task, "implementation")
    make_skill(conn, project_id=project)
    seed(conn, task, stage, n=1, outcome="pass", carried=(HELPER, VERSION))
    seed(conn, task, stage, n=4, outcome="fail", carried=(HELPER, VERSION),
         start=2)
    seed(conn, task, stage, n=5, outcome="pass", start=6)

    data = _skills(_router(conn, tmp_path, monkeypatch))

    assert set(data) == {"skills"}
    (skill,) = data["skills"]
    assert set(skill) == SKILL_KEYS
    (version,) = skill["versions"]
    assert set(version) == VERSION_KEYS
    assert version["health"] == {"with_rate": 0.2, "without_rate": 1.0,
                                 "with_n": 5, "without_n": 5,
                                 "declining": True}


def test_the_route_serves_null_when_the_sample_is_too_small(
        conn, tmp_path, monkeypatch):
    project = make_project(conn)
    task = make_task(conn, project)
    stage = make_stage(conn, task, "implementation")
    make_skill(conn, project_id=project)
    seed(conn, task, stage, n=1, outcome="fail", carried=(HELPER, VERSION))
    seed(conn, task, stage, n=5, outcome="pass", start=2)

    data = _skills(_router(conn, tmp_path, monkeypatch))

    (version,) = data["skills"][0]["versions"]
    assert version["health"] is None


def test_a_version_nothing_carried_has_no_health(conn, tmp_path, monkeypatch):
    """A skill nothing has carried has no comparison to show: ``null``, not a
    rate invented from the baseline alone."""
    make_skill(conn, name="carried-never")

    data = _skills(_router(conn, tmp_path, monkeypatch))

    (version,) = data["skills"][0]["versions"]
    assert version["health"] is None
