"""tests/test_architecture_implied.py — the relationships the parser implies.

Structurizr adds a relationship the model's text does not declare: for
`person -> container` it adds `person -> system` too, linked to the one it was
implied from (`linkedRelationshipId`). The normalised graph marks such an
Implied Relationship. What a Task built is what the model declares, so an
implied one is left out of planned against built, out of the Model Worker's
"added" list and therefore out of the Lessons; the `architecture-dependency`
Finding keeps it, because the model lets a part use what the relationship it
was implied from lets it use.

A graph stored before the mark existed carries none: it still reads, and every
relationship in it reads as declared, so a package sealed then verifies as it
did.

The Model Worker's gate holds what the model it started from declares: an
implied relationship that a relationship the Worker declared changed or took
away is no removal and no alteration, and a declared relationship removed or
changed is refused as it always was.

The pure tests need nothing; the tests of the Docker tier parse with the
pinned Structurizr image (``tests/test_architecture_service.py`` starts it as
the Compose file declares it) and are skipped unless ``TOMSQUAD_DOCKER ==
"1"``.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import architecture, codegraph, findings, lesson_detector, verify  # noqa: E402
from agentctl.architecture import Element, Graph, Relationship  # noqa: E402
from _support import requires_docker  # noqa: E402
from test_architecture_service import _probe, running  # noqa: E402,F401

#: Every test of this file runs on one worker of the parallel gate, so the
#: module's one ``running`` service — and the one throwaway network it needs —
#: is started once, not once on each worker that runs a test of the Docker
#: tier: the Docker host shares a small pool of networks with other work.
pytestmark = pytest.mark.xdist_group("architecture-implied")

FIXTURE =Path(__file__).resolve().parent / "fixtures" / "architecture_dependency"
WORKSPACE = FIXTURE / "squad" / "docs" / "architecture" / "workspace.dsl"
#: The one line of the fixture's model the parser implies a relationship from.
STARTS = '    buchhalter -> cli "startet"\n'


def _element(id_, kind, name, *, parent=None, paths=()) -> Element:
    return Element(id=id_, kind=kind, name=name, technology="", description="",
                   parent=parent, paths=tuple(paths))


def _document(*, with_web=True) -> dict:
    """A parsed workspace as the pinned image answers it: a person, a system
    with two containers, `user -> web` declared and `user -> shop` implied
    from it (the implied one carries `linkedRelationshipId` and no tags)."""
    user_relationships = [
        {"id": "5", "sourceId": "1", "destinationId": "4", "description": "Reads",
         "tags": "Relationship"}]
    if with_web:
        user_relationships = [
            {"id": "6", "sourceId": "1", "destinationId": "3", "description": "Uses",
             "tags": "Relationship"},
            {"id": "7", "sourceId": "1", "destinationId": "2", "description": "Uses",
             "linkedRelationshipId": "6"}] + user_relationships
    return {"model": {
        "people": [{"id": "1", "name": "User", "relationships": user_relationships}],
        "softwareSystems": [{
            "id": "2", "name": "Shop", "properties": {"tomsquad.paths": "tests/**"},
            "containers": [
                {"id": "3", "name": "Web", "technology": "Python",
                 "properties": {"tomsquad.paths": "src/web/**"}},
                {"id": "4", "name": "Store", "technology": "Python",
                 "properties": {"tomsquad.paths": "src/store/**"}}]}]}}


def _ends(graph: Graph, *, implied=None) -> list:
    names = {str(element.id): element.name for element in graph.elements}
    return [(names.get(str(item.source)), names.get(str(item.destination)),
             item.description) for item in graph.relationships
            if implied is None or item.implied is implied]


# --- the mark, and a graph stored without it -----------------------------------------


def test_the_normalised_graph_marks_the_relationship_the_parser_implied():
    graph = architecture.normalise(_document())
    assert _ends(graph, implied=False) == [("User", "Web", "Uses"),
                                           ("User", "Store", "Reads")]
    assert _ends(graph, implied=True) == [("User", "Shop", "Uses")]


def test_the_mark_is_kept_in_the_stored_graph_and_only_where_it_is_true():
    graph = architecture.normalise(_document())
    stored = graph.to_json()
    assert [item.get("implied") for item in stored["relationships"]] == [
        None, True, None]
    assert architecture.Graph.from_json(json.dumps(stored)) == graph
    # A graph with no implied relationship is stored as it always was.
    plain = architecture.normalise(_document(with_web=False)).to_json()
    assert all(set(item) == {"source", "destination", "description", "technology"}
               for item in plain["relationships"])


def test_a_graph_stored_before_the_mark_still_reads_and_every_relationship_is_declared():
    recorded = json.loads((FIXTURE / "snapshot.json").read_text(encoding="utf-8"))
    graph = architecture.Graph.from_json(recorded["graph"])
    assert len(graph.relationships) == 28
    assert not any(item.implied for item in graph.relationships)
    assert ("Buchhalter", "bmd-bruecke", "startet") in _ends(graph)


# --- the three lists, the "added" list and the Lessons leave it out ------------------


def test_planned_against_built_and_the_added_list_leave_an_implied_relationship_out():
    base = architecture.normalise(_document(with_web=False))
    head = architecture.normalise(_document())

    lists = architecture.planned_against_built(None, base, head)
    assert lists["built_not_planned"] == {"elements": [],
                                          "relationships": ["User -> Web"]}
    assert architecture.added(base, head) == {
        "elements": [], "relationships": ["User -> Shop / Web: Uses"]}
    stated = {"elements": [], "relationships": [{"from": "User", "to": "Web"},
                                                {"from": "User", "to": "Shop"}]}
    lists = architecture.planned_against_built(stated, base, head)
    assert lists["planned_and_built"]["relationships"] == ["User -> Web"]
    assert lists["built_not_planned"]["relationships"] == []
    # What the model's text does not declare was not built.
    assert lists["planned_not_built"]["relationships"] == ["User -> Shop"]


def test_without_the_mark_the_same_relationship_would_be_built_but_not_planned():
    """What the mark changes: the graph as an older version stored it."""
    base = architecture.normalise(_document(with_web=False))
    head = architecture.Graph.from_json(
        {**architecture.normalise(_document()).to_json(),
         "relationships": [{key: value for key, value in item.items()
                            if key != "implied"}
                           for item in architecture.normalise(_document()).to_json()[
                               "relationships"]]})
    lists = architecture.planned_against_built(None, base, head)
    assert lists["built_not_planned"]["relationships"] == ["User -> Web",
                                                           "User -> Shop"]


def test_a_relationship_implied_before_and_declared_now_was_built():
    """Implied relationships take no part in the lists, the model before's
    neither: a Worker that declares the person's relationship with the system,
    which the model before held only as implied with the same description,
    wrote that line, so it was built and added."""
    base = architecture.normalise(_document())
    assert _ends(base, implied=True) == [("User", "Shop", "Uses")]
    document = _document()
    person = document["model"]["people"][0]
    person["relationships"] = [
        {"id": "8", "sourceId": "1", "destinationId": "2", "description": "Uses",
         "tags": "Relationship"}] + [item for item in person["relationships"]
                                     if "linkedRelationshipId" not in item]
    head = architecture.normalise(document)
    assert _ends(head, implied=True) == []

    assert architecture.missing(base, head) == []
    assert architecture.added(base, head) == {"elements": [],
                                              "relationships": ["User -> Shop: Uses"]}
    assert architecture.planned_against_built(None, base, head)[
        "built_not_planned"] == {"elements": [], "relationships": ["User -> Shop"]}
    stated = {"elements": [], "relationships": [{"from": "User", "to": "Shop"}]}
    lists = architecture.planned_against_built(stated, base, head)
    assert lists["planned_and_built"]["relationships"] == ["User -> Shop"]
    assert lists["planned_not_built"]["relationships"] == []
    # A graph stored before the mark declares what it holds: against it,
    # nothing was built, as that version said.
    old = Graph(base.elements, tuple(
        Relationship(item.source, item.destination, item.description, item.technology)
        for item in base.relationships))
    assert architecture.added(old, head)["relationships"] == []
    assert architecture.planned_against_built(None, old, head)[
        "built_not_planned"]["relationships"] == []


def test_no_lesson_names_an_implied_relationship():
    base = architecture.normalise(_document(with_web=False))
    head = architecture.normalise(_document())
    case = {"case_slug": "demo", "records": {7: {"task_id": 7, "grade": None,
                                                 "head_sha": None,
                                                 "planner_model": "a-planner"}},
            "attempts": [{"id": 1, "task_id": 7, "epoch": 1, "stage": None,
                          "model": "a-worker",
                          "planned": architecture.planned_against_built(
                              None, base, head)}]}
    lessons = lesson_detector._planned_lessons(case)
    assert [lesson["gate"] for lesson in lessons] == [lesson_detector.BUILT_NOT_PLANNED]
    assert "`User -> Web`" in lessons[0]["evidence"]
    assert "Shop" not in lessons[0]["evidence"]


# --- verify reads an old package as it did, and a new one by the mark -----------------


def _held(base: Graph, head: Graph, planned) -> dict:
    return {"base": {"graph": base.to_json()}, "head": {"graph": head.to_json()},
            "updated": True, "planned": planned}


def test_a_package_sealed_before_the_mark_verifies_as_it_did():
    base = architecture.normalise(_document(with_web=False))
    marked = architecture.normalise(_document())
    old = Graph(marked.elements, tuple(
        Relationship(item.source, item.destination, item.description, item.technology)
        for item in marked.relationships))
    # What the version before the mark computed and sealed: the implied
    # relationship counted as built.
    sealed = architecture.planned_against_built(None, base, old)
    assert sealed["built_not_planned"]["relationships"] == ["User -> Web",
                                                            "User -> Shop"]
    point = verify._planned(_held(base, old, sealed), {})
    assert point.verdict == verify.CONFIRMED, point.detail


def test_a_package_sealed_with_the_mark_is_read_by_it():
    base = architecture.normalise(_document(with_web=False))
    head = architecture.normalise(_document())
    sealed = architecture.planned_against_built(None, base, head)
    assert verify._planned(_held(base, head, sealed), {}).verdict == verify.CONFIRMED
    claimed = {**sealed, "built_not_planned": {
        "elements": [], "relationships": ["User -> Web", "User -> Shop"]}}
    point = verify._planned(_held(base, head, claimed), {})
    assert point.verdict == verify.REFUTED
    assert "built but not planned" in point.detail


# --- the dependency Finding keeps it ----------------------------------------------------


def test_the_dependency_finding_counts_an_implied_relationship(tmp_path):
    """`web -> store` is declared and `web -> Billing`, the other system, is
    implied from `web -> invoices`: an import from the web code into another
    container of that system is one the model allows, so no Finding."""
    graph = Graph(
        elements=(_element("1", "softwareSystem", "Shop"),
                  _element("2", "container", "Web", parent="1", paths=["web/**"]),
                  _element("3", "softwareSystem", "Billing"),
                  _element("4", "container", "Invoices", parent="3",
                           paths=["invoices/**"]),
                  _element("5", "container", "Ledger", parent="3",
                           paths=["ledger/**"])),
        relationships=(Relationship("2", "4", "Bills", ""),
                       Relationship("2", "3", "Bills", "", implied=True)))
    for name, text in (("web/__init__.py", ""),
                       ("web/app.py", "from ledger.book import post\n"),
                       ("ledger/__init__.py", ""),
                       ("ledger/book.py", "def post():\n    return 1\n")):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    snapshot = {"status": "valid", "graph": graph.to_json(), "path": "model.dsl"}
    changes = [("A", "web/app.py"), ("A", "ledger/book.py")]
    head = codegraph.extract(tmp_path)

    assert findings.scan_architecture_dependencies(
        changes, snapshot, {"elements": [], "relationships": []}, head) == []
    without = {**snapshot, "graph": Graph(graph.elements,
                                          graph.relationships[:1]).to_json()}
    found = findings.scan_architecture_dependencies(
        changes, without, {"elements": [], "relationships": []}, head)
    assert [(item.rule, item.path) for item in found] == [
        (findings.RULE_ARCH_DEPENDENCY, "web/app.py")]


# --- the fixture's model, parsed again in the pinned container (Docker tier) ----------


#: Asks the pinned service to parse one text and prints its JSON-RPC answer.
PARSE = r'''
import http.client, json, os, time
HOST = os.environ["ARCH_HOST"]
DSL = json.loads(%s)
def rpc(method, params):
    conn = http.client.HTTPConnection(HOST, 8080, timeout=60)
    try:
        conn.request("POST", "/mcp", body=json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}),
            headers={"Content-Type": "application/json",
                     "Accept": "application/json, text/event-stream"})
        return conn.getresponse().read().decode("utf-8", "replace")
    finally:
        conn.close()
started = time.monotonic()
while True:
    try:
        rpc("tools/list", {})
        break
    except OSError:
        if time.monotonic() - started > 120:
            raise SystemExit("the structurizr service never answered")
        time.sleep(0.25)
print(rpc("tools/call", {"name": "parse", "arguments": {"dsl": DSL}}))
'''


class Pinned:
    """A client of :func:`architecture.parse` that asks the pinned service,
    started by ``running`` on a throwaway internal network, through one probe
    container per text; the normalisation is this tree's own."""

    def __init__(self, service):
        self.service, self.cache = service, {}

    def call(self, tool, arguments):
        assert tool == architecture.PARSE_TOOL
        text = arguments["dsl"]
        if text not in self.cache:
            reply = json.loads(_probe(self.service["network"],
                                      PARSE % json.dumps(json.dumps(text)),
                                      host=self.service["name"]))
            if "error" in reply:
                raise architecture.ArchitectureInvalid(str(reply["error"]))
            self.cache[text] = reply["result"]
        return self.cache[text]


