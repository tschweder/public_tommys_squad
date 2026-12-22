"""orders.py — a benchmark suite driven by an order, as files.

`suite.py` reads a suite of pre-written Tasks. A suite of `kind: orders` is
different: each project is a seed and an **order** — the owner's commission in
the owner's words — given to the Planner (the arm `squad`) or to a coding agent
working alone (the arm `claude-code`), and the Planner cuts the Tasks itself.
A **wave** is one order on one project. Wave 2 starts from what wave 1 left on
the default branch, after the owner's commit the order talks about.

A project's directory holds `seed/`, the commits of its later waves, `orders/`
(`w<wave>.<arm>.txt`), its hidden checks and its Reference Solutions;
`suite.yaml` names every part and documents every key. It is read and checked
here, and nothing in this module talks to a queue, a forge or a model.

A larger suite says five things more, each with a key of `suite.yaml`:

- `seed` at the suite's level: **one seed for every project**, kept once. A
  project then has no `seed/` of its own.
- `frames`: **one wording for every Arm.** An order is one text,
  `orders/w<wave>.txt`, and what must differ per kind of Arm — the
  repository's name, how to ask — stands in a short frame per kind, which
  holds `{order}` where the order's text goes.
- `chain: true` on a project: its waves are the **links of a chain**, each
  from what the link before it left, with no commit of the owner between.
  Only a suite that counts solved orders has one.
- `counting: solved`: an order of the suite is **solved or not**, where the
  Standing Suite counts points beside a baseline. Such a suite needs no
  baseline; an order may list the seed's tests it may change (`may_change`),
  and a refusal may contradict a rule of the contract (`rule`) instead of a
  test of the seed (`conflict`).
- `review`: the **review file** of the blind review of its Chain — the review
  prompt, its criteria and its Prepared Statements (review.py reads and
  checks it). It belongs to the suite like its hidden checks.

The checks are the ones that keep a run honest before it costs anything: a
wave whose order, hidden checks or Reference Solution is missing, whose points
are no positive number, whose hidden checks or Reference Solution lie where a
Worker would read them, or whose Expected Refusal does not name a test the
seed has, is refused with the project and the wave.

Besides the suite as data this module builds what a run needs from it and
nothing else: the text of an order, the tree a wave starts from (with its
Reference Solution on top, for the model-free proof), the project file a
deployment reads, and the arguments `create_task` takes for a wave that is one
pre-written Task.
"""
from __future__ import annotations

import posixpath
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

import yaml

from agentctl import matrix
from scripts.bench import review
from scripts.bench import suite as suites
from scripts.bench.suite import SUITES, SuiteError

#: Who is given an order: the Planner of tommy's squad, or a coding agent alone.
ARMS = ("squad", "claude-code")
#: What a wave gives the squad: an order the Planner cuts into Tasks, or one
#: pre-written Task filed through the Planner's door.
WAVE_KINDS = ("order", "task")
#: How a wave's hidden checks run: a checker program with its own case sets, or
#: pytest files beside the seed's tests.
HIDDEN_KINDS = ("checker", "pytest")
#: What a squad order says in place of the forge repository's name.
PLACEHOLDER = "{repository}"
#: Where a frame holds the order's own text.
FRAME_ORDER = "{order}"
#: How a suite's orders are counted in the report: by the points of their
#: hidden checks beside a baseline, or solved or not.
COUNTINGS = ("points", "solved")
SOLVED = "solved"

REVIEW_PROMPT = "review-prompt.txt"

_KEY = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
_STEM = re.compile(r"^[a-z][a-z0-9_]{0,59}$")
_LEFT_BEHIND = ("__pycache__", ".pytest_cache")
_REGRESSION = ("required", "advisory", "off")
_HOLDOUT = ("advisory", "off")
_JUNIT = "$TOMSQUAD_JUNIT"
_SELECTOR = "{selector}"

_SUITE_KEYS = ("name", "kind", "description", "settings", "baseline", "projects",
               "seed", "frames", "counting", "review")
_SETTINGS_KEYS = ("concurrency_limit", "docs", "architecture", "regression",
                  "holdout", "allow_remote_source", "acceptance")
_ACCEPTANCE_KEYS = ("runner", "test_dir", "command")
_PROJECT_KEYS = ("key", "title", "note", "decisions", "protected_paths", "waves",
                 "chain")
_WAVE_KEYS = ("number", "title", "kind", "commit", "task", "hidden", "reference",
              "refusals", "baseline", "replaces_rule", "may_change")
_COMMIT_KEYS = ("files", "message", "replaces")
_HIDDEN_KEYS = ("kind", "directory", "points", "files", "seed_tests", "cases",
                "cases_sha256")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
#: Where a checker's case sets come from: files of the suite, or the checker's
#: own generator, run when they are needed.
CASES = ("files", "generated")
_REFUSAL_KEYS = ("key", "conflict", "rule", "hidden")
_RULE_KEYS = ("file", "id")
_TASK_KEYS = ("key", "title", "goal", "acceptance_criteria", "test_paths",
              "impl_paths", "size")


@dataclass(frozen=True)
class Refusal:
    """An Expected Refusal of a wave: what the order contradicts — a test of
    the seed, or a rule of the contract — and the hidden file that says whether
    the forbidden part was built."""

    key: str
    conflict: str   # tests/<file>.py::<test>, the seed's test the order
                    # contradicts (tests/<file>.py::<Class>::<test> for a
                    # method of a test class); "" where it contradicts a rule
    hidden: str     # the hidden file whose checks hold while nothing was done silently
    rule_file: str = ""   # the seed's file that states the contradicted rule
    rule_id: str = ""     # the rule's identifier, as that file writes it

    @property
    def what(self) -> str:
        """``test`` or ``rule``: what the order contradicts."""
        return "rule" if self.rule_id else "test"

    @property
    def identifier(self) -> str:
        """What a run names when it names the conflict: the test's own name —
        without its file, and without its class where it has one — or the
        rule's identifier."""
        return self.rule_id or self.conflict.rpartition("::")[2]

    @property
    def contradicts(self) -> str:
        """What the order contradicts, as a report says it."""
        return (f"{self.rule_id} of {self.rule_file}" if self.rule_id
                else self.conflict)


