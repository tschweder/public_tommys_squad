"""planner_panel/routes/tasks.py — the Task view and the human's Task actions.

``GET /api/tasks/<int:id>`` answers the Task view the Board opens over
any tab: the Task with its Blocking Relations, its plan and every
execution with its attempts and transitions, in exactly the shape the *Panel
views* contract gives. It reads the queue and the run
history, through ``deps.db()`` with the panel's role, and nothing else: no
Forgejo request, no file under the debug root. Each
attempt carries its ``model_usage`` — the tokens every model that served it spent — from
the attempt's own column.

Release, requeue and cancel are the human's alone: the
database refuses them to every role but the panel's, the Planner's
role cannot perform them, and no agent, loop or timer reaches them. These
three routes and ``agentctl release|requeue|cancel`` are the two — and the
only two — callers of ``queue.release``, ``queue.requeue`` and
``queue.cancel``. The owner's go for a plan
(``POST /api/planning/sessions/<id>/go``) is the one caller of ``queue.go``,
which approves and releases a plan's Tasks in one transaction through the
queue's own SQL functions for a single approval and a single release — the
ones ``queue.approve`` and ``queue.release`` call.

A Task that replaces another (a Replacement) carries the replacement out when
it is released, singly, in the plan's release or in the go: the queue's own
release function cancels or stops the replaced Task and moves its dependents in
the same transaction, and refuses with a sentence of its own when the replaced
Task has a pull request. ``POST /api/planning/sessions/<id>/cancel`` ends a
whole plan in one action (``queue.cancel_plan``).

A claimed or building Task is not cancelled but **stopped**:
``POST /api/tasks/<int:id>/stop`` files the human's stop request, bound to the
claim epoch the Task view showed (``queue.request_stop``). The Scheduler that
holds the execution reads it at its next Worker boundary and ends it — the
Worker that is running finishes its turn first. A request for an epoch the Task
no longer runs does nothing. Every request is a row of ``stop_requests``,
granted or refused, and a ``human.stop`` event: the audit. The Planner's role
cannot file one. A cancel of a running Task is answered with that offer — the
epoch a Stop Request would be bound to — and not with a bare refusal.

A failed Task a Planner session filed is offered **re-plan** beside requeue:
``POST /api/tasks/<int:id>/replan`` hands its failure to the Planner, in one
turn of the Task's own session — a new one when that is archived — with a
message the system writes (``agentctl/replan.py``; TPH starts the turn and
writes the message, under the Planner's role). The route and ``agentctl
replan`` call the same function, ``replan.request``, which records the owner's
decision of the kind "re-plan" once TPH started the turn; a refusal — a Task
that is not failed, one no Planner session filed, a Replacement already waiting
for the owner's go, a turn running, a question open — is TPH's own sentence.
It moves no Task: the Planner may file the re-cut as parked drafts, and only
the owner's go on a Replacement cancels the failed Task. The Task view says
under ``replan`` whether it is offered.

An action on a Task in the wrong state is reported, never forced: the
functions are compare-and-set in SQL, and a refusal is the Task's current
state. No code here updates ``tasks`` directly.
"""

from __future__ import annotations

import json
import re

from psycopg.types.json import Jsonb

from agentctl import (conflicts, debuglog, evidence, history, projects, queue, replan,
                      spec, spec_hint, stages, starter, status)

from ..app import Response

COMPONENT = "panel"

#: The profiles directory ``plan_from_intent`` validates a Stage's profile
#: against — the same one ``create_task`` passes.
PROFILES_DIR = "profiles"

# --- one Task, as the built view renders it ------------------------------

# The Task's project answers its slug, as the board's cards do.
_PROJECT_SLUG = "SELECT slug FROM projects WHERE id = %s"

# The Tasks this one waits on, and the Tasks waiting on it, each as the view's
# {id, title, state} (the Blocking Relations).
_BLOCKERS = (
    "SELECT b.id, b.title, b.state FROM task_dependencies d"
    " JOIN tasks b ON b.id = d.blocker_id WHERE d.blocked_id = %s ORDER BY b.id"
)

_BLOCKING = (
    "SELECT t.id, t.title, t.state FROM task_dependencies d"
    " JOIN tasks t ON t.id = d.blocked_id WHERE d.blocker_id = %s ORDER BY t.id"
)

# The Task this one replaces, and the Tasks that replace it, each as
# {id, title, state}: what the owner approves with a Replacement, and what its
# release will end.
_REPLACES = ("SELECT r.id, r.title, r.state FROM tasks t JOIN tasks r"
             " ON r.id = t.replaces WHERE t.id = %s")

_REPLACED_BY = ("SELECT t.id, t.title, t.state FROM tasks t WHERE t.replaces = %s"
                " ORDER BY t.id")

# What each model spent on each of the Task's attempts. The column is
# read here, by attempt id, because that part of the *Panel views* contract is
# this route's to answer; ``agentctl/history.py`` is the source of the rest of
# an attempt. A row written before the column
# existed carries the migration's default, the empty object.
_MODEL_USAGE = "SELECT id, model_usage FROM attempts WHERE task_id = %s"

# The three actions the human performs. Their order here is the order the
# routes are registered in; nothing else in the panel may offer a fourth.
HUMAN_ACTIONS = ("release", "requeue", "cancel", "prove", "revise")

HUMAN_CALLS = {"release": queue.release,
               "requeue": queue.requeue,
               "cancel": queue.cancel,
               # Ask the merge queue to prove the Task's branch on today's
               # default branch. It files a request and merges nothing.
               "prove": lambda connection, task_id, actor:
                   queue.request_proof(connection, task_id, actor) is not None,
               # Bring a Task that is not running back to `parked`, as a draft
               # whose specification may be changed and approved again.
               "revise": queue.revise}


def _ts(value):
    """A timestamp as the contract's ISO 8601 string, or None.

    The history returns raw datetimes and the queue's rows do too; the
    panel's JSON carries strings (the *Panel views* contract), exactly as the
    board's cards do.
    """
    return None if value is None else value.isoformat()


def _kind(row) -> str:
    """The Task's kind: the column's value where the column exists, else code.

    A row without ``tasks.kind`` is a code Task.
    """
    return row.get("kind") or "code"


def _relations(connection, sql, task_id) -> list[dict]:
    return [{"id": row[0], "title": row[1], "state": row[2]}
            for row in connection.execute(sql, (task_id,)).fetchall()]


def _replaced(connection, task_id) -> dict | None:
    """The Task ``task_id`` replaces, as {id, title, state}, or None."""
    found = _relations(connection, _REPLACES, task_id)
    return found[0] if found else None


