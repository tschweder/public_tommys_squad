"""tests/test_tph_compaction.py — long sessions.

A planning session that reads an outline, a
few files and a long issue grows past a model's context. Compaction summarises
the oldest span in one extra request and keeps the newest span verbatim,
triggered at a share of the endpoint's own context window, retried once after a
context-overflow refusal, and refusing a summary that is not shorter than its
source — the logic ported from DeepSeek Harness's ``compaction-basic`` (MIT,
rewritten in ``agentctl/tph/compact.py``). A pasted text over the paste limit
becomes an ``attachment`` event; the Planner sees a one-line reference and reads
it through ``read_attachment(id, offset)``.

What this file asserts, and why:

- **``should_compact``'s own boundary** is
  ``floor(min(window * 0.8, window - output - 8192))`` estimated tokens, and an
  endpoint that declares no window never compacts on size.
- **``compact()``** asks the model once, summarises the oldest complete span
  (never splitting a tool call from its tool result), keeps the newest span
  verbatim, and appends one ``compaction`` event naming the ``seq`` range it
  replaces; ``sessions.transcript`` then uses the summary for that range.
- **A summary not shorter than its source is refused** and nothing is appended.
- **A context refusal mid-turn** compacts once and retries the request once; a
  second refusal ends the turn with ``stop_reason "error"`` and a notice.
- **A pasted message over ``PASTE_LIMIT``** is stored as an attachment event and
  the user message the model sees carries a one-line reference; the text is read
  back in pieces through ``read_attachment``.
- **The panel** renders an attachment as a chip and a compaction as a notice.

Most model traffic goes through :class:`FakeModel
<agentctl.testing.fake_model.FakeModel>`. The context-refusal cases cannot: a
``FakeModel`` failure is a fixed body with no context wording in it, and the
client classifies ``EndpointRefused("context")`` from the provider's own 400, so
those two cases use :class:`ScriptedClient`, a client whose whole answer is a
script — no endpoint, no network and no model.

Every database call runs under the Planner's own role, exactly
as ``tests/test_tph_loop.py`` and ``tests/test_tph_service.py`` already do.
"""

from __future__ import annotations

import http.client
import json
import math
import re
import sys
import time
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from _support import start_server  # noqa: E402,F401

from agentctl import db, debuglog, planner_tools  # noqa: E402
from agentctl.agent.history import estimate_tokens  # noqa: E402
from agentctl.agent.model import (EndpointError, EndpointRefused, ModelClient,  # noqa: E402
                                  Reply)
from agentctl.endpoints import Endpoint, Provider  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from agentctl.tph import compact as tph_compact  # noqa: E402
from agentctl.tph import loop as tph_loop  # noqa: E402
from agentctl.tph import server as tph_server  # noqa: E402
from agentctl.tph import sessions  # noqa: E402
from agentctl.tph import tools as tph_tools  # noqa: E402

PLANNER_ROLE = "tomsquad_planner"
SYSTEM = "YOU ARE THE PLANNER (test fixture system message)"
PROFILE = {"role": "planner", "tools": ["planner"], "max_steps": 40,
           "deadline_s": 600}
TOKEN = "c192-tph-token"

#: The instruction ``compact()`` appends to its one summarisation request. A
#: test responder recognises the call by it, never by the tool list (which a
#: turn may also offer empty).
INSTRUCTION_MARK = "compaction engine"


# ---------------------------------------------------------------------------
# Fixtures and helpers (the owner's; every Planner call as the Planner's role)
# ---------------------------------------------------------------------------


def as_role(connection, role: str):
    connection.execute(f"SET ROLE {role}")
    connection.commit()
    return connection


def make_project(conn, slug: str) -> int:
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]


@pytest.fixture
def planner(fresh_db):
    connection = as_role(db.connect_dsn(fresh_db), PLANNER_ROLE)
    yield connection
    connection.close()


def _reply(content="", tool_calls=None, usage=None):
    return {"content": content, "tool_calls": tool_calls or [],
            "usage": usage or {"prompt_tokens": 10, "completion_tokens": 5}}


def _provider(base_url: str) -> Provider:
    return Provider(name="fake", api="openai-chat", base_url=base_url,
                    api_key_env="", thinking_format="none", levels=None,
                    temperature="never", tool_choice=True, passback="none")


