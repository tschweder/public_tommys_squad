#!/usr/bin/env python3
"""check_no_memory_store.py — the persistence double is reachable from tests only.

``tests/_memory_store.py`` is a test double for the queue. Production always
uses PostgreSQL, so no module under ``agentctl/`` may import it or name it —
with one exception, ``agentctl/store/``, which is the package the port lives in
and the one place allowed to talk about the port's implementations.

It fails, one line per problem, when a module under ``agentctl/`` (excluding
``agentctl/store/``)

  - imports ``tests._memory_store`` or ``_memory_store``, by any form of import
    (``import``, ``from … import``, a relative import, or ``importlib``'s
    ``import_module`` with the name as a literal), or
  - names ``MemoryRepository`` anywhere in its source — a string, a comment, a
    type hint or a call.

The scan is over ``agentctl/`` alone, which is why this checker may contain the
literals it forbids: it lives in ``scripts/``, outside its own scan, the same
reason ``check_no_second_engine.py`` gives for its own literals. ``tests/`` is
not scanned either — the double's own file and the parity test legitimately
name it, and a test is exactly where it belongs.

It resolves the repository root from its own location, so it judges the tree it
lives in and not the caller's working directory. Standard library only.

Usage: ``python3 scripts/check_no_memory_store.py [<root>]``. Exit 0 when no
production module reaches the double, 1 otherwise.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# The package scanned, and the one sub-package exempted.
SCAN_ROOT = "agentctl"
EXEMPT = "agentctl/store"

# The double's module name, as an import names it, and the class it defines.
DOUBLE_MODULE = "_memory_store"
DOUBLE_NAME = "MemoryRepository"


def _module_files(root: Path) -> list[Path]:
    base = root / SCAN_ROOT
    if not base.is_dir():
        return []
    found = []
    for path in sorted(base.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if rel == EXEMPT or rel.startswith(EXEMPT + "/"):
            continue
        if "__pycache__" in path.parts:
            continue
        found.append(path)
    return found


def _imports_double(tree: ast.AST) -> bool:
    """Whether an import statement, or an importlib call, names the double."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[-1] == DOUBLE_MODULE:
                    return True
        elif isinstance(node, ast.ImportFrom):
            if node.module and node.module.split(".")[-1] == DOUBLE_MODULE:
                return True
            for alias in node.names:
                if alias.name == DOUBLE_MODULE:
                    return True
        elif isinstance(node, ast.Call):
            target = node.func
            name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", None)
            if name in ("import_module", "__import__"):
                for argument in node.args[:1]:
                    if (isinstance(argument, ast.Constant)
                            and isinstance(argument.value, str)
                            and argument.value.split(".")[-1] == DOUBLE_MODULE):
                        return True
    return False


def scan(root: Path) -> list[str]:
    """Every problem with the tree at ``root``, one line each."""
    problems: list[str] = []
    for path in _module_files(root):
        rel = path.relative_to(root).as_posix()
        source = path.read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(source, filename=rel)
        except SyntaxError as error:
            problems.append(f"{rel}: does not parse ({error})")
            continue
        if _imports_double(tree):
            problems.append(f"{rel}: imports the test double {DOUBLE_MODULE}")
        for number, line in enumerate(source.splitlines(), start=1):
            if DOUBLE_NAME in line:
                problems.append(f"{rel}:{number}: names {DOUBLE_NAME}, the test double")
    return problems


def main(argv: list[str] | None = None) -> int:
    root = Path(argv[0]).resolve() if argv else ROOT
    problems = scan(root)
    for problem in problems:
        print(problem)
    if problems:
        print(f"\n{len(problems)} problem(s) — check_no_memory_store FAILED")
        return 1
    print("check_no_memory_store OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
