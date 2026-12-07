"""tests/test_codegraph_diagram.py — the code graph as a picture.

The Docs tab's Code graph section shows a project's latest Code-Graph
Snapshot as a status and two counts. This file pins the picture, on
the architecture diagram's terms: a layout the panel computes itself from the snapshot's own stored
graph, and an SVG the view builds from DOM nodes whose every text is set as text.

What this module proves:

1. the layout is a **pure, deterministic function of the graph** — every element
   placed once, no two boxes meeting, every relationship whose two ends are
   elements drawn once and numbered from 1 in the graph's own order;
2. **no id leaves the snapshot**: a node is keyed by its place
   in the picture and named by its path, never by the document's own id;
3. the route's ``diagram`` key is ``null`` unless the status is ``valid`` and the
   graph holds an element — and the document's bytes are read for a ``valid`` row
   only, from the Queue, with no socket, no extraction and no write;
4. the view builds the SVG from ``createElementNS`` nodes and sets every text as
   text, never as HTML, and the section's list is still there.

The seven fact keys are asserted in ``tests/test_codegraph_panel.py``;
the diagram's key is the eighth.
"""

from __future__ import annotations

import http.client
import json
import socket
import sys
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import codegraph, codegraph_store  # noqa: E402
from planner_panel import app  # noqa: E402
from planner_panel.routes import docs as docs_routes  # noqa: E402

VIEW = ROOT / "planner_panel" / "public" / "view-docs.js"
SLUG = "drawnproj"
COMMIT = "d" * 40

#: One document in ``codegraph.extract``'s own shape: three files, three
#: declarations, an import and two calls between elements, and one import whose
#: destination (``module:requests``) names no element — the edge a picture skips.
GRAPH = {
    "elements": [
        {"id": "file:app/core.py", "kind": "file", "name": "core.py",
         "source_file": "app/core.py"},
        {"id": "symbol:app/core.py:function:compute", "kind": "function",
         "name": "compute", "source_file": "app/core.py"},
        {"id": "symbol:app/core.py:class:Engine", "kind": "class",
         "name": "Engine", "source_file": "app/core.py"},
        {"id": "file:app/api.py", "kind": "file", "name": "api.py",
         "source_file": "app/api.py"},
        {"id": "symbol:app/api.py:function:handle", "kind": "function",
         "name": "handle", "source_file": "app/api.py"},
        {"id": "file:app/__init__.py", "kind": "file", "name": "__init__.py",
         "source_file": "app/__init__.py"},
    ],
    "relationships": [
        {"source": "file:app/api.py", "destination": "file:app/core.py",
         "relation": "imports", "confidence": "EXTRACTED",
         "via_file": "app/api.py", "via_location": 1},
        {"source": "file:app/api.py", "destination": "module:requests",
         "relation": "imports", "confidence": "EXTRACTED",
         "via_file": "app/api.py", "via_location": 2},
        {"source": "file:app/api.py",
         "destination": "symbol:app/core.py:function:compute",
         "relation": "calls", "confidence": "INFERRED",
         "via_file": "app/api.py", "via_location": 5},
        {"source": "file:app/api.py",
         "destination": "symbol:app/core.py:class:Engine",
         "relation": "calls", "confidence": "INFERRED",
         "via_file": "app/api.py", "via_location": 6},
    ],
}

NODE_KEYS = {"key", "kind", "name", "path", "x", "y", "w", "h"}
EDGE_KEYS = {"number", "from", "to", "relation", "confidence", "via_file",
             "via_location", "path", "label_x", "label_y"}

#: The seven fact keys and the diagram's one.
ANSWER_KEYS = {"enabled", "status", "commit", "created_at", "errors", "elements",
               "relationships", "diagram"}


def graph(data=None) -> codegraph.Graph:
    return codegraph.Graph.from_json(data if data is not None else GRAPH)


def a_large_document(files=57, declarations=7) -> dict:
    elements, relationships = [], []
    for index in range(files):
        path = f"pkg/module_{index:03d}.py"
        elements.append({"id": f"file:{path}", "kind": "file",
                         "name": f"module_{index:03d}.py", "source_file": path})
        for number in range(index % declarations):
            elements.append({"id": f"symbol:{path}:function:f{number}",
                             "kind": "function", "name": f"f{number}",
                             "source_file": path})
        if index:
            relationships.append({
                "source": f"file:{path}",
                "destination": f"file:pkg/module_{index - 1:03d}.py",
                "relation": "imports", "confidence": "EXTRACTED",
                "via_file": path, "via_location": 1})
    return {"elements": elements, "relationships": relationships}


