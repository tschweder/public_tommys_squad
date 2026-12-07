"""tests/test_module_index.py — the module and route index.

``docs/MODULES.md`` is the one place a reader learns what a module under
``agentctl/`` or ``planner_panel/`` is for and which routes the panel serves.
The index is written once by hand and reviewed; this file proves it still
describes the tree, in **both** directions:

* every module of the two packages has exactly one row, and every row names a
  module that exists — a module with no row fails, and a row with no module
  fails;
* every ``(method, path)`` ``planner_panel.routes.register_all`` registers has
  exactly one row, and every route row names a registration — read from the
  router's own registry, built the way ``planner_panel.server.build`` builds
  it, so the route half cannot drift from what is served (a route is a
  surface).

The checker is a pure comparison over a tree and the index's text, so both
failure directions are also driven against fixture trees in a temporary
directory: one with an extra module and no row for it, one whose table names a
module that is not there, one with an unregistered route row, and one whose
route table is short of a registered route. The checker never writes the index;
a generator that rewrote it would make the index a projection nothing reviews.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CHECKER_PATH = REPO / "scripts" / "check_module_index.py"
INDEX = REPO / "docs" / "MODULES.md"


def _load_checker():
    spec = importlib.util.spec_from_file_location("check_module_index", CHECKER_PATH)
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)
    return checker


checker = _load_checker()


def _routes(registered) -> list[str]:
    """Route table rows, as the index spells them, for a set of registrations."""
    module = "planner_panel/routes/tasks.py"
    return [f"| {method} | `{path}` | `{module}` |" for method, path in sorted(registered)]


SEED_MODULES = {"agentctl": ["agentctl/__init__.py", ["fixture"]],
                "agentctl.queue": ["agentctl/queue.py", ["fixture"]],
                "planner_panel.routes": ["planner_panel/routes/__init__.py", ["fixture"]],
                "planner_panel.routes.tasks": ["planner_panel/routes/tasks.py", ["fixture"]]}
SEED_ROUTES = {("GET", "/api/tasks/<int:id>"), ("POST", "/api/tasks/<int:id>/release")}


# --- the index as committed ---------------------------------------------------


def test_the_index_exists_and_carries_both_tables():
    assert INDEX.is_file(), "docs/MODULES.md is the index and must exist"
    modules, route_modules = checker.parse_index(INDEX.read_text(encoding="utf-8"))
    assert modules, "the module table must carry a row per module"
    assert route_modules, "the route table must carry a row per registered route"
    rows = checker._tables(INDEX.read_text(encoding="utf-8"))[1]
    assert rows, "the route table must carry a row per registered route"


def test_the_module_table_matches_the_tree_in_both_directions():
    modules, _route_modules = checker.parse_index(INDEX.read_text(encoding="utf-8"))
    problems = checker.module_problems(checker.module_paths(REPO), modules)
    assert problems == [], "\n".join(problems)


def test_the_route_table_matches_the_router_in_both_directions():
    modules, route_modules = checker.parse_index(INDEX.read_text(encoding="utf-8"))
    module_rows, route_rows = checker._tables(INDEX.read_text(encoding="utf-8"))
    files = [match.group(2) for row in module_rows
             if (match := checker._MODULE_ROW.match(row))]
    registered = checker.registered_routes()
    assert registered, "the panel's router registers no route at all"
    problems = checker.route_problems(registered, route_rows, files)
    assert problems == [], "\n".join(problems)
    assert set(route_modules) <= set(files), "a route row must name a module row's file"


def test_the_route_set_is_read_from_the_routers_own_registry():
    """Not from a second list: what ``register_all`` registers is what is read."""
    import planner_panel.app as app
    import planner_panel.routes as routes

    router = app.Router()
    routes.register_all(router, routes.Deps())
    expected = {(route.method, checker.render_pattern(route.segments)) for route in router._routes}
    assert checker.registered_routes() == expected


def test_every_route_module_registers_at_least_one_route():
    """A route module with no registration would make its row a name with nothing behind it."""
    import planner_panel.app as app
    import planner_panel.routes as routes

    router = app.Router()
    routes.register_all(router, routes.Deps())
    registering = {route.handler.__module__ for route in router._routes}
    route_modules = {f"planner_panel.routes.{path.stem}"
                     for path in (REPO / "planner_panel" / "routes").glob("*.py")
                     if path.stem != "__init__"}
    assert route_modules - registering == set()


# --- the failure directions, driven against fixture trees ---------------------


def _fixture_tree(root: Path, modules: dict[str, list[str]], routes: list[str]) -> Path:
    """A tree with ``scripts/check_module_index.py``, the named modules and the index text.

    Each entry of ``modules`` is a file the tree carries: its row is rendered
    from the same mapping, so a test that adds an entry and creates no file at
    its path renders a row naming a module that is not there.
    """
    checker_root = root / "scripts"
    checker_root.mkdir(parents=True)
    target = checker_root / "check_module_index.py"
    target.write_bytes(CHECKER_PATH.read_bytes())
    for module, (file, _purpose) in modules.items():
        path = root / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('"""fixture."""\n', encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs" / "MODULES.md").write_text(checker.render_index(modules, routes),
                                              encoding="utf-8")
    return target


def _run(target: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(target), "--fixtures"],
                          capture_output=True, text=True, timeout=120)


def test_a_complete_fixture_tree_passes(tmp_path):
    target = _fixture_tree(tmp_path, dict(SEED_MODULES), _routes(SEED_ROUTES))
    result = _run(target)
    assert result.returncode == 0, result.stdout
    assert "check_module_index OK" in result.stdout


def test_an_extra_module_with_no_row_fails(tmp_path):
    target = _fixture_tree(tmp_path, dict(SEED_MODULES), _routes(SEED_ROUTES))
    (tmp_path / "agentctl" / "extra.py").write_text('"""fixture."""\n', encoding="utf-8")
    result = _run(target)
    assert result.returncode == 1, result.stdout
    assert "agentctl.extra" in result.stdout


def test_a_row_naming_a_missing_module_fails(tmp_path):
    target = _fixture_tree(tmp_path, dict(SEED_MODULES), _routes(SEED_ROUTES))
    index = (tmp_path / "docs" / "MODULES.md").read_text(encoding="utf-8")
    index = index.replace("| `agentctl.queue` |", "| `agentctl.gone` | `agentctl/gone.py` | x |\n| `agentctl.queue` |")
    (tmp_path / "docs" / "MODULES.md").write_text(index, encoding="utf-8")
    result = _run(target)
    assert result.returncode == 1, result.stdout
    assert "agentctl.gone" in result.stdout


# Routes the fixture tree has no panel to register: the tree's own index text is
# the registration, and the two checks below drive a disagreement with it.
FIXTURE_REGISTERED = [("GET", "/api/tasks/<id>"), ("POST", "/api/tasks/<id>/release")]


def test_a_registered_route_with_no_row_fails(tmp_path):
    target = _fixture_tree(tmp_path, dict(SEED_MODULES), _routes(FIXTURE_REGISTERED))
    rows = [row for row in _routes(FIXTURE_REGISTERED) if "/api/tasks/<id>`" not in row]
    index = checker.render_index(dict(SEED_MODULES), rows)
    (tmp_path / "docs" / "MODULES.md").write_text(index, encoding="utf-8")
    registered = checker.strip_routes(checker._tables(index)[1]) | {("GET", "/api/tasks/<id>")}
    problems = checker.route_problems(registered, checker._tables(index)[1],
                                      [file for file, _purpose in SEED_MODULES.values()])
    assert problems and "/api/tasks/<id>" in problems[0], problems


def test_a_route_row_naming_an_unregistered_route_fails(tmp_path):
    rows = _routes(SEED_ROUTES) + ["| GET | `/api/tasks/<name>` | `planner_panel/routes/tasks.py` |"]
    target = _fixture_tree(tmp_path, dict(SEED_MODULES), rows)
    index = (tmp_path / "docs" / "MODULES.md").read_text(encoding="utf-8")
    problems = checker.route_problems(set(SEED_ROUTES), checker._tables(index)[1],
                                      [file for file, _purpose in SEED_MODULES.values()])
    assert problems and any("/api/tasks/<name>" in problem for problem in problems), problems


def test_the_committed_index_passes_the_committed_checker():
    result = subprocess.run([sys.executable, str(CHECKER_PATH)], cwd=str(REPO),
                            capture_output=True, text=True, timeout=300)
    assert result.returncode == 0, result.stdout
    assert "check_module_index OK" in result.stdout
