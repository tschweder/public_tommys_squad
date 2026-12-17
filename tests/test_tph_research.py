"""tests/test_tph_research.py — ``web_search`` and ``web_read`` in TPH.

The Planner gets the two research tools, and only
TPH does: they are not in the board MCP server's profiles, so no external client
can reach the web through this deployment. Each call goes to the ``research``
service with the Planner session's id; each answer is screened by ``textscan``,
capped, and returned under ``planner_tools.UNTRUSTED_HEADER`` with "external web
text" named. Each call is two session events (``tool_call`` and
``tool_result``), and the session's research calls are counted from its own
events.

What this file asserts, and why each one is here:

- **The two tools are the Planner's alone.** With ``research`` in the profile,
  TPH's tool list carries ``web_search`` and ``web_read``; the board MCP
  server's ``tools/list`` for every profile it serves carries neither.
- **A call asks the reader, and says what came back.** ``web_search`` sends the
  session id and the queries and labels the results; ``web_read`` returns the
  page's text the same way; the reader's own refusal (HTTP 200 with
  ``{"refused": reason}``) is a plain refusal the model reads, never an
  exception.
- **What comes back is data.** A credential-shaped string in a result is
  redacted, an invisible character a payload hides in is removed, and the
  answer is capped — before the model sees a byte of it.
- **The budgets hold before a request leaves.** The 13th search and the 16th
  read of one session are refused with no request made, and the count is read
  from the session's own events, refused calls included.
- **A stopped reader is a refusal too.** An unreachable ``research`` service is
  a sentence the model reads, not an exception that ends the Planner's turn.

The reader is a real ``http.server`` in a thread — the service's own wire shape, the
status codes and bodies it really sends — and the session store is a real
throwaway database under the Planner's own role, exactly as
``tests/test_tph_loop.py`` drives ``run_turn``.
"""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import board_mcp, db, debuglog, planner_tools, profiles, textscan  # noqa: E402
from agentctl.agent.model import ModelClient  # noqa: E402
from agentctl.endpoints import Endpoint, Provider  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from agentctl.tph import loop as tph_loop  # noqa: E402
from agentctl.tph import research as tph_research  # noqa: E402
from agentctl.tph import sessions  # noqa: E402
from agentctl.tph import tools as tph_tools  # noqa: E402

PLANNER_ROLE = "tomsquad_planner"
SYSTEM = "YOU ARE THE PLANNER (test fixture system message)"
PROFILE = {"role": "planner", "tools": ["planner", "research"],
           "max_steps": 40, "deadline_s": 60}

#: The two credential shapes the redaction rule knows — a URL's
#: userinfo and a ``token=`` value — and one invisible character (a zero-width
#: space) a payload hides instructions behind. Both shapes are what
#: ``agentctl.debuglog._redact`` names, so what this file asserts is the one
#: redaction function every other untrusted text already passes through.
USERINFO_SECRET = "alice:hunter2"
SECRET_SHAPED = f"clone https://{USERINFO_SECRET}@git.example.org/tools.git"
TOKEN_VALUE = "tok_9f8e7d6c5b4a"
INVISIBLE = "\u200b"

RESULT_URL = "https://docs.example.org/api/v1/thing"
SECOND_URL = "https://example.org/second"

#: The page the fake reader answers, longer than the cap so the cap is visible.
LONG_PAGE = "The library renamed `requests.fetch` to `fetch_url` in 4.2. " * 200


# ---------------------------------------------------------------------------
# The fake research reader: the service's wire shape, and a record of every request
# ---------------------------------------------------------------------------


class FakeReader:
    """A ``research`` service in a thread: ``POST /search`` and ``POST /read``,
    each answering a fixed body, and every request it saw written down."""

    def __init__(self):
        self.requests: list[dict] = []
        self.search_body = {"results": [
            {"title": "Thing API", "url": RESULT_URL,
             "snippet": f"call fetch_url; then {SECRET_SHAPED}"
                        f"?token={TOKEN_VALUE}", "engine": "duckduckgo"},
            {"title": f"Second{INVISIBLE} page", "url": SECOND_URL,
             "snippet": "the second source", "engine": "mdn"},
        ]}
        self.read_body = {"url": RESULT_URL, "title": "Thing API",
                          "text": LONG_PAGE, "truncated": True}
        self.httpd = None
        self.thread = None

    def __enter__(self):
        reader = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):  # noqa: N802 - the stdlib's name
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                reader.requests.append({"path": self.path,
                                        "body": json.loads(body or b"{}")})
                if self.path == "/search":
                    answer = reader.search_body
                elif self.path == "/read":
                    answer = reader.read_body
                else:
                    answer = {"error": "not found"}
                payload = json.dumps(answer).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, fmt, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        return False

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"


