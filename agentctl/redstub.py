"""agentctl/redstub.py — the stubbed red run: an absent implementation, made importable.

A test written before its implementation usually cannot import it. The plain
red run then reports an import error, and an import error proves only that a
file is missing. The stubbed red run asks the question that matters: *would
this test fail at its assertion if the implementation were there and did
nothing?*

It is the Acceptance Command run once more on the test commit, with one thing
added: a ``sitecustomize`` module, first on ``PYTHONPATH``, that installs an
import hook. For what the implementation Workers' paths may hold — and only
that — the hook makes

- a module that does not exist importable, as a stub, when one of those paths
  could be its file;
- a name an existing module does not have yet resolve, to a stub, when the
  module's file is one of those paths.

The stub absorbs every use — a call, an attribute, an index — and is falsy,
empty and equal to nothing, so ``assert total(cart) == 3`` runs to its
assertion and fails there. A name that reads like an exception class resolves
to a real exception class, so ``pytest.raises(PriceError)`` fails with *did not
raise* rather than a ``TypeError``. Any other name in class spelling
(``Rules``, ``LineItem``) resolves to a class: nothing is an instance of it, it
is a dataclass with no fields, and calling it or reading a member gives the
stub — so ``isinstance(load(path), Rules)`` and ``dataclasses.fields(Record)``
run to the assertion instead of ending in a ``TypeError``. Whatever stands for
a name carries it (``__name__``, ``__qualname__``, ``__module__``), so pytest
names a case parametrized over a missing function as the green run will; and a
module the hook makes has a ``__file__``, where the implementation will write
it. A test that still passes on the stub asserts nothing the implementation
has to provide — one that only checks that something exists cannot be red.

The run proves red, never green: its report feeds the matrix
(``agentctl/matrix.py``) and nothing else, and the red verdict is still the
plain run's. It is Python's adapter; a project in another language switches it
off (``gates.matrix.stub``) and is read by the plain run alone.
"""

# debug: exempt — text and pure functions; the gate that runs it emits

from __future__ import annotations

import os
import shlex
from pathlib import Path

#: Where the hook is written, inside the exported tree. `.tomsquad/` is the
#: exchange directory: never imported into the checkout, never committed.
DIRECTORY = ".tomsquad/redstub"

_PATHS_ENV = "TOMSQUAD_STUB_PATHS"

