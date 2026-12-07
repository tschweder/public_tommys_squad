"""tests/test_frontend_routes.py — the frontend and the router cannot drift.

Two halves of the panel are tested separately and never compared: the paths
``planner_panel/public/*.js`` (and the shell's own ``index.html``) mention, and
the routes ``planner_panel/routes/*.py`` registers. The frontend is built ahead
of its routes, so the census of ``scripts/check_frontend_routes.py`` is the only
thing that compares them, and it fails on drift in either direction.

Seven cases build a fixture tree in ``tmp_path`` — a frontend, a router and the
checker copied into it — one per way the two halves can drift, the clean tree, a
pattern the checker cannot read, and the gap list as the only way a route passes.
Every case rebuilds the tree, so they cannot leak into each other and none of
them touches this repository's own files. The last cases run over the real
repository: the checker exits zero, its ``NO_FRONTEND`` list is exactly the
routes no frontend function calls (there are none), and the Restart Planner
route is gone with the frontend's own table entry for it.
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# The script the fixture tree needs: the checker under test.
COPIED = ("check_frontend_routes.py",)


# --- the fixture tree --------------------------------------------------------

# The frontend's own comments name two paths no browser can call, and ROUTE_PATTERNS
# is a table of regular expressions. A checker that reads either as a path fails
# the clean case below, so the decoys are part of the fixture.
API_JS = """\
/* api.js — the panel's only way to reach the server.
 *
 * The comment above names GET /api/commented and POST /api/also-commented, and
 * /public/style.css belongs to the shell in index.html: a path in a
 * comment is not a path the browser calls, and the census must ignore it.
 */
(function () {
  'use strict';

  const ROUTE_PATTERNS = [
    /^\\/api\\/(login|logout|whoami)$/,
    /^\\/api\\/tasks\\/\\d+$/,
    /^\\/api\\/tasks\\/\\d+\\/(release|cancel)$/,
    /^\\/api\\/projects$/,
    /^\\/api\\/board$/,
  ];

  const enc = encodeURIComponent;

  function call(method, path, body) {
    return api.transport(method, path, body);
  }

  const api = {
    login: (password) => call('POST', '/api/login', { password }),
    logout: () => call('POST', '/api/logout', {}),
    whoami: () => call('GET', '/api/whoami'),
    projects: () => call('GET', '/api/projects'),
    board: (project) => call('GET', '/api/board', { project }),
    task: (id) => call('GET', `/api/tasks/${enc(id)}`),
    taskAction: (id, action) => call('POST', `/api/tasks/${enc(id)}/${action}`, {}),
  };

  TS.api = api;
})();
"""

VIEW_TASKS_JS = """\
/* view-tasks.js — the Task view. Reads GET /api/tasks/<id> and writes
 * POST /api/tasks/<id>/<action>; both are in this comment, and the paths the
 * view really calls are in api.js. */
(function () {
  'use strict';

  const TS = window.TS;

  TS.viewTasks = {
    mount(root) {
      TS.api.task(1);
      root.replaceChildren();
    },
  };
})();
"""

INDEX_HTML = """\
<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <link rel="stylesheet" href="/public/style.css">
  </head>
  <body>
    <script src="/public/api.js"></script>
    <script src="/public/view-tasks.js"></script>
  </body>
</html>
"""

AUTH_PY = '''\
"""auth.py — the fixture's session routes."""


def register(router, store) -> None:
    router.add("POST", "/api/login", login, public=True)
    router.add("POST", "/api/logout", logout)
    router.add("GET", "/api/whoami", whoami)


def login(request):
    return None


def logout(request):
    return None


def whoami(request):
    return None
'''

STATIC_PY = '''\
"""static.py — the fixture's static shell."""


def register(router) -> None:
    router.add("GET", "/", index, public=True)
    router.add("GET", "/public/<name>", asset, public=True)


def index(request):
    return None


def asset(request):
    return None
'''

PROXY_PY = '''\
"""proxy.py — the fixture's reverse proxy to the Planner's runtime."""

