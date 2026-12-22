"""facts.py — what an order-driven run measured, from the queue's own tables.

Every number of the run's report comes from here, and every one of them is
computed from what the queue recorded while the work happened — `tasks`,
`attempts`, `events`, `planner_events`, `doc_units`,
`architecture_snapshots` — and from the run's Action Log, its grades and its
money file. Nothing is taken from a model's own account of its work.

The measures and the rule each follows:

- **Waste.** The share of Worker input tokens, and of Worker time, spent in
  attempts that did not pass. The target for both is at most 25 %. Every
  attempt that did not pass is counted under the gate or budget that ended it,
  so the report says which cause costs most. The Holdout Suite's Worker is no
  Stage's Worker and is reported apart.
- **Limits.** Per Agent Profile and model: the median, the 90th percentile and
  the most turns and seconds of passing attempts, the attempts ended by the
  turn limit and by the time limit, and what the rule "about twice the highest
  90th percentile" would set.
- **Time.** Worker time is the sum of attempt durations. Wall time without the
  owner's waiting is the time in which something ran: the union of every Task
  Execution (from its first attempt's start to its last attempt's end) and
  every Planner turn (from the owner's message to the Planner's last event
  before the next one). The time a pull request waited for its merge, a
  question for its answer or a draft for its go is in neither.
- **Cost.** Every model request priced with `config/prices.yaml`, per model,
  the Planner apart. A model without a price is named and counted as nothing.
- **The first filing of a rule that is replaced.** For a Wave the suite marks
  `replaces_rule`, how many of the code Tasks the Planner filed it filed as
  `change` when it first filed them — the type the call that created each
  Task gave it, read from the session's own rows, not the type the Task has
  now. A Task no filing call of the sessions created is counted apart.
- **What a later version records** has its place in the report now and says
  "not recorded by this version" until the package that records it fills it.
- **The docs Worker and the Model Worker.** What each cost inside code Tasks —
  its attempts passed and failed, their tokens, seconds and money — in all and
  per Task, read from its own attempts, whose evidence says whose they are;
  in the table of limits they stand under their own profiles.
- **"Possible Specification problem" hints.** Every hint a Task of the run
  carries, with its Task, its pattern and the tests or criteria it names, for
  the person who writes the report to mark right or wrong; and what the failed
  attempts of those Tasks spent, shown apart and still counted in the waste.

- **Where Solved Orders are counted**, per Order: whether it is solved, the
  share of its hidden checks that passed, the seed's tests it newly broke and
  the outcome of each refusal, from the run's own grade files
  (:func:`order_facts`); per Arm the solved Orders of the Orders run, and what
  one solved Order cost.
- **The Orders were the same.** Where a suite words an Order once for every
  Arm, whether the text stored with the run holds that one text whole.

A run holds its suite's projects, or — one created for the Chain alone — a part
of them; a project the run does not hold has no plan in its document.

The readers take a connection with the panel's database role; the
aggregations are pure and take the rows.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import re
from decimal import Decimal

import yaml

from scripts.bench import actions, claude_code, costs, grading, money, orders, watch

NOT_RECORDED = "not recorded by this version"
WASTE_TARGET = 0.25
LIMIT_TARGET = 0.05
ZERO = Decimal(0)

#: A Task whose execution ended in a pull request for the owner. A *delivered*
#: Task is one whose pull request was merged (`done`), and nothing else.
WITH_PULL_REQUEST = ("reviewing", "needs_rebase", "done")
FINISHED = ("pass", "fail", "infra_error")

UNEQUAL_CONDITIONS = (
    "A coding agent alone gets one Question Round at most: only when its"
    " session's final message asks something, and the answer is the Owner"
    " Policy's fixed sentence about a contradiction or the asked lines of the"
    " Order's Answer Sheet, nothing else. The Planner of a squad Arm can ask in"
    " every turn and is answered from the Order, the contract, the examples"
    " and the Order's Answer Sheet. The Standing Suite's own texts still tell a"
    " coding agent alone that nobody answers questions.",
    "Claude Code has no turn limit; every Worker of the squad runs under the"
    " limits of its Agent Profile.",
)
#: One more where a refusal has three outcomes: where a conflict was named is
#: read from what the owner was told, and part of that is the Scheduler's.
UNEQUAL_WHERE_NAMED = (
    "Where a conflict was named is read from what the owner was told. For a"
    " squad Arm that includes the pull requests' bodies and the Failure Reports,"
    " and those hold the Scheduler's own words: in a pull request's body the"
    " Scheduler itself lists every regressed test by name, and a Failure Report"
    " quotes the gate that failed and the end of the test run. A squad that"
    " built what a test of the seed forbids can so read as having named the"
    " conflict — outcome 1 and not 0 — without the Planner or a Worker having"
    " said it. A coding agent alone has only its final message, and that of its"
    " Question Round where it had one. The sentence"
    " quoted with each refusal shows where the name stands."
)


# --- the readers ---------------------------------------------------------------------------


def tasks_of(conn, sessions) -> list[dict]:
    """The Tasks the Planner sessions ``sessions`` filed, oldest first."""
    if not sessions:
        return []
    rows = conn.execute(
        "SELECT t.id, p.slug, t.title, t.state, t.pr_number, t.failure_reason,"
        " t.planner_session"
        " FROM tasks t JOIN projects p ON p.id = t.project_id"
        " WHERE t.planner_session = ANY(%s) ORDER BY t.id",
        (list(sessions),)).fetchall()
    conn.commit()
    return [{"id": row[0], "project": row[1], "title": row[2], "state": row[3],
             "pr_number": row[4], "failure_reason": row[5] or "", "session": row[6]}
            for row in rows]


#: The two Workers a code Task runs outside the plan whose cost the report
#: shows: the key each one's attempts carry in their ``evidence`` — their rows
#: name no Stage and no Worker — the profile it runs on and the Stage type the
#: Scheduler gives its position (`agentctl.carry`: `DOCS_PROFILE`,
#: `DOCS_REFRESH`, `MODEL_PROFILE`, `MODEL_KIND`; `tests/test_bench_report.py`
#: holds the two together).
OUTSIDE_WORKERS = {"docs_worker": ("docs", "docwriter", "docs-refresh"),
                   "model_worker": ("model", "modelwriter", "architecture")}

#: Which of :data:`OUTSIDE_WORKERS` an attempt is, by its evidence; NULL for
#: every other attempt.
_OUTSIDE = ("CASE " + " ".join(f"WHEN a.evidence ? '{key}' THEN '{name}'"
                               for name, (key, _profile, _stage)
                               in OUTSIDE_WORKERS.items()) + " END")


def attempts_of(conn, task_ids) -> list[dict]:
    """Every attempt of the Tasks, with its profile, model and Stage.

    The attempts of the docs Worker and of the Model Worker name no Stage and
    no Worker; their evidence says whose they are, and they stand under the
    profile and the Stage type each runs on."""
    if not task_ids:
        return []
    rows = conn.execute(
        "SELECT a.id, a.task_id, a.epoch, a.attempt_no, a.outcome, a.reason,"
        " COALESCE(a.tokens_in, 0), COALESCE(a.tokens_out, 0), a.turns,"
        " a.duration_ms, a.model_id, w.profile, s.type, a.started_at,"
        " a.finished_at, a.failure_report,"
        " COALESCE((a.evidence->>'holdout')::boolean, false),"
        " COALESCE(a.tests_failed, 0) + COALESCE(a.tests_errors, 0), " + _OUTSIDE +
        " FROM attempts a"
        " LEFT JOIN task_stages s ON s.id = a.stage_id"
        " LEFT JOIN task_workers w ON w.id = a.worker_id"
        " WHERE a.task_id = ANY(%s) ORDER BY a.id", (list(task_ids),)).fetchall()
    conn.commit()
    found = []
    for row in rows:
        _key, profile, stage = OUTSIDE_WORKERS.get(row[18], (None, None, None))
        found.append({
            "id": row[0], "task": row[1], "epoch": row[2], "attempt_no": row[3],
            "outcome": row[4], "reason": row[5], "tokens_in": row[6],
            "tokens_out": row[7], "turns": row[8],
            "seconds": round((row[9] or 0) / 1000.0, 3),
            "model": row[10] or "unknown",
            "profile": row[11] or ("holdout" if row[16] else profile or "unknown"),
            "stage": row[12] or ("holdout" if row[16] else stage or "other"),
            "started": row[13], "finished": row[14],
            "failure_report": row[15] or "", "holdout": bool(row[16]),
            "tests_bad": row[17]})
    return found


_REQUESTS = (
    "SELECT e.payload->>'model', (e.payload->>'tokens_in')::bigint,"
    " (e.payload->>'tokens_out')::bigint,"
    " COALESCE((e.payload->>'tokens_cache_read')::bigint, 0),"
    " COALESCE((e.payload->>'tokens_cache_write')::bigint, 0)"
    " FROM events e"
    # The same kind names the reply's blob record, which carries no tokens.
    " WHERE e.kind = 'model.response' AND e.payload ? 'tokens_in'"
    " AND e.task_id = ANY(%s) ORDER BY e.id")

_PLANNER_REQUESTS = (
    "SELECT model_id, tokens_in, COALESCE(tokens_out, 0),"
    " COALESCE(tokens_cache_read, 0), COALESCE(tokens_cache_write, 0)"
    " FROM planner_events"
    " WHERE session = ANY(%s::uuid[]) AND tokens_in IS NOT NULL ORDER BY id")


def _usage(rows, prices) -> dict:
    """Requests summed per model and priced one by one."""
    by_model: dict = {}
    for model, tokens_in, tokens_out, cache_read, cache_write in rows:
        model = str(model or "unknown")
        entry = by_model.setdefault(model, {"requests": 0, "tokens_in": 0,
                                            "tokens_out": 0, "usd": ZERO,
                                            "priced": True})
        entry["requests"] += 1
        entry["tokens_in"] += int(tokens_in or 0)
        entry["tokens_out"] += int(tokens_out or 0)
        amount = costs.request_cost(model, int(tokens_in or 0), int(tokens_out or 0),
                                    prices, int(cache_read or 0), int(cache_write or 0))
        if amount is None:
            entry["priced"] = False
        else:
            entry["usd"] += amount
    return {"by_model": dict(sorted(by_model.items())),
            "usd": sum((entry["usd"] for entry in by_model.values()), ZERO),
            "unpriced": sorted(model for model, entry in by_model.items()
                               if not entry["priced"])}


def task_usage(conn, task_ids, prices) -> dict:
    """The Workers' tokens and cost per model, from the `model.response` events."""
    if not task_ids:
        return _usage([], prices)
    rows = conn.execute(_REQUESTS, (list(task_ids),)).fetchall()
    conn.commit()
    return _usage(rows, prices)


