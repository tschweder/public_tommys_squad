"""tests/test_planner_codegraph.py — the Planner's ``code_graph`` tool.

The Planner reads the code graph through **one read-only board
tool**, over the project's latest Code-Graph Snapshot, under a role that
may select and nothing more, capped like every other Planner answer, and creating
nothing — the architecture model's shape, applied to the computed one.

What is pinned here:

1. **It is wired**. ``code_graph`` is a key of
   ``planner_tools.TOOLS``, it is in the Planner's profile and not in the External
   Client's, ``profiles/planner.yaml`` names it and the group that file's ``tools``
   holds really renders it for TPH, and the surface that describes the Planner's
   servers (``agentctl/mcp_servers.py``) names it.
2. **The answer.** ``UNTRUSTED_HEADER`` text: the status, the commit, the element
   and relationship counts from the row's own ``summary`` — and, narrowed by
   ``path_prefix``, the elements under that prefix with their one-hop
   neighbourhood, each line naming a path and the site (``<file>:<line>``), never
   an id. The lines agree with ``codegraph.neighbourhood``.
3. **Every status is an answer, never an error**: ``absent``, ``refused`` with its
   reason, and a project that has no snapshot at all.
4. **Capped** at ``ANSWER_LIMIT``, cut between lines; **scanned** by ``textscan``.
5. **It writes nothing**: every statement the tool runs is a ``SELECT``, the
   Planner's role cannot write the table, and no row is added by a call.
6. **It emits** the project, the status and the answer's bytes.
"""

from __future__ import annotations

import sys
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import (  # noqa: E402
    board_mcp, codegraph, codegraph_store, mcp_servers, planner_tools, profiles,
)
from agentctl.tph import tools as tph_tools  # noqa: E402
from _support import _release_debug_sink, _reset_sink  # noqa: E402,F401
from test_board_mcp import (  # noqa: E402
    as_owner,
    assert_inside_supported_subset,
    call,
    planner_factory,
    text_of,
)

TOOL = "code_graph"
COMMIT = "c0ffee1234567890"


# ---------------------------------------------------------------------------
# Seeding: a real tree, recorded through the store exactly as a claim does
# ---------------------------------------------------------------------------


def write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def a_tree(root: Path) -> Path:
    """Three files under ``app/`` and one outside it.

    ``app/core.py`` declares ``compute``; ``app/api.py`` imports and calls it
    (line 1 and line 5); ``tools/report.py`` imports and calls it too, from
    outside the prefix; ``app/alone.py`` touches nothing.
    """
    tree = root / "export"
    write(tree, "app/__init__.py", "")
    write(tree, "app/core.py", "def compute(value):\n    return value * 2\n")
    write(tree, "app/api.py",
          "from app.core import compute\n"
          "\n"
          "\n"
          "def handle(request):\n"
          "    return compute(request)\n")
    write(tree, "app/alone.py", "def lonely():\n    return 1\n")
    write(tree, "tools/report.py",
          "from app.core import compute\n"
          "\n"
          "\n"
          "def report():\n"
          "    return compute(3)\n")
    return tree


def a_project(conn, slug: str) -> tuple:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, 't', 'a', 'tommy', 'parked') RETURNING id",
        (project_id,)).fetchone()[0]
    conn.commit()
    return project_id, task_id


def a_snapshot(conn, slug: str, tree, *, epoch: int = 1) -> tuple:
    """``(project_id, snapshot_id)``: one row, recorded the way a claim records it."""
    project_id, task_id = a_project(conn, slug)
    snapshot_id = codegraph_store.record(
        conn, project=project_id, task=task_id, epoch=epoch, commit=COMMIT,
        tree=str(tree))
    return project_id, snapshot_id


def answer_text(conn, **args) -> tuple:
    result = call(planner_factory(conn), TOOL, **args)
    as_owner(conn)
    return text_of(result), bool(result["isError"])


# ---------------------------------------------------------------------------
# 1. It is wired
# ---------------------------------------------------------------------------


def test_the_tool_is_in_the_table_both_doors_call():
    assert TOOL in planner_tools.TOOLS
    assert TOOL in planner_tools.TOOL_NAMES
    assert TOOL in planner_tools.TOOL_FUNCTIONS
    assert planner_tools.TOOL_FUNCTIONS[TOOL] is planner_tools.tool_code_graph
    assert planner_tools.TOOLS[TOOL].name == TOOL


