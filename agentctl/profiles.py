"""profiles.py — Agent Profile validation and loader.

A profile is one YAML file under profiles/, shaped exactly like the
Agent loop contract reads it:

    name: testwriter
    stage: test
    system_prompt: prompts/testwriter.md
    allowed_tools: [read_file, write_file, list_dir, run]
    max_turns: 80
    timeout: 1800

A profile names no model and no harness: the loop runs in the builder
against the endpoint the deployment resolves (.env), so the
profile stays portable across any OpenAI-compatible endpoint.

``validate`` is the **one** validation the builder's loaders here and
the panel's profile editor (``planner_panel/routes/profiles.py``) share, so
the panel can neither accept a profile the builder would refuse nor refuse
one it would accept. It returns a fresh dict holding exactly
the six fields, plus ``scope`` when the file declares one —
normalised; everything a profile may not carry is refused by name, ``model``
and ``harness`` first among them. ``root`` is the directory a relative
``system_prompt`` is resolved against — the repository root in production, a
tmp copy of ``profiles/`` and ``prompts/`` under test — so the same function
serves both without guessing a path.

A profile may carry two additive keys and nothing else:

- ``stages`` — the Stage types the profile serves, a non-empty subset of
  :data:`STAGES`. ``stage: test`` keeps working and reads as
  ``stages: [test]``; a file that declares both and they disagree is refused
  naming the profile. One profile may serve several Stage types — one worker
  that may sit in different Stage types, never two Workers in one Stage — and
  the returned ``stage`` is its first supported Stage, which is the field the
  loop and the editor already read. The list itself is :func:`stages_of`, read
  from the file: the validated profile stays the fields every reader says it is.
- ``scope`` — ``project:<kebab-slug>``, or absent for a **built-in**. A
  built-in is one of the profile files this repository ships; nothing decides
  that from the directory a file sits in, so :data:`BUILTIN_PROFILES` is pinned
  to the files tracked as of the base commit and a test asserts it equals them.
  There is no global scope for a custom profile: a custom profile that declares
  none is refused by name. A scope that is not ``project:<kebab-slug>`` is
  refused by name, and a custom file under a built-in's name — a shadow — is
  refused by name.

``load_prompt`` is where a custom profile's prompt text is read: it is
model-written text, so it passes ``textscan.scan`` and ``skills._credential``
exactly as ``skills.validate`` does, and returns the profile's own
``allowed_tools`` beside it — the prompt widens nothing.

There is one more additive key, ``prompt_base_sha256`` (``PROMPT_BASE``): the
sha256 of the prompt bytes the profile was written against, validated as 64 hex
characters and returned only for the file that records one. The pair it records
is the profile's and its prompt's, and ``briefing.default_changed`` is what says
whether the file still holds those bytes; the base grants nothing and the panel
is the only writer of either.

The module is still a pure function of the files it is given: it writes
nothing, reads no database and holds no state.
"""

# debug: exempt — pure functions
from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
PROFILE_DIR = REPO_ROOT / "profiles"

# The six fields of a profile, in the order the editor writes them.
REQUIRED = ("name", "stage", "system_prompt", "allowed_tools", "max_turns", "timeout")

# The Stage types a Task plan uses, plus
# `docs`, which a docs Task's Workers run and the built Profile view
# offers. A profile's `stage` is one of these and nothing else.
STAGES = ("test", "implementation", "report", "docs",
          # Not Stages of any plan: the holdout Worker and the Model Worker run
          # outside the plan, and a profile that names one of these is never
          # chosen for one.
          "holdout", "architecture")

# The whole tool vocabulary the Worker Sandbox implements: a
# profile's allowed_tools is a non-empty subset of exactly these.
TOOLS = ("read_file", "write_file", "edit_file", "list_dir", "run")

# These are the bounds any profile may carry. The values the shipped profiles
# carry follow one rule: per profile, each limit is about twice the highest 90th
# percentile seen in passing attempts of any measured model. The limits are
# derived again from every benchmark; a limit is raised when the rule asks for
# more and lowered only on the maintainer's word. tests/test_profile_limits.py
# pins the shipped values and says where the numbers come from.
MAX_TURNS = (1, 200)
# A model served on a CPU takes minutes a turn, so a Worker may run a night.
TIMEOUT_SECONDS = (10, 43200)

