"""tests/test_architecture_additions.py — the additive comparison of two models.

The Worker that adds what a Task built to the Architecture Model may only add:
every element, path glob and declared relationship of the model it started
from must be in the model it leaves, unchanged (an Implied Relationship is not
held: ``tests/test_architecture_implied.py``). The comparison is made on the two
normalised graphs, with no model and no service, by
:func:`agentctl.architecture.missing`; :func:`agentctl.architecture.added` names
what the new graph holds beyond the old, and :func:`agentctl.architecture.uncovered`
the paths no element of a graph covers.

An element is known by where it stands — its kind and name, and those of each
element that contains it — never by the number the parser gave it: a new
element written above an old one renumbers everything after it, and is still
an addition.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import architecture  # noqa: E402
from agentctl.architecture import Element, Graph, Relationship  # noqa: E402


def _element(id_, kind, name, *, parent=None, paths=(), technology="",
             description="") -> Element:
    return Element(id=id_, kind=kind, name=name, technology=technology,
                   description=description, parent=parent, paths=tuple(paths))


def _base() -> Graph:
    return Graph(
        elements=(
            _element("1", "person", "User"),
            _element("2", "softwareSystem", "Shop", paths=["src/**"]),
            _element("3", "container", "Web", parent="2", technology="Python",
                     description="The web app", paths=["src/web/**"]),
            _element("4", "container", "Store", parent="2", technology="SQLite",
                     paths=["src/store.py"]),
        ),
        relationships=(
            Relationship("1", "3", "Uses", "HTTPS"),
            Relationship("3", "4", "Reads and writes", "SQL"),
        ))


def _renumbered_with_a_new_container() -> Graph:
    """The base with a container written before the others: every id after it
    moves by one, and nothing of the base changed."""
    return Graph(
        elements=(
            _element("1", "person", "User"),
            _element("2", "softwareSystem", "Shop", paths=["src/**"]),
            _element("3", "container", "Mailer", parent="2", technology="Python",
                     paths=["src/mail/**"]),
            _element("4", "container", "Web", parent="2", technology="Python",
                     description="The web app", paths=["src/web/**"]),
            _element("5", "container", "Store", parent="2", technology="SQLite",
                     paths=["src/store.py"]),
        ),
        relationships=(
            Relationship("1", "4", "Uses", "HTTPS"),
            Relationship("4", "5", "Reads and writes", "SQL"),
            Relationship("4", "3", "Sends mail through", ""),
        ))


def test_the_same_graph_misses_nothing_and_adds_nothing():
    assert architecture.missing(_base(), _base()) == []
    assert architecture.added(_base(), _base()) == {"elements": [], "relationships": []}


def test_an_element_written_above_the_others_is_an_addition_not_a_change():
    after = _renumbered_with_a_new_container()

    assert architecture.missing(_base(), after) == []
    assert architecture.added(_base(), after) == {
        "elements": ["Shop / Mailer (container)"],
        "relationships": ["Shop / Web -> Shop / Mailer: Sends mail through"]}


def test_a_glob_added_to_an_existing_element_is_an_addition():
    base = _base()
    elements = list(base.elements)
    elements[3] = _element("4", "container", "Store", parent="2", technology="SQLite",
                           paths=["src/store.py", "src/store_extra.py"])
    after = Graph(tuple(elements), base.relationships)

    assert architecture.missing(base, after) == []
    assert architecture.added(base, after)["elements"] == []


def test_a_removed_element_is_missing():
    base = _base()
    after = Graph(base.elements[:3], base.relationships[:1])

    missing = architecture.missing(base, after)

    assert any("Shop / Store" in line and "removed" in line for line in missing)
    # Its relationship went with it, and is named too.
    assert any("Shop / Web -> Shop / Store" in line for line in missing)


def test_a_renamed_element_is_missing():
    base = _base()
    elements = list(base.elements)
    elements[2] = _element("3", "container", "Website", parent="2",
                           technology="Python", description="The web app",
                           paths=["src/web/**"])
    after = Graph(tuple(elements), base.relationships)

    assert any("Shop / Web" in line for line in architecture.missing(base, after))


def test_a_changed_description_or_technology_is_an_alteration():
    base = _base()
    for changed in ({"description": "Another text"}, {"technology": "Go"}):
        fields = {"technology": "Python", "description": "The web app", **changed}
        elements = list(base.elements)
        elements[2] = _element("3", "container", "Web", parent="2",
                               paths=["src/web/**"], **fields)
        missing = architecture.missing(base, Graph(tuple(elements), base.relationships))
        assert len(missing) == 1 and "Shop / Web" in missing[0] \
            and "altered" in missing[0], missing


def test_a_removed_or_replaced_path_glob_is_an_alteration():
    base = _base()
    elements = list(base.elements)
    elements[2] = _element("3", "container", "Web", parent="2", technology="Python",
                           description="The web app", paths=["src/site/**"])
    missing = architecture.missing(base, Graph(tuple(elements), base.relationships))

    assert len(missing) == 1 and "`src/web/**`" in missing[0]


def test_a_moved_element_is_missing_where_it_was():
    base = _base()
    elements = list(base.elements)
    # Store moved out of the system to the top level.
    elements[3] = _element("4", "softwareSystem", "Store", technology="SQLite",
                           paths=["src/store.py"])
    after = Graph(tuple(elements), base.relationships)

    assert any("Shop / Store" in line for line in architecture.missing(base, after))


def test_a_changed_relationship_is_missing():
    base = _base()
    after = Graph(base.elements, (Relationship("1", "3", "Uses", "HTTPS"),
                                  Relationship("3", "4", "Reads", "SQL")))

    missing = architecture.missing(base, after)

    assert missing == ["the relationship Shop / Web -> Shop / Store"
                       " (Reads and writes, SQL) is removed or altered"]


def test_the_comparison_reads_ids_as_text():
    """The snapshot's JSON may give an id as a number and the parse as text."""
    base = _base()
    numeric = Graph(
        tuple(Element(id=int(element.id), kind=element.kind, name=element.name,
                      technology=element.technology, description=element.description,
                      parent=None if element.parent is None else int(element.parent),
                      paths=element.paths) for element in base.elements),
        tuple(Relationship(int(item.source), int(item.destination), item.description,
                           item.technology) for item in base.relationships))

    assert architecture.missing(numeric, base) == []
    assert architecture.missing(base, numeric) == []


def test_uncovered_names_the_paths_no_element_covers_in_their_order():
    graph = _base()

    assert architecture.uncovered(graph, ["src/web/app.py", "docs/a.md", "lib/x.py"]) \
        == ["docs/a.md", "lib/x.py"]
    assert architecture.uncovered(graph, []) == []


def test_the_comparison_survives_a_round_trip_through_json():
    after = _renumbered_with_a_new_container()

    again = Graph.from_json(after.to_json())

    assert architecture.missing(_base(), again) == []
    assert architecture.added(_base(), again) == architecture.added(_base(), after)


def test_of_two_identical_relationships_removing_one_is_a_removal():
    base = _base()
    doubled = Graph(base.elements, base.relationships + base.relationships[1:])

    assert architecture.missing(doubled, doubled) == []
    assert len(architecture.missing(doubled, base)) == 1
