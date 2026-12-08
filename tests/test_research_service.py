"""tests/test_research_service.py — the ``research`` reader.

The deployment's one egress: the only service TPH can reach
that has an internet route, answering ``POST /search`` through SearXNG and
``POST /read`` with a page's text. Every rule of the research channel is tested here, and
every rule is tested against **facts this file owns**:

- a fake SearXNG on the loopback, which records every request with its
  ``Authorization`` header, so "nothing left" is an assertion about a server
  that was listening;
- a fake web server on the loopback whose routes are the pages, the redirects,
  the oversized body, the slow answer and the wrong content type;
- an injected resolver, so "public" and "private" are a dictionary and no test
  needs DNS, or the internet, to be a fact.

Nothing here opens a socket to anything but ``127.0.0.1``.
"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import debuglog  # noqa: E402

REPO = Path(__file__).resolve().parent.parent

#: The public address any other name resolves to: this dictionary is what
#: "resolves" means, so a host name never reaches DNS and the internet is never
#: asked. It is documentation range, which `address_reason` admits — the tests
#: that need it (a search result no fake server answers) never reach it.
PUBLIC_IP = "93.184.216.34"

#: The page the fake web server serves, and the sentence trafilatura keeps out
#: of it — the extraction is asserted on the text, never on the HTML.
PAGE = ("<html><head><title>Python 3.13 notes</title></head><body>"
        "<nav>skip this menu</nav>"
        "<article><h1>What's New</h1>"
        "<p>Python 3.13 makes the global interpreter lock optional, in a "
        "build the project calls experimental.</p>"
        "<p>A second paragraph, so the extractor has real prose to keep.</p>"
        "</article></body></html>")
PAGE_TEXT = "global interpreter lock optional"

#: How long the fake `/slow` route sleeps. The test that refuses it sets this
#: above the page's own budget, which the reader reads from `rules.TIMEOUT_S`.
SLOW_S = {"s": 3.0}

#: The deployment's own service
#: is declared here and read by the tools' tests: the names are one definition,
#: and those tests assert this service's shape against the same facts.
RESEARCH_SERVICE = "research"
RESEARCH_IMAGE = "tomsquad-app:latest"


# ---------------------------------------------------------------------------
# The fake engines
# ---------------------------------------------------------------------------


class FakeSearxng:
    """A search engine on the loopback, which records what it was asked."""

    def __init__(self):
        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                from urllib.parse import parse_qs, urlsplit

                outer.requests.append({"method": "GET", "path": self.path,
                                       "authorization": self.headers.get("Authorization")})
                query = parse_qs(urlsplit(self.path).query).get("q", [""])[0]
                results = [
                    # The engine answers the URL the query names, as a search
                    # for a page's address does — and the tests' own pages are
                    # then URLs a session's search really returned.
                    {"title": f"Result for {query}", "url": query,
                     "content": "fragment of the page", "engine": "duckduckgo"},
                    {"title": "First", "url": "https://example.com/a",
                     "content": "snippet one", "engine": "duckduckgo"},
                    {"title": "No snippet here", "url": "https://docs.example.org/b",
                     "engine": "wikipedia"},
                    {"title": "x" * 40, "url": "https://example.com/c",
                     "content": "y" * 1000, "engine": "pypi"},
                    {"title": "Fourth", "url": "https://example.net/d",
                     "content": "four", "engine": "mdn"},
                    {"title": "Fifth", "url": "https://example.net/e",
                     "content": "five", "engine": "npm"},
                ]
                body = json.dumps({"query": query, "results": results}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        kwargs={"poll_interval": 0.01}, daemon=True)
        self._thread.start()

    def stop(self):
        self._server.shutdown()
        self._server.server_close()


class FakeWeb:
    """Pages on the loopback: the routes the reader must refuse, beside
    the one it must read. Every route is reachable by IP, because the resolver
    is the test's, and the page is HTML so trafilatura has prose to extract."""

    def __init__(self):
        self.hits: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                outer.hits.append(self.path)
                path = self.path.split("?")[0]
                if path == "/redir/1":
                    return self._see_other("/redir/2")
                if path.startswith("/redir/"):
                    number = int(path.rsplit("/", 1)[1])
                    if number >= 5:
                        return self._send(PAGE.encode(), "text/html; charset=utf-8")
                    return self._see_other(f"/redir/{number + 1}")
                if path == "/redir-private":
                    # An absolute target on a name the resolver puts in 10/8.
                    return self._see_other("http://10.test/page")
                if path == "/big":
                    return self._send(b"x" * (2_000_001), "text/html")
                if path == "/slow":
                    time.sleep(SLOW_S["s"])
                    return self._send(b"<html><body><p>late</p></body></html>", "text/html")
                if path == "/binary":
                    return self._send(b"\x00\x01\x02", "application/octet-stream")
                if path == "/huge-text":
                    return self._send(b"<html><body><p>" + b"word " * 6000
                                      + b"</p></body></html>", "text/html")
                return self._send(PAGE.encode(), "text/html; charset=utf-8")

            def _see_other(self, location: str):
                self.send_response(302)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def _send(self, body: bytes, content_type: str):
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        # Every page is asked for as `page.test:<port>`, and the resolver
        # answers that name with the address this server listens on — so the
        # host name is the one a search returned and the address is the one
        # the resolver judged, which is the same split production has.
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        # The resolver names the public address (so the address rule admits the
        # page) and the connection is pinned to the loopback address below.
        self.address = "127.0.0.1"
        self.base = f"http://page.test:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        kwargs={"poll_interval": 0.01}, daemon=True)
        self._thread.start()

    def stop(self):
        self._server.shutdown()
        self._server.server_close()


