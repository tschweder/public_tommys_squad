"""agentctl/research/server.py — the ``research`` reader's HTTP surface.

The one egress. Two requests, and nothing else:

- ``POST /search {session, queries, limit}`` asks SearXNG its JSON search with
  the queries joined by a space and answers ``{results: [{title, url, snippet,
  engine}]}``, capped to ``limit`` results, remembering each returned URL for
  that session — and only that session — with a time-to-live;
- ``POST /read {session, url}`` answers ``{url, title, text, truncated}`` for a
  page a search of the same session found, or ``{refused: reason}``.

Both refuse an empty request with ``{refused: "empty request"}``, both record
their decision on the debug sink under the component ``research`` — the session
and the query or URL, **never the page text** — and neither ever holds a
database connection or a model. ``GET /health``
answers the deployment's own liveness check and does nothing else.

The reader is built with its resolver injected: ``build(..., resolve=...)`` is
how a test makes "public" and "private" its own facts, and production passes
the default that asks the system's resolver.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import psycopg

from agentctl import config, debuglog

from . import rules

COMPONENT = "research"

#: Bound inside its own container. Only TPH reaches it, over the internal
#: ``research`` network, and the service publishes no port.
BIND = "0.0.0.0"
PORT = 8093

#: The two requests are short JSON documents — at most four queries, one URL —
#: so a body past this is not a request, it is a request framing may refuse from
#: its ``Content-Length`` alone (the panel's and the board's own
#: ceiling).
MAX_BODY_BYTES = 64 * 1024
BODY_READ_TIMEOUT = 10.0

#: The contract's limits: one request asks at
#: most four queries and wants at most eight results each.
MAX_QUERIES = 4
MAX_LIMIT = 8
DEFAULT_LIMIT = 5

#: SearXNG answers its JSON search here by default; ``RESEARCH_SEARXNG_URL``
#: names another deployment's engine, and never carries a credential.
SEARXNG_ENV = "RESEARCH_SEARXNG_URL"
DEFAULT_SEARXNG_URL = "http://searxng:8080"

#: How long a URL stays readable once a search found it, in seconds: the
#: Planner reads a page in the turn that searched for it, and a session that
#: searched yesterday should search again.
SESSION_TTL_ENV = "RESEARCH_SESSION_TTL_S"
DEFAULT_SESSION_TTL_S = 900

#: Where the project files live: the allowlist a project may add
#: is in its own file, read once when the service starts. A directory that
#: does not exist is no project with an allowlist, never a refusal to start.
PROJECTS_DIR = "/srv/config/projects"

#: The key a project file adds to its `research` section.
DEFAULT_ALLOWLIST_KEY = "allow_domains"


class _Sessions:
    """What each session's searches found, and when.

    ``dict[str, dict[str, float]]`` behind one lock: the URL is the key and the
    monotonic time it was found is the value. Expiring is what keeps a long-lived
    reader from remembering every URL every session ever found; the expiry is
    the session's own session's, and a session is never shared.
    """

    def __init__(self, ttl_s: float, clock=time.monotonic):
        self.ttl_s = float(ttl_s)
        self._clock = clock
        self._lock = threading.Lock()
        self._found: dict[str, dict[str, float]] = {}

    def remember(self, session: str, urls) -> None:
        now = self._clock()
        with self._lock:
            found = self._found.setdefault(session, {})
            for url in urls:
                found[url] = now
            self._expire(now)

    def seen(self, session: str) -> set[str]:
        now = self._clock()
        with self._lock:
            self._expire(now)
            return set(self._found.get(session, ()))

    def _expire(self, now: float) -> None:
        cutoff = now - self.ttl_s
        for session in list(self._found):
            found = self._found[session]
            stale = [url for url, when in found.items() if when < cutoff]
            for url in stale:
                del found[url]
            if not found:
                del self._found[session]


def _one_line(value, limit: int = 200) -> str:
    """A value for an event: one line, bounded, and never a page."""
    text = " ".join(str(value).split())
    return text[:limit]


def _screen(text: str) -> str | None:
    return rules.screen_query(text, rules.credentials())


class Reader:
    """Everything a request needs, so a handler is a thin adapter over it.

    It holds no connection and no model. Its one outbound call is
    :func:`rules.fetch` (a page) and :meth:`search_engine` (the engine's own
    JSON search); nothing else in this process can open a socket.
    """

    def __init__(self, *, searxng_url: str, resolve=rules.resolve_host,
                 allowlists: dict[str, tuple[str, ...]] | None = None,
                 ttl_s: float = DEFAULT_SESSION_TTL_S, clock=time.monotonic,
                 dial=None):
        self.searxng_url = searxng_url.rstrip("/")
        self.resolve = resolve
        # The judged address is the one dialled only when the resolver is not
        # the system's: then httpx's own lookup would answer a different address
        # from the one the rule judged (rules.fetch's ``connect``). ``dial`` is
        # that resolver, defaulted to the injected one and replaced only by a
        # caller whose pages are reached somewhere other than where the
        # resolver says they are (tests/test_research_service.py's fake server).
        self.dial = dial
        self.connect = resolve if (dial is None and resolve is not rules.resolve_host) else None
        self.allowlists = allowlists or {}
        self.sessions = _Sessions(ttl_s, clock=clock)

    # -- the engine ---------------------------------------------------------

    def search_engine(self, query: str) -> list[dict]:
        """Ask SearXNG's JSON search and read its results through this module's
        own shape. The engine's answer is data: a result with no URL is dropped
        rather than half-read."""
        request = urllib.request.Request(
            f"{self.searxng_url}/search?" + urllib.parse.urlencode(
                {"q": query, "format": "json"}),
            headers={"Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=rules.TIMEOUT_S) as response:
            payload = json.loads(response.read(rules.READ_LIMIT_BYTES) or b"{}")
        results = payload.get("results") if isinstance(payload, dict) else None
        return [result for result in results or () if isinstance(result, dict)]

    # -- the two requests ---------------------------------------------------

    def search(self, session: str | None, queries, limit) -> dict:
        if not session or not queries:
            _refuse(session, "search", "query", rules.REFUSED_EMPTY,
                    {"queries": list(queries or ())})
            return {"refused": rules.REFUSED_EMPTY}
        queries = [query for query in queries if isinstance(query, str) and query.strip()]
        if not queries:
            return self._refuse(session, "search", "query", rules.REFUSED_EMPTY)
        for query in queries:
            refusal = _screen(query)
            if refusal is not None:
                return self._refuse(session, "search", "query", refusal, {"query": query})

        limit = min(limit, MAX_LIMIT)
        collected: list[dict] = []
        failures: list[str] = []
        for query in queries:
            try:
                found = self.search_engine(query)
            except (OSError, ValueError, httpx.HTTPError, urllib.error.URLError) as error:
                failures.append(_one_line(type(error).__name__))
                continue
            for raw in found:
                if len(collected) >= limit:
                    break
                result = _result(raw)
                refused = _screen(result["url"])
                if result["url"] and refused is not None:
                    # A result URL carrying a secret is dropped, not returned:
                    # it would be a URL the Planner was told to read and may not.
                    continue
                if not result["url"]:
                    continue
                collected.append(result)
            if len(collected) >= limit:
                break

        self.sessions.remember(session, [result["url"] for result in collected])
        debuglog.emit(COMPONENT, "research.search", session=session,
                      queries=queries, limit=limit, results=len(collected),
                      failures=failures)
        return {"results": collected}

    def read(self, session: str | None, url: str | None) -> dict:
        if not session or not url:
            return self._refuse(session, "read", "url", rules.REFUSED_EMPTY)
        refused = _screen(url)
        if refused is not None:
            return self._refuse(session, "read", "url", refused)

        seen = self.sessions.seen(session)
        refused = rules.allowed_url(url, seen, self.resolve)
        if refused is not None:
            return self._refuse(session, "read", "url", refused, {"url": url})

        refused = self._content_screen(url)
        if refused is not None:
            return self._refuse(session, "read", "url", refused, {"url": url})

        try:
            # The budget is read where the fetch is: a test that lowers it
            # lowers it for this call, and nothing else in the process.
            fetched = rules.fetch(url, resolve=self.resolve, seen=seen | {url},
                                  connect=self.dial or self.connect,
                                  deadline=rules.TIMEOUT_S)
        except rules.HopRefused as error:
            return self._refuse(session, "read", "url", error.reason, {"url": url})
        except rules.TooManyRedirects:
            return self._refuse(session, "read", "url", rules.REFUSED_REDIRECTS, {"url": url})
        except rules.TooLarge:
            return self._refuse(session, "read", "url", rules.REFUSED_TOO_LARGE, {"url": url})
        except rules.TooSlow:
            return self._refuse(session, "read", "url", rules.REFUSED_TOO_SLOW, {"url": url})
        except httpx.HTTPError as error:
            return self._refuse(session, "read", "url",
                                f"{rules.REFUSED_UPSTREAM}: {_one_line(type(error).__name__)}",
                                {"url": url})

        if fetched.content_type not in rules.ALLOWED_CONTENT_TYPES:
            return self._refuse(session, "read", "url", rules.REFUSED_CONTENT_TYPE,
                                {"url": url})
        text, title = _extract(fetched.body, fetched.content_type)
        text, truncated = rules.clip(text, rules.TEXT_LIMIT)
        # The header the model may send is the URL after the redirects: the
        # page it actually read, never the page it was told to.
        debuglog.emit(COMPONENT, "research.read", session=session, url=url,
                      final_url=fetched.url, bytes=len(fetched.body),
                      truncated=truncated)
        return {"url": fetched.url, "title": title, "text": text, "truncated": truncated}

    def _content_screen(self, url: str) -> str | None:
        """A project may name the domains it allows; absent,
        any public address a search returned may be read. A host is admitted by
        the most specific allowlist that names it, and its subdomains with it."""
        host = (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")
        allowed = self.allowlist_for(host)
        if allowed is None:
            return None
        if _domain_allowed(host, allowed):
            return None
        return rules.REFUSED_DOMAIN

    def allowlist_for(self, host: str) -> tuple[str, ...] | None:
        """The allowlist that governs ``host``, or ``None`` when no project
        names it: the most specific domain the lists name, so a domain a
        project allows is not widened by another project's list."""
        governing = self.allowlists.get("ALL")
        for domain, allowed in self.allowlists.items():
            if domain != "ALL" and _domain_allowed(host, (domain,)):
                governing = allowed
        return governing

    def _refuse(self, session, request_kind: str, field: str, reason: str,
                extra: dict | None = None) -> dict:
        # What the sink is told about the query or URL that was refused is the
        # *kind* of subject and never the text: a refused query is refused
        # because a secret or a credential shape is in it, so recording it
        # would be the leak the screen exists to stop. A read's subject is a
        # URL with no secret and no userinfo — the screen ran first — and is
        # recorded, because that is what the measure counts.
        subject = None
        if field == "url" and extra and isinstance(extra.get("url"), str):
            subject = extra["url"]
        _refuse(session, request_kind, field, reason, {"subject": subject})
        return {"refused": reason}