def _endpoint(base_url: str, model: str = "fake-model",
              context_window: int | None = None) -> Endpoint:
    return Endpoint(profile="planner", provider=_provider(base_url),
                    base_url=None, model=model, api_key_env="",
                    temperature=None, reasoning=None,
                    context_window=context_window, version="v1")


class ScriptedClient:
    """A model client whose whole answer is a script.

    Used only where a ``FakeModel`` cannot go: its failure body is fixed
    (``{"error": "scripted failure"}``), so it can never produce the provider's
    own context-overflow 400 that the client classifies as
    ``EndpointRefused("context")``. Every request is recorded, so a test can
    assert how many requests a turn really made and what they carried.
    """

    def __init__(self, replies):
        self.replies = list(replies)
        self.requests: list[list] = []

    def chat(self, messages, tools, *, endpoint=None) -> Reply:
        self.requests.append([dict(message) for message in messages])
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _run_turn(conn, session, *, client, endpoint_for, tools, profile=None,
              deadline_s=30):
    return tph_loop.run_turn(
        conn=conn, session=session, client=client, endpoint_for=endpoint_for,
        profile=profile or PROFILE, tools=tools, prompt=SYSTEM,
        deadline_s=deadline_s)


def _kinds(conn, session) -> list[str]:
    return [row["kind"] for row in sessions.events(conn, session)]


def _summarise_requests(client) -> list[list]:
    """The requests that were the compaction instruction, not a turn."""
    found = []
    for messages in client.requests:
        if any(INSTRUCTION_MARK in (message.get("content") or "")
               for message in messages):
            found.append(messages)
    return found


# ===========================================================================
# should_compact: the boundary, and an endpoint that declares no window
# ===========================================================================


def test_should_compact_is_true_at_the_floor_threshold_and_false_below_it():
    window, output = 100_000, 8192
    threshold = math.floor(min(window * 0.8, window - output - 8192))
    assert tph_compact.threshold_tokens(window, output) == threshold

    assert tph_compact.should_compact(threshold, window, output) is True
    assert tph_compact.should_compact(threshold - 1, window, output) is False


def test_should_compact_uses_the_smaller_of_the_ratio_and_the_headroom_bound():
    """The other arm of the minimum: a window this small leaves less than 80%
    after the output reservation and the 8,192-token headroom."""
    window, output = 20_000, 8192
    headroom_bound = window - output - 8192
    assert tph_compact.threshold_tokens(window, output) == headroom_bound

    assert tph_compact.should_compact(headroom_bound, window, output) is True
    assert tph_compact.should_compact(headroom_bound - 1, window, output) is False


def test_should_compact_never_compacts_on_size_without_a_declared_window():
    assert tph_compact.should_compact(10 ** 9, None, 8192) is False


def test_should_compact_estimates_a_rendered_history_in_the_same_units():
    """Handed the rendered messages themselves, it uses the same estimate the
    loop refuses a history with (``agentctl/agent/history.estimate_tokens``)."""
    window, output = 100_000, 8192
    threshold = tph_compact.threshold_tokens(window, output)
    rendered = [{"role": "user", "content": "x" * 4}]
    while estimate_tokens(rendered, []) < threshold:
        rendered[0]["content"] += "x" * 4

    assert tph_compact.should_compact(rendered, window, output) is True
    rendered[0]["content"] = rendered[0]["content"][:-8]
    assert tph_compact.should_compact(rendered, window, output) is False


# ===========================================================================
# compact(): one extra request, the oldest complete span, one event
# ===========================================================================


def test_compact_summarises_the_oldest_span_and_keeps_the_newest_verbatim(conn, planner):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    seqs = [
        sessions.append(planner, session_id, "user", {"content": "start " * 300}),
        sessions.append(planner, session_id, "assistant", {"content": "ok " * 300}),
        sessions.append(planner, session_id, "user", {"content": "tail " * 2500}),
    ]
    client = ScriptedClient([Reply("the oldest span, summarised", [], 5, 5, "stop")])

    # window 10,000: 8,192 is reserved for output, so the retained tail worth
    # 16% of the message budget is ~289 tokens — the last event alone.
    through = tph_compact.compact(
        planner, session_id, client, _endpoint("http://127.0.0.1:1/v1",
                                               context_window=10_000))

    assert through == seqs[1]
    assert len(_summarise_requests(client)) == 1

    rows = sessions.events(planner, session_id)
    assert [row["kind"] for row in rows] == \
        ["user", "assistant", "user", "compaction"]
    compaction = rows[-1]["payload"]
    # the event names the whole range it replaces: its first and last seq
    assert compaction["from_seq"] == seqs[0]
    assert compaction["through_seq"] == seqs[1]
    assert "the oldest span, summarised" in compaction["summary"]

    folded = sessions.transcript(rows)
    assert folded == [{"role": "user", "content": compaction["summary"]},
                      {"role": "user", "content": "tail " * 2500}]


