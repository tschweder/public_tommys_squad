"""planner_panel/routes/mcp.py — the MCP view's route.

``GET /api/mcp`` describes the two MCP servers the Planner has — the board's own
server and the sealed ``structurizr`` service behind its stdio relay — and, per
opted-in project, the Architecture Snapshot statuses the builder recorded. The
*Panel views* contract's shape, and the *MCP servers* contract's.

**It describes the seam; it is not a client of it.** The route reads ``projects``
and ``architecture_snapshots`` with the panel's role, opens no outbound
connection, and asks the sealed service nothing: ``tomsquad-arch`` is internal
and shared only with ``builder`` and ``tph``, and
the panel is kept out of that network. Everything shown is either the Queue's own fact or a pinned measurement
(``agentctl/mcp_servers.py``), so a snapshot's ``unavailable`` status is how this
surface says the service could not be reached at that claim.

Nothing here decides anything: no gate, no Task, no retry reads this answer.
"""

from __future__ import annotations

from agentctl import architecture, debuglog, mcp_servers

from ..app import Response

COMPONENT = "panel"

#: Every project that has opted into the Architecture Model, in slug order. A
#: project that has not opted in is not listed at all, whatever a previous
#: opt-in left behind in the queue.
_PROJECTS = ("SELECT id, slug, architecture_enabled FROM projects"
             " WHERE architecture_enabled ORDER BY slug")

#: One project's snapshots, counted by the recorded status. ``unavailable``
#: is the fact that matters: it is how the system says the builder could not
#: reach the service at that claim.
_COUNTS = ("SELECT status, count(*) FROM architecture_snapshots"
           " WHERE project_id = %s GROUP BY status ORDER BY status")

#: The newest snapshot of one project — the same columns the Architecture
#: section reads, and no ``dsl_sha256``: the row stores the normalised graph.
_LATEST = ("SELECT status, commit_sha, graph, errors, created_at"
           " FROM architecture_snapshots WHERE project_id = %s"
           " ORDER BY id DESC LIMIT 1")


def _ts(value):
    """A timestamp as the contract's ISO 8601 string, or None."""
    return None if value is None else value.isoformat()


def _latest(row) -> dict | None:
    """One snapshot row as the contract's ``latest``, or None without a row.

    An opted-in project the builder has never snapshotted reads as ``None`` and
    not as an absent key: a project with no model and one whose model is empty
    are different facts.
    """
    if row is None:
        return None
    status, commit, document, errors, created_at = row
    graph = architecture.Graph.from_json(document) if document else None
    return {"status": status, "commit": commit, "created_at": _ts(created_at),
            "errors": errors,
            "elements": len(graph.elements) if graph is not None else None,
            "relationships": (len(graph.relationships)
                              if graph is not None else None)}


def _projects(connection) -> list[dict]:
    """Every opted-in project, with its snapshots counted and its newest one."""
    answer: list[dict] = []
    for project_id, slug, enabled in connection.execute(_PROJECTS).fetchall():
        by_status = {status: count for status, count in
                     connection.execute(_COUNTS, (project_id,)).fetchall()}
        answer.append({
            "slug": slug,
            "enabled": bool(enabled),
            "snapshots": {"total": sum(by_status.values()),
                          "by_status": by_status},
            "latest": _latest(connection.execute(_LATEST, (project_id,)).fetchone()),
        })
    return answer


def _mcp_handler(deps):
    def handle(request) -> Response:
        if deps is None or deps.db is None:
            return Response.json(
                {"ok": False, "error": "the queue is not reachable"}, 503)
        servers = mcp_servers.servers()
        with deps.db() as connection:
            projects = _projects(connection)
        debuglog.emit(COMPONENT, "panel.mcp", servers=len(servers),
                      projects=len(projects),
                      unavailable=sum(entry["snapshots"]["by_status"]
                                      .get("unavailable", 0)
                                      for entry in projects))
        return Response.json({"servers": servers, "projects": projects})

    return handle


def register(router, deps) -> None:
    """The MCP view's route: the Planner's servers and the Queue's own facts."""
    router.add("GET", "/api/mcp", _mcp_handler(deps))
