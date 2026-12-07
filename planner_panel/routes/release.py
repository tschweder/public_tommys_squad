"""planner_panel/routes/release.py — the Release view's two routes.

The release exists as a command and as rows in three append-only stores, and a
person needs a surface for it: a served route with no surface a person can
use is a defect rather than a gap.

Two routes, and neither makes an outbound request:

- ``GET /api/release`` — the release in force, the one before it, the smoke state
  of the release in force, and whether a rollback control may be shown at all.
- ``POST /api/release/rollback {"to": <manifest id>}`` — **asks** for a rollback
  by filing one row in ``release_rollback_requests`` (0043). It does not run
  Docker, does not call :func:`agentctl.release.rollback` and opens no socket.
  The panel gains no capability the human's role does not already have: the rollback itself stays `agentctl release rollback`, the human's
  command.

**Why the request table and not a direct call.** `release_rollbacks` (0037)
records a rollback that *happened*, written by ``release.rollback()`` as the
owner; the panel may not write there. So the control asks through the queue, and
the builder answers — `answered`, with the command a person runs. The builder
cannot be the one that rolls back: ``rollback()`` writes its evidence as the
owner and 0037/0038 grant ``tomsquad_builder`` SELECT only, so a builder that
moved the stack would leave no record of having done so.

**A control the state does not allow is absent, not disabled**.
``can_rollback`` is false — and the view therefore renders no control — when
there is no release, when there is no release before it, or when the newest
request is still unanswered: a second press while one waits would be a second
order for the same move.

The state vocabulary is the release module's, read through ``release.smoke_state``: a
manifest with no smoke row reads :data:`agentctl.NOT_SMOKED`, and never
``deployed``. Nothing here computes a state the stores do not hold.
"""

from __future__ import annotations

import json

from agentctl.release import (COMPONENT as _release_component, NOT_SMOKED,
                              read as _manifest_rows,
                              smoke_state as _smoke_state)

from agentctl import debuglog

from ..app import Response

COMPONENT = "panel"

#: Who a request is filed by, as the row records it. The panel has one acting
#: identity (the single password and session), and
#: ``release_rollback_requests.requested_by`` names it rather than a user.
ACTOR = "panel"

#: The two routes, as the router registers them. Named here so the module's own
#: tests can assert the router knows exactly these and no more.
PATHS = (("GET", "/api/release"), ("POST", "/api/release/rollback"))


# --- the answer one manifest makes -------------------------------------------------


def _manifest_shape(row) -> dict:
    """One manifest row as the view reads it, with its smoke state beside it.

    Every value is the store's own: the revision, the schema version, the
    configuration hash and each service's image, and the smoke state read
    forward from 0038. Nothing is derived, so a release the view shows is a
    release the queue holds.
    """
    return {
        "id": row["id"],
        "revision": row["revision"],
        "schema_version": row["schema_version"],
        "config_sha256": row["config_sha256"],
        "images": dict(row["images"] or {}),
        "created_by": row["created_by"],
        "created_at": _stamp(row["created_at"]),
    }


def _stamp(value):
    """A timestamp as JSON-safe text, or ``None`` — never the word ``null``."""
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _smoke_shape(state, current) -> dict | None:
    """One smoke row as the view reads it, or the fifth word when there is none.

    A manifest no smoke row names reads ``not smoked`` — the word the view
    shows and the stored closed set does not have. It is **answered here and never
    stored**: writing a row to say "no smoke" would be a fact the store knows
    nothing about, and the store is evidence. ``None`` is
    answered only when there is no release at all to read a smoke for.
    """
    if current is None:
        return None
    if state is None:
        return {"state": NOT_SMOKED, "manifest_id": current["id"],
                "task_id": None, "reason": "", "id": None, "actor": None,
                "at": None}
    return {
        "id": state["id"],
        "manifest_id": state["manifest_id"],
        "state": state["state"],
        "task_id": state["task_id"],
        "reason": state["reason"],
        "actor": state["actor"],
        "at": _stamp(state["at"]),
    }


