"""watch.py — the watcher: it says when something waits for the owner.

The owner of an order-driven run acts only where a decision is needed, and
most of a run is waiting. The watcher does that waiting for one plan. It
reads the queue and the Planner's session and returns as soon as something
waits for the owner, naming each thing in one line:

- the Planner asked a question, or its turn ended and nobody answered;
- drafts wait for the go (never while the Planner's turn is still running);
- a pull request waits for its merge, its blockers merged before it;
- a Task failed or needs a rebase (one the owner already handed to the
  Planner is not named again);
- a Task waits on a blocker that is cancelled or failed and will never start;
- every Task of the plan is done or cancelled;
- the money guard stopped the step;
- or the time given to the watcher is up.

When it starts, and after every Task that reached an end — a pull request, a
failure, a merge, a cancel — it has the money guard read the providers'
figures, which is where "the sum is checked after every Task" happens. The
reading at the start covers a Task that ended while nobody watched.

Watching is no owner action and writes no line to the Action Log.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable

#: A Task that left the builder's hands, one way or the other.
ENDED = ("reviewing", "needs_rebase", "failed", "done", "cancelled")
#: The notice with which TPH carries a turn on; it does not end the turn.
_CONTINUED = "the deadline ended this turn in the middle of its tool work"

TASKS = (
    "SELECT t.id, t.title, t.state, t.pr_number, t.failure_reason,"
    " (SELECT count(*) FROM task_dependencies d JOIN tasks b ON b.id = d.blocker_id"
    "   WHERE d.blocked_id = t.id AND b.state <> 'done'),"
    " (SELECT count(*) FROM task_dependencies d JOIN tasks b ON b.id = d.blocker_id"
    "   WHERE d.blocked_id = t.id AND b.state IN ('cancelled', 'failed')),"
    " t.spec_version IS NOT NULL"
    " FROM tasks t WHERE t.planner_session = ANY(%s) ORDER BY t.id")


def tasks_of(conn, sessions) -> list[dict]:
    """The plan's Tasks as the watcher needs them, from the queue."""
    if not sessions:
        return []
    rows = conn.execute(TASKS, (list(sessions),)).fetchall()
    conn.commit()
    return [{"id": row[0], "title": row[1], "state": row[2], "pr_number": row[3],
             "failure_reason": row[4] or "", "blockers_open": row[5],
             "blockers_dead": row[6], "approved": bool(row[7])} for row in rows]


def turn_state(events) -> dict:
    """Whether the Planner's turn has ended, from its session's events.

    A turn has ended when the session's last event is the Planner's own last
    word: a question, an error, a reply that called no tool, or a notice that
    ends the turn. ``replied`` says whether the owner has answered that word;
    the reader that knows the Action Log may correct it, because a go or a
    merge answers the Planner too.
    """
    if not events:
        return {"ended": False, "question": None, "last_seq": 0, "replied": True}
    last = events[-1]
    kind, payload = last.get("kind"), last.get("payload") or {}
    question = payload.get("id") if kind == "question" else None
    ended = (kind in ("question", "error", "assistant")
             or (kind == "notice"
                 and not str(payload.get("content") or "").startswith(_CONTINUED)))
    return {"ended": ended, "question": question, "last_seq": last.get("seq") or 0,
            "replied": not ended}


def waiting(tasks, turn: dict) -> list[dict]:
    """Everything that waits for the owner, one entry each."""
    found: list[dict] = []
    if turn.get("ended") and not turn.get("replied"):
        if turn.get("question"):
            found.append({"what": "answer",
                          "say": f"the Planner asked a question ({turn['question']}):"
                                 f" answer it"})
        else:
            found.append({"what": "reply",
                          "say": f"the Planner's turn has ended (session event"
                                 f" {turn.get('last_seq')}): read it and answer"})
    for task in tasks:
        state, name = task["state"], f"Task {task['id']} ({task['title']})"
        if state == "reviewing" and task.get("pr_number") and not task["blockers_open"]:
            found.append({"what": "merge", "task": task["id"],
                          "pull": task["pr_number"],
                          "say": f"{name}: pull request #{task['pr_number']} waits"
                                 f" for its merge"})
        elif state in ("failed", "needs_rebase") and not task.get("handed_over"):
            reason = task.get("failure_reason") or state
            found.append({"what": "failed", "task": task["id"],
                          "say": f"{name} is {state}: {reason}"})
        elif state == "parked" and not task["approved"] and turn.get("ended"):
            found.append({"what": "go", "task": task["id"],
                          "say": f"{name} is a draft that waits for the go"})
        elif state in ("parked", "queued") and task["blockers_dead"]:
            found.append({"what": "stalled", "task": task["id"],
                          "say": f"{name} waits on a blocker that is cancelled or"
                                 f" failed: it never starts by itself"})
    if tasks and not found and all(task["state"] in ("done", "cancelled")
                                   for task in tasks):
        found.append({"what": "complete",
                      "say": "every Task of the plan is done or cancelled"})
    return found


@dataclass
class Deps:
    """``read()`` answers ``(tasks, turn)`` for the plan; ``check(when, …)``
    is the money guard's reading."""

    read: Callable[[], tuple]
    check: Callable[..., dict]
    clock: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    say: Callable[[str], None] = field(default=lambda text: print(text, flush=True))


def watch(deps: Deps, *, project: str, wave: int, max_seconds: float,
          poll: float = 20.0) -> list[dict]:
    """Wait until something waits for the owner; what waits.

    A reply of the Planner is believed only when the session has not moved for
    one poll: the events of a tool call land a moment after the reply that
    makes them.
    """
    deadline = deps.clock() + max_seconds
    states: dict | None = None
    seen_line, last_seq = None, None
    while True:
        tasks, turn = deps.read()
        line = " ".join(f"{task['id']}:{task['state']}" for task in tasks)
        if line != seen_line:
            deps.say(time.strftime("%H:%M:%S", time.gmtime(deps.clock()))
                     + " " + (line or "no Task yet"))
            seen_line = line
        now = {task["id"]: task["state"] for task in tasks}
        readings = [("watch-start", None)] if states is None else [
            ("after-task", task_id) for task_id, state in now.items()
            if state in ENDED and states.get(task_id) != state]
        for when, task_id in readings:
            status = deps.check(when, project=project, wave=wave, task=task_id)
            if status.get("stopped"):
                return [{"what": "guard", "say": status.get("reason") or
                         "the Money Guard stopped the step"}]
        states = now
        settled = dict(turn)
        if turn.get("ended") and not turn.get("question") and last_seq != turn.get(
                "last_seq"):
            settled["ended"] = False
        last_seq = turn.get("last_seq")
        found = waiting(tasks, settled)
        if found:
            return found
        if deps.clock() >= deadline:
            return [{"what": "time", "say": f"nothing waited for the owner within"
                                            f" {max_seconds:g} s"}]
        deps.sleep(poll)
