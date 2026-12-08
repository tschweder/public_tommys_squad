"""planner_panel/routes/deploy.py — the Deploy view's routes.

A deploy moves a target — `dev`, `test`, `live` — to another commit: it asks
the CI, runs the tiers in a throwaway, drains the builder, backs the queue up,
checks the commit out, brings the stack up, and rolls back when a step fails
(`scripts/deploy.py`). The panel is one of the things it restarts, so the
panel cannot be the process that carries it.

**The panel asks and shows; it never deploys.** A request is a file in the
deployment's `deploys/` directory. The runner on the host takes it — a systemd
path unit starts `scripts/deploy.py serve` when one appears — and writes the
record every route here reads (`agentctl/deploys.py`). Nothing in this module
starts a process, opens a socket or reads the queue, so what the view shows is
the same before and after the panel's own restart: it is the files, read again.

- ``GET  /api/deploy`` — the targets, the refs a deploy can name, what waits,
  what runs, and the history: who, when, what, the result, the rollback.
- ``POST /api/deploy`` — file a request. Validated here by the same rules the
  runner applies again: an option the target does not allow is refused, and
  the protected target takes none and has to be named a second time.
- ``POST /api/deploy/refresh`` — ask the runner to publish targets and refs.
- ``GET  /api/deploy/jobs/<id>`` — one deploy: its steps and the end of its log.
- ``POST /api/deploy/jobs/<id>/cancel`` — ask it to stop. It is read until the
  checkout step begins; after that a deploy finishes or rolls back.

Every route needs the panel's session, like all routes beyond the shell — the
one password is the owner's. Each request and each cancel is appended to
`deploys/audit.jsonl` and emitted to the debug sink.

The panel is told a target's name, project, host names and what a deploy to it
may skip. The owner's targets file — the paths, the SSH hosts — is not mounted
into this container at all.
"""

from __future__ import annotations

import json
import os

from agentctl import debuglog, deploys

from ..app import Response

COMPONENT = "panel"

#: Who a request is filed by. The panel has one acting identity — the single
#: password and its session — and the record names it rather than a user.
ACTOR = "panel"

#: The deployment's `deploys/` directory, as this container sees it.
DIRECTORY = os.environ.get("TOMSQUAD_DEPLOYS_DIR", "/srv/deploys")

PATHS = (("GET", "/api/deploy"), ("POST", "/api/deploy"),
         ("POST", "/api/deploy/refresh"), ("GET", "/api/deploy/jobs/<id>"),
         ("POST", "/api/deploy/jobs/<id>/cancel"))

#: How many jobs the history shows.
HISTORY = 20

NOT_CONFIGURED = (
    "the deploy runner has published no targets — it is set up on the host,"
    " once (docs/DEPLOY.md)")


def _store() -> deploys.Store:
    return deploys.Store(DIRECTORY)


def _refusal(message: str, status: int) -> Response:
    """``{"ok": false, "error": …}`` — how the frontend tells a route's refusal
    from a route that is not built."""
    return Response.json({"ok": False, "error": message}, status=status)


def _body(request) -> tuple:
    raw = getattr(request, "body", b"") or b""
    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, _refusal("the body must be a JSON object", 400)
    if not isinstance(parsed, dict):
        return None, _refusal("the body must be a JSON object", 400)
    return parsed, None


def _waiting(asked: dict) -> dict:
    """A request nobody took yet, without what was typed to confirm it."""
    return {"id": asked.get("id"), "kind": asked.get("kind"),
            "target": asked.get("target"), "ref": asked.get("ref"),
            "options": dict(asked.get("options") or {}),
            "requested_by": asked.get("requested_by"),
            "requested_at": asked.get("requested_at")}


def _past_cancel(job: dict) -> bool:
    """Whether the checkout step began: from there a cancel is not read."""
    return any(step.get("key") == "checkout" and step.get("state") != deploys.PENDING
               for step in job.get("steps") or ())


# --- GET /api/deploy -----------------------------------------------------------------


def _state_handler(deps):
    def handle(request) -> Response:
        store = _store()
        published = store.targets()
        refs = store.refs()
        deployed = (refs or {}).get("deployed") or {}
        targets = []
        for name, target in sorted(((published or {}).get("targets") or {}).items()):
            targets.append({**target, "deployed": deployed.get(name)})
        jobs = store.jobs(limit=HISTORY)
        running = next((job for job in jobs
                        if job.get("state") not in deploys.FINAL), None)
        return Response.json({
            "configured": published is not None,
            "published_at": None if published is None else published["published_at"],
            "targets": targets,
            "refs": None if refs is None else {
                "refreshed_at": refs.get("refreshed_at"),
                "default": refs.get("default") or "",
                "branches": refs.get("branches") or [],
                "commits": refs.get("commits") or []},
            "waiting": [_waiting(asked) for asked in store.pending()],
            "running": None if running is None else deploys.summary(running),
            "history": [deploys.summary(job) for job in jobs],
        })
    return handle