def test_the_tool_is_in_the_planner_profile_and_not_in_the_clients():
    """Under the Planner's role and nothing more."""
    assert TOOL in planner_tools.PROFILE_TOOLS["planner"]
    assert TOOL in planner_tools.tool_names("planner")
    assert TOOL not in planner_tools.PROFILE_TOOLS["client"]
    assert planner_tools.TOOLS[TOOL].profiles == ("planner",)
    assert TOOL in board_mcp.TOOL_NAMES
    assert TOOL in [tool["name"] for tool in planner_tools.definitions("planner")]
    assert TOOL not in [tool["name"] for tool in planner_tools.definitions("client")]


def test_the_planner_profile_file_names_the_tool_and_renders_it_for_tph():
    """``profiles/planner.yaml`` names it, and its ``tools`` really carry it.

    The file's ``tools`` holds groups, and the ``planner`` group is the whole
    board: the name is in the file and the schema list TPH builds from the file's
    own ``tools`` holds the tool.
    """
    path = ROOT / "profiles" / "planner.yaml"
    assert TOOL in path.read_text(encoding="utf-8")

    profile = profiles.load_planner_profile(path)
    rendered = [tool["function"]["name"]
                for tool in tph_tools.definitions(profile["tools"])]
    assert TOOL in rendered


def test_the_surface_that_describes_the_planners_servers_names_the_tool():
    board = mcp_servers.board()
    assert TOOL in board["tools"]
    assert TOOL in board["note"]
    # It reads: it is not one of the board tools that change something.
    assert TOOL not in board["writes"]


def test_the_schema_is_a_project_and_an_optional_path_prefix():
    schema = planner_tools.TOOLS[TOOL].input_schema

    assert schema["type"] == "object"
    assert set(schema["properties"]) == {"project", "path_prefix"}
    assert schema["required"] == ["project"]
    assert schema["properties"]["project"]["type"] == "string"
    assert schema["properties"]["path_prefix"]["type"] == "string"
    assert_inside_supported_subset(schema)


def test_the_description_says_computed_and_read_only():
    description = planner_tools.TOOLS[TOOL].description
    assert "computed" in description
    assert "read-only" in description
    assert "path_prefix" in description


# ---------------------------------------------------------------------------
# 2. The answer
# ---------------------------------------------------------------------------


def test_a_valid_snapshot_answers_untrusted_header_text_with_its_counts(
        conn, tmp_path):
    project_id, snapshot_id = a_snapshot(conn, "cg-valid", a_tree(tmp_path))
    summary = codegraph_store.latest(conn, project_id)["summary"]

    text, is_error = answer_text(conn, project="cg-valid")

    assert is_error is False, text
    assert text.startswith(planner_tools.UNTRUSTED_HEADER + "\n")
    body = text[len(planner_tools.UNTRUSTED_HEADER) + 1:]
    assert "cg-valid" in body
    assert "status valid" in body
    assert COMMIT in body
    assert "computed" in body
    assert f"{summary['elements']} elements" in body
    assert f"{summary['relationships']} relationships" in body
    assert summary["elements"] > 0 and summary["relationships"] > 0
    assert snapshot_id


def test_without_a_prefix_the_bytes_are_never_read(conn, tmp_path, monkeypatch):
    """The counts come from ``summary``: no decompression for the plain answer."""
    a_snapshot(conn, "cg-summary", a_tree(tmp_path))

    def explode(*_args, **_kwargs):
        raise AssertionError("the plain answer read the document's bytes")

    monkeypatch.setattr(codegraph_store, "document", explode)

    text, is_error = answer_text(conn, project="cg-summary")

    assert is_error is False, text
    assert "status valid" in text