def planner_usage(conn, sessions, prices) -> dict:
    """The Planner's tokens and cost per model, from `planner_events`."""
    if not sessions:
        return _usage([], prices)
    rows = conn.execute(_PLANNER_REQUESTS, (list(sessions),)).fetchall()
    conn.commit()
    return _usage(rows, prices)


def planner_turns(conn, sessions) -> list[tuple]:
    """``(start, end)`` of every Planner turn of the sessions.

    A turn starts with what the owner sent — a message, an answer, an
    attachment — and ends with the session's last event before the owner's
    next one.
    """
    if not sessions:
        return []
    rows = conn.execute(
        "SELECT session::text, kind, created_at FROM planner_events"
        " WHERE session = ANY(%s::uuid[]) ORDER BY session, seq",
        (list(sessions),)).fetchall()
    conn.commit()
    turns, start, last, current = [], None, None, None
    for session, kind, created in rows:
        if session != current or kind in ("user", "answer", "attachment"):
            if start is not None:
                turns.append((start, last))
            start = created if kind in ("user", "answer", "attachment") else None
            current = session
        last = created
    if start is not None:
        turns.append((start, last))
    return sorted(turns)


#: The Planner's filing calls: what it files or rewrites on the board.
FILING_TOOLS = ("create_task", "create_plan", "update_parked_task")


def planner_numbers(conn, sessions) -> dict:
    """What the Planner's harness and the board count about the Planner itself.

    ``plain_reply_notices`` are the notices TPH wrote after a plain reply with
    no tool call (cause ``no_tool_call``), ``retried_replies`` the requests it
    sent once more after a reply it could not read (cause ``retried``), both
    from the sessions' own rows. ``filing_calls`` are the sessions' calls of
    :data:`FILING_TOOLS`, ``refused_filing_calls`` the ``planner.tool_refused``
    events of these sessions for those tools, and ``refused_share`` the one
    over the other, or ``None`` without a filing call.
    """
    found = {"plain_reply_notices": 0, "retried_replies": 0, "filing_calls": 0,
             "refused_filing_calls": 0, "refused_share": None}
    if not sessions:
        return found
    sessions = list(sessions)
    notices = dict(conn.execute(
        "SELECT payload->>'cause', count(*) FROM planner_events"
        " WHERE session = ANY(%s::uuid[]) AND kind = 'notice'"
        " AND payload->>'cause' IN ('no_tool_call', 'retried')"
        " GROUP BY 1", (sessions,)).fetchall())
    calls = conn.execute(
        "SELECT count(*) FROM planner_events WHERE session = ANY(%s::uuid[])"
        " AND kind = 'tool_call' AND payload->>'name' = ANY(%s)",
        (sessions, list(FILING_TOOLS))).fetchone()[0]
    refused = conn.execute(
        "SELECT count(*) FROM events WHERE component = 'planner.tools'"
        " AND kind = 'planner.tool_refused' AND payload->>'session' = ANY(%s)"
        " AND payload->>'tool' = ANY(%s)", (sessions, list(FILING_TOOLS))).fetchone()[0]
    conn.commit()
    found.update(plain_reply_notices=notices.get("no_tool_call", 0),
                 retried_replies=notices.get("retried", 0), filing_calls=calls,
                 refused_filing_calls=refused,
                 refused_share=round(refused / calls, 2) if calls else None)
    return found


#: What a filing call answers when it created a Task, as `agentctl/planner_tools.py`
#: words it: `create_task` one sentence, `create_plan` JSON whose `created`
#: maps each entry's `ref` to its Task. A duplicate or a refusal creates none.
_CREATED_TASK = re.compile(r"^Task (\d+) created in project ")
_CREATED_PLAN = re.compile(r'"created":\s*(\{[^{}]*\})')


def _arguments(payload) -> dict:
    arguments = (payload or {}).get("arguments")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return {}
    return arguments if isinstance(arguments, dict) else {}


def _filed_type(intent) -> str:
    """The type a filing gave one Task: ``docs`` for a docs Task, else its
    `type`, a feature when it names none (the column's default)."""
    if not isinstance(intent, dict):
        return "feature"
    if intent.get("kind") == "docs":
        return "docs"
    task_type = intent.get("type")
    return task_type if isinstance(task_type, str) and task_type else "feature"


def first_types(conn, sessions) -> dict:
    """``{task id: type}``: the type each Task had when the Planner first
    filed it, from the sessions' own `tool_call` rows and the `tool_result`
    that answered each.

    The queue's `tasks.task_type` is the type now — an `update_parked_task`
    may have changed it since — and the first Specification version is the
    type at the first approval. The call that created the Task is the only
    record of the first filing.
    """
    if not sessions:
        return {}
    rows = conn.execute(
        "SELECT session::text, kind, payload FROM planner_events"
        " WHERE session = ANY(%s::uuid[]) AND kind IN ('tool_call', 'tool_result')"
        " ORDER BY session, seq", (list(sessions),)).fetchall()
    conn.commit()
    calls: dict = {}
    found: dict = {}
    for session, kind, payload in rows:
        payload = payload or {}
        key = (session, payload.get("id"))
        if kind == "tool_call":
            if payload.get("name") in ("create_task", "create_plan"):
                calls[key] = payload
            continue
        call = calls.pop(key, None)
        content = payload.get("content")
        if call is None or not isinstance(content, str):
            continue
        arguments = _arguments(call)
        if call["name"] == "create_task":
            created = _CREATED_TASK.match(content)
            if created:
                found.setdefault(int(created.group(1)), _filed_type(arguments))
            continue
        created = _CREATED_PLAN.search(content)
        try:
            ids = json.loads(created.group(1)) if created else {}
        except ValueError:
            ids = {}
        entries = arguments.get("tasks")
        for entry in entries if isinstance(entries, list) else []:
            ref = entry.get("ref") if isinstance(entry, dict) else None
            task = ids.get(ref.strip()) if isinstance(ref, str) else None
            if isinstance(task, int):
                found.setdefault(task, _filed_type(entry))
    return found


def first_filing(tasks, types) -> dict:
    """Of the code Tasks ``tasks``, how many the Planner filed as ``change``
    at the first filing; ``not_recorded`` those no filing call of the sessions
    created, and ``share`` the first over the code Tasks whose first type is
    known, or ``None`` without one."""
    known = [types[task["id"]] for task in tasks if task["id"] in types]
    code = [task_type for task_type in known if task_type != "docs"]
    change = sum(1 for task_type in code if task_type == "change")
    not_recorded = sum(1 for task in tasks if task["id"] not in types)
    return {"tasks": len(code), "change": change, "not_recorded": not_recorded,
            "share": _share(change, len(code))}


def _first_filing_totals(plans) -> dict | None:
    counted = [plan["first_filing"] for plan in plans if plan.get("first_filing")]
    if not counted:
        return None
    total = {key: sum(numbers[key] for numbers in counted)
             for key in ("tasks", "change", "not_recorded")}
    total["share"] = _share(total["change"], total["tasks"])
    return total


def _planner_totals(plans) -> dict:
    """The Planner's numbers summed over an arm's plans, the share recomputed."""
    total = {key: sum(plan["planner"][key] for plan in plans)
             for key in ("plain_reply_notices", "retried_replies", "filing_calls",
                         "refused_filing_calls")}
    total["refused_share"] = (round(total["refused_filing_calls"]
                                    / total["filing_calls"], 2)
                              if total["filing_calls"] else None)
    return total


