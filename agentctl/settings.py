"""agentctl/settings.py — the settings catalog, and one project's resolved values.

**The catalog is code and the values are
data.** :data:`CATALOG` declares every setting a project may carry — its key,
its kind, its bounds, its default and one sentence a person reads — and a
project file's ``settings:`` block holds only the values that project changed.
A key the catalog does not declare is refused, so a setting cannot arrive by
being written down.

Three layers, one order (:func:`resolve`): the catalog's default, then the
deployment's value where the deployment has one, then the project's own. The
answer always says which of the three it is, and a role's bounds have a fourth
source — the Agent Profile — when the project sets none.

What is **not** here is as deliberate as what is. The five gates of
:data:`SACRED_GATES` are the engine's and are not settings: no key switches one
off or loosens it, a project's own gates are *added* to them, and the one key
under ``gates.green`` adds a condition to green. Nothing here can widen a
Sandbox's seal, grant a tool, release a Task or merge:
the catalog has no key that could say so, and a test reads the catalog
to prove it.

**A gate's or a proof's setting is the owner's.** Every key that begins with
one of :data:`OWNER_ONLY_PREFIXES` is not proposable (``Setting.proposable``):
an agent may not ask for it to change, because the one thing a refused agent
would ask for is a weaker gate. :func:`proposal_refusal` says why a proposal is
refused, with one exception — ``gates.checks`` may be proposed when the list
keeps every check in force and adds to them. The owner still sets any of them.

This module is pure. It reads no file, no environment and no queue: the project
file's loader (``agentctl.projects``) hands it a block, and the Scheduler hands
it the deployment's values.
"""
# debug: exempt — pure validation and lookup; the Scheduler announces what it resolved

from __future__ import annotations

import re
from dataclasses import dataclass

#: The kinds of value a setting holds. Each has one checker below.
KINDS = ("int", "bool", "cpus", "size", "profile", "model", "text", "checks",
         "choice", "pattern", "command", "digest")

#: The groups a surface lists the settings under, in this order.
GROUPS = ("retries", "limits", "sandbox", "stages", "roles", "gates", "proof",
          "messages")

#: Where a resolved value came from.
SOURCE_DEFAULT = "default"
SOURCE_DEPLOYMENT = "deployment"
SOURCE_PROJECT = "project"
SOURCE_PROFILE = "profile"

#: The gates that are the engine's own. They always run, in the
#: engine's order, and no setting names them.
SACRED_GATES = ("paths", "frozen", "red", "green", "report")

#: The names a project's own gate may not take: every gate, verdict and failure
#: the engine already records under that word.
RESERVED_CHECK_NAMES = (*SACRED_GATES, "size", "parse", "units", "docs", "stalled",
                        "deadline", "config", "infra", "tokens", "message")

#: A project's own gates: how many, where they may run, and their time bound.
MAX_CHECKS = 8
CHECK_STAGES = ("test", "implementation")
CHECK_KEYS = ("name", "stage", "command", "timeout")
CHECK_TIMEOUT = (10, 3600)
CHECK_TIMEOUT_DEFAULT = 300
MAX_COMMAND_CHARS = 2000

#: A role's extra instructions are briefing text, so they are bounded like it.
MAX_INSTRUCTIONS_CHARS = 4000
MAX_MODEL_CHARS = 200
MAX_PATTERN_CHARS = 300

#: The settings an agent may not propose: a gate's and a proof's.
OWNER_ONLY_PREFIXES = ("gates.", "proof.")
#: What an agent reads when it proposes one of them.
OWNER_ONLY_REFUSAL = ("a gate's or a proof's setting is the owner's to change;"
                      " say in the conversation what you observed")
#: The one owner-only key an agent may still propose, when the list only adds.
ADDITIVE_KEY = "gates.checks"

_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_SIZE = re.compile(r"^(\d+)([mg])$")
_ROLE_KEY = re.compile(r"^roles\.([^.]*)\.([a-z_]+)$")
_ROLE_PREFIX = "roles.*."