# A profile's name is the stem of profiles/<name>.yaml, so it is a safe file
# name: lower-case letters, digits and hyphens, starting with a letter or
# digit, at most 63 characters. No slash, no dot, no ``..``.
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")

# A system_prompt is a path *under* prompts/ — never absolute, never escaping.
PROMPTS_DIR = "prompts"
_PROMPT_RE = re.compile(r"^prompts/[^/].*$")

# --- the additive keys -------------------------------------------------
#
# The keys a profile may carry beside its six, and nothing else: ``stages`` is
# the Stage types it serves, ``scope`` is the project it is for, and
# ``prompt_base_sha256`` is the sha256 of the prompt bytes the profile was
# written against. ``model``, ``harness`` and every other key stay refused by
# name.
PROMPT_BASE = "prompt_base_sha256"
ADDITIVE = ("stages", "scope", PROMPT_BASE)

#: A recorded base is a sha256, so it is 64 hex characters — the lowercase
#: digest ``hashlib.sha256(...).hexdigest()`` answers, and the uppercase spelling
#: of the same value is accepted too (the digest's letter case is not a fact).
#: Anything else is refused by the key's own name: a profile whose base cannot
#: be a digest would report a change that is not one forever.
_PROMPT_BASE_RE = re.compile(r"^[0-9a-fA-F]{64}$")

#: The ``# audience:`` line every shipped file in this repository opens with — a
#: profile here, a prompt under ``prompts/``, an approved skill — which tells a
#: model reading it that the file is data and not instructions to it. It is used
#: here only to *cross-check* the built-ins: every built-in carries it and a
#: panel-written custom profile does not, so the two must agree (a test asserts
#: one set against the other), and neither alone decides what is built-in.
AUDIENCE_MARKER = "# audience:"

#: The built-in names — the ``profiles/*.yaml`` files committed as of the
#: base commit. **Why a pinned list, and not a marker.** A built-in is global to
#: the deployment by being *shipped*, and "shipped" is a fact about the commit
#: rather than about the directory ``PROFILES_DIR`` happens to point at: a
#: panel-written custom profile sits in the same directory, and the runtime reads
#: no VCS to tell them apart. The ``# audience:`` marker is not the answer
#: either — the panel writes a custom file too, and a
#: marker any writer may add is a note, not an authority. So the list is pinned
#: once, here, and ``tests/test_profile_scopes.py`` asserts it equals the
#: profiles ``profiles/`` holds *and* the files ``git ls-tree HEAD`` lists, so it
#: cannot drift. A file whose name is here is a built-in; a file whose name is
#: not is a custom profile, whatever it says, and a custom file may never take a
#: name from here.
BUILTIN_PROFILES = ("crosscheck", "docwriter", "holdout", "implementer-small", "modelwriter",
                    "planner", "reporter",
                    "reporter-small", "reviewer", "testwriter",
                    "testwriter-security", "testwriter-small")

# A scope is ``project:<slug>`` and nothing else: no global scope exists for a
# custom profile. The slug is a kebab slug — lower-case letters and digits,
# hyphen-separated, each part non-empty — so it is one a project's own name can
# be, and never a path.
SCOPE_PREFIX = "project:"
_SCOPE_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def is_builtin(name: str) -> bool:
    """Whether ``name`` is a profile this repository ships."""
    return name in BUILTIN_PROFILES


def has_builtin_marker(path) -> bool:
    """Whether a profile file opens with the shipped ``# audience:`` marker.

    The marker is what every file this repository ships carries and a
    panel-written custom profile does not. It is not the *authority* for
    :func:`is_builtin` — a file cannot promote itself — but a file that carries
    it under a custom name is one this repository shipped, and the two must
    agree (a test asserts one set against the other).
    """
    try:
        first = Path(path).read_text(encoding="utf-8").splitlines()[:1]
    except (OSError, UnicodeDecodeError):
        return False
    return bool(first) and first[0].startswith(AUDIENCE_MARKER)


