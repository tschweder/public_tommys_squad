"""agentctl/metrics.py — per-Task metrics, read from the queue's own columns.

"How did the last fifty Tasks go?" is one of the questions that decide whether
the squad is worth running. The facts already exist as columns on
``tasks`` and ``attempts``, written as the work happened, so the
answer here is a query — never a log parse.

**Read-only, and columns only.** Every statement is a ``SELECT`` over ``tasks``,
``attempts``, ``task_stages`` and ``projects``; nothing here reads the ``events``
table, opens a file, or looks at a blob or a model's text. What an attempt's
reason names is the gate its own row recorded as ``"<gate>: <detail>"``
— a column value, not a log line. Reads are committed so a calling
connection is left with no open transaction, exactly as ``agentctl/history.py``
and the queue's readers do.

One row is one Task that reached ``reviewing``, ``done``, ``failed`` or
``cancelled`` — the states in which the question about how it went has an
answer.

A failed Task has a class, the budget the last failed attempt of the
execution that ended it spent — a model failure or an infrastructure failure —
or none, when that execution has no failed attempt (the lease reaper failed it
before one); :func:`failures` counts the failed Tasks by it, the three together
being every failed Task. Beside them it counts the failed Tasks whose failure
carried the hint "possible Specification problem" (``agentctl/spec_hint.py``) as
their own group; such a Task keeps its class and is counted there too, because
the hint is a possibility and not a class. The rows carry exactly the keys the panel's Metrics view reads;
``cost`` and ``unpriced`` join them, and ``models`` names every model
an attempt's own ``model_usage`` recorded, falling back to the
``model_id`` of a row that has none.

The Planner is measured the same way, and from the rows and events that
already exist: :func:`planner_metrics` answers **sessions**, the **Tasks** a
session filed, the tool **refusals** the tool functions emitted
(``planner.tool_refused``), the Tasks the Planner **withdrew**, the ones the
human **cancelled** and **edited** before release, the Planner-filed Tasks that
went **green on their first implementation attempt**, the **reads** and
**probes** the Planner asked for, and the **tokens** each session spent. Each
block names the source of every figure it carries — ``sources`` — so a number
in the panel can always be traced to the table or the event it came from, and
none of them is read out of a model's text, a log or a blob.

Two readings are worth stating where they are made, because the queue records
both acts the same way (the transition table writes ``cancelled`` for the
Planner's own withdrawal and for the human's cancel): a withdrawal is a filed
Task in ``cancelled`` that an ``mcp.task_withdrawn`` event names, and a
cancellation before release is a filed Task in ``cancelled`` that no such event
names. A Task filed before the withdrawal existed has no such event and reads as
the human's, which is what the queue's history says about it.
"""

from __future__ import annotations

from statistics import median

from . import planner_requests, spec_hint

# debug: exempt — read-only queries

# The states a Task must have reached to be listed: everything else is still
# going, or never ran (the Task lifecycle).
LISTED_STATES = ("reviewing", "done", "failed", "cancelled")

# The bounds on one answer: 1…500, default 50. A limit outside them is clamped, so a listing endpoint
# always bounds what one answer costs.
LIMIT_DEFAULT = 50
LIMIT_MIN = 1
LIMIT_MAX = 500

# The Tasks, newest first — newest by the last state change the queue recorded
# (``updated_at`` is set by the tasks guard on every transition), then by id.
_TASKS = """
SELECT t.id, t.title, t.state, t.claimed_at
FROM tasks t
JOIN projects p ON p.id = t.project_id
WHERE t.state = ANY(%s){project}
ORDER BY t.updated_at DESC, t.id DESC
LIMIT %s
"""

_PROJECT_FILTER = "\n  AND p.slug = %s"

