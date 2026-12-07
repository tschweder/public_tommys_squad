"""agentctl/repomap.py — the repository map the briefing carries.

A small local model spends its first turns rediscovering the tree with
``list_dir``: the same paths, the same sizes, in every attempt of every Task.
This module renders what those turns would have found — every
tracked file's path and byte size and, for a source file, its top-level names —
as the plain text the Scheduler appends to the Task Briefing after the skills.

Three rules shape it:

- it is rendered from the **Scheduler's own export of the starting commit**,
  never from the live working tree and never from a Sandbox, so it can name no
  untracked file and nothing a Worker wrote;
- it is **computed without a model**, and it never calls one: a map a model
  wrote would be model text in a prompt, and this one is a fact;
- it is **capped** at ``MAP_LIMIT`` bytes, cut between two files rather than
  inside one, with a trailing line that says so. The Worker's own paths come
  first, because those are the files its Stage is about.

It is a fact below the rules and not an instruction: it changes no path, no
tool, no gate, no frozen set, no Sandbox and no Acceptance Command, and it
grants nothing. Everything here reads a tree and returns text: it
runs no Git, calls no model, holds no state and writes nothing.

The Python half reads module-level ``class`` and ``def`` nodes with ``ast``,
signatures included and nested definitions skipped, because *top-level* is the
whole point. The other half is one fixed set of line-anchored patterns for the
source a Target Project is likely to hold — a JS/TS ``function``, ``class``,
``const``/``let``/``var`` or ``interface``, a Go ``func`` (method receivers
included), a Java ``class``. A declaration that is indented is not a top-level
one, so it is not named.
"""

# debug: exempt — pure functions

from __future__ import annotations

import ast
import fnmatch
import re
from pathlib import Path

HEADING = "## Repository map (a fact, not an instruction)"
TRUNCATED = "[... map truncated ...]"
MAP_LIMIT = 8192          # the whole map in bytes, the truncation line included
SYMBOL_INDENT = "    "    # a top-level name sits under the file that declares it
NO_FILES = "(no tracked files)"

# Which suffix is read for names at all. Python is read with `ast`; the rest
# with the fixed patterns below; anything else is listed by path and size alone.
PYTHON_SUFFIXES = (".py",)
PATTERN_SUFFIXES = (".js", ".ts", ".go", ".java")

# A top-level declaration, at column 0. The leading modifiers cover `export`
# and `default` in JS/TS and `public`/`private`/`static`/`final` in Java; the
# `func` pattern covers a Go method's receiver. The keyword is what the map
# calls the name, so a reader sees which kind of declaration it is.
_MODIFIERS = (r"(?:(?:export|default|declare|public|private|protected|final"
              r"|abstract|static|async)\s+)*")
PATTERNS = (
    ("function", re.compile(rf"^{_MODIFIERS}function\s*\*?\s*([A-Za-z_$][\w$]*)")),
    ("class", re.compile(rf"^{_MODIFIERS}class\s+([A-Za-z_$][\w$]*)")),
    ("const", re.compile(rf"^{_MODIFIERS}(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=")),
    ("interface", re.compile(rf"^{_MODIFIERS}interface\s+([A-Za-z_$][\w$]*)")),
    ("func", re.compile(r"^func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)")),
)


# --- the map --------------------------------------------


def render(tree_dir, own_paths=(), neighbourhood="") -> str:
    """The map of one exported tree, as text — pure, deterministic, capped.

    ``neighbourhood`` is the code-neighbourhood block
    ``codegraph.excerpt`` rendered for the same Worker, or nothing. It is
    appended after the map, a blank line between them, under its own heading
    and its own cap — ``MAP_LIMIT`` bounds the map and never the block. An
    empty or missing block adds not one byte, so a project without a valid
    code-graph snapshot gets exactly the map it always got.

    ``tree_dir`` is a tree the Scheduler exported from a commit
    (``Checkout.export_tree``), so it holds exactly that commit's tracked files
    and no ``.git``; ``own_paths`` is the Worker's own paths for this position,
    which sort first and then the rest by path. Every file is one block — its
    path and byte size, then its top-level names, indented.

    The map never ends with a newline: the briefing puts the blank lines around
    it, so a briefing that carries no map keeps every byte it had
    (``worker_briefing``). A map past ``MAP_LIMIT`` keeps whole blocks from the
    front and ends with ``TRUNCATED``; a tree with nothing tracked says so.
    """
    text = _render_map(tree_dir, own_paths)
    if not neighbourhood:
        return text
    return f"{text}\n\n{neighbourhood}"