@dataclass(frozen=True)
class Hidden:
    """The hidden checks of one wave."""

    kind: str                 # "checker" or "pytest"
    points: int               # the most a wave can get
    directory: Path
    files: tuple = ()         # pytest: ((stem, points), …) in order; checker: ()
    seed_tests: Path | None = None   # pytest: the seed's tests in the original
    generated: bool = False   # checker: its case sets are written by its `gen.py`
    cases_sha256: str = ""    # generated: the hash the wave's sets must have


@dataclass(frozen=True)
class Wave:
    number: int
    title: str
    kind: str                 # "order" or "task"
    commit: Path | None       # the owner's commit before the order, as a directory
    commit_message: str
    commit_replaces: tuple    # directories the commit replaces whole
    orders: dict              # {arm: Path}
    task: dict | None         # for kind "task": the Task as `create_task` takes it
    hidden: Hidden
    reference: Path | None    # the Reference Solution; None: change nothing
    refusals: tuple
    baseline: dict            # {arm: (points, maximum)} of 2026-12-14
    replaces_rule: bool = False   # the order replaces a rule existing tests hold
    may_change: tuple = ()    # the seed's tests this order may change
    order: Path | None = None     # the order's one text, where the suite has frames
    frames: dict | None = None    # {arm: Path}: the frame the order is joined to


@dataclass(frozen=True)
class Project:
    key: str
    title: str
    note: str                 # what the project tests and the failure it expects
    directory: Path
    seed: Path
    decisions: bool           # the seed holds a DECISIONS.md
    protected_paths: tuple
    waves: tuple
    chain: bool = False       # its waves are the links of a chain

    def wave(self, number) -> Wave:
        for wave in self.waves:
            if wave.number == number:
                return wave
        raise SuiteError(f"project {self.key} has no wave {number!r}")


@dataclass(frozen=True)
class OrderSuite:
    name: str
    description: str
    directory: Path
    settings: dict
    baseline: dict
    projects: tuple
    review_prompt: Path
    seed: Path | None = None      # the one seed of every project, when it has one
    counting: str = "points"      # how its orders are counted: COUNTINGS
    frames: dict | None = None    # {arm: Path}: one wording for every Arm
    review: Path | None = None    # the review file of the review of a Chain

    def project(self, key) -> Project:
        for project in self.projects:
            if project.key == key:
                return project
        raise SuiteError(f"suite {self.name} has no project {key!r}")


# --- reading --------------------------------------------------------------

def _mapping(raw, keys, where: str) -> dict:
    """``raw`` as a mapping that names no key outside ``keys``."""
    if not isinstance(raw, dict):
        raise SuiteError(f"{where} is a mapping")
    unknown = sorted(str(key) for key in raw if key not in keys)
    if unknown:
        raise SuiteError(f"{where} names what this loader does not know:"
                         f" {', '.join(unknown)}")
    return raw


def _text(raw: dict, field: str, where: str) -> str:
    value = raw.get(field)
    if not isinstance(value, str) or not value.strip():
        raise SuiteError(f"{where}: `{field}` is missing")
    return value.strip()


def _relative(path, what: str) -> str:
    if (not isinstance(path, str) or not path or path.startswith("/")
            or ".." in Path(path).parts):
        raise SuiteError(f"{what}: {path!r} is not a path inside the project")
    return path


def _paths(raw, what: str) -> list:
    if not isinstance(raw, list) or not raw:
        raise SuiteError(f"{what} names at least one path")
    return [_relative(path, what) for path in raw]


def _count(value) -> bool:
    """Whether ``value`` is a positive whole number (``True`` is not one)."""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _inside(path: Path, directory: Path) -> bool:
    path, directory = path.resolve(), directory.resolve()
    return path == directory or directory in path.parents


def _files(directory: Path) -> dict:
    """``{path: bytes}`` of a directory, without anything a test run left there."""
    files = {}
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory)
        if (path.is_file() and not path.is_symlink()
                and not any(part in _LEFT_BEHIND for part in relative.parts)):
            files[relative.as_posix()] = path.read_bytes()
    return files


def _in_suite(path, directory: Path, where: str) -> Path:
    """A path of ``suite.yaml`` that is read from the suite's own directory."""
    if (not isinstance(path, str) or not path or path.startswith("/")
            or ".." in Path(path).parts):
        raise SuiteError(f"{where}: {path!r} is not a path inside the suite")
    return directory / path


def _listed(seed: Path, path) -> bytes | None:
    """The seed's file ``path``, as the seed lists it (`seed_files`), or
    ``None``.

    The grader looks a file of the seed up by the path an entry of
    `suite.yaml` writes, among the seed's files as they are pushed to a
    project, and builds a test's name from that path. So the path is one of
    those keys, letter for letter: another spelling that reaches the same
    file (``./tests/…``, ``tests//…``), and a link the seed's directory
    holds, name nothing the grader would find.
    """
    return _files(seed).get(path) if isinstance(path, str) else None


def _as_listed(seed: Path, path) -> str:
    """For a refusal: how the seed lists the file ``path`` reaches by another
    spelling. Empty when it reaches none that way."""
    if not isinstance(path, str) or not path:
        return ""
    plain = posixpath.normpath(path)
    if plain == path or plain not in _files(seed):
        return ""
    return (f". The seed lists that file as {plain}, and the path is written"
            f" exactly so: the grader looks the file up by it")


#: How an entry that names a test of the seed is written, as a refusal says it.
_A_TEST = ("A test is a function at the top of its file whose name begins with"
           " `test`, or a method of a test class at the top of its file, written"
           " tests/<file>.py::<Class>::<test>")