# One Task's attempts, aggregated: its executions (the claim epochs it ran
# attempts under), its model attempts and its infrastructure attempts
# apart — ``pass`` and ``fail`` are a model attempt's outcomes, ``infra_error``
# is an infrastructure attempt's — its tokens, and the finish of its
# last finished attempt, which is where its wall time ends.
_ATTEMPTS = """
SELECT a.task_id,
       count(DISTINCT a.epoch),
       count(*) FILTER (WHERE a.outcome IN ('pass', 'fail')),
       count(*) FILTER (WHERE a.outcome = 'infra_error'),
       COALESCE(sum(a.tokens_in), 0),
       COALESCE(sum(a.tokens_out), 0),
       max(a.finished_at)
FROM attempts a
WHERE a.task_id = ANY(%s)
GROUP BY a.task_id
"""

# The models the Task's attempts recorded: every model in an attempt's own
# ``model_usage``, falling back to the single ``model_id`` of a row
# that has none. The query hands both columns over and the grouping
# below picks per attempt, so one attempt never contributes the ``model_id``
# beside the models that actually served it.
_MODELS = """
SELECT a.task_id, a.model_id, a.model_usage
FROM attempts a
WHERE a.task_id = ANY(%s)
"""

# The Task's red and green runs: the attempt the red and the green gate
# accepted, and the test counts it recorded. The test Stage runs the Acceptance
# Command in the red position and the implementation Stage's last Worker
# runs it green; an attempt that ran no acceptance records no counts.
# ``outcome = 'pass'`` is the same reading of "the red run" the queue itself
# uses (``queue.red_tests``): a report a gate refused is a rejected run, so the
# Task has no green run at all when the green gate refused it — null, which the
# view draws as "—", with the gate named in ``last_failure_gate``.
# ``DISTINCT ON`` keeps one row per (Task, Stage type), the newest.
_RUNS = """
SELECT DISTINCT ON (a.task_id, s.type)
       a.task_id, s.type, a.tests_total, a.tests_failed, a.tests_errors
FROM attempts a
JOIN task_stages s ON s.id = a.stage_id
WHERE a.task_id = ANY(%s) AND s.type IN ('test', 'implementation')
  AND a.outcome = 'pass' AND a.tests_total IS NOT NULL
ORDER BY a.task_id, s.type, a.id DESC
"""

# The gate of the Task's last failure: the newest attempt that failed, of
# either kind (a model failure or an infrastructure one), and the gate its own
# reason names.
_LAST_FAILURE = """
SELECT DISTINCT ON (a.task_id) a.task_id, a.reason
FROM attempts a
WHERE a.task_id = ANY(%s) AND a.outcome IN ('fail', 'infra_error')
  AND a.reason IS NOT NULL
ORDER BY a.task_id, a.id DESC
"""


# Each listed Task's class and hint: the outcome of the newest failed attempt
# of the execution the Task is in (its ``claim_epoch``) — a model attempt's
# ``fail`` or an infrastructure attempt's ``infra_error`` — and the hint it
# holds, with what decides whether that hint is this failure's.
_CLASSES = """
SELECT DISTINCT ON (a.task_id) a.task_id, a.outcome
FROM attempts a
JOIN tasks t ON t.id = a.task_id AND a.epoch = t.claim_epoch
WHERE a.task_id = ANY(%s) AND a.outcome IN ('fail', 'infra_error')
ORDER BY a.task_id, a.id DESC
"""

_HINTS = """
SELECT t.id, t.specification_hint, t.state, t.claim_epoch
FROM tasks t
WHERE t.id = ANY(%s) AND t.specification_hint IS NOT NULL
"""

#: The groups :func:`failures` counts failed Tasks in, by their names.
FAILURE_GROUPS = {"model": "model", "infrastructure": "infrastructure",
                  "no_attempt": "no failed attempt",
                  "possible_specification_problem": "possible Specification problem"}

_CLASS_OF = {"fail": "model", "infra_error": "infrastructure"}


def _bounded(limit) -> int:
    """``limit`` inside the contract's 1…500; anything unreadable is the default."""
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return LIMIT_DEFAULT
    return max(LIMIT_MIN, min(LIMIT_MAX, value))