PREFIX = "/tph"
METHODS = ("GET", "POST", "PUT", "DELETE")


def register(router) -> None:
    for method in METHODS:
        router.add(method, PREFIX, root, csrf=False)
        router.add(method, PREFIX + "/<path:rest>", relay, csrf=False)


def root(request):
    return None


def relay(request):
    return None
'''

TASKS_PY = '''\
"""routes/tasks.py — the fixture's Task view and the human's actions."""

HUMAN_ACTIONS = ("release", "cancel")


def register(router, deps) -> None:
    router.add("GET", "/api/tasks/<int:id>", view)
    for action in HUMAN_ACTIONS:
        router.add("POST", f"/api/tasks/<int:id>/{action}", handle)


def view(request):
    return None


def handle(request):
    return None
'''

BOARD_PY = '''\
"""routes/board.py — the fixture's project list and board."""


def register(router, deps) -> None:
    router.add("GET", "/api/projects", projects)
    router.add("GET", "/api/board", board)


def projects(request):
    return None


def board(request):
    return None
'''

# A route the panel serves and no view calls, in neither ROUTE_PATTERNS nor the
# census's own gap list. The last two cases need it; the clean tree must not.
BOARD_WITH_ORPHAN = BOARD_PY.replace(
    '    router.add("GET", "/api/board", board)',
    '    router.add("GET", "/api/board", board)\n'
    '    router.add("GET", "/api/orphan", orphan)').replace(
    "def board(request):", "def orphan(request):\n    return None\n\n\ndef board(request):")


def make_tree(tmp_path, *, api_js=API_JS, board_py=BOARD_PY):
    """A frontend, a router and the checker, in a tree of their own."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in COPIED:
        shutil.copy2(REPO / "scripts" / name, scripts / name)
    public = tmp_path / "planner_panel" / "public"
    public.mkdir(parents=True)
    (public / "api.js").write_text(api_js, encoding="utf-8")
    (public / "view-tasks.js").write_text(VIEW_TASKS_JS, encoding="utf-8")
    (public / "index.html").write_text(INDEX_HTML, encoding="utf-8")
    panel = tmp_path / "planner_panel"
    (panel / "auth.py").write_text(AUTH_PY, encoding="utf-8")
    (panel / "static.py").write_text(STATIC_PY, encoding="utf-8")
    (panel / "proxy.py").write_text(PROXY_PY, encoding="utf-8")
    routes = panel / "routes"
    routes.mkdir()
    (routes / "tasks.py").write_text(TASKS_PY, encoding="utf-8")
    (routes / "board.py").write_text(board_py, encoding="utf-8")
    return tmp_path


def run_checker(tmp_path):
    return subprocess.run(
        [sys.executable, str(tmp_path / "scripts" / "check_frontend_routes.py")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


# --- 1. the clean tree passes ------------------------------------------------


def test_a_clean_tree_passes(tmp_path):
    make_tree(tmp_path)
    result = run_checker(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "frontend and router agree: OK" in result.stdout
    # The gap list is printed even when there is none, so a reader of the gate's
    # output always sees the list the census passes on.
    assert "NO_FRONTEND" in result.stdout


# --- 2. a frontend path no ROUTE_PATTERNS pattern names -------------------------


def test_a_frontend_path_with_no_pattern_fails(tmp_path):
    """The frontend still calls /api/board and the router still serves it, but the
    pattern that listed it is gone."""
    make_tree(tmp_path, api_js=API_JS.replace("    /^\\/api\\/board$/,\n", ""))
    result = run_checker(tmp_path)
    assert result.returncode != 0
    assert "'/api/board'" in result.stdout
    assert "no ROUTE_PATTERNS pattern names it" in result.stdout


# --- 3. a pattern the checker cannot read ------------------------------------


def test_a_pattern_that_does_not_compile_is_a_problem(tmp_path):
    """A pattern this checker cannot read is reported, never skipped silently."""
    make_tree(tmp_path, api_js=API_JS.replace("/^\\/api\\/board$/",
                                               "/^\\/api\\/board($/"))
    result = run_checker(tmp_path)
    assert result.returncode != 0
    assert "does not compile" in result.stdout


# --- 4. a frontend path the router does not register -------------------------


def test_a_frontend_path_the_router_does_not_register_fails(tmp_path):
    """A view calls a route nobody built. ROUTE_PATTERNS names it, so only the router
    side can catch this."""
    make_tree(
        tmp_path,
        api_js=API_JS.replace(
            "    /^\\/api\\/board$/,",
            "    /^\\/api\\/board$/,\n    /^\\/api\\/nowhere$/,",
        ).replace("whoami: () => call('GET', '/api/whoami'),",
                  "whoami: () => call('GET', '/api/whoami'),\n"
                  "    nowhere: () => call('GET', '/api/nowhere'),"),
    )
    result = run_checker(tmp_path)
    assert result.returncode != 0
    assert "'/api/nowhere'" in result.stdout
    assert "no route under planner_panel/ registers it" in result.stdout


# --- 5. a stale pattern, matching nothing the frontend mentions --------------


def test_a_stale_pattern_fails(tmp_path):
    """A pattern no path the frontend mentions can reach is a route the census
    thinks it covers, and nothing does."""
    make_tree(tmp_path, api_js=API_JS.replace(
        "    /^\\/api\\/board$/,",
        "    /^\\/api\\/board$/,\n    /^\\/api\\/ghost$/,"))
    result = run_checker(tmp_path)
    assert result.returncode != 0
    assert "ghost" in result.stdout
    assert "matches no path the frontend mentions" in result.stdout


# --- 6. a served route with no pattern and no gap entry ----------------------


def test_a_served_route_with_no_pattern_and_no_gap_entry_fails(tmp_path):
    """The panel serves /api/orphan and nothing calls it: it has to be named in
    NO_FRONTEND with its reason, or the census fails."""
    make_tree(tmp_path, board_py=BOARD_WITH_ORPHAN)
    result = run_checker(tmp_path)
    assert result.returncode != 0
    assert "GET /api/orphan" in result.stdout
    assert "NO_FRONTEND does not name it" in result.stdout


def test_a_gap_entry_makes_the_same_route_pass(tmp_path):
    """The only way /api/orphan passes is the gap list, so the census is asked
    about a route with the entry there. NO_FRONTEND is the checker's own list, so
    this case writes its own checker copy with the entry added."""
    make_tree(tmp_path, board_py=BOARD_WITH_ORPHAN)
    checker = tmp_path / "scripts" / "check_frontend_routes.py"
    source = checker.read_text(encoding="utf-8").replace(
        "NO_FRONTEND = (", 'NO_FRONTEND = (\n    ("GET", "/api/orphan", '
                           '"the fixture names its own gap"),', 1)
    checker.write_text(source, encoding="utf-8")
    result = run_checker(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "/api/orphan" in result.stdout
    assert "the fixture names its own gap" in result.stdout


# --- 7. the repository itself ------------------------------------------------


def run_repository_checker():
    return subprocess.run(
        [sys.executable, str(REPO / "scripts" / "check_frontend_routes.py")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(REPO),
    )


def test_the_repository_has_no_drift():
    result = run_repository_checker()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "frontend and router agree: OK" in result.stdout


def load_checker():
    """The census as a module, for the two claims only the real tree can prove."""
    path = REPO / "scripts" / "check_frontend_routes.py"
    spec = importlib.util.spec_from_file_location("check_frontend_routes", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    # A module dataclasses decorates must be in sys.modules while it executes.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# The routes the panel serves and no frontend function calls, stated here
# independently of the checker's own list. No route the panel serves is without
# a caller, so the list is empty and the census's own ``NO_FRONTEND`` must be too.
EXPECTED_GAPS = ()


def _segments(path):
    """A path's segments; a router parameter or a frontend placeholder as None."""
    out = []
    for raw in path.split("/"):
        if not raw:
            continue
        out.append(None if raw.startswith("<") else raw)
    return out


def _comparable(pattern, shape):
    """A route a frontend path of this shape could be aimed at: as many segments,
    and no position where both name a segment and disagree."""
    return len(pattern) == len(shape) and all(
        one is None or two is None or one == two for one, two in zip(pattern, shape))


def _reaches(frontend_path, routes, route_pattern):
    """Can one of the frontend's paths call that route?

    Stated here in the test's own words, so a checker that broke the rule fails
    this case instead of agreeing with itself. A path is a template: a ``<…>`` hole
    takes a value, and the values are the router's. Where the routes sharing this
    shape *type* the position as a parameter, the hole holds a parameter value, so
    it is never one of their literals. Where they offer only literals, the hole is
    enumerating them. So ``/api/tasks/<id>/<action>`` calls release, requeue and
    cancel, and ``/api/skills/proposals/<id>`` does not call the ``…/human`` route
    that sits beside a parameter route, nor ``/api/skills/<id>/retire`` the
    ``…/verdict`` route beside it.
    """
    wanted, shape = _segments(route_pattern), _segments(frontend_path)
    if len(wanted) != len(shape):
        return False
    shared = [_segments(route.pattern) for route in routes
              if _comparable(_segments(route.pattern), shape)]
    for index, (one, have) in enumerate(zip(wanted, shape)):
        if one is None:
            continue                          # a router parameter: any value
        if have is not None:
            if have != one:
                return False
            continue
        here = [other[index] for other in shared if index < len(other)]
        if any(value is None for value in here):
            return False                      # the router types it: a parameter value
        if one not in here:
            return False                      # a literal no frontend path can mean
    return True


def test_the_gap_list_is_exactly_the_routes_no_frontend_function_calls():
    checker = load_checker()
    panel = REPO / "planner_panel"
    frontend = [path.raw for path in checker.frontend_paths(panel)]
    served, problems = checker.router_routes(panel)
    assert problems == []
    routes = [route for route in served if route.pattern.startswith("/api/")]
    # The census really read the files: every route of *Panel views* is there.
    assert len(frontend) > 30
    assert ("POST", "/api/planner/restart") not in {(r.method, r.pattern) for r in routes}

    called = {(r.method, r.pattern) for r in routes
              if not any(_reaches(path, served, r.pattern) for path in frontend)}
    assert called == {(method, pattern) for method, pattern in EXPECTED_GAPS}
    assert called == {(m, p) for m, p, _reason in checker.NO_FRONTEND}
    assert tuple((m, p) for m, p, _r in checker.NO_FRONTEND) == EXPECTED_GAPS
    # ...and the census's own reading of the same two halves says the same five.
    assert {(r.method, r.pattern) for r in checker.gap_routes(panel)} == called


def test_the_planner_restart_route_and_its_table_entry_are_gone():
    """The route is deleted with the harness it restarted, so the frontend's
    own table no longer names it — a 404 there is the panel's."""
    checker = load_checker()
    patterns, problems = checker.route_patterns(REPO / "planner_panel")
    assert problems == []
    assert checker.pattern_for("/api/planner/restart", patterns) is None
    assert "/api/planner/restart" not in (
        REPO / "planner_panel" / "public" / "api.js").read_text(encoding="utf-8")


#: The five routes that were given a surface, as a browser would call them — a row
#: id in the one path that carries a parameter, so the pattern is matched the way
#: the browser sends it.
UNROUTED_PATHS = (
    "/api/skills/stocktake",
    "/api/skills/12/verdict",
    "/api/skills/proposals/human",
    "/api/replay",
    "/api/replay/promote",
)


def test_the_five_surfaced_routes_are_in_the_route_table():
    """The frontend calls each of the five, so each is named by a
    ``ROUTE_PATTERNS`` pattern."""
    checker = load_checker()
    patterns, problems = checker.route_patterns(REPO / "planner_panel")
    assert problems == []
    for path in UNROUTED_PATHS:
        assert checker.pattern_for(path, patterns) is not None, path

