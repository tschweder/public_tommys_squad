"""tests/test_outline.py — the Project Outline.

The Planner cannot see a single path of a Target Project, and yet it must name
the paths each Worker owns. ``agentctl/outline.py`` is the Planner's own,
richer view of one commit's structure — paths and sizes, top-level names, the
test layout, manifest names, scripts and dependency names, and the HTTP routes
fixed line patterns find — and it carries **no file body**.

Everything here is a pure function of a tree on disk: no database, no Docker,
no model, no network. The last two tests read the migration's own SQL text and
the migrated schema, because the migration also adds the table the builder renders
into and the Planner reads.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import db, outline  # noqa: E402

FIXTURES = REPO / "tests" / "fixtures" / "outline"
FASTAPI = FIXTURES / "fastapi_pytest"
EXPRESS = FIXTURES / "express_jest"
GO = FIXTURES / "go_module"

MIGRATION = REPO / "agentctl" / "migrations" / "0024_project_outlines.sql"

# A unique string sits inside a function body of each fixture. It must never
# surface in any section: an outline names structure, never a line of a file.
MARKERS = {
    FASTAPI: "MARKER_fastapi_body",
    EXPRESS: "MARKER_express_body",
    GO: "MARKER_go_body",
}
MARKER_FILES = {
    FASTAPI: FASTAPI / "app" / "main.py",
    EXPRESS: EXPRESS / "src" / "server.js",
    GO: GO / "cmd" / "ping" / "main.go",
}


def _paths(rendered: dict) -> list[str]:
    return [entry["path"] for entry in rendered["files"]]


def _tree(tmp_path, files) -> Path:
    """A plain directory of files, at the paths they name."""
    root = Path(tmp_path) / "tree"
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _routes(rendered: dict) -> list[tuple]:
    return [(route["method"], route["path"], route["file"])
            for route in rendered["routes"]]


# ==============================================================================
# files, sizes and top-level names
# ==============================================================================


def test_each_fixture_renders_its_files_with_their_sizes():
    """Every path the commit holds, with its byte size, and the
    commit the outline describes."""
    for name, fixture in (("fastapi", FASTAPI), ("express", EXPRESS),
                          ("go", GO)):
        rendered = outline.render(fixture, commit="abc123")
        assert rendered["commit"] == "abc123"
        assert rendered["truncated"] is False, name

        by_path = {entry["path"]: entry["bytes"] for entry in rendered["files"]}
        assert by_path, f"{name} named no file"
        for path, size in by_path.items():
            assert size == (fixture / path).stat().st_size, f"{name}: {path}"
        # the list is sorted by path, whatever the filesystem walk returned
        assert _paths(rendered) == sorted(by_path)


def test_top_level_names_are_per_source_file(tmp_path):
    """One source file's **module-level** names, reusing the
    repository map's own extraction — a signature is structure, a body is not."""
    root = _tree(tmp_path, {
        "add.py": "class Adder:\n    pass\n\n\ndef add(a, b) -> int:\n"
                  "    inner = 1\n    return a\n",
        "app.js": "export function render(node) {}\nconst LIMIT = 10;\n",
        "README.md": "prose\n",
    })
    rendered = outline.render(root, commit="x")

    assert rendered["names"]["add.py"] == ["class Adder", "def add(a, b) -> int"]
    assert rendered["names"]["app.js"] == ["function render", "const LIMIT"]
    # a file with no top-level name has no entry at all
    assert "README.md" not in rendered["names"]


def test_the_fastapi_fixtures_names_come_from_its_functions():
    rendered = outline.render(FASTAPI, commit="x")
    assert rendered["names"]["app/main.py"] == ["def health()", "def create_item()"]
    assert rendered["names"]["tests/test_health.py"] == ["def test_health()"]


# ==============================================================================
# the test layout
# ==============================================================================


def test_the_test_layout_names_directories_and_runner_files():
    """The test directories and the files that say how the tests
    run — pytest.ini or a ``[tool.pytest]`` table, jest.config.*, a
    package.json "test" script, and Go's own layout."""
    fastapi = outline.render(FASTAPI, commit="x")["tests"]
    assert fastapi["dirs"] == ["tests"]
    assert fastapi["runner_files"] == ["pyproject.toml"]

    express = outline.render(EXPRESS, commit="x")["tests"]
    assert express["dirs"] == ["__tests__"]
    assert express["runner_files"] == ["jest.config.js", "package.json"]

    go = outline.render(GO, commit="x")["tests"]
    assert go["dirs"] == ["cmd/ping"]
    assert go["runner_files"] == ["go.mod"]


