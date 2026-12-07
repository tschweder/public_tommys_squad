#!/usr/bin/env python3
"""check_codegraph_usage.py — a code-graph seam nothing consumes fails the gate.

The code graph has five places where it is plugged into the pipeline, and each
was tested where it was built. This checker reads this repository's own source
and fails when one of them is present and unplugged. It runs nothing: no import
of the modules it reads, no stack, no socket, no database, no model. It gates
this repository's construction, never a Target Project's Task.

One line per problem, each starting with its rule's own number:

  W1  the briefing's render path does not carry the excerpt. Some module under
      ``agentctl/`` must call ``codegraph.excerpt``, and the result must be
      handed, as an argument, to ``repomap.render`` or
      ``briefing.worker_briefing`` — and that renderer must return the
      parameter it was handed. A function that calls the excerpt and is itself
      called by nothing on that path is a definition, not a wiring.
  W2  ``code_graph`` is not a key of ``planner_tools.TOOLS``, or
      ``profiles/planner.yaml`` does not name it. ``TOOLS`` is built, not
      written out, so the key is read from what builds it: a definition named
      ``code_graph`` with an ``inputSchema``, and a ``TOOL_FUNCTIONS`` entry
      (a ``TOOLS`` written as a literal is read directly). The profile must
      name the tool, and — because its ``tools`` field holds groups — list a
      group whose ``PROFILE_TOOLS`` entry holds the tool.
  W3  the panel's route is not a surface: ``GET /api/projects/<x>/codegraph``
      must be registered by a ``router.add`` in a ``planner_panel/routes``
      module that ``routes/__init__.py`` mounts, fetched by a
      ``planner_panel/public/view-*.js`` file (directly, or through the
      ``api.js`` function that calls it; a comment is not a fetch), and clicked
      by a ``Step`` inside ``planner_panel/journey.py``'s ``STEPS``.
  W4  ``codegraph-dependents`` is missing from ``agentctl/findings.py``'s
      ``RULES``, or ``agentctl/measures.py`` does not take its ``RULES`` from
      ``findings.RULES`` (a restated list is a failure, not a pass), or the
      function of ``findings`` that produces the rule is called by no other
      module.
  W5  ``code_graph_snapshots`` has a writer and no reader: some function must
      ``INSERT INTO`` it, some function must select ``FROM`` it, and a reading
      function must be called from a module other than the one that defines it.

Every rule reads the tree and a rule that finds nothing fails. There is no
list of exceptions, no switch and no flag: the only way to pass is to plug the
seam in.

It resolves the repository root from its own location. Standard library only.
Exit code 0 when all five hold, 1 otherwise.
"""
# debug: exempt — a gate checker, it reports through its exit status
from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PACKAGES = ("agentctl", "planner_panel")

TOOL = "code_graph"
RULE = "codegraph-dependents"
TABLE = "code_graph_snapshots"
ROUTE_METHOD = "GET"
ROUTE = "/api/projects/{}/codegraph"

#: The two functions a Worker's briefing text is rendered by: the repository
#: map the briefing carries, and the briefing itself.
RENDERERS = (("repomap", "render"), ("briefing", "worker_briefing"))

_HOLE = re.compile(r"<[^<>/]+>|\$\{[^{}]*\}")
_INSERT = re.compile(rf"\bINSERT\s+INTO\s+{TABLE}\b", re.IGNORECASE)
_SELECT = re.compile(rf"\bFROM\s+{TABLE}\b", re.IGNORECASE)


# --- reading source -----------------------------------------------------------


