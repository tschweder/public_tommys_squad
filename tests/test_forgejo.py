"""tests/test_forgejo.py — an open pull request is found on any page.

The fake is a ``ThreadingHTTPServer`` serving the Forgejo pull-request routes
the client uses, paginated exactly as Forgejo paginates them: a full page (the
client's own page size) means another page exists. Every request is recorded,
so a test can assert how far the walk went and that no create was attempted.

The defect this pins: ``find_open_pull`` read the open list once, so a Task's
pull request on a later page was invisible and recovery opened a duplicate.
"""

from __future__ import annotations

import json
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agentctl import carry, forgejo
from agentctl.forgejo import _PAGE
from _support import start_server  # noqa: E402,F401


# --- the fake, paginated forge -------------------------------------------------


class _Fake:
    """Open pulls per repository, with a record of every request it served."""

    def __init__(self):
        # (owner, repo) -> the open list, in the order the forge would return it
        self.pulls: dict[tuple[str, str], list[dict]] = {}
        self.requests: list[tuple[str, str, int]] = []   # (method, path+query, status)
        self.fail_open_list = False

    def open_list(self, owner, repo, items):
        self.pulls[(owner, repo)] = list(items)


def _query(handler):
    return urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # keep the test output readable
        pass

    def _send(self, status, payload=None):
        self.server.fake.requests.append((self.command, self.path, status))
        body = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        return json.loads(raw) if raw else {}

    def do_GET(self):
        fake = self.server.fake
        path = self.path.split("?")[0].removeprefix("/api/v1")
        parts = path.split("/")
        if len(parts) == 5 and parts[1] == "repos" and parts[4] == "pulls":
            if fake.fail_open_list:
                return self._send(500, {"message": "the open list is unavailable"})
            owner, repo = parts[2], parts[3]
            params = _query(self)
            page = int(params.get("page", ["1"])[0])
            limit = int(params.get("limit", [str(_PAGE)])[0])
            items = fake.pulls.get((owner, repo), [])
            start = (page - 1) * limit
            return self._send(200, items[start:start + limit])
        self._send(404, {"message": f"fake forge: no GET route {path}"})

    def do_POST(self):
        fake = self.server.fake
        path = self.path.split("?")[0].removeprefix("/api/v1")
        parts = path.split("/")
        if len(parts) == 5 and parts[1] == "repos" and parts[4] == "pulls":
            owner, repo = parts[2], parts[3]
            body = self._read_body()
            items = fake.pulls.setdefault((owner, repo), [])
            pull = {"number": len(items) + 1, "head": {"ref": body["head"]},
                    "html_url": f"http://forge.test/{owner}/{repo}/pulls/{len(items) + 1}"}
            items.append(pull)
            return self._send(201, pull)
        self._send(404, {"message": f"fake forge: no POST route {path}"})

    def do_PATCH(self):
        fake = self.server.fake
        path = self.path.split("?")[0].removeprefix("/api/v1")
        parts = path.split("/")
        if len(parts) == 6 and parts[1] == "repos" and parts[4] == "pulls":
            owner, repo, number = parts[2], parts[3], int(parts[5])
            body = self._read_body()
            for pull in fake.pulls.get((owner, repo), []):
                if pull["number"] == number:
                    updated = dict(pull, **body)
                    return self._send(200, updated)
            return self._send(404, {"message": "no such pull"})
        self._send(404, {"message": f"fake forge: no PATCH route {path}"})


@pytest.fixture()
def fake_forge():
    fake = _Fake()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.fake = fake
    fake.url = f"http://127.0.0.1:{server.server_address[1]}"
    start_server(server)
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()


def _client(fake) -> forgejo.ForgejoClient:
    return forgejo.ForgejoClient(fake.url, token="test-token")


def _open_list_walks(fake) -> list[dict]:
    """The open-list requests, oldest first, as their parsed query strings."""
    walks = []
    for method, path, status in fake.requests:
        if method != "GET" or not path.split("?")[0].endswith("/pulls"):
            continue
        walks.append(urllib.parse.parse_qs(urllib.parse.urlparse(path).query))
    return walks