def assert_no_overlap(diagram) -> None:
    boxes = sorted((node["x"], node["y"], node["x"] + node["w"],
                    node["y"] + node["h"]) for node in diagram["nodes"])
    for index, first in enumerate(boxes):
        for second in boxes[index + 1:]:
            apart = (first[2] <= second[0] or second[2] <= first[0]
                     or first[3] <= second[1] or second[3] <= first[1])
            assert apart, (first, second)


# --- 1. the layout is a pure function of the graph ------------------------------


def test_the_diagram_is_pure_and_deterministic():
    first = docs_routes.code_diagram(graph())
    second = docs_routes.code_diagram(graph())

    assert first == second
    assert json.loads(json.dumps(first)) == first
    assert docs_routes.code_diagram(
        codegraph.Graph.from_json(json.dumps(GRAPH))) == first


def test_an_empty_graph_gives_none():
    assert docs_routes.code_diagram(codegraph.Graph.from_json(
        {"elements": [], "relationships": []})) is None


def test_every_element_is_placed_once_inside_the_canvas():
    diagram = docs_routes.code_diagram(graph())

    assert set(diagram) == {"width", "height", "nodes", "edges"}
    assert len(diagram["nodes"]) == len(GRAPH["elements"])
    assert all(set(node) == NODE_KEYS for node in diagram["nodes"])
    # One node per element, in the graph's own order, each keyed once.
    assert [node["key"] for node in diagram["nodes"]] == [
        f"n{index}" for index in range(1, len(GRAPH["elements"]) + 1)]
    assert [(node["kind"], node["name"], node["path"])
            for node in diagram["nodes"]] == [
        (element["kind"], element["name"], element["source_file"])
        for element in GRAPH["elements"]]
    for node in diagram["nodes"]:
        assert all(isinstance(node[key], int) for key in ("x", "y", "w", "h"))
        assert node["w"] > 0 and node["h"] > 0
        assert node["x"] >= 0 and node["y"] >= 0
        assert node["x"] + node["w"] <= diagram["width"], node
        assert node["y"] + node["h"] <= diagram["height"], node


def test_no_two_boxes_overlap():
    assert_no_overlap(docs_routes.code_diagram(graph()))


def test_a_declaration_sits_under_its_own_file():
    nodes = {(node["kind"], node["name"]): node
             for node in docs_routes.code_diagram(graph())["nodes"]}
    core, api = nodes[("file", "core.py")], nodes[("file", "api.py")]
    compute, engine = nodes[("function", "compute")], nodes[("class", "Engine")]
    handle = nodes[("function", "handle")]

    assert core["y"] < compute["y"] < engine["y"]
    assert compute["x"] > core["x"] and engine["x"] == compute["x"]
    assert compute["x"] + compute["w"] == core["x"] + core["w"]
    assert api["y"] < handle["y"]
    # Two files never share a stack: a declaration is nearer its own file.
    assert (core["x"], core["y"]) != (api["x"], api["y"])


def test_a_large_graph_places_every_element_once_and_apart():
    document = a_large_document()
    diagram = docs_routes.code_diagram(graph(document))

    assert len(diagram["nodes"]) == len(document["elements"])
    assert len({node["key"] for node in diagram["nodes"]}) == len(diagram["nodes"])
    assert_no_overlap(diagram)
    for node in diagram["nodes"]:
        assert node["x"] + node["w"] <= diagram["width"]
        assert node["y"] + node["h"] <= diagram["height"]
    # More than one column is used: the picture is a grid, not one long list.
    assert len({node["x"] for node in diagram["nodes"]
                if node["kind"] == "file"}) > 1
    assert [edge["number"] for edge in diagram["edges"]] == list(
        range(1, len(document["relationships"]) + 1))


def test_a_declaration_whose_file_is_not_an_element_is_still_placed():
    document = {"elements": [
        {"id": "symbol:lost.py:function:orphan", "kind": "function",
         "name": "orphan", "source_file": "lost.py"},
        {"id": "file:a.py", "kind": "file", "name": "a.py", "source_file": "a.py"},
        {"id": "file:a.py", "kind": "file", "name": "a.py", "source_file": "a.py"},
    ], "relationships": []}
    diagram = docs_routes.code_diagram(graph(document))

    assert [node["key"] for node in diagram["nodes"]] == ["n1", "n2", "n3"]
    assert_no_overlap(diagram)


# --- every relationship numbered -------------------------------------------------