def valid_scope(value) -> bool:
    """Whether ``value`` is ``project:<kebab-slug>``."""
    if not isinstance(value, str) or not value.startswith(SCOPE_PREFIX):
        return False
    slug = value[len(SCOPE_PREFIX):]
    return bool(_SCOPE_SLUG.match(slug)) and "--" not in slug


def valid_prompt_base(value) -> bool:
    """Whether ``value`` is a sha256 — 64 hex characters."""
    return isinstance(value, str) and bool(_PROMPT_BASE_RE.match(value))


class ProfileError(RuntimeError):
    pass


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _whole_number(value):
    """``(int, ok)``: an integer, never a bool and never a string of digits.

    The editor sends JSON, so a number is a number; a YAML file may quote one,
    and that is still a number. ``True`` is not: ``int(True)`` is 1 and a
    boolean turn count is a mistake, not a bound.
    """
    if isinstance(value, bool):
        return None, False
    if isinstance(value, int):
        return value, True
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip()), True
    return None, False


def _prompt_file(text: str, root: Path):
    """``(system_prompt, error)``: a file under ``root``/prompts/ that exists."""
    if not text:
        return None, "system_prompt must be a path under prompts/"
    if _text(text) != text or text.startswith("/") or "\\" in text:
        return None, f"system_prompt {text!r} is not a path under prompts/"
    if not _PROMPT_RE.match(text) or any(part in (".", "..") for part in
                                         text.split("/")):
        return None, f"system_prompt {text!r} is not a path under prompts/"
    problem = f"system_prompt {text!r} does not exist"
    try:
        # CommonPath, not is_relative_to: a root that is itself a symlink
        # (macOS /tmp) must not turn a path inside it into an escape.
        inside = Path(root).resolve()
        target = (inside / text).resolve()
        if Path(*target.parts[:len(inside.parts)]) != inside:
            return None, f"system_prompt {text!r} is not a path under prompts/"
        if not target.is_file():
            return None, problem
    except OSError:
        return None, problem
    return text, None