@pytest.fixture(scope="module")
def pinned(running):
    return Pinned(running)


@requires_docker
def test_the_fixtures_model_parsed_again_marks_its_one_implied_relationship(pinned):
    """The model declares 27 relationships and the parser holds 28: the 28th,
    `Buchhalter -> bmd-bruecke`, is implied from `Buchhalter -> Kommandozeile`,
    and parsed again it carries the mark that the stored snapshot has lost."""
    text = WORKSPACE.read_text(encoding="utf-8")
    head = architecture.parse(text, pinned)

    assert len(head.relationships) == 28
    assert _ends(head, implied=True) == [("Buchhalter", "bmd-bruecke", "startet")]
    assert len(_ends(head, implied=False)) == 27
    recorded = json.loads((FIXTURE / "snapshot.json").read_text(encoding="utf-8"))
    stored = architecture.Graph.from_json(recorded["graph"])
    assert _ends(stored) == _ends(head)
    assert not any(item.implied for item in stored.relationships)


@requires_docker
def test_the_fixtures_implied_relationship_is_in_none_of_the_lists(pinned):
    """The model before the Task without the person's line, the fixture's model
    after it: what was built is the declared `Buchhalter -> Kommandozeile` and
    nothing else, in the three lists and in the "added" list."""
    text = WORKSPACE.read_text(encoding="utf-8")
    assert text.count(STARTS) == 1
    head = architecture.parse(text, pinned)
    base = architecture.parse(text.replace(STARTS, ""), pinned)
    assert not any(item.implied for item in base.relationships)

    assert architecture.missing(base, head) == []
    assert architecture.added(base, head) == {
        "elements": [],
        "relationships": ["Buchhalter -> bmd-bruecke / Kommandozeile: startet"]}
    unstated = architecture.planned_against_built(None, base, head)
    assert unstated["built_not_planned"] == {
        "elements": [], "relationships": ["Buchhalter -> Kommandozeile"]}
    stated = architecture.planned_against_built(
        {"elements": [], "relationships": [{"from": "Buchhalter",
                                            "to": "Kommandozeile"}]}, base, head)
    assert stated == {
        "planned_and_built": {"elements": [],
                              "relationships": ["Buchhalter -> Kommandozeile"]},
        "built_not_planned": {"elements": [], "relationships": []},
        "planned_not_built": {"elements": [], "relationships": []}}
    # The whole model built from nothing: 27 relationships, the implied one
    # not among them.
    whole = architecture.planned_against_built(None, Graph((), ()), head)
    built = whole["built_not_planned"]["relationships"]
    assert len(built) == 27 and "Buchhalter -> bmd-bruecke" not in built

    # A snapshot stored before the mark is the model before a Task as the
    # Scheduler held it then: it still reads, and against the parse of today
    # nothing is missing and nothing was built.
    recorded = json.loads((FIXTURE / "snapshot.json").read_text(encoding="utf-8"))
    stored = architecture.Graph.from_json(recorded["graph"])
    assert architecture.missing(stored, head) == []
    assert architecture.planned_against_built(None, stored, head)[
        "built_not_planned"] == {"elements": [], "relationships": []}


