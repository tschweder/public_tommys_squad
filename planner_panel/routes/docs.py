"""planner_panel/routes/docs.py — stale documentation in the panel.

A stale unit is honest only if someone sees it. The Docs
tab lists every unit of an opted-in Target Project with its status and the Task
that made it stale, and its Refresh action asks for a docs Task that rewrites
the units the human selected:

- ``GET /api/docs/units?project=`` — the project's ``doc_units`` rows, stale
  first, each with its stamp and, when a Task flagged it, that Task's title,
  state and pull request, in exactly the *Panel views* contract's shape.
  A project that has not opted into documentation answers
  ``"enabled": false`` and no units; an unknown project is a 404,
  as it is on the board and in the Skills tab.
- ``POST /api/docs/refresh {project, units}`` — one **parked** docs Task for
  those units, through ``tomsquad_human_create_docs_task``, with actor
  ``"panel"`` and a generated title. Every unit is named with ``covers``
  absent, which is the function's way of saying "keep the globs the unit's own
  front matter already declares".
- ``GET /api/docs/page?project=&path=`` and ``GET /api/docs/search?project=&q=&limit=``
  — the two reads, the documentation a person can actually read. The page carries the blocks of the unit's own recorded text, the
  link targets its body names resolved against that project's own unit paths, and
  the units whose own recorded targets name it; the search is the ``search`` column
  — PostgreSQL's own full-text match, a title match first and the rest
  by path, capped at ``SEARCH_CEILING``, each result carrying a bounded plain-text
  window of its own body. Both read ``doc_units`` with the panel's role and nothing
  else: no file, no repository, no model, no forge and no outbound request, and
  neither writes. An unknown project, one that has not opted into documentation and
  a path that is not a unit of that project are each the route's own 404; a blank
  ``q`` and a ``limit`` outside its bound are 400s. **No unit's text reaches an
  event**: the emits carry counts, never a body, a title or a path.
- ``GET /api/projects/<slug>/architecture`` — the Architecture section: the latest
  Architecture Snapshot recorded for the project, with its status, commit,
  age, errors, element and relationship counts, and the model rendered **by the
  panel** as Mermaid text. The graph comes from the snapshot's own ``graph``
  column through :func:`agentctl.architecture.Graph.from_json`: the sealed
  ``structurizr`` service is reachable only from ``builder`` and ``tph`` over
  the internal ``tomsquad-arch`` network, the snapshot
  stores no DSL text, and this route therefore makes no outbound request at all.
  A status that is not ``valid`` answers ``mermaid`` null; the view says so in
  plain words.
- ``GET /api/projects/<slug>/codegraph`` — the Code graph section: the latest Code-Graph Snapshot recorded for the project, as
  ``{enabled, status, commit, created_at, errors, elements, relationships,
  diagram}``. **The snapshot's own facts**: the row is read through
  :func:`agentctl.codegraph_store.latest`, which never selects the document's
  bytes, and the two counts are the row's own ``summary`` — nothing is
  extracted or walked here, and no request leaves the panel. The code graph is
  not opt-in, so ``enabled`` is true for every known project; a project with no
  row answers nulls for the rest, and an unknown slug is the route's own 404. It
  is the *computed* model, shown beside the one the human wrote and derived from
  neither it nor a service.
  ``diagram`` is the picture's key, on the architecture diagram's terms: :func:`code_diagram`, the
  panel's own layout of the graph the snapshot stored. It is the one thing here
  that reads the document — through :func:`agentctl.codegraph_store.document`,
  for a ``valid`` row only — and it is null for every other status, for a graph
  with no element and for a row whose bytes do not agree with what it recorded.
  No id of the document is in it.

- ``GET /api/projects/<slug>/decisions`` — the Decision Record section: the
  record the builder read at the default branch's latest recorded head
  (:func:`agentctl.decision_store.latest`) with its path, status, commit, hash,
  text, its entries with each link marked broken or not, the links that name no
  file and the files it should link and does not — and the Planner's latest
  proposals with their pull requests. Read-only: the panel reads the Queue and
  no repository, and an entry gets in by the human's merge in the forge. A
  project that keeps no record answers ``enabled`` false; an unknown slug is the
  route's own 404.

**Nothing here releases a Task.** The Task this route creates is parked and
stays parked: release is the human's action on the Board, and this module names none of the human functions — the only
function it executes is the one that creates a parked docs Task, which the
database grants to the panel's role and which cannot move a Task out of
``parked``. No model is called anywhere here and no Forgejo request is made:
the answer is read from PostgreSQL alone, which is the panel's one channel.

The refusals are the panel's own, and the frontend tells them from the
router's. A missing, unknown or un-opted-in project is a 400 or a 404, an empty
or malformed ``units`` list is a 400, and a path that is not a known unit of
that project is a 409. A known unit is a ``doc_units`` row of that project: the
panel has no checkout of the Target Project and reads no repository.
The database's own refusal — a path the function will not accept, or one named
twice — is reported as a 409 with the function's message, never as a 500.
"""

from __future__ import annotations

import json
import posixpath

import psycopg
from psycopg.types.json import Jsonb

from agentctl import (architecture, codegraph, codegraph_store, debuglog,
                      decision_store)

from .. import markdown
from ..app import Response

COMPONENT = "panel"

# The human's Refresh is the panel's action, and its role is how it is made.
# It is recorded as the Task's ``created_by``.
ACTOR = "panel"

# The one generated title. The count is the number of units the
# human selected, and the wording is fixed, singular count included.
TITLE = "Refresh {count} documentation units"

