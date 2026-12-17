"""agentctl/history.py — the run history, queried from the events table.

The ``events`` table **is** the run history: every component writes to it
through ``agentctl.debuglog.emit`` and nothing else records the run. This
module only asks it questions — which Task executions ran, what happened in
one, how a Task got where it is, and why an attempt of it failed — so a
question about a run is answered by a query rather than by reading log files.

The correlation key is the project, the Task and the claim epoch, together
one *Task execution*; every process that takes part writes the key
it knows. ``project`` is the project's slug, as the panel's routes answer it.

**Read-only.** Every statement here is a ``SELECT``: history never writes or
changes an event row and adds no event family. Reads are committed so a
calling connection is left with no open transaction, exactly as the queue
store's own readers do.
"""

from __future__ import annotations

# debug: exempt — read-only queries

from . import spec_hint

# One execution, newest first: the project's slug, the Task, the epoch, the
# first and last event time, the event count, the components that reported,
# and the Task's current state. `created_at` is the database's own clock and
# always present, so it is the execution's time here; the emitter's own `ts`
# stays in the event's payload. Events with no Task or no epoch belong to no
# execution (a process event) and are not one.
_EXECUTIONS = """
SELECT p.slug, e.task_id, e.epoch, min(e.created_at), max(e.created_at),
       count(*), array_agg(DISTINCT e.component ORDER BY e.component), t.state
FROM events e
LEFT JOIN tasks t ON t.id = e.task_id
LEFT JOIN projects p ON p.id = e.project_id
WHERE e.task_id IS NOT NULL AND e.epoch IS NOT NULL{project}
GROUP BY p.slug, e.task_id, e.epoch, t.state
ORDER BY max(e.created_at) DESC, max(e.id) DESC
LIMIT %s
"""

_PROJECT_FILTER = "\n  AND p.slug = %s"

# One execution's events, in id order — the order they were written, which is
# the order they happened. `after_id` resumes a page where the live view left
# off. `{filters}` narrows the page to the kinds, the attempt or the failures a
# caller asked for; every value still travels as a parameter.
_EVENTS = """
SELECT e.id, e.created_at, e.component, e.kind, p.slug, e.task_id, e.epoch,
       e.attempt_id, e.payload
FROM events e
LEFT JOIN projects p ON p.id = e.project_id
WHERE e.task_id = %s AND e.epoch = %s AND e.id > %s{filters}
ORDER BY e.id
LIMIT %s
"""

_KIND_FILTER = "\n  AND e.kind = ANY(%s)"
_ATTEMPT_FILTER = "\n  AND e.attempt_id = %s"

#: How an event kind ends when it names something that went wrong. The kinds
#: are the components' own; this is the one place that says which of them a
#: reader asking "what failed?" is shown.
ERROR_SUFFIXES = ("error", "failed", "refused", "exhausted", "retrying",
                  "stalled", "lost", "abandoned", "timeout", "rejected",
                  "dropped", "cap_reached", "mismatch")

# An event of one of those kinds, a gate that did not pass, or an attempt that
# finished with any verdict but `pass`.
_ERROR_FILTER = """
  AND (e.kind ~ %s
       OR (e.kind = 'scheduler.gate' AND e.payload->>'passed' = 'false')
       OR (e.kind = 'attempt.finish' AND e.payload->>'verdict' <> 'pass'))"""
_ERROR_PATTERN = "[._](" + "|".join(ERROR_SUFFIXES) + ")$"

# Every epoch the Task has: the ones its events name, and the ones only an
# attempt row names (an execution whose events were dropped is still a fact
# of the attempts table). Oldest first.
_EPOCHS = """
SELECT epoch FROM events WHERE task_id = %s AND epoch IS NOT NULL
UNION
SELECT epoch FROM attempts WHERE task_id = %s
ORDER BY epoch
"""

# An execution's first and last event time, for the epochs that have events.
_EVENT_BOUNDS = """
SELECT epoch, min(created_at), max(created_at)
FROM events
WHERE task_id = %s AND epoch IS NOT NULL
GROUP BY epoch
"""

