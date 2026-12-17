"""status.py — the pull channel.

Nothing in this system pushes towards the human. `agentctl status` is the pull
channel: the returning human runs it and sees what needs them, answered from the
**queue alone** — no browser, no Forgejo read, no label, no status
file. Forgejo issues are a write-only projection and a Task's state
lives in PostgreSQL, so that is where this reads.

Three sections, one per kind of waiting:

- **Reviewing** — Tasks whose pull request is open and waiting at the Review
  Gate, each with the pull request's own URL.
- **Failed** — Tasks that ended without green, with the reason the Scheduler
  recorded and the gate of their last failed attempt. The human requeues or
  cancels them; nothing replans automatically.
- **Blocked** — `queued` Tasks that are not workable, each with its
  Blocking Relations and their states, so a dependent whose blocker failed is
  legible as such rather than mysteriously idle. A blocker that is cancelled
  or failed is marked: the Task waits on something that will not be done
  (``stalled`` is the one definition of that, for every surface).

`collect` reads; `render` prints. Neither writes anything.
"""

# debug: exempt — read-only report
from __future__ import annotations

def _gate_of(reason) -> "str | None":
    """The gate a failed attempt named, from the reason the Scheduler wrote.

    ``carry.py`` closes a refused attempt with ``f"{gate}: {detail}"``, so the
    gate is the reason's prefix. ``None`` when there is no attempt at all —
    never a guess.
    """
    if not reason:
        return None
    gate, separator, _detail = str(reason).partition(":")
    return gate.strip() if separator else None


def _project_filter(project, alias="t"):
    """The SQL fragment that scopes a query to one project slug."""
    if project is None:
        return "", ()
    return f" AND {alias}.project_id = (SELECT id FROM projects WHERE slug = %s)", (project,)


