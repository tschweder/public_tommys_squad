"""agentctl/replay.py — the replay corpus and the candidate registry.

A change to a Worker's Agent Profile, its system prompt, the Worker model or a
skill is invisible until Tasks fail differently, so one is measured
instead of trusted. This module is the *store* that measurement needs and
nothing more: a **replay case** read out of a finished code Task, and a
**candidate configuration** addressed by the sha256 of its canonical form. The
runner that replays a case, the promotion gate and the panel are separate; there
is no runner here, no promotion here, and **nothing here writes to a live
Task** — a case is copied out of one and never back into it.

The record is append-only: ``0010_replay.sql``'s triggers refuse UPDATE and
DELETE on ``replay_cases``, ``replay_candidates`` and ``replay_runs``, so a
stored candidate can never stop matching its hash and a case never changes
under the runs that judged it.

What "finished" means here (the refusal rule). The rule
is that "a replay case is a finished code Task" and "every finished Task has a
pinned base SHA and an Acceptance Command"; the queue's own vocabulary for
finished is its terminal states, and this module reads finished as **done or
failed** — a Task whose Stages ran and whose gates judged it, which is exactly
what a replay replays. Two exclusions come from that reading:

- ``cancelled`` is not finished. A Task may be cancelled from ``parked`` or
  ``queued``, before it ever ran, so a cancelled Task can have no judged build
  to replay. (A Task cancelled out of ``reviewing`` has been judged, but the
  store cannot tell the two apart from the row alone, and a corpus is curated,
  not guessed — so the conservative reading is the rule.)
- a docs Task is not a case, because the rule says *code* Task and a docs
  Task's units are not the test/implementation/report plan a replay runs.

A non-empty ``base_sha`` is required for the same reason: a
finished Task has one pinned, and a case without one addresses no revision to
export.

The **runner** and the aggregation live here too. ``run_case`` applies a candidate's
profiles, its prompts and its Worker model id, runs the case's Stages through
the real gates in fresh Sandboxes against a clean export of the case's
``base_sha``, and records one ``replay_runs`` row with the gate verdict, the
attempts and the tokens. It **writes no branch, opens no pull request and
touches no live ``tasks`` or ``attempts`` row** — a replay is measurement, not a
Task execution. ``run_set`` pairs the candidate's runs with the **active
baseline**'s over a set of cases and reports the paired samples, the mean delta
and the per-case win rate; the thresholds those are read against are the
deployment's (``REPLAY_MIN_*``) and the promotion itself is the
human's, through the panel's SQL function (``0011_replay_promotion.sql``). A
replay gives each Worker exactly **one** attempt: the retry budget is a property
of the Scheduler, and a measurement that retried would report a different
configuration than the one it names.

The measurement is honest about the Skills a candidate pinned. A
candidate configuration names a set of active skill versions, so a replay
resolves those exact immutable versions from the queue — never today's active
version — checks each body against the sha256 recorded at its approval, and
injects the text through the same ``skills=`` seam live execution uses.
That resolution has the claim's own shape: a replay's pins are
``(name, version, sha256)`` triples — the list ``tasks.skill_pins`` holds for a
live attempt, read and checked by ``queue.parse_skill_pins`` — loaded by
``_skills_for`` the way ``agentctl/carry.py``'s ``_load_skills`` loads one, so a
skill reaches a Worker by one route whichever runner briefs it. An unknown name,
a version that was never approved and a body whose bytes moved each refuse the
case before a model is asked or a run is recorded, because a row claiming a
verdict for a configuration the run did not apply would be a false record.

The runner uses the same one Attempt live execution uses.
The mechanics of a Worker position — export the starting commit,
render the Task Briefing, seal the Worker in a Sandbox, run the loop, collect
what it left, import it as hostile data and apply the gates — live in
``agentctl/attempt.py``, and this runner states only what is *its own*: the
candidate's profile for the position, the case's frozen record and Acceptance
Command, the gates that judge them (``_gate_policy``), and what a refusal means
for the measurement. The pinned Skills travel as the request's ``skills``
and the cancellation as its ``cancellation``, so a replay honours the same
two rules the live path does rather than a second version of them.

The profiles' Endpoint Settings are part of what a candidate is.
A candidate carries ``endpoints``: profile name ->
``endpoints.canonical``'s mapping, which names the key's variable and never a
key value. The endpoints are canonicalised and hashed with the rest, so two
candidates that differ only in an endpoint have different addresses; a
candidate recorded without endpoints has no such key, reads as ``{}`` and keeps both
its sha256 and its meaning — every profile on its ``worker_model_id``. The
runner resolves each position's endpoint from the candidate and runs that
position through ``endpoint_for``, so the model, address and key variable the
candidate names are the ones measured.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path

import yaml
from psycopg.types.json import Jsonb

from . import (attempt, config, debuglog, endpoints, gates, profiles, projects,
               queue, repomap, skills)
from .agent.model import InfraError, ModelError
from .sandbox import SandboxError, UnsafeOutput, image_for
from .workspace import Checkout, CheckoutError

COMPONENT = "replay"

# The keys a candidate may name ("a set of profiles, prompts, a
# Worker model id and a set of active skill versions", plus each profile's
# Endpoint Settings). A key outside these is refused rather than
# ignored: ignoring one would let two different configurations hash the same,
# which is the one failure a registry addressed by hash must not have.
# ``endpoints`` is optional: a candidate recorded without endpoints has no such key,
# and absent means ``{}`` — every profile on ``worker_model_id`` — so the old
# record keeps its hash and its meaning.
CANDIDATE_KEYS = ("profiles", "prompts", "worker_model_id", "skill_versions",
                  "endpoints")

# The keys a caller must supply: everything the optional ``endpoints`` is
# not. The four are the original candidate, and a record in that shape is still
# a complete candidate.
REQUIRED_CANDIDATE_KEYS = ("profiles", "prompts", "worker_model_id",
                           "skill_versions")

# The queue's terminal states that this module reads as finished (above).
FINISHED_STATES = ("done", "failed")

# The one list inside a profile whose order carries no meaning: the set of
# tools a Worker may call (``profiles.TOOLS``). Every other list keeps its
# order, because a prompt's lines and a path list may carry meaning.
UNORDERED_PROFILE_LISTS = ("allowed_tools",)


def _canonical(value):
    """A mapping with sorted keys, a sequence in its own order.

    The recursion every normaliser below shares. A mapping's key order is not
    information, so it never reaches the hash; a list's order is left alone
    here and sorted only by the normaliser that knows the list is a set.
    """
    if isinstance(value, Mapping):
        return {str(key): _canonical(value[key])
                for key in sorted(value, key=lambda key: str(key))}
    if isinstance(value, (list, tuple)):
        return [_canonical(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    raise ValueError(f"a candidate carries JSON values only, not {type(value).__name__}")


def _name(value, what) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"a {what} name is a non-empty string, not {value!r}")
    return value


def _profiles(value) -> list[list]:
    """A candidate's profiles as ``[[name, body], ...]``, sorted by name.

    A mapping ``name -> profile`` or a list of profiles that name themselves;
    in both forms the name is the key and the body is the profile without its
    own ``name``, so the two spellings of the same set hash the same. A
    profile's ``allowed_tools`` is sorted: it is a set of tools, and its order
    carries no meaning (the module docstring of ``agentctl/profiles.py``).
    """
    if isinstance(value, Mapping):
        items = list(value.items())
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        items = []
        for profile in value:
            if not isinstance(profile, Mapping):
                raise ValueError("every profile is a mapping that names itself")
            items.append((profile.get("name"), profile))
    else:
        raise ValueError("profiles is a mapping of names or a list of named profiles")

    out: list[list] = []
    seen: set[str] = set()
    for name, profile in items:
        name = _name(name, "profile")
        if not isinstance(profile, Mapping):
            raise ValueError(f"profile {name!r} is a mapping of its fields")
        if name in seen:
            raise ValueError(f"profile {name!r} is named twice")
        seen.add(name)
        body = {key: item for key, item in profile.items() if key != "name"}
        for key in UNORDERED_PROFILE_LISTS:
            if key in body and isinstance(body[key], (list, tuple)):
                body[key] = sorted(body[key], key=lambda item: str(item))
        out.append([name, _canonical(body)])
    return sorted(out, key=lambda pair: pair[0])


def _prompts(value) -> list[list]:
    """A candidate's prompts as ``[[name, text], ...]``, sorted by name.

    A mapping ``name -> text`` or a list of ``{"name", "text"}`` mappings; the
    text is the prompt's whole content, so it is canonicalised as it stands and
    a named prompt carries nothing else.
    """
    if isinstance(value, Mapping):
        items = list(value.items())
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        items = []
        for prompt in value:
            if not isinstance(prompt, Mapping) or set(prompt) != {"name", "text"}:
                raise ValueError("every prompt is {'name': ..., 'text': ...}")
            items.append((prompt["name"], prompt["text"]))
    else:
        raise ValueError("prompts is a mapping of names or a list of named prompts")

    out: list[list] = []
    seen: set[str] = set()
    for name, body in items:
        name = _name(name, "prompt")
        if name in seen:
            raise ValueError(f"prompt {name!r} is named twice")
        seen.add(name)
        out.append([name, _canonical(body)])
    return sorted(out, key=lambda pair: pair[0])


def _skill_versions(value) -> list[list]:
    """A candidate's skill versions as ``[[name, version], ...]``, sorted.

    A set of active versions, so its order never reaches the hash: a mapping
    ``name -> version``, a list of ``{"name", "version"}`` mappings, or a list
    of ``[name, version]`` pairs all normalise to the same sorted list.
    """
    if isinstance(value, Mapping):
        items = list(value.items())
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        items = []
        for item in value:
            if isinstance(item, Mapping) and "name" in item and "version" in item:
                items.append((item["name"], item["version"]))
            elif (isinstance(item, Sequence) and not isinstance(item, (str, bytes))
                  and len(item) == 2):
                items.append((item[0], item[1]))
            else:
                raise ValueError(
                    "every skill version is {'name': ..., 'version': ...} or [name, version]")
    else:
        raise ValueError("skill_versions is a mapping or a list of named versions")

    out: list[list] = []
    seen: set[str] = set()
    for name, version in items:
        name = _name(name, "skill")
        if name in seen:
            raise ValueError(f"skill {name!r} has two versions")
        seen.add(name)
        if isinstance(version, bool) or not isinstance(version, (int, str)):
            raise ValueError(f"skill {name!r} needs an integer or text version")
        out.append([name, version])
    return sorted(out, key=lambda pair: (pair[0], str(pair[1])))


def _key_variable(value, profile) -> str:
    """One endpoint's key *variable*: a name ending in ``_API_KEY``, or "".

    A candidate stores ``endpoints.canonical``'s mapping, which names where a
    key lives; a value that is not such a name is refused here rather than
    carried into a record. An empty name is a keyless local endpoint and is
    allowed.
    """
    if value in (None, ""):
        return ""
    if not isinstance(value, str) or not endpoints.KEY_ENV_RE.match(value):
        raise ValueError(
            f"the endpoint for {profile!r} names api_key_env {value!r}, which is"
            f" not a variable's name ending in _API_KEY — a candidate carries"
            f" the key's variable, never its value")
    return value


def _endpoints(value) -> dict:
    """A candidate's endpoints as ``{profile: canonical settings}``, sorted.

    The mapping's key is the profile whose requests the Endpoint Settings serve,
    and its value is ``endpoints.canonical``'s mapping — provider, address,
    model, key variable, temperature, reasoning, context window and locality.
    A mapping's key order is not information, so the result is ``_canonical``'s
    sorted form; two candidates that mention the same endpoints in another order
    are one candidate.
    """
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("endpoints is a mapping of profile name to Endpoint Settings")

    out: dict = {}
    for profile, settings in value.items():
        profile = _name(profile, "endpoint")
        if not isinstance(settings, Mapping):
            raise ValueError(
                f"the endpoint for {profile!r} is a mapping of Endpoint Settings")
        canonical = _canonical(dict(settings))
        _key_variable(canonical.get("api_key_env"), profile)
        out[profile] = canonical
    return _canonical(out)


def _canonical_config(config) -> dict:
    """The canonical form of a candidate, the object its sha256 addresses.

    **The canonicalisation rule** (the one thing a hash-addressed registry must
    state): the keys are exactly ``profiles``, ``prompts``, ``worker_model_id``,
    ``skill_versions`` and, when it has any, ``endpoints``; a mapping's keys are
    sorted; the four named collections — the profiles, the prompts, the skill
    versions and the endpoints keyed by profile — are *sets*, so each is sorted
    by name; and inside a profile ``allowed_tools`` is sorted too, because it is
    the set of tools a Worker may call. Every other list keeps its own order,
    because a list whose order is not named here may carry meaning and silently
    reordering it would hide a real configuration change. The result is
    JSON-serialisable, so the same logical configuration always produces the
    same bytes and the same hash.

    ``endpoints`` is omitted when empty. That is what keeps a candidate recorded
    without endpoints — whose canonical form has four keys — at the same address: the
    absent mapping and ``{}`` are the same configuration, every profile on
    ``worker_model_id``, and neither is bytes the record did not have.
    """
    if not isinstance(config, Mapping):
        raise ValueError("a candidate is a mapping of its keys")
    unknown = sorted(str(key) for key in config if key not in CANDIDATE_KEYS)
    if unknown:
        raise ValueError(
            f"unknown candidate keys: {', '.join(unknown)} — a candidate names"
            f" exactly {', '.join(CANDIDATE_KEYS)}")
    missing = [key for key in REQUIRED_CANDIDATE_KEYS if key not in config]
    if missing:
        raise ValueError(f"missing candidate keys: {', '.join(missing)}")

    model_id = config["worker_model_id"]
    if not isinstance(model_id, str) or not model_id.strip():
        raise ValueError("worker_model_id is a non-empty string")

    canonical = {
        "profiles": _profiles(config["profiles"]),
        "prompts": _prompts(config["prompts"]),
        "worker_model_id": model_id,
        "skill_versions": _skill_versions(config["skill_versions"]),
    }
    profile_endpoints = _endpoints(config.get("endpoints"))
    if profile_endpoints:
        canonical["endpoints"] = profile_endpoints
    return canonical


def _payload(canonical: dict) -> bytes:
    """The canonical bytes: sorted keys, no whitespace, ASCII, UTF-8."""
    return json.dumps(
        canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def canonical_sha256(config) -> str:
    """The sha256 that addresses a candidate configuration.

    The hash of ``_canonical_config(config)``'s canonical bytes, so it is
    order-independent and deterministic: a mapping's key order, the order of
    the profiles, prompts, skill versions and endpoints, and the order of a
    profile's ``allowed_tools`` all leave it unchanged, while any real change
    to the configuration — including one endpoint — changes it. Raises
    :class:`ValueError` on anything that is not a candidate of the keys
    :data:`CANDIDATE_KEYS` names.
    """
    return hashlib.sha256(_payload(_canonical_config(config))).hexdigest()


def case_from_task(conn, task_id) -> int:
    """Record a finished code Task as a replay case; returns the case's id.

    Reads the Task's pinned ``base_sha``, its Acceptance Command and the frozen
    test hashes of the execution that finished it (its current claim epoch)
    into one ``replay_cases`` row. The Task itself is never written to.

    A Task that is not finished — not ``done`` or ``failed`` — is not a code
    Task, or has no base SHA, is refused with :class:`ValueError` naming why
    (the reading is the module docstring's). The record is append-only, so a
    second call records a second case; curating the corpus is the human's act,
    not this function's.
    """
    row = conn.execute(
        "SELECT id, project_id, state, kind, base_sha, acceptance, claim_epoch"
        " FROM tasks WHERE id = %s",
        (task_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"task {task_id} does not exist")
    _, project_id, state, kind, base_sha, acceptance, epoch = row
    if state not in FINISHED_STATES:
        raise ValueError(
            f"task {task_id} is {state}, not finished — a replay case is a"
            " finished code Task")
    if kind != "code":
        raise ValueError(
            f"task {task_id} is a {kind} Task — a replay case is a code Task")
    if not base_sha:
        raise ValueError(
            f"task {task_id} has no base SHA — every finished Task has one"
            " pinned")

    # A path a cross-check extended has two records; the case keeps the first,
    # the test Stage's own — a replay runs the Task's three Stages and no
    # cross-check, so that is the file its implementation Stage must hold.
    frozen = dict(conn.execute(
        "SELECT path, sha256 FROM frozen_files WHERE task_id = %s AND epoch = %s"
        " ORDER BY path, attempt_id DESC",
        (task_id, epoch),
    ).fetchall())
    case_id = conn.execute(
        "INSERT INTO replay_cases (task_id, base_sha, acceptance, frozen)"
        " VALUES (%s, %s, %s, %s) RETURNING id",
        (task_id, base_sha, acceptance, Jsonb(frozen)),
    ).fetchone()[0]
    conn.commit()
    debuglog.emit(COMPONENT, "replay.case", project=project_id, task=task_id,
                  epoch=epoch, case=case_id, base_sha=base_sha,
                  acceptance=acceptance, frozen=sorted(frozen))
    return case_id


def store_candidate(conn, config) -> str:
    """Store a candidate by its sha256; returns that sha256.

    Idempotent: the same logical configuration — however its keys, profiles,
    prompts, skill versions and endpoints are ordered — stores one row, because
    it is one hash. The row holds the canonical form, so the config it carries
    always hashes back to the sha256 it is keyed by. A candidate with no
    endpoints stores the four-key form an older record has, because ``{}`` is
    the same configuration and the old address must not move. The registry is
    append-only, so a stored candidate can never be rewritten.
    """
    canonical = _canonical_config(config)
    sha256 = hashlib.sha256(_payload(canonical)).hexdigest()
    cursor = conn.execute(
        "INSERT INTO replay_candidates (sha256, config) VALUES (%s, %s)"
        " ON CONFLICT (sha256) DO NOTHING",
        (sha256, Jsonb(canonical)),
    )
    stored = cursor.rowcount == 1
    conn.commit()
    debuglog.emit(COMPONENT, "replay.candidate", sha256=sha256, stored=stored)
    return sha256


# --- the runner -----------------------------------------------------------------
#
# Everything below measures one case under one candidate. Nothing here writes a
# live Task, a branch, a pull request or a Frozen Test Set: the only row a run
# produces is its own `replay_runs` row, and the frozen record it judges the
# Stage's output against lives in memory for the length of the run.
#
# The technique is carry.py's, deliberately: the same clean export of the commit
# under judgment, the same real gates on the Scheduler's own change list, the
# same fresh Sandbox per Worker. What is absent is the live path: no queue
# write, no branch, no push, no pull request, no retry budget — and nothing here
# calls ``carry``.

# The verdict a run records. A whole replay that every gate accepted is `pass`;
# a refusal records the gate that refused it — `paths`, `protected`,
# `frozen`, `parse`, `red`, `green` and `report`, `stalled` and `budget`,
# or `unsafe`, `model` and `infra` for a failure that judged no work, never a
# second definition of the vocabulary.
VERDICT_PASS = "pass"

# The four things a case may carry to name the repository a replay clones. A
# case read out of `replay_cases` carries none of them, and the deployment
# resolves the repository instead; a caller replaying a repository
# this deployment does not hold names it here, and the signature stays the
# same.
REPOSITORY_KEYS = ("clone_url", "git_user", "git_token", "root")

# The file suffixes the parse gate knows (`_PARSE_COMMANDS`).
_PARSED_SUFFIXES = (".py", ".js", ".mjs", ".cjs")

# A replay is not a Task execution, so its events carry the case's Task and
# epoch 0: an execution's own events keep their claim epoch, and the sink's
# exec directory for the replay stays separate from the build it re-measures.
REPLAY_EPOCH = 0


@dataclass
class _Position:
    """One Worker position's facts, as this runner gathered them itself."""

    stage: str
    worker: int
    start: str
    gate: str = VERDICT_PASS
    detail: str = ""
    tokens_in: int = 0
    tokens_out: int = 0
    turns: int = 0
    exit_code: int | None = None
    tests: tuple | None = None

    def as_dict(self) -> dict:
        return {"stage": self.stage, "worker": self.worker, "gate": self.gate,
                "detail": self.detail, "tokens_in": self.tokens_in,
                "tokens_out": self.tokens_out, "turns": self.turns,
                "exit_code": self.exit_code, "tests": self.tests}


@dataclass
class _Run:
    """What one case under one candidate needs, read once from the queue."""

    case: dict
    task: dict
    project: dict
    plan: dict
    image: str
    labels: dict
    protected: tuple
    frozen: dict = field(default_factory=dict)
    red_tests: int = 0


# --- reading the case, the candidate and the repository -------------------------


def _case_row(conn, case) -> dict:
    """The replay case a run judges, read fresh from the stored record.

    ``case`` is the case's id, or a mapping that names one — the row the store
    holds, or a caller's copy of it with the ``repository`` below added. The
    row itself is always read from ``replay_cases``, so the base SHA, the
    Acceptance Command and the Frozen Test Set a run is judged against are the
    record's and never a caller's.
    """
    case_id = case.get("id") if isinstance(case, Mapping) else case
    if isinstance(case_id, bool) or not isinstance(case_id, int):
        raise ValueError("a replay case is a case id or a mapping that names one")
    row = conn.execute(
        "SELECT id, task_id, base_sha, acceptance, frozen FROM replay_cases"
        " WHERE id = %s", (case_id,)).fetchone()
    if row is None:
        raise ValueError(f"replay case {case_id} does not exist")
    return {"id": row[0], "task_id": row[1], "base_sha": row[2],
            "acceptance": row[3], "frozen": dict(row[4] or {})}


def _candidate(conn, candidate) -> tuple[str, dict]:
    """``(sha256, canonical config)`` for the candidate under measurement.

    A stored candidate's sha256, or the candidate's keys — which must already
    be stored, because a run references the registry row (a candidate
    is addressed by the sha256 of its canonical form, and the run records which
    one it measured).

    The returned configuration always names ``endpoints``: a record stored
    without endpoints has no such key, and here it reads as ``{}`` — every profile on
    ``worker_model_id`` — without its stored bytes or sha256 changing. For the
    same reason the raw-candidate branch adds the empty mapping only after its
    hash is computed: the mapping is meaning, not a fifth value that moves an
    old address.
    """
    if isinstance(candidate, str):
        row = conn.execute(
            "SELECT config FROM replay_candidates WHERE sha256 = %s",
            (candidate,)).fetchone()
        if row is None:
            raise ValueError(f"candidate {candidate} is not stored")
        stored = dict(row[0] or {})
        stored.setdefault("endpoints", {})
        return candidate, stored
    canonical = _canonical_config(candidate)
    sha256 = hashlib.sha256(_payload(canonical)).hexdigest()
    stored = conn.execute(
        "SELECT 1 FROM replay_candidates WHERE sha256 = %s", (sha256,)).fetchone()
    if stored is None:
        raise ValueError(
            f"candidate {sha256} is not stored — store it before replaying it")
    canonical.setdefault("endpoints", {})
    return sha256, canonical


def _repository(conn, case: dict) -> dict:
    """Where a replay reaches the repository its case's base SHA lives in.

    A case that names its own repository — ``clone_url``, ``git_user``,
    ``git_token`` and ``root`` — is the seam a test without a forge, or an
    operator replaying a repository this deployment does not hold, uses.
    Otherwise the deployment's own configuration resolves it: the
    Task's project on the forge's internal URL, the bot's identity (the token
    reaches a git command only through its environment, as every Checkout call
    does) and the builder's own checkout root, under a `replay` subdirectory so
    a replay never shares a path with a Task's own checkout.
    """
    carried = case.get("repository") if isinstance(case, Mapping) else None
    if carried is not None:
        if not isinstance(carried, Mapping):
            raise ValueError("a case's repository is a mapping")
        missing = [key for key in REPOSITORY_KEYS if not carried.get(key)]
        if missing:
            raise ValueError(
                f"a case's repository names {', '.join(missing)}")
        return {key: carried[key] for key in REPOSITORY_KEYS}

    row = conn.execute(
        "SELECT p.owner, p.repo FROM projects p JOIN tasks t ON t.project_id = p.id"
        " WHERE t.id = %s", (case["task_id"],)).fetchone()
    if row is None:
        raise ValueError(f"task {case['task_id']} has no project")
    # The checkout root is the builder's own constant; importing it here keeps
    # one definition of it rather than a second path that could drift.
    from . import builder
    settings = config.ForgejoSettings()
    token_path = Path(settings.bot_token_path)
    token = token_path.read_text(encoding="utf-8").strip() if token_path.is_file() else ""
    return {
        "clone_url": f"{str(settings.internal_url).rstrip('/')}/{row[0]}/{row[1]}.git",
        "git_user": config.optional("FORGEJO_BOT_USER", "tomsquad-bot"),
        "git_token": token,
        "root": str(Path(builder.CHECKOUT_ROOT) / "replay"),
    }


def _run_facts(conn, case: dict) -> _Run:
    """Everything one run reads once: the Task, its plan, its project."""
    task_row = conn.execute(
        "SELECT id, project_id, title, body FROM tasks WHERE id = %s",
        (case["task_id"],)).fetchone()
    if task_row is None:
        raise ValueError(f"the case's task {case['task_id']} does not exist")
    task = {"id": task_row[0], "project_id": task_row[1], "title": task_row[2],
            "body": task_row[3]}
    project_row = conn.execute(
        "SELECT id, slug, owner, repo, default_branch, worker_image, protected_paths"
        " FROM projects WHERE id = %s", (task["project_id"],)).fetchone()
    if project_row is None:
        raise ValueError(f"task {task['id']} has no project")
    project = {"id": project_row[0], "slug": project_row[1], "owner": project_row[2],
               "repo": project_row[3], "default_branch": project_row[4],
               "worker_image": project_row[5],
               "protected_paths": tuple(project_row[6] or ())}
    plan = queue.plan(conn, task["id"])
    # A replay runs the Task's three Stages and no cross-check: the cross-check
    # Worker stands in the report Stage by name, appends to frozen test files
    # and brings a second implementation round, none of which a case measures.
    from . import stages as plan_stages
    plan = {**plan, "stages": [
        {**stage, "workers": [worker for worker in stage["workers"]
                              if worker["profile"] != plan_stages.CROSSCHECK_PROFILE]}
        for stage in plan["stages"]]}
    if not plan["stages"]:
        raise ValueError(f"task {task['id']} has no Stages to replay")
    protected = tuple(projects.protected_paths(
        {"protected_paths": list(project["protected_paths"])}))
    return _Run(
        case=case, task=task, project=project, plan=plan,
        image=image_for({"slug": project["slug"],
                         "worker_image": project["worker_image"]}),
        labels={"tomsquad.db": conn.info.dbname,
                "tomsquad.task": str(task["id"]),
                "tomsquad.epoch": str(REPLAY_EPOCH)},
        protected=protected, frozen=dict(case["frozen"]),
    )


def _endpoint_version(endpoint) -> str:
    """The version of a rebuilt endpoint: the sha256 of its canonical form.

    The same address :meth:`endpoints.Resolver` gives the snapshot, so a run's
    evidence and a live request name one version of one configuration.
    """
    return hashlib.sha256(_payload(endpoints.canonical(endpoint))).hexdigest()


def _endpoint_from_canonical(profile, settings) -> endpoints.Endpoint:
    """Rebuild the immutable endpoint a candidate's canonical settings name.

    ``settings`` is ``endpoints.canonical``'s mapping, which a candidate stores
    rather than a file: the provider's rules, the address, the model, the key's
    variable, the temperature, the reasoning level, the context window and the
    declared locality. Rebuilding it here means a replay sends the request the
    candidate describes, without reading the deployment's Endpoint Settings —
    a replay measures the configuration it stored, never the one in force now.
    """
    if not isinstance(settings, Mapping):
        raise ValueError(
            f"the endpoint for {profile!r} is a mapping of Endpoint Settings")
    declared_profile = settings.get("profile")
    if declared_profile not in (None, profile):
        raise ValueError(
            f"the endpoint stored for {profile!r} says it serves"
            f" {declared_profile!r} — a candidate's endpoint serves the profile"
            f" it is keyed by")

    provider_data = settings.get("provider")
    if not isinstance(provider_data, Mapping):
        raise ValueError(
            f"the endpoint for {profile!r} carries no provider mapping")
    required = ("name", "api", "base_url", "api_key_env", "thinking_format",
                "levels", "temperature", "tool_choice", "passback")
    missing = [key for key in required if key not in provider_data]
    if missing:
        raise ValueError(
            f"the endpoint for {profile!r} names no provider {', '.join(missing)}")
    locality = settings.get("locality")
    try:
        provider = endpoints.Provider(
            name=str(provider_data["name"]),
            api=provider_data["api"],
            base_url=provider_data["base_url"],
            api_key_env=provider_data["api_key_env"],
            thinking_format=provider_data["thinking_format"],
            levels=provider_data["levels"],
            temperature=provider_data["temperature"],
            tool_choice=provider_data["tool_choice"],
            passback=provider_data["passback"],
            locality=locality,
        )
    except (TypeError, ValueError) as error:
        raise ValueError(
            f"the endpoint for {profile!r} has an invalid provider: {error}") from None

    model = settings.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ValueError(
            f"the endpoint for {profile!r} names no model — a candidate's"
            f" endpoint states the model its requests ask for")
    endpoint = endpoints.Endpoint(
        profile=profile,
        provider=provider,
        base_url=settings.get("base_url"),
        model=model.strip(),
        api_key_env=_key_variable(settings.get("api_key_env"), profile),
        temperature=settings.get("temperature"),
        reasoning=settings.get("reasoning"),
        context_window=settings.get("context_window"),
        version="",
        locality=locality,
    )
    return replace(endpoint, version=_endpoint_version(endpoint))


def _position_endpoints(run: _Run, canonical: dict, client) -> dict:
    """``{profile: Endpoint | None}`` for every position the case will run.

    A candidate's own endpoint is rebuilt from its stored canonical settings.
    A profile the candidate names no endpoint for is a candidate recorded
    without endpoints: its configuration is every profile on ``worker_model_id``, so
    the client's own deployment endpoint stays in force — after the check that
    the client serves that model. ``None`` is how the attempt seam's
    ``endpoint_for`` says exactly that (``ModelClient``'s default request).

    Every endpoint the candidate names is checked here, before a repository is
    cloned or a Sandbox created: a key variable that is unset is a
    configuration refusal naming the variable, not a model request
    that fails halfway through the measurement. Nothing is
    recorded when this raises — no run row exists for a configuration that
    never ran.
    """
    carried = canonical.get("endpoints") or {}
    resolved: dict = {}
    for profile, settings in carried.items():
        endpoint = _endpoint_from_canonical(profile, settings)
        name = endpoint.api_key_env
        if name and not (os.environ.get(name) or "").strip():
            raise ValueError(
                f"the candidate's endpoint for {profile!r} names the key"
                f" variable {name}, which is unset — set {name} before"
                f" replaying it")
        resolved[profile] = endpoint

    model_id = canonical["worker_model_id"]
    served = getattr(getattr(client, "settings", None), "model_id", None)
    for stage in run.plan["stages"]:
        for worker in stage["workers"]:
            profile = worker.get("profile")
            if profile in resolved:
                continue
            if served is not None and served != model_id:
                raise ValueError(
                    f"the candidate names the worker model {model_id!r} but the"
                    f" client serves {served!r} — a replay must run on the model"
                    f" the candidate names")
            resolved[profile] = None
    return resolved


def _labels(run: _Run, role: str) -> dict:
    """The Sandbox labels, with the role this Sandbox plays.

    Every Sandbox is labelled ``tomsquad.role`` — ``worker`` for the one a
    Worker's loop runs in, ``gate`` for the ones the gates own — so a replay's
    Sandboxes are swept and read exactly as a Task execution's are.
    """
    return {**run.labels, "tomsquad.role": role}


# --- applying the candidate's profiles and prompts -----------------------------


def _prompt_path(name: str) -> str:
    """The path inside the scratch tree one prompt's text is written to.

    A prompt name is ``testwriter`` or the file it names under ``prompts/``;
    both spellings are written where the profile's own ``system_prompt`` can
    point at them, and anything that could leave the scratch tree is refused.
    """
    if not isinstance(name, str) or not name.strip():
        raise ValueError("a prompt name is a non-empty string")
    text = name.strip()
    if text.startswith("/") or "\\" in text or ".." in text.split("/"):
        raise ValueError(f"prompt {name!r} is not a path under prompts/")
    if "/" in text:
        if not text.startswith(f"{profiles.PROMPTS_DIR}/"):
            raise ValueError(f"prompt {name!r} is not a path under prompts/")
        return text
    return f"{profiles.PROMPTS_DIR}/{text}.md"


def _profile_scope(name: str, body: dict, scope):
    """``(data, None)`` for one candidate profile, or ``(None, refusal)``.

    The resolver decides by the file a profile *is*, and a candidate's profile is a
    custom file: it does not exist in ``profiles/``, so it names a project and
    there is no global scope for it. The one exception is a name this
    repository ships: a candidate that names a built-in is replaying the
    shipped profile under its own prompt, and a built-in carries no scope — a
    body that puts one on it is refused by ``profiles.validate``'s own rule,
    quoted here so the refusal names the project the candidate was measured on.
    ``scope`` is the case's project, or ``None`` for a caller that has no case
    (the fast-tier test of this function). With no case there is nothing to
    compare against, so a custom profile keeps exactly the scope it stores —
    including none, which the validator then refuses in its own words.
    """
    data = {"name": name, **body}
    if profiles.is_builtin(name):
        declared = profiles.scope_of(data)
        if declared is not None:
            return None, (
                f"profile {name!r} is a shipped built-in and may not carry a"
                f" scope ({declared}) — a custom profile may not take a"
                f" built-in's name, and a built-in profile validates exactly"
                f" as before")
        return data, None
    if scope is None:
        return data, None
    declared = profiles.scope_of(data)
    if declared is None:
        # A candidate stored without a scope. The case's project is what its
        # profile needs, and a replay never adds it: the stored configuration
        # would then not be the one the registry holds.
        return None, (
            f"profile {name!r} declares no scope and the case is a Task of"
            f" {scope} — a candidate's custom profile names a project, and a"
            f" candidate stored without one cannot be replayed; store the"
            f" candidate with scope {scope}")
    if declared != scope:
        return None, (
            f"profile {name!r} is scoped to {declared} and the case is a Task"
            f" of {scope} — a replay measures a candidate on its own project's"
            f" history, and a scope it never ran under is not that history")
    return data, None


def _apply_candidate(canonical: dict, root: Path, *, scope=None) -> dict:
    """The candidate's profiles and prompts, applied to a scratch tree.

    Returns ``profiles_by_name``. Each profile is validated by
    ``profiles.validate`` — the **one** validation the builder's loader and the
    panel's editor share — against the scratch root, so a candidate the
    builder would refuse cannot be replayed at all; each prompt's text is
    written under ``prompts/`` and each validated profile under ``profiles/``,
    so the scratch tree is the candidate configuration a run applies. The
    profile the Workers then run with points at its prompt file **absolutely**,
    because ``run_worker`` reads the system prompt from disk and the repository
    is not the candidate's to write. Nothing here touches
    the repository's own ``profiles/`` or ``prompts/``.

    ``scope`` is the case's project as ``project:<slug>``. A
    candidate's custom profile names a project, and a replay is measured on one
    project's history, so a candidate measured on *this* case applies the
    stored scope — and a stored scope is never rewritten to fit the case, nor
    added to a profile stored without one: both are refused by name, the first
    naming the two projects and the second naming the scope the candidate would
    need. A name this repository ships is a built-in and keeps no scope; its
    validation is exactly the built-in's.
    """
    root = Path(root)
    directory = root / profiles.PROFILE_DIR.name
    directory.mkdir(parents=True, exist_ok=True)
    written = {}
    for name, text in canonical["prompts"]:
        relative = _prompt_path(name)
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text if isinstance(text, str) else "", encoding="utf-8")
        written[relative] = target

    applied: dict = {}
    for name, body in canonical["profiles"]:
        data, refusal = _profile_scope(name, body, scope)
        if refusal is not None:
            raise ValueError(refusal)
        try:
            validated = profiles.validate(data, root=root)
        except profiles.ProfileError as error:
            raise ValueError(f"profile {name!r}: {error}") from None
        prompt = validated["system_prompt"]
        if prompt not in written:
            raise ValueError(
                f"profile {name!r} names the prompt {prompt!r}, which the"
                f" candidate does not carry")
        (directory / f"{name}.yaml").write_text(
            yaml.safe_dump({**validated, "system_prompt": prompt}),
            encoding="utf-8")
        validated["system_prompt"] = str(written[prompt])
        applied[name] = validated
    return applied