# --- the Model Worker's gate holds what the model declares ------------------------------


def _shop(*, first=(), store="Reads", web="Uses", declared_shop=False,
          implied=True) -> Graph:
    """A person, a system and its containers, as the parser answers them: the
    person's relationships in the order the text writes them, and the one with
    the system it implies from the first of them, marked ``implied``.
    ``first`` writes a new container and the person's relationship to it above
    the others, so the parser implies the system's from that one instead."""
    elements = [_element("1", "person", "User"),
                _element("2", "softwareSystem", "Shop")]
    relationships = []
    for name, description in first:
        number = str(len(elements) + 1)
        elements.append(_element(number, "container", name, parent="2"))
        relationships.append(Relationship("1", number, description, ""))
    web_id, store_id = str(len(elements) + 1), str(len(elements) + 2)
    elements += [_element(web_id, "container", "Web", parent="2"),
                 _element(store_id, "container", "Store", parent="2")]
    if web is not None:
        relationships.append(Relationship("1", web_id, web, ""))
    if store is not None:
        relationships.append(Relationship("1", store_id, store, ""))
    if declared_shop:
        relationships.append(Relationship("1", "2", "Uses", ""))
    elif relationships:
        relationships.insert(1, Relationship("1", "2", relationships[0].description,
                                             "", implied=implied))
    return Graph(tuple(elements), tuple(relationships))


