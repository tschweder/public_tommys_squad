"""planner_panel/routes/board.py — the board and its overview.

The board is the queue and the panel renders it:
``GET /api/projects`` lists the projects a human may look at, and
``GET /api/board?project=<slug>`` answers one project's Tasks grouped by
lifecycle state, each with its blockers and its latest attempt, from
PostgreSQL alone.

``overview`` puts the answer in the order a person asks the question: **what needs you**, then **problems** from a closed taxonomy,
then **the last day**, then **builder load** — and a section with nothing to
say is absent rather than a heading with nothing under it. The taxonomy is
this module's (``PROBLEM_KINDS``), not the view's: a problem source that names
a kind outside it is refused here, by name, so one failing source can never be
drawn twice under two names (``UnknownProblemKind``).

Nothing here reads a Forgejo issue or label, nothing here makes an outbound
request, and the overview decides nothing: it reads the queue and the
builder's own status row and writes no row of either. This
module also offers no action — release, requeue and cancel are routes of their own,
and the browser calls them from the cards this data draws.
"""

from __future__ import annotations

from agentctl import conflicts, control, debuglog, queue, status

from ..app import Response
from .builder import DOWN_AFTER_S

COMPONENT = "panel"

# The lifecycle, in the order the board draws its columns.
STATES = ("parked", "queued", "claimed", "building", "reviewing",
          # A reviewing Task whose branch is not proven on today's default
          # branch: its pull request is open, and it waits for a requeue.
          "needs_rebase", "failed", "done", "cancelled")

# The states a Task can still move out of, and the two terminal ones: those
# accumulate forever, so the board shows the newest of them (the contract).
LIVE_STATES = STATES[:7]
TERMINAL_STATES = ("done", "cancelled")
TERMINAL_LIMIT = 50

#: The states in which a Task waits on a person, in the order the
#: overview asks them first. ``parked`` waits for Release, ``failed`` for a
#: Requeue or a Cancel, and ``reviewing`` for the human's merge.
#: This is the board's own "Needs you" line, kept here so the first section
#: answers from one place.
NEEDS_HUMAN = ("parked", "failed", "reviewing", "needs_rebase")

#: The closed taxonomy of a problem. A problem is a fact the panel
#: shows and no control in the panel reaches, so a person must act on it;
#: none of the kinds is a Task awaiting the human, which is the first section —
#: drawing one source under two names is the defect this set prevents.
PROBLEM_KINDS = ("builder-down", "loop-paused", "blocked-forever")

#: The one order the overview answers in, and every id it may carry.
SECTIONS = ("needs-you", "problems", "last-day", "builder-load")

#: The states "the last day" counts — what a Task reached the end as.
#: A failure is the first section's, never this one's.
LAST_DAY_STATES = ("done", "cancelled")

# The builder's own status row: its heartbeat, the Tasks in
# flight and the queue depth it saw. Read, never written.
_STATUS = (
    "SELECT s.builder_id, s.state, s.in_flight, s.queue_depth,"
    " EXTRACT(EPOCH FROM (now() - s.heartbeat_at))"
    " FROM builder_status s WHERE s.project_id = %s"
)

_LAST_DAY = (
    "SELECT state, count(*) FROM tasks WHERE project_id = %s AND state = ANY(%s)"
    " AND updated_at > now() - interval '24 hours' GROUP BY state"
)

#: The projects a person may open: the rows whose file still names them. A row
#: the bootstrap retired — its project file removed — keeps its history but is
#: no longer a project, so the selector does not offer
#: it. ``_PROJECT`` stays unfiltered on purpose: only this list says which
#: projects exist, and a named retired project still answers its board (with
#: its history) to a client that already holds the name.
_PROJECTS = ("SELECT id, slug, owner, repo, default_branch FROM projects"
             " WHERE retired_at IS NULL ORDER BY slug")

_PROJECT = "SELECT id FROM projects WHERE slug = %s"

# The queue's own order: priority DESC, id. Live Tasks of every
# state come back in it, so each group is ordered by priority then id.
# The last column is whether the version in force is an approval of the
# specification as the queue holds it now — what a parked Task's card needs to
# offer the one control that can work.
_SPEC_APPROVED = (
    "(state = 'parked' AND spec_version IS NOT NULL AND EXISTS ("
    "SELECT 1 FROM task_specs s WHERE s.task_id = tasks.id"
    " AND s.version = tasks.spec_version AND s.spec = tomsquad_spec(tasks.id)))"
)

_ACTIVE = (
    "SELECT id, state, kind, title, priority, updated_at, pr_number, pr_url,"
    f" failure_reason, task_type, {_SPEC_APPROVED}"
    " FROM tasks WHERE project_id = %s AND state = ANY(%s)"
    " ORDER BY priority DESC, id"
)