@dataclass
class Module:
    """One parsed Python file: its functions, its calls and what it imports."""

    rel: str
    stem: str
    tree: ast.Module
    functions: dict = field(default_factory=dict)
    #: local name -> the last component of the module that name is
    modules: dict = field(default_factory=dict)
    #: local name -> (last component of the module it came from, its name there)
    names: dict = field(default_factory=dict)

    def spellings(self, stem: str, name: str) -> set:
        """Every dotted way this module can call ``<stem>.<name>``."""
        found = {f"{local}.{name}" for local, target in self.modules.items()
                 if target == stem}
        found |= {local for local, origin in self.names.items()
                  if origin == (stem, name)}
        return found

    def calls(self, stem: str, name: str, within: ast.AST | None = None) -> list:
        wanted = self.spellings(stem, name)
        if not wanted:
            return []
        return [node for node in ast.walk(within or self.tree)
                if isinstance(node, ast.Call) and _dotted(node.func) in wanted]


def _dotted(node: ast.AST) -> str | None:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


def _load(root: Path, rel: str) -> Module | None:
    path = root / rel
    if not path.is_file():
        return None
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=rel)
    except SyntaxError:
        return None
    stem = path.parent.name if path.name == "__init__.py" else path.stem
    module = Module(rel=rel, stem=stem, tree=tree)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            module.functions[node.name] = node
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                last = alias.name.rsplit(".", 1)[-1]
                module.modules[alias.asname or alias.name] = last
        elif isinstance(node, ast.ImportFrom):
            source = (node.module or "").rsplit(".", 1)[-1]
            for alias in node.names:
                local = alias.asname or alias.name
                # ``from pkg import mod`` binds a module; ``from pkg.mod import
                # name`` binds a name. Source alone cannot tell which, so both
                # readings are kept and each is only ever asked for by name.
                module.modules[local] = alias.name
                if source:
                    module.names[local] = (source, alias.name)
    return module


def _modules(root: Path) -> list:
    found = []
    for package in PACKAGES:
        base = root / package
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            module = _load(root, path.relative_to(root).as_posix())
            if module is not None:
                found.append(module)
    return found


def _named(modules: list, rel: str) -> Module | None:
    for module in modules:
        if module.rel == rel:
            return module
    return None


def _local_calls(function: ast.AST) -> set:
    """The bare names a function calls — its own module's functions among them."""
    return {node.func.id for node in ast.walk(function)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}


def _reaching(module: Module, seeds: set) -> set:
    """``seeds`` and every function of the module that calls its way to one."""
    reached = set(seeds)
    grown = True
    while grown:
        grown = False
        for name, function in module.functions.items():
            if name not in reached and _local_calls(function) & reached:
                reached.add(name)
                grown = True
    return reached


def _called_elsewhere(modules: list, home: Module, names: set) -> list:
    """``(module, name)`` for every other module calling one of ``home``'s names."""
    found = []
    for module in modules:
        if module.rel == home.rel:
            continue
        for name in sorted(names):
            if module.calls(home.stem, name):
                found.append((module.rel, name))
    return found


def _template(path: str) -> str:
    """A route with every parameter and interpolation as one hole."""
    return _HOLE.sub("{}", path)


def _strings(node: ast.AST) -> str:
    """Every string a function holds, joined — its docstring left out."""
    skip = None
    body = getattr(node, "body", None)
    if (body and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)):
        skip = body[0].value
    return " ".join(
        item.value for item in ast.walk(node)
        if isinstance(item, ast.Constant) and isinstance(item.value, str)
        and item is not skip)


def _constants(module: Module) -> dict:
    """The module's own ``NAME = <literal>`` bindings, by name."""
    found = {}
    for node in module.tree.body:
        target, value = _binding(node)
        if target is not None:
            found[target] = value
    return found


def _binding(node: ast.AST) -> tuple:
    if (isinstance(node, ast.Assign) and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)):
        return node.targets[0].id, node.value
    if (isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
            and node.value is not None):
        return node.target.id, node.value
    return None, None


