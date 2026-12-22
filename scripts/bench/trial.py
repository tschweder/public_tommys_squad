"""trial.py — the Local Trial: a few Tasks on a tester's own machine, one file to share.

    python3 scripts/bench/host.py --here trial --preset cpu
    python3 scripts/bench/host.py --here trial --preset gpu \\
        --profiles testwriter-small,implementer-small,reporter-small
    python3 scripts/bench/host.py --here trial --preset cpu --suite standing --run <run>

(Inside the `check` service the same command is `python3 -m scripts.bench.trial …`;
`host.py` builds that one Compose command and mounts what it reads.)

On a machine where the stack runs, it takes the Endpoint Settings to test —
every saved one, or the profiles `--profiles` names, each with a passed
Capability Probe for exactly what is saved — a hardware preset and a suite
subset, runs the Tasks and writes one result file, `result.json` with
`result.md` beside it, under `bench-results/trial-<run>/`.

**The presets** are project settings, not Agent Profiles (docs/LOCAL.md):
`gpu` lets two Tasks run at once under the profiles' own time limits, `cpu`
runs one at a time with every role's `timeout` doubled through
`roles.*.timeout`. The command writes them into the trial project's own file
through the one function that writes project files. The builder reads a
project's concurrency when its loop starts, so a preset that changes it is
written, the queue's copy refreshed, and the command stops and asks for the
builder to be restarted first.

**The suite.** By default the three small Tasks of `shop` the night trial used,
carried by the benchmark's own run (`run.py`): filed through the Planner's
door, released as the human's command does — two at once under `gpu` — and
graded with their hidden checks. The project's default branch gets the seed
first, as `setup` does, and a project that is neither new nor the seed is
refused there, before the preset touches its file. `--suite standing --run <run>` selects the Standing
Suite instead, which is driven by Orders to the Planner and an owner and has
no second driver here: before the run has a Task the command writes the preset
into the run's project files; the tester then drives the Waves with `drive`
(docs/BENCH.md); run again, it writes the result file over the run's Tasks.

**The result file** is made to be shared. It holds the hardware as the system
reports it, the model's name and quantisation, the server and its version (read
from a local server at run time), the context window the probe read, the
squad's commit, the preset; per attempt the profile, the outcome, the gate or
budget that ended it, the stall kind, turns, seconds, tokens in and out, tokens
per second and how often results were aged; per Task whether it ended green and
what `verify` said about its Evidence Package. It has a schema and a version
(:data:`SCHEMAS`). It holds no source code, no prompt text, no address and no
key: it is built from named fields only; a model is named by the last
component of what was saved, a trial by one plain word. The secrets checker's
own rules (`scripts/check_no_secrets.py`) and an address rule run over every
field, and a finding names the field. What is known before the run — the
machine, the commit, the endpoints, the trial's name — is screened before any
Task is released; a server's version and an attempt's model, known later, are
left out where the screen would refuse them, so a finished trial is not lost.
Last, both texts are screened line by line; one finding and nothing is written.

Exit codes: 0 written (or, for the Standing Suite, the preset written and the
Waves still to drive); 1 the result file was refused by its schema or its
screening; 2 refused before anything ran, or the builder must be restarted
first; 3 stopped by the budget; 4 stopped early for another reason.
"""
from __future__ import annotations

import argparse
import collections
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402
from psycopg.types.json import Jsonb  # noqa: E402

from agentctl import cost, profiles, projects  # noqa: E402
from agentctl.agent.loop import STALL_KINDS  # noqa: E402
from scripts import check_no_secrets  # noqa: E402
from scripts.bench import facts, night, record, run, suite as suites  # noqa: E402

FORMAT = "tomsquad-local-trial"
VERSION = 1

DEFAULT_SUITE = "shop"
#: The three small Tasks of `shop` the night trial ran: a pure function, a
#: change to existing code and an error case.
DEFAULT_TASKS = ("vat-rounding", "inventory-rules", "order-quantity")
DEFAULT_PROJECT = "bench-shop"
STANDING = "standing"
#: What a priced model may spend before nothing more is released. A local
#: model has no price and costs nothing here.
DEFAULT_BUDGET = Decimal("1.00")
#: How long one Task is waited for before the run asks whether the builder
#: runs at all. A small model on a CPU needs about half an hour a Task.
DEFAULT_TIMEOUT_S = 43200.0

#: The Endpoint Settings that are not a Worker's, and the files beside them.
_NOT_A_WORKER = ("planner", "providers")

RESULT_JSON = "result.json"
RESULT_MD = "result.md"


class Refused(RuntimeError):
    """The trial will not start, or its file will not be written; one sentence says why."""


# --- the presets ------------------------------------------------------------------------


@dataclass(frozen=True)
class Preset:
    """A hardware preset: values of a project's settings, never a profile."""

    name: str
    #: The project's `concurrency_limit`, and how many Tasks the run releases at once.
    tasks_at_once: int
    #: What every role's own `timeout` is multiplied by, through `roles.*.timeout`.
    timeout_factor: int


PRESETS = {"gpu": Preset("gpu", 2, 1), "cpu": Preset("cpu", 1, 2)}

#: What the result file says of the preset's concurrency: whether the builder
#: has started the project's loop since its file was last written.
VERIFIED = "verified"
NOT_VERIFIED = "as set, not verified"


def worker_profiles(profile_dir: Path = profiles.PROFILE_DIR) -> dict:
    """``{name: timeout}`` of every Worker profile in ``profile_dir``.

    The roles a project's `roles.*` keys name. A file the profile loader refuses
    — the Planner's, which is no Worker's — is not one.
    """
    found = {}
    for path in sorted(Path(profile_dir).glob("*.yaml")):
        try:
            profile = profiles.load_profile(path)
        except profiles.ProfileError:
            continue
        found[profile["name"]] = int(profile["timeout"])
    return found


def role_timeouts(preset: Preset, roles: dict) -> dict:
    """What each role's timeout is under ``preset``, in seconds."""
    return {name: timeout * preset.timeout_factor for name, timeout in sorted(roles.items())}


def preset_changes(preset: Preset, roles: dict) -> dict:
    """The project-file changes that put ``preset`` in force.

    A factor of one removes the project's own timeout, so the profile's limit
    answers again; any other writes the multiplied value.
    """
    changes: dict = {"concurrency_limit": preset.tasks_at_once}
    for name, seconds in role_timeouts(preset, roles).items():
        changes[f"roles.{name}.timeout"] = None if preset.timeout_factor == 1 else seconds
    return changes


