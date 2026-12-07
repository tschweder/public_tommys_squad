"""planner_panel/routes/events.py — the live event stream.

``GET /api/events/stream?project=&task=&epoch=`` answers ``text/event-stream``:
the newest 200 matching events in id order — the replay —
and then every new one as the database notifies it, each as
``id: <id>\\ndata: <json>\\n\\n``, with a ``: ping`` comment every fifteen
seconds so a dead peer is noticed. A ``Last-Event-ID`` header resumes after what
the browser already saw, and the filters apply to both parts.

The events come from ``planner_panel/events.py``'s listener — PostgreSQL's own
notifications on the ``events`` table — never from a file and never from a
polling loop. Nothing here writes, and no Forgejo issue is read.
"""

from __future__ import annotations

from agentctl import debuglog

from .. import events
from ..app import Response

COMPONENT = "panel"

# A stream body, not a document: never cached, never buffered by a proxy.
HEADERS = {
    "Content-Type": "text/event-stream; charset=utf-8",
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
}


def _positive_int(value):
    """``(number, ok)``: an id or epoch is a run of digits, nothing else."""
    if value is None or value == "":
        return None, True
    text = str(value).strip()
    if not text.isdigit():
        return None, False
    return int(text), True


def _filters(request):
    """The three filters, or a 400 response describing the first bad one."""
    project = (request.query.get("project") or "").strip() or None
    filters = {"project": project, "task": None, "epoch": None}
    for name in ("task", "epoch"):
        number, ok = _positive_int(request.query.get(name))
        if not ok:
            return None, Response.json(
                {"ok": False, "error": f"{name} must be an integer"}, 400)
        filters[name] = number
    return filters, None


def _resume_id(request) -> int:
    """Where the browser left off; a header we cannot read resumes at the start."""
    number, ok = _positive_int(request.header("last-event-id"))
    if not ok or number is None:
        return 0
    return number


def _stream_handler(deps):
    def handle(request) -> Response:
        filters, refusal = _filters(request)
        if refusal is not None:
            return refusal
        after = _resume_id(request)

        live = events.listener()
        subscriber = live.subscribe(**filters)
        # The listener is listening (or will be shortly); the replay is read
        # after the subscription, so an event committed in between is in one
        # part or the other, never in neither.
        live.wait_ready()
        try:
            with deps.db() as connection:
                replayed = events.replay(connection, after=after, **filters)
        except Exception:
            live.unsubscribe(subscriber)
            raise

        debuglog.emit(COMPONENT, "panel.events_stream", project=filters["project"],
                      task=filters["task"], epoch=filters["epoch"],
                      replayed=len(replayed), last_event_id=after,
                      listening=live.ready())
        return Response(200, HEADERS, events.stream(live, subscriber, replayed))

    return handle


def register(router, deps) -> None:
    """The Events tab's one route: the live stream."""
    router.add("GET", "/api/events/stream", _stream_handler(deps))
