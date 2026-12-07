"""tests/test_pdocs.py — documentation units and stamps.

A documentation unit is a Markdown file whose front matter declares the paths
it covers and carries the stamp of their contents, so staleness is a function
of a tree: reproducible, history-free and one byte sensitive. The module
under test reads a
tree and returns text — it never runs Git and never calls a model.

The project side is the opt-in: `load_project` validates a `docs` section and
`sync_projects` copies it into the `projects` table, so a project that has not
opted in gets nothing written into its repository.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import db, pdocs, projects  # noqa: E402


# --- helpers -------------------------------------------------------------------


def _write(root: Path, rel: str, text: str) -> Path:
    """One file under ``root``, its parents made."""
    path = Path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


BODY = "# A module\n\nIt does a thing.\n"


def _unit_text(covers=("src/a.py",), stamp="", status="fresh",
               stale_since="null", body=BODY) -> str:
    """A unit's text, with the four front matter keys in their fixed order."""
    lines = ["---", "covers:"]
    lines += [f"  - {cover}" for cover in covers]
    lines += [f"stamp: {stamp}", f"status: {status}",
              f"stale_since: {stale_since}", "---"]
    return "\n".join(lines) + "\n" + body


PROJECT = """slug: tsq
owner: tsq-org
repo: tsq-target
default_branch: main
concurrency_limit: 1
worker_image: null
protected_paths: []
"""


def _project_file(tmp_path, text=PROJECT, name="tsq.yaml") -> Path:
    return _write(tmp_path, name, text)


# --- the stamp ------------------------------------------------------------------


def test_the_stamp_does_not_depend_on_the_order_of_files(tmp_path):
    tree = tmp_path / "tree"
    _write(tree, "src/a.py", "a = 1\n")
    _write(tree, "src/b.py", "b = 2\n")
    assert pdocs.stamp(tree, ["src/a.py", "src/b.py"]) == \
        pdocs.stamp(tree, ["src/b.py", "src/a.py"])

    # ... nor on the order the files reached the disk.
    other = tmp_path / "other"
    _write(other, "src/b.py", "b = 2\n")
    _write(other, "src/a.py", "a = 1\n")
    assert pdocs.stamp(tree, ["src/**"]) == pdocs.stamp(other, ["src/**"])


def test_the_stamp_is_the_sha256_of_the_sorted_lines(tmp_path):
    tree = tmp_path / "tree"
    _write(tree, "src/a.py", "a = 1\n")
    digest = hashlib.sha256(b"a = 1\n").hexdigest()
    line = f"src/a.py\0{digest}\n"
    assert pdocs.stamp(tree, ["src/a.py"]) == \
        hashlib.sha256(line.encode("utf-8")).hexdigest()


def test_one_byte_of_a_covered_file_changes_the_stamp(tmp_path):
    tree = tmp_path / "tree"
    _write(tree, "src/a.py", "a = 1\n")
    before = pdocs.stamp(tree, ["src/a.py"])
    _write(tree, "src/a.py", "a = 2\n")
    assert pdocs.stamp(tree, ["src/a.py"]) != before


def test_uncovered_files_and_git_are_ignored(tmp_path):
    tree = tmp_path / "tree"
    _write(tree, "src/a.py", "a = 1\n")
    _write(tree, ".git/config", "[core]\n\trepositoryformatversion = 0\n")
    _write(tree, "src/b.py", "b = 2\n")
    _write(tree, "README.md", "not covered\n")
    other = tmp_path / "other"
    _write(other, "src/a.py", "a = 1\n")
    assert pdocs.stamp(tree, ["src/a.py"]) == pdocs.stamp(other, ["src/a.py"])


def test_the_covers_globs_are_the_gates_globs(tmp_path):
    tree = tmp_path / "tree"
    _write(tree, "a.py", "a = 1\n")
    _write(tree, "src/nested/b.py", "b = 2\n")
    # `**/a.py` also matches the root-level file, and a directory pattern
    # ending in "/" is a prefix — gates.matches' two conveniences.
    assert pdocs.stamp(tree, ["**/a.py"]) == pdocs.stamp(tree, ["a.py"])
    assert pdocs.stamp(tree, ["src/"]) == pdocs.stamp(tree, ["src/nested/b.py"])
    assert pdocs.stamp(tree, ["src/"]) != pdocs.stamp(tree, ["a.py"])


