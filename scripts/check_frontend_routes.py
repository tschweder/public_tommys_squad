#!/usr/bin/env python3
"""check_frontend_routes.py — the panel's frontend and its router cannot drift.

Two halves of the panel are tested separately and never compared: the paths
``planner_panel/public/*.js`` (and the shell's own ``index.html``) mention, and
the routes ``planner_panel/routes/*.py`` registers. The frontend is built ahead
of its routes, so nothing else in the suite compares them — which is how a
route can keep rendering "The server answered 404", and how a served route can
come to have no frontend function at all.

It reads two things and no more: the frontend's string literals and the router's
``router.add(...)`` registrations.

It fails, one line per problem, when:

  1. a path the frontend mentions under ``/api/`` is matched by no pattern in
     api.js's ``ROUTE_PATTERNS`` — the table of routes the frontend may call.
     (The shell's own ``/public/`` paths are not in that table, so they are the
     router's business alone, in 3.)
  2. a ``ROUTE_PATTERNS`` entry is not a pattern, or its pattern does
     not compile, or carries a flag this checker does not translate — a pattern
     it cannot read is a problem, never a silent skip;
  3. a path the frontend mentions is registered by no route at all;
  4. a route under ``/api/`` that the router registers is matched by no
     ``ROUTE_PATTERNS`` pattern, or a pattern is matched by no path the frontend
     mentions and by no route in ``NO_FRONTEND`` (a pattern nothing reaches);
  5. a route under ``/api/`` is named by no frontend path and by no entry of this
     checker's own ``NO_FRONTEND`` list.

``NO_FRONTEND`` is the only way such a route passes. It is a module-level tuple
of ``(method, route pattern, reason)``, it is printed in the output, and
adding an entry is a decision to record there, not a way to silence a failure.

Path comparison is a comparison of *templates*: a router's ``<int:id>``, ``<x>``
and ``<path:rest>`` and a frontend's ``${enc(id)}`` are both one segment that
takes any value, and a path reaches a route when some concrete instance of it is
dispatched to that route. Which values a hole may take is read from the router,
never guessed — and it is the difference between a call and a gap: where the
routes sharing that shape type the position as a parameter, the hole holds a
parameter value; where they offer only literals, the hole is enumerating them.
So ``/api/tasks/<id>/<action>`` calls release, requeue and cancel, and
``/api/skills/proposals/<id>`` is not the human's own ``…/proposals/human`` beside
it (see ``witnesses``).

It resolves the repository root from its own location, so it judges the tree it
lives in and not the caller's working directory. Standard library only.

Exit code 0 when the two halves agree, 1 otherwise.
"""
from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PANEL = ROOT / "planner_panel"

#: The frontend's files. ``index.html`` is the shell itself: its ``<script src>``
#: and ``<link href>`` values are the ``/public/`` paths.
FRONTEND_GLOBS = ("*.js", "*.html")
#: A literal that begins with one of these is a path the browser can ask for.
FRONTEND_PREFIXES = ("/api/", "/public/")
#: The HTML attributes that carry a path in the shell.
HTML_ATTRIBUTES = re.compile(r"""\b(?:src|href|action)\s*=\s*["']([^"']+)["']""", re.IGNORECASE)

#: Routes the panel serves that no frontend function calls, with the reason the
#: surface is not there. This list is
#: the only way such a route passes the census; it is printed in the output so a
#: reader of the gate sees every known gap rather than a clean sheet.
#:
#: It is empty: no route the panel serves is without a caller. A gap is recorded
#: here with its reason, and it is removed by the change that closes
#: it, which is why this list may not be quietly filled.
NO_FRONTEND = ()

#: A route pattern segment: ``("lit", text)``, ``("any", name)``, ``("int", name)``
#: or ``("rest", name)`` — the router's own four kinds, plus the frontend's.
LITERAL, ANY, INT, REST = "lit", "any", "int", "rest"
PARAMETER = re.compile(r"^<([a-zA-Z_][\w]*|\d+)>$")
INT_PARAMETER = re.compile(r"^<int:([\w]+)>$")
REST_PARAMETER = re.compile(r"^<path:([\w]+)>$")
INTERPOLATION = re.compile(r"\$\{(.*?)\}")
ENCODED = re.compile(r"^enc\((.+)\)$", re.DOTALL)