# done and cancelled are newest first, and capped per state.
_TERMINAL = (
    "SELECT id, state, kind, title, priority, updated_at, pr_number, pr_url,"
    " failure_reason, task_type, false"
    " FROM tasks WHERE project_id = %s AND state = %s"
    " ORDER BY updated_at DESC, id DESC LIMIT %s"
)

# The column header's number is the whole state's total, not the page shown.
_COUNTS = ("SELECT state, count(*) FROM tasks WHERE project_id = %s"
           " GROUP BY state")

_BLOCKERS = (
    "SELECT d.blocked_id, b.id, b.title, b.state"
    " FROM task_dependencies d JOIN tasks b ON b.id = d.blocker_id"
    " WHERE d.blocked_id = ANY(%s) ORDER BY b.id"
)

# One attempt per Task: the newest row, by its start and then its id — two
# attempts can share a start, and the later row is the later attempt.
_LATEST_ATTEMPT = (
    "SELECT DISTINCT ON (a.task_id) a.task_id, s.type, w.ordinal, a.attempt_no,"
    " a.outcome, a.reason FROM attempts a"
    " LEFT JOIN task_stages s ON s.id = a.stage_id"
    " LEFT JOIN task_workers w ON w.id = a.worker_id"
    " WHERE a.task_id = ANY(%s)"
    " ORDER BY a.task_id, a.started_at DESC, a.id DESC"
)


def _projects(connection) -> list[dict]:
    return [{"id": row[0], "slug": row[1], "owner": row[2], "repo": row[3],
             "default_branch": row[4]}
            for row in connection.execute(_PROJECTS).fetchall()]


def _project_id(connection, slug):
    row = connection.execute(_PROJECT, (slug,)).fetchone()
    return None if row is None else row[0]


def _task_rows(connection, project_id) -> list[tuple]:
    rows = list(connection.execute(_ACTIVE,
                                  (project_id, list(LIVE_STATES))).fetchall())
    for state in TERMINAL_STATES:
        rows += connection.execute(_TERMINAL,
                                   (project_id, state, TERMINAL_LIMIT)).fetchall()
    return rows


def _counts(connection, project_id) -> dict:
    found = dict(connection.execute(_COUNTS, (project_id,)).fetchall())
    return {state: int(found.get(state, 0)) for state in STATES}


def _blockers(connection, task_ids) -> dict:
    grouped: dict[int, list[dict]] = {}
    if not task_ids:
        return grouped
    for blocked_id, blocker_id, title, state in connection.execute(
            _BLOCKERS, (list(task_ids),)).fetchall():
        grouped.setdefault(blocked_id, []).append(
            {"id": blocker_id, "title": title, "state": state})
    return grouped


def _latest_attempts(connection, task_ids) -> dict:
    if not task_ids:
        return {}
    return {row[0]: {"stage": row[1], "worker": row[2], "attempt_no": row[3],
                     "outcome": row[4], "reason": row[5]}
            for row in connection.execute(_LATEST_ATTEMPT,
                                          (list(task_ids),)).fetchall()}


def _card(row, *, blockers, latest, workable, colliding=None,
          stalled=None) -> dict:
    (task_id, state, kind, title, priority, updated_at, pr_number, pr_url,
     failure_reason, task_type, spec_approved) = row
    return {
        "id": task_id,
        "title": title,
        "priority": priority,
        "updated_at": updated_at.isoformat(),
        # The Task's own kind, from the queue: a docs Task
        # says so, and the card carries the column rather than an assumption.
        "kind": kind,
        # What the Task must prove (feature, change, refactor, protected), and whether
        # its specification is approved as it stands.
        "type": task_type,
        "spec_approved": bool(spec_approved),
        "blockers": blockers.get(task_id, []),
        # The cancelled or failed blockers this parked or queued Task waits
        # on (``status.stalled``): it is never workable until a relation is
        # unlinked, and the card says so with the blocker.
        "waits_on_dead": (stalled or {}).get(task_id, []),
        # Workability is the queue's definition (workable_tasks); a state
        # other than queued is never in it, whatever its blockers say.
        "workable": task_id in workable,
        "latest_attempt": latest.get(task_id),
        "pr_number": pr_number,
        "pr_url": pr_url,
        "failure_reason": failure_reason,
        # How many other open Tasks change a file this one changes, with no
        # Blocking Relation ordering them: their pull requests would collide.
        "conflicts": (colliding or {}).get(task_id, 0),
    }


# ---------------------------------------------------------------------------
# The overview — one order, and a closed taxonomy of problems
# ---------------------------------------------------------------------------


