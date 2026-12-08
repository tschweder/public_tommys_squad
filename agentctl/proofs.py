"""agentctl/proofs.py — two advisory proofs on the lines a Task changed.

Green says the tests pass. It does not say the tests *look at* the change:
a suite can be green over code it never runs, and over code it runs without
asserting anything about. Two measurements say more, both taken on the
implementation commit and both about **the changed lines only** — the lines
the implementation Stage added or rewrote, read from git:

- **coverage** — which of those lines the Acceptance Command executes. For
  Python the measurement is a ``sitecustomize`` hook in the gate's Sandbox
  (``sys.settrace``, no dependency the Worker image does not have): it records
  the executed lines of the changed files and, from their compiled code, which
  lines are executable at all.
- **mutation** — for each small change to one of those lines (``==`` to
  ``!=``, ``+`` to ``-``, a constant, a returned value), whether the
  Acceptance Command notices. A mutant the suite still passes on *survived*:
  the tests did not care what that line does. The mutants are generated here
  from the file's syntax tree and run one after another in one Sandbox, each
  under its own timeout, at most ``max_mutants`` of them inside a total budget.

Both are a project's to replace: a command of its own that writes the same
JSON (``proof.coverage.command``, ``proof.mutation.command``) is how another
language is measured. Both report and decide nothing unless the project names
a minimum (``proof.coverage.min``, ``proof.mutation.min_score``).

What comes out of a Sandbox is hostile data: the result files are parsed
defensively, bounded, and reduced to the files and lines that were asked about.
"""

from __future__ import annotations

import ast
import copy
import json
import re
import shlex
import time
import uuid
from pathlib import Path

from . import debuglog
from .sandbox import Sandbox, UnsafeOutput, _correlation

COMPONENT = "gates"

#: Where a measurement writes its result, inside the Sandbox.
COVERAGE_FILE = "/tmp/tomsquad/coverage.jsonl"
MUTATION_FILE = "/tmp/tomsquad/mutation.json"

#: The exchange directory the coverage hook is written into (never committed).
DIRECTORY = ".tomsquad/cover"

_HUNK = re.compile(rb"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


# --- the changed lines ------------------------------------------------------------


def changed_lines(diff: bytes) -> dict:
    """``{path: [line, …]}`` of the lines a ``git diff -U0`` added or rewrote.

    Deleted lines have no line in the new file and are not listed; a file the
    diff deleted has none at all.
    """
    found: dict[str, list] = {}
    path = None
    for line in diff.splitlines():
        if line.startswith(b"+++ "):
            name = line[4:].decode("utf-8", "surrogateescape")
            path = None if name == "/dev/null" else name[2:] if name[:2] == "b/" else name
        elif path is not None:
            match = _HUNK.match(line)
            if match:
                start, count = int(match.group(1)), int(match.group(2) or 1)
                found.setdefault(path, []).extend(range(start, start + count))
    return {name: sorted(set(lines)) for name, lines in found.items() if lines}


# --- coverage ---------------------------------------------------------------------

COVER_HOOK = '''\
"""The coverage hook of a gate's run (agentctl/proofs.py). Not project code."""
import atexit
import json
import os
import sys
import threading

_ROOT = os.getcwd()
_FILES = {os.path.join(_ROOT, name) for name in
          os.environ.get("TOMSQUAD_COVER_FILES", "").split(os.pathsep) if name}
_SEEN = {}


def _local(frame, event, arg):
    if event == "line":
        _SEEN[frame.f_code.co_filename].add(frame.f_lineno)
    return _local


def _trace(frame, event, arg):
    name = frame.f_code.co_filename
    if name in _FILES:
        _SEEN.setdefault(name, set()).add(frame.f_lineno)
        return _local
    return None


def _executable(path):
    lines = set()
    try:
        with open(path, "rb") as handle:
            pending = [compile(handle.read(), path, "exec")]
    except Exception:
        return None
    while pending:
        code = pending.pop()
        lines.update(line for _start, _end, line in code.co_lines() if line)
        pending.extend(const for const in code.co_consts if hasattr(const, "co_lines"))
    return sorted(lines)


def _write():
    sys.settrace(None)
    record = {os.path.relpath(path, _ROOT): {"executed": sorted(_SEEN.get(path, ())),
                                             "executable": _executable(path)}
              for path in _FILES}
    try:
        os.makedirs(os.path.dirname(os.environ["TOMSQUAD_COVERAGE"]), exist_ok=True)
        with open(os.environ["TOMSQUAD_COVERAGE"], "a") as handle:
            handle.write(json.dumps(record) + "\\n")
    except Exception:
        pass


if _FILES and os.environ.get("TOMSQUAD_COVERAGE"):
    threading.settrace(_trace)
    sys.settrace(_trace)
    atexit.register(_write)
'''


def cover_command(acceptance: str, files) -> str:
    """The Acceptance Command under the coverage hook, for these files."""
    joined = ":".join(str(name) for name in files)
    return (f"export TOMSQUAD_COVER_FILES={shlex.quote(joined)}"
            f" TOMSQUAD_COVERAGE={COVERAGE_FILE}"
            f" PYTHONPATH=/workspace/{DIRECTORY}${{PYTHONPATH:+:$PYTHONPATH}}"
            f" && {acceptance}")


def write_cover_hook(tree) -> None:
    directory = Path(tree) / DIRECTORY
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "sitecustomize.py").write_text(COVER_HOOK, encoding="utf-8")