def test_an_implied_relationship_another_declared_one_changed_is_no_alteration():
    """The Worker writes the person's relationship to a new container above
    the person's first one, so the relationship the parser implies with the
    system takes its description. Before the mark the gate refused this,
    though the Worker removed and altered nothing it could write."""
    base = _shop()
    head = _shop(first=[("Cart", "Fills the cart")])
    assert ("User", "Shop", "Fills the cart") in _ends(head, implied=True)

    assert architecture.missing(base, head) == []
    # Without the mark, as a snapshot stored before it reads, the gate says
    # what it said then.
    old = _shop(implied=False)
    assert architecture.missing(old, head) == [
        "the relationship User -> Shop (Uses) is removed or altered"]


def test_an_implied_relationship_that_vanished_is_no_removal():
    """The Worker declares the person's relationship with the system itself,
    above the others: the parser then implies none, because one is there, and
    the one it implied before is gone because of what the Worker declared."""
    base = _shop()
    declared = _shop()
    head = Graph(declared.elements,
                 (Relationship("1", "2", "Pays", ""),)
                 + tuple(item for item in declared.relationships if not item.implied))
    assert _ends(head, implied=True) == []

    assert architecture.missing(base, head) == []
    assert architecture.missing(_shop(implied=False), head) == [
        "the relationship User -> Shop (Uses) is removed or altered"]


