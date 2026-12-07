"""tests/test_pass_records.py — the pass's own facts in the queue.

A **Public-Source Pass** measures the
software with real work, and its lessons must be computed from the Queue's own
facts. Its sharpest rule — a case graded ``not-solved`` or ``regressed`` while
its own gates were green — reads a verdict no queue row held: ``tasks`` and
``attempts`` carry no pass, ``public_source.author`` recorded the Task only in
the evidence directory, and ``grade`` wrote the held-back verdict only to
``grade.json``.

The pass's own observations become queue facts as it makes them: one
insert-only row naming the pass, the case, the Task, and the grade and head SHA
when the pass computed them. ``detect`` then reads the queue and nothing else.

The store follows the shape ``0017_lessons.sql`` already uses: the table has no
INSERT, UPDATE or DELETE grant to any role, the one writer is a ``SECURITY
DEFINER`` function the builder's and the panel's roles may execute, and the
Planner may read. A record decides nothing: the last tests assert that
writing one changes no verdict, retry, Task state or draft status.

Everything here is offline, costs nothing and touches no model or network.
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import cases, debuglog, junit, public_source  # noqa: E402
from _support import events  # noqa: E402,F401

#: The case one integration test authors from: the shipped example manifest,
#: loaded rather than re-typed, so the row names a case the loader
#: accepts and the real Task.
CASE_SLUG = "example-case"
CASES = ROOT / "config" / "cases"

#: The table's columns, in their contracted order.
COLUMNS = ["id", "pass", "case_slug", "task_id", "grade", "head_sha", "created_at"]

#: The two facts a pass may not have computed yet: an authored Task has no grade
#: and no head SHA, and the grade is filled in once the pass grades it.
NULLABLE = {"grade", "head_sha"}

#: The function's own call shape, cast explicitly: an untyped literal would let
#: PostgreSQL answer "no such function" instead of the failure each test is about.
CALL = ("SELECT tomsquad_record_pass(%s::text, %s::text, %s::bigint,"
        " %s::text, %s::text)")

#: One head SHA, in the shape the pass reads from the pull request.
HEAD_SHA = "b" * 40

#: The plan the Planner files for the authored Task: three Stages, in the shape
#: ``stages.validate_plan`` accepts, so the queue's own function takes it.
PLAN_JSON = json.dumps([
    {"type": "test", "workers": [
        {"profile": "testwriter", "paths": ["tests/test_utils.py"]}]},
    {"type": "implementation", "workers": [
        {"profile": "implementer-small", "paths": ["src/click/utils.py"]}]},
    {"type": "report", "workers": [
        {"profile": "reporter", "paths": []}]},
])


def _columns(conn) -> list[str]:
    return [row[0] for row in conn.execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = 'public' AND table_name = 'pass_records'"
        " ORDER BY ordinal_position").fetchall()]


def _seed_task(conn, slug="pass-records-target") -> int:
    """One parked Task, in the shape the Planner files."""
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, 'a task', 'acceptance', 'planner', 'parked') RETURNING id",
        (project_id,)).fetchone()[0]
    conn.commit()
    return task_id


def _record(conn, *, task_id, pass_id="pass-1", case_slug=CASE_SLUG,
            grade=None, head_sha=None) -> int:
    return public_source.record_facts(
        conn, pass_id=pass_id, case={"slug": case_slug}, task={"id": task_id},
        grade=grade, head_sha=head_sha)


def _row(conn, task_id, pass_id="pass-1", case_slug=CASE_SLUG):
    return conn.execute(
        "SELECT pass, case_slug, task_id, grade, head_sha, created_at IS NOT NULL"
        " FROM pass_records WHERE pass = %s AND case_slug = %s AND task_id = %s",
        (pass_id, case_slug, task_id)).fetchone()


# --- the table ------------------------------------------------------------------


def test_the_table_has_exactly_the_contracted_columns(conn):
    assert _columns(conn) == COLUMNS


def test_only_the_grade_and_the_head_sha_may_be_null(conn):
    nullable = {row[0] for row in conn.execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = 'public' AND table_name = 'pass_records'"
        " AND is_nullable = 'YES'").fetchall()}
    assert nullable == NULLABLE


def test_the_task_is_a_foreign_key_to_the_queue(conn):
    """``task_id`` references ``tasks(id)``: a row names a Task that exists."""
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        conn.execute(CALL, ("p", "c", 999999, None, None))
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM pass_records").fetchone()[0] == 0


def test_one_row_per_pass_case_and_task(conn):
    task_id = _seed_task(conn)
    _record(conn, task_id=task_id)
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute(
            "INSERT INTO pass_records (pass, case_slug, task_id)"
            " VALUES ('pass-1', %s, %s)", (CASE_SLUG, task_id))
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM pass_records").fetchone()[0] == 1


# --- insert-only, enforced ------------------------------------------------------


def test_a_record_cannot_be_deleted_even_by_the_owner(conn):
    task_id = _seed_task(conn)
    _record(conn, task_id=task_id)
    with pytest.raises(psycopg.Error):
        conn.execute("DELETE FROM pass_records")
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM pass_records").fetchone()[0] == 1


def test_a_recorded_grade_cannot_be_rewritten_by_the_owner(conn):
    task_id = _seed_task(conn)
    _record(conn, task_id=task_id, grade="solved", head_sha=HEAD_SHA)
    with pytest.raises(psycopg.Error):
        conn.execute("UPDATE pass_records SET grade = 'regressed'")
    conn.rollback()
    assert _row(conn, task_id)[3] == "solved"


@pytest.mark.parametrize("role", ["tomsquad_builder", "tomsquad_panel",
                                  "tomsquad_planner"])
def test_no_role_may_update_or_delete_a_record(conn, role):
    task_id = _seed_task(conn)
    _record(conn, task_id=task_id)
    conn.execute(f"SET ROLE {role}")
    for statement in ("UPDATE pass_records SET grade = 'x'",
                      "DELETE FROM pass_records"):
        with pytest.raises(psycopg.Error):
            conn.execute(statement)
        conn.rollback()
        conn.execute(f"SET ROLE {role}")
    conn.execute("RESET ROLE")
    assert conn.execute("SELECT count(*) FROM pass_records").fetchone()[0] == 1


@pytest.mark.parametrize("role", ["tomsquad_builder", "tomsquad_panel",
                                  "tomsquad_planner"])
def test_no_role_may_insert_a_record_directly(conn, role):
    """The function is the one writer; the table itself is not writable."""
    task_id = _seed_task(conn)
    conn.execute(f"SET ROLE {role}")
    with pytest.raises(psycopg.Error):
        conn.execute(
            "INSERT INTO pass_records (pass, case_slug, task_id)"
            " VALUES ('p', 'c', %s)", (task_id,))
    conn.rollback()
    conn.execute("RESET ROLE")
    assert conn.execute("SELECT count(*) FROM pass_records").fetchone()[0] == 0


# --- the grants are what the contract says ---------------------------------------


def test_the_builder_and_the_panel_may_record_and_the_planner_may_only_read(conn):
    task_id = _seed_task(conn)
    for role in ("tomsquad_builder", "tomsquad_panel"):
        conn.execute(f"SET ROLE {role}")
        row_id = conn.execute(CALL, ("pass-1", CASE_SLUG, task_id, None, None)).fetchone()[0]
        conn.commit()
        assert row_id is not None
        assert conn.execute("SELECT count(*) FROM pass_records").fetchone()[0] >= 1
        conn.commit()
        conn.execute("RESET ROLE")

    conn.execute("SET ROLE tomsquad_planner")
    assert conn.execute("SELECT count(*) FROM pass_records").fetchone()[0] == 1
    conn.commit()
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(CALL, ("pass-1", CASE_SLUG, task_id, None, None))
    conn.rollback()
    conn.execute("RESET ROLE")


def test_execute_is_the_builders_and_the_panels_alone(conn):
    """``EXECUTE`` is revoked from ``PUBLIC`` and granted to the two roles."""
    signature = "tomsquad_record_pass(text,text,bigint,text,text)"
    for role, allowed in (("tomsquad_builder", True), ("tomsquad_panel", True),
                          ("tomsquad_planner", False)):
        granted = conn.execute(
            "SELECT has_function_privilege(%s, %s, 'EXECUTE')",
            (role, signature)).fetchone()[0]
        assert granted is allowed, role
    acl = conn.execute(
        "SELECT p.proacl FROM pg_proc p WHERE p.oid = to_regprocedure(%s)",
        (signature,)).fetchone()
    assert acl is not None, signature
    assert not any(entry.startswith("=X/") for entry in (acl[0] or [])), acl[0]


# --- the pass writes its own facts ----------------------------------------------


def test_record_facts_creates_one_row_and_a_second_call_returns_it(conn):
    task_id = _seed_task(conn)
    first = _record(conn, task_id=task_id)
    second = _record(conn, task_id=task_id)
    assert first == second
    assert conn.execute("SELECT count(*) FROM pass_records").fetchone()[0] == 1
    assert _row(conn, task_id) == ("pass-1", CASE_SLUG, task_id, None, None, True)


def test_a_grade_is_recorded_only_when_the_pass_computed_one(conn):
    task_id = _seed_task(conn)
    # The authored Task has no grade and no head yet.
    _record(conn, task_id=task_id)
    assert _row(conn, task_id)[3:5] == (None, None)
    # The grade, when the pass computes it, is filled in on the same row.
    row_id = _record(conn, task_id=task_id, grade="solved", head_sha=HEAD_SHA)
    assert row_id == conn.execute(
        "SELECT id FROM pass_records WHERE task_id = %s", (task_id,)).fetchone()[0]
    assert conn.execute("SELECT count(*) FROM pass_records").fetchone()[0] == 1
    assert _row(conn, task_id)[3:5] == ("solved", HEAD_SHA)


def test_a_recorded_grade_stands_against_a_later_one(conn):
    """Insert-only means the first recorded grade is never rewritten."""
    task_id = _seed_task(conn)
    _record(conn, task_id=task_id, grade="solved", head_sha=HEAD_SHA)
    _record(conn, task_id=task_id, grade="regressed", head_sha="c" * 40)
    assert _row(conn, task_id)[3:5] == ("solved", HEAD_SHA)


def test_record_facts_refuses_without_a_task(conn):
    with pytest.raises(public_source.PublicSourceRefused):
        public_source.record_facts(conn, pass_id="pass-1",
                                   case={"slug": CASE_SLUG}, task={})
    assert conn.execute("SELECT count(*) FROM pass_records").fetchone()[0] == 0


def test_author_records_the_task_it_authored(conn, tmp_path, monkeypatch):
    """``author`` records the Planner's Task, with no grade: the verdict comes later."""
    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.delenv("TMPDIR", raising=False)
    case = cases.load_case(CASES / "_example.yaml")
    owner, _, repo = case["repo"].partition("/")
    conn.execute("INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s)",
                 (CASE_SLUG, owner, repo))
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task(%s, 'a task', 'a body', %s,"
        " %s::jsonb, 0, 'planner')",
        (CASE_SLUG, case["test_command"], PLAN_JSON)).fetchone()[0]
    conn.commit()

    public_source.author(conn, case, prompt="a prompt for the Planner")

    assert _row(conn, task_id, pass_id=CASE_SLUG) == (
        CASE_SLUG, CASE_SLUG, task_id, None, None, True)