def test_every_relationship_with_both_ends_is_one_numbered_edge():
    diagram = docs_routes.code_diagram(graph())
    keys = {node["key"] for node in diagram["nodes"]}

    assert [edge["number"] for edge in diagram["edges"]] == [1, 2, 3]
    for edge in diagram["edges"]:
        assert set(edge) == EDGE_KEYS
        assert edge["from"] in keys and edge["to"] in keys, edge
        assert edge["path"].startswith("M ") and " C " in edge["path"]
        assert isinstance(edge["label_x"], int) and isinstance(edge["label_y"], int)
        assert 0 <= edge["label_x"] <= diagram["width"]
        assert 0 <= edge["label_y"] <= diagram["height"]
    assert [(edge["relation"], edge["via_file"], edge["via_location"])
            for edge in diagram["edges"]] == [
        ("imports", "app/api.py", 1), ("calls", "app/api.py", 5),
        ("calls", "app/api.py", 6)]
    assert diagram["edges"][0]["confidence"] == "EXTRACTED"
    # The ends are the elements the relationship names: api.py -> core.py, then
    # api.py -> compute.
    by_key = {node["key"]: node for node in diagram["nodes"]}
    first, second = diagram["edges"][0], diagram["edges"][1]
    assert by_key[first["from"]]["name"] == "api.py"
    assert by_key[first["to"]]["name"] == "core.py"
    assert by_key[second["to"]]["name"] == "compute"


def test_a_relationship_naming_no_element_is_skipped_and_takes_no_number():
    diagram = docs_routes.code_diagram(graph())

    assert len(diagram["edges"]) == 3
    assert "requests" not in json.dumps(diagram)


# --- 2. no id leaves the snapshot -------------------------------


def test_no_snapshot_id_is_in_the_picture():
    text = json.dumps(docs_routes.code_diagram(graph()))

    for element in GRAPH["elements"]:
        assert element["id"] not in text, element["id"]
    assert "symbol:" not in text and "file:" not in text
    assert "id" not in NODE_KEYS


# --- 3. the route's key ----------------------------------------------------------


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


class _Deps:
    def __init__(self, connection):
        self._connection = connection

    @contextmanager
    def db(self):
        yield self._connection


def _handle(connection, slug=SLUG):
    handler = docs_routes._codegraph_handler(_Deps(connection))
    response = handler(app.Request(method="GET",
                                   path=f"/api/projects/{slug}/codegraph",
                                   params={"slug": slug}))
    return response.status, json.loads(response.body)


def write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def a_tree(root: Path) -> Path:
    tree = root / "export"
    write(tree, "app/__init__.py", "")
    write(tree, "app/core.py", "def compute(value):\n    return value * 2\n")
    write(tree, "app/api.py",
          "from app.core import compute\n\n\n"
          "def handle(request):\n    return compute(request)\n")
    return tree


def seed(conn, tree) -> dict:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (SLUG, f"{SLUG}-repo")).fetchone()[0]
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, 'a task', 'true', 'builder', 'reviewing') RETURNING id",
        (project_id,)).fetchone()[0]
    conn.commit()
    snapshot_id = codegraph_store.record(conn, project=project_id, task=task_id,
                                         epoch=1, commit=COMMIT, tree=str(tree))
    return {"project": project_id, "task": task_id, "snapshot": snapshot_id}


def _explode(*_args, **_kwargs):
    raise AssertionError("the codegraph route did something it must not")


def test_a_valid_snapshot_answers_the_diagram_of_its_own_graph(conn, tmp_path):
    seeded = seed(conn, a_tree(tmp_path))
    document = codegraph_store.document(conn, seeded["snapshot"])

    status, data = _handle(conn)

    assert status == 200, data
    assert set(data) == ANSWER_KEYS
    assert data["status"] == "valid"
    diagram = data["diagram"]
    assert diagram == docs_routes.code_diagram(codegraph.Graph.from_json(document))
    # The picture and the list are one snapshot: every element is a node.
    assert len(diagram["nodes"]) == data["elements"] == len(document["elements"])
    assert 0 < len(diagram["edges"]) <= data["relationships"]
    assert {node["path"] for node in diagram["nodes"]} == {
        "app/__init__.py", "app/core.py", "app/api.py"}
    assert {"compute", "handle"} <= {node["name"] for node in diagram["nodes"]}


def test_the_key_is_null_for_a_refused_snapshot(conn, tmp_path, monkeypatch):
    tree = a_tree(tmp_path)
    (tree / "escape").symlink_to("/etc/passwd")
    seed(conn, tree)
    # A row that is not valid recorded no document: its bytes are not asked for.
    monkeypatch.setattr(codegraph_store, "document", _explode)

    status, data = _handle(conn)

    assert status == 200, data
    assert set(data) == ANSWER_KEYS
    assert data["status"] == "refused"
    assert "escape" in data["errors"]
    assert data["diagram"] is None