# An execution's attempts, in id order, with the Stage's type and the Worker's
# ordinal. The keys are exactly the ones the panel's Task view reads for
# one attempt; "skills" is the column holding the skill versions
# the attempt received, and "evidence" is the
# column every attempt already has — selected so the Task view can read
# the Failure Report's scan flags out of it.
_ATTEMPTS = """
SELECT a.id, s.type, w.ordinal, a.attempt_no, a.outcome, a.reason,
       a.tests_total, a.tests_failed, a.tests_errors, a.tokens_in, a.tokens_out,
       a.model_id, a.started_at, a.finished_at, a.duration_ms, a.failure_report,
       a.epoch, a.skills, a.evidence
FROM attempts a
LEFT JOIN task_stages s ON s.id = a.stage_id
LEFT JOIN task_workers w ON w.id = a.worker_id
WHERE a.task_id = %s
ORDER BY a.id
"""

# The Task's own transitions, as the queue emits them (kind `task.transition`,
# a payload of from/to/reason). A human's action is a different kind and
# carries no epoch, so it belongs to no execution.
_TRANSITIONS = """
SELECT created_at, epoch, payload
FROM events
WHERE task_id = %s AND kind = 'task.transition'
ORDER BY id
"""

_TASK = "SELECT state, claim_epoch FROM tasks WHERE id = %s"

# The two states in which a Task's current epoch is still running.
_LIVE_STATES = ("claimed", "building")


def executions(conn, *, project=None, limit=50) -> list[dict]:
    """The Task executions, newest first, at most ``limit`` of them.

    Each is ``{"project", "task", "epoch", "first_ts", "last_ts", "events",
    "components", "state"}``: the project's slug, the Task, the claim epoch,
    the first and last event time, the event count, the components that
    reported and the Task's current state. ``project`` names one slug to
    narrow it to.
    """
    sql = _EXECUTIONS.format(project=_PROJECT_FILTER if project is not None else "")
    params = (project, limit) if project is not None else (limit,)
    rows = [
        {"project": slug, "task": task, "epoch": epoch, "first_ts": first,
         "last_ts": last, "events": count,
         "components": list(components or []), "state": state}
        for slug, task, epoch, first, last, count, components, state
        in conn.execute(sql, params).fetchall()
    ]
    conn.commit()
    return rows


def events_for(conn, task, epoch, *, after_id=0, limit=1000, kinds=(),
               attempt=None, errors=False) -> list[dict]:
    """One execution's events, in id order, after ``after_id`` and at most
    ``limit`` of them.

    Each is ``{"id", "ts", "component", "kind", "project", "task", "epoch",
    "attempt", "fields"}``: ``ts`` is the row's own time and ``fields`` the
    event's payload, so a caller can render the line the debug sink carries.

    ``kinds`` keeps only those kinds, ``attempt`` only one attempt's events,
    and ``errors`` only what went wrong (:data:`ERROR_SUFFIXES`, a refused
    gate, an attempt that did not pass). The filters combine, and a page of
    any of them resumes after its last id like an unfiltered one.
    """
    filters, extra = "", []
    if kinds:
        filters += _KIND_FILTER
        extra.append(list(kinds))
    if attempt is not None:
        filters += _ATTEMPT_FILTER
        extra.append(attempt)
    if errors:
        filters += _ERROR_FILTER
        extra.append(_ERROR_PATTERN)
    rows = [
        {"id": event_id, "ts": created_at, "component": component, "kind": kind,
         "project": slug, "task": task_id, "epoch": event_epoch,
         "attempt": attempt_id, "fields": payload or {}}
        for event_id, created_at, component, kind, slug, task_id, event_epoch,
        attempt_id, payload
        in conn.execute(_EVENTS.format(filters=filters),
                        (task, epoch, after_id, *extra, limit)).fetchall()
    ]
    conn.commit()
    return rows