def test_compact_never_splits_a_tool_call_from_its_result(conn, planner):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    seqs = [
        sessions.append(planner, session_id, "user", {"content": "start " * 400}),
        sessions.append(planner, session_id, "assistant", {"content": "let me look"}),
        sessions.append(planner, session_id, "tool_call",
                        {"id": "call_1", "name": "board_status",
                         "arguments": {"project": "trivia-game"}}),
        sessions.append(planner, session_id, "tool_result",
                        {"id": "call_1", "content": "result " * 600}),
        sessions.append(planner, session_id, "user", {"content": "tail"}),
    ]
    client = ScriptedClient([Reply("an earlier span", [], 5, 5, "stop")])

    # window 11,317: the retained tail is ~500 tokens, which the naive walk from
    # the end first reaches at the tool_result (index 3) — an unbalanced
    # boundary. compact() must move back to the assistant turn that made the
    # call, so nothing is kept without the call that produced it.
    window = 11_317
    keep_tokens = math.floor((window - tph_compact.OUTPUT_TOKENS)
                             * tph_compact.RETAIN_RATIO)
    naive = next(index for index in range(len(seqs) - 1, -1, -1)
                 if estimate_tokens(sessions.transcript(
                     sessions.events(planner, session_id)[index:]), []) >= keep_tokens)
    assert sessions.events(planner, session_id)[naive]["kind"] == "tool_result"

    tph_compact.compact(planner, session_id, client,
                        _endpoint("http://127.0.0.1:1/v1", context_window=window))

    rows = sessions.events(planner, session_id)
    folded = sessions.transcript(rows)
    tool_messages = [row for row in folded if row["role"] == "tool"]
    calls = [call for row in folded for call in (row.get("tool_calls") or [])]
    assert len(tool_messages) == 1 and len(calls) == 1
    # the call and its result are both kept — the cut moved back, it did not
    # drop the call from the kept tail
    assert calls[0]["id"] == tool_messages[0]["tool_call_id"] == "call_1"
    # the range it replaces ends at the user message before the assistant turn
    compaction = [row for row in rows if row["kind"] == "compaction"][0]
    assert compaction["payload"]["from_seq"] == seqs[0]
    assert compaction["payload"]["through_seq"] == seqs[0]
    assert [row["seq"] for row in rows if row["kind"] == "compaction"][0] > seqs[-1]
    # the kept tail is every event from the assistant turn on, in order
    assert [message["role"] for message in folded] == \
        ["user", "assistant", "tool", "user"]
    assert folded[-1] == {"role": "user", "content": "tail"}