def test_the_key_is_null_for_an_absent_snapshot_and_for_no_row(conn, tmp_path,
                                                               monkeypatch):
    monkeypatch.setattr(codegraph_store, "document", _explode)
    tree = tmp_path / "empty"
    write(tree, "README.md", "nothing a parser reads\n")
    seeded = seed(conn, tree)

    status, data = _handle(conn)
    assert status == 200, data
    assert data["status"] == "absent" and data["diagram"] is None

    conn.execute("DELETE FROM code_graph_snapshots WHERE id = %s",
                 (seeded["snapshot"],))
    conn.commit()
    status, data = _handle(conn)
    assert status == 200, data
    assert set(data) == ANSWER_KEYS
    assert data["status"] is None and data["diagram"] is None


def test_a_snapshot_whose_bytes_disagree_is_no_picture_and_no_500(conn, tmp_path):
    seeded = seed(conn, a_tree(tmp_path))
    conn.execute("UPDATE code_graph_snapshots SET document_sha256 = %s"
                 " WHERE id = %s", ("0" * 64, seeded["snapshot"]))
    conn.commit()

    status, data = _handle(conn)

    assert status == 200, data
    assert data["status"] == "valid"
    assert data["elements"] > 0          # the list is the row's own summary
    assert data["diagram"] is None


def test_the_picture_is_drawn_from_the_queue_alone(conn, tmp_path, monkeypatch):
    """No socket, no extraction, no walk and no write: the stored graph only."""
    seed(conn, a_tree(tmp_path))
    conn.execute("SET ROLE tomsquad_panel")
    wrapped = _ReadsOnly(conn)

    with monkeypatch.context() as patch:
        patch.setattr(socket, "socket", _explode)
        patch.setattr(socket, "create_connection", _explode)
        patch.setattr(socket, "getaddrinfo", _explode)
        patch.setattr(http.client, "HTTPConnection", _explode)
        patch.setattr(http.client, "HTTPSConnection", _explode)
        patch.setattr(codegraph, "extract", _explode)
        patch.setattr(codegraph, "prescreen", _explode)
        patch.setattr(codegraph, "neighbourhood", _explode)
        patch.setattr(codegraph, "excerpt", _explode)

        status, data = _handle(wrapped)

    assert status == 200, data
    assert data["diagram"]["nodes"]
    assert all("code_graph_snapshots" in sql or "projects" in sql
               for sql in wrapped.statements), wrapped.statements
    conn.rollback()
    conn.execute("RESET ROLE")
    assert conn.execute(
        "SELECT count(*) FROM code_graph_snapshots").fetchone()[0] == 1


def test_the_route_module_draws_with_no_library():
    """The standard library, the driver the module already had, and this repo."""
    source = (ROOT / "planner_panel" / "routes" / "docs.py").read_text(
        encoding="utf-8")
    imported = set()
    for line in source.splitlines():
        if line.startswith("import "):
            imported.add(line.split()[1].split(".")[0])
        elif line.startswith("from ") and not line.startswith("from ."):
            imported.add(line.split()[1].split(".")[0])

    assert imported <= {"__future__", "json", "posixpath", "psycopg", "agentctl"}


# --- 4. the view draws text, never HTML ------------------------------------------


def _view_function(name: str) -> str:
    source = VIEW.read_text(encoding="utf-8")
    start = source.index(f"    {name}(")
    return source[start:source.index("\n    },\n", start)]


def test_the_view_draws_the_answers_diagram():
    section = _view_function("codeGraphSnapshot")

    assert "g.diagram" in section
    assert "this.codeGraphDiagram(g.diagram)" in section


def test_the_view_builds_the_svg_from_dom_nodes_and_sets_text_as_text():
    source = VIEW.read_text(encoding="utf-8")
    drawing = _view_function("codeGraphDiagram")

    assert "createElementNS" in source
    assert "svgEl('svg'" in drawing and "svgEl('text'" in drawing
    assert "textContent" in drawing
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML",
                      "document.write", "DOMParser", "createContextualFragment"):
        assert forbidden not in source, forbidden
    # The picture asks nobody for anything: the layout is the answer's own.
    for forbidden in ("fetch(", "XMLHttpRequest", "TS.api.", "import("):
        assert forbidden not in drawing, forbidden


def test_the_sections_list_is_still_there():
    section = _view_function("codeGraphSnapshot")

    for label in ("'Status'", "'Commit'", "'Elements'", "'Relationships'",
                  "'Recorded'"):
        assert label in section, label
    assert "g.errors" in section
