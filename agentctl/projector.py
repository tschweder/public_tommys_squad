"""agentctl/projector.py — the Forgejo projection.

Issues are a projection of the queue, so a human can browse a board in Forgejo.
The projector here is their **only writer**, and it can only write: it renders
the issue each Task deserves — the title, the body with the queue's own facts,
exactly one ``state/<state>`` label, and the closed flag of a terminal Task —
and reconciles it with what it last wrote, keyed by
``projection_state.last_written_hash``. A pass with an unchanged queue writes
nothing; a pass with its rows gone writes everything again, because the queue
alone is enough to render the desired issue.

Nothing reads an issue — not this module, not the client, not the panel. A
projection that is ever read becomes a second authority, and the two will
disagree. The only Forgejo read that decides anything is a pull
request's own state, and that belongs to the Scheduler, not here.

The projector writes issues and ``projection_state``, and nothing else. It runs
no thread of its own: the supervisor starts exactly one of these as a thread of the
builder, alongside the reaper and the reconciler.
"""

from __future__ import annotations

import hashlib
import json
import time

from . import debuglog
from .forgejo import ApiError

COMPONENT = "projector"

# One pass every this many seconds; the supervisor runs ``run(stop)`` as a thread.
INTERVAL_S = 10.0

# The closing line of every body: what this issue is, said in the issue itself.
NOTE = "This issue is a projection of the queue. Editing it changes nothing."

# The states whose Task is finished, and whose issue is therefore closed.
CLOSED_STATES = ("done", "cancelled")

# What the writer does with a desired issue, as a number the hash carries. An
# issue is right when it was written from the same facts *by the same writer*:
# raising this makes every recorded hash differ once, so the next pass rewrites
# every issue. 2: an edit replaces the issue's labels through the forge's labels
# route — the writer before it sent them in the issue edit, which the forge
# drops, so every issue it edited still carries the label it was created with.
WRITER_VERSION = 2


# ---------------------------------------------------------------------------
# The desired issue — pure functions, so the hash is reproducible
# ---------------------------------------------------------------------------


def label_name(state: str) -> str:
    """The one label a Task's issue carries: ``state/<state>``."""
    return f"state/{state}"


def render_body(task: dict) -> str:
    """The body of a Task's desired issue: the queue's facts, as plain text."""
    lines = [f"State: {task['state']}", f"Priority: {task['priority']}", "", "Stages:"]
    stages = task.get("stages") or []
    if not stages:
        lines.append("—")
    for ordinal, stage in enumerate(stages, 1):
        lines.append(f"{ordinal}. {stage['type']}")
        for worker in stage.get("workers") or []:
            paths = ", ".join(worker.get("paths") or [])
            lines.append(f"   - {worker['profile']}" + (f": {paths}" if paths else ""))
    lines.append("")
    lines.append("Blockers:")
    blockers = task.get("blockers") or []
    if not blockers:
        lines.append("—")
    for blocker in blockers:
        lines.append(f"- Task {blocker['id']} — {blocker['title']} ({blocker['state']})")
    lines.append("")
    lines.append(f"Pull request: {task.get('pr_url') or '—'}")
    lines.append(f"Failure reason: {task.get('failure_reason') or '—'}")
    lines.append("")
    lines.append(NOTE)
    return "\n".join(lines) + "\n"


def desired_issue(task: dict) -> dict:
    """The issue the queue wants for one Task: title, body, label and closed."""
    return {
        "title": f"Task {task['id']} — {task['title']}",
        "body": render_body(task),
        "label": label_name(task["state"]),
        "closed": task["state"] in CLOSED_STATES,
    }