class SettingsError(ValueError):
    """A setting was refused. ``problems`` names every one, a line each."""

    def __init__(self, problems):
        problems = [problems] if isinstance(problems, str) else list(problems)
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Setting:
    """One declared setting. ``low`` and ``high`` bound a number or a size."""

    key: str
    kind: str
    default: object
    help: str
    low: object = None
    high: object = None
    nullable: bool = False
    proposable: bool = True
    #: The values a ``choice`` may take, the first being the strictest.
    choices: tuple = ()

    def __post_init__(self) -> None:
        # The rule is the key's prefix, so a gate or a proof added later is the
        # owner's without its entry having to remember to say so.
        if self.key.startswith(OWNER_ONLY_PREFIXES):
            object.__setattr__(self, "proposable", False)

    @property
    def group(self) -> str:
        return self.key.split(".", 1)[0]


CATALOG = (
    Setting("retries.model", "int", 2,
            "How many attempts one Worker position gets when the model's work is refused.",
            low=1, high=10),
    Setting("retries.infrastructure", "int", 3,
            "How many attempts one Worker position gets when the infrastructure fails.",
            low=1, high=10),
    Setting("limits.acceptance_timeout", "int", 600,
            "Seconds the Scheduler gives the Acceptance Command before it ends the run.",
            low=30, high=7200),
    Setting("limits.task_tokens", "int", None,
            "Tokens one Task Execution may spend before a refused attempt is no longer retried; empty means no ceiling.",
            low=1, high=1_000_000_000, nullable=True),
    Setting("limits.planner_reads", "int", 60,
            "How many reads one Planner session may make in this project; one read is at most 16,384 bytes of one file, so a longer file costs one read per piece, and a read that was refused counts too.",
            low=1, high=500),
    Setting("sandbox.cpus", "cpus", "2",
            "CPUs one Sandbox may use.", low=0.25, high=32),
    Setting("sandbox.memory", "size", "2g",
            "Memory one Sandbox may use, such as 512m or 4g.", low="256m", high="64g"),
    Setting("sandbox.pids", "int", 512,
            "Processes one Sandbox may run at once.", low=64, high=8192),
    Setting("sandbox.tmp_size", "size", "512m",
            "Size of a Sandbox's temporary directory, such as 512m or 2g.",
            low="64m", high="8g"),
    Setting("sandbox.image_digest", "digest", None,
            "The image id every Sandbox of this project runs, such as sha256:…; empty means the project's image as built.",
            nullable=True),
    Setting("sandbox.offline", "bool", False,
            "Whether the project's image is built with no network and a run that fails for want of the network is refused by the gate offline."),
    Setting("stages.test.profile", "profile", None,
            "The Worker that writes tests when a Task names none; empty means the size's own.",
            nullable=True),
    Setting("stages.implementation.profile", "profile", None,
            "The Worker that implements when a Task names none; empty means the size's own.",
            nullable=True),
    Setting("stages.report.profile", "profile", None,
            "The Worker that reports when a Task names none; empty means the size's own.",
            nullable=True),
    Setting("stages.review", "bool", False,
            "Whether a Task that does not say gets an advisory review before its report."),
    Setting("stages.crosscheck", "bool", False,
            "Whether a Task that does not say gets a cross-check once its implementation is green: a Worker tries inputs the specification allows and appends what the implementation gets wrong as tests, and the implementation runs once more.",),
    Setting("roles.*.max_turns", "int", None,
            "The turn limit of this Worker in this project; empty means its profile's.",
            low=1, high=200, nullable=True),
    Setting("roles.*.timeout", "int", None,
            "Seconds this Worker may run in this project; empty means its profile's.",
            low=10, high=43200, nullable=True),
    Setting("roles.*.model", "model", None,
            "The model id this Worker uses in this project; empty means its endpoint's.",
            nullable=True),
    Setting("roles.*.instructions", "text", None,
            "Project guidance added to this Worker's briefing, below the binding rules.",
            nullable=True),
    Setting("gates.parse", "bool", True,
            "Whether every new test file must parse before the red verdict is read."),
    Setting("gates.green.max_new_skips", "int", None,
            "How many more skipped tests than the red run green tolerates; empty means not checked.",
            low=0, high=100000, nullable=True),
    Setting("gates.green.repeat", "int", 3,
            "How many times the green run is made; a test that does not end the same way every time refuses the attempt as flaky.",
            low=1, high=20),
    Setting("gates.matrix.mode", "choice", "required",
            "Whether every new or changed test must be red, at an assertion or by a crash, and every test green: required refuses the attempt, advisory only reports, off does not look — except at a Task of type change, which is then read as under advisory.",
            choices=("required", "advisory", "off")),
    Setting("gates.matrix.assertion", "pattern", None,
            "The regular expression a failure's message matches when it is an assertion; empty means pytest's and unittest's wording.",
            nullable=True),
    Setting("gates.matrix.stub", "choice", "python",
            "How a red run is repeated with the missing implementation stubbed, so a test that cannot import still reaches its assertion: python, or off.",
            choices=("python", "off")),
    Setting("gates.criteria.mode", "choice", "required",
            "Whether every acceptance criterion needs a test that names its id and no test may name an unknown one: required refuses the attempt, advisory only reports, off does not look.",
            choices=("required", "advisory", "off")),
    Setting("gates.criteria.pattern", "pattern", None,
            "The regular expression that finds a criterion's number in a test's name, as its first group; empty means k1 or K1 standing on its own.",
            nullable=True),
    Setting("gates.suite.command", "command", None,
            "The command that runs the project's whole test suite and writes JUnit to $TOMSQUAD_JUNIT, for the Tasks that must leave it green (refactor, protected); empty means the Task's own Acceptance Command is that suite.",
            nullable=True),
    Setting("gates.regression.mode", "choice", "advisory",
            "Whether the project's whole suite (its Acceptance convention without a selector) runs on the base commit and on every green implementation: required refuses an attempt that makes a test fail that passed before, advisory only reports the names, off does not run it.",
            choices=("required", "advisory", "off")),
    Setting("gates.refactor.tests", "pattern", None,
            "The regular expression that matches a test file's path — what a refactor may not change; empty means tests/, test_*.py, *_test.py, *.test.*, *.spec.* and conftest.py.",
            nullable=True),
    Setting("gates.interface.mode", "choice", "required",
            "Whether a refactor must leave the public interface of the files it changes as it was: required refuses the attempt, advisory only reports, off does not look.",
            choices=("required", "advisory", "off")),
    Setting("gates.interface.command", "command", None,
            "A command that prints one line per public symbol of the tree it runs in, compared before and after a refactor; empty means the built-in reading of Python files.",
            nullable=True),
    Setting("gates.checks", "checks", [],
            "The project's own gates: commands the Scheduler runs in a fresh Sandbox after a Stage."),
    Setting("proof.coverage.mode", "choice", "advisory",
            "Whether the changed lines' coverage by the Acceptance Command is measured after green: advisory reports it, off does not measure.",
            choices=("advisory", "off")),
    Setting("proof.coverage.min", "int", None,
            "The percentage of changed lines the tests must execute; empty means the measurement refuses nothing.",
            low=0, high=100, nullable=True),
    Setting("proof.coverage.command", "command", None,
            "A command that measures coverage instead of the built-in Python hook and writes the result to $TOMSQUAD_COVERAGE; empty means the hook.",
            nullable=True),
    Setting("proof.mutation.mode", "choice", "advisory",
            "Whether the changed lines are mutated after green to see if the tests notice: advisory reports the score and the survivors, off does not measure.",
            choices=("advisory", "off")),
    Setting("proof.mutation.min_score", "int", None,
            "The percentage of mutants the tests must kill; empty means the measurement refuses nothing.",
            low=0, high=100, nullable=True),
    Setting("proof.mutation.max_mutants", "int", 40,
            "How many mutants of the changed lines are run at most.", low=1, high=500),
    Setting("proof.mutation.timeout", "int", 60,
            "Seconds the Acceptance Command gets against one mutant; a timeout counts as killed.",
            low=5, high=3600),
    Setting("proof.mutation.budget", "int", 600,
            "Seconds the whole mutation measurement may take; what was not run is said.",
            low=30, high=14400),
    Setting("proof.mutation.command", "command", None,
            "A command that mutates instead of the built-in Python mutator and writes the result to $TOMSQUAD_MUTATION; empty means the mutator.",
            nullable=True),
    Setting("proof.mutation.strengthen", "bool", True,
            "Whether the mutants that survived the built-in mutator go to the Mutation Worker, which runs on the first test writer's profile and appends tests that notice them to the Task's own test files: it runs once and never fails the Task, and off spends no tokens on it."),
    Setting("proof.refactor.mutation", "choice", "required",
            "Whether a refactor's mutation score — of the lines it changed, before and after — may fall: required refuses a lower score, advisory only reports both, off does not measure.",
            choices=("required", "advisory", "off")),
    Setting("proof.holdout.mode", "choice", "off",
            "Whether a second Worker writes a hidden check suite from the specification after green and the Scheduler runs it: advisory reports the result, off spends no tokens on it.",
            choices=("advisory", "off")),
    Setting("proof.holdout.command", "command", None,
            "The command that runs the hidden suite in .tomsquad/holdout and writes JUnit to $TOMSQUAD_JUNIT; empty means pytest on that directory.",
            nullable=True),
    Setting("messages.enabled", "bool", True,
            "Whether a Worker's message is passed on to the next Worker of its Task."),
)

