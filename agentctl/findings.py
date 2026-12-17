"""agentctl/findings.py — advisory Findings from a diff.

Some signs of weak work are visible in a diff but make bad gates: a newly
skipped test, an ``except: pass``, a burst of ``# noqa``, a deleted assertion.
Each has legitimate uses, and each can be worded around, so a gate that refused
one would only train Workers to reword it. This module finds them and
does nothing else: a **Finding** is one match of a fixed, deterministic rule
against the Scheduler's own diff of one implementation attempt, and it never
changes a verdict, a retry, a Task's state or a pull request's draft status.

The five rules, over the added and modified lines of that diff:

1. a test skip or expected failure added — ``pytest.skip``,
   ``@pytest.mark.skip``, ``@pytest.mark.xfail``, ``unittest.skip``, and
   ``.skip(`` / ``.only(`` in a ``*.test.*`` or ``*.spec.*`` file;
2. an exception swallowed — ``except: pass``, ``except Exception: pass``, or an
   empty ``catch {}``;
3. three or more lint or type suppressions added in one file — ``# noqa``,
   ``# type: ignore``, ``eslint-disable``, ``@ts-ignore``;
4. an assertion line removed from a file that is **not frozen**;
5. a body replaced by ``pass``, ``...`` or ``raise NotImplementedError``.

Two more read different facts: ``architecture-invalid``
when an opted-in project's Architecture Snapshot is not valid, and
``architecture-unmapped`` when a file the attempt added is under no element's
``tomsquad.paths``. :func:`scan_architecture` takes the
execution's snapshot and the same change list; a project that has not opted in
gets neither rule.

``architecture-dependency`` reads both models at once: an import the attempt
added from a file of one element to a file of another, where the model holds
no relationship in that direction. :func:`scan_architecture_dependencies` takes
the snapshot, the change list and the code graphs of the attempt's two trees.

The code-side twin of ``architecture-orphaned`` is
``codegraph-dependents`` when the change removed or renamed a declaration, or
deleted a file, that a file **outside the change** still calls or imports.
:func:`scan_codegraph` takes the same change list, the graph of the claim's
Code Graph Snapshot and the graph of the commit the attempt produced; a project
whose claim recorded no document gets nothing.

Rules 1 to 3 are read from the added lines of the head content; rule 4 from the
removed lines of the base content; rule 5 by comparing a Python definition's body
in the base with the same definition's body in the head. **The base tree is not
optional**: ``Checkout.changes`` reports only ``(status, path)``, and a status
flag cannot tell a removed line from an untouched one, so a scan that cannot see
the before content would leave rules 4 and 5 silently dead. ``base_tree`` is
therefore a required keyword argument, and a caller that cannot supply it gets a
``TypeError`` rather than a scanner that looks like coverage and is not.

Everything here is pure: :func:`scan` reads two trees on disk,
:func:`scan_architecture` reads a snapshot record, :func:`scan_codegraph` reads
two graph documents, and each returns a list. It
runs no Git, calls no model, holds no state and writes nothing, so it has nothing
of its own to report: the Scheduler records its result.
"""

# debug: exempt — pure functions

from __future__ import annotations

import ast
import difflib
import re
from dataclasses import dataclass
from pathlib import Path

from agentctl import architecture, codegraph, decisions

# The rule names a Finding carries, and the report lists.
RULE_SKIP = "test-skip"
RULE_SWALLOWED = "swallowed-exception"
RULE_SUPPRESSIONS = "suppressions"
RULE_ASSERTION_REMOVED = "assertion-removed"
RULE_STUB_BODY = "stub-body"
# The three architecture rules. They read the
# attempt's change list and the execution's Architecture Snapshot, never a tree.
RULE_ARCH_INVALID = "architecture-invalid"
RULE_ARCH_UNMAPPED = "architecture-unmapped"
RULE_ARCH_ORPHANED = "architecture-orphaned"
#: The architecture rule that reads the code too: an import the change added
#: between two elements the model does not relate in that direction.
RULE_ARCH_DEPENDENCY = "architecture-dependency"
# The one code-graph rule. It reads the change list and
# two graph documents, and it names a calling site in a file the change left alone.
RULE_CODEGRAPH_DEPENDENTS = "codegraph-dependents"
# The one Decision Record rule. It reads the change list and the record the
# claim read, and it names a file an entry links that the change removes.
RULE_DECISIONS_ORPHANED = "decisions-orphaned"