def _gate(reason):
    """The gate an attempt's own reason records, ``"<gate>: <detail>"``, or None.

    The Scheduler writes the gate it judged with onto the attempt's reason
    column; the part before the first colon is that gate. Anything else
    would be a parse of a log, which is exactly what metrics never do.
    """
    if reason is None:
        return None
    gate = reason.split(":", 1)[0].strip()
    return gate or None


def _run(row):
    """One recorded run's test counts, in the contract's shape, or None."""
    if row is None or row[0] is None:
        return None
    return {"total": int(row[0]), "failed": int(row[1] or 0),
            "errors": int(row[2] or 0)}


def _attempts_by_task(conn, task_ids) -> dict:
    if not task_ids:
        return {}
    return {row[0]: row[1:] for row in
            conn.execute(_ATTEMPTS, (list(task_ids),)).fetchall()}


def _models_by_task(conn, task_ids) -> dict:
    """Each Task's models, deduplicated and ordered.

    Every model in an attempt's ``model_usage`` — the models that served
    it — or, for a row without one, the one ``model_id`` it
    recorded.
    """
    grouped: dict[int, set] = {}
    if not task_ids:
        return {}
    for task_id, model_id, model_usage in conn.execute(
            _MODELS, (list(task_ids),)).fetchall():
        names = grouped.setdefault(task_id, set())
        if model_usage:
            names.update(str(model) for model in model_usage)
        elif model_id is not None:
            names.add(model_id)
    return {task_id: sorted(names) for task_id, names in grouped.items()}


def _runs_by_task(conn, task_ids) -> dict:
    """Each Task's red run and green run, as ``{task_id: {"test": …, "implementation": …}}``."""
    runs: dict[int, dict] = {}
    if not task_ids:
        return runs
    for task_id, stage_type, total, failed, errors in conn.execute(
            _RUNS, (list(task_ids),)).fetchall():
        runs.setdefault(task_id, {})[stage_type] = _run((total, failed, errors))
    return runs


def _gates_by_task(conn, task_ids) -> dict:
    if not task_ids:
        return {}
    return {row[0]: _gate(row[1]) for row in
            conn.execute(_LAST_FAILURE, (list(task_ids),)).fetchall()}


def _classes_by_task(conn, task_ids) -> dict:
    if not task_ids:
        return {}
    return {row[0]: _CLASS_OF.get(row[1]) for row in
            conn.execute(_CLASSES, (list(task_ids),)).fetchall()}


def _hints_by_task(conn, task_ids) -> dict:
    if not task_ids:
        return {}
    found = {}
    for task_id, hint, state, claim_epoch in conn.execute(
            _HINTS, (list(task_ids),)).fetchall():
        hint = spec_hint.current(hint, state=state, claim_epoch=claim_epoch)
        if hint is not None:
            found[task_id] = hint.get("pattern")
    return found