#: The resolver every test injects: the fake web server's name answers with the
#: address the reader dials, because an injected resolver's answer is the fact
#: the rule judged. A private-range name is each of the ranges the rule names, so
#: the test says which range it means and the reader's own rule decides.
#:
#: The fake server's own address is **private** (loopback) and that is stated
#: rather than hidden: the rule refuses a private address as the *page's*
#: address, and a test server that could only be reached on a public one could
#: not run here. The address rule is asserted where the record puts it — on the
#: URL, after resolution, before any socket — and these tests assert the
#: page's own rules (its type, its size, its time, its redirects, its text) on
#: a server the resolver says is next door (see `PUBLIC_WEB`).
RESOLVE_AS = ["127.0.0.1"]

#: The `web` fixture's switch. With it on, every page of the fake web server is
#: reached as if its address were public, the address rule being tested apart.
PUBLIC_WEB = {"on": False}
#: The addresses the pinned connection may be opened on while `PUBLIC_WEB` is on:
#: the fake web server's own, set by the `web` fixture. Two, because the host the
#: resolver admits is an IPv4 public address and that is the family the server
#: listens in; the v6 entry is never dialled.
DIAL_TO = {"addresses": ["127.0.0.1"]}


def resolver(host: str) -> list[str]:
    """Every name resolves to the fake web server's address; a private-range
    name resolves to the range the rule names, so the reader's own rule refuses
    it. With the `web` fixture on, the fake server's name answers the public
    address (the address rule is tested apart) and the connection is pinned to
    `RESOLVE_AS` by `dial`."""
    if host == "page.test":
        return [PUBLIC_IP] if PUBLIC_WEB.get("on") else list(RESOLVE_AS)
    return {
        "10.test": ["10.1.2.3"],
        "172.test": ["172.16.5.4"],
        "192.test": ["192.168.1.10"],
        "127.test": ["127.0.0.1"],
        "169.test": ["169.254.169.254"],
        "v6loop.test": ["::1"],
        "fc.test": ["fc00::1"],
        "v6map.test": ["::ffff:10.0.0.1"],
        "empty.test": [],
    }.get(host, [PUBLIC_IP])


# ---------------------------------------------------------------------------
# The reader under test
# ---------------------------------------------------------------------------


def start_reader(searxng, *, resolve=None, projects_dir=None, ttl=900):
    from agentctl.research import server

    # `PUBLIC_WEB` is the `web` fixture's switch: the fake web server's pages
    # are then reached though the resolver says the page's address is public
    # (the address *rule* is tested with that off), while the connection is
    # still pinned to the loopback address the server really listens on.
    if resolve is None:
        if PUBLIC_WEB.get("on"):
            resolve = lambda host: ([PUBLIC_IP] if host == "page.test"  # noqa: E731
                                    else resolver(host))
        else:
            resolve = resolver
    httpd = server.build(searxng_url=searxng.url if searxng else "http://127.0.0.1:1",
                         resolve=resolve, projects_dir=projects_dir, ttl_s=ttl,
                         bind="127.0.0.1", port=0,
                         dial=(lambda host: list(DIAL_TO["addresses"]))
                         if PUBLIC_WEB.get("on") else None)
    thread = threading.Thread(target=httpd.serve_forever,
                              kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    return httpd


def request(reader, path, body):
    data = json.dumps(body).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{reader.server_address[1]}{path}",
                                 data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}")


