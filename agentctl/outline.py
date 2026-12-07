"""agentctl/outline.py — the Project Outline.

The Planner cannot see a single path of a Target Project, and yet it must name
the paths each Worker owns. The Worker side already has a deterministic
repository map (``agentctl/repomap.py``); this is the Planner's own, richer
view of one commit's structure — and it holds **no file body**.

An outline is a pure function of a tree at one commit: every path and its byte
size, the module-level names of each source file (reusing the repository map's
own extraction), the test layout (test directories and the files that say how
the tests run), each manifest's name, script names and dependency names, and
the HTTP routes fixed line patterns find. ``.gitignore`` and ``.plannerignore``
are applied — directory patterns, negation and comments included — and
``.git/`` and the exchange directory are never named. Over ``OUTLINE_LIMIT``
files the outline sets ``truncated`` and keeps the shallowest paths.

Three rules shape it:

- it is rendered by the **builder** from its own export of a commit, never by
  TPH: a model that asks for an outline gains a fact and no capability;
- it is **computed without a model and without a network**, so it can call
  none of them, and the standard library is all it uses;
- it **names structure, never a body**. Manifests are parsed for the names
  they declare; nothing here returns a line of source.

Everything here reads a tree and returns data: no state, no clock, no write.
``render`` is cached by ``agentctl/outline_refresh.py``, which also serves it.
"""

# debug: exempt — pure function

from __future__ import annotations

import fnmatch
import json
import re
import tomllib
from pathlib import Path

from . import repomap

#: The most files one outline names. Past it the outline is truncated to the
#: shallowest paths and says so; the text form applies ANSWER_LIMIT to bytes.
OUTLINE_LIMIT = 2000
#: The most bytes ``text`` returns, the trailer included. The Planner reads one
#: subtree at a time and the answer is bounded like every other Planner answer.
ANSWER_LIMIT = 16384

#: The files a manifest may be, and the source suffixes route patterns read.
MANIFESTS = ("package.json", "pyproject.toml", "requirements.txt", "go.mod")
SOURCE_SUFFIXES = (".py", ".js", ".ts", ".jsx", ".tsx", ".go", ".java")

#: A registration line, at whatever indentation the file uses. The patterns
#: are fixed on purpose: a route this module cannot see is absent, never
#: guessed at. A registration that names no method — a Flask ``route``, a Go
#: ``HandleFunc`` — is ``ANY``, because that is what the line really means.
_DECORATOR = re.compile(
    r"""^\s*@[\w.]+\.(get|post|put|patch|delete|options|head|route)\("""
    r"""\s*["']([^"']+)["']""")
_EXPRESS = re.compile(
    r"""^\s*[\w.]+\.(get|post|put|patch|delete|options|head|all)\("""
    r"""\s*["']([^"']+)["']""")
_GO = re.compile(r"""^\s*[\w.]*HandleFunc\(\s*["']([^"']+)["']""")
_METHODS = re.compile(r"methods\s*=\s*\[([^\]]*)\]")
_METHOD_WORD = re.compile(r"""["']([A-Za-z]+)["']""")

_IGNORE_NAMES = (".gitignore", ".plannerignore")
_ALWAYS_IGNORED = (".git", ".tomsquad")


# --- the ignore files ---------------------------------------------------------


def ignored(root, commit_files=()):
    """A predicate: is ``path`` absent from the outline this tree renders?

    ``root`` is the exported tree; ``.gitignore`` is read first and
    ``.plannerignore`` after it, so the Planner's own file wins where the two
    disagree. A blank line and a ``#`` comment are skipped; ``!`` negates; a
    trailing ``/`` makes a pattern directory-only; a pattern with a ``/`` is
    anchored to the root, one without matches a component at any depth.

    ``commit_files`` is the commit's own paths. Its directory prefixes tell a
    pattern that names a directory apart from one that names a file — needed
    because this predicate is asked about one path at a time and a directory
    pattern must not fire on an unrelated file of the same name.

    ``.git/`` and the reserved exchange directory are ignored
    whatever the files say.
    """
    rules = _ignore_rules(Path(root))
    directories = _directories(commit_files)

    def predicate(path) -> bool:
        name = _normalise(path)
        if not name:
            return False
        parts = name.split("/")
        if any(part in _ALWAYS_IGNORED for part in parts):
            return True
        state = False
        for negated, pattern in rules:
            if _pattern_matches(pattern, name, directories):
                state = not negated
        return state

    return predicate