def test_no_covers_covers_nothing(tmp_path):
    tree = tmp_path / "tree"
    _write(tree, "src/a.py", "a = 1\n")
    empty = hashlib.sha256(b"").hexdigest()
    assert pdocs.stamp(tree, []) == empty
    assert pdocs.stamp(tree, None) == empty


# --- units ----------------------------------------------------------------------


def test_load_unit_reads_the_front_matter_and_the_body():
    text = _unit_text(covers=("src/a.py", "src/**"), stamp="abc",
                      status="stale", stale_since="7")
    unit = pdocs.load_unit(text)
    assert unit.covers == ("src/a.py", "src/**")
    assert unit.stamp == "abc"
    assert unit.status == "stale"
    assert unit.stale_since == 7
    assert unit.body == BODY


def test_a_file_without_covers_is_not_a_unit():
    assert pdocs.load_unit("# Just prose\n") is None
    assert pdocs.load_unit("---\nstatus: fresh\n---\nbody\n") is None
    assert pdocs.load_unit("---\ncovers: []\n---\nbody\n") is None
    assert pdocs.load_unit("---\ncovers: not a list\n---\nbody\n") is None


def test_a_unit_without_a_stamp_is_stale(tmp_path):
    tree = tmp_path / "tree"
    _write(tree, "src/a.py", "a = 1\n")
    for stamp in ("", "null", "0" * 64):
        unit = pdocs.load_unit(_unit_text(stamp=stamp))
        assert pdocs.is_stale(tree, unit) is True


def test_a_unit_carrying_the_stamp_of_its_covered_files_is_fresh(tmp_path):
    tree = tmp_path / "tree"
    _write(tree, "src/a.py", "a = 1\n")
    unit = pdocs.load_unit(_unit_text(stamp=pdocs.stamp(tree, ["src/a.py"])))
    assert pdocs.is_stale(tree, unit) is False
    _write(tree, "src/a.py", "a = 2\n")   # one byte of a covered file
    assert pdocs.is_stale(tree, unit) is True


def test_units_reads_every_unit_under_the_docs_directory(tmp_path):
    tree = tmp_path / "tree"
    _write(tree, "docs/a.md", _unit_text(covers=("src/a.py",)))
    _write(tree, "docs/sub/b.md", _unit_text(covers=("src/b.py",)))
    _write(tree, "docs/plain.md", "# no front matter\n")
    _write(tree, "docs/changes/7.md", _unit_text(covers=("src/a.py",)))
    _write(tree, "src/c.md", _unit_text())          # outside docs_dir
    found = pdocs.units(tree, "docs")
    assert sorted(found) == ["docs/a.md", "docs/sub/b.md"]
    assert found["docs/a.md"].covers == ("src/a.py",)


def test_a_tree_without_a_docs_directory_has_no_units(tmp_path):
    _write(tmp_path, "src/a.py", "a = 1\n")
    assert pdocs.units(tmp_path, "docs") == {}


# --- rendering and marking ------------------------------------------------------


def test_render_unit_writes_the_keys_in_order_then_the_body():
    unit = pdocs.Unit(covers=("src/a.py", "src/b.py"), stamp="abc",
                      status="stale", stale_since=7, body=BODY)
    text = pdocs.render_unit(unit)
    assert pdocs.load_unit(text) == unit
    assert text.endswith(BODY)
    front = text.partition("---\n")[2].partition("\n---")[0]
    keys = [line.split(":")[0].strip() for line in front.splitlines()
            if line.strip() and not line.strip().startswith("-")]
    assert keys == ["covers", "stamp", "status", "stale_since"]


def test_mark_stale_changes_only_the_status_and_the_task():
    text = _unit_text(covers=("src/a.py",), stamp="abc", status="fresh",
                      stale_since="null")
    marked = pdocs.mark_stale(text, 7)
    unit = pdocs.load_unit(marked)
    assert (unit.status, unit.stale_since) == ("stale", 7)
    assert unit.covers == ("src/a.py",)
    assert unit.stamp == "abc"
    assert marked.endswith(BODY)          # the body, byte for byte


