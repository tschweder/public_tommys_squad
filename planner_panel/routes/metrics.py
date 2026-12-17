"""planner_panel/routes/metrics.py — the Metrics tab's routes.

``GET /api/metrics?project=<slug>&limit=<n>`` answers the questions that decide
whether the squad is worth running: one summary line and one row per
Task, computed by ``agentctl/metrics.py`` from the queue's own ``tasks`` and
``attempts`` columns — never from a log, a blob or a model's text.
The row shape is exactly the one the *Panel views* contract gives
and the built view (``planner_panel/public/view-metrics.js``) renders: a table
with the summary above it, and deliberately no chart. ``failures`` counts the
failed Tasks among the rows by group (``metrics.failures``): model and
infrastructure failures, and beside them the failed Tasks that carry the hint
"possible Specification problem", which stay in their own class too.

Then the money. Each Task row carries ``cost`` — ``{currency: decimal
string}`` over the tokens its own attempts recorded — and ``unpriced``, true
when some of those tokens ran on a model the deployment has not priced. A model
without a price reads "no price configured" in the view; it is never shown as
``0`` and never borrows a default. ``GET /api/cost?days=<n>`` (1…90,
default 7) answers the same question over the period, and under ``projects``
by project and by Task: the tokens each spent, whether or not they have a
price, so an unpriced deployment still reads where they went. Its ``planner``
block is what the Planner's sessions cost in the same period
(``cost.planner_period``): the steps of ``planner_events`` priced like a
Worker's requests, per project, beside the Tasks and never added into them,
with ``upper_bound`` true when a step recorded no cache share.

``project`` is absent for every project; ``limit`` is 1…500 and defaults to 50
(the contract). The prices come from ``config/prices.yaml`` — ``/srv/config/``
in the panel's container, mounted read-only — and a file that
is missing or malformed is reported as *no prices*, never as a guess. The route
reads the queue through ``deps.db()`` with the panel's role and makes no
outbound request: Forgejo is never consulted.

``GET /api/metrics/planner?project=<slug>`` is the Planner measured the
way its Workers are, from the rows and events the Planner already writes —
sessions, Tasks filed, tool refusals, withdrawals, the human's cancels and
edits before release, first-attempt green, reads, probes and tokens — computed
once, in :func:`agentctl.metrics.planner_metrics`, so this route renders no
figure of its own. It reads four tables with the panel's role (the reads and the
probes by ``0030_planner_metrics_read.sql``) and answers
``{"ok": false, "error": "project <slug> is unknown"}`` with 404 for a slug the
deployment does not hold, exactly as ``GET /api/metrics`` does.

``GET /api/measures`` answers the measures the records themselves declare —
Findings per rule, pending proposals, injected versions, hash
mismatches and cap warnings (each with its denominator and the sink's drops)
— computed once, in :mod:`agentctl.measures`, so the
route renders no figure of its own. It is read-only: it reads the queue's rows
and events, asserts no verdict, changes no Task and calls no model.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from agentctl import cost, debuglog, measures, metrics

from ..app import Response

COMPONENT = "panel"

# Where the deployment's prices live, relative to the panel's own root: the
# application image runs the panel from /srv, and Compose mounts ./config there
# read-only.
PRICES_PATH = cost.DEFAULT_PRICES_PATH

# The contract's bounds on the cost period: 1…90 days, default 7.
COST_DAYS_DEFAULT = 7
COST_DAYS_MIN = 1
COST_DAYS_MAX = 90

_PROJECT = "SELECT id FROM projects WHERE slug = %s"

# The model and the tokens of every attempt of the listed Tasks: the three
# columns a price is applied to. No filter on time: a Task row's
# cost covers the same attempts its ``tokens_in``/``tokens_out`` columns sum.
_ATTEMPT_TOKENS = """
SELECT a.task_id, a.model_id, a.tokens_in, a.tokens_out, a.model_usage
FROM attempts a
WHERE a.task_id = ANY(%s)
"""


def _limit(request) -> int:
    """The ``limit`` query parameter: 1…500, default 50.

    ``metrics.task_metrics`` clamps, so a readable number outside the bounds is
    narrowed rather than refused; anything unreadable is the default.
    """
    raw = (request.query.get("limit") or "").strip()
    try:
        return int(raw)
    except ValueError:
        return metrics.LIMIT_DEFAULT


def _days(request) -> int:
    """The ``days`` query parameter: 1…90, default 7 (the contract)."""
    raw = (request.query.get("days") or "").strip()
    try:
        value = int(raw)
    except ValueError:
        return COST_DAYS_DEFAULT
    return max(COST_DAYS_MIN, min(COST_DAYS_MAX, value))


def _money(amounts) -> dict:
    """``{currency: Decimal}`` as the contract's decimal strings.

    Money is a decimal string on the wire — a JSON number would be a binary
    float the moment a browser parsed it — and it is written in plain notation,
    because ``fmt.money`` reads it by splitting on ``.`` and ``2E-7`` is not a
    price any renderer can show. The value itself is the exact ``Decimal``:
    only trailing zeroes are dropped.
    """
    return {currency: format(amount.normalize(), "f")
            for currency, amount in amounts.items()}


def _prices():
    """The deployment's prices, and the error when it has none to read.

    A missing or malformed ``config/prices.yaml`` is reported as no prices at
    all: every model then reads "no price configured", which is the honest
    answer. It is never a 500, and it is never a guess.
    """
    try:
        return cost.load_prices(PRICES_PATH), None
    except (OSError, ValueError) as error:
        return {}, f"{type(error).__name__}: {error}"


def _attempts_by_task(connection, task_ids) -> dict:
    """Each listed Task's attempts, as the mappings ``cost`` prices."""
    grouped: dict[int, list[dict]] = {}
    if not task_ids:
        return grouped
    for task_id, model_id, tokens_in, tokens_out, usage in connection.execute(
            _ATTEMPT_TOKENS, (list(task_ids),)).fetchall():
        # ``model_usage`` names the models that really served the attempt, so
        # a role a project's settings moved is priced by the model it used.
        grouped.setdefault(task_id, []).append(
            {"model_id": model_id, "tokens_in": tokens_in,
             "tokens_out": tokens_out, "model_usage": usage})
    return grouped


