"""agentctl/codegraph.py — the code graph: the pre-screen, the extraction, the walk.

The code graph extracted from the syntax tree alone, and the dependents walk
over it, are **ideas ported from graphify** (Apache-2.0) and rewritten here from
scratch; none of its code is copied or installed — credited in
``THIRD_PARTY_NOTICES.md``.

One pure module with three jobs, and nothing
else:

- **The pre-screen.** :func:`prescreen` walks the exported tree's *names* before
  any reader sees a byte, and refuses **by name**: a symbolic link resolving
  outside the tree, a FIFO, a device file, any other special file, a path over
  :data:`MAX_PATH_BYTES`, a tree over :data:`MAX_FILES`, a source file over
  :data:`MAX_FILE_BYTES`, and a directory or entry that cannot be read at all.
  Nothing it refuses is ever opened, and a refused tree is a status rather than a
  partial graph.
- **The extraction.** :func:`extract` turns the tree into the document the
  phase's snapshot stores: one element per source file, one per top-level
  declaration it can name, and ``imports`` and ``calls`` relationships. The
  extraction applies the Project Outline's own ignore rules before anything is
  parsed — ``.gitignore`` and then ``.plannerignore``, the Planner's file winning
  — and the walk never descends ``.git``, ``.tomsquad`` or ``__pycache__``, so an
  ignored or byte-cached source file is **not** an element. Python is read with
  :mod:`ast`; the other languages with the repository map's own declaration
  patterns plus the import-shaped line patterns this module defines, because
  ``repomap.PATTERNS`` match declarations and not imports. One ``imports`` edge
  per statement naming a module outside the standard library, relative imports
  counting as in-tree; one ``calls`` edge per call that the calling file's own
  imports resolve to a declaration in another file of the same tree. An import
  is ``EXTRACTED`` because the line states it; a call is ``INFERRED`` because a
  binding is what resolves it, and a binding can be rebound at run time.
- **The walk.** :func:`neighbourhood` answers "who depends on this file, and at
  which line" in both directions, one hop by default, keyed on **paths**.

A Worker receives one thing
from it: :func:`excerpt`, the capped, scanned block of text the
briefing carries after the repository map — the files the Worker's own paths
own, each with the files that depend on it and the files it depends on, one hop,
and the line that does it. It is text and never a tool; it names paths and never
an id; it is cut between files at :data:`CODE_EXCERPT_LIMIT`; and every name in
it has passed ``agentctl.textscan.scan``.

The module owns its own :class:`Graph`, :class:`Element` and
:class:`Relationship`, frozen and JSON-ready, parallel to
``agentctl.architecture``'s and sharing none of its fields: a code element
carries ``source_file`` and a code relationship ``relation``, ``confidence`` and
``via_location``, which the C4 shape has no room for and whose ``from_json``
would silently drop. **Keys are paths** — an id exists only inside the document
— so every surface this module serves names paths. A path whose
bytes are not valid UTF-8 arrives the way Python's filesystem API reports it,
with surrogates (``\\udcXX``); it names an element and appears in a refusal reason
unchanged, and ``json.dumps`` escapes it, so the document still serialises — a
strict ``str.encode("utf-8")`` of such a path would not.

It calls no model, imports no third-party parser and opens no socket; the
standard library and ``agentctl``'s own modules are the whole import set, a test
reads this file's source with ``ast`` to prove the import set,
and another runs :func:`extract` with :func:`socket.socket` and
:func:`socket.create_connection` replaced by functions that raise. The module
itself writes no file: its outputs are the document or the refusal reason it
returns, and the debug event, and ``agentctl.debuglog`` is what writes a sink or
a row when debugging is on. A refusal and each extraction are the events, and an
emit failure never reaches the caller.
"""

from __future__ import annotations

import ast
import json
import os
import posixpath
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

from agentctl import debuglog, gates, outline, repomap, textscan

COMPONENT = "codegraph"

#: The most files a tree may hold. This repository's own tracked
#: tree was measured at 897 files and the cap pinned at 2,000 — the 2.2x headroom the
#: measurement justifies. On 2026-12-17 the tree held 959 files and was about to
#: pass 1,000, half the cap; the cap was doubled to 4,000 before it did, so that it
#: keeps at least twice this repository's tree.
#: The pin is the authority: ``tests/test_codegraph_facts.py``
#: asserts these three values against it, and this module never imports a test.
MAX_FILES = 4000
#: A path's byte cap: the POSIX ``PATH_MAX``, so the pre-screen refuses a path
#: the platform would refuse. The longest tracked path here is 103 bytes.
MAX_PATH_BYTES = 4096
#: How far :func:`neighbourhood` may walk: one hop, the briefing's own depth.
MAX_DEPTH = 1
#: The extraction's own read cap for one *source* file, in bytes. Only source
#: files are read (a name is walked, a body is not), and no source file this
#: deployment reads is a megabyte; a bigger one is refused before it is opened.
#: The read itself is ``handle.read(MAX_FILE_BYTES)``, which counts **characters**
#: — harmless here, because the pre-screen has already refused any file whose
#: *byte* size is over the cap, so the two counts never disagree in the direction
#: that would cut a file. No per-file byte cap was measured; this one is this module's.
MAX_FILE_BYTES = 1048576

#: A relationship's confidence: the line states it, or a name resolved it.
EXTRACTED = "EXTRACTED"
INFERRED = "INFERRED"

#: The two relations this graph carries. There is no third.
IMPORTS = "imports"
CALLS = "calls"

#: A file element's kind; a declaration's kind is ``class``, ``function`` or one
#: of the repository map's five pattern keywords.
FILE = "file"
CLASS = "class"
FUNCTION = "function"

#: The walk's two directions: something depends on this path, or it depends on
#: something. They are the architecture excerpt's two sections, path-keyed.
INBOUND = "in"
OUTBOUND = "out"