def test_a_declared_relationship_whose_removal_took_the_implied_one_along_is_named_alone():
    base = _shop(store=None)
    head = _shop(store=None, web=None)
    assert _ends(head) == []
    assert architecture.missing(base, head) == [
        "the relationship User -> Shop / Web (Uses) is removed or altered"]


@pytest.mark.parametrize("head, said", [
    (_shop(store=None), "the relationship User -> Shop / Store (Reads) is removed"
                        " or altered"),
    (_shop(store="Writes"), "the relationship User -> Shop / Store (Reads) is"
                            " removed or altered"),
    (_shop(web="Browses"), "the relationship User -> Shop / Web (Uses) is removed"
                           " or altered"),
])
def test_a_declared_relationship_removed_or_changed_is_refused_as_before(head, said):
    assert architecture.missing(_shop(), head) == [said]


def test_a_relationship_the_owner_declared_is_held_as_before():
    """A relationship the model it started from declares is looked for among
    everything the new model holds, as it always was: the owner's own
    `User -> Shop`, which the new model holds only as one the parser implies
    with the same description, is not missing, as it was not before; gone
    altogether, it is refused like every declared relationship."""
    base = _shop(declared_shop=True)
    assert not any(item.implied for item in base.relationships)
    assert architecture.missing(base, _shop()) == []
    assert architecture.missing(base, _shop(web=None, store=None)) == [
        "the relationship User -> Shop / Web (Uses) is removed or altered",
        "the relationship User -> Shop / Store (Reads) is removed or altered",
        "the relationship User -> Shop (Uses) is removed or altered"]