# The project's opt-in and its docs directory. The
# directory is what the tab shows and what a unit path lives under.
_PROJECT = "SELECT id, docs_enabled, docs_dir FROM projects WHERE slug = %s"

# Every unit of one project, stale first (the contract), then by path. The Task
# that made a unit stale is a left join: a unit that has never been stamped is
# stale with no Task to name.
_UNITS = (
    "SELECT u.path, u.status, u.stamp, u.updated_at,"
    " t.id, t.title, t.state, t.pr_number, t.pr_url"
    " FROM doc_units u LEFT JOIN tasks t ON t.id = u.stale_since_task"
    " WHERE u.project_id = %s"
    " ORDER BY (u.status = 'stale') DESC, u.path"
)

# The units this project knows: the rows the Scheduler wrote. A path the
# human's browser sends that is not one of these is refused, not created.
_KNOWN = "SELECT path FROM doc_units WHERE project_id = %s"

# --- the Architecture Model ----------------------------------------------
#
# The project's own opt-in and the latest snapshot of it.
# The columns read are exactly the ones the section shows — no `dsl_sha256`, no
# DSL text, because the snapshot stores the normalised graph and nothing else.
# The panel renders the Mermaid itself; the sealed `structurizr`
# service is not the panel's to reach.
_ARCHITECTURE_PROJECT = (
    "SELECT id, architecture_enabled FROM projects WHERE slug = %s"
)
_ARCHITECTURE_SNAPSHOT = (
    "SELECT status, commit_sha, graph, errors, created_at"
    " FROM architecture_snapshots WHERE project_id = %s ORDER BY id DESC LIMIT 1"
)

#: The first line of the Mermaid text: a flowchart left to right, so a paste
#: elsewhere keeps the direction the section drew.
MERMAID_HEADER = "flowchart LR"


# --- small helpers --------------------------------------------------------------


def _refusal(message: str, status: int = 400) -> Response:
    """A route's own error, as the frontend tells it from the router's."""
    return Response.json({"ok": False, "error": message}, status)


def _ts(value):
    """A timestamp as the contract's ISO 8601 string, or None."""
    return None if value is None else value.isoformat()


def _one_line(error) -> str:
    message = " ".join(str(error).split())
    return message or error.__class__.__name__


def _message(error) -> str:
    """The database's own refusal message, without psycopg's decoration."""
    primary = getattr(getattr(error, "diag", None), "message_primary", None)
    return primary or _one_line(error)


def _body(request):
    """``(data, refusal)``: the JSON object a POST carries, or why it is refused."""
    if not request.body:
        return {}, None
    try:
        data = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, _refusal("the body must be a JSON object")
    if not isinstance(data, dict):
        return None, _refusal("the body must be a JSON object")
    return data, None


def _slug(request) -> str:
    return (request.query.get("project") or "").strip()


def _paths(raw):
    """``(paths, refusal)``: the unit paths a Refresh names.

    The contract's ``units`` is a list of paths — the ones the view listed from
    ``doc_units`` and the human ticked. Anything else is refused here, before a
    Task could be created for it.
    """
    if not isinstance(raw, list) or not raw:
        return None, _refusal("`units` must be a non-empty list of unit paths")
    paths = []
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip():
            return None, _refusal("every unit is a path")
        paths.append(entry.strip())
    return paths, None


def _project(connection, slug):
    """``(id, docs_enabled, docs_dir)`` for one slug, or None."""
    return connection.execute(_PROJECT, (slug,)).fetchone()


def _unit_row(row) -> dict:
    """One ``doc_units`` row as the contract's unit, with its stale flag."""
    (path, status, stamp, updated_at, task_id, title, state, pr_number,
     pr_url) = row
    stale_since = None
    if task_id is not None:
        stale_since = {"id": task_id, "title": title, "state": state,
                       "pr_number": pr_number, "pr_url": pr_url}
    return {"path": path, "status": status, "stamp": stamp,
            "updated_at": _ts(updated_at), "stale_since": stale_since}


def _body_text(paths) -> str:
    """The Task's own body: the units it must rewrite.

    A docs Worker's briefing renders this as its Goal, so it names the
    units rather than restating anything the panel already knows. It says
    nothing about *why* each unit was selected: the human may refresh a unit
    that is still fresh, and the Task is the same either way.
    """
    listed = "\n".join(f"- {path}" for path in paths)
    return ("Rewrite the documentation units the panel selected so that each"
            " describes the files it covers as they are now.\n\n"
            f"{listed}")


# --- the reads ------------------------------------------------------------------


def _units_handler(deps):
    def handle(request) -> Response:
        slug = _slug(request)
        if not slug:
            return _refusal("project is required")
        with deps.db() as connection:
            project = _project(connection, slug)
            if project is None:
                return _refusal(f"project {slug} is unknown", 404)
            project_id, enabled, directory = project
            # A project that has not opted in has no units, whatever rows a
            # previous opt-in left behind.
            units = [] if not enabled else [
                _unit_row(row) for row in
                connection.execute(_UNITS, (project_id,)).fetchall()]
        debuglog.emit(COMPONENT, "panel.docs_units", project=project_id,
                      enabled=enabled, units=len(units),
                      stale=sum(1 for unit in units
                                if unit["status"] == "stale"))
        return Response.json({"project": slug, "enabled": enabled,
                              "directory": directory, "units": units})
    return handle


# --- the human's Refresh --------------------------------------------------------


