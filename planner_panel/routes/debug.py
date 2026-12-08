"""planner_panel/routes/debug.py — the debug view's routes.

The debug sink is how this system gets diagnosed, and the panel is
where a human reads it. Four read-only routes, the first three exactly as the
*Panel views* contract gives them:

- ``GET /api/debug/executions`` — the Task executions from
  ``agentctl.history.executions()``, the run history queried from the ``events``
  table, plus ``sink``: whether this execution has a directory in the debug
  root. The panel is the reader, never the recorder.
- ``GET /api/debug/executions/<task>/<epoch>`` — one execution's events, in id
  order, with the correlation and payload keys the live stream carries, so the
  read view and the live view are the same lines. It answers one page —
  ``limit`` events after the id ``after`` — and ``next``, the id the following
  page starts after, or ``null`` when this was the last; ``kind`` (one or
  several, comma-separated), ``attempt`` and ``errors=1`` narrow it.
- ``GET /api/debug/blob?path=`` — one blob — a full transcript or a full
  command output — as ``text/plain``, read-only.
- ``GET /api/debug/why/<task>`` — why one attempt of a Task failed, in one
  answer (``agentctl.history.why_failed``): the gate, the endpoint's own words
  where it refused a request, the Worker's last tool calls, the end of the
  recorded output and what the attempt had spent. ``attempt`` names one;
  without it the Task's newest failed attempt is read. Where the sink holds
  the last call's result, its end is added as ``last_result_tail``.

**Nothing is served outside the debug root** (HARD RULES): an empty path, a
path that is absolute, a path with a ``..`` segment, and a path that resolves
through a symlink to anywhere but this root are all refused, and the refusal
names no file. The path a caller sends is the ``blob_path`` an event's own
fields carry, relative to the root, and it must name a file under that
execution's ``blobs/`` directory — the only files the sink writes that are
meant to be read whole.

Nothing here writes, and nothing here reads a Forgejo issue. The
sink holds Target Project source, so all three routes need a session like every
other route; the router enforces that, not this module.
"""

from __future__ import annotations

import re
from pathlib import Path

from agentctl import debuglog, history

from ..app import Response

COMPONENT = "panel"

# One blob path: `p<project>/t<task>-e<epoch>/blobs/<name>`, every segment an
# ordinary name. A `..` or an absolute path never even reaches the filesystem.
_EXEC_RE = re.compile(r"^p(?P<project>\d+)/t(?P<task>\d+)-e(?P<epoch>\d+)$")
_BLOB_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")

# One page of an execution's events, and the words that switch `errors` on.
EVENTS_PAGE = 1000
ERRORS_ON = ("1", "true", "yes")

# What a served blob is: recorded run output, shown as text and never as HTML.
BLOB_HEADERS = {
    "Content-Type": "text/plain; charset=utf-8",
    "Cache-Control": "no-store",
}


def _root() -> Path:
    """This panel's view of the debug root — read-only, per its mount."""
    return debuglog._root()


def _refusal(message: str, status: int) -> Response:
    """A route's own error, as the frontend tells it from the router's (404 text)."""
    return Response.json({"ok": False, "error": message}, status)


def _ts(value):
    """A timestamp as the contract's ISO 8601 string, or None.

    The history returns raw datetimes; the panel's JSON carries strings (the
    *Panel views* contract), exactly as the board's and the Task view's cards do.
    """
    return None if value is None else value.isoformat()


def _sink_exists(root: Path, project_id, row: dict) -> bool:
    """Whether this execution has a sink directory — the ``sink`` the view draws.

    A missing directory is a fact worth showing (debugging was off, or the
    execution is older than retention), never an error. It decides nothing, so
    it does not need the blob route's resolving check: it only tests a
    directory the sink itself names.
    """
    if project_id is None:
        return False
    try:
        directory = debuglog.exec_dir(project_id, row["task"], row["epoch"])
        return directory.is_dir()
    except Exception:
        return False


def _relative_blob(root: Path, raw: str) -> Path | None:
    """``root`` joined with a blob path, or None when it is not one.

    A path is a blob only when it is relative, every segment is an ordinary
    name (so no ``..`` and no absolute path), it is shaped
    ``p<project>/t<task>-e<epoch>/blobs/<name>``, and what it resolves to —
    symlinks included — is still under the root. ``Path.resolve`` follows
    links, so a symlink that escapes fails here rather than being served.
    """
    if not raw or raw.startswith("/") or raw.startswith("\\"):
        return None
    if "\\" in raw or "\x00" in raw:
        return None
    parts = raw.split("/")
    if any(part in ("", ".", "..") or not _BLOB_RE.match(part) for part in parts):
        return None
    if len(parts) != 4 or parts[2] != "blobs" or not _EXEC_RE.match(f"{parts[0]}/{parts[1]}"):
        return None
    try:
        resolved = (root / raw).resolve()
        inside = resolved.is_relative_to(root.resolve())
    except (OSError, ValueError):
        return None
    if not inside:
        return None
    try:
        return resolved if resolved.is_file() else None
    except OSError:
        return None