def _profile_for(run: _Run, worker: dict, applied: dict) -> dict:
    """The candidate's profile for one Worker position, or a refusal.

    The plan names a profile per Worker; a candidate that does not carry it is
    not the configuration under measurement, so it is refused rather than
    silently completed from the repository (a candidate is a set of
    profiles, prompts, a model id and skill versions).
    """
    name = worker.get("profile")
    if name not in applied:
        raise ValueError(
            f"the candidate carries no profile {name!r} — the case's plan names"
            f" it for the {worker['ordinal']}. Worker of the {run.task['title']!r}"
            f" Task")
    return applied[name]


# --- the candidate's pinned Skills ---------------------------------------------


def _pinned_skills(conn, canonical: dict, project_id) -> tuple:
    """The candidate's pinned Skill versions, as the claim's own pin shape.

    Returns ``(name, version, sha256)`` triples — the shape
    ``queue.parse_skill_pins`` reads from a live attempt's ``tasks.skill_pins``,
    so a replay and a live attempt load a skill the same way — for every
    ``(name, version)`` the candidate names, in name order. The queue is the only
    source: a pin is read from ``skill_versions`` at exactly the
    version the candidate names — never ``skills.current_version``, because a
    replay must measure the configuration it stored and not the one in force now
    — and its sha256 is the hash the approval recorded for that version.

    The body is verified here, against that sha256, before anything is exported,
    because a recorded run must not report a configuration it did not apply.
    An unknown name, a version that was never approved
    and a body whose bytes moved each raise :class:`ValueError` naming the
    skill — the same refusals a live attempt's pin gives, in the candidate's own
    words. A Worker skill applies to the Stage types its ``stages`` names, so
    the caller filters by Stage type in :func:`_skills_for` rather than
    injecting a pin everywhere.
    """
    pins: list = []
    for name, version in canonical["skill_versions"]:
        row = conn.execute(
            "SELECT s.name, v.version, v.body, v.sha256"
            " FROM skills s JOIN skill_versions v ON v.skill_id = s.id"
            " WHERE s.audience = 'worker' AND s.name = %s AND v.version = %s"
            " AND (s.project_id IS NULL OR s.project_id = %s)"
            " ORDER BY s.project_id NULLS LAST",
            (name, version, project_id)).fetchone()
        if row is None:
            known = conn.execute(
                "SELECT 1 FROM skills s WHERE s.audience = 'worker'"
                " AND s.name = %s AND (s.project_id IS NULL OR s.project_id = %s)",
                (name, project_id)).fetchone()
            if known is None:
                raise ValueError(
                    f"the candidate pins the skill {name!r}, which is not an"
                    f" approved Worker skill")
            raise ValueError(
                f"the candidate pins version {version!r} of the skill {name!r},"
                f" which was never approved at that version")
        if skills.sha256(row[2]) != row[3]:
            raise ValueError(
                f"the skill {name!r} version {version} does not match the"
                f" sha256 recorded at its approval")
        pins.append((row[0], row[1], row[3]))

    resolved = queue.parse_skill_pins(
        [{"name": name, "version": version, "sha256": sha256}
         for name, version, sha256 in pins])
    if resolved:
        debuglog.emit(COMPONENT, "replay.skills",
                      skills=[{"skill": name, "version": version}
                              for name, version, _sha256 in resolved])
    return resolved