def test_the_test_layout_reads_pytest_ini(tmp_path):
    root = _tree(tmp_path, {"pytest.ini": "[pytest]\ntestpaths = tests\n",
                            "tests/test_one.py": "def test_one():\n    pass\n"})
    assert outline.render(root, commit="x")["tests"]["runner_files"] == ["pytest.ini"]


def test_a_pyproject_without_pytest_is_not_a_runner_file(tmp_path):
    root = _tree(tmp_path, {"pyproject.toml": "[project]\nname = \"x\"\n"})
    assert outline.render(root, commit="x")["tests"]["runner_files"] == []


# ==============================================================================
# manifests: names, scripts and dependency names only
# ==============================================================================


def test_manifests_carry_names_scripts_and_dependencies_only():
    """Each manifest's own name, the names of its scripts and the
    names of its dependencies — never a version, a description or a body."""
    fastapi = outline.render(FASTAPI, commit="x")["manifests"]
    assert fastapi == [{"path": "pyproject.toml", "name": "health-api",
                        "scripts": ["serve"],
                        "dependencies": ["fastapi", "uvicorn"]}]

    express = outline.render(EXPRESS, commit="x")["manifests"]
    assert express == [{"path": "package.json", "name": "users-api",
                        "scripts": ["start", "test"],
                        "dependencies": ["express", "jest"]}]

    go = outline.render(GO, commit="x")["manifests"]
    assert go == [{"path": "go.mod", "name": "example.com/ping",
                   "scripts": [], "dependencies": ["github.com/gorilla/mux"]}]


def test_a_requirements_file_names_only_its_dependencies(tmp_path):
    root = _tree(tmp_path, {"requirements.txt":
                            "# comment\nfastapi==0.110.0\nuvicorn[standard]\n"
                            "-r other.txt\n"})
    assert outline.render(root, commit="x")["manifests"] == [
        {"path": "requirements.txt", "name": None,
         "scripts": [], "dependencies": ["fastapi", "uvicorn"]}]


# ==============================================================================
# routes, by fixed line patterns
# ==============================================================================


def test_routes_are_found_by_fixed_patterns():
    """FastAPI and Flask decorators, Express ``app.<method>(`` and
    Go's ``HandleFunc``, as METHOD /path -> file. A registration that names no
    method (a Flask ``route``, a Go ``HandleFunc``) is ``ANY``."""
    assert _routes(outline.render(FASTAPI, commit="x")) == [
        ("GET", "/health", "app/main.py"),
        ("POST", "/items", "app/main.py"),
    ]
    assert _routes(outline.render(EXPRESS, commit="x")) == [
        ("GET", "/users", "src/server.js"),
        ("POST", "/users", "src/server.js"),
    ]
    assert _routes(outline.render(GO, commit="x")) == [
        ("ANY", "/ping", "cmd/ping/main.go"),
    ]


def test_a_flask_route_reads_its_methods_list(tmp_path):
    root = _tree(tmp_path, {"app.py": (
        "from flask import Flask\n"
        "app = Flask(__name__)\n\n"
        "@app.route('/plain')\n"
        "def plain():\n    return ''\n\n"
        "@app.route('/submit', methods=['POST'])\n"
        "def submit():\n    return ''\n")})
    assert _routes(outline.render(root, commit="x")) == [
        ("ANY", "/plain", "app.py"),
        ("POST", "/submit", "app.py"),
    ]


# ==============================================================================
# no file body, ever
# ==============================================================================


def test_no_line_of_a_file_body_reaches_the_outline():
    """The hard rule: a marker inside a fixture function body appears
    nowhere in the rendered outline — not in a name, a manifest or a route."""
    for fixture, marker in MARKERS.items():
        source = MARKER_FILES[fixture].read_text(encoding="utf-8")
        assert marker in source, "the fixture lost its marker"

        rendered = outline.render(fixture, commit="x")
        blob = json.dumps(rendered)
        assert marker not in blob, f"{fixture.name} leaked a file body"


def test_no_outline_key_can_hold_a_body():
    """The shape is closed: the contract's keys, and only those."""
    rendered = outline.render(FASTAPI, commit="x")
    assert set(rendered) == {"commit", "files", "names", "tests", "manifests",
                             "routes", "truncated"}
    assert set(rendered["tests"]) == {"dirs", "runner_files"}