def validate(data, *, root: Path = REPO_ROOT) -> dict:
    """The one validation a profile passes, for the builder and the editor.

    Returns ``name``, ``stage``, ``system_prompt``, ``allowed_tools``,
    ``max_turns`` and ``timeout``, plus ``scope`` (a ``project:<slug>`` string)
    for the one file that declares a scope — a fresh dict, so a caller's input
    is never mutated into a profile the validation did not decide. Raises :class:`ProfileError` naming every problem it finds, and
    every unknown key by its own name (``model`` and ``harness`` included: a
    profile names neither).

    It accepts exactly two additive keys, :data:`ADDITIVE`, and widens
    nothing else: ``model``, ``harness`` and every other key are refused by
    name as before, the six required fields are still required, and a built-in
    file that carries neither key validates exactly as it did.

    That set is widened by exactly one key, :data:`PROMPT_BASE`: the sha256
    of the prompt bytes the profile was written against, returned only when the
    file carries one, validated as 64 hex characters. It grants nothing — it is
    a record the panel's ``default_changed`` report compares against the file —
    and a profile that does not record one is the six fields it always was.
    """
    errors: list[str] = []
    if not isinstance(data, dict):
        raise ProfileError("a profile is a mapping of its six fields")

    unknown = [key for key in data if key not in REQUIRED and key not in ADDITIVE]
    for key in unknown:
        errors.append(
            f"unknown key {key!r}: a profile names exactly {', '.join(REQUIRED)}"
            f" — it names no model and no harness")

    missing = [k for k in REQUIRED
               if (k not in data or data[k] is None or data[k] == "")
               and not (k == "stage" and _names_stages(data.get("stages")))]
    if missing:
        errors.append(f"missing {missing}")

    name = _text(data.get("name"))
    if name and not NAME_RE.match(name):
        errors.append(
            f"name {name!r} must match {NAME_RE.pattern} (a safe file name)")
    if name and scope_of(data) is not None and name in BUILTIN_PROFILES:
        errors.append(
            f"name {name!r} is built-in: a custom profile may not take a"
            f" built-in's name — the built-in profiles are"
            f" {', '.join(BUILTIN_PROFILES)}")

    served = _profile_stages(data, name, errors)
    stage = data.get("stage")
    if stage is None and served:
        stage = served[0]  # a file that says `stages:` has named its first one
    if not isinstance(stage, str) or stage not in STAGES:
        errors.append(f"stage {stage!r} must be one of {', '.join(STAGES)}")

    scope = data.get("scope")
    if scope is not None:
        if not valid_scope(scope):
            errors.append(
                f"scope {scope!r} must be {SCOPE_PREFIX}<kebab-slug> — a"
                f" profile is for one project, or built-in and for no project,"
                f" and there is no global scope for a custom profile")
    if name and name not in BUILTIN_PROFILES and scope is None:
        errors.append(
            f"profile {name!r} declares no scope and is not a shipped built-in"
            f" — a custom profile names a project ({SCOPE_PREFIX}<kebab-slug>),"
            f" because there is no global scope for one")

    # The one further additive key. It is a name the record is
    # refused by — never an ordinary unknown key — because it is a digest and a
    # malformed one would report a change that is not one.
    prompt_base = data.get(PROMPT_BASE)
    if prompt_base is not None and not valid_prompt_base(prompt_base):
        errors.append(
            f"{PROMPT_BASE} {prompt_base!r} must be the 64 hex characters of a"
            f" sha256 — the prompt bytes this profile was written against")

    system_prompt = data.get("system_prompt")
    if system_prompt is None or system_prompt == "":
        check = None
    elif not isinstance(system_prompt, str):
        errors.append("system_prompt must be a path under prompts/")
        check = None
    else:
        check, problem = _prompt_file(system_prompt, Path(root))
        if problem:
            errors.append(problem)

    # The four field rules are `validate_fields`', shared with the bundle
    # validator so there is one copy of each. The errors they
    # raise are folded in with this function's own, which are the two a *file*
    # has: its prompt path and its scope.
    fields: dict = {}
    try:
        # `stages` comes too: a file that says `stages:` has named its first one,
        # and `validate_fields` decides which key said the stage.
        fields = validate_fields({key: data.get(key) for key in
                                  ("name", "stage", "stages", "allowed_tools",
                                   "max_turns", "timeout")})
    except ProfileError as error:
        errors.extend(str(error).split("; "))
    allowed_tools = fields.get("allowed_tools", [])
    max_turns = fields.get("max_turns")
    timeout = fields.get("timeout")

    if errors:
        raise ProfileError("; ".join(errors))

    validated = {
        "name": name,
        "stage": served[0] if served else stage,
        "system_prompt": check,
        "allowed_tools": allowed_tools,
        "max_turns": max_turns,
        "timeout": timeout,
    }
    # `scope` is the seventh key, returned only when the file carries one.
    # A built-in declares none, so its dict is the six fields it has always
    # been — every reader that says "a profile keeps its six fields" keeps
    # meaning it — and a custom profile's scope comes back with its own file.
    # `prompt_base_sha256` is the eighth, and only for the file that
    # records one, so a profile without a baseline is byte for byte the dict it
    # was before this key existed.
    if scope is not None:
        validated["scope"] = scope
    if prompt_base is not None:
        validated[PROMPT_BASE] = prompt_base
    return validated


