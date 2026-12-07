"""tests/test_check_codegraph_usage.py — the wiring check.

``scripts/check_codegraph_usage.py`` reads source and fails when a code-graph
seam exists and nothing consumes it. Every fixture case here builds a small
temporary repository in ``tmp_path`` in which all five wirings hold, cuts
exactly one of them, and asserts the checker names that rule's own number and
no other — so a rule cannot pass by riding on another one's failure, and none
of the cases reads this repository's own files.

The last cases run over the real repository: the checker exits zero on it, and
``scripts/run_checks.py``'s own list of checkers contains it, so it cannot be
dropped from the gate while the file still exists.
"""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
CHECKER = REPO / "scripts" / "check_codegraph_usage.py"

sys.path.insert(0, str(REPO / "scripts"))


def _checker():
    spec = importlib.util.spec_from_file_location("check_codegraph_usage", CHECKER)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module   # a dataclass looks its own module up
    spec.loader.exec_module(module)
    return module


# --- the fixture tree: every wiring holds -------------------------------------

FILES = {
    "agentctl/codegraph.py": '''\
def excerpt(graph, own_paths, *, correlation=None):
    return "## Code neighbourhood"
''',
    "agentctl/repomap.py": '''\
def render(tree_dir, own_paths=(), neighbourhood=""):
    text = "the map"
    if not neighbourhood:
        return text
    return f"{text}\\n\\n{neighbourhood}"
''',
    "agentctl/briefing.py": '''\
def worker_briefing(task, *, repomap=""):
    return f"{task}\\n\\n{repomap}"
''',
    "agentctl/codegraph_store.py": '''\
COLUMNS = ("id", "status")


def record(conn, *, project):
    """Writes the one row (INSERT INTO code_graph_snapshots, in prose)."""
    return conn.execute(
        "INSERT INTO code_graph_snapshots (project_id, status)"
        " VALUES (%s, %s) RETURNING id", (project, "valid")).fetchone()[0]


def _row(row):
    return None if row is None else dict(zip(COLUMNS, row))


def latest(conn, project_id):
    return _row(conn.execute(
        f"SELECT {', '.join(COLUMNS)} FROM code_graph_snapshots"
        " WHERE project_id = %s ORDER BY id DESC LIMIT 1", (project_id,)).fetchone())


def document(conn, snapshot_id):
    return conn.execute(
        "SELECT document FROM code_graph_snapshots WHERE id = %s",
        (snapshot_id,)).fetchone()
''',
    "agentctl/carry.py": '''\
from . import codegraph, codegraph_store, findings, repomap


def _snapshot(conn, facts):
    return codegraph_store.record(conn, project=facts.project)


def _code_neighbourhood(facts, run):
    document = codegraph_store.document(facts.connection, facts.codegraph["id"])
    if document is None:
        return ""
    return codegraph.excerpt(document, run.worker.get("paths") or ())


def _attempt_request(run, facts, tree):
    return repomap.render(tree, own_paths=run.worker.get("paths") or (),
                          neighbourhood=_code_neighbourhood(facts, run))


def _scan_findings(run, base, head):
    return list(findings.scan_codegraph(run.changes, base, head))
''',
    "agentctl/findings.py": '''\
RULE_SKIP = "test-skip"
RULE_CODEGRAPH_DEPENDENTS = "codegraph-dependents"

RULES = (
    RULE_SKIP,
    RULE_CODEGRAPH_DEPENDENTS,
)


def _dependents(changes, base_graph):
    return [(RULE_CODEGRAPH_DEPENDENTS, path) for path in changes]


def scan_codegraph(changes, base_graph, head_graph=None):
    return _dependents(changes, base_graph)
''',
    "agentctl/measures.py": '''\
from agentctl import findings

RULES = findings.RULES


def findings_by_rule(rows):
    return {rule: 0 for rule in RULES}
''',
    "agentctl/planner_tools.py": '''\
from . import codegraph_store

TOOL_NAMES = ("architecture", "code_graph")
CLIENT_TOOLS = ("architecture",)
PROFILE_TOOLS = {"planner": TOOL_NAMES, "client": CLIENT_TOOLS}


def _definition_list():
    return [
        {"name": "architecture", "description": "the model", "inputSchema": {}},
        {"name": "code_graph", "description": "the graph", "inputSchema": {}},
    ]


def tool_architecture(args, conn):
    return {}


def tool_code_graph(args, conn):
    return codegraph_store.latest(conn, args["project"])


TOOL_FUNCTIONS = {
    "architecture": tool_architecture,
    "code_graph": tool_code_graph,
}


def _tools():
    return {d["name"]: TOOL_FUNCTIONS[d["name"]] for d in _definition_list()}


TOOLS = _tools()
''',
    "profiles/planner.yaml": '''\
# The `planner` group is the whole board, so it carries `code_graph`.
role: planner
tools: [planner, research]
max_steps: 40
''',
    "planner_panel/routes/__init__.py": '''\
from . import board, docs


def register_all(router, deps):
    board.register(router, deps)
    docs.register(router, deps)
''',
    "planner_panel/routes/board.py": '''\
def register(router, deps):
    router.add("GET", "/api/board", lambda request: {})
''',
    "planner_panel/routes/docs.py": '''\
from agentctl import codegraph_store


def _codegraph_handler(deps):
    def handler(request, slug):
        return codegraph_store.latest(deps.db, slug)
    return handler


def register(router, deps):
    router.add("GET", "/api/projects/<slug>/architecture", lambda request: {})
    router.add("GET", "/api/projects/<slug>/codegraph",
               _codegraph_handler(deps))
''',
    "planner_panel/journey.py": '''\
class Step:
    def __init__(self, name, method, path, expect=None):
        self.name, self.method, self.path, self.expect = name, method, path, expect


STEPS = (
    Step("The board", "GET", "/api/board"),
    Step("The code-graph snapshot", "GET",
         "/api/projects/<project>/codegraph"),
)
''',
    "planner_panel/public/api.js": '''\
(function () {
  const call = (method, path) => fetch(path, { method });
  const enc = encodeURIComponent;
  window.TS = window.TS || {};
  TS.api = {
    board: () => call('GET', '/api/board'),
    // the Code graph section
    codegraph: (slug) => call('GET', `/api/projects/${enc(slug)}/codegraph`),
  };
})();
''',
    "planner_panel/public/view-docs.js": '''\
TS.views = TS.views || {};
TS.views.docs = {
  async loadCodegraph(slug) {
    return await TS.api.codegraph(slug);
  },
};
''',
}