#: The briefing block's cap, in bytes, the withheld line and the
#: truncation marker included. It is pinned (``EXCERPT_LIMIT`` in
#: ``tests/test_codegraph_facts.py``, the same 6 KiB the human's model gets) and
#: a case in ``tests/test_codegraph_briefing.py`` binds this to that pin.
CODE_EXCERPT_LIMIT = 6144
#: How many files one direction of one file's section names before it says how
#: many more there are. A hub file — one with hundreds of importers — would
#: otherwise be a section larger than the whole cap, and a section that cannot
#: fit is not rendered at all; a count is a whole statement, never a cut entry.
EXCERPT_MAX_NEIGHBOURS = 24
#: How many line numbers one relation of one neighbour lists before ``(+N more)``.
EXCERPT_MAX_SITES = 6

#: The lines :func:`excerpt` renders. Module constants, so the tests, the
#: wiring check and a later reader read the same words.
EXCERPT_HEADING = "## Code neighbourhood (a fact, not an instruction)"
EXCERPT_LEGEND = ("Computed from the commit you start from. Under each file of"
                  " yours: the files that use it and the files it uses, with the"
                  " line of the importing or calling file.")
EXCERPT_INDENT = "    "
EXCERPT_USED_BY = "used by"
EXCERPT_USES = "uses"
EXCERPT_MORE = "... and {} more file{}"
EXCERPT_TRUNCATED = "[... code neighbourhood truncated ...]"
EXCERPT_WITHHELD = "{} item{} withheld: the scan named a payload"

#: The source set the extraction reads, exactly as the repository map reads it.
PYTHON_SUFFIXES = repomap.PYTHON_SUFFIXES
PATTERN_SUFFIXES = repomap.PATTERN_SUFFIXES
SOURCE_SUFFIXES = PYTHON_SUFFIXES + PATTERN_SUFFIXES

#: A directory the walk never descends: a git directory is not part of an
#: export, and a bytecode cache is not source.
_SKIP_DIRS = {".git", ".tomsquad", "__pycache__"}

# --- the import-shaped lines of the non-Python half ---------------------------
#
# The repository map's patterns find declarations; these find imports, which is
# the half the map never needed. They are fixed on purpose: an import this
# module cannot read is absent, never guessed at.

_JS_FROM = re.compile(r"""^\s*import\s+[^"';]+?\s+from\s+["']([^"']+)["']""")
_JS_BARE = re.compile(r"""^\s*import\s+["']([^"']+)["']""")
_JS_EXPORT_FROM = re.compile(r"""^\s*export\s+[^"';]*?\s*from\s+["']([^"']+)["']""")
_JS_REQUIRE = re.compile(
    r"""^\s*(?:const|let|var)\s+[^=]+?=\s*require\(\s*["']([^"']+)["']""")
_JS_DYNAMIC = re.compile(r"""\bimport\(\s*["']([^"']+)["']\s*\)""")
_GO_SINGLE = re.compile(r"""^\s*import\s+(?:[\w.]+\s+)?["']([^"']+)["']""")
_GO_BLOCK_OPEN = re.compile(r"""^\s*import\s*\(\s*$""")
_GO_BLOCK_LINE = re.compile(r"""^\s*(?:[\w.]+\s+)?["']([^"']+)["']""")
_JAVA_IMPORT = re.compile(r"""^\s*import\s+(?:static\s+)?([\w.]+)\s*;""")


# ---------------------------------------------------------------------------
# Emission (an emit failure never changes an outcome)


def _emit(kind: str, **fields) -> None:
    try:
        debuglog.emit(COMPONENT, kind, **fields)
    except Exception:
        pass  # instrumentation never raises into its caller


# ---------------------------------------------------------------------------
# The pre-screen


def prescreen(tree) -> str | None:
    """Refuse a tree by name before any walker reads it, or return ``None``.

    A refusal is one sentence naming what was refused, so the snapshot can store
    the reason as a fact rather than a code. The tree is walked as **names**: a
    directory listing and an ``lstat`` per entry, never an ``open`` — the
    pre-screen cannot read a file it has not yet classified.

    The tree itself is checked first — it must be a directory — and the rest is
    found while walking it, each refused by name where the walk meets it: a
    directory that cannot be listed; a path over :data:`MAX_PATH_BYTES`; an entry
    whose ``lstat`` cannot be taken (the stat is asked before the entry is
    classified, which is how a link, a FIFO and a device are told apart at all);
    a symbolic link resolving outside the tree (an in-tree link is data, and the
    walk does not follow it either); a FIFO, a device file, or any other special
    file; a tree holding more than :data:`MAX_FILES` files (the directories the
    walk never descends — ``.git``, ``.tomsquad``, ``__pycache__`` — are not
    counted, because nothing in them is ever read); a source file over
    :data:`MAX_FILE_BYTES`, because the files the extraction would read are the
    ones its read cap bounds.

    A tree that exists but cannot be read is a **refusal naming the path and the
    operating system's own message**, never a silent skip — and because
    :func:`extract` answers every refused tree with the empty document, refused
    and absent alike, this reason is the only thing that tells them apart. That
    is why the snapshot's status comes from this function and never from the
    document.

    A symbolic link is resolved with :func:`os.path.realpath`, which reads the
    link and never its target's bytes. A **hard link** to a file outside the tree
    is not recognised as a link at all — it is a directory entry of the tree with
    no target to resolve — so it passes this screen; a git export carries blob
    content and has no hard links, which is why the seam this runs for never sees
    one.
    """
    root = str(tree)
    if not os.path.isdir(root):
        return _refused(f"{root} is not a directory, so there is no tree to screen")

    real_root = os.path.realpath(root)
    count = 0
    stack = [("", root)]
    while stack:
        prefix, directory = stack.pop()
        try:
            with os.scandir(directory) as listing:
                entries = sorted(listing, key=lambda entry: entry.name)
        except OSError as error:
            where = prefix if prefix else root
            return _refused(
                f"the directory {where} cannot be read: {_os_error(error)}")
        for entry in entries:
            name = entry.name
            path = f"{prefix}/{name}" if prefix else name
            size = len(path.encode("utf-8", "surrogateescape"))
            if size > MAX_PATH_BYTES:
                return _refused(
                    f"the path {path} is {size} bytes, over the MAX_PATH_BYTES "
                    f"cap of {MAX_PATH_BYTES} bytes")
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as error:
                return _refused(
                    f"the entry {path} cannot be inspected: {_os_error(error)}")
            if stat.S_ISLNK(info.st_mode):
                target = os.path.realpath(os.path.join(directory, name))
                if not _inside(real_root, target):
                    return _refused(
                        f"the symbolic link {path} resolves outside the tree, "
                        f"to {target}")
                continue  # an in-tree link is data; it is never followed
            if stat.S_ISDIR(info.st_mode):
                if name not in _SKIP_DIRS:
                    stack.append((path, os.path.join(directory, name)))
                continue
            if stat.S_ISFIFO(info.st_mode):
                return _refused(f"the FIFO {path} is refused")
            if stat.S_ISCHR(info.st_mode) or stat.S_ISBLK(info.st_mode):
                return _refused(f"the device file {path} is refused")
            if not stat.S_ISREG(info.st_mode):
                return _refused(f"the special file {path} is refused")
            count += 1
            if count > MAX_FILES:
                return _refused(
                    f"the tree holds more than {MAX_FILES} files: over the "
                    f"MAX_FILES cap")
            if (Path(name).suffix.lower() in SOURCE_SUFFIXES
                    and info.st_size > MAX_FILE_BYTES):
                return _refused(
                    f"the source file {path} is {info.st_size} bytes, over the "
                    f"MAX_FILE_BYTES cap of {MAX_FILE_BYTES} bytes")
    return None