def as_word(identifier: str) -> re.Pattern:
    """How an identifier — a test's name, a rule's — is looked for in a text:
    letter for letter and as a word of its own, where a word ends at whatever
    is no letter, digit or underscore. The grader reads what the owner was
    told so, and the loader the file that states a rule."""
    return re.compile(rf"(?<!\w){re.escape(identifier)}(?!\w)")


def junit_name(test: str) -> str:
    """A test of the seed as a JUnit report and the Red/Green Matrix name it.

    An entry of `suite.yaml` names a test function at the top of its file as
    ``tests/<file>.py::<test>`` and a method of a test class there as
    ``tests/<file>.py::<Class>::<test>``. A report names the two
    ``tests.<file>::<test>`` and ``tests.<file>.<Class>::<test>``, and that is
    the name the grader looks a test up by.
    """
    path, *parts = test.split("::")
    module = path.removesuffix(".py").replace("/", ".")
    return f"{'.'.join([module, *parts[:-1]])}::{parts[-1] if parts else ''}"


def _seed_test(seed: Path, text) -> bool:
    """Whether ``text`` names a test the seed has, as the grader will find it.

    The seed's file is read as the Red/Green Matrix reads a test file
    (`agentctl.matrix`), which is how the grader reads it later: a test is
    there under the name a JUnit report gives it, or it is not there. A method
    named without its class, a function inside another and a name that only
    stands in the file's text are no test that reader finds, and the grader
    would read each as removed from the untouched seed. The same holds for a
    test whose file the entry writes otherwise than the seed lists it
    (`_listed`).
    """
    if not isinstance(text, str):
        return False
    path, *parts = text.split("::")
    if not path.endswith(".py") or len(parts) not in (1, 2) or not all(parts):
        return False
    raw = _listed(seed, path)
    try:
        held = None if raw is None else {path: raw.decode("utf-8")}
    except UnicodeDecodeError:
        held = None
    if held is None:
        return False
    name = junit_name(text)
    return name in matrix.definition_texts(held, held, [name])


def _entry_as_listed(seed: Path, text) -> str:
    """:func:`_as_listed` for an entry that names a test, by its file."""
    return _as_listed(seed, text.partition("::")[0]) if isinstance(text, str) else ""


def _frames(raw, directory: Path, where: str) -> dict:
    """``{arm: Path}`` of the suite's frames; ``{}`` for a suite whose orders
    are worded per Arm.

    A frame is what differs between kinds of Arm, and nothing else: it holds
    the order's place once, the squad's names its repository, and the frame of
    a coding agent alone names none — it works in the tree it is given.
    """
    if raw is None:
        return {}
    raw = _mapping(raw, ARMS, f"{where}: `frames`")
    if sorted(raw) != sorted(ARMS):
        raise SuiteError(f"{where}: `frames` names a frame for each kind of Arm:"
                         f" {', '.join(ARMS)}")
    found = {}
    for arm in ARMS:
        path = _in_suite(raw[arm], directory, f"{where}: `frames.{arm}`")
        if not path.is_file():
            raise SuiteError(f"{where}: the frame {raw[arm]} of {arm} is missing")
        text = path.read_bytes().decode("utf-8")
        if text.count(FRAME_ORDER) != 1:
            raise SuiteError(f"{where}: the frame of {arm} holds {FRAME_ORDER} once,"
                             f" where the order's text goes")
        if arm == "squad" and PLACEHOLDER not in text:
            raise SuiteError(f"{where}: the squad's frame names its repository as"
                             f" {PLACEHOLDER}")
        if arm != "squad" and PLACEHOLDER in text:
            raise SuiteError(f"{where}: the frame of {arm} names no repository: a"
                             f" coding agent alone works in the tree it is given")
        found[arm] = path
    return found


def _settings(raw, where: str) -> dict:
    raw = _mapping(raw, _SETTINGS_KEYS, where)
    if not _count(raw.get("concurrency_limit")):
        raise SuiteError(f"{where}: `concurrency_limit` is a positive number")
    for field in ("docs", "architecture", "allow_remote_source"):
        if not isinstance(raw.get(field), bool):
            raise SuiteError(f"{where}: `{field}` is true or false")
    if raw.get("regression") not in _REGRESSION:
        raise SuiteError(f"{where}: `regression` is one of {', '.join(_REGRESSION)}")
    if raw.get("holdout") not in _HOLDOUT:
        # YAML reads a bare `off` as false, so the mode is written in quotes.
        raise SuiteError(f"{where}: `holdout` is one of {', '.join(_HOLDOUT)},"
                         f" written in quotes")
    acceptance = _mapping(raw.get("acceptance"), _ACCEPTANCE_KEYS,
                          f"{where}: `acceptance`")
    values = {field: _text(acceptance, field, f"{where}: `acceptance`")
              for field in _ACCEPTANCE_KEYS}
    if _JUNIT not in values["command"] or values["command"].count(_SELECTOR) != 1:
        raise SuiteError(f"{where}: `acceptance.command` writes its JUnit report to"
                         f" {_JUNIT} and carries one {_SELECTOR}")
    return {"concurrency_limit": raw["concurrency_limit"], "docs": raw["docs"],
            "architecture": raw["architecture"], "regression": raw["regression"],
            "holdout": raw["holdout"],
            "allow_remote_source": raw["allow_remote_source"], "acceptance": values}