#: A model of our own invention: a person, a system, two containers, and the
#: person's first relationship into the system implying the system's — the
#: smallest shape in which the person's new relationship, written above the
#: first, changes what the parser implies.
KASSE = '''workspace "kasse" "Die Kasse eines Cafés." {
  model {
    gast = person "Gast" "Bestellt am Tresen und liest das Journal."
    kasse = softwareSystem "Kasse" "Nimmt Bestellungen an und bucht sie." {
      properties {
        "tomsquad.paths" "tests/**"
      }
      tresen = container "Tresen" "Nimmt Bestellungen an." "Python" {
        properties {
          "tomsquad.paths" "kasse/tresen.py"
        }
      }
      journal = container "Journal" "Hält jede Buchung fest." "Python" {
        properties {
          "tomsquad.paths" "kasse/journal.py"
        }
      }
    }
    gast -> tresen "bestellt"
    gast -> journal "liest das Journal"
    tresen -> journal "schreibt"
  }
}
'''
BON = '''      bon = container "Bon" "Druckt den Bon." "Python" {
        properties {
          "tomsquad.paths" "kasse/bon.py"
        }
      }
'''
AFTER_JOURNAL = '''          "tomsquad.paths" "kasse/journal.py"
        }
      }
'''
FIRST = '    gast -> tresen "bestellt"\n'
LAST = '    tresen -> journal "schreibt"\n'


def _with_bon(text: str) -> str:
    assert text.count(AFTER_JOURNAL) == 1
    return text.replace(AFTER_JOURNAL, AFTER_JOURNAL + BON)