def _refused(reason: str) -> str:
    """Record one refusal and answer the reason a snapshot stores."""
    _emit("codegraph.refused", reason=reason)
    return reason


def _os_error(error: OSError) -> str:
    """An operating system error's own message, for a refusal that names it."""
    return str(error.strerror or error)


def _inside(root: str, path: str) -> bool:
    """Is ``path`` (already resolved) the tree or something under it?"""
    try:
        return os.path.commonpath([root, path]) == root
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# The document: this module's own graph, not the C4 model's


@dataclass(frozen=True)
class Element:
    """One code element: a source file, or a top-level declaration it names."""

    id: str
    kind: str
    name: str
    source_file: str

    def to_json(self) -> dict:
        return {"id": self.id, "kind": self.kind, "name": self.name,
                "source_file": self.source_file}

    @classmethod
    def from_json(cls, data) -> "Element":
        data = data if isinstance(data, dict) else {}
        return cls(id=str(data.get("id") or ""),
                   kind=str(data.get("kind") or ""),
                   name=str(data.get("name") or ""),
                   source_file=str(data.get("source_file") or ""))


@dataclass(frozen=True)
class Relationship:
    """One directed code relation, with the site that states or resolves it."""

    source: str
    destination: str
    relation: str
    confidence: str
    via_file: str
    via_location: int

    def to_json(self) -> dict:
        return {"source": self.source, "destination": self.destination,
                "relation": self.relation, "confidence": self.confidence,
                "via_file": self.via_file, "via_location": self.via_location}

    @classmethod
    def from_json(cls, data) -> "Relationship":
        data = data if isinstance(data, dict) else {}
        try:
            location = int(data.get("via_location") or 0)
        except (TypeError, ValueError):
            location = 0
        return cls(source=str(data.get("source") or ""),
                   destination=str(data.get("destination") or ""),
                   relation=str(data.get("relation") or ""),
                   confidence=str(data.get("confidence") or ""),
                   via_file=str(data.get("via_file") or ""),
                   via_location=location)


@dataclass(frozen=True)
class Graph:
    """The whole document: flat elements and the relationships between them."""

    elements: tuple
    relationships: tuple

    def to_json(self) -> dict:
        return {"elements": [element.to_json() for element in self.elements],
                "relationships": [item.to_json() for item in self.relationships]}

    @classmethod
    def from_json(cls, data) -> "Graph":
        """Read ``to_json``'s document back — a dict, or the JSON text of one."""
        if isinstance(data, str):
            data = json.loads(data)
        if not isinstance(data, dict):
            data = {}
        elements = tuple(Element.from_json(item)
                         for item in data.get("elements") or ()
                         if isinstance(item, dict))
        relationships = tuple(Relationship.from_json(item)
                              for item in data.get("relationships") or ()
                              if isinstance(item, dict))
        return cls(elements, relationships)


def _file_id(path: str) -> str:
    """A file element's id. An id never leaves the document."""
    return f"file:{path}"


def _symbol_id(path: str, kind: str, name: str, ordinal: int) -> str:
    base = f"symbol:{path}:{kind}:{name}"
    return base if ordinal == 1 else f"{base}#{ordinal}"


# ---------------------------------------------------------------------------
# The extraction