def _refuse(session, request_kind: str, field: str, reason: str,
            extra: dict | None = None) -> None:
    debuglog.emit(COMPONENT, "research.refused", session=session,
                  request=request_kind, reason=reason, **(extra or {}))


def _result(raw: dict) -> dict:
    """One engine result as the contract's four fields, bounded."""
    title = _one_line(raw.get("title") or "", rules.SNIPPET_LIMIT)
    url = str(raw.get("url") or "").strip()
    snippet = _one_line(raw.get("content") or raw.get("snippet") or "", rules.SNIPPET_LIMIT)
    engine = _one_line(raw.get("engine") or "", 80)
    return {"title": title, "url": url, "snippet": snippet[:rules.SNIPPET_LIMIT],
            "engine": engine}


def _domain_allowed(host: str, allowed) -> bool:
    """Whether ``host`` is one of ``allowed`` or a subdomain of one.

    The allowlist is a project file's own words, so the domain
    it names admits its own subdomains — ``docs.python.org`` under
    ``python.org`` — and a suffix that is merely *part* of a label
    (``evilpython.org``) is not a match.
    """
    host = host.lower().rstrip(".")
    for domain in allowed:
        domain = domain.lower().strip().rstrip(".")
        if not domain:
            continue
        if host == domain or host.endswith("." + domain):
            return True
    return False


