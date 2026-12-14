"""tests/test_architecture_default_branch.py — the model before the first Task.

The Planner's ``architecture`` tool reads the project's latest Architecture
Snapshot, and until now a snapshot was taken only when a Task was claimed: a
project's planning — when the model matters most — saw "no Architecture
Snapshot yet". The builder now records one at the default branch's head the
way it reads the Decision Record there (``outline_refresh._record_due``): in
the same pass, from the same export, at most once per head. The row belongs to
no Task (migration ``0062``).

The model and its parse are the bmd-bruecke run's
(``tests/fixtures/architecture_dependency``); the structurizr service is
replaced by that recorded parse, so nothing here reaches a service.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from agentctl import (  # noqa: E402
    architecture, builder, db, decision_store, outline_refresh, planner_tools,
)

FIXTURE = ROOT / "tests" / "fixtures" / "architecture_dependency"
WORKSPACE = "docs/architecture/workspace.dsl"
HEAD_ONE, HEAD_TWO = "d" * 40, "e" * 40


@pytest.fixture(autouse=True)
def _no_remembered_heads():
    outline_refresh._attempted.clear()
    yield
    outline_refresh._attempted.clear()


@pytest.fixture()
def parsed(monkeypatch):
    """The service's seam: the run's recorded parse, and every text it was given."""
    texts = []
    graph = json.loads((FIXTURE / "snapshot.json").read_text(encoding="utf-8"))["graph"]

    def parse(text, client):
        texts.append(text)
        return architecture.Graph.from_json(graph)

    monkeypatch.setattr(architecture, "parse", parse)
    return texts


def make_project(conn, *, enabled=True, record=None, slug="bmd") -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, architecture_enabled,"
        " architecture_path, decisions_path)"
        " VALUES (%s, 'tommy', %s, %s, %s, %s) RETURNING id",
        (slug, f"{slug}-repo", enabled, WORKSPACE if enabled else None,
         record)).fetchone()[0]
    conn.commit()
    return project_id


def builder_project(project_id: int, slug="bmd"):
    return builder.Project(id=project_id, slug=slug, owner="tommy",
                           repo=f"{slug}-repo", default_branch="main",
                           concurrency_limit=1, worker_image=None,
                           protected_paths=())


def exporting(extra=None):
    """``export``'s seam: the run's tree, counted per call."""
    calls = []

    def export(project, commit, work):
        calls.append(commit)
        tree = Path(work) / "tree"
        shutil.copytree(FIXTURE / "squad", tree)
        for path, text in (extra or {}).items():
            (tree / path).write_text(text, encoding="utf-8")
        return tree

    export.calls = calls
    return export


def snapshots(conn, project_id) -> list:
    conn.rollback()
    rows = conn.execute(
        "SELECT task_id, epoch, commit_sha, status, dsl_sha256, graph"
        " FROM architecture_snapshots WHERE project_id = %s ORDER BY id",
        (project_id,)).fetchall()
    conn.commit()
    return rows


def ask(conn, **args) -> str:
    answer = planner_tools.tool_architecture(
        {"project": "bmd", **args}, conn,
        ctx=planner_tools.ToolContext(actor="planner", profile="planner"))
    return answer["content"][0]["text"]


# --- the row ------------------------------------------------------------------


def test_the_schema_lets_a_snapshot_belong_to_no_task(conn):
    assert db.EXPECTED_SCHEMA_VERSION >= 64
    nullable = dict(conn.execute(
        "SELECT column_name, is_nullable FROM information_schema.columns"
        " WHERE table_name = 'architecture_snapshots'"
        " AND column_name IN ('task_id', 'epoch')").fetchall())
    conn.commit()
    assert nullable == {"task_id": "YES", "epoch": "YES"}


def test_a_snapshot_names_a_task_and_its_epoch_together_or_neither(conn):
    project_id = make_project(conn)
    with pytest.raises(Exception):
        conn.execute(
            "INSERT INTO architecture_snapshots (project_id, task_id, epoch,"
            " commit_sha, status) VALUES (%s, NULL, 3, %s, 'absent')",
            (project_id, HEAD_ONE))
    conn.rollback()


def test_a_new_head_records_the_model_before_any_task(
        conn, monkeypatch, tmp_path, parsed):
    project_id = make_project(conn)
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
    conn.commit()
    assert "has no Architecture Snapshot yet" in ask(conn)

    export = exporting()
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export", export)

    outline_refresh.refresh(conn, builder_project(project_id), tmp_path)

    (task, epoch, commit, status, sha, graph), = snapshots(conn, project_id)
    assert (task, epoch, commit, status) == (None, None, HEAD_ONE, "valid")
    dsl = (FIXTURE / "squad" / WORKSPACE).read_text(encoding="utf-8")
    assert parsed == [dsl]
    assert sha == json.loads((FIXTURE / "snapshot.json").read_text())["dsl_sha256"]
    assert len(graph["elements"]) == 16
    assert export.calls == [HEAD_ONE]

    answer = ask(conn)
    assert f"status valid, commit {HEAD_ONE}" in answer
    assert "Kommandozeile" in answer and "Prüfung" in answer
    covering = ask(conn, path="bmdbruecke/lesen/textpdf.py")
    assert "PDF-Leser" in covering


def test_the_same_head_is_read_once(conn, monkeypatch, tmp_path, parsed):
    project_id = make_project(conn)
    export = exporting()
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export", export)

    outline_refresh.refresh(conn, builder_project(project_id), tmp_path)
    outline_refresh._attempted.clear()      # even a restart reads nothing again
    outline_refresh.refresh(conn, builder_project(project_id), tmp_path)

    assert len(snapshots(conn, project_id)) == 1
    assert export.calls == [HEAD_ONE]
    assert len(parsed) == 1


def test_a_new_head_records_a_new_snapshot(conn, monkeypatch, tmp_path, parsed):
    project_id = make_project(conn)
    heads = iter([HEAD_ONE, HEAD_TWO])
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: next(heads))
    monkeypatch.setattr(outline_refresh, "export", exporting())

    outline_refresh.refresh(conn, builder_project(project_id), tmp_path)
    outline_refresh.refresh(conn, builder_project(project_id), tmp_path)

    assert [row[2] for row in snapshots(conn, project_id)] == [HEAD_ONE, HEAD_TWO]


def test_a_head_a_claim_already_snapshotted_is_not_read_again(
        conn, monkeypatch, tmp_path, parsed):
    project_id = make_project(conn)
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by)"
        " VALUES (%s, 't', 'true', 'planner') RETURNING id", (project_id,)).fetchone()[0]
    conn.execute(
        "INSERT INTO architecture_snapshots (project_id, task_id, epoch, commit_sha,"
        " status) VALUES (%s, %s, 1, %s, 'unavailable')",
        (project_id, task_id, HEAD_ONE))
    conn.execute(
        "INSERT INTO project_outlines (project_id, commit_sha, body, bytes)"
        " VALUES (%s, %s, '{}', 0)", (project_id, HEAD_ONE))
    conn.commit()
    export = exporting()
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export", export)

    outline_refresh.refresh(conn, builder_project(project_id), tmp_path)

    assert export.calls == []
    assert len(snapshots(conn, project_id)) == 1


def test_a_project_that_did_not_opt_in_records_nothing(
        conn, monkeypatch, tmp_path, parsed):
    project_id = make_project(conn, enabled=False)
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export", exporting())

    outline_refresh.refresh(conn, builder_project(project_id), tmp_path)

    assert snapshots(conn, project_id) == []
    assert parsed == []


def test_opting_in_at_a_recorded_head_reads_the_model_then(
        conn, monkeypatch, tmp_path, parsed):
    """The outline is already there; the opt-in alone makes the head due again."""
    project_id = make_project(conn, enabled=False)
    export = exporting()
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export", export)
    outline_refresh.refresh(conn, builder_project(project_id), tmp_path)

    conn.execute("UPDATE projects SET architecture_enabled = true,"
                 " architecture_path = %s WHERE id = %s", (WORKSPACE, project_id))
    conn.commit()
    outline_refresh.refresh(conn, builder_project(project_id), tmp_path)

    assert [row[3] for row in snapshots(conn, project_id)] == ["valid"]
    assert export.calls == [HEAD_ONE, HEAD_ONE]


def test_a_missing_model_is_recorded_as_absent(conn, monkeypatch, tmp_path, parsed):
    project_id = make_project(conn)

    def export(project, commit, work):
        tree = Path(work) / "tree"
        shutil.copytree(FIXTURE / "squad", tree)
        (tree / WORKSPACE).unlink()
        return tree

    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export", export)

    outline_refresh.refresh(conn, builder_project(project_id), tmp_path)

    assert [row[3] for row in snapshots(conn, project_id)] == ["absent"]
    assert "the latest is absent" in ask(conn)


def test_the_record_the_outline_and_the_model_share_one_export(
        conn, monkeypatch, tmp_path, parsed):
    project_id = make_project(conn, record="DECISIONS.md")
    export = exporting({"DECISIONS.md": "# Decisions\n"})
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export", export)

    outline_refresh.refresh(conn, builder_project(project_id), tmp_path)

    assert export.calls == [HEAD_ONE]
    assert [row[2] for row in snapshots(conn, project_id)] == [HEAD_ONE]
    assert decision_store.latest(conn, project_id)["commit"] == HEAD_ONE
    conn.rollback()
    assert conn.execute("SELECT commit_sha FROM project_outlines WHERE project_id = %s",
                        (project_id,)).fetchall() == [(HEAD_ONE,)]


def test_a_failing_model_read_holds_back_neither_outline_nor_record(
        conn, monkeypatch, tmp_path):
    """The service is down: the snapshot says so, and the outline is stored."""
    project_id = make_project(conn)

    def parse(text, client):
        raise architecture.ArchitectureUnavailable("unreachable", "no route")

    monkeypatch.setattr(architecture, "parse", parse)
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export", exporting())

    row = outline_refresh.refresh(conn, builder_project(project_id), tmp_path)

    assert isinstance(row, int)
    assert [r[3] for r in snapshots(conn, project_id)] == ["unavailable"]