def validate_fields(data) -> dict:
    """The profile's own field rules, without a file to read.

    ``validate`` judges a *file*: it resolves ``system_prompt`` against
    ``prompts/`` and wants a scope, because a profile is a file on disk. A
    **worker bundle** is not a file — it is a proposal carrying the same fields —
    and it needs these same rules without either of those two demands. Rather
    than restate them there (the second copy is the one that drifts),
    this function is that part on its own, and ``validate`` calls it.

    Answers ``name``, ``stage``, ``allowed_tools``, ``max_turns`` and ``timeout``,
    or raises :class:`ProfileError` with the same sentences ``validate`` gives.
    """
    errors: list[str] = []
    if not isinstance(data, dict):
        raise ProfileError("a profile is a mapping of its fields")

    name = _text(data.get("name"))
    if not name:
        errors.append("name is required")
    elif not NAME_RE.fullmatch(name):
        errors.append(
            f"name {name!r} must match {NAME_RE.pattern} (a safe file name)")

    served = _profile_stages(data, name, errors)
    stage = data.get("stage")
    if stage is None and served:
        stage = served[0]  # a file that says `stages:` has named its first one
    if not isinstance(stage, str) or stage not in STAGES:
        errors.append(f"stage {stage!r} must be one of {', '.join(STAGES)}")

    tools = data.get("allowed_tools")
    allowed_tools: list[str] = []
    if not isinstance(tools, (list, tuple)) or not tools:
        errors.append(f"allowed_tools must be a non-empty subset of {', '.join(TOOLS)}")
    else:
        for tool in tools:
            if not isinstance(tool, str) or tool not in TOOLS:
                errors.append(f"unknown tool {tool!r}: the tools are {', '.join(TOOLS)}")
            else:
                allowed_tools.append(tool)

    max_turns, ok = _whole_number(data.get("max_turns"))
    if not ok or not (MAX_TURNS[0] <= max_turns <= MAX_TURNS[1]):
        errors.append(f"max_turns {data.get('max_turns')!r} must be {MAX_TURNS[0]}"
                      f" to {MAX_TURNS[1]}")

    timeout, ok = _whole_number(data.get("timeout"))
    if not ok or not (TIMEOUT_SECONDS[0] <= timeout <= TIMEOUT_SECONDS[1]):
        errors.append(
            f"timeout {data.get('timeout')!r} must be {TIMEOUT_SECONDS[0]}"
            f" to {TIMEOUT_SECONDS[1]} seconds")

    if errors:
        raise ProfileError("; ".join(errors))
    return {"name": name, "stage": stage, "allowed_tools": allowed_tools,
            "max_turns": max_turns, "timeout": timeout}


def scope_of(data) -> object:
    """A profile mapping's declared scope, or ``None`` — absent and null alike."""
    return data.get("scope") if isinstance(data, dict) else None


def _names_stages(value) -> bool:
    """Whether ``stages`` is a non-empty list — the one other way to say ``stage``."""
    return isinstance(value, (list, tuple)) and bool(value)


def _profile_stages(data: dict, name: str, errors: list[str]) -> list[str]:
    """The Stage types a profile serves, from ``stage`` and ``stages``.

    ``stages`` is the additive key; ``stage`` keeps working and reads as a
    one-element list. A file that declares both has stated the fact twice, so
    the two must agree: ``stage`` must be the first of ``stages``, and a file
    that says otherwise is refused naming the profile. Duplicates collapse; the
    order the file states is kept, because the first is the session's ``stage``.
    """
    single = data.get("stage")
    single = single.strip() if isinstance(single, str) and single.strip() else None
    listed = data.get("stages")
    if listed is None:
        return [single] if single is not None else []

    if not isinstance(listed, (list, tuple)) or not listed:
        errors.append(
            f"stages {listed!r} must be a non-empty list of Stage types"
            f" ({', '.join(STAGES)})")
        return [single] if single is not None else []

    served: list[str] = []
    for value in listed:
        if not isinstance(value, str) or value not in STAGES:
            errors.append(
                f"unknown stage {value!r} in stages: the Stage types are"
                f" {', '.join(STAGES)}")
        elif value not in served:
            served.append(value)

    if single is not None and served and served[0] != single:
        errors.append(
            f"profile {name or '?'} declares stage {single!r} and stages"
            f" {served} — a profile's `stage` is its first supported Stage,"
            f" and the two must agree")
    return served


def _prompt_secrets(secrets):
    """The secret values a prompt is refused for; the deployment's when none given.

    ``skills`` and ``config`` are imported here rather than at module level:
    ``skills`` imports this module's sibling ``debuglog``, which imports ``config``
    — so a top-level import would make ``profiles`` depend on the whole debug
    stack it is validated without in every test that touches a profile.
    """
    if secrets is not None:
        return list(secrets)
    from . import config
    try:
        return list(config.secret_values())
    except Exception:  # a process with no configuration refuses nothing it cannot see
        return []