def _add_costs(connection, rows, prices) -> None:
    """Put ``cost`` and ``unpriced`` on every row, in place.

    ``unpriced`` is true when some of the Task's tokens have no price: an empty
    ``cost`` map with ``unpriced`` set is what the view draws as "no price
    configured".
    """
    attempts = _attempts_by_task(connection, [row["id"] for row in rows])
    for row in rows:
        counted = cost.task_cost(attempts.get(row["id"], []), prices)
        row["cost"] = _money(counted["cost"])
        row["unpriced"] = counted["unpriced_tokens"] > 0


def _metrics_handler(deps):
    def handle(request) -> Response:
        slug = (request.query.get("project") or "").strip()
        prices, unreadable = _prices()
        # The event's ``project`` is the numeric id, never the slug: the
        # ``events.project_id`` column is a bigint, so a slug fails its cast and
        # the sink swallows that failure (AGENTS.md §9), dropping the event.
        # ``task_metrics`` below still takes the slug; only the row's id is the
        # event's project. No slug means every project, and the event says None.
        project_id = None
        with deps.db() as connection:
            found = (None if slug == ""
                     else connection.execute(_PROJECT, (slug,)).fetchone())
            known = slug == "" or found is not None
            if not known:
                rows = []
                response = Response.json(
                    {"ok": False, "error": f"project {slug} is unknown"}, 404)
            else:
                project_id = None if found is None else found[0]
                rows = metrics.task_metrics(connection, project=slug or None,
                                            limit=_limit(request))
                _add_costs(connection, rows, prices)
                response = Response.json({"summary": metrics.summary(rows),
                                          "tasks": rows,
                                          "failures": metrics.failures(rows)})
        debuglog.emit(COMPONENT, "panel.metrics", project=project_id,
                      tasks=len(rows), ok=response.status == 200,
                      priced=sum(1 for row in rows if row["cost"]),
                      unpriced=sum(1 for row in rows if row["unpriced"]),
                      prices_unreadable=unreadable)
        return response

    return handle