_BY_KEY = {entry.key: entry for entry in CATALOG}


def entry_for(key) -> Setting:
    """The catalog entry a dotted key names, or a refusal that names the key."""
    if isinstance(key, str):
        if key in _BY_KEY and "*" not in key:
            return _BY_KEY[key]
        match = _ROLE_KEY.fullmatch(key)
        if match:
            role, field = match.groups()
            entry = _BY_KEY.get(f"{_ROLE_PREFIX}{field}")
            if entry is not None:
                if not _NAME.fullmatch(role):
                    raise SettingsError(
                        f"{key}: {role!r} is not a profile name (lower-case letters,"
                        f" digits and hyphens)")
                return entry
    raise SettingsError(f"unknown setting {key} — the catalog declares no such key")


def proposal_refusal(key, value, in_force=()) -> str | None:
    """Why an agent may not propose ``value`` for ``key``, or ``None`` when it may.

    A key the catalog does not declare is not judged here: the catalog refuses
    it in its own words. A key that is proposable is not judged either. An
    owner-only key is refused whatever the value, ``None`` (which removes the
    project's own value) included. ``gates.checks`` is the exception: it may be
    proposed when the list keeps every check of ``in_force`` — the project's
    checks as they stand — unchanged and adds at least one. Order is not a
    drop; a check whose command, Stage or time bound changed is.
    """
    try:
        entry = entry_for(key)
    except SettingsError:
        return None
    if entry.proposable:
        return None
    if entry.key != ADDITIVE_KEY:
        return f"{key}: {OWNER_ONLY_REFUSAL}"
    rule = (f"{ADDITIVE_KEY} may be proposed only when the list keeps every check"
            f" in force and adds to them")
    if value is None:
        return f"{rule}; this proposal removes the list — {OWNER_ONLY_REFUSAL}"
    try:
        proposed = check(ADDITIVE_KEY, value)
    except SettingsError:
        return None  # the catalog refuses the value itself, every problem named
    try:
        current = check(ADDITIVE_KEY, list(in_force or []))
    except SettingsError:
        current = [dict(item) for item in in_force or []]
    lost = [item.get("name") or "?" for item in current if item not in proposed]
    if lost:
        return (f"{rule}; this proposal drops or changes {', '.join(map(str, lost))}"
                f" — {OWNER_ONLY_REFUSAL}")
    if len(proposed) <= len(current):
        return f"{rule}; this proposal adds no check — {OWNER_ONLY_REFUSAL}"
    return None