def timeline(conn, task) -> list[dict]:
    """Every execution of one Task, oldest epoch first.

    Each is ``{"epoch", "started_at", "finished_at", "attempts",
    "transitions"}``: the execution's attempts in id order with the columns
    the panel's Task view reads — plus ``evidence``, selected so
    the Task view can read an attempt's Failure-Report flags from it — and its ``task.transition`` events as
    ``{"ts", "from", "to", "actor"}``. ``started_at`` is the earliest of the
    execution's times and ``finished_at`` the latest — ``None`` for the
    Task's current epoch while it is claimed or building, because that
    execution has not finished.
    """
    task_row = conn.execute(_TASK, (task,)).fetchone()
    state = None if task_row is None else task_row[0]
    current_epoch = None if task_row is None else task_row[1]

    epochs = [row[0] for row in conn.execute(_EPOCHS, (task, task)).fetchall()]
    attempts: dict[int, list[dict]] = {}
    for row in conn.execute(_ATTEMPTS, (task,)).fetchall():
        attempt = {
            "id": row[0], "stage": row[1], "worker": row[2], "attempt_no": row[3],
            "outcome": row[4], "reason": row[5], "tests_total": row[6],
            "tests_failed": row[7], "tests_errors": row[8], "tokens_in": row[9],
            "tokens_out": row[10], "model_id": row[11], "started_at": row[12],
            "finished_at": row[13], "duration_ms": row[14], "failure_report": row[15],
            "skills": list(row[17] or []),  # the skill versions
            "evidence": row[18] or {},      # the flags the view reads
        }
        attempts.setdefault(row[16], []).append(attempt)

    transitions: dict[int, list[dict]] = {}
    for created_at, epoch, payload in conn.execute(_TRANSITIONS, (task,)).fetchall():
        payload = payload or {}
        transitions.setdefault(epoch, []).append(
            {"ts": created_at, "from": payload.get("from"), "to": payload.get("to"),
             "actor": payload.get("actor")})

    bounds = {row[0]: (row[1], row[2])
              for row in conn.execute(_EVENT_BOUNDS, (task,)).fetchall()}
    conn.commit()

    history: list[dict] = []
    for epoch in epochs:
        epoch_attempts = attempts.get(epoch, [])
        times = [time for time in (bounds.get(epoch) or ()) if time is not None]
        times += [attempt["started_at"] for attempt in epoch_attempts
                  if attempt["started_at"] is not None]
        times += [attempt["finished_at"] for attempt in epoch_attempts
                  if attempt["finished_at"] is not None]
        live = epoch == current_epoch and state in _LIVE_STATES
        history.append({
            "epoch": epoch,
            "started_at": min(times) if times else None,
            "finished_at": None if live else (max(times) if times else None),
            "attempts": epoch_attempts,
            "transitions": transitions.get(epoch, []),
        })
    return history


# --- why an attempt failed ---------------------------------------------------------

#: How many of the Worker's last tool calls, and how many lines of the end of
#: the attempt's recorded output, the answer carries.
WHY_ACTIONS = 3
WHY_TAIL_LINES = 40

_WHY_TASK = ("SELECT id, state, failure_reason, specification_hint, claim_epoch"
             " FROM tasks WHERE id = %s")

# One attempt of a Task with everything the answer names: where it ran, how it
# ended, what it spent and what it left. `{which}` is either the attempt asked
# for or the Task's failed attempts, newest first.
_WHY_ATTEMPT = """
SELECT a.id, a.epoch, s.type, w.ordinal, w.profile, a.attempt_no, a.outcome,
       a.reason, a.tokens_in, a.tokens_out, a.turns, a.model_id, a.model_usage,
       a.failure_report, a.evidence, a.exit_code, a.tests_total, a.tests_failed,
       a.tests_errors, a.started_at, a.finished_at
FROM attempts a
LEFT JOIN task_stages s ON s.id = a.stage_id
LEFT JOIN task_workers w ON w.id = a.worker_id
WHERE a.task_id = %s AND {which}
ORDER BY a.id DESC
LIMIT 1
"""
_WHY_NAMED = "a.id = %s"
_WHY_LAST_FAILED = "a.outcome IN ('fail', 'infra_error')"

# The events one attempt wrote that the answer is read from, in id order.
_WHY_EVENTS = """
SELECT e.kind, e.payload
FROM events e
WHERE e.task_id = %s AND e.attempt_id = %s
  AND e.kind = ANY(%s)
ORDER BY e.id
"""
_WHY_KINDS = ["tool.call", "tool.result", "tool.refused", "model.response",
              "model.error", "scheduler.gate"]