def task_metrics(conn, *, project=None, limit=LIMIT_DEFAULT) -> list[dict]:
    """The last ``limit`` Tasks that reached a listed state, newest first.

    ``project`` names one slug to narrow it to; without one, every project's
    Tasks are answered. Each row carries exactly
    these keys: the Task's ``id``, ``title`` and ``state``; its ``executions``
    (the claim epochs it ran attempts under), its ``model_attempts`` and
    ``infra_attempts`` apart; its ``wall_time_s``, from the queue's
    ``claimed_at`` to the finish of its last finished attempt — ``None`` until
    one has finished; its ``tokens_in`` and ``tokens_out``; its ``tests_red``
    and ``tests_green`` runs as ``{"total", "failed", "errors"}`` or ``None``
    when no run of that kind was accepted (the queue's own reading of a run,
    ``queue.red_tests``); the ``models`` its attempts recorded; and the
    ``last_failure_gate`` its last failed attempt named. A failed Task also
    carries its ``failure_class`` — ``model`` or ``infrastructure``, the kind of
    the last failed attempt of the execution that ended it, None when that
    execution has none — and the pattern of its ``specification_hint`` when the
    hint is that failure's (``spec_hint.current``), or None; every other Task
    carries None for both, whatever an earlier execution of it left.

    Every number comes from ``tasks`` and ``attempts`` rows, never from events,
    logs or blobs.
    """
    limit = _bounded(limit)
    sql = _TASKS.format(project=_PROJECT_FILTER if project is not None else "")
    params = ([list(LISTED_STATES), project, limit] if project is not None
              else [list(LISTED_STATES), limit])
    tasks = conn.execute(sql, params).fetchall()
    task_ids = [row[0] for row in tasks]

    attempts = _attempts_by_task(conn, task_ids)
    models = _models_by_task(conn, task_ids)
    runs = _runs_by_task(conn, task_ids)
    gates = _gates_by_task(conn, task_ids)
    classes = _classes_by_task(conn, task_ids)
    hints = _hints_by_task(conn, task_ids)
    conn.commit()

    rows = []
    for task_id, title, state, claimed_at in tasks:
        (executions, model_attempts, infra_attempts, tokens_in, tokens_out,
         finished_at) = attempts.get(task_id, (0, 0, 0, 0, 0, None))
        wall_time_s = None
        if claimed_at is not None and finished_at is not None:
            wall_time_s = (finished_at - claimed_at).total_seconds()
        rows.append({
            "id": task_id,
            "title": title,
            "state": state,
            "executions": int(executions),
            "model_attempts": int(model_attempts),
            "infra_attempts": int(infra_attempts),
            "wall_time_s": wall_time_s,
            "tokens_in": int(tokens_in),
            "tokens_out": int(tokens_out),
            "tests_red": runs.get(task_id, {}).get("test"),
            "tests_green": runs.get(task_id, {}).get("implementation"),
            "models": models.get(task_id, []),
            "last_failure_gate": gates.get(task_id),
            "failure_class": classes.get(task_id) if state == "failed" else None,
            "specification_hint": hints.get(task_id) if state == "failed" else None,
        })
    return rows


def failures(rows) -> dict:
    """The failed Tasks of ``task_metrics`` rows, by group.

    ``model`` and ``infrastructure`` are the classes, and ``no_attempt`` the
    failed Tasks whose ending execution has no failed attempt; the three
    together are every failed Task. ``possible_specification_problem`` counts
    the failed Tasks that carry the hint as a group of its own, beside them and
    taken out of none. ``names`` says each group's name as the product says it.
    """
    failed = [row for row in rows if row["state"] == "failed"]
    return {"failed": len(failed),
            "model": sum(1 for row in failed if row.get("failure_class") == "model"),
            "infrastructure": sum(1 for row in failed
                                  if row.get("failure_class") == "infrastructure"),
            "no_attempt": sum(1 for row in failed if not row.get("failure_class")),
            "possible_specification_problem": sum(
                1 for row in failed if row.get("specification_hint")),
            "names": FAILURE_GROUPS}


def summary(rows) -> str:
    """One line over ``task_metrics`` rows, in the contract's shape:

    ``"<n> Tasks: <g> green, <f> failed, <c> cancelled; median <m> min;
    <a> attempts per Task; <t> tokens"``.

    ``green`` counts the Tasks in the ``done`` state, ``failed`` and
    ``cancelled`` count their own states, and the median is over the Tasks that
    have a wall time — a Task whose attempts never finished neither contributes
    to it nor drags it to zero. ``attempts`` counts model and infrastructure
    attempts together, and ``tokens`` sums both directions. An empty list is a
    line of zeroes, never an empty string, so the panel always has a sentence
    to show.
    """
    count = len(rows)
    green = sum(1 for row in rows if row["state"] == "done")
    failed = sum(1 for row in rows if row["state"] == "failed")
    cancelled = sum(1 for row in rows if row["state"] == "cancelled")
    walls = [row["wall_time_s"] for row in rows
             if row["wall_time_s"] is not None]
    minutes = median(walls) / 60.0 if walls else 0.0
    attempts = sum(row["model_attempts"] + row["infra_attempts"] for row in rows)
    per_task = attempts / count if count else 0.0
    tokens = sum(row["tokens_in"] + row["tokens_out"] for row in rows)
    return (f"{count} Tasks: {green} green, {failed} failed, {cancelled} cancelled;"
            f" median {minutes:.1f} min; {per_task:.1f} attempts per Task;"
            f" {tokens} tokens")