def _skills_for(conn, pins, project_id, stage_type) -> tuple:
    """The pinned Skills one Stage type receives, as ``(name, version, body)``.

    The shape ``briefing.worker_briefing(skills=...)`` renders and
    ``attempts.skills`` records, read the way ``carry._load_skills`` reads a
    live attempt's pin: the version the pin names, from the queue, its bytes
    carried only when they are the bytes the pin's sha256 covers, and only for a
    Stage type its own skill declares. ``pins`` are
    ``queue.parse_skill_pins``'s triples, exactly what ``_pinned_skills``
    returned. A version the queue no longer holds is the same
    :class:`ValueError` the live path raises.
    """
    carried: list = []
    for name, version, sha256 in pins:
        row = conn.execute(
            "SELECT s.stages, v.body FROM skills s"
            " JOIN skill_versions v ON v.skill_id = s.id"
            " WHERE s.audience = 'worker' AND s.name = %s AND v.version = %s"
            " AND (s.project_id IS NULL OR s.project_id = %s)"
            " ORDER BY s.project_id NULLS LAST",
            (name, version, project_id)).fetchone()
        if row is None:
            raise ValueError(
                f"the candidate pins version {version} of the skill {name!r},"
                f" which the queue does not hold")
        stages, body = row
        if stage_type not in (stages or ()):
            continue
        if skills.sha256(body) != sha256:
            raise ValueError(
                f"the skill {name!r} version {version} does not match the"
                f" sha256 recorded at its approval")
        carried.append((name, version, body))
    return tuple(carried)