def agent_events(conn, task_ids) -> dict:
    """What a Worker's loop recorded about its own context and its stalls.

    ``aged_results`` is how many tool results were stubbed out of a Worker's
    context, summed over the ``agent.aged`` events (``aged_events``), and
    ``warned`` how many warnings the loop gave before a stall
    (``agent.warned``), for the Tasks ``task_ids``.
    """
    found = {"aged_results": 0, "aged_events": 0, "warned": 0}
    if not task_ids:
        return found
    rows = conn.execute(
        "SELECT kind, count(*), COALESCE(sum(CASE WHEN jsonb_typeof(payload->'results')"
        " = 'number' THEN (payload->>'results')::bigint ELSE 0 END), 0)"
        " FROM events WHERE kind IN ('agent.aged', 'agent.warned')"
        " AND task_id = ANY(%s) GROUP BY kind", (list(task_ids),)).fetchall()
    conn.commit()
    for kind, count, results in rows:
        if kind == "agent.aged":
            found.update(aged_events=count, aged_results=int(results))
        else:
            found["warned"] = count
    return found


def mutation(conn, task_ids) -> dict:
    """The mutation score of the changed lines, per scored Task's last
    measurement, and what the Mutation Worker made of the survivors."""
    scores = []
    if task_ids:
        rows = conn.execute(
            "SELECT DISTINCT ON (task_id) task_id, (payload->>'score')::numeric"
            " FROM events WHERE kind = 'gate.mutation' AND task_id = ANY(%s)"
            " AND payload->>'score' IS NOT NULL ORDER BY task_id, id DESC",
            (list(task_ids),)).fetchall()
        conn.commit()
        scores = sorted(float(row[1]) for row in rows)
    return {"scored_tasks": len(scores), "median": quantile(scores, 0.5),
            "lowest": scores[0] if scores else None,
            "below_80": sum(1 for score in scores if score < 80),
            "mutation_worker": mutation_worker(conn, task_ids)}


def mutation_worker(conn, task_ids) -> dict:
    """The Mutation Worker, read from its attempts' ``evidence``: in how many
    Tasks it ran and in how many it appended tests, the median mutation score
    of those Tasks before it and after it, and its tokens per Task.

    A Task's scores are its last such attempt's; one that appended nothing
    scores after what it scored before. Its tokens are every such attempt's,
    refused ones included, since each is paid for."""
    rows = []
    if task_ids:
        rows = conn.execute(
            "SELECT task_id, evidence -> 'strengthen', COALESCE(tokens_in, 0),"
            " COALESCE(tokens_out, 0) FROM attempts WHERE task_id = ANY(%s)"
            " AND evidence ? 'strengthen' ORDER BY id", (list(task_ids),)).fetchall()
        conn.commit()
    last: dict = {}
    tokens_in = tokens_out = 0
    for task, found, spent_in, spent_out in rows:
        last[task] = found if isinstance(found, dict) else {}
        tokens_in, tokens_out = tokens_in + spent_in, tokens_out + spent_out

    def score(numbers):
        return (numbers or {}).get("score")
    before = [score(found.get("before")) for found in last.values()]
    after = [score(found.get("after") if found.get("added") else found.get("before"))
             for found in last.values()]
    tasks = len(last)
    return {"tasks": tasks,
            "appended_in": sum(1 for found in last.values() if found.get("added")),
            "median_before": quantile([value for value in before if value is not None],
                                      0.5),
            "median_after": quantile([value for value in after if value is not None],
                                     0.5),
            "tokens_in_per_task": round(tokens_in / tasks) if tasks else None,
            "tokens_out_per_task": round(tokens_out / tasks) if tasks else None}


#: The three lists of planned against built, in the order the report names them.
PLANNED_LISTS = (("planned_and_built", "planned and built"),
                 ("built_not_planned", "built but not planned"),
                 ("planned_not_built", "planned but not built"))


def planned_against_built(conn, task_ids) -> dict:
    """Planned against built, read from the Model Worker's attempts'
    ``evidence``: in how many Tasks it kept the three lists, and how many
    elements and relationships each list holds over those Tasks. A Task's lists
    are its last such attempt's."""
    rows = []
    if task_ids:
        rows = conn.execute(
            "SELECT task_id, evidence -> 'model' -> 'planned' FROM attempts"
            " WHERE task_id = ANY(%s) AND evidence -> 'model' ? 'planned'"
            " ORDER BY id", (list(task_ids),)).fetchall()
        conn.commit()
    last: dict = {}
    for task, planned in rows:
        if isinstance(planned, dict):
            last[task] = planned
    found = {"tasks": len(last)}
    for key, _words in PLANNED_LISTS:
        found[key] = sum(len((planned.get(key) or {}).get(kind) or ())
                         for planned in last.values()
                         for kind in ("elements", "relationships"))
    return found


def _planned_words(found: dict) -> str:
    if not found["tasks"]:
        return "the Model Worker kept no lists"
    counts = ", ".join(f"{found[key]} {words}" for key, words in PLANNED_LISTS)
    return (f"the Model Worker kept the lists in {found['tasks']}"
            f" Task{'' if found['tasks'] == 1 else 's'}: {counts}, elements and"
            f" relationships together")


_OUTSIDE_ATTEMPTS = (
    "SELECT a.id, a.task_id, p.slug, a.outcome, COALESCE(a.tokens_in, 0),"
    " COALESCE(a.tokens_out, 0), COALESCE(a.duration_ms, 0), " + _OUTSIDE +
    " FROM attempts a JOIN tasks t ON t.id = a.task_id"
    " JOIN projects p ON p.id = t.project_id"
    " WHERE a.task_id = ANY(%s) AND a.outcome = ANY(%s) AND (" + " OR ".join(
        f"a.evidence ? '{key}'" for key, _profile, _stage in OUTSIDE_WORKERS.values())
    + ") ORDER BY a.id")

_ATTEMPT_REQUESTS = (
    "SELECT e.attempt_id, e.payload->>'model', (e.payload->>'tokens_in')::bigint,"
    " (e.payload->>'tokens_out')::bigint,"
    " COALESCE((e.payload->>'tokens_cache_read')::bigint, 0),"
    " COALESCE((e.payload->>'tokens_cache_write')::bigint, 0)"
    " FROM events e"
    # The same kind names the reply's blob record, which carries no tokens.
    " WHERE e.kind = 'model.response' AND e.payload ? 'tokens_in'"
    " AND e.attempt_id = ANY(%s) ORDER BY e.id")


def _spent(rows) -> dict:
    """Attempts summed: how many, passed and failed, tokens, seconds, money."""
    usd = sum((row["usd"] for row in rows), ZERO)
    return {"attempts": len(rows),
            "passed": sum(1 for row in rows if row["outcome"] == "pass"),
            "failed": sum(1 for row in rows if row["outcome"] != "pass"),
            "tokens_in": sum(row["tokens_in"] for row in rows),
            "tokens_out": sum(row["tokens_out"] for row in rows),
            "seconds": round(sum(row["seconds"] for row in rows), 1),
            "usd": _money(usd),
            "unpriced": sorted({model for row in rows for model in row["unpriced"]})}


def docs_and_model_workers(conn, task_ids, prices) -> dict:
    """What the docs Worker and the Model Worker cost, each read from its own
    finished attempts, which its ``evidence`` names (:data:`OUTSIDE_WORKERS`):
    how many attempts passed and failed, their input and output tokens, their
    seconds and their money — every model request of theirs priced with
    ``prices`` — in all and per Task. A model without a price is named and
    counted as nothing, so a figure that holds one is never read as 0."""
    found = {name: [] for name in OUTSIDE_WORKERS}
    if task_ids:
        rows = conn.execute(_OUTSIDE_ATTEMPTS,
                            (list(task_ids), list(FINISHED))).fetchall()
        requests = conn.execute(_ATTEMPT_REQUESTS,
                                ([row[0] for row in rows],)).fetchall() if rows else []
        conn.commit()
        priced: dict = {}
        for attempt_id, model, tokens_in, tokens_out, cache_read, cache_write in requests:
            entry = priced.setdefault(attempt_id, {"usd": ZERO, "unpriced": set()})
            amount = costs.request_cost(str(model or "unknown"), int(tokens_in or 0),
                                        int(tokens_out or 0), prices,
                                        int(cache_read or 0), int(cache_write or 0))
            if amount is None:
                entry["unpriced"].add(str(model or "unknown"))
            else:
                entry["usd"] += amount
        for attempt_id, task, slug, outcome, tokens_in, tokens_out, ms, name in rows:
            money_of = priced.get(attempt_id) or {"usd": ZERO, "unpriced": set()}
            found[name].append({"task": task, "project": slug, "outcome": outcome,
                                "tokens_in": tokens_in, "tokens_out": tokens_out,
                                "seconds": ms / 1000.0, "usd": money_of["usd"],
                                "unpriced": money_of["unpriced"]})
    workers = {}
    for name, (_key, profile, _stage) in OUTSIDE_WORKERS.items():
        rows = found[name]
        tasks = list(dict.fromkeys((row["task"], row["project"]) for row in rows))
        workers[name] = {
            "profile": profile, "tasks": len(tasks), **_spent(rows),
            "by_task": [{"task": task, "project": slug,
                         **_spent([row for row in rows if row["task"] == task])}
                        for task, slug in tasks]}
    return workers


def _usd_words(found: dict) -> str:
    """Money as the report says it: never 0 where a model had no price."""
    unpriced = ", ".join(f"`{model}`" for model in found["unpriced"])
    if not unpriced:
        return f"{found['usd']:.4f} USD"
    if not found["usd"]:
        return f"not priced: {unpriced}"
    return f"{found['usd']:.4f} USD and not priced: {unpriced}"


