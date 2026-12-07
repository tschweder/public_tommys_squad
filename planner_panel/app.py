"""planner_panel/app.py — the panel's router, request and response.

A small skeleton: routes are registered as (method, pattern, handler)
with a pattern whose segments like ``<int:id>``, ``<name>`` or
``<path:rest>`` (the rest of the path) become params; ``dispatch``
resolves the route and enforces the two structural rules —
every non-public route needs a session cookie, and every state-changing
request needs the ``X-Requested-With: tomsquad`` header. No credential is
ever read from a URL or another header; that is structural, not a check.

No panel route opts out of the second rule with ``csrf=False``. It is never required of a route that carries a
credential in a URL — no panel route does.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from agentctl import debuglog

COMPONENT = "panel"

MUTATING = ("POST", "PUT", "DELETE")
REQUIRED_HEADER = "x-requested-with"
REQUIRED_HEADER_VALUE = "tomsquad"


@dataclass
class Request:
    method: str
    path: str
    params: dict = field(default_factory=dict)
    query: dict = field(default_factory=dict)
    # The query exactly as the client sent it, beside the parsed dict: a
    # reverse proxy must relay those bytes rather than re-encode them.
    raw_query: str = ""
    headers: dict = field(default_factory=dict)  # lower-cased names
    body: bytes = b""
    session: Any = None
    client: str | None = None  # the peer address, for the reverse proxy

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())


@dataclass
class Response:
    status: int
    headers: dict | list = field(default_factory=dict)
    body: bytes | Any = b""  # bytes, or an iterable of bytes to stream
    # A hijacked response is not written by the server at all: the function
    # receives the raw connection, as (sock, rfile, wfile), and owns the bytes
    # from then on. The reverse proxy's WebSocket path needs it.
    hijack_fn: Callable | None = None

    @classmethod
    def json(cls, obj, status: int = 200) -> "Response":
        return cls(status,
                   {"Content-Type": "application/json; charset=utf-8"},
                   json.dumps(obj).encode("utf-8"))

    @classmethod
    def hijack(cls, fn: Callable) -> "Response":
        return cls(200, {}, b"", hijack_fn=fn)


@dataclass
class _Route:
    method: str
    segments: tuple
    handler: Callable[[Request], Response]
    public: bool
    csrf: bool


def _compile(pattern: str) -> tuple[tuple, ...]:
    """A pattern's segments: ('lit', text), ('param', name), ('int', name)
    or ('rest', name) — the rest of the path, joined by '/'."""
    compiled = []
    for raw in [s for s in pattern.split("/") if s]:
        if raw.startswith("<path:") and raw.endswith(">"):
            compiled.append(("rest", raw[len("<path:"):-1]))
        elif raw.startswith("<int:") and raw.endswith(">"):
            compiled.append(("int", raw[len("<int:"):-1]))
        elif raw.startswith("<") and raw.endswith(">"):
            compiled.append(("param", raw[1:-1]))
        else:
            compiled.append(("lit", raw))
    return tuple(compiled)


class Router:
    def __init__(self):
        self._routes: list[_Route] = []

    def add(self, method: str, pattern: str, handler: Callable[[Request], Response],
            *, public: bool = False, csrf: bool = True) -> None:
        """`public` skips the session check; `csrf=False` skips the custom
        header on a state-changing request, for the one relay route that a
        browser's own UI calls."""
        self._routes.append(_Route(method.upper(), _compile(pattern), handler,
                                   public, csrf))

    def _match(self, request_path: str, method: str):
        """The route for this path+method, the methods that would match the
        path alone (for 405), or (None, ()) when no route knows the path."""
        parts = [s for s in request_path.split("/") if s]
        allowed = set()
        for route in self._routes:
            params = self._match_segments(route.segments, parts)
            if params is None:
                continue
            if route.method == method:
                return route, params, ()
            allowed.add(route.method)
        if allowed:
            return None, {}, allowed
        return None, {}, ()

    @staticmethod
    def _match_segments(segments, parts):
        has_rest = any(kind == "rest" for kind, _name in segments)
        if has_rest:
            if len(parts) < len(segments):  # `<path:rest>` needs one segment
                return None
        elif len(segments) != len(parts):
            return None
        params = {}
        for index, (kind, name) in enumerate(segments):
            if kind == "rest":
                params[name] = "/".join(parts[index:])
                return params
            part = parts[index]
            if kind == "lit":
                if part != name:
                    return None
            elif kind == "param":
                params[name] = part
            else:  # int
                if not part.isdigit():
                    return None
                params[name] = int(part)
        return params

    def dispatch(self, request: Request) -> Response:
        started = time.monotonic()
        route, params, allowed = self._match(request.path, request.method)
        if route is None and allowed:
            response = Response.json({"error": "method not allowed"}, 405)
        elif route is None:
            response = Response.json({"error": "not found"}, 404)
        elif not route.public and request.session is None:
            response = Response.json({"error": "authentication required"}, 401)
        elif (route.csrf and request.method in MUTATING
              and request.header(REQUIRED_HEADER) != REQUIRED_HEADER_VALUE):
            response = Response.json({"error": "missing X-Requested-With"}, 403)
        else:
            request.params = params
            try:
                response = route.handler(request)
            except Exception as error:  # a handler bug must not kill the server
                debuglog.emit(COMPONENT, "http.handler_failed",
                              method=request.method, path=request.path,
                              error=f"{type(error).__name__}: {error}")
                response = Response.json({"error": "internal error"}, 500)
        debuglog.emit(COMPONENT, "http.request", method=request.method,
                      path=request.path, status=response.status,
                      duration_ms=round((time.monotonic() - started) * 1000, 1))
        return response