class UnknownProblemKind(ValueError):
    """A problem kind outside :data:`PROBLEM_KINDS`.

    The route refuses to answer rather than draw it, because a kind the route
    accepts is a kind the view will draw: an unknown one is how one failing
    source becomes two problems under two names.
    """

    def __init__(self, kind):
        self.kind = kind
        super().__init__(
            f"problem kind {kind!r} is not in the closed set; the kinds are "
            + ", ".join(PROBLEM_KINDS))


def _problem(*, kind, label, detail=None, task=None) -> dict:
    """One problem item, with its kind closed **here** and never in the view."""
    if kind not in PROBLEM_KINDS:
        raise UnknownProblemKind(kind)
    return {"kind": kind, "label": label, "detail": detail, "task": task}


def _section(section_id, title, items) -> dict:
    """One section of the overview: ``count`` is the items it actually draws."""
    return {"id": section_id, "title": title, "items": items,
            "count": len(items)}


def _status(connection, project_id) -> dict | None:
    """The builder's status row, or ``None`` where it has written none."""
    row = connection.execute(_STATUS, (project_id,)).fetchone()
    if row is None:
        return None
    return {"builder_id": row[0], "state": row[1], "in_flight": row[2] or [],
            "queue_depth": int(row[3] or 0),
            "heartbeat_age_s": None if row[4] is None else float(row[4])}


def _dead_ends(stalled) -> list[dict]:
    """The queued Tasks behind a cancelled blocker, one fact per Task.

    Read off ``status.stalled`` — the one definition of a Task waiting on a
    blocker that will not be done — narrowed to what this problem names: a
    queued Task and a cancelled blocker. A Task with two cancelled blockers is
    one dead end and one item: the first blocker by id is the one the sentence
    names.
    """
    facts = []
    for entry in stalled:
        cancelled = [b["id"] for b in entry["blockers"] if b["state"] == "cancelled"]
        if entry["state"] == "queued" and cancelled:
            facts.append({"task": entry["id"], "blocker": cancelled[0]})
    return facts


def _needs_you(groups) -> dict:
    """Section 1: the Tasks waiting on a person, from the board's own groups."""
    items = []
    for state in NEEDS_HUMAN:
        for card in groups.get(state, []):
            items.append({"task": card["id"], "label": card["title"],
                          "detail": state})
    return _section("needs-you", "What needs you", items)


def _builder_down(*, status, desired, counts, blocked) -> list[dict]:
    """The loop is not answering: no status row, or a stale heartbeat."""
    if status is None:
        return [{"kind": "builder-down",
                 "label": "The builder has not reported",
                 "detail": "no status row for this project"}]
    age = status["heartbeat_age_s"]
    if age is not None and age <= DOWN_AFTER_S:
        return []
    return [{"kind": "builder-down",
             "label": "The builder is not answering",
             "detail": ("no heartbeat recorded" if age is None
                        else f"the last heartbeat is {age:.0f} s old")}]


def _loop_paused(*, status, desired, counts, blocked) -> list[dict]:
    """The control row says paused, stopped or draining and the queue holds work.

    Not reported beside ``builder-down``: a loop that is not answering is one
    failing source and keeps one name.
    """
    if status is None:
        return []
    age = status["heartbeat_age_s"]
    if age is None or age > DOWN_AFTER_S:
        return []
    if desired not in ("paused", "stopped", "draining"):
        return []
    waiting = counts.get("queued", 0)
    if waiting < 1:
        return []
    return [{"kind": "loop-paused", "label": f"The loop is {desired}",
             "detail": (f"{waiting} Task{'s' if waiting != 1 else ''} queued"
                        " and cannot be claimed")}]


def _blocked_forever(*, status, desired, counts, blocked) -> list[dict]:
    """A queued Task behind a cancelled blocker: ``workable_tasks`` never takes it."""
    return [{"kind": "blocked-forever", "label": "will never run",
             "detail": f"blocked by cancelled Task {fact['blocker']}",
             "task": fact["task"]}
            for fact in blocked]


#: The problem sources, in the order their items are drawn. Each returns facts
#: — a dict per item, ``{"kind", "label", "detail", "task"?}`` — and the route
#: closes every kind through :func:`_problem`. A source that names a kind
#: outside :data:`PROBLEM_KINDS` is refused by name, never drawn.
PROBLEM_SOURCES = (_builder_down, _loop_paused, _blocked_forever)


def _problems(*, status, desired, counts, blocked) -> dict:
    """Section 2: every problem in the closed taxonomy, from its own source."""
    items = []
    for source in PROBLEM_SOURCES:
        for fact in source(status=status, desired=desired, counts=counts,
                           blocked=blocked):
            items.append(_problem(**fact))
    return _section("problems", "Problems", items)