def _refresh_handler(deps):
    def handle(request) -> Response:
        data, refusal = _body(request)
        if refusal is not None:
            return refusal
        slug = data.get("project")
        if not isinstance(slug, str) or not slug.strip():
            return _refusal("project is required")
        slug = slug.strip()
        paths, refusal = _paths(data.get("units"))
        if refusal is not None:
            return refusal

        with deps.db() as connection:
            project = _project(connection, slug)
            if project is None:
                return _refusal(f"project {slug} is unknown", 404)
            project_id, enabled, _directory = project
            if not enabled:
                return _refusal(f"project {slug} has not opted into documentation")
            known = {row[0] for row in
                     connection.execute(_KNOWN, (project_id,)).fetchall()}
            unknown = [path for path in paths if path not in known]
            if unknown:
                return _refusal(
                    f"{unknown[0]} is not a documentation unit of {slug}", 409)
            try:
                # `covers` absent: the unit keeps the globs its own front matter
                # declares, and the Task declares none of its own.
                units = [{"path": path} for path in paths]
                task_id = connection.execute(
                    "SELECT tomsquad_human_create_docs_task(%s, %s, %s, %s, %s, %s)",
                    (slug, TITLE.format(count=len(paths)), _body_text(paths),
                     Jsonb(units), 0, ACTOR)).fetchone()[0]
                # The state is read back rather than assumed: the answer says
                # what the queue holds, and it holds a parked Task.
                state = connection.execute(
                    "SELECT state FROM tasks WHERE id = %s",
                    (task_id,)).fetchone()[0]
                connection.commit()
            except psycopg.Error as failure:
                connection.rollback()
                return _refusal(_message(failure), 409)

        debuglog.emit(COMPONENT, "panel.docs_refresh", project=project_id,
                      task=task_id, units=paths)
        return Response.json({"ok": True, "task": task_id, "state": state})
    return handle


# --- the Architecture section --------------------------------------------


def _label(value) -> str:
    """One free-text field as a Mermaid label: one line, quotes made harmless.

    A label is text inside a quoted string, and a newline or a double quote in
    it would end the label early; neither changes what the panel shows.
    """
    return " ".join(str(value if value is not None else "").split()).replace('"', "'")


def mermaid(graph) -> str:
    """Mermaid text for one normalised :class:`agentctl.architecture.Graph`.

    A **pure function** over the graph the snapshot's ``graph`` column holds —
    no service, no network, no model, no repository, no file. Elements become
    nodes in graph order (``n1``, ``n2``, …), each labelled with its name and
    kind; relationships become arrows labelled with their description and
    technology. A relationship whose ends are not both in the graph is skipped
    rather than drawn to nowhere. The text is deterministic, so one snapshot
    always renders the same bytes.
    """
    nodes: dict = {}
    for index, element in enumerate(graph.elements, 1):
        nodes.setdefault(str(element.id), f"n{index}")

    lines = [MERMAID_HEADER]
    for index, element in enumerate(graph.elements, 1):
        kind, name = _label(element.kind), _label(element.name)
        label = f"{name} ({kind})" if name and kind else (
            name or kind or str(element.id))
        lines.append(f'  n{index}["{label}"]')
    for relationship in graph.relationships:
        source = nodes.get(str(relationship.source))
        destination = nodes.get(str(relationship.destination))
        if source is None or destination is None:
            continue
        text = _label(relationship.description)
        technology = _label(relationship.technology)
        if technology:
            text = f"{text} ({technology})" if text else f"({technology})"
        lines.append(f'  {source} -->|"{text}"| {destination}' if text
                     else f"  {source} --> {destination}")
    return "\n".join(lines)


# --- the diagram ----------------------------------------------------------
#
# The picture, drawn from the graph the snapshot stored and from nothing else:
# the panel's own arithmetic, so no charting library
# is added and the sealed `structurizr` service is asked for nothing. This module
# decides where everything is; the view builds the SVG out of DOM nodes whose text
# it sets as text.

#: The box and the grid, in SVG user units: one column per C4 level — people, the
#: system under design, its containers, its components, the external systems —
#: and a row per element, so no two boxes can meet whatever the model holds.
BOX_W = 300
BOX_H = 68
ROW = 92
MARGIN_Y = 60
COLUMN_X = (40, 400, 780, 1160, 1560)
CANVAS_W = 1960

#: Where an edge's number sits along its own curve: mid-gap for an edge between
#: neighbouring columns, nearer its source for one that spans a column, so the
#: number does not land on a box the curve passes over.
EDGE_NEAR = 0.25
EDGE_MID = 0.5


def _detail(element) -> str:
    """One node's second line: a container's technology, else its C4 kind."""
    if element.kind == "softwareSystem":
        return "system"
    if element.kind == "container" and element.technology:
        return element.technology.split(",")[0].strip()
    return element.kind


def _columns(graph) -> dict:
    """``{element id: column}`` for one graph, from its own C4 kinds.

    The system under design is the software system a container names as its
    parent; a model that holds no container falls back to its first software
    system, so a small workspace draws as people and a system rather than as two
    externals. Anything that is neither a person, a system nor a container (a
    component, and whatever the DSL grows later) takes the component column.
    """
    system = next((str(element.parent) for element in graph.elements
                   if element.kind == "container" and element.parent is not None),
                  None)
    if system is None:
        system = next((str(element.id) for element in graph.elements
                       if element.kind == "softwareSystem"), None)
    columns: dict = {}
    for element in graph.elements:
        if element.kind == "person":
            column = 0
        elif element.kind == "softwareSystem":
            column = 1 if str(element.id) == system else 4
        elif element.kind == "container":
            column = 2
        else:
            column = 3
        columns[str(element.id)] = column
    return columns


