"""tests/test_codegraph_extract.py — the extraction and the walk.

``agentctl/codegraph.py`` turns an exported tree into the squad's own graph
document: every source file an element, its top-level declarations further
elements, and ``imports`` and ``calls`` edges between them — imports
``EXTRACTED`` because the line states them, calls ``INFERRED`` because the name
is resolved against the tree. ``neighbourhood`` then answers "who depends on
this file, and at which line", in both directions.

The document is a fact and nothing else: it is deterministic,
it imports no socket, no HTTP client and no model client, it writes nothing of
its own, and a case here runs the extraction with ``socket.socket`` and
``socket.create_connection`` replaced by functions that raise: the extraction
never reaches for a socket through the two Python entry points a standard-library
parser would use. ``getaddrinfo``, ``ssl``, a C-level client and a subprocess are
outside what that can see; the container's network namespace is where the rest
would be said. The last case here **binds this tree**: it extracts a copy of the
repository's own tracked tree — the measured corpus — and compares the
counts with the pinned record. The extractor's rule counts the import statements
the docstring describes literally, so the import figure moves by the 6 relative
imports the measurement's own script could not resolve and by the 5
import-shaped lines in the pattern half's fixture files — **1,482**, where the
script counted 1,471; that correction is recorded in
``tests/test_codegraph_facts.py``'s docstring, where the pin lives.

The extraction applies the Project Outline's own ignore rules and never descends
``.git``, ``.tomsquad`` or ``__pycache__``, so what it names is what the outline
shows a Planner and not what ``find`` would — a case below holds that.

Every path a surface sees is a repository path. An id is the document's own and
never leaves it.
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

from agentctl import codegraph  # noqa: E402
from test_codegraph_facts import (MEASURED_CALLS, MEASURED_ELEMENTS,  # noqa: E402
                                  MEASURED_IMPORTS, MEASURED_RELATIONSHIPS,
                                  MEASURED_SOURCE_FILES, floor)

EMPTY = {"elements": [], "relationships": []}
ENTRY_KEYS = {"path", "direction", "relation", "other", "via"}


def _write(tmp_path: Path, files: dict) -> Path:
    tree = tmp_path / "tree"
    tree.mkdir()
    for name, text in files.items():
        path = tree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tree


def _by_id(document: dict) -> dict:
    return {element["id"]: element for element in document["elements"]}


def _destination_path(document: dict, relationship: dict) -> str | None:
    """The repository path a relationship's destination names, or ``None``."""
    element = _by_id(document).get(relationship["destination"])
    return element["source_file"] if element else None


def _copy_tracked(dest: Path) -> Path:
    """A copy of this repository's own tracked tree, as ``git ls-files`` names it."""
    out = subprocess.run(["git", "ls-files", "-z"], cwd=REPO,
                         capture_output=True, check=True, timeout=120).stdout
    for raw in out.split(b"\0"):
        if not raw:
            continue
        name = raw.decode("utf-8", "surrogateescape")
        target = dest / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO / name, target)
    return dest


# --- the document -------------------------------------------------------------


def test_the_same_tree_extracted_twice_is_equal(tmp_path):
    """No clock, no counter, no set order: the same tree is the same document."""
    tree = _write(tmp_path, {
        "lib.py": "def helper(value):\n    return value\n",
        "main.py": "from lib import helper\n\ndef run():\n    return helper(1)\n",
        "notes/readme.md": "not source\n",
    })
    first = codegraph.extract(tree)
    second = codegraph.extract(tree)
    assert first == second
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def test_a_tree_with_no_supported_source_is_an_empty_document(tmp_path):
    """A tree of prose and data is not a failure: it has no source to read."""
    tree = _write(tmp_path, {"README.md": "hello\n", "data.json": "{}\n"})
    assert codegraph.prescreen(tree) is None
    assert codegraph.extract(tree) == EMPTY