def _usage(counts) -> dict:
    """One attempt's ``model_usage`` as the contract's shape.

    The column holds ``{model: {"tokens_in", "tokens_out"}}`` — the view's own
    contract — and rows written before ``queue.usage_fact`` hold the bare
    pair ``[tokens_in, tokens_out]``, which is answered in the same shape. A row written before the
    column existed carries the empty object, and so does an attempt no model
    served.
    """
    if not isinstance(counts, dict):
        return {}
    shaped = {}
    for model, pair in counts.items():
        if isinstance(pair, dict):
            tokens_in, tokens_out = pair.get("tokens_in"), pair.get("tokens_out")
        elif isinstance(pair, (list, tuple)) and len(pair) >= 2:
            tokens_in, tokens_out = pair[0], pair[1]
        else:
            continue
        shaped[str(model)] = {"tokens_in": tokens_in, "tokens_out": tokens_out}
        if isinstance(pair, dict):
            # The part spent in requests over the model's price tier, when
            # the row recorded one: the same names the column carries.
            shaped[str(model)].update(
                {key: pair[key] for key in ("tokens_in_above", "tokens_out_above")
                 if pair.get(key)})
    return shaped


def _usage_by_attempt(connection, task_id) -> dict:
    """``{attempt id: {model: {"tokens_in", "tokens_out"}}}`` for one Task."""
    return {row[0]: _usage(row[1]) for row in
            connection.execute(_MODEL_USAGE, (task_id,)).fetchall()}


def _task(row, slug) -> dict:
    """One Task, with exactly the keys the *Panel views* contract lists.

    ``skills`` is the approved Worker skills the Planner named when it
    filed the Task, in the order given, and ``[]`` when it named none. The view
    draws the names and, for the empty list, says the Task takes every active
    skill for its Stage types — the rule such a Task has always had.
    """
    return {
        "id": row["id"],
        "project": slug,
        "title": row["title"],
        "body": row["body"],
        "state": row["state"],
        "kind": _kind(row),
        "type": row.get("task_type") or spec.FEATURE,
        "priority": row["priority"],
        "created_by": row["created_by"],
        "created_at": _ts(row["created_at"]),
        "released_at": _ts(row["released_at"]),
        "updated_at": _ts(row["updated_at"]),
        "branch": row["branch"],
        "pr_number": row["pr_number"],
        "pr_url": row["pr_url"],
        "failure_reason": row["failure_reason"],
        "skills": list(row.get("skills") or ()),
        # The hint "possible Specification problem" the failure that ended
        # the Task carried — its words and what it rests on — or None: never
        # one an earlier execution left.
        "specification_hint": spec_hint.current(row.get("specification_hint"),
                                                state=row["state"],
                                                claim_epoch=row.get("claim_epoch")),
    }


def _attempt(entry, usage) -> dict:
    """One attempt, with exactly the contract's keys and its times as strings.

    ``flags`` is the names ``textscan`` raised on this attempt's
    Failure Report, read out of the attempt's ``evidence`` and beside the
    ``failure_report`` they describe. The list is
    a report — an attempt with none answers ``[]``, and nothing here changes the
    outcome, the reason or a Task's state.
    """
    return {
        "id": entry["id"],
        "stage": entry["stage"],       # the Stage's type, not its id
        "worker": entry["worker"],     # the Worker's ordinal
        "attempt_no": entry["attempt_no"],
        "outcome": entry["outcome"],
        "reason": entry["reason"],
        "tests_total": entry["tests_total"],
        "tests_failed": entry["tests_failed"],
        "tests_errors": entry["tests_errors"],
        "tokens_in": entry["tokens_in"],
        "tokens_out": entry["tokens_out"],
        "model_id": entry["model_id"],
        "started_at": _ts(entry["started_at"]),
        "finished_at": _ts(entry["finished_at"]),
        "duration_ms": entry["duration_ms"],
        "failure_report": entry["failure_report"],
        "flags": list((entry.get("evidence") or {}).get("flags") or []),
        # The holdout Worker's attempt: outside the plan, so it has no Stage.
        "holdout": bool((entry.get("evidence") or {}).get("holdout")),
        "skills": list(entry["skills"]),  # empty until the column exists
        "model_usage": usage,             # {} before the column existed
    }


def _execution(entry, usage) -> dict:
    """One execution of the history's timeline, serialised for the view.

    ``finished_at`` is already the history's answer: None for the Task's
    current epoch while it is claimed or building.
    """
    return {
        "epoch": entry["epoch"],
        "started_at": _ts(entry["started_at"]),
        "finished_at": _ts(entry["finished_at"]),
        "attempts": [_attempt(attempt, usage.get(attempt["id"], {}))
                     for attempt in entry["attempts"]],
        "transitions": [
            {"ts": _ts(item["ts"]), "from": item["from"], "to": item["to"],
             "actor": item["actor"]}
            for item in entry["transitions"]
        ],
    }


def _stop_view(row, requests) -> dict:
    """What the Task view needs to stop the Task, and every stop asked so far.

    ``epoch`` is the execution a stop would be bound to — the claim epoch of a
    claimed or building Task, else None, because only those can be stopped.
    """
    running = row["state"] in ("claimed", "building")
    return {
        "epoch": row["claim_epoch"] if running else None,
        "requests": [{**request,
                      "requested_at": _ts(request["requested_at"]),
                      "honoured_at": _ts(request["honoured_at"])}
                     for request in requests],
    }


def _not_found(task_id) -> Response:
    return Response.json({"ok": False, "error": f"Task {task_id} not found"}, 404)


def _view_handler(deps):
    def handle(request) -> Response:
        task_id = request.params["id"]
        with deps.db() as connection:
            row = queue.task(connection, task_id)
            if row is None:
                response = _not_found(task_id)
            else:
                slug = connection.execute(
                    _PROJECT_SLUG, (row["project_id"],)).fetchone()[0]
                task = _task(row, slug)
                task["blockers"] = _relations(connection, _BLOCKERS, task_id)
                task["blocking"] = _relations(connection, _BLOCKING, task_id)
                task["replaces"] = _replaced(connection, task_id)
                task["replaced_by"] = _relations(connection, _REPLACED_BY, task_id)
                # The open Tasks that change a file this one changes too, and
                # that no Blocking Relation orders it with: a warning for the
                # human who will merge both, and nothing the queue acts on.
                task["conflicts"] = conflicts.for_task(connection, task_id)
                usage = _usage_by_attempt(connection, task_id)
                response = Response.json({
                    "task": task,
                    # The Evidence Package of every execution so far: what
                    # the pull request's root is checked against.
                    "evidence": evidence.packages(project=row["project_id"],
                                                  task=task_id),
                    # What the merge queue was asked about this Task, and
                    # what it answered.
                    "proofs": [{**proof, "requested_at": _ts(proof["requested_at"]),
                                "finished_at": _ts(proof["finished_at"])}
                               for proof in queue.proofs(connection, task_id)],
                    "plan": queue.plan(connection, task_id),
                    # Where the specification stands: its hash, the version in
                    # force, every approval so far, and what stands in the way
                    # of the next one.
                    "spec": _spec_view(connection, task_id, row, slug),
                    "executions": [_execution(entry, usage) for entry
                                   in history.timeline(connection, task_id)],
                    # The human's stop: the epoch a request would be bound
                    # to, and every request filed, granted or not.
                    "stop": _stop_view(row, queue.stop_requests(connection, task_id)),
                    # Whether the owner is offered re-plan: a failed Task a
                    # Planner session filed, and the session it would go to.
                    "replan": replan.offer(row),
                    # The project's starter pull request, while its files are
                    # not on the default branch: the Task runs without the
                    # model and the documentation until they are.
                    "starter": _starter_view(connection, row["project_id"]),
                })
        debuglog.emit(COMPONENT, "panel.task_view", task=task_id,
                      ok=response.status == 200)
        return response

    return handle


