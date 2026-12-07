"""planner_panel/routes/lessons.py — the Lessons tab's route.

``GET /api/lessons?pass=&project=`` lists the lessons the public-source pass
recorded, with their evidence, and the counts the store's own
:func:`agentctl.lessons.counts` returned — the *Panel views* contract's shape.
A **Lesson** is one record of how the software failed, computed from the
Queue's own facts at no token cost (``CONTEXT.md`` *Lesson*).

The route reads the ``lessons`` table and nothing else: no detector, no evidence
file, no second counting query. ``project`` narrows the listed rows to the
lessons whose Task belongs to that project; a lesson that names no Task belongs
to no project. The counts are the named pass's own — or, when no pass is named,
every pass's, each still read through ``counts()``.

A lesson decides nothing: this route returns records and counts, and
nothing here changes a Task, a verdict or a retry. The panel's role can only
select, so the route also writes nothing.

:func:`lesson_summary` is the summary shape — per pass, per case and per
signature — and it is here, once, so no second surface can count differently.
"""

from __future__ import annotations

from agentctl import debuglog, lessons

from ..app import Response

COMPONENT = "panel"

#: The columns one lesson row is read from and returned as, in order.
_LESSON_COLUMNS = ("id", "pass", "case_slug", "task_id", "stage", "gate",
                   "reason", "signature", "evidence", "created_at")

_SELECT = (f"SELECT {', '.join('l.' + column for column in _LESSON_COLUMNS)}"
           " FROM lessons l")

#: The project filter: a lesson belongs to the project of the Task it names, and
#: a lesson that names no Task belongs to none. Read-only, under the panel's own
#: role, exactly like the board's own reads.
_BY_PROJECT = ("l.task_id IN (SELECT t.id FROM tasks t JOIN projects p"
               " ON p.id = t.project_id WHERE p.slug = %s)")


def lesson_summary(conn) -> dict:
    """Every pass's lessons, counted per pass, per case and per signature.

    The shape: ``{"total", "per_pass", "per_case",
    "per_signature"}``. Each pass's own numbers come from
    :func:`agentctl.lessons.counts`, never from a second query, and a pass is
    listed once. Read-only.
    """
    per_pass: dict = {}
    per_case: dict = {}
    per_signature: dict = {}
    for (pass_id,) in conn.execute(
            "SELECT DISTINCT pass FROM lessons ORDER BY pass").fetchall():
        counts = lessons.counts(conn, pass_id)
        per_pass[pass_id] = sum(counts["per_case"].values())
        for key, value in counts["per_case"].items():
            per_case[key] = per_case.get(key, 0) + value
        for key, value in counts["per_signature"].items():
            per_signature[key] = per_signature.get(key, 0) + value
    return {"total": sum(per_pass.values()), "per_pass": per_pass,
            "per_case": per_case, "per_signature": per_signature}


def counts_for(conn, pass_id: str | None = None) -> dict:
    """The counts the route answers with: the named pass's, or every pass's."""
    if pass_id:
        return lessons.counts(conn, pass_id)
    summary = lesson_summary(conn)
    return {"per_case": summary["per_case"],
            "per_signature": summary["per_signature"]}


def _ts(value):
    """A timestamp as the contract's ISO 8601 string, or None."""
    return None if value is None else value.isoformat()


def _rows(connection, pass_id: str | None, project: str | None) -> list[dict]:
    """The lessons, filtered, in the order they were recorded."""
    clauses: list[str] = []
    params: list = []
    if pass_id:
        clauses.append("l.pass = %s")
        params.append(pass_id)
    if project:
        clauses.append(_BY_PROJECT)
        params.append(project)
    statement = _SELECT + (" WHERE " + " AND ".join(clauses) if clauses else "") \
        + " ORDER BY l.id"
    return [
        {"id": row[0], "pass": row[1], "case": row[2], "task": row[3],
         "stage": row[4], "gate": row[5], "reason": row[6], "signature": row[7],
         "evidence": row[8], "created_at": _ts(row[9])}
        for row in connection.execute(statement, tuple(params)).fetchall()
    ]


def _name(request, key: str) -> str | None:
    value = request.query.get(key)
    return value.strip() or None if isinstance(value, str) else None


def _lessons_handler(deps):
    def handle(request) -> Response:
        if deps is None or deps.db is None:
            return Response.json(
                {"ok": False, "error": "the queue is not reachable"}, 503)
        pass_id = _name(request, "pass")
        project = _name(request, "project")
        with deps.db() as connection:
            rows = _rows(connection, pass_id, project)
            counts = counts_for(connection, pass_id)
        debuglog.emit(COMPONENT, "panel.lessons", lessons=len(rows),
                      pass_id=pass_id, project=project,
                      cases=len(counts["per_case"]),
                      signatures=len(counts["per_signature"]))
        return Response.json({"lessons": rows, "counts": counts})

    return handle


def register(router, deps) -> None:
    """The Lessons tab's route: the pass's own records, read from the queue."""
    router.add("GET", "/api/lessons", _lessons_handler(deps))