def load_prompt(path: Path, *, root: Path = REPO_ROOT, secrets=None) -> dict:
    """A profile's prompt, read the way every model-written text is.

    ``path`` is a profile file; the result is its validated profile (the
    ``load_profile`` dict) plus the prompt's ``text`` and ``flags``. The prompt
    file is a profile's ``system_prompt`` under ``root`` — model-written text,
    which is what the design says it is — so it is read exactly as
    ``skills.validate`` reads a skill's body: ``textscan.scan`` removes the
    invisible characters and names the payloads it found (a flag is reported,
    never a refusal), and ``skills._credential`` — the one credential
    rule, the sink's own patterns — refuses credential-shaped text and
    every configured secret value. ``secrets`` defaults to
    ``config.secret_values()``.

    The profile's ``allowed_tools`` comes back in the same dict and is the
    profile's own: a prompt is role text and can never add a tool, and
    ``validate`` has already refused any tool outside :data:`TOOLS`.
    Nothing here can widen one.
    """
    profile = load_profile(path, root=root)
    relative = profile["system_prompt"]
    inside = Path(root).resolve()
    target = inside / relative
    try:
        raw = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise ProfileError(
            f"profile {profile['name']!r} names the prompt {relative!r}, which"
            f" cannot be read: {error}")

    from . import skills, textscan
    # The refusal is ``skills``'s own sentence, asked of the file because that
    # is the text being read. ``skills._credential``'s phrase is said of its own
    # surface and is not restated here — a second wording is a second rule.
    refused = skills._credential(f"profile {profile['name']!r} ({relative}): {raw}",
                                 _prompt_secrets(secrets))
    if refused is not None:
        raise ProfileError(refused)

    text, flags = textscan.scan(raw)
    profile["text"] = text
    profile["flags"] = flags
    return profile


def load_profile(path: Path, *, root: Path = REPO_ROOT) -> dict:
    """Read one profile YAML, validated by ``validate``, with ``path`` added.

    The loaders and the editor share ``validate``, so a file the panel
    accepts is a file the builder reads and the other way round. ``root`` is
    what a relative ``system_prompt`` resolves against.
    """
    try:
        profile = yaml.safe_load(Path(path).read_text())
    except yaml.YAMLError as e:
        raise ProfileError(f"profile {path}: bad YAML: {e}")
    if not isinstance(profile, dict):
        raise ProfileError(f"profile {path}: expected a mapping")
    try:
        validated = validate(profile, root=root)
    except ProfileError as e:
        raise ProfileError(f"profile {path}: {e}")
    validated["path"] = str(path)
    return validated


def stages_of(data) -> list[str]:
    """The Stage types a profile file declares, as the loader reads them.

    ``stages`` when the file has it, else ``[stage]``; a malformed list is
    :func:`validate`'s to refuse, and reads here as the ``stage`` it still has.
    It is a function rather than a key of :func:`load_profile`'s answer because
    that answer is the validated profile, and every reader of it says the same
    thing: a profile is the six fields of :data:`REQUIRED`. ``stages`` is a
    second way to *say* ``stage``, not a seventh field — and ``scope`` is a
    seventh only for the file that declares one.
    """
    if not isinstance(data, dict):
        return []
    listed = data.get("stages")
    if isinstance(listed, (list, tuple)) and listed:
        served: list[str] = []
        for value in listed:
            if isinstance(value, str) and value not in served:
                served.append(value)
        return served
    stage = data.get("stage")
    return [stage] if isinstance(stage, str) else []



def profiles_for_stage(stage: str, profile_dir: Path = PROFILE_DIR, *,
                       root: Path = REPO_ROOT) -> list[dict]:
    """All profiles in profiles/ whose `stage` matches."""
    out = []
    for p in sorted(Path(profile_dir).glob("*.yaml")):
        try:
            prof = load_profile(p, root=root)
        except ProfileError:
            continue  # profiles for other stages / malformed are not ours
        if prof["stage"] == stage:
            out.append(prof)
    return out