#: JavaScript regular-expression flags, and the Python ones they become.
FLAGS = {"i": re.IGNORECASE, "m": re.MULTILINE, "s": re.DOTALL}
#: The witnesses a wildcard may take: what the router says a value is, and a token
#: for a position nothing constrains.
DIGIT = "1"
TOKEN = "x"
WITNESS_LIMIT = 256


# --- the paths and the routes -------------------------------------------------


@dataclass(frozen=True)
class FrontPath:
    """One path the frontend mentions, and where it wrote it."""

    raw: str        # what the census compares: /api/tasks/<id>
    literal: str    # it as the frontend writes it: `/api/tasks/${enc(id)}`
    where: str      # planner_panel/public/api.js:205


@dataclass(frozen=True)
class Route:
    """One route the router registers, and where it registered it."""

    method: str
    pattern: str
    where: str


@dataclass(frozen=True)
class RoutePattern:
    """One ``/regex/`` entry of api.js's ROUTE_PATTERNS."""

    source: str            # /^\/api\/board$/ as api.js writes it
    pattern: re.Pattern    # the same pattern, compiled: one that did not compile
                           # is a problem, not an entry
    where: str


@dataclass
class Census:
    """What the reads found, and what they could not read."""

    paths: list[FrontPath] = field(default_factory=list)
    routes: list[Route] = field(default_factory=list)
    patterns: list[RoutePattern] = field(default_factory=list)
    gaps: list[Route] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def segments_of(path: str) -> tuple[tuple[str, str], ...]:
    """A path or a pattern as its segments; empty ones dropped, as the router drops
    them, so ``/tph/`` and ``/tph`` are one path."""
    out: list[tuple[str, str]] = []
    for raw in [s for s in path.split("/") if s]:
        rest = REST_PARAMETER.match(raw)
        integer = INT_PARAMETER.match(raw)
        name = PARAMETER.match(raw)
        if rest is not None:
            out.append((REST, rest.group(1)))
        elif integer is not None:
            out.append((INT, integer.group(1)))
        elif name is not None:
            out.append((ANY, name.group(1)))
        else:
            out.append((LITERAL, raw))
    return tuple(out)


def _overlaps(one: tuple[str, str], other: tuple[str, str]) -> bool:
    """Two placeholders meet; two literals must be equal."""
    if one[0] != LITERAL or other[0] != LITERAL:
        return True
    return one[1] == other[1]


def templates_overlap(one: tuple, other: tuple) -> bool:
    """Can a request that follows one template follow the other?

    Either side may carry ``<path:rest>``, which takes any tail of at least one
    segment — the rule ``Router._match_segments`` applies.
    """
    for template, against in ((one, other), (other, one)):
        for index, (kind, _name) in enumerate(template):
            if kind != REST:
                continue
            # A tail needs at least one segment of its own, as the router needs.
            return (len(against) >= len(template)
                    and all(_overlaps(template[i], against[i]) for i in range(index)))
    if len(one) != len(other):
        return False
    return all(_overlaps(a, b) for a, b in zip(one, other))


def _guides(segments: tuple, routes: list[Route]) -> list[tuple]:
    """The router's own answers to "what values can this position take?"."""
    return [segments_of(route.pattern) for route in routes
            if templates_overlap(segments_of(route.pattern), segments)]