def extract(tree) -> dict:
    """Extract one exported tree into ``{"elements": [...], "relationships": [...]}``.

    The pre-screen runs first: a tree it refuses extracts to an empty document,
    never to a partial graph, and no file of it is opened. An empty document is
    also what a tree with no supported source answers — the pre-screen's reason
    is what tells the two apart.

    Before a parser sees the tree the **Project Outline's own ignore rules** are
    applied — ``.gitignore`` and then ``.plannerignore``, the Planner's file
    winning — and the walk never descends ``.git``, ``.tomsquad`` or
    ``__pycache__``. An ignored or byte-cached source file is therefore **not**
    an element and contributes no relationship: the graph says what the outline
    would show a Planner, not what ``find`` would.

    Elements are the source files and, per file, the top-level declarations the
    reader can name: a Python module's own ``class``/``def``/``async def`` nodes
    (``ast``), and the repository map's five line-anchored patterns for the other
    languages. A file the Python parser cannot read costs that file's
    declarations, not the document. A path whose bytes are not valid UTF-8 is an
    element name and a ``source_file`` with surrogates in it, exactly as the
    filesystem reported it; ``json.dumps`` escapes them, so the document still
    serialises.

    Relationships are ``imports`` — one per statement naming a module outside
    the Python standard library, relative imports counting as in-tree, plus one
    per import-shaped line of the other languages — and ``calls`` — one per
    Python call that the calling file's own imports resolve to a declaration in
    another file of the tree: a bare name the file imported, a name reached
    through a module the file imported, or a method reached through a class the
    file imported (the edge is then to the class). A name the file did not
    import is not an edge, whoever declares it; nor is a method call on a value
    (``mapping.get()``), because the receiver is not something an import names.

    Two calls on the same tree are equal, no key carries a clock or a counter,
    and the document names no file body. The counts are recorded through
    :data:`COMPONENT`.
    """
    reason = prescreen(tree)
    if reason is not None:
        return {"elements": [], "relationships": []}

    root = Path(tree)
    files = _files(root)
    excluded = outline.ignored(root, files)
    named = [path for path in files if not excluded(path)]
    source = [path for path in named
              if Path(path).suffix.lower() in SOURCE_SUFFIXES]
    modules = _module_index(source)

    # Each Python file is parsed once, and every reader below is handed the
    # same module: the declarations, the imports and the calls agree by
    # construction about what the file says.
    parsed = {path: _parse(root, path) for path in source
              if Path(path).suffix.lower() in PYTHON_SUFFIXES}

    elements: list = []
    declarations: dict = {}      # (file, name) -> the first declaration's id
    classes: set = set()         # the (file, name) pairs that declare a class
    ordinals: dict = {}

    for path in source:
        elements.append(Element(id=_file_id(path), kind=FILE,
                                name=posixpath.basename(path), source_file=path))
        for kind, name in _declarations(root, path, parsed):
            key = (path, kind, name)
            ordinals[key] = ordinals.get(key, 0) + 1
            identifier = _symbol_id(path, kind, name, ordinals[key])
            elements.append(Element(id=identifier, kind=kind, name=name,
                                    source_file=path))
            if (path, name) not in declarations:
                declarations[(path, name)] = identifier
                if kind == CLASS:
                    classes.add((path, name))

    bindings = {path: _bindings(module, path, modules)
                for path, module in parsed.items() if module is not None}
    resolver = _Resolver(modules, declarations, classes, bindings)

    relationships: list = []
    for path in source:
        if path in parsed:
            module = parsed[path]
            if module is None:
                continue
            relationships.extend(_python_imports(module, path, modules))
            relationships.extend(_python_calls(module, path, resolver))
        else:
            relationships.extend(_pattern_imports(root, path, source))
    relationships.sort(key=lambda item: (item.via_file, item.via_location,
                                         item.relation, item.destination,
                                         item.source))

    imports = sum(1 for item in relationships if item.relation == IMPORTS)
    calls = sum(1 for item in relationships if item.relation == CALLS)
    _emit("codegraph.extracted", files=len(named), source_files=len(source),
          elements=len(elements), relationships=len(relationships),
          imports=imports, calls=calls)
    return Graph(tuple(elements), tuple(relationships)).to_json()


def _files(root: Path) -> list:
    """Every regular file of the tree, as its repository path, sorted.

    A symbolic link is never followed, matching the pre-screen's refusal of only
    the links that resolve outside: an in-tree link is data, and the file it
    names is already its own element.
    """
    found: list = []
    stack = [("", str(root))]
    while stack:
        prefix, directory = stack.pop()
        try:
            with os.scandir(directory) as listing:
                entries = list(listing)
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            path = f"{prefix}/{name}" if prefix else name
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if name not in _SKIP_DIRS:
                        stack.append((path, os.path.join(directory, name)))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue
            found.append(path)
    return sorted(found)