# --- one position ---------------------------------------------------------------


class _tree:
    """A clean export of one commit, tracked files only, removed afterwards."""

    def __init__(self, checkout, ref: str):
        self.checkout = checkout
        self.ref = ref
        self.directory = None

    def __enter__(self) -> Path:
        self.directory = tempfile.TemporaryDirectory(prefix="tsq-replay-tree-")
        path = Path(self.directory.name)
        self.checkout.export_tree(path, self.ref)
        return path

    def __exit__(self, *exc) -> None:
        self.directory.cleanup()


def _summary(acceptance) -> tuple:
    """``(exit_code, (tests, failures, errors, skipped))``, or None without a report."""
    summary = acceptance.junit
    tests = None if summary is None else (summary.tests, summary.failures,
                                          summary.errors, summary.skipped)
    return acceptance.exit_code, tests


def _attempt_request(run: _Run, checkout, stage: dict, worker: dict,
                     position: _Position, profile: dict, start: str,
                     skills=(), cancellation=None, endpoint=None,
                     ) -> attempt.AttemptRequest:
    """The one request this position's attempt is stated with.

    Everything here is data the runner already holds: the revision the case is
    measured from, the candidate's own profile for this Worker, the endpoint
    resolved for it, the Skills resolved for this Stage type, the
    case's frozen record and the project's protected paths, and the map of
    the starting commit — rendered from the runner's own export of it, exactly
    as the live path renders it.
    """
    with _tree(checkout, start) as tree:
        map_text = repomap.render(tree, own_paths=worker.get("paths") or ())
    return attempt.AttemptRequest(
        start_sha=start,
        profile=profile,
        endpoint=endpoint,
        worker=worker,
        stage_type=stage["type"],
        briefing_inputs={"task": run.task, "plan": run.plan, "stage": stage,
                         "worker": worker},
        skills=tuple(skills or ()),
        frozen=tuple(sorted(run.frozen)),
        protected=tuple(run.protected),
        repomap=map_text,
        # A replay holds no lease of its own, so a caller that must be
        # able to stop one hands it the same kind of signal the live path reads.
        cancellation=cancellation,
        deadline_s=profile["timeout"],
        gate_policy=partial(_gate_policy, run, stage, worker, position),
        image=run.image,
        labels=_labels(run, "worker"),
        correlation={"task": run.task["id"], "epoch": REPLAY_EPOCH})


