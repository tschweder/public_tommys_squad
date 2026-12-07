#!/usr/bin/env python3
"""check_no_second_engine.py — the Stage model is the sole execution engine.

``agentctl``'s Stage model is the only execution engine. A
quarantined copy of an older engine is still a second source of truth about how
work runs, so it may not sit in the tree "just in case": Git keeps it for the
audit trail instead. The quarantined directory is deleted, and this
checker is what keeps it deleted.

It fails, one line per problem, when

  - the quarantined directory exists;
  - a module under ``agentctl/`` or ``planner_panel/`` is named
    ``scheduler.py``, ``runner.py``, ``agent_runner.py`` or ``chat_stub.py``,
    or carries the name ``harnesses`` as a directory or as a module file;
  - a module other than ``agentctl/carry.py`` defines a function named
    ``carry``, ``run_stage`` or ``execute_task``, or one other than
    ``agentctl/agent/loop.py`` defines ``run_worker`` — the one engine's entry
    points, which nothing may define a second time;
  - a module under ``agentctl/`` or ``planner_panel/`` imports from the
    quarantined directory.

The import rule is scanned over those same two directories deliberately. They
are the directories the module clauses above name, and this checker necessarily
contains the literal it forbids, so it must stay out of its own scan — the same
reason derived bytecode is skipped.

It resolves the repository root from its own location, so it judges the tree it
lives in and not the caller's working directory. Standard library only.

Exit code 0 when one engine remains, 1 otherwise.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# The quarantined engine's home: its existence is the finding, whatever it holds.
QUARANTINE = "attic"

# The module names a second engine has hidden behind.
SECOND_ENGINE_MODULES = ("scheduler.py", "runner.py", "agent_runner.py", "chat_stub.py")

# A directory — or a module file — with this stem is a second engine's home.
SECOND_ENGINE_DIRECTORY = "harnesses"

# The directories scanned for engine modules and for imports of the quarantine:
# these two, and nothing else.
ENGINE_ROOTS = ("agentctl", "planner_panel")

# The one engine's entry points, and the single module allowed to define each.
OWNER_FUNCTIONS = {
    "agentctl/carry.py": ("carry", "run_stage", "execute_task"),
    "agentctl/agent/loop.py": ("run_worker",),
}
OWNED_FUNCTIONS = {name: owner for owner, names in OWNER_FUNCTIONS.items() for name in names}


def module_files() -> list[Path]:
    """Every ``.py`` module under the engine roots, derived bytecode excepted."""
    files: list[Path] = []
    for area in ENGINE_ROOTS:
        base = ROOT / area
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            files.append(path)
    return files


def imported_modules(tree: ast.AST) -> set[str]:
    """Every absolute module name the module imports."""
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            modules.add(node.module)
    return modules


def defined_functions(tree: ast.AST) -> set[str]:
    """Every function the module defines, at any depth."""
    return {node.name for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def imports_quarantine(tree: ast.AST) -> bool:
    """True when the module imports the quarantined engine, absolutely."""
    return any(module == QUARANTINE or module.startswith(QUARANTINE + ".")
               for module in imported_modules(tree))


def problems() -> list[str]:
    """Every finding, one line each; empty when one engine remains."""
    found: list[str] = []

    if (ROOT / QUARANTINE).exists():
        found.append(
            f"{QUARANTINE}/: exists — the quarantined engine is deleted, not kept")

    for path in module_files():
        rel = path.relative_to(ROOT).as_posix()
        parts = path.relative_to(ROOT).parts
        if path.name in SECOND_ENGINE_MODULES:
            found.append(
                f"{rel}: names a second engine's module — one engine remains")
        if SECOND_ENGINE_DIRECTORY in parts[:-1] or path.stem == SECOND_ENGINE_DIRECTORY:
            found.append(
                f"{rel}: is a {SECOND_ENGINE_DIRECTORY} module — a second engine has no "
                "home here")

        source = path.read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(source, filename=rel)
        except SyntaxError as error:
            found.append(f"{rel}: does not parse ({error})")
            continue

        for name in sorted(defined_functions(tree)):
            owner = OWNED_FUNCTIONS.get(name)
            if owner is not None and rel != owner:
                found.append(
                    f"{rel}: defines {name}() — {owner} defines it once, and one engine "
                    "remains")
        if imports_quarantine(tree):
            found.append(
                f"{rel}: imports from {QUARANTINE} — the quarantined engine is deleted")

    return found


def main() -> int:
    found = problems()
    if found:
        for problem in found:
            print(f"FAIL  {problem}")
        return 1
    print("one engine: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