def test_every_element_carries_its_file_and_every_edge_its_relation(tmp_path):
    tree = _write(tmp_path, {
        "lib.py": "class Box:\n    pass\n\ndef helper(value):\n    return value\n",
        "main.py": "from lib import helper\n\ndef run():\n    return helper(1)\n",
    })
    document = codegraph.extract(tree)
    assert set(document) == {"elements", "relationships"}
    for element in document["elements"]:
        assert set(element) == {"id", "kind", "name", "source_file"}
        assert element["source_file"] and "/" not in element["source_file"]
        assert element["kind"] in {"file", "class", "function"}
    ids = {element["id"] for element in document["elements"]}
    assert len(ids) == len(document["elements"])       # ids are unique
    for relationship in document["relationships"]:
        assert set(relationship) == {"source", "destination", "relation",
                                     "confidence", "via_file", "via_location"}
        assert relationship["relation"] in {"imports", "calls"}
        assert relationship["confidence"] in {"EXTRACTED", "INFERRED"}
        assert isinstance(relationship["via_location"], int)
        assert relationship["via_file"] in {"lib.py", "main.py"}
        assert relationship["source"] in ids
    imports = [r for r in document["relationships"] if r["relation"] == "imports"]
    calls = [r for r in document["relationships"] if r["relation"] == "calls"]
    assert all(r["confidence"] == "EXTRACTED" for r in imports)
    assert all(r["confidence"] == "INFERRED" for r in calls)


def test_only_top_level_declarations_are_elements(tmp_path):
    """A definition nested in a class or a function is not a top-level name."""
    tree = _write(tmp_path, {
        "module.py": (
            "class Thing:\n"
            "    def nested(self):\n"
            "        def deeper():\n"
            "            pass\n"
            "\n"
            "def top(a, b):\n"
            "    return a + b\n"
            "\n"
            "async def async_top():\n"
            "    pass\n"
        ),
        "readme.md": "not source\n",
    })
    document = codegraph.extract(tree)
    declared = {(element["kind"], element["name"])
                for element in document["elements"] if element["kind"] != "file"}
    assert declared == {("class", "Thing"), ("function", "top"),
                        ("function", "async_top")}
    assert {element["source_file"] for element in document["elements"]} == {"module.py"}
    assert [(element["kind"], element["name"]) for element in document["elements"]
            if element["kind"] == "file"] == [("file", "module.py")]


def test_a_file_the_parser_cannot_read_is_still_a_file_element(tmp_path):
    """A syntax error costs that file's declarations, not the extraction."""
    tree = _write(tmp_path, {"broken.py": "def broken(:\n",
                             "ok.py": "def ok():\n    pass\n"})
    document = codegraph.extract(tree)
    assert [element["kind"] for element in document["elements"]
            if element["source_file"] == "broken.py"] == ["file"]


def test_the_graph_round_trips_and_keeps_source_file_and_via_location(tmp_path):
    """``Graph`` is this module's own: the two fields the C4 shape has no room for survive."""
    tree = _write(tmp_path, {
        "lib.py": "def helper(value):\n    return value\n",
        "main.py": "from lib import helper\n\ndef run():\n    return helper(1)\n",
    })
    document = codegraph.extract(tree)
    graph = codegraph.Graph.from_json(document)
    assert graph.to_json() == document
    assert codegraph.Graph.from_json(graph.to_json()) == graph
    assert codegraph.Graph.from_json(json.dumps(document)) == graph
    assert all(element.source_file for element in graph.elements)
    assert any(relationship.via_location == 4 for relationship in graph.relationships)


# --- what is not read: the outline's ignore rules ----------------------------