def _starter_view(connection, project_id) -> dict | None:
    """What the Task view says about the project's starter pull request, or None.

    A read that fails says nothing rather than taking the Task view down.
    """
    try:
        docs, architecture = starter.sections(connection, project_id)
        return starter.notice(starter.record(connection, project_id), docs,
                              architecture)
    except Exception as error:  # noqa: BLE001 — the view stands without it
        try:
            connection.rollback()
        except Exception:
            pass
        debuglog.emit(COMPONENT, "panel.starter_unread", project=project_id,
                      error=f"{type(error).__name__}: {error}")
        return None


def _protected_named(connection, task_id, slug) -> list[str]:
    """The Protected Paths this Task's implementation Workers are given."""
    return spec.protected_named(queue.plan(connection, task_id),
                                projects.protected_for(slug))


def _spec_view(connection, task_id, row, slug) -> dict:
    view = spec.state(connection, task_id, task=row)
    view["open_questions"] = spec.open_questions(connection, task_id)
    view["protected_named"] = _protected_named(connection, task_id, slug)
    return view


def _approve_handler(deps):
    """``POST /api/tasks/<id>/approve`` — the owner approves the specification.

    The body names the ``sha256`` the human read (the Task view's
    ``spec.sha256``); a specification that is no longer that one is refused
    with 409, and so is whatever ``tomsquad_approve_spec`` refuses — a Task
    that is not parked, an open question of the Planner — in its own sentence.
    A `protected` Task's approval also carries ``protected_paths``: exactly the
    Protected Paths the Task names, said back by the human.
    """

    def handle(request) -> Response:
        task_id = request.params["id"]
        data, refusal = _object_body(request)
        if refusal is not None:
            return refusal
        read = data.get("sha256")
        if not isinstance(read, str) or not read.strip():
            return _refusal("`sha256` is required: the hash of the specification"
                            " that was read")
        with deps.db() as connection:
            row = queue.task(connection, task_id)
            if row is None:
                return _not_found(task_id)
            slug = connection.execute(
                _PROJECT_SLUG, (row["project_id"],)).fetchone()[0]
            current = spec.state(connection, task_id, task=row)
            named = _protected_named(connection, task_id, slug)
            allowed = data.get("protected_paths") or []
            if current["sha256"] != read.strip():
                response = _refusal(
                    f"the specification of Task {task_id} changed since it was"
                    f" read — read it again", 409)
            elif row["task_type"] == spec.PROTECTED and sorted(allowed) != sorted(named):
                response = _refusal(
                    f"Task {task_id} changes protected paths — the approval must"
                    f" name exactly them: {', '.join(named) or '(none)'}", 409)
            else:
                try:
                    version = queue.approve(
                        connection, task_id, "panel",
                        protected=named if row["task_type"] == spec.PROTECTED else ())
                    response = Response.json({"ok": True, "version": version,
                                              "sha256": current["sha256"]})
                except queue.SpecRefused as refused:
                    response = _refusal(str(refused), 409)
        debuglog.emit(COMPONENT, "panel.action", action="approve", task=task_id,
                      ok=response.status == 200)
        return response

    return handle


def _release_refusal(connection, task_id, state) -> str:
    """Why a release was refused: the state, or the draft it would release."""
    if state == "parked" and not spec.state(connection, task_id)["approved"]:
        return (f"Task {task_id}'s specification is not approved — approve it"
                f" first, and again after every change")
    return f"Task {task_id} is {state}"


def _state(connection, task_id):
    """The Task's state, or None when the queue holds no such Task."""
    task = queue.task(connection, task_id)
    return None if task is None else task["state"]


def _unknown(task_id) -> Response:
    return Response.json({"ok": False, "error": f"Task {task_id} is unknown"}, 404)


# --- the Filed rail, and the human's edit of a parked Task --------------
#
# Beside the conversation, the rail lists the Tasks the session filed — one row
# of ``tasks`` per Task, newest first — and the same Task can be edited from the
# Board's drawer. The read is the panel's own role's; the write is the human's
# own function (``0029_human_edit_parked.sql``), which refuses a Task that is not
# parked and which no other role may execute.
#
# **The edit is validated exactly as ``create_task`` validates.** The route
# rebuilds the Task's *intent* — the fields a call names, the Task's own values
# for the fields it leaves out — and runs it through ``stages.plan_from_intent``
# and ``stages.validate_plan``, the two functions behind the
# Planner's own door, so an edit cannot store a plan a create would have refused
# and every problem arrives at once. Nothing is written before that
# validation has passed.

#: The fields a call may change, and the Task's own value supplies the rest.
#: ``project``, ``kind`` and ``planner_key`` are deliberately absent: an edit
#: moves no Task to another project, changes no Task's kind, and claims no
#: duplicate guard — the same list the Planner's update has, one name
#: shorter (``size`` is not here because every Stage's profile is pinned).
EDIT_FIELDS = ("title", "goal", "acceptance_criteria", "test_paths", "impl_paths",
               "review", "acceptance", "priority")

#: A uuid, as ``planner_sessions.id`` is generated. A value that is not one
#: cannot name a session, so the route answers its own 404 rather than handing a
#: malformed uuid to PostgreSQL.
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}"
                   r"-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

_SESSION = ("SELECT ps.project_id, ps.title, ps.archived_at, p.slug"
            " FROM planner_sessions ps JOIN projects p ON p.id = ps.project_id"
            " WHERE ps.id = %s")

#: The Tasks one session filed, and the plan each one holds, newest first.
_FILED_TASKS = ("SELECT id, title, state, body, acceptance, priority"
                " FROM tasks WHERE planner_session = %s ORDER BY id DESC")

#: The Tasks a Task waits on, by id: the order a plan is built and merged in.
_BLOCKER_IDS = ("SELECT blocker_id FROM task_dependencies WHERE blocked_id = %s"
                " ORDER BY blocker_id")