def _gate_policy(run: _Run, stage: dict, worker: dict, position: _Position,
                 view) -> attempt.AttemptGate:
    """The runner's gate policy for one position.

    The gates are the real ones, applied to the runner's own change list in its
    own checkout. What this adds is the shape the seam reads and the record the
    position keeps for the run's evidence; a refusal is recorded here, because
    what a refusal means for the measurement — a lower score, a verdict — is the
    runner's to say and not the seam's.
    """
    try:
        return _judge(run, view, stage, worker, position)
    except gates.StageFailure as failure:
        position.gate = failure.facts.get("gate") or "gate"
        position.detail = failure.facts.get("detail") or str(failure)
        raise


def _tests_of(summary) -> tuple | None:
    """``(tests, failures, errors, skipped)`` from a JUnit summary, or None."""
    if summary is None:
        return None
    return (summary.tests, summary.failures, summary.errors, summary.skipped)


def _judge(run: _Run, view, stage: dict, worker: dict,
           position: _Position) -> attempt.AttemptGate:
    """Apply this Stage's real gates to the runner's own change list.

    The same gates the Scheduler applies, in the same order, on the change list
    the seam computed in this runner's own checkout against the commit the
    Worker started from — never anything the Worker says about its own work. A
    test Stage that passes freezes the files it produced *in memory* (the
    queue's ``frozen_files`` is insert-only and a replay writes no live row); an
    implementation Stage's last Worker must be green against the replay's own
    red run; the report Stage may add a file and change no tracked one. Every
    branch answers with the gate's own result.
    """
    checkout = view.checkout
    changes = list(view.changed_paths)
    stage_type = view.stage_type
    labels = _labels(run, "gate")

    if stage_type == "test":
        gates.check_paths(changes, worker["paths"])
        head = checkout.commit(f"replay {run.case['id']}: test {position.worker}")
        with _tree(checkout, head) as tree:
            gates.check_frozen(tree, run.frozen)
            parsed = [path for status, path in changes
                      if status in ("A", "M") and path.endswith(_PARSED_SUFFIXES)]
            gates.check_parse(tree, parsed, image=run.image, labels=labels)
            acceptance = gates.run_acceptance(tree, run.case["acceptance"],
                                              image=run.image, labels=labels)
        position.exit_code, position.tests = _summary(acceptance)
        gates.verdict_red(acceptance)
        # The test Stage's own frozen record, exactly as `queue.freeze` writes
        # it for a live Task — kept in memory, because a replay writes no row.
        run.red_tests = acceptance.junit.tests if acceptance.junit else 0
        for status, path in changes:
            if status in ("A", "M"):
                run.frozen[path] = checkout.file_hash(path)
        return attempt.AttemptGate(exit_code=position.exit_code,
                                   junit=acceptance.junit)

    if stage_type == "implementation":
        gates.check_paths(changes, worker["paths"], protected=run.protected)
        head = checkout.commit(
            f"replay {run.case['id']}: implementation {position.worker}")
        summary = None
        with _tree(checkout, head) as tree:
            gates.check_frozen(tree, run.frozen)
            if worker is stage["workers"][-1]:
                acceptance = gates.run_acceptance(tree, run.case["acceptance"],
                                                  image=run.image, labels=labels)
                position.exit_code, position.tests = _summary(acceptance)
                summary = acceptance.junit
                gates.verdict_green(acceptance, run.red_tests)
        return attempt.AttemptGate(exit_code=position.exit_code, junit=summary)

    if stage_type == "report":
        # The report Stage's note is its whole product: it may add a file and
        # changes no tracked one, and nothing it leaves is committed.
        gates.check_report(changes)
        checkout.reset_to(position.start)
        return attempt.AttemptGate()

    raise ValueError(f"a replay runs test, implementation and report Stages,"
                     f" not {stage_type!r}")