def _ignore_rules(root: Path) -> list:
    """``(negated, pattern)`` for every rule of both ignore files, in order."""
    rules: list = []
    for name in _IGNORE_NAMES:
        try:
            text = (root / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            negated = line.startswith("!")
            if negated:
                line = line[1:].strip()
            if line:
                rules.append((negated, line))
    return rules


def _directories(commit_files) -> set:
    """Every directory a commit's own paths imply."""
    found: set = set()
    for entry in commit_files or ():
        name = _normalise(entry)
        parts = name.split("/")
        for end in range(1, len(parts)):
            found.add("/".join(parts[:end]))
    return found


def _pattern_matches(pattern: str, name: str, directories: set) -> bool:
    """Whether one ignore rule matches one path (or one of its directories)."""
    directory_only = pattern.endswith("/")
    core = pattern[:-1] if directory_only else pattern
    if not core:
        return False
    anchored = "/" in core
    parts = name.split("/")
    candidates = ["/".join(parts[:end]) for end in range(1, len(parts) + 1)]
    if directory_only:
        candidates = [candidate for candidate in candidates
                      if candidate in directories]
    for candidate in candidates:
        if anchored:
            matched = fnmatch.fnmatchcase(candidate, core)
        else:
            matched = fnmatch.fnmatchcase(candidate.rsplit("/", 1)[-1], core)
        if matched:
            return True
    return False


def _normalise(path) -> str:
    """A path as this module talks about it: posix, relative, no leading ``./``."""
    name = str(path).replace("\\", "/")
    while name.startswith("./"):
        name = name[2:]
    return name.strip("/")


# --- the outline --------------------------------------------------------------


def render(root, *, commit: str, limit=OUTLINE_LIMIT) -> dict:
    """The outline of one tree at ``commit`` — pure, deterministic, capped.

    ``root`` is a tree the builder exported from a commit
    (``Checkout.export_tree``), so it holds that commit's tracked files and no
    ``.git``; this reads it as it is, applies both ignore files and returns the
    contract's shape. Over ``limit`` files it sets ``truncated`` and keeps the
    shallowest paths first, so the Planner always sees a project's top before a
    deep corner of it.

    Two calls on the same tree are equal, and no key carries a file body.
    """
    root = Path(root)
    tracked = _walk(root)
    excluded = ignored(root, tracked)
    named = sorted(path for path in tracked if not excluded(path))

    truncated = False
    if limit is not None and len(named) > limit:
        truncated = True
        named = sorted(sorted(named, key=lambda path: (path.count("/"), path))[:limit])

    return {
        "commit": str(commit),
        "files": [{"path": path, "bytes": _size_of(root, path)}
                  for path in named],
        "names": _names(root, named),
        "tests": _tests(root, named),
        "manifests": _manifests(root, named),
        "routes": _routes(root, named),
        "truncated": truncated,
    }


def _walk(root: Path) -> list:
    """Every regular file of the tree, as its relative posix path, sorted."""
    if not root.is_dir():
        return []
    found = [path.relative_to(root).as_posix()
             for path in root.rglob("*")
             if not path.is_symlink() and path.is_file()]
    return sorted(found)


def _size_of(root: Path, name: str) -> int:
    try:
        return (root / name).stat().st_size
    except OSError:
        return 0


def _names(root: Path, named) -> dict:
    """One entry per source file that declares a top-level name.

    The extraction is the repository map's own (``repomap._symbols``): a
    Python file's module-level ``class`` and ``def`` nodes with their
    signatures, and the fixed patterns for the source a Target Project is
    likely to hold. A file with no name has no entry, so the outline stays
    compact.
    """
    found: dict = {}
    for path in named:
        symbols = repomap._symbols(root / path, path)
        if symbols:
            found[path] = symbols
    return found


def _tests(root: Path, named) -> dict:
    """The test directories and the files that say how the tests run."""
    dirs = sorted({str(Path(path).parent).replace("\\", "/")
                   for path in named if _is_test_file(path)})
    runners = sorted(path for path in named if _is_runner_file(root, path))
    return {"dirs": dirs, "runner_files": runners}


def _is_test_file(path: str) -> bool:
    """Whether one path is, by its own name or directory, a test."""
    name = path.rsplit("/", 1)[-1]
    if name.startswith("test_") and name.endswith(".py"):
        return True
    if name.endswith("_test.py") or name.endswith("_test.go"):
        return True
    if name == "conftest.py":
        return True
    for suffix in (".js", ".ts", ".jsx", ".tsx", ".mjs", ".cjs"):
        if name.endswith(suffix):
            base = name[: -len(suffix)]
            if base.endswith(".test") or base.endswith(".spec"):
                return True
    parts = path.split("/")[:-1]
    if "__tests__" in parts or any(part in ("tests", "test") for part in parts):
        return True
    return False


def _is_runner_file(root: Path, path: str) -> bool:
    """Whether one path is a runner's configuration or a manifest that runs tests."""
    name = path.rsplit("/", 1)[-1]
    if name == "pytest.ini":
        return True
    if name == "pyproject.toml":
        return "[tool.pytest" in _read(root, path)
    if name == "setup.cfg":
        return "[tool:pytest]" in _read(root, path)
    if name == "tox.ini":
        return "[pytest]" in _read(root, path)
    if name.startswith("jest.config."):
        return True
    if name == "go.mod":
        return True  # Go's own layout: ``go test`` needs nothing else
    if name == "package.json":
        scripts = _json(root, path).get("scripts")
        return isinstance(scripts, dict) and isinstance(scripts.get("test"), str)
    return False


def _manifests(root: Path, named) -> list:
    """Each manifest: its path, its own name, its script names, its dependency
    names — and nothing else, ever."""
    found: list = []
    for path in named:
        name = path.rsplit("/", 1)[-1]
        if name not in MANIFESTS:
            continue
        if name == "package.json":
            data = _json(root, path)
            dependencies = (_keys(data.get("dependencies"))
                            + _keys(data.get("devDependencies")))
            declared = data.get("name")
            found.append({
                "path": path,
                "name": declared if isinstance(declared, str) else None,
                "scripts": sorted(_keys(data.get("scripts"))),
                "dependencies": sorted(set(dependencies)),
            })
        elif name == "pyproject.toml":
            found.append({"path": path, **_pyproject(root, path)})
        elif name == "requirements.txt":
            found.append({"path": path, "name": None, "scripts": [],
                          "dependencies": sorted(_requirements(root, path))})
        elif name == "go.mod":
            module, dependencies = _go_mod(root, path)
            found.append({"path": path, "name": module, "scripts": [],
                          "dependencies": sorted(dependencies)})
    return found


def _pyproject(root: Path, path: str) -> dict:
    """A ``pyproject.toml``'s name, script names and dependency names."""
    data = _toml(root, path)
    project = data.get("project") if isinstance(data.get("project"), dict) else {}
    tool = data.get("tool") if isinstance(data.get("tool"), dict) else {}
    poetry = tool.get("poetry") if isinstance(tool.get("poetry"), dict) else {}

    scripts: set = set()
    for block in (project.get("scripts"), poetry.get("scripts")):
        if isinstance(block, dict):
            scripts |= set(block)

    dependencies: set = set()
    for entry in project.get("dependencies") or ():
        name = _requirement_name(entry)
        if name:
            dependencies.add(name)
    optional = project.get("optional-dependencies")
    if isinstance(optional, dict):
        for entries in optional.values():
            for entry in entries or ():
                name = _requirement_name(entry)
                if name:
                    dependencies.add(name)
    poetry_deps = poetry.get("dependencies")
    if isinstance(poetry_deps, dict):
        for key in poetry_deps:
            if key.lower() != "python":
                dependencies.add(str(key))

    declared = project.get("name") or poetry.get("name")
    return {"name": declared if isinstance(declared, str) else None,
            "scripts": sorted(scripts), "dependencies": sorted(dependencies)}


def _requirements(root: Path, path: str) -> set:
    """The dependency names a ``requirements.txt`` names."""
    found: set = set()
    for line in _read(root, path).splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        name = _requirement_name(line)
        if name:
            found.add(name)
    return found


def _go_mod(root: Path, path: str) -> tuple:
    """A ``go.mod``'s module path and the module paths it requires."""
    module = None
    dependencies: set = set()
    in_require = False
    for line in _read(root, path).splitlines():
        stripped = line.strip()
        if stripped.startswith("module "):
            module = stripped.split(None, 1)[1].strip()
        elif stripped.startswith("require ("):
            in_require = True
        elif in_require and stripped == ")":
            in_require = False
        elif stripped.startswith("require "):
            parts = stripped.split()
            if len(parts) >= 2:
                dependencies.add(parts[1])
        elif in_require and stripped:
            parts = stripped.split()
            if parts:
                dependencies.add(parts[0])
    return module, dependencies


def _requirement_name(entry) -> str | None:
    """The package name at the head of a requirement line, without its version."""
    if not isinstance(entry, str):
        return None
    name = re.split(r"[\[<>=!~;,\s]", entry.strip(), maxsplit=1)[0]
    return name or None


def _keys(value) -> list:
    return list(value) if isinstance(value, dict) else []


def _read(root: Path, path: str) -> str:
    try:
        return (root / path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _json(root: Path, path: str) -> dict:
    try:
        data = json.loads(_read(root, path))
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _toml(root: Path, path: str) -> dict:
    try:
        data = tomllib.loads(_read(root, path))
    except (tomllib.TOMLDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _routes(root: Path, named) -> list:
    """Every route the fixed line patterns find, sorted by path and method."""
    found: set = set()
    for path in named:
        if not path.lower().endswith(SOURCE_SUFFIXES):
            continue
        for line in _read(root, path).splitlines():
            hit = _route_from_line(line)
            if hit:
                found.add((hit[0], hit[1], path))
    return [{"method": method, "path": route, "file": path}
            for method, route, path in sorted(found,
                                              key=lambda item: (item[1], item[0], item[2]))]


def _route_from_line(line: str):
    """``(method, route)`` when one line registers a route, else ``None``."""
    match = _DECORATOR.match(line)
    if match:
        verb, route = match.group(1).lower(), match.group(2)
        if verb != "route":
            return verb.upper(), route
        found = _METHODS.search(line)
        if not found:
            return "ANY", route
        words = _METHOD_WORD.findall(found.group(1))
        return (words[0].upper() if words else "ANY"), route

    match = _GO.match(line)
    if match:
        return "ANY", match.group(1)

    match = _EXPRESS.match(line)
    if match:
        verb, route = match.group(1).lower(), match.group(2)
        return ("ANY" if verb == "all" else verb.upper()), route

    return None


# --- the text form ------------------------------------------------------------


def text(outline: dict, path_prefix=None, limit=ANSWER_LIMIT) -> str:
    """The outline as the Planner reads it — one subtree at a time, capped.

    ``path_prefix`` narrows every section to one subtree (``src/`` reads
    ``src/`` and what is under it, and nothing else); with no prefix the whole
    outline is rendered. The answer is capped at ``limit`` bytes and a trailer
    names how many lines were left out, so a Planner that asked too broadly is
    told so instead of reading a text that silently stops.
    """
    prefix = _normalise(path_prefix) if path_prefix else None
    return _capped(_lines(outline, prefix), limit)


def _lines(outline: dict, prefix: str | None) -> list:
    """The text's lines, in a fixed order, already narrowed to ``prefix``."""
    lines = [f"commit: {outline['commit']}"]
    files = [entry for entry in outline["files"]
             if _under(entry["path"], prefix)]
    header = f"files: {len(files)}"
    if outline["truncated"]:
        header += " (truncated)"
    lines.append(header)
    for entry in files:
        lines.append(f"{entry['path']} ({entry['bytes']} B)")
        for symbol in outline["names"].get(entry["path"], ()):
            lines.append(f"    {symbol}")

    tests = outline["tests"]
    dirs = [directory for directory in tests["dirs"] if _under(directory, prefix)]
    runners = [path for path in tests["runner_files"] if _under(path, prefix)]
    if dirs or runners:
        lines.append("tests:")
        if dirs:
            lines.append("  dirs: " + ", ".join(dirs))
        if runners:
            lines.append("  runner_files: " + ", ".join(runners))

    manifests = [manifest for manifest in outline["manifests"]
                 if _under(manifest["path"], prefix)]
    if manifests:
        lines.append("manifests:")
        for manifest in manifests:
            lines.append(
                f"  {manifest['path']} name={manifest['name']} "
                f"scripts={','.join(manifest['scripts'])} "
                f"dependencies={','.join(manifest['dependencies'])}")

    routes = [route for route in outline["routes"] if _under(route["file"], prefix)]
    if routes:
        lines.append("routes:")
        for route in routes:
            lines.append(f"  {route['method']} {route['path']} -> {route['file']}")
    return lines


def _under(path: str, prefix: str | None) -> bool:
    if prefix is None:
        return True
    return path == prefix or path.startswith(f"{prefix}/")


def _capped(lines: list, limit: int) -> str:
    """Join ``lines``, dropping whole lines from the end until it fits, with a
    trailer that says how many were dropped."""
    whole = "\n".join(lines)
    if _size(whole) <= limit:
        return whole
    for cut in range(1, len(lines) + 1):
        trailer = f"[... {cut} more line(s) not shown ...]"
        body = "\n".join([*lines[: len(lines) - cut], trailer])
        if _size(body) <= limit:
            return body
    return f"[... {len(lines)} more line(s) not shown ...]"


def _size(text: str) -> int:
    return len(text.encode("utf-8", "replace"))