def _pending(connection) -> dict | None:
    """The newest unanswered rollback request, or ``None``.

    A press while one waits is a second order for the same move, so the control
    is absent — not disabled — until the builder has answered the first.
    """
    row = connection.execute(
        "SELECT id, from_manifest, to_manifest, requested_by, state, reason,"
        " requested_at, answered_at FROM release_rollback_requests"
        " WHERE state = 'pending' ORDER BY id DESC LIMIT 1").fetchone()
    connection.commit()
    if row is None:
        return None
    return {"id": row[0], "from_manifest": row[1], "to_manifest": row[2],
            "requested_by": row[3], "state": row[4], "reason": row[5],
            "requested_at": _stamp(row[6]), "answered_at": _stamp(row[7])}


# --- GET /api/release ---------------------------------------------------------------


def _state_handler(deps):
    def handle(request):
        with deps.db() as connection:
            written = _manifest_rows(connection)
            current = written[0] if written else None
            previous = written[1] if len(written) > 1 else None
            smoke = _smoke_state(connection, current["id"]) if current else None
            waiting = _pending(connection)
        can_rollback = current is not None and previous is not None
        debuglog.emit(COMPONENT, "panel.release", released=current is not None,
                      smoke=None if smoke is None else smoke["state"],
                      can_rollback=can_rollback,
                      waiting=None if waiting is None else waiting["id"])
        return Response.json({
            "current": None if current is None else _manifest_shape(current),
            "previous": None if previous is None else _manifest_shape(previous),
            "smoke": _smoke_shape(smoke, current),
            "can_rollback": can_rollback,
        })
    return handle


# --- POST /api/release/rollback -----------------------------------------------------


def _refusal(message: str, status: int) -> Response:
    """The route's own refusal: ``{"ok": false, "error": …}``.

    The frontend tells a route's refusal from a route that is not built yet by
    exactly that key (the *Panel views* contract), so every refusal carries it and
    none is a bare 404 with no body.
    """
    return Response.json({"ok": False, "error": message}, status=status)


def _body(request) -> tuple:
    """The request's JSON object, or the refusal that says why it is not one."""
    raw = getattr(request, "body", b"") or b""
    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, _refusal("the body must be a JSON object", 400)
    if not isinstance(parsed, dict):
        return None, _refusal(
            "the body must be a JSON object, as {\"to\": <manifest id>}", 400)
    return parsed, None


def _request_handler(deps):
    def handle(request):
        data, refusal = _body(request)
        if refusal is not None:
            return refusal
        target = data.get("to")
        if isinstance(target, bool) or not isinstance(target, int):
            return _refusal(
                f"`to` must be the id of the release to restore, not {target!r}", 400)

        with deps.db() as connection:
            written = _manifest_rows(connection, target)
            if not written:
                return _refusal(
                    f"there is no release {target} — `release status` names the ones"
                    f" the store holds", 404)
            held = _manifest_rows(connection)
            current = held[0] if held else None
            if current is not None and current["id"] == target:
                return _refusal(
                    f"release {target} is the release in force — a rollback to it"
                    f" would move nothing", 409)
            row = connection.execute(
                "INSERT INTO release_rollback_requests"
                " (from_manifest, to_manifest, requested_by)"
                " VALUES (%s, %s, %s) RETURNING id",
                (None if current is None else current["id"], target, ACTOR),
            ).fetchone()
            connection.commit()
        debuglog.emit(COMPONENT, "panel.release_rollback_requested",
                      request=row[0], to_manifest=target,
                      from_manifest=None if current is None else current["id"])
        return Response.json({"ok": True, "request": row[0]})

    return handle


def register(router, deps) -> None:
    """The Release tab's two routes. Nothing here runs a rollback."""
    router.add("GET", "/api/release", _state_handler(deps))
    router.add("POST", "/api/release/rollback", _request_handler(deps))