_FILED_PLAN = ("SELECT s.ordinal, s.type, w.profile, w.paths FROM task_stages s"
               " JOIN task_workers w ON w.stage_id = s.id WHERE s.task_id = %s"
               " ORDER BY s.ordinal, w.ordinal")

_CURRENT = ("SELECT t.title, t.body, t.acceptance, t.priority, t.state,"
            " t.project_id, p.slug, t.task_type FROM tasks t JOIN projects p"
            " ON p.id = t.project_id WHERE t.id = %s")


def _refusal(message: str, status: int = 400) -> Response:
    """A route's own error, in the panel's shape (``{"ok": false, ...}``)."""
    return Response.json({"ok": False, "error": message}, status)


class _Refused(ValueError):
    """A value this route refuses, carrying the status its answer uses."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _object_body(request):
    """``(data, refusal)``: the JSON object a POST carries, or why it is refused.

    The router never reads a body for a route; a body that is not a JSON object
    is this route's own 400, exactly as ``planner_panel/routes/docs.py`` answers
    one.
    """
    if not request.body:
        return {}, None
    try:
        data = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, _refusal("the body must be a JSON object")
    if not isinstance(data, dict):
        return None, _refusal("the body must be a JSON object")
    return data, None


def _optional_text(args, name: str):
    """One optional string field, or ``None`` when the call does not name it.

    A value given must be a non-empty string: an empty title or an empty
    Acceptance Command is a mistake this answers by name rather than a field
    silently emptied.
    """
    raw = args.get(name)
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise _Refused(f"`{name}` must be a non-empty string")
    return raw.strip()


def _paths(args, name: str):
    """One optional path list, as ``plan_from_intent`` takes it.

    Absent means "keep the Task's own list"; present and empty is a value the
    caller gave, and the validator is the one that says a Worker needs a path.
    """
    raw = args.get(name)
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise _Refused(f"`{name}` must be a list of path strings")
    return [str(entry).strip() for entry in raw if str(entry).strip()]


def _criteria(args):
    """The optional ``acceptance_criteria`` list, as ``render_body`` takes it."""
    raw = args.get("acceptance_criteria")
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise _Refused("`acceptance_criteria` must be a list of strings")
    return [str(entry) for entry in raw]


def _review(args):
    """The optional ``review`` flag: whether the reviewer precedes the Reporter."""
    raw = args.get("review")
    if raw is None:
        return None
    if not isinstance(raw, bool):
        raise _Refused("`review` must be true or false")
    return raw


def _priority(args):
    """The optional ``priority``, as an integer (a dialog sends its text)."""
    raw = args.get("priority")
    if raw is None or raw == "":
        return None
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        raise _Refused("`priority` must be a whole number") from None


def _body_parts(body: str) -> tuple[str, list[str]]:
    """``(goal, acceptance_criteria)`` read back out of a rendered body.

    A code Task's body is ``stages.render_body(goal, criteria)``, so the
    two are recoverable from it exactly: the goal is what stands between
    ``## Goal`` and the next heading, and each criterion is one ``- `` line under
    ``## Acceptance criteria``. The rail sends both back when the human changes
    neither, which is what keeps the body byte-identical.
    """
    goal: list[str] = []
    criteria: list[str] = []
    section = None
    for line in (body or "").splitlines():
        stripped = line.strip()
        if stripped == "## Goal":
            section = "goal"
            continue
        if stripped == "## Acceptance criteria":
            section = "criteria"
            continue
        if stripped.startswith("## "):
            section = None
            continue
        if section == "goal":
            goal.append(line)
        elif section == "criteria" and stripped.startswith("- "):
            criteria.append(stripped[2:])
    return "\n".join(goal).strip(), criteria


def _current_intent(connection, task_id) -> dict:
    """The Task's own intent, read back from its plan and its body.

    The fields a call does not name keep the Task's values, and the ones a plan
    cannot express are read from the Task's row: the paths and profiles from its
    own Stages, ``review`` from whether the report Stage holds the reviewer, and
    the goal and criteria from the rendered body.

    A plan ``plan_from_intent`` did not write cannot be read back, and is refused
    rather than half-read — the same rule the Planner's ``_parked_task_intent``
    applies, because the tool would otherwise silently drop Workers it cannot
    express.
    """
    rows = connection.execute(_FILED_PLAN, (task_id,)).fetchall()
    by_stage: dict[str, list[tuple[str, list[str]]]] = {}
    order: list[str] = []
    for _ordinal, stage_type, profile, paths in rows:
        if stage_type not in by_stage:
            by_stage[stage_type] = []
            order.append(stage_type)
        by_stage[stage_type].append((profile, list(paths)))

    trouble = None
    if order == list(stages.UNTESTED_STAGE_TYPES):
        # A refactor, or a protected Task with no tests of its own: no test
        # Stage, and so no test paths and no test profile to read back.
        order = list(stages.PLAN_STAGE_TYPES)
        by_stage["test"] = [(None, [])]
    if order != list(stages.PLAN_STAGE_TYPES):
        trouble = "its Stages are " + (" and ".join(order) or "none")
    elif (len(by_stage["test"]) != 1 or len(by_stage["implementation"]) != 1):
        trouble = "a Stage holds more than one Worker"
    elif stages.report_roles(worker[0] for worker in by_stage["report"]) is None:
        trouble = ("its report Stage is not the cross-check and the reviewer"
                   " before the one Reporter")
    if trouble is not None:
        raise _Refused(
            f"Task {task_id}'s plan is not the three Stages `plan_from_intent`"
            f" writes ({trouble}), so this editor cannot read it", 409)

    return {
        "test_paths": list(by_stage["test"][0][1]),
        "impl_paths": list(by_stage["implementation"][0][1]),
        "profiles": {stage_type: profile for stage_type, profile in (
            ("test", by_stage["test"][0][0]),
            ("implementation", by_stage["implementation"][0][0]),
            ("report", by_stage["report"][-1][0])) if profile is not None},
        "review": stages.report_roles(
            worker[0] for worker in by_stage["report"])["review"],
        # The editor has no field for it: an edit keeps the cross-check the
        # Task's plan holds.
        "crosscheck": stages.report_roles(
            worker[0] for worker in by_stage["report"])["crosscheck"],
    }


def _edit_handler(deps):
    """``POST /api/tasks/<id>/edit`` — the human's edit of a parked Task.

    The Task's state is read first, so a Task that is not parked is refused with
    the state it is in (409, as the three actions are) before any field is looked
    at; then the intent is rebuilt, validated and only then written, through
    ``tomsquad_edit_parked``.
    """

    def handle(request) -> Response:
        task_id = request.params["id"]
        data, refusal = _object_body(request)
        if refusal is not None:
            return refusal
        with deps.db() as connection:
            row = connection.execute(_CURRENT, (task_id,)).fetchone()
            if row is None:
                return _not_found(task_id)
            state = row[4]
            if state != "parked":
                return _refusal(f"Task {task_id} is {state}", 409)
            try:
                intent, title, body, acceptance, priority = _edited(
                    connection, task_id, row, data)
            except _Refused as error:
                return _refusal(str(error), error.status)
            except stages.StagesError as error:
                # Every problem the plan has, at once.
                return Response.json(
                    {"ok": False,
                     "error": "the plan is invalid",
                     "problems": list(error.problems)}, 400)

            changed = connection.execute(
                "SELECT tomsquad_edit_parked(%s, %s, %s, %s, %s, %s, %s)",
                (task_id, title, body, acceptance,
                 Jsonb(intent["plan"]), priority, "panel")).fetchone()[0]
            if changed and intent["type"] != row[7]:
                connection.execute("SELECT tomsquad_set_task_type(%s, %s, %s)",
                                   (task_id, intent["type"], "panel"))
            connection.commit()
            if not changed:
                current = _state(connection, task_id)
                return _refusal(f"Task {task_id} is {current}", 409)
        debuglog.emit(COMPONENT, "panel.task_edited", task=task_id,
                      project=row[5], state=state, changed=list(data))
        return Response.json({"ok": True})

    return handle


def _edited(connection, task_id, row, data: dict):
    """``(intent, title, body, acceptance, priority)`` — validated, not yet written.

    Raises ``stages.StagesError`` when the plan is invalid; the caller answers
    every problem without having written anything.
    """
    title, body, acceptance, priority, _state, _project_id, slug, task_type = row
    implied = _current_intent(connection, task_id)
    new_type = _optional_text(data, "type") or task_type

    new_title = _optional_text(data, "title") or title
    goal = _optional_text(data, "goal")
    criteria = _criteria(data)
    if (goal is None) != (criteria is None):
        raise _Refused(
            "`goal` and `acceptance_criteria` are one body — the Task's body is"
            " rendered from the two together, so give both or neither")
    if goal is None:
        new_body = body
    else:
        # The intended architecture and the new units the Task states are
        # sections of the body the server writes, not of the goal: an edit of
        # the goal keeps them as the Task holds them.
        new_body = stages.with_new_units(
            stages.with_intended(stages.render_body(goal, criteria, previous=body),
                                 stages.intended_of(body)),
            stages.new_units_of(body))

    # The fields the call names replace what the Task holds, and the fields it
    # does not name keep it — the Planner update's own rule at the human's door.
    test_paths = _paths(data, "test_paths")
    impl_paths = _paths(data, "impl_paths")
    new_review = _review(data)
    new_acceptance = _optional_text(data, "acceptance")
    new_priority = _priority(data)
    intent = {
        "type": new_type,
        "test_paths": (implied["test_paths"] if test_paths is None
                       else test_paths),
        "impl_paths": (implied["impl_paths"] if impl_paths is None
                       else impl_paths),
        # Every Stage's profile is pinned below, so `size` can no longer choose
        # one: it is handed on as absent.
        "size": None,
        "review": (implied["review"] if new_review is None else new_review),
        "crosscheck": implied["crosscheck"],
        "profiles": implied["profiles"],
        "acceptance": acceptance if new_acceptance is None else new_acceptance,
        "selector": None,
    }
    # A `protected` Task must name a Protected Path of this project, so the
    # project's list is read for it; every other type is planned as it was.
    protected = (projects.protected_for(slug)
                 if new_type == spec.PROTECTED else ())
    plan, valid_acceptance = stages.plan_from_intent(
        intent, profiles_dir=PROFILES_DIR, protected=protected)
    intent["plan"] = plan
    intent["type"] = stages.intent_type(intent)
    return (intent, new_title, new_body, valid_acceptance,
            priority if new_priority is None else new_priority)


def _filed(connection, session: str) -> list[dict]:
    """One session's Tasks, newest first, each as the rail renders it."""
    tasks = []
    for task_id, title, state, body, acceptance, _priority in connection.execute(
            _FILED_TASKS, (session,)).fetchall():
        rows = connection.execute(_FILED_PLAN, (task_id,)).fetchall()
        by_stage: dict[str, list[dict]] = {}
        for _ordinal, stage_type, profile, paths in rows:
            by_stage.setdefault(stage_type, []).append(
                {"profile": profile, "paths": list(paths)})
        review = any(entry["profile"] == stages.REVIEWER_PROFILE
                     for entry in by_stage.get("report", []))
        crosscheck = any(entry["profile"] == stages.CROSSCHECK_PROFILE
                         for entry in by_stage.get("report", []))
        # Where the specification stands, so the rail can offer the plan's one
        # approval with the hash of every draft the owner read.
        standing = spec.state(connection, task_id)
        tasks.append({
            "id": task_id,
            "title": title,
            "state": state,
            "body": body,
            "acceptance": acceptance,
            "test_paths": by_stage.get("test", []),
            "impl_paths": by_stage.get("implementation", []),
            "review": review,
            "crosscheck": crosscheck,
            "type": standing["type"],
            "spec": {"sha256": standing["sha256"],
                     "approved": standing["approved"]},
            "blockers": [row[0] for row in connection.execute(
                _BLOCKER_IDS, (task_id,)).fetchall()],
            # The Task its release will end, when it is a Replacement.
            "replaces": _replaced(connection, task_id),
        })
    return tasks


