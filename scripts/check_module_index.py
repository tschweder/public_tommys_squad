#!/usr/bin/env python3
"""check_module_index.py — the index describes the tree, in both directions.

``docs/MODULES.md`` is written once, by hand, and reviewed: one table naming
every module under ``agentctl/`` and ``planner_panel/`` and what it is for, and
one table naming every route the panel's router registers. This checker only
proves the index still matches:

- every module file under the two packages has exactly one row, and every row
  names a module file that exists — a module with no row is a problem, and a
  row with no module is a problem;
- every ``(method, path)`` the router registers has exactly one row, and every
  route row names a registration, read from the router's own registry — the
  objects ``Router.add`` appended — rather than from a second list of routes.

A package's ``__init__.py`` (including ``planner_panel/routes/__init__.py``) is
**aggregated into its package**: the package's directory is the module, and its
``__init__.py`` gets no row of its own. Every other ``.py`` file is one module.

The route set is obtained by constructing the router ``planner_panel.server.build``
constructs and calling ``planner_panel.routes.register_all`` with a ``Deps()``
whose ``db`` is ``None``: registration stores handlers and opens no database or
socket. The set is the feature modules' registrations: the panel's own static
shell and login routes are mounted by ``planner_panel.server`` and ``auth``,
outside ``register_all``, and are named in the index's prose rather than in its
route table.

The checker never rewrites the index: one line per problem, or
``check_module_index OK``, and exit 1 on any problem. Nothing is imported
except ``planner_panel.app`` and ``planner_panel.routes``, and only when the
committed route set is read.

A route path is compared as the index spells it — the method, the served
path and the module that registers it, with an addressee written `<name>`
whatever the address's type (``<int:id>`` and ``<id>`` both compare as
`<id>`): the type narrows one address and does not change which route is
served.

Usage: ``python3 scripts/check_module_index.py [--root <tree>] [--index <file>]
[--fixtures]``.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INDEX = "docs/MODULES.md"
PACKAGES = ("agentctl", "planner_panel")

MODULE_HEADER = "Modules"
ROUTE_HEADER = "Routes"
MODULE_COLUMNS = ("| Module | File | Purpose |", "|---|---|---|")
ROUTE_COLUMNS = ("| Method | Path | Module |", "|---|---|---|")

# A module row: `dotted.module` | `path` | purpose.
_MODULE_ROW = re.compile(r"^\|\s*`([^`]+)`\s*\|\s*`([^`]+)`\s*\|")
# A route row: METHOD | `path` | `module`.
_ROUTE_ROW = re.compile(r"^\|\s*`?([A-Z]+)`?\s*\|\s*`([^`]*)`\s*\|\s*`([^`]+)`\s*\|\s*$")


# --- reading the tree ---------------------------------------------------------


def module_paths(root: Path, packages: tuple[str, ...] = PACKAGES) -> set[str]:
    """Every module of the two packages, as dotted paths.

    ``__pycache__`` is skipped, and a package's ``__init__.py`` is aggregated
    into its package: the package directory is the module
    (``planner_panel/__init__.py`` is ``planner_panel``), and an ``__init__.py``
    is never a module of its own.
    """
    found: set[str] = set()
    for package in packages:
        base = root / package
        if not base.is_dir():
            continue
        for path in base.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            parts = path.relative_to(root).with_suffix("").parts
            if path.name == "__init__.py":
                found.add(".".join(parts[:-1]))
            else:
                found.add(".".join(parts))
    return found


# --- reading the index --------------------------------------------------------


def render_index(modules: dict[str, tuple[str, list[str]]], routes: list[str]) -> str:
    """A complete index for a tree: the shape `docs/MODULES.md` is written in.

    A fixture aid: the committed index is written by hand and is never
    regenerated from this or any other function. ``modules`` maps a dotted
    module to the file the row names and its purpose's words.
    """
    lines = [f"## {MODULE_HEADER}", "", *MODULE_COLUMNS]
    lines += [f"| `{module}` | `{file}` | {' '.join(purpose)} |"
              for module, (file, purpose) in sorted(modules.items())]
    lines += ["", f"## {ROUTE_HEADER}", "", *ROUTE_COLUMNS, *routes, ""]
    return "\n".join(lines)


def _tables(text: str) -> tuple[list[str], list[str]]:
    """The rows of the module table and of the route table.

    A heading may carry any Markdown decoration, which compares without it.
    """
    modules: list[str] = []
    routes: list[str] = []
    section = None
    for line in text.splitlines():
        stripped = line.strip()
        title = strip_heading(line)
        if title == MODULE_HEADER:
            section = "modules"
            continue
        if title == ROUTE_HEADER:
            section = "routes"
            continue
        if stripped.startswith("#") or not stripped.startswith("|") or section is None:
            continue
        if set(stripped) <= set("|-: "):
            continue
        if section == "modules" and _is_header(stripped, MODULE_COLUMNS):
            continue
        if section == "routes" and _is_header(stripped, ROUTE_COLUMNS):
            continue
        (modules if section == "modules" else routes).append(stripped)
    return modules, routes


def strip_heading(line: str) -> str:
    """A heading line's title: no `#`s and no emphasis around it."""
    text = line.strip()
    if not text.startswith("#"):
        return ""
    return text.strip("#*_ ").strip()


