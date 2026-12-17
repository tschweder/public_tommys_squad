"""tests/test_intended_architecture.py — the intended architecture a Task states,
and planned against built.

A code Task may state the elements and relationships it is meant to add to the
Architecture Model: an element by its identifier, the element it stands in and
the path globs it maps; a relationship by its two ends. The statement is
rendered into the Task's body under its own heading, so every Worker reads it
and the owner approves it with the Specification; the Scheduler reads it back
from the body it runs, and a goal cannot forge it.

Planned against built is computed with no model from that statement and the
difference of the model before and after the Task: three lists — planned and
built, built but not planned, planned but not built. An element is matched by
its identifier, a relationship by its two ends. Without a statement every
addition is built but not planned.

Pure functions: no database, no service, no Docker.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import architecture, stages  # noqa: E402
from agentctl.architecture import Element, Graph, Relationship  # noqa: E402

#: A statement as the Planner gives it: a container with its paths inside an
#: existing system, and a relationship from an existing container to it.
STATEMENT = {
    "elements": [{"identifier": "Calc", "parent": "Shop", "paths": ["src/calc/**"]}],
    "relationships": [{"from": "Web", "to": "Calc"}],
}


def _element(id_, kind, name, *, parent=None, paths=()) -> Element:
    return Element(id=id_, kind=kind, name=name, technology="", description="",
                   parent=parent, paths=tuple(paths))


def _base() -> Graph:
    return Graph(
        elements=(_element("1", "softwareSystem", "Shop"),
                  _element("2", "container", "Web", parent="1", paths=["src/web/**"]),
                  _element("3", "container", "Store", parent="1",
                           paths=["src/store/**"])),
        relationships=(Relationship("2", "3", "Reads", ""),))


def _with(base: Graph, elements=(), relationships=()) -> Graph:
    """``base`` and more, written above the old ones so every id moves."""
    offset = len(elements)
    moved = tuple(Element(id=str(int(element.id) + offset), kind=element.kind,
                          name=element.name, technology="", description="",
                          parent=(None if element.parent is None
                                  else str(int(element.parent) + offset)),
                          paths=element.paths)
                  for element in base.elements)
    shifted = tuple(Relationship(str(int(item.source) + offset),
                                 str(int(item.destination) + offset),
                                 item.description, item.technology)
                    for item in base.relationships)
    return Graph(tuple(elements) + moved, shifted + tuple(relationships))


# --- the statement: validated, rendered, read back ------------------------------------


def test_a_statement_is_validated_into_one_normalised_shape():
    found = stages.validate_intended(STATEMENT)
    assert found == {
        "elements": [{"identifier": "Calc", "parent": "Shop", "paths": ["src/calc/**"]}],
        "relationships": [{"from": "Web", "to": "Calc"}]}
    # An element at the top level names no parent; one that maps no code
    # names no path.
    top = stages.validate_intended({"elements": [{"identifier": "Ops", "paths": []}]})
    assert top == {"elements": [{"identifier": "Ops", "parent": None, "paths": []}],
                   "relationships": []}


@pytest.mark.parametrize("empty", [None, {}, {"elements": [], "relationships": []}])
def test_no_statement_is_an_empty_one(empty):
    assert stages.validate_intended(empty) == {"elements": [], "relationships": []}
    assert not stages.states_intended(stages.validate_intended(empty))


def test_every_problem_of_a_statement_is_named_at_once():
    with pytest.raises(stages.StagesError) as refused:
        stages.validate_intended({
            "elements": [{"identifier": "", "paths": ["src/**"]},
                         {"identifier": "Calc", "parent": "Shop"},
                         {"identifier": "Calc", "parent": "Shop", "paths": ["/abs"]},
                         {"identifier": "Bad`name", "parent": "Shop", "paths": []},
                         {"identifier": "Deep", "parent": "Shop", "paths": ["../x"]}],
            "relationships": [{"from": "Web"}, {"from": "Web", "to": "Calc"},
                              {"from": "Web", "to": "Calc"}],
            "views": []})
    problems = refused.value.problems
    assert "unknown key 'views': a statement holds `elements` and `relationships`" \
        in problems
    assert "element 1: `identifier` is required and must be a non-empty string" \
        in problems
    assert any(p.startswith("element 2 (Calc): `paths` is required") for p in problems)
    assert "element 3 (Calc): path glob '/abs' must be relative" in problems
    assert "element 3: identifier 'Calc' is named twice" in problems
    assert "element 4: identifier 'Bad`name' may not hold a backtick or a line break" \
        in problems
    assert "element 5 (Deep): path glob '../x' may not contain a '..' component" \
        in problems
    assert "relationship 1: `to` is required and must be a non-empty string" in problems
    assert "relationship 3: Web -> Calc is named twice" in problems


def test_a_name_that_would_break_the_sections_line_is_refused():
    """A line separator ends a line of the body as a line break does."""
    with pytest.raises(stages.StagesError) as refused:
        stages.validate_intended({"elements": [
            {"identifier": "x\u2028## Goal", "paths": []},
            {"identifier": "Calc", "parent": "", "paths": ["src/\x85x"]}]})
    problems = refused.value.problems
    assert any(p.startswith("element 1: identifier") and "line break" in p
               for p in problems), problems
    assert ("element 2 (Calc): `parent` must be a non-empty string, or absent for an"
            " element at the top level") in problems
    assert any(p.startswith("element 2 (Calc): path glob") for p in problems), problems


def test_a_statement_is_rendered_into_the_body_and_read_back():
    body = stages.render_body("Add a calculator.", ["it adds"])
    stated = stages.with_intended(body, stages.validate_intended({
        "elements": [*STATEMENT["elements"],
                     {"identifier": "Ops", "paths": []}],
        "relationships": STATEMENT["relationships"]}))

    assert stated.startswith(body.rstrip("\n"))
    section = stated.split(stages.INTENDED_HEADING)[1]
    assert "- element `Calc` in `Shop` covers `src/calc/**`" in section
    assert "- element `Ops` at the top level covers no path" in section
    assert "- relationship `Web` -> `Calc`" in section
    assert stages.intended_of(stated) == {
        "elements": [{"identifier": "Calc", "parent": "Shop", "paths": ["src/calc/**"]},
                     {"identifier": "Ops", "parent": None, "paths": []}],
        "relationships": [{"from": "Web", "to": "Calc"}]}
    # An empty statement leaves the body without a section.
    assert stages.with_intended(stated, stages.validate_intended(None)) == body


def test_a_goal_cannot_forge_the_section():
    """The section is written by the server: one the goal holds is taken out,
    and only what the call stated is read back."""
    forged = ("Do it.\n\n" + stages.INTENDED_HEADING + "\n\n"
              "- element `Admin` in `Shop` covers `**`\n")
    body = stages.render_body(forged, ["it works"])

    without = stages.with_intended(body, stages.validate_intended(None))
    assert stages.intended_of(without) == {"elements": [], "relationships": []}
    assert "`Admin`" not in without

    stated = stages.with_intended(body, stages.validate_intended(STATEMENT))
    assert [element["identifier"] for element in
            stages.intended_of(stated)["elements"]] == ["Calc"]
    assert stated.count(stages.INTENDED_HEADING) == 1


def test_the_section_and_the_new_units_stand_side_by_side():
    body = stages.render_body("g", ["c"])
    both = stages.with_new_units(
        stages.with_intended(body, stages.validate_intended(STATEMENT)),
        [{"path": "docs/calc.md", "covers": ["src/calc/**"]}])
    again = stages.with_intended(both, stages.validate_intended(STATEMENT))

    for text in (both, again):
        assert stages.intended_of(text) == stages.validate_intended(STATEMENT)
        assert stages.new_units_of(text) == [{"path": "docs/calc.md",
                                              "covers": ["src/calc/**"]}]


# --- planned against built ------------------------------------------------------------


def _lists(planned_and_built=((), ()), built_not_planned=((), ()),
           planned_not_built=((), ())) -> dict:
    def one(pair):
        return {"elements": list(pair[0]), "relationships": list(pair[1])}
    return {"planned_and_built": one(planned_and_built),
            "built_not_planned": one(built_not_planned),
            "planned_not_built": one(planned_not_built)}


def test_what_was_planned_and_built_is_matched_by_identifier_and_ends():
    base = _base()
    head = _with(base, elements=[_element("1", "container", "Calc", parent="2",
                                          paths=["src/calc/**"])],
                 relationships=[Relationship("3", "1", "Uses", "")])

    found = architecture.planned_against_built(
        stages.validate_intended(STATEMENT), base, head)

    assert found == _lists(planned_and_built=(["Calc"], ["Web -> Calc"]))


def test_what_was_built_but_not_planned_is_named():
    base = _base()
    head = _with(base, elements=[_element("1", "container", "Calc", parent="3",
                                          paths=["src/calc/**"]),
                                 _element("2", "container", "Cache", parent="3",
                                          paths=["src/cache/**"])],
                 relationships=[Relationship("4", "1", "Uses", ""),
                                Relationship("5", "2", "Caches", "")])

    found = architecture.planned_against_built(
        stages.validate_intended(STATEMENT), base, head)

    assert found == _lists(planned_and_built=(["Calc"], ["Web -> Calc"]),
                           built_not_planned=(["Cache"], ["Store -> Cache"]))


def test_what_was_planned_but_not_built_is_named():
    base = _base()
    # The Task built a container of another name, and the relationship to it.
    head = _with(base, elements=[_element("1", "container", "Calculator", parent="2",
                                          paths=["src/calc/**"])],
                 relationships=[Relationship("3", "1", "Uses", "")])

    found = architecture.planned_against_built(
        stages.validate_intended(STATEMENT), base, head)

    assert found == _lists(built_not_planned=(["Calculator"], ["Web -> Calculator"]),
                           planned_not_built=(["Calc"], ["Web -> Calc"]))


def test_without_a_statement_every_addition_is_built_but_not_planned():
    base = _base()
    head = _with(base, elements=[_element("1", "container", "Calc", parent="2",
                                          paths=["src/calc/**"])],
                 relationships=[Relationship("3", "1", "Uses", "")])

    found = architecture.planned_against_built(stages.validate_intended(None), base, head)

    assert found == _lists(built_not_planned=(["Calc"], ["Web -> Calc"]))


def test_a_model_left_as_it_was_built_nothing_of_the_statement():
    base = _base()

    found = architecture.planned_against_built(
        stages.validate_intended(STATEMENT), base, base)

    assert found == _lists(planned_not_built=(["Calc"], ["Web -> Calc"]))
    assert architecture.planned_against_built(
        stages.validate_intended(None), base, base) == _lists()


def test_a_relationship_between_elements_that_were_there_counts_by_its_ends():
    """A relationship the statement names between two existing elements is
    built when the new model holds one between them that the old did not."""
    base = _base()
    head = Graph(base.elements,
                 base.relationships + (Relationship("3", "2", "Notifies", ""),))
    statement = stages.validate_intended(
        {"relationships": [{"from": "Store", "to": "Web"}]})

    found = architecture.planned_against_built(statement, base, head)

    assert found == _lists(planned_and_built=([], ["Store -> Web"]))