# ---------------------------------------------------------------------------
# The Planner's metrics, from rows and events
# ---------------------------------------------------------------------------

#: What each figure of one project's block is read from, as the answer states
#: it — the answer's ``sources``. One entry per figure,
#: so the view can say where every number came from and a figure added
#: without a source fails to render rather than appearing unexplained.
PLANNER_SOURCES = {
    "sessions": "planner_sessions rows (the session store)",
    "tasks_filed": "tasks rows whose planner_session names a session",
    "refusals": "events rows, planner.tools / planner.tool_refused",
    "withdrawn":
        "events rows, planner.tools / mcp.task_withdrawn, read against tasks",
    "cancelled_before_release":
        "tasks rows in cancelled, less the events rows naming a withdrawal",
    "edited_before_release":
        "events rows, panel / panel.task_edited while the Task was parked",
    "first_attempt_green":
        "attempts rows: attempt 1 of the implementation Stage of a tasks row"
        " that is released, exact outcome pass",
    "read_count": "planner_reads rows (the Planner's own read requests)",
    "probe_count":
        "acceptance_probes rows (the Planner's own probe requests)",
}

#: The tokens line's own source: the usage the loop recorded on each reply.
PLANNER_TOKENS_SOURCE = "planner_events rows, tokens_in and tokens_out"

#: The event kinds the counts are read from, as (component, kind) pairs, so a
#: kind from another component is never counted as the Planner's (one
#: component per module, and two modules may emit the same kind's name) — and
#: one key per reading, so nothing that emits names a kind invented here.
_TOOL_EVENTS = "planner.tools"
_EDITED_COMPONENT = "panel"
_READINGS = {"refused": "planner.tool_refused",
             "withdrawn": "mcp.task_withdrawn", "edited": "panel.task_edited"}

# The sessions, per project: one row per session, with its project.
_PLANNER_SESSIONS = """
SELECT ps.id, ps.project_id, p.slug, ps.title, ps.created_at
FROM planner_sessions ps
JOIN projects p ON p.id = ps.project_id
ORDER BY ps.created_at, ps.id
"""

# The Tasks the Planner filed, per project: every Task a session named.
_FILED_TASKS = """
SELECT t.id, t.project_id, t.state, t.created_at, t.planner_session
FROM tasks t
WHERE t.planner_session IS NOT NULL
  AND EXISTS (SELECT 1 FROM planner_sessions ps WHERE ps.id::text = t.planner_session)
ORDER BY t.id
"""

# The Tasks the human cancelled, per project: the queue's own record of it.
_CANCELLED = """
SELECT t.id FROM tasks t WHERE t.state = 'cancelled'
"""

# The first implementation attempt of each filed Task: the one whose outcome
# decides whether it went green on its first try. ``DISTINCT ON`` keeps attempt
# 1 — its lowest ``id``, the order the Scheduler writes them — per Task.
_FIRST_IMPLEMENTATION = """
SELECT DISTINCT ON (a.task_id) a.task_id, a.outcome
FROM attempts a
JOIN task_stages s ON s.id = a.stage_id
WHERE s.type = 'implementation' AND a.attempt_no = 1
ORDER BY a.task_id, a.id
"""

# The Planner's refusals, per project and session, from the one event each
# refused call writes.
_PLANNER_REFUSALS = """
SELECT project_id, payload->>'session'
FROM events WHERE component = %s AND kind = %s
"""