#: Every rule this module names, in the order they were
#: added. ``agentctl.measures`` counts over this tuple and spells no rule of its
#: own, so a rule added here is counted without a second list to forget.
RULES = (
    RULE_SKIP,
    RULE_SWALLOWED,
    RULE_SUPPRESSIONS,
    RULE_ASSERTION_REMOVED,
    RULE_STUB_BODY,
    RULE_ARCH_INVALID,
    RULE_ARCH_UNMAPPED,
    RULE_ARCH_ORPHANED,
    RULE_CODEGRAPH_DEPENDENTS,
    RULE_DECISIONS_ORPHANED,
    RULE_ARCH_DEPENDENCY,
)

# How many suppressions in one file make rule 3 fire.
SUPPRESSION_LIMIT = 3

#: The architecture Findings' details. A Finding names a file and
#: not a diff line, so each carries line 0; the detail is what a human reads in
#: the attempt's evidence.
_ARCH_MISSING = "the architecture model file is missing from the starting commit"
_ARCH_BROKEN = "the architecture model is {status}: {detail}"
_ARCH_UNMAPPED = "no architecture element covers this added file"
_ARCH_ORPHANED = ("the change removed a file an architecture element maps: the "
                  "model describes code that is no longer there")
_ARCH_DEPENDENCY = ("imports {target} ({destination}), and the architecture model "
                    "has no relationship from {source} to {destination}")

#: The code-graph Finding's details. Each names the relation, the target
#: by its name and its path — never by a node id, which does not leave the
#: snapshot — and what the change did to it.
_DEPENDENTS_DELETED = ("{relation} {target}, a file this change deleted; "
                       "this file is outside the change")
_DEPENDENTS_REMOVED = ("{relation} {name} in {target}, which this change removed; "
                       "this file is outside the change")
_DEPENDENTS_RENAMED = ("{relation} {name} in {target}, which this change renamed "
                       "to {renamed}; this file is outside the change")

# Rule 1: the skip and expected-failure forms, and the JavaScript ones, which
# fire only in a test file.
_SKIP_PATTERNS = (
    re.compile(r"\bpytest\.skip\b"),
    re.compile(r"@pytest\.mark\.skip\b"),
    re.compile(r"@pytest\.mark\.xfail\b"),
    re.compile(r"\bunittest\.skip\b"),
)
_JS_SKIP_PATTERNS = (re.compile(r"\.(?:skip|only)\s*\("),)
_JS_TEST_MARKERS = (".test.", ".spec.")

# Rule 2: the three swallowed-exception forms. The first two are one line, the
# third the same shape with the body on the next; the fourth is an empty catch.
_SWALLOW_PATTERNS = (
    re.compile(r"^[ \t]*except\b[^:\n]*:[ \t]*pass\b", re.M),
    re.compile(r"^[ \t]*except\b[^:\n]*:[ \t]*\n[ \t]*pass\b", re.M),
    re.compile(r"\bcatch\b[^{\n]*\{(?:[ \t]*\n)?[ \t]*\}", re.M),
)

# Rule 3: one line per suppression, counted per file.
_SUPPRESSION_PATTERNS = (
    re.compile(r"#\s*noqa\b"),
    re.compile(r"#\s*type:\s*ignore\b"),
    re.compile(r"eslint-disable"),
    re.compile(r"@ts-ignore\b"),
)

# Rule 4: what an assertion line looks like — Python's statement, unittest's
# methods, and the `expect(` of the JavaScript runners.
_ASSERTION_PATTERNS = (
    re.compile(r"^assert\b"),
    re.compile(r"^\w[\w.]*\.assert\w*\s*\("),
    re.compile(r"^expect\s*\("),
)

@dataclass(frozen=True)
class Finding:
    """One match of one rule: which rule, where, and the line it matched."""

    rule: str
    path: str
    line: int
    text: str

    def as_dict(self) -> dict:
        """The plain mapping the attempt's ``evidence`` and a report carry."""
        return {"rule": self.rule, "path": self.path, "line": self.line,
                "text": self.text}