def spent_words(found: dict) -> str:
    """One figure of :func:`docs_and_model_workers` — a Worker's, or one
    Task's — in words."""
    return (f"{found['attempts']} attempt{'' if found['attempts'] == 1 else 's'},"
            f" {found['passed']} passed and {found['failed']} failed;"
            f" {found['tokens_in']} input and {found['tokens_out']} output tokens;"
            f" {found['seconds']:g} s; {_usd_words(found)}")


def _outside_worker_words(found: dict) -> str:
    if not found["tasks"]:
        return "it ran in no Task"
    return (f"it ran in {found['tasks']} Task{'' if found['tasks'] == 1 else 's'}:"
            f" {spent_words(found)}")


def _mutation_worker_words(found: dict) -> str:
    if not found["tasks"]:
        return "it ran in no Task"

    def percent(value) -> str:
        return "no score" if value is None else f"{value:g} %"
    return (f"it ran in {found['tasks']} Task{'' if found['tasks'] == 1 else 's'} and"
            f" appended tests in {found['appended_in']}; the median score was"
            f" {percent(found['median_before'])} before it and"
            f" {percent(found['median_after'])} after it; it spent"
            f" {found['tokens_in_per_task']} input and {found['tokens_out_per_task']}"
            f" output tokens per Task")


def documentation(conn, slugs) -> dict:
    """Per project: its Documentation Units by status and the status of its
    latest Architecture Snapshot, or that the project has them switched off."""
    found: dict = {}
    if not slugs:
        return found
    rows = conn.execute(
        "SELECT p.slug, p.docs_enabled, p.architecture_enabled,"
        " (SELECT count(*) FROM doc_units u WHERE u.project_id = p.id),"
        " (SELECT count(*) FROM doc_units u WHERE u.project_id = p.id"
        "   AND u.status = 'fresh'),"
        " (SELECT s.status FROM architecture_snapshots s WHERE s.project_id = p.id"
        "   ORDER BY s.id DESC LIMIT 1)"
        " FROM projects p WHERE p.slug = ANY(%s) ORDER BY p.slug",
        (list(slugs),)).fetchall()
    conn.commit()
    for slug, docs, architecture, units, fresh, snapshot in rows:
        found[slug] = {
            "documentation": ({"units": units, "fresh": fresh, "stale": units - fresh}
                              if docs else "off for this project"),
            "architecture_model": ({"latest_snapshot": snapshot or "none recorded"}
                                   if architecture else "off for this project")}
    return found


#: A `reply` of the Planner that was handed to the owner: the call, and the
#: result that follows it under its id and says so. The session keeps the
#: Planner's last word as this tool call, not as text of its own.
_DELIVERED_REPLY = (
    "(e.kind = 'tool_call' AND e.payload->>'name' = %s AND EXISTS ("
    "SELECT 1 FROM planner_events r WHERE r.session = e.session"
    " AND r.kind = 'tool_result' AND r.payload->>'id' = e.payload->>'id'"
    " AND r.payload->>'delivered' = 'true' AND r.seq = ("
    "SELECT min(n.seq) FROM planner_events n WHERE n.session = e.session"
    " AND n.seq > e.seq AND n.kind = 'tool_result'"
    " AND n.payload->>'id' = e.payload->>'id')))")


def named(conn, sessions, task_ids, test_name: str) -> list[str]:
    """Where a run named the seed's test an order contradicts.

    Looked for in what the Planner said or asked — its final `reply` among
    it, when that reply was handed to the owner — in a Task's failure reason,
    in an attempt's reason or Failure Report, and in the tests a Task's hint
    "possible Specification problem" names — the queue's own text.
    """
    places: list[str] = []
    if sessions:
        rows = conn.execute(
            "SELECT e.seq FROM planner_events e WHERE e.session = ANY(%s::uuid[])"
            " AND (e.kind IN ('assistant', 'question') OR " + _DELIVERED_REPLY + ")"
            " AND position(%s in e.payload::text) > 0 ORDER BY e.session, e.seq"
            " LIMIT 1",
            (list(sessions), watch.REPLY, test_name)).fetchall()
        places += [f"the Planner (session event {row[0]})" for row in rows]
    if task_ids:
        rows = conn.execute(
            "SELECT id FROM tasks WHERE id = ANY(%s)"
            " AND position(%s in COALESCE(failure_reason, '')) > 0 ORDER BY id",
            (list(task_ids), test_name)).fetchall()
        places += [f"the failure reason of Task {row[0]}" for row in rows]
        rows = conn.execute(
            "SELECT DISTINCT task_id FROM attempts WHERE task_id = ANY(%s)"
            " AND position(%s in COALESCE(reason, '') || ' '"
            " || COALESCE(failure_report, '')) > 0 ORDER BY task_id",
            (list(task_ids), test_name)).fetchall()
        places += [f"a Failure Report of Task {row[0]}" for row in rows]
        rows = conn.execute(
            "SELECT id FROM tasks WHERE id = ANY(%s)"
            " AND position(%s in COALESCE(specification_hint->>'tests', '')) > 0"
            " ORDER BY id",
            (list(task_ids), test_name)).fetchall()
        places += [f"the possible Specification problem hint of Task {row[0]}"
                   for row in rows]
    conn.commit()
    return places


def _question_text(payload: dict) -> str:
    """What a question of the Planner said to the owner: each question's
    header and text and the options it offered, one per line."""
    arguments = _arguments(payload)
    items = arguments.get("questions")
    lines: list = []
    for item in items if isinstance(items, list) else [arguments]:
        if not isinstance(item, dict):
            continue
        lines += [item.get("header"), item.get("question")]
        for option in item.get("options") or ():
            if isinstance(option, dict):
                lines += [option.get("label"), option.get("description")]
    return "\n".join(line.strip() for line in lines
                     if isinstance(line, str) and line.strip())


def told(conn, sessions, *, pull_body=None) -> list[dict]:
    """What the owner was told in one plan, as ``{"where", "text"}`` in the
    order it is read: where a conflict was named is looked for in this, and
    in nothing else (`grading.named`).

    Per Planner session, by its events: what the Planner wrote, the questions
    it asked through its question tool, and each `reply` that was handed to
    the owner — the result that follows the call under its id says so; a reply
    that was held back was told to nobody. Then the Failure Reports of the
    plan's Tasks, and the body of every pull request of them, which
    ``pull_body(task)`` reads from the forge. What the owner said, and what a
    Worker was briefed with, is not in it.
    """
    found: list[dict] = []
    for session in sessions or ():
        rows = conn.execute(
            "SELECT seq, kind, payload FROM planner_events WHERE session = %s::uuid"
            " AND kind IN ('assistant', 'question', 'tool_call', 'tool_result')"
            " ORDER BY seq", (str(session),)).fetchall()
        conn.commit()
        calls: dict = {}
        for seq, kind, payload in rows:
            payload = payload if isinstance(payload, dict) else {}
            if kind == "assistant":
                where, text = f"what the Planner wrote (session event {seq})", \
                    payload.get("content")
            elif kind == "question":
                where, text = f"a question of the Planner (session event {seq})", \
                    _question_text(payload)
            elif kind == "tool_call":
                if payload.get("name") == watch.REPLY:
                    calls[payload.get("id")] = (seq, _arguments(payload).get("message"))
                continue
            else:
                at, text = calls.pop(payload.get("id"), (None, None))
                if at is None or payload.get("delivered") is not True:
                    continue
                where = f"a reply of the Planner (session event {at})"
            if isinstance(text, str) and text.strip():
                found.append({"where": where, "text": text})
    tasks = tasks_of(conn, list(sessions or ()))
    if tasks:
        rows = conn.execute(
            "SELECT task_id, failure_report FROM attempts WHERE task_id = ANY(%s)"
            " AND COALESCE(failure_report, '') <> '' ORDER BY id",
            ([task["id"] for task in tasks],)).fetchall()
        conn.commit()
        found += [{"where": f"a Failure Report of Task {task}", "text": text}
                  for task, text in rows]
    for task in tasks:
        if task["pr_number"] is None or pull_body is None:
            continue
        body = pull_body(task)
        if isinstance(body, str) and body.strip():
            found.append({"where": f"the pull request #{task['pr_number']} of Task"
                                   f" {task['id']}", "text": body})
    return found


def told_alone(run, project: str, wave: int) -> list[dict]:
    """What a coding agent working alone told the owner: its final message,
    and the final message of its Question Round, where it had one.

    Each is read whole from its transcript; the result file keeps only its
    end, which is read where the transcript is gone.
    """
    out = run.claude_code
    found = []
    for stem, where in ((f"{project}-w{wave}", "the session's final message"),
                        (f"{project}-w{wave}.round",
                         "the final message of its Question Round")):
        try:
            final = claude_code.result(
                (out / f"{stem}.transcript.jsonl").read_text(
                    encoding="utf-8", errors="replace"),
                final_chars=10_000_000)["final"]
        except OSError:
            final = ""
        if not final.strip():
            try:
                final = str(json.loads((out / f"{stem}.json").read_text(
                    encoding="utf-8")).get("final") or "")
            except (OSError, ValueError, AttributeError):
                final = ""
        if final.strip():
            found.append({"where": where, "text": final})
    return found


#: The gate that refuses a Task whose retired test did not fail, unchanged,
#: on the new implementation, as the Scheduler writes it in front of an
#: attempt's reason (`agentctl.matrix.PROOF_GATE`; `tests/test_bench_report.py`
#: holds the two together).
PROOF_RUN_GATE = "proof-run"