def _grade_case() -> dict:
    return {
        "slug": "acme-widget", "repo": "acme/widget",
        "clone_addr": "https://example.invalid/acme/widget.git",
        "base_commit": "a" * 40, "fix_commit": "b" * 40,
        "test_paths": ["tests/test_exact.py"],
        "test_command": "python3 -m pytest -q --junitxml=$TOMSQUAD_JUNIT tests",
        "issue": "config/cases/acme-widget/issue.md",
        "profiles": {"test": "testwriter", "implementation": "implementer-small",
                     "report": "reporter"},
        "mode": "historical",
    }


class _Checkout:
    """A clone that only has to hand a tree back: the held-back files are stubbed."""

    def export_tree(self, tree, ref):
        return tree


class _Forge:
    def get_pull(self, owner, repo, number):
        return {"number": number, "state": "open", "head": {"sha": HEAD_SHA}}


class _Deps:
    def __init__(self):
        self.forge = _Forge()
        self.forge_url = "http://forge.invalid"
        self.git_user = ""
        self.git_token = ""


def _xml(cases_: list[tuple[str, str]]) -> bytes:
    parts = []
    for name, kind in cases_:
        if kind:
            parts.append(f'<testcase classname="tests" name="{name}">'
                         f'<{kind} message="{kind}"/></testcase>')
        else:
            parts.append(f'<testcase classname="tests" name="{name}"/>')
    return ('<testsuite>' + "".join(parts) + "</testsuite>").encode()