def role_fields() -> tuple:
    """The fields a project may set for one role, in the catalog's order."""
    return tuple(entry.key[len(_ROLE_PREFIX):] for entry in CATALOG
                 if entry.key.startswith(_ROLE_PREFIX))


def _megabytes(text: str) -> int:
    number, unit = _SIZE.fullmatch(text).groups()
    return int(number) * (1024 if unit == "g" else 1)


def _whole(value):
    return None if isinstance(value, bool) or not isinstance(value, int) else value


def _check_int(key, entry, value):
    number = _whole(value)
    if number is None or not entry.low <= number <= entry.high:
        raise SettingsError(
            f"{key} must be a whole number between {entry.low} and {entry.high},"
            f" got {value!r}")
    return number


def _check_cpus(key, entry, value):
    refusal = SettingsError(
        f"{key} must be a number of CPUs between {entry.low} and {entry.high},"
        f" got {value!r}")
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise refusal
    try:
        number = float(value)
    except ValueError:
        raise refusal from None
    if not entry.low <= number <= entry.high:
        raise refusal
    return f"{number:g}"


def _check_size(key, entry, value):
    text = value.strip().lower() if isinstance(value, str) else ""
    if (not _SIZE.fullmatch(text)
            or not _megabytes(entry.low) <= _megabytes(text) <= _megabytes(entry.high)):
        raise SettingsError(
            f"{key} must be a size such as 512m or 2g, between {entry.low} and"
            f" {entry.high}, got {value!r}")
    return text