def coverage_result(raw: bytes | None, changed: dict) -> dict:
    """The measurement, reduced to the changed lines.

    ``raw`` is the result file: one JSON object per process that ran, each
    ``{file: {executed: […], executable: […]}}``. Lines are merged across
    processes; a changed line that is not executable — a comment, a blank, a
    docstring's continuation — is not counted. A file nothing measured is
    listed with ``measured: false`` and counts as uncovered, because code the
    suite never even loaded is not covered by it.
    """
    executed: dict[str, set] = {}
    executable: dict[str, set] = {}
    for line in (raw or b"").splitlines()[:200]:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        for name, entry in record.items():
            if name not in changed or not isinstance(entry, dict):
                continue
            for key, into in (("executed", executed), ("executable", executable)):
                values = entry.get(key)
                if isinstance(values, list):
                    into.setdefault(name, set()).update(
                        value for value in values
                        if isinstance(value, int) and not isinstance(value, bool))
    files, total, hit = {}, 0, 0
    for name, lines in sorted(changed.items()):
        measured = name in executable
        wanted = sorted(set(lines) & executable[name]) if measured else list(lines)
        covered = sorted(set(wanted) & executed.get(name, set()))
        files[name] = {"measured": measured, "lines": len(wanted),
                       "covered": len(covered),
                       "uncovered": sorted(set(wanted) - set(covered))}
        total, hit = total + len(wanted), hit + len(covered)
    return {"lines": total, "covered": hit,
            "percent": None if total == 0 else round(100 * hit / total, 1),
            "files": files}


def measure_coverage(tree, acceptance: str, changed: dict, *, image, labels,
                     timeout, limits=None, command: str | None = None) -> dict:
    """Run the Acceptance Command once more, measuring the changed lines.

    ``command`` is the project's own measurement, run instead of the hook: it
    is handed the files (``TOMSQUAD_COVER_FILES``) and where to write
    (``TOMSQUAD_COVERAGE``) and writes the same JSON lines.
    """
    files = sorted(changed)
    if command:
        run = (f"export TOMSQUAD_COVER_FILES={shlex.quote(':'.join(files))}"
               f" TOMSQUAD_COVERAGE={COVERAGE_FILE} && mkdir -p /tmp/tomsquad && {command}")
    else:
        write_cover_hook(tree)
        run = ("mkdir -p /tmp/tomsquad && export TOMSQUAD_JUNIT=/tmp/tomsquad/junit.xml && "
               + cover_command(acceptance, files))
    sandbox = Sandbox.create(image, name=f"tsq-gate-{uuid.uuid4().hex[:10]}",
                             labels=labels, **({} if limits is None else {"limits": limits}))
    try:
        sandbox.copy_in(tree)
        result = sandbox.exec(run, timeout=timeout)
        try:
            raw = sandbox.read_file(COVERAGE_FILE)
        except UnsafeOutput:
            raw = None
    finally:
        sandbox.destroy()
    measured = coverage_result(raw, changed)
    measured["exit_code"] = result.exit_code
    debuglog.emit(COMPONENT, "gate.coverage", lines=measured["lines"],
                  covered=measured["covered"], percent=measured["percent"],
                  exit_code=result.exit_code, **_correlation(labels))
    return measured


# --- mutation ---------------------------------------------------------------------

_COMPARE = {ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.Lt: ast.GtE, ast.GtE: ast.Lt,
            ast.Gt: ast.LtE, ast.LtE: ast.Gt, ast.Is: ast.IsNot, ast.IsNot: ast.Is,
            ast.In: ast.NotIn, ast.NotIn: ast.In}
_BINARY = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.FloorDiv,
           ast.Div: ast.Mult, ast.FloorDiv: ast.Mult, ast.Mod: ast.Mult}