@pytest.fixture
def reader(monkeypatch):
    with FakeReader() as fake:
        monkeypatch.setenv("RESEARCH_URL", fake.url)
        yield fake


# ---------------------------------------------------------------------------
# The session, and one turn driven through the real loop
# ---------------------------------------------------------------------------


def as_role(connection, role: str):
    connection.execute(f"SET ROLE {role}")
    connection.commit()
    return connection


@pytest.fixture
def planner_conn(fresh_db):
    connection = as_role(db.connect_dsn(fresh_db), PLANNER_ROLE)
    yield connection
    connection.close()


@pytest.fixture
def session(conn, planner_conn):
    """One Planner session over a project the owner created — the Planner's own
    role reads the project, never writes it."""
    conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES ('research-proj', 'tommy',"
        " 'research-repo')")
    conn.commit()
    return sessions.create(planner_conn, "research-proj", "a research session")


def _provider(base_url: str) -> Provider:
    return Provider(name="fake", api="openai-chat", base_url=base_url,
                    api_key_env="", thinking_format="none", levels=None,
                    temperature="never", tool_choice=True, passback="none")


def _endpoint(base_url: str) -> Endpoint:
    return Endpoint(profile="planner", provider=_provider(base_url), base_url=None,
                    model="fake-model", api_key_env="", temperature=None,
                    reasoning=None, context_window=None, version="v1")


def _reply(content="", tool_calls=None):
    return {"content": content, "tool_calls": tool_calls or [],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5}}


def run_one_call(planner_conn, session, *, name, arguments, profile=None):
    """One Planner turn whose only call is ``name``, then a text answer.

    The tools are the ones the profile really offers, through
    :func:`agentctl.tph.tools.definitions` — never a hand-rolled schema.
    Returns ``(tool_result_text, events)`.
    """
    calls = []

    def responder(request):
        calls.append(request)
        if len(calls) == 1:
            return _reply(tool_calls=[{"name": name, "arguments": arguments}])
        return _reply(content="done")

    model = FakeModel(responder)
    base_url = model.start()
    try:
        profile = profile or PROFILE
        tools = tph_tools.definitions(profile["tools"])
        sessions.append(planner_conn, session, "user", {"content": "please research"})
        tph_loop.run_turn(
            conn=planner_conn, session=session, client=ModelClient(None, timeout=10),
            endpoint_for=lambda: _endpoint(base_url), profile=profile, tools=tools,
            prompt=SYSTEM, deadline_s=60)
    finally:
        model.stop()
    events = sessions.events(planner_conn, session)
    calls = [row for row in events if row["kind"] == "tool_call"
             and (row["payload"] or {}).get("name") == name]
    assert calls, f"the loop appended no tool_call event for {name}"
    call_id = calls[-1]["payload"]["id"]
    results = [row for row in events if row["kind"] == "tool_result"
               and (row["payload"] or {}).get("id") == call_id]
    assert results, f"the loop appended no tool_result event for {call_id}"
    return results[-1]["payload"]["content"], events


def _kinds(events) -> list[str]:
    return [row["kind"] for row in events]


# ---------------------------------------------------------------------------
# The two tools are the Planner's alone
# ---------------------------------------------------------------------------


def test_the_planners_tool_list_carries_the_two_research_tools_with_research_in_the_profile():
    definitions = tph_tools.definitions(["planner", "research"])
    names = [tool["function"]["name"] for tool in definitions]

    assert "web_search" in names and "web_read" in names
    # The schema's own arguments: a query list and a result count; one URL.
    by_name = {tool["function"]["name"]: tool for tool in definitions}
    search = by_name["web_search"]["function"]["parameters"]
    assert set(search["properties"]) >= {"queries"}
    read = by_name["web_read"]["function"]["parameters"]
    assert read["properties"].keys() == {"url"}
    assert read["required"] == ["url"]


