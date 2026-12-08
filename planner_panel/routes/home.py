"""planner_panel/routes/home.py — the home page: every project, on one screen.

Every other view answers for one project, or for one kind of thing. A person
who opens the panel asks something else first: *is there anything I have to
do, and is anything wrong?* ``GET /api/home`` answers that across all projects,
in four blocks, from what the queue and the deployment's own records already
hold:

- **needs you** — the pull requests waiting for a merge, the failed Tasks, the
  Tasks that cannot start with what blocks them, the open Tasks that would
  collide at the merge, and how many proposals wait for a decision;
- **running** — what the builders carry right now, how much is queued behind
  it, and a builder that is not answering;
- **cost** — today, the last seven days, each project's share and the three
  Tasks that cost most;
- **system** — the first-party services' health, the last deploy, and what the
  CI said about the default branch when the deploy runner last asked.

It is a read and nothing else: no row is written, no outbound request is made,
and every action a block offers is another view's own route. Nothing here is a
second derivation — the conflicts are ``agentctl.conflicts``', the money is
``agentctl.cost``'s, the health is ``agentctl.health``'s and the deploy record
is ``agentctl.deploys``'.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from agentctl import conflicts, cost, debuglog, deploys, health

from ..app import Response
from . import deploy as deploy_routes
from .builder import DOWN_AFTER_S
from .metrics import _money, _prices

COMPONENT = "panel"

#: How many rows one list of the page carries; the count beside it is the whole.
LIST_LIMIT = 20
TOP_TASKS = 3
WEEK_DAYS = 7

_PROJECTS = "SELECT id, slug FROM projects WHERE retired_at IS NULL ORDER BY slug"

_WAITING = (
    "SELECT t.id, p.slug, t.title, t.state, t.pr_number, t.pr_url,"
    " t.failure_reason, t.updated_at FROM tasks t"
    " JOIN projects p ON p.id = t.project_id"
    " WHERE p.retired_at IS NULL AND t.state = %s"
    " ORDER BY t.updated_at DESC, t.id DESC"
)

# A Task that waits to start and has a blocker that is not done. One whose
# blocker was cancelled can never start, and says so.
_BLOCKED = (
    "SELECT t.id, p.slug, t.title, t.state, b.id, b.title, b.state FROM tasks t"
    " JOIN projects p ON p.id = t.project_id"
    " JOIN task_dependencies d ON d.blocked_id = t.id"
    " JOIN tasks b ON b.id = d.blocker_id"
    " WHERE p.retired_at IS NULL AND t.state IN ('parked', 'queued')"
    " AND b.state <> 'done' ORDER BY t.id, b.id"
)

_PENDING = (
    ("skills", "SELECT count(*) FROM skill_proposals WHERE state = 'pending'"),
    ("workers", "SELECT count(*) FROM worker_proposals WHERE state = 'pending'"),
    ("settings", "SELECT count(*) FROM setting_proposals WHERE state = 'pending'"),
)

_BUILDERS = (
    "SELECT p.slug, s.in_flight, s.queue_depth,"
    " EXTRACT(EPOCH FROM (now() - s.heartbeat_at))"
    " FROM projects p LEFT JOIN builder_status s ON s.project_id = p.id"
    " WHERE p.retired_at IS NULL ORDER BY p.slug"
)

_TITLES = "SELECT id, title FROM tasks WHERE id = ANY(%s)"


def _listed(rows: list) -> dict:
    return {"count": len(rows), "items": rows[:LIST_LIMIT]}


def _needs_you(connection, projects) -> dict:
    to_merge, failed = [], []
    # A Task that needs a rebase waits for the same two answers a failed one
    # does — requeue or cancel — so it is listed with them.
    for state, into in (("reviewing", to_merge), ("failed", failed),
                        ("needs_rebase", failed)):
        for (task_id, slug, title, _state, number, url, reason,
             updated) in connection.execute(_WAITING, (state,)).fetchall():
            into.append({"task": task_id, "project": slug, "title": title,
                         "pr_number": number, "pr_url": url,
                         "reason": reason or "", "since": updated.isoformat()})
    blocked: dict = {}
    for (task_id, slug, title, state, blocker, blocker_title,
         blocker_state) in connection.execute(_BLOCKED).fetchall():
        entry = blocked.setdefault(task_id, {
            "task": task_id, "project": slug, "title": title, "state": state,
            "blockers": [], "never": False})
        entry["blockers"].append({"task": blocker, "title": blocker_title,
                                  "state": blocker_state})
        # `workable_tasks` wants every blocker done: a cancelled one never is.
        entry["never"] = entry["never"] or blocker_state == "cancelled"
    colliding = [{"project": slug, **pair}
                 for project_id, slug in projects
                 for pair in conflicts.pairs(connection, project_id)]
    approvals = {name: connection.execute(query).fetchone()[0]
                 for name, query in _PENDING}
    approvals["total"] = sum(approvals.values())
    return {"to_merge": _listed(to_merge), "failed": _listed(failed),
            "blocked": _listed(list(blocked.values())),
            "conflicts": _listed(colliding), "approvals": approvals}


def _running(connection) -> dict:
    rows = connection.execute(_BUILDERS).fetchall()
    flights, queued, down = [], 0, []
    for slug, in_flight, depth, age in rows:
        queued += int(depth or 0)
        if age is None or float(age) > DOWN_AFTER_S:
            down.append(slug)
        for entry in in_flight or []:
            flights.append({"project": slug, "task": entry.get("task"),
                            "stage": entry.get("stage"),
                            "worker": entry.get("worker"),
                            "attempt": entry.get("attempt"),
                            "started_at": entry.get("started_at"), "title": ""})
    titles = dict(connection.execute(
        _TITLES, ([flight["task"] for flight in flights
                   if flight["task"] is not None],)).fetchall()) if flights else {}
    for flight in flights:
        flight["title"] = titles.get(flight["task"], "")
    return {"tasks": flights, "queued": queued, "builders_down": down}


def _cost(connection) -> dict:
    prices, unreadable = _prices()
    now = datetime.now(timezone.utc)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week = now - timedelta(days=WEEK_DAYS)
    counted_today = cost.period_cost(connection, prices, since=today)
    counted_week = cost.period_cost(connection, prices, since=week)
    breakdown = cost.period_breakdown(connection, prices, since=week)
    tasks = [{"project": project["project"], "task": task["task"],
              "title": task["title"], "cost": task["cost"]}
             for project in breakdown for task in project["tasks"]]
    # The dearest first, by the amount in whatever one currency a Task has;
    # a Task with no priced token has no place in a list of what cost most.
    tasks = sorted((task for task in tasks if task["cost"]),
                   key=lambda task: max(task["cost"].values()), reverse=True)
    return {
        "today": _money(counted_today["cost"]),
        "week": _money(counted_week["cost"]),
        "week_days": WEEK_DAYS,
        "unpriced_tokens": counted_week["unpriced_tokens"],
        "prices_unreadable": bool(unreadable),
        "projects": [{"project": project["project"],
                      "cost": _money(project["cost"]),
                      "unpriced_tokens": project["unpriced_tokens"]}
                     for project in breakdown],
        "top_tasks": [{**task, "cost": _money(task["cost"])}
                      for task in tasks[:TOP_TASKS]],
    }


def _system(connection) -> dict:
    board = health.board(connection)
    store = deploy_routes._store()
    jobs = store.jobs(limit=1)
    refs = store.refs() or {}
    return {
        "health": [{"name": claim["name"], "state": claim["state"]}
                   for claim in board["claims"]],
        "deploy": None if not jobs else deploys.summary(jobs[0]),
        # What the CI said about the default branch when the deploy runner
        # last asked — the panel itself asks nobody.
        "ci": refs.get("ci") or None,
        "ci_asked_at": refs.get("refreshed_at") if refs.get("ci") else None,
    }


def _home_handler(deps):
    def handle(request) -> Response:
        with deps.db() as connection:
            projects = connection.execute(_PROJECTS).fetchall()
            answer = {"projects": len(projects),
                      "needs_you": _needs_you(connection, projects),
                      "running": _running(connection),
                      "cost": _cost(connection),
                      "system": _system(connection)}
            connection.commit()
        needs = answer["needs_you"]
        debuglog.emit(COMPONENT, "panel.home", projects=len(projects),
                      to_merge=needs["to_merge"]["count"],
                      failed=needs["failed"]["count"],
                      blocked=needs["blocked"]["count"],
                      conflicts=needs["conflicts"]["count"],
                      approvals=needs["approvals"]["total"],
                      running=len(answer["running"]["tasks"]))
        return Response.json(answer)
    return handle


def register(router, deps) -> None:
    """The home page's one read."""
    router.add("GET", "/api/home", _home_handler(deps))