def witnesses(segments: tuple, guides: list[tuple] = (), limit: int = WITNESS_LIMIT) -> list[str]:
    """Concrete paths this template can stand for.

    A wildcard takes the values the router allows at that position, read from the
    routes that share this shape, and one token where nothing constrains it. How
    it is read is the difference between a call and a gap:

      - where the router *types* the position as a parameter — ``<int:id>`` or
        ``<x>`` — the caller's value is a parameter value, so it is a digit or a
        plain name. ``/api/skills/proposals/<id>`` is a read of a proposal, and it
        is not the human's own ``POST /api/skills/proposals/human`` beside it;
      - where the router offers *only literals* at that position, the caller's
        wildcard is enumerating them, so each is a value it can take. That is how
        ``/api/tasks/<id>/<action>`` calls release, requeue and cancel.

    The values the router read come first, so a truncated list still holds the
    informative ones.
    """
    positions: list[list[str]] = []
    for index, (kind, _name) in enumerate(segments):
        if kind == LITERAL:
            positions.append([_name])
            continue
        offered = [guide[index] for guide in guides if index < len(guide)]
        typed = any(g[0] != LITERAL for g in offered)
        values: list[str] = []
        for gkind, gname in offered:
            if gkind != LITERAL and DIGIT not in values:
                values.append(DIGIT)
            elif gkind == LITERAL and not typed and gname not in values:
                values.append(gname)
        fallback = DIGIT if kind in (INT, REST) else TOKEN
        if fallback not in values:
            values.append(fallback)
        positions.append(values)
    out: list[list[str]] = [[]]
    for values in positions:
        if len(out) * len(values) > limit:
            values = values[:1]
        out = [prefix + [value] for prefix in out for value in values]
    return ["/" + "/".join(parts) for parts in out]


def calls(segments: tuple, route: Route, routes: list[Route]) -> bool:
    """Does a path with this shape reach that route, the way the browser would?

    Some concrete instance of the path has to be dispatched to that route, with
    the values its wildcards take read from the router (see ``witnesses``). The
    alternative — "the two shapes overlap" — is too generous: it would let
    ``/api/skills/proposals/<id>`` stand in for ``POST /api/skills/proposals/human``.
    """
    guides = [g for g in _guides(segments, routes)
              if templates_overlap(g, segments_of(route.pattern))]
    return any(route_takes(route, witness) for witness in witnesses(segments, guides))


def route_takes(route: Route, path: str) -> bool:
    """Does the router dispatch that path to that route? The router's own rule:
    a literal must be equal, ``<int:x>`` must be digits, ``<x>`` takes any one
    segment and ``<path:rest>`` any tail."""
    pattern = segments_of(route.pattern)
    parts = segments_of(path)
    for index, (kind, name) in enumerate(pattern):
        if kind == REST:
            return len(parts) >= len(pattern)
        if index >= len(parts):
            return False
        if kind == LITERAL and parts[index][0] != LITERAL:
            return False
        if kind == LITERAL and parts[index][1] != name:
            return False
        if kind == INT and not parts[index][1].isdigit():
            return False
    return len(parts) == len(pattern)


# --- the frontend -------------------------------------------------------------


def interpolated(literal: str) -> str:
    """A path template as its comparison form: ``/api/tasks/${enc(id)}`` →
    ``/api/tasks/<id>``."""
    def one(match: re.Match) -> str:
        inner = match.group(1).strip()
        encoded = ENCODED.match(inner)
        return "<%s>" % (encoded.group(1) if encoded else inner)

    return INTERPOLATION.sub(one, literal)