# --- POST /api/deploy ----------------------------------------------------------------


def _request_handler(deps):
    def handle(request) -> Response:
        data, refusal = _body(request)
        if refusal is not None:
            return refusal
        store = _store()
        published = store.targets()
        if published is None:
            return _refusal(NOT_CONFIGURED, 409)
        running = store.running()
        if running is not None:
            return _refusal(f"deploy {running['id']} is running — one at a time",
                            409)
        if any(asked.get("kind") == deploys.DEPLOY for asked in store.pending()):
            return _refusal("a deploy is waiting for the runner — one at a time",
                            409)
        options = {option: data[option] for option in deploys.OPTIONS
                   if option in data}
        confirm = data.get("confirm", "")
        try:
            asked = deploys.request(
                published["targets"], target=data.get("target"),
                ref=data.get("ref"), options=options, confirm=confirm,
                actor=ACTOR)
        except deploys.Refused as refused:
            return _refusal(str(refused), 400)
        # What was typed goes with the request: the runner applies the same
        # rules again, against the owner's own file.
        store.file({**asked, "confirm": confirm if isinstance(confirm, str) else ""})
        store.audit("requested", actor=ACTOR, job=asked["id"],
                    target=asked["target"], ref=asked["ref"],
                    options=asked["options"],
                    client=request.header("x-real-ip") or request.client)
        debuglog.emit(COMPONENT, "panel.deploy_requested", request=asked["id"],
                      target=asked["target"], ref=asked["ref"],
                      options=asked["options"])
        return Response.json({"ok": True, "id": asked["id"]})
    return handle


def _refresh_handler(deps):
    def handle(request) -> Response:
        store = _store()
        if not any(asked.get("kind") == deploys.REFRESH for asked in store.pending()):
            asked = deploys.refresh_request(ACTOR)
            store.file(asked)
            debuglog.emit(COMPONENT, "panel.deploy_refresh", request=asked["id"])
        return Response.json({"ok": True})
    return handle


# --- one job --------------------------------------------------------------------------


def _known(job_id) -> tuple:
    """``(store, id)``, or the 404 a malformed or unknown id gets."""
    try:
        return _store(), deploys.checked_id(job_id), None
    except deploys.Refused:
        return None, None, _refusal("there is no such deploy", 404)


def _job_handler(deps):
    def handle(request) -> Response:
        store, job_id, missing = _known(request.params["id"])
        if missing is not None:
            return missing
        job = store.load(job_id)
        if job is None:
            asked = store.requested(job_id)
            if asked is None:
                return _refusal("there is no such deploy", 404)
            return Response.json({"job": None, "waiting": True,
                                  "request": _waiting(asked), "log": [],
                                  "can_cancel": True})
        final = job.get("state") in deploys.FINAL
        return Response.json({
            "job": job, "waiting": False, "request": None,
            # The log is the commands' own output; a credential a tool printed
            # is not the view's to show.
            "log": [debuglog._redact(line) for line in store.tail(job_id)],
            "can_cancel": (not final and not _past_cancel(job)
                           and not store.cancelled(job_id)),
        })
    return handle


def _cancel_handler(deps):
    def handle(request) -> Response:
        store, job_id, missing = _known(request.params["id"])
        if missing is not None:
            return missing
        job = store.load(job_id)
        if job is None:
            if store.requested(job_id) is None:
                return _refusal("there is no such deploy", 404)
            # Nobody took it yet: the request is withdrawn and nothing ran.
            store.discard(job_id)
        elif job.get("state") in deploys.FINAL:
            return _refusal(f"deploy {job_id} is {job['state']} already", 409)
        elif _past_cancel(job):
            return _refusal("the checkout began: the deploy finishes or rolls"
                            " back, and is not left half done", 409)
        else:
            store.cancel(job_id, ACTOR)
        store.audit("cancel", actor=ACTOR, job=job_id,
                    client=request.header("x-real-ip") or request.client)
        debuglog.emit(COMPONENT, "panel.deploy_cancel", request=job_id)
        return Response.json({"ok": True})
    return handle


def register(router, deps) -> None:
    """The Deploy view's routes. Nothing here runs a deploy."""
    router.add("GET", "/api/deploy", _state_handler(deps))
    router.add("POST", "/api/deploy", _request_handler(deps))
    router.add("POST", "/api/deploy/refresh", _refresh_handler(deps))
    router.add("GET", "/api/deploy/jobs/<id>", _job_handler(deps))
    router.add("POST", "/api/deploy/jobs/<id>/cancel", _cancel_handler(deps))