# ==============================================================================
# .gitignore and .plannerignore
# ==============================================================================


def test_gitignore_is_applied_and_negation_re_includes():
    """A directory pattern, a ``*.tmp`` glob and a ``!keep.tmp``
    negation, in the fixture's own ``.gitignore``."""
    named = set(_paths(outline.render(FASTAPI, commit="x")))

    assert "build/ignored.py" not in named        # build/
    assert "drop.tmp" not in named                # *.tmp
    assert "keep.tmp" in named                    # !keep.tmp re-includes it
    assert ".gitignore" in named


def test_plannerignore_is_applied_after_gitignore():
    """The Planner's own second file is read too — a directory
    pattern and a file name."""
    named = set(_paths(outline.render(GO, commit="x")))

    assert "internal/secret.go" not in named      # .plannerignore: internal/
    assert "secrets.txt" not in named             # .plannerignore: secrets.txt
    assert "bin/app.exe" not in named             # .gitignore: bin/
    assert ".plannerignore" in named


def test_the_express_fixture_ignores_its_dependency_and_build_dirs():
    named = set(_paths(outline.render(EXPRESS, commit="x")))
    assert "node_modules/left-pad/index.js" not in named
    assert "dist/bundle.js" not in named


def test_ignored_is_a_pure_predicate_over_a_commit(tmp_path):
    root = _tree(tmp_path, {".gitignore": "build/\n!keep.txt\n",
                            "keep.txt": "x\n", "drop.txt": "x\n"})
    commit_files = ["keep.txt", "drop.txt", "build/out.txt", "src/main.py"]
    predicate = outline.ignored(root, commit_files)

    assert predicate("build/out.txt") is True      # directory pattern
    assert predicate("drop.txt") is False          # nothing ignores it
    assert predicate("keep.txt") is False          # negation
    assert predicate("src/main.py") is False
    # deterministic: the same question twice is the same answer
    assert predicate("build/out.txt") is True


def test_git_and_tomsquad_are_always_absent(tmp_path):
    """`.git/` and the exchange directory are structure the Planner never sees.
    """
    root = _tree(tmp_path, {".git/config": "[core]\n",
                            ".tomsquad/facts.md": "secrets\n",
                            "a.py": "x = 1\n"})
    rendered = outline.render(root, commit="x")
    blob = json.dumps(rendered)

    assert ".git" not in blob
    assert ".tomsquad" not in blob
    assert _paths(rendered) == ["a.py"]
    predicate = outline.ignored(root, ["a.py"])
    assert predicate(".git/config") is True
    assert predicate(".tomsquad/facts.md") is True


# ==============================================================================
# determinism and the cap
# ==============================================================================


def test_render_is_pure_and_deterministic():
    first = outline.render(FASTAPI, commit="abc")
    assert first == outline.render(FASTAPI, commit="abc")

    # and a different commit is a different outline only in its commit field
    other = outline.render(FASTAPI, commit="def")
    assert other == {**first, "commit": "def"}


def test_a_tree_over_the_limit_is_truncated_and_keeps_the_shallowest():
    """Over the cap, ``truncated`` is set and the paths kept are
    the shallowest ones — the outline stays whole paths, never half a file."""
    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "tree"
        for name in ("a.py", "b.py", "deep/c.py", "deep/deeper/d.py",
                     "deep/deeper/deeper2/e.py"):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x = 1\n", encoding="utf-8")

        rendered = outline.render(root, commit="x", limit=2)
        assert rendered["truncated"] is True
        assert _paths(rendered) == ["a.py", "b.py"]

        full = outline.render(root, commit="x")
        assert full["truncated"] is False
        assert len(_paths(full)) == 5
        assert _paths(full) == sorted(_paths(full))


def test_the_module_publishes_its_bounds():
    assert isinstance(outline.OUTLINE_LIMIT, int) and outline.OUTLINE_LIMIT > 0
    assert isinstance(outline.ANSWER_LIMIT, int) and outline.ANSWER_LIMIT > 0


# ==============================================================================
# text(outline, path_prefix=..., limit=...)
# ==============================================================================