def _check_bool(key, entry, value):
    if not isinstance(value, bool):
        raise SettingsError(f"{key} must be true or false, got {value!r}")
    return value


def _check_profile(key, entry, value):
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise SettingsError(
            f"{key} must be a profile name (lower-case letters, digits and"
            f" hyphens), got {value!r}")
    return value


def _check_model(key, entry, value):
    text = value.strip() if isinstance(value, str) else ""
    if not text or len(text) > MAX_MODEL_CHARS or any(char.isspace() for char in text):
        raise SettingsError(
            f"{key} must be a model id of at most {MAX_MODEL_CHARS} characters with"
            f" no spaces, got {value!r}")
    return text


def _check_text(key, entry, value):
    text = value.strip() if isinstance(value, str) else ""
    if not text or len(text) > MAX_INSTRUCTIONS_CHARS:
        raise SettingsError(
            f"{key} must be text of at most {MAX_INSTRUCTIONS_CHARS} characters,"
            f" got {len(text) if isinstance(value, str) else type(value).__name__}")
    return text


def _check_choice(key, entry, value):
    if not isinstance(value, str) or value not in entry.choices:
        raise SettingsError(
            f"{key} must be one of {', '.join(entry.choices)}, got {value!r}")
    return value


def _check_pattern(key, entry, value):
    refusal = SettingsError(
        f"{key} must be a regular expression of at most {MAX_PATTERN_CHARS}"
        f" characters, got {value!r}")
    if not isinstance(value, str) or not value or len(value) > MAX_PATTERN_CHARS:
        raise refusal
    try:
        re.compile(value)
    except re.error:
        raise refusal from None
    return value


def _check_command(key, entry, value):
    text = value.strip() if isinstance(value, str) else ""
    if not text or len(text) > MAX_COMMAND_CHARS or "\n" in text or "\r" in text:
        raise SettingsError(
            f"{key} must be a one-line command of at most {MAX_COMMAND_CHARS}"
            f" characters, got {value!r}")
    return text