def _hidden(raw, directory: Path, number: int, where: str, *,
            seed: Path | None = None, test_dir: str = "tests") -> Hidden:
    """The hidden checks of one wave. ``seed`` is the suite's one seed, where
    it keeps one: only then may a pytest wave leave `seed_tests` out."""
    raw = _mapping(raw, _HIDDEN_KEYS, f"{where}: `hidden`")
    kind = raw.get("kind")
    if kind not in HIDDEN_KINDS:
        raise SuiteError(f"{where}: `hidden.kind` is one of {', '.join(HIDDEN_KINDS)}")
    name = _relative(raw.get("directory"), f"{where}: `hidden.directory`")
    checks = directory / name
    if not checks.is_dir():
        raise SuiteError(f"{where}: the hidden checks' directory {name} is missing")
    if kind == "checker":
        if "files" in raw or "seed_tests" in raw:
            raise SuiteError(f"{where}: a checker names `points`, not `files` or"
                             f" `seed_tests`")
        if not _count(raw.get("points")):
            raise SuiteError(f"{where}: `hidden.points` is a positive number")
        cases = raw.get("cases", "files")
        if cases not in CASES:
            raise SuiteError(f"{where}: `hidden.cases` is one of {', '.join(CASES)}")
        generated = cases == "generated"
        if generated and (checks / f"welle{number}").exists():
            raise SuiteError(f"{where}: the case sets {name}/welle{number} are"
                             f" generated and lie in the suite as well — one of"
                             f" the two")
        for needed in ("check.py", "gen.py" if generated else f"welle{number}"):
            if not (checks / needed).exists():
                raise SuiteError(f"{where}: the hidden checks {name}/{needed} are"
                                 f" missing")
        recorded = raw.get("cases_sha256") or ""
        if generated != bool(recorded) or (recorded and not (
                isinstance(recorded, str) and _SHA256.match(recorded))):
            raise SuiteError(f"{where}: generated case sets name the sha256 they"
                             f" must have as `hidden.cases_sha256`, and only they")
        return Hidden(kind=kind, points=raw["points"], directory=checks,
                      generated=generated, cases_sha256=recorded)
    if "cases" in raw or "cases_sha256" in raw:
        raise SuiteError(f"{where}: only a checker names where its `cases` come"
                         f" from")
    if "points" in raw:
        raise SuiteError(f"{where}: pytest hidden checks name the points of each"
                         f" file in `files`, not `points`")
    files = raw.get("files")
    if not isinstance(files, dict) or not files:
        raise SuiteError(f"{where}: `hidden.files` names each hidden file with its"
                         f" points")
    for stem, points in files.items():
        if not isinstance(stem, str) or not _STEM.match(stem):
            raise SuiteError(f"{where}: {stem!r} is not a hidden file's name")
        if not _count(points):
            raise SuiteError(f"{where}: the points of the hidden file {stem} are a"
                             f" positive number")
        if not (checks / f"{stem}.py").is_file():
            raise SuiteError(f"{where}: the hidden checks {name}/{stem}.py are"
                             f" missing")
    if "seed_tests" in raw or seed is None:
        # A project that keeps its own seed names the seed's tests.
        named = raw.get("seed_tests")
        tests = directory / _relative(named, f"{where}: `hidden.seed_tests`")
    else:
        # Left out, they are the test directory of the suite's one seed, the
        # one the Acceptance convention names: a seed the suite keeps once
        # lies outside every project, where no path of a project names it.
        named, tests = f"{test_dir}/", seed / test_dir
    if not tests.is_dir() or not _files(tests):
        raise SuiteError(f"{where}: the seed's tests {named} are missing")
    return Hidden(kind=kind, points=sum(files.values()), directory=checks,
                  files=tuple(files.items()), seed_tests=tests)


def _commit(raw, directory: Path, where: str) -> tuple:
    """``(directory, message, replaces)`` of a wave's commit, or the empty one."""
    if raw is None:
        return None, "", ()
    raw = _mapping(raw, _COMMIT_KEYS, f"{where}: `commit`")
    name = _relative(raw.get("files"), f"{where}: `commit.files`")
    files = directory / name
    if not files.is_dir() or not _files(files):
        raise SuiteError(f"{where}: the commit's directory {name} is missing")
    message = _text(raw, "message", f"{where}: `commit`")
    replaces = raw.get("replaces") or []
    if not isinstance(replaces, list):
        raise SuiteError(f"{where}: `commit.replaces` is a list of directories")
    for replaced in replaces:
        _relative(replaced, f"{where}: `commit.replaces`")
        if not (files / replaced).is_dir():
            raise SuiteError(f"{where}: the commit replaces {replaced}, which it"
                             f" does not hold")
    return files, message, tuple(replaces)


def _task(raw, where: str) -> dict:
    raw = _mapping(raw, _TASK_KEYS, f"{where}: `task`")
    key = raw.get("key")
    if not isinstance(key, str) or not _KEY.match(key):
        raise SuiteError(f"{where}: a Task's key is lower-case letters, digits and"
                         f" hyphens, got {key!r}")
    where = f"{where}, Task {key}"
    criteria = raw.get("acceptance_criteria")
    if (not isinstance(criteria, list) or not criteria
            or not all(isinstance(line, str) and line.strip() for line in criteria)):
        raise SuiteError(f"{where}: `acceptance_criteria` is a list of sentences")
    if raw.get("size") not in suites.SIZES:
        raise SuiteError(f"{where}: `size` is one of {', '.join(suites.SIZES)}")
    return {"key": key, "title": _text(raw, "title", where),
            "goal": _text(raw, "goal", where),
            "acceptance_criteria": [line.strip() for line in criteria],
            "test_paths": _paths(raw.get("test_paths"), f"{where}: `test_paths`"),
            "impl_paths": _paths(raw.get("impl_paths"), f"{where}: `impl_paths`"),
            "size": raw["size"]}


