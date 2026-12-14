"""tests/test_findings_architecture_dependency.py — an import the model does not know.

The ``architecture-dependency`` Finding: an import the change adds from a file
of one element of the Architecture Model to a file of another, where the
model holds no relationship in that direction. The code graph knows the
imports, the Architecture Snapshot the elements and relationships.

- The element a file belongs to is the **narrowest** one whose
  ``tomsquad.paths`` cover it (a component before its container).
- A relationship of an **ancestor** applies to its children: ``leser -> geld``
  allows every reader component to import ``geld``.
- An import inside one element, or between an element and its own ancestor or
  descendant, crosses no boundary of the model and is no Finding.
- A file no element covers is ``architecture-unmapped``'s business, never this
  rule's.
- Only an edge the change **added** counts, and only from a file the change
  touched; it is advisory like every Finding.

The evidence is the bmd-bruecke run of 2026-12-13: 25 valid snapshots and no
architecture Finding, while the squad's result imports ``geld`` and ``modell``
from ``cli.py`` and ``pruefen.kennungen`` from ``lesen/textpdf.py`` — three
dependencies the seed's model does not have (blind review: "follows the
record" 2 of 5). ``tests/fixtures/architecture_dependency`` carries the
trimmed result, the model and the snapshot the run recorded.
"""

from __future__ import annotations

import json
import shutil
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import architecture, carry, codegraph, findings, reports  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "architecture_dependency"
SQUAD = FIXTURE / "squad"
WORKSPACE = "docs/architecture/workspace.dsl"
HEADING = "Findings — advisory (they change no verdict):"
RULE = findings.RULE_ARCH_DEPENDENCY

#: The three imports the run's result has and the seed's model does not.
THE_THREE = [
    ("bmdbruecke/cli.py", 16, "bmdbruecke/geld.py"),
    ("bmdbruecke/cli.py", 21, "bmdbruecke/modell.py"),
    ("bmdbruecke/lesen/textpdf.py", 20, "bmdbruecke/pruefen/kennungen.py"),
]


def _recorded() -> dict:
    return json.loads((FIXTURE / "snapshot.json").read_text(encoding="utf-8"))


def _snapshot(graph=None, status="valid") -> dict:
    recorded = _recorded()
    return {"id": 1, "status": status, "commit_sha": "c" * 40,
            "dsl_sha256": recorded["dsl_sha256"], "path": WORKSPACE,
            "graph": recorded["graph"] if graph is None else graph,
            "errors": None}


def _files(root: Path) -> list:
    return sorted(path.relative_to(root).as_posix()
                  for path in root.rglob("*") if path.is_file())


def _squad_copy(tmp_path: Path, extra: dict | None = None) -> Path:
    tree = tmp_path / "squad"
    shutil.copytree(SQUAD, tree)
    for path, text in (extra or {}).items():
        (tree / path).parent.mkdir(parents=True, exist_ok=True)
        (tree / path).write_text(text, encoding="utf-8")
    return tree


def _seed_graph() -> dict:
    """The seed held no code: its graph has no element and no edge."""
    return {"elements": [], "relationships": []}


def _whole_result(snapshot=None, head=SQUAD):
    """The run's result as one change against the seed, every file added."""
    changes = [("A", path) for path in _files(head)]
    return findings.scan_architecture_dependencies(
        changes, snapshot or _snapshot(), _seed_graph(), codegraph.extract(head))


def _edges(found) -> list:
    return [(item.path, item.line, item.text.split()[1]) for item in found]


# --- the run's evidence ---------------------------------------------------------


def test_the_fixture_is_the_runs_model_and_snapshot():
    """The model is the seed's, and the snapshot is the run's parse of it."""
    import hashlib

    dsl = (SQUAD / WORKSPACE).read_bytes()
    assert hashlib.sha256(dsl).hexdigest() == _recorded()["dsl_sha256"]
    graph = architecture.Graph.from_json(_recorded()["graph"])
    assert len(graph.elements) == 16 and len(graph.relationships) == 28