def test_an_ignored_or_cached_source_file_is_not_an_element(tmp_path):
    """The graph names what the outline shows a Planner, not what ``find`` would.

    ``extract`` applies ``outline.ignored`` — ``.gitignore`` and then
    ``.plannerignore`` — before a parser sees anything, and the walk never
    descends ``__pycache__``. A file either rule hides is not an element and
    contributes no relationship; deleting that filter would make this case red.
    """
    tree = _write(tmp_path, {
        ".gitignore": "ignored.py\n",
        ".plannerignore": "planner_ignored.py\n",
        "kept.py": "def kept():\n    pass\n",
        "ignored.py": "def dropped():\n    pass\n",
        "planner_ignored.py": "def dropped_too():\n    pass\n",
        "pkg/__pycache__/cached.py": "def cached():\n    pass\n",
    })
    document = codegraph.extract(tree)
    assert {element["source_file"] for element in document["elements"]} == {"kept.py"}
    assert document["relationships"] == []


# --- the import rule ----------------------------------------------------------


def test_imports_are_one_edge_per_statement_outside_the_standard_library(tmp_path):
    """One edge per import statement, never per imported name; stdlib is not an edge.

    Relative imports count as in-tree: they resolve to the path they name.
    """
    tree = _write(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/core.py": "VALUE = 1\n",
        "pkg/helper.py": "def helper():\n    return 1\n",
        "uses.py": (
            "import os\n"                 # line 1: the standard library, no edge
            "import json, yaml\n"         # line 2: one edge, one statement
            "from pkg import helper\n"    # line 3: in-tree, level-0
        ),
        "pkg/uses.py": (
            "from . import helper\n"      # line 1: relative, in-tree
            "from .core import VALUE\n"   # line 2: relative, in-tree
            "import sys\n"                # line 3: stdlib, no edge
        ),
    })
    document = codegraph.extract(tree)
    imports = [r for r in document["relationships"] if r["relation"] == "imports"]
    assert len(imports) == 4
    sites = {(r["via_file"], r["via_location"]) for r in imports}
    assert sites == {("uses.py", 2), ("uses.py", 3), ("pkg/uses.py", 1), ("pkg/uses.py", 2)}
    destinations = {_destination_path(document, r) for r in imports}
    assert destinations == {"pkg/helper.py", "pkg/core.py", None}  # yaml names no file
    yaml_edge = next(r for r in imports if r["via_file"] == "uses.py" and r["via_location"] == 2)
    assert yaml_edge["destination"] == "module:yaml"


def test_a_pattern_file_names_its_declaration_and_its_import_line(tmp_path):
    """The non-Python half: the repository map's declaration patterns, our import lines."""
    tree = _write(tmp_path, {
        "helper.js": "export function helper() {}\n",
        "ui.js": (
            "import { helper } from \"./helper\";\n"
            "const x = 1;\n"
            "function top() {\n"
            "}\n"
        ),
    })
    document = codegraph.extract(tree)
    declared = {(element["kind"], element["name"]) for element in document["elements"]
                if element["source_file"] == "ui.js" and element["kind"] != "file"}
    assert declared == {("function", "top"), ("const", "x")}
    imports = [r for r in document["relationships"] if r["relation"] == "imports"]
    assert len(imports) == 1
    assert (imports[0]["via_file"], imports[0]["via_location"]) == ("ui.js", 1)
    assert _destination_path(document, imports[0]) == "helper.js"


# --- the calls, and the walk --------------------------------------------------


def _pair(tmp_path: Path) -> dict:
    """A two-file fixture: ``lib.helper`` declared in one file, called in the other."""
    tree = _write(tmp_path, {
        "lib.py": "def helper(value):\n    return value\n",
        "main.py": "from lib import helper\n\ndef run():\n    return helper(1)\n",
    })
    return codegraph.extract(tree)


def test_a_call_into_another_file_is_a_calls_edge_with_its_line(tmp_path):
    document = _pair(tmp_path)
    calls = [r for r in document["relationships"] if r["relation"] == "calls"]
    assert len(calls) == 1
    call = calls[0]
    assert (call["via_file"], call["via_location"]) == ("main.py", 4)
    assert call["confidence"] == "INFERRED"
    destination = _by_id(document)[call["destination"]]
    assert (destination["kind"], destination["name"], destination["source_file"]) == (
        "function", "helper", "lib.py")


