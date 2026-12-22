"""stages.py — the Task plan: the shape the Planner's board tools validate.

A Task's Stages and its Acceptance Command come from the Planner as JSON and are
checked here before the Task reaches the queue: one function,
``validate_plan``, and the helpers it reads.

The plan is exactly the three Stage types — ``test``, ``implementation`` and
``report``, in that order — each naming one or more Workers with a
``profile`` and ``paths``. The Acceptance Command must reference
``$TOMSQUAD_JUNIT``, because the verdict is read from a JUnit report.
Nothing here parses a Task body: the queue holds the plan, not a fenced block.

The **report** Stage may hold, before the single Reporter, one Worker
whose profile is the independent reviewer ``reviewer``. It is still
one of the report Stage's Workers — no fourth Stage type exists, and the report
Stage still ends with exactly one Reporter — and it takes no paths, like every
report Worker. Whether a plan names one is the Planner's decision; nothing here
or anywhere else inserts a reviewer into a plan that does not.

A code Task may be a **security Task**: ``validate_plan`` takes
a ``security`` marker, and the marker does exactly one thing — it selects the
security test-writer ``testwriter-security`` for the test Stage. It changes
nothing structural: three Stages, one Acceptance Command, the same gates, and
the same red test / green implementation requirement as any code Task. The
profile is the persisted fact (``task_workers.profile``), so the briefing
derives "this Task is security" from the plan the queue stored rather than from
a column, and no migration is needed.

The Planner may say a code Task's **intent** instead of hand-assembling
the plan: ``plan_from_intent`` builds the three Stages from ``test_paths``,
``impl_paths``, ``size``, ``review``, an optional ``profiles`` override and the
Acceptance Command, and ``render_body`` renders the Task body in one fixed
layout. ``validate_plan`` is applied to what it builds, unchanged, so the stored
plan and every reader of it are exactly what they were.

The resolver is project- and Stage-aware. A profile may serve several Stage
types (``stages: [...]``, which a single ``stage:`` reads as) and may be scoped to one project
(``scope: project:<slug>``); a built-in serves every project because it carries
no scope. ``validate_plan`` and ``plan_from_intent`` take an optional
``project=``, and — when it is given — a profile is accepted for a Stage type
only if the file exists, declares that Stage type, and is built-in or scoped to
exactly this project. Every refusal names the conflict, and the missing-file
refusal keeps the wording it has always had. With no project the resolver is
exactly what it was, so every existing caller and test is unchanged.

One seam is where a profile's **state** may refuse a new plan: ``refused_names``
returns the names the queue says may not be pinned (a rejected proposal, a
deprecated or a retired profile) with the state that says so. A retirement is
read through ``worker_registry.retired_names``, a deprecation
through ``worker_registry.deprecated_names``, and a rejected proposal from the
proposal rows themselves (a closed set). Every call site is plan-time
(``create_task``, ``preview_task``, ``update_parked_task``) and no released Task
is re-validated (the Task lifecycle is unchanged).

A **docs Task** has no such plan: it names the documentation units it
rewrites and nothing else, its Stages are built by the SQL function that
creates it, and what it names is validated by ``validate_docs_units`` below.
"""

# debug: exempt — pure functions
from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

import yaml

from . import debuglog, gates
from . import skills as skill_rules
from .profiles import is_builtin, valid_scope


class StagesError(RuntimeError):
    """The Task plan is one the Scheduler could not run as written.

    ``problems`` is **every** problem the validator found, one line each, and the
    message is those lines: a plan with three mistakes costs
    the Planner one refusal, not three round trips. A refusal raised before the
    plan could be read at all — its shape, or the Stage order the rest is read
    from — carries the single problem that stopped the read.
    """

    def __init__(self, message, problems=None):
        super().__init__(message)
        self.problems: list[str] = list(problems) if problems is not None else [message]


# The Task plan's fixed order.
PLAN_STAGE_TYPES = ("test", "implementation", "report")

#: The Task types, and the Stages each one's plan holds. A `feature` is proven
#: by tests written first, and leaves every existing test as it is; a `change`
#: replaces a rule: it has the Stages of a feature and is the one type that may
#: change or remove an existing test; a `refactor` changes no test file, so it
#: has no test Stage; a `protected` Task changes a Protected Path, with tests
#: of its own or without. What each must prove beyond its plan is
#: ``docs/PROOFS.md``.
TASK_TYPES = ("feature", "change", "refactor", "protected")
DEFAULT_TASK_TYPE = "feature"
#: The types whose plan is the three Stages, tests first.
TESTED_TASK_TYPES = ("feature", "change")
UNTESTED_STAGE_TYPES = ("implementation", "report")
PLAN_SHAPES = {
    "feature": (PLAN_STAGE_TYPES,),
    "change": (PLAN_STAGE_TYPES,),
    "refactor": (UNTESTED_STAGE_TYPES,),
    "protected": (PLAN_STAGE_TYPES, UNTESTED_STAGE_TYPES),
}

#: What each type must prove, in the words a preview and a briefing carry.
TYPE_PROVES = {
    "feature": "new tests that fail before the change and pass after it",
    "change": "what a feature proves — new tests that fail before the change"
              " and pass after it — and it may change or remove an existing"
              " test that asks for the rule it replaces: a changed test must"
              " fail before the change and pass after it",
    "refactor": "no test file changes, the whole suite is green before and"
                " after, the public interface of the changed files stays the"
                " same, and the mutation score does not fall",
    "protected": "the owner allowed exactly the protected paths it names, the"
                 " whole suite is green before and after, and their diff is"
                 " shown on its own in the pull request",
}

#: What a test file looks like, as a regular expression over a repository
#: path: the default of the setting ``gates.refactor.tests``.
TEST_FILE = (r"(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]*\.py$|_test\.(py|go)$"
             r"|\.(test|spec)\.[jt]sx?$|(^|/)conftest\.py$")

# The independent reviewer's profile name. A code Task's report Stage may
# hold this one Worker before the single Reporter, and nothing else may stand
# there. The name is the mark, not the ordinal: the plan names the
# profile, and the profile is `profiles/reviewer.yaml`.
REVIEWER_PROFILE = "reviewer"

# The cross-check's profile name. A code Task with tests of its own may hold
# this one Worker in its report Stage, before the reviewer and the Reporter.
# It is the Task's mark that a cross-check runs once the implementation is
# green: the Worker tries inputs the specification allows against the running
# implementation and appends what it gets wrong, as tests, to the Task's test
# files; the implementation Stage's Workers then run once more
# (``agentctl/carry.py``). Like the reviewer it is named by its profile, takes
# no ``paths`` in the plan — what it may change is the test Stage's own paths —
# and leaves the three-Stage shape as it is.
CROSSCHECK_PROFILE = "crosscheck"

#: The Workers a report Stage may hold before its Reporter, in the order they
#: stand in.
BEFORE_REPORTER = (CROSSCHECK_PROFILE, REVIEWER_PROFILE)


def report_roles(profiles) -> dict | None:
    """A report Stage's Workers read as roles, or ``None`` when they are not
    the shape :func:`plan_from_intent` writes.

    ``profiles`` are the Stage's Worker profiles in order. The answer names
    the Reporter and says whether the cross-check and the reviewer stand
    before it.
    """
    profiles = list(profiles)
    if not profiles or profiles[-1] in BEFORE_REPORTER:
        return None
    before = profiles[:-1]
    if before != [name for name in BEFORE_REPORTER if name in before]:
        return None
    return {"reporter": profiles[-1], "review": REVIEWER_PROFILE in before,
            "crosscheck": CROSSCHECK_PROFILE in before}

# The security Task's mark. A code Task whose test Stage is written by
# this profile is a security Task — its Worker writes a regression
# test that fails against the current code and freezes, and the briefing adds
# the fixed security scope. The name is the mark, not the ordinal, exactly as
# the reviewer's is above: the profile is the one fact the queue already
# persists (``task_workers.profile``), so a security Task needs no column and
# no migration. ``validate_plan``'s ``security`` argument selects it.
SECURITY_PROFILE = "testwriter-security"

# A Worker may not own a path under these: the exchange directory is never
# committed, and `sorry/` is protected branch-wide.
RESERVED_PATH_DIRS = (".git", ".tomsquad", "sorry")

# The states a profile may be in, from the queue's rows, that refuse a
# **new** plan — and that are three different facts, never one "blocked":
# `rejected` is a proposal the human refused and which can never be pinned;
# `deprecated` is a reversible human act that stops new plans while the plans
# already filed keep working; `retired` is the permanent act, reversible
# only by un-retiring. The seam that reads them is `refused_names` below.
REFUSAL_STATES = ("rejected", "deprecated", "retired")

# The Acceptance Command must write its JUnit report where the Scheduler
# reads it.
JUNIT_VARIABLE = "$TOMSQUAD_JUNIT"
JUNIT_VARIABLE_BRACED = "${TOMSQUAD_JUNIT}"


# ---------------------------------------------------------------------------
# The Task plan: the shape the Planner's board tools validate
# before a Task reaches the queue, and the shape the Scheduler runs.