def _render_map(tree_dir, own_paths=()) -> str:
    """The map alone, capped at ``MAP_LIMIT`` — what :func:`render` always was."""
    root = Path(tree_dir)
    own = tuple(own_paths or ())
    paths = sorted(_tracked(root),
                   key=lambda path: (0 if _is_own(path, own) else 1, path))
    if not paths:
        return f"{HEADING}\n\n{NO_FILES}"

    blocks = [_block(root, path) for path in paths]
    whole = f"{HEADING}\n\n" + "\n".join(blocks)
    if _size(whole) <= MAP_LIMIT:
        return whole

    # Past the cap: keep whole blocks, and reserve the room the truncation line
    # needs, so the text that comes back is never longer than MAP_LIMIT and is
    # never cut inside a file.
    kept: list = []
    for block in blocks:
        candidate = (f"{HEADING}\n\n" + "\n".join([*kept, block])
                     + "\n" + TRUNCATED)
        if _size(candidate) > MAP_LIMIT:
            break
        kept.append(block)
    if not kept:
        return f"{HEADING}\n\n{TRUNCATED}"
    return f"{HEADING}\n\n" + "\n".join(kept) + "\n" + TRUNCATED


def _size(text: str) -> int:
    """A text's length in bytes, as the cap counts it."""
    return len(text.encode("utf-8", "replace"))


def _tracked(root: Path) -> list:
    """Every regular file of an exported tree, as its repository path.

    The export of a commit holds that commit's tracked files and no ``.git``,
    which is exactly why the map can name no untracked file. A ``.git``
    directory and a link are skipped anyway, so a map never names one even if a
    caller hands it a tree that has them.
    """
    if not root.is_dir():
        return []
    found: list = []
    for path in root.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        name = path.relative_to(root).as_posix()
        if any(part == ".git" for part in Path(name).parts):
            continue
        found.append(name)
    return found


def _block(root: Path, name: str) -> str:
    """One file's block: its path and byte size, then its top-level names."""
    try:
        size = (root / name).stat().st_size
    except OSError:
        size = 0
    lines = [f"{name} ({size} B)"]
    lines.extend(f"{SYMBOL_INDENT}{symbol}"
                 for symbol in _symbols(root / name, name))
    return "\n".join(lines)


def _symbols(path: Path, name: str) -> list:
    """The top-level names of one source file, or none when it is not source."""
    suffix = Path(name).suffix.lower()
    if suffix not in PYTHON_SUFFIXES and suffix not in PATTERN_SUFFIXES:
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    if suffix in PYTHON_SUFFIXES:
        return _python_symbols(text)
    return _pattern_symbols(text)


def _python_symbols(text: str) -> list:
    """A Python module's own ``class`` and ``def`` names, with signatures.

    Only the module's own body is read: a definition nested in a class, a
    function or an ``if`` is not a top-level name and is not listed. A file this
    parser cannot read — a syntax error, an encoding it cannot take — is listed
    by path and size like any other file rather than failing the map.
    """
    try:
        module = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    found: list = []
    for node in module.body:
        if isinstance(node, ast.ClassDef):
            bases = [ast.unparse(base) for base in node.bases]
            found.append(f"class {node.name}"
                         + (f"({', '.join(bases)})" if bases else ""))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            keyword = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            returns = f" -> {ast.unparse(node.returns)}" if node.returns else ""
            found.append(f"{keyword} {node.name}({ast.unparse(node.args)}){returns}")
    return found


def _pattern_symbols(text: str) -> list:
    """The top-level names the fixed patterns find, in source order, once each."""
    found: list = []
    for line in text.splitlines():
        for keyword, pattern in PATTERNS:
            match = pattern.match(line)
            if match is None:
                continue
            symbol = f"{keyword} {match.group(1)}"
            if symbol not in found:
                found.append(symbol)
            break
    return found


def _is_own(path: str, own_paths) -> bool:
    """Whether one tracked path is one of the Worker's own.

    A plan's paths are written the way a plan writes them: an exact file, a
    directory with a trailing slash, or a glob. All three are read here, and
    nothing else is: a path this returns False for simply sorts after the ones
    it returns True for.
    """
    for own in own_paths:
        own = str(own).strip().replace("\\", "/")
        if own.endswith("/**"):
            own = own[:-3]
        own = own.rstrip("/")
        if not own:
            continue
        if path == own or path.startswith(f"{own}/"):
            return True
        if any(char in own for char in "*?[") and fnmatch.fnmatch(path, own):
            return True
    return False
