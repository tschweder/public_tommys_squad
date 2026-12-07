"""tests/test_architecture_diagram.py — the panel's diagram.

The Docs tab's Architecture section shows an opted-in project's latest snapshot
as Mermaid *text*. The diagram adds the picture: a layout the panel
computes itself from the snapshot's own normalised graph, drawn by the view as
SVG whose every text is set as text.

Two properties are the whole point and are what this module proves:

* the layout is a **pure function of the graph** — no file, no database, no
  network, no clock, no random source — so the same model always draws the same
  picture, and the sealed ``structurizr`` service is asked for nothing;
* the view renders it as **text, never as HTML** — the rule ``ui.js`` states for
  every answer the panel receives.

The route's own key is asserted beside the answer's other keys in
``tests/test_architecture_panel.py``; the drawn view is asserted in
``tests/browser/test_panel_architecture.py``, which runs in the ``browser``
service and never in ``check``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import architecture  # noqa: E402
from planner_panel.routes import docs as docs_routes  # noqa: E402

VIEW = ROOT / "planner_panel" / "public" / "view-docs.js"

#: One normalised graph, the shape ``architecture.normalise()`` records: two
#: people-less halves — a person, the system under design with two containers and
#: a component, and one external software system. The last relationship names an
#: id the graph does not hold, which is the case a drawn edge must skip.
GRAPH = {
    "elements": [
        {"id": 1, "kind": "person", "name": "User", "technology": "",
         "description": "A user", "parent": None, "paths": []},
        {"id": 2, "kind": "softwareSystem", "name": "Demo System",
         "technology": "", "description": "The system", "parent": None,
         "paths": ["app/**"]},
        {"id": 3, "kind": "container", "name": "Web", "technology": "Python",
         "description": "The web app", "parent": 2, "paths": ["app/web/**"]},
        {"id": 4, "kind": "container", "name": "Database",
         "technology": "PostgreSQL", "description": "The store", "parent": 2,
         "paths": []},
        {"id": 5, "kind": "component", "name": "Auth", "technology": "",
         "description": "Login", "parent": 3, "paths": ["app/auth/**"]},
        {"id": 6, "kind": "softwareSystem", "name": "Tile Server",
         "technology": "", "description": "An external service", "parent": None,
         "paths": []},
    ],
    "relationships": [
        {"source": 1, "destination": 2, "description": "Uses",
         "technology": "HTTPS"},
        {"source": 5, "destination": 4, "description": "Reads",
         "technology": "SQL"},
        {"source": 3, "destination": 6, "description": "Loads tiles",
         "technology": "HTTPS"},
        {"source": 99, "destination": 2, "description": "A ghost",
         "technology": ""},
    ],
}

NODE_KEYS = {"id", "kind", "name", "detail", "x", "y", "w", "h"}
EDGE_KEYS = {"number", "from", "to", "description", "technology", "path",
             "label_x", "label_y"}


def graph(data=None) -> architecture.Graph:
    return architecture.Graph.from_json(data if data is not None else GRAPH)


def nodes_by_id(diagram) -> dict:
    return {node["id"]: node for node in diagram["nodes"]}


# --- the layout is a pure function of the graph ----------------------------------


def test_the_diagram_is_pure_and_deterministic():
    """Two calls over the same graph give the same picture, and it is JSON."""
    first = docs_routes.diagram(graph())
    second = docs_routes.diagram(graph())

    assert first == second
    assert json.loads(json.dumps(first)) == first
    # A fresh Graph object built from the same document is the same picture:
    # nothing here depends on object identity, a clock or a random source.
    assert docs_routes.diagram(architecture.Graph.from_json(dict(GRAPH))) == first


def test_an_empty_graph_gives_none():
    assert docs_routes.diagram(architecture.Graph.from_json(
        {"elements": [], "relationships": []})) is None


# --- what the picture holds -------------------------------------------------------


def test_every_element_is_one_node_inside_the_canvas():
    diagram = docs_routes.diagram(graph())

    assert set(diagram.keys()) == {"width", "height", "nodes", "edges"}
    assert all(set(node.keys()) == NODE_KEYS for node in diagram["nodes"])
    assert [node["id"] for node in diagram["nodes"]] == ["1", "2", "3", "4", "5", "6"]
    assert len(diagram["nodes"]) == len(GRAPH["elements"])
    for node in diagram["nodes"]:
        assert isinstance(node["id"], str)
        assert node["x"] >= 0 and node["y"] >= 0
        assert node["x"] + node["w"] <= diagram["width"], node
        assert node["y"] + node["h"] <= diagram["height"], node


def test_every_node_carries_its_name_and_a_detail_line():
    diagram = docs_routes.diagram(graph())
    nodes = nodes_by_id(diagram)

    assert nodes["1"]["name"] == "User" and nodes["1"]["kind"] == "person"
    assert nodes["2"]["name"] == "Demo System"
    assert nodes["3"]["detail"] == "Python"          # a container's technology
    assert nodes["1"]["detail"] == "person"          # everyone else's kind
    assert nodes["2"]["detail"] == "system"
    assert all(node["name"] for node in diagram["nodes"])


def test_no_two_node_boxes_overlap():
    diagram = docs_routes.diagram(graph())
    boxes = [(node["x"], node["y"], node["x"] + node["w"], node["y"] + node["h"])
             for node in diagram["nodes"]]

    for index, first in enumerate(boxes):
        for second in boxes[index + 1:]:
            apart = (first[2] <= second[0] or second[2] <= first[0]
                     or first[3] <= second[1] or second[3] <= first[1])
            assert apart, (first, second)


def test_every_relationship_with_both_ends_is_one_numbered_edge():
    diagram = docs_routes.diagram(graph())

    assert set(diagram.keys()) == {"width", "height", "nodes", "edges"}
    assert [edge["number"] for edge in diagram["edges"]] == [1, 2, 3]
    for edge in diagram["edges"]:
        assert set(edge.keys()) == EDGE_KEYS
        assert edge["from"] in nodes_by_id(diagram), edge
        assert edge["to"] in nodes_by_id(diagram), edge
    assert [edge["description"] for edge in diagram["edges"]] == [
        "Uses", "Reads", "Loads tiles"]
    assert diagram["edges"][0]["technology"] == "HTTPS"


def test_a_relationship_naming_an_unknown_id_is_skipped_not_drawn():
    """The ghost edge consumes no number and appears nowhere."""
    diagram = docs_routes.diagram(graph())

    assert len(diagram["edges"]) == 3
    assert "A ghost" not in json.dumps(diagram)
    assert all(edge["to"] in nodes_by_id(diagram) for edge in diagram["edges"])


def test_the_same_graph_places_an_element_in_the_same_place():
    """A second graph with one element fewer moves nothing already placed."""
    fewer = {"elements": GRAPH["elements"][:5], "relationships": []}
    full = nodes_by_id(docs_routes.diagram(graph()))
    part = nodes_by_id(docs_routes.diagram(graph(fewer)))

    for element_id, node in part.items():
        assert (node["x"], node["y"]) == (full[element_id]["x"], full[element_id]["y"])


def test_a_model_with_no_containers_still_places_its_system():
    """The system under design is not the one an external service would be."""
    only = {"elements": [GRAPH["elements"][0], GRAPH["elements"][1]],
            "relationships": []}
    with_containers = nodes_by_id(docs_routes.diagram(graph()))
    without = nodes_by_id(docs_routes.diagram(graph(only)))

    assert without["2"]["x"] == with_containers["2"]["x"]
    assert without["1"]["x"] < without["2"]["x"]


# --- the view draws text, never HTML ----------------------------------------------


def test_the_view_builds_the_svg_from_dom_nodes_and_never_html():
    """``ui.js``'s rule, pinned for this view: API data is text, never HTML."""
    source = VIEW.read_text(encoding="utf-8")

    assert "createElementNS" in source, "the diagram is not built as SVG nodes"
    assert "innerHTML" not in source, "the view writes HTML from an answer"
    assert "diagram" in source and "svg" in source