def refused_names(conn=None, *, profiles_dir=None) -> dict[str, str]:
    """The profile names a new plan may not pin, and the state that says so.

    **The one seam for a profile's state**. The resolved design puts a
    profile's state — a pending proposal, a rejected one, a deprecated or a
    retired profile — in the queue's rows, never in the YAML, so a profile's
    *file* is always a profile the human approved. This function
    is the wire those rows connect to: a retirement through
    ``worker_registry.retired_names``, a deprecation through
    ``worker_registry.deprecated_names``, and a rejected proposal from the
    proposal rows. With no connection, no connection is opened and the answer
    is the empty mapping — the files' verdict, exactly as before.

    The return is ``{name: state}`` with ``state`` one of
    :data:`REFUSAL_STATES`. A caller treats any name in it as refused for a new
    plan, with that state as the reason; the three states are told apart so the
    refusal can say which one it is, because they are three different facts. A
    retirement or a deprecation carries the human's own reason beside its state,
    so the refusal says why and not only that. A name that is both — deprecated,
    then retired — answers the stronger and permanent state, the retirement; the
    deprecation is still in its own table's history.

    **A seam that cannot answer is not a refusal**: a name could not be shown to
    be refused, so the file's verdict stands and a plan is never refused for a
    state nobody could read — the same rule
    ``worker_registry`` applies to its own reads.
    """
    if conn is None:
        return {}

    def _say(state: str, reason) -> str:
        text = str(reason).strip() if reason is not None else ""
        return f"{state} — {text}" if text else state

    found: dict[str, str] = {}

    # The retirement first: it is the permanent act, and the state a person
    # reading a refusal needs when a name is both.
    try:
        from . import worker_registry

        retired = worker_registry.retired_names(conn)
    except Exception:
        retired = {}
    try:
        entries = dict(retired or {}).items()
    except (TypeError, ValueError):
        entries = ()
    for name, reason in entries:
        found.setdefault(str(name), _say("retired", reason))

    # The deprecation: its own table, read through its own seam.
    try:
        from . import worker_registry

        deprecated = worker_registry.deprecated_names(conn)
    except Exception:
        deprecated = {}
    try:
        entries = dict(deprecated or {}).items()
    except (TypeError, ValueError):
        entries = ()
    for name, reason in entries:
        found.setdefault(str(name), _say("deprecated", reason))

    # The third state: a proposal the human refused. Its row keeps the
    # reason, and a rejected name can never be pinned by a new plan.
    try:
        rows = conn.execute(
            "SELECT name, reason FROM worker_proposals"
            " WHERE state = 'rejected'").fetchall()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        rows = []
    for name, reason in rows:
        found.setdefault(str(name), _say("rejected", reason))
    return found


def _states(conn) -> dict[str, str]:
    """``refused_names`` as a mapping, tolerating a callable, a mapping or None.

    The seam is read through this one helper so a test can replace
    ``refused_names`` with a plain mapping and nothing else has to know. A seam
    that fails is *not* a refusal: a profile could not be shown to be refused, so
    the filesystem's verdict stands (instrumentation and state machinery never
    change a verdict they cannot answer).
    """
    try:
        found = refused_names(conn) if callable(refused_names) else refused_names
    except Exception:
        return {}
    if not found:
        return {}
    try:
        return {str(name): str(state) for name, state in dict(found).items()}
    except (TypeError, ValueError):
        return {}


def validate_plan(stages, acceptance, *, profiles_dir="profiles",
                  security=False, project=None, refused=None,
                  skills=None, task_type=DEFAULT_TASK_TYPE) -> list[dict]:
    """Validate one Task plan; return it normalised.

    ``stages`` is the Planner's JSON: exactly three Stages — ``test``,
    ``implementation`` and ``report``, in that order — each with a
    non-empty list of ``{"profile", "paths"}`` Workers. ``acceptance`` is
    the Task's Acceptance Command. Raises ``StagesError``, naming the
    problem, when the Scheduler could not run the plan as written; a plan
    that is refused never reaches the queue.

    A test or implementation Worker needs at least one path, a report
    Worker takes none, and no path may belong to two Workers. Every path
    is relative, has no ``..`` component and is not under ``.git/``,
    ``.tomsquad/`` or ``sorry/``. Each profile must exist as
    ``<profiles_dir>/<name>.yaml`` and declare the Stage it is named for.

    The report Stage is the single Reporter, optionally preceded by one
    ``reviewer`` Worker: a second Reporter, a reviewer with no
    Reporter after it, and a Worker before the Reporter that is not the reviewer
    are all refused.

    **Every problem, one refusal**. The validator collects what it can
    find — each Stage's shape, each Worker's profile, each path, an overlap, the
    report Stage's rule and the Acceptance Command — and raises once, with the
    problems in :attr:`StagesError.problems` and the same lines as its message,
    one per line. The **one** thing checked first and alone is the plan's shape:
    three Stages, typed ``test``, ``implementation`` and ``report`` in that
    order. Nothing else can be read without it, so a plan that gets that wrong is
    refused with that one problem rather than with nonsense read off Stages that
    are not the ones it names.

    ``security=True`` marks a **security Task**. Its one
    effect is to select ``SECURITY_PROFILE`` for the test Stage: every test
    Worker is written by the security test-writer, and the profile is what the
    queue persists, so the briefing can read the mark back. Nothing else
    changes — the returned plan is a normal red/green plan and every rule above
    applies to it unchanged. The Planner's mapping is never mutated.

    ``project`` is the slug of the project the Task is for, and it is
    **optional**: ``None`` is today's behaviour, byte for byte, so every caller
    that passes none validates exactly as it did. When it is given, a profile is
    accepted for a Stage type if and only if the file exists, declares that
    Stage type (``stages``, or a single ``stage``), and is built-in — no
    ``scope`` — or scoped to exactly this project. Each refusal names the
    conflict; the missing-file refusal keeps the wording it has always had.
    ``refused`` is :func:`refused_names`' own answer for a caller that already
    has one (``plan_from_intent`` does); absent, it is read here.

    ``task_type`` is the Task's type and decides the shape: a ``feature`` is the
    three Stages above, a ``refactor`` is ``implementation`` and ``report``
    alone, and a ``protected`` Task is either (:data:`PLAN_SHAPES`). Every other
    rule is applied to the Stages the plan then has.
    """
    entries, shape = _plan_entries(stages, task_type)

    refused = _states(None) if refused is None else dict(refused)
    problems: list[str] = []
    owners: dict[str, tuple[int, int]] = {}
    normalised: list[dict] = []

    for stage_no, expected in enumerate(shape, 1):
        entry = entries[stage_no - 1]
        stage_problems: list[str] = []
        raw_workers = _plan_workers(entry, stage_no, expected, stage_problems)
        workers = [
            _collect_plan_worker(_selected_worker(worker, expected, security),
                                 stage_no, expected, worker_no, profiles_dir,
                                 stage_problems, project=project, refused=refused)
            for worker_no, worker in enumerate(raw_workers, 1)
        ]
        if expected == "report" and not stage_problems:
            # The report Stage's own rule is read only when its Workers are: a
            # Worker that failed above says nothing about who stands where, and
            # a rule guessed from a half-read Stage is a problem nobody has.
            _collect(stage_problems, _validate_report_workers, workers, stage_no)
        for worker_no, worker in enumerate(workers, 1):
            for path in worker["paths"]:
                earlier = owners.get(path)
                if earlier is None:
                    owners[path] = (stage_no, worker_no)
                    continue
                stage_problems.append(
                    f"stage {stage_no} ({expected}) worker {worker_no}: path"
                    f" {path!r} belongs to stage {earlier[0]} worker"
                    f" {earlier[1]} too — no path belongs to two Workers")
        problems.extend(stage_problems)
        normalised.append({"type": expected, "workers": workers})

    _collect(problems, _validate_acceptance, acceptance)
    # The names the Planner chose are part of the plan the Planner
    # states, so a malformed one is refused with every other problem. The
    # library itself is the queue's to judge (``planner_tools._eligible``); this
    # is the name's shape, which needs no database.
    _collect(problems, _validate_skill_names, skills)
    if problems:
        raise StagesError("\n".join(problems), problems)
    return normalised


def _validate_skill_names(skills) -> None:
    """The names a Task carries: a list of unique, well-formed skill names.

    ``None`` — the default, and what every caller that says nothing passes —
    validates exactly as before. A name's own rule is the approved skill's
    (``agentctl/skills.py``): non-empty, kebab-case, at most
    ``MAX_NAME_CHARS`` characters. The library a name must belong to is read by
    the caller that has the queue; this function is the part that needs none.
    """
    if skills is None:
        return
    if not isinstance(skills, (list, tuple)):
        raise StagesError(
            "`skills` must be a list of approved Worker skill names")
    problems: list[str] = []
    seen: set[str] = set()
    for name in skills:
        if not isinstance(name, str) or not name.strip():
            problems.append(
                f"a skill name must be a non-empty string, got {name!r}")
            continue
        name = name.strip()
        if not skill_rules._NAME.match(name):
            problems.append(f"the skill name {name!r} is not kebab-case")
        elif len(name) > skill_rules.MAX_NAME_CHARS:
            problems.append(
                f"the skill name {name!r} is over"
                f" {skill_rules.MAX_NAME_CHARS} characters")
        if name in seen:
            problems.append(f"skill {name!r} is named twice")
        seen.add(name)
    if problems:
        raise StagesError("; ".join(problems))


def _collect(problems: list[str], check, *args) -> None:
    """Run one raising check and record its refusal instead of stopping.

    Every rule keeps the shape it always had — one function, stating its problem
    once in its own words — and the collecting validator gathers what those
    functions raise. That is what keeps a single-problem plan refused with
    exactly the message it has always been refused with.
    """
    try:
        check(*args)
    except StagesError as error:
        problems.append(str(error))


def _words(types) -> str:
    return ", ".join(types[:-1]) + " and " + types[-1]