def _texts(node: ast.AST | None, constants: dict, depth: int = 0) -> list | None:
    """The strings a tuple or list literal holds, names resolved; else None."""
    if isinstance(node, ast.Name) and depth < 4:
        return _texts(constants.get(node.id), constants, depth + 1)
    if not isinstance(node, (ast.Tuple, ast.List)):
        return None
    found = []
    for item in node.elts:
        if isinstance(item, ast.Name):
            item = constants.get(item.id)
        if isinstance(item, ast.Constant) and isinstance(item.value, str):
            found.append(item.value)
    return found


# --- W1: the briefing's render path calls the excerpt ----------------------------


def _returned_names(function: ast.AST) -> set:
    names = set()
    for node in ast.walk(function):
        if isinstance(node, ast.Return) and node.value is not None:
            names |= {item.id for item in ast.walk(node.value)
                      if isinstance(item, ast.Name)}
    return names


def _parameter(function: ast.AST, position) -> str | None:
    """The parameter a positional index or a keyword lands on."""
    arguments = function.args
    if isinstance(position, int):
        ordered = [arg.arg for arg in arguments.posonlyargs + arguments.args]
        return ordered[position] if position < len(ordered) else None
    known = {arg.arg for arg in arguments.args + arguments.kwonlyargs}
    return position if position in known else None


def _carriers(module: Module) -> set:
    """The functions that call ``codegraph.excerpt``, or return such a call."""
    carriers = {name for name, function in module.functions.items()
                if module.calls("codegraph", "excerpt", function)}
    grown = bool(carriers)
    while grown:
        grown = False
        for name, function in module.functions.items():
            if name in carriers:
                continue
            for node in ast.walk(function):
                if (isinstance(node, ast.Return) and node.value is not None
                        and _local_calls(node.value) & carriers):
                    carriers.add(name)
                    grown = True
                    break
    return carriers


def _carries(module: Module, expression: ast.AST, carriers: set) -> bool:
    return bool(module.calls("codegraph", "excerpt", expression)
                or _local_calls(expression) & carriers)


def w1(root: Path, modules: list) -> list:
    callers = []
    handed = []
    for module in modules:
        if not module.rel.startswith("agentctl/") or module.rel == "agentctl/codegraph.py":
            continue
        if not module.calls("codegraph", "excerpt"):
            continue
        callers.append(module.rel)
        carriers = _carriers(module)
        for stem, name in RENDERERS:
            # the renderer may call the excerpt itself: that is the render path
            if module.rel == f"agentctl/{stem}.py" and name in _reaching(module, carriers):
                handed.append((module.rel, stem, name, None))
            for call in module.calls(stem, name):
                for index, argument in enumerate(call.args):
                    if _carries(module, argument, carriers):
                        handed.append((module.rel, stem, name, index))
                for keyword in call.keywords:
                    if keyword.arg and _carries(module, keyword.value, carriers):
                        handed.append((module.rel, stem, name, keyword.arg))
    if not callers:
        return ["W1: no module in agentctl/ calls codegraph.excerpt: the briefing "
                "carries no code-neighbourhood block"]
    if not handed:
        return [f"W1: {', '.join(callers)} calls codegraph.excerpt, and its result is "
                "an argument of no repomap.render or briefing.worker_briefing call: "
                "the block is rendered beside the briefing, not into it"]
    problems = []
    for rel, stem, name, position in handed:
        if position is None:
            return []
        renderer = _named(modules, f"agentctl/{stem}.py")
        function = renderer.functions.get(name) if renderer else None
        if function is None:
            problems.append(f"W1: {rel} hands the excerpt to {stem}.{name}, and "
                            f"agentctl/{stem}.py defines no such function")
            continue
        parameter = _parameter(function, position)
        if parameter is None or parameter not in _returned_names(function):
            problems.append(
                f"W1: {rel} hands the excerpt to {stem}.{name} as {position!r}, and "
                f"agentctl/{stem}.py never returns it: the renderer drops the block")
            continue
        return []
    return problems


# --- W2: the board tool, and the profile that names it ---------------------------