def holds(project: dict, preset: Preset, roles: dict) -> bool:
    """Whether a loaded project file already holds ``preset``."""
    for key, value in preset_changes(preset, roles).items():
        found = (project["concurrency_limit"] if key == "concurrency_limit"
                 else project["settings"].get(key))
        if found != value:
            return False
    return True


def _project_file(directory, slug) -> Path:
    path = projects.project_file(directory, slug)
    if path is None:
        raise Refused(
            f"there is no project file for {slug} in {directory}: the Local Trial"
            f" runs through `python3 scripts/bench/host.py --here trial …`, which"
            f" mounts the deployment's project files, and the project is made"
            f" once in the panel (New project, docs/LOCAL.md)")
    return path


def apply_preset(directory, slugs, preset: Preset, roles: dict) -> list:
    """Write ``preset`` into each project's file; the slugs whose concurrency changed.

    A change of concurrency is followed by the bootstrap's refresh of the
    queue's copy from every project file, so every file must load first: a
    broken one is named before anything is written.
    """
    loaded = {slug: _load(directory, slug) for slug in slugs}
    if any(project["concurrency_limit"] != preset.tasks_at_once
           for project in loaded.values()):
        _load_all(directory)
    changed = []
    for slug in slugs:
        project = loaded[slug]
        if holds(project, preset, roles):
            continue
        try:
            projects.update_project_file(directory, slug, preset_changes(preset, roles))
        except projects.ProjectFileError as error:
            raise Refused(f"the preset could not be written for {slug}: {error}") from None
        if project["concurrency_limit"] != preset.tasks_at_once:
            changed.append(slug)
    return changed


def _load(directory, slug) -> dict:
    try:
        return projects.load_project(_project_file(directory, slug))
    except ValueError as error:
        raise Refused(str(error)) from None


def _load_all(directory) -> list:
    try:
        return projects.load_all(directory)
    except ValueError as error:
        raise Refused(f"the project files could not all be read: {error}") from None


def _sync(deps) -> None:
    """The queue's copy of the project files, refreshed as the bootstrap does."""
    found = _load_all(deps.projects)
    conn = deps.owner()
    try:
        projects.sync_projects(conn, found)
    finally:
        conn.close()


def concurrency_seen(deps, slugs) -> str:
    """Whether the builder started each project's loop since its file was written.

    The builder reads a project's concurrency when its loop starts, and says
    so with the event ``project_loop.started``. A loop started after the file's
    last write runs under what the file says; anything else is not known here.
    """
    conn = deps.bench.human()
    try:
        for slug in slugs:
            written = _project_file(deps.projects, slug).stat().st_mtime
            row = conn.execute(
                "SELECT 1 FROM events e JOIN projects p ON p.id = e.project_id"
                " WHERE p.slug = %s AND e.kind = 'project_loop.started'"
                " AND e.created_at >= to_timestamp(%s) LIMIT 1",
                (slug, written)).fetchone()
            if row is None:
                conn.commit()
                return NOT_VERIFIED
        conn.commit()
    finally:
        conn.close()
    return VERIFIED


def _restart(deps, slugs) -> None:
    _say(deps, f"trial: the preset changed how many Tasks of {', '.join(slugs)} run at"
               f" once, and the builder reads that when it starts. Restart it"
               f" (`docker compose restart builder` in the checkout) and start the"
               f" trial again with the same preset.")


# --- the Endpoint Settings under test ---------------------------------------------------------


def saved_endpoints(root, names=None) -> dict:
    """``{profile: settings}`` as saved under ``root/profiles/endpoints``."""
    directory = Path(root) / "profiles" / "endpoints"
    if names is None:
        names = sorted(path.stem for path in directory.glob("*.yaml")
                       if not path.name.startswith("_") and path.stem not in _NOT_A_WORKER)
        if not names:
            raise Refused(
                f"there are no saved Endpoint Settings in {directory}: save one per"
                f" Worker profile in the panel (Endpoints), and run the trial through"
                f" `host.py`, which mounts them")
    saved = {}
    for name in names:
        path = directory / f"{name}.yaml"
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            data = None
        if not isinstance(data, dict):
            raise Refused(f"profile {name} has no saved Endpoint Settings in {directory}")
        saved[name] = data
    return saved


def probed(conn, profile: str, settings: dict) -> dict:
    """What the newest passed Capability Probe of exactly ``settings`` learned."""
    if settings.get("provider") == "deployment":
        raise Refused(
            f"profile {profile} is saved with the provider deployment, which is saved"
            f" without a Capability Probe, and the trial tests only settings a probe"
            f" passed. Save the profile's own provider and model in the panel"
            f" (Endpoints); that save sends the probe")
    row = conn.execute(
        "SELECT capabilities FROM endpoint_probes WHERE profile = %s"
        " AND state = 'passed' AND settings = %s ORDER BY id DESC LIMIT 1",
        (profile, Jsonb(settings))).fetchone()
    conn.commit()
    if row is None:
        raise Refused(
            f"profile {profile}: its saved Endpoint Settings have no passed Capability"
            f" Probe. Save them in the panel (Endpoints), which sends the probe, and"
            f" start the trial again")
    return row[0] or {}


def get_json(url: str, body=None):
    """One best-effort JSON request to a local server, with no key; None on any failure."""
    try:
        request = urllib.request.Request(
            url, method="POST" if body is not None else "GET",
            data=json.dumps(body).encode("utf-8") if body is not None else None,
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=10) as response:
            answer = json.loads(response.read().decode("utf-8"))
    except Exception:
        return None
    return answer if isinstance(answer, dict) else None


_WORD = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
_QUANT = re.compile(
    r"(?<![A-Za-z0-9])(I?Q[1-8](?:_[A-Z0-9]{1,3})*|BF16|F16|F32|MXFP4)(?![A-Za-z0-9])",
    re.IGNORECASE)


def _word(value):
    """A server's answer when it is one plain word, such as a version; else None.

    A word the result file's screen would take for an address or a key — a
    four-part version is an IPv4 address to it — is left out too, so an
    honest file is never refused for it.
    """
    return value if isinstance(value, str) and _WORD.match(value) \
        and not _flagged(value) else None