# --- run_case -------------------------------------------------------------------


def run_case(conn, candidate, case, *, client, cancellation=None) -> dict:
    """Replay one case under one candidate; records and returns its run.

    The candidate's profiles, prompts, Worker model id and each profile's
    endpoint are applied; the case's Stages run in list order through the
    **real gates** (``agentctl/gates.py``) in **fresh Sandboxes**, against a
    **clean export of the case's ``base_sha``**, and one ``replay_runs`` row
    records the verdict, the attempts, the tokens and the positions' gate
    results. The endpoint is a per-position fact: each Worker's loop is
    handed the endpoint its candidate names through the attempt seam's
    ``endpoint_for``, so a candidate whose two profiles name two models runs
    each position on its own. A profile the candidate names no endpoint for is
    an older candidate: every profile on ``worker_model_id``, which is the
    client's own deployment endpoint after the check that the client serves
    that model.

    It **writes no branch, opens no pull request and touches no live ``tasks``
    or ``attempts`` row**. Each Worker gets exactly one attempt; the
    retry budget belongs to the Scheduler, not to a measurement.

    Every position runs through ``agentctl/attempt.py``, the same seam
    live execution runs through, so the candidate's pinned Skills and the
    caller's ``cancellation`` reach a replay by the same route they reach a Task.
    ``cancellation`` is the replay's own stop signal — ``attempt.lost_lease_cancellation``
    over a registry, or any callable taking a boundary name — and the seam reads
    it at its dispatch and gate boundaries; ``None`` (the default) means this
    replay has nothing to be cancelled by, which is what every caller that does
    not hold a lease gets.

    Returns the recorded row's fields: ``id``, ``candidate``, ``case_id``,
    ``verdict``, ``attempts``, ``tokens_in``, ``tokens_out`` and ``evidence``.
    A repository it cannot reach, a candidate the registry does not hold, an
    endpoint whose key variable is unset, or — for a profile the candidate
    names no endpoint for — a client not serving ``worker_model_id`` **raises
    before anything is recorded**: no measurement happened, and a row claiming
    a verdict for one would be a false record.
    """
    case_row = _case_row(conn, case)
    # A caller's copy of the case may name the repository the replay clones
    # (``_case_row`` reads the record itself, which carries no such column).
    if isinstance(case, Mapping) and case.get("repository") is not None:
        case_row["repository"] = case["repository"]
    sha256, canonical = _candidate(conn, candidate)
    model_id = canonical["worker_model_id"]

    repository = _repository(conn, case_row)
    run = _run_facts(conn, case_row)
    # Each position's endpoint is resolved, and every key variable it
    # names is checked, before the repository is cloned or a Sandbox created.
    # A candidate whose endpoint names an unset key refuses the case here, and
    # no run row exists for a configuration that never ran.
    # The single "the client serves the candidate's model" check is
    # now the fallback branch's, because a candidate with its own endpoint has
    # said which model serves each position.
    position_endpoints = _position_endpoints(run, canonical, client)
    # The candidate's pinned Skills are resolved and verified *before*
    # anything is exported or briefed, so a pin that cannot be honoured refuses
    # the case rather than producing a run whose evidence names a configuration
    # the briefings did not carry.
    pinned = _pinned_skills(conn, canonical, run.project["id"])
    work = Path(repository["root"]) / f"case-{case_row['id']}-{uuid.uuid4().hex[:10]}"
    shutil.rmtree(work, ignore_errors=True)

    records: list = []
    attempts = 0
    passed = 0
    tokens_in = 0
    tokens_out = 0
    positions = sum(len(stage["workers"]) for stage in run.plan["stages"])
    refusal: _Position | None = None
    applied: dict = {}
    try:
        with tempfile.TemporaryDirectory(prefix="tsq-replay-src-") as scratch:
            # The case is a Task of one project, and that is the scope
            # a candidate whose profiles are custom must name.
            applied = _apply_candidate(canonical, Path(scratch),
                                       scope=f"{profiles.SCOPE_PREFIX}"
                                             f"{run.project['slug']}")
            checkout = Checkout.create(
                work, clone_url=repository["clone_url"],
                username=repository["git_user"], token=repository["git_token"],
                default_branch=run.project["default_branch"],
                branch=f"replay/{case_row['id']}",
                correlation={"task": run.task["id"], "epoch": REPLAY_EPOCH})
            # The clean export of the case's base SHA: the revision the case
            # was measured from, and the only one a replay may run.
            checkout.reset_to(case_row["base_sha"])
            for stage in run.plan["stages"]:
                for worker in stage["workers"]:
                    attempts += 1
                    position = _Position(stage=stage["type"],
                                         worker=worker["ordinal"],
                                         start=checkout.head())
                    records.append(position)
                    endpoint = position_endpoints.get(worker.get("profile"))
                    request = _attempt_request(
                        run, checkout, stage, worker, position,
                        _profile_for(run, worker, applied), position.start,
                        _skills_for(conn, pinned, run.project["id"],
                                    stage["type"]),
                        cancellation, endpoint)
                    try:
                        # The one seam, with the candidate's profile, the
                        # case's own revision, the pinned Skills and the
                        # endpoint for this position.
                        result = attempt.run_attempt(
                            request, hooks=attempt.AttemptHooks(
                                checkout=checkout, client=client,
                                endpoint_for=lambda endpoint=endpoint: endpoint))
                    except gates.StageFailure as failure:
                        position.gate = failure.facts.get("gate") or "gate"
                        position.detail = failure.facts.get("detail") or str(failure)
                        refusal = position
                        break
                    except UnsafeOutput as error:
                        position.gate, position.detail = "unsafe", str(error)
                        refusal = position
                        break
                    except ModelError as error:
                        position.gate, position.detail = "model", str(error)
                        refusal = position
                        break
                    except (InfraError, SandboxError, CheckoutError) as error:
                        position.gate = "infra"
                        position.detail = f"{type(error).__name__}: {error}"
                        refusal = position
                        break
                    position.turns = result.turns
                    position.tokens_in = result.tokens_in
                    position.tokens_out = result.tokens_out
                    position.exit_code = result.exit_code
                    position.tests = _tests_of(result.junit)
                    if result.verdict != attempt.PASS:
                        # A refused gate — its policy recorded the gate and the
                        # reason — or a Worker that stopped before it finished,
                        # which the seam names by the loop's own stop reason.
                        position.gate = result.verdict
                        if result.stop_reason and result.stop_reason != attempt.DONE:
                            position.detail = result.stop_reason
                        refusal = position
                        break
                    passed += 1
                    tokens_in += position.tokens_in
                    tokens_out += position.tokens_out
                if refusal is not None:
                    break
    finally:
        shutil.rmtree(work, ignore_errors=True)

    if refusal is not None:
        tokens_in += refusal.tokens_in
        tokens_out += refusal.tokens_out

    verdict = VERDICT_PASS if refusal is None else refusal.gate
    score = round(passed / positions, 6) if positions else 0.0
    # The scope each applied profile ran under, so the evidence names
    # the project a candidate was measured on beside the profile that carried it.
    profile_scopes = {name: profile["scope"] for name, profile in applied.items()
                      if "scope" in profile}
    evidence = {"score": score, "base_sha": case_row["base_sha"],
                "model_id": model_id, "positions": positions,
                "profile_scopes": profile_scopes,
                "skill_versions": canonical["skill_versions"],
                "gates": [position.as_dict() for position in records]}
    run_id = conn.execute(
        "INSERT INTO replay_runs (candidate, case_id, verdict, attempts,"
        " tokens_in, tokens_out, evidence) VALUES (%s, %s, %s, %s, %s, %s, %s)"
        " RETURNING id",
        (sha256, case_row["id"], verdict, attempts, tokens_in, tokens_out,
         Jsonb(evidence)),
    ).fetchone()[0]
    conn.commit()
    debuglog.emit(COMPONENT, "replay.run", project=run.project["id"],
                  task=run.task["id"], epoch=REPLAY_EPOCH, candidate=sha256,
                  case=case_row["id"], verdict=verdict, attempts=attempts,
                  positions=positions, passed=passed, tokens_in=tokens_in,
                  tokens_out=tokens_out, score=score)
    return {"id": run_id, "candidate": sha256, "case_id": case_row["id"],
            "verdict": verdict, "attempts": attempts, "tokens_in": tokens_in,
            "tokens_out": tokens_out, "evidence": evidence}


