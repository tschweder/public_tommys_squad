"""planner_panel/routes/builder.py — the control plane's panel side.

The panel starts, pauses and stops each project by writing its
``builder_control`` row and notifying on ``tomsquad_control``. That is the
whole channel: no HTTP call to the builder, no file, no shared
memory — the row is the order, and PostgreSQL's own notification is the
doorbell. ``GET /api/builder`` answers what the builder said about itself: its
heartbeat, the Tasks in flight with their Stage, Worker and attempt, and the
queue depth, with ``down`` true when the heartbeat is missing or older than
thirty seconds.

The panel's database role may write ``builder_control`` and read everything,
and may do nothing else here: no Task is released, no state is
inferred, and no code path reaches the builder.
"""

from __future__ import annotations

import json

from agentctl import control, debuglog

from ..app import Response

COMPONENT = "panel"

# The three values the row may hold, in the order the Builder tab offers them.
DESIRED = ("running", "paused", "stopped")

# A heartbeat older than this means the builder is not there.
DOWN_AFTER_S = 30.0

_PROJECTS = (
    "SELECT p.id, p.slug,"
    " s.builder_id, s.state, s.heartbeat_at, s.in_flight, s.queue_depth,"
    " EXTRACT(EPOCH FROM (now() - s.heartbeat_at)) AS heartbeat_age_s"
    " FROM projects p LEFT JOIN builder_status s ON s.project_id = p.id"
    " WHERE p.retired_at IS NULL ORDER BY p.slug"
)


def _project_rows(connection) -> list[dict]:
    return [
        {"id": row[0], "slug": row[1], "builder_id": row[2], "state": row[3],
         "heartbeat_at": row[4], "in_flight": row[5] or [],
         "queue_depth": int(row[6] or 0),
         "heartbeat_age_s": None if row[7] is None else float(row[7])}
        for row in connection.execute(_PROJECTS).fetchall()
    ]


def _position(entry: dict) -> dict:
    """One in-flight entry, in the shape the panel's contract names.

    An entry the builder wrote before the Scheduler reached its position (the
    slot is taken first) carries no Stage yet: those fields are ``null``, never
    invented.
    """
    return {"task": entry.get("task"), "epoch": entry.get("epoch"),
            "stage": entry.get("stage"), "worker": entry.get("worker"),
            "attempt": entry.get("attempt"),
            "started_at": entry.get("started_at")}


def _list_handler(deps):
    def handle(request) -> Response:
        with deps.db() as connection:
            rows = _project_rows(connection)
            desired = {row["id"]: control.desired(connection, row["id"])
                       for row in rows}
        projects = []
        for row in rows:
            age = row["heartbeat_age_s"]
            projects.append({
                "slug": row["slug"],
                "desired": desired[row["id"]],
                # The status row's own state, and null without one (the contract).
                "state": row["state"],
                "builder_id": row["builder_id"],
                "heartbeat_at": (None if row["heartbeat_at"] is None
                                 else row["heartbeat_at"].isoformat()),
                "heartbeat_age_s": age,
                "down": age is None or age > DOWN_AFTER_S,
                "queue_depth": row["queue_depth"],
                "in_flight": [_position(entry) for entry in row["in_flight"]],
            })
        debuglog.emit(COMPONENT, "builder.listed", projects=len(projects))
        return Response.json({"projects": projects})
    return handle


def _control_handler(deps):
    def handle(request) -> Response:
        slug = request.params["slug"]
        try:
            body = json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            body = {}
        desired = body.get("desired") if isinstance(body, dict) else None
        if desired not in DESIRED:
            return Response.json(
                {"ok": False,
                 "error": f"desired must be one of {', '.join(DESIRED)}"},
                400)
        with deps.db() as connection:
            row = connection.execute("SELECT id FROM projects WHERE slug = %s",
                                     (slug,)).fetchone()
            if row is None:
                return Response.json(
                    {"ok": False, "error": f"project {slug} is unknown"}, 404)
            project_id = row[0]
            # The upsert and the notification go together: whoever is listening
            # sees the change, and the panel never has to know who that is.
            connection.execute(
                "INSERT INTO builder_control (project_id, desired, updated_by)"
                " VALUES (%s, %s, 'panel')"
                " ON CONFLICT (project_id) DO UPDATE SET"
                " desired = EXCLUDED.desired, updated_by = EXCLUDED.updated_by,"
                " updated_at = now()",
                (project_id, desired))
            control.notify(connection, project_id)
        debuglog.emit(COMPONENT, "panel.control", project=project_id, slug=slug,
                      desired=desired)
        return Response.json({"ok": True, "desired": desired})
    return handle


def register(router, deps) -> None:
    """The Builder tab's two routes: the status, and the human's control."""
    router.add("GET", "/api/builder", _list_handler(deps))
    router.add("POST", "/api/builder/<slug>/control", _control_handler(deps))