def _dict_keys(node: ast.AST | None) -> set | None:
    if not isinstance(node, ast.Dict):
        return None
    return {key.value for key in node.keys
            if isinstance(key, ast.Constant) and isinstance(key.value, str)}


def _defines_tool(module: Module) -> bool:
    for node in ast.walk(module.tree):
        if not isinstance(node, ast.Dict):
            continue
        pairs = {key.value: value for key, value in zip(node.keys, node.values)
                 if isinstance(key, ast.Constant) and isinstance(key.value, str)}
        name = pairs.get("name")
        if (isinstance(name, ast.Constant) and name.value == TOOL
                and "inputSchema" in pairs):
            return True
    return False


def _profile_groups(text: str) -> list:
    """The ``tools`` list of a profile, read without a YAML parser."""
    lines = [re.sub(r"(^|\s)#.*$", "", line).rstrip() for line in text.splitlines()]
    for index, line in enumerate(lines):
        match = re.match(r"^tools\s*:\s*(.*)$", line)
        if not match:
            continue
        rest = match.group(1).strip()
        if rest.startswith("["):
            return [item.strip().strip("'\"") for item in rest.strip("[]").split(",")
                    if item.strip()]
        groups = []
        for following in lines[index + 1:]:
            item = re.match(r"^\s*-\s+(.+)$", following)
            if item:
                groups.append(item.group(1).strip().strip("'\""))
            elif following.strip():
                break
        return groups
    return []


def w2(root: Path, modules: list) -> list:
    problems = []
    rel = "agentctl/planner_tools.py"
    tools = _named(modules, rel)
    holders: dict = {}
    if tools is None:
        problems.append(f"W2: {rel} is missing or does not parse: there is no TOOLS "
                        f"for {TOOL!r} to be a key of")
    else:
        constants = _constants(tools)
        if "TOOLS" not in constants:
            problems.append(f"W2: {rel} binds no TOOLS: {TOOL!r} is a key of nothing")
        elif isinstance(constants["TOOLS"], ast.Dict):
            if TOOL not in _dict_keys(constants["TOOLS"]):
                problems.append(f"W2: {TOOL!r} is not a key of {rel}'s TOOLS")
        else:
            if not _defines_tool(tools):
                problems.append(
                    f"W2: {rel} holds no definition named {TOOL!r} with an "
                    "inputSchema, so TOOLS, which is built from the definitions, "
                    "has no such key")
            if TOOL not in (_dict_keys(constants.get("TOOL_FUNCTIONS")) or set()):
                problems.append(
                    f"W2: {TOOL!r} is not a key of {rel}'s TOOL_FUNCTIONS, so TOOLS "
                    "has no function to pair its definition with")
        table = constants.get("PROFILE_TOOLS")
        if isinstance(table, ast.Dict):
            for key, value in zip(table.keys, table.values):
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    holders[key.value] = _texts(value, constants) or []

    profile = "profiles/planner.yaml"
    path = root / profile
    if not path.is_file():
        problems.append(f"W2: {profile} is missing: no profile names {TOOL!r}")
        return problems
    text = path.read_text(encoding="utf-8", errors="replace")
    if not re.search(rf"(?<![\w-]){TOOL}(?![\w-])", text):
        problems.append(f"W2: {profile} does not name {TOOL!r}")
    if tools is not None:
        groups = _profile_groups(text)
        if not any(TOOL in holders.get(group, ()) for group in groups):
            problems.append(
                f"W2: {profile} lists the tool groups {groups}, and none of them is "
                f"a PROFILE_TOOLS entry of {rel} that holds {TOOL!r}: the tool "
                "reaches no Planner")
    return problems


# --- W3: the route is registered, fetched and clicked ----------------------------


def _strip_js_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL)
    return re.sub(r"(^|\s)//[^\n]*", r"\1", text)