def test_a_path_prefix_names_the_elements_under_it_and_their_one_hop_neighbours(
        conn, tmp_path):
    a_snapshot(conn, "cg-prefix", a_tree(tmp_path))

    text, is_error = answer_text(conn, project="cg-prefix", path_prefix="app/core")

    assert is_error is False, text
    assert text.startswith(planner_tools.UNTRUSTED_HEADER + "\n")
    lines = text.splitlines()
    # The element under the prefix: the file and its declaration, by path.
    assert any(line.startswith("- file app/core.py") for line in lines), text
    assert any("function compute" in line and "app/core.py" in line
               for line in lines), text
    # Its dependents, one hop, each with the line that does it — the import on
    # line 1 and the call on line 5, from inside and from outside the prefix.
    assert any("app/api.py" in line and "imports" in line
               and "app/api.py:1" in line for line in lines), text
    assert any("app/api.py" in line and "calls" in line
               and "app/api.py:5" in line for line in lines), text
    assert any("tools/report.py" in line and "tools/report.py:5" in line
               for line in lines), text
    # A file that neither is under the prefix nor touches it is not named.
    assert "app/alone.py" not in text


def test_the_neighbourhood_lines_are_codegraphs_own_entries(conn, tmp_path):
    """The tool renders ``codegraph.neighbourhood``'s entries, not a second graph."""
    tree = a_tree(tmp_path)
    _project_id, snapshot_id = a_snapshot(conn, "cg-same", tree)
    document = codegraph_store.document(conn, snapshot_id)
    expected = codegraph.neighbourhood(document, ["app/core.py"])
    assert expected, "the fixture has no neighbourhood at all"

    text, is_error = answer_text(conn, project="cg-same", path_prefix="app/core.py")

    assert is_error is False, text
    for entry in expected:
        assert any(entry["path"] in line and entry["other"] in line
                   and entry["relation"] in line and entry["via"] in line
                   for line in text.splitlines()), (entry, text)
    # One line per entry, and no entry the walk does not have.
    arrows = [line for line in text.splitlines()
              if " <- " in line or " -> " in line]
    assert len(arrows) == len(expected), text


def test_a_directory_prefix_covers_every_file_below_it(conn, tmp_path):
    a_snapshot(conn, "cg-dir", a_tree(tmp_path))

    text, _ = answer_text(conn, project="cg-dir", path_prefix="app/")

    for path in ("app/core.py", "app/api.py", "app/alone.py"):
        assert f"- file {path}" in text, text
    assert "- file tools/report.py" not in text
    # tools/report.py is a neighbour, so it is named as one.
    assert "tools/report.py:5" in text


def test_no_id_leaves_the_snapshot(conn, tmp_path):
    """Every line keys on a path; an id is the document's own."""
    a_snapshot(conn, "cg-ids", a_tree(tmp_path))

    for args in ({}, {"path_prefix": "app/"}, {"path_prefix": "nothing/"}):
        text, _ = answer_text(conn, project="cg-ids", **args)
        assert "file:" not in text, text
        assert "symbol:" not in text, text


def test_a_prefix_nothing_is_under_says_so(conn, tmp_path):
    a_snapshot(conn, "cg-none", a_tree(tmp_path))

    text, is_error = answer_text(conn, project="cg-none", path_prefix="nowhere/")

    assert is_error is False, text
    assert text.startswith(planner_tools.UNTRUSTED_HEADER + "\n")
    assert "nowhere/" in text
    assert "No element" in text


# ---------------------------------------------------------------------------
# 3. Every status is an answer
# ---------------------------------------------------------------------------


def test_an_absent_snapshot_is_said_plainly(conn, tmp_path):
    tree = tmp_path / "export"
    write(tree, "README.md", "nothing a parser reads\n")
    project_id, _ = a_snapshot(conn, "cg-absent", tree)
    assert codegraph_store.latest(conn, project_id)["status"] == "absent"

    for args in ({}, {"path_prefix": "app/"}):
        text, is_error = answer_text(conn, project="cg-absent", **args)
        assert is_error is False, text
        assert text.startswith(planner_tools.UNTRUSTED_HEADER + "\n")
        assert "status absent" in text
        assert "0 elements" in text


def test_a_refused_snapshot_carries_its_reason(conn, tmp_path):
    tree = a_tree(tmp_path)
    (tree / "escape").symlink_to("/etc/passwd")
    project_id, _ = a_snapshot(conn, "cg-refused", tree)
    latest = codegraph_store.latest(conn, project_id)
    assert latest["status"] == "refused" and latest["errors"]

    text, is_error = answer_text(conn, project="cg-refused", path_prefix="app/")

    assert is_error is False, text
    assert "status refused" in text
    assert "escape" in text