def _calls(document: dict) -> list:
    """Each ``calls`` edge as ``(via_file, via_location, name, destination path)``."""
    elements = _by_id(document)
    return sorted(
        (r["via_file"], r["via_location"], elements[r["destination"]]["name"],
         elements[r["destination"]]["source_file"])
        for r in document["relationships"] if r["relation"] == "calls")


def test_a_method_call_on_an_object_is_not_another_files_function(tmp_path):
    """``mapping.get()`` is not a call of the one file that declares a ``get``.

    The receiver decides: a call through an attribute is an edge only when the
    receiver is a module or a class this file imported from the tree. Read by
    name alone, every ``.get()`` in a tree pointed at whichever single file
    declared a top-level ``get`` — 2,649 false edges on this repository.
    """
    tree = _write(tmp_path, {
        "lib.py": "def get(key):\n    return key\n\ndef commit():\n    return None\n",
        "main.py": ("import lib\n\n"
                    "def run(mapping, conn):\n"
                    "    conn.commit()\n"
                    "    return mapping.get('a')\n"),
    })
    assert _calls(codegraph.extract(tree)) == []


def test_a_name_nothing_imported_is_not_an_edge(tmp_path):
    """A bare name this file never imported is its own, a builtin, or unknown."""
    tree = _write(tmp_path, {
        "lib.py": "def helper(value):\n    return value\n",
        "main.py": "def run():\n    return helper(1)\n",
    })
    assert _calls(codegraph.extract(tree)) == []


def test_a_call_of_this_files_own_function_is_not_another_files(tmp_path):
    """A name the calling file declares is that file's, whoever else declares it."""
    tree = _write(tmp_path, {
        "lib.py": "def helper(value):\n    return value\n",
        "main.py": ("def helper(value):\n    return value + 1\n\n"
                    "def run():\n    return helper(1)\n"),
    })
    assert _calls(codegraph.extract(tree)) == []


def test_a_name_two_files_declare_resolves_through_the_import(tmp_path):
    """The import names the file, so a second declaration elsewhere costs nothing.

    Read by name alone such a call was ambiguous and dropped — so adding a file
    removed facts about other files.
    """
    tree = _write(tmp_path, {
        "first.py": "def helper(value):\n    return value\n",
        "second.py": "def helper(value):\n    return value\n",
        "main.py": "from second import helper\n\ndef run():\n    return helper(1)\n",
    })
    assert _calls(codegraph.extract(tree)) == [("main.py", 4, "helper", "second.py")]


def test_a_call_through_an_imported_module_resolves(tmp_path):
    """``module.name()`` — plain, aliased, dotted, and imported from its package."""
    tree = _write(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/lib.py": "def helper(value):\n    return value\n",
        "top.py": "def outer():\n    return 1\n",
        "main.py": ("import top\n"
                    "import top as renamed\n"
                    "import pkg.lib\n"
                    "from pkg import lib\n"
                    "from pkg import lib as short\n\n"
                    "def run():\n"
                    "    top.outer()\n"
                    "    renamed.outer()\n"
                    "    pkg.lib.helper(1)\n"
                    "    lib.helper(2)\n"
                    "    short.helper(3)\n"
                    "    top.missing()\n"),
    })
    assert _calls(codegraph.extract(tree)) == [
        ("main.py", 8, "outer", "top.py"),
        ("main.py", 9, "outer", "top.py"),
        ("main.py", 10, "helper", "pkg/lib.py"),
        ("main.py", 11, "helper", "pkg/lib.py"),
        ("main.py", 12, "helper", "pkg/lib.py"),
    ]