def _plan_entries(stages, task_type=DEFAULT_TASK_TYPE) -> tuple:
    """The plan's Stage entries and the shape they have, or the one refusal
    that stops the read.

    The shape — a list of exactly the Stages the Task's type allows, typed
    ``test``, ``implementation`` and ``report`` in that order for a feature —
    is checked first and alone: every other rule reads these entries, and a
    rule applied to Stages that are not the ones the plan names reports
    problems nobody has.
    """
    shapes = PLAN_SHAPES.get(task_type)
    if shapes is None:
        raise StagesError(
            f"the Task's type must be one of {', '.join(TASK_TYPES)}, got {task_type!r}")
    if task_type in TESTED_TASK_TYPES:
        if not isinstance(stages, list):
            raise StagesError("the Task plan's `stages` must be a list of three Stages")
        if len(stages) != len(PLAN_STAGE_TYPES):
            raise StagesError(
                f"the Task plan needs exactly three Stages (test, implementation,"
                f" report) — got {len(stages)}")
    elif not isinstance(stages, list):
        raise StagesError("the Task plan's `stages` must be a list of Stages")
    shape = next((candidate for candidate in shapes if len(candidate) == len(stages)),
                 None)
    if shape is None:
        raise StagesError(
            f"a {task_type} Task's Stages are "
            + " or ".join(_words(candidate) for candidate in shapes)
            + f", in that order — got {len(stages)}")
    for stage_no, expected in enumerate(shape, 1):
        entry = stages[stage_no - 1]
        if not isinstance(entry, dict):
            raise StagesError(
                f"stage {stage_no}: expected a mapping, got {type(entry).__name__}")
        actual = entry.get("type")
        if actual != expected:
            raise StagesError(
                f"stage {stage_no}: expected type {expected!r}, got {actual!r}"
                f" — the Stages are {_words(shape)}, in that order")
    return list(stages), shape


def _plan_workers(entry: dict, stage_no: int, stage_type: str,
                  problems: list[str]) -> list:
    """One Stage's Worker entries, with every problem with the Stage recorded.

    A Stage whose ``workers`` is missing, is not a list or is empty has nothing
    to check further, so it contributes its one problem and no Workers.
    """
    prefix = f"stage {stage_no} ({stage_type})"
    if "workers" not in entry:
        problems.append(f"{prefix}: `workers` is missing — every Stage names at"
                        f" least one Worker")
        return []
    raw_workers = entry["workers"]
    if not isinstance(raw_workers, list):
        problems.append(f"{prefix}: `workers` must be a list")
        return []
    if not raw_workers:
        problems.append(f"{prefix}: `workers` must be a non-empty list")
        return []
    return raw_workers


def _selected_worker(entry, stage_type: str, security: bool):
    """One Worker entry with the security mark's own selection applied.

    When the Task is a security Task, the test Stage's Workers are written by
    :data:`SECURITY_PROFILE`; that selection is the whole effect of the mark,
    and it is a copy — the Planner's own mapping is never mutated. Any other
    Worker, and every Worker of a Task that is not security, is handed back
    exactly as it came, so the ordinary plan validates byte for byte as before.
    A malformed entry is handed back too, for ``_collect_plan_worker`` to
    refuse with its own message.
    """
    if not security or stage_type != "test" or not isinstance(entry, dict):
        return entry
    return {**entry, "profile": SECURITY_PROFILE}


def _validate_report_workers(workers: list[dict], stage_no: int) -> None:
    """The report Stage: one Reporter last, the cross-check and the reviewer
    before it.

    The Stage's last Worker is the Reporter and there is exactly one of them.
    The only Workers allowed before it are the cross-check and the independent
    reviewer, each named by its profile, each at most once, in that order. Both
    are Workers of the report Stage — no fourth Stage type exists — so they
    take no ``paths``, like the Reporter, and the three-Stage shape is
    untouched.
    """
    prefix = f"stage {stage_no} (report)"
    profiles = [worker["profile"] for worker in workers]
    before = " and ".join(repr(name) for name in BEFORE_REPORTER)
    if profiles and profiles[-1] in BEFORE_REPORTER:
        raise StagesError(
            f"{prefix}: the last Worker is the {profiles[-1]!r} — the report"
            f" Stage ends with exactly one Reporter, and the cross-check and the"
            f" reviewer stand before it")
    if len(workers) > 1 + len(BEFORE_REPORTER):
        raise StagesError(
            f"{prefix}: {len(workers)} Workers — the report Stage is the single"
            f" Reporter, with at most one {before} before it")
    if report_roles(profiles) is None:
        strangers = [name for name in profiles[:-1] if name not in BEFORE_REPORTER]
        what = (f"{strangers[0]!r} stands before the Reporter" if strangers
                else f"{', '.join(map(repr, profiles[:-1]))} stand before the"
                     f" Reporter")
        raise StagesError(
            f"{prefix}: {what} — the only Workers a report Stage holds before it"
            f" are {before}, each once and in that order (and there is exactly"
            f" one Reporter)")


def _collect_plan_worker(entry, stage_no: int, stage_type: str, worker_no: int,
                         profiles_dir, problems: list[str], *, project=None,
                         refused=None) -> dict:
    """One Worker's problems, recorded, and the Worker they describe.

    ``_validate_plan_worker``'s rules, applied one at a time so that a Worker
    with two mistakes is refused with both. The Worker this returns is
    what a readable Worker is — its profile and the paths that passed — and the
    caller uses it for the overlap check and for the report Stage's own rule; a
    plan that collected any problem is never returned, so a half-read Worker
    never becomes a normalised plan.
    """
    prefix = f"stage {stage_no} ({stage_type}) worker {worker_no}"
    if not isinstance(entry, dict):
        problems.append(f"{prefix}: expected a mapping, got {type(entry).__name__}")
        return {"profile": None, "paths": []}

    profile = entry.get("profile")
    if not isinstance(profile, str) or not profile.strip():
        problems.append(f"{prefix}: `profile` is required (a name from profiles/)")
        profile = None
    else:
        profile = profile.strip()
    named = f"{prefix} ({profile})" if profile else prefix

    raw_paths = entry.get("paths")
    paths: list[str] = []
    if not isinstance(raw_paths, list) or not all(isinstance(raw, str)
                                                  for raw in raw_paths):
        problems.append(f"{named}: `paths` must be a list of path strings")
    else:
        for raw in raw_paths:
            path = raw.strip()
            if not path:
                problems.append(f"{named}: a path may not be empty")
                continue
            _collect(problems, _validate_plan_path, path, prefix, profile or "")
            paths.append(path)

        # The two Stage rules count what the Worker *declared*, not what
        # survived: a declared path that is refused is refused once, by its own
        # rule, and a second problem invented for it is a problem nobody has.
        if stage_type in ("test", "implementation") and not raw_paths:
            problems.append(f"{named}: a {stage_type} Worker needs at least one path")
        if stage_type == "report" and paths:
            problems.append(f"{named}: a report Worker takes no `paths` — got"
                            f" {paths}")

    if profile is not None:
        _collect(problems, _validate_plan_profile, profile, stage_type, prefix,
                 profiles_dir, project, refused)
    return {"profile": profile, "paths": paths}


def _validate_plan_path(path: str, prefix: str, profile: str) -> None:
    if path.startswith(("/", "\\")):
        raise StagesError(f"{prefix} ({profile}): path {path!r} must be relative")
    parts = PurePosixPath(path).parts
    if ".." in parts:
        raise StagesError(
            f"{prefix} ({profile}): path {path!r} may not contain a '..' component")
    if parts and parts[0] in RESERVED_PATH_DIRS:
        raise StagesError(
            f"{prefix} ({profile}): path {path!r} is under a reserved directory"
            f" ({', '.join(name + '/' for name in RESERVED_PATH_DIRS)})")


def _validate_plan_profile(profile: str, stage_type: str, prefix: str, profiles_dir,
                           project=None, refused=None, resolver=None) -> None:
    """One Worker's profile: it exists, serves this Stage type, and is this project's.

    The missing-file refusal is the one this validator has always given, word
    for word (the enumerator and every plan test quote it). Beside it,
    two conflicts are named: a profile that does not declare *this*
    Stage type is refused with the Stage type and the Stages the profile does
    serve, and — only when the plan names a project, because with none the
    resolver is exactly what it was — a profile scoped to another project is
    refused with the profile, its project and the Task's. A reported state
    (:func:`refused_names`) refuses the name with that state as the reason, for
    a new plan only: every caller of this function is plan-time.

    ``resolver`` is the profiles directory a *named* profile files a resolution
    for; ``profiles_dir`` is where the file is read from (they differ only when
    ``profile_names`` is asked about another directory than the validator's).
    """
    path = Path(profiles_dir) / f"{profile}.yaml"
    if not path.is_file():
        raise StagesError(
            f"{prefix}: profile {profile!r} does not exist as {path}"
            f" — the Task names it, the profile must exist")
    try:
        profile_data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        raise StagesError(f"{prefix}: profile {profile!r} is not valid YAML: {error}")

    served = _served_stages(profile_data, profile, prefix)
    if stage_type not in served:
        if len(served) == 1:
            states = f"declares stage {served[0]!r}, not {stage_type!r}"
        else:
            states = (f"does not declare the {stage_type!r} Stage type — it"
                      f" serves {', '.join(repr(value) for value in served)}")
        raise StagesError(
            f"{prefix}: profile {profile!r} {states} — a profile runs only the"
            f" Stage types it declares")

    scope = _planned_scope(profile_data, profile, prefix)
    if scope is not None and (project is None or scope != _project_scope(project)):
        raise StagesError(
            f"{prefix}: profile {profile!r} is scoped to {_scope_words(scope)}, not to"
            f" the Task's project {_none_words(project)} — a project-scoped"
            f" profile runs only on Tasks of its own project")

    state = (refused or {}).get(profile)
    if state:
        # A retirement's own reason rides beside its state, so the refusal
        # says why as well as that. The sentence is the same for every state, so
        # a value that carries a reason reads as one sentence rather than two.
        raise StagesError(
            f"{prefix}: profile {profile!r} is {state}, and a profile in that"
            f" state may not be pinned by a new plan — it stays on the plans"
            f" already filed")

    # The decision that matters, as an event the debug sink holds.
    # This module declares itself exempt from the component registry (it is pure
    # functions over a filesystem), so the event names ``stages`` as its own
    # component rather than borrowing one whose module does not emit here. It
    # cannot change the verdict: every refusal above has already been raised, and
    # ``emit`` never raises into its caller.
    debuglog.emit("stages", "stages.profile_resolved", profile=profile,
                  stage=stage_type, scope=scope, project=project,
                  resolver=str(profiles_dir))


