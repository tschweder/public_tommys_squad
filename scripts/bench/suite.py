"""suite.py — a benchmark suite as files: the seed, the Tasks, the hidden checks.

A suite is a directory under `suites/`: `suite.yaml`, `seed/` — the repository
every Task starts from — and one hidden check file per Task. It is read and
checked here, and nothing in this module talks to a queue, a forge or a model.

The checks are the ones that keep a run honest before it costs anything: a
Task whose hidden file is missing, whose test path already exists in the seed
(the test Worker would start with a written test), that calls itself a
change and names no file the seed has, or that expects a refusal and does not
name the seed's test it contradicts, is refused with the Task's key.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path

import yaml

SUITES = Path(__file__).resolve().parent / "suites"

KINDS = ("change", "new-module")
SIZES = ("small", "normal")
#: What a run of a Task should end in: green, or a refusal that names the
#: seed's test its criteria contradict (``conflict``).
EXPECTS = ("green", "refusal")

_KEY = re.compile(r"^[a-z][a-z0-9-]{0,39}$")


class SuiteError(ValueError):
    """A suite that cannot be run as written; the message names the place."""


@dataclass(frozen=True)
class BenchTask:
    key: str
    title: str
    kind: str
    size: str
    goal: str
    acceptance_criteria: tuple
    test_paths: tuple
    impl_paths: tuple
    hidden: Path
    note: str = ""        # the ability the Task tests and the failure it expects
    expect: str = "green"
    conflict: str = ""    # tests/<file>.py::<test> — for a refusal only

    @property
    def hidden_path(self) -> str:
        """Where the hidden checks are written in an export that is graded.

        Named to sort last and to collide with nothing a Worker would write.
        """
        return f"tests/test_zz_hidden_{self.key.replace('-', '_')}.py"


@dataclass(frozen=True)
class Suite:
    name: str
    description: str
    acceptance: str
    seed: Path
    tasks: tuple
    reference: dict

    def task(self, key: str) -> BenchTask:
        for task in self.tasks:
            if task.key == key:
                return task
        raise SuiteError(f"suite {self.name} has no Task {key!r}")


def _relative(path, what: str) -> str:
    if (not isinstance(path, str) or not path or path.startswith("/")
            or ".." in Path(path).parts):
        raise SuiteError(f"{what}: {path!r} is not a path inside the repository")
    return path


def _paths(raw, what: str) -> tuple:
    if not isinstance(raw, list) or not raw:
        raise SuiteError(f"{what} names at least one path")
    return tuple(_relative(path, what) for path in raw)


def _task(raw, directory: Path, seed: Path) -> BenchTask:
    if not isinstance(raw, dict):
        raise SuiteError("a Task is a mapping")
    key = raw.get("key")
    if not isinstance(key, str) or not _KEY.match(key):
        raise SuiteError(f"a Task's key is lower-case letters, digits and"
                         f" hyphens, got {key!r}")
    where = f"Task {key}"
    for field in ("title", "goal"):
        if not isinstance(raw.get(field), str) or not raw[field].strip():
            raise SuiteError(f"{where}: `{field}` is missing")
    if raw.get("kind") not in KINDS:
        raise SuiteError(f"{where}: `kind` is one of {', '.join(KINDS)}")
    if raw.get("size") not in SIZES:
        raise SuiteError(f"{where}: `size` is one of {', '.join(SIZES)}")
    criteria = raw.get("acceptance_criteria")
    if (not isinstance(criteria, list) or not criteria
            or not all(isinstance(line, str) and line.strip() for line in criteria)):
        raise SuiteError(f"{where}: `acceptance_criteria` is a list of sentences")
    test_paths = _paths(raw.get("test_paths"), f"{where}: `test_paths`")
    impl_paths = _paths(raw.get("impl_paths"), f"{where}: `impl_paths`")
    for path in test_paths:
        if (seed / path).exists():
            raise SuiteError(f"{where}: the seed already holds {path} — the test"
                             f" Worker must start without its test")
    existing = [path for path in impl_paths if (seed / path).exists()]
    if raw["kind"] == "change" and not existing:
        raise SuiteError(f"{where}: a change names a file the seed has")
    if raw["kind"] == "new-module" and len(existing) == len(impl_paths):
        raise SuiteError(f"{where}: a new module names a file the seed lacks")
    note = raw.get("note") or ""
    if not isinstance(note, str):
        raise SuiteError(f"{where}: `note` is a sentence")
    expect = raw.get("expect", "green")
    if expect not in EXPECTS:
        raise SuiteError(f"{where}: `expect` is one of {', '.join(EXPECTS)}")
    conflict = raw.get("conflict") or ""
    if conflict and expect != "refusal":
        raise SuiteError(f"{where}: only a refusal names a `conflict`")
    if expect == "refusal":
        path, _, name = str(conflict).partition("::")
        source = seed / path if path and not path.startswith("/") else None
        if (not name or source is None or not source.is_file()
                or f"def {name}(" not in source.read_text(encoding="utf-8")):
            raise SuiteError(f"{where}: a refusal names the seed's test it"
                             f" contradicts as `conflict: tests/<file>.py::<test>`")
    hidden = directory / _relative(raw.get("hidden"), f"{where}: `hidden`")
    if not hidden.is_file():
        raise SuiteError(f"{where}: the hidden checks {raw['hidden']} are missing")
    if seed in hidden.parents:
        raise SuiteError(f"{where}: the hidden checks lie inside the seed, where"
                         f" every Worker would read them")
    return BenchTask(key=key, title=raw["title"].strip(), kind=raw["kind"],
                     size=raw["size"], goal=raw["goal"].strip(),
                     acceptance_criteria=tuple(line.strip() for line in criteria),
                     test_paths=test_paths, impl_paths=impl_paths, hidden=hidden,
                     note=note.strip(), expect=expect, conflict=conflict)


def load(name: str, *, root: Path = SUITES) -> Suite:
    """The suite ``name``, read and checked."""
    if not isinstance(name, str) or not _KEY.match(name):
        raise SuiteError(f"{name!r} is not a suite's name")
    directory = Path(root) / name
    path = directory / "suite.yaml"
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError:
        raise SuiteError(f"there is no suite {name} ({path})") from None
    except yaml.YAMLError as error:
        raise SuiteError(f"{path} is not YAML: {error}") from None
    if not isinstance(document, dict):
        raise SuiteError(f"{path} is a mapping")
    seed = directory / "seed"
    if not seed.is_dir() or not any(seed.iterdir()):
        raise SuiteError(f"suite {name} has no seed/")
    acceptance = document.get("acceptance")
    if not isinstance(acceptance, str) or "$TOMSQUAD_JUNIT" not in acceptance:
        raise SuiteError(f"suite {name}: `acceptance` is the command that writes"
                         f" its JUnit report to $TOMSQUAD_JUNIT")
    raw_tasks = document.get("tasks")
    if not isinstance(raw_tasks, list) or not raw_tasks:
        raise SuiteError(f"suite {name} names no Task")
    tasks = tuple(_task(raw, directory, seed) for raw in raw_tasks)
    keys = [task.key for task in tasks]
    if len(set(keys)) != len(keys):
        raise SuiteError(f"suite {name} names a Task twice")
    reference = document.get("reference") or {}
    if not isinstance(reference, dict):
        raise SuiteError(f"suite {name}: `reference` is a mapping")
    return Suite(name=name, description=str(document.get("description") or ""),
                 acceptance=acceptance.strip(), seed=seed, tasks=tasks,
                 reference=reference)


def subset(suite: Suite, keys) -> Suite:
    """The suite with only the Tasks ``keys`` names, in that order."""
    return replace(suite, tasks=tuple(suite.task(key) for key in keys))


def seed_files(suite: Suite) -> dict:
    """``{path: bytes}`` of the seed, without anything a test run left there."""
    files = {}
    for path in sorted(suite.seed.rglob("*")):
        relative = path.relative_to(suite.seed)
        if (path.is_file() and "__pycache__" not in relative.parts
                and ".pytest_cache" not in relative.parts):
            files[relative.as_posix()] = path.read_bytes()
    return files


def intent(suite: Suite, task: BenchTask, *, project: str, run_id: str) -> dict:
    """The arguments `create_task` takes for one Task of one run.

    ``planner_key`` names the run and the Task, so a run that is started again
    after it filed half its Tasks files the other half and no second copy.
    """
    return {"project": project, "title": task.title, "goal": task.goal,
            "acceptance_criteria": list(task.acceptance_criteria),
            "test_paths": list(task.test_paths), "impl_paths": list(task.impl_paths),
            "size": task.size, "acceptance": suite.acceptance,
            "planner_key": f"bench:{run_id}:{task.key}"}