def test_a_relative_import_and_a_renamed_name_resolve(tmp_path):
    tree = _write(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/lib.py": "def helper(value):\n    return value\n",
        "pkg/main.py": ("from .lib import helper as renamed\n"
                        "from . import lib\n\n"
                        "def run():\n"
                        "    renamed(1)\n"
                        "    return lib.helper(2)\n"),
    })
    assert _calls(codegraph.extract(tree)) == [
        ("pkg/main.py", 5, "helper", "pkg/lib.py"),
        ("pkg/main.py", 6, "helper", "pkg/lib.py"),
    ]


def test_an_imported_class_is_the_edge_whether_built_or_called_through(tmp_path):
    """``Thing()`` and ``Thing.build()`` both depend on the class ``Thing``."""
    tree = _write(tmp_path, {
        "lib.py": ("class Thing:\n"
                   "    @classmethod\n"
                   "    def build(cls):\n"
                   "        return cls()\n"),
        "main.py": ("from lib import Thing\n\n"
                    "def run():\n"
                    "    Thing()\n"
                    "    return Thing.build()\n"),
    })
    assert _calls(codegraph.extract(tree)) == [
        ("main.py", 4, "Thing", "lib.py"),
        ("main.py", 5, "Thing", "lib.py"),
    ]


def test_a_parameter_or_a_local_named_like_a_module_is_not_the_module(tmp_path):
    """``def sync(config): config.load()`` calls its argument, not the module."""
    tree = _write(tmp_path, {
        "config.py": "def load():\n    return 1\n",
        "main.py": ("import config\n\n"
                    "def with_parameter(config):\n"
                    "    return config.load()\n\n"
                    "def with_local():\n"
                    "    config = object()\n"
                    "    return config.load()\n\n"
                    "def with_the_module():\n"
                    "    return config.load()\n"),
        "rebound.py": "import config\n\nconfig = None\n\ndef run():\n    return config.load()\n",
    })
    assert _calls(codegraph.extract(tree)) == [("main.py", 11, "load", "config.py")]


def test_a_name_imported_from_outside_the_tree_is_not_an_edge(tmp_path):
    """An import the tree cannot resolve binds nothing, whatever the tree declares."""
    tree = _write(tmp_path, {
        "lib.py": "def dumps(value):\n    return value\n",
        "main.py": ("from json import dumps\nimport requests\n\n"
                    "def run():\n    requests.get('x')\n    return dumps(1)\n"),
    })
    assert _calls(codegraph.extract(tree)) == []


def test_the_neighbourhood_names_the_caller_with_its_line_in_both_directions(tmp_path):
    """Who depends on ``lib.py``, and what ``main.py`` depends on — both at their line."""
    document = _pair(tmp_path)
    inbound = codegraph.neighbourhood(document, ["lib.py"])
    assert {"path": "lib.py", "direction": "in", "relation": "calls",
            "other": "main.py", "via": "main.py:4"} in inbound
    assert {"path": "lib.py", "direction": "in", "relation": "imports",
            "other": "main.py", "via": "main.py:1"} in inbound

    outbound = codegraph.neighbourhood(document, ["main.py"])
    assert {"path": "main.py", "direction": "out", "relation": "calls",
            "other": "lib.py", "via": "main.py:4"} in outbound
    assert {"path": "main.py", "direction": "out", "relation": "imports",
            "other": "lib.py", "via": "main.py:1"} in outbound


def test_the_walk_names_paths_and_never_an_id(tmp_path):
    """A surface keys on paths, so no id reaches one."""
    document = _pair(tmp_path)
    entries = codegraph.neighbourhood(document, ["lib.py", "main.py"])
    assert entries
    ids = {element["id"] for element in document["elements"]}
    for entry in entries:
        assert set(entry) == ENTRY_KEYS
        assert entry["direction"] in {"in", "out"}
        assert entry["path"] not in ids
        assert entry["other"] not in ids
        assert entry["path"] in {"lib.py", "main.py"}
        assert entry["other"] in {"lib.py", "main.py"}
        assert ":" in entry["via"]