def test_the_squads_result_reports_exactly_the_three_imports_the_model_lacks():
    found = _whole_result()

    assert {item.rule for item in found} == {RULE}
    assert _edges(found) == THE_THREE
    cli_geld, cli_modell, textpdf = found
    assert "Kommandozeile" in cli_geld.text and "Geld" in cli_geld.text
    assert "Kommandozeile" in cli_modell.text and "Modell" in cli_modell.text
    assert "PDF-Leser" in textpdf.text and "Prüfung" in textpdf.text


@pytest.mark.parametrize("importer, imported, why", [
    ("bmdbruecke/cli.py", "bmdbruecke/ausgabe/csvdateien.py", "cli -> ausgabe"),
    ("bmdbruecke/cli.py", "bmdbruecke/lesen/erkennen.py",
     "cli -> leser, a relationship of the component's parent"),
    ("bmdbruecke/lesen/textpdf.py", "bmdbruecke/geld.py",
     "leser -> geld, the parent's relationship applies to its child"),
    ("bmdbruecke/lesen/textpdf.py", "bmdbruecke/lesen/cii.py", "pdf -> cii"),
    ("bmdbruecke/lesen/erkennen.py", "bmdbruecke/lesen/cii.py", "erkennen -> cii"),
    ("bmdbruecke/zahlung.py", "bmdbruecke/pruefen/kennungen.py", "zahlung -> pruefung"),
    ("bmdbruecke/pruefen/pruefung.py", "bmdbruecke/pruefen/kennungen.py",
     "one element"),
    ("bmdbruecke/pruefen/pruefung.py", "bmdbruecke/regeln.py",
     "pruefung -> regeln, from inside a function"),
    ("bmdbruecke/__main__.py", "bmdbruecke/cli.py", "one element"),
    ("tests/test_pdf.py", "bmdbruecke/lesen/textpdf.py",
     "the system's own test reaches into its own container"),
])
def test_an_import_the_model_allows_is_not_reported(importer, imported, why):
    head = codegraph.Graph.from_json(codegraph.extract(SQUAD))
    by_id = {element.id: element.source_file for element in head.elements}
    assert any(item.via_file == importer and by_id.get(item.destination) == imported
               for item in head.relationships), f"the fixture lost {importer}"

    assert (importer, imported) not in {(path, target)
                                        for path, _, target in _edges(_whole_result())}, why


def test_the_finding_is_advisory_and_listed_in_the_pull_request():
    body = reports.success_report({
        "task_id": 7, "task_title": "Kommandozeile",
        "findings": [item.as_dict() for item in _whole_result()]})

    assert HEADING in body
    for path, line, _target in THE_THREE:
        assert f"- {RULE}: {path}:{line}" in body


# --- the three model rules ------------------------------------------------------


def test_the_narrowest_element_wins(tmp_path):
    """Two reader components of one container: only ``erkennen -> pdf`` is modelled.

    Judged by the container, ``textpdf.py -> erkennen.py`` would be Leser to
    Leser and nothing; judged by the narrowest element it is PDF-Leser to
    Erkennung, which the model does not have.
    """
    head = _squad_copy(tmp_path, {
        "bmdbruecke/lesen/textpdf.py":
            (SQUAD / "bmdbruecke/lesen/textpdf.py").read_text(encoding="utf-8")
            + "from bmdbruecke.lesen import erkennen\n"})

    found = [item for item in _whole_result(head=head)
             if "erkennen" in item.text]

    assert len(found) == 1
    assert found[0].path == "bmdbruecke/lesen/textpdf.py"
    assert "PDF-Leser" in found[0].text and "Erkennung" in found[0].text