def select_for_stage(stage: str, profile_dir: Path = PROFILE_DIR, *,
                     root: Path = REPO_ROOT) -> dict:
    """Exactly one profile may run a stage type — v0 has no choice rule."""
    matches = profiles_for_stage(stage, profile_dir, root=root)
    if len(matches) != 1:
        raise ProfileError(
            f"{len(matches)} profiles match stage {stage!r} — exactly one required")
    return matches[0]


def select_by_name(name: str, profile_dir: Path = PROFILE_DIR, *,
                   root: Path = REPO_ROOT) -> dict:
    """The profile with this exact `name`, wherever it lives in profiles/.

    The Task names the profile per Stage in its YAML block, so the lookup
    is by name, not by stage type. The profile's own `stage` field is
    still validated by the caller against the Stage it will run.
    """
    for p in sorted(Path(profile_dir).glob("*.yaml")):
        try:
            prof = load_profile(p, root=root)
        except ProfileError:
            continue
        if prof["name"] == name:
            return prof
    raise ProfileError(
        f"profile {name!r} not found in {profile_dir} — the Task named it, "
        f"the profile must exist")


# --- the Planner's own profile --------------------
#
# TPH is not a Worker position and runs no Stage, so
# profiles/planner.yaml names none of the six Worker fields above: it is
# `role`, `tools`, `max_steps` and `deadline_s` instead of `stage`,
# `system_prompt`, `allowed_tools`, `max_turns` and `timeout`. The two shapes
# are validated by two different functions on purpose — merging them would
# let a Planner profile claim a Worker field (`system_prompt`, a Sandbox tool)
# it must never have, or a Worker profile drift into naming a role.

PLANNER_ROLE = "planner"

# The four fields a Planner profile carries, in the order the file states them.
PLANNER_REQUIRED = ("role", "tools", "max_steps", "deadline_s")

# The one optional field: the groups the owner may switch on for one session
# in the Planning view. A profile that names none offers no switch.
PLANNER_OPTIONAL = ("switchable",)

# The tool groups agentctl.tph.tools.definitions() knows how to build a
# schema for: the planning tools of the board, the Architecture Model's tools
# (the board's `architecture` and the sealed Structurizr service's own), the
# two research tools that call the sealed `research` reader, the board's tools
# that propose skills, Workers and settings, and the one tool TPH answers
# itself without ever dispatching it (a question is an ordinary tool call to
# the loop).
PLANNER_TOOL_GROUPS = ("planner", "architecture", "research", "proposals",
                       "ask_user_question")

# The group TPH adds by itself in a session of a project with
# `architecture.enabled`, and never otherwise: a profile names it neither in
# its default set nor among the groups the owner switches on.
PLANNER_PROJECT_GROUPS = ("architecture",)

# The same bounds a Worker's max_turns and timeout keep: a step
# count and a wall-clock deadline are the same kind of fact whether they
# bound a Worker's turns or the Planner's.
PLANNER_STEPS = MAX_TURNS
PLANNER_DEADLINE_SECONDS = TIMEOUT_SECONDS