# --- run_set: the aggregation ---------------------------------------------------


def thresholds() -> dict:
    """The deployment's promotion thresholds.

    The three values the human sets, resolved the one way this
    codebase resolves configuration: a documented default beside an env-var
    name (``REPLAY_MIN_SAMPLES``, ``REPLAY_MIN_MEAN_DELTA``,
    ``REPLAY_MIN_WIN_RATE``). Nothing here reads them from a literal.
    """
    engine = config.engine()
    return {"min_samples": engine.replay_min_samples,
            "min_mean_delta": engine.replay_min_mean_delta,
            "min_win_rate": engine.replay_min_win_rate}


def _score(row) -> float:
    """One run's score: the gate's own, or the verdict when none was recorded.

    A run ``run_case`` recorded carries the fraction of the plan's positions
    whose gates passed. A row recorded another way (a hand-written one, or an
    operator's) carries whatever evidence it was given; absent that, the
    verdict itself is the score — `pass` is 1.0 and anything else is 0.0, which
    is a bounded comparison and not a model's opinion.
    """
    evidence = row[3] or {}
    value = evidence.get("score") if isinstance(evidence, Mapping) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 1.0 if row[2] == VERDICT_PASS else 0.0
    return float(value)


def _set_cases(conn, set) -> list:
    """The case ids a replay set names; ``None`` means every set's, in order.

    A set is the id of a ``replay_sets`` row, its name, a mapping or a sequence
    that carries ``case_ids``, or ``None`` for the whole curated corpus — which
    is what the panel evaluates a promotion over when the human's act names
    only the candidate.
    """
    if set is None:
        rows = conn.execute(
            "SELECT case_ids FROM replay_sets ORDER BY id").fetchall()
        return list(dict.fromkeys(
            case for row in rows for case in (row[0] or [])))
    if isinstance(set, bool):
        raise ValueError("a replay set is a set id, a name or its case ids")
    if isinstance(set, int):
        row = conn.execute(
            "SELECT case_ids FROM replay_sets WHERE id = %s", (set,)).fetchone()
        if row is None:
            raise ValueError(f"replay set {set} does not exist")
        return list(row[0] or [])
    if isinstance(set, str):
        row = conn.execute(
            "SELECT case_ids FROM replay_sets WHERE name = %s", (set,)).fetchone()
        if row is None:
            raise ValueError(f"replay set {set!r} does not exist")
        return list(row[0] or [])
    if isinstance(set, Mapping):
        return list(set.get("case_ids") or [])
    if isinstance(set, Sequence):
        return list(set)
    raise ValueError("a replay set is a set id, a name or its case ids")