def build(tmp_path: Path, *cuts) -> Path:
    """The whole fixture tree under ``tmp_path``, with every cut applied.

    A cut is ``(path, old, new)``; ``old`` must be in the file, so a cut that
    no longer matches the fixture fails the case instead of leaving the seam
    whole. ``old=None`` replaces the file; ``new=None`` removes it.
    """
    files = dict(FILES)
    for path, old, new in cuts:
        if new is None:
            del files[path]
        elif old is None:
            files[path] = new
        else:
            assert old in files[path], f"the cut no longer matches {path}: {old!r}"
            files[path] = files[path].replace(old, new)
    for path, text in files.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return tmp_path


def rules_of(problems) -> set:
    """The rule numbers the problems name; every line must name exactly one."""
    named = set()
    for line in problems:
        match = re.match(r"^(W[1-5]): \S", line)
        assert match, f"a problem line names no rule: {line!r}"
        named.add(match.group(1))
    return named


# --- every rule holds ---------------------------------------------------------


def test_whole_fixture_passes(tmp_path):
    assert _checker().scan(build(tmp_path)) == []


def test_checker_resolves_its_own_tree_and_exits_zero(tmp_path):
    root = build(tmp_path)
    (root / "scripts").mkdir()
    shutil.copy(CHECKER, root / "scripts" / CHECKER.name)
    done = subprocess.run([sys.executable, str(root / "scripts" / CHECKER.name)],
                          capture_output=True, text=True, cwd="/")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "check_codegraph_usage OK" in done.stdout


def test_cut_tree_exits_one_with_one_line_per_problem(tmp_path):
    root = build(tmp_path, ("agentctl/measures.py", "RULES = findings.RULES",
                            'RULES = ("test-skip", "codegraph-dependents")'))
    (root / "scripts").mkdir()
    shutil.copy(CHECKER, root / "scripts" / CHECKER.name)
    done = subprocess.run([sys.executable, str(root / "scripts" / CHECKER.name)],
                          capture_output=True, text=True, cwd="/")
    assert done.returncode == 1
    lines = [line for line in done.stdout.splitlines() if line.strip()]
    assert lines and all(line.startswith("W4: ") for line in lines), done.stdout


# --- one cut per case: each fails for its own rule and no other ----------------