_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def _check_digest(key, entry, value):
    if not isinstance(value, str) or not _DIGEST.fullmatch(value.strip()):
        raise SettingsError(
            f"{key} must be an image id such as sha256: and 64 hex digits, got {value!r}")
    return value.strip()


def _check_checks(key, entry, value):
    if not isinstance(value, list):
        raise SettingsError(f"{key} must be a list of checks, got {type(value).__name__}")
    if len(value) > MAX_CHECKS:
        raise SettingsError(f"{key} holds at most {MAX_CHECKS} checks, got {len(value)}")
    problems, found, names = [], [], set()
    for index, item in enumerate(value):
        where = f"{key}[{index}]"
        if not isinstance(item, dict):
            problems.append(f"{where} must be a mapping with name, stage and command")
            continue
        name = item.get("name")
        where = f"{where} ({name})" if isinstance(name, str) and name else where
        unknown = sorted(set(item) - set(CHECK_KEYS))
        if unknown:
            problems.append(f"{where}: unknown key {', '.join(map(str, unknown))}")
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            problems.append(f"{where}: `name` must be lower-case letters, digits and hyphens")
        elif name in RESERVED_CHECK_NAMES:
            problems.append(f"{where}: `name` {name} is the engine's own — a project's"
                            f" gate is added beside it, never in its place")
        elif name in names:
            problems.append(f"{where}: the name {name} is used twice")
        names.add(name if isinstance(name, str) else None)
        stage = item.get("stage")
        if stage not in CHECK_STAGES:
            problems.append(f"{where}: `stage` must be one of {', '.join(CHECK_STAGES)}")
        command = item.get("command")
        command = command.strip() if isinstance(command, str) else ""
        if not command or len(command) > MAX_COMMAND_CHARS:
            problems.append(f"{where}: `command` must be a non-empty command of at most"
                            f" {MAX_COMMAND_CHARS} characters")
        elif "\n" in command or "\r" in command:
            problems.append(f"{where}: `command` must be one line")
        timeout = item.get("timeout", CHECK_TIMEOUT_DEFAULT)
        if _whole(timeout) is None or not CHECK_TIMEOUT[0] <= timeout <= CHECK_TIMEOUT[1]:
            problems.append(f"{where}: `timeout` must be a whole number between"
                            f" {CHECK_TIMEOUT[0]} and {CHECK_TIMEOUT[1]}")
        found.append({"name": name, "stage": stage, "command": command,
                      "timeout": timeout})
    if problems:
        raise SettingsError(problems)
    return found


_CHECKERS = {"int": _check_int, "bool": _check_bool, "cpus": _check_cpus,
             "size": _check_size, "profile": _check_profile, "model": _check_model,
             "text": _check_text, "checks": _check_checks,
             "choice": _check_choice, "pattern": _check_pattern,
             "command": _check_command, "digest": _check_digest}


def check(key, value):
    """One value of one setting, normalised, or a refusal naming the key."""
    entry = entry_for(key)
    if value is None:
        if entry.nullable:
            return None
        raise SettingsError(f"{key} may not be empty")
    return _CHECKERS[entry.kind](key, entry, value)


def _flatten(block, prefix, found, problems) -> None:
    for name, value in block.items():
        key = f"{prefix}.{name}" if prefix else str(name)
        try:
            entry_for(key)
        except SettingsError as unknown:
            if isinstance(value, dict):
                _flatten(value, key, found, problems)
            else:
                problems.extend(unknown.problems)
            continue
        found[key] = value


def validate(block) -> dict:
    """A ``settings:`` block as ``{dotted key: value}``, or every problem at once.

    The block may be nested the way a person writes YAML or already dotted; the
    answer is always dotted and holds only what the block set. A key set to
    nothing is not an override and is left out.
    """
    if block is None:
        return {}
    if not isinstance(block, dict):
        raise SettingsError("settings must be a mapping of setting keys to values")
    raw, problems, found = {}, [], {}
    _flatten(block, "", raw, problems)
    for key, value in raw.items():
        if value is None:
            continue
        try:
            found[key] = check(key, value)
        except SettingsError as refused:
            problems.extend(refused.problems)
    if problems:
        raise SettingsError(problems)
    return found