def _breakdown(entry: dict) -> dict:
    """One project's or one Task's entry of the period, with money as the
    contract's decimal strings — tokens are counted whether or not they have a
    price, so a deployment that prices nothing still reads where they went."""
    shaped = {**entry, "cost": _money(entry["cost"])}
    for nested in ("tasks", "stages", "models"):
        if nested in entry:
            shaped[nested] = [_breakdown(item) for item in entry[nested]]
    return shaped


def _planner_cost(planner: dict) -> dict:
    """The Planner's period (``cost.planner_period``) with money as the
    contract's decimal strings, the total and each project alike."""
    return {**planner, "cost": _money(planner["cost"]),
            "projects": [{**project, "cost": _money(project["cost"])}
                         for project in planner["projects"]]}


def _cost_handler(deps):
    def handle(request) -> Response:
        days = _days(request)
        since = datetime.now(timezone.utc) - timedelta(days=days)
        prices, unreadable = _prices()
        with deps.db() as connection:
            counted = cost.period_cost(connection, prices, since=since)
            projects = cost.period_breakdown(connection, prices, since=since)
            planner = cost.planner_period(connection, prices, since=since)
        debuglog.emit(COMPONENT, "panel.cost", days=days,
                      currencies=sorted(counted["cost"]),
                      unpriced_tokens=counted["unpriced_tokens"],
                      projects=len(projects), prices_unreadable=unreadable,
                      planner_steps=planner["steps"])
        # The Planner is a block of its own: `cost` and `projects` stay what
        # the Tasks' attempts cost, and nothing adds the two silently.
        return Response.json({"days": days, "cost": _money(counted["cost"]),
                              "unpriced_tokens": counted["unpriced_tokens"],
                              "projects": [_breakdown(project)
                                           for project in projects],
                              "planner": _planner_cost(planner)})

    return handle


def _planner_handler(deps):
    """``GET /api/metrics/planner`` — the Planner's own figures.

    The shape is ``agentctl.metrics.planner_metrics``'s own, returned as it
    computed it: one project's block when ``project`` names one, every
    project's and the total otherwise. The only thing this route decides is
    whether the slug exists — a slug the deployment does not hold is the same
    404 with ``ok: false`` that ``GET /api/metrics`` answers, so a typo in the
    query reads as a refusal and not as a project with nothing in it.
    """
    def handle(request) -> Response:
        slug = (request.query.get("project") or "").strip()
        project_id = None
        with deps.db() as connection:
            found = (None if slug == ""
                     else connection.execute(_PROJECT, (slug,)).fetchone())
            if slug != "" and found is None:
                answer = {"ok": False,
                          "error": f"project {slug} is unknown"}
                response = Response.json(answer, 404)
                counted = 0
            else:
                project_id = None if found is None else found[0]
                answer = metrics.planner_metrics(connection,
                                                 project=slug or None)
                counted = answer["total"]["sessions"]
                response = Response.json(answer)
        debuglog.emit(COMPONENT, "panel.planner_metrics", project=project_id,
                      sessions=counted, ok=response.status == 200)
        return response

    return handle


def _measures_handler(deps):
    """``GET /api/measures`` — the measures the records declare.

    One answer, computed in :mod:`agentctl.measures` and returned as it computed
    it: ``findings`` is the per-rule count and the attempts a rule
    ran over, and ``skills`` is the four skill measures with their denominators and
    the events the sink dropped. Every number is
    read with the panel's role; the route writes nothing, changes no verdict and
    calls no model.
    """
    def handle(request) -> Response:
        with deps.db() as connection:
            answer = measures.all_measures(connection)
        debuglog.emit(COMPONENT, "panel.measures",
                      rules=len(answer["findings"]["rules"]),
                      findings_n=answer["findings"]["n"],
                      pending=answer["skills"]["pending_proposals"]["count"],
                      injected=answer["skills"]["versions_injected"]["count"],
                      sink_dropped=answer["skills"]["sink_dropped"])
        return Response.json(answer)

    return handle


def register(router, deps) -> None:
    """The Metrics tab's routes: the summary and rows, the period's cost, the
    Planner's own figures, and the measures the records declare."""
    router.add("GET", "/api/metrics", _metrics_handler(deps))
    router.add("GET", "/api/metrics/planner", _planner_handler(deps))
    router.add("GET", "/api/cost", _cost_handler(deps))
    router.add("GET", "/api/measures", _measures_handler(deps))
