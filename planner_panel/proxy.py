"""planner_panel/proxy.py — the panel's reverse proxy to TPH.

The browser reaches the Planner only through the panel's own origin and session. TPH runs as its own service, publishes no port and has no
login of its own, and `/tph/<path:rest>` is the one route that reaches it: the
panel's session check has already run (`Router.dispatch`, `public=False` is the
default every `/tph/` route keeps), this module drops the panel's cookie, adds
the one shared `X-TPH-Token`, relays the method, the path, the query and the
body, and streams the answer back frame by frame as each part arrives —
an available-data read, never one that waits for a buffer to fill, so an event
stream reaches the planning view incrementally. A streamed response is given
a bounded write timeout and closed when the client goes away, rather than
leaving TPH's stream open.

One TPH route is not relayed: ``POST /tasks/<id>/replan``, which starts the
owner's re-plan turn of a failed Task. The owner reaches it through the panel's
own ``POST /api/tasks/<id>/replan``, which records the decision; relayed from
the browser it would start the turn with no decision recorded, so the proxy
answers ``403`` naming the panel's route, and TPH is never called. The
path is judged, and relayed, in the form TPH routes it — empty and ``.``
segments dropped — so no spelling of it gets around the refusal.

`config.tph_url()` is where TPH listens — configuration, never a literal in a
route — and the token is `config.tph_panel_token()`, the one credential TPH and
the panel share.

The module also keeps the two small functions every relay here shares:
:func:`_stream`, above, and :func:`_response_headers`, which drops the
hop-by-hop headers and keeps a repeated `Set-Cookie` as two pairs.
"""

from __future__ import annotations

import http.client
import time
import urllib.parse
from dataclasses import dataclass
from functools import partial

from agentctl import config, debuglog
from .app import Request, Response

COMPONENT = "proxy"

# TPH. GET and POST are the whole TPH contract
# (no PUT, no DELETE); the credential is the one header
# TPH's own server checks (agentctl/tph/server.py's own TOKEN_HEADER).
TPH_PREFIX = "/tph"
TPH_METHODS = ("GET", "POST")
TPH_TOKEN_HEADER = "X-TPH-Token"
CHUNK = 64 * 1024
PROXY_TIMEOUT = 300.0
#: The TPH paths the browser may not reach through this proxy (the module
#: docstring's reason): the re-plan route, which only the panel's own route and
#: the command line call. Judged on the normalised path (:func:`normalised`),
#: the one that is relayed, so no spelling of it — a doubled slash, a dot
#: segment — reaches TPH's route.
NOT_RELAYED_SEGMENT = "tasks"
NOT_RELAYED_REASON = ("re-plan is the owner's action through the panel's own route,"
                      " POST /api/tasks/<id>/replan, which records it")
HOP_BY_HOP = frozenset((
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade", "content-length",
))


@dataclass(frozen=True)
class Target:
    """Where TPH listens, as configuration says — never a literal in a route."""

    host: str
    port: int