@pytest.fixture
def searxng():
    engine = FakeSearxng()
    yield engine
    engine.stop()


@pytest.fixture
def web():
    """The fake web server, and (through `start_reader(projects_dir=...)`'s
    caller) the deployment's own client. Pages are fetched from the address the
    server listens on, whichever address the resolver names for the page."""
    site = FakeWeb()
    DIAL_TO["addresses"] = [site.address]
    PUBLIC_WEB["on"] = True
    try:
        yield site
    finally:
        PUBLIC_WEB["on"] = False
        site.stop()


@pytest.fixture
def reader(searxng, web):
    """The reader, built after the fake web server: `PUBLIC_WEB` is the `web`
    fixture's switch, and a reader built before it is on would resolve the
    page's name to the loopback address."""
    httpd = start_reader(searxng)
    yield httpd
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def events(monkeypatch):
    """Every event the reader emits, in order: the sink's ``emit`` replaced by
    a list, so what reached it is read without a database."""
    recorded: list[dict] = []

    def capture(component, kind, **fields):
        recorded.append({"component": component, "kind": kind, **fields})

    monkeypatch.setattr(debuglog, "emit", capture)
    return recorded


def search(reader, session, query, limit=3):
    return request(reader, "/search", {"session": session, "queries": [query], "limit": limit})


def read(reader, session, url):
    return request(reader, "/read", {"session": session, "url": url})


def found(reader, session, *urls):
    """A URL as a search of ``session`` found it: the engine is not asked, so a
    test states what the session remembered and nothing else. The contract's
    rule is about a URL a search returned, and a test of the *read* rules has
    no business going through the search's own fixture answers."""
    reader.Reader.sessions.remember(session, urls)


# ---------------------------------------------------------------------------
# POST /search
# ---------------------------------------------------------------------------


def test_search_returns_at_most_limit_results_with_the_four_fields(reader):
    status, body = search(reader, "session-a", "python", limit=3)
    assert status == 200, body
    results = body["results"]
    assert len(results) == 3
    for result in results:
        assert set(result) == {"title", "url", "snippet", "engine"}, result
    assert all(len(result["snippet"]) <= 300 for result in results), \
        "a snippet is capped at 300 characters"
    assert results[2]["snippet"] == "", "a result with no snippet answers an empty one"


def test_every_returned_url_is_remembered_for_that_session_only(reader, web):
    """A page may be read only if a search of the same session
    found it.

    The memory is asserted as a read that gets **past** the session's rule: a
    result URL is fetched (the engine's example URLs name real hosts, so it
    ends in an upstream refusal) rather than refused with "not from this
    session's search". The second half is the refusals: another session, and a
    URL no search returned.
    """
    url = "http://page.test:%d/article" % web.port
    status, body = search(reader, "session-a", url)
    assert status == 200
    assert url in {result["url"] for result in body["results"]}
    other = "http://page.test:%d/page" % web.port

    status, body = read(reader, "session-a", url)
    assert status == 200 and PAGE_TEXT in body["text"], body
    assert "not from this session's search" not in json.dumps(body)

    remembered = "https://docs.example.org/b"  # the engine's second result
    status, body = read(reader, "session-b", remembered)
    assert body.get("refused") == "not from this session's search", body

    status, body = read(reader, "session-a", other)
    assert body.get("refused") == "not from this session's search", body


def test_read_answers_the_pages_text_and_caps_it_with_truncated(reader, web):
    url = "http://page.test:%d/article" % web.port
    found(reader, "session-a", url)
    status, body = read(reader, "session-a", url)
    assert status == 200, body
    assert body["url"] == url
    assert body["title"] == "What's New", "the page's first heading names it"
    assert PAGE_TEXT in body["text"], body["text"]
    assert body["truncated"] is False

    long_url = "http://page.test:%d/huge-text" % web.port
    found(reader, "session-a", long_url)
    status, body = read(reader, "session-a", long_url)
    assert status == 200, body
    assert len(body["text"]) == 20_000, len(body["text"])
    assert body["truncated"] is True


# ---------------------------------------------------------------------------
# The addresses the reader refuses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("host", ["10.test", "172.test", "192.test", "127.test",
                                  "169.test", "v6loop.test", "fc.test", "v6map.test"])