def test_a_project_with_no_snapshot_says_so(conn):
    a_project(conn, "cg-empty")

    text, is_error = answer_text(conn, project="cg-empty")

    assert is_error is False, text
    assert "no Code-Graph Snapshot" in text


def test_the_latest_row_is_the_one_answered(conn, tmp_path):
    """An older valid row is not answered in place of a newer absent one."""
    project_id, task_id = a_project(conn, "cg-latest")
    codegraph_store.record(conn, project=project_id, task=task_id, epoch=1,
                           commit="older000", tree=str(a_tree(tmp_path)))
    empty = tmp_path / "second"
    write(empty, "notes.txt", "x\n")
    codegraph_store.record(conn, project=project_id, task=task_id, epoch=2,
                           commit="newer111", tree=str(empty))

    text, _ = answer_text(conn, project="cg-latest", path_prefix="app/")

    assert "status absent" in text
    assert "newer111" in text
    assert "older000" not in text
    assert "app/core.py" not in text


def test_an_unknown_project_is_a_one_line_error(conn):
    result = call(planner_factory(conn), TOOL, project="no-such-project")
    as_owner(conn)
    assert result["isError"] is True
    assert "no-such-project" in text_of(result)
    assert "\n" not in text_of(result)


def test_a_path_prefix_that_is_not_text_is_refused(conn):
    a_project(conn, "cg-args")
    result = call(planner_factory(conn), TOOL, project="cg-args", path_prefix=7)
    as_owner(conn)
    assert result["isError"] is True
    assert "path_prefix" in text_of(result)


# ---------------------------------------------------------------------------
# 4. The cap and the scan
# ---------------------------------------------------------------------------


def test_the_answer_is_capped_between_lines(conn, tmp_path):
    tree = tmp_path / "export"
    write(tree, "pkg/__init__.py", "")
    for index in range(400):
        write(tree, f"pkg/module_with_a_rather_long_name_{index:04d}.py",
              f"def function_number_{index:04d}():\n    return {index}\n")
    a_snapshot(conn, "cg-cap", tree)

    text, is_error = answer_text(conn, project="cg-cap", path_prefix="pkg/")

    assert is_error is False, text
    assert len(text.encode("utf-8")) <= planner_tools.ANSWER_LIMIT
    assert "capped at" in text
    element_lines = [line for line in text.splitlines() if line.startswith("- ")]
    assert element_lines, text
    # Cut between lines: every line that is there is a whole one.
    assert all(line.endswith(".py") for line in element_lines), text


def test_a_hidden_character_in_a_path_is_scanned_out(conn, tmp_path):
    """A filename is repository-written text: it passes ``textscan``."""
    tree = tmp_path / "export"
    write(tree, "app/hid​den.py", "def f():\n    return 1\n")
    a_snapshot(conn, "cg-scan", tree)

    text, is_error = answer_text(conn, project="cg-scan", path_prefix="app/")

    assert is_error is False, text
    assert "​" not in text
    assert "app/hidden.py" in text


# ---------------------------------------------------------------------------
# 5. It writes nothing, and the role is the lock
# ---------------------------------------------------------------------------


class _ReadsOnly:
    """A connection that records every statement and refuses to run a write."""

    def __init__(self, inner):
        self.inner = inner
        self.statements: list = []

    def execute(self, sql, params=None):
        text = " ".join(str(sql).split())
        self.statements.append(text)
        assert text.upper().startswith("SELECT"), text
        return (self.inner.execute(sql, params) if params is not None
                else self.inner.execute(sql))

    def commit(self):
        return self.inner.commit()

    def rollback(self):
        return self.inner.rollback()


def _counts(conn) -> tuple:
    return tuple(
        conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in ("code_graph_snapshots", "tasks", "projects",
                      "architecture_snapshots"))