def _scope_words(scope) -> str:
    """How a refusal spells a profile's scope: a project, or a built-in's none."""
    return "no project (built-in)" if scope is None else f"{scope}"


def _none_words(project) -> str:
    """How a refusal spells the Task's project — ``none`` when the plan names none."""
    return "none (the plan names no project)" if project is None else repr(str(project))


def _served_stages(profile_data, profile: str, prefix: str) -> list[str]:
    """The Stage types a profile declares, from ``stage`` and ``stages``.

    ``stages`` is the additive key; ``stage`` reads as a one-element list. A
    file that declares both has stated the fact twice, so the two must agree —
    ``stage`` is the first of ``stages`` — and a file that says otherwise is
    refused naming the profile.
    """
    if not isinstance(profile_data, dict):
        raise StagesError(f"{prefix}: profile {profile!r} declares no `stage`")
    single = profile_data.get("stage")
    if not isinstance(single, str) or not single.strip():
        single = None
    else:
        single = single.strip()
    listed = profile_data.get("stages")
    served: list[str] = []
    if listed is not None:
        if not isinstance(listed, (list, tuple)) or not listed:
            raise StagesError(
                f"{prefix}: profile {profile!r} declares stages {listed!r} — it"
                f" must be a non-empty list of Stage types")
        for value in listed:
            if not isinstance(value, str) or not value.strip():
                raise StagesError(
                    f"{prefix}: profile {profile!r} declares a Stage type that"
                    f" is not a name: {value!r}")
            if value.strip() not in served:
                served.append(value.strip())
        if single is not None and len(served) > 1 and served[0] != single:
            raise StagesError(
                f"{prefix}: profile {profile!r} declares stage {single!r} and"
                f" stages {served} — its `stage` is its first supported Stage,"
                f" and the two must agree")
    if single is not None and single not in served:
        served = [single] + served if served else [single]
    if not served:
        raise StagesError(f"{prefix}: profile {profile!r} declares no `stage`")
    return served


def _planned_scope(profile_data, profile: str, prefix: str):
    """A profile's scope: ``project:<slug>``, or ``None`` for a built-in.

    A value that is not a project scope is refused by name rather than read as
    "no scope": a typo must not turn a project-scoped profile into a global one.
    """
    scope = profile_data.get("scope") if isinstance(profile_data, dict) else None
    if scope is None:
        return None
    if not valid_scope(scope):
        raise StagesError(
            f"{prefix}: profile {profile!r} declares scope {scope!r}, which is"
            f" not {_SCOPE_PREFIX}<kebab-slug> — a profile is for one project, or"
            f" built-in and for none")
    return str(scope)


def _project_scope(project) -> str:
    return f"{_SCOPE_PREFIX}{str(project).strip()}"


# A profile's scope is `project:<kebab-slug>` and nothing else. The rule is
# ``agentctl.profiles``' own (``valid_scope``), imported above rather than
# restated: the loader already refuses a malformed one, and this module reads a
# file the loader may never have been handed, so it asks the same function
# rather than growing a second copy of the pattern.
_SCOPE_PREFIX = "project:"


def profile_names(profiles_dir="profiles", *, project=None,
                  conn=None) -> dict[str, list[str]]:
    """The profile names that exist for each Stage type.

    The Planner reaches the board only through its tools and has no file tools,
    so it cannot read ``profiles/`` and cannot discover which
    Worker profiles a plan may name. This is the one place that answers it, and
    it answers by *applying* :func:`_validate_plan_profile` rather than
    restating it: a file stem is offered for a Stage type exactly when a plan
    naming it for that Stage would pass validation. A profile whose YAML is
    broken, that declares no ``stage``, or that declares a Stage outside the
    three is therefore never advertised, and no name the validator accepts is
    ever hidden.

    Every type in :data:`PLAN_STAGE_TYPES` is present; a type with no profile
    maps to an empty list, which a caller must not turn into an empty schema
    ``enum`` — a schema no value satisfies is worse than one that leaves the
    refusal to ``validate_plan``, whose message names the profile.

    ``project`` narrows it the way ``validate_plan``'s own ``project``
    does: absent, every name the file system offers is offered here (today's
    behaviour); given, a profile scoped to another project is not offered.

    ``conn`` is the queue the refusal seam is asked through. Given, a
    name :func:`refused_names` reports — a retired profile today — is not
    offered either, so a Planner reading the board sees the retirement before it
    files a Task. Absent, the answer is the files' alone: the tool schemas are
    rendered without a connection and are unchanged.
    """
    refused = _states(conn)
    names: dict[str, list[str]] = {stage_type: [] for stage_type in PLAN_STAGE_TYPES}
    for path in sorted(Path(profiles_dir).glob("*.yaml")):
        for stage_type in PLAN_STAGE_TYPES:
            try:
                _validate_plan_profile(path.stem, stage_type, "", profiles_dir,
                                       project, refused, profiles_dir)
            except StagesError:
                continue
            names[stage_type].append(path.stem)
    return {stage_type: sorted(found) for stage_type, found in names.items()}


def _validate_acceptance(acceptance) -> None:
    if not isinstance(acceptance, str) or not acceptance.strip():
        raise StagesError(
            "the Acceptance Command is empty — every code Task carries one")
    if JUNIT_VARIABLE not in acceptance and JUNIT_VARIABLE_BRACED not in acceptance:
        raise StagesError(
            f"the Acceptance Command must reference {JUNIT_VARIABLE}"
            f" (its JUnit report path)")


# ---------------------------------------------------------------------------
# The Task's intent: what the Planner says, and the plan the
# server builds from it.
#
# `create_task` used to make the Planner hand-assemble Scheduler internals —
# three Stages, a profile per Worker, path ownership and a shell command — for a
# Target Project it cannot see. The Planner
# now says **what** the Task is and **where** it works; `plan_from_intent`
# builds the plan, and `validate_plan` still decides whether it may run. The
# stored plan, every rule in `validate_plan` and every reader of the plan are
# unchanged.

#: The sizes an intent may name. The size only picks a profile per Stage:
#: `small` the ``-small`` name, `normal` the plain one — and, when the name the
#: size asks for does not exist, the one that does, so a Stage with a single
#: profile is planned under either size.
SIZES = ("small", "normal")
DEFAULT_SIZE = "normal"

#: The suffix a small profile carries (`testwriter-small`).
SMALL_SUFFIX = "-small"

#: The project's Acceptance convention may supply the command `create_task`
#: uses when the Planner gives none. Its `{selector}` placeholder is resolved:
#: the Planner gives a selector instead of inventing a command, and the project
#: file declares how its tests run once.
CONVENTION_PLACEHOLDER = "{selector}"

#: The characters a `selector` may not carry. A selector is a path that is
#: filled into the project's command template, never shell syntax: a metacharacter
#: is refused before substitution, so a Planner cannot turn its selector into a
#: second command.
SHELL_METACHARACTERS = (";", "|", "&", "`", "$", "\n", "\r")