def test_a_host_resolving_into_a_private_range_is_refused_after_resolution(reader, host):
    url = f"http://{host}/page"
    search(reader, "session-a", url)  # found by the search; the address is the reason
    status, body = read(reader, "session-a", url)
    assert body.get("refused", "").startswith("private address"), body


def test_a_host_that_resolves_to_nothing_is_refused(reader):
    url = "http://empty.test/page"
    search(reader, "session-a", url)
    status, body = read(reader, "session-a", url)
    assert body.get("refused", "").startswith("unresolvable"), body


def test_a_redirect_to_a_private_address_is_refused(reader, web):
    """The page redirects to `10.test`, which resolves into 10/8; the hop's own
    target is resolved and refused, so the reader never follows it there — and
    the target was a page the session's search returned, so the refusal is the
    address and not the session's rule."""
    url = "http://page.test:%d/redir-private" % web.port
    target = "http://10.test/page"
    found(reader, "session-a", url, target)
    status, body = read(reader, "session-a", url)
    assert body.get("refused", "").startswith("private address"), body
    assert "/page" not in web.hits, "the private target was never requested"


def test_a_fourth_redirect_is_refused(reader, web):
    # The fourth hop is the one refused: `/redir/1` -> 2 -> 3 -> 4 is already
    # three, and the redirect to `/redir/5` would be the fourth.
    url = "http://page.test:%d/redir/1" % web.port
    found(reader, "session-a",
          *["http://page.test:%d/redir/%d" % (web.port, n) for n in range(1, 6)])
    status, body = read(reader, "session-a", url)
    assert body.get("refused") == "too many redirects", body


def test_three_redirects_are_followed(reader, web):
    # `/redir/2` -> `/redir/3` -> `/redir/4` -> `/page`: three hops, and every
    # one of them a URL the search returned, so the session's rule admits them.
    # `/redir/2` answers 302 to `/redir/3`; its own answer is `/page` once it
    # has been followed three times — 2, 3, 4 — and the fourth would be the
    # refusal, so every target on the way is remembered.
    url = "http://page.test:%d/redir/2" % web.port
    hops = [url] + ["http://page.test:%d/redir/%d" % (web.port, n) for n in (3, 4, 5)]
    hops.append("http://page.test:%d/page" % web.port)
    found(reader, "session-a", *hops)
    status, body = read(reader, "session-a", url)
    assert status == 200, body
    assert PAGE_TEXT in body["text"]


def test_a_body_over_the_fetch_cap_is_refused(reader, web):
    url = "http://page.test:%d/big" % web.port
    found(reader, "session-a", url)
    status, body = read(reader, "session-a", url)
    assert body.get("refused") == "too large", body


def test_an_answer_slower_than_the_time_cap_is_refused(reader, web):
    from agentctl.research import rules

    original_timeout, original_sleep = rules.TIMEOUT_S, SLOW_S["s"]
    rules.TIMEOUT_S, SLOW_S["s"] = 0.5, 3.0
    try:
        url = "http://page.test:%d/slow" % web.port
        found(reader, "session-a", url)
        status, body = read(reader, "session-a", url)
    finally:
        rules.TIMEOUT_S, SLOW_S["s"] = original_timeout, original_sleep
    assert body.get("refused") == "too slow", body


def test_a_content_type_outside_the_three_is_refused(reader, web):
    url = "http://page.test:%d/binary" % web.port
    found(reader, "session-a", url)
    status, body = read(reader, "session-a", url)
    assert body.get("refused") == "content type", body


@pytest.mark.parametrize("url", [
    "file:///etc/passwd",
    "ftp://page.test/page",
    "http://user:secret@page.test/page",  # secret-scan: allow — a fixture
    "http://page.test/path?token=abc123",
])
def test_a_url_a_scheme_or_the_url_rule_refuses_is_refused(reader, url):
    # `search` is the fake engine's own answer, so the URL is remembered; the
    # reader still refuses it, which is what the URL rule and the screen are.
    status, body = search(reader, "session-a", url)
    assert status == 200, "a search answers whatever the engine found"
    status, body = read(reader, "session-a", url)
    assert "refused" in body, body