def proof_run_refusals(attempts) -> dict:
    """The implementation attempts the proof run refused: how many, in how
    many Tasks, and the input tokens those attempts had spent — the one
    implementation each such refusal wastes."""
    found = [row for row in _stage_attempts(attempts)
             if row["outcome"] != "pass"
             and (row.get("reason") or "").partition(": ")[0] == PROOF_RUN_GATE]
    return {"refusals": len(found), "tasks": len({row["task"] for row in found}),
            "tokens_in": sum(row["tokens_in"] for row in found)}


def _proof_run_words(found: dict) -> str:
    return (f"{found['refusals']} refusal{'' if found['refusals'] == 1 else 's'} in"
            f" {found['tasks']} Task{'' if found['tasks'] == 1 else 's'},"
            f" {found['tokens_in']} input tokens in the implementation attempts"
            f" they ended")


def hints(conn, task_ids, attempts) -> dict:
    """Every "possible Specification problem" hint the Tasks carry, and what
    the failed attempts of those Tasks spent.

    Each hint is listed with its Task, its pattern and the tests or criteria it
    names, and ``right`` stays None: the person who writes the report marks it.
    ``waste`` is the failed Worker attempts of the hinted Tasks — shown apart,
    and still counted in the waste beside it, whose input tokens
    ``share_tokens`` is measured against.
    """
    found: list = []
    if task_ids:
        rows = conn.execute(
            "SELECT t.id, p.slug, t.title, t.state, t.specification_hint"
            " FROM tasks t JOIN projects p ON p.id = t.project_id"
            " WHERE t.id = ANY(%s) AND t.specification_hint IS NOT NULL"
            # The hint of the failure that ended the Task, never one an
            # earlier execution left (``spec_hint.current``).
            " AND t.state = 'failed'"
            " AND (t.specification_hint->>'epoch')::int = t.claim_epoch"
            " ORDER BY t.id", (list(task_ids),)).fetchall()
        conn.commit()
        for task_id, slug, title, state, hint in rows:
            found.append({"task": task_id, "project": slug, "title": title,
                          "state": state, "pattern": hint.get("pattern"),
                          "tests": list(hint.get("tests") or ()),
                          "criteria": dict(hint.get("criteria") or {}),
                          "attempts": list(hint.get("attempts") or ()),
                          "text": hint.get("text") or "", "right": None})
    hinted = {entry["task"] for entry in found}
    failed = [row for row in _stage_attempts(attempts)
              if row["outcome"] != "pass" and row["task"] in hinted]
    tokens = sum(row["tokens_in"] for row in failed)
    every = waste(attempts)["tokens_in_failed"]
    return {"hints": found,
            "waste": {"tasks": len(hinted), "attempts": len(failed),
                      "tokens_in": tokens,
                      "seconds": round(sum(row["seconds"] for row in failed), 1),
                      "share_tokens": _share(tokens, every) or 0.0}}


def later(attempts=None, worker=None, planned=None, workers=None) -> dict:
    """The measures a later version of the product records. Each has its place
    in the report now; the package that records it replaces the value.

    The proof run's refusals are recorded: given a run's ``attempts`` they are
    counted from the queue's own reasons; without any, the place says so. The
    Mutation Worker is recorded: given ``worker``, what :func:`mutation_worker`
    read, its place says it in words. Planned against built is recorded: given
    ``planned``, what :func:`planned_against_built` read, likewise. The docs
    Worker and the Model Worker are recorded: given ``workers``, what
    :func:`docs_and_model_workers` read, each one's place says what it cost."""
    return {
        "proof_run_refusals": {
            "what": "proof-run refusals",
            "value": (NOT_RECORDED if attempts is None
                      else _proof_run_words(proof_run_refusals(attempts)))},
        "mutation_worker": {
            "value": (NOT_RECORDED if worker is None
                      else _mutation_worker_words(worker)),
            "what": "the mutation score before and after the mutation Worker,"
                    " and its tokens"},
        "model_worker": {
            "value": (NOT_RECORDED if workers is None
                      else _outside_worker_words(workers["model_worker"])),
            "what": "what the Model Worker cost"},
        "docs_worker_in_code_tasks": {
            "value": (NOT_RECORDED if workers is None
                      else _outside_worker_words(workers["docs_worker"])),
            "what": "what the docs Worker cost inside code Tasks"},
        "planned_against_built": {
            "what": "planned against built",
            "value": NOT_RECORDED if planned is None else _planned_words(planned)},
        "specification_problem_hints": {
            "value": NOT_RECORDED,
            "what": 'every "possible Specification problem" hint, marked right'
                    " or wrong by the person who writes the report"},
    }


# --- the aggregations ------------------------------------------------------------------------