def plan_from_intent(intent, *, profiles_dir, convention=None, project=None,
                     conn=None, defaults=None, protected=()):
    """Build a code Task's plan from its intent; return ``(plan, acceptance)``.

    The intent is what the Planner actually decides:
    ``test_paths`` and ``impl_paths`` — the paths the test and implementation
    Workers own — ``size``, ``review``, an optional ``profiles`` mapping that
    pins a Stage's profile, and ``acceptance``. ``selector`` is the other way to
    name the command: it fills the project's own ``{selector}`` template.
    ``convention`` is the project's Acceptance convention, used only when the
    intent names no command.

    The returned plan is exactly the three Stage types, each with one Worker:
    the test Worker owning ``test_paths``, the implementation Worker owning
    ``impl_paths``, and the report Stage holding the single Reporter — with the
    reviewer before it when ``review`` is true. :func:`validate_plan` is then
    applied to it, unchanged, so a plan this returns is one the Scheduler can
    run. The returned acceptance is the command those rules were applied to.

    The profiles are chosen **from the profiles that exist** for each Stage:
    ``size`` prefers its own kind (``-small`` or plain) and takes the other when
    the one it asked for does not exist, and ``profiles`` overrides the choice
    for the Stage it names and nothing else. A name a caller pinned is never
    replaced: it is handed to :func:`validate_plan`, whose own message refuses
    a profile that does not exist.

    ``project`` is the Task's own project slug and is optional. Given,
    it is the project the plan is resolved for — the size chooses among the
    profiles this project may run, and every pinned name is checked against it
    with :func:`validate_plan` — and a profile scoped elsewhere is refused with
    both projects named. Absent, the plan is built and validated exactly as it
    always was.

    Every problem is collected and raised once: the intent's own — an
    empty or malformed path list, an unknown ``size``, a ``profiles`` mapping
    that names something else — together with everything :func:`validate_plan`
    finds in the plan built from it.

    ``conn`` is the queue :func:`refused_names` is asked through. Given,
    a retired profile is neither chosen by ``size`` nor accepted when pinned, and
    the refusal carries the retirement's reason. Absent, the plan is built from
    the files alone, exactly as before.

    ``defaults`` is the project's resolved settings, or ``None``. It
    answers the two things a Task may leave unsaid — the Worker of a Stage
    (``stages.<type>.profile``) and whether there is a review
    (``stages.review``) — and nothing a Task states: a pinned profile and a
    stated ``review`` are planned exactly as before. ``crosscheck`` is read the
    same way (``stages.crosscheck``): true puts the cross-check Worker first in
    the report Stage of a Task that has a test Stage.

    ``protected`` is the project's Protected Paths — the patterns the
    ``protected`` gate refuses an implementation Worker's change to. An
    ``impl_paths`` entry one of them matches is a problem here, with the others,
    instead of a Task that can only fail at that gate. ``test_paths`` is not
    matched: the test Stage's path gate does not apply them. Absent, no path is
    refused for it, exactly as before.

    ``type`` is the Task's type (:data:`TASK_TYPES`; a feature when
    absent) and decides the plan's shape: a ``refactor`` names no
    ``test_paths`` and no test file and has no test Stage; a ``protected``
    Task is the one whose ``impl_paths`` may name a Protected Path — it must
    name one — and it has a test Stage only when it names ``test_paths``.
    """
    if not isinstance(intent, dict):
        raise StagesError(
            f"a Task's intent must be a mapping, got {type(intent).__name__}")

    problems: list[str] = []
    task_type = _intent_type(intent, problems)
    test_paths = _intent_paths(intent, "test_paths", problems)
    impl_paths = _intent_paths(intent, "impl_paths", problems)
    if task_type == "protected":
        _intent_names_protected(impl_paths, protected, problems)
    else:
        _intent_protected(impl_paths, protected, problems)
    if task_type == "refactor":
        _intent_untested(test_paths, impl_paths, defaults, problems)
        test_paths = []
    size = _intent_size(intent, problems)
    review = _intent_review(intent, problems, defaults)
    tested = task_type in TESTED_TASK_TYPES or bool(test_paths)
    crosscheck = _intent_crosscheck(intent, problems, defaults)
    if crosscheck and not tested:
        if intent.get("crosscheck"):
            # Said for this Task: a refusal. The project's default alone is
            # simply not applied to a Task that has nothing to cross-check.
            problems.append(
                "`crosscheck` needs a Task with tests of its own: the cross-check"
                " appends to the test Stage's files, and this Task has no test"
                " Stage")
        crosscheck = False
    overrides = _intent_profiles(intent, problems)
    acceptance = _intent_acceptance(intent, convention, problems)
    if task_type in TESTED_TASK_TYPES and acceptance:
        _intent_changes_run_tests(impl_paths, acceptance, problems,
                                  also=test_paths)

    refused = _states(conn)
    plan = _intent_plan(test_paths=test_paths, impl_paths=impl_paths, size=size,
                        review=review, crosscheck=crosscheck, overrides=overrides,
                        profiles_dir=profiles_dir, problems=problems,
                        project=project, refused=refused, conn=conn,
                        defaults=defaults, tested=tested)
    try:
        validated = validate_plan(plan, acceptance, profiles_dir=profiles_dir,
                                  project=project, refused=refused,
                                  skills=intent.get("skills"), task_type=task_type)
    except StagesError as error:
        problems.extend(error.problems)
        validated = None

    if problems:
        raise StagesError("\n".join(problems), problems)
    return validated, acceptance


def render_body(goal, acceptance_criteria, *, previous=None) -> str:
    """The Task body the Workers read, in one fixed layout.

    The Planner writes what the Task is for and the criteria it must meet, and
    the server renders the body, so every Planner Task reads the same way: the
    goal under ``## Goal``, then each criterion as one ``- K<n>: `` line under
    ``## Acceptance criteria``. It is deterministic — no heading, bullet or byte
    depends on anything but its arguments.

    Every criterion carries its id (``agentctl/criteria.py``): one given with
    its id keeps it, one that ``previous`` — the body this one replaces — already
    had word for word keeps the id it had there, and a new one is numbered past
    every id ``previous`` used.
    """
    from . import criteria as criteria_ids

    text = (goal or "").strip()
    numbered = criteria_ids.number(acceptance_criteria or [],
                                   taken=criteria_ids.of_body(previous))
    lines = ["## Goal", "", text, "", "## Acceptance criteria", ""]
    lines.extend(f"- {key}: {criterion}" for key, criterion in numbered)
    return "\n".join(lines) + "\n"


#: The section a Task of type ``change`` carries in its goal: the rule as it
#: is, the rule as it shall be, and where the owner said so, in a quotation of
#: the owner's own words. Filing a ``change`` Task without it is refused
#: (``agentctl.planner_tools``); from a Planner session the quotation is
#: checked word for word against what the owner said or wrote
#: (``agentctl.owner_words``); and its test Worker's briefing points at it.
RULE_HEADING = "## Rule it replaces"


#: The three things the section says, each on a line of its own: the rule as
#: it is, the rule as it shall be, and where the owner said so.
RULE_LINES = 3


def states_rule(text) -> bool:
    """Whether ``text`` — a goal, or a body rendered from one — carries the
    section :data:`RULE_HEADING` with at least :data:`RULE_LINES` lines written
    under it before the next heading. The lines are not read for their words:
    the Planner writes in the owner's language."""
    inside = False
    written = 0
    for line in (text or "").splitlines():
        if line.strip() == RULE_HEADING:
            inside, written = True, 0
            continue
        if inside and line.startswith("## "):
            if written >= RULE_LINES:
                return True
            inside = False
        if inside and line.strip():
            written += 1
    return inside and written >= RULE_LINES


def _intent_paths(intent: dict, name: str, problems: list[str]) -> list[str]:
    """One path list, stripped; a shape that cannot be read is a problem.

    An absent list is handed on as empty, so the *validator* says a Worker needs
    at least one path rather than this function inventing a second wording for
    the same mistake. A value that is not a list of strings cannot be read at
    all, and is named here.
    """
    value = intent.get(name)
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        problems.append(
            f"`{name}` must be a list of path strings, got {type(value).__name__}")
        return []
    paths: list[str] = []
    for number, raw in enumerate(value, 1):
        if not isinstance(raw, str) or not raw.strip():
            problems.append(f"`{name}`[{number}] must be a non-empty path string")
            continue
        paths.append(raw.strip())
    return paths


def _intent_protected(impl_paths, protected, problems: list[str]) -> None:
    """Every ``impl_paths`` entry a Protected Path pattern matches, as a problem.

    The match is :func:`agentctl.gates.matches`, the one the ``protected`` gate
    makes on a changed path, so a path refused here is exactly a path that gate
    refuses. It is made on the entry itself: a directory that merely holds a
    protected file is a place a Worker may work in, and the file inside it stays
    the gate's business.
    """
    for path in impl_paths:
        for pattern in protected or ():
            if gates.matches(path, pattern):
                problems.append(
                    f"`impl_paths`: {path} is a protected path ({pattern}) — no"
                    f" implementation Worker may change it; a Task the owner"
                    f" allows to is filed with `type: \"protected\"`")
                break


def intent_type(intent) -> str:
    """The type an intent names, or a feature: for a caller that stores it."""
    value = intent.get("type") if isinstance(intent, dict) else None
    return value if value in TASK_TYPES else DEFAULT_TASK_TYPE


def _intent_type(intent: dict, problems: list[str]) -> str:
    """The Task's type, or a feature with one problem naming the value given."""
    value = intent.get("type")
    if value is None:
        return DEFAULT_TASK_TYPE
    if value not in TASK_TYPES:
        problems.append(
            f"`type` must be one of {', '.join(TASK_TYPES)}, got {value!r}")
        return DEFAULT_TASK_TYPE
    return value


def _intent_names_protected(impl_paths, protected, problems: list[str]) -> None:
    """A `protected` Task names at least one Protected Path, or it is not one."""
    if impl_paths and not any(gates.matches(path, pattern)
                              for path in impl_paths for pattern in protected or ()):
        problems.append(
            "`impl_paths` names no protected path — a Task that changes none is"
            " a feature or a refactor, not a protected Task")


def test_file_pattern(defaults=None) -> str:
    """The project's pattern for a test file (``gates.refactor.tests``)."""
    value = defaults.get("gates.refactor.tests") if defaults is not None else None
    return value or TEST_FILE


def _intent_untested(test_paths, impl_paths, defaults, problems: list[str]) -> None:
    """A refactor names no ``test_paths`` and none of its paths is a test file."""
    if test_paths:
        problems.append(
            "a refactor changes no test file — name no `test_paths`; the tests"
            " that are there are what proves it")
    pattern = re.compile(test_file_pattern(defaults))
    for path in impl_paths:
        if pattern.search(path):
            problems.append(
                f"`impl_paths`: {path} is a test file — a refactor changes none")


#: A Python test module as pytest collects one by default.
_TEST_MODULE = re.compile(r"(^|/)(test_[^/]*|[^/]*_test)\.py$")