def why_failed(conn, task, *, attempt=None) -> dict | None:
    """Why one attempt of a Task failed, in one answer; ``None`` for no Task.

    ``attempt`` names the attempt; without it the Task's newest failed attempt
    is read, and a Task that has none — or an id that is not this Task's —
    answers ``"attempt": None``. Otherwise:

    - ``gate`` and ``detail`` — the attempt's own reason, split where the
      Scheduler joined them;
    - ``endpoint`` — the status, the body and the request's shape when a model
      endpoint answered an error (the attempt's evidence, else its
      ``model.error`` event), or ``None``;
    - ``gates`` — every gate that refused this attempt;
    - ``last_actions`` — the Worker's last :data:`WHY_ACTIONS` tool calls,
      oldest first, each with the size and the blob path of its result;
    - ``output_tail`` — the last :data:`WHY_TAIL_LINES` lines of the output its
      Failure Report recorded;
    - ``tokens`` — what the row says it spent, beside the sum of its
      ``model.response`` events, so a row that disagrees with them shows.

    Whatever the attempt, ``specification_hint`` is the hint "possible
    Specification problem" the failure that ended the Task carried (the Task's
    own column, read through ``spec_hint.current``), or None — a possibility,
    worded as one.
    """
    row = conn.execute(_WHY_TASK, (task,)).fetchone()
    if row is None:
        conn.commit()
        return None
    answer = {"task": {"id": row[0], "state": row[1], "failure_reason": row[2]},
              # The hint "possible Specification problem" the failure that
              # ended the Task carried, with what it rests on, or None — never
              # one an earlier execution left.
              "specification_hint": spec_hint.current(row[3], state=row[1],
                                                      claim_epoch=row[4]),
              "attempt": None}
    which, params = ((_WHY_NAMED, (task, attempt)) if attempt is not None
                     else (_WHY_LAST_FAILED, (task,)))
    found = conn.execute(_WHY_ATTEMPT.format(which=which), params).fetchone()
    if found is None:
        conn.commit()
        return answer
    (attempt_id, epoch, stage, worker, profile, attempt_no, outcome, reason,
     tokens_in, tokens_out, turns, model_id, usage, report, evidence, exit_code,
     tests_total, tests_failed, tests_errors, started, finished) = found
    events = conn.execute(_WHY_EVENTS, (task, attempt_id, _WHY_KINDS)).fetchall()
    conn.commit()

    gate, _, detail = (reason or "").partition(": ")
    actions, gates, endpoint = [], [], (evidence or {}).get("endpoint")
    answered = events_in = events_out = 0
    for kind, payload in events:
        payload = payload or {}
        if "blob_written" in payload and kind in ("tool.call", "tool.result"):
            # The record of a blob, written under the event's own kind: it is
            # not a second call, and of a result it adds only where the text is.
            if (kind == "tool.result" and payload.get("name") == "result"
                    and actions and payload.get("blob_path")):
                actions[-1]["result_blob"] = payload["blob_path"]
            continue
        if kind == "tool.call":
            actions.append({"turn": payload.get("turn"), "tool": payload.get("tool"),
                            "target": payload.get("target"), "result_bytes": None,
                            "result_blob": None, "refused": False})
        elif kind in ("tool.result", "tool.refused") and actions:
            last = actions[-1]
            last["refused"] = kind == "tool.refused"
            if payload.get("result_bytes") is not None:
                last["result_bytes"] = payload.get("result_bytes")
        elif kind == "model.response" and "tokens_in" in payload:
            answered += 1
            events_in += int(payload.get("tokens_in") or 0)
            events_out += int(payload.get("tokens_out") or 0)
        elif kind == "model.error" and endpoint is None \
                and payload.get("status") is not None:
            endpoint = {"status": payload.get("status"),
                        "body": payload.get("body") or "",
                        "shape": payload.get("request") or {}}
        elif kind == "scheduler.gate" and payload.get("passed") is False:
            gates.append({"gate": payload.get("gate"),
                          "detail": payload.get("detail")})

    _, _, output = (report or "").partition("output:\n")
    answer.update({
        "attempt": {"id": attempt_id, "epoch": epoch, "stage": stage,
                    "worker": worker, "profile": profile,
                    "attempt_no": attempt_no, "outcome": outcome,
                    "reason": reason, "model_id": model_id,
                    "model_usage": usage or {}, "exit_code": exit_code,
                    "tests_total": tests_total, "tests_failed": tests_failed,
                    "tests_errors": tests_errors, "started_at": started,
                    "finished_at": finished},
        "gate": gate, "detail": detail,
        "endpoint": endpoint,
        "gates": gates,
        "last_actions": actions[-WHY_ACTIONS:],
        "output_tail": "\n".join(output.splitlines()[-WHY_TAIL_LINES:]),
        "tokens": {"tokens_in": tokens_in or 0, "tokens_out": tokens_out or 0,
                   "turns": turns or 0, "requests_answered": answered,
                   "events_tokens_in": events_in, "events_tokens_out": events_out},
    })
    return answer