@pytest.mark.parametrize("args", [{}, {"path_prefix": "app/"}])
def test_the_tool_runs_selects_only_and_adds_no_row(conn, tmp_path, args):
    a_snapshot(conn, "cg-reads", a_tree(tmp_path))
    before = _counts(conn)
    conn.execute("SET ROLE tomsquad_planner")
    wrapped = _ReadsOnly(conn)

    result = planner_tools.tool_code_graph(
        {"project": "cg-reads", **args}, wrapped,
        ctx=planner_tools.ToolContext(actor="planner"))

    assert result["isError"] is False
    assert wrapped.statements, "the tool read nothing at all"
    assert any("code_graph_snapshots" in sql for sql in wrapped.statements)
    as_owner(conn)
    assert _counts(conn) == before


def test_the_planner_role_reads_the_snapshot_and_cannot_write_it(conn, tmp_path):
    project_id, _ = a_snapshot(conn, "cg-roles", a_tree(tmp_path))
    task_id = conn.execute("SELECT id FROM tasks WHERE project_id = %s",
                           (project_id,)).fetchone()[0]
    conn.commit()

    text, is_error = answer_text(conn, project="cg-roles")
    assert is_error is False, text

    writes = (
        ("INSERT INTO code_graph_snapshots (project_id, task_id, epoch, commit_sha,"
         " status, summary) VALUES (%s, %s, 9, 'x', 'absent', '{}'::jsonb)",
         (project_id, task_id)),
        ("UPDATE code_graph_snapshots SET status = 'absent'", ()),
        ("DELETE FROM code_graph_snapshots", ()),
    )
    for statement, params in writes:
        conn.execute("SET ROLE tomsquad_planner")
        conn.commit()
        with pytest.raises(psycopg.Error):
            conn.execute(statement, params)
        conn.rollback()
    as_owner(conn)

    assert conn.execute(
        "SELECT status FROM code_graph_snapshots").fetchall() == [("valid",)]


def test_the_tool_opens_no_socket(conn, tmp_path, monkeypatch):
    """No service is asked: the answer is the row the queue holds."""
    import socket

    a_snapshot(conn, "cg-socket", a_tree(tmp_path))

    def refuse(*_args, **_kwargs):
        raise AssertionError("the code_graph tool opened a socket")

    # Undone before the test ends: the fixtures' own teardown opens the
    # throwaway database again, and that is not the tool's doing.
    with monkeypatch.context() as patch:
        patch.setattr(socket, "socket", refuse)
        patch.setattr(socket, "create_connection", refuse)
        patch.setattr(socket, "getaddrinfo", refuse)

        result = planner_tools.tool_code_graph(
            {"project": "cg-socket", "path_prefix": "app/"}, conn,
            ctx=planner_tools.ToolContext(actor="planner"))

    assert result["isError"] is False


# ---------------------------------------------------------------------------
# 6. Instrumentation: the project, the status and the answer's bytes
# ---------------------------------------------------------------------------


def test_the_tool_emits_the_project_the_status_and_the_bytes(
        conn, tmp_path, monkeypatch):
    project_id, snapshot_id = a_snapshot(conn, "cg-emit", a_tree(tmp_path))
    seen: list = []

    def sink(component, kind, **fields):
        seen.append((component, kind, fields))

    monkeypatch.setattr(planner_tools.debuglog, "emit", sink)

    result = planner_tools.tool_code_graph(
        {"project": "cg-emit", "path_prefix": "app/"}, conn,
        ctx=planner_tools.ToolContext(actor="planner"))

    events = [(component, fields) for component, kind, fields in seen
              if kind == "mcp.code_graph"]
    assert len(events) == 1, seen
    component, fields = events[0]
    assert component == planner_tools.COMPONENT
    assert fields["project"] == project_id
    assert fields["status"] == "valid"
    assert fields["snapshot"] == snapshot_id
    assert fields["bytes"] == len(text_of(result).encode("utf-8"))
    # A path is repository-written text; the event carries counts, not the text.
    assert "app/core.py" not in repr(fields)


def test_an_emit_that_fails_never_costs_the_answer(conn, tmp_path, monkeypatch):
    a_snapshot(conn, "cg-emit-fails", a_tree(tmp_path))

    def explode(*_args, **_kwargs):
        raise RuntimeError("the sink is down")

    monkeypatch.setattr(planner_tools.debuglog, "emit", explode)

    result = planner_tools.tool_code_graph(
        {"project": "cg-emit-fails"}, conn,
        ctx=planner_tools.ToolContext(actor="planner"))

    assert result["isError"] is False