def _latest_runs(conn, shas, case_ids) -> dict:
    """``{(candidate, case_id): row}``: each candidate's latest run per case."""
    if not shas or not case_ids:
        return {}
    rows = conn.execute(
        "SELECT DISTINCT ON (candidate, case_id) candidate, case_id, verdict,"
        " evidence, recorded_at FROM replay_runs"
        " WHERE candidate = ANY(%s) AND case_id = ANY(%s)"
        " ORDER BY candidate, case_id, id DESC",
        (list(shas), list(case_ids))).fetchall()
    return {(row[0], row[1]): row for row in rows}


def run_set(conn, candidate, set) -> dict:
    """Aggregate one candidate's runs against the baseline's over a set.

    **Paired samples**: the cases whose curated set both configurations have a
    run for — each side's latest. **Mean delta**: the mean of the candidate's
    score minus the baseline's, over those pairs. **Win rate**: the fraction of
    pairs the candidate scored strictly higher on. Returns the pairs, the three
    aggregates, the deployment's thresholds and whether they are met, with one
    reason per threshold that is not.

    It reads only; it promotes nothing. Promotion is the human's act, through
    ``tomsquad_promote_baseline``.
    """
    sha256, _canonical = _candidate(conn, candidate)
    baseline_row = conn.execute(
        "SELECT sha256 FROM replay_baseline WHERE id = 1").fetchone()
    baseline = baseline_row[0] if baseline_row is not None else None
    case_ids = _set_cases(conn, set)
    rows = _latest_runs(conn, [sha256] + ([baseline] if baseline else []),
                        case_ids)

    pairs: list = []
    for case_id in case_ids:
        mine = rows.get((sha256, case_id))
        theirs = rows.get((baseline, case_id)) if baseline else None
        if mine is None or theirs is None:
            continue
        delta = _score(mine) - _score(theirs)
        pairs.append({"case_id": case_id, "candidate_score": _score(mine),
                      "baseline_score": _score(theirs), "delta": delta,
                      "candidate_verdict": mine[2], "baseline_verdict": theirs[2],
                      "win": delta > 0})

    samples = len(pairs)
    limits = thresholds()
    mean_delta = (sum(pair["delta"] for pair in pairs) / samples) if samples else None
    win_rate = (sum(1 for pair in pairs if pair["win"]) / samples) if samples else None

    reasons: list = []
    if baseline is None:
        reasons.append("there is no active baseline to compare against")
    elif samples == 0:
        reasons.append("no case has a run under both configurations")
    if samples < limits["min_samples"]:
        reasons.append(f"{samples} paired samples, fewer than the"
                       f" {limits['min_samples']} required")
    if mean_delta is not None and mean_delta < limits["min_mean_delta"]:
        reasons.append(f"the mean delta {mean_delta:.3f} is below the"
                       f" {limits['min_mean_delta']} required")
    if win_rate is not None and win_rate < limits["min_win_rate"]:
        reasons.append(f"the win rate {win_rate:.3f} is below the"
                       f" {limits['min_win_rate']} required")

    summary = {"candidate": sha256, "baseline": baseline, "cases": pairs,
               "samples": samples, "mean_delta": mean_delta,
               "win_rate": win_rate, "thresholds": limits,
               "meets": not reasons, "reasons": reasons}
    debuglog.emit(COMPONENT, "replay.summary", candidate=sha256,
                  baseline=baseline, samples=samples, mean_delta=mean_delta,
                  win_rate=win_rate, meets=summary["meets"])
    return summary