def test_a_second_compaction_appends_and_leaves_the_first_summary_in_place(
        conn, planner):
    """Compaction appends; it never updates. A second reduction names its own
    range over the events as they now stand — the first summary among them —
    and the first compaction event itself is never rewritten."""
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    seqs = [
        sessions.append(planner, session_id, "user", {"content": "start " * 300}),
        sessions.append(planner, session_id, "assistant", {"content": "ok " * 300}),
        sessions.append(planner, session_id, "user", {"content": "mid " * 2_500}),
        sessions.append(planner, session_id, "assistant", {"content": "noted " * 5}),
        sessions.append(planner, session_id, "user", {"content": "tail " * 2_500}),
    ]
    endpoint = _endpoint("http://127.0.0.1:1/v1", context_window=10_000)
    client = ScriptedClient([Reply("first summary", [], 5, 5, "stop"),
                             Reply("second summary", [], 5, 5, "stop")])

    first = tph_compact.compact(planner, session_id, client, endpoint)
    before = sessions.events(planner, session_id)
    # the 16% tail is the newest 2,500-token message alone: the range is
    # everything before it, and it names both of its ends
    assert first == seqs[3]
    assert before[-1]["payload"]["from_seq"] == seqs[0]

    # more history arrives; a second reduction runs over the events as they
    # now stand, so the first summary is inside what it condenses
    later = sessions.append(planner, session_id, "assistant",
                            {"content": "more " * 300})
    second = tph_compact.compact(planner, session_id, client, endpoint)
    # the second range reaches all the way to the newest span this time, so the
    # fold keeps only that span verbatim
    tail_from = sessions.events(planner, session_id)[-1]["payload"]["through_seq"]

    rows = sessions.events(planner, session_id)
    compactions = [row for row in rows if row["kind"] == "compaction"]
    assert [row["seq"] for row in compactions] == [before[-1]["seq"], later + 1]
    # the first compaction event is untouched
    assert compactions[0]["payload"] == before[-1]["payload"]
    # the second range stops at the newest span's own first event — the first
    # summary is one message in the fold and can be kept without its range
    assert second == tail_from
    assert compactions[1]["payload"]["from_seq"] == seqs[0]
    assert compactions[1]["payload"]["through_seq"] == tail_from
    # the fold shows the second summary — the first one is inside its range —
    # with the newest span still verbatim behind it
    folded = sessions.transcript(rows)
    assert "first summary" not in json.dumps(folded)
    assert folded[0] == {"role": "user",
                         "content": compactions[1]["payload"]["summary"]}
    assert folded[-1] == {"role": "assistant", "content": "more " * 300}
    assert "tail " * 2_500 not in json.dumps(folded)


def test_a_second_compaction_keeps_an_earlier_summary_its_range_does_not_reach():
    """Pure: a later reduction whose range starts after an earlier summary
    leaves that summary where it was, in front of its own range."""
    folded = sessions.transcript([
        {"seq": 1, "kind": "compaction", "payload": {"from_seq": 1,
                                                     "through_seq": 1,
                                                     "summary": "first summary"}},
        {"seq": 5, "kind": "user", "payload": {"content": "the newest ask"}},
        {"seq": 6, "kind": "assistant", "payload": {"content": "understood"}},
        {"seq": 7, "kind": "compaction", "payload": {"from_seq": 2,
                                                     "through_seq": 4,
                                                     "summary": "second summary"}},
        {"seq": 8, "kind": "user", "payload": {"content": "after"}},
    ])
    assert folded == [{"role": "user", "content": "first summary"},
                      {"role": "user", "content": "second summary"},
                      {"role": "user", "content": "the newest ask"},
                      {"role": "assistant", "content": "understood"},
                      {"role": "user", "content": "after"}]


def test_transcript_replaces_only_the_range_a_compaction_names():
    """Pure: a compaction folds as its own ``from_seq``..``through_seq`` range,
    and an event outside it is carried as it is."""
    folded = sessions.transcript([
        {"seq": 0, "kind": "notice", "payload": {"content": "outside the range"}},
        {"seq": 1, "kind": "compaction", "payload": {"from_seq": 2,
                                                     "through_seq": 3,
                                                     "summary": "summary"}},
        {"seq": 4, "kind": "user", "payload": {"content": "the newest ask"}},
    ])
    # seq 0 precedes the range, so it stays in front of the summary; seq 2 and
    # 3 were replaced before the fold ever saw them, and seq 4 is the tail
    assert folded == [{"role": "user", "content": "outside the range"},
                      {"role": "user", "content": "summary"},
                      {"role": "user", "content": "the newest ask"}]

    # a compaction whose range starts after a message that is still live folds
    # the summary in front of that newest ask, and leaves it where it was
    assert sessions.transcript([
        {"seq": 0, "kind": "user", "payload": {"content": "older"}},
        {"seq": 5, "kind": "compaction", "payload": {"from_seq": 1,
                                                     "through_seq": 4,
                                                     "summary": "summary"}},
        {"seq": 6, "kind": "assistant", "payload": {"content": "nothing yet"}},
    ]) == [{"role": "user", "content": "older"},
           {"role": "user", "content": "summary"},
           {"role": "assistant", "content": "nothing yet"}]