def runs(acceptance: str, path: str) -> bool:
    """Whether an Acceptance Command runs the tests of one file: it names the
    file, a test in it, or a directory above it — or names no file at all and
    so runs the whole suite."""
    import shlex
    try:
        words = shlex.split(acceptance)
    except ValueError:
        words = acceptance.split()
    named = [word.split("::", 1)[0].rstrip("/") for word in words
             if not word.startswith("-") and "$" not in word and "=" not in word
             and ("/" in word or word.endswith(".py") or word in (".", "tests", "test"))]
    if not named:
        return True
    return any(word in (".", "") or path == word or path.startswith(word + "/")
               for word in named)


def _intent_changes_run_tests(impl_paths, acceptance, problems: list[str], *,
                              also=()) -> None:
    """A feature whose implementation changes a test its Acceptance Command
    runs is refused: that test is never red before the change, and the
    implementation would be judged by a test it wrote itself.

    This is where a pure repair of tests is turned away (Task 116 of
    2026-12-13: a broken test helper, its file in `impl_paths` and in the
    Acceptance Command; every attempt was refused by the matrix). The sentence
    names the way that proves such a repair: the helper is code like any
    other, a new test of it fails first, and the tests that use it are not
    what judges it.
    """
    for path in impl_paths:
        # A path in both lists is the overlap rule's, said once there.
        if path not in also and _TEST_MODULE.search(path) and runs(acceptance, path):
            problems.append(
                f"`impl_paths`: {path} is a test file the Acceptance Command runs —"
                f" a test the implementation changes is never red first. A test"
                f" that changes goes in `test_paths`, where it must fail before the"
                f" implementation; a broken test helper is repaired like code: a"
                f" new test of the helper in a new file under `test_paths`, failing"
                f" while the helper is wrong, the helper's file under `impl_paths`,"
                f" and an Acceptance Command that runs the new file only")


def _intent_size(intent: dict, problems: list[str]) -> str:
    """The size, or the default with one problem naming the value given."""
    value = intent.get("size")
    if value is None:
        return DEFAULT_SIZE
    if value not in SIZES:
        problems.append(f"`size` must be one of {', '.join(SIZES)}, got {value!r}")
        return DEFAULT_SIZE
    return value


def _intent_review(intent: dict, problems: list[str], defaults=None) -> bool:
    """Whether the report Stage holds the reviewer before the Reporter."""
    value = intent.get("review")
    if value is None:
        return bool(defaults.get("stages.review")) if defaults is not None else False
    if not isinstance(value, bool):
        problems.append(f"`review` must be true or false, got {value!r}")
        return False
    return value


def _intent_crosscheck(intent: dict, problems: list[str], defaults=None) -> bool:
    """Whether the report Stage holds the cross-check before everything else.

    The Task's word, then the project's (``stages.crosscheck``), then no."""
    value = intent.get("crosscheck")
    if value is None:
        return bool(defaults.get("stages.crosscheck")) if defaults is not None else False
    if not isinstance(value, bool):
        problems.append(f"`crosscheck` must be true or false, got {value!r}")
        return False
    return value


def _intent_profiles(intent: dict, problems: list[str]) -> dict[str, str]:
    """The Stage-to-profile overrides the intent pins, keyed by Stage type."""
    value = intent.get("profiles")
    if value is None:
        return {}
    if not isinstance(value, dict):
        problems.append(
            "`profiles` must be a mapping of Stage type to profile name")
        return {}
    overrides: dict[str, str] = {}
    for stage_type, name in value.items():
        if stage_type not in PLAN_STAGE_TYPES:
            problems.append(
                f"`profiles` names {stage_type!r} — the Stage types are"
                f" {', '.join(PLAN_STAGE_TYPES)}")
            continue
        if not isinstance(name, str) or not name.strip():
            problems.append(
                f"`profiles`[{stage_type!r}] must be a non-empty profile name")
            continue
        overrides[stage_type] = name.strip()
    return overrides


def _intent_selector(intent: dict, problems: list[str]) -> str | None:
    """The `selector` the project's command template is filled with.

    A path and nothing else: a value that is not a non-empty string is a
    problem, and so is one carrying a shell metacharacter, because the template
    is filled and the result becomes the one command the gate runs. The refusal
    is recorded rather than raised, so it joins the intent's other problems in
    one answer.
    """
    value = intent.get("selector")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        problems.append("`selector` must be a non-empty string")
        return None
    value = value.strip()
    for character in SHELL_METACHARACTERS:
        if character in value:
            problems.append(
                f"`selector` contains a shell metacharacter {character!r} and"
                f" is not filled into the Acceptance Command: {value!r}")
            return None
    return value


def _intent_acceptance(intent: dict, convention, problems: list[str]):
    """The command the Task is graded by: the intent's own, else the project's.

    The intent's command wins, verbatim and unstripped-of-nothing but its edges.
    The convention is read only when the intent names none: a ``command``
    carrying ``{selector}`` is filled from the intent's own selector, and one
    without the placeholder is used as it stands. A selector with no convention
    to fill, a convention that needs a selector the intent did not give, and a
    selector that carries shell syntax are each one recorded problem, so the
    refusal names the mistake instead of leaving an empty command to be refused
    later without saying why.
    """
    explicit = intent.get("acceptance")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()

    given = intent.get("selector") is not None
    selector = _intent_selector(intent, problems)

    command = convention
    if isinstance(convention, dict):
        command = convention.get("command")

    if isinstance(command, str) and CONVENTION_PLACEHOLDER in command:
        if selector is None:
            if not given:
                problems.append(
                    f"the project's Acceptance convention needs a `selector` to"
                    f" fill its {CONVENTION_PLACEHOLDER} placeholder, and this"
                    f" Task names none")
            return None
        return command.replace(CONVENTION_PLACEHOLDER, selector)

    if isinstance(command, str) and command.strip():
        return command.strip()

    if selector is not None:
        problems.append(
            "`selector` was given but the project has none — the project"
            " declares no Acceptance convention, so the Acceptance Command must"
            " be given (`acceptance`)")
    return None


def _intent_plan(*, test_paths, impl_paths, size, review, overrides,
                 profiles_dir, problems: list[str], project=None,
                 refused=None, conn=None, defaults=None, tested=True,
                 crosscheck=False) -> list[dict]:
    """The three-Stage plan the intent describes, before it is validated.

    ``project`` narrows which profiles ``size`` may choose — only those this
    project can run — so an intent that pins nothing never picks a profile
    ``validate_plan`` is about to refuse for another project. ``conn``
    narrows the same choice the same way for a profile the queue reports as
    retired: the size never picks a name a new plan may not pin.
    """
    profiles_by_stage = profile_names(profiles_dir, project=project, conn=conn)
    # A plan with no test Stage chooses no test profile: one pinned for it
    # is simply not used, and one that does not exist is nobody's problem.
    chosen = {stage_type: _intent_profile(stage_type, size, overrides,
                                          profiles_by_stage, problems, defaults)
              for stage_type in (PLAN_STAGE_TYPES if tested else UNTESTED_STAGE_TYPES)}

    report_workers = []
    if crosscheck and tested:
        report_workers.append({"profile": CROSSCHECK_PROFILE, "paths": []})
    if review:
        report_workers.append({"profile": REVIEWER_PROFILE, "paths": []})
    report_workers.append({"profile": chosen["report"], "paths": []})

    untested = [
        {"type": "implementation", "workers": [
            {"profile": chosen["implementation"], "paths": list(impl_paths)}]},
        {"type": "report", "workers": report_workers},
    ]
    if not tested:
        return untested
    return [{"type": "test", "workers": [
        {"profile": chosen["test"], "paths": list(test_paths)}]}] + untested


def _intent_profile(stage_type: str, size: str, overrides: dict[str, str],
                    profiles_by_stage: dict[str, list[str]],
                    problems: list[str], defaults=None):
    """One Stage's profile: the pinned name, the project's default, or the size's own.

    The order is the Task's word, then the project's, then the engine's. With
    neither, the size chooses among the **shipped** profiles first: a specialist
    a project owns runs only in a Task that names it, so it is not what
    an unpinned Stage falls back to — the alphabetically first name once made
    ``api-expert`` the test-writer and the implementer of every Task of its
    project. Where a Stage has no shipped profile at all, the ones that exist
    are still chosen from, so such a Stage can be planned.
    """
    if stage_type in overrides:
        return overrides[stage_type]

    names = profiles_by_stage.get(stage_type) or []
    setting = f"stages.{stage_type}.profile"
    preferred = defaults.get(setting) if defaults is not None else None
    if preferred:
        if preferred in names:
            return preferred
        problems.append(
            f"the project's setting `{setting}` names {preferred!r}, which is not"
            f" a profile this project can run for a {stage_type} Stage — choose one"
            f" of {', '.join(names) or '(none)'}, or clear the setting")
        return None
    if stage_type == "report":
        # The Workers that stand before the Reporter are never the Reporter.
        names = [name for name in names if name not in BEFORE_REPORTER]
    names = [name for name in names if is_builtin(name)] or names
    small = sorted(name for name in names if name.endswith(SMALL_SUFFIX))
    plain = sorted(name for name in names if not name.endswith(SMALL_SUFFIX))
    if size == "small":
        return small[0] if small else (plain[0] if plain else None)
    return plain[0] if plain else (small[0] if small else None)


# ---------------------------------------------------------------------------
# The docs Task's units: what a docs Task may rewrite, and what
# each unit it names covers. A docs Task has no Task plan — its `docs` and
# `report` Stages are built by the SQL function that creates it — so this is
# the one thing the Planner's tool and the panel's Refresh action validate
# before the Task reaches the queue.