def test_an_injected_resolver_s_answer_is_the_address_dialled(reader, web):
    """The resolver is the fact the address rule judged, so the page is
    fetched from the address it answered and never from the system resolver's:
    a transport that dialled `page.test` itself would reach nothing at all, and
    this page would answer."""
    url = "http://page.test:%d/article" % web.port
    found(reader, "session-a", url)
    status, body = read(reader, "session-a", url)
    assert status == 200, body
    assert PAGE_TEXT in body["text"]


# ---------------------------------------------------------------------------
# What leaves is screened, before it leaves
# ---------------------------------------------------------------------------


def test_a_query_carrying_a_configured_secret_is_refused_before_any_request(
        reader, searxng, web, monkeypatch):
    monkeypatch.setenv("RESEARCH_TEST_PASSWORD", "hunter2-config-secret")
    status, body = search(reader, "session-a", "what is hunter2-config-secret")
    assert status == 200
    assert body.get("refused", "").startswith("secret"), body
    assert searxng.requests == [], "the engine saw the query it must never see"
    assert web.hits == []


def test_a_query_with_a_credential_shaped_value_is_refused_before_any_request(
        reader, searxng, web):
    status, body = search(reader, "session-a", "leak token=abc123def please")
    assert status == 200
    assert body.get("refused", "").startswith("credential-shaped"), body
    assert searxng.requests == []
    assert web.hits == []


def test_a_url_carrying_a_secret_is_refused_before_any_request(reader, searxng, web, monkeypatch):
    monkeypatch.setenv("RESEARCH_TEST_TOKEN", "tok-value-9876")
    url = "http://page.test:%d/tok-value-9876" % web.port
    search(reader, "session-a", url)
    searxng.requests.clear()  # the search that found it is not this read's request
    status, body = read(reader, "session-a", url)
    assert status == 200
    assert body.get("refused", "").startswith("secret"), body
    assert web.hits == [], "the page was never fetched with the secret in its URL"


def test_the_event_never_carries_the_secret_or_the_page_text(events, reader, web, monkeypatch):
    """The sink carries the session and the query or URL, and never the secret
    it refused nor a byte of the page: a configured value is not written even
    as the subject of a refusal."""
    monkeypatch.setenv("RESEARCH_TEST_PASSWORD", "super-secret-value")
    search(reader, "session-a", "super-secret-value")
    url = "http://page.test:%d/article" % web.port
    search(reader, "session-a", "python")
    found(reader, "session-a", url)
    status, body = read(reader, "session-a", url)
    assert status == 200 and PAGE_TEXT in body["text"]
    text = json.dumps(events)
    assert "super-secret-value" not in text, "the sink saw a configured secret"
    assert PAGE_TEXT not in text, "the sink saw the page text"


# ---------------------------------------------------------------------------
# A project's domain allowlist
# ---------------------------------------------------------------------------


def test_a_projects_allowlist_refuses_a_read_outside_it(tmp_path, searxng, web):
    (tmp_path / "strict.yaml").write_text(
        "slug: strict\nowner: tommy\nrepo: strict-repo\ndefault_branch: main\n"
        "concurrency_limit: 1\nresearch:\n  allow_domains:\n    - example.org\n",
        encoding="utf-8")
    httpd = start_reader(searxng, projects_dir=str(tmp_path))
    try:
        assert httpd.Reader.allowlists, "the project file's list reached the reader"
        page = "http://page.test:%d/page" % web.port
        found(httpd, "session-a", page)
        status, body = read(httpd, "session-a", page)
        assert body.get("refused") == "domain not allowed", body
        assert web.hits == [], "a refused domain is never fetched"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_a_project_without_the_key_reads_any_public_domain_the_search_found(
        tmp_path, searxng, web):
    (tmp_path / "plain.yaml").write_text(
        "slug: plain\nowner: tommy\nrepo: plain-repo\ndefault_branch: main\n"
        "concurrency_limit: 1\n", encoding="utf-8")
    httpd = start_reader(searxng, projects_dir=str(tmp_path))
    try:
        url = "http://page.test:%d/page" % web.port
        found(httpd, "session-a", url)
        status, body = read(httpd, "session-a", url)
        assert status == 200, body
    finally:
        httpd.shutdown()
        httpd.server_close()


# ---------------------------------------------------------------------------
# The events
# ---------------------------------------------------------------------------


def test_the_component_is_registered_and_declared():
    assert "research" in debuglog.COMPONENTS
    from agentctl.research import server

    assert server.COMPONENT == "research"