_JS_STRING = re.compile(r"""(`[^`]*`|'[^'\n]*'|"[^"\n]*")""")
_CLIENT_CALL = re.compile(
    r"""(\w+)\s*:\s*(?:async\s+)?(?:\([^()]*\)|\w+)\s*=>\s*call\(\s*"""
    r"""(['"])(\w+)\2\s*,\s*(`[^`]*`|'[^'\n]*'|"[^"\n]*")""")


def _registered(modules: list) -> tuple:
    """``(registering module, function)`` pairs, and whether one is mounted."""
    found = []
    for module in modules:
        if not module.rel.startswith("planner_panel/"):
            continue
        for name, function in module.functions.items():
            for node in ast.walk(function):
                if not (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "add" and len(node.args) >= 2):
                    continue
                method, path = node.args[0], node.args[1]
                if (isinstance(method, ast.Constant) and method.value == ROUTE_METHOD
                        and isinstance(path, ast.Constant)
                        and isinstance(path.value, str)
                        and _template(path.value) == ROUTE):
                    found.append((module, name))
    return found


def _journey_clicks(module: Module) -> bool:
    steps = _constants(module).get("STEPS")
    if steps is None:
        return False
    for node in ast.walk(steps):
        if not isinstance(node, ast.Call):
            continue
        called = _dotted(node.func) or ""
        if called.rsplit(".", 1)[-1] != "Step":
            continue
        given = dict(zip(("name", "method", "path"), node.args))
        given.update({keyword.arg: keyword.value for keyword in node.keywords
                      if keyword.arg})
        method, path = given.get("method"), given.get("path")
        if (isinstance(method, ast.Constant) and method.value == ROUTE_METHOD
                and isinstance(path, ast.Constant) and isinstance(path.value, str)
                and _template(path.value) == ROUTE):
            return True
    return False


def w3(root: Path, modules: list) -> list:
    problems = []
    shown = f"{ROUTE_METHOD} {ROUTE.replace('{}', '<x>')}"

    registrations = _registered(modules)
    mount = _named(modules, "planner_panel/routes/__init__.py")
    if not registrations:
        problems.append(f"W3: no router.add under planner_panel/ registers {shown}")
    elif not any(
            module.rel == "planner_panel/routes/__init__.py"
            or (mount is not None and mount.calls(module.stem, name))
            for module, name in registrations):
        listed = ", ".join(f"{module.rel}:{name}" for module, name in registrations)
        problems.append(f"W3: {shown} is registered by {listed}, which "
                        "planner_panel/routes/__init__.py never calls: the router "
                        "does not serve it")

    public = root / "planner_panel" / "public"
    client = public / "api.js"
    functions = set()
    if client.is_file():
        text = _strip_js_comments(client.read_text(encoding="utf-8", errors="replace"))
        for match in _CLIENT_CALL.finditer(text):
            if (match.group(3) == ROUTE_METHOD
                    and _template(match.group(4)[1:-1]) == ROUTE):
                functions.add(match.group(1))
    fetched = False
    views = sorted(public.glob("view-*.js")) if public.is_dir() else []
    for view in views:
        text = _strip_js_comments(view.read_text(encoding="utf-8", errors="replace"))
        if any(re.search(rf"\bapi\.{re.escape(name)}\s*\(", text) for name in functions):
            fetched = True
        if any(_template(literal[1:-1]) == ROUTE for literal in _JS_STRING.findall(text)):
            fetched = True
    if not fetched:
        reason = (f"api.js calls it as {', '.join(sorted(functions))}, which no view calls"
                  if functions else "api.js has no function that calls it")
        problems.append(f"W3: no planner_panel/public/view-*.js fetches {shown} "
                        f"({reason}): a route nothing calls is not a surface")

    journey = _named(modules, "planner_panel/journey.py")
    if journey is None or not _journey_clicks(journey):
        problems.append(f"W3: planner_panel/journey.py's STEPS has no Step for {shown}")
    return problems