_BOOLEAN = {ast.And: ast.Or, ast.Or: ast.And}
_SYMBOL = {ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.GtE: ">=", ast.Gt: ">",
           ast.LtE: "<=", ast.Is: "is", ast.IsNot: "is not", ast.In: "in",
           ast.NotIn: "not in", ast.Add: "+", ast.Sub: "-", ast.Mult: "*",
           ast.Div: "/", ast.FloorDiv: "//", ast.Mod: "%", ast.And: "and",
           ast.Or: "or"}


def _docstrings(tree) -> set:
    """The ids of the constants that are docstrings: text, not behaviour."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)) and node.body:
            first = node.body[0]
            if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)):
                found.add(id(first.value))
    return found


def _changes(node, docstrings) -> list:
    """``(description, apply)`` for every mutation of one node."""
    found = []
    if isinstance(node, ast.Compare):
        for index, op in enumerate(node.ops):
            swap = _COMPARE.get(type(op))
            if swap:
                found.append((f"{_SYMBOL[type(op)]} → {_SYMBOL[swap]}",
                              lambda target, index=index, swap=swap:
                              target.ops.__setitem__(index, swap())))
    elif isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
        swap = _BINARY[type(node.op)]
        found.append((f"{_SYMBOL[type(node.op)]} → {_SYMBOL[swap]}",
                      lambda target, swap=swap: setattr(target, "op", swap())))
    elif isinstance(node, ast.BoolOp):
        swap = _BOOLEAN[type(node.op)]
        found.append((f"{_SYMBOL[type(node.op)]} → {_SYMBOL[swap]}",
                      lambda target, swap=swap: setattr(target, "op", swap())))
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        found.append(("not x → x", "unwrap"))
    elif isinstance(node, ast.Constant) and id(node) not in docstrings:
        value = node.value
        if isinstance(value, bool):
            found.append((f"{value} → {not value}",
                          lambda target, value=value: setattr(target, "value", not value)))
        elif isinstance(value, (int, float)):
            found.append((f"{value!r} → {value + 1!r}",
                          lambda target, value=value: setattr(target, "value", value + 1)))
        elif isinstance(value, str) and value:
            found.append((f"{value[:20]!r} → ''",
                          lambda target: setattr(target, "value", "")))
    elif isinstance(node, ast.Return) and node.value is not None and not (
            isinstance(node.value, ast.Constant) and node.value.value is None):
        found.append(("return … → return None",
                      lambda target: setattr(target, "value", ast.Constant(None))))
    return found


def mutants(source: str, lines) -> list:
    """Every mutant of the given lines: ``{line, mutation, source}``, in order.

    One syntactic change each, to a node that *starts* on one of the lines.
    A file that does not parse has no mutants — the parse gate's business.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    wanted = set(lines)
    docstrings = _docstrings(tree)
    nodes = [node for node in ast.walk(tree)
             if getattr(node, "lineno", None) in wanted]
    order = {id(node): position for position, node in enumerate(ast.walk(tree))}
    found = []
    for node in sorted(nodes, key=lambda node: (node.lineno, node.col_offset,
                                                order[id(node)])):
        for number, (description, apply) in enumerate(_changes(node, docstrings)):
            clone = copy.deepcopy(tree)
            target = [candidate for candidate in ast.walk(clone)][order[id(node)]]
            if apply == "unwrap":
                for parent in ast.walk(clone):
                    for name, value in ast.iter_fields(parent):
                        if value is target:
                            setattr(parent, name, target.operand)
                        elif isinstance(value, list) and target in value:
                            value[value.index(target)] = target.operand
            else:
                _changes(target, _docstrings(clone))[number][1](target)
            try:
                mutated = ast.unparse(ast.fix_missing_locations(clone)) + "\n"
            except Exception:  # noqa: BLE001 — a mutant that cannot be written is none
                continue
            found.append({"line": node.lineno, "mutation": description,
                          "source": mutated})
    return found


def _sample(items: list, limit: int) -> list:
    """At most ``limit`` items, spread evenly and the same every time."""
    if len(items) <= limit:
        return items
    step = len(items) / limit
    return [items[int(index * step)] for index in range(limit)]


def mutation_result(killed: int, survivors: list, *, generated: int, timed_out: int = 0,
                    stopped: str = "") -> dict:
    run = killed + len(survivors)
    return {"generated": generated, "run": run, "killed": killed,
            "timed_out": timed_out, "survived": len(survivors),
            "score": None if run == 0 else round(100 * killed / run, 1),
            "survivors": survivors[:100], "stopped": stopped}