# A unit is Markdown, under the project's docs directory; the changelog
# fragments live in `<docs_dir>/changes/` and belong to the Scheduler.
DOCS_SUFFIX = ".md"
DOCS_CHANGES_DIR = "changes"
DEFAULT_DOCS_DIR = "docs"


def validate_docs_units(units, *, docs_dir) -> list[dict]:
    """Validate one docs Task's units; return them normalised.

    ``units`` is the Planner's or the panel's JSON: a non-empty list of
    ``{"path", "covers"}`` mappings. Every ``path`` is a Markdown file under
    ``docs_dir`` and not under ``docs_dir/changes/`` — the changelog fragments
    the Scheduler writes itself — and no path is named twice. ``covers`` is
    either absent, which keeps the globs the unit's own front matter already
    declares, or a non-empty list of relative globs. Raises
    :class:`StagesError`, naming the problem, when the Scheduler could not
    stamp what the Task names; a docs Task that is refused never reaches the
    queue, and nothing here reads the project's repository.
    """
    if not isinstance(units, list):
        raise StagesError("a docs Task's `units` must be a list of mappings")
    if not units:
        raise StagesError("a docs Task names at least one unit")

    directory = (docs_dir or "").strip().strip("/") or DEFAULT_DOCS_DIR
    prefix = directory + "/"
    changes = f"{prefix}{DOCS_CHANGES_DIR}/"

    seen: set[str] = set()
    normalised: list[dict] = []
    for number, entry in enumerate(units, 1):
        if not isinstance(entry, dict):
            raise StagesError(
                f"unit {number}: expected a mapping, got {type(entry).__name__}")
        path = _validate_docs_path(entry.get("path"), number, directory, prefix,
                                   changes)
        if path in seen:
            raise StagesError(
                f"unit {number}: path {path!r} is named twice — a docs Task"
                f" names each unit once")
        seen.add(path)
        normalised.append({"path": path,
                           "covers": _validate_docs_covers(entry.get("covers"),
                                                           number, path)})
    return normalised


def _validate_docs_path(raw, number: int, directory: str, prefix: str,
                        changes: str) -> str:
    """One unit's path: a Markdown file under the docs directory, once."""
    if not isinstance(raw, str) or not raw.strip():
        raise StagesError(
            f"unit {number}: `path` is required and must be a non-empty string")
    path = raw.strip()
    if path.startswith(("/", "\\")):
        raise StagesError(f"unit {number}: path {path!r} must be relative")
    if ".." in PurePosixPath(path).parts:
        raise StagesError(
            f"unit {number}: path {path!r} may not contain a '..' component")
    if not path.endswith(DOCS_SUFFIX):
        raise StagesError(
            f"unit {number}: path {path!r} is not a Markdown file"
            f" ({DOCS_SUFFIX}) — a unit is a Markdown file")
    if not path.startswith(prefix):
        raise StagesError(
            f"unit {number}: path {path!r} is not under the project's docs"
            f" directory {directory}/")
    if path.startswith(changes):
        raise StagesError(
            f"unit {number}: path {path!r} is a changelog fragment —"
            f" {directory}/{DOCS_CHANGES_DIR}/ holds the Scheduler's own files")
    return path


def _validate_docs_covers(value, number: int, path: str):
    """One unit's covers: absent, or a non-empty list of relative globs."""
    if value is None:
        return None
    if not isinstance(value, (list, tuple)) or not value:
        raise StagesError(
            f"unit {number} ({path}): `covers` must be a non-empty list of"
            f" relative globs, or absent to keep the unit's own")
    covers: list[str] = []
    for cover in value:
        if not isinstance(cover, str) or not cover.strip():
            raise StagesError(
                f"unit {number} ({path}): every cover must be a non-empty string")
        text = cover.strip()
        if text.startswith(("/", "\\")):
            raise StagesError(
                f"unit {number} ({path}): cover {text!r} must be relative")
        if ".." in PurePosixPath(text).parts:
            raise StagesError(
                f"unit {number} ({path}): cover {text!r} may not contain a"
                f" '..' component")
        covers.append(text)
    return covers


# --- new Documentation Units a code Task names ------------------------------------
#
# A code Task that adds a module makes no unit stale, because no unit covers the
# new files. The Planner names the new unit in the Task instead: its path under
# the project's docs directory and the globs it covers. The list is rendered
# into the Task's body under its own heading, so it is part of the
# Specification the owner approves and its hash; the Scheduler reads it back
# from the body it runs, and the docs Worker of that code Task writes each unit
# it names and no other.

#: The heading the new units stand under in a code Task's body.
NEW_UNITS_HEADING = "## New documentation units"

# One rendered line: the path and each glob as a code span.
_NEW_UNIT_LINE = re.compile(r"^- `(?P<path>[^`]+)` covers (?P<covers>`[^`]+`(?:, `[^`]+`)*)\s*$")
_CODE_SPAN = re.compile(r"`([^`]+)`")
# A path or a glob is written in a code span on one line: a backtick or a line
# break would end it.
_UNSPANNABLE = re.compile(r"[`\r\n]")
# A unit is named by its path, never by a pattern.
_PATTERN = re.compile(r"[*?\[\]]")


def validate_new_units(units, *, docs_dir) -> list[dict]:
    """Validate the new units one code Task names; return them normalised.

    ``units`` is the Planner's JSON: absent, or a list of ``{"path", "covers"}``
    mappings. Every ``path`` is a Markdown file under ``docs_dir`` and not under
    ``docs_dir/changes/``, as a docs Task's are, and is named once; ``covers``
    is required, a non-empty list of relative globs, because nothing else could
    say what a unit that does not exist yet documents. Every problem is
    collected and raised once as :class:`StagesError`. Whether a path exists
    already is the caller's question: nothing here reads a repository.
    """
    if units is None:
        return []
    if not isinstance(units, list):
        raise StagesError("must be a list of {\"path\", \"covers\"} mappings")
    directory = (docs_dir or "").strip().strip("/") or DEFAULT_DOCS_DIR
    prefix = directory + "/"
    changes = f"{prefix}{DOCS_CHANGES_DIR}/"
    problems: list[str] = []
    seen: set[str] = set()
    normalised: list[dict] = []
    for number, entry in enumerate(units, 1):
        if not isinstance(entry, dict):
            problems.append(f"unit {number}: expected a mapping, got"
                            f" {type(entry).__name__}")
            continue
        try:
            path = _validate_docs_path(entry.get("path"), number, directory, prefix,
                                       changes)
            if _UNSPANNABLE.search(path):
                raise StagesError(f"unit {number}: path {path!r} may not hold a"
                                  f" backtick or a line break")
            if _PATTERN.search(path):
                raise StagesError(f"unit {number}: path {path!r} is a pattern — a new"
                                  f" unit is named by its one path, without * ? [ ]")
            if path in seen:
                raise StagesError(f"unit {number}: path {path!r} is named twice")
            if entry.get("covers") is None:
                raise StagesError(f"unit {number} ({path}): `covers` is required —"
                                  f" the globs of the source paths the new unit"
                                  f" documents")
            covers = _validate_docs_covers(entry.get("covers"), number, path)
            for cover in covers:
                if _UNSPANNABLE.search(cover):
                    raise StagesError(f"unit {number} ({path}): cover {cover!r} may"
                                      f" not hold a backtick or a line break")
        except StagesError as error:
            problems.extend(error.problems)
            continue
        seen.add(path)
        normalised.append({"path": path, "covers": covers})
    if problems:
        raise StagesError("\n".join(problems), problems)
    return normalised


def with_new_units(body, units) -> str:
    """``body`` with its new-units section replaced by one listing ``units``.

    Any section the body already holds is taken out first, so the section is
    written once and last; an empty ``units`` leaves the body without one. The
    rest of the body is unchanged byte for byte.
    """
    kept = _without_new_units(body or "")
    if not units:
        return kept
    lines = [NEW_UNITS_HEADING, ""]
    lines += [f"- `{unit['path']}` covers "
              + ", ".join(f"`{cover}`" for cover in unit["covers"])
              for unit in units]
    return kept.rstrip("\n") + "\n\n" + "\n".join(lines) + "\n"


def new_units_of(body) -> list[dict]:
    """The new units a Task's body names, as :func:`with_new_units` wrote them.

    Only the lines of the section's own form are read; anything else under the
    heading is not a unit. A body with no section names none.
    """
    found: list[dict] = []
    inside = False
    for line in (body or "").splitlines():
        if line.strip() == NEW_UNITS_HEADING:
            inside = True
            continue
        if inside and line.startswith("## "):
            inside = False
        if not inside:
            continue
        match = _NEW_UNIT_LINE.match(line)
        if match is None:
            continue
        path = match.group("path")
        if any(unit["path"] == path for unit in found):
            continue
        found.append({"path": path,
                      "covers": _CODE_SPAN.findall(match.group("covers"))})
    return found


def _without_new_units(body: str) -> str:
    """``body`` with its new-units section, heading to the next heading, removed."""
    lines = body.splitlines(keepends=True)
    if not any(line.strip() == NEW_UNITS_HEADING for line in lines):
        return body
    kept: list[str] = []
    inside = False
    for line in lines:
        if line.strip() == NEW_UNITS_HEADING:
            inside = True
            continue
        if inside and line.startswith("## "):
            inside = False
        if not inside:
            kept.append(line)
    text = "".join(kept)
    return text.rstrip("\n") + "\n" if text.strip() else text