def _rows(conn, sql, params=()) -> list[dict]:
    cursor = conn.execute(sql, params)
    names = [column.name for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


#: The states a blocker never leaves for ``done`` by itself: a cancelled Task
#: never runs again, and a failed one runs again only when a person requeues it.
#: A Task waiting on one of them waits on nothing that is going to happen.
DEAD_BLOCKER_STATES = ("cancelled", "failed")

#: The states in which a Blocking Relation still holds a Task back: it has not
#: been claimed yet. A Task past them was released past its relations.
WAITING_STATES = ("parked", "queued")


def stalled(conn, *, project_id=None, blocker_ids=None) -> list[dict]:
    """The Tasks that wait on a cancelled or failed blocker, with those blockers.

    A Task is **stalled** when it is ``parked`` or ``queued`` and one of its
    Blocking Relations names a blocker in :data:`DEAD_BLOCKER_STATES`.
    ``workable_tasks`` wants every blocker ``done``, so such a Task is never
    claimed until someone unlinks the relation, links the Task to a
    replacement *and* unlinks the old one, cancels it, or requeues a failed
    blocker. A person may unlink any relation through the panel; the Planner
    only while the waiting Task is parked, because a queued Task would start once
    its last blocker is gone. Nothing here decides which: a cancelled blocker
    never releases its dependents by itself.

    ``project_id`` scopes the answer to one project; ``blocker_ids`` to the
    Tasks waiting on the named blockers (what a cancel answers with). Each
    item is ``{"id", "title", "state", "project_id", "blockers"}``, where
    ``blockers`` holds only the dead ones, ``[{"id", "title", "state"}]``;
    both levels are ordered by id. One read, no write, and no commit: the
    caller's transaction is its own.
    """
    clauses, params = [], [list(WAITING_STATES), list(DEAD_BLOCKER_STATES)]
    if project_id is not None:
        clauses.append(" AND t.project_id = %s")
        params.append(project_id)
    if blocker_ids is not None:
        clauses.append(" AND b.id = ANY(%s)")
        params.append(list(blocker_ids))
    rows = conn.execute(
        "SELECT t.id, t.title, t.state, t.project_id, b.id, b.title, b.state"
        " FROM task_dependencies d"
        " JOIN tasks t ON t.id = d.blocked_id"
        " JOIN tasks b ON b.id = d.blocker_id"
        " WHERE t.state = ANY(%s) AND b.state = ANY(%s)" + "".join(clauses)
        + " ORDER BY t.id, b.id", params).fetchall()
    found: dict[int, dict] = {}
    for task_id, title, state, project, blocker_id, blocker_title, blocker_state in rows:
        entry = found.setdefault(task_id, {"id": task_id, "title": title,
                                           "state": state, "project_id": project,
                                           "blockers": []})
        entry["blockers"].append({"id": blocker_id, "title": blocker_title,
                                  "state": blocker_state})
    return list(found.values())


def collect(conn, project=None) -> dict:
    """What needs the human, read from the queue.

    ``project`` is a project slug, or ``None`` for every project. Returns
    ``{"reviewing": [...], "failed": [...], "blocked": [...]}``; every list is
    ordered by Task id.
    """
    where, params = _project_filter(project)

    reviewing = _rows(conn, f"""
        SELECT t.id, t.title, t.pr_number, t.pr_url
        FROM tasks t
        WHERE t.state = 'reviewing'{where}
        ORDER BY t.id
    """, params)

    failed = _rows(conn, f"""
        SELECT t.id, t.title, t.failure_reason,
               (SELECT a.reason FROM attempts a
                 WHERE a.task_id = t.id AND a.outcome IN ('fail', 'infra_error')
                 ORDER BY a.id DESC LIMIT 1) AS last_reason
        FROM tasks t
        WHERE t.state = 'failed'{where}
        ORDER BY t.id
    """, params)
    failed = [{"id": row["id"], "title": row["title"],
               "failure_reason": row["failure_reason"],
               "gate": _gate_of(row["last_reason"])}
              for row in failed]

    blocked = _rows(conn, f"""
        SELECT t.id, t.title
        FROM tasks t
        WHERE t.state = 'queued'{where}
          AND EXISTS (SELECT 1 FROM task_dependencies d
                        JOIN tasks b ON b.id = d.blocker_id
                       WHERE d.blocked_id = t.id AND b.state <> 'done')
        ORDER BY t.id
    """, params)
    for task in blocked:
        task["blockers"] = _rows(conn, """
            SELECT b.id, b.title, b.state
            FROM task_dependencies d
            JOIN tasks b ON b.id = d.blocker_id
            WHERE d.blocked_id = %s
            ORDER BY b.id
        """, (task["id"],))

    conn.commit()
    return {"reviewing": reviewing, "failed": failed, "blocked": blocked}


def _reviewing_section(items) -> list[str]:
    if not items:
        return ["Reviewing: nothing."]
    lines = [f"Reviewing — {len(items)} pull request(s) awaiting review:"]
    for task in items:
        lines.append(f"  Task {task['id']} — {task['title']}")
        lines.append(f"        pull request #{task['pr_number']}  "
                     f"{task['pr_url'] or '(no URL recorded)'}")
    return lines


def _failed_section(items) -> list[str]:
    if not items:
        return ["Failed: nothing."]
    lines = [f"Failed — {len(items)} Task(s) needing a human:"]
    for task in items:
        lines.append(f"  Task {task['id']} — {task['title']}")
        lines.append(f"        failed: {task['failure_reason'] or '(no reason recorded)'}")
        lines.append(f"        last attempt gate: {task['gate'] or '—'}")
    return lines


def _blocked_section(items) -> list[str]:
    if not items:
        return ["Blocked: nothing."]
    lines = [f"Blocked — {len(items)} queued Task(s) waiting on others:"]
    for task in items:
        lines.append(f"  Task {task['id']} — {task['title']}")
        for blocker in task["blockers"]:
            lines.append(f"        blocked by Task {blocker['id']} — "
                         f"{blocker['title']} ({blocker['state']})")
            if blocker["state"] in DEAD_BLOCKER_STATES:
                lines.append(f"          waits on a {blocker['state']} Task: unlink"
                             f" the relation, or cancel Task {task['id']}")
    return lines


def render(data) -> str:
    """The report, readable at a glance rather than complete."""
    sections = (_reviewing_section(data["reviewing"]),
                _failed_section(data["failed"]),
                _blocked_section(data["blocked"]))
    blocks = ["what needs you", ""]
    for index, section in enumerate(sections):
        if index:
            blocks.append("")
        blocks.extend(section)
    return "\n".join(blocks) + "\n"