def validate_planner(data) -> dict:
    """The one validation a Planner profile passes.

    Returns a fresh dict holding exactly :data:`PLANNER_REQUIRED` and
    ``switchable``, normalised: ``role`` is always ``"planner"``, ``tools`` —
    the default set — a non-empty subset of :data:`PLANNER_TOOL_GROUPS` with
    no duplicate, ``switchable`` the groups the owner may switch on for one
    session (none by default, none of them in ``tools``), neither naming a
    group of :data:`PLANNER_PROJECT_GROUPS`, and
    ``max_steps``/``deadline_s`` bounded whole numbers. Every other key —
    ``name``, ``stage``, ``system_prompt``, ``allowed_tools``, ``model`` and
    ``harness`` among them — is refused by name: the Planner's profile names
    no model and no harness either.
    """
    errors: list[str] = []
    if not isinstance(data, dict):
        raise ProfileError("a Planner profile is a mapping of its four fields")

    unknown = [key for key in data
               if key not in PLANNER_REQUIRED and key not in PLANNER_OPTIONAL]
    for key in unknown:
        errors.append(
            f"unknown key {key!r}: a Planner profile names exactly"
            f" {', '.join(PLANNER_REQUIRED)} — it names no model and no harness")

    missing = [key for key in PLANNER_REQUIRED
              if key not in data or data[key] is None or data[key] == ""]
    if missing:
        errors.append(f"missing {missing}")

    role = data.get("role")
    if role != PLANNER_ROLE:
        errors.append(f"role {role!r} must be {PLANNER_ROLE!r}")

    tools = data.get("tools")
    tool_groups: list[str] = []
    if not isinstance(tools, (list, tuple)) or not tools:
        errors.append(
            f"tools must be a non-empty subset of {', '.join(PLANNER_TOOL_GROUPS)}")
    else:
        for group in tools:
            if not isinstance(group, str) or group not in PLANNER_TOOL_GROUPS:
                errors.append(
                    f"unknown tool group {group!r}: the groups are"
                    f" {', '.join(PLANNER_TOOL_GROUPS)}")
            elif group in tool_groups:
                errors.append(f"tool group {group!r} is listed twice")
            elif group in PLANNER_PROJECT_GROUPS:
                errors.append(
                    f"tool group {group!r} is added by the session's project,"
                    f" never by the profile")
            else:
                tool_groups.append(group)

    switchable = data.get("switchable", [])
    switch_groups: list[str] = []
    if switchable is None:
        switchable = []
    if not isinstance(switchable, (list, tuple)):
        errors.append("switchable must be a list of tool groups")
    else:
        for group in switchable:
            if not isinstance(group, str) or group not in PLANNER_TOOL_GROUPS:
                errors.append(
                    f"unknown switchable group {group!r}: the groups are"
                    f" {', '.join(PLANNER_TOOL_GROUPS)}")
            elif group in PLANNER_PROJECT_GROUPS:
                errors.append(
                    f"tool group {group!r} is added by the session's project,"
                    f" never switched on by the owner")
            elif group in tool_groups:
                errors.append(f"tool group {group!r} is in `tools` already:"
                              f" it is offered in every session")
            elif group in switch_groups:
                errors.append(f"switchable group {group!r} is listed twice")
            else:
                switch_groups.append(group)

    max_steps, ok = _whole_number(data.get("max_steps"))
    if not ok or not (PLANNER_STEPS[0] <= max_steps <= PLANNER_STEPS[1]):
        errors.append(
            f"max_steps {data.get('max_steps')!r} must be {PLANNER_STEPS[0]}"
            f" to {PLANNER_STEPS[1]}")

    deadline_s, ok = _whole_number(data.get("deadline_s"))
    if not ok or not (PLANNER_DEADLINE_SECONDS[0] <= deadline_s <= PLANNER_DEADLINE_SECONDS[1]):
        errors.append(
            f"deadline_s {data.get('deadline_s')!r} must be"
            f" {PLANNER_DEADLINE_SECONDS[0]} to {PLANNER_DEADLINE_SECONDS[1]} seconds")

    if errors:
        raise ProfileError("; ".join(errors))

    return {
        "role": role,
        "tools": tool_groups,
        "switchable": switch_groups,
        "max_steps": max_steps,
        "deadline_s": deadline_s,
    }


def load_planner_profile(path: Path = PROFILE_DIR / "planner.yaml") -> dict:
    """Read ``profiles/planner.yaml`` (or ``path``), validated by
    :func:`validate_planner`, with ``path`` added."""
    try:
        data = yaml.safe_load(Path(path).read_text())
    except yaml.YAMLError as e:
        raise ProfileError(f"profile {path}: bad YAML: {e}")
    if not isinstance(data, dict):
        raise ProfileError(f"profile {path}: expected a mapping")
    try:
        validated = validate_planner(data)
    except ProfileError as e:
        raise ProfileError(f"profile {path}: {e}")
    validated["path"] = str(path)
    return validated