def test_the_walk_stops_at_max_depth(tmp_path):
    """One hop is the briefing's own depth; asking for more changes nothing."""
    tree = _write(tmp_path, {
        "c.py": "def target():\n    return 1\n",
        "b.py": "from c import target\n\ndef middle():\n    return target()\n",
        "a.py": "from b import middle\n\ndef start():\n    return middle()\n",
    })
    document = codegraph.extract(tree)
    assert codegraph.MAX_DEPTH == 1
    one = codegraph.neighbourhood(document, ["a.py"], depth=1)
    assert {entry["other"] for entry in one} == {"b.py"}
    assert codegraph.neighbourhood(document, ["a.py"], depth=5) == one
    assert codegraph.neighbourhood(document, ["a.py"]) == one


def test_the_paths_are_matched_the_way_a_worker_paths_are(tmp_path):
    """A directory pattern covers the files under it, as ``gates.matches`` reads it."""
    tree = _write(tmp_path, {
        "pkg/lib.py": "def helper(value):\n    return value\n",
        "pkg/main.py": "from pkg.lib import helper\n\ndef run():\n    return helper(1)\n",
    })
    document = codegraph.extract(tree)
    entries = codegraph.neighbourhood(document, ["pkg/"])
    assert {entry["path"] for entry in entries} == {"pkg/lib.py", "pkg/main.py"}
    assert any(entry["other"] == "pkg/main.py" and entry["relation"] == "calls"
               for entry in entries)


def test_the_walk_reads_a_graph_and_a_document_alike(tmp_path):
    """``neighbourhood`` takes ``extract``'s dict, its ``Graph``, or its JSON text."""
    document = _pair(tmp_path)
    from_document = codegraph.neighbourhood(document, ["lib.py"])
    from_graph = codegraph.neighbourhood(codegraph.Graph.from_json(document), ["lib.py"])
    from_text = codegraph.neighbourhood(json.dumps(document), ["lib.py"])
    assert from_document and from_document == from_graph == from_text


# --- No model, no socket, no third-party parser ---------------