def _session_tasks_handler(deps):
    """``GET /api/planning/sessions/<id>/tasks`` — the rail's own read.

    The session must be one the Queue holds: an id that is not a uuid and one no
    row names are both this route's 404, so the rail can say the session is gone
    rather than render an empty list that would read as "it filed nothing".
    """

    def handle(request) -> Response:
        session = request.params["session"]
        if not _UUID.match(session or ""):
            return _refusal(f"Session {session} not found", 404)
        with deps.db() as connection:
            found = connection.execute(_SESSION, (session,)).fetchone()
            if found is None:
                return _refusal(f"Session {session} not found", 404)
            project_id, title, archived_at, slug = found
            tasks = _filed(connection, session)
        debuglog.emit(COMPONENT, "panel.session_tasks", project=project_id,
                      session=session, tasks=len(tasks))
        return Response.json({
            "session": session,
            "title": title,
            "archived_at": _ts(archived_at),
            "project": slug,
            "tasks": tasks,
        })

    return handle


# --- the plan's actions -------------------------------------------------------
#
# A plan is the Tasks one Planner session filed. The owner's go approves and
# releases a plan of N Tasks with one action instead of 2 × N; approving alone
# and releasing alone stay, one action each. Nothing else changes: each Task is
# approved and released by the queue's own SQL functions, the ones a single
# approval and a single release call, so the queue's own refusals and the audit
# are those of N single actions. The go runs both in one transaction
# (``queue.go``); the other two go through ``queue.approve`` and
# ``queue.release``, Task by Task. None of them merges anything.

