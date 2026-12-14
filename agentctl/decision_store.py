"""agentctl/decision_store.py — the Decision Record in the Queue.

:mod:`agentctl.decisions` reads the record from a tree; this module is the one
place that reads a project's opt-in and writes and reads the stored row. Two
callers use it. The builder records the record of every new default-branch head
of an opted-in project (``agentctl/outline_refresh.py``), because the Planner
holds no repository and is briefed from that row. The Scheduler asks only for
the opt-in: it reads the file itself, from its own export of the commit a Task
starts from, so a Worker is given the record of exactly the code it works on.

A row is never changed. Nothing here calls a model, runs Git or reads a
repository; a failure to emit never changes what a function returns.
"""

from __future__ import annotations

from psycopg.types.json import Jsonb

from . import debuglog, decisions

COMPONENT = "decisions"

_CONFIG = ("SELECT decisions_path, architecture_enabled, architecture_path"
           " FROM projects WHERE id = %s")

_LATEST = ("SELECT id, commit_sha, path, status, sha256, body, facts, recorded_at"
           " FROM decision_records WHERE project_id = %s ORDER BY id DESC LIMIT 1")


def config(conn, project_id) -> dict | None:
    """The project's opt-in: ``{"path", "expected"}``, or ``None`` without one.

    ``expected`` are the files the project switched on elsewhere and its record
    should therefore link — today the Architecture Model's workspace — so that
    "we use Structurizr" cannot be true in the project file and unsaid in the
    place every agent reads.
    """
    row = conn.execute(_CONFIG, (project_id,)).fetchone()
    conn.commit()
    if row is None or not row[0]:
        return None
    path, architecture_enabled, architecture_path = row
    expected = [architecture_path] if architecture_enabled and architecture_path else []
    return {"path": path, "expected": expected}


def latest(conn, project_id) -> dict | None:
    """The project's newest stored record, or ``None`` when it has none.

    ``record`` is in the shape :func:`agentctl.decisions.read` answers, so
    :func:`agentctl.decisions.carried` renders a stored row and a freshly read
    one alike.
    """
    row = conn.execute(_LATEST, (project_id,)).fetchone()
    conn.commit()
    if row is None:
        return None
    row_id, commit, path, status, sha256, body, facts, recorded_at = row
    facts = facts or {}
    return {"id": row_id, "commit": commit, "recorded_at": recorded_at,
            "record": {"path": path, "status": status, "sha256": sha256,
                       "bytes": facts.get("bytes", len((body or "").encode("utf-8"))),
                       "text": body or "",
                       "entries": list(facts.get("entries") or ()),
                       "links": decisions.links(facts.get("entries") or ()),
                       "broken": list(facts.get("broken") or ()),
                       "unlinked": list(facts.get("unlinked") or ()),
                       "error": facts.get("error")}}


def record(conn, project_id, commit, found: dict) -> int:
    """Store what was read at ``commit``; the row's id. Insert-only."""
    row = conn.execute(
        "INSERT INTO decision_records (project_id, commit_sha, path, status,"
        " sha256, body, facts) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (project_id, str(commit), found["path"], found["status"], found["sha256"],
         found["text"] if found["status"] == decisions.VALID else "",
         Jsonb(decisions.facts(found)))).fetchone()
    conn.commit()
    debuglog.emit(COMPONENT, "decisions.recorded", project=project_id,
                  commit=str(commit), row=row[0], path=found["path"],
                  status=found["status"], sha256=found["sha256"],
                  entries=len(found["entries"]), broken=list(found["broken"]),
                  unlinked=list(found["unlinked"]))
    return row[0]