def measure_mutation(tree, acceptance: str, changed: dict, *, image, labels,
                     limits=None, timeout: int = 60, max_mutants: int = 40,
                     budget: int = 600, command: str | None = None) -> dict:
    """Run the Acceptance Command against every mutant of the changed lines.

    One Sandbox holds the tree. For each mutant the changed file is replaced,
    the command runs under ``timeout``, and the file is put back: exit zero
    means the suite did not notice — the mutant *survived* — and anything
    else, a timeout included, means it was killed. ``budget`` seconds bound
    the whole measurement; what was not run is said (``stopped``).

    ``command`` is the project's own mutation tool, run once instead: it reads
    ``TOMSQUAD_MUTATION_LINES`` (``file:line,line;file:…``) and writes
    ``{"run": n, "killed": k, "survivors": [{file, line, mutation}]}`` to
    ``TOMSQUAD_MUTATION``.
    """
    correlation = _correlation(labels)
    sized = {} if limits is None else {"limits": limits}
    if command:
        lines = ";".join(f"{name}:{','.join(map(str, numbers))}"
                         for name, numbers in sorted(changed.items()))
        sandbox = Sandbox.create(image, name=f"tsq-gate-{uuid.uuid4().hex[:10]}",
                                 labels=labels, **sized)
        try:
            sandbox.copy_in(tree)
            sandbox.exec(f"mkdir -p /tmp/tomsquad && export TOMSQUAD_MUTATION_LINES="
                         f"{shlex.quote(lines)} TOMSQUAD_MUTATION={MUTATION_FILE}"
                         f" && {command}", timeout=budget)
            try:
                raw = sandbox.read_file(MUTATION_FILE)
            except UnsafeOutput:
                raw = None
        finally:
            sandbox.destroy()
        measured = _foreign_mutation(raw)
    else:
        candidates = []
        for name, numbers in sorted(changed.items()):
            if not name.endswith(".py"):
                continue
            try:
                source = (Path(tree) / name).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            candidates += [{**mutant, "file": name, "original": source}
                           for mutant in mutants(source, numbers)]
        chosen = _sample(candidates, max_mutants)
        killed, timed_out, survivors, stopped = 0, 0, [], ""
        if chosen:
            started = time.monotonic()
            sandbox = Sandbox.create(image, name=f"tsq-gate-{uuid.uuid4().hex[:10]}",
                                     labels=labels, **sized)
            try:
                sandbox.copy_in(tree)
                run = ("mkdir -p /tmp/tomsquad && export"
                       " TOMSQUAD_JUNIT=/tmp/tomsquad/junit.xml && " + acceptance)
                for number, mutant in enumerate(chosen):
                    if time.monotonic() - started > budget:
                        stopped = (f"the {budget}s budget ran out after"
                                   f" {number} of {len(chosen)} mutants")
                        break
                    target = shlex.quote(mutant["file"])
                    sandbox.exec(f"cat > {target}", timeout=30,
                                 stdin=mutant["source"].encode("utf-8"))
                    result = sandbox.exec(run, timeout=timeout)
                    sandbox.exec(f"cat > {target}", timeout=30,
                                 stdin=mutant["original"].encode("utf-8"))
                    if result.timed_out:
                        killed, timed_out = killed + 1, timed_out + 1
                    elif result.exit_code == 0:
                        survivors.append({"file": mutant["file"], "line": mutant["line"],
                                          "mutation": mutant["mutation"]})
                    else:
                        killed += 1
            finally:
                sandbox.destroy()
        if len(candidates) > len(chosen) and not stopped:
            stopped = f"{len(chosen)} of {len(candidates)} mutants were run"
        measured = mutation_result(killed, survivors, generated=len(candidates),
                                   timed_out=timed_out, stopped=stopped)
    debuglog.emit(COMPONENT, "gate.mutation", run=measured["run"],
                  killed=measured["killed"], survived=measured["survived"],
                  score=measured["score"], **correlation)
    return measured


def _foreign_mutation(raw: bytes | None) -> dict:
    """A project's own tool's result, read as hostile data."""
    try:
        data = json.loads(raw or b"")
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return mutation_result(0, [], generated=0,
                               stopped="the mutation command wrote no result")
    survivors = [{"file": str(item.get("file"))[:300],
                  "line": item.get("line") if isinstance(item.get("line"), int) else None,
                  "mutation": str(item.get("mutation"))[:200]}
                 for item in (data.get("survivors") or [])[:100]
                 if isinstance(item, dict)]
    killed = data.get("killed")
    killed = killed if isinstance(killed, int) and not isinstance(killed, bool) and killed >= 0 else 0
    return mutation_result(killed, survivors, generated=killed + len(survivors))