_PLAN_PARKED = ("SELECT id FROM tasks WHERE planner_session = %s"
                " AND state = 'parked' ORDER BY id")


def _session_or_404(connection, session):
    """``(found, refusal)``: the session's row, or this route's own 404."""
    if not _UUID.match(session or ""):
        return None, _refusal(f"Session {session} not found", 404)
    found = connection.execute(_SESSION, (session,)).fetchone()
    if found is None:
        return None, _refusal(f"Session {session} not found", 404)
    return found, None


def _plan_refusal(problems: list[str]) -> Response:
    return Response.json({"ok": False, "error": problems[0],
                          "problems": problems}, 409)


def _plan_approve_handler(deps):
    """``POST /api/planning/sessions/<id>/approve`` — one approval for a plan.

    The body's ``specs`` names every parked draft of the plan with the
    ``sha256`` of the specification that was read: ``{"<task id>": "<sha256>"}``.
    It does not replace the reading — it is the proof of it, Task by Task, as a
    single approval's hash is. Every problem refuses the whole approval and
    names itself: a draft that is not named, a hash that is no longer the
    queue's, a Task that is not a parked draft of this plan, an open question of
    the Planner, and a `protected` Task, whose approval says its Protected Paths
    back and is therefore never part of a plan's.
    """

    def handle(request) -> Response:
        session = request.params["session"]
        data, refusal = _object_body(request)
        if refusal is not None:
            return refusal
        read = data.get("specs")
        if not isinstance(read, dict) or not all(
                isinstance(value, str) for value in read.values()):
            return _refusal("`specs` is required: the hash of every draft that was"
                            " read, as {\"<task id>\": \"<sha256>\"}")
        with deps.db() as connection:
            _found, refusal = _session_or_404(connection, session)
            if refusal is not None:
                return refusal
            drafts = {}
            for (task_id,) in connection.execute(_PLAN_PARKED, (session,)).fetchall():
                standing = spec.state(connection, task_id)
                if not standing["approved"]:
                    drafts[task_id] = standing
            problems = _plan_approval_problems(connection, drafts, read)
            approved = []
            if not drafts and not problems:
                response = _refusal("nothing to approve: no Task of this plan is a"
                                    " parked draft", 409)
            elif problems:
                response = _plan_refusal(problems)
            else:
                response = None
                for task_id in sorted(drafts):
                    try:
                        version = queue.approve(connection, task_id, "panel")
                    except queue.SpecRefused as refused:
                        response = Response.json(
                            {"ok": False, "error": str(refused),
                             "problems": [str(refused)], "approved": approved}, 409)
                        break
                    approved.append({"task": task_id, "version": version,
                                     "sha256": drafts[task_id]["sha256"]})
                if response is None:
                    response = Response.json({"ok": True, "approved": approved})
        debuglog.emit(COMPONENT, "panel.action", action="plan_approve",
                      session=session, tasks=[entry["task"] for entry in approved],
                      ok=response.status == 200)
        return response

    return handle


def _plan_approval_problems(connection, drafts: dict, read: dict) -> list[str]:
    """Everything that refuses a plan's approval, each in one sentence."""
    problems = []
    for name in sorted(read):
        if not name.isdigit() or int(name) not in drafts:
            problems.append(f"Task {name} is not a parked draft of this plan")
    questions: list[str] = []
    for task_id, standing in sorted(drafts.items()):
        named = read.get(str(task_id))
        if named is None:
            problems.append(
                f"Task {task_id} is not named — the approval names every draft of"
                f" the plan with the hash of the specification that was read")
        elif named.strip() != standing["sha256"]:
            problems.append(f"the specification of Task {task_id} changed since it"
                            f" was read — read it again")
        if standing["type"] == spec.PROTECTED:
            problems.append(
                f"Task {task_id} changes protected paths — approve it by itself,"
                f" where the approval names exactly those paths")
        for question in spec.open_questions(connection, task_id):
            if question not in questions:
                questions.append(question)
    if questions:
        problems.append("the Planner has open questions — answer them first: "
                        + "; ".join(questions))
    return problems


def _plan_release_handler(deps):
    """``POST /api/planning/sessions/<id>/release`` — one release for a plan.

    Every parked Task of the plan is released, in Task order, and only when all
    of them are approved — except one that another parked Task of the plan
    replaces, which that Replacement's release ends, and which the answer names
    under ``replaced``: a plan with a draft in it is refused whole, so a
    release never queues half of what was planned together. Which Task runs
    when is the queue's own rule — a Task that waits on another is queued and
    not workable until its blocker is done.
    """

    def handle(request) -> Response:
        session = request.params["session"]
        released: list[int] = []
        with deps.db() as connection:
            _found, refusal = _session_or_404(connection, session)
            if refusal is not None:
                return refusal
            parked = [row[0] for row in
                      connection.execute(_PLAN_PARKED, (session,)).fetchall()]
            # A parked Task another parked Task of the plan replaces is not
            # released: its Replacement's release ends it, and releasing it
            # first would queue it, workable for a moment, only to cancel it.
            # The answer names it under `replaced`, as the go's does.
            ended = queue.replaced_among(connection, parked)
            parked = [task_id for task_id in parked if task_id not in ended]
            drafts = [task_id for task_id in parked
                      if not spec.state(connection, task_id)["approved"]]
            if not parked:
                response = _refusal("nothing to release: no Task of this plan is"
                                    " parked", 409)
            elif drafts:
                response = _refusal(
                    f"Task{'s' if len(drafts) > 1 else ''}"
                    f" {', '.join(map(str, drafts))} of this plan"
                    f" {'are drafts' if len(drafts) > 1 else 'is a draft'} —"
                    f" approve the plan first, and again after every change", 409)
            else:
                response = None
                for task_id in parked:
                    try:
                        granted = queue.release(connection, task_id, "panel")
                    except queue.ReleaseRefused as refused:
                        response = Response.json(
                            {"ok": False, "released": released,
                             "error": str(refused)}, 409)
                        break
                    if not granted:
                        current = _state(connection, task_id)
                        response = Response.json(
                            {"ok": False, "released": released,
                             "error": _release_refusal(connection, task_id, current)},
                            409)
                        break
                    released.append(task_id)
                if response is None:
                    answer = {"ok": True, "released": released}
                    replaced = [{"task": task_id, "replaced": found["id"],
                                 "state": found["state"]}
                                for task_id in released
                                for found in [_replaced(connection, task_id)]
                                if found is not None]
                    if replaced:
                        answer["replaced"] = replaced
                    response = Response.json(answer)
        debuglog.emit(COMPONENT, "panel.action", action="plan_release",
                      session=session, tasks=released, ok=response.status == 200)
        return response

    return handle