def test_mark_fresh_sets_the_covers_the_stamp_and_an_empty_stale_since():
    text = _unit_text(covers=("src/a.py",), stamp="abc", status="stale",
                      stale_since="7")
    fresh = pdocs.mark_fresh(text, ["src/b.py"], "def")
    unit = pdocs.load_unit(fresh)
    assert (unit.status, unit.stale_since) == ("fresh", None)
    assert unit.covers == ("src/b.py",)
    assert unit.stamp == "def"
    assert fresh.endswith(BODY)


def test_marking_stale_then_fresh_returns_the_unit_to_fresh(tmp_path):
    tree = tmp_path / "tree"
    _write(tree, "src/b.py", "b = 2\n")
    stale = pdocs.mark_stale(_unit_text(covers=("src/b.py",)), 7)
    assert pdocs.is_stale(tree, pdocs.load_unit(stale)) is True
    fresh = pdocs.mark_fresh(stale, ["src/b.py"], pdocs.stamp(tree, ["src/b.py"]))
    assert pdocs.is_stale(tree, pdocs.load_unit(fresh)) is False


# --- the changelog fragment -----------------------------------------------------

FACTS = {
    "task_id": 7,
    "task_title": "Add the thing",
    "date": "2026-09-24",
    "stages": [{"type": "test", "verdict": "red"},
               {"type": "implementation", "verdict": "green"},
               {"type": "report", "verdict": "pass"}],
    "changes": [("A", "tests/test_add.py"), ("M", "add.py")],
    "note": "I added add() and the tests pass.",
}


def test_the_fragment_renders_every_fact():
    text = pdocs.changelog_fragment(FACTS)
    assert "Task 7" in text
    assert "Add the thing" in text
    assert "2026-09-24" in text
    for stage, verdict in (("test", "red"), ("implementation", "green"),
                           ("report", "pass")):
        assert stage in text
        assert verdict in text
    assert "A tests/test_add.py" in text
    assert "M add.py" in text


def test_the_fragment_labels_the_note_as_model_text():
    text = pdocs.changelog_fragment(FACTS)
    assert "Note (model text)" in text
    assert text.index("Note (model text)") < text.index(FACTS["note"])


def test_the_fragment_is_deterministic_and_survives_a_missing_fact():
    assert pdocs.changelog_fragment(FACTS) == pdocs.changelog_fragment(FACTS)
    bare = pdocs.changelog_fragment({"task_id": 1, "date": "2026-01-01"})
    assert "Task 1" in bare
    assert "Note (model text)" in bare


# --- the project file's opt-in --------------------------------------------------


def test_a_project_without_docs_is_disabled_with_the_default_directory(tmp_path):
    project = projects.load_project(_project_file(tmp_path))
    assert "docs" in projects.PROJECT_KEYS
    assert project["docs"] == {"enabled": False, "directory": "docs"}


def test_load_project_accepts_a_docs_section(tmp_path):
    text = PROJECT + "docs:\n  enabled: true\n  directory: handbook\n"
    project = projects.load_project(_project_file(tmp_path, text))
    assert project["docs"] == {"enabled": True, "directory": "handbook"}


def test_a_docs_section_defaults_its_directory(tmp_path):
    text = PROJECT + "docs:\n  enabled: true\n"
    project = projects.load_project(_project_file(tmp_path, text))
    assert project["docs"] == {"enabled": True, "directory": "docs"}


@pytest.mark.parametrize("directory", ["../x", "/abs", "a/../b", "", ".."])
def test_load_project_refuses_a_docs_directory_outside_the_project(tmp_path, directory):
    text = PROJECT + f'docs:\n  enabled: true\n  directory: "{directory}"\n'
    with pytest.raises(ValueError) as excinfo:
        projects.load_project(_project_file(tmp_path, text))
    assert "directory" in str(excinfo.value)


def test_load_project_refuses_a_docs_section_that_is_not_a_mapping(tmp_path):
    with pytest.raises(ValueError) as excinfo:
        projects.load_project(_project_file(tmp_path, PROJECT + "docs: yes\n"))
    assert "docs" in str(excinfo.value)


def test_load_project_refuses_a_non_boolean_enabled(tmp_path):
    text = PROJECT + 'docs:\n  enabled: "yes"\n'
    with pytest.raises(ValueError) as excinfo:
        projects.load_project(_project_file(tmp_path, text))
    assert "enabled" in str(excinfo.value)