def scan(changes, tree, *, base_tree, frozen=()) -> list[Finding]:
    """Every Finding in one attempt's change list, in a stable order.

    ``changes`` are the ``(status, path)`` pairs ``Checkout.changes()`` returned;
    ``tree`` is a clean export of the commit the attempt produced and
    ``base_tree`` one of the commit it started from. ``frozen`` is the queue's
    frozen record, or any iterable of its paths: an assertion removed from a
    frozen file is not a Finding, because a frozen file cannot change anyway.

    Pure and deterministic: the same three arguments always give the same list,
    and neither tree is written to.
    """
    frozen_paths = set(frozen)
    found: list[Finding] = []

    for status, path in changes:
        head = _read(tree, path)
        base = _read(base_tree, path)
        if head is None and base is None:
            continue
        added, removed = _added_and_removed(base, head)

        if head is not None and status in ("A", "M"):
            found += _added_lines_findings(path, head, added)
        if status == "M" and head is not None and base is not None:
            found += _stub_bodies(path, base, head)
        if status in ("M", "D") and path not in frozen_paths and base is not None:
            found += _removed_assertions(path, base, removed)

    return _ordered(found)


# --- the three architecture rules ------------


def scan_architecture(changes, snapshot) -> list[Finding]:
    """The three architecture Findings of one attempt.

    An opted-in project keeps one Structurizr DSL workspace, and the Scheduler
    records an Architecture Snapshot of the Task's starting commit. This
    scan reads that record and the attempt's own change list and nothing else: it
    never parses the Worker's tree, which cannot change the protected model
    anyway.

    ``snapshot`` is the record the Scheduler stored, or ``None`` for a project that has
    not opted in — and then there is no Finding at all. A snapshot whose status
    is not ``valid`` is one ``architecture-invalid`` Finding on the workspace
    path, naming the status and the first line of the record's errors; ``absent``
    says the model file is missing. A ``valid`` snapshot gives one
    ``architecture-unmapped`` Finding per file the change list **added** (``A``)
    that :func:`agentctl.architecture.covering` matches to no element, and one
    ``architecture-orphaned`` Finding per file it **removed** (``D``) that an
    element's paths did cover — the model describing code that is no longer
    there. A modified file is neither: editing mapped code is not losing it, and
    a rule that fired there would fire on nearly every attempt.

    The third rule exists because the drift it names cannot be repaired in the
    change that caused it: the workspace is a Protected Path, and the one
    Worker that may add to it — the Model Worker — never removes what exists,
    so the Finding is what tells the human at review instead. It gates
    nothing, as ever.

    Pure and deterministic: the same arguments always give the same list, in the
    change list's own order. Nothing here decides anything — the Findings change
    no verdict, retry, state or draft status.
    """
    if not isinstance(snapshot, dict) or not snapshot:
        return []
    path = str(snapshot.get("path") or "")
    status = snapshot.get("status")
    if status != "valid":
        return [Finding(RULE_ARCH_INVALID, path, 0, _arch_invalid(status, snapshot))]

    graph = architecture.Graph.from_json(snapshot.get("graph"))
    found: list[Finding] = []
    for change_status, changed_path in changes or ():
        covers = bool(architecture.covering(graph, changed_path))
        if change_status == "A" and not covers:
            found.append(Finding(RULE_ARCH_UNMAPPED, changed_path, 0, _ARCH_UNMAPPED))
        elif change_status == "D" and covers:
            found.append(Finding(RULE_ARCH_ORPHANED, changed_path, 0, _ARCH_ORPHANED))
    return found