# --- the walk ------------------------------------------------------------------


def test_a_pull_on_a_later_page_is_found(fake_forge):
    """The Task's branch sits on page 2, behind a full page of other branches."""
    other = [{"number": n, "head": {"ref": f"task/other-{n}"}}
             for n in range(1, _PAGE + 1)]
    wanted = {"number": 77, "head": {"ref": "task/42"},
              "html_url": "http://forge.test/acme/widget/pulls/77"}
    fake_forge.open_list("acme", "widget", [*other, wanted])

    found = _client(fake_forge).find_open_pull("acme", "widget", "task/42")

    assert found is not None, "a pull request on page 2 was not found"
    assert found["number"] == 77
    pages = [int(q.get("page", ["1"])[0]) for q in _open_list_walks(fake_forge)]
    assert pages == [1, 2], f"the walk did not continue past page 1: {pages}"


def test_a_pull_on_the_first_page_needs_one_request(fake_forge):
    """A match on page 1 answers immediately; a second page is not read."""
    wanted = {"number": 5, "head": {"ref": "task/7"},
              "html_url": "http://forge.test/acme/widget/pulls/5"}
    fake_forge.open_list("acme", "widget", [wanted, {"number": 6, "head": {"ref": "task/8"}}])

    found = _client(fake_forge).find_open_pull("acme", "widget", "task/7")

    assert found["number"] == 5
    assert len(_open_list_walks(fake_forge)) == 1, "a needless page was fetched"


def test_a_failed_open_list_is_an_infrastructure_failure(fake_forge):
    """A 500 is a forge failure, never "no open pull request"."""
    fake_forge.fail_open_list = True

    with pytest.raises(forgejo.ApiError):
        _client(fake_forge).find_open_pull("acme", "widget", "task/7")


def test_only_the_exact_head_matches(fake_forge):
    """A prefix of the branch name is not the branch, and another repo is not either."""
    fake_forge.open_list("acme", "widget", [{"number": 3, "head": {"ref": "task/7x"}}])
    fake_forge.open_list("acme", "gadget", [{"number": 4, "head": {"ref": "task/7"}}])

    client = _client(fake_forge)
    assert client.find_open_pull("acme", "widget", "task/7") is None
    # ... and the same-named branch in the other repository is not this one's.
    assert client.find_open_pull("acme", "widget", "task/7x")["number"] == 3
    assert client.find_open_pull("acme", "gadget", "task/7")["number"] == 4


def test_nothing_open_walks_until_a_short_page(fake_forge):
    """No match, and the walk ends only on a page smaller than the page size."""
    fake_forge.open_list("acme", "widget", [{"number": 1, "head": {"ref": "task/1"}}])

    assert _client(fake_forge).find_open_pull("acme", "widget", "task/7") is None
    assert len(_open_list_walks(fake_forge)) == 1


# --- recovery reuses it (carry) -------------------------------------------------


class _Project:
    owner = "acme"
    repo = "widget"
    default_branch = "main"


def test_recovery_reuses_a_page_two_pull_and_creates_nothing(fake_forge):
    """The Scheduler's recovery path finds and edits the existing pull request."""
    other = [{"number": n, "head": {"ref": f"task/other-{n}"}}
             for n in range(1, _PAGE + 1)]
    wanted = {"number": 99, "head": {"ref": "task/42"},
              "html_url": "http://forge.test/acme/widget/pulls/99"}
    fake_forge.open_list("acme", "widget", [*other, wanted])

    deps = type("Deps", (), {"forge": _client(fake_forge)})()
    number, url = carry._open_pull(deps, _Project(), "task/42",
                                   title="Task 42", body="the body")

    assert number == 99
    assert url == wanted["html_url"]
    creates = [(m, p) for m, p, _ in fake_forge.requests
               if m == "POST" and p.split("?")[0].endswith("/pulls")]
    assert creates == [], "recovery opened a duplicate pull request"
    edits = [(m, p) for m, p, _ in fake_forge.requests
             if m == "PATCH" and p.split("?")[0].endswith("/pulls/99")]
    assert len(edits) == 1, "the existing pull request was not reused"