def quantisation(name):
    """The quantisation a model file's name says (``Q4_K_M``), never the path."""
    if not isinstance(name, str) or not name:
        return None
    stem = re.sub(r"\.gguf$", "", Path(name).name, flags=re.IGNORECASE)
    found = _QUANT.findall(stem)
    return found[-1].upper() if found else None


def server_facts(settings: dict, ask) -> dict:
    """The model server, its version and the model's quantisation, as it says them.

    Only a server declared ``locality: local`` is asked, each make where it
    publishes it — llama.cpp's ``/props``, Ollama's ``/api/version`` and
    ``/api/show``, vLLM's ``/version`` — and only what is one plain word is
    kept. A remote provider is sent nothing beyond what the probe sent.
    """
    unknown = {"server": None, "server_version": None, "quantisation": None}
    base = str(settings.get("base_url") or "").rstrip("/")
    if settings.get("locality") != "local" or not base:
        return unknown
    root = base[:-len("/v1")] if base.endswith("/v1") else base
    props = ask(root + "/props")
    if isinstance(props, dict) and ("build_info" in props
                                    or "default_generation_settings" in props):
        return {"server": "llama.cpp", "server_version": _word(props.get("build_info")),
                "quantisation": quantisation(props.get("model_path"))}
    version = ask(root + "/api/version")
    if isinstance(version, dict) and "version" in version:
        shown = ask(root + "/api/show", {"model": settings.get("model")})
        details = shown.get("details") if isinstance(shown, dict) else None
        level = details.get("quantization_level") if isinstance(details, dict) else None
        return {"server": "ollama", "server_version": _word(version.get("version")),
                "quantisation": _word(level)}
    version = ask(root + "/version")
    if isinstance(version, dict) and "version" in version:
        return {"server": "vllm", "server_version": _word(version.get("version")),
                "quantisation": None}
    return unknown


def endpoint_facts(profile: str, settings: dict, capabilities: dict, ask) -> dict:
    """One tested profile's entry of the result file: named fields, no address."""
    context = capabilities.get("context") if isinstance(capabilities, dict) else None
    context = context if isinstance(context, dict) else {}
    served, declared = context.get("served"), context.get("declared")
    window = served if isinstance(served, int) else (
        declared if isinstance(declared, int) else None)
    source = (context.get("source") if isinstance(served, int)
              else "declared" if isinstance(declared, int) else None)
    seconds = capabilities.get("seconds")
    return {"profile": profile, "provider": _text(settings.get("provider")),
            "locality": _text(settings.get("locality")),
            "model": model_name(settings.get("model")), **server_facts(settings, ask),
            "context_window": window, "context_source": _text(source),
            "briefing": _text(settings.get("briefing")) or "full",
            "probe_tool_call": _text(capabilities.get("tool_call")),
            "probe_seconds": seconds if isinstance(seconds, (int, float))
            and not isinstance(seconds, bool) else None}


def _text(value, limit: int = 200):
    return str(value)[:limit] if value is not None else None


def model_name(value):
    """A model's name as the result file carries it: the last component alone.

    A server started on a model file serves the model under that file's path,
    and the tester saves the path as the model; the file names the model and
    never a directory of the tester's machine.
    """
    if value is None:
        return None
    return _text(re.split(r"[\\/]", str(value).strip())[-1]) or None


#: What a trial's name may be: one plain word, as a `drive` run's is.
RUN_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")


def _plain_name(name) -> str:
    if not isinstance(name, str) or not RUN_NAME.match(name):
        raise Refused(f"a trial's name is one plain word — letters, digits, dots,"
                      f" hyphens and underscores — and {name!r} is not")
    return name


# --- the machine ------------------------------------------------------------------------