def _last_day(connection, project_id) -> dict:
    """Section 3: what reached the end in the last twenty-four hours."""
    found = dict(connection.execute(
        _LAST_DAY, (project_id, list(LAST_DAY_STATES))).fetchall())
    items = [{"label": state,
              "detail": (f"{int(found[state])} Task"
                         f"{'' if int(found[state]) == 1 else 's'}")}
             for state in LAST_DAY_STATES if found.get(state)]
    return _section("last-day", "The last day", items)


def _builder_load(*, status, desired, counts) -> dict:
    """Section 4: what the builder is carrying, from its own status row."""
    waiting = counts.get("queued", 0)
    if status is None and not waiting:
        return _section("builder-load", "Builder load", [])
    items = []
    if status is not None:
        items.append({"label": "In flight",
                      "detail": str(len(status["in_flight"]))})
    items.append({"label": "Queued", "detail": str(waiting)})
    if status is None:
        items.append({"label": "Heartbeat", "detail": "no status row"})
    else:
        age = status["heartbeat_age_s"]
        items.append({"label": "Heartbeat",
                      "detail": ("no heartbeat" if age is None
                                 else f"{age:.0f} s ago")})
    items.append({"label": "Control", "detail": desired})
    return _section("builder-load", "Builder load", items)


def _overview(connection, project_id, *, groups, counts, stalled) -> list[dict]:
    """The answer, in :data:`SECTIONS`' one order, with the empty ones absent.

    The order is literal and the test pins it: reordering the sections here
    fails ``tests/test_panel_overview_order.py`` rather than a comment.
    """
    status = _status(connection, project_id)
    desired = control.desired(connection, project_id)
    built = (
        _needs_you(groups),
        _problems(status=status, desired=desired, counts=counts,
                  blocked=_dead_ends(stalled)),
        _last_day(connection, project_id),
        _builder_load(status=status, desired=desired, counts=counts),
    )
    return [section for section in built if section["items"]]


def _projects_handler(deps):
    def handle(request) -> Response:
        with deps.db() as connection:
            projects = _projects(connection)
        debuglog.emit(COMPONENT, "board.projects", projects=len(projects))
        return Response.json({"projects": projects})
    return handle


def _board_handler(deps):
    def handle(request) -> Response:
        slug = (request.query.get("project") or "").strip()
        if not slug:
            return Response.json(
                {"ok": False, "error": "project is required"}, 400)
        with deps.db() as connection:
            project_id = _project_id(connection, slug)
            if project_id is None:
                return Response.json(
                    {"ok": False, "error": f"project {slug} is unknown"}, 404)
            rows = _task_rows(connection, project_id)
            counts = _counts(connection, project_id)
            task_ids = [row[0] for row in rows]
            blockers = _blockers(connection, task_ids)
            latest = _latest_attempts(connection, task_ids)
            workable = {task["id"]
                        for task in queue.workable(connection, project_id)}
            colliding = conflicts.colliding(connection, project_id)
            stalled = status.stalled(connection, project_id=project_id)
            waits_on_dead = {entry["id"]: entry["blockers"] for entry in stalled}
            groups = {state: [] for state in STATES}
            for row in rows:
                groups[row[1]].append(_card(row, blockers=blockers,
                                            latest=latest, workable=workable,
                                            colliding=colliding,
                                            stalled=waits_on_dead))
            try:
                overview = _overview(connection, project_id, groups=groups,
                                     counts=counts, stalled=stalled)
            except UnknownProblemKind as refused:
                # A kind outside the taxonomy is refused by name, as the whole
                # answer: a partial one would be a view drawing an unknown kind.
                debuglog.emit(COMPONENT, "board.problem_refused",
                              project=project_id, problem_kind=refused.kind)
                return Response.json({"ok": False, "error": str(refused)}, 500)

        # The event's ``project`` is the numeric id, never the slug: the
        # ``events.project_id`` column is a bigint, so a slug fails its cast,
        # and the sink swallows that failure (AGENTS.md §9) — the event would
        # be dropped without a trace. The id is already resolved above.
        debuglog.emit(COMPONENT, "board.read", project=project_id,
                      tasks=len(rows), counts=counts)
        return Response.json({"project": slug, "overview": overview,
                              "groups": groups, "counts": counts})
    return handle


def register(router, deps) -> None:
    """The Board tab's two routes: the projects, and one project's board."""
    router.add("GET", "/api/projects", _projects_handler(deps))
    router.add("GET", "/api/board", _board_handler(deps))