def _curve(placed, columns, source, destination):
    """One edge's SVG path, and the point its number sits on.

    Between two columns the curve leaves the source's right edge and reaches the
    destination's left edge; within one column it bulges to the left, out of the
    way of the boxes it joins.
    """
    sx, sy = placed[source]
    dx, dy = placed[destination]
    span = abs(columns[source] - columns[destination])
    distance = EDGE_MID if span <= 1 else EDGE_NEAR

    if columns[source] == columns[destination]:
        x1, y1 = sx, sy + BOX_H - 10
        x2, y2 = dx, dy + 10
        c1, c2 = x1 - 60, x2 - 60
    elif sx < dx:
        x1, y1 = sx + BOX_W, sy + BOX_H / 2
        x2, y2 = dx, dy + BOX_H / 2
        c1, c2 = x1 + (x2 - x1) / 2, x2 - (x2 - x1) / 2
    else:
        x1, y1 = sx, sy + BOX_H / 2
        x2, y2 = dx + BOX_W, dy + BOX_H / 2
        c1, c2 = x1 - (x1 - x2) / 2, x2 + (x1 - x2) / 2

    path = (f"M {x1:.0f} {y1:.0f} C {c1:.0f} {y1:.0f},"
            f" {c2:.0f} {y2:.0f}, {x2:.0f} {y2:.0f}")
    u = 1 - distance
    label_x = (u ** 3 * x1 + 3 * u * u * distance * c1
               + 3 * u * distance * distance * c2 + distance ** 3 * x2)
    label_y = (u ** 3 * y1 + 3 * u * u * distance * y1
               + 3 * u * distance * distance * y2 + distance ** 3 * y2)
    return path, (int(round(label_x)), int(round(label_y)))


def diagram(graph):
    """The panel's own layout of one Architecture Snapshot graph.

    Returns ``{"width", "height", "nodes", "edges"}`` — every element placed once
    on a grid of one column per C4 level, and every relationship whose two ends
    are elements drawn once and numbered from 1 in the graph's own order — or
    ``None`` for a graph with no element, which is a model with nothing to draw.

    A **pure, deterministic function** of the graph and nothing else: no clock, no
    random source, no dictionary's order, no file, no database and no service.
    Each node carries ``id``, ``kind``, ``name``, ``detail`` and its box; each
    edge carries its ``number``, its ends, the relationship's own text, the SVG
    ``path`` and the point where the number sits on it. The view renders it as
    text, never as HTML (``ui.js``).
    """
    elements = list(graph.elements)
    if not elements:
        return None

    columns = _columns(graph)
    stack: dict = {}
    for element in elements:
        stack.setdefault(columns[str(element.id)], []).append(element)

    height = max(len(members) for members in stack.values()) * ROW + 2 * MARGIN_Y
    placed: dict = {}
    for column, members in stack.items():
        span = (len(members) - 1) * ROW
        top = (height - span) / 2
        for index, element in enumerate(members):
            placed[str(element.id)] = (COLUMN_X[column], top + index * ROW)

    nodes = []
    for element in elements:
        x, y = placed[str(element.id)]
        nodes.append({"id": str(element.id), "kind": element.kind,
                      "name": element.name, "detail": _detail(element),
                      "x": int(round(x)), "y": int(round(y)),
                      "w": BOX_W, "h": BOX_H})

    edges = []
    for relationship in graph.relationships:
        source = str(relationship.source)
        destination = str(relationship.destination)
        if source not in placed or destination not in placed:
            continue
        path, (label_x, label_y) = _curve(placed, columns, source, destination)
        edges.append({"number": len(edges) + 1, "from": source, "to": destination,
                      "description": relationship.description,
                      "technology": relationship.technology,
                      "path": path, "label_x": label_x, "label_y": label_y})

    return {"width": CANVAS_W, "height": int(round(height)), "nodes": nodes,
            "edges": edges}


def _architecture_answer(enabled: bool, snapshot) -> dict:
    """The *Panel views* contract's answer, from the opt-in and one row.

    Every key is present in every answer. A project that has not opted in, and
    an opted-in project with no snapshot, both answer nulls for everything but
    ``enabled``. ``mermaid`` and ``diagram`` are null unless the status is
    ``valid`` — and ``diagram`` is null as well for a graph with no element,
    which is a model with nothing to draw; the view renders the note, and
    the route never fails for a model the parser refused.
    """
    answer = {"enabled": enabled, "status": None, "commit": None,
              "created_at": None, "errors": None, "elements": None,
              "relationships": None, "mermaid": None, "diagram": None}
    if snapshot is None:
        return answer
    status, commit, document, errors, created_at = snapshot
    graph = architecture.Graph.from_json(document) if document else None
    answer.update({
        "status": status,
        "commit": commit,
        "created_at": _ts(created_at),
        "errors": errors,
        "elements": len(graph.elements) if graph is not None else None,
        "relationships": len(graph.relationships) if graph is not None else None,
        "mermaid": (mermaid(graph)
                    if status == "valid" and graph is not None else None),
        "diagram": (diagram(graph)
                    if status == "valid" and graph is not None else None),
    })
    return answer