def test_a_parents_relationship_is_what_allows_the_child():
    """Without ``leser -> geld`` the reader components' ``geld`` imports are reported."""
    graph = _recorded()["graph"]
    leser = next(item["id"] for item in graph["elements"] if item["name"] == "Leser")
    geld = next(item["id"] for item in graph["elements"] if item["name"] == "Geld")
    graph["relationships"] = [item for item in graph["relationships"]
                              if (item["source"], item["destination"]) != (leser, geld)]

    edges = _edges(_whole_result(_snapshot(graph)))

    assert ("bmdbruecke/lesen/textpdf.py", 17, "bmdbruecke/geld.py") in edges
    assert ("bmdbruecke/lesen/cii.py", 19, "bmdbruecke/geld.py") in edges


def test_a_relationship_allows_one_direction_only(tmp_path):
    """``regeln -> modell`` is modelled; ``modell -> regeln`` is not."""
    head = _squad_copy(tmp_path, {
        "bmdbruecke/modell.py":
            (SQUAD / "bmdbruecke/modell.py").read_text(encoding="utf-8")
            + "from bmdbruecke.regeln import lade_regeln\n"})

    edges = _edges(_whole_result(head=head))

    assert [edge for edge in edges if edge[0] == "bmdbruecke/modell.py"] == [
        ("bmdbruecke/modell.py", len((head / "bmdbruecke/modell.py")
                                     .read_text(encoding="utf-8").splitlines()),
         "bmdbruecke/regeln.py")]


def test_a_file_no_element_covers_is_left_to_architecture_unmapped(tmp_path):
    head = _squad_copy(tmp_path, {
        "werkzeug/hilfe.py": "from bmdbruecke import geld\n",
        "bmdbruecke/zusatz.py": "x = 1\n",
        "bmdbruecke/kontierung.py":
            (SQUAD / "bmdbruecke/kontierung.py").read_text(encoding="utf-8")
            + "from bmdbruecke import zusatz\n"})
    changes = [("A", "werkzeug/hilfe.py"), ("A", "bmdbruecke/zusatz.py"),
               ("M", "bmdbruecke/kontierung.py")]

    dependency = findings.scan_architecture_dependencies(
        changes, _snapshot(), codegraph.extract(SQUAD), codegraph.extract(head))
    unmapped = findings.scan_architecture(changes, _snapshot())

    assert dependency == []
    assert [(item.rule, item.path) for item in unmapped] == [
        (findings.RULE_ARCH_UNMAPPED, "werkzeug/hilfe.py"),
        (findings.RULE_ARCH_UNMAPPED, "bmdbruecke/zusatz.py")]


# --- only the change's own new edges --------------------------------------------


def test_an_edge_the_base_already_had_is_not_new():
    graph = codegraph.extract(SQUAD)
    changes = [("M", path) for path in _files(SQUAD)]

    assert findings.scan_architecture_dependencies(
        changes, _snapshot(), graph, graph) == []


def test_only_the_edge_the_change_added_is_reported(tmp_path):
    """``cli.py`` already imported ``geld``; the change adds ``modell`` only."""
    base = _squad_copy(tmp_path / "base")
    cli = (base / "bmdbruecke/cli.py").read_text(encoding="utf-8")
    (base / "bmdbruecke/cli.py").write_text(
        cli.replace("from bmdbruecke.modell import Beleg\n", "\n"), encoding="utf-8")

    found = findings.scan_architecture_dependencies(
        [("M", "bmdbruecke/cli.py")], _snapshot(),
        codegraph.extract(base), codegraph.extract(SQUAD))

    assert _edges(found) == [("bmdbruecke/cli.py", 21, "bmdbruecke/modell.py")]


def test_a_file_outside_the_change_is_not_reported():
    found = findings.scan_architecture_dependencies(
        [("A", "bmdbruecke/geld.py")], _snapshot(), _seed_graph(),
        codegraph.extract(SQUAD))

    assert found == []