def _rel(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def frontend_paths(panel: Path = PANEL) -> list[FrontPath]:
    """Every path the frontend mentions, in the order the files are read.

    Comments and regular-expression literals are not paths: the first are
    documentation and the second are ROUTE_PATTERNS' own patterns, so the literals
    are read from a small JavaScript tokeniser rather than by matching text.
    """
    public = panel / "public"
    paths: list[FrontPath] = []
    for pattern in FRONTEND_GLOBS:
        for path in sorted(public.glob(pattern)):
            text = path.read_text(encoding="utf-8")
            for line, literal in (html_literals(text) if path.suffix == ".html"
                                  else string_literals(text)):
                bare = literal.split("?")[0]
                if not bare.startswith(FRONTEND_PREFIXES):
                    continue
                raw = interpolated(bare)
                paths.append(FrontPath(raw, literal, f"{_rel(path)}:{line}"))
    return paths


def html_literals(text: str) -> list[tuple[int, str]]:
    """The shell's own paths: the src/href/action attribute values, by line."""
    out = []
    for line_no, line in enumerate(text.splitlines(), 1):
        for match in HTML_ATTRIBUTES.finditer(line):
            out.append((line_no, match.group(1)))
    return out


def string_literals(text: str) -> list[tuple[int, str]]:
    """(line, literal) for every JavaScript string literal, template literals
    included with their ``${…}`` holes as written."""
    return [(token.line, token.text) for token in js_tokens(text) if token.kind == "string"]


# --- the JavaScript tokeniser ------------------------------------------------


@dataclass(frozen=True)
class Token:
    line: int
    kind: str      # "string", "regex", "word" or "op"
    text: str


#: After these, a ``/`` opens a regular expression; after anything else it divides.
REGEX_PRECEDERS = frozenset("(,=:[!&|?{};+-*%<>~^")
REGEX_KEYWORDS = frozenset((
    "return", "typeof", "instanceof", "in", "of", "new", "delete", "void",
    "case", "do", "else", "yield", "await", "throw",
))


def _opens_regex(previous: tuple[str, str] | None) -> bool:
    if previous is None:
        return True
    kind, text = previous
    if kind == "word":
        return text in REGEX_KEYWORDS
    return text in REGEX_PRECEDERS


def _end_of_regex(text: str, start: int) -> int | None:
    """The index just past a regular expression that starts at ``start``, flags
    included, or None when the ``/`` divides instead."""
    index, end = start + 1, len(text)
    in_class = False
    while index < end:
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == "[":
            in_class = True
        elif char == "]":
            in_class = False
        elif char == "/" and not in_class:
            index += 1
            while index < end and text[index].isalpha():
                index += 1
            return index
        elif char == "\n":
            return None
        index += 1
    return None


def _end_of_string(text: str, start: int) -> tuple[str, int]:
    quote, index, end, out = text[start], start + 1, len(text), []
    while index < end:
        char = text[index]
        if char == "\\" and index + 1 < end:
            out.append(text[index:index + 2])
            index += 2
            continue
        if char == quote:
            return "".join(out), index + 1
        out.append(char)
        index += 1
    return "".join(out), end


def _end_of_template(text: str, start: int) -> tuple[str, int]:
    index, end, out, depth = start + 1, len(text), [], 0
    while index < end:
        char = text[index]
        if depth == 0:
            if char == "\\" and index + 1 < end:
                out.append(text[index:index + 2])
                index += 2
                continue
            if char == "`":
                return "".join(out), index + 1
            if char == "$" and text[index + 1:index + 2] == "{":
                out.append("${")
                depth, index = 1, index + 2
                continue
            out.append(char)
            index += 1
            continue
        # Inside a ${…} hole: count braces, and step over nested literals.
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                out.append("}")
                index += 1
                continue
        elif char in "'\"":
            _, index = _end_of_string(text, index)
            out.append(" ")
            continue
        elif char == "`":
            _, index = _end_of_template(text, index)
            out.append(" ")
            continue
        out.append(char)
        index += 1
    return "".join(out), end


def js_tokens(text: str) -> list[Token]:
    """Every token of a JavaScript source, comments excluded.

    Enough of the language to tell a regular expression from a division and a
    string from a comment; that is all this checker reads, and all it needs.
    """
    tokens: list[Token] = []
    index, end, line = 0, len(text), 1
    previous: tuple[str, str] | None = None
    while index < end:
        char = text[index]
        if char == "\n":
            line += 1
            index += 1
            continue
        if char in " \t\r\f\v":
            index += 1
            continue
        if char == "/" and text[index + 1:index + 2] == "/":
            stop = text.find("\n", index)
            index = end if stop < 0 else stop
            continue
        if char == "/" and text[index + 1:index + 2] == "*":
            stop = text.find("*/", index + 2)
            stop = end if stop < 0 else stop + 2
            line += text.count("\n", index, stop)
            index = stop
            continue
        if char == "/" and _opens_regex(previous):
            stop = _end_of_regex(text, index)
            if stop is not None:
                tokens.append(Token(line, "regex", text[index:stop]))
                index, previous = stop, ("op", ";")
                continue
        if char in "'\"":
            value, stop = _end_of_string(text, index)
            tokens.append(Token(line, "string", value))
            line += text.count("\n", index, stop)
            index, previous = stop, ("op", char)
            continue
        if char == "`":
            value, stop = _end_of_template(text, index)
            tokens.append(Token(line, "string", value))
            line += text.count("\n", index, stop)
            index, previous = stop, ("op", "`")
            continue
        if char.isalpha() or char in "_$":
            stop = index
            while stop < end and (text[stop].isalnum() or text[stop] in "_$"):
                stop += 1
            word = text[index:stop]
            tokens.append(Token(line, "word", word))
            index, previous = stop, ("word", word)
            continue
        tokens.append(Token(line, "op", char))
        previous = ("op", char)
        index += 1
    return tokens


# --- ROUTE_PATTERNS --------------------------------------------------------------


def _route_pattern_entries(tokens: list[Token]) -> list[list[Token]] | None:
    """The token lists of ROUTE_PATTERNS' own entries, or None when api.js has no
    such array."""
    for position, token in enumerate(tokens):
        if token.kind != "word" or token.text != "ROUTE_PATTERNS":
            continue
        rest = tokens[position + 1:position + 3]
        if len(rest) < 2 or rest[0].text != "=" or rest[1].text != "[":
            return None
        depth, entries, current = 0, [], []
        for item in tokens[position + 2:]:
            if item.kind == "op" and item.text == "[":
                depth += 1
                continue
            if item.kind == "op" and item.text == "]":
                depth -= 1
                if depth == 0:
                    if current:
                        entries.append(current)
                    return entries
                continue
            if depth == 1 and item.kind == "op" and item.text == ",":
                entries.append(current)
                current = []
                continue
            current.append(item)
        return None
    return None


def _split_regex(source: str) -> tuple[str, str] | None:
    """A JavaScript regex literal as ``(body, flags)``, or None when the closing
    delimiter is missing — which is a problem, never a silent skip."""
    stop = _end_of_regex(source, 0)
    if stop is None or stop < 2:
        return None
    index = stop - 1
    while index > 0 and source[index].isalpha():
        index -= 1
    if source[index] != "/":
        return None
    return source[1:index], source[index + 1:stop]


def route_patterns(panel: Path = PANEL) -> tuple[list[RoutePattern], list[str]]:
    """api.js's ROUTE_PATTERNS, compiled, and the problems in reading it.

    A JavaScript pattern becomes a Python one by dropping the two ``/`` and
    unescaping ``\\/``; what is left is Python's own dialect, ``\\d`` and
    ``($|…)`` included. A pattern that does not compile is a problem — a table
    this checker could not read is not a table that passed.
    """
    problems: list[str] = []
    api_js = panel / "public" / "api.js"
    where = _rel(api_js)
    if not api_js.is_file():
        return [], [f"{where}: is missing — the frontend's ROUTE_PATTERNS table is there"]
    entries = _route_pattern_entries(js_tokens(api_js.read_text(encoding="utf-8")))
    if entries is None:
        return [], [f"{where}: has no ROUTE_PATTERNS = [ ... ] array to read"]
    patterns: list[RoutePattern] = []
    for entry in entries:
        line = entry[0].line if entry else 0
        spot = f"{where}:{line}"
        if len(entry) != 1 or entry[0].kind != "regex":
            problems.append(f"{spot}: a ROUTE_PATTERNS entry is not a /regex/ pattern")
            continue
        source = entry[0].text
        split = _split_regex(source)
        if split is None:
            problems.append(f"{spot}: the ROUTE_PATTERNS pattern {source!r} has no closing '/'")
            continue
        body, flags = split
        unknown = sorted(set(flags) - set(FLAGS))
        if unknown:
            problems.append(
                f"{spot}: the ROUTE_PATTERNS pattern {source!r} carries flags "
                f"{''.join(unknown)!r} this checker does not translate")
            continue
        try:
            compiled = re.compile(body.replace("\\/", "/"), FLAGS.get(flags, 0))
        except re.error as error:
            problems.append(f"{spot}: the ROUTE_PATTERNS pattern {source!r} does not compile: {error}")
            continue
        patterns.append(RoutePattern(source, compiled, spot))
    return patterns, problems


def pattern_matches(entry: RoutePattern, path: str, routes: list[Route] = ()) -> bool:
    """Does that entry of the frontend's table name that path?"""
    segments = segments_of(path)
    guides = _guides(segments, list(routes))
    return any(entry.pattern.search(witness) for witness in witnesses(segments, guides))


def pattern_for(path: str, patterns: list[RoutePattern], routes: list[Route] = ()) -> str | None:
    """The first pattern of the table that names that path, as api.js writes it,
    or None."""
    bare = path.split("?")[0]
    for entry in patterns:
        if pattern_matches(entry, bare, routes):
            return entry.source
    return None


# --- the router ---------------------------------------------------------------


def _module_constants(tree: ast.Module) -> dict:
    """The module's own `NAME = <literal>` values: PREFIX, METHODS, HUMAN_ACTIONS."""
    out: dict = {}
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)):
            try:
                out[node.targets[0].id] = ast.literal_eval(node.value)
            except (ValueError, SyntaxError):
                continue
    return out