def _architecture_handler(deps):
    def handle(request) -> Response:
        slug = (request.params.get("slug") or "").strip()
        if not slug:
            return _refusal("project is required")
        with deps.db() as connection:
            project = connection.execute(_ARCHITECTURE_PROJECT, (slug,)).fetchone()
            if project is None:
                return _refusal(f"project {slug} is unknown", 404)
            project_id, enabled = project
            snapshot = None
            # A project that has not opted in has no model, whatever a previous
            # opt-in left behind in the queue.
            if enabled:
                snapshot = connection.execute(
                    _ARCHITECTURE_SNAPSHOT, (project_id,)).fetchone()
        answer = _architecture_answer(bool(enabled), snapshot)
        debuglog.emit(COMPONENT, "panel.architecture", project=project_id,
                      enabled=answer["enabled"], status=answer["status"],
                      elements=answer["elements"],
                      relationships=answer["relationships"])
        return Response.json(answer)
    return handle


# --- the code graph, beside the architecture model -----------------------
#
# The second model of a project, and the computed one: the
# latest Code-Graph Snapshot's own row, read from the Queue. The route answers
# what the row says — its status, its commit, its errors and the two counts its
# `summary` already holds — and derives nothing: no graph is rebuilt and no
# service is asked. The stored document is read for the picture and for
# nothing else. The graph is not opt-in, so there is no switch for `enabled` to
# report as off; the key stays so both sections read one shape.
_CODEGRAPH_PROJECT = "SELECT id FROM projects WHERE slug = %s"


# --- the code graph as a picture ------------------------------------------
#
# The architecture diagram's terms, for the second model:
# the panel's own arithmetic over the graph the snapshot stored, so no charting
# library is added and nothing is asked of any service. This module decides where
# everything is; the view builds the SVG out of DOM nodes whose text it sets as
# text. A code graph is not five C4 levels but files and what each declares, so
# the grid is its own: one stack per source file — the file's box, and under it,
# indented, one row per declaration — and the stacks dealt into columns.

#: The grid, in SVG user units. A column is one box wide; the gap between two
#: columns is where the edges run, and the left margin is where an edge between
#: two boxes of one column bulges.
CODE_BOX_W = 320
CODE_FILE_H = 34
CODE_ROW_H = 24
CODE_ROW_GAP = 4
CODE_INDENT = 20
CODE_STACK_GAP = 28
CODE_COLUMNS = 4
CODE_COLUMN_STEP = 480
CODE_MARGIN_X = 80
CODE_MARGIN_Y = 40
CODE_BULGE = 60
CODE_CANVAS_W = CODE_MARGIN_X + CODE_COLUMNS * CODE_COLUMN_STEP

#: Where an edge's number sits along its own curve. One file often reaches the
#: same neighbour many times, and those curves are one curve: the numbers take
#: turns along it so they do not all land on one point.
CODE_LABEL_AT = (0.5, 0.35, 0.65, 0.2, 0.8, 0.425, 0.575, 0.275, 0.725)


def _code_curve(source, destination, at: float):
    """One edge's SVG path between two placed boxes, and its number's point.

    Between two columns the curve leaves the side of the source that faces the
    destination and reaches the facing side of the destination; within one
    column it leaves and reaches the left side and bulges into the margin.
    """
    sx, sy, sw, sh = source
    dx, dy, dw, dh = destination
    y1, y2 = sy + sh / 2, dy + dh / 2
    if sx + sw <= dx:
        x1, x2 = sx + sw, dx
        c1 = c2 = (x1 + x2) / 2
    elif dx + dw <= sx:
        x1, x2 = sx, dx + dw
        c1 = c2 = (x1 + x2) / 2
    else:
        x1, x2 = sx, dx
        c1 = c2 = min(x1, x2) - CODE_BULGE

    path = (f"M {x1:.0f} {y1:.0f} C {c1:.0f} {y1:.0f},"
            f" {c2:.0f} {y2:.0f}, {x2:.0f} {y2:.0f}")
    u = 1 - at
    label_x = (u ** 3 * x1 + 3 * u * u * at * c1
               + 3 * u * at * at * c2 + at ** 3 * x2)
    label_y = (u ** 3 * y1 + 3 * u * u * at * y1
               + 3 * u * at * at * y2 + at ** 3 * y2)
    return path, (int(round(label_x)), int(round(label_y)))