def test_a_deleted_file_reports_nothing():
    found = findings.scan_architecture_dependencies(
        [("D", "bmdbruecke/cli.py")], _snapshot(), _seed_graph(),
        codegraph.extract(SQUAD))

    assert found == []


@pytest.mark.parametrize("snapshot", [
    None, {}, {"status": "invalid", "path": WORKSPACE, "errors": "no"},
    {"status": "unavailable", "path": WORKSPACE},
])
def test_no_valid_snapshot_is_no_finding(snapshot):
    changes = [("A", path) for path in _files(SQUAD)]

    assert findings.scan_architecture_dependencies(
        changes, snapshot, _seed_graph(), codegraph.extract(SQUAD)) == []


def test_no_base_or_head_graph_is_no_finding():
    """Without the before, no edge can be called new; without the after, none exists."""
    changes = [("A", path) for path in _files(SQUAD)]

    assert findings.scan_architecture_dependencies(
        changes, _snapshot(), None, codegraph.extract(SQUAD)) == []
    assert findings.scan_architecture_dependencies(
        changes, _snapshot(), _seed_graph(), None) == []


def test_the_scan_is_pure_and_ordered():
    first = _whole_result()
    second = _whole_result()

    assert first == second
    assert first == sorted(first, key=lambda item: (item.path, item.line))


def test_the_rule_is_declared():
    assert RULE == "architecture-dependency"
    assert RULE in findings.RULES


# --- the join in the Scheduler --------------------------------------------------


def _scan(monkeypatch, tmp_path, *, base: Path, head: Path, changes, snapshot):
    directories = {"base": base, "head": head}

    @contextmanager
    def tree(checkout, ref):
        yield directories[ref]

    monkeypatch.setattr(carry, "_tree", tree)
    monkeypatch.setattr(carry, "_frozen", lambda facts: {})
    run = carry._Run(
        stage={"type": "implementation", "ordinal": 2},
        worker={"ordinal": 1}, profile={"name": "implementer-small"},
        attempt_id=1, start="base", head_sha="head", changes=changes)
    facts = SimpleNamespace(
        correlation={"project": 1, "task": 2, "epoch": 1}, task={"id": 2},
        connection=None, snapshot=snapshot, codegraph=None)
    carry._scan_findings(None, facts, run)
    return run


def test_the_scheduler_records_the_three_from_the_two_trees(monkeypatch, tmp_path):
    """The attempt's base and head exports, and the execution's snapshot."""
    seed = tmp_path / "seed"
    (seed / "docs/architecture").mkdir(parents=True)
    shutil.copy(SQUAD / WORKSPACE, seed / WORKSPACE)

    run = _scan(monkeypatch, tmp_path, base=seed, head=SQUAD,
                changes=[("A", path) for path in _files(SQUAD)
                         if path != WORKSPACE],
                snapshot=_snapshot())

    assert run.scanned is True
    assert _edges([item for item in run.findings if item.rule == RULE]) == THE_THREE


def test_the_scheduler_reports_none_for_a_project_without_a_model(monkeypatch, tmp_path):
    seed = tmp_path / "seed"
    seed.mkdir()

    run = _scan(monkeypatch, tmp_path, base=seed, head=SQUAD,
                changes=[("A", path) for path in _files(SQUAD)], snapshot=None)

    assert run.scanned is True
    assert [item for item in run.findings if item.rule == RULE] == []


def test_a_head_the_code_graph_refuses_is_no_finding(monkeypatch, tmp_path):
    seed = tmp_path / "seed"
    seed.mkdir()
    monkeypatch.setattr(carry.codegraph, "prescreen", lambda tree: "refused")

    run = _scan(monkeypatch, tmp_path, base=seed, head=SQUAD,
                changes=[("A", path) for path in _files(SQUAD)],
                snapshot=_snapshot())

    assert run.scanned is True
    assert [item for item in run.findings if item.rule == RULE] == []