def _as_text(node: ast.AST, scope: dict) -> str | None:
    """The string an argument stands for: a literal, a name the module or the
    enclosing loop binds, an f-string over them, or ``PREFIX + "/<path:rest>"``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        value = scope.get(node.id)
        return value if isinstance(value, str) else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _as_text(node.left, scope), _as_text(node.right, scope)
        return None if left is None or right is None else left + right
    if isinstance(node, ast.JoinedStr):
        out = []
        for piece in node.values:
            if isinstance(piece, ast.Constant) and isinstance(piece.value, str):
                out.append(piece.value)
            else:
                name = getattr(piece.value, "id", None)
                value = scope.get(name) if name else None
                if value is None:
                    return None
                out.append(str(value))
        return "".join(out)
    return None


def _is_router_add(node: ast.AST) -> bool:
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add" and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "router")


def _registrations(node: ast.AST, scope: dict) -> list[tuple[ast.AST, dict]]:
    """The `router.add(...)` calls under a node, each bound to the loop variables
    that made it: `for action in HUMAN_ACTIONS` and `for method in METHODS` each
    register several routes, and the pattern says so only through the loop."""
    found: list[tuple[ast.AST, dict]] = []
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.For, ast.AsyncFor)):
            values = None
            if isinstance(child.iter, ast.Name):
                candidate = scope.get(child.iter.id)
                values = candidate if isinstance(candidate, (tuple, list)) else None
            elif isinstance(child.iter, (ast.Tuple, ast.List)):
                try:
                    values = ast.literal_eval(child.iter)
                except (ValueError, SyntaxError):
                    values = None
            if values and isinstance(child.target, ast.Name):
                for value in values:
                    inner = dict(scope)
                    inner[child.target.id] = value
                    found += _registrations(child, inner)
            else:
                found += _registrations(child, scope)
        elif _is_router_add(child):
            found.append((child, scope))
        else:
            found += _registrations(child, scope)
    return found


def router_routes(panel: Path = PANEL) -> tuple[list[Route], list[str]]:
    """Every route registered under planner_panel/, and the problems in reading them.

    ``router.add(method, pattern, handler)`` in any spelling the router's own
    modules use: a literal, a module constant (``PREFIX``), a concatenation, an
    f-string, and a loop over either. A registration whose method or pattern this
    checker cannot read is a route the census cannot see, so it is a problem.
    """
    problems: list[str] = []
    routes: list[Route] = []
    for path in sorted(panel.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = _rel(path)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError as error:
            problems.append(f"{rel}: cannot be parsed: {error}")
            continue
        scope = _module_constants(tree)
        for call, inner in _registrations(tree, scope):
            where = f"{rel}:{call.lineno}"
            if len(call.args) < 2:
                problems.append(f"{where}: a router.add without a method and a pattern")
                continue
            method = _as_text(call.args[0], inner)
            pattern = _as_text(call.args[1], inner)
            if method is None or pattern is None:
                problems.append(
                    f"{where}: a router.add whose method or pattern this checker "
                    f"cannot read — a route the census cannot see is a gap")
                continue
            routes.append(Route(method.upper(), pattern, where))
    return routes, problems


# --- the census and the ways the halves drift ---------------------------------


def is_gap(route: Route) -> bool:
    """Is this route one of the recorded gaps?"""
    return (route.method, route.pattern) in {(m, p) for m, p, _r in NO_FRONTEND}


def mentioned(route: Route, paths: list[FrontPath], routes: list[Route]) -> bool:
    """Does any path the frontend mentions reach that route?"""
    return any(calls(segments_of(path.raw), route, routes) for path in paths)


def gap_routes(panel: Path = PANEL) -> list[Route]:
    """The routes under /api/ the panel serves and no frontend function calls."""
    paths = frontend_paths(panel)
    routes, _problems = router_routes(panel)
    return [route for route in routes
            if route.pattern.startswith("/api/") and not mentioned(route, paths, routes)]


def census(panel: Path = PANEL) -> Census:
    """The reads, once."""
    found = Census()
    found.paths = frontend_paths(panel)
    found.routes, found.problems = router_routes(panel)
    found.patterns, more = route_patterns(panel)
    found.problems += more
    found.gaps = [route for route in found.routes
                  if route.pattern.startswith("/api/")
                  and not mentioned(route, found.paths, found.routes)]
    return found


def drift(found: Census) -> list[str]:
    """The ways the frontend and the router can drift, one line each."""
    problems = list(found.problems)
    if not found.paths:
        problems.append("planner_panel/public/: no frontend file to read")
    if not found.routes:
        problems.append("planner_panel/: no route registered")

    # 1. a path the frontend can call is named by no ROUTE_PATTERNS pattern.
    for path in found.paths:
        if not path.raw.startswith("/api/"):
            continue  # /public/ is the shell's, and the table does not name it
        if pattern_for(path.raw, found.patterns, found.routes) is None:
            problems.append(
                f"{path.where}: the frontend mentions {path.literal!r} and no "
                f"ROUTE_PATTERNS pattern names it — add the pattern")

    # 3. a path the frontend can call is registered by no route.
    for path in found.paths:
        segments = segments_of(path.raw)
        if not any(any(route_takes(route, witness)
                       for witness in witnesses(segments, _guides(segments, found.routes)))
                   for route in found.routes):
            problems.append(
                f"{path.where}: the frontend mentions {path.literal!r} and no route "
                f"under planner_panel/ registers it")

    # 4. a served route no pattern names, and a pattern nothing reaches.
    for route in found.routes:
        if not route.pattern.startswith("/api/") or is_gap(route):
            continue
        if pattern_for(route.pattern, found.patterns, found.routes) is None:
            problems.append(
                f"{route.where}: the router registers {route.method} "
                f"{route.pattern} and no ROUTE_PATTERNS pattern names it")
    for entry in found.patterns:
        if (any(pattern_matches(entry, path.raw, found.routes) for path in found.paths)
                or any(pattern_matches(entry, route.pattern, found.routes)
                       for route in found.gaps)):
            continue
        problems.append(
            f"{entry.where}: the ROUTE_PATTERNS pattern {entry.source!r} matches no path "
            f"the frontend mentions and no route in NO_FRONTEND")

    # 5. a served route no frontend function calls and the gap list does not name.
    for route in found.gaps:
        if is_gap(route):
            continue
        problems.append(
            f"{route.where}: the router registers {route.method} {route.pattern}, "
            f"which no frontend function calls and NO_FRONTEND does not name it — "
            f"name it in NO_FRONTEND with the reason, or call it from "
            f"a view")
    return problems


def gap_lines() -> list[str]:
    """The gap list, printed, so the gate's output carries every known gap."""
    lines = ["NO_FRONTEND — routes under /api/ the panel serves and no frontend "
             "function calls:"]
    for method, pattern, reason in NO_FRONTEND:
        lines.append(f"  {method:<5} {pattern:<38} {reason}")
    if not NO_FRONTEND:
        lines.append("  (none)")
    return lines


def main() -> int:
    found = census()
    problems = drift(found)

    print(f"frontend paths : {len(found.paths)}")
    print(f"router routes  : {len(found.routes)}")
    print(f"route patterns : {len(found.patterns)}")
    print(f"gaps           : {len(NO_FRONTEND)}")

    if problems:
        print()
        for problem in problems:
            print(f"FAIL  {problem}")
        print(f"\n{len(problems)} problem(s) — check_frontend_routes FAILED")
    else:
        print("\nfrontend and router agree: OK")
    print()
    for line in gap_lines():
        print(line)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