def _nvidia_smi():
    tool = shutil.which("nvidia-smi")
    if tool is None:
        return None
    try:
        ran = subprocess.run([tool, "--query-gpu=name,memory.total",
                              "--format=csv,noheader"], capture_output=True,
                             text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return ran.stdout if ran.returncode == 0 else None


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def machine(proc: Path = Path("/proc"), nvidia_smi=_nvidia_smi) -> dict:
    """The CPU, its threads, the RAM and the GPUs, as the system reports them."""
    cpuinfo = _read(Path(proc) / "cpuinfo")
    names = [line.split(":", 1)[1].strip() for line in cpuinfo.splitlines()
             if line.split(":", 1)[0].strip() in ("model name", "Model") and ":" in line]
    threads = sum(1 for line in cpuinfo.splitlines()
                  if line.split(":", 1)[0].strip() == "processor")
    total = re.search(r"^MemTotal:\s+(\d+) kB", _read(Path(proc) / "meminfo"), re.MULTILINE)
    gpus: list = []
    answer = nvidia_smi() if nvidia_smi else None
    if answer:
        gpus = [line.strip() for line in answer.splitlines() if line.strip()]
    if not gpus:
        for information in sorted(Path(proc).glob("driver/nvidia/gpus/*/information")):
            model = re.search(r"^Model:\s*(.+)$", _read(information), re.MULTILINE)
            if model:
                gpus.append(model.group(1).strip())
    # `/sys/class/drm` is not read: it lists every display controller, an
    # integrated one and a management controller's too, and no model runs on
    # those. A GPU the driver tool does not name is "none found", and the
    # tester names it in the issue.
    return {"cpu": names[0] if names else None, "cpu_threads": threads or None,
            "ram_gib": round(int(total.group(1)) / 1048576, 1) if total else None,
            "gpus": gpus}


def squad_commit(root: Path = ROOT) -> dict:
    """The squad's commit this trial ran, and whether its tracked files differ from it."""
    def git(*args):
        try:
            return subprocess.run(["git", "-c", f"safe.directory={root}", "-C", str(root),
                                   *args], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None

    head = git("rev-parse", "HEAD")
    commit = head.stdout.strip() if head is not None and head.returncode == 0 else ""
    status = git("status", "--porcelain", "--untracked-files=no")
    return {"commit": commit if re.fullmatch(r"[0-9a-f]{40}", commit) else None,
            "modified": (bool(status.stdout.strip())
                         if status is not None and status.returncode == 0 else None)}


# --- what the run did -------------------------------------------------------------------------


_EVENTS = (
    "SELECT attempt_id, kind, payload FROM events WHERE task_id = ANY(%s)"
    " AND attempt_id IS NOT NULL"
    " AND kind IN ('agent.aged', 'agent.stalled', 'model.response', 'attempt.start')"
    " ORDER BY id")
#: What the benchmark's reading of an attempt says of a Worker that is no
#: Stage's or Worker's of the plan and whose attempt row names neither — the
#: Mutation Worker. The Model Worker and the Docs Worker it names by what their
#: attempts' evidence holds (`facts.OUTSIDE_WORKERS`).
_NOT_OF_THE_PLAN = {"stage": "other", "profile": "unknown"}
_PLAIN_NAME = re.compile(r"^[a-z][a-z0-9-]{0,40}$")
_STALL_CAUSE = re.compile(r"^stalled \(([a-z-]+)\)$")
_CAUSE = re.compile(r"^[a-z][a-z_ -]{0,40}(?:: [a-z_]{1,40})?$")
VERIFY_WORDS = {0: "confirmed", 1: "refuted", 2: "not wholly checked"}


def how_it_ended(outcome: str, reason) -> tuple:
    """``(the gate or budget that ended an attempt, the stall kind its reason names)``.

    The benchmark's own reading of the reason decides the first. A stall's
    reason carries its kind in brackets — ``stalled: stalled (re-read)`` — which
    that reading keeps as part of the cause; here the stall is what ended the
    attempt and its kind is a field of its own. A cause of any other form is
    ``unclear``, never quoted. A passing attempt was ended by nothing.
    """
    cause = facts.cause({"outcome": outcome, "reason": reason})
    if cause is None:
        return None, None
    stalled = _STALL_CAUSE.match(cause)
    if stalled:
        return "stalled", stalled.group(1)
    return (cause if _CAUSE.match(cause) else "unclear"), None


def attempts(conn, keys: dict) -> list:
    """Every finished attempt of the Tasks ``keys`` names (``{task id: key}``)."""
    ids = sorted(keys)
    rows = facts.attempts_of(conn, ids)
    measured: dict = {}
    for attempt_id, kind, payload in conn.execute(_EVENTS, (ids,)).fetchall():
        entry = measured.setdefault(attempt_id, {"aged": 0, "model_ms": 0, "stall": None,
                                                 "started": {}})
        payload = payload or {}
        if kind == "attempt.start":
            # The seam's own record of the Stage type and the profile it ran.
            entry["started"] = {field: payload.get(field) for field in _NOT_OF_THE_PLAN
                                if _PLAIN_NAME.match(str(payload.get(field) or ""))}
        elif kind == "agent.aged":
            entry["aged"] += 1
        elif kind == "agent.stalled":
            entry["stall"] = payload.get("stall_kind")
        elif "tokens_in" in payload:
            entry["model_ms"] += int(payload.get("duration_ms") or 0)
    conn.commit()
    found = []
    for row in rows:
        if row["outcome"] not in facts.FINISHED:
            continue
        own = measured.get(row["id"], {"aged": 0, "model_ms": 0, "stall": None,
                                       "started": {}})
        # A Worker outside the plan is named by its start event.
        named_by = {field: (own["started"].get(field, row[field])
                            if row[field] == unnamed else row[field])
                    for field, unnamed in _NOT_OF_THE_PLAN.items()}
        ended_by, named = how_it_ended(row["outcome"], row.get("reason"))
        stall = own["stall"] if own["stall"] is not None else named
        tokens_out = int(row["tokens_out"] or 0)
        found.append({
            "task": keys[row["task"]], "stage": named_by["stage"],
            "profile": named_by["profile"],
            # Known only after the run, so never a reason to lose it: a name
            # the screen would refuse is recorded as none.
            "model": _unflagged(model_name(row.get("model"))),
            "execution": int(row["epoch"]),
            "attempt": int(row["attempt_no"]), "outcome": row["outcome"],
            "ended_by": ended_by,
            "failure_kind": night.classify(row["outcome"], row.get("reason")),
            "stall_kind": stall if stall in STALL_KINDS else None,
            "turns": row["turns"], "seconds": round(float(row["seconds"]), 1),
            "tokens_in": int(row["tokens_in"] or 0), "tokens_out": tokens_out,
            "tokens_per_second": (round(tokens_out / (own["model_ms"] / 1000.0), 1)
                                  if own["model_ms"] and tokens_out else None),
            "aged": own["aged"]})
    return found


def sealed(conn, ids) -> list:
    """The Evidence Packages the Tasks' executions sealed."""
    rows = conn.execute(
        "SELECT task_id, payload FROM events WHERE kind = 'evidence.sealed'"
        " AND task_id = ANY(%s) ORDER BY id", (list(ids),)).fetchall()
    conn.commit()
    return [{"task": row[0], **(row[1] or {})} for row in rows
            if (row[1] or {}).get("root") and (row[1] or {}).get("package")]


def verify_packages(slug: str, packages: list) -> list:
    """``agentctl.verify`` on each package, beside the project's repository."""
    if not packages:
        return []
    with tempfile.TemporaryDirectory(prefix="tomsquad-trial-") as work:
        repo = night._clone(slug, Path(work) / "repo")
        return [{"root": package["root"],
                 "verify": night.verify(package, repo=repo)["verify"]}
                for package in packages]


def _label(attempt: dict) -> str:
    cause = attempt["ended_by"] or "unclear"
    return f"{cause} ({attempt['stall_kind']})" if attempt["stall_kind"] else cause


def totals(tasks: list, tried: list) -> dict:
    failed = [attempt for attempt in tried if attempt["outcome"] != "pass"]
    causes = collections.Counter(_label(attempt) for attempt in failed)
    verified = collections.Counter(package["verify"] for task in tasks
                                   for package in task["evidence"])
    return {"tasks": len(tasks), "green": sum(1 for task in tasks if task["green"]),
            "attempts": len(tried), "failed_attempts": len(failed),
            "most_frequent_cause": causes.most_common(1)[0][0] if causes else None,
            "verify": dict(sorted(verified.items()))}


# --- the result file -------------------------------------------------------------------------


NONE = type(None)
NUMBER = (int, float)


@dataclass(frozen=True)
class MapOf:
    """An object whose keys are names and whose values are all of one kind."""

    kind: Any


SCHEMA_V1 = {
    "format": str, "version": int,
    "run": {"id": str, "suite": str, "tasks": [str], "started_at": str,
            "finished_at": str, "stopped": (str, NONE)},
    "squad": {"commit": (str, NONE), "modified": (bool, NONE)},
    "preset": {"name": str, "tasks_at_once": int, "timeout_factor": int,
               "role_timeouts": MapOf(int), "concurrency": str},
    "machine": {"cpu": (str, NONE), "cpu_threads": (int, NONE),
                "ram_gib": (*NUMBER, NONE), "gpus": [str]},
    "endpoints": [{"profile": str, "provider": (str, NONE), "locality": (str, NONE),
                   "model": (str, NONE), "quantisation": (str, NONE),
                   "server": (str, NONE), "server_version": (str, NONE),
                   "context_window": (int, NONE), "context_source": (str, NONE),
                   "briefing": (str, NONE), "probe_tool_call": (str, NONE),
                   "probe_seconds": (*NUMBER, NONE)}],
    "attempts": [{"task": str, "stage": str, "profile": str, "model": (str, NONE),
                  "execution": int, "attempt": int, "outcome": str,
                  "ended_by": (str, NONE), "failure_kind": (str, NONE),
                  "stall_kind": (str, NONE), "turns": (int, NONE), "seconds": NUMBER,
                  "tokens_in": int, "tokens_out": int,
                  "tokens_per_second": (*NUMBER, NONE), "aged": int}],
    "tasks": [{"key": str, "state": str, "green": bool, "attempts": int,
               "hidden_checks": (str, NONE),
               "evidence": [{"root": str, "verify": str}]}],
    "totals": {"tasks": int, "green": int, "attempts": int, "failed_attempts": int,
               "most_frequent_cause": (str, NONE), "verify": MapOf(int)},
}

#: Every version's schema, kept: a file reported under an earlier version is
#: still read by its own. A version that adds a field adds a schema here.
SCHEMAS = {1: SCHEMA_V1}


def _place(path: str, key) -> str:
    return f"{path}.{key}" if path else str(key)


def _check(value, spec, path: str) -> list:
    if isinstance(spec, dict):
        if not isinstance(value, dict):
            return [f"{path or 'the document'}: not an object"]
        problems = []
        for key, inner in spec.items():
            if key not in value:
                problems.append(f"{_place(path, key)}: missing")
            else:
                problems += _check(value[key], inner, _place(path, key))
        problems += [f"{_place(path, key)}: not a field of this version"
                     for key in value if key not in spec]
        return problems
    if isinstance(spec, list):
        if not isinstance(value, list):
            return [f"{path}: not a list"]
        return [problem for index, item in enumerate(value)
                for problem in _check(item, spec[0], f"{path}[{index}]")]
    if isinstance(spec, MapOf):
        if not isinstance(value, dict):
            return [f"{path}: not an object"]
        return [problem for key, item in value.items()
                for problem in ([f"{path}: a key that is not a name"]
                                if not isinstance(key, str) else [])
                + _check(item, spec.kind, f"{path}.{key}")]
    kinds = spec if isinstance(spec, tuple) else (spec,)
    if (isinstance(value, bool) and bool not in kinds) or not isinstance(value, kinds):
        names = " or ".join("None" if kind is NONE else kind.__name__ for kind in kinds)
        return [f"{path}: {type(value).__name__} where {names} is expected"]
    return []


def validate(doc) -> list:
    """Every way ``doc`` is not a result file of its version; [] when it is one."""
    if not isinstance(doc, dict):
        return ["the document is not an object"]
    problems = []
    if doc.get("format") != FORMAT:
        problems.append(f"format: not {FORMAT}")
    version = doc.get("version")
    schema = (SCHEMAS.get(version) if isinstance(version, int)
              and not isinstance(version, bool) else None)
    if schema is None:
        known = ", ".join(str(number) for number in sorted(SCHEMAS))
        return problems + [f"version: {version!r} is not a version this reader knows"
                           f" ({known})"]
    problems += _check(doc, schema, "")
    concurrency = (doc.get("preset") or {}).get("concurrency") \
        if isinstance(doc.get("preset"), dict) else None
    if isinstance(concurrency, str) and concurrency not in (VERIFIED, NOT_VERIFIED):
        problems.append(f"preset.concurrency: neither {VERIFIED!r} nor {NOT_VERIFIED!r}")
    for index, attempt in enumerate(doc.get("attempts") or []):
        kind = attempt.get("stall_kind") if isinstance(attempt, dict) else None
        if kind is not None and kind not in STALL_KINDS:
            problems.append(f"attempts[{index}].stall_kind: not a stall kind")
    return problems


#: What an address looks like in a line: a URL, an IPv4 address, a host with a
#: port, a mail address.
ADDRESS_RULES = (
    ("an address (URL)", re.compile(r"\b[a-z][a-z0-9+.\-]*://", re.IGNORECASE)),
    ("an address (IP)", re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")),
    # A host — with dots or without, `box:8080` too — and a port. The host
    # starts with a letter and stands on its own, so a time of day
    # (`2026-12-17T12:00:00Z`) is none.
    ("an address (host and port)",
     re.compile(r"(?<![\w:.-])[a-z][a-z0-9-]*(?:\.[a-z0-9-]+)*:\d{2,5}(?![\w:.])",
                re.IGNORECASE)),
    ("an address (mail)", re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")),
)


def _rules(value: str) -> list:
    """The rules one value breaks: the secrets checker's, its marker, an address."""
    found = list(check_no_secrets.line_rules(value))
    if check_no_secrets.ALLOW in value:
        found.append("the secrets checker's marker")
    found += [rule for rule, pattern in ADDRESS_RULES if pattern.search(value)]
    return found


def _flagged(value) -> bool:
    return isinstance(value, str) and bool(_rules(value))


def _unflagged(value):
    return None if _flagged(value) else value


def screen_fields(doc, path: str = "") -> list:
    """Every name and text of ``doc`` that breaks a rule, by its place in the file."""
    problems = []
    if isinstance(doc, dict):
        for key, value in doc.items():
            place = _place(path, key)
            problems += [f"{place} (the name): {rule}" for rule in _rules(str(key))]
            problems += screen_fields(value, place)
    elif isinstance(doc, list):
        for index, value in enumerate(doc):
            problems += screen_fields(value, f"{path}[{index}]")
    elif isinstance(doc, str):
        problems += [f"{path}: {rule}" for rule in _rules(doc)]
    return problems


def screen(text: str, name: str = RESULT_JSON) -> list:
    """Every line of ``text`` that carries a key's shape or an address.

    The secrets checker's own rules, by its own function; then the address
    rules. A finding names the line and the rule, never the text. A line with
    the checker's marker is a finding too: nothing in a result file is
    allowed to carry a credential's shape on purpose.
    """
    problems = ([f"{name}: a file name that only ever holds deployment values"]
                if check_no_secrets.forbidden(name) else [])
    for number, line in enumerate(text.splitlines(), 1):
        problems += [f"line {number}: {rule}" for rule in check_no_secrets.line_rules(line)]
        if check_no_secrets.ALLOW in line:
            problems.append(f"line {number}: the secrets checker's marker")
        for rule, pattern in ADDRESS_RULES:
            if pattern.search(line):
                problems.append(f"line {number}: {rule}")
    return problems


def _hardware(machine_facts: dict) -> str:
    parts = [machine_facts.get("cpu") or "an unnamed CPU"]
    if machine_facts.get("cpu_threads"):
        parts.append(f"{machine_facts['cpu_threads']} threads")
    if machine_facts.get("ram_gib") is not None:
        parts.append(f"{machine_facts['ram_gib']} GiB RAM")
    parts.append(", ".join(machine_facts.get("gpus") or []) or "no GPU found")
    return ", ".join(parts)


def _models(endpoints: list) -> str:
    named = []
    for endpoint in endpoints:
        text = endpoint.get("model") or "an unnamed model"
        if endpoint.get("quantisation"):
            text += f" ({endpoint['quantisation']})"
        server = " ".join(filter(None, [endpoint.get("server"),
                                        endpoint.get("server_version")]))
        if server:
            text += f", {server}"
        if text not in named:
            named.append(text)
    return "; ".join(named) or "none"


def _cell(value) -> str:
    return "–" if value is None or value == "" else str(value).replace("|", "/")


def markdown(doc: dict) -> str:
    """The result file as a person reads it, with the row for docs/LOCAL.md."""
    run_, preset, total = doc["run"], doc["preset"], doc["totals"]
    lines = [f"# Local Trial {run_['id']}: {total['green']} of {total['tasks']} Tasks green",
             "",
             f"Suite `{run_['suite']}`, Tasks "
             + (", ".join(f"`{key}`" for key in run_["tasks"]) or "none")
             + f"; preset `{preset['name']}` ({preset['tasks_at_once']} Task(s) at once,"
               f" the builder's concurrency {preset['concurrency']},"
               f" every role's timeout × {preset['timeout_factor']});"
               f" {run_['started_at']} – {run_['finished_at']}.",
             f"The squad at `{(doc['squad']['commit'] or 'an unknown commit')[:12]}`"
             + (", with changes to its tracked files." if doc["squad"]["modified"] else "."),
             ""]
    if run_["stopped"]:
        lines += [f"**Stopped early** ({run_['stopped']}): Tasks after it were not"
                  f" released.", ""]
    lines += ["## The machine", "", _hardware(doc["machine"]), "",
              "## The models", "",
              "| Profile | Model | Quantisation | Server | Context window |"
              " Tool call at the probe | Briefing |",
              "|---|---|---|---|---|---|---|"]
    for endpoint in doc["endpoints"]:
        server = " ".join(filter(None, [endpoint["server"], endpoint["server_version"]]))
        lines.append(f"| {endpoint['profile']} | {_cell(endpoint['model'])} |"
                     f" {_cell(endpoint['quantisation'])} | {_cell(server)} |"
                     f" {_cell(endpoint['context_window'])} |"
                     f" {_cell(endpoint['probe_tool_call'])} | {_cell(endpoint['briefing'])} |")
    lines += ["", "## The Tasks", "",
              "| Task | State | Green | Attempts | Hidden checks | verify |",
              "|---|---|---|---|---|---|"]
    for task in doc["tasks"]:
        verified = ", ".join(f"{package['root']} {package['verify']}"
                             for package in task["evidence"])
        lines.append(f"| {task['key']} | {task['state']} | {'yes' if task['green'] else 'no'}"
                     f" | {task['attempts']} | {_cell(task['hidden_checks'])} |"
                     f" {_cell(verified)} |")
    lines += ["", "## The attempts", "",
              "| Task | Stage | Profile | Attempt | Outcome | Ended by | Stall | Turns |"
              " Seconds | Tokens in / out | Tokens per second | Aged |",
              "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for attempt in doc["attempts"]:
        stall = f"`{attempt['stall_kind']}`" if attempt["stall_kind"] else "–"
        lines.append(
            f"| {attempt['task']} | {attempt['stage']} | {attempt['profile']} |"
            f" {attempt['execution']}.{attempt['attempt']} | {attempt['outcome']} |"
            f" {_cell(attempt['ended_by'])} | {stall} | {_cell(attempt['turns'])} |"
            f" {attempt['seconds']} | {attempt['tokens_in']} / {attempt['tokens_out']} |"
            f" {_cell(attempt['tokens_per_second'])} | {attempt['aged']} |")
    lines += ["", "## The row for the table of reported runs (docs/LOCAL.md)", "",
              "| Run | Hardware | Model | Tasks green | Most frequent failure cause |",
              "|---|---|---|---|---|",
              f"| {run_['started_at'][:10]}, `{run_['suite']}`, preset `{preset['name']}`"
              f" | {_hardware(doc['machine'])} | {_models(doc['endpoints'])} |"
              f" {total['green']} of {total['tasks']} |"
              f" {_cell(total['most_frequent_cause'])} |", ""]
    return "\n".join(lines)


def write(doc: dict, directory) -> Path:
    """Write ``result.json`` and ``result.md`` into ``directory``, or nothing.

    The document is checked against its schema and both texts are screened
    before the directory is made; one problem and nothing is written.
    """
    problems = validate(doc)
    if problems:
        raise Refused("the result file is not of its schema: " + "; ".join(problems))
    found = screen_fields(doc)
    if found:
        raise Refused("the result file was not written, because these fields would"
                      " carry a key or an address: " + "; ".join(found))
    text = json.dumps(doc, indent=1, ensure_ascii=False) + "\n"
    rendered = markdown(doc)
    # Every field passed; what is left is the text the command adds itself,
    # screened all the same.
    found = ([f"{RESULT_JSON} {problem}" for problem in screen(text, RESULT_JSON)]
             + [f"{RESULT_MD} {problem}" for problem in screen(rendered, RESULT_MD)])
    if found:
        raise Refused("the result file was not written, because the text the command"
                      " adds would carry a key or an address: " + "; ".join(found))
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / RESULT_JSON).write_text(text, encoding="utf-8")
    (directory / RESULT_MD).write_text(rendered, encoding="utf-8")
    return directory


# --- the command ---------------------------------------------------------------------------


@dataclass
class Deps:
    """What a trial reaches beyond the benchmark's own seams (``bench``).

    ``owner`` opens the connection the bootstrap's refresh of the project
    cache needs; ``projects`` is the deployment's project folder and ``root``
    the directory its ``profiles/endpoints/`` lies under.
    """

    bench: run.Deps
    owner: Callable[[], Any]
    projects: Path
    root: Path
    get_json: Callable = get_json
    machine: Callable[[], dict] = machine
    verify: Callable[[str, list], list] = verify_packages
    commit: Callable[[], dict] = squad_commit
    results: Path = run.RESULTS
    records: Path = record.RESULTS
    say: Callable[[str], None] | None = None


def _say(deps: Deps, text: str) -> None:
    (deps.say or deps.bench.say)(text)


def tested_endpoints(deps: Deps, names=None) -> list:
    """Each profile under test with what its passed probe and its server say."""
    saved = saved_endpoints(deps.root, names)
    conn = deps.bench.human()
    try:
        return [endpoint_facts(name, settings, probed(conn, name, settings), deps.get_json)
                for name, settings in saved.items()]
    finally:
        conn.close()


def _stamp(at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def _document(deps: Deps, *, run_fields: dict, preset: Preset, roles: dict,
              known: dict, tasks: list) -> dict:
    """The result file of ``tasks`` — ``[{key, id, slug, state, green, hidden}]``."""
    keys = {task["id"]: task["key"] for task in tasks if task["id"] is not None}
    conn = deps.bench.human()
    try:
        tried = attempts(conn, keys) if keys else []
        packages = sealed(conn, list(keys)) if keys else []
    finally:
        conn.close()
    slug_of = {task["id"]: task["slug"] for task in tasks}
    said: dict = {}
    for slug in sorted({slug_of[package["task"]] for package in packages}):
        own = [package for package in packages if slug_of[package["task"]] == slug]
        for answer in deps.verify(slug, own):
            said[answer["root"]] = answer["verify"]
    entries = []
    for task in tasks:
        evidence = [{"root": package["root"][:12],
                     "verify": VERIFY_WORDS.get(said.get(package["root"]), "did not run")}
                    for package in packages if package["task"] == task["id"]]
        hidden = task.get("hidden")
        entries.append({
            "key": task["key"], "state": task["state"], "green": bool(task["green"]),
            "attempts": sum(1 for attempt in tried if attempt["task"] == task["key"]),
            "hidden_checks": (None if not isinstance(hidden, dict)
                              else "passed" if hidden.get("passed") else "failed"),
            "evidence": evidence})
    return {"format": FORMAT, "version": VERSION, "run": run_fields,
            "squad": known["squad"],
            "preset": {"name": preset.name, "tasks_at_once": preset.tasks_at_once,
                       "timeout_factor": preset.timeout_factor,
                       "role_timeouts": role_timeouts(preset, roles),
                       "concurrency": concurrency_seen(
                           deps, sorted({task["slug"] for task in tasks}))},
            "machine": known["machine"], "endpoints": known["endpoints"],
            "attempts": tried, "tasks": entries, "totals": totals(entries, tried)}


def known_before(deps: Deps, name: str, profiles=None) -> dict:
    """What the result file holds that is known before any Task runs, screened.

    The machine, the squad's commit, the endpoints under test and the trial's
    name: a value that would keep the file from being written refuses the
    trial now, by its field, while a refusal costs nothing.
    """
    known = {"run": {"id": _plain_name(name)}, "squad": deps.commit(),
             "machine": deps.machine(), "endpoints": tested_endpoints(deps, profiles)}
    problems = screen_fields(known)
    if problems:
        raise Refused("the trial will not start, because its result file could not be"
                      " written with these fields: " + "; ".join(problems)
                      + ". Save the model under a name without an address")
    return known


def _finish(deps: Deps, doc: dict, name: str) -> Path:
    directory = write(doc, Path(deps.results) / f"trial-{name}")
    _say(deps, markdown(doc))
    _say(deps, f"trial: written to {directory}. Read both files before you share"
               f" them; report them with the issue template \"Local model result\".")
    return directory


def run_shop(deps: Deps, *, preset: Preset, run_id: str, profiles=None,
             keys=DEFAULT_TASKS, project: str = DEFAULT_PROJECT,
             suite_name: str = DEFAULT_SUITE, budget: Decimal = DEFAULT_BUDGET,
             timeout: float = DEFAULT_TIMEOUT_S, until: float | None = None,
             keep: bool = False) -> tuple:
    """A trial of pre-written Tasks: ``(the result's directory or None, exit code)``."""
    _plain_name(run_id)
    try:
        suite = suites.subset(suites.load(suite_name), list(keys))
    except suites.SuiteError as error:
        raise Refused(str(error)) from None
    roles = worker_profiles()
    known = known_before(deps, run_id, profiles)
    # The project is shown to be the trial's before its settings are touched:
    # it is in the queue, and its default branch is the suite's seed or a new
    # repository that takes it. Another project is refused here, unchanged, and
    # so is one that keeps documentation or an Architecture Model (a project
    # made with New project starts with both on), which the run itself would
    # refuse only after the preset was written.
    conn = deps.bench.human()
    try:
        row = run.project_row(conn, project)
        run._without_docs_and_model(conn, project)
    finally:
        conn.close()
    try:
        _say(deps, f"trial: {run.setup(deps.bench, suite, row)}")
    except run.Refused as refusal:
        raise Refused(f"{refusal}. The trial runs only on its own project") from None
    changed = apply_preset(deps.projects, [project], preset, roles)
    if changed:
        _sync(deps)
        _restart(deps, changed)
        return None, 2
    started = deps.bench.clock()
    doc = run.run(deps.bench, suite, project, budget=budget, run_id=run_id, keep=keep,
                  timeout=timeout, until=until, at_once=preset.tasks_at_once)
    if doc.get("stopped_early"):
        _say(deps, f"trial: stopped early — {doc['stopped_early']}")
    stopped = ("budget" if doc["stopped_by_budget"]
               else "early" if doc.get("stopped_early") else None)
    tasks = [{"key": entry["key"], "id": entry["task"], "slug": project,
              "state": entry["state"], "green": entry["green"],
              "hidden": entry.get("hidden")} for entry in doc["tasks"]]
    result = _document(deps, run_fields={
        "id": run_id, "suite": suite.name, "tasks": [task.key for task in suite.tasks],
        "started_at": _stamp(started), "finished_at": _stamp(deps.bench.clock()),
        "stopped": stopped}, preset=preset, roles=roles, known=known,
        tasks=tasks)
    directory = _finish(deps, result, run_id)
    return directory, 3 if stopped == "budget" else 4 if stopped else 0


def _run_tasks(conn, slugs) -> list:
    rows = conn.execute(
        "SELECT t.id, p.slug, t.state FROM tasks t JOIN projects p ON p.id = t.project_id"
        " WHERE p.slug = ANY(%s) ORDER BY t.id", (list(slugs),)).fetchall()
    conn.commit()
    return [{"key": f"{row[1]} #{row[0]}", "id": row[0], "slug": row[1],
             "state": row[2], "green": row[2] in facts.WITH_PULL_REQUEST,
             "hidden": None} for row in rows]


def run_standing(deps: Deps, *, preset: Preset, run: str, profiles=None) -> tuple:
    """The Standing Suite, which the tester drives: the preset first, the file after.

    Before the run has a Task the preset is written into its project files and
    the tester is told to drive the Waves (`drive`, docs/BENCH.md). Once it has
    Tasks the result file is written over them, and only under the preset the
    run's projects hold: a preset is never written over a run that has started.
    """
    _plain_name(run)
    try:
        loaded = record.load(deps.records, run)
    except record.Refused as error:
        raise Refused(str(error)) from None
    if loaded.doc.get("suite") != STANDING:
        raise Refused(f"run {run} is of the suite {loaded.doc.get('suite')!r}, not of"
                      f" the Standing Suite")
    slugs = sorted(place["slug"] for place in loaded.doc["projects"].values())
    roles = worker_profiles()
    known = known_before(deps, run, profiles)
    conn = deps.bench.human()
    try:
        tasks = _run_tasks(conn, slugs)
    finally:
        conn.close()
    if not tasks:
        changed = apply_preset(deps.projects, slugs, preset, roles)
        if changed:
            _sync(deps)
            _restart(deps, changed)
        _say(deps, f"trial: the preset {preset.name} is in the project files of run {run}"
                   f" ({', '.join(slugs)}). Drive its Waves as docs/BENCH.md says"
                   f" (`python3 scripts/bench/host.py --here drive …`), then run this"
                   f" command again with the same preset: it writes the result file"
                   f" over the run's Tasks.")
        return None, 2 if changed else 0
    differ = [slug for slug in slugs
              if not holds(_load(deps.projects, slug), preset, roles)]
    if differ:
        raise Refused(f"the projects {', '.join(differ)} of run {run} do not hold the"
                      f" preset {preset.name}: their Tasks ran under other settings,"
                      f" and a preset is not written over a run that has started."
                      f" Name the preset the run was started with")
    now = _stamp(deps.bench.clock())
    result = _document(deps, run_fields={
        "id": run, "suite": STANDING, "tasks": [task["key"] for task in tasks],
        "started_at": str(loaded.doc.get("created_at") or now),
        "finished_at": now, "stopped": None}, preset=preset, roles=roles,
        known=known, tasks=tasks)
    return _finish(deps, result, run), 0


def _bench_deps(slug: str | None) -> run.Deps:
    """The deployment's own seams: the project's, or — for the Standing Suite,
    whose Tasks this command only reads — its two queue roles alone."""
    from agentctl import config, db

    if slug is not None:
        probe = db.connect_dsn(config.db_dsn("panel"))
        try:
            project = run.project_row(probe, slug)
        finally:
            probe.close()
        return run.default_deps(project)

    def unused(*_args, **_kwargs):
        raise Refused("the Standing Suite's Tasks are driven by `drive`, not here")

    return run.Deps(planner=lambda: db.connect("planner"),
                    human=lambda: db.connect_dsn(config.db_dsn("panel")),
                    clone=unused, grade=unused, prices=cost.load_prices())


def default_deps(slug: str | None) -> Deps:
    from agentctl import config, db

    return Deps(bench=_bench_deps(slug),
                owner=lambda: db.connect_dsn(config.db_dsn("owner")),
                projects=projects.PROJECTS_DIR, root=ROOT)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m scripts.bench.trial",
                                     description=__doc__.split("\n\n")[0])
    parser.add_argument("--preset", required=True, choices=sorted(PRESETS),
                        help="gpu: two Tasks at once; cpu: one, every timeout doubled")
    parser.add_argument("--profiles", default="",
                        help="the profiles whose Endpoint Settings are tested,"
                             " comma-separated (default: every saved Worker's)")
    parser.add_argument("--suite", default=DEFAULT_SUITE,
                        help=f"a suite of pre-written Tasks, or {STANDING}")
    parser.add_argument("--only", default=",".join(DEFAULT_TASKS),
                        help="the Tasks of the suite to run, comma-separated")
    parser.add_argument("--project", default=DEFAULT_PROJECT)
    parser.add_argument("--run", default="",
                        help="the trial's name; for the Standing Suite, the `drive` run")
    parser.add_argument("--budget", type=Decimal, default=DEFAULT_BUDGET,
                        help="USD a priced model may spend; a local model costs nothing")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S,
                        help="seconds to wait for one Task")
    parser.add_argument("--until", type=float,
                        help="the trial's hard end, seconds since the epoch")
    parser.add_argument("--keep", action="store_true",
                        help="leave the Tasks and their pull requests open")
    args = parser.parse_args(argv)
    preset = PRESETS[args.preset]
    names = [name for name in args.profiles.split(",") if name] or None
    try:
        if args.suite == STANDING:
            if not args.run:
                raise Refused("the Standing Suite is reported by its `drive` run: --run")
            _directory, code = run_standing(default_deps(None), preset=preset,
                                            run=args.run, profiles=names)
            return code
        run_id = args.run or time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        _directory, code = run_shop(
            default_deps(args.project), preset=preset, run_id=run_id, profiles=names,
            keys=[key for key in args.only.split(",") if key], project=args.project,
            suite_name=args.suite, budget=args.budget, timeout=args.timeout,
            until=args.until, keep=args.keep)
        return code
    except Refused as refusal:
        print(f"trial: {refusal}", file=sys.stderr)
        return 1 if str(refusal).startswith("the result file") else 2
    except (run.Refused, suites.SuiteError, record.Refused) as refusal:
        print(f"trial: {refusal}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
