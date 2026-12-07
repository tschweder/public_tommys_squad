"""agentctl/worker_proposals.py — a worker bundle, validated by the validators that exist.

A **worker bundle** is a Worker profile — the six fields ``profiles.REQUIRED``
names, plus its ``scope`` (``project:<slug>``) and the ``stages[]`` it serves —
plus the skill documents it would carry. It is a proposal
and nothing more: a row in the queue, inert until a human approves it, from which
nothing is loadable and which grants nothing.

**Validation writes nothing.** It opens no file, names no path under a profile
directory or a prompt file, and has no tool. It calls the validators that already
own their rules:

- :func:`agentctl.profiles.validate_fields` for the profile part — the stage, the
  tool subset, the turn and timeout bounds, and the name's own pattern;
- :func:`agentctl.profiles.valid_scope` for the scope, with the sentence
  ``profiles.validate`` uses for the same fact (a custom profile names a project,
  and there is no global scope for one);
- :func:`agentctl.skills.validate` with ``audience="worker"`` for each skill
  document the bundle would carry, whose normalised Stage types are kept so the
  approval can file the proposal with them.

That is one requirement taken seriously: a bundle that restated
either rule would be a second copy of it, and the second copy is the one that
drifts. A refusal here therefore carries **the other module's own sentence**, and
this file adds only the facts a bundle has and a profile does not — the skill
list's cap, the four ways a name can be taken, and the three Stage types a bundle
may serve (a docs Task's profile is built in, never proposed).

:func:`approve` is the module's one writer. One human approval is three
acts, and each goes to the function that owns it: the profile and its prompt are
written atomically inside ``profiles/`` and ``prompts/`` with the panel editor's pattern; each
carried skill is filed through ``tomsquad_human_propose_skill`` as an ordinary
pending skill proposal, which still waits for its own approval on the Skills tab;
and the endpoint preference is recorded as shown and **written nowhere**, because
an endpoint is a deployment value. Only the panel's role may
execute the row's decision function.

**The cross-store seam.** The queue's half (the skill proposals and the bundle's
state) is one transaction, and it commits only after both files have been
replaced; a failure in either half rolls the queue back. Between the two
``os.replace`` calls the tree can hold the new prompt and the old profile — the
prompt is written first, so the failure is an orphan prompt and never a profile
pointing at a prompt nobody wrote — and the prompt is put back if the profile's
replace fails. That is the one order in which a crash leaves nothing a loader
would accept: a profile is what makes a prompt live.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import yaml

from . import debuglog, profiles, skills

COMPONENT = "worker.proposals"

#: The Stage types a bundle may propose a Worker for. ``docs`` is deliberately
#: absent: a docs Task's profile is built in, and its units are its own plan.
BUNDLE_STAGES = ("test", "implementation", "report")

#: The keys a bundle may carry. An unknown key is refused by name rather than
#: ignored: a proposal a person reviews must be the proposal that was filed.
BUNDLE_KEYS = (
    "name", "scope", "stage", "stages", "prompt_text", "allowed_tools",
    "max_turns", "timeout", "skills", "endpoint_preference",
)

#: The values :data:`BUNDLE_KEYS` requires. ``skills`` and ``endpoint_preference``
#: are the bundle's own and default to nothing; ``scope`` and ``stages`` are
#: required but are refused with ``profiles.py``'s sentence rather than the plain
#: "missing key" one, because a person has to name a project and a Stage type.
REQUIRED = ("name", "stage", "prompt_text", "allowed_tools", "max_turns", "timeout")

#: The prompt's ceiling, the same one a Worker skill's body carries
#: (`skills.WORKER_SKILL_CAP_BYTES`): a prompt is text a model reads, and a
#: document over that cap is refused wherever it is stored.
PROMPT_CAP_BYTES = skills.WORKER_SKILL_CAP_BYTES

#: How many skill documents one bundle may carry — the cap a proposal list
#: already has (`skills.SUGGESTION_CAP`), so one bundle cannot be a library.
SKILL_CAP = skills.SUGGESTION_CAP

#: The sentence ``profiles.validate`` raises for a custom profile with no scope.
#: It is written once there and once here; ``tests/test_worker_bundles.py`` pins the two
#: together by asserting the bundle's sentence is the validator's own.
_NO_SCOPE = (
    "profile {name!r} declares no scope and is not a shipped built-in — a custom"
    " profile names a project (" + profiles.SCOPE_PREFIX + "<kebab-slug>), because"
    " there is no global scope for one"
)

#: The sentence ``profiles.validate`` raises for a malformed scope, likewise.
_BAD_SCOPE = (
    "scope {scope!r} must be " + profiles.SCOPE_PREFIX + "<kebab-slug> — a profile"
    " is for one project, or built-in and for no project, and there is no global"
    " scope for a custom profile"
)


class BundleError(ValueError):
    """A bundle that is not one this system could carry.

    Every problem is in the message, one per line: a validator that stopped at
    the first would make a person fix a bundle one refusal at a time.
    """

    def __init__(self, problems) -> None:
        self.problems = [str(problem) for problem in problems]
        super().__init__("\n".join(self.problems))


class ApprovalError(ValueError):
    """A bundle the queue cannot approve now: absent, or no longer pending."""


def _profile_part(bundle: dict) -> dict:
    """The bundle's profile fields, in the names ``profiles`` reads them by.

    A bundle carries ``prompt_text``; a profile carries a ``system_prompt`` that
    is a path into the prompt directory. The prompt is the one field a bundle has
    and a file does not, so it is validated here (its cap) and the field rules are
    ``profiles.validate_fields``'. ``stages`` is passed as the empty list when it
    is absent, so the refusal is ``profiles.py``'s own non-empty-list sentence
    rather than a second wording written here.
    """
    stages = bundle.get("stages")
    return {
        "name": bundle.get("name"),
        "stage": bundle.get("stage"),
        "stages": stages if stages is not None else [],
        "allowed_tools": bundle.get("allowed_tools"),
        "max_turns": bundle.get("max_turns"),
        "timeout": bundle.get("timeout"),
    }


def validate(bundle, *, existing_names, pending=frozenset(),
             reserved=frozenset(), root: Path | None = None) -> dict:
    """The normalised bundle, or :class:`BundleError` naming every problem.

    ``existing_names`` is every name already taken by a profile file or an
    approved skill, ``pending`` names the bundles already waiting, and
    ``reserved`` is the subset of the taken names the Manager Repo's own skills
    hold. The refusals are distinguishable in their own sentences, because "that
    name is a profile", "that name is reserved" and "that name is already
    pending" are different things for a person to do about it.

    Returns a fresh dict — including the bundle's ``scope`` and its normalised
    ``stages``: the caller's input is never mutated into a bundle this function
    did not decide (the rule ``release.manifest`` follows).
    """
    problems: list[str] = []

    if not isinstance(bundle, dict):
        raise BundleError(["a bundle is a mapping of a Worker position's fields"])

    unknown = sorted(set(bundle) - set(BUNDLE_KEYS))
    if unknown:
        problems.append(f"unknown key(s): {', '.join(unknown)}")
    missing = [key for key in REQUIRED if bundle.get(key) is None]
    if missing:
        problems.append(f"missing key(s): {', '.join(missing)}")

    # The name's four ways of being taken, each said in its own words. A built-in
    # is checked first: it is also in every caller's ``existing_names`` (the name
    # set holds every ``profiles/*.yaml`` stem), and "shadow a built-in" is the
    # fact a person can act on. ``reserved`` is the subset of ``existing_names``
    # the Manager Repo's own skills hold, passed separately so the sentence says
    # which fact it was rather than leaving a person to guess.
    name = bundle.get("name")
    display = name if isinstance(name, str) else None
    if isinstance(name, str):
        if name in profiles.BUILTIN_PROFILES:
            problems.append(
                f"name {name!r} is built-in: a custom profile may not take a"
                f" built-in's name — the built-in profiles are"
                f" {', '.join(profiles.BUILTIN_PROFILES)}")
        elif name in set(pending):
            problems.append(
                f"name {name!r} is already pending in another bundle — approve or"
                f" withdraw that one first")
        elif name in set(reserved):
            problems.append(
                f"name {name!r} is a reserved skill name — a bundle may not take"
                f" it")
        elif name in set(existing_names):
            problems.append(
                f"name {name!r} is already taken by a profile or an approved"
                f" skill")

    # The scope: a custom profile names a project, in the validator's own words.
    scope = bundle.get("scope")
    if not isinstance(scope, str) or not scope.strip():
        problems.append(_NO_SCOPE.format(name=display))
    elif not profiles.valid_scope(scope):
        problems.append(_BAD_SCOPE.format(scope=scope))

    # The prompt's cap, named as a bundle fact rather than a profile one, and
    # its credential scan. A prompt is the text a Worker is given, read
    # by ``profiles.load_prompt`` under ``skills._credential`` the moment the
    # profile is loaded; a bundle that carried such a text would be approved
    # into a profile the loader then refuses, so the filing door and the review
    # surface refuse it first, in that rule's own words (one rule, one
    # place). The scan is over the shape, not the deployment's secret values,
    # exactly as the skill documents beside it are scanned.
    prompt = bundle.get("prompt_text")
    if isinstance(prompt, str):
        if len(prompt.encode("utf-8")) > PROMPT_CAP_BYTES:
            problems.append(
                f"prompt_text is {len(prompt.encode('utf-8'))} bytes and a prompt"
                f" is at most {PROMPT_CAP_BYTES} — move the detail into a skill")
        else:
            refused = skills._credential(prompt, ())
            if refused is not None:
                problems.append(f"prompt_text: {refused}")

    # The profile's own rules, from the module that owns them. Its message is
    # carried through unchanged: a rewording here would be the second copy that
    # drifts.
    normalised_profile: dict | None = None
    try:
        normalised_profile = profiles.validate_fields(_profile_part(bundle))
    except profiles.ProfileError as error:
        problems.extend(str(error).split("; "))

    # A bundle serves the three Worker Stage types; ``docs`` is a built-in's.
    proposed = profiles.stages_of(bundle) if isinstance(bundle, dict) else []
    beyond = [stage for stage in proposed
              if stage in profiles.STAGES and stage not in BUNDLE_STAGES]
    if beyond:
        problems.append(
            f"stages names {', '.join(repr(stage) for stage in beyond)}: a bundle"
            f" proposes a Worker for {', '.join(BUNDLE_STAGES)} — a docs Task's"
            f" profile is built in, because its units are its own plan")

    # Each skill, through the validator the skill store already uses.
    carried: list[dict] = []
    documents = bundle.get("skills") or []
    if not isinstance(documents, list):
        problems.append("skills must be a list of skill documents")
    else:
        if len(documents) > SKILL_CAP:
            problems.append(
                f"skills carries {len(documents)} documents and a bundle may carry"
                f" at most {SKILL_CAP}")
        for position, document in enumerate(documents, start=1):
            carried.append(_one_skill(position, document, problems))

    if problems:
        debuglog.emit(COMPONENT, "worker.bundle_refused", name=display,
                      problems=len(problems))
        raise BundleError(problems)

    returned = {
        "name": normalised_profile["name"],
        "scope": scope,
        "stage": normalised_profile["stage"],
        "stages": list(profiles.stages_of(bundle)),
        "prompt_text": prompt,
        "allowed_tools": list(normalised_profile["allowed_tools"]),
        "max_turns": normalised_profile["max_turns"],
        "timeout": normalised_profile["timeout"],
        "skills": carried,
        # Carried so a surface can show it; stored nowhere.
        "endpoint_preference": bundle.get("endpoint_preference"),
    }
    debuglog.emit(COMPONENT, "worker.bundle_valid", name=returned["name"],
                  stage=returned["stage"], stages=returned["stages"],
                  skills=len(carried))
    return returned


def _one_skill(position: int, document, problems: list) -> dict:
    """One skill document validated for the Worker audience, or a named problem.

    The document is ``{"name", "text"}``: the name a person will see in the
    bundle, and the text the skill store would receive. ``skills.validate`` owns
    every rule about the text itself — the front matter's keys, the credential
    scan, the cap — so this adds nothing but the position, which is what names
    *which* document failed when a bundle carries several. Its normalised
    ``stages`` are kept for the same reason: the approval files the proposal with
    the Stage types the document declares, and re-reading the front matter there
    would be a second parser.
    """
    if not isinstance(document, dict):
        problems.append(f"skills[{position}] is not a mapping of name and text")
        return {}
    text = document.get("text")
    if not isinstance(text, str):
        problems.append(f"skills[{position}] ({document.get('name')!r}) carries no text")
        return {}
    try:
        validated = skills.validate(text, audience="worker", reserved=set(),
                                    existing=set(), secrets=set())
    except skills.SkillError as error:
        problems.append(f"skills[{position}]: {error}")
        return {}
    return {"name": validated["name"], "text": text,
            "stages": list(validated.get("stages") or []),
            "sha256": validated["sha256"], "bytes": validated["bytes"]}


# --- the human's approval ---------------------------------------------------


def approve(bundle, *, conn, root, actor) -> dict:
    """Approve one bundle: write its profile and prompt, file its skills, show its endpoint.

    ``conn`` is the panel's connection: filing a skill and flipping the bundle
    are database acts, and only the panel's role may execute either function.
    ``root`` is the tree whose ``profiles/`` and ``prompts/`` are
    written — the repository root in production, a tmp copy under test.

    The answer is ``{"profile", "prompt", "skills", "endpoint"}``: the two paths
    written, the pending proposals filed (each with its id and declared Stage
    types), and the endpoint preference the human was shown and this function did
    not write.

    Order matters, and it is the order of the guarantees:

    1. the bundle is **re-validated** against the tree as it is now, so a name
       that appeared since filing, or a bundle that is no longer valid, is
       refused before anything is written or filed;
    2. each skill is filed as an ordinary pending proposal — the queue's half is
       one transaction, so a refusal here (an unknown project, a suppressed name,
       the pending cap) rolls back and no file has moved;
    3. the **prompt** is replaced, then the **profile** — both through a temp
       file in the same directory; a failure after the prompt leaves an orphan
       prompt, never a profile pointing at a prompt nobody wrote, and the prompt
       is put back if the profile's replace fails;
    4. only then is the row flipped, and the whole queue half commits.

    A failure anywhere rolls the queue back: the bundle stays pending and no
    skill proposal survives. A failure between steps 3 and 4 still leaves the two
    files written (the row is never flipped), which is the one partial state the
    design accepts and it is stated here rather than hidden: the files are inert
    without an approved row, and the only reader of ``profiles/`` is the plan
    resolver, not the queue.
    """
    root = Path(root)
    profile_dir = root / "profiles"
    prompt_dir = root / "prompts"
    current = {path.stem for path in profile_dir.glob("*.yaml")}
    validated = validate(bundle, existing_names=current, root=root)

    name = validated["name"]
    row = conn.execute(
        "SELECT id, state FROM worker_proposals WHERE name = %s", (name,)).fetchone()
    if row is None:
        raise ApprovalError(
            f"no worker bundle named {name!r} is waiting for approval")
    bundle_id, state = row
    if state != "pending":
        raise ApprovalError(
            f"worker bundle {name!r} is {state}, not pending — nothing to approve")

    slug = validated["scope"][len(profiles.SCOPE_PREFIX):]
    profile_path = profile_dir / f"{name}.yaml"
    prompt_path = prompt_dir / f"{name}.md"
    profile = {
        "name": name,
        "scope": validated["scope"],
        "stage": validated["stage"],
        "stages": list(validated["stages"]),
        "system_prompt": f"prompts/{name}.md",
        "allowed_tools": list(validated["allowed_tools"]),
        "max_turns": validated["max_turns"],
        "timeout": validated["timeout"],
    }
    prompt_text = validated["prompt_text"]
    endpoint = validated["endpoint_preference"]

    filed: list[dict] = []
    try:
        for document in validated["skills"]:
            proposal = conn.execute(
                "SELECT tomsquad_human_propose_skill(%s, %s, %s, %s, %s, %s)",
                (slug, "worker", document["name"], document["stages"],
                 document["text"], actor)).fetchone()[0]
            filed.append({"id": proposal, "name": document["name"],
                          "stages": list(document["stages"]),
                          "outcome": "pending"})

        _write_pair(prompt_path, prompt_text, profile_path,
                    yaml.safe_dump(profile, sort_keys=False, allow_unicode=True,
                                   default_flow_style=False))

        parts = {
            "profile": {"path": f"profiles/{name}.yaml", "outcome": "written"},
            "prompt": {"path": f"prompts/{name}.md", "outcome": "written"},
            "skills": [{"proposal": entry["id"], "name": entry["name"],
                        "outcome": "pending"} for entry in filed],
            # Recorded as shown, and written nowhere: an endpoint is a deployment
            # value, kept beside the profile and never committed.
            "endpoint": {"preference": endpoint, "outcome": "shown, not written"},
        }
        conn.execute("SELECT tomsquad_approve_worker(%s, %s::jsonb, %s)",
                     (bundle_id, json.dumps(parts), actor))
        conn.commit()
    except BaseException:
        conn.rollback()
        debuglog.emit(COMPONENT, "worker.approval_refused", name=name)
        raise

    debuglog.emit(COMPONENT, "worker.bundle_approved", name=name,
                  profile=profile_path.name, skills=len(filed),
                  endpoint=endpoint)
    return {"profile": f"profiles/{name}.yaml",
            "prompt": f"prompts/{name}.md",
            "skills": filed,
            "endpoint": endpoint}


def _atomic_write(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path``: a temp file in the same directory, then replace.

    The panel editor's pattern (``planner_panel/routes/profiles.py``), kept here because
    ``agentctl`` may not import the panel: the temp file lives in the target's own
    directory, so the replace is within one filesystem and is atomic; it is
    removed if anything before the replace fails, and the old file is untouched
    until the replace succeeds.
    """
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=directory, prefix=f".{path.name}.",
                                         suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _write_pair(prompt_path: Path, prompt_text: str, profile_path: Path,
                profile_text: str) -> None:
    """Write the prompt, then the profile, and leave no half-written pair.

    The prompt goes first on purpose: it is the profile that makes a prompt live,
    so a crash between the two leaves an orphan the loader never reads rather than
    a profile whose ``system_prompt`` does not exist. If the profile's replace
    fails, the previous prompt bytes — or the absence of the file — are put back,
    so the tree is the tree the approval found.
    """
    previous = prompt_path.read_bytes() if prompt_path.is_file() else None
    _atomic_write(prompt_path, prompt_text.encode("utf-8"))
    try:
        _atomic_write(profile_path, profile_text.encode("utf-8"))
    except BaseException:
        try:
            if previous is None:
                prompt_path.unlink(missing_ok=True)
            else:
                _atomic_write(prompt_path, previous)
        except OSError:
            pass  # the failure already being raised is the one to report
        raise