def test_text_narrows_to_a_path_prefix():
    """The Planner may ask for one subtree; everything outside it
    is absent, and a prefix that matches nothing yields no file lines."""
    rendered = outline.render(FASTAPI, commit="abc")
    text = outline.text(rendered, path_prefix="app/")

    assert "app/main.py" in text
    assert "tests/test_health.py" not in text
    assert "pyproject.toml" not in text
    assert "abc" in text

    empty = outline.text(rendered, path_prefix="nothing/here/")
    assert "app/main.py" not in empty


def test_text_is_capped_and_names_what_it_left_out():
    """The answer is capped in bytes, and its trailer says how
    much was left out rather than silently cutting prose."""
    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "tree"
        for index in range(60):
            path = root / f"pkg/module_{index:03d}.py"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"def function_{index}():\n    return {index}\n",
                            encoding="utf-8")

        rendered = outline.render(root, commit="x")
        whole = outline.text(rendered)
        assert len(whole.encode("utf-8")) > 300   # the cap has work to do

        capped = outline.text(rendered, limit=300)
        assert len(capped.encode("utf-8")) <= 300
        assert re.search(r"not shown", capped), capped
        assert "module_059" not in capped


def test_text_default_limit_is_the_module_answer_limit():
    rendered = outline.render(FASTAPI, commit="x")
    assert outline.text(rendered) == outline.text(rendered,
                                                  limit=outline.ANSWER_LIMIT)


# ==============================================================================
# the migration: the table and its grants
# ==============================================================================


def test_the_migration_is_the_table_and_its_grants_and_nothing_else():
    """The table: one row per rendered outline, insert by the builder
    and read by the panel and the Planner. The SQL text carries the table, the
    builder's INSERT, the two SELECTs — and nothing else."""
    sql = MIGRATION.read_text(encoding="utf-8")

    assert sql.count("CREATE TABLE") == 1
    assert re.search(r"CREATE TABLE project_outlines", sql)
    for column in ("id bigserial", "project_id bigint", "commit_sha text",
                   "rendered_at timestamptz", "body jsonb", "bytes int"):
        assert column in sql, column
    assert re.search(r"GRANT SELECT, INSERT ON project_outlines "
                     r"TO tomsquad_builder", sql)
    assert re.search(r"GRANT USAGE ON SEQUENCE project_outlines_id_seq "
                     r"TO tomsquad_builder", sql)
    assert re.search(r"GRANT SELECT ON project_outlines "
                     r"TO tomsquad_panel, tomsquad_planner", sql)

    # no role may change or remove a row: the only grants are the builder's
    # INSERT and the reads, exactly as the contract says. `ON DELETE CASCADE`
    # is the foreign key's own rule and not a privilege — a `GRANT` carrying
    # UPDATE or DELETE for anyone is what must be absent.
    assert not re.search(r"GRANT[^\n]*\bUPDATE\b", sql)
    assert not re.search(r"GRANT[^\n]*\bDELETE\b", sql)
    assert "DROP" not in sql
    assert "ALTER" not in sql


def test_the_schema_version_moves_to_thirty_three(conn):
    assert db.EXPECTED_SCHEMA_VERSION == 54
    assert db.schema_version(conn) == 54

    columns = {
        row[0]: row[1]
        for row in conn.execute(
            "SELECT column_name, data_type FROM information_schema.columns"
            " WHERE table_name = 'project_outlines'").fetchall()
    }
    assert columns == {
        "id": "bigint", "project_id": "bigint", "commit_sha": "text",
        "rendered_at": "timestamp with time zone", "body": "jsonb",
        "bytes": "integer",
    }

    for role in ("tomsquad_builder", "tomsquad_panel", "tomsquad_planner"):
        assert conn.execute(
            "SELECT has_table_privilege(%s, 'project_outlines', 'SELECT')",
            (role,)).fetchone()[0] is True
        assert conn.execute(
            "SELECT has_table_privilege(%s, 'project_outlines', 'UPDATE')",
            (role,)).fetchone()[0] is False
        assert conn.execute(
            "SELECT has_table_privilege(%s, 'project_outlines', 'DELETE')",
            (role,)).fetchone()[0] is False
    assert conn.execute(
        "SELECT has_table_privilege('tomsquad_builder', 'project_outlines',"
        " 'INSERT')").fetchone()[0] is True
    assert conn.execute(
        "SELECT has_table_privilege('tomsquad_panel', 'project_outlines',"
        " 'INSERT')").fetchone()[0] is False
    assert conn.execute(
        "SELECT has_table_privilege('tomsquad_planner', 'project_outlines',"
        " 'INSERT')").fetchone()[0] is False


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