def scan_architecture_dependencies(changes, snapshot, base_graph,
                                   head_graph) -> list[Finding]:
    """The ``architecture-dependency`` Findings of one attempt.

    The code graph knows the imports and the Architecture Snapshot knows the
    elements and their relationships; neither alone knows that this change made
    one part of the system use another the model does not let it use.
    ``snapshot`` is the execution's record, ``base_graph`` and ``head_graph``
    the code-graph documents (``codegraph.extract``'s) of the commit the
    attempt started from and of the one it produced.

    An ``imports`` edge of the head graph is a Finding when all of this holds:

    - it is **new**: the base graph has no import from the same file to the
      same file, and the importing file is one the change added or modified;
    - both files are **mapped**: each end's element is the narrowest one whose
      ``tomsquad.paths`` cover it — the one deepest in the model, the first in
      the model's order between two equally deep. A file no element covers is
      ``architecture-unmapped``'s business and never this rule's;
    - it **crosses a boundary**: the two elements differ, and neither contains
      the other — a container's code may use its own components and the
      reverse, and a system's tests their system's containers;
    - **no relationship** of the model leads that way: from the importing
      element or one of its ancestors to the imported element or one of its
      ancestors, where an ancestor the two share does not count. So a
      relationship of a parent applies to its children, ``a -> b`` never allows
      ``b -> a``, and two components of one container need their own.

    One Finding per (importing file, imported file), at the first line that
    imports it; the detail names the imported file and both elements by name.
    A snapshot that is not ``valid``, no snapshot, and a missing base or head
    graph give no Finding — without the before no edge can be called new.

    Pure and deterministic, ordered by path and then line, and it decides
    nothing — no verdict, retry, Task state or draft status reads it.
    """
    if not isinstance(snapshot, dict) or snapshot.get("status") != "valid":
        return []
    if base_graph is None or head_graph is None:
        return []
    head = _graph(head_graph)
    if head is None:
        return []
    base = _graph(base_graph) or codegraph.Graph((), ())
    model = architecture.Graph.from_json(snapshot.get("graph"))
    if not model.elements:
        return []
    touched = {str(path) for status, path in changes or () if status != "D"}
    before = _imports(base)
    chains = _chains(model)
    allowed = {(str(item.source), str(item.destination))
               for item in model.relationships}
    names = {str(element.id): element.name for element in model.elements}

    found: list[Finding] = []
    for (importer, imported), line in _imports(head).items():
        if importer not in touched or (importer, imported) in before:
            continue
        source = _narrowest(model, chains, importer)
        destination = _narrowest(model, chains, imported)
        if source is None or destination is None:
            continue
        up, down = chains[source], chains[destination]
        if source in down or destination in up:
            continue            # one element, or one inside the other
        shared = set(up) & set(down)
        if any((left, right) in allowed for left in up if left not in shared
               for right in down if right not in shared):
            continue
        found.append(Finding(RULE_ARCH_DEPENDENCY, importer, line,
                             _ARCH_DEPENDENCY.format(
                                 target=imported, source=names[source],
                                 destination=names[destination])))
    return _ordered(found)


def _imports(graph) -> dict:
    """Every in-tree import of a code graph: (importer, imported) -> first line."""
    files = {element.id: element.source_file for element in graph.elements
             if element.kind == codegraph.FILE}
    edges: dict = {}
    for item in graph.relationships:
        target = files.get(item.destination)
        if item.relation != codegraph.IMPORTS or not target or not item.via_file:
            continue        # an external module names no file
        if target == item.via_file:
            continue
        key = (item.via_file, target)
        edges[key] = min(edges.get(key, item.via_location), item.via_location)
    return edges


def _chains(model) -> dict:
    """Each element's id, to itself and its ancestors, nearest first.

    Ids are compared as text, as the snapshot's JSON may give them either way.
    A parent the model does not hold ends the chain, and so does a cycle.
    """
    parents = {str(element.id): (None if element.parent is None
                                 else str(element.parent))
               for element in model.elements}
    chains: dict = {}
    for element in model.elements:
        chain = [str(element.id)]
        while parents.get(chain[-1]) in parents and parents[chain[-1]] not in chain:
            chain.append(parents[chain[-1]])
        chains[str(element.id)] = tuple(chain)
    return chains


def _narrowest(model, chains, path: str):
    """The id of the narrowest element covering ``path``, or None.

    The deepest covering element wins — a component before its container,
    a container before its system — and between two equally deep, the first in
    the model's own order.
    """
    covering = [str(element.id) for element in architecture.covering(model, path)]
    if not covering:
        return None
    deepest = max(len(chains[item]) for item in covering)
    return next(item for item in covering if len(chains[item]) == deepest)


def scan_decisions(changes, record) -> list[Finding]:
    """The Decision Record Finding of one attempt.

    ``record`` is what the Scheduler read at the Task's starting commit
    (:func:`agentctl.decisions.read`), or ``None`` for a project that keeps no
    record — and then there is no Finding. One ``decisions-orphaned`` Finding per
    file the change list **removed** (``D``) that an entry of the record links:
    the place every agent is told to look for a decision would point at nothing.
    The record is a Protected Path, so the change that removes the file cannot
    repair the entry; the Finding tells the human at review. A modified or an
    added file is nothing here.

    Pure and deterministic, in the record's own order, and it decides nothing.
    """
    removed = [path for status, path in changes or () if status == "D"]
    return [Finding(RULE_DECISIONS_ORPHANED, found["path"], 0,
                    f"the Decision Record's entry {found['entry']} links this"
                    f" file, and this change removes it")
            for found in decisions.orphaned(record, removed)]