def _read(root: Path, path: str) -> str:
    """One file's text, or nothing when it cannot be read within its cap.

    ``read(MAX_FILE_BYTES)`` bounds **characters**, not bytes; the pre-screen has
    already refused a file whose byte size is over the same number, so a file
    that reaches this call is read whole.
    """
    try:
        with open(root / path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read(MAX_FILE_BYTES)
    except OSError:
        return ""


def _parse(root: Path, path: str):
    """One Python file's module, or ``None`` when the parser cannot read it."""
    try:
        return ast.parse(_read(root, path), filename=path)
    except (SyntaxError, ValueError):
        return None


def _declarations(root: Path, path: str, parsed: dict) -> list:
    """``(kind, name)`` for each top-level declaration this reader can name."""
    suffix = Path(path).suffix.lower()
    if suffix in PYTHON_SUFFIXES:
        module = parsed.get(path)
        if module is None:
            return []
        found: list = []
        for node in module.body:
            if isinstance(node, ast.ClassDef):
                found.append((CLASS, node.name))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found.append((FUNCTION, node.name))
        return found
    return _pattern_declarations(_read(root, path))


def _pattern_declarations(text: str) -> list:
    """The names the repository map's fixed patterns find, in source order, once each."""
    found: list = []
    for line in text.splitlines():
        for keyword, pattern in repomap.PATTERNS:
            match = pattern.match(line)
            if match is None:
                continue
            symbol = (keyword, match.group(1))
            if symbol not in found:
                found.append(symbol)
            break
    return found


def _module_index(paths) -> dict:
    """Every in-tree Python module's dotted name, to the file that holds it."""
    index: dict = {}
    for path in paths:
        if Path(path).suffix.lower() not in PYTHON_SUFFIXES:
            continue
        parts = path[:-3].split("/")
        if parts[-1] == "__init__":
            parts = parts[:-1]
        index[".".join(parts)] = path
    return index


def _python_imports(module, path: str, modules: dict) -> list:
    """One ``imports`` edge per statement naming a module outside the standard library.

    ``ast`` is the reader, so the statement is what is counted — not the names it
    imports — and a relative import is in-tree whatever it names. The
    destination is the file the module lives in when the tree holds it (an
    imported alias that is itself a module wins over its package), and
    ``module:<dotted>`` when it does not; that label names no element, so a
    surface walking paths never sees it.
    """
    stdlib = set(sys.stdlib_module_names)
    found: list = []
    for node in ast.walk(module):
        if isinstance(node, ast.Import):
            outside = [alias.name for alias in node.names
                       if alias.name.split(".")[0] not in stdlib]
            if not outside:
                continue
            destination = (_module_file(modules, outside[0])
                           or f"module:{outside[0]}")
            found.append(Relationship(source=_file_id(path),
                                      destination=destination,
                                      relation=IMPORTS, confidence=EXTRACTED,
                                      via_file=path, via_location=node.lineno))
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                dotted = _relative_module(path, node.level, node.module)
                destination = _alias_module_file(modules, dotted, node.names)
                if destination is None:
                    destination = _module_file(modules, dotted) or f"module:{dotted}"
            else:
                stem = node.module or ""
                if not stem or stem.split(".")[0] in stdlib:
                    continue
                destination = _alias_module_file(modules, stem, node.names)
                if destination is None:
                    destination = _module_file(modules, stem) or f"module:{stem}"
            found.append(Relationship(source=_file_id(path),
                                      destination=destination,
                                      relation=IMPORTS, confidence=EXTRACTED,
                                      via_file=path, via_location=node.lineno))
    return found


def _module_file(modules: dict, dotted: str):
    """The element id of the file one dotted module name lives in, if the tree holds it."""
    target = modules.get(dotted)
    return _file_id(target) if target is not None else None


def _alias_module_file(modules: dict, dotted: str, names):
    """A statement's first alias that is itself a module of the tree, as an element id."""
    for alias in names:
        if alias.name == "*":
            continue
        target = modules.get(f"{dotted}.{alias.name}")
        if target is not None:
            return _file_id(target)
    return None


def _relative_module(path: str, level: int, module) -> str:
    """The dotted name a relative import names, resolved against the importer."""
    parts = path[:-3].split("/")[:-1]
    up = level - 1
    if up >= len(parts):
        parts = []
    elif up:
        parts = parts[:-up]
    return ".".join([*parts, module]) if module else ".".join(parts)


#: What a local name is bound to by an import: a module of the tree, or one
#: name out of a file of the tree.
_MODULE = "module"
_NAME = "name"

#: How many re-exports one call may be followed through (``from .lib import
#: helper`` in an ``__init__``). A chain longer than this is absent, not chased.
_MAX_REEXPORTS = 4


def _bindings(module, path: str, modules: dict) -> dict:
    """What each name this file imported is bound to, when the tree holds it.

    ``import a.b`` binds ``a`` to the package ``a``, and ``import a.b as m``
    binds ``m`` to the module ``a.b``; ``from a import b`` binds ``b`` to the
    module ``a.b`` when the tree has one, and otherwise to the name ``b`` of the
    file ``a`` lives in. A relative import is resolved against this file. A star
    import names nothing, and an import the tree cannot resolve binds nothing —
    a name the standard library or a dependency provides is not a file here.
    An import inside a function binds for the whole file: a narrower scope would
    be more exact and no import-shaped line would say so. A name the module also
    assigns at its own top level is rebound, so it binds nothing.
    """
    bound: dict = {}
    for node in ast.walk(module):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    bound[alias.asname] = (_MODULE, alias.name)
                else:
                    head = alias.name.split(".")[0]
                    bound[head] = (_MODULE, head)
        elif isinstance(node, ast.ImportFrom):
            stem = (_relative_module(path, node.level, node.module)
                    if node.level else (node.module or ""))
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                dotted = f"{stem}.{alias.name}" if stem else alias.name
                if dotted in modules:
                    bound[local] = (_MODULE, dotted)
                elif stem in modules:
                    bound[local] = (_NAME, modules[stem], alias.name)
    for name in _stored(module, descend=False):
        bound.pop(name, None)
    return bound


_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _stored(node, descend: bool = True) -> set:
    """The names a scope binds itself: its parameters and everything it assigns.

    ``descend`` reads nested functions as part of the scope, which is how a
    function's own body is read — a little too much is shadowed and never too
    little. Without it the walk stops at every function and class, which is the
    module's own top level.
    """
    names: set = set()
    arguments = getattr(node, "args", None)
    if isinstance(arguments, ast.arguments):
        for argument in (*arguments.posonlyargs, *arguments.args,
                         *arguments.kwonlyargs, arguments.vararg, arguments.kwarg):
            if argument is not None:
                names.add(argument.arg)
    stack = list(ast.iter_child_nodes(node))
    while stack:
        child = stack.pop()
        if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
            names.add(child.id)
        elif isinstance(child, ast.ExceptHandler) and child.name:
            names.add(child.name)
        if not descend and isinstance(child, (*_SCOPES, ast.ClassDef)):
            continue
        stack.extend(ast.iter_child_nodes(child))
    return names


class _Resolver:
    """Where a call lands, read through the calling file's own imports."""

    def __init__(self, modules: dict, declarations: dict, classes: set,
                 bindings: dict):
        self.modules = modules
        self.declarations = declarations
        self.classes = classes
        self.bindings = bindings

    def declared(self, file: str, name: str, hops: int = _MAX_REEXPORTS):
        """``(file, name)`` of the declaration a file's name is, re-exports followed."""
        if (file, name) in self.declarations:
            return file, name
        binding = self.bindings.get(file, {}).get(name)
        if binding is None or binding[0] != _NAME or hops <= 0:
            return None
        return self.declared(binding[1], binding[2], hops - 1)

    def target(self, path: str, func, shadowed=()):
        """The declaration id one call of ``path`` resolves to, or ``None``.

        ``shadowed`` holds the names the enclosing functions bind themselves: a
        parameter or a local called ``config`` is not the module ``config``.

        A bare name resolves when this file imported it and does not declare it
        itself. A dotted name resolves when its head is an imported module —
        the longest module prefix names the file, the next part the declaration
        — or an imported class. Anything left after the declaration means the
        call went *through* it, which only a class allows: ``Thing.build()``
        depends on ``Thing``, while ``helper.cache_clear()`` is not a call of
        anything this graph names.
        """
        chain = _dotted(func)
        if chain is None:
            return None
        head, rest = chain[0], chain[1:]
        if head in shadowed or (path, head) in self.declarations:
            return None
        binding = self.bindings.get(path, {}).get(head)
        if binding is None:
            return None
        if binding[0] == _NAME:
            found, through = self.declared(binding[1], binding[2]), bool(rest)
        else:
            dotted, index = binding[1], 0
            while (index < len(rest)
                   and f"{dotted}.{rest[index]}" in self.modules):
                dotted = f"{dotted}.{rest[index]}"
                index += 1
            file = self.modules.get(dotted)
            if file is None or index >= len(rest):
                return None
            found, through = self.declared(file, rest[index]), index < len(rest) - 1
        if found is None or found[0] == path:
            return None
        if through and found not in self.classes:
            return None
        return self.declarations[found]


def _dotted(func):
    """A call's function as its dotted parts, or ``None`` for any other shape."""
    parts: list = []
    while isinstance(func, ast.Attribute):
        parts.append(func.attr)
        func = func.value
    if not isinstance(func, ast.Name):
        return None
    parts.append(func.id)
    return parts[::-1]


def _python_calls(module, path: str, resolver: _Resolver) -> list:
    """One ``calls`` edge per call this file's imports resolve into another file.

    The resolution is import-based: the name alone decides nothing. Read by name
    alone, 59 % of this repository's own call edges were false — every
    ``.get()`` pointed at the one file declaring a top-level ``get`` — and a
    name two files declared was dropped as ambiguous, so adding a file removed
    facts about other files.
    """
    found: list = []
    stack = [(module, frozenset())]
    while stack:
        node, shadowed = stack.pop()
        if isinstance(node, _SCOPES):
            shadowed = shadowed | _stored(node)
        elif isinstance(node, ast.Call):
            destination = resolver.target(path, node.func, shadowed)
            if destination is not None:
                found.append(Relationship(source=_file_id(path),
                                          destination=destination, relation=CALLS,
                                          confidence=INFERRED, via_file=path,
                                          via_location=node.lineno))
        stack.extend((child, shadowed) for child in ast.iter_child_nodes(node))
    return found


def _pattern_imports(root: Path, path: str, source) -> list:
    """One ``imports`` edge per import-shaped line of a JS, TS, Go or Java file."""
    text = _read(root, path)
    if not text:
        return []
    sources = set(source)
    found: list = []
    in_go_block = False
    for number, line in enumerate(text.splitlines(), start=1):
        if in_go_block:
            if line.strip() == ")":
                in_go_block = False
                continue
            match = _GO_BLOCK_LINE.match(line)
            if match:
                found.append(_specifier_edge(path, match.group(1), number, sources))
            continue
        match = _GO_BLOCK_OPEN.match(line)
        if match:
            in_go_block = True
            continue
        for pattern in (_GO_SINGLE, _JS_FROM, _JS_EXPORT_FROM, _JS_REQUIRE,
                        _JS_BARE, _JAVA_IMPORT, _JS_DYNAMIC):
            match = pattern.search(line) if pattern is _JS_DYNAMIC else pattern.match(line)
            if match:
                found.append(_specifier_edge(path, match.group(1), number, sources))
                break
    return found


def _specifier_edge(path: str, specifier: str, line: int, sources) -> Relationship:
    """One import-shaped line as an edge, relative specifiers resolved in-tree."""
    destination = _resolve_specifier(path, specifier, sources)
    return Relationship(source=_file_id(path),
                        destination=destination or f"module:{specifier}",
                        relation=IMPORTS, confidence=EXTRACTED,
                        via_file=path, via_location=line)


def _resolve_specifier(importer: str, specifier: str, sources):
    """The file a relative JS/TS specifier names, when the tree holds it."""
    if not specifier.startswith("."):
        return None
    base = posixpath.normpath(posixpath.join(posixpath.dirname(importer), specifier))
    if base in sources:
        return _file_id(base)
    for suffix in SOURCE_SUFFIXES:
        if f"{base}{suffix}" in sources:
            return _file_id(f"{base}{suffix}")
    for suffix in SOURCE_SUFFIXES:
        candidate = f"{base}/index{suffix}"
        if candidate in sources:
            return _file_id(candidate)
    return None


# ---------------------------------------------------------------------------
# The walk


def neighbourhood(graph, paths, depth: int = 1) -> list:
    """The files around ``paths``, one hop by default, each with its calling site.

    ``graph`` is :func:`extract`'s document (a dict, its JSON text, or a
    :class:`Graph`). ``paths`` is one path or an iterable of them, matched the
    way a Worker's own paths are (``gates.matches``, so a trailing ``/`` is a
    directory prefix); the elements whose ``source_file`` they cover are hop 0.

    Each entry is ``{"path", "direction", "relation", "other", "via"}``: the
    covered file's own path, ``in`` when something depends on it or ``out`` when
    it depends on something, the relation, the other file's path, and the site —
    ``<file>:<line>`` — that states or resolves it. The walk is capped at
    :data:`MAX_DEPTH` hops, a destination that names no element (an external
    module) is not a path and so is not an entry, and no id appears in the
    answer.
    """
    document = graph if isinstance(graph, Graph) else Graph.from_json(graph)
    patterns = ((paths,) if isinstance(paths, str)
                else tuple(str(path) for path in (paths or ())))
    try:
        depth = int(depth)
    except (TypeError, ValueError):
        depth = 1
    depth = max(0, min(depth, MAX_DEPTH))
    if not patterns or depth == 0:
        return []

    by_id = {element.id: element for element in document.elements}
    covered = [element for element in document.elements
               if any(gates.matches(element.source_file, pattern)
                      for pattern in patterns)]
    hop = {element.id: 0 for element in covered}
    frontier = list(covered)
    for _ in range(depth):
        following: list = []
        for element in frontier:
            for item in document.relationships:
                for near, far in ((item.source, item.destination),
                                  (item.destination, item.source)):
                    if near != element.id:
                        continue
                    other = by_id.get(far)
                    if other is None or other.id in hop:
                        continue
                    hop[other.id] = hop[element.id] + 1
                    following.append(other)
        frontier = following

    entries: dict = {}
    for item in document.relationships:
        for near, far, direction in ((item.source, item.destination, OUTBOUND),
                                     (item.destination, item.source, INBOUND)):
            near_hop = hop.get(near)
            if near_hop is None or near_hop >= depth:
                continue
            other = by_id.get(far)
            near_element = by_id.get(near)
            if other is None or near_element is None:
                continue
            entry = {"path": near_element.source_file, "direction": direction,
                     "relation": item.relation, "other": other.source_file,
                     "via": f"{item.via_file}:{item.via_location}"}
            entries[(entry["path"], direction, item.relation,
                     entry["other"], item.via_location)] = entry
    return [entries[key] for key in sorted(entries)]


# ---------------------------------------------------------------------------
# The briefing block
#
# The way a Worker receives the graph: one capped, scanned block of plain text
# placed after the repository map. It is rendered here, without a model, from
# the document a ``valid`` snapshot recorded. It is a fact below the binding
# rules: it grants nothing and changes no path, tool, gate or Acceptance
# Command. The shape is ``architecture.excerpt``'s and
# ``repomap.render``'s: deterministic, capped, cut between whole files.


def excerpt(graph, own_paths, *, correlation=None) -> str:
    """The code neighbourhood one Worker's own paths receive, as text.

    ``graph`` is :func:`extract`'s document — a dict, its JSON text, or a
    :class:`Graph`. ``own_paths`` are the Worker's own paths, matched with
    ``gates.matches`` exactly as its path gate matches them. For each source
    file they cover, in path order, one section: the file's path, then one
    indented line per neighbouring file — ``used by <path>: <relation> line
    <n>`` for a file that depends on it and ``uses <path>: ...`` for a file it
    depends on. The line number is always a line of the **depending** file, the
    one that imports or calls. A file with no neighbour has no section.

    **The answer is ``""`` when there is nothing to say**: no paths (the report
    Stage), no covered source file, or no covered file with a neighbour. The
    briefing then carries no block and no apology line.

    **Paths only**: ids are used to join a relationship to its
    two files and never leave this function.

    **Scanned.** Every path and relation word passes ``textscan.scan`` before it
    is written. A name the scan flags, a name the scan would rewrite (an
    invisible character), a name holding a control character (a newline could
    forge a heading) and a name that is not valid UTF-8 are all withheld — the
    block quotes a path exactly or not at all — and one line says how many
    items were withheld. A withheld own file withholds its whole section.

    **Capped, and the cap bounds the work.** The id -> file index and the
    per-file adjacency are built once, in one pass over the relationships;
    sections are then rendered in order and rendering **stops** at the first
    one that would not fit :data:`CODE_EXCERPT_LIMIT` with the withheld line and
    the truncation marker reserved, so a path set covering a whole tree costs
    the index plus the few sections that fit. The text is cut between files and
    then ends with :data:`EXCERPT_TRUNCATED`. One section is itself bounded:
    :data:`EXCERPT_MAX_NEIGHBOURS` files per direction and
    :data:`EXCERPT_MAX_SITES` lines per relation, each overflow stated as a
    count.

    ``correlation`` (project, task, epoch, attempt) is carried on the one
    ``codegraph.excerpt`` event, which counts the files, the items rendered and
    the items withheld; an emit failure never reaches the caller.
    Nothing else leaves this function but the text.
    """
    patterns = ((own_paths,) if isinstance(own_paths, str)
                else tuple(str(path) for path in (own_paths or ())))
    if not patterns:
        return ""
    elements, relationships = _raw_document(graph)

    # The index: id -> file, and which files the Worker's paths cover. One pass.
    file_of: dict = {}
    covered: dict = {}
    for element in elements:
        identifier, path = element
        if not identifier or not path:
            continue
        file_of[identifier] = path
        if path not in covered:
            covered[path] = any(gates.matches(path, pattern)
                                for pattern in patterns)
    own = sorted(path for path, hit in covered.items() if hit)
    if not own:
        return ""

    # The adjacency of the covered files only: one pass over the relationships.
    # path -> {(direction, other path) -> {relation -> {line, ...}}}
    adjacency: dict = {path: {} for path in own}
    for source, destination, relation, line in relationships:
        near = file_of.get(source)
        far = file_of.get(destination)
        if near is None or far is None or near == far:
            continue
        if near in adjacency:
            (adjacency[near].setdefault((OUTBOUND, far), {})
             .setdefault(relation, set()).add(line))
        if far in adjacency:
            (adjacency[far].setdefault((INBOUND, near), {})
             .setdefault(relation, set()).add(line))

    head = f"{EXCERPT_HEADING}\n\n{EXCERPT_LEGEND}\n\n"
    # Reserved before any section is added, so the text is never over the cap
    # whatever is withheld or cut afterwards.
    reserve = (_text_size(_excerpt_withheld_line(10 ** 6)) + 1
               + _text_size(EXCERPT_TRUNCATED) + 1)
    used = _text_size(head)
    safe: dict = {}
    sections: list = []
    items = withheld = 0
    truncated = False
    for path in own:
        neighbours = adjacency[path]
        if not neighbours:
            continue
        section, rendered, held = _excerpt_section(path, neighbours, safe)
        withheld += held
        if section is None:
            continue
        cost = _text_size(section) + 1
        if used + cost + reserve > CODE_EXCERPT_LIMIT:
            truncated = True
            break
        sections.append(section)
        items += rendered
        used += cost

    if not sections and not withheld and not truncated:
        return ""
    lines = [head.rstrip("\n")] if not sections else [head + "\n".join(sections)]
    if withheld:
        lines.append(_excerpt_withheld_line(withheld))
    if truncated:
        lines.append(EXCERPT_TRUNCATED)
    text = "\n".join(lines)
    _emit("codegraph.excerpt", **_correlation(correlation), files=len(sections),
          items=items, withheld=withheld, truncated=truncated,
          bytes=_text_size(text))
    return text


def _raw_document(graph) -> tuple:
    """``(elements, relationships)`` as plain tuples, from any form of document.

    ``(id, source_file)`` and ``(source, destination, relation, line)``: the four
    facts the block needs, read without building a dataclass per row — the
    document is 4.3 MB for this repository's own tree.
    """
    if isinstance(graph, Graph):
        graph = graph.to_json()
    elif isinstance(graph, str):
        try:
            graph = json.loads(graph)
        except ValueError:
            graph = {}
    if not isinstance(graph, dict):
        graph = {}
    elements = [(str(item.get("id") or ""), str(item.get("source_file") or ""))
                for item in graph.get("elements") or ()
                if isinstance(item, dict)]
    relationships: list = []
    for item in graph.get("relationships") or ():
        if not isinstance(item, dict):
            continue
        try:
            line = int(item.get("via_location") or 0)
        except (TypeError, ValueError):
            line = 0
        relationships.append((str(item.get("source") or ""),
                              str(item.get("destination") or ""),
                              str(item.get("relation") or ""), line))
    return elements, relationships


def _excerpt_section(path: str, neighbours: dict, safe: dict) -> tuple:
    """One file's section: ``(text or None, items rendered, items withheld)``.

    Dependents first, then dependencies, each by path. A direction past
    :data:`EXCERPT_MAX_NEIGHBOURS` names that many and counts the rest, so the
    scan runs on what is written and on nothing else.
    """
    if not _quotable(path, safe):
        return None, 0, 1
    lines = [path]
    rendered = withheld = 0
    for direction, word in ((INBOUND, EXCERPT_USED_BY), (OUTBOUND, EXCERPT_USES)):
        others = sorted(other for way, other in neighbours if way == direction)
        shown = 0
        for index, other in enumerate(others):
            if shown >= EXCERPT_MAX_NEIGHBOURS:
                more = len(others) - index
                lines.append(EXCERPT_INDENT + EXCERPT_MORE.format(
                    more, "" if more == 1 else "s"))
                break
            relations = neighbours[(direction, other)]
            if not _quotable(other, safe) or not all(
                    _quotable(relation, safe) for relation in relations):
                withheld += 1
                continue
            sites = "; ".join(_excerpt_sites(relation, relations[relation])
                              for relation in sorted(relations, reverse=True))
            lines.append(f"{EXCERPT_INDENT}{word} {other}: {sites}")
            shown += 1
        rendered += shown
    if len(lines) == 1:
        return None, 0, withheld
    return "\n".join(lines), rendered, withheld


def _excerpt_sites(relation: str, found) -> str:
    """``imports line 3`` / ``calls lines 5, 9 (+2 more)`` for one relation."""
    numbers = sorted(found)
    shown = numbers[:EXCERPT_MAX_SITES]
    text = (f"{relation} line{'' if len(numbers) == 1 else 's'} "
            + ", ".join(str(number) for number in shown))
    if len(numbers) > len(shown):
        text += f" (+{len(numbers) - len(shown)} more)"
    return text


def _quotable(value: str, safe: dict) -> bool:
    """Whether one name may be written into a prompt exactly as it is.

    ``textscan.scan`` must flag nothing and rewrite nothing; beyond the scan, a
    control character (a newline in a filename would start a line of its own)
    and a lone surrogate (a path that is not UTF-8) are refused too, and so is
    an empty name. The answer is remembered per excerpt, so a name is scanned
    once however many sections name it.
    """
    known = safe.get(value)
    if known is None:
        clean, flags = textscan.scan(value)
        known = bool(value) and not flags and clean == value and not any(
            ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF
            for char in value)
        safe[value] = known
    return known


def _excerpt_withheld_line(count: int) -> str:
    """The one line that says how many items the scan withheld (the architecture excerpt's words)."""
    return "[" + EXCERPT_WITHHELD.format(count, "" if count == 1 else "s") + "]"


def _text_size(text: str) -> int:
    """A text's length in bytes, as the cap counts it."""
    return len(text.encode("utf-8", "replace"))


def _correlation(correlation) -> dict:
    """The four correlation keys ``debuglog.emit`` takes, and no other key."""
    if not isinstance(correlation, dict):
        return {}
    return {key: correlation[key] for key in ("project", "task", "epoch", "attempt")
            if key in correlation}