CUTS = {
    # W1 — the briefing's render path does not call the excerpt.
    "W1 the excerpt is never called": [
        ("agentctl/carry.py",
         'return codegraph.excerpt(document, run.worker.get("paths") or ())',
         'return ""')],
    "W1 the excerpt's caller is defined and not on the render path": [
        ("agentctl/carry.py",
         ',\n                          neighbourhood=_code_neighbourhood(facts, run))',
         ')')],
    "W1 the excerpt is called beside the render, not handed to it": [
        ("agentctl/carry.py",
         '''    return repomap.render(tree, own_paths=run.worker.get("paths") or (),
                          neighbourhood=_code_neighbourhood(facts, run))''',
         '''    _code_neighbourhood(facts, run)
    return repomap.render(tree, own_paths=run.worker.get("paths") or ())''')],
    "W1 the renderer drops the block it is handed": [
        ("agentctl/repomap.py",
         '''    if not neighbourhood:
        return text
    return f"{text}\\n\\n{neighbourhood}"''',
         '''    return text''')],
    "W1 only codegraph itself calls excerpt": [
        ("agentctl/carry.py",
         'return codegraph.excerpt(document, run.worker.get("paths") or ())',
         'return ""'),
        ("agentctl/codegraph.py", None, '''\
def excerpt(graph, own_paths, *, correlation=None):
    return "## Code neighbourhood"


def _demo():
    return excerpt(None, ())
''')],

    # W2 — the board tool is not in TOOLS, or the profile does not name it.
    "W2 no definition": [
        ("agentctl/planner_tools.py",
         '        {"name": "code_graph", "description": "the graph", "inputSchema": {}},\n',
         '')],
    "W2 no function": [
        ("agentctl/planner_tools.py", '    "code_graph": tool_code_graph,\n', '')],
    "W2 TOOLS is gone": [
        ("agentctl/planner_tools.py", 'TOOLS = _tools()', 'BOARD = _tools()')],
    "W2 a literal TOOLS without the key": [
        ("agentctl/planner_tools.py", 'TOOLS = _tools()',
         'TOOLS = {"architecture": tool_architecture}')],
    "W2 not among the planner's tools": [
        ("agentctl/planner_tools.py",
         'TOOL_NAMES = ("architecture", "code_graph")',
         'TOOL_NAMES = ("architecture",)')],
    "W2 the profile does not name it": [
        ("profiles/planner.yaml", "so it carries `code_graph`.", "and nothing else.")],
    "W2 the profile lists no group that carries it": [
        ("profiles/planner.yaml", "tools: [planner, research]", "tools: [research]")],
    "W2 the profile is missing": [("profiles/planner.yaml", None, None)],

    # W3 — the route: registered, fetched by a view, clicked by the journey.
    "W3 the route is not registered": [
        ("planner_panel/routes/docs.py",
         '''    router.add("GET", "/api/projects/<slug>/codegraph",
               _codegraph_handler(deps))
''', '')],
    "W3 the registering module is never mounted": [
        ("planner_panel/routes/__init__.py", '    docs.register(router, deps)\n', '')],
    "W3 no view fetches it": [
        ("planner_panel/public/view-docs.js",
         'return await TS.api.codegraph(slug);', 'return null;')],
    "W3 a view only mentions it in a comment": [
        ("planner_panel/public/view-docs.js",
         'return await TS.api.codegraph(slug);',
         '// return await TS.api.codegraph(slug);\n    return null;')],
    "W3 the client has no call for it": [
        ("planner_panel/public/api.js",
         "    codegraph: (slug) => call('GET', `/api/projects/${enc(slug)}/codegraph`),\n",
         '')],
    "W3 the journey has no step": [
        ("planner_panel/journey.py",
         '''    Step("The code-graph snapshot", "GET",
         "/api/projects/<project>/codegraph"),
''', '')],
    "W3 the step is outside STEPS": [
        ("planner_panel/journey.py",
         '''    Step("The code-graph snapshot", "GET",
         "/api/projects/<project>/codegraph"),
)
''',
         ''')
UNUSED = Step("The code-graph snapshot", "GET",
              "/api/projects/<project>/codegraph")
''')],

    # W4 — the Finding rule, and the measures' own list.
    "W4 the rule is not in findings.RULES": [
        ("agentctl/findings.py", '    RULE_CODEGRAPH_DEPENDENTS,\n)', ')')],
    "W4 measures restates the list": [
        ("agentctl/measures.py", 'RULES = findings.RULES',
         'RULES = ("test-skip", "codegraph-dependents")')],
    "W4 measures restates the list from the constants": [
        ("agentctl/measures.py", 'RULES = findings.RULES',
         'RULES = (findings.RULE_SKIP, findings.RULE_CODEGRAPH_DEPENDENTS)')],
    "W4 measures has no RULES": [
        ("agentctl/measures.py", 'RULES = findings.RULES', 'RULES_COUNT = 2'),
        ("agentctl/measures.py", 'for rule in RULES', 'for rule in ()')],

    "W4 nothing calls the function that produces the rule": [
        ("agentctl/carry.py",
         'return list(findings.scan_codegraph(run.changes, base, head))',
         'return []')],

    # W5 — the snapshot table: a writer and no reader.
    "W5 no module calls a reader": [
        ("agentctl/carry.py",
         'document = codegraph_store.document(facts.connection, facts.codegraph["id"])',
         'document = {}'),
        ("agentctl/planner_tools.py",
         'return codegraph_store.latest(conn, args["project"])', 'return {}'),
        ("planner_panel/routes/docs.py",
         'return codegraph_store.latest(deps.db, slug)', 'return {}')],
    "W5 the store has no read at all": [
        ("agentctl/codegraph_store.py",
         'f"SELECT {\', \'.join(COLUMNS)} FROM code_graph_snapshots"',
         'f"SELECT {\', \'.join(COLUMNS)} FROM architecture_snapshots"'),
        ("agentctl/codegraph_store.py",
         '"SELECT document FROM code_graph_snapshots WHERE id = %s"',
         '"SELECT document FROM architecture_snapshots WHERE id = %s"')],
    "W5 nothing writes the table": [
        ("agentctl/codegraph_store.py",
         '"INSERT INTO code_graph_snapshots (project_id, status)"',
         '"INSERT INTO architecture_snapshots (project_id, status)"')],
}