def test_without_research_in_the_profile_the_two_tools_are_not_offered():
    names = [tool["function"]["name"]
             for tool in tph_tools.definitions(["planner", "architecture",
                                                "ask_user_question"])]
    assert "web_search" not in names and "web_read" not in names


def test_no_board_mcp_profile_serves_the_two_research_tools():
    for profile in planner_tools.PROFILES:
        names = {tool["name"] for tool in board_mcp.definitions(profile)}
        assert "web_search" not in names and "web_read" not in names, profile
    # Nor is either name a board tool the table could dispatch.
    assert "web_search" not in planner_tools.TOOL_NAMES
    assert "web_read" not in planner_tools.TOOL_NAMES


def test_the_committed_planner_profile_names_research():
    data = yaml.safe_load((ROOT / "profiles" / "planner.yaml").read_text(encoding="utf-8"))
    validated = profiles.validate_planner(data)
    # A group the owner switches on for one session in the Planning view.
    assert "research" in validated["switchable"]
    assert "research" not in validated["tools"]


# ---------------------------------------------------------------------------
# A call asks the reader, and its answer is labelled external web text
# ---------------------------------------------------------------------------


def test_web_search_sends_the_session_and_queries_and_labels_the_results(
        reader, planner_conn, session):
    text, _events = run_one_call(
        planner_conn, session, name="web_search",
        arguments={"queries": ["requests fetch rename", "fetch_url 4.2"]})

    assert reader.requests, "web_search reached no reader"
    request = reader.requests[0]
    assert request["path"] == "/search"
    assert request["body"]["session"] == str(session)
    assert request["body"]["queries"] == ["requests fetch rename", "fetch_url 4.2"]

    assert text.startswith(planner_tools.UNTRUSTED_HEADER)
    assert "external web text" in text
    assert RESULT_URL in text and SECOND_URL in text


def test_web_read_returns_the_page_text_under_the_untrusted_header(
        reader, planner_conn, session):
    text, _events = run_one_call(planner_conn, session, name="web_read",
                                 arguments={"url": RESULT_URL})

    request = reader.requests[0]
    assert request["path"] == "/read"
    assert request["body"] == {"session": str(session), "url": RESULT_URL}
    assert text.startswith(planner_tools.UNTRUSTED_HEADER)
    assert "external web text" in text
    assert "fetch_url" in text
    # Capped: the reader's answer is far longer than what reaches the model.
    assert len(text.encode("utf-8")) < len(LONG_PAGE.encode("utf-8"))
    assert "omitted" in text
    # The reader's own truncation survived the cap: the labels are not cut.
    assert "truncated" in text and "20,000" in text


def test_a_refusal_from_the_reader_is_a_plain_refusal_not_an_error(
        reader, planner_conn, session):
    reader.read_body = {"refused": "not from this session's search"}

    text, events = run_one_call(planner_conn, session, name="web_read",
                                arguments={"url": SECOND_URL})

    assert text.startswith("refused: ")
    assert "not from this session's search" in text
    assert "Traceback" not in text
    assert planner_tools.UNTRUSTED_HEADER not in text
    # The turn still finished: a refusal is a tool answer, never an exception.
    assert events[-1]["kind"] == "assistant"


def test_a_stopped_reader_is_a_refusal_the_model_reads(planner_conn, session,
                                                       monkeypatch):
    monkeypatch.setenv("RESEARCH_URL", "http://127.0.0.1:9")  # nothing listens

    text, _events = run_one_call(planner_conn, session, name="web_search",
                                 arguments={"queries": ["anything"]})

    assert text.startswith("refused: ")
    assert "research" in text


# ---------------------------------------------------------------------------
# What comes back is data: screened, redacted, capped
# ---------------------------------------------------------------------------