def code_diagram(graph):
    """The panel's own layout of one Code-Graph Snapshot's graph.

    Returns ``{"width", "height", "nodes", "edges"}`` — every element placed
    once, and every relationship whose two ends are elements drawn once and
    numbered from 1 in the graph's own order — or ``None`` for a graph with no
    element, which is a graph with nothing to draw. A relationship that names no
    element (an import of a module the tree does not hold) is skipped rather
    than drawn to nowhere, and takes no number.

    The elements of one source file are one stack, in the graph's own order: a
    ``file`` element is a full-width box and anything else an indented row. The
    stacks are dealt, in the order the graph first names their file, to the
    column that is shortest so far (the leftmost on a tie), so no two boxes can
    meet whatever the graph holds.

    A **pure, deterministic function** of the graph and nothing else: no clock,
    no random source, no file, no database and no service. **No id of the
    document is in the answer**: a node's ``key`` is its place
    in the graph (``n1``, ``n2``, …), an edge names its ends by those keys, and
    what a node says about itself is its ``kind``, its ``name`` and its
    ``path``. An edge carries the relationship's own ``relation``,
    ``confidence`` and the site that states it. The view renders it as text,
    never as HTML (``ui.js``).
    """
    elements = list(graph.elements)
    if not elements:
        return None

    stacks: dict = {}
    for index, element in enumerate(elements):
        stacks.setdefault(element.source_file, []).append(index)

    boxes: dict = {}
    bottoms = [CODE_MARGIN_Y] * CODE_COLUMNS
    for members in stacks.values():
        column = bottoms.index(min(bottoms))
        left = CODE_MARGIN_X + column * CODE_COLUMN_STEP
        y = bottoms[column]
        for index in members:
            if elements[index].kind == codegraph.FILE:
                box = (left, y, CODE_BOX_W, CODE_FILE_H)
            else:
                box = (left + CODE_INDENT, y, CODE_BOX_W - CODE_INDENT,
                       CODE_ROW_H)
            boxes[index] = box
            y += box[3] + CODE_ROW_GAP
        bottoms[column] = y - CODE_ROW_GAP + CODE_STACK_GAP
    height = max(bottoms) - CODE_STACK_GAP + CODE_MARGIN_Y

    nodes = []
    placed: dict = {}
    for index, element in enumerate(elements):
        x, y, w, h = boxes[index]
        # The first element to carry an id is the one a relationship means.
        placed.setdefault(element.id, index)
        nodes.append({"key": f"n{index + 1}", "kind": element.kind,
                      "name": element.name, "path": element.source_file,
                      "x": x, "y": y, "w": w, "h": h})

    edges = []
    for relationship in graph.relationships:
        source = placed.get(relationship.source)
        destination = placed.get(relationship.destination)
        if source is None or destination is None:
            continue
        at = CODE_LABEL_AT[len(edges) % len(CODE_LABEL_AT)]
        path, (label_x, label_y) = _code_curve(boxes[source], boxes[destination],
                                               at)
        edges.append({"number": len(edges) + 1, "from": f"n{source + 1}",
                      "to": f"n{destination + 1}",
                      "relation": relationship.relation,
                      "confidence": relationship.confidence,
                      "via_file": relationship.via_file,
                      "via_location": relationship.via_location,
                      "path": path, "label_x": label_x, "label_y": label_y})

    return {"width": CODE_CANVAS_W, "height": height, "nodes": nodes,
            "edges": edges}


def _codegraph_diagram(connection, snapshot):
    """The picture of one row, or ``None`` — read from the Queue and nowhere else.

    Only a ``valid`` row recorded a document, so only a ``valid`` row is asked
    for one. A row whose bytes do not agree with the size and hash it recorded
    (:class:`agentctl.codegraph_store.Tampered`), or do not read as a document,
    has no picture; the section's own facts are the row's and are still answered.
    """
    if snapshot is None or snapshot["status"] != "valid":
        return None
    try:
        document = codegraph_store.document(connection, snapshot["id"])
        return code_diagram(codegraph.Graph.from_json(document))
    except (codegraph_store.Tampered, LookupError, ValueError):
        return None


def _codegraph_answer(snapshot, diagram=None) -> dict:
    """The *Panel views* contract's answer, from one row or from none.

    Every key is present in every answer. A project with no row answers nulls
    for everything but ``enabled``; a row that recorded no document (every
    status but ``valid``) answers the zero counts its ``summary`` holds.
    ``diagram`` is the picture the caller read for the row, or null.
    """
    answer = {"enabled": True, "status": None, "commit": None,
              "created_at": None, "errors": None, "elements": None,
              "relationships": None, "diagram": None}
    if snapshot is None:
        return answer
    summary = snapshot.get("summary") or {}
    answer.update({
        "status": snapshot["status"],
        "commit": snapshot["commit_sha"],
        "created_at": _ts(snapshot["created_at"]),
        "errors": snapshot["errors"],
        "elements": summary.get("elements"),
        "relationships": summary.get("relationships"),
        "diagram": diagram,
    })
    return answer


def _codegraph_handler(deps):
    def handle(request) -> Response:
        slug = (request.params.get("slug") or "").strip()
        if not slug:
            return _refusal("project is required")
        with deps.db() as connection:
            project = connection.execute(_CODEGRAPH_PROJECT, (slug,)).fetchone()
            if project is None:
                return _refusal(f"project {slug} is unknown", 404)
            project_id = project[0]
            snapshot = codegraph_store.latest(connection, project_id)
            diagram = _codegraph_diagram(connection, snapshot)
        answer = _codegraph_answer(snapshot, diagram)
        debuglog.emit(COMPONENT, "panel.codegraph", project=project_id,
                      status=answer["status"], elements=answer["elements"],
                      relationships=answer["relationships"])
        return Response.json(answer)
    return handle


# --- the Decision Record ----------------------------------------------------
#
# The record the builder read at the default branch's head, and the Planner's
# proposals beside it. Both are Queue rows: the panel reads no repository, and
# nothing here writes — an entry gets in by the human's merge in the forge.

_DECISIONS_PROJECT = "SELECT id, decisions_path FROM projects WHERE slug = %s"

_DECISION_PROPOSALS = (
    "SELECT id, title, link, state, branch, base_commit, pr_number, pr_url,"
    " refused, requested_at, answered_at FROM decision_proposals"
    " WHERE project_id = %s ORDER BY id DESC LIMIT %s")

#: The most proposals the section lists, newest first.
PROPOSALS_SHOWN = 20


