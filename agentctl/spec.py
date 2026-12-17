"""agentctl/spec.py — a Task's specification, its hash and its versions.

The specification is what a human approves and a Task Execution is held to:
the title, the body (the goal and the acceptance criteria with their ids), the
kind and the type, the Acceptance Command, the skills, every Stage's Workers
with their paths, and the Task it replaces when it names one. :func:`of` is its
one definition on this side and ``tomsquad_spec`` (``0055_spec_versions.sql``,
``0067_replace_and_cancel_plan.sql``) the same one in the queue; the
approval refuses a specification that is not the queue's own, so the two cannot
drift apart unnoticed.

The hash is taken here, over :func:`agentctl.evidence.canonical` — the
rendering every other hash of an Evidence Package uses — so a reader recomputes
it from the package's ``spec.json`` with nothing but ``sha256``.
"""

from __future__ import annotations

from . import evidence

# debug: exempt — reads and hashes; the approval's own event is queue.py's

#: The Task types and what each must prove (``docs/PROOFS.md``).
FEATURE, CHANGE, REFACTOR, PROTECTED = "feature", "change", "refactor", "protected"
TYPES = (FEATURE, CHANGE, REFACTOR, PROTECTED)


def of(task, plan) -> dict:
    """The specification of ``task`` with ``plan``, as ``tomsquad_spec`` builds it.

    The facts a human approves and nothing else: no state, no claim, no id of a
    Stage or a Worker. A Task that names the Task it replaces carries
    ``replaces`` too; one that names none has no such key, so its hash is the
    one it always had.
    """
    found = {"task": task["id"], "title": task.get("title"),
            "body": task.get("body"), "kind": task.get("kind"),
            "type": task.get("task_type") or FEATURE,
            "acceptance": plan["acceptance"],
            "skills": list(task.get("skills") or ()),
            "stages": [{"type": stage["type"],
                        "workers": [{"profile": worker["profile"],
                                     "paths": list(worker.get("paths") or ())}
                                    for worker in stage["workers"]]}
                       for stage in plan["stages"]]}
    if task.get("replaces") is not None:
        found["replaces"] = task["replaces"]
    return found


def protected_named(plan, patterns) -> list[str]:
    """The implementation paths of ``plan`` that a Protected Path pattern matches.

    The match is the ``protected`` gate's own (:func:`agentctl.gates.matches`),
    made on the entry as it is written — what ``stages.plan_from_intent``
    refuses for every Task that is not of type ``protected``.
    """
    from . import gates

    return sorted({path for stage in plan["stages"]
                   if stage["type"] == "implementation"
                   for worker in stage["workers"]
                   for path in worker.get("paths") or ()
                   if any(gates.matches(path, pattern) for pattern in patterns or ())})


def digest(spec: dict) -> str:
    """The sha256 of the specification's canonical text, lowercase hex."""
    return evidence.sha256(evidence.canonical(spec))


def _version(row) -> dict:
    version, sha256, approved_by, approved_at, protected = row
    return {"version": version, "sha256": sha256, "approved_by": approved_by,
            "approved_at": approved_at.isoformat() if approved_at else None,
            "protected_paths": list(protected or ())}


def versions(conn, task_id) -> list[dict]:
    """Every approval of this Task's specification, oldest first."""
    rows = conn.execute(
        "SELECT version, sha256, approved_by, approved_at, protected_paths"
        " FROM task_specs WHERE task_id = %s ORDER BY version", (task_id,)).fetchall()
    conn.commit()
    return [_version(row) for row in rows]


def state(conn, task_id, *, task=None, plan=None) -> dict:
    """Where this Task's specification stands.

    ``sha256`` is the hash of the specification the queue holds now and
    ``version`` the approval in force, or ``None`` for a draft. ``approved`` is
    true only when that approval is of exactly this specification — an approved
    Task that was changed since reads ``version`` n and ``approved`` false.
    """
    from . import queue

    task = task if task is not None else queue.task(conn, task_id)
    plan = plan if plan is not None else queue.plan(conn, task_id)
    live = digest(of(task, plan))
    history = versions(conn, task_id)
    in_force = next((entry for entry in history
                     if entry["version"] == task.get("spec_version")), None)
    approved = in_force is not None and in_force["sha256"] == live
    return {"sha256": live, "version": in_force["version"] if in_force else None,
            "approved": approved,
            "approved_by": in_force["approved_by"] if in_force else None,
            "approved_at": in_force["approved_at"] if in_force else None,
            "protected_paths": in_force["protected_paths"] if in_force else [],
            "type": task.get("task_type") or FEATURE,
            "versions": history}


def open_questions(conn, task_id) -> list[str]:
    """The Planner's questions about this Task that nobody answered yet."""
    row = conn.execute("SELECT tomsquad_open_questions(%s)", (task_id,)).fetchone()
    conn.commit()
    return list(row[0] or ())