# The Tasks the Planner withdrew, and the Tasks the human edited while parked.
_WITHDRAWN_EVENTS = """
SELECT project_id, task_id
FROM events WHERE component = %s AND kind = %s AND task_id IS NOT NULL
"""

_EDITED_EVENTS = """
SELECT project_id, task_id
FROM events WHERE component = %s AND kind = %s AND task_id IS NOT NULL
  AND payload #>> '{state}' = 'parked'
"""

# The reads and the probes, per project (a migration grants the read).
# The reads and the probes, per project — named from ``planner_requests``'s own
# table constants, so this module never spells a table's name a second time.
_READS = f"SELECT project_id FROM {planner_requests.READS_TABLE}"
_PROBES = f"SELECT project_id FROM {planner_requests.PROBES_TABLE}"

# The tokens each session spent: the usage the loop records on every reply,
# with the project its session belongs to.
_TOKENS = """
SELECT pe.session, ps.project_id, COALESCE(sum(pe.tokens_in), 0),
       COALESCE(sum(pe.tokens_out), 0)
FROM planner_events pe
JOIN planner_sessions ps ON ps.id = pe.session
GROUP BY pe.session, ps.project_id
ORDER BY pe.session
"""


def _zero() -> dict:
    """One block's every figure at zero, as the view renders a quiet project."""
    return {"sessions": 0, "tasks_filed": 0, "refusals": 0,
            "refusals_per_task": 0.0, "withdrawn": 0,
            "cancelled_before_release": 0, "edited_before_release": 0,
            "first_attempt_green": 0, "read_count": 0, "probe_count": 0}


def _sources() -> dict:
    """Every figure's source, as the answer names it."""
    named = dict(PLANNER_SOURCES)
    named["tokens"] = PLANNER_TOKENS_SOURCE
    return named


def _ratio(block) -> float:
    """``refusals_per_task`` — zero when no Task was filed, never a division
    by zero: a ratio with no denominator is zero, and the block still says the
    refusals it counted."""
    filed = block["tasks_filed"]
    return block["refusals"] / filed if filed else 0.0


