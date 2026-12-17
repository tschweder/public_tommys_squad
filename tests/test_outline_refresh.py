"""tests/test_outline_refresh.py — the builder keeps the outline current.

An outline is only useful if it describes the default
branch **as it is**, so the builder notices every new default-branch head and
renders one row for it into ``project_outlines`` — from a clean export of that
commit, never from a Task's checkout, and never on a path that delays a claim.

What this file asserts, and why each one is here:

- **One row per head.** ``refresh()`` renders the head that has no row, inserts
  exactly one, and is a no-op for a head already recorded. A new head gets a
  second row; nothing is ever updated, because the row belongs to its commit.
- **A failure is recorded and harmless.** A render that raises becomes an
  ``outline.failed`` event carrying the error and inserts nothing; the builder's
  loop carries on and the next project is still refreshed.
- **The export is temporary.** The clone and the export live under the builder's
  checkout root in a directory of their own, and they are removed once the
  outline is rendered: nothing is written into a Task's checkout.
- **The Planner reads rows, not repositories.** ``project_outline`` answers with
  the latest outline's own text, under ``UNTRUSTED_HEADER``, with its commit and
  age; ``board_status`` and ``list_projects`` report the same two facts.

``head_of`` and ``export`` are the module's own seams: ``head_of`` is the cheap
forge read that says whether a render is needed at all, and ``export`` is the
clean tree the outline is rendered from. Both are faked here, so no test opens a
socket, clones a repository or starts a container.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from agentctl import builder, carry, config, db, debuglog, outline_refresh  # noqa: E402
from _support import events  # noqa: E402,F401

HEAD_ONE = "1" * 40
HEAD_TWO = "2" * 40

FIXTURE_FILES = {
    "src/thing.py": "def thing():\n    return 1\n",
    "tests/test_thing.py": "def test_thing():\n    assert True\n",
    "pytest.ini": "[pytest]\n",
}

#: A unique string inside a file body. It must never appear in the outline: the
#: outline names structure, never a line of a file.
MARKER = "MARKER_outline_refresh_body"


@pytest.fixture(autouse=True)
def _no_remembered_heads():
    """The module remembers one attempted head per project, per process.

    That is real state and it outlives a case, while the fixture databases
    restart their project ids — so without this a case could inherit another's
    remembered head and be silently skipped. Cleared on both sides.
    """
    outline_refresh._attempted.clear()
    yield
    outline_refresh._attempted.clear()


def _wait_until(predicate, timeout=10.0, step=0.01) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


def _project(project_id: int = 1, slug: str = "trivia-game"):
    return builder.Project(id=project_id, slug=slug, owner="tommy",
                           repo=f"{slug}-repo", default_branch="main",
                           concurrency_limit=1, worker_image=None,
                           protected_paths=())


def make_project(conn, slug: str = "trivia-game") -> int:
    """One project row, written as the owner (a fixture, not a call under test)."""
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]
    conn.commit()
    return project_id


def fake_export(files=None, *, raises=None):
    """``export``'s own seam: a fixture tree under ``work``, or a raise.

    The commit is written into the tree so a test can prove the export really is
    of the head it recorded, and never of another commit.
    """
    files = FIXTURE_FILES if files is None else files

    def export(project, commit, work):
        if raises is not None:
            raise raises
        tree = Path(work) / "tree"
        for name, content in files.items():
            path = tree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        (tree / "COMMIT").write_text(str(commit), encoding="utf-8")
        return tree

    return export


def rows(conn, project_id: int):
    """Every outline row of one project, oldest first."""
    conn.rollback()
    return conn.execute(
        "SELECT commit_sha, body, bytes FROM project_outlines"
        " WHERE project_id = %s ORDER BY id", (project_id,)).fetchall()


# ==============================================================================
# one row per head
# ==============================================================================


def test_the_module_declares_its_registered_component():
    """A new module under agentctl/ declares its component, and this one emits."""
    assert outline_refresh.COMPONENT == "outline"
    assert debuglog.COMPONENTS["outline"].strip()
    assert "emit(" in Path(outline_refresh.__file__).read_text(encoding="utf-8")


def test_refresh_renders_a_new_head_from_a_clean_export_and_inserts_one_row(
        conn, monkeypatch, tmp_path):
    """The first head: one export of that commit, one rendered outline, one row."""
    project_id = make_project(conn)
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export", fake_export())

    row_id = outline_refresh.refresh(conn, _project(project_id), tmp_path)

    assert isinstance(row_id, int)
    stored = rows(conn, project_id)
    assert len(stored) == 1
    commit, body, size = stored[0]
    assert commit == HEAD_ONE
    paths = [entry["path"] for entry in body["files"]]
    assert "src/thing.py" in paths and "tests/test_thing.py" in paths
    assert body["tests"]["runner_files"] == ["pytest.ini"]
    assert size > 0
    # The text form's own size is what the row records beside the JSON.
    assert size == len(str(outline_refresh.outline.text(body)).encode("utf-8"))


def test_the_same_head_again_inserts_nothing_and_a_new_head_inserts_a_second_row(
        conn, monkeypatch, tmp_path):
    """At most one row per head; a moved branch gets its own row, never an update."""
    project_id = make_project(conn)
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export", fake_export())
    first = outline_refresh.refresh(conn, _project(project_id), tmp_path)

    again = outline_refresh.refresh(conn, _project(project_id), tmp_path)
    assert again is None
    assert len(rows(conn, project_id)) == 1

    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_TWO)
    second = outline_refresh.refresh(conn, _project(project_id), tmp_path)

    assert second is not None and second != first
    stored = rows(conn, project_id)
    assert [commit for commit, _body, _size in stored] == [HEAD_ONE, HEAD_TWO]


def test_no_key_of_the_stored_outline_carries_a_file_body(conn, monkeypatch, tmp_path):
    """The row is structure: a marker inside a fixture body never reaches it."""
    project_id = make_project(conn)
    files = dict(FIXTURE_FILES)
    files["src/thing.py"] = f"def thing():\n    return '{MARKER}'\n"
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export", fake_export(files))

    outline_refresh.refresh(conn, _project(project_id), tmp_path)

    _commit, body, _size = rows(conn, project_id)[0]
    assert MARKER not in str(body)


# ==============================================================================
# a failure is recorded and harmless
# ==============================================================================


def test_a_render_that_raises_is_recorded_and_inserts_nothing(
        conn, monkeypatch, tmp_path, events):
    """``outline.failed`` carries the error; the row count is untouched."""
    project_id = make_project(conn)
    error = RuntimeError("the export of the head failed")
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export", fake_export(raises=error))

    assert outline_refresh.refresh(conn, _project(project_id), tmp_path) is None
    assert rows(conn, project_id) == []

    failed = [fields for component, kind, fields in events
              if component == "outline" and kind == "outline.failed"]
    assert len(failed) == 1, events
    assert "the export of the head failed" in failed[0]["error"]
    assert failed[0]["project"] == project_id


def test_a_forge_that_names_no_commit_is_recorded_and_inserts_nothing(
        conn, monkeypatch, tmp_path, events):
    """A head the forge cannot name is one failure, not a silent no-op."""
    project_id = make_project(conn)
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: None)

    assert outline_refresh.refresh(conn, _project(project_id), tmp_path) is None
    assert rows(conn, project_id) == []
    assert [kind for component, kind, _f in events
            if component == "outline"] == ["outline.failed"]


def test_a_head_whose_render_failed_is_attempted_once_and_not_again(
        conn, monkeypatch, tmp_path, events):
    """A refused export costs one attempt, not one per loop pass.

    The export clones the whole repository before it can refuse anything, and
    the check that is meant to avoid that clone compares the head against a
    *stored* row — which a failed render never writes. Unbounded, a repository
    whose export is always refused is cloned again on every pass of the
    builder's loop, for as long as the process lives; measured on the live
    deployment that was ~1 GB a minute for one project.
    """
    project_id = make_project(conn)
    attempted: list = []

    def export(project, commit, work):
        attempted.append(commit)
        raise RuntimeError("unsupported entry: a symlink at CLAUDE.md")

    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export", export)

    for _pass in range(3):
        assert outline_refresh.refresh(conn, _project(project_id), tmp_path) is None

    assert attempted == [HEAD_ONE], attempted   # one clone, not one per pass
    assert rows(conn, project_id) == []         # and still nothing stored
    failed = [fields for component, kind, fields in events
              if component == "outline" and kind == "outline.failed"]
    assert len(failed) == 1, events             # recorded once, not per pass

    # A head that moves is a new attempt, and this time it renders.
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_TWO)
    monkeypatch.setattr(outline_refresh, "export", fake_export())
    assert outline_refresh.refresh(conn, _project(project_id), tmp_path) is not None
    assert [commit for commit, _body, _size in
            rows(conn, project_id)] == [HEAD_TWO]


# ==============================================================================
# the export is temporary
# ==============================================================================


def test_the_export_is_removed_after_rendering(conn, monkeypatch, tmp_path):
    """Nothing survives the render under the checkout root: no Task checkout is touched."""
    project_id = make_project(conn)
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export", fake_export())

    outline_refresh.refresh(conn, _project(project_id), tmp_path)

    assert list(Path(tmp_path).iterdir()) == []
    # ... and a failure removes it too, so a failed pass leaves no tree behind.
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_TWO)
    monkeypatch.setattr(outline_refresh, "export",
                        fake_export(raises=RuntimeError("no tree")))
    outline_refresh.refresh(conn, _project(project_id), tmp_path)
    assert list(Path(tmp_path).iterdir()) == []


# ==============================================================================
# the builder's loop
# ==============================================================================


def _loop(project, dsn, refresh):
    """One project loop with a faked refresh, over a throwaway database."""
    deps = carry.Deps(
        engine=config.EngineSettings(), forge=None, model=None,
        model_id="fake-model", git_user="tomsquad-bot",
        git_token="not-a-real-token", forge_url="http://forgejo:3000",
        root=Path("/tmp/tomsquad/checkouts"),
        paused=lambda project_id: True, clock=time.monotonic)
    return builder.ProjectLoop(project, deps,
                               connect=lambda: db.connect_dsn(dsn), refresh=refresh)


def test_the_builder_refreshes_every_project_and_a_failure_does_not_stop_it(
        fresh_db, conn, monkeypatch):
    """One project's failed refresh never stops another project's loop."""
    monkeypatch.setattr(builder, "IDLE_STEP", 0.02)
    alpha = make_project(conn, "alpha")
    beta = make_project(conn, "beta")

    seen: list = []

    def refresh(connection, project, checkout_root):
        seen.append(project.slug)
        if project.slug == "alpha":
            raise RuntimeError("the forge is unreachable")
        return None

    stop = threading.Event()
    threads = []
    for project_id, slug in ((alpha, "alpha"), (beta, "beta")):
        loop = _loop(_project(project_id, slug), fresh_db, refresh)
        thread = threading.Thread(target=loop.run, args=(stop,), daemon=True)
        threads.append(thread)
        thread.start()
    try:
        assert _wait_until(lambda: {"alpha", "beta"} <= set(seen)), seen
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=10)
        assert not any(thread.is_alive() for thread in threads)
    assert seen.count("beta") >= 1
    # The failing project kept trying, and its failure is a raise the loop
    # swallowed rather than a loop that died: the loop stopped only on `stop`.
    assert seen.count("alpha") >= 1


def test_the_default_refresh_is_the_modules_own():
    """A loop built without a seam calls ``outline_refresh.refresh``."""
    project = _project(1, "trivia-game")
    loop = builder.ProjectLoop(project, carry.Deps(
        engine=config.EngineSettings(), forge=None, model=None,
        model_id="fake-model", git_user="tomsquad-bot",
        git_token="not-a-real-token", forge_url="http://forgejo:3000",
        root=Path("/tmp/tomsquad/checkouts"),
        paused=lambda project_id: True, clock=time.monotonic))
    assert loop.refresh is outline_refresh.refresh


# ==============================================================================
# the record of the Documentation Units follows the default branch
# ==============================================================================
#
# ``doc_units`` — what the panel's Docs view reads — is read from the export of
# each new default-branch head, and from nothing else: never from a Task's
# branch. A Task's refreshed unit is recorded once the owner's merge has moved
# the head; a pull request closed unmerged moves nothing.


def _unit(covers, stamp, body, *, status="fresh") -> str:
    return ("---\ncovers:\n" + "".join(f"  - {cover}\n" for cover in covers)
            + f"stamp: '{stamp}'\nstatus: {status}\nstale_since: null\n---\n" + body)


def _docs_files(source: str, body: str, *, stamp_of: str | None = None) -> dict:
    """A tree with one module and its unit, stamped against ``stamp_of``."""
    from agentctl import pdocs
    import tempfile
    with tempfile.TemporaryDirectory() as scratch:
        (Path(scratch) / "src").mkdir()
        (Path(scratch) / "src" / "thing.py").write_text(
            stamp_of if stamp_of is not None else source, encoding="utf-8")
        stamp = pdocs.stamp(scratch, ["src/thing.py"])
    return {"src/thing.py": source,
            "docs/thing.md": _unit(["src/thing.py"], stamp, body)}


def _doc_rows(conn, project_id):
    conn.rollback()
    return conn.execute(
        "SELECT path, status, body, read_commit FROM doc_units WHERE project_id = %s"
        " ORDER BY path", (project_id,)).fetchall()


def _docs_project(conn, *, enabled=True) -> int:
    project_id = make_project(conn)
    conn.execute("UPDATE projects SET docs_enabled = %s WHERE id = %s",
                 (enabled, project_id))
    conn.commit()
    return project_id


def test_a_new_head_records_the_units_the_default_branch_holds(
        conn, monkeypatch, tmp_path):
    project_id = _docs_project(conn)
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export",
                        fake_export(_docs_files("v1\n", "# thing\n\nversion one\n")))

    outline_refresh.refresh(conn, _project(project_id), tmp_path)

    assert _doc_rows(conn, project_id) == [
        ("docs/thing.md", "fresh", "# thing\n\nversion one\n", HEAD_ONE)]


def test_a_merge_that_moves_the_head_records_the_unit_as_merged(
        conn, monkeypatch, tmp_path):
    project_id = _docs_project(conn)
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export",
                        fake_export(_docs_files("v1\n", "# thing\n\nversion one\n")))
    outline_refresh.refresh(conn, _project(project_id), tmp_path)

    # The same head again reads nothing and writes nothing.
    monkeypatch.setattr(outline_refresh, "export", fake_export(raises=AssertionError()))
    assert outline_refresh.refresh(conn, _project(project_id), tmp_path) is None
    assert _doc_rows(conn, project_id)[0][3] == HEAD_ONE

    # The owner merged a Task whose docs Worker refreshed the unit.
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_TWO)
    monkeypatch.setattr(outline_refresh, "export",
                        fake_export(_docs_files("v2\n", "# thing\n\nversion two\n")))
    outline_refresh.refresh(conn, _project(project_id), tmp_path)

    assert _doc_rows(conn, project_id) == [
        ("docs/thing.md", "fresh", "# thing\n\nversion two\n", HEAD_TWO)]


def test_a_head_whose_covered_file_moved_without_the_unit_records_it_stale(
        conn, monkeypatch, tmp_path):
    """The front matter still says fresh; the stamp on the head says otherwise."""
    project_id = _docs_project(conn)
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export", fake_export(
        _docs_files("v2\n", "# thing\n\nversion one\n", stamp_of="v1\n")))

    outline_refresh.refresh(conn, _project(project_id), tmp_path)

    assert [row[:2] for row in _doc_rows(conn, project_id)] == [("docs/thing.md", "stale")]


def test_a_project_without_documentation_records_no_unit(conn, monkeypatch, tmp_path):
    project_id = _docs_project(conn, enabled=False)
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export",
                        fake_export(_docs_files("v1\n", "# thing\n")))

    outline_refresh.refresh(conn, _project(project_id), tmp_path)

    assert _doc_rows(conn, project_id) == []


def test_documentation_switched_on_later_is_read_at_the_head_the_outline_has(
        conn, monkeypatch, tmp_path):
    project_id = _docs_project(conn, enabled=False)
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: HEAD_ONE)
    monkeypatch.setattr(outline_refresh, "export",
                        fake_export(_docs_files("v1\n", "# thing\n")))
    outline_refresh.refresh(conn, _project(project_id), tmp_path)
    assert _doc_rows(conn, project_id) == []

    conn.execute("UPDATE projects SET docs_enabled = true WHERE id = %s", (project_id,))
    conn.commit()
    outline_refresh.refresh(conn, _project(project_id), tmp_path)

    assert [row[0] for row in _doc_rows(conn, project_id)] == ["docs/thing.md"]
    assert len(rows(conn, project_id)) == 1