@pytest.mark.parametrize("name", sorted(CUTS))
def test_one_cut_fails_its_own_rule_and_no_other(tmp_path, name):
    problems = _checker().scan(build(tmp_path, *CUTS[name]))
    assert problems, f"the cut passed: {name}"
    assert rules_of(problems) == {name.split()[0]}, problems


def test_every_rule_has_a_cut():
    assert {name.split()[0] for name in CUTS} == {"W1", "W2", "W3", "W4", "W5"}


def test_a_renderer_that_calls_the_excerpt_itself_is_the_render_path(tmp_path):
    """W1 asks where the call is, not which module makes it."""
    root = build(
        tmp_path,
        ("agentctl/carry.py",
         'return codegraph.excerpt(document, run.worker.get("paths") or ())',
         'return ""'),
        ("agentctl/repomap.py", None, '''\
from . import codegraph


def _block(graph, own_paths):
    return codegraph.excerpt(graph, own_paths)


def render(tree_dir, own_paths=(), graph=None):
    return "the map" + _block(graph, own_paths)
'''))
    assert _checker().scan(root) == []


def test_one_reader_is_enough(tmp_path):
    """W5 asks for at least one reader: the panel's alone keeps the table read."""
    root = build(
        tmp_path,
        ("agentctl/planner_tools.py",
         'return codegraph_store.latest(conn, args["project"])', 'return {}'))
    assert _checker().scan(root) == []


def test_an_empty_tree_fails_every_rule(tmp_path):
    """A rule that finds nothing fails: there is no seam to skip."""
    assert rules_of(_checker().scan(tmp_path)) == {"W1", "W2", "W3", "W4", "W5"}


def test_no_switch_skips_a_rule():
    """No allowlist, no environment switch, no flag: the source names none."""
    source = CHECKER.read_text(encoding="utf-8")
    for needle in ("os.environ", "getenv", "argparse", "sys.argv", "ALLOW", "NO_"):
        assert needle not in source, needle


# --- the real repository -------------------------------------------------------


def test_real_tree_passes():
    done = subprocess.run([sys.executable, str(CHECKER)], capture_output=True,
                          text=True, cwd=str(REPO))
    assert done.returncode == 0, done.stdout + done.stderr


def test_real_tree_scan_is_empty():
    assert _checker().scan(REPO) == []


def test_checker_is_in_the_gates_list():
    import run_checks
    listed = [Path(step[-1]).name for step in run_checks.checkers()]
    assert "check_codegraph_usage.py" in listed
    assert listed == sorted(listed)
    steps = run_checks.steps(["--full"])
    assert [sys.executable, str(CHECKER)] in steps