def test_a_summary_not_shorter_than_its_source_is_refused_and_nothing_is_appended(
        conn, planner):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    seqs = [
        sessions.append(planner, session_id, "user", {"content": "start " * 200}),
        sessions.append(planner, session_id, "assistant", {"content": "ok"}),
        sessions.append(planner, session_id, "user", {"content": "tail " * 2500}),
    ]
    client = ScriptedClient([Reply("summary " * 2_000, [], 5, 5, "stop")])

    through = tph_compact.compact(
        planner, session_id, client,
        _endpoint("http://127.0.0.1:1/v1", context_window=10_000))

    assert through is None
    # nothing at all was appended: the very same events, their kinds and their
    # payloads, and no compaction among them
    rows = sessions.events(planner, session_id)
    assert [row["seq"] for row in rows] == seqs
    assert [row["kind"] for row in rows] == ["user", "assistant", "user"]
    assert "compaction" not in _kinds(planner, session_id)
    # the summary was asked for once, over the span it would have replaced
    assert len(_summarise_requests(client)) == 1
    assert "start " in json.dumps(_summarise_requests(client)[0])
    assert "tail " not in json.dumps(_summarise_requests(client)[0])


# ===========================================================================
# run_turn: compaction before a request over the threshold
# ===========================================================================


def test_run_turn_compacts_before_a_request_over_the_threshold(conn, planner):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    sessions.append(planner, session_id, "user", {"content": "start"})
    sessions.append(planner, session_id, "assistant", {"content": "ok"})
    sessions.append(planner, session_id, "user", {"content": "old " * 20_000})
    sessions.append(planner, session_id, "assistant", {"content": "noted"})
    sessions.append(planner, session_id, "user", {"content": "tail " * 2_000})

    seen: list[list] = []

    def responder(request):
        if any(INSTRUCTION_MARK in (message.get("content") or "")
               for message in request.get("messages") or []):
            return _reply(content="the oldest span, summarised")
        seen.append(request)
        return _reply(tool_calls=[{"name": "reply",
                                   "arguments": {"message": "done"}}])

    fake = FakeModel(responder)
    base_url = fake.start()
    tools = [tool for tool in tph_tools.definitions(["planner"])
             if tool["function"]["name"] == "board_status"]
    try:
        endpoint = _endpoint(base_url, context_window=20_000)
        result = _run_turn(planner, session_id, client=ModelClient(None, timeout=10),
                           endpoint_for=lambda: endpoint, tools=tools)
    finally:
        fake.stop()

    assert result.stop_reason == "answered"
    assert "compaction" in _kinds(planner, session_id)
    # one compaction before the request, not one per step: the compacted
    # history is back under the threshold, so the turn's own request was the
    # only one the model made, and it carried the summary in place of the span
    assert len(seen) == 1
    assert len(_kinds(planner, session_id)) and \
        _kinds(planner, session_id).count("compaction") == 1
    assert seen[0]["messages"][0]["role"] == "system"
    assert any("the oldest span, summarised" in (message.get("content") or "")
               for message in seen[0]["messages"])
    assert "old " * 20_000 not in json.dumps(seen[0]["messages"])
    # the summary precedes the newest span, which is kept verbatim
    folded = sessions.transcript(sessions.events(planner, session_id))
    assert folded[0]["role"] == "user" and "summarised" in folded[0]["content"]
    assert folded[1]["content"] == "tail " * 2_000


# ===========================================================================
# run_turn: one recovery from a context refusal, then a stop
# ===========================================================================


def _refusal_history(planner, session_id) -> None:
    sessions.append(planner, session_id, "user", {"content": "start " * 200})
    sessions.append(planner, session_id, "assistant", {"content": "ok " * 200})
    sessions.append(planner, session_id, "user", {"content": "tail " * 2_000})