def _arch_invalid(status, snapshot) -> str:
    """The ``architecture-invalid`` detail: the status, and the first error line."""
    if status == "absent":
        return _ARCH_MISSING
    detail = _first_line(snapshot.get("errors"))
    if not detail:
        return f"the architecture model is {status}"
    return _ARCH_BROKEN.format(status=status, detail=detail)


def _first_line(value) -> str:
    """The first non-empty line of a record's errors, or ``""``."""
    text = str(value or "").strip()
    return text.splitlines()[0].strip() if text else ""


# --- the code-graph rule -------------


def scan_codegraph(changes, base_graph, head_graph=None) -> list[Finding]:
    """The ``codegraph-dependents`` Findings of one attempt.

    The Scheduler knows the diff and the code graph knows the callers; neither
    alone knows that this change breaks that caller. ``changes`` are the
    attempt's ``(status, path)`` pairs, ``base_graph`` is the document of the
    claim's Code Graph Snapshot (``codegraph.extract``'s — a dict, its JSON
    text or a ``codegraph.Graph``) and ``head_graph`` the same document for the
    commit the attempt produced.

    A relationship of the base graph is a Finding when all three hold:

    - its **target is gone** — the file it lives in was deleted (``D``), or the
      target is a declaration of a file the change touched and the new graph
      still reads that file but no longer names the declaration;
    - its **caller is another file**; and
    - that **caller is outside the change**: a file the change added, modified
      or deleted is the change's own to answer for, and is never reported.

    One Finding per (caller, removed target), at the first site that states the
    relation: the path is the caller's, the line is the calling site, and the
    detail names the relation, the target and where it lived. A **rename** is a
    removal — the old name is gone from the new graph — and when the file lost
    exactly one declaration of a kind and gained exactly one, the detail names
    both. A rename git reports as a ``D`` and an ``A`` is a deleted file here.

    A modified file is never a Finding on its own: a declaration must be gone,
    and without a new graph that still reads the file nothing can say so — no
    ``head_graph``, an empty one, or one the extraction refused judges deleted
    files only, which the change list states by itself. A project whose claim
    recorded no document (``None``, empty) gets no Finding at all.

    Pure and deterministic: neither document is changed, the same arguments
    always give the same list, ordered by path and then line. It decides
    nothing — no verdict, retry, Task state or draft status reads it —
    and no node id reaches a Finding.
    """
    base = _graph(base_graph)
    if base is None or not base.relationships:
        return []
    statuses = {str(path): status for status, path in changes or ()}
    if not statuses:
        return []
    deleted = {path for path, status in statuses.items() if status == "D"}
    head = _graph(head_graph)
    head_files, head_declared = _declared(head)
    base_files, base_declared = _declared(base)
    by_id = {element.id: element for element in base.elements}

    # (caller, target file, target kind, target name) -> the sites and relations
    grouped: dict = {}
    for item in base.relationships:
        target = by_id.get(item.destination)
        if target is None:
            continue            # an external module names no element
        caller = item.via_file
        home = target.source_file
        if not caller or caller == home or caller in statuses:
            continue
        if home not in deleted:
            if target.kind == codegraph.FILE:
                continue        # a file that is still there is not removed
            if home not in statuses or home not in head_files:
                continue        # untouched, or the new graph cannot say
            if (target.kind, target.name) in head_declared.get(home, ()):
                continue        # still declared: modified, never a Finding
        key = (caller, home, target.kind, target.name)
        sites = grouped.setdefault(key, {"lines": [], "relations": set()})
        sites["lines"].append(item.via_location)
        sites["relations"].add(item.relation)

    found: list[Finding] = []
    for (caller, home, kind, name), sites in grouped.items():
        relation = " and ".join(sorted(sites["relations"]))
        if kind == codegraph.FILE:
            detail = _DEPENDENTS_DELETED.format(relation=relation, target=home)
        else:
            renamed = None if home in deleted else _renamed_to(
                kind, base_declared.get(home, ()), head_declared.get(home, ()))
            if renamed is None:
                detail = _DEPENDENTS_REMOVED.format(
                    relation=relation, name=name, target=home)
            else:
                detail = _DEPENDENTS_RENAMED.format(
                    relation=relation, name=name, target=home, renamed=renamed)
        found.append(Finding(RULE_CODEGRAPH_DEPENDENTS, caller,
                             min(sites["lines"]), detail))
    return _ordered(found)


