"""planner_panel/routes/project_settings.py — a project's settings, and what agents proposed.

A project's settings live in its project file — the one
source of truth — and the panel is where the human reads and changes
them. Five routes:

- ``GET /api/projects/<slug>/settings`` — every setting of the catalog and the
  project file's own settable keys, each with its value, its default and the
  layer the value came from; the file's **revision**; and the Settings
  Proposals waiting on this project;
- ``PUT /api/projects/<slug>/settings`` — ``{"revision", "changes"}``. The save
  names the revision it read, and a file that changed since is a **conflict
  answered by name** (409, with the revision now in force).
  Nothing is merged and nothing is written;
- ``GET /api/settings/proposals`` — the review list, each proposal beside the
  value in force;
- ``POST /api/settings/proposals/<id>/approve`` — the human's decision, which
  **is** the write;
- ``POST /api/settings/proposals/<id>/reject`` — with the reason the row keeps.

**One writer.** The file is changed by ``projects.update_project_file`` and by
nothing else: it rewrites key by key so a person's comments survive, loads the
result back through the loader ``bootstrap`` reads every project with, and puts
the bytes in place atomically. This module validates nothing itself — the
catalog and the loader are the rule, and a second copy here would drift.

**The queue follows the file.** A handful of project keys are cached in the
queue's ``projects`` table, so after a save that touched one
the panel calls ``sync_projects`` — the bootstrap's own function, as the owner,
exactly as creating a project does. A catalog setting needs no
sync: the Scheduler reads it from the file at the claim.

**When it applies.** At the next claim. An execution resolves its settings
once, so a save never changes a Task that is already running, and the answer
says so.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import psycopg
import yaml

from agentctl import debuglog, endpoints, setting_proposals, settings, stages
from agentctl import projects as project_files
from agentctl.projects import ProjectFileError
from agentctl.setting_proposals import ProposalError

from .. import probes
from ..app import Response

COMPONENT = "panel"
ACTOR = "panel"

#: The repository root the panel runs from: ``ROOT/config/projects`` is what a
#: save writes and ``ROOT/profiles`` names the roles a project can run. A module
#: attribute, as the project and profile routes' is, so a test roots it elsewhere.
ROOT = Path(__file__).resolve().parents[2]

APPLIES = ("Saved. It applies to the next Task this project claims; a Task that is"
           " already running keeps the settings it was claimed under.")
APPLIES_UNSYNCED = (
    APPLIES + " The queue's copy of the project was not refreshed ({problem}) — run"
    " `bootstrap` (or the next `up`) for the concurrency limit, the file cap,"
    " documentation and the Architecture Model to follow.")


def _directory() -> Path:
    return Path(ROOT) / "config" / "projects"


def _refusal(message: str, status: int = 400, **extra) -> Response:
    return Response.json({"ok": False, "error": message, **extra}, status)


def _body(request):
    try:
        data = json.loads((request.body or b"{}").decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, _refusal("the body must be a JSON object")
    if not isinstance(data, dict):
        return None, _refusal("the body must be a JSON object")
    return data, None


def _roles(slug: str) -> list:
    """The Worker profiles this project can run, by name — one settings row set each."""
    by_stage = stages.profile_names(Path(ROOT) / "profiles", project=slug)
    return sorted({name for names in by_stage.values() for name in names})


def _deployment() -> dict:
    """The deployment's value for a setting it has a knob for, when this process sees it.

    ``RETRY_MAX_ATTEMPTS`` is the builder's; the Compose file hands the
    panel the same value so the settings view can name the layer truthfully.
    Absent, the row reads as the catalog's default.
    """
    raw = os.environ.get("RETRY_MAX_ATTEMPTS", "")
    if not raw.strip().lstrip("-").isdigit():
        return {}
    entry = settings.entry_for("retries.model")
    return {"retries.model": max(entry.low, min(entry.high, int(raw)))}


def _described(slug: str) -> dict:
    described = project_files.describe_project(
        _directory(), slug, deployment=_deployment(), roles=_roles(slug))
    described["file"] = f"config/projects/{described['file']}"
    return described


def _known(deps, slug: str) -> bool:
    """Whether the queue holds a project of this name — a read, never a write."""
    if deps is None or deps.db is None:
        return False
    try:
        with deps.db() as connection:
            return connection.execute(
                "SELECT 1 FROM projects WHERE slug = %s", (slug,)).fetchone() is not None
    except psycopg.Error:
        return False


def _proposals(deps, slug=None, state="pending") -> list:
    if deps is None or deps.db is None:
        return []
    with deps.db() as connection:
        return setting_proposals.listing(connection, slug, state=state,
                                         directory=_directory())


def _answer(deps, slug: str, **extra) -> dict:
    """The settings view's whole answer for one project.

    A project the queue holds whose **file** is missing is not an error: the
    Scheduler runs it under the catalog's defaults, so the view
    shows those, says the file is missing, and offers no save. A name neither
    the queue nor the directory knows is the route's own 404.
    """
    try:
        described = _described(slug)
    except ProjectFileError as error:
        if error.status != 404 or not _known(deps, slug):
            raise
        described = project_files.describe_defaults(
            slug, deployment=_deployment(), roles=_roles(slug))
    return {"ok": True, **described,
            "file_missing": described["file"] is None,
            "roles": _roles(slug),
            "groups": [project_files.SETTINGS_GROUP_PROJECT, *settings.GROUPS],
            "sacred_gates": list(settings.SACRED_GATES),
            "check_stages": list(settings.CHECK_STAGES),
            "proposals": _proposals(deps, slug), **extra}


def _read_handler(deps):
    def handle(request) -> Response:
        slug = request.params["slug"]
        try:
            return Response.json(_answer(deps, slug))
        except ProjectFileError as error:
            return _refusal(str(error), error.status)

    return handle


def _sync_queue() -> str:
    """Refresh the queue's copy of the project files; ``""`` or why it did not happen.

    The bootstrap's own ``sync_projects`` over the whole directory, as the
    owner, holding the owner's password for this one connection — the same
    press creating a project makes. A panel that was not given
    the password leaves the cache to the next ``bootstrap`` and says so.
    """
    password = os.environ.get(project_files.OWNER_PASSWORD_ENV)
    if not password:
        return f"{project_files.OWNER_PASSWORD_ENV} is not provisioned for the panel"
    try:
        with psycopg.connect(project_files.db_dsn("owner", password=password)) as conn:
            project_files.sync_projects(conn, project_files.load_all(_directory()))
    except (psycopg.Error, OSError, ValueError) as error:
        return str(error).splitlines()[0]
    finally:
        del password
    return ""


def _after_write(changed) -> str:
    """The sentence a save ends with, having refreshed the queue when it had to."""
    if not set(changed) & {item["key"] for item in project_files.FILE_SETTINGS}:
        return APPLIES
    problem = _sync_queue()
    return APPLIES_UNSYNCED.format(problem=problem) if problem else APPLIES


_ROLE_MODEL = ("roles.", ".model")
NOT_CHECKED = "{key}: the model id {model!r} was not checked — {why}"


def _role_models(changes: dict) -> list:
    """``(key, profile, model)`` for every role model this save sets."""
    found = []
    for key, value in changes.items():
        if (isinstance(key, str) and key.startswith(_ROLE_MODEL[0])
                and key.endswith(_ROLE_MODEL[1]) and isinstance(value, str)
                and value.strip()):
            profile = key[len(_ROLE_MODEL[0]):-len(_ROLE_MODEL[1])]
            found.append((key, profile, value.strip()))
    return found


def _endpoint_settings(profile: str):
    """The profile's own Endpoint Settings file as a mapping, or None.

    A profile without one is served by the deployment's default endpoint, whose
    address and key the panel does not hold — there is nothing here to probe a
    model through.
    """
    path = Path(ROOT).joinpath(*endpoints.ENDPOINTS_DIR) / f"{profile}.yaml"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    if not isinstance(data, dict) or data.get("provider") == endpoints.DEPLOYMENT:
        return None
    return {key: data[key] for key in endpoints.ENDPOINT_KEYS if key in data}


#: The profile the holdout suite's Worker runs under (``agentctl/carry.py``).
HOLDOUT_PROFILE = "holdout"


def _holdout_without_endpoint(changes: dict):
    """A refusal when a save switches the holdout suite on for a deployment
    whose ``holdout`` profile has no Endpoint Settings of its own; else None.

    The hidden suite is a second opinion and wants a model of its own
    (docs/PROOFS.md). Without the file the Worker falls to the deployment's
    default endpoint, which a project that sends nothing off this host refuses
    — the suite then never runs, and says so only in a pull request.
    """
    if changes.get("proof.holdout.mode") in (None, "off"):
        return None
    if _endpoint_settings(HOLDOUT_PROFILE) is not None:
        return None
    debuglog.emit(COMPONENT, "panel.settings_refused", status=422,
                  keys=["proof.holdout.mode"], reason="holdout has no endpoint")
    return _refusal(
        "proof.holdout.mode: the profile `holdout` has no Endpoint Settings of its"
        " own, so the hidden suite would not run. Give it one first (Settings →"
        " holdout) — a model other than the test writer's — and save again.", 422)


def _probe_role_models(deps, changes: dict):
    """Probe every role model a save sets; ``(refusal or None, warnings)``.

    The builder sends one request through the profile's own Endpoint Settings
    with the model replaced — the probe the Endpoint Settings tab saves by. A
    model the endpoint refuses refuses the save, naming the key and the
    endpoint's words. A model that could not be asked about — no builder
    answered, or the profile has no Endpoint Settings of its own — is saved
    with a warning: the file is the project's, and a stopped builder is no
    reason to refuse it.
    """
    warnings = []
    for key, profile, model in _role_models(changes):
        current = _endpoint_settings(profile)
        if current is None or deps is None or deps.db is None:
            warnings.append(NOT_CHECKED.format(
                key=key, model=model,
                why=f"{profile} has no Endpoint Settings of its own to probe it"
                    f" through"))
            continue
        with deps.db() as connection:
            probe = probes.request_probe(connection, profile,
                                         {**current, "model": model}, ACTOR)
        state = probe.get("state")
        if state == "passed":
            continue
        detail = debuglog._redact(probe.get("detail") or f"the probe {state}")
        if state == "timeout":
            warnings.append(NOT_CHECKED.format(key=key, model=model, why=detail))
            continue
        debuglog.emit(COMPONENT, "panel.settings_refused", status=422,
                      keys=[key], reason=detail)
        return _refusal(f"{key}: the endpoint refused the model id {model!r} —"
                        f" {detail}", 422, probe=probe), warnings
    return None, warnings


def _save_handler(deps):
    def handle(request) -> Response:
        slug = request.params["slug"]
        data, refusal = _body(request)
        if refusal is not None:
            return refusal
        revision, changes = data.get("revision"), data.get("changes")
        if not isinstance(revision, str) or not revision:
            return _refusal("a save names the `revision` it read — read the settings"
                            " again and repeat the change")
        if not isinstance(changes, dict):
            return _refusal("`changes` must be an object of setting keys and values")
        refusal = _holdout_without_endpoint(changes)
        if refusal is not None:
            return refusal
        refusal, warnings = _probe_role_models(deps, changes)
        if refusal is not None:
            return refusal
        try:
            written = project_files.update_project_file(
                _directory(), slug, changes, revision=revision)
        except ProjectFileError as error:
            debuglog.emit(COMPONENT, "panel.settings_refused", slug=slug,
                          status=error.status, keys=sorted(map(str, changes)),
                          reason=str(error))
            extra = {"problems": error.problems} if error.problems else {}
            if error.status == 409:
                try:
                    extra["revision"] = _described(slug)["revision"]
                except ProjectFileError:
                    pass
            return _refusal(str(error), error.status, **extra)
        debuglog.emit(COMPONENT, "panel.settings_saved", slug=slug,
                      keys=written["changed"], file=str(written["path"]),
                      warnings=len(warnings))
        return Response.json(_answer(deps, slug, changed=written["changed"],
                                     applies=_after_write(written["changed"]),
                                     warnings=warnings))

    return handle


def _list_handler(deps):
    def handle(request) -> Response:
        slug = request.query.get("project") or None
        state = request.query.get("state") or "pending"
        if state == "all":
            state = None
        elif state not in setting_proposals.STATES:
            return _refusal(f"`state` is one of {', '.join(setting_proposals.STATES)}"
                            f" or all")
        return Response.json({"ok": True, "proposals": _proposals(deps, slug, state)})

    return handle


def _decide_handler(deps, decision: str):
    def handle(request) -> Response:
        proposal = request.params["id"]
        data, refusal = _body(request)
        if refusal is not None:
            return refusal
        if deps is None or deps.db is None:
            return _refusal("the queue is not reachable", 503)
        try:
            with deps.db() as connection:
                if decision == "approve":
                    done = setting_proposals.approve(
                        connection, proposal, directory=_directory(), actor=ACTOR)
                    done["applies"] = _after_write(done["changed"])
                else:
                    done = setting_proposals.reject(
                        connection, proposal, reason=data.get("reason"), actor=ACTOR)
        except ProposalError as error:
            debuglog.emit(COMPONENT, "panel.setting_proposal_refused",
                          proposal=proposal, decision=decision,
                          status=error.status, reason=str(error))
            return _refusal(str(error), error.status)
        debuglog.emit(COMPONENT, "panel.setting_proposal_decided",
                      proposal=proposal, decision=decision,
                      slug=done["project"])
        return Response.json({"ok": True, **done})

    return handle


def register(router, deps) -> None:
    """The settings control and the proposal review."""
    router.add("GET", "/api/projects/<slug>/settings", _read_handler(deps))
    router.add("PUT", "/api/projects/<slug>/settings", _save_handler(deps))
    router.add("GET", "/api/settings/proposals", _list_handler(deps))
    router.add("POST", "/api/settings/proposals/<int:id>/approve",
               _decide_handler(deps, "approve"))
    router.add("POST", "/api/settings/proposals/<int:id>/reject",
               _decide_handler(deps, "reject"))