def _is_header(row: str, columns: tuple[str, str]) -> bool:
    """Is this row a table's column names? ``columns`` is its header and rule lines."""
    return row in columns


def parse_index(text: str) -> tuple[list[str], list[str]]:
    """The modules a table names, and the modules its route rows name.

    A row the pattern cannot read is named as it stands, so it is reported
    rather than dropped.
    """
    module_rows, route_rows = _tables(text)
    modules = []
    for row in module_rows:
        match = _MODULE_ROW.match(row)
        modules.append(match.group(1).strip() if match else row)
    route_modules = []
    for row in route_rows:
        match = _ROUTE_ROW.match(row)
        route_modules.append(match.group(3).strip() if match else row)
    return modules, route_modules


def canonical(path: str) -> str:
    """A route path as it compares: an addressee without its address type."""
    return re.sub(r"<[a-zA-Z]+:([A-Za-z_][A-Za-z0-9_]*)>", r"<\1>", path)


# --- the comparisons ----------------------------------------------------------


def module_problems(tree: set[str], table: list[str]) -> list[str]:
    """Every way the module table and the tree disagree, both directions."""
    problems: list[str] = []
    counted = Counter(table)
    for name, count in sorted(counted.items()):
        if count > 1:
            problems.append(f"{INDEX}: {name} has {count} rows; the index names a module once")
    for name in sorted(tree - set(counted)):
        problems.append(f"{name}: a module with no row in {INDEX}")
    for name in sorted(set(counted) - tree):
        problems.append(f"{INDEX}: a row names {name}, which is not a module")
    return problems


def strip_routes(route_rows: list[str]) -> set[tuple[str, str]]:
    """The canonical (method, path) pairs a route table names, for a tree without a router."""
    pairs = set()
    for row in route_rows:
        match = _ROUTE_ROW.match(row)
        if match:
            pairs.add((match.group(1), canonical(match.group(2))))
    return pairs


def route_problems(registered: set[tuple[str, str]],
                   rows: list[str], files: list[str]) -> list[str]:
    """Every way the route table and the router disagree, both directions.

    A row is one comparison: a method, a path, and the module that registers
    it (``GET | `/api/board` | `planner_panel/routes/board.py` ``), which must
    be the file of a module row. The route set comes from the router itself,
    never from a second list.
    """
    problems: list[str] = []
    names = set(files)
    counted: Counter = Counter()
    for row in rows:
        match = _ROUTE_ROW.match(row)
        if match is None:
            problems.append(f"{INDEX}: a route row is not `method | path | module`: {row}")
            continue
        method, path, module = match.group(1), canonical(match.group(2)), match.group(3).strip()
        counted[(method, path)] += 1
        if module not in names:
            problems.append(f"{INDEX}: route {method} {path} names {module}, "
                            f"which names no module")
    for pair, count in sorted(counted.items()):
        if count > 1:
            problems.append(f"{INDEX}: {pair[0]} {pair[1]} has {count} rows; "
                            f"the index names a route once")
    registered = {(method, canonical(path)) for method, path in registered}
    for method, path in sorted(registered - set(counted)):
        problems.append(f"{method} {path}: a route the router registers with no row in {INDEX}")
    for method, path in sorted(set(counted) - registered):
        problems.append(f"{INDEX}: a row names {method} {path}, which no route registers")
    return problems


# --- the route set, from the router itself ------------------------------------


def render_pattern(segments) -> str:
    """The pattern text ``Router.add`` compiled, read back from the segments."""
    parts = []
    for kind, name in segments:
        if kind == "lit":
            parts.append(name)
        elif kind == "int":
            parts.append(f"<int:{name}>")
        elif kind == "rest":
            parts.append(f"<path:{name}>")
        else:
            parts.append(f"<{name}>")
    return "/" + "/".join(parts)


def registered_routes() -> set[tuple[str, str]]:
    """Every (method, pattern) the feature modules register, read off the router."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    import planner_panel.app as app
    import planner_panel.routes as routes

    router = app.Router()
    routes.register_all(router, routes.Deps())
    return {(route.method, render_pattern(route.segments)) for route in router._routes}


# --- main ---------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--index", type=Path, default=None)
    parser.add_argument("--fixtures", action="store_true",
                        help="the tree has no panel: the route set is the table's own")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    index = args.index or (root / INDEX)
    if not index.is_file():
        print(f"{INDEX}: the index is missing")
        return 1
    text = index.read_text(encoding="utf-8")
    module_rows, route_rows = _tables(text)
    modules, _route_modules = parse_index(text)
    files = [match.group(2) for row in module_rows
             if (match := _MODULE_ROW.match(row))]
    problems = module_problems(module_paths(root), modules)
    # A fixture tree has no panel to build a router from, so its own route rows
    # are the registration there; the committed tree is always read from the router.
    registered = strip_routes(route_rows) if args.fixtures else registered_routes()
    problems += route_problems(registered, route_rows, files)
    if problems:
        for problem in problems:
            print(problem)
        print(f"\n{len(problems)} problem(s) — check_module_index FAILED")
        return 1
    print("check_module_index OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