# --- the intended architecture a code Task states -----------------------------------
#
# The Architecture Model on the default branch holds only what was merged; a plan
# is never written into it. What a Task is meant to add to it lives in the Task:
# the Planner may state the elements (an identifier, the element it stands in,
# the path globs it maps) and the relationships (their two ends) the Task
# intends. The statement is rendered into the Task's body under its own heading,
# so every Worker reads it and the owner approves it with the Specification and
# its hash; the Scheduler reads it back from the body it runs, and compares it
# with what the Model Worker added — planned against built. A section the goal
# holds is taken out before the server writes its own, so a goal cannot forge
# one. Whether an element it names exists is the caller's question: nothing here
# reads the queue.

#: The heading the statement stands under in a code Task's body.
INTENDED_HEADING = "## Intended architecture"

#: The keys a statement holds.
INTENDED_KEYS = ("elements", "relationships")

#: The longest identifier a statement may name, in characters.
IDENTIFIER_LIMIT = 200

_INTENDED_ELEMENT = re.compile(
    r"^- element `(?P<identifier>[^`]+)`"
    r" (?:in `(?P<parent>[^`]+)`|at the top level)"
    r" covers (?P<paths>no path|`[^`]+`(?:, `[^`]+`)*)\s*$")
# Every character a line of the body may break at: an identifier or a glob
# holding one would end the section's line, and the section, early.
_INTENDED_UNSPANNABLE = re.compile("[`\r\n\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")
_INTENDED_RELATIONSHIP = re.compile(
    r"^- relationship `(?P<source>[^`]+)` -> `(?P<destination>[^`]+)`\s*$")


def _intended_name(value, where: str, field: str, *, required: bool = True):
    """One identifier of a statement: a short string a code span can hold."""
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        if not required:
            raise StagesError(f"{where}: `{field}` must be a non-empty string, or"
                              f" absent for an element at the top level")
        raise StagesError(f"{where}: `{field}` is required and must be a non-empty"
                          f" string")
    name = value.strip()
    if _INTENDED_UNSPANNABLE.search(name):
        raise StagesError(f"{where}: {field} {name!r} may not hold a backtick or a"
                          f" line break")
    if len(name) > IDENTIFIER_LIMIT:
        raise StagesError(f"{where}: {field} {name[:40]!r}… is longer than"
                          f" {IDENTIFIER_LIMIT} characters")
    return name


def _intended_paths(value, where: str) -> list[str]:
    """One element's path globs: a list, empty for an element that maps no code."""
    if not isinstance(value, (list, tuple)):
        raise StagesError(f"{where}: `paths` is required — a list of the relative"
                          f" path globs the element maps, [] for one that maps no"
                          f" code")
    paths: list[str] = []
    problems: list[str] = []
    for glob in value:
        if not isinstance(glob, str) or not glob.strip():
            problems.append(f"{where}: every path glob must be a non-empty string")
            continue
        text = glob.strip()
        if text.startswith(("/", "\\")):
            problems.append(f"{where}: path glob {text!r} must be relative")
        elif ".." in PurePosixPath(text).parts:
            problems.append(f"{where}: path glob {text!r} may not contain a '..'"
                            f" component")
        elif _INTENDED_UNSPANNABLE.search(text):
            problems.append(f"{where}: path glob {text!r} may not hold a backtick or"
                            f" a line break")
        else:
            paths.append(text)
    if problems:
        raise StagesError("\n".join(problems), problems)
    return paths


def validate_intended(statement) -> dict:
    """Validate the intended architecture one code Task states; return it
    normalised as ``{"elements": [...], "relationships": [...]}``.

    ``statement`` is the Planner's JSON: absent, or a mapping with
    ``elements`` — each ``{"identifier", "parent", "paths"}``, ``parent``
    absent for an element at the top level and ``paths`` a list of relative
    globs, empty for one that maps no code — and ``relationships`` — each
    ``{"from", "to"}``. An identifier is named once, a relationship once. Every
    problem is collected and raised once as :class:`StagesError`.
    """
    empty = {"elements": [], "relationships": []}
    if statement is None:
        return empty
    if not isinstance(statement, dict):
        raise StagesError("must be a mapping {\"elements\": [...],"
                          " \"relationships\": [...]}")
    problems: list[str] = []
    for key in statement:
        if key not in INTENDED_KEYS:
            problems.append(f"unknown key {key!r}: a statement holds `elements` and"
                            f" `relationships`")
    elements: list[dict] = []
    relationships: list[dict] = []
    raw_elements = statement.get("elements")
    raw_relationships = statement.get("relationships")
    if raw_elements is not None and not isinstance(raw_elements, list):
        problems.append("`elements` must be a list of {\"identifier\", \"parent\","
                        " \"paths\"} mappings")
        raw_elements = None
    if raw_relationships is not None and not isinstance(raw_relationships, list):
        problems.append("`relationships` must be a list of {\"from\", \"to\"}"
                        " mappings")
        raw_relationships = None
    seen: set[str] = set()
    for number, entry in enumerate(raw_elements or (), 1):
        where = f"element {number}"
        if not isinstance(entry, dict):
            problems.append(f"{where}: expected a mapping, got {type(entry).__name__}")
            continue
        found: list[str] = []
        try:
            identifier = _intended_name(entry.get("identifier"), where, "identifier")
        except StagesError as error:
            problems.extend(error.problems)
            identifier = None
        if identifier is not None:
            if identifier in seen:
                found.append(f"{where}: identifier {identifier!r} is named twice")
            seen.add(identifier)
            where = f"{where} ({identifier})"
        try:
            parent = _intended_name(entry.get("parent"), where, "parent",
                                    required=False)
            if parent is not None and parent == identifier:
                raise StagesError(f"{where}: an element cannot stand in itself")
        except StagesError as error:
            found.extend(error.problems)
            parent = None
        try:
            paths = _intended_paths(entry.get("paths"), where)
        except StagesError as error:
            found.extend(error.problems)
            paths = []
        if identifier is None or found:
            problems.extend(found)
            continue
        elements.append({"identifier": identifier, "parent": parent, "paths": paths})
    pairs: set[tuple] = set()
    for number, entry in enumerate(raw_relationships or (), 1):
        where = f"relationship {number}"
        if not isinstance(entry, dict):
            problems.append(f"{where}: expected a mapping, got {type(entry).__name__}")
            continue
        ends = []
        for field in ("from", "to"):
            try:
                ends.append(_intended_name(entry.get(field), where, field))
            except StagesError as error:
                problems.extend(error.problems)
        if len(ends) != 2:
            continue
        if tuple(ends) in pairs:
            problems.append(f"{where}: {ends[0]} -> {ends[1]} is named twice")
            continue
        pairs.add(tuple(ends))
        relationships.append({"from": ends[0], "to": ends[1]})
    if problems:
        raise StagesError("\n".join(problems), problems)
    return {"elements": elements, "relationships": relationships}


def states_intended(statement) -> bool:
    """Whether a normalised statement names anything at all."""
    return bool(statement and (statement.get("elements")
                               or statement.get("relationships")))


def intended_identifiers(statement) -> list[str]:
    """The identifiers a statement's elements carry, in its order."""
    return [element["identifier"] for element in (statement or {}).get("elements") or ()]


def with_intended(body, statement) -> str:
    """``body`` with its intended-architecture section replaced by one stating
    ``statement``.

    Any section the body already holds — the goal's own included — is taken out
    first, so the section is written once and last; an empty statement leaves
    the body without one. The rest of the body is unchanged byte for byte.
    """
    kept = _without_section(body or "", INTENDED_HEADING)
    if not states_intended(statement):
        return kept
    lines = [INTENDED_HEADING, ""]
    for element in statement.get("elements") or ():
        where = (f"in `{element['parent']}`" if element.get("parent")
                 else "at the top level")
        covers = (", ".join(f"`{glob}`" for glob in element["paths"])
                  if element.get("paths") else "no path")
        lines.append(f"- element `{element['identifier']}` {where} covers {covers}")
    for relationship in statement.get("relationships") or ():
        lines.append(f"- relationship `{relationship['from']}` ->"
                     f" `{relationship['to']}`")
    return kept.rstrip("\n") + "\n\n" + "\n".join(lines) + "\n"


def intended_of(body) -> dict:
    """The statement a Task's body holds, as :func:`with_intended` wrote it.

    Only the lines of the section's own form are read; anything else under the
    heading is not part of it. A body with no section states nothing.
    """
    elements: list[dict] = []
    relationships: list[dict] = []
    inside = False
    for line in (body or "").splitlines():
        if line.strip() == INTENDED_HEADING:
            inside = True
            continue
        if inside and line.startswith("## "):
            inside = False
        if not inside:
            continue
        match = _INTENDED_ELEMENT.match(line)
        if match is not None:
            identifier = match.group("identifier")
            if any(element["identifier"] == identifier for element in elements):
                continue
            paths = ([] if match.group("paths") == "no path"
                     else _CODE_SPAN.findall(match.group("paths")))
            elements.append({"identifier": identifier, "parent": match.group("parent"),
                             "paths": paths})
            continue
        match = _INTENDED_RELATIONSHIP.match(line)
        if match is not None:
            pair = {"from": match.group("source"), "to": match.group("destination")}
            if pair not in relationships:
                relationships.append(pair)
    return {"elements": elements, "relationships": relationships}


def _without_section(body: str, heading: str) -> str:
    """``body`` with every section under ``heading``, to the next heading,
    removed."""
    lines = body.splitlines(keepends=True)
    if not any(line.strip() == heading for line in lines):
        return body
    kept: list[str] = []
    inside = False
    for line in lines:
        if line.strip() == heading:
            inside = True
            continue
        if inside and line.startswith("## "):
            inside = False
        if not inside:
            kept.append(line)
    text = "".join(kept)
    return text.rstrip("\n") + "\n" if text.strip() else text