def test_the_module_imports_only_the_standard_library_and_agentctl():
    """The import set, read from the module's own source, is the clause's proof."""
    source = (REPO / "agentctl" / "codegraph.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    top_level: set = set()
    modules: set = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_level.add(alias.name.split(".")[0])
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                top_level.add("agentctl")
                modules.add("agentctl")
                continue
            top_level.add((node.module or "").split(".")[0])
            modules.add(node.module or "")
    assert top_level, "the test read no import at all"
    assert top_level <= set(sys.stdlib_module_names) | {"agentctl"}
    assert not top_level & {"socket", "ssl", "urllib", "http", "requests",
                            "httpx", "aiohttp", "openai", "anthropic"}
    # The agentctl modules it may lean on: no model client, no agent loop, no queue.
    assert {name for name in modules if name.startswith("agentctl")} <= {
        "agentctl", "agentctl.debuglog", "agentctl.gates", "agentctl.outline",
        "agentctl.repomap"}


def test_the_extraction_never_reaches_for_a_socket(tmp_path, monkeypatch):
    """A socket attempt fails the run, because none is ever made."""
    def no_socket(*args, **kwargs):
        raise AssertionError("the extraction reached for a socket")

    monkeypatch.setattr(socket, "socket", no_socket)
    monkeypatch.setattr(socket, "create_connection", no_socket)
    tree = _write(tmp_path, {
        "lib.py": "def helper(value):\n    return value\n",
        "main.py": "from lib import helper\n\ndef run():\n    return helper(1)\n",
    })
    document = codegraph.extract(tree)
    assert len(document["elements"]) == 4
    assert {r["relation"] for r in document["relationships"]} == {"imports", "calls"}


# --- instrumentation ------------------


def _capture_emit(monkeypatch) -> list:
    """Record ``(component, kind, fields)`` for every event the module emits."""
    events: list = []

    def capture(component, kind, **fields):
        events.append((component, kind, fields))

    monkeypatch.setattr(codegraph.debuglog, "emit", capture)
    return events


def test_an_extraction_emits_codegraph_extracted_with_its_counts(tmp_path, monkeypatch):
    """The event names the component, the kind and every count the document holds."""
    tree = _write(tmp_path, {
        "lib.py": "def helper(value):\n    return value\n",
        "main.py": "from lib import helper\n\ndef run():\n    return helper(1)\n",
    })
    events = _capture_emit(monkeypatch)
    document = codegraph.extract(tree)
    assert len(events) == 1
    component, kind, fields = events[0]
    assert (component, kind) == ("codegraph", "codegraph.extracted")
    assert fields["elements"] == len(document["elements"])
    assert fields["relationships"] == len(document["relationships"])
    assert (fields["imports"], fields["calls"]) == (1, 1)
    assert (fields["source_files"], fields["files"]) == (2, 2)


def test_an_emit_failure_never_reaches_the_caller(tmp_path, monkeypatch):
    """Instrumentation that fails changes no reason and no document."""
    def boom(*args, **kwargs):
        raise RuntimeError("the sink is down")

    monkeypatch.setattr(codegraph.debuglog, "emit", boom)
    tree = _write(tmp_path, {
        "lib.py": "def helper(value):\n    return value\n",
        "main.py": "from lib import helper\n\ndef run():\n    return helper(1)\n",
    })
    assert codegraph.prescreen(tree) is None
    document = codegraph.extract(tree)
    assert len(document["elements"]) == 4
    assert len(document["relationships"]) == 2

    (tmp_path / "fifo").mkdir()
    fifo = _write(tmp_path / "fifo", {"kept.py": "x = 1\n"})
    os.mkfifo(fifo / "pipe.py")
    reason = codegraph.prescreen(fifo)
    assert reason is not None and "FIFO" in reason
    assert codegraph.extract(fifo) == EMPTY


# --- the binding to this tree, and to the pinned record --------------------------


def test_the_counts_on_this_tree_bind_the_pinned_record(tmp_path):
    """The extractor on this repository's own tree, against the pinned measurement.

    The corpus is the measurement's own: ``git ls-files`` — the tracked tree, ``.git/``
    excluded — copied to a temporary directory, because the working tree also
    holds what is untracked and what is ignored. The record is the module's own
    re-measurement of 2026-11-18, after calls came to be resolved through
    imports (``tests/test_codegraph_facts.py`` tells the history): 8,543
    elements, 1,499 imports, 5,149 calls, 6,648 relationships. The source-file
    count is the tracked tree's of 2026-12-17, when the file cap was doubled:
    631 source files.

    The band is the facts file's own: the tree may shrink by a fifth before a
    floor goes red, and may double before a ceiling does. The one figure with no
    slack upward is the share of calls: the name-based rule this replaced gave
    more than eight calls per import, and a regression to it would pass every
    other bound here.
    """
    tree = _copy_tracked(tmp_path / "tracked")
    document = codegraph.extract(tree)
    elements = len(document["elements"])
    relationships = len(document["relationships"])
    imports = sum(1 for r in document["relationships"] if r["relation"] == "imports")
    calls = sum(1 for r in document["relationships"] if r["relation"] == "calls")
    files = {element["source_file"] for element in document["elements"]}
    declarations = sum(1 for element in document["elements"] if element["kind"] != "file")

    assert floor(MEASURED_ELEMENTS) <= elements <= 2 * MEASURED_ELEMENTS
    assert floor(MEASURED_RELATIONSHIPS) <= relationships <= 2 * MEASURED_RELATIONSHIPS
    assert floor(MEASURED_CALLS) <= calls <= 2 * MEASURED_CALLS
    assert floor(MEASURED_IMPORTS) <= imports <= 2 * MEASURED_IMPORTS
    assert calls <= 5 * imports  # measured 3.4; resolved by name alone it was 8.0
    assert relationships == imports + calls
    assert elements == len(files) + declarations
    assert len(files) >= floor(MEASURED_SOURCE_FILES)