def _executions_handler(deps):
    def handle(request) -> Response:
        with deps.db() as connection:
            rows = history.executions(connection)
            # The history answers the project's slug; a sink directory is named
            # by the project's id (``debuglog.exec_dir``), so the two are
            # matched here rather than guessed. The retired rows are named too:
            # an execution one ran is still in the sink and in the history, and
            # a name, never an id, is what a person reads it by.
            ids = {slug: project_id for project_id, slug in connection.execute(
                "SELECT id, slug FROM projects").fetchall()}
            connection.commit()
        root = _root()
        executions = [{"project": row["project"], "task": row["task"],
                       "epoch": row["epoch"], "first_ts": _ts(row["first_ts"]),
                       "last_ts": _ts(row["last_ts"]), "events": row["events"],
                       "components": row["components"], "state": row["state"],
                       "sink": _sink_exists(root, ids.get(row["project"]), row)}
                      for row in rows]
        debuglog.emit(COMPONENT, "panel.debug_executions", executions=len(executions))
        return Response.json({"executions": executions})

    return handle


def _whole(request, name: str, default, *, low: int, high: int):
    """One whole-number query parameter, clamped; ``default`` when it is
    absent or cannot be read — a page bound is never an error."""
    raw = (request.query.get(name) or "").strip()
    try:
        return max(low, min(high, int(raw)))
    except ValueError:
        return default


def _events_handler(deps):
    def handle(request) -> Response:
        task, epoch = request.params["task"], request.params["epoch"]
        limit = _whole(request, "limit", EVENTS_PAGE, low=1, high=EVENTS_PAGE)
        after = _whole(request, "after", 0, low=0, high=2 ** 62)
        attempt = _whole(request, "attempt", None, low=0, high=2 ** 62)
        kinds = tuple(kind.strip() for kind in
                      (request.query.get("kind") or "").split(",") if kind.strip())
        errors = (request.query.get("errors") or "").strip().lower() in ERRORS_ON
        with deps.db() as connection:
            # One more than the page: whether another page follows is read,
            # never guessed from a full one.
            events = history.events_for(connection, task, epoch, after_id=after,
                                        limit=limit + 1, kinds=kinds,
                                        attempt=attempt, errors=errors)
        more = len(events) > limit
        events = events[:limit]
        debuglog.emit(COMPONENT, "panel.debug_execution", task=task, epoch=epoch,
                      events=len(events), more=more)
        return Response.json({"events": [dict(event, ts=_ts(event["ts"]))
                                         for event in events],
                              "next": events[-1]["id"] if more else None})

    return handle


def _blob_handler(deps):
    def handle(request) -> Response:
        raw = (request.query.get("path") or "").strip()
        if not raw:
            return _refusal("path is required — the blob_path of an event", 400)
        path = _relative_blob(_root(), raw)
        if path is None:
            return _refusal("no blob at that path inside the debug root", 404)
        try:
            body = path.read_bytes()
        except OSError:
            return _refusal("the blob could not be read", 404)
        debuglog.emit(COMPONENT, "panel.debug_blob", path=raw, bytes=len(body))
        return Response(200, BLOB_HEADERS, body)

    return handle


def _last_result_tail(why: dict) -> str | None:
    """The end of the last tool call's result, when the sink has its blob.

    The events hold a result's size and its blob path, never its text; the
    text is in the sink, which a deployment may have switched off. A blob that
    is not there is ``None`` — a fact, not an error.
    """
    for action in reversed(why.get("last_actions") or []):
        path = _relative_blob(_root(), action.get("result_blob") or "")
        if path is None:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        return "\n".join(text.splitlines()[-history.WHY_TAIL_LINES:])
    return None


def _why_handler(deps):
    def handle(request) -> Response:
        task = request.params["task"]
        attempt = _whole(request, "attempt", None, low=0, high=2 ** 62)
        with deps.db() as connection:
            why = history.why_failed(connection, task, attempt=attempt)
        if why is None:
            return _refusal(f"no Task {task}", 404)
        found = why["attempt"]
        if found is not None:
            found["started_at"] = _ts(found["started_at"])
            found["finished_at"] = _ts(found["finished_at"])
            why["last_result_tail"] = _last_result_tail(why)
        debuglog.emit(COMPONENT, "panel.debug_why", task=task,
                      attempt=None if found is None else found["id"])
        return Response.json(why)

    return handle


def register(router, deps) -> None:
    """The Debug tab's four routes. Nothing here registers a write."""
    router.add("GET", "/api/debug/why/<int:task>", _why_handler(deps))
    router.add("GET", "/api/debug/executions", _executions_handler(deps))
    router.add("GET", "/api/debug/executions/<int:task>/<int:epoch>",
               _events_handler(deps))
    router.add("GET", "/api/debug/blob", _blob_handler(deps))