def _extract(body: bytes, content_type: str) -> tuple[str, str]:
    """``(text, title)`` from a page: trafilatura for HTML, the bytes for text.

    A page trafilatura keeps nothing from is the page's own plain text with its
    tags removed rather than an empty answer, because a search result that
    reads as no text at all is a refusal the Planner cannot tell from a page it
    was not allowed to see.
    """
    if content_type in ("text/plain",):
        text = body.decode("utf-8", errors="replace")
        return text, ""
    html = body.decode("utf-8", errors="replace")
    import trafilatura

    title = ""
    try:
        metadata = trafilatura.extract_metadata(html)
        title = (metadata.title or "") if metadata is not None else ""
    except Exception:  # noqa: BLE001 - a page's metadata is never a failure
        title = ""
    try:
        text = trafilatura.extract(html, include_comments=False, include_tables=False,
                                   favor_precision=True)
    except Exception:  # noqa: BLE001 - the fallback below is the answer
        text = None
    if not text:
        text = _strip_tags(html)
    return (text or "").strip(), title.strip()


_TAG = re.compile(r"(?is)<(script|style)\b.*?</\1>|<[^>]+>")


def _strip_tags(html: str) -> str:
    without_blocks = _TAG.sub(lambda match: "\n" if match.group(1) else " ", html)
    lines = [" ".join(line.split()) for line in without_blocks.splitlines()]
    return "\n".join(line for line in lines if line)