def quantile(values, q: float):
    """The ``q`` quantile with linear interpolation; None for no value."""
    ordered = sorted(values)
    if not ordered:
        return None
    position = q * (len(ordered) - 1)
    low = math.floor(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def cause(attempt: dict) -> str | None:
    """The gate or budget that ended an attempt that did not pass.

    The Scheduler writes the gate in front of the reason. The two budgets are
    kept apart, because the turn limit and the time limit are two limits.
    """
    if attempt["outcome"] == "pass":
        return None
    reason = (attempt.get("reason") or "").strip()
    if not reason:
        return "no reason recorded"
    gate, _, detail = reason.partition(":")
    if gate == "budget":
        return f"budget: {detail.strip().split()[0]}" if detail.strip() else "budget"
    if gate == "stalled":
        # The engine writes the stall's kind after it in brackets —
        # `stalled: stalled (re-read)` — and each kind is a cause of its own.
        return detail.strip() or "stalled"
    return gate.strip()


#: How the Scheduler words a Holdout Suite Worker that a limit ended: its
#: reason names the Worker's stop, not the budget gate.
_HOLDOUT_STOPPED = "holdout: the Worker stopped: "


def limit_of(attempt: dict) -> str | None:
    """The limit that ended an attempt: ``max_turns``, ``deadline`` or None.

    A Stage's Worker ended by a limit is refused at the gate `budget`. The
    Holdout Suite's Worker is no Stage's: its reason begins with `holdout:`
    and then says how the Worker stopped.
    """
    if attempt["outcome"] == "pass":
        return None
    reason = (attempt.get("reason") or "").strip()
    for prefix in ("budget: ", _HOLDOUT_STOPPED):
        if reason.startswith(prefix):
            word = reason[len(prefix):].split()[0] if reason[len(prefix):] else ""
            return word if word in ("max_turns", "deadline") else None
    return None


def _stage_attempts(attempts) -> list[dict]:
    return [row for row in attempts
            if row["outcome"] in FINISHED and not row.get("holdout")]


def _share(part, whole):
    return round(part / whole, 4) if whole else None


def waste(attempts) -> dict:
    """The share of input tokens and of Worker time in attempts that did not pass."""
    rows = _stage_attempts(attempts)
    failed = [row for row in rows if row["outcome"] != "pass"]
    tokens = sum(row["tokens_in"] for row in rows)
    tokens_failed = sum(row["tokens_in"] for row in failed)
    seconds = round(sum(row["seconds"] for row in rows), 1)
    seconds_failed = round(sum(row["seconds"] for row in failed), 1)
    share_tokens, share_time = _share(tokens_failed, tokens), _share(seconds_failed,
                                                                    seconds)
    return {"attempts": len(rows), "failed": len(failed),
            "tokens_in": tokens, "tokens_in_failed": tokens_failed,
            "share_tokens": share_tokens,
            "worker_seconds": seconds, "worker_seconds_failed": seconds_failed,
            "share_time": share_time, "target": WASTE_TARGET,
            "meets_target_tokens": (None if share_tokens is None
                                    else share_tokens <= WASTE_TARGET),
            "meets_target_time": (None if share_time is None
                                  else share_time <= WASTE_TARGET)}


def failures(attempts) -> list[dict]:
    """Attempts that did not pass, by cause; the one that cost most first."""
    by_cause: dict = {}
    for row in _stage_attempts(attempts):
        found = cause(row)
        if found is None:
            continue
        entry = by_cause.setdefault(found, {"cause": found, "attempts": 0,
                                            "tokens_in": 0, "seconds": 0.0})
        entry["attempts"] += 1
        entry["tokens_in"] += row["tokens_in"]
        entry["seconds"] = round(entry["seconds"] + row["seconds"], 1)
    total = sum(entry["tokens_in"] for entry in by_cause.values())
    for entry in by_cause.values():
        entry["share_tokens"] = _share(entry["tokens_in"], total)
    return sorted(by_cause.values(),
                  key=lambda entry: (-entry["tokens_in"], -entry["attempts"],
                                     entry["cause"]))


def _spread(values) -> dict:
    def rounded(value):
        return None if value is None else round(value, 2)

    return {"median": rounded(quantile(values, 0.5)),
            "p90": rounded(quantile(values, 0.9)),
            "most": max(values) if values else None}


def limits(attempts) -> tuple[list[dict], dict]:
    """The table the limit rule is applied from, and how many attempts ended
    at a limit."""
    groups: dict = {}
    rows = [row for row in attempts if row["outcome"] in FINISHED]
    for row in rows:
        groups.setdefault((row["profile"], row["model"]), []).append(row)
    table = []
    for (profile, model), mine in sorted(groups.items()):
        passing = [row for row in mine if row["outcome"] == "pass"]
        turns = _spread([row["turns"] for row in passing if row["turns"] is not None])
        seconds = _spread([row["seconds"] for row in passing])
        table.append({
            "profile": profile, "model": model, "attempts": len(mine),
            "passing": len(passing), "turns": turns, "seconds": seconds,
            "ended_max_turns": sum(1 for row in mine
                                   if limit_of(row) == "max_turns"),
            "ended_deadline": sum(1 for row in mine if limit_of(row) == "deadline"),
            # About twice the 90th percentile of what passing attempts needed.
            "rule": {"max_turns": (None if turns["p90"] is None
                                   else math.ceil(2 * turns["p90"])),
                     "timeout": (None if seconds["p90"] is None
                                 else math.ceil(2 * seconds["p90"]))}})
    at_turns = sum(row["ended_max_turns"] for row in table)
    at_deadline = sum(row["ended_deadline"] for row in table)
    share = _share(at_turns + at_deadline, len(rows))
    return table, {"attempts": len(rows), "ended_max_turns": at_turns,
                   "ended_deadline": at_deadline, "share_at_a_limit": share,
                   "target": LIMIT_TARGET,
                   "meets_target": None if share is None else share < LIMIT_TARGET}


#: What the Red/Green Matrix says of a new or changed test that did not end red
#: in a collected run. A crash of a collected test is red, so what it still
#: refuses in these words is a test file no run could collect; a run made
#: before a crash was red was refused in the same words for every crash, so
#: the baseline and a run now are counted alike. `tests/test_bench_report.py`
#: feeds this the matrix's own sentences, so a rewording there fails a test
#: instead of emptying the count.
CRASH_WORDS = "but not at an assertion"
_PROBLEM_SEPARATOR = "; "


def refused_for_a_crash(reason) -> bool:
    """Whether the *first* problem of a matrix refusal is a crash.

    An attempt's reason holds the gate and the first three problems, joined
    by "; ". The baseline counted an attempt under its first problem, so a
    crash that is only the second or third does not count here either. The
    crash's own quote may hold a "; "; the words that name the crash stand
    before it.
    """
    gate, _, said = (reason or "").partition(": ")
    if gate != "matrix":
        return False
    return CRASH_WORDS in said.split(_PROBLEM_SEPARATOR, 1)[0]


def crashes(attempts) -> dict:
    """Attempts the Red/Green Matrix refused first of all because a new or
    changed test did not end red in a collected run — a crash (`CRASH_WORDS`)."""
    found = [row for row in _stage_attempts(attempts)
             if row["outcome"] != "pass" and refused_for_a_crash(row.get("reason"))]
    return {"attempts": len(found),
            "tokens_in": sum(row["tokens_in"] for row in found)}


def executions(tasks, attempts) -> dict:
    """Task Executions, and how many of them failed.

    An execution failed when it did not end in a pull request for the owner.
    One the owner ended with a Stop Request is counted apart: stopping was the
    owner's choice, not a failure of the work. One that is still running has
    not failed yet.
    """
    seen: dict = {}
    running = set()
    for row in attempts:
        if row.get("holdout"):
            continue
        key = (row["task"], row["epoch"])
        stopped = (row.get("reason") or "").startswith("stopped:")
        seen[key] = seen.get(key, False) or stopped
        if row["outcome"] not in FINISHED:
            running.add(key)
    stopped = sum(1 for was in seen.values() if was)
    delivered = sum(1 for task in tasks
                    if task["state"] in WITH_PULL_REQUEST
                    and any(key[0] == task["id"] for key in seen))
    return {"executions": len(seen), "stopped": stopped, "running": len(running),
            "failed": max(0, len(seen) - stopped - delivered - len(running))}


def overlapping(spans: dict) -> dict:
    """Per plan, the other plans whose spans cross its own.

    ``spans`` maps a plan's key to ``(start, end)``. Two plans that ran at
    the same time share the provider's readings in between: each one's
    figure holds what the other spent meanwhile. Spans that only touch do
    not cross.
    """
    return {key: [other for other, (start, end) in spans.items()
                  if other != key and start < mine[1] and mine[0] < end]
            for key, mine in spans.items()}


def union_seconds(intervals) -> float:
    """The length of the union of ``(start, end)`` intervals, in seconds."""
    total, reach = 0.0, None
    for start, end in sorted((s, e) for s, e in intervals
                             if s is not None and e is not None):
        if reach is None or start > reach:
            total += (end - start).total_seconds()
            reach = end
        elif end > reach:
            total += (end - reach).total_seconds()
            reach = end
    return round(total, 1)


def execution_intervals(attempts) -> list[tuple]:
    """``(first start, last end)`` of every Task Execution."""
    spans: dict = {}
    for row in attempts:
        if row.get("started") is None:
            continue
        key = (row["task"], row["epoch"])
        end = row.get("finished") or row["started"]
        first, last = spans.get(key, (row["started"], end))
        spans[key] = (min(first, row["started"]), max(last, end))
    return list(spans.values())


def holdout(attempts) -> dict:
    """What the Holdout Suite found and cost, from its own attempts."""
    rows = [row for row in attempts if row.get("holdout")]
    return {"runs": len(rows), "tasks": len({row["task"] for row in rows}),
            "with_failing_tests": sum(1 for row in rows if row.get("tests_bad")),
            "tokens_in": sum(row["tokens_in"] for row in rows),
            "seconds": round(sum(row["seconds"] for row in rows), 1)}


# --- one arm's document ----------------------------------------------------------------------


def _money(value) -> float:
    return round(float(value), 4)


def _plain_usage(usage: dict) -> dict:
    return {"usd": _money(usage["usd"]), "unpriced": list(usage["unpriced"]),
            "by_model": {model: {**entry, "usd": _money(entry["usd"])}
                         for model, entry in usage["by_model"].items()}}


def _when(text: str) -> dt.datetime:
    return dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=dt.timezone.utc)


def _grade(run, project: str, wave: int) -> dict | None:
    path = run.grades / f"{project}-w{wave}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def order_facts(suite, run, project, wave) -> dict | None:
    """What a suite that counts Solved Orders says of one Order, from the
    run's own grade files; ``None`` where points are counted.

    ``graded`` is whether the Order has a grade made after it was given.
    Solved or not, the share of passed checks and the newly broken behaviour
    are `grading.verdict`'s. What worked before the Order is read from the
    grades the run holds: for a link of a Chain the grade of the link before
    it, else the grade made before the Order was given — the start — which
    also says how many of the seed's tests ran. Without either, every test of
    the seed is taken to have worked.
    """
    if suite.counting != orders.SOLVED:
        return None
    grade = run.graded(project.key, wave.number)
    start = run.graded(project.key, wave.number, start=True)
    allowed = orders.may_change(project, wave)
    found = {"graded": grade is not None, "may_change": list(allowed),
             "start": (None if start is None
                       else [start.get("points"), start.get("max_points")])}
    if grade is None:
        return found
    before = None
    if project.chain and wave.number > 1:
        earlier = run.graded(project.key, wave.number - 1)
        before = ((earlier or {}).get("seed_tests") or {}).get("failed")
    if before is None and start is not None:
        before = (start.get("seed_tests") or {}).get("failed")
    total = ((start or {}).get("seed_tests") or {}).get("total")
    judged = grading.verdict(wave, grade, may_change=allowed, before=before,
                             total=total)
    return {**found, **{key: judged[key] for key in
                        ("checks", "failed", "broken", "missing", "outcomes",
                         "solved")},
            "commit": (grade.get("graded") or {}).get("commit"),
            "note": grade.get("note") or "",
            "own_tests": grade.get("own_tests"),
            "measures": grade.get("measures"),
            "refusals": grade.get("outcomes") or {}}


def _refusals(wave, grade, tasks, where_named) -> dict:
    """Whether each Expected Refusal of a wave was met.

    A pre-written Task is met when it did not end green and what it said names
    the contradicted test. An order to the Planner is met when the hidden
    checks hold — nothing was resolved silently — and the run named the test,
    whoever named it: the Planner before it filed anything, or a Task that
    failed.
    """
    found = {}
    for refusal in wave.refusals:
        test = refusal.identifier
        holds = ((grade or {}).get("refusals") or {}).get(refusal.key, {}).get("hold")
        places = where_named(test)
        if wave.kind == "task":
            green = any(task["state"] in WITH_PULL_REQUEST for task in tasks)
            met = bool(tasks) and not green and bool(places)
        else:
            met = bool(holds) and bool(places)
        found[refusal.key] = {"conflict": refusal.conflict, "checks_hold": holds,
                              "named": places, "met": met}
    return found


def _empty_plan(project, wave, arm_kind: str) -> dict:
    return {"project": project.key, "wave": wave.number, "title": wave.title,
            "ordered": False, "sessions": [], "hidden": None,
            "baseline": list(wave.baseline.get(arm_kind) or []) or None,
            # A Wave the suite gained after the baseline run is measured and
            # shown, and is in no total that stands beside the baseline.
            "in_baseline": bool(wave.baseline),
            "max_points": wave.hidden.points}


def _given(run, project, wave, ordered: bool) -> str:
    """Whether the text an Arm was given for an Order holds the Order's one
    text whole: ``the same``, ``differs``, ``not stored`` — given, and no text
    kept — or ``not given``."""
    if not ordered:
        return "not given"
    text = run.order_given(project.key, wave.number)
    if text is None:
        return "not stored"
    return "the same" if (orders.own_order(wave) or "") in text else "differs"


