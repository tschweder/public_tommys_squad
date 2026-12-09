"""agentctl/interface.py — the public interface of a changed file, before and after.

A `refactor` Task may change how code is written and nothing a caller can see.
This module reads what a caller can see of a Python file — with ``ast``, so
nothing is imported and nothing runs — and compares two readings: the file on
the base commit and the file on the commit under judgment. Because it only
reads, ``agentctl/verify.py`` makes the same comparison again from git.

What counts, per file:

- the public names: what ``__all__`` lists when it is a literal, otherwise
  every top-level name that does not start with an underscore (imports are
  public only through ``__all__``);
- of a function, its parameters — names, order, kind, which have a default and
  the default's text — and whether it is ``async``;
- of a class, its bases, its public methods (dunder methods included) with
  ``@property``, ``@staticmethod`` and ``@classmethod`` said, and its public
  class-level names.

What does not: annotations, docstrings, bodies, private names, and the *value*
of a public constant. A name that is gone or reads differently is a problem; a
new public name is reported and refuses nothing. A file that moved is a file
that is gone and one that is new.

Another language brings its own listing: ``gates.interface.command`` prints one
line per public symbol, and :func:`compare_listings` compares the lines.
"""

from __future__ import annotations

import ast

# debug: exempt — pure computation

#: The decorators that change how a method is called.
_CALLING = ("property", "staticmethod", "classmethod")


def _public(name: str) -> bool:
    return not name.startswith("_") or (name.startswith("__") and name.endswith("__"))


def _exported(tree) -> set | None:
    """What a literal ``__all__`` lists, or ``None`` when there is none."""
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else (
            [node.target] if isinstance(node, ast.AnnAssign) else [])
        if any(isinstance(target, ast.Name) and target.id == "__all__"
               for target in targets):
            try:
                value = ast.literal_eval(node.value)
            except (ValueError, TypeError, SyntaxError):
                return None
            return {str(item) for item in value} if isinstance(
                value, (list, tuple, set)) else None
    return None


def _parameters(arguments: ast.arguments) -> str:
    """The parameters without their annotations, as they would be written."""
    bare = ast.arguments(
        posonlyargs=[ast.arg(arg=a.arg) for a in arguments.posonlyargs],
        args=[ast.arg(arg=a.arg) for a in arguments.args],
        vararg=ast.arg(arg=arguments.vararg.arg) if arguments.vararg else None,
        kwonlyargs=[ast.arg(arg=a.arg) for a in arguments.kwonlyargs],
        kw_defaults=list(arguments.kw_defaults),
        kwarg=ast.arg(arg=arguments.kwarg.arg) if arguments.kwarg else None,
        defaults=list(arguments.defaults))
    return ast.unparse(bare)


def _function(node) -> str:
    calling = [name for decorator in node.decorator_list
               for name in [getattr(decorator, "id", getattr(decorator, "attr", ""))]
               if name in _CALLING]
    prefix = "".join(f"@{name} " for name in calling)
    kind = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    return f"{prefix}{kind} {node.name}({_parameters(node.args)})"


def _names(node) -> list:
    """The plain names one assignment binds."""
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    return [target.id for target in targets if isinstance(target, ast.Name)]


def _members(body, described: dict, prefix: str, wanted) -> None:
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if wanted(node.name):
                described[prefix + node.name] = _function(node)
        elif isinstance(node, ast.ClassDef):
            if wanted(node.name):
                bases = ", ".join(ast.unparse(base) for base in node.bases)
                described[prefix + node.name] = (
                    f"class {node.name}({bases})" if bases else f"class {node.name}")
                _members(node.body, described, f"{prefix}{node.name}.", _public)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            for name in _names(node):
                if wanted(name) and name != "__all__":
                    described[prefix + name] = "name"
        elif isinstance(node, (ast.Import, ast.ImportFrom)) and not prefix:
            for alias in node.names:
                name = (alias.asname or alias.name).split(".")[0]
                # An import is public only when `__all__` says so.
                if wanted is not _public and wanted(name):
                    described[name] = "name"


def describe(source: str) -> dict:
    """``{public name: how a caller sees it}`` of one Python file.

    Raises ``SyntaxError`` for a file that is not Python.
    """
    tree = ast.parse(source)
    exported = _exported(tree)
    wanted = _public if exported is None else exported.__contains__
    described: dict = {}
    _members(tree.body, described, "", wanted)
    return described


def compare(before: dict, after: dict) -> dict:
    """Compare two ``{path: source or None}`` readings of the same paths.

    ``removed``, ``changed`` and ``added`` name ``path::name``; ``unread`` the
    paths that are not Python on either side. ``None`` is a file that is not
    there.
    """
    found = {"removed": [], "changed": [], "added": [], "unread": []}
    for path in sorted(set(before) | set(after)):
        try:
            old = describe(before[path]) if before.get(path) is not None else {}
            new = describe(after[path]) if after.get(path) is not None else {}
        except (SyntaxError, ValueError):
            found["unread"].append(path)
            continue
        for name in sorted(set(old) | set(new)):
            if name not in new:
                found["removed"].append(f"{path}::{name}")
            elif name not in old:
                found["added"].append(f"{path}::{name}")
            elif old[name] != new[name]:
                found["changed"].append(f"{path}::{name}: {old[name]} → {new[name]}")
    return found


def compare_listings(before: str, after: str) -> dict:
    """Compare two listings a project's own command printed, line by line."""
    old = {line.strip() for line in (before or "").splitlines() if line.strip()}
    new = {line.strip() for line in (after or "").splitlines() if line.strip()}
    return {"removed": sorted(old - new), "changed": [],
            "added": sorted(new - old), "unread": []}


def problems(found: dict) -> list:
    """What of a comparison refuses a refactor, as sentences."""
    return ([f"{path} cannot be read as Python — its interface cannot be compared"
             for path in found.get("unread") or ()]
            + [f"the public name {name} is gone" for name in found.get("removed") or ()]
            + [f"the public interface changed: {entry}"
               for entry in found.get("changed") or ()])