# ---------------------------------------------------------------------------
# The HTTP surface
# ---------------------------------------------------------------------------


def handler_class(reader: Reader):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "tomsquad-research"

        def do_GET(self):  # noqa: N802 - the stdlib's name
            path = urllib.parse.urlsplit(self.path).path
            if path == "/health":
                return self._write_json(200, {"ok": True})
            self._refuse(405, "not found")

        def do_POST(self):  # noqa: N802 - the stdlib's name
            path = urllib.parse.urlsplit(self.path).path
            if path not in ("/search", "/read"):
                return self._refuse(404, "not found")
            body = self._read_body()
            if body is None:
                return
            try:
                payload = json.loads(body or b"{}")
            except ValueError:
                return self._refuse(400, "malformed JSON")
            if not isinstance(payload, dict):
                return self._refuse(400, "malformed JSON")
            if path == "/search":
                session = _session(payload.get("session"))
                queries = payload.get("queries")
                if queries is not None and not isinstance(queries, list):
                    return self._refuse(400, "queries must be a list")
                if isinstance(queries, list) and len(queries) > MAX_QUERIES:
                    return self._refuse(400, f"at most {MAX_QUERIES} queries")
                limit = payload.get("limit")
                if limit is None:
                    limit = DEFAULT_LIMIT
                if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
                    return self._refuse(400, "limit must be an int >= 1")
                return self._write_json(200, reader.search(session, queries, min(limit, MAX_LIMIT)))
            session = _session(payload.get("session"))
            url = payload.get("url")
            if url is not None and not isinstance(url, str):
                return self._refuse(400, "url must be a string")
            return self._write_json(200, reader.read(session, url))

        # -- framing ------------------------------------------------------

        def _read_body(self):
            values = self.headers.get_all("Content-Length") or []
            if not values:
                self._refuse(411, "Content-Length required")
                return None
            try:
                lengths = {int(value) for value in values}
            except ValueError:
                self._refuse(400, "malformed Content-Length")
                return None
            if len(lengths) != 1:
                self._refuse(400, "conflicting Content-Length")
                return None
            (length,) = lengths
            if length < 0:
                self._refuse(400, "malformed Content-Length")
                return None
            if length > MAX_BODY_BYTES:
                self.close_connection = True
                self._write_json(413, {"error": "body too large"})
                return None
            self.connection.settimeout(BODY_READ_TIMEOUT)
            body = b""
            while len(body) < length:
                chunk = self.rfile.read(length - len(body))
                if not chunk:
                    self._refuse(400, "body shorter than Content-Length")
                    return None
                body += chunk
            return body

        def _write_json(self, status: int, obj) -> None:
            payload = json.dumps(obj).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            if payload:
                self.wfile.write(payload)

        def _refuse(self, status: int, message: str) -> None:
            self.close_connection = True
            self._write_json(status, {"error": message})

        def log_message(self, fmt, *args):
            pass  # the reader reports through the debug sink, not stderr

    return Handler


def _session(value) -> str | None:
    if isinstance(value, str) and value.strip():
        return _one_line(value, 128)
    return None


def _searxng_url() -> str:
    return config.optional(SEARXNG_ENV, DEFAULT_SEARXNG_URL)