def _plan_go_handler(deps):
    """``POST /api/planning/sessions/<id>/go`` — the owner's go for a plan.

    One action, all or nothing: every parked draft of the plan approved by the
    hash the owner read and every parked Task of the plan released, in one
    transaction (``queue.go``). The body is the plan approval's,
    ``{"specs": {"<task id>": "<sha256>"}}``, naming every draft — ``{}`` when
    no Task of the plan is a draft. Whatever refuses the plan's approval
    refuses the go, each problem in its own sentence, and so does a release the
    queue refuses; either way nothing was approved or released. A granted go
    answers ``{"ok": true, "approved": [...], "released": [...]}``. It merges
    nothing: every pull request waits for the owner's own merge of it.

    A Task of the plan that replaces another carries the replacement out in the
    same transaction, as its single release does; ``replaced`` in the answer
    says what each did. A replaced Task with a pull request refuses the go, in
    the queue's own sentence.
    """

    def handle(request) -> Response:
        session = request.params["session"]
        data, refusal = _object_body(request)
        if refusal is not None:
            return refusal
        read = data.get("specs")
        if not isinstance(read, dict) or not all(
                isinstance(value, str) for value in read.values()):
            return _refusal("`specs` is required: the hash of every draft that was"
                            " read, as {\"<task id>\": \"<sha256>\"}, or {} when the"
                            " plan holds no draft")
        outcome = {"approved": [], "released": [], "replaced": []}
        with deps.db() as connection:
            _found, refusal = _session_or_404(connection, session)
            if refusal is not None:
                return refusal
            parked = [row[0] for row in
                      connection.execute(_PLAN_PARKED, (session,)).fetchall()]
            drafts = {}
            for task_id in parked:
                standing = spec.state(connection, task_id)
                if not standing["approved"]:
                    drafts[task_id] = standing
            problems = _plan_approval_problems(connection, drafts, read)
            if not parked and not problems:
                response = _refusal("nothing to approve or release: no Task of this"
                                    " plan is parked", 409)
            elif problems:
                response = _plan_refusal(problems)
            else:
                try:
                    outcome = queue.go(
                        connection, {task_id: read[str(task_id)] for task_id in drafts},
                        parked, "panel")
                    response = Response.json({"ok": True, **outcome})
                except queue.GoRefused as refused:
                    # The go was rolled back whole. A release the queue refused
                    # is said as a single release's refusal is: the Task's state,
                    # or the draft it became meanwhile.
                    current = (_state(connection, refused.task)
                               if refused.step == "release" and not refused.stated
                               else None)
                    response = _plan_refusal(
                        [_release_refusal(connection, refused.task, current)
                         if current is not None else str(refused)])
        debuglog.emit(COMPONENT, "panel.action", action="plan_go", session=session,
                      tasks=outcome["released"], ok=response.status == 200)
        return response

    return handle


def _plan_cancel_handler(deps):
    """``POST /api/planning/sessions/<id>/cancel`` — the owner ends a plan.

    One action, in one transaction (``queue.cancel_plan``): every Task of the
    plan that is parked, queued or failed is cancelled, every claimed or
    building one gets a Stop Request for its current epoch, and the ones waiting
    with a pull request — reviewing, or needing a rebase — are named in
    ``left`` and left to the owner. Done and cancelled Tasks are not touched.
    The answer is ``{"ok": true, "cancelled": [ids], "stopped": [{"task",
    "epoch", "request"}], "left": [{"task", "state"}]}``; it merges nothing and
    closes no pull request.
    """

    def handle(request) -> Response:
        session = request.params["session"]
        _data, refusal = _object_body(request)
        if refusal is not None:
            return refusal
        answer = {"cancelled": [], "stopped": [], "left": []}
        with deps.db() as connection:
            found, refusal = _session_or_404(connection, session)
            if refusal is not None:
                return refusal
            answer = queue.cancel_plan(connection, session, "panel")
            response = Response.json({"ok": True, **answer})
        debuglog.emit(COMPONENT, "panel.action", action="plan_cancel",
                      project=found[0], session=session,
                      tasks=answer["cancelled"]
                      + [entry["task"] for entry in answer["stopped"]],
                      ok=response.status == 200)
        return response

    return handle


def _handler(action: str, deps):
    def handle(request) -> Response:
        task_id = request.params["id"]
        with deps.db() as connection:
            state = _state(connection, task_id)
            if state is None:
                response = _unknown(task_id)
            else:
                response = _act(action, connection, task_id)
        debuglog.emit(COMPONENT, "panel.action", action=action, task=task_id,
                      ok=response.status == 200)
        return response

    return handle


#: The states of a Task that runs: it is stopped, not cancelled.
RUNNING = ("claimed", "building")


def _running_refusal(connection, task_id, state) -> Response:
    """The answer to a cancel of a running Task: what to do instead, and the
    epoch a Stop Request would be bound to."""
    epoch = (queue.task(connection, task_id) or {}).get("claim_epoch")
    return Response.json(
        {"ok": False,
         "error": (f"Task {task_id} is {state} — a running Task is stopped, not"
                   f" cancelled: a Stop Request for execution e{epoch} ends it at"
                   f" its next Worker boundary, with no pull request"),
         "stop": {"epoch": epoch}}, 409)


def _act(action: str, connection, task_id) -> Response:
    """One human action on one Task, and the answer the view shows."""
    try:
        granted = HUMAN_CALLS[action](connection, task_id, "panel")
    except queue.ReleaseRefused as refused:
        # The queue said why in its own sentence: a replaced Task that still
        # has a pull request. Nothing was released.
        return Response.json({"ok": False, "error": str(refused)}, 409)
    if granted:
        answer = {"ok": True}
        if action == "cancel":
            # The Tasks now waiting on the cancelled one: a cancelled
            # blocker never releases them, so the answer names them.
            answer["waiting"] = _waiting_on(connection, task_id)
        if action == "release":
            # What the release did to the Task it replaces, if it names one:
            # cancelled, or — while it runs — stopping at its next Worker
            # boundary under the Stop Request for ``epoch``.
            replaced = queue.replaced_now(connection, task_id)
            if replaced is not None:
                answer["replaced"] = replaced
        return Response.json(answer)
    # The SQL function refused: the Task is not in a state this action applies
    # to, and nothing was forced. Report the state it is in, read from the
    # queue.
    current = _state(connection, task_id)
    if current is None:
        return _unknown(task_id)
    if action == "cancel" and current in RUNNING:
        # A running Task is stopped, never cancelled from outside: the answer
        # says so and offers the Stop Request for the epoch the queue holds
        # now, which the view asks the owner to confirm.
        return _running_refusal(connection, task_id, current)
    return Response.json(
        {"ok": False,
         "error": _release_refusal(connection, task_id, current)
         if action == "release" else f"Task {task_id} is {current}"}, 409)