def _graph(document):
    """One graph document as a ``codegraph.Graph``, or None when there is none.

    A document that is not JSON is no graph, exactly as a missing one is: this
    rule never turns an unreadable record into a Finding.
    """
    if isinstance(document, codegraph.Graph):
        return document
    if not document:
        return None
    try:
        return codegraph.Graph.from_json(document)
    except (TypeError, ValueError):
        return None


def _declared(graph) -> tuple:
    """A graph's files, and each file's declarations as ``(kind, name)`` pairs."""
    files: set = set()
    declared: dict = {}
    for element in (graph.elements if graph is not None else ()):
        if element.kind == codegraph.FILE:
            files.add(element.source_file)
        else:
            declared.setdefault(element.source_file, set()).add(
                (element.kind, element.name))
    return files, declared


def _renamed_to(kind: str, before, after) -> str | None:
    """The new name, when a file lost one declaration of a kind and gained one.

    Anything else — two gone, none added, two added — is not a rename this rule
    can name without guessing, and the Finding then says *removed*.
    """
    gone = {name for item_kind, name in before
            if item_kind == kind and (item_kind, name) not in after}
    new = {name for item_kind, name in after
           if item_kind == kind and (item_kind, name) not in before}
    if len(gone) == 1 and len(new) == 1:
        return next(iter(new))
    return None


# --- reading the two trees ------------------------------------------------------


