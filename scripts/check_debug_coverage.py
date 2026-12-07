"""check_debug_coverage.py — every module declares its component.

Instrumentation is enforced structurally, not advisorially. Every module
under ``agentctl/`` and ``planner_panel/`` must declare exactly one of:

- a module-level ``COMPONENT = "<name>"`` where ``<name>`` is registered
  in ``COMPONENTS`` (``agentctl/debuglog.py``), or
- a line starting ``# debug: exempt — `` followed by a reason.

Every registered component must be declared by at least one module, and
at least one declaring module must call ``emit(`` or ``emit_blob(``.
There is no inference from module paths and no fallback component.

One line per problem; exit 1 on any. The only module this checker
imports is ``agentctl.debuglog``, for ``COMPONENTS``.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl.debuglog import COMPONENTS  # noqa: E402

SCAN_ROOTS = ("agentctl", "planner_panel")
_SKIP_DIRS = {"migrations", "testing"}
_EXEMPT_MARKER = "# debug: exempt — "
_API_NAMES = {"emit", "emit_blob"}


def _module_files(root: Path) -> list[Path]:
    found: list[Path] = []
    for scan_root in SCAN_ROOTS:
        base = root / scan_root
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            parts = path.relative_to(root).parts[:-1]
            if any(part in _SKIP_DIRS for part in parts):
                continue
            if path.name.startswith("_"):
                continue
            found.append(path)
    return found


def _emit_calls(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = node.func
        name = None
        if isinstance(target, ast.Name):
            name = target.id
        elif isinstance(target, ast.Attribute):
            name = target.attr
        if name in _API_NAMES:
            return True
    return False


def scan(root: Path) -> list[str]:
    """Every problem with the tree at ``root``, one line each."""
    problems: list[str] = []
    declared_by: dict[str, set[str]] = {}
    emits: dict[str, bool] = {}

    for path in _module_files(root):
        rel = path.relative_to(root).as_posix()
        source = path.read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(source, filename=rel)
        except SyntaxError as error:
            problems.append(f"{rel}: does not parse ({error})")
            continue

        component = _declared_component(tree)
        exempt = _exemption_reason(source)
        if component is not None and component not in COMPONENTS:
            problems.append(f"{rel}: declares unregistered component {component!r}")
            continue
        if component is not None and exempt is not None:
            problems.append(f"{rel}: declares both a component and an exemption; exactly one is allowed")
            continue
        if component is None and exempt is None:
            problems.append(f"{rel}: declares no registered component and carries no exemption")
            continue
        if component is not None:
            declared_by.setdefault(component, set()).add(rel)
            emits[component] = emits.get(component, False) or _emit_calls(tree)

    for name in COMPONENTS:
        modules = declared_by.get(name)
        if not modules:
            problems.append(f'component "{name}" is registered but declared by no module')
        elif not emits.get(name, False):
            listed = ", ".join(sorted(modules))
            problems.append(f'component "{name}" is silent: no declaring module calls emit( or emit_blob( ({listed})')

    return problems


def _declared_component(tree: ast.AST) -> str | None:
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            if node.targets[0].id == "COMPONENT" and isinstance(node.value, ast.Constant):
                value = node.value.value
                if isinstance(value, str):
                    return value
    return None


def _exemption_reason(source: str) -> str | None:
    for line in source.splitlines():
        if line.startswith(_EXEMPT_MARKER):
            reason = line[len(_EXEMPT_MARKER) :].strip()
            return reason or None
    return None


def main(argv: list[str] | None = None) -> int:
    root = Path(argv[0]).resolve() if argv else ROOT
    problems = scan(root)
    for problem in problems:
        print(problem)
    if problems:
        print(f"\n{len(problems)} problem(s) — check_debug_coverage FAILED")
        return 1
    print("check_debug_coverage OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())