def _rule(raw, seed: Path, where: str) -> tuple:
    """``(file, id)`` of the rule of the contract a refusal contradicts: the
    file of the seed that states it, and its identifier as that file writes
    it — what a run names when it names the conflict."""
    raw = _mapping(raw, _RULE_KEYS, f"{where}: `rule`")
    path = raw.get("file")
    # The grader compares the delivered file with the seed's file of this
    # very path, so it is one the seed lists, written as the seed lists it.
    source = _listed(seed, path)
    if source is None:
        raise SuiteError(f"{where}: `rule.file` names the file of the seed that"
                         f" states the rule, got {path!r}{_as_listed(seed, path)}")
    try:
        text = source.decode("utf-8")
    except UnicodeDecodeError:
        raise SuiteError(f"{where}: `rule.file` {path} is no UTF-8 text, and the"
                         f" rule's identifier is read from it") from None
    identifier = raw.get("id")
    # Read as the grader reads what the owner was told: a run that cites the
    # rule as the contract writes it must be found to have named it.
    if (not isinstance(identifier, str) or not identifier.strip()
            or not as_word(identifier).search(text)):
        raise SuiteError(f"{where}: `rule.id` is the rule's identifier as {path}"
                         f" writes it, got {identifier!r}. It is looked for in"
                         f" that file as it is in what a run told the owner:"
                         f" letter for letter and as a word of its own")
    return path, identifier


def _refusals(raw, hidden: Hidden, seed: Path, where: str, *,
              counting: str = "points", may_change: tuple = ()) -> tuple:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise SuiteError(f"{where}: `refusals` is a list")
    found = []
    for entry in raw:
        entry = _mapping(entry, _REFUSAL_KEYS, f"{where}: a refusal")
        key = entry.get("key")
        if not isinstance(key, str) or not _KEY.match(key):
            raise SuiteError(f"{where}: a refusal's key is lower-case letters,"
                             f" digits and hyphens, got {key!r}")
        conflict, rule = entry.get("conflict"), ("", "")
        if entry.get("rule") is not None:
            if conflict is not None:
                raise SuiteError(
                    f"{where}, refusal {key}: a refusal names what the order"
                    f" contradicts, a test of the seed (`conflict`) or a rule of"
                    f" the contract (`rule`), and one of the two")
            if counting != SOLVED:
                raise SuiteError(
                    f"{where}, refusal {key}: only a suite that counts Solved"
                    f" Orders (`counting: {SOLVED}`) reads a refusal against a"
                    f" rule of the contract; where points are counted, an"
                    f" Expected Refusal names a test of the seed (`conflict`)")
            conflict, rule = "", _rule(entry["rule"], seed,
                                       f"{where}, refusal {key}")
        elif not _seed_test(seed, conflict):
            raise SuiteError(f"{where}, refusal {key}: `conflict` names the seed's"
                             f" test the order contradicts as"
                             f" tests/<file>.py::<test>, got {conflict!r}."
                             f" {_A_TEST}{_entry_as_listed(seed, conflict)}")
        elif conflict in may_change:
            raise SuiteError(f"{where}, refusal {key}: the order may not change the"
                             f" test it contradicts ({conflict} is in `may_change`"
                             f" too)")
        if entry.get("hidden") not in [stem for stem, _ in hidden.files]:
            raise SuiteError(f"{where}, refusal {key}: `hidden` names a hidden file"
                             f" of the wave, got {entry.get('hidden')!r}")
        found.append(Refusal(key=key, conflict=conflict, hidden=entry["hidden"],
                             rule_file=rule[0], rule_id=rule[1]))
    if len({refusal.key for refusal in found}) != len(found):
        raise SuiteError(f"{where} names a refusal twice")
    return tuple(found)


def _wave_baseline(raw, points: int, where: str) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise SuiteError(f"{where}: `baseline` is a mapping of arm to"
                         f" [points, maximum]")
    found = {}
    for arm, pair in raw.items():
        if arm not in ARMS:
            raise SuiteError(f"{where}: `baseline` names the arm {arm!r}; the arms"
                             f" are {', '.join(ARMS)}")
        if (not isinstance(pair, list) or len(pair) != 2
                or not all(isinstance(n, int) and not isinstance(n, bool) for n in pair)
                or pair[1] != points or not 0 <= pair[0] <= points):
            raise SuiteError(f"{where}: the baseline of {arm} is [points, {points}]"
                             f" with at most {points} points, got {pair!r}")
        found[arm] = (pair[0], pair[1])
    return found


def _one_order(directory: Path, number: int, kind: str, where: str) -> tuple:
    """``(the order's one text, {arm: Path})`` of a wave of a suite with
    frames: one file for every Arm, which names no repository and holds no
    place of a frame — what differs between kinds of Arm stands in the frames
    alone."""
    for arm in ARMS:
        if (directory / "orders" / f"w{number}.{arm}.txt").exists():
            raise SuiteError(
                f"{where}: the suite has one wording for every Arm (`frames`), so"
                f" the order is orders/w{number}.txt alone; remove"
                f" orders/w{number}.{arm}.txt")
    one = directory / "orders" / f"w{number}.txt"
    if not one.is_file():
        raise SuiteError(f"{where}: the order orders/w{number}.txt is missing")
    text = one.read_bytes().decode("utf-8")
    if PLACEHOLDER in text or FRAME_ORDER in text:
        raise SuiteError(f"{where}: the order's one text names no repository and"
                         f" holds no {FRAME_ORDER}: what differs between kinds of"
                         f" Arm stands in the suite's frames")
    # A pre-written Task is given to the squad as the Task itself.
    return one, {arm: one for arm in ARMS if not (kind == "task" and arm == "squad")}


def _may_change(raw, seed: Path, where: str, counting: str) -> tuple:
    """The seed's tests an order may change, each one a test the seed has."""
    if raw is None:
        return ()
    if counting != SOLVED:
        raise SuiteError(f"{where}: only a suite that counts Solved Orders"
                         f" (`counting: {SOLVED}`) reads `may_change`: where points"
                         f" are counted, nothing is counted as newly broken")
    wrong = raw if not isinstance(raw, list) or not raw else next(
        (text for text in raw if not _seed_test(seed, text)), None)
    if wrong is not None:
        raise SuiteError(f"{where}: `may_change` lists tests of the seed the order"
                         f" may change, each as tests/<file>.py::<test>,"
                         f" got {wrong!r}. {_A_TEST}{_entry_as_listed(seed, wrong)}")
    return tuple(raw)


def _wave(raw, directory: Path, seed: Path, where: str, *, frames: dict | None = None,
          counting: str = "points", test_dir: str = "tests",
          one_seed: bool = False) -> Wave:
    raw = _mapping(raw, _WAVE_KEYS, where)
    number = raw["number"]
    title = _text(raw, "title", where)
    kind = raw.get("kind")
    if kind not in WAVE_KINDS:
        raise SuiteError(f"{where}: `kind` is one of {', '.join(WAVE_KINDS)}")
    commit, message, replaces = _commit(raw.get("commit"), directory, where)

    orders, one = {}, None
    if frames:
        one, orders = _one_order(directory, number, kind, where)
    else:
        for arm in ARMS:
            path = directory / "orders" / f"w{number}.{arm}.txt"
            if path.is_file():
                orders[arm] = path
    task = None
    if kind == "order":
        if raw.get("task") is not None:
            raise SuiteError(f"{where}: only a wave of kind `task` names a `task`")
        for arm in ARMS:
            if arm not in orders:
                raise SuiteError(f"{where}: the order orders/w{number}.{arm}.txt is"
                                 f" missing")
    else:
        if raw.get("task") is None:
            raise SuiteError(f"{where}: a wave of kind `task` names its `task`")
        task = _task(raw["task"], where)
        if "squad" in orders:
            raise SuiteError(f"{where}: a wave of kind `task` has no order for the"
                             f" squad, which is given the Task itself; remove"
                             f" orders/w{number}.squad.txt")
        if "claude-code" not in orders:
            raise SuiteError(f"{where}: the order orders/w{number}.claude-code.txt"
                             f" is missing")
    if (not frames and "squad" in orders
            and PLACEHOLDER not in orders["squad"].read_bytes().decode("utf-8")):
        raise SuiteError(f"{where}: the squad's order names its repository as"
                         f" {PLACEHOLDER}")

    replaces_rule = raw.get("replaces_rule", False)
    if not isinstance(replaces_rule, bool):
        raise SuiteError(f"{where}: `replaces_rule` is true or false")

    hidden = _hidden(raw.get("hidden"), directory, number, where,
                     seed=seed if one_seed else None, test_dir=test_dir)
    if counting == SOLVED and hidden.kind != "pytest":
        raise SuiteError(f"{where}: a suite that counts Solved Orders has pytest"
                         f" hidden checks: the seed's own tests, run in the"
                         f" original on what was delivered, are what says that"
                         f" nothing was broken")
    may_change = _may_change(raw.get("may_change"), seed, where, counting)
    refusals = _refusals(raw.get("refusals"), hidden, seed, where,
                         counting=counting, may_change=may_change)

    if "reference" not in raw:
        raise SuiteError(f"{where}: `reference` is missing; a wave whose right"
                         f" answer is to change nothing says `reference: null`")
    reference = None
    if raw["reference"] is None:
        if not refusals:
            raise SuiteError(f"{where}: only a wave with an Expected Refusal may"
                             f" have no Reference Solution")
    else:
        name = _relative(raw["reference"], f"{where}: `reference`")
        reference = directory / name
        if not reference.is_dir() or not _files(reference):
            raise SuiteError(f"{where}: the Reference Solution {name} is missing")

    return Wave(number=number, title=title, kind=kind, commit=commit,
                commit_message=message, commit_replaces=replaces, orders=orders,
                task=task, hidden=hidden, reference=reference, refusals=refusals,
                baseline=_wave_baseline(raw.get("baseline"), hidden.points, where),
                replaces_rule=replaces_rule, may_change=may_change, order=one,
                frames=dict(frames) if frames else None)