def with_value(block, key, value) -> dict:
    """``block`` with one key set — or, for ``None``, with its override removed."""
    changed = dict(block or {})
    entry_for(key)
    if value is None:
        changed.pop(key, None)
    else:
        changed[key] = check(key, value)
    return changed


def nested(block) -> dict:
    """A dotted block in the nested form a project file carries."""
    tree: dict = {}
    for key in sorted(block or {}):
        parts = key.split(".")
        node = tree
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = block[key]
    return tree


class Resolved:
    """One project's settings, each answered from the nearest layer that has it."""

    def __init__(self, project: dict, deployment: dict):
        self._project = dict(project)
        self._deployment = dict(deployment)

    def source(self, key) -> str:
        entry = entry_for(key)
        if key in self._project:
            return SOURCE_PROJECT
        if key in self._deployment:
            return SOURCE_DEPLOYMENT
        return SOURCE_PROFILE if entry.key.startswith(_ROLE_PREFIX) else SOURCE_DEFAULT

    def get(self, key):
        entry = entry_for(key)
        if key in self._project:
            return self._project[key]
        if key in self._deployment:
            return self._deployment[key]
        default = entry.default
        return list(default) if isinstance(default, list) else default

    def overrides(self) -> dict:
        """Exactly what the project file set — what an event or a report names."""
        return dict(self._project)

    def role(self, name: str) -> dict:
        """The fields this project set for one role, and no others."""
        return {field: self._project[f"roles.{name}.{field}"]
                for field in role_fields() if f"roles.{name}.{field}" in self._project}

    def profile(self, profile: dict) -> dict:
        """An Agent Profile with this project's bounds for it on top.

        Only the turn limit and the timeout are a profile's own fields; a role's
        model and instructions are read through :meth:`role` by the code that
        resolves an endpoint or renders a briefing. Nothing here adds a tool.
        """
        role = self.role(profile.get("name", ""))
        bounds = {field: role[field] for field in ("max_turns", "timeout") if field in role}
        return {**profile, **bounds}

    def sandbox(self) -> dict:
        return {field: self.get(f"sandbox.{field}")
                for field in ("cpus", "memory", "pids", "tmp_size")}

    def checks(self, stage_type: str) -> list:
        """The project's own gates for one Stage type, in the file's order."""
        return [dict(item) for item in self.get("gates.checks")
                if item["stage"] == stage_type]

    def describe(self, roles=()) -> list:
        """Every setting as a row a surface can list, role settings per role."""
        rows = []
        for entry in CATALOG:
            keys = ([entry.key] if "*" not in entry.key else
                    [entry.key.replace("*", role) for role in roles])
            for key in keys:
                rows.append({
                    "key": key, "group": entry.group, "kind": entry.kind,
                    "help": entry.help, "value": self.get(key),
                    "default": entry.default, "source": self.source(key),
                    "low": entry.low, "high": entry.high,
                    "nullable": entry.nullable, "proposable": entry.proposable,
                    "choices": list(entry.choices)})
        return rows


def resolve(project=None, *, deployment=None) -> Resolved:
    """One project's block over the deployment's values over the catalog.

    ``project`` is the dotted block :func:`validate` returned. ``deployment``
    is the handful of values a deployment sets for every project — the retry
    budgets today — and it is checked against the same catalog, so a
    deployment cannot hold a value a project would be refused.
    """
    checked = {}
    for key, value in (deployment or {}).items():
        if "*" in str(key) or _ROLE_KEY.fullmatch(str(key)):
            raise SettingsError(f"{key} is a role's setting and has no deployment value")
        checked[key] = check(key, value)
    return Resolved(validate(nested(project or {})), checked)