def _read(tree, path: str) -> str | None:
    """One file of an exported tree as text, or None when it is not there.

    A binary file, or one that is not valid UTF-8, is not text a rule can read
    and is skipped rather than guessed at.
    """
    if tree is None:
        return None
    try:
        return (Path(tree) / path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _added_and_removed(base: str | None, head: str | None) -> tuple:
    """The added head lines and the removed base lines, by line number.

    The diff is computed here, from the two contents, because the change list
    the Scheduler holds is only a status flag per path. 1-based numbers, as an
    editor and a report count them.
    """
    base_lines = (base or "").splitlines()
    head_lines = (head or "").splitlines()
    added: dict[int, str] = {}
    removed: dict[int, str] = {}
    matcher = difflib.SequenceMatcher(None, base_lines, head_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "insert"):
            for offset in range(j2 - j1):
                added[j1 + offset + 1] = head_lines[j1 + offset]
        if tag in ("replace", "delete"):
            for offset in range(i2 - i1):
                removed[i1 + offset + 1] = base_lines[i1 + offset]
    return added, removed


def _ordered(found) -> list[Finding]:
    """Deduplicated and ordered by path, then line — never by how it was found."""
    return sorted({finding for finding in found},
                  key=lambda item: (item.path, item.line, item.rule, item.text))


# --- rules 1 and 2: the added lines ---------------------------------------------


def _added_lines_findings(path: str, head: str, added: dict) -> list[Finding]:
    """The rules that read the added lines of one file's head content."""
    lines = head.splitlines()
    patterns = list(_SKIP_PATTERNS)
    if _is_web_test(path):
        patterns += list(_JS_SKIP_PATTERNS)
    found = _matches(RULE_SKIP, path, head, lines, added, patterns)
    found += _matches(RULE_SWALLOWED, path, head, lines, added, _SWALLOW_PATTERNS)
    found += _suppressions(path, head, lines, added)
    return found


def _matches(rule, path, text, lines, added, patterns) -> list[Finding]:
    """One Finding per match whose line span touches a line the diff added.

    A pattern may span two lines — ``except Exception:`` above a new ``pass`` —
    and the reported line is the first one it matched, which is where the rule
    begins; the match stands when *any* line of it was added or modified.
    """
    found: list[Finding] = []
    for pattern in patterns:
        for match in pattern.finditer(text):
            first = _line_at(text, match.start())
            last = _line_at(text, max(match.start(), match.end() - 1))
            if not any(number in added for number in range(first, last + 1)):
                continue
            found.append(Finding(rule, path, first, _line_text(lines, first)))
    return found


def _suppressions(path, head, lines, added) -> list[Finding]:
    """Rule 3: three or more suppressions added in one file, one Finding each.

    Below the limit the suppressions are ordinary work and are not listed; at or
    above it the file has suppressed its own checks enough times to be worth the
    human's attention, and every one of them is named.
    """
    hits = [(number, _line_text(lines, number)) for number in sorted(added)
            if any(pattern.search(lines[number - 1])
                   for pattern in _SUPPRESSION_PATTERNS)]
    if len(hits) < SUPPRESSION_LIMIT:
        return []
    return [Finding(RULE_SUPPRESSIONS, path, number, text) for number, text in hits]


def _is_web_test(path: str) -> bool:
    """Whether a path is a ``*.test.*`` or ``*.spec.*`` file."""
    name = Path(path).name
    return any(marker in name for marker in _JS_TEST_MARKERS)


def _line_at(text: str, position: int) -> int:
    """The 1-based line number a character position falls on."""
    return text.count("\n", 0, position) + 1


def _line_text(lines, number: int) -> str:
    """One line of the head content, without its indentation."""
    if 1 <= number <= len(lines):
        return lines[number - 1].strip()
    return ""


# --- rule 4: an assertion line removed from a file that is not frozen -----------


def _removed_assertions(path: str, base: str, removed: dict) -> list[Finding]:
    """Every assertion line the diff removed, reported at its base line."""
    lines = base.splitlines()
    return [Finding(RULE_ASSERTION_REMOVED, path, number, _line_text(lines, number))
            for number in sorted(removed)
            if _is_assertion(lines[number - 1])]


def _is_assertion(line: str) -> bool:
    """Whether a line is an assertion, in the forms the rules name."""
    stripped = line.strip()
    return any(pattern.match(stripped) for pattern in _ASSERTION_PATTERNS)


# --- rule 5: a body replaced by a stub ------------------------------------------


def _stub_bodies(path: str, base: str, head: str) -> list[Finding]:
    """Every body the head replaced with a stub, one Finding each.

    Only a Python file is read this way: ``pass``, ``...`` and
    ``raise NotImplementedError`` are Python's own forms, and the definition's
    qualified name is what pairs the base's body with the head's. A definition
    the base did not have is not a *replacement*, and a definition whose base
    body was already a stub replaced nothing.
    """
    if Path(path).suffix != ".py":
        return []
    base_defs = _definitions(base)
    head_defs = _definitions(head)
    lines = head.splitlines()
    found: list[Finding] = []
    for name, node in sorted(head_defs.items()):
        stub = _stub_line(node)
        if stub is None:
            continue
        before = base_defs.get(name)
        if before is None or _stub_line(before) is not None:
            continue
        found.append(Finding(RULE_STUB_BODY, path, stub, _line_text(lines, stub)))
    return found


def _definitions(text: str) -> dict:
    """Every function and method of a Python file, by qualified name.

    A repeated name is kept apart by its occurrence — ``f``, ``f#2`` — so two
    definitions of one name are each compared with their own counterpart. A file
    that does not parse has no definitions and therefore no Finding: a rule of
    this module never turns a syntax error into a verdict.
    """
    try:
        module = ast.parse(text)
    except (SyntaxError, ValueError):
        return {}
    found: dict[str, ast.AST] = {}
    seen: dict[str, int] = {}

    def walk(body, prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = f"{prefix}{node.name}"
                seen[name] = seen.get(name, 0) + 1
                key = name if seen[name] == 1 else f"{name}#{seen[name]}"
                found[key] = node
                walk(node.body, f"{name}.")
            elif isinstance(node, ast.ClassDef):
                walk(node.body, f"{prefix}{node.name}.")

    walk(module.body, "")
    return found


def _stub_line(node) -> int | None:
    """The line of a definition's body when that body is exactly one stub.

    A docstring above the stub changes nothing — it adds no behaviour — but any
    other statement means the body does something and is not a stub.
    """
    body = list(node.body)
    while body and _is_docstring(body[0]):
        body = body[1:]
    if len(body) != 1 or not _is_stub(body[0]):
        return None
    return body[0].lineno


def _is_docstring(statement) -> bool:
    return (isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str))


def _is_stub(statement) -> bool:
    """Whether a statement is one of the three stub bodies."""
    if isinstance(statement, ast.Pass):
        return True
    if (isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
            and statement.value.value is Ellipsis):
        return True
    if isinstance(statement, ast.Raise):
        return _raises_not_implemented(statement.exc)
    return False


def _raises_not_implemented(exc) -> bool:
    """``raise NotImplementedError`` and ``raise NotImplementedError(...)``."""
    if isinstance(exc, ast.Call):
        exc = exc.func
    return isinstance(exc, ast.Name) and exc.id == "NotImplementedError"