def issue_hash(desired: dict) -> str:
    """The desired issue's sha256 — the projection's idempotence key.

    It covers the writer's version beside the issue, so a change to how an
    issue is written is a change every issue is written again for.
    """
    canonical = json.dumps({"issue": desired, "writer": WRITER_VERSION},
                           ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Reading the queue (never Forgejo)
# ---------------------------------------------------------------------------


def _projects(conn) -> list[dict]:
    rows = conn.execute("SELECT id, slug, owner, repo FROM projects ORDER BY id").fetchall()
    return [{"id": row[0], "slug": row[1], "owner": row[2], "repo": row[3]} for row in rows]


def _stages(conn, task_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT s.id, s.type, w.profile, w.paths FROM task_stages s"
        " LEFT JOIN task_workers w ON w.stage_id = s.id"
        " WHERE s.task_id = %s ORDER BY s.ordinal, w.ordinal",
        (task_id,),
    ).fetchall()
    stages: list[dict] = []
    seen: dict[int, dict] = {}
    for stage_id, stage_type, profile, paths in rows:
        stage = seen.get(stage_id)
        if stage is None:
            stage = {"type": stage_type, "workers": []}
            seen[stage_id] = stage
            stages.append(stage)
        if profile is not None:
            stage["workers"].append({"profile": profile, "paths": list(paths or ())})
    return stages


def _blockers(conn, task_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT b.id, b.title, b.state FROM task_dependencies d"
        " JOIN tasks b ON b.id = d.blocker_id WHERE d.blocked_id = %s ORDER BY b.id",
        (task_id,),
    ).fetchall()
    return [{"id": row[0], "title": row[1], "state": row[2]} for row in rows]


def _tasks(conn, project_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT id, title, state, priority, pr_url, failure_reason FROM tasks"
        " WHERE project_id = %s ORDER BY id",
        (project_id,),
    ).fetchall()
    tasks: list[dict] = []
    for row in rows:
        task = {"id": row[0], "title": row[1], "state": row[2], "priority": row[3],
                "pr_url": row[4], "failure_reason": row[5]}
        task["stages"] = _stages(conn, task["id"])
        task["blockers"] = _blockers(conn, task["id"])
        tasks.append(task)
    return tasks


def _labels(tasks: list[dict]) -> list[str]:
    """Every state label the project's Tasks need, in a stable order."""
    return sorted({label_name(task["state"]) for task in tasks})


# ---------------------------------------------------------------------------
# The projector
# ---------------------------------------------------------------------------


class Projector:
    """The one writer of issues: one idempotent, restartable pass at a time.

    ``conn_factory`` yields a fresh connection per pass (the builder's role),
    and ``forge`` is the bot's ``ForgejoClient`` — the only Forgejo surface
    this module touches, and only through its write methods.
    """

    def __init__(self, conn_factory, forge):
        self.conn_factory = conn_factory
        self.forge = forge

    def run_once(self) -> int:
        """One pass over every project and every Task; the number of writes.

        A Forgejo error on one Task emits ``projector.error`` and moves on
        without touching that Task's row, so the next pass retries it.
        """
        started = time.monotonic()
        conn = self.conn_factory()
        writes = 0
        try:
            for project in _projects(conn):
                tasks = _tasks(conn, project["id"])
                if not tasks:
                    continue
                try:
                    labels = self.forge.ensure_labels(project["owner"], project["repo"],
                                                      _labels(tasks))
                except ApiError as error:
                    for task in tasks:
                        debuglog.emit(COMPONENT, "projector.error", project=project["id"],
                                      task=task["id"], error=str(error))
                    continue
                for task in tasks:
                    try:
                        writes += self._write(conn, project, task, labels)
                    except (ApiError, KeyError) as error:
                        debuglog.emit(COMPONENT, "projector.error", project=project["id"],
                                      task=task["id"], error=str(error))
            conn.commit()
        finally:
            conn.close()
        debuglog.emit(COMPONENT, "projector.pass", writes=writes,
                      duration_ms=int((time.monotonic() - started) * 1000))
        return writes

    def run(self, stop) -> None:
        """One pass every ``INTERVAL_S`` until ``stop`` is set (the supervisor runs it)."""
        while True:
            self.run_once()
            if stop.wait(INTERVAL_S):
                return

    def _write(self, conn, project: dict, task: dict, labels: dict) -> int:
        """Reconcile one Task's issue with the queue; 0 when it is already right.

        No row means create; a different hash means edit; the same hash means
        nothing. Each write is committed beside its row, so a failure
        on the next Task cannot lose the ones already projected.
        """
        desired = desired_issue(task)
        digest = issue_hash(desired)
        owner, repo = project["owner"], project["repo"]
        label_id = labels[desired["label"]]
        row = conn.execute(
            "SELECT issue_number, last_written_hash FROM projection_state WHERE task_id = %s",
            (task["id"],),
        ).fetchone()
        if row is None or row[0] is None:
            number = self.forge.create_issue(owner, repo, desired["title"], desired["body"],
                                             [label_id])
            if desired["closed"]:
                # create_issue opens the issue; a Task that is already terminal
                # is closed in the same pass, so the issue is the desired one.
                self.forge.edit_issue(owner, repo, number, title=desired["title"],
                                      body=desired["body"], label_ids=[label_id], closed=True)
            conn.execute(
                "INSERT INTO projection_state (task_id, issue_number, last_written_hash,"
                " updated_at) VALUES (%s, %s, %s, now())"
                " ON CONFLICT (task_id) DO UPDATE SET issue_number = EXCLUDED.issue_number,"
                " last_written_hash = EXCLUDED.last_written_hash, updated_at = now()",
                (task["id"], number, digest),
            )
            kind = "projector.created"
        elif row[1] != digest:
            number = row[0]
            self.forge.edit_issue(owner, repo, number, title=desired["title"],
                                  body=desired["body"], label_ids=[label_id],
                                  closed=desired["closed"])
            conn.execute(
                "UPDATE projection_state SET last_written_hash = %s, updated_at = now()"
                " WHERE task_id = %s",
                (digest, task["id"]),
            )
            kind = "projector.updated"
        else:
            return 0
        conn.commit()
        debuglog.emit(COMPONENT, kind, project=project["id"], task=task["id"], issue=number)
        return 1