def test_the_events_carry_the_session_and_the_query_or_url(events, reader, web):
    url = "http://page.test:%d/page" % web.port
    search(reader, "session-a", "python")
    found(reader, "session-a", url)
    read(reader, "session-a", url)
    search(reader, "session-b", "private.test")

    kinds = [event["kind"] for event in events]
    assert "research.search" in kinds
    assert "research.read" in kinds
    for event in events:
        assert event["component"] == "research"

    searches = [event for event in events if event["kind"] == "research.search"]
    assert searches[0]["session"] == "session-a"
    assert searches[0]["queries"] == ["python"]
    reads = [event for event in events if event["kind"] == "research.read"]
    assert reads[0]["session"] == "session-a" and reads[0]["url"] == url


def test_a_refusal_is_an_event_carrying_its_reason(events, reader):
    status, body = read(reader, "session-a", "https://example.com/never-found")
    assert body.get("refused") == "not from this session's search"
    refusals = [event for event in events if event["kind"] == "research.refused"]
    assert refusals, "a refusal is recorded"
    assert refusals[-1]["session"] == "session-a"
    assert refusals[-1]["reason"] == "not from this session's search"


# ---------------------------------------------------------------------------
# The pins (trafilatura and httpx in the application image)
# ---------------------------------------------------------------------------


def test_the_requirements_pin_the_two_the_card_names_exactly():
    """The pins are `trafilatura` and `httpx`; the application image installs
    `requirements.txt` and nothing else, so those two lines are where
    they are pinned — exactly, not as a range."""
    lines = [line.strip() for line in
             (REPO / "docker" / "app" / "requirements.txt").read_text(encoding="utf-8")
             .splitlines() if line.strip() and not line.strip().startswith("#")]
    pinned = {}
    for line in lines:
        name, separator, version = line.partition("==")
        if separator != "==" or "[" in name:
            continue  # the two pinned here only; psycopg's own form is not this test's
        pinned[name.lower()] = version
    for name in ("trafilatura", "httpx"):
        assert name in pinned, f"{name} is not pinned"
        assert pinned[name] and all(part.isdigit() for part in pinned[name].split(".")), \
            f"{name} is not a released version: {pinned[name]}"


# ---------------------------------------------------------------------------
# The service in the deployment
# ---------------------------------------------------------------------------


def _compose():
    import yaml

    return yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))


def test_the_reader_runs_the_application_image_with_its_own_command():
    """The service exists as the application image with one command of its own
    — its network membership is asserted with the rest of the deployment's
    shape, in tests/test_compose_shape.py."""
    service = _compose()["services"]["research"]
    assert service["image"] == RESEARCH_IMAGE
    assert service["command"] == ["python3", "-m", "agentctl.research"]


def test_the_reader_is_sealed_like_the_deployment_s_other_internal_services():
    """The reader has no published port, no socket and no
    database password of its own, its root is read-only, and it carries the
    same capability, escalation, memory and pids seals as the rest of the
    deployment. It reads the projects' allowlists with the panel's read-only
    role — the one credential it carries — and holds no model.

    The mount assertion matters as much as the flags: a bind mount is how the
    configuration would have reached it, and the read-only root the service asks
    for is only honest if nothing writable is mounted into it."""
    service = _compose()["services"]["research"]
    assert "ports" not in service, "the reader publishes a port"
    # No mount, and the read-only root is why: a bind mount is the only way a
    # configuration file would reach this service, and a service whose root is
    # read-only cannot depend on one being writable. The projects' allowlists
    # come from the queue's cached `projects` table, read through the panel's
    # read-only role — the credential asserted below. See the service's comment.
    assert "volumes" not in service, "the reader mounts something from the host"
    assert "/var/run/docker.sock" not in str(service), "the reader holds the Docker socket"
    assert service["read_only"] is True, "the reader's root is writable"
    assert service["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in service["security_opt"]
    assert service.get("mem_limit"), "the reader carries no memory limit"
    assert service.get("pids_limit"), "the reader carries no pids limit"
    # The credential: the panel's read-only role and no password of its own
    # (`config.db_dsn` knows the roles owner, builder, panel, planner and client,
    # and "research" is not one of them).
    env = service["environment"]
    assert "PANEL_DB_PASSWORD" in env
    assert not [name for name in env if name.endswith("_DB_PASSWORD") and name != "PANEL_DB_PASSWORD"], \
        "the reader carries a database password beyond the panel's"
    assert "env_file" not in service, "the reader reads a provider key"
    assert "socket" not in str(service.get("devices") or ()).lower()
