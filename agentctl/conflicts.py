"""agentctl/conflicts.py — open Tasks that change the same file.

Every Task ends in one pull request against the default branch, and a Task
starts from that branch as it is when it is claimed. Two Tasks that are open at
the same time and own the same implementation path therefore end in two pull
requests that cannot both merge cleanly, and a requeue does not lift a pull
request onto the new default branch. This module finds such pairs where a Task
is filed and where one is shown.

It **warns and decides nothing**: no Task is refused, no gate reads it, and no
state follows from it. The comparison is the path gate's own —
:func:`agentctl.gates.matches`, asked in both directions, because either side
may name a directory or a pattern. An *open* Task is one that is neither
``done`` nor ``cancelled``: its change is not on the default branch yet and
still may get there. Two Tasks a Blocking Relation orders, directly or through
a chain, are no conflict — the blocked one is not workable until the other is
merged.

Read-only: every statement here is a ``SELECT``.
"""

# debug: exempt — read-only queries and a pure comparison; the tools that call it emit

from __future__ import annotations

from . import gates

#: The states in which a Task's change can no longer collide: it is on the
#: default branch, or it never will be.
CLOSED_STATES = ("done", "cancelled")

#: What the filing tools' descriptions say about it, in one sentence.
TOOL_NOTE = (" An `impl_paths` overlap with a Task that is not merged yet is"
             " answered as a warning naming that Task: block on it.")

# Every open Task of one project with the paths its implementation Workers own,
# in id order.
_OPEN = """
SELECT t.id, t.title, t.state, w.paths
FROM tasks t
LEFT JOIN task_stages s ON s.task_id = t.id AND s.type = 'implementation'
LEFT JOIN task_workers w ON w.stage_id = s.id
WHERE t.project_id = %s AND t.state <> ALL(%s)
ORDER BY t.id, s.ordinal, w.ordinal
"""

_LINKS = """
SELECT d.blocker_id, d.blocked_id
FROM task_dependencies d
JOIN tasks t ON t.id = d.blocked_id
WHERE t.project_id = %s
"""

_TASK = "SELECT project_id, state FROM tasks WHERE id = %s"


def overlap(paths, other_paths) -> list[tuple[str, str]]:
    """The pairs ``(mine, theirs)`` that can name the same file.

    One matches the other as the path gate would match it — an equal path, a
    path under a directory, a path a pattern covers — in either direction.
    """
    found = []
    for mine in paths or ():
        for theirs in other_paths or ():
            if gates.matches(mine, theirs) or gates.matches(theirs, mine):
                found.append((mine, theirs))
    return found


def impl_paths(plan) -> list[str]:
    """The paths a plan's implementation Workers own, in plan order."""
    return [path for stage in plan or () if stage.get("type") == "implementation"
            for worker in stage.get("workers") or ()
            for path in worker.get("paths") or ()]


def open_tasks(conn, project_id) -> list[dict]:
    """The project's open Tasks: ``{"id", "title", "state", "impl_paths"}``."""
    tasks: dict[int, dict] = {}
    for task_id, title, state, paths in conn.execute(
            _OPEN, (project_id, list(CLOSED_STATES))).fetchall():
        entry = tasks.setdefault(task_id, {"id": task_id, "title": title,
                                           "state": state, "impl_paths": []})
        entry["impl_paths"].extend(paths or [])
    return list(tasks.values())


def _ordered_with(conn, project_id, task_id) -> set:
    """Every Task a chain of Blocking Relations orders before or after this one."""
    after: dict[int, set] = {}
    before: dict[int, set] = {}
    for blocker, blocked in conn.execute(_LINKS, (project_id,)).fetchall():
        after.setdefault(blocker, set()).add(blocked)
        before.setdefault(blocked, set()).add(blocker)
    found: set = set()
    for edges in (after, before):
        stack = [task_id]
        while stack:
            for other in edges.get(stack.pop(), ()):
                if other not in found:
                    found.add(other)
                    stack.append(other)
    return found


def _warning(task: dict, mine: str, theirs: str) -> dict:
    where = mine if mine == theirs else f"{mine} (its `impl_paths`: {theirs})"
    return {
        "task": task["id"], "title": task["title"], "state": task["state"],
        "path": mine, "their_path": theirs,
        "message": (
            f"`impl_paths`: {where} is also changed by open Task #{task['id']}"
            f" \"{task['title']}\" ({task['state']}), whose pull request is not"
            f" merged — the two pull requests would conflict. To avoid it,"
            f" block this Task on #{task['id']} (`link_blocking`), so it starts"
            f" from the merged result."),
    }


def for_paths(conn, project_id, paths, *, exclude=()) -> list[dict]:
    """A warning for every open Task of the project that overlaps ``paths``.

    One per Task — its first overlapping pair names it — in id order.
    ``exclude`` is the Tasks not to compare with: the Task itself, and the ones
    a Blocking Relation already orders it with.
    """
    skipped = set(exclude)
    warnings = []
    for task in open_tasks(conn, project_id):
        if task["id"] in skipped:
            continue
        pairs = overlap(paths, task["impl_paths"])
        if pairs:
            warnings.append(_warning(task, *pairs[0]))
    return warnings


def for_task(conn, task_id) -> list[dict]:
    """The open Tasks one open Task collides with, as the panel shows them.

    Empty for a Task nobody filed and for one that is done or cancelled.
    """
    row = conn.execute(_TASK, (task_id,)).fetchone()
    if row is None or row[1] in CLOSED_STATES:
        return []
    project_id = row[0]
    own = next((task["impl_paths"] for task in open_tasks(conn, project_id)
                if task["id"] == task_id), [])
    return for_paths(conn, project_id, own,
                     exclude={task_id, *_ordered_with(conn, project_id, task_id)})


def pairs(conn, project_id) -> list[dict]:
    """Every two open Tasks of the project that collide, each pair once.

    ``{"tasks": [lower id, higher id], "titles", "states", "path",
    "their_path"}``, in id order. Two Tasks a Blocking Relation orders are no
    pair: the blocked one starts from the merged result of the other.
    """
    tasks = open_tasks(conn, project_id)
    found = []
    for index, first in enumerate(tasks):
        ordered = None
        for second in tasks[index + 1:]:
            overlapping = overlap(first["impl_paths"], second["impl_paths"])
            if not overlapping:
                continue
            if ordered is None:
                ordered = _ordered_with(conn, project_id, first["id"])
            if second["id"] in ordered:
                continue
            found.append({"tasks": [first["id"], second["id"]],
                          "titles": [first["title"], second["title"]],
                          "states": [first["state"], second["state"]],
                          "path": overlapping[0][0],
                          "their_path": overlapping[0][1]})
    return sorted(found, key=lambda pair: pair["tasks"])


def colliding(conn, project_id) -> dict:
    """``{task id: how many open Tasks it collides with}`` for one project."""
    counted: dict = {}
    for pair in pairs(conn, project_id):
        for task_id in pair["tasks"]:
            counted[task_id] = counted.get(task_id, 0) + 1
    return counted