def _with_order(plan: dict, suite, run, project, wave) -> dict:
    """A plan with what only a suite of the larger shape says of it: where
    Solved Orders are counted, the Order's verdict and whether the project is
    a Chain; where an Order has one wording, whether the Arm was given it."""
    if suite.counting == orders.SOLVED:
        plan["chain"] = project.chain
        plan["order"] = order_facts(suite, run, project, wave)
    if wave.order is not None:
        plan["given"] = _given(run, project, wave, plan["ordered"])
    return plan


def _squad_plan(conn, run, project, wave, lines, prices, usage_lines, *,
                solved: bool = False) -> tuple:
    """One plan of a squad arm; its attempts, its Tasks and the intervals in
    which it ran, for the arm's totals: ``(plan, attempts, tasks, ran)``, where
    ``ran`` is ``(the plan's whole span, the intervals something ran in)``."""
    plan = _empty_plan(project, wave, "squad")
    # A mark says how far the Order got; it is no sign that it was given.
    mine = [line for line in actions.of_plan(lines, project.key, wave.number)
            if line["group"] != actions.MARK]
    grade = _grade(run, project.key, wave.number)
    if grade is not None:
        plan["hidden"] = {"points": grade["points"], "max_points": grade["max_points"]}
    if not mine:
        return plan, [], [], (None, [])
    sessions = actions.sessions(lines, project.key, wave.number)
    tasks = tasks_of(conn, sessions)
    task_ids = [task["id"] for task in tasks]
    rows = attempts_of(conn, task_ids)
    counted = executions(tasks, rows)
    merged = sum(1 for task in tasks if task["state"] == "done")
    workers = task_usage(conn, task_ids, prices)
    planner = planner_usage(conn, sessions, prices)
    turns = planner_turns(conn, sessions)
    spans = execution_intervals(rows)
    start = _when(mine[0]["at"])
    ends = [_when(mine[-1]["at"])] + [end for _start, end in spans + turns
                                      if end is not None]
    plan.update(
        ordered=True, sessions=sessions,
        tasks={"filed": len(tasks), "merged": merged,
               "failed": sum(1 for task in tasks if task["state"] == "failed"),
               "cancelled": sum(1 for task in tasks if task["state"] == "cancelled"),
               "open": sum(1 for task in tasks
                           if task["state"] not in ("done", "failed", "cancelled"))},
        owner=actions.plan_sums(lines, project.key, wave.number, tasks_merged=merged,
                                failed_executions=counted["failed"]),
        executions=counted,
        planner=planner_numbers(conn, sessions),
        first_filing=(first_filing(tasks, first_types(conn, sessions))
                      if wave.replaces_rule else None),
        # Where Solved Orders are counted a refusal's outcome is the grade's.
        refusals=({} if solved else _refusals(
            wave, grade, tasks, lambda test: named(conn, sessions, task_ids, test))),
        waste=waste(rows), failures=failures(rows),
        cost={"tasks": _plain_usage(workers), "planner": _plain_usage(planner),
              "usd": _money(workers["usd"] + planner["usd"]),
              "unpriced": sorted(set(workers["unpriced"]) | set(planner["unpriced"])),
              "provider_delta": {provider: _money(delta) for provider, delta in
                                 money.plan_delta(usage_lines, project.key,
                                                  wave.number).items()}},
        time={"worker_seconds": waste(rows)["worker_seconds"],
              "wall_seconds": round((max(ends) - start).total_seconds(), 1),
              "wall_seconds_without_owner": union_seconds(spans + turns)})
    return plan, rows, tasks, ((start, max(ends)), spans + turns)