def _decisions_answer(path, stored, proposals) -> dict:
    """The section's answer: every key in every answer.

    ``path`` is the project's opt-in (``None`` for a project that keeps no
    record), ``stored`` :func:`agentctl.decision_store.latest`'s answer or
    ``None`` when the builder has not read the record yet. Each entry's links
    carry whether they name a file at that commit, so the view marks a broken
    one where it stands; ``broken`` and ``unlinked`` are the record's own lists.
    """
    answer = {"enabled": path is not None, "path": path, "status": None,
              "commit": None, "recorded_at": None, "sha256": None, "bytes": None,
              "entries": [], "broken": [], "unlinked": [], "error": None,
              "text": None, "proposals": [_proposal(row) for row in proposals]}
    if stored is None:
        return answer
    record = stored["record"]
    broken = set(record["broken"])
    answer.update({
        "path": record["path"],
        "status": record["status"],
        "commit": stored["commit"],
        "recorded_at": _ts(stored["recorded_at"]),
        "sha256": record["sha256"],
        "bytes": record["bytes"],
        "entries": [{"id": entry.get("id"), "title": entry.get("title") or "",
                     "links": [{"path": link, "broken": link in broken}
                               for link in entry.get("links") or ()]}
                    for entry in record["entries"]],
        "broken": list(record["broken"]),
        "unlinked": list(record["unlinked"]),
        "error": record["error"],
        "text": record["text"] if record["status"] == "valid" else None,
    })
    return answer


def _proposal(row) -> dict:
    (proposal_id, title, link, state, branch, base, number, url, refused,
     requested_at, answered_at) = row
    return {"id": proposal_id, "title": title, "link": link, "state": state,
            "branch": branch, "base_commit": base, "pr_number": number,
            "pr_url": url, "refused": refused,
            "requested_at": _ts(requested_at), "answered_at": _ts(answered_at)}


def _decisions_handler(deps):
    def handle(request) -> Response:
        slug = (request.params.get("slug") or "").strip()
        if not slug:
            return _refusal("project is required")
        with deps.db() as connection:
            project = connection.execute(_DECISIONS_PROJECT, (slug,)).fetchone()
            if project is None:
                return _refusal(f"project {slug} is unknown", 404)
            project_id, path = project
            stored = proposals = None
            if path:
                stored = decision_store.latest(connection, project_id)
                # A row read under another path than the project names now is
                # not this record: the builder reads the new path at its next head.
                if stored is not None and stored["record"]["path"] != path:
                    stored = None
            proposals = connection.execute(
                _DECISION_PROPOSALS, (project_id, PROPOSALS_SHOWN)).fetchall()
        answer = _decisions_answer(path or None, stored, proposals)
        debuglog.emit(COMPONENT, "panel.decisions", project=project_id,
                      enabled=answer["enabled"], status=answer["status"],
                      entries=len(answer["entries"]),
                      broken=len(answer["broken"]),
                      unlinked=len(answer["unlinked"]),
                      proposals=len(answer["proposals"]))
        return Response.json(answer)
    return handle


# --- the two reads a reader needs ----------------------------------------
#
# The Queue records what each unit says and ``markdown.blocks`` turns a body into
# blocks; these two routes are how a person reads it. Both read `doc_units` with the panel's role
# and nothing else, both are scoped to one project, and neither
# writes. Nothing here calls a model, opens a socket or puts a unit's text in an
# event: the emits carry counts.

#: The search's own bounds: the results a caller gets by default, the ceiling it
#: may ask for, and how much of a unit's body a snippet carries.
SEARCH_LIMIT = 20
SEARCH_CEILING = 100
SNIPPET = 240

# The unit a person opened: its own recorded text, its links, and the state the
# Scheduler last wrote. One row, or none — a path that is not a unit of this
# project is refused rather than answered with an empty page.
_PAGE = ("SELECT path, title, body, links, status, stamp, truncated, read_commit,"
         " read_at, updated_at FROM doc_units"
         " WHERE project_id = %s AND path = %s")

# Every unit of the project, in path order: what a recorded link target is
# resolved against, and where the backlinks are read from. The store keeps the
# targets as the unit's own text wrote them, so the resolution happens here.
_ALL_UNITS = ("SELECT path, title, links FROM doc_units WHERE project_id = %s"
              " ORDER BY path")

# The search: the `search` column, matched with PostgreSQL's own
# full-text search under the `simple` configuration, a title match first and the
# rest by path. The query is passed three times — to match with, to order by and
# for nothing else — and `websearch_to_tsquery` takes whatever a person typed.
_SEARCH = ("SELECT path, title, body FROM doc_units"
           " WHERE project_id = %s AND search @@ websearch_to_tsquery('simple', %s)"
           " ORDER BY (position(lower(%s) in lower(coalesce(title, ''))) > 0) DESC,"
           " path LIMIT %s")


def _reader_project(connection, slug):
    """``(id, enabled)`` for one slug, or None when the project is unknown."""
    row = _project(connection, slug)
    return None if row is None else (row[0], row[1])


def _limit(raw):
    """``(limit, refusal)``: the search's own bound, or why it is refused."""
    text = "" if raw is None else str(raw).strip()
    if not text:
        return SEARCH_LIMIT, None
    if not text.isdigit() or not 1 <= int(text) <= SEARCH_CEILING:
        return None, _refusal(f"`limit` must be a whole number between 1 and"
                              f" {SEARCH_CEILING}")
    return int(text), None


def _resolve(target, path: str) -> str | None:
    """The unit path a recorded link target names, or None when it is not a unit.

    A target that leaves the project — a scheme, a ``mailto:``, an absolute path,
    a bare fragment — names no unit here, and neither does one that climbs out of
    the docs directory. A relative target is read from the directory the linking
    unit lives in, which is how a browser reads it (the target is recorded as
    the unit wrote it, not a resolved path).
    """
    text = str(target or "").strip()
    if not text or "://" in text or text.startswith(("mailto:", "#", "/")):
        return None
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(path), text))
    if joined in (".", "") or joined.startswith(".."):
        return None
    return joined