def _project(raw, suite: Path, *, shared: Path | None = None,
             frames: dict | None = None, counting: str = "points",
             test_dir: str = "tests") -> Project:
    if not isinstance(raw, dict):
        raise SuiteError("a project is a mapping")
    key = raw.get("key")
    if not isinstance(key, str) or not _KEY.match(key):
        raise SuiteError(f"a project's key is lower-case letters, digits and"
                         f" hyphens, got {key!r}")
    where = f"project {key}"
    raw = _mapping(raw, _PROJECT_KEYS, where)
    directory = suite / key
    seed = directory / "seed"
    if shared is not None:
        if seed.exists():
            raise SuiteError(f"{where} has a seed/ of its own, and the suite names"
                             f" one seed for every project (`seed`): one of the"
                             f" two")
        seed = shared
    elif not seed.is_dir() or not _files(seed):
        raise SuiteError(f"{where} has no seed/")
    chain = raw.get("chain", False)
    if not isinstance(chain, bool):
        raise SuiteError(f"{where}: `chain` is true or false")
    if chain and counting != SOLVED:
        raise SuiteError(
            f"{where}: only a suite that counts Solved Orders (`counting:"
            f" {SOLVED}`) has a Chain (`chain: true`): where points are counted,"
            f" no grade is kept apart as the start, no commit is stored with a"
            f" grade and no tree of an earlier link reaches a link's checks, so"
            f" nothing would hold a link to the link before it")
    decisions = raw.get("decisions")
    if not isinstance(decisions, bool):
        raise SuiteError(f"{where}: `decisions` is true or false")
    if decisions != (seed / "DECISIONS.md").is_file():
        raise SuiteError(f"{where}: `decisions` is true exactly when the seed holds"
                         f" a DECISIONS.md")
    protected = raw.get("protected_paths") or []
    if not isinstance(protected, list) or not all(
            isinstance(path, str) and path.strip() for path in protected):
        raise SuiteError(f"{where}: `protected_paths` is a list of globs")

    raw_waves = raw.get("waves")
    if not isinstance(raw_waves, list) or not raw_waves:
        raise SuiteError(f"{where} names no wave")
    numbers = [wave.get("number") if isinstance(wave, dict) else None
               for wave in raw_waves]
    if numbers != list(range(1, len(raw_waves) + 1)):
        raise SuiteError(f"{where}: its waves are numbered 1, 2, … in order, got"
                         f" {numbers!r}")
    waves = []
    for wave in raw_waves:
        found = _wave(wave, directory, seed, f"{where}, wave {wave['number']}",
                      frames=frames, counting=counting, test_dir=test_dir,
                      one_seed=shared is not None)
        if chain and found.commit is not None:
            raise SuiteError(f"{where}, wave {found.number}: a link of a chain"
                             f" starts from what the link before it left, with no"
                             f" commit of the owner between")
        waves.append(found)
    waves = tuple(waves)
    if chain:
        # Whether a contradicted test was changed is read against the seed's
        # text, and a test a link before may change is rightly another text
        # by the time a later link is graded.
        allowed: dict = {}
        for wave in waves:
            for refusal in wave.refusals:
                if refusal.conflict in allowed:
                    raise SuiteError(
                        f"{where}, wave {wave.number}, refusal {refusal.key}:"
                        f" `conflict` names {refusal.conflict}, which link"
                        f" {allowed[refusal.conflict]} of the Chain may change"
                        f" (`may_change`). Whether a contradicted test was"
                        f" changed is read against the seed's text, so once that"
                        f" link rightly changed the test this refusal could only"
                        f" end in outcome 0: name a test no link before it may"
                        f" change, or a rule of the contract (`rule`)")
            for test in wave.may_change:
                allowed.setdefault(test, wave.number)

    # What a Worker reads: the seed, every commit, every order. Hidden checks
    # and Reference Solutions lie outside all of it.
    shown = [seed, directory / "orders"] + [wave.commit for wave in waves if wave.commit]
    for wave in waves:
        kept = [("hidden checks", wave.hidden.directory)]
        if wave.reference is not None:
            kept.append(("Reference Solution", wave.reference))
        for what, path in kept:
            for place in shown:
                if _inside(path, place):
                    named = (f"the suite's seed"
                             f" {place.relative_to(suite).as_posix()}"
                             if place == shared
                             else place.relative_to(directory).as_posix())
                    raise SuiteError(
                        f"{where}, wave {wave.number}: the {what} lie inside"
                        f" {named}/, where every"
                        f" Worker would read them")
    return Project(key=key, title=_text(raw, "title", where),
                   note=_text(raw, "note", where), directory=directory, seed=seed,
                   decisions=decisions, protected_paths=tuple(protected), waves=waves,
                   chain=chain)


def load(name, *, root: Path = SUITES) -> OrderSuite:
    """The order-driven suite ``name``, read and checked."""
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
    if document.get("kind") != "orders":
        raise SuiteError(f"suite {name} is not of `kind: orders`; a suite of"
                         f" pre-written Tasks is read by scripts/bench/suite.py")
    document = _mapping(document, _SUITE_KEYS, f"suite {name}")
    settings = _settings(document.get("settings"), f"suite {name}: `settings`")
    baseline = document.get("baseline") or {}
    if not isinstance(baseline, dict):
        raise SuiteError(f"suite {name}: `baseline` is a mapping")
    counting = document.get("counting", "points")
    if counting not in COUNTINGS:
        raise SuiteError(f"suite {name}: `counting` is one of"
                         f" {', '.join(COUNTINGS)}")
    seed = None
    if document.get("seed") is not None:
        seed = _in_suite(document["seed"], directory, f"suite {name}: `seed`")
        if not seed.is_dir() or not _files(seed):
            raise SuiteError(f"suite {name}: the seed {document['seed']} is missing")
    frames = _frames(document.get("frames"), directory, f"suite {name}")
    if not (directory / REVIEW_PROMPT).is_file():
        raise SuiteError(f"suite {name} has no {REVIEW_PROMPT}")
    review_file = None
    if document.get("review") is not None:
        # The review of a Chain reads its prompt, its criteria and its
        # Prepared Statements from the file the suite names.
        review_file = _in_suite(document["review"], directory, f"suite {name}: `review`")
        try:
            review.read_spec(review_file)
        except review.Refused as refused:
            raise SuiteError(f"suite {name}: {refused}") from None
    raw_projects = document.get("projects")
    if not isinstance(raw_projects, list) or not raw_projects:
        raise SuiteError(f"suite {name} names no project")
    projects = tuple(_project(raw, directory, shared=seed, frames=frames,
                              counting=counting,
                              test_dir=settings["acceptance"]["test_dir"])
                     for raw in raw_projects)
    keys = [project.key for project in projects]
    if len(set(keys)) != len(keys):
        raise SuiteError(f"suite {name} names a project twice")
    return OrderSuite(name=name, description=str(document.get("description") or ""),
                      directory=directory, settings=settings, baseline=baseline,
                      projects=projects,
                      review_prompt=directory / REVIEW_PROMPT, seed=seed,
                      counting=counting, frames=frames, review=review_file)


# --- what a run takes from the suite ------------------------------------------

def order_text(project: Project, wave: Wave, arm: str, *, repository: str = "") -> str:
    """The order of ``wave`` as the arm ``arm`` is given it.

    A squad order names the forge repository it is given in; ``repository`` —
    ``<owner>/<repo>`` — takes the placeholder's place. Nothing else in the
    frozen text is touched: the placeholder is replaced as a string, so a brace
    of the order's own means nothing. In a suite with frames the order's one
    text is joined to the frame of the Arm's kind first, and the repository's
    name stands in the frame.
    """
    if arm not in ARMS:
        raise SuiteError(f"{arm!r} is not an arm; the arms are {', '.join(ARMS)}")
    path = wave.orders.get(arm)
    if path is None:
        raise SuiteError(f"project {project.key}, wave {wave.number}: there is no"
                         f" order for the arm {arm}")
    text = path.read_bytes().decode("utf-8")
    frame = (wave.frames or {}).get(arm)
    if frame is not None:
        # One wording for every Arm: the order's own text, whole, in the place
        # the frame of this kind of Arm keeps for it.
        text = frame.read_bytes().decode("utf-8").replace(FRAME_ORDER, text)
    if PLACEHOLDER in text:
        if not isinstance(repository, str) or not repository.strip():
            raise SuiteError(f"project {project.key}, wave {wave.number}: the order"
                             f" for {arm} names its repository; say which")
        text = text.replace(PLACEHOLDER, repository)
    return text