HOOK = '''\
"""The stubbed red run's import hook (agentctl/redstub.py). Not project code."""
import importlib
import importlib.machinery
import os
import sys

import fnmatch

_PATTERNS = [pattern for pattern in
             os.environ.get("TOMSQUAD_STUB_PATHS", "").split(os.pathsep) if pattern]
_ROOT = os.getcwd()


def _matches(path, pattern):
    """`agentctl.gates.matches`, restated: the hook runs where agentctl is not."""
    if pattern.endswith("/"):
        return path.startswith(pattern)
    if pattern.startswith("**/"):
        return (fnmatch.fnmatchcase(path, pattern)
                or fnmatch.fnmatchcase(path, pattern[3:]))
    return fnmatch.fnmatchcase(path, pattern)


def _where(fullname, files=False):
    """The file a module that does not exist would be, if the paths name one;
    relative to the tree, or None.

    A named file holds the module its own name spells — whatever source root it
    sits under — and that module's parent packages. A directory (or the
    directory a wildcard starts in) holds the modules whose names begin where
    one of its own trailing segments does: ``src/app/`` may hold ``app.tax``,
    as ``src/app/tax.py``. A pattern with no directory at all names nothing
    here: stubbing every missing module would stub the test runner's own
    optional imports. ``files`` asks the named files alone: below a directory,
    a name may as well be a function as a module.
    """
    wanted = fullname.split(".")
    for pattern in _PATTERNS:
        cut = min((pattern.index(char) for char in "*?[" if char in pattern),
                  default=None)
        if cut is not None:
            pattern = pattern[:cut].rpartition("/")[0] + "/"
        if pattern.endswith("/"):
            if files:
                continue
            held = [part for part in pattern.split("/") if part]
            for start in range(len(held)):
                tail = held[start:]
                if tail[:len(wanted)] == wanted:
                    return "/".join(held[:start + len(wanted)] + ["__init__.py"])
                if wanted[:len(tail)] == tail:
                    return "/".join(held[:start] + wanted) + ".py"
            continue
        if not pattern.endswith(".py"):
            continue
        named = pattern[:-3].split("/")
        if named[-1] == "__init__":
            named = named[:-1]
        for start in range(len(named)):
            if named[start:] == wanted:
                return pattern
            if named[start:][:len(wanted)] == wanted:
                return "/".join(named[:start + len(wanted)] + ["__init__.py"])
    return None


def _may_hold(fullname):
    """Whether a module that does not exist could be a file the paths name."""
    return _where(fullname) is not None


def _is_ours(origin):
    """Whether an existing module's file is one the paths name."""
    if not origin or not os.path.isabs(origin):
        return False
    relative = os.path.relpath(origin, _ROOT)
    if relative.startswith(".."):
        return False
    return any(_matches(relative.replace(os.sep, "/"), pattern)
               for pattern in _PATTERNS)


class NotImplementedYet:
    """Stands where the implementation will be: absorbs every use, equals nothing.

    One that stands for a name carries it — ``__name__``, ``__qualname__``,
    ``__module__`` — as the function it stands for will: pytest names a case
    parametrized over it by ``__name__``, and a test names it in its own
    messages. What a call, an index or arithmetic gives is a value, and has none.
    """

    def __init__(self, name=None, module=None, qualname=None):
        if name is not None:
            self.__name__ = name
            self.__qualname__ = qualname or name
            self.__module__ = module

    def __call__(self, *args, **kwargs):
        return _STUB

    def __getattr__(self, name):
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        if "__qualname__" in vars(self):
            return NotImplementedYet(name, self.__module__,
                                     f"{self.__qualname__}.{name}")
        return self

    def __getitem__(self, key):
        return _STUB

    def __setitem__(self, key, value):
        pass

    def __iter__(self):
        return iter(())

    def __len__(self):
        return 0

    def __bool__(self):
        return False

    def __contains__(self, item):
        return False

    def __eq__(self, other):
        return False

    def __ne__(self, other):
        return True

    def __lt__(self, other):
        return False

    __le__ = __gt__ = __ge__ = __lt__

    def __hash__(self):
        return 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def _same(self, *args):
        return _STUB

    __add__ = __radd__ = __sub__ = __rsub__ = __mul__ = __rmul__ = _same
    __truediv__ = __rtruediv__ = __floordiv__ = __mod__ = __neg__ = __abs__ = _same

    def __repr__(self):
        return "<not implemented yet>"

    __str__ = __repr__


# Nothing is documented yet either: `assert f.__doc__` is a test of the
# implementation, and the stub must not satisfy it with its own docstring.
NotImplementedYet.__doc__ = None

_STUB = NotImplementedYet()
_ERRORS = {}
_CLASSES = {}


class _MissingClass(type):
    """The type of a class that does not exist yet.

    A test uses the class the implementation will define *as a class*:
    ``isinstance(value, Rules)``, ``dataclasses.fields(Record)``,
    ``class Local(Record)``. The one stub object ends each of those in a
    ``TypeError`` — an error, not red. A class of this type is a real class
    nothing is an instance of; called, or asked for a member, it gives the
    stub, so the test runs on to its assertion.
    """

    def __call__(cls, *args, **kwargs):
        return _STUB

    def __getattr__(cls, name):
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        return NotImplementedYet(name, cls.__module__, f"{cls.__qualname__}.{name}")

    def __iter__(cls):
        return iter(())

    def __len__(cls):
        return 0

    def __contains__(cls, item):
        return False

    def __getitem__(cls, key):
        return _STUB


def _missing_class(name, module):
    # No fields yet: `dataclasses.fields` answers `()` where it would raise.
    return _MissingClass(name, (), {"__dataclass_fields__": {}, "__doc__": None,
                                    "__module__": module, "__qualname__": name})


def _reads_as_class(name):
    """`Rules`, `LineItem`: an upper-case first letter and a lower-case one
    somewhere. `MAX_PARTNERS` is a constant, and the stub stands for it."""
    return (name[:1].isupper() and "_" not in name
            and any(char.islower() for char in name))


def _submodule(fullname, path):
    """Whether a package's name is a module: one that exists, or one a path
    names as its own file."""
    if _where(fullname, files=True) is not None:
        return True
    return importlib.machinery.PathFinder.find_spec(fullname, path) is not None


def _missing_in(module):
    """A module's answer for the names it does not have: what stands for them,
    named as they were asked for. In a package, a name that is a module — or
    that one of the paths names as its own file — is that module, so
    `from package import module` gives a module, with a `__file__`."""
    owner = module.__name__
    path = getattr(module, "__path__", None)

    def _missing(name):
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        if path is not None and _submodule(f"{owner}.{name}", path):
            return importlib.import_module(f"{owner}.{name}")
        if name[:1].isupper() and name.endswith(("Error", "Exception", "Warning")):
            return _ERRORS.setdefault((owner, name), type(
                name, (Exception,), {"__module__": owner, "__qualname__": name}))
        if _reads_as_class(name):
            return _CLASSES.setdefault((owner, name), _missing_class(name, owner))
        return NotImplementedYet(name, owner)

    return _missing


class _StubLoader:
    def create_module(self, spec):
        return None

    def exec_module(self, module):
        # Where the implementation will write it: a test that reads its module's
        # file at the top collects, and reads a file that is not there yet.
        module.__file__ = os.path.join(_ROOT, _where(module.__name__))
        module.__path__ = []
        module.__getattr__ = _missing_in(module)


class _Completed:
    """A real module's loader; the module then answers for the names it lacks."""

    def __init__(self, loader):
        self._loader = loader

    def __getattr__(self, name):
        return getattr(self._loader, name)

    def create_module(self, spec):
        return self._loader.create_module(spec)

    def exec_module(self, module):
        self._loader.exec_module(module)
        if "__getattr__" not in vars(module):
            module.__getattr__ = _missing_in(module)


class _Finder:
    def find_spec(self, fullname, path=None, target=None):
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(fullname, path, target)
            if spec is not None:
                if (_is_ours(spec.origin) and spec.loader is not None
                        and hasattr(spec.loader, "exec_module")):
                    spec.loader = _Completed(spec.loader)
                return spec
        if _may_hold(fullname):
            return importlib.machinery.ModuleSpec(fullname, _StubLoader(),
                                                  is_package=True)
        return None


if _PATTERNS:
    sys.meta_path.insert(0, _Finder())
'''


def write(tree) -> Path:
    """Write the hook into an exported tree; the directory it lives in."""
    directory = Path(tree) / DIRECTORY
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "sitecustomize.py").write_text(HOOK, encoding="utf-8")
    return directory


def command(acceptance: str, paths) -> str:
    """The Acceptance Command with the hook first on the path.

    ``paths`` are the implementation Workers' path patterns: what the hook may
    stub is what those Workers may write.
    """
    joined = os.pathsep.join(str(path) for path in paths)
    return (f"export {_PATHS_ENV}={shlex.quote(joined)}"
            f" PYTHONPATH=/workspace/{DIRECTORY}${{PYTHONPATH:+:$PYTHONPATH}}"
            f" && {acceptance}")