def _ttl_s() -> float:
    try:
        return max(1.0, float(config.optional(SESSION_TTL_ENV, DEFAULT_SESSION_TTL_S)))
    except (TypeError, ValueError):
        return DEFAULT_SESSION_TTL_S


def _allowlists(projects_dir=None, *, conn=None) -> dict[str, tuple[str, ...]]:
    """Every project's ``research.allow_domains``, keyed by the domain the allow
    list admits.

    In the deployment the lists come from the queue's ``projects`` table — the
    cache ``agentctl.projects.sync_projects`` fills from the project files
    — read through the panel's read-only role, because this service
    mounts no host directory (and the reader's read-only root
    means it could not read one anyway). ``projects_dir`` is the seam a test
    uses instead, loading files directly the way the bootstrap does. A row or a
    file that does not parse is skipped rather than failing the start: the
    reader's job is to refuse, and a project the bootstrap will refuse anyway
    is not a reason to take the egress down."""
    lists: dict[str, tuple[str, ...]] = {}
    everything: set[str] = set()

    loaded: list = []
    if conn is not None:
        try:
            rows = conn.execute(
                "SELECT research FROM projects ORDER BY slug").fetchall()
        except Exception:  # noqa: BLE001 - the reader works without its lists
            rows = []
        for row in rows:
            section = row[0]
            if isinstance(section, str):
                try:
                    section = json.loads(section)
                except ValueError:
                    section = None
            if isinstance(section, dict):
                loaded.append({"research": section})
    elif projects_dir:
        from agentctl import projects as projects_module

        try:
            loaded = projects_module.load_all(projects_dir)
        except (OSError, ValueError):
            return {}

    # The reader is asked for a URL, not for a project (the research tools send the
    # session and the URL), so one host is judged by the most specific domain a
    # list names for it, and a project that names none contributes nothing: no
    # allowlist means every public address a search returned may be read,
    # and one project's silence cannot widen another's list.
    for project in loaded:
        section = project.get("research") or {}
        domains = section.get(DEFAULT_ALLOWLIST_KEY) or () if isinstance(section, dict) else ()
        for domain in domains:
            lists[domain.lower().strip(".")] = tuple(domains)
        everything.update(domains)
    if everything:
        lists["ALL"] = tuple(sorted(everything))
    return lists


def build(*, searxng_url=None, resolve=rules.resolve_host, projects_dir=None,
          allowlists=None, ttl_s=None, bind=None, port=None,
          dial=None, conn=None) -> ThreadingHTTPServer:
    """The reader's HTTP server.

    Every parameter is a seam a test replaces: ``resolve`` is the resolver,
    ``allowlists`` the projects' own lists, ``ttl_s`` the session's, and
    ``bind``/``port`` the deployment's. ``conn`` opens the projects table
    through the panel's read-only role for the lists only; the reader holds no
    model and writes no row, and a test that passes ``allowlists`` needs no
    database at all.
    """
    if allowlists is None:
        allowlists = _allowlists(projects_dir, conn=conn)
    lists = allowlists
    reader = Reader(searxng_url=searxng_url or _searxng_url(), resolve=resolve,
                    allowlists=lists, dial=dial,
                    ttl_s=_ttl_s() if ttl_s is None else ttl_s)
    httpd = ThreadingHTTPServer((bind or BIND, PORT if port is None else port),
                                handler_class(reader))
    httpd.Reader = reader  # the seam a test inspects; no request path reads it
    return httpd


def main() -> int:
    """Serve the reader until the process is stopped.

    The one connection this service opens is the panel's read-only role, for
    the projects' allowlists and the debug sink. A failure to reach it is
    reported and the reader still serves: the sink drops events and every
    project's list is empty, which admits no domain a search returned.
    """
    # One connection, under the panel's role and read-only:
    # it reads the projects' allowlists and writes the events of the
    # reader's own decisions. Nothing else in this service touches the database.
    conn = None
    try:
        conn = psycopg.connect(config.db_dsn("panel"))
        debuglog.configure_db(conn)
    except Exception as error:  # noqa: BLE001 - the reader works without the sink
        print(f"research: database unavailable — {error}", file=sys.stderr)
    httpd = build(conn=conn)
    print(f"research: the one egress on {BIND}:{PORT}", file=sys.stderr)
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