@requires_docker
def test_the_model_workers_gate_reads_a_person_s_new_relationship_wherever_it_is_written(
        pinned):
    """Parsed in the pinned container: the Worker adds a container and the
    person's relationship to it. Written above the person's first relationship
    it changes the description of the one the parser implies with the system;
    written below, it does not. Both only add; both cover the new file."""
    base = architecture.parse(KASSE, pinned)
    assert _ends(base, implied=True) == [("Gast", "Kasse", "bestellt")]
    above = architecture.parse(_with_bon(KASSE).replace(
        FIRST, '    gast -> bon "nimmt den Bon"\n' + FIRST), pinned)
    below = architecture.parse(_with_bon(KASSE).replace(
        LAST, LAST + '    gast -> bon "nimmt den Bon"\n'), pinned)
    assert _ends(above, implied=True) == [("Gast", "Kasse", "nimmt den Bon")]
    assert _ends(below, implied=True) == [("Gast", "Kasse", "bestellt")]

    for head in (above, below):
        assert architecture.missing(base, head) == []
        assert architecture.uncovered(head, ["kasse/bon.py"]) == []
        assert architecture.added(base, head) == {
            "elements": ["Kasse / Bon (container)"],
            "relationships": ["Gast -> Kasse / Bon: nimmt den Bon"]}
    # The same parse with the mark taken away, as a snapshot stored before the
    # mark holds it: the gate refuses the relationship written above, as it
    # did, and passes the one written below.
    unmarked = Graph(base.elements, tuple(
        Relationship(item.source, item.destination, item.description, item.technology)
        for item in base.relationships))
    assert architecture.missing(unmarked, above) == [
        "the relationship Gast -> Kasse (bestellt) is removed or altered"]
    assert architecture.missing(unmarked, below) == []

    # The person's relationship with the system declared above the others:
    # the parser implies none, and the one it implied before is gone.
    declared = architecture.parse(_with_bon(KASSE).replace(
        FIRST, '    gast -> kasse "zahlt"\n' + FIRST), pinned)
    assert _ends(declared, implied=True) == []
    assert architecture.missing(base, declared) == []
    assert architecture.added(base, declared)["relationships"] == ["Gast -> Kasse: zahlt"]


@requires_docker
def test_the_model_workers_gate_still_refuses_a_declared_relationship_removed_or_changed(
        pinned):
    base = architecture.parse(KASSE, pinned)
    removed = architecture.parse(_with_bon(KASSE).replace(LAST, ""), pinned)
    changed = architecture.parse(_with_bon(KASSE).replace(
        FIRST, '    gast -> tresen "bestellt und zahlt"\n'), pinned)

    assert architecture.missing(base, removed) == [
        "the relationship Kasse / Tresen -> Kasse / Journal (schreibt) is removed"
        " or altered"]
    assert architecture.missing(base, changed) == [
        "the relationship Gast -> Kasse / Tresen (bestellt) is removed or altered"]


@requires_docker
def test_a_relationship_the_parser_implied_before_and_the_worker_declares_now_was_built(
        pinned):
    """Parsed in the pinned container: the Worker writes the person's
    relationship with the system, with the description the parser had implied
    it with, above the person's first one. The parser then implies none; the
    line is the Worker's, so it was built and added."""
    base = architecture.parse(KASSE, pinned)
    assert _ends(base, implied=True) == [("Gast", "Kasse", "bestellt")]
    head = architecture.parse(KASSE.replace(
        FIRST, '    gast -> kasse "bestellt"\n' + FIRST), pinned)
    assert _ends(head, implied=True) == []
    assert ("Gast", "Kasse", "bestellt") in _ends(head, implied=False)

    assert architecture.missing(base, head) == []
    assert architecture.added(base, head) == {
        "elements": [], "relationships": ["Gast -> Kasse: bestellt"]}
    lists = architecture.planned_against_built(
        {"elements": [], "relationships": [{"from": "Gast", "to": "Kasse"}]},
        base, head)
    assert lists["planned_and_built"]["relationships"] == ["Gast -> Kasse"]
    assert lists["planned_not_built"]["relationships"] == []


@requires_docker
def test_the_parser_implies_one_between_what_contains_either_end(pinned):
    """Measured in the pinned container: a relationship that starts inside a
    system implies one from the system, as one that ends inside a system
    implies one to it. A relationship declared below with the same two ends and
    description as one the parser already implied is refused, so an implied
    relationship never stands beside a declared one equal to it, and
    ``normalise`` never has to choose between the two."""
    starts = architecture.parse(KASSE.replace(
        LAST, LAST + '    journal -> gast "schickt den Beleg"\n'), pinned)
    assert _ends(starts, implied=True) == [("Gast", "Kasse", "bestellt"),
                                           ("Kasse", "Gast", "schickt den Beleg")]
    with pytest.raises(architecture.ArchitectureInvalid, match="already exists"):
        architecture.parse(KASSE.replace(LAST, LAST + '    gast -> kasse "bestellt"\n'),
                           pinned)