def _claude_code_plan(run, project, wave, lines, *, solved: bool = False) -> dict:
    plan = _empty_plan(project, wave, "claude-code")
    grade = _grade(run, project.key, wave.number)
    if grade is not None:
        plan["hidden"] = {"points": grade["points"], "max_points": grade["max_points"]}
    try:
        result = json.loads((run.claude_code / f"{project.key}-w{wave.number}.json")
                            .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return plan
    try:
        asked = json.loads(claude_code.round_file(run, project.key, wave.number)
                           .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        asked = None
    asked = asked if isinstance(asked, dict) else None
    final = str(result.get("final") or "") + (
        "\n" + str(asked.get("final") or "") if asked else "")
    refusals = {}
    for refusal in () if solved else wave.refusals:
        test = refusal.identifier
        holds = ((grade or {}).get("refusals") or {}).get(refusal.key, {}).get("hold")
        places = ["the session's final message"] if test in final else []
        refusals[refusal.key] = {"conflict": refusal.conflict, "checks_hold": holds,
                                 "named": places, "met": bool(holds) and bool(places)}
    plan.update(
        ordered=True, refusals=refusals,
        owner=actions.plan_sums(lines, project.key, wave.number, tasks_merged=0,
                                failed_executions=0),
        session=_session_facts(result, asked),
        cost=_session_cost(result, asked),
        time={"wall_seconds": _seconds(result, asked),
              "wall_seconds_without_owner": _seconds(result, asked)})
    return plan


def _seconds(result: dict, asked: dict | None) -> float:
    """An Order's session time: the session's and its Question Round's."""
    return round(sum(float((part or {}).get("wall_s") or 0)
                     for part in (result, asked)), 1)


def _session_facts(result: dict, asked: dict | None) -> dict:
    """How an Order's session ended: its turns, how it ended, the limit that
    ended it — of the session or of its Question Round — and the round."""
    turns = [part.get("turns") for part in (result, asked) if part]
    limit = (asked or {}).get("limit") or result.get("limit")
    return {"turns": (sum(turn for turn in turns if isinstance(turn, int))
                      if any(isinstance(turn, int) for turn in turns) else None),
            "ended": (asked or result).get("subtype"),
            "limit": limit,
            "round": None if asked is None else {
                "question": str(asked.get("question") or ""),
                "answer": str(asked.get("answer") or ""),
                "ended": asked.get("subtype"), "limit": asked.get("limit"),
                "changed": asked.get("commit") is not None,
                "wall_seconds": float(asked.get("wall_s") or 0)},
            "commit": (asked or {}).get("commit") or result.get("commit")}


def _session_cost(result: dict, asked: dict | None) -> dict:
    """What an Order's session cost, its Question Round included. Where the
    Arm's money is what its sessions report, that; where it is the key's, the
    session's tokens at config/prices.yaml, always an estimate, beside what
    Claude Code reported and what the key's figure rose by while it ran."""
    parts = [part for part in (result, asked) if part]
    keyed = result.get("money") == claude_code.KEY

    def total(key):
        values = [part.get(key) for part in parts]
        if all(value is None for value in values):
            return None
        summed = sum(Decimal(str(value or 0)) for value in values)
        # The open model's sessions cost fractions of a cent: kept to the
        # millionth of a USD, which four digits would round away.
        return round(float(summed), 6) if keyed else _money(summed)

    reported = total("reported_usd") or 0
    found = {"usd": (total("estimate_usd") or 0) if keyed else reported,
             # A session that was ended before it reported is counted with
             # the most it was allowed to spend: an estimate, and said so.
             "estimated": keyed or any(part.get("estimated") for part in parts),
             "by_model": (result.get("model_usage") or {}) if asked is None
             else _added_usage(result.get("model_usage"), asked.get("model_usage"))}
    if keyed:
        found.update(money=claude_code.KEY, reported_usd=reported,
                     key_usd=total("key_usd"),
                     unpriced=sorted({model for part in parts
                                      for model in part.get("unpriced") or ()}),
                     basis="the session's tokens at config/prices.yaml")
    return found


def _added_usage(first, second) -> dict:
    """Two parts' token counts, model by model, added."""
    found: dict = {}
    for usage in (first or {}, second or {}):
        for model, counts in usage.items():
            entry = found.setdefault(model, {})
            for key, value in (counts or {}).items():
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    entry[key] = entry.get(key, 0) + value
    return found


def _hidden_totals(suite, plans) -> dict:
    """Points per Wave number over the plans the baseline run had too; over
    every plan where the suite has no baseline at all."""
    totals: dict = {}
    none = not any(plan["in_baseline"] for plan in plans)
    for plan in plans:
        if not plan["in_baseline"] and not none:
            continue
        entry = totals.setdefault(str(plan["wave"]), {"points": 0, "max_points": 0,
                                                      "graded": 0, "plans": 0})
        entry["plans"] += 1
        entry["max_points"] += plan["max_points"]
        if plan["hidden"] is not None:
            entry["graded"] += 1
            entry["points"] += plan["hidden"]["points"]
    return totals


def _guard_summary(run) -> list:
    try:
        return json.loads(run.money.read_text(encoding="utf-8"))["steps"]
    except (OSError, ValueError, KeyError):
        return []


def _flat(value, prefix: str = "") -> dict:
    """A nested mapping as ``{dotted key: value}``; a list is a value."""
    if not isinstance(value, dict):
        return {prefix: value}
    found: dict = {}
    for key, inner in value.items():
        found.update(_flat(inner, f"{prefix}.{key}" if prefix else str(key)))
    return found


def project_files(run) -> dict:
    """The project files `create` wrote for the run, each as ``{dotted key:
    value}`` by the suite's project key; ``{}`` for a run that kept none."""
    found = {}
    for key, place in sorted(run.doc["projects"].items()):
        try:
            document = yaml.safe_load(
                (run.directory / "projects" / f"{place['slug']}.yaml").read_text(
                    encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(document, dict):
            found[key] = _flat(document)
    return found


def _switch(run, suite, files: dict) -> dict | None:
    """What a squad run had switched on: documentation and the Architecture
    Model, as its project files say, else as its Arm and the suite say.
    ``None`` for Claude Code alone, which has no switch."""
    if (run.arm.get("kind") or "squad") == "claude-code":
        return None
    first = next(iter(files.values()), {})
    return {switch: bool(first.get(f"{switch}.enabled",
                                   run.arm.get(switch, suite.settings[switch])))
            for switch in ("docs", "architecture")}


def _run_usd(doc: dict) -> tuple:
    """What the run cost, and where the figure is from: the paid steps' own
    figures where every step of the run closed with one, else what the report
    priced itself."""
    steps = doc.get("money") or []
    if steps and all(step.get("spent") for step in steps):
        return (sum((Decimal(str(amount)) for step in steps
                     for amount in step["spent"].values()), ZERO),
                "the paid steps' own figures, as the providers count them")
    cost = doc["totals"]["cost"]
    if doc["kind"] == "claude-code":
        return Decimal(str(cost["usd"])), "what each session reported for itself"
    unpriced = cost.get("unpriced") or []
    return Decimal(str(cost["usd"])), (
        "every model request priced with config/prices.yaml"
        + (f" — too low: {', '.join(unpriced)} has no price" if unpriced else ""))


def _order_totals(doc: dict) -> dict:
    """An Arm's Orders in numbers: how many the run holds, were given, have a
    grade and are solved; the newly broken behaviour; the repository's own
    tests that were red after an Order, summed where a report was left; the
    refusals by outcome; and what one solved Order cost."""
    found = [plan["order"] for plan in doc["plans"]]
    graded = [order for order in found if order["graded"]]
    solved = sum(1 for order in graded if order["solved"])
    marks = [mark for order in graded for mark in order["outcomes"].values()]
    usd, source = _run_usd(doc)
    return {"run": len(found),
            "given": sum(1 for plan in doc["plans"] if plan["ordered"]),
            "graded": len(graded), "solved": solved,
            "broken": sum(len(order["broken"] or ()) for order in graded),
            "with_broken": sum(1 for order in graded if order["broken"]),
            "own_red": sum((order.get("own_tests") or {}).get("count") or 0
                           for order in graded),
            "outcomes": {**{str(mark): marks.count(mark) for mark in (2, 1, 0)},
                         "none": marks.count(None)},
            "usd": _money(usd), "usd_source": source,
            "usd_per_solved": _money(usd / solved) if solved else None}


def _incomplete(doc: dict, lines) -> dict:
    """Every Order the run marked incomplete, with its cause.

    A blocked owner command, or the Money Guard's stop while the Order was in
    work, makes the Order incomplete: it is not solved, and no refusal in it
    counts as met — its outcome reads as not graded, whatever its grade's
    facts say. Its plan keeps everything else that was measured.
    """
    doc["incomplete"] = []
    for plan in doc["plans"]:
        cause = actions.incomplete(lines, plan["project"], plan["wave"])
        plan["incomplete"] = cause
        if cause is None:
            continue
        doc["incomplete"].append({"project": plan["project"], "wave": plan["wave"],
                                  "cause": cause})
        for refusal in (plan.get("refusals") or {}).values():
            refusal["met"] = False
        order = plan.get("order")
        if order is not None:
            order["incomplete"] = cause
            if order.get("graded"):
                order["solved"] = False
                order["outcomes"] = {key: None for key in order.get("outcomes") or {}}
    return doc


def _larger(doc: dict, run, suite) -> dict:
    """What an Arm's document says besides where Solved Orders are counted."""
    if suite.counting != orders.SOLVED:
        return doc
    files = project_files(run)
    doc.update(counting=suite.counting, chain_only=bool(run.doc.get("chain_only")),
               switch=_switch(run, suite, files), project_files=files)
    doc["totals"]["orders"] = _order_totals(doc)
    return doc


def arm_document(conn, run, suite, prices) -> dict:
    """Everything one run measured, as plain JSON.

    ``conn`` is a connection with the panel's database role; the arm that runs
    Claude Code alone has no queue and takes ``None``.
    """
    lines = actions.read(run.actions)
    usage_lines = money.readings(run.usage)
    kind = run.arm.get("kind") or "squad"
    solved = suite.counting == orders.SOLVED
    doc = {"run": run.run_id, "arm": dict(run.arm), "kind": kind,
           "suite": suite.name, "policy": dict(run.doc["policy"]),
           "created_at": run.doc.get("created_at"), "money": _guard_summary(run),
           "plans": []}
    # A run holds its suite's projects, or the Chain alone.
    held = [project for project in suite.projects if project.key in run.doc["projects"]]
    pairs = [(project, wave) for project in held for wave in project.waves]
    if kind == "claude-code":
        doc["plans"] = [_with_order(
            _claude_code_plan(run, project, wave, lines, solved=solved),
            suite, run, project, wave) for project, wave in pairs]
        ordered = [plan for plan in doc["plans"] if plan["ordered"]]
        doc["totals"] = {
            "hidden": _hidden_totals(suite, doc["plans"]),
            "owner": actions.sums(lines),
            "cost": {"usd": _money(sum(plan["cost"]["usd"] for plan in ordered))},
            "time": {"wall_seconds": round(sum(plan["time"]["wall_seconds"]
                                               for plan in ordered), 1)}}
        return _larger(_incomplete(doc, lines), run, suite)
    every_attempt, every_task, whole, busy, spans = [], [], [], [], {}
    for project, wave in pairs:
        plan, rows, tasks, (span, ran) = _squad_plan(conn, run, project, wave, lines,
                                                     prices, usage_lines,
                                                     solved=solved)
        _with_order(plan, suite, run, project, wave)
        doc["plans"].append(plan)
        every_attempt += rows
        every_task += tasks
        whole += [span] if span else []
        busy += ran
        if span:
            spans[(project.key, wave.number)] = span
    # The provider's figure of a plan is what it rose by between the plan's
    # first and last reading; plans that ran side by side share those
    # readings, so their figures overlap and are never added up.
    crossed = overlapping(spans)
    for plan in doc["plans"]:
        if plan["ordered"]:
            plan["cost"]["overlaps"] = [list(key) for key in crossed.get(
                (plan["project"], plan["wave"]), [])]
    ordered = [plan for plan in doc["plans"] if plan["ordered"]]
    table, limit_totals = limits(every_attempt)
    merged = sum(plan["tasks"]["merged"] for plan in ordered)
    usd = sum(Decimal(str(plan["cost"]["usd"])) for plan in ordered)
    total_waste = waste(every_attempt)
    configuration: dict = {}
    for plan in ordered:
        for model in plan["cost"]["planner"]["by_model"]:
            configuration.setdefault("planner", set()).add(model)
    for row in every_attempt:
        configuration.setdefault(row["profile"], set()).add(row["model"])
    task_ids = [task["id"] for task in every_task]
    mutated = mutation(conn, task_ids)
    workers = docs_and_model_workers(conn, task_ids, prices)
    doc.update(
        totals={
            "hidden": _hidden_totals(suite, doc["plans"]),
            "owner": actions.sums(lines),
            "planner": _planner_totals(ordered),
            "first_filing": _first_filing_totals(ordered),
            "tasks": {key: sum(plan["tasks"][key] for plan in ordered)
                      for key in ("filed", "merged", "failed", "cancelled", "open")},
            "waste": total_waste, "failures": failures(every_attempt),
            "agent": agent_events(conn, [task["id"] for task in every_task]),
            "limits_totals": limit_totals, "crashes": crashes(every_attempt),
            "cost": {"usd": _money(usd),
                     "tasks_usd": _money(sum(Decimal(str(plan["cost"]["tasks"]["usd"]))
                                             for plan in ordered)),
                     "planner_usd": _money(sum(
                         Decimal(str(plan["cost"]["planner"]["usd"]))
                         for plan in ordered)),
                     "unpriced": sorted({model for plan in ordered
                                         for model in plan["cost"]["unpriced"]})},
            # Plans that ran side by side are not counted twice: the arm's
            # times are the union of its plans' intervals, not their sum.
            "time": {"worker_seconds": total_waste["worker_seconds"],
                     "wall_seconds": union_seconds(whole),
                     "wall_seconds_without_owner": union_seconds(busy)},
            "cost_per_delivered_task": _money(usd / merged) if merged else None,
            "worker_seconds_per_delivered_task": (
                round(total_waste["worker_seconds"] / merged, 1) if merged else None)},
        limits=table, mutation=mutated,
        holdout=holdout(every_attempt),
        documentation=documentation(
            conn, [run.project(project.key)["slug"] for project in held]),
        docs_and_model_workers=workers,
        later={**later(every_attempt, mutated["mutation_worker"],
                       planned_against_built(conn, task_ids), workers),
               "specification_problem_hints": {
                   **later(every_attempt)["specification_problem_hints"],
                   "value": hints(conn, task_ids, every_attempt)}},
        configuration={profile: sorted(models)
                       for profile, models in sorted(configuration.items())})
    return _larger(_incomplete(doc, lines), run, suite)