def test_a_credential_shaped_string_in_a_result_is_redacted_and_invisibles_stripped(
        reader, planner_conn, session):
    text, _events = run_one_call(planner_conn, session, name="web_search",
                                 arguments={"queries": ["thing api"]})

    assert USERINFO_SECRET not in text, "a URL's userinfo reached the model"
    assert TOKEN_VALUE not in text, "a token value reached the model"
    assert debuglog._redact(USERINFO_SECRET) == USERINFO_SECRET  # not a secret
    assert "<redacted>" in text
    assert INVISIBLE not in text
    assert textscan.scan(text)[0] == text


# ---------------------------------------------------------------------------
# The budgets hold before a request leaves
# ---------------------------------------------------------------------------


def _fill(planner_conn, session, name, count, arguments):
    for _ in range(count):
        sessions.append(planner_conn, session, "tool_call",
                        {"id": f"x{_}", "name": name, "arguments": arguments})
        sessions.append(planner_conn, session, "tool_result",
                        {"id": f"x{_}", "content": "refused: budget"})


def test_the_thirteenth_search_is_refused_before_any_request(reader, planner_conn, session):
    assert tph_research.SEARCHES_PER_SESSION == 12
    _fill(planner_conn, session, "web_search", 12,
          {"queries": ["already spent"]})
    before = len(reader.requests)

    text, _events = run_one_call(planner_conn, session, name="web_search",
                                 arguments={"queries": ["one more"]})

    assert text.startswith("refused: ")
    assert "12" in text and "web_search" in text
    assert len(reader.requests) == before, "the refused call reached the reader"


def test_the_sixteenth_read_is_refused_before_any_request(reader, planner_conn, session):
    assert tph_research.READS_PER_SESSION == 15
    _fill(planner_conn, session, "web_read", 15, {"url": RESULT_URL})
    before = len(reader.requests)

    text, _events = run_one_call(planner_conn, session, name="web_read",
                                 arguments={"url": RESULT_URL})

    assert text.startswith("refused: ")
    assert "15" in text and "web_read" in text
    assert len(reader.requests) == before, "the refused call reached the reader"


def test_a_refused_call_spends_its_budget(reader, planner_conn, session):
    """Counting is from the events, so a refusal the model saw counts: a budget
    that refunds a refusal is a budget a model can loop against."""
    _fill(planner_conn, session, "web_search", 11,
          {"queries": ["already spent"]})
    # The reader refuses this one — a query carrying a secret-shaped string is
    # the reader's own refusal, and it still costs a search.
    reader.search_body = {"refused": "a credential-shaped string in the query"}
    text, _events = run_one_call(planner_conn, session, name="web_search",
                                 arguments={"queries": ["spent too"]})
    assert text.startswith("refused: ")

    before = len(reader.requests)
    text, _events = run_one_call(planner_conn, session, name="web_search",
                                 arguments={"queries": ["thirteenth"]})
    assert text.startswith("refused: ") and "12" in text
    assert len(reader.requests) == before


# ---------------------------------------------------------------------------
# Every call is a session event, and the session's research calls are counted
# ---------------------------------------------------------------------------


def test_each_call_appends_a_tool_call_and_a_tool_result_event(reader, planner_conn, session):
    _text, events = run_one_call(planner_conn, session, name="web_search",
                                 arguments={"queries": ["first"]})
    _text, events = run_one_call(planner_conn, session, name="web_read",
                                 arguments={"url": RESULT_URL})

    kinds = _kinds(events)
    calls = [(row["payload"]["name"], row["payload"]["arguments"])
             for row in events if row["kind"] == "tool_call"]
    assert calls == [("web_search", {"queries": ["first"]}),
                     ("web_read", {"url": RESULT_URL})]
    results = [row["payload"] for row in events if row["kind"] == "tool_result"]
    assert len(results) == 2
    assert kinds.count("tool_result") == kinds.count("tool_call")


def test_the_sessions_research_counts_are_readable_from_its_events(reader, planner_conn, session):
    assert tph_research.counts(planner_conn, session) == {"searches": 0, "reads": 0}

    run_one_call(planner_conn, session, name="web_search", arguments={"queries": ["a"]})
    run_one_call(planner_conn, session, name="web_search", arguments={"queries": ["b"]})
    run_one_call(planner_conn, session, name="web_read", arguments={"url": RESULT_URL})

    assert tph_research.counts(planner_conn, session) == {"searches": 2, "reads": 1}