def test_load_project_refuses_an_unknown_docs_key(tmp_path):
    text = PROJECT + "docs:\n  enabled: true\n  directoy: docs\n"
    with pytest.raises(ValueError) as excinfo:
        projects.load_project(_project_file(tmp_path, text))
    assert "directoy" in str(excinfo.value)


# --- the schema -----------------------------------------------------------------


def test_the_schema_is_at_version_nineteen_with_the_unit_text():
    # Later migrations raised the constant and touch none of these; every migration
    # below it is still the one this test was written for.
    assert db.EXPECTED_SCHEMA_VERSION == 52
    names = [path.name for path in db.migration_files()]
    assert "0006_docs.sql" in names
    assert "0007_docs_tasks.sql" in names
    assert "0008_human_skill_proposal.sql" in names
    assert "0009_skill_stocktake_verdict.sql" in names
    assert "0010_replay.sql" in names
    assert "0011_replay_promotion.sql" in names
    assert "0012_model_usage.sql" in names
    assert "0013_endpoint_probes.sql" in names
    assert "0014_planner_restarts.sql" in names
    assert "0015_architecture.sql" in names
    assert "0016_project_max_changed_files.sql" in names
    assert "0017_lessons.sql" in names
    assert [name for name in names if name.startswith("0005_")] == ["0005_skills.sql"]


def test_sync_projects_writes_the_docs_section(conn, tmp_path):
    enabled = projects.load_project(
        _project_file(tmp_path, PROJECT + "docs:\n  enabled: true\n  directory: handbook\n"))
    other = (PROJECT.replace("slug: tsq", "slug: other")
             .replace("repo: tsq-target", "repo: other-target"))
    disabled = projects.load_project(_project_file(tmp_path, other, name="other.yaml"))
    projects.sync_projects(conn, [enabled, disabled])
    rows = {
        slug: (docs_enabled, docs_dir)
        for slug, docs_enabled, docs_dir in conn.execute(
            "SELECT slug, docs_enabled, docs_dir FROM projects ORDER BY slug").fetchall()
    }
    assert rows["tsq"] == (True, "handbook")
    assert rows["other"] == (False, "docs")


def _project_row(conn, slug="docs1") -> int:
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'o', 'r') RETURNING id",
        (slug,)).fetchone()[0]


def test_doc_units_refuses_an_unknown_status(conn):
    project_id = _project_row(conn)
    conn.commit()
    with pytest.raises(psycopg.Error):
        conn.execute(
            "INSERT INTO doc_units (project_id, path, status)"
            " VALUES (%s, 'docs/a.md', 'maybe')", (project_id,))
    conn.rollback()


def test_the_builder_writes_doc_units_and_the_panel_only_reads_them(conn):
    project_id = _project_row(conn)
    conn.commit()

    # The builder writes a unit the way the Scheduler does: one upsert per
    # (project, path) row, twice, so the second write is the conflict branch.
    upsert = (
        "INSERT INTO doc_units (project_id, path, status, stamp)"
        " VALUES (%s, 'docs/a.md', %s, %s)"
        " ON CONFLICT (project_id, path) DO UPDATE SET"
        " status = EXCLUDED.status, stamp = EXCLUDED.stamp, updated_at = now()")
    conn.execute("SET ROLE tomsquad_builder")
    try:
        conn.execute(upsert, (project_id, "stale", "abc"))
        conn.execute(upsert, (project_id, "fresh", "def"))
        conn.commit()
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")

    assert conn.execute(
        "SELECT status, stamp FROM doc_units WHERE project_id = %s",
        (project_id,)).fetchone() == ("fresh", "def")

    # The panel and the Planner read the rows and write nothing.
    for role in ("tomsquad_panel", "tomsquad_planner"):
        conn.execute(f"SET ROLE {role}")
        try:
            assert conn.execute(
                "SELECT count(*) FROM doc_units").fetchone()[0] == 1
        finally:
            conn.rollback()
            conn.execute("RESET ROLE")
        conn.execute(f"SET ROLE {role}")
        try:
            with pytest.raises(psycopg.Error):
                conn.execute(
                    "INSERT INTO doc_units (project_id, path, status)"
                    " VALUES (%s, 'docs/b.md', 'fresh')", (project_id,))
        finally:
            conn.rollback()
            conn.execute("RESET ROLE")