def _waiting_on(connection, task_id) -> list[dict]:
    """The parked or queued Tasks that wait on ``task_id`` while it is dead."""
    waiting = [{"id": entry["id"], "title": entry["title"], "state": entry["state"]}
               for entry in status.stalled(connection, blocker_ids=[task_id])]
    connection.commit()
    return waiting


# --- the human's unlink of a Blocking Relation --------------------------
#
# ``POST /api/tasks/<id>/unlink`` with ``{"blocker": <id>}`` removes the
# relation "Task <id> waits on <blocker>" through ``queue.unlink_blocking``,
# whose SQL function reads the panel's role and writes the audit row. A Task
# that waits on a cancelled blocker is never workable, and a cancelled blocker
# never releases it by itself: this is the person's way out of that.


def _unlink_handler(deps):
    def handle(request) -> Response:
        task_id = request.params["id"]
        data, refusal = _object_body(request)
        blocker = None if refusal else data.get("blocker")
        if isinstance(blocker, str) and blocker.strip().isdigit():
            blocker = int(blocker.strip())
        if refusal is None and (isinstance(blocker, bool) or not isinstance(blocker, int)):
            refusal = _refusal("blocker must be the id of the Task this one waits on")
        if refusal is not None:
            response = refusal
        else:
            with deps.db() as connection:
                if _state(connection, task_id) is None:
                    response = _unknown(task_id)
                else:
                    try:
                        workable = queue.unlink_blocking(connection, task_id,
                                                         blocker, "panel")
                        response = Response.json({"ok": True, "workable": workable})
                    except queue.UnlinkRefused as refused:
                        response = _refusal(str(refused), 409)
        debuglog.emit(COMPONENT, "panel.action", action="unlink", task=task_id,
                      ok=response.status == 200)
        return response

    return handle


def _stop_handler(deps):
    """``POST /api/tasks/<id>/stop`` — the human asks to stop a running Task.

    The body names the ``epoch`` the human saw (the Task view's
    ``stop.epoch``). A granted request answers ``{"ok": true, "request": id}``
    — asking twice for one execution is asking once — and a request that does
    nothing is 409 with the queue's own sentence: the Task is not claimed or
    building, or it runs another execution now. Either way the queue holds the
    row.
    """

    def handle(request) -> Response:
        task_id = request.params["id"]
        data, refusal = _object_body(request)
        if refusal is not None:
            return refusal
        epoch = data.get("epoch")
        if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 1:
            return _refusal("`epoch` must name the execution to stop, as the"
                            " Task view showed it")
        with deps.db() as connection:
            if _state(connection, task_id) is None:
                response = _unknown(task_id)
            else:
                found = queue.request_stop(connection, task_id, epoch, "panel")
                if found is not None:
                    response = Response.json({"ok": True, "request": found,
                                              "epoch": epoch})
                else:
                    filed = queue.stop_requests(connection, task_id)
                    response = Response.json(
                        {"ok": False,
                         "error": (filed[-1]["reason"] if filed else
                                   f"Task {task_id} cannot be stopped")}, 409)
        debuglog.emit(COMPONENT, "panel.action", action="stop", task=task_id,
                      epoch=epoch, ok=response.status == 200)
        return response

    return handle


def _replan_handler(deps):
    """``POST /api/tasks/<id>/replan`` — the owner hands a failed Task to the Planner.

    No body is read. A started turn answers ``{"ok": true, "session", "created"}``
    — ``created`` when the Task's own session was archived and the turn runs in a
    new one; a refusal answers TPH's own sentence with its status (409, 404 for
    an unknown Task, 502 when TPH cannot be reached). It reads no database
    itself: TPH reads the Queue under the Planner's role.
    """

    def handle(request) -> Response:
        task_id = request.params["id"]
        try:
            answer = replan.request(task_id, "panel")
            response = Response.json({"ok": True, "task": answer.get("task", task_id),
                                      "session": answer.get("session"),
                                      "created": bool(answer.get("created"))})
        except replan.Refused as refused:
            response = _refusal(str(refused), refused.status)
        debuglog.emit(COMPONENT, "panel.action", action="replan", task=task_id,
                      ok=response.status == 200)
        return response

    return handle


def register(router, deps) -> None:
    """The Task view, then the three human actions, one route each.

    Beside them are the Filed rail's own read and the human's edit: the rail lists one Planner session's Tasks
    (``tasks.planner_session``), and the edit writes a parked Task through
    ``tomsquad_edit_parked``, the human function ``0029_human_edit_parked.sql``
    grants to this panel's role alone.
    """
    router.add("GET", "/api/tasks/<int:id>", _view_handler(deps))
    for action in HUMAN_ACTIONS:
        router.add("POST", f"/api/tasks/<int:id>/{action}", _handler(action, deps))
    # The Filed rail's two. `<session>` takes any value: a session id that is not a uuid
    # and one the queue does not hold are both the same 404.
    router.add("POST", "/api/tasks/<int:id>/edit", _edit_handler(deps))
    # The person's unlink of one Blocking Relation, from the Task view.
    router.add("POST", "/api/tasks/<int:id>/unlink", _unlink_handler(deps))
    # The owner's approval of a parked Task's specification: the one step
    # between a draft and a release.
    router.add("POST", "/api/tasks/<int:id>/approve", _approve_handler(deps))
    # The human's stop of a claimed or building Task, bound to its epoch.
    router.add("POST", "/api/tasks/<int:id>/stop", _stop_handler(deps))
    # The owner's re-plan of a failed Task: one Planner turn, started by TPH.
    router.add("POST", "/api/tasks/<int:id>/replan", _replan_handler(deps))
    router.add("GET", "/api/planning/sessions/<session>/tasks",
               _session_tasks_handler(deps))
    # The plan's two actions: every draft approved at once, every approved Task
    # released at once. Each Task still goes through the human's own function.
    router.add("POST", "/api/planning/sessions/<session>/approve",
               _plan_approve_handler(deps))
    router.add("POST", "/api/planning/sessions/<session>/release",
               _plan_release_handler(deps))
    # The owner's go: both of them as one action, in one transaction. The two
    # above stay, for an approval without a release and a release on its own.
    router.add("POST", "/api/planning/sessions/<session>/go",
               _plan_go_handler(deps))
    # The owner's end of a plan: every Task of it that runs or waits, ended at
    # once; the ones with a pull request are named and left alone.
    router.add("POST", "/api/planning/sessions/<session>/cancel",
               _plan_cancel_handler(deps))