def planner_metrics(conn, *, project=None) -> dict:
    """The Planner's metrics, per project and in total.

    ``project`` names one slug to answer as ``project_metrics`` (and
    ``project``); without one, every project's block is answered in
    ``projects``. Both come from the same rows, and ``total`` is every
    project's sum — never a second query with its own idea of what counts — so
    the two can never disagree.

    The answer is::

        {"project": slug or None,
         "project_metrics": {<figure>: int ...},
         "projects": [{"project": slug, "metrics": {<figure> ...}}],
         "total": {<figure>: int ...},
         "tokens": {"total": {"in", "out"},
                    "per_session": [{"session", "project", "tokens": {...}}]},
         "sources": {<figure>: <where it is read from>},
         "no_sessions": bool}

    ``no_sessions`` is true when nothing has been planned in the answered
    scope, so the view can say "no sessions" where it would otherwise print a
    wall of zeroes as if it had measured something. A slug this deployment does
    not hold is answered with every figure at zero too — the route is the one
    that refuses an unknown project (as ``GET /api/metrics`` does), so this
    function never has to.

    Read-only: every statement is a ``SELECT`` under whatever role the
    connection holds (the panel's, in the route), and nothing here writes,
    opens a file or reads a model's text.
    """
    sessions = conn.execute(_PLANNER_SESSIONS).fetchall()
    slugs = {project_id: slug for _session, project_id, slug, _t, _c in sessions}
    filed = conn.execute(_FILED_TASKS).fetchall()
    cancelled = {row[0] for row in conn.execute(_CANCELLED).fetchall()}
    first = {row[0]: row[1] for row in conn.execute(_FIRST_IMPLEMENTATION).fetchall()}
    # Each kind is named once, in _READINGS, so the one module that emits a
    # refusal can ask for its name (``refused_kind`` below) instead of spelling
    # it a second time (``agentctl/planner_tools.py``).
    refused = conn.execute(_PLANNER_REFUSALS,
                           (_TOOL_EVENTS, _READINGS["refused"])).fetchall()
    withdrawn = conn.execute(_WITHDRAWN_EVENTS,
                             (_TOOL_EVENTS, _READINGS["withdrawn"])).fetchall()
    edited = conn.execute(_EDITED_EVENTS,
                          (_EDITED_COMPONENT, _READINGS["edited"])).fetchall()
    reads = conn.execute(_READS).fetchall()
    probes = conn.execute(_PROBES).fetchall()
    tokens = conn.execute(_TOKENS).fetchall()
    conn.commit()

    blocks: dict = {}

    def block_of(project_id) -> dict:
        return blocks.setdefault(project_id, _zero())

    for _session, project_id, _slug, _title, _created in sessions:
        block_of(project_id)["sessions"] += 1
    filed_project = {}
    for task_id, project_id, state, _created, _session in filed:
        filed_project[task_id] = project_id
        block = block_of(project_id)
        block["tasks_filed"] += 1
        if task_id in cancelled:
            # The queue records a withdrawal and a cancel the same way
            # (``cancelled``); the withdrawal's own event is what tells them
            # apart, and the loop below moves the Planner's own acts across.
            block["cancelled_before_release"] += 1
        if state != "parked" and first.get(task_id) == "pass":
            block["first_attempt_green"] += 1
    for event_project, _session in refused:
        block_of(event_project)["refusals"] += 1
    for event_project, task_id in withdrawn:
        block_of(event_project)["withdrawn"] += 1
        owner = filed_project.get(task_id)
        if owner is not None and task_id in cancelled:
            block_of(owner)["cancelled_before_release"] -= 1
    for _event_project, task_id in edited:
        owner = filed_project.get(task_id)
        if owner is not None:
            block_of(owner)["edited_before_release"] += 1
    for (read_project,) in reads:
        block_of(read_project)["read_count"] += 1
    for (probe_project,) in probes:
        block_of(probe_project)["probe_count"] += 1
    for block in blocks.values():
        block["refusals_per_task"] = _ratio(block)

    per_session = [
        {"session": str(session), "project": slugs.get(project_id),
         "tokens": {"in": int(tokens_in), "out": int(tokens_out)}}
        for session, project_id, tokens_in, tokens_out in tokens]
    total_tokens = {"in": sum(row["tokens"]["in"] for row in per_session),
                    "out": sum(row["tokens"]["out"] for row in per_session)}

    named = _zero()
    for block in blocks.values():
        for key in named:
            if key != "refusals_per_task":
                named[key] += block[key]
    named["refusals_per_task"] = _ratio(named)

    # Sorted by slug, then by id — with "no id at all" as a value of its own. A
    # refusal the Planner got before it named a project has no project, and a
    # project with no session has no slug here; ordering those two by their bare
    # ids compared None with an integer, and the route answered 500 for every
    # project until one such event aged out.
    listed = [{"project": slugs.get(project_id, "")} | dict(block)
              for project_id, block in sorted(
                  blocks.items(), key=lambda item: (slugs.get(item[0], ""),
                                                    item[0] is None,
                                                    item[0] or 0))]
    if project is None:
        project_metrics, chosen = dict(named), dict(named)
    else:
        matched = [block for project_id, block in blocks.items()
                   if slugs.get(project_id) == project]
        project_metrics = dict(matched[0]) if matched else _zero()
        chosen = dict(project_metrics)
    return {"project": project,
            "project_metrics": project_metrics,
            # The names of the events this answer counts, so the module that
            # emits one asks here rather than restating it.
            "refused_kind": _READINGS["refused"],
            "withdrawn_kind": _READINGS["withdrawn"],
            "edited_kind": _READINGS["edited"],
            "projects": listed,
            "total": chosen,
            "tokens": {"total": total_tokens, "per_session": per_session},
            "sources": _sources(),
            "no_sessions": chosen["sessions"] == 0}