def test_a_context_refusal_compacts_once_and_retries_the_request_once(conn, planner):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    _refusal_history(planner, session_id)

    client = ScriptedClient([
        EndpointRefused("context", "the request length exceeds the context"),
        Reply("a summary of the earlier span", [], 5, 5, "stop"),
        Reply("", [{"id": "c", "name": "reply", "arguments": {"message": "done"}}],
              9, 9, "tool_calls"),
    ])
    # window 20,000 keeps the pre-request threshold (3,616) above this history,
    # so the only compaction is the one the refusal triggered.
    endpoint = _endpoint("http://127.0.0.1:1/v1", context_window=20_000)

    result = _run_turn(planner, session_id, client=client,
                       endpoint_for=lambda: endpoint, tools=[])

    assert result.stop_reason == "answered"
    assert len(client.requests) == 3
    assert len(_summarise_requests(client)) == 1
    assert _kinds(planner, session_id).count("compaction") == 1
    assert "notice" in _kinds(planner, session_id)
    assert any("a summary of the earlier span" in (message.get("content") or "")
               for message in client.requests[2])


def test_only_a_context_refusal_is_retried(conn, planner):
    """A failure that is not the endpoint refusing for context is not a
    context overflow: the turn ends at once, with no compaction and no retry.

    The failure is an endpoint's error and no longer a malformed reply: a
    malformed reply is now sent once more on its own
    (``tests/test_tph_loop.py``), which is not this rule."""
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    _refusal_history(planner, session_id)

    client = ScriptedClient([EndpointError("the provider answered 400")])
    endpoint = _endpoint("http://127.0.0.1:1/v1", context_window=20_000)

    result = _run_turn(planner, session_id, client=client,
                       endpoint_for=lambda: endpoint, tools=[])

    assert result.stop_reason == "error"
    assert len(client.requests) == 1
    assert "compaction" not in _kinds(planner, session_id)
    assert _kinds(planner, session_id)[-1] == "error"


def test_a_second_context_refusal_ends_the_turn_with_an_error_and_a_notice(
        conn, planner):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    _refusal_history(planner, session_id)

    client = ScriptedClient([
        EndpointRefused("context", "the request length exceeds the context"),
        Reply("a summary of the earlier span", [], 5, 5, "stop"),
        EndpointRefused("context", "the request length exceeds the context"),
    ])
    endpoint = _endpoint("http://127.0.0.1:1/v1", context_window=20_000)

    result = _run_turn(planner, session_id, client=client,
                       endpoint_for=lambda: endpoint, tools=[])

    assert result.stop_reason == "error"
    assert len(client.requests) == 3
    assert len(_summarise_requests(client)) == 1
    kinds = _kinds(planner, session_id)
    assert kinds[-1] == "error"
    assert "notice" in kinds
    assert kinds.count("compaction") == 1
    notices = [row["payload"]["content"] for row in sessions.events(planner, session_id)
               if row["kind"] == "notice"]
    assert any("compacted" in text and "once" in text for text in notices), notices
    assert any("again" in text for text in notices), notices


# ===========================================================================
# A pasted message: an attachment event, a reference, read_attachment
# ===========================================================================


@pytest.fixture
def planner_conn_factory(fresh_db):
    def factory():
        connection = psycopg.connect(fresh_db)
        connection.execute("SET ROLE tomsquad_planner")
        connection.commit()
        return connection

    return factory


class TPH:
    """One real ``agentctl.tph.server`` on an ephemeral loopback port."""

    def __init__(self, *, conn_factory, client, endpoint_for):
        self.httpd = tph_server.build(
            token=TOKEN, conn_factory=conn_factory, client=client,
            endpoint_for=endpoint_for,
            profile={"role": "planner", "tools": ["planner"], "max_steps": 5,
                     "deadline_s": 20},
            prompt_path=ROOT / "prompts" / "planner.md",
            bind="127.0.0.1", port=0)
        self.port = self.httpd.server_address[1]
        start_server(self.httpd)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def request(self, method, path, *, body=None):
        headers = {"Content-Type": "application/json",
                   tph_server.TOKEN_HEADER: TOKEN}
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read() or b"{}")
        finally:
            connection.close()