# --- W4: the Finding rule, counted from one list ----------------------------------


def _mentions(function: ast.AST, names: set) -> bool:
    for node in ast.walk(function):
        if isinstance(node, ast.Name) and node.id in names:
            return True
        if isinstance(node, ast.Constant) and node.value == RULE:
            return True
    return False


def w4(root: Path, modules: list) -> list:
    problems = []
    rel = "agentctl/findings.py"
    findings = _named(modules, rel)
    if findings is None:
        problems.append(f"W4: {rel} is missing or does not parse: there is no RULES "
                        f"for {RULE!r} to be in")
    else:
        constants = _constants(findings)
        rules = _texts(constants.get("RULES"), constants)
        if rules is None:
            problems.append(f"W4: {rel} binds no RULES tuple: {RULE!r} is in nothing")
        elif RULE not in rules:
            problems.append(f"W4: {RULE!r} is missing from {rel}'s RULES")

        bound = {name for name, value in constants.items()
                 if isinstance(value, ast.Constant) and value.value == RULE}
        producers = {name for name, function in findings.functions.items()
                     if _mentions(function, bound)}
        if not producers:
            problems.append(f"W4: no function of {rel} produces {RULE!r}")
        elif not _called_elsewhere(modules, findings, _reaching(findings, producers)):
            listed = ", ".join(sorted(_reaching(findings, producers)))
            problems.append(f"W4: {rel} produces {RULE!r} in {listed}, and no other "
                            "module calls any of them: the rule can never fire")

    rel = "agentctl/measures.py"
    measures = _named(modules, rel)
    if measures is None:
        problems.append(f"W4: {rel} is missing or does not parse: nothing counts "
                        f"{RULE!r}")
        return problems
    imported = "RULES" in measures.spellings("findings", "RULES")
    value = _constants(measures).get("RULES")
    if value is None:
        if not imported:
            problems.append(f"W4: {rel} binds no RULES: it does not import "
                            "findings.RULES")
    elif _dotted(value) not in measures.spellings("findings", "RULES"):
        problems.append(f"W4: {rel} restates RULES instead of importing "
                        "findings.RULES: a second list is a failure, not a pass")
    return problems


# --- W5: the snapshot table has a reader as well as its writer ---------------------


def w5(root: Path, modules: list) -> list:
    writers = []
    readers = []
    consumed = []
    for module in modules:
        reading = set()
        for name, function in module.functions.items():
            text = _strings(function)
            if _INSERT.search(text):
                writers.append(f"{module.rel}:{name}")
            if _SELECT.search(text):
                reading.add(name)
        if reading:
            readers.extend(f"{module.rel}:{name}" for name in sorted(reading))
            consumed.extend(_called_elsewhere(modules, module, _reaching(module, reading)))
    if not writers:
        return [f"W5: no function under agentctl/ or planner_panel/ inserts into "
                f"{TABLE}: the snapshot table has no writer to check a reader against"]
    written = ", ".join(writers)
    if not readers:
        return [f"W5: {TABLE} is written by {written} and no function selects from it"]
    if not consumed:
        return [f"W5: {TABLE} is written by {written} and read only by "
                f"{', '.join(readers)}, which no other module calls: it is written "
                "by one module and read by none"]
    return []


# --- the checker -------------------------------------------------------------------


def scan(root: Path) -> list:
    """Every problem with the tree at ``root``, one line each, in rule order."""
    root = Path(root)
    modules = _modules(root)
    problems = []
    for rule in (w1, w2, w3, w4, w5):
        problems.extend(rule(root, modules))
    return problems


def main() -> int:
    problems = scan(ROOT)
    for problem in problems:
        print(problem)
    if problems:
        print(f"{len(problems)} problem(s) — check_codegraph_usage FAILED",
              file=sys.stderr)
        return 1
    print("check_codegraph_usage OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