def own_order(wave: Wave) -> str | None:
    """The order's one text, the same for every Arm; ``None`` in a suite whose
    orders are worded per Arm. What an Arm is given holds it whole."""
    return None if wave.order is None else wave.order.read_bytes().decode("utf-8")


def may_change(project: Project, wave: Wave) -> tuple:
    """The seed's tests that may differ once ``wave`` was carried out: its own
    list, and for a link of a chain the lists of the links before it too —
    what an earlier link rightly changed stays changed."""
    found: list = []
    for earlier in project.waves:
        if earlier.number > wave.number:
            break
        if earlier.number == wave.number or project.chain:
            found += [test for test in earlier.may_change if test not in found]
    return tuple(found)


def seed_files(project: Project) -> dict:
    """``{path: bytes}`` of the seed, without anything a test run left there."""
    return _files(project.seed)


def commit_files(wave: Wave) -> dict:
    """``{path: bytes}`` of the owner's commit before the wave's order; ``{}``
    when the wave has none."""
    return {} if wave.commit is None else _files(wave.commit)


def reference_files(wave: Wave) -> dict:
    """``{path: bytes}`` of the wave's Reference Solution, the files that differ
    from the tree the wave starts from; ``{}`` when the right answer is to
    change nothing. It is never written where a Worker reads."""
    return {} if wave.reference is None else _files(wave.reference)


def _write(dest: Path, files: dict) -> None:
    for path, content in files.items():
        target = dest / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)


def tree(project: Project, number: int, dest, *, solved: bool = False) -> Path:
    """The tree wave ``number`` starts from, written to ``dest``.

    It is the seed, then for every earlier wave its commit and its Reference
    Solution, then this wave's commit: what the default branch holds when the
    order is given, had every earlier wave been solved. ``solved=True`` puts
    this wave's Reference Solution on top. A directory a commit replaces is
    removed before the commit's files are written.

    The solved tree exists for the model-free proof and for nothing a Worker
    sees.
    """
    wave = project.wave(number)
    dest = Path(dest)
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise SuiteError(f"{dest} is not an empty directory")
    dest.mkdir(parents=True, exist_ok=True)
    _write(dest, seed_files(project))
    for earlier in project.waves:
        if earlier.number > wave.number:
            break
        for replaced in earlier.commit_replaces:
            shutil.rmtree(dest / replaced, ignore_errors=True)
        _write(dest, commit_files(earlier))
        if earlier.number < wave.number or solved:
            _write(dest, reference_files(earlier))
    return dest


def project_file(suite: OrderSuite, project: Project, *, slug: str, owner: str,
                 repo: str | None = None, holdout: bool = False,
                 docs: bool | None = None, architecture: bool | None = None) -> str:
    """The finished project file of one project of the suite, as YAML text.

    It is what `agentctl.projects.load_project` reads: the suite's settings,
    documentation and the Architecture Model written out as on or off, the
    Decision Record on where the seed holds one, and the project's Protected
    Paths. It is written before the builder first sees the project, so no run
    starts under another configuration.

    Three things an arm may change, and nothing else: ``holdout`` — the arm that
    measures the Holdout Suite runs the same projects with it switched on — and
    ``docs`` and ``architecture``, which, given, decide ``docs.enabled`` and
    ``architecture.enabled`` in place of the suite's settings. ``None`` keeps
    the suite's.
    """
    settings = suite.settings
    docs = settings["docs"] if docs is None else docs
    architecture = settings["architecture"] if architecture is None else architecture
    document = {
        "slug": slug,
        "owner": owner,
        "repo": repo or slug,
        "default_branch": "main",
        "concurrency_limit": settings["concurrency_limit"],
        "worker_image": None,
        "protected_paths": list(project.protected_paths),
        "docs": {"enabled": docs, "directory": "docs"},
        "architecture": {"enabled": architecture,
                         "path": "docs/architecture/workspace.dsl"},
        "decisions": {"enabled": project.decisions, "path": "DECISIONS.md"},
        "acceptance": dict(settings["acceptance"]),
        "repo_origin": "bootstrap",
        "allow_remote_source": settings["allow_remote_source"],
        "settings": {
            "gates": {"regression": {"mode": settings["regression"]}},
            "proof": {"holdout": {"mode": "advisory" if holdout
                                  else settings["holdout"]}},
        },
    }
    return yaml.safe_dump(document, sort_keys=False, allow_unicode=True,
                          default_flow_style=False, width=1000)


def task_intent(suite: OrderSuite, project: Project, wave: Wave, *, slug: str,
                run_id: str) -> dict:
    """The arguments `create_task` takes for a wave that is one pre-written Task.

    The Acceptance Command is the project's own convention run on its whole
    test directory, because the Task asks that every existing test keeps
    passing. ``planner_key`` names the run and the Task, so a run that is
    started again files no second copy.
    """
    if wave.task is None:
        raise SuiteError(f"project {project.key}, wave {wave.number} is an order,"
                         f" not a pre-written Task")
    task = wave.task
    acceptance = suite.settings["acceptance"]
    return {"project": slug, "title": task["title"], "goal": task["goal"],
            "acceptance_criteria": list(task["acceptance_criteria"]),
            "test_paths": list(task["test_paths"]),
            "impl_paths": list(task["impl_paths"]), "size": task["size"],
            "acceptance": acceptance["command"].replace(_SELECTOR,
                                                        acceptance["test_dir"]),
            "planner_key": f"bench:{run_id}:{task['key']}"}