def test_grade_records_the_verdict_and_the_head_it_computed(
        conn, tmp_path, monkeypatch):
    """``grade`` records the held-back verdict and the head SHA, on its own row."""
    case = _grade_case()
    conn.execute("INSERT INTO projects (slug, owner, repo) VALUES (%s, 'acme', 'widget')",
                 (case["slug"],))
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state,"
        " pr_number, branch) SELECT id, 't', 'a', 'planner', 'parked', 7, 'task/1'"
        " FROM projects WHERE slug = %s RETURNING id", (case["slug"],)).fetchone()[0]
    conn.commit()

    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.delenv("TMPDIR", raising=False)
    monkeypatch.setattr(public_source, "_clone_case",
                        lambda *args, **kwargs: _Checkout())
    monkeypatch.setattr(public_source.cases, "held_back",
                        lambda case, *, read_ref: {})

    def fake_run(tree, command, *, image, label):
        xml = (_xml([("test_smoke", ""), ("test_exact", "")]) if label == "head"
               else _xml([("test_smoke", ""), ("test_exact", "failure")]))
        return {"exit_code": 0, "junit": junit.parse(xml), "note": ""}

    monkeypatch.setattr(public_source, "_grade_run", fake_run)

    result = public_source.grade(conn, case, {"id": task_id, "pr_number": 7},
                                 deps=_Deps())

    assert result["verdict"] == "solved"
    assert _row(conn, task_id, pass_id=case["slug"], case_slug=case["slug"]) == (
        case["slug"], case["slug"], task_id, "solved", HEAD_SHA, True)
    evidence = json.loads(Path(result["evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["verdict"] == "solved", "the evidence file is still written"


# --- a record decides nothing ---------------------------------------------------


def test_recording_a_row_changes_no_task(conn):
    task_id = _seed_task(conn)
    before = conn.execute(
        "SELECT state, claim_epoch, failure_reason FROM tasks WHERE id = %s",
        (task_id,)).fetchone()
    _record(conn, task_id=task_id, grade="not-solved", head_sha=HEAD_SHA)
    after = conn.execute(
        "SELECT state, claim_epoch, failure_reason FROM tasks WHERE id = %s",
        (task_id,)).fetchone()
    assert after == before


def test_the_recorder_computes_no_verdict_of_its_own():
    """``record_facts`` records the pass's facts; it never decides anything."""
    tree = ast.parse((ROOT / "agentctl" / "public_source.py").read_text(encoding="utf-8"))
    function = next(node for node in ast.walk(tree)
                    if isinstance(node, ast.FunctionDef) and node.name == "record_facts")
    called = {node.func.attr for node in ast.walk(function)
              if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)}
    assert not called & {"transition", "settle", "push", "create_pull", "release",
                         "requeue", "cancel"}, called


# --- instrumentation ------------------------------------------------------------


def test_recording_a_pass_emits_an_event(conn, events):
    task_id = _seed_task(conn)
    _record(conn, task_id=task_id, grade="solved", head_sha=HEAD_SHA)
    recorded = [event for event in events
                if event[0] == "public.source" and event[1] == "public.source.recorded"]
    assert len(recorded) == 1
    fields = recorded[0][2]
    assert fields["pass_id"] == "pass-1"
    assert fields["case"] == CASE_SLUG
    assert fields["task"] == task_id
    assert fields["grade"] == "solved"
    assert debuglog.COMPONENTS["public.source"]