def target_of(url: str) -> Target:
    """`http://tph:8092` → the address to open a socket to."""
    parts = urllib.parse.urlsplit(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return Target(parts.hostname or "tph", port)


def register(router, deps=None) -> None:
    """`/tph/<path:rest>`, for the two methods TPH's contract serves.

    `deps` is unused: the proxy is a relay, not a database client. The route
    keeps the router's default `csrf=True`: this route's only caller is the panel's
    own frontend (`api.js`), which already sends `X-Requested-With: tomsquad`
    on every POST, exactly as every other panel route requires.
    """
    tph_target = target_of(config.tph_url())
    for method in TPH_METHODS:
        router.add(method, TPH_PREFIX + "/<path:rest>",
                   partial(_relay_tph, target=tph_target))


def _recorded(request: Request, response: Response, started: float) -> Response:
    debuglog.emit(COMPONENT, "proxy.request", method=request.method,
                  path=request.path, status=response.status,
                  duration_ms=round((time.monotonic() - started) * 1000, 1))
    return response


def _refused(request: Request, started: float, status: int, message: str) -> Response:
    return _recorded(request, Response.json({"ok": False, "error": message}, status),
                     started)


def _response_headers(upstream) -> list[tuple[str, str]]:
    """The upstream's headers, as pairs: `Set-Cookie` may repeat, so this is a list."""
    return [(name, value) for name, value in upstream.getheaders()
            if name.lower() not in HOP_BY_HOP]


def _stream(upstream, connection) -> object:
    """The body as it arrives, in 64 KiB pieces at most, closing the upstream with it.

    `read(CHUNK)` asks `HTTPResponse` to fill the amount *across* chunks, so a
    small event from a long-lived upstream — TPH's event stream is exactly that
    — stayed invisible until 64 KiB arrived or the upstream finished, and the
    planning view's incremental delivery stalled behind a buffer. `read1(CHUNK)` returns what is available after at most one
    underlying read. The `finally` closes the upstream when the client goes
    away: the panel stops iterating this generator, and finalising it runs the
    close rather than leaving TPH's stream open.
    """
    try:
        while True:
            chunk = upstream.read1(CHUNK)
            if not chunk:
                break
            yield chunk
    finally:
        connection.close()


def _tph_headers(request: Request, token: str) -> dict:
    """The headers TPH sees: no panel session, no hop-by-hop, its own token.

    There is no Host or Origin to rewrite — TPH enforces no such fence (it
    trusts the panel, which has already checked the session) — so
    every other header the browser sent travels unchanged, and `http.client`
    supplies its own correct `Host` for `target` once this module's own copy is
    dropped.
    """
    headers: dict[str, str] = {}
    for name, value in request.headers.items():
        if name in ("host", "cookie"):
            continue  # TPH's own Host is http.client's; the panel's session stays here
        if name in HOP_BY_HOP:
            continue
        headers[name] = value
    headers[TPH_TOKEN_HEADER.lower()] = token
    return headers


def normalised(path: str) -> str:
    """``path`` as TPH routes it: empty and ``.`` segments dropped.

    TPH splits a path on ``/`` and ignores empty segments, and an HTTP server
    may fold a leading ``//``; the proxy relays this form, so the path it
    judged is the path TPH reads.
    """
    segments = [segment for segment in path.split("/") if segment not in ("", ".")]
    return "/" + "/".join(segments)


def refused_upstream(path: str) -> bool:
    """Whether ``path`` (TPH's, without the prefix) is one the browser may not
    reach: the re-plan route by its first segment, and any ``..`` segment."""
    segments = normalised(path).split("/")[1:]
    return (bool(segments) and segments[0] == NOT_RELAYED_SEGMENT) or ".." in segments


def _relay_tph(request: Request, *, target: Target) -> Response:
    """`/tph/<path:rest>` → TPH, with the panel's own token and no cookie.

    TPH's whole surface is plain request/response and server-sent events: no
    WebSocket upgrade, no redirect, no separate login — strip the prefix,
    relay the method, the path, the query and the body, and stream the answer
    back as it arrives (`_stream`).
    """
    started = time.monotonic()
    raw_path = request.path[len(TPH_PREFIX):]
    if refused_upstream(raw_path):
        return _refused(request, started, 403, NOT_RELAYED_REASON)
    upstream_path = normalised(raw_path)
    path = upstream_path + (("?" + request.raw_query) if request.raw_query else "")
    headers = _tph_headers(request, config.tph_panel_token())

    connection = None
    try:
        connection = http.client.HTTPConnection(target.host, target.port,
                                                timeout=PROXY_TIMEOUT)
        connection.request(request.method, path,
                           body=request.body or None, headers=headers)
        upstream = connection.getresponse()
    except (OSError, http.client.HTTPException) as error:
        if connection is not None:
            connection.close()
        debuglog.emit(COMPONENT, "proxy.upstream_error",
                      error=f"{type(error).__name__}: {error}")
        return _refused(request, started, 502, "the Planner's harness is unreachable")
    headers_out = _response_headers(upstream)
    return _recorded(request, Response(upstream.status, headers_out,
                                       _stream(upstream, connection)), started)