def _page_answer(slug: str, path: str, row, others) -> dict:
    """One unit as the *Panel views* contract's answer.

    Every link is resolved once and reported as it stands: the target the unit's
    own text wrote, the unit of this project it names (or null), that unit's
    title, and whether it exists at all. The backlinks are the units of the same
    project whose own recorded targets name this one, in path order, and a unit
    that links to itself is not its own backlink.
    """
    (stored, title, body, links, status, stamp, truncated, read_commit, read_at,
     updated_at) = row
    known = {other[0]: other[1] or other[0] for other in others}
    resolved = []
    for target in links or ():
        unit = _resolve(target, stored)
        unit = unit if unit in known else None
        resolved.append({"target": target, "path": unit,
                         "title": known.get(unit) if unit is not None else None,
                         "exists": unit is not None})
    backlinks = []
    for other_path, other_title, other_links in others:
        if other_path == stored:
            continue
        if any(_resolve(target, other_path) == stored
               for target in other_links or ()):
            backlinks.append({"path": other_path,
                              "title": other_title or other_path})
    return {"project": slug, "path": stored, "title": title or stored,
            "blocks": markdown.blocks(body), "links": resolved,
            "backlinks": backlinks, "status": status, "stamp": stamp,
            "truncated": truncated, "read_commit": read_commit,
            "read_at": _ts(read_at), "updated_at": _ts(updated_at)}


def _snippet(body, query) -> str:
    """A bounded, single-line window of a unit's own body around its first match.

    The window is plain text: whitespace collapsed, ``…`` where it was cut, and
    never markup. A query the body does not carry literally — a title match, or a
    word the database matched and this window did not — reads as the body's own
    opening, because a snippet is a hint and not a second search.
    """
    text = " ".join(str(body or "").split())
    needle = ""
    for word in str(query or "").split():
        cleaned = word.strip("\"'()[]{}.,;:!?*")
        if cleaned:
            needle = cleaned
            break
    where = text.lower().find(needle.lower()) if needle else -1
    start = max(0, where - SNIPPET // 3) if where >= 0 else 0
    window = text[start:start + SNIPPET]
    if start > 0:
        window = "… " + window.lstrip()
    if start + SNIPPET < len(text):
        window = window.rstrip() + " …"
    return window


def _result(query: str, row) -> dict:
    """One search result: the unit, its title, its snippet and what matched."""
    path, title, body = row
    name = title or path
    return {"path": path, "title": name, "snippet": _snippet(body, query),
            "matched": "title" if query.lower() in name.lower() else "body"}


def _page_handler(deps):
    def handle(request) -> Response:
        slug = _slug(request)
        if not slug:
            return _refusal("project is required")
        path = (request.query.get("path") or "").strip()
        if not path:
            return _refusal("path is required")
        with deps.db() as connection:
            project = _reader_project(connection, slug)
            if project is None:
                return _refusal(f"project {slug} is unknown", 404)
            project_id, enabled = project
            # A project that has not opted in has no units, whatever rows an
            # earlier opt-in left behind — and this read is refused
            # rather than answered with an empty page.
            if not enabled:
                return _refusal(
                    f"project {slug} has not opted into documentation", 404)
            row = connection.execute(_PAGE, (project_id, path)).fetchone()
            if row is None:
                return _refusal(
                    f"{path} is not a documentation unit of {slug}", 404)
            others = connection.execute(_ALL_UNITS, (project_id,)).fetchall()
        answer = _page_answer(slug, path, row, others)
        debuglog.emit(COMPONENT, "panel.docs_page", project=project_id,
                      blocks=len(answer["blocks"]),
                      links=len(answer["links"]),
                      backlinks=len(answer["backlinks"]))
        return Response.json(answer)
    return handle


def _search_handler(deps):
    def handle(request) -> Response:
        slug = _slug(request)
        if not slug:
            return _refusal("project is required")
        query = (request.query.get("q") or "").strip()
        if not query:
            return _refusal("q is required")
        limit, refusal = _limit(request.query.get("limit"))
        if refusal is not None:
            return refusal
        with deps.db() as connection:
            project = _reader_project(connection, slug)
            if project is None:
                return _refusal(f"project {slug} is unknown", 404)
            project_id, enabled = project
            if not enabled:
                return _refusal(
                    f"project {slug} has not opted into documentation", 404)
            rows = connection.execute(
                _SEARCH, (project_id, query, query, limit)).fetchall()
        results = [_result(query, row) for row in rows]
        debuglog.emit(COMPONENT, "panel.docs_search", project=project_id,
                      results=len(results), limit=limit)
        return Response.json({"project": slug, "q": query, "limit": limit,
                              "count": len(results), "results": results})
    return handle


def register(router, deps) -> None:
    """The Docs tab's routes: the units, the parked Task a Refresh asks for,
    the Architecture and Decision Record sections, and the reader's two reads."""
    router.add("GET", "/api/docs/units", _units_handler(deps))
    router.add("POST", "/api/docs/refresh", _refresh_handler(deps))
    router.add("GET", "/api/docs/page", _page_handler(deps))
    router.add("GET", "/api/docs/search", _search_handler(deps))
    router.add("GET", "/api/projects/<slug>/architecture",
               _architecture_handler(deps))
    router.add("GET", "/api/projects/<slug>/codegraph",
               _codegraph_handler(deps))
    router.add("GET", "/api/projects/<slug>/decisions",
               _decisions_handler(deps))