def _wait_for_assistant(conn, session_id, *, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if any(row["kind"] == "assistant"
               for row in sessions.events(conn, session_id)):
            return
        time.sleep(0.02)
    raise AssertionError("the turn never reached an assistant event")


def _wait_for_kind_count(conn, session_id, kind, count, *, timeout=10.0):
    """Wait until the session holds ``count`` events of ``kind``."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if sum(1 for row in sessions.events(conn, session_id)
               if row["kind"] == kind) >= count:
            return
        time.sleep(0.02)
    raise AssertionError(f"the session never reached {count} {kind} events")


def _wait_for_assistant_count(conn, session_id, count, *, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if sum(1 for row in sessions.events(conn, session_id)
               if row["kind"] == "assistant") >= count:
            return
        time.sleep(0.02)
    raise AssertionError(f"the session never reached {count} assistant events")


def test_a_pasted_message_becomes_an_attachment_and_is_read_back_in_pieces(
        conn, planner, planner_conn_factory):
    make_project(conn, "trivia-game")
    conn.commit()
    paste = "an issue nobody wants to read twice\n" * 570  # over 8,000 chars
    assert len(paste) > tph_server.PASTE_LIMIT == 8_000

    fake = FakeModel(lambda request: _reply(content="noted"))
    base_url = fake.start()
    server = TPH(conn_factory=planner_conn_factory,
                 client=ModelClient(None, timeout=10),
                 endpoint_for=lambda: _endpoint(base_url))
    try:
        status, created = server.request(
            "POST", "/sessions",
            body=json.dumps({"project": "trivia-game", "title": "a paste"}).encode())
        assert status == 200
        session_id = created["id"]

        status, _answer = server.request(
            "POST", f"/sessions/{session_id}/messages",
            body=json.dumps({"content": paste}).encode())
        assert status == 200
        _wait_for_assistant(planner, session_id)
    finally:
        server.close()
        fake.stop()

    rows = sessions.events(planner, session_id)
    assert rows[0]["kind"] == "attachment"
    payload = rows[0]["payload"]
    assert payload["text"] == paste
    assert payload["chars"] == len(paste)
    assert "\n" not in payload["content"]  # a one-line reference
    assert "attachment" in payload["content"]
    assert payload["id"] in payload["content"]
    assert len(payload["content"]) < 200

    # The user message the model really saw carries the reference, not the paste.
    folded = sessions.transcript(rows)
    assert folded[0] == {"role": "user", "content": payload["content"]}
    assert paste not in json.dumps(folded)

    # read_attachment returns the text in pieces, naming the next offset.
    ctx = planner_tools.ToolContext(planner_tools.ACTOR, session=str(session_id),
                                    profile="planner")
    connection = planner_conn_factory()
    try:
        first = tph_tools.execute("read_attachment", {"id": payload["id"]},
                                  conn=connection, ctx=ctx)
        second = tph_tools.execute(
            "read_attachment", {"id": payload["id"], "offset": tph_tools.ATTACHMENT_CHUNK},
            conn=connection, ctx=ctx)
    finally:
        connection.close()

    assert first.startswith(paste[:tph_tools.ATTACHMENT_CHUNK])
    assert f"offset={tph_tools.ATTACHMENT_CHUNK}" in first
    assert second.startswith(
        paste[tph_tools.ATTACHMENT_CHUNK:2 * tph_tools.ATTACHMENT_CHUNK])


def test_an_answer_over_the_paste_limit_is_never_an_attachment(
        conn, planner, planner_conn_factory):
    """The paste limit is the human's message, not their answer: an answer is
    the reply to a question, already in the conversation."""
    make_project(conn, "trivia-game")
    conn.commit()
    long_answer = "y" * (tph_server.PASTE_LIMIT + 1)

    # Each turn ends with `reply`; a plain answer would earn a notice and a
    # second step while the test already posts the answer.
    fake = FakeModel(lambda request: _reply(tool_calls=[
        {"name": "reply", "arguments": {"message": "noted"}}]))
    base_url = fake.start()
    server = TPH(conn_factory=planner_conn_factory,
                 client=ModelClient(None, timeout=10),
                 endpoint_for=lambda: _endpoint(base_url))
    try:
        status, created = server.request(
            "POST", "/sessions",
            body=json.dumps({"project": "trivia-game", "title": "an answer"}).encode())
        assert status == 200
        session_id = created["id"]
        status, _answer = server.request(
            "POST", f"/sessions/{session_id}/messages",
            body=json.dumps({"content": "a question first"}).encode())
        assert status == 200
        _wait_for_kind_count(planner, session_id, "tool_result", 1)

        status, _answer = server.request(
            "POST", f"/sessions/{session_id}/answers",
            body=json.dumps({"id": "call_1_0", "content": long_answer}).encode())
        assert status == 200
        sessions.append(planner, session_id, "user", {"content": "after the answer"})
        _wait_for_assistant_count(planner, session_id, 2)
    finally:
        server.close()
        fake.stop()

    kinds = _kinds(planner, session_id)
    assert "attachment" not in kinds
    answers = [row for row in sessions.events(planner, session_id)
               if row["kind"] == "answer"]
    assert answers and answers[0]["payload"]["content"] == long_answer


def test_read_attachment_refuses_an_id_this_session_does_not_hold(conn, planner):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    ctx = planner_tools.ToolContext(planner_tools.ACTOR, session=str(session_id),
                                    profile="planner")

    answer = tph_tools.execute("read_attachment", {"id": "att_missing"},
                               conn=planner, ctx=ctx)

    assert answer.startswith("error:")


def test_read_attachment_past_the_end_says_so_and_returns_nothing(conn, planner):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    sessions.append(planner, session_id, "attachment",
                    {"content": "[attachment att_x: 9 characters.]", "id": "att_x",
                     "text": "123456789", "chars": 9})
    ctx = planner_tools.ToolContext(planner_tools.ACTOR, session=str(session_id),
                                    profile="planner")

    answer = tph_tools.execute("read_attachment",
                               {"id": "att_x", "offset": 9},
                               conn=planner, ctx=ctx)

    assert answer == ""
    refused = tph_tools.execute("read_attachment",
                                {"id": "att_x", "offset": -1},
                                conn=planner, ctx=ctx)
    assert refused.startswith("error:")


def test_read_attachment_is_offered_to_the_planner_with_its_arguments():
    names = [tool["function"]["name"] for tool in tph_tools.definitions(["planner"])]
    assert "read_attachment" in names
    schema = [tool for tool in tph_tools.definitions(["planner"])
              if tool["function"]["name"] == "read_attachment"][0]
    assert schema["function"]["parameters"]["required"] == ["id"]


# ===========================================================================
# The panel: a chip for an attachment, a notice for a compaction
# ===========================================================================


def _branch(text, kind, length=1200):
    """The view's source from the ``ev.kind === '<kind>'`` test up to the next
    branch of the same chain — so a test never reads the wrong branch's body."""
    match = re.search(r"ev\.kind === '%s'(.{%d})" % (kind, length), text, re.S)
    assert match is not None, f"the transcript has no {kind} branch"
    body = match.group(1)
    cut = re.search(r"\}\s*else if \(ev\.kind", body)
    if cut is None:
        # the last branch of the chain: it ends at the loop's own closing brace
        cut = re.search(r"\}\s*\}\s*\n\s*return nodes;", body)
    assert cut is not None, f"the {kind} branch never ends"
    return body[:cut.start()]


def test_the_panel_shows_an_attachment_as_a_chip_and_a_compaction_as_a_notice():
    text = (ROOT / "planner_panel" / "public" / "view-planning.js").read_text(
        encoding="utf-8")

    # An attachment is a chip, never a note bubble that reverses TRACEABLE: the
    # reference is a message the conversation can carry, the paste itself is
    # one event read by reference.
    attachment = _branch(text, "attachment")
    assert re.search(r"chip", attachment, re.I), \
        "an attachment is not shown as a chip"
    assert "noteBubble" not in attachment, \
        "an attachment is drawn as an untraceable note bubble"

    # A compaction is a notice, and never a bare "summarised" that leaves the
    # range it replaced unnamed.
    compaction = _branch(text, "compaction")
    assert "noteBubble('notice'" in compaction, \
        "a compaction is not shown as a notice"
    assert "through_seq" in compaction, \
        "a compaction's notice does not name the range it replaced"


# ===========================================================================
# Instrumentation and the third-party credit
# ===========================================================================


def test_the_compaction_module_declares_its_registered_component_and_emits():
    assert tph_compact.COMPONENT == "tph.compact"
    assert debuglog.COMPONENTS["tph.compact"].strip()
    source = Path(tph_compact.__file__).read_text(encoding="utf-8")
    assert "emit(" in source


def test_third_party_notices_names_the_compaction_module():
    text = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert "DeepSeek Harness" in text
    assert "MIT" in text
    assert "agentctl/tph/compact.py" in text


if __name__ == "__main__":
    raise SystemExit(pytest.main([str(Path(__file__).resolve()), "-q"]))
