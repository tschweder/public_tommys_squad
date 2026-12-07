#!/usr/bin/env python3
"""affected.py — which test files a change can break.

The default gate runs the fast tier in full, plus the slow-tier (Docker) tests
of the files this module selects. ``select(changed)`` maps changed paths to
test files:

  - a change to a test file selects that file;
  - a change to a module under ``agentctl/`` or ``planner_panel/`` selects
    every test file that imports it, directly or through any chain of
    imports inside those packages (imports inside functions count);
  - any other file selects every test file whose text names it (its path,
    or its file name when that is distinctive), because tests read
    prompts, profiles, templates and documents by path;
  - a change to anything in ``FULL_TRIGGERS`` — the test harness itself, the
    images, the compose file, the migrations — returns ``None``: run all.

Over-selecting is safe and under-selecting is not, so every rule errs wide.
The full suite still runs before the human merges.

    python3 scripts/affected.py [--base REF]   # prints the selected files

Standard library only; resolves the repository root from its own location.
"""
from __future__ import annotations

import argparse
import ast
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGES = ("agentctl", "planner_panel")

#: A change under one of these prefixes can affect any test: run everything.
FULL_TRIGGERS = (
    "tests/conftest.py",
    "tests/_support.py",
    "scripts/run_checks.py",
    "scripts/affected.py",
    "docker/",
    "docker-compose.yml",
    "agentctl/migrations/",
    "agentctl/testing/",
    "agentctl/db.py",
    "agentctl/config.py",
)

#: File names too generic to find by name alone (their full path still counts).
GENERIC_NAMES = {"__init__.py", "__main__.py", "README.md", "Dockerfile", "SKILL.md"}


# --- the import graph ------------------------------------------------------------


def module_name(path: str) -> str | None:
    """``agentctl/agent/loop.py`` -> ``agentctl.agent.loop``; None outside the packages."""
    parts = Path(path).with_suffix("").parts
    if not parts or parts[0] not in PACKAGES or not path.endswith(".py"):
        return None
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def imports_of(source: str, module: str | None, known: set[str]) -> set[str]:
    """Every known module ``source`` imports anywhere in its body."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    package = module.rsplit(".", 1)[0] if module else ""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                anchor = package.split(".")
                anchor = anchor[: len(anchor) - (node.level - 1)] if node.level > 1 else anchor
                base = ".".join([*anchor, base] if base else anchor)
            names = [base] + [f"{base}.{alias.name}" for alias in node.names]
        else:
            continue
        for name in names:
            # "agentctl.agent.loop.run" -> the longest known prefix.
            parts = name.split(".")
            for end in range(len(parts), 0, -1):
                candidate = ".".join(parts[:end])
                if candidate in known:
                    found.add(candidate)
                    break
    return found


def package_modules(root: Path) -> dict[str, Path]:
    modules = {}
    for package in PACKAGES:
        for path in (root / package).rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            name = module_name(path.relative_to(root).as_posix())
            if name:
                modules[name] = path
    return modules


def reverse_closure(changed: set[str], modules: dict[str, Path]) -> set[str]:
    """``changed`` plus every package module that imports one of them, transitively."""
    known = set(modules)
    importers: dict[str, set[str]] = {name: set() for name in known}
    for name, path in modules.items():
        for dep in imports_of(path.read_text(encoding="utf-8"), name, known):
            importers[dep].add(name)
        # A package's __init__ is imported with any of its submodules.
        parent = name.rsplit(".", 1)[0]
        if parent in importers and parent != name:
            importers[parent].add(name)
    seen = set(changed)
    todo = list(changed)
    while todo:
        for importer in importers.get(todo.pop(), ()):
            if importer not in seen:
                seen.add(importer)
                todo.append(importer)
    return seen


# --- selection ---------------------------------------------------------------------


def test_files(root: Path) -> list[Path]:
    return sorted(p for p in (root / "tests").rglob("test_*.py") if "__pycache__" not in p.parts)


def select(changed: list[str], root: Path = ROOT) -> list[str] | None:
    """The test files ``changed`` can break, repo-relative; None means all of them."""
    changed = sorted({c.replace("\\", "/") for c in changed if c.strip()})
    if any(c == t or c.startswith(t) for c in changed for t in FULL_TRIGGERS):
        return None
    modules = package_modules(root)
    tests = test_files(root)
    texts = {t: t.read_text(encoding="utf-8") for t in tests}
    selected: set[Path] = set()

    changed_modules = {m for m in map(module_name, changed) if m and m in modules}
    affected = reverse_closure(changed_modules, modules) if changed_modules else set()
    known = set(modules)

    for test, text in texts.items():
        rel = test.relative_to(root).as_posix()
        if rel in changed:
            selected.add(test)
        elif affected and imports_of(text, None, known) & affected:
            selected.add(test)

    for path in changed:
        if path.startswith("tests/") or module_name(path):
            continue
        needles = {path}
        name = Path(path).name
        if name not in GENERIC_NAMES and len(Path(path).stem) > 3:
            needles.add(name)
        for test, text in texts.items():
            if any(needle in text for needle in needles):
                selected.add(test)

    return sorted(t.relative_to(root).as_posix() for t in selected)


# --- what changed --------------------------------------------------------------------


def _git(*args: str) -> list[str]:
    # core.autocrlf: a Windows checkout with CRLF line endings would otherwise
    # show every file as changed, and the card scope would always be "full".
    proc = subprocess.run(["git", "-c", "safe.directory=*", "-c", "core.autocrlf=true", *args],
                          cwd=ROOT,
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"git {' '.join(args)} failed")
    return [line for line in proc.stdout.splitlines() if line.strip()]


def changed_files(base: str | None) -> tuple[str, list[str]]:
    """(the base compared against, the changed paths).

    With no base: the uncommitted changes (tracked and untracked); when there
    are none, the last commit — a change is either in progress or just committed.
    """
    untracked = _git("ls-files", "--others", "--exclude-standard")
    if base:
        return base, sorted(set(_git("diff", "--name-only", base)) | set(untracked))
    working = sorted(set(_git("diff", "--name-only", "HEAD")) | set(untracked))
    if working:
        return "HEAD", working
    return "HEAD~1", _git("diff", "--name-only", "HEAD~1", "HEAD")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base", help="compare against this ref (default: see changed_files)")
    args = parser.parse_args(argv)
    base, changed = changed_files(args.base)
    selected = select(changed)
    print(f"# base {base}: {len(changed)} changed file(s)")
    if selected is None:
        print("# a harness file changed: run everything")
        return 0
    print("\n".join(selected))
    return 0


if __name__ == "__main__":
    sys.exit(main())