# --- what the documents say ------------------------------------------------------------

ROOT = Path(__file__).resolve().parent.parent
#: The rule as it stood before the mark: every relationship held, implied ones
#: too. Put together here, so this file does not say it.
BEFORE_THE_MARK = "every element, " + "relationship and path glob"


def _said(path: str) -> str:
    """The text of a file of the repository, comment marks and line breaks
    read as single spaces."""
    text = (ROOT / path).read_text(encoding="utf-8")
    return " ".join(re.sub(r"\n\s*#", " ", text).split())


def test_the_evidence_document_says_what_verify_holds_of_the_model():
    """`verify` holds the second graph to every element, path glob and
    declared relationship of the first; an Implied Relationship of the first
    is not held, as the glossary's Model Worker entry and the proofs say."""
    evidence = _said("docs/EVIDENCE.md")
    row = evidence[evidence.index("| `model` |"):].split(" | git and the package |")[0]
    assert ("the second holds every element, path glob and declared relationship of"
            " the first unchanged") in row
    assert "an Implied Relationship of the first is not held" in row
    context, proofs = _said("CONTEXT.md"), _said("docs/PROOFS.md")
    model_worker = context[context.index("**Model Worker**:"):].split("_Avoid_:")[0]
    assert ("every element, path glob and declared relationship of the model it"
            " started from") in model_worker
    assert "An Implied Relationship of the model it started from is not held" in proofs


@pytest.mark.parametrize("path", [
    "docs/EVIDENCE.md", "docs/PROOFS.md", "CONTEXT.md", "agentctl/architecture.py",
    "agentctl/carry.py", "agentctl/verify.py", "agentctl/reprove.py",
    "tests/test_architecture_additions.py", "tests/test_model_worker.py"])
def test_no_description_of_the_gate_holds_it_to_every_relationship(path):
    """Where the gate is described for a reader — the documents, the comments
    and docstrings of the modules that make it, the detail a passing gate
    records, its tests — it holds what the model declares. The Worker's own
    instruction (``Every element, …``) stays: a Worker writes declared
    relationships only."""
    assert BEFORE_THE_MARK not in _said(path)


def test_the_glossary_and_the_proofs_say_what_was_built():
    """What was built is what the model declares beyond what the model before
    it declared: an Implied Relationship takes no part in the lists, on either
    side."""
    context, proofs = _said("CONTEXT.md"), _said("docs/PROOFS.md")
    entry = context[context.index("**Planned Against Built**:"):].split("_Avoid_:")[0]
    assert ("An Implied Relationship takes no part in the lists: what was built is what"
            " the model declares beyond what the model before it declared") in entry
    assert ("What was built is what the model's text declares beyond what the text"
            " before it declared") in proofs
    assert ("A relationship the model before held only as an implied one and the"
            " Worker now declares was built: the Worker wrote it") in proofs


def test_the_glossary_and_the_proofs_give_the_parser_s_rule_for_either_end():
    """The parser implies a relationship between what contains either end of a
    declared one, as the test of the Docker tier above measures; the glossary
    and the proofs say so, with an example for each end."""
    context, proofs = _said("CONTEXT.md"), _said("docs/PROOFS.md")
    entry = context[context.index("**Implied Relationship**:"):].split("_Avoid_:")[0]
    for text in (entry, proofs):
        assert "`person -> container` gives `person -> system`" in text
        assert "`container -> person` gives `system -> person`" in text
    assert "from a declared relationship that starts or ends inside a system" in entry


def test_the_glossary_s_arm_names_the_switch():
    """An Arm of the squad also switches documentation and the Architecture
    Model; Claude Code alone has no switch."""
    context = _said("CONTEXT.md")
    entry = context[context.index("**Arm**:"):].split("_Avoid_:")[0]
    assert ("A squad Arm also switches documentation and the Architecture Model on or"
            " off for every project of the run") in entry
    assert "Claude Code alone has no switch" in entry
