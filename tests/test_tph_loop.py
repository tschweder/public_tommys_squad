"""tests/test_tph_loop.py — TPH's loop.

The Planner's loop reuses
what the Worker loop already has — ``ModelClient``, the per-request
``endpoint_for``, ``history.render`` across endpoint switches — and adds what a
planning session needs: the system message from ``prompts/planner.md`` plus the
approved Planner skills, tool dispatch through ``planner_tools`` and the
Structurizr client, long tool results pruned, and a question that ends the turn
and waits for the human.

One turn: read the transcript, ask the model, run each tool call and append its
result, repeat until the model answers in text, asks a question, or a budget
ends it. Every request, answer and tool call is a session event with its tokens
and model id (``agentctl/tph/sessions.py``) — this file drives
``run_turn`` against a real throwaway database, under the Planner's own role,
with a scripted ``FakeModel`` standing in for the endpoint.

What this file asserts, and why each one is here:

- **The system message** is ``prompts/planner.md`` followed by each approved
  Planner skill under its name, and never the Manager Repo's ``AGENTS.md``.
- **A full turn** — a board tool call, then a text answer — appends the right
  events in the right order and records tokens and the model id on the
  assistant events.
- **``endpoint_for`` is resolved before every request**, so a
  switch between two requests of the same turn is used by the second, with no
  restart.
- **A long tool result is pruned** for the conversation (DeepSeek Harness's own
  idea, rewritten here — ``THIRD_PARTY_NOTICES.md``) while the full text still
  reaches the debug sink.
- **``ask_user_question`` ends the turn** — it is an ordinary tool call to the
  loop — and the next turn, once a human's answer is appended, continues
  from it.
- **Budgets end a turn honestly**: ``max_steps`` and ``deadline_s`` each stop
  the loop with their own ``stop_reason`` and a ``notice`` event saying so.
- **A tool the profile did not offer this turn is refused, never executed**
  (the same discipline as the Worker loop's, applied to TPH).
- **The Structurizr tools** are dispatched through ``StructurizrClient``
  (the handshake completes, so TPH needs no stdio
  relay), their DSL pre-screened exactly as the relay's own, and their answer
  labelled under ``planner_tools.UNTRUSTED_HEADER``.
- **The ported ideas are credited**: ``THIRD_PARTY_NOTICES.md`` names DeepSeek
  Harness and its MIT licence, and each module that carries a ported idea says
  so in its own first lines.

Every call that touches the database runs under the Planner's own role,
exactly as ``tests/test_planner_sessions.py`` already does —
this is the role TPH runs as in production.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import db, debuglog, planner_tools, profiles  # noqa: E402
from agentctl.agent.model import EndpointRefused, ModelClient, ModelError  # noqa: E402
from agentctl.endpoints import Endpoint, Provider  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from agentctl.tph import loop as tph_loop  # noqa: E402
from agentctl.tph import prompt as tph_prompt  # noqa: E402
from agentctl.tph import prune as tph_prune  # noqa: E402
from agentctl.tph import sessions  # noqa: E402
from agentctl.tph import tools as tph_tools  # noqa: E402
from _support import events  # noqa: E402,F401

PLANNER_ROLE = "tomsquad_planner"
SYSTEM = "YOU ARE THE PLANNER (test fixture system message)"

# A Planner profile dict in the shape profiles/planner.yaml declares
#: role, tools, max_steps, deadline_s — never a Worker's stage,
# system_prompt, allowed_tools or timeout (TPH runs no Stage).
PROFILE = {"role": "planner", "tools": ["planner"], "max_steps": 40,
           "deadline_s": 600}


# ---------------------------------------------------------------------------
# Helpers: the fixtures are the owner's, every call through run_turn and
# sessions.py is the Planner's own role's — the same pattern
# tests/test_planner_sessions.py already uses.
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
    """A connection under the Planner's own role, for every ordinary call."""
    connection = as_role(db.connect_dsn(fresh_db), PLANNER_ROLE)
    yield connection
    connection.close()


def _reply(content="", tool_calls=None, usage=None):
    """A responder body in FakeModel's simplified shape."""
    return {
        "content": content,
        "tool_calls": tool_calls or [],
        "usage": usage or {"prompt_tokens": 10, "completion_tokens": 5},
    }


def _provider(base_url: str) -> Provider:
    """A keyless, non-reasoning provider pointed at one FakeModel."""
    return Provider(name="fake", api="openai-chat", base_url=base_url,
                     api_key_env="", thinking_format="none", levels=None,
                     temperature="never", tool_choice=True, passback="none")


def _endpoint(base_url: str, model: str = "fake-model") -> Endpoint:
    return Endpoint(profile="planner", provider=_provider(base_url),
                     base_url=None, model=model, api_key_env="",
                     temperature=None, reasoning=None, context_window=None,
                     version="v1")


class Switcher:
    """The endpoint each request gets: one sequence entry each, the last
    repeating — the same idiom tests/test_endpoint_switch.py uses for the
    Worker loop's own ``endpoint_for``."""

    def __init__(self, *sequence):
        self.sequence = sequence
        self.calls = 0

    def __call__(self):
        endpoint = self.sequence[min(self.calls, len(self.sequence) - 1)]
        self.calls += 1
        return endpoint


def _board_tools(*names: str) -> list[dict]:
    """The real tool schemas TPH would offer, filtered to ``names``.

    Built from :func:`agentctl.tph.tools.definitions`, so a test exercises the
    same schema ``run_turn`` would really see — never a hand-rolled shape that
    could drift from it.
    """
    rendered = tph_tools.definitions(["planner"])
    return [tool for tool in rendered if tool["function"]["name"] in names]


def _run_turn(conn, session, *, endpoint_for, tools, profile=None, deadline_s=30,
              **budgets):
    return tph_loop.run_turn(
        conn=conn, session=session, client=ModelClient(None, timeout=10),
        endpoint_for=endpoint_for, profile=profile or PROFILE, tools=tools,
        prompt=SYSTEM, deadline_s=deadline_s, **budgets)


def _kinds(conn, session) -> list[str]:
    return [row["kind"] for row in sessions.events(conn, session)]


# ---------------------------------------------------------------------------
# system_message (agentctl/tph/prompt.py)
# ---------------------------------------------------------------------------


def test_system_message_is_the_prompt_file_with_no_skills(tmp_path):
    prompt_path = tmp_path / "planner.md"
    prompt_path.write_text("# Planner\n\nYou are the Planner.\n", encoding="utf-8")

    rendered = tph_prompt.system_message(prompt_path, ())

    assert rendered == prompt_path.read_text(encoding="utf-8")
    assert "AGENTS.md" not in rendered


def test_system_message_appends_each_skill_under_its_name_in_name_order(tmp_path):
    prompt_path = tmp_path / "planner.md"
    prompt_path.write_text("# Planner\n\nYou are the Planner.\n", encoding="utf-8")

    rendered = tph_prompt.system_message(prompt_path, [
        ("b-skill", 1, "Do B things."),
        ("a-skill", 2, "Do A things."),
    ])

    assert rendered.startswith("# Planner")
    assert "a-skill" in rendered and "b-skill" in rendered
    assert rendered.index("a-skill") < rendered.index("b-skill")
    assert "Do A things." in rendered and "Do B things." in rendered
    assert "AGENTS.md" not in rendered


def test_system_message_never_reads_agents_md_against_the_real_prompt():
    """prompts/planner.md is the Planner's own prompt; it never
    names the Manager Repo's AGENTS.md, and neither does this function."""
    real = ROOT / "prompts" / "planner.md"

    rendered = tph_prompt.system_message(real, ())

    assert rendered == real.read_text(encoding="utf-8")
    assert "AGENTS.md" not in rendered
    assert "coding agent" not in rendered


# ---------------------------------------------------------------------------
# profiles/planner.yaml passes profiles.validate_planner (agentctl/profiles.py)
# ---------------------------------------------------------------------------


def test_the_committed_planner_profile_passes_validate_planner():
    profile = profiles.load_planner_profile()
    assert profile["role"] == "planner"
    # The default set: the planning tools and the question. The two research
    # tools' group, through which alone the Planner can search and read the
    # web, and the proposals are the owner's to switch on for a session; the
    # architecture tools come with a project that has `architecture.enabled`.
    assert profile["tools"] == ["planner", "ask_user_question"]
    assert profile["switchable"] == ["research", "proposals"]
    assert profile["max_steps"] == 40
    # Twice the 600 s it was: a weak Planner's reading and filing ran past
    # 600 s with work still to do. The step budget and the one automatic
    # continuation stay as they were.
    assert profile["deadline_s"] == 1200


def test_validate_planner_refuses_a_worker_shaped_profile():
    with pytest.raises(profiles.ProfileError):
        profiles.validate_planner({
            "name": "implementer", "stage": "implementation",
            "system_prompt": "prompts/implementer.md",
            "allowed_tools": ["read_file"], "max_turns": 40, "timeout": 900,
        })


def test_validate_planner_refuses_a_model_or_a_harness():
    base = {"role": "planner", "tools": ["planner"], "max_steps": 40,
            "deadline_s": 600}
    with pytest.raises(profiles.ProfileError):
        profiles.validate_planner({**base, "model": "gpt-9"})
    with pytest.raises(profiles.ProfileError):
        profiles.validate_planner({**base, "harness": "tph"})


# ---------------------------------------------------------------------------
# run_turn: a full turn — a board tool, then a text answer
# ---------------------------------------------------------------------------


def test_run_turn_calls_a_board_tool_then_hands_its_answer_over_with_reply(
        conn, planner):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    sessions.append(planner, session_id, "user", {"content": "what's on the board?"})

    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        if responder.n == 1:
            return _reply(tool_calls=[{"name": "board_status",
                                       "arguments": {"project": "trivia-game"}}],
                          usage={"prompt_tokens": 11, "completion_tokens": 7})
        return _reply(tool_calls=[_reply_call("nothing is parked")],
                      usage={"prompt_tokens": 20, "completion_tokens": 4})

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"))
    finally:
        fake.stop()

    assert result.stop_reason == "answered"
    assert result.steps == 2
    assert result.tokens_in == 31 and result.tokens_out == 11

    rows = sessions.events(planner, session_id)
    assert [row["kind"] for row in rows] == \
        ["user", "assistant", "tool_call", "tool_result", "assistant",
         "tool_call", "tool_result"]

    assistant_rows = [row for row in rows if row["kind"] == "assistant"]
    assert [row["model_id"] for row in assistant_rows] == ["fake-model", "fake-model"]
    assert [row["tokens_in"] for row in assistant_rows] == [11, 20]
    assert [row["tokens_out"] for row in assistant_rows] == [7, 4]
    answer = [row for row in rows if row["kind"] == "tool_call"][1]["payload"]
    assert answer["name"] == tph_tools.REPLY
    assert answer["arguments"]["message"] == "nothing is parked"

    tool_call_row = [row for row in rows if row["kind"] == "tool_call"][0]
    tool_result_row = [row for row in rows if row["kind"] == "tool_result"][0]
    assert tool_call_row["payload"]["name"] == "board_status"
    assert tool_call_row["payload"]["id"] == tool_result_row["payload"]["id"]
    assert "trivia-game" in tool_result_row["payload"]["content"]


# ---------------------------------------------------------------------------
# endpoint_for: resolved before every request, a switch used by the second
# ---------------------------------------------------------------------------


def test_endpoint_for_is_resolved_before_every_request_and_a_switch_is_used_by_the_second(
        conn, planner):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    sessions.append(planner, session_id, "user", {"content": "go"})

    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        if responder.n == 1:
            return _reply(tool_calls=[{"name": "board_status",
                                       "arguments": {"project": "trivia-game"}}])
        return _reply(tool_calls=[_reply_call("done")])

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint_a = _endpoint(base_url, model="model-a")
        endpoint_b = _endpoint(base_url, model="model-b")
        switcher = Switcher(endpoint_a, endpoint_b)
        result = _run_turn(planner, session_id, endpoint_for=switcher,
                           tools=_board_tools("board_status"))
    finally:
        fake.stop()

    assert result.stop_reason == "answered"
    assert switcher.calls == 2  # no restart: the loop asked again by itself
    assistant_rows = [row for row in sessions.events(planner, session_id)
                      if row["kind"] == "assistant"]
    assert [row["model_id"] for row in assistant_rows] == ["model-a", "model-b"]


# ---------------------------------------------------------------------------
# Pruning a long tool result (agentctl/tph/prune.py) — ported idea
# ---------------------------------------------------------------------------


def test_cap_result_keeps_the_head_and_the_tail_of_a_long_result():
    big = "x" * 20_000

    capped = tph_prune.cap_result(big)

    elided = 20_000 - tph_prune.PRUNE_HEAD - tph_prune.PRUNE_TAIL
    marker = f"[... {elided} chars elided; full text in the debug sink ...]"
    assert capped == big[:tph_prune.PRUNE_HEAD] + "\n" + marker + "\n" + big[-tph_prune.PRUNE_TAIL:]


def test_cap_result_keeps_a_short_result_whole():
    short = "a short result"
    assert tph_prune.cap_result(short) == short


def test_run_turn_caps_a_long_tool_result_and_the_full_text_reaches_the_sink(
        conn, planner, monkeypatch):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    sessions.append(planner, session_id, "user", {"content": "go"})

    big = "y" * 20_000
    monkeypatch.setattr(tph_tools, "execute",
                        lambda name, arguments, *, conn, ctx: big)

    blobs = []
    monkeypatch.setattr(
        debuglog, "emit_blob",
        lambda component, kind, name, content, **fields: blobs.append(
            (component, kind, name, content)))

    seen = []

    def responder(request):
        seen.append(request)
        if len(seen) == 1:
            return _reply(tool_calls=[{"name": "board_status",
                                       "arguments": {"project": "trivia-game"}}])
        return _reply(content="done")

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"))
    finally:
        fake.stop()

    assert result.stop_reason == "answered"
    tool_result_row = [row for row in sessions.events(planner, session_id)
                       if row["kind"] == "tool_result"][0]
    content = tool_result_row["payload"]["content"]
    elided = 20_000 - tph_prune.PRUNE_HEAD - tph_prune.PRUNE_TAIL
    marker = f"[... {elided} chars elided; full text in the debug sink ...]"
    assert content == big[:tph_prune.PRUNE_HEAD] + "\n" + marker + "\n" + big[-tph_prune.PRUNE_TAIL:]

    # the second request's own tool message is the capped text, never the whole
    tool_message = seen[1]["messages"][-1]
    assert tool_message["role"] == "tool"
    assert tool_message["content"] == content

    # the untruncated result still reaches the debug sink as a blob
    assert any(blob_content == big for _c, _k, _n, blob_content in blobs)


# ---------------------------------------------------------------------------
# ask_user_question: ends the turn; the next run_turn continues from an answer
# ---------------------------------------------------------------------------


def test_ask_user_question_ends_the_turn_and_the_next_run_turn_continues_from_an_answer(
        conn, planner):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    sessions.append(planner, session_id,
                    "user", {"content": "which model should the next Task use?"})

    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        if responder.n == 1:
            return _reply(tool_calls=[{
                "name": "ask_user_question",
                "arguments": {"questions": [
                    {"id": "model-choice", "question": "cheap or fast?"},
                    {"id": "size-choice", "question": "small or normal?"},
                ]},
            }])
        return _reply(tool_calls=[_reply_call("thanks, filing it now")])

    fake = FakeModel(responder)
    base_url = fake.start()
    tools = tph_tools.definitions(["planner", "ask_user_question"])
    tools = [tool for tool in tools
            if tool["function"]["name"] in ("board_status", "ask_user_question")]
    try:
        endpoint = _endpoint(base_url)
        result1 = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                            tools=tools)
        assert result1.stop_reason == "question"

        rows_after_1 = sessions.events(planner, session_id)
        assert [row["kind"] for row in rows_after_1] == ["user", "assistant", "question"]
        question_row = rows_after_1[-1]
        assert question_row["payload"]["name"] == "ask_user_question"
        assert len(question_row["payload"]["arguments"]["questions"]) == 2
        call_id = question_row["payload"]["id"]

        sessions.append(planner, session_id, "answer",
                        {"id": call_id, "content": "cheap, and small"})

        result2 = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                            tools=tools)
    finally:
        fake.stop()

    assert result2.stop_reason == "answered"
    kinds = _kinds(planner, session_id)
    assert kinds == ["user", "assistant", "question", "answer", "assistant",
                     "tool_call", "tool_result"]


# ---------------------------------------------------------------------------
# Budgets: max_steps and deadline_s each end the turn with a notice event
# ---------------------------------------------------------------------------


def test_max_steps_ends_the_turn_with_its_stop_reason_and_a_notice_event(conn, planner):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    sessions.append(planner, session_id, "user", {"content": "go"})

    def responder(request):
        return _reply(tool_calls=[{"name": "board_status",
                                   "arguments": {"project": "trivia-game"}}])

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        profile = {"role": "planner", "tools": ["planner"], "max_steps": 2,
                  "deadline_s": 600}
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"), profile=profile)
    finally:
        fake.stop()

    assert result.stop_reason == "max_steps"
    assert result.steps == 2
    assert _kinds(planner, session_id)[-1] == "notice"


def test_a_zero_deadline_ends_the_turn_at_once_with_a_notice_event(conn, planner):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    sessions.append(planner, session_id, "user", {"content": "go"})

    def responder(request):
        raise AssertionError("the model must not be called past a past deadline")

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"), deadline_s=0)
    finally:
        fake.stop()

    assert result.stop_reason == "deadline"
    assert result.steps == 0
    assert _kinds(planner, session_id) == ["user", "notice"]


# ---------------------------------------------------------------------------
# A tool the profile did not offer this turn: refused, never executed
# ---------------------------------------------------------------------------


def test_a_tool_not_offered_this_turn_is_refused_and_never_executed(conn, planner):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    sessions.append(planner, session_id, "user", {"content": "go"})

    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        if responder.n == 1:
            # get_task is a real board tool, but this turn offers board_status
            # alone; empty arguments would raise "`task` is required..." if it
            # were really executed, so that text proves whether it ran.
            return _reply(tool_calls=[{"name": "get_task", "arguments": {}}])
        return _reply(content="done")

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"))
    finally:
        fake.stop()

    assert result.stop_reason == "answered"
    tool_result_row = [row for row in sessions.events(planner, session_id)
                       if row["kind"] == "tool_result"][0]
    content = tool_result_row["payload"]["content"]
    assert "not offered" in content
    assert "required" not in content  # get_task's own refusal never appears


# ---------------------------------------------------------------------------
# Structurizr tools: dispatched through the client, labelled untrusted
# ---------------------------------------------------------------------------


class _FakeStructurizrClient:
    """Stands in for agentctl.structurizr_client.StructurizrClient."""

    def __init__(self, *args, **kwargs):
        pass

    def call(self, name, arguments):
        assert name == "validate"
        assert arguments["dsl"].startswith("workspace")
        return {"content": [{"type": "text", "text": "OK"}], "isError": False}


def test_structurizr_tools_are_dispatched_through_the_client_and_labelled_untrusted(
        conn, planner, monkeypatch):
    monkeypatch.setattr(tph_tools, "StructurizrClient", _FakeStructurizrClient)
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    sessions.append(planner, session_id, "user", {"content": "is my design valid?"})

    dsl = 'workspace "W" {\n  model {\n  }\n}\n'

    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        if responder.n == 1:
            return _reply(tool_calls=[{"name": "validate", "arguments": {"dsl": dsl}}])
        return _reply(content="it validates")

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=tph_tools.definitions(["architecture"]))
    finally:
        fake.stop()

    assert result.stop_reason == "answered"
    tool_result_row = [row for row in sessions.events(planner, session_id)
                       if row["kind"] == "tool_result"][0]
    content = tool_result_row["payload"]["content"]
    assert content.startswith(planner_tools.UNTRUSTED_HEADER)
    assert "OK" in content


def test_structurizr_tools_prescreen_a_refused_directive_before_calling_the_client(
        conn, planner, monkeypatch):
    calls = []

    class RecordingClient:
        def __init__(self, *args, **kwargs):
            pass

        def call(self, name, arguments):
            calls.append((name, arguments))
            return {"content": [{"type": "text", "text": "OK"}], "isError": False}

    monkeypatch.setattr(tph_tools, "StructurizrClient", RecordingClient)
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    sessions.append(planner, session_id, "user", {"content": "check this design"})

    dsl = '!script groovy {\n  println "x"\n}\nworkspace "W" {\n  model {\n  }\n}\n'

    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        if responder.n == 1:
            return _reply(tool_calls=[{"name": "validate", "arguments": {"dsl": dsl}}])
        return _reply(content="noted")

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                 tools=tph_tools.definitions(["architecture"]))
    finally:
        fake.stop()

    assert calls == []  # the sealed service was never called
    tool_result_row = [row for row in sessions.events(planner, session_id)
                       if row["kind"] == "tool_result"][0]
    assert "!script is refused by the DSL pre-screen" in tool_result_row["payload"]["content"]


# ---------------------------------------------------------------------------
# A model failure ends the turn as "error" (ModelError, EndpointRefused)
# ---------------------------------------------------------------------------


def test_a_model_error_ends_the_turn_with_an_error_event(conn, planner):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    sessions.append(planner, session_id, "user", {"content": "go"})

    fake = FakeModel(lambda request: 400)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"))
    finally:
        fake.stop()

    assert result.stop_reason == "error"
    assert _kinds(planner, session_id)[-1] == "error"


# ---------------------------------------------------------------------------
# Third-party credit
# ---------------------------------------------------------------------------


def test_third_party_notices_names_deepseek_harness_and_mit_and_every_module():
    text = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert "DeepSeek Harness" in text
    assert "MIT" in text
    for module in ("agentctl/tph/sessions.py", "agentctl/tph/prune.py",
                  "agentctl/tph/tools.py"):
        assert module in text


def test_each_ported_modules_first_lines_name_what_was_ported():
    for relative in ("agentctl/tph/sessions.py", "agentctl/tph/prune.py",
                     "agentctl/tph/tools.py"):
        head = (ROOT / relative).read_text(encoding="utf-8").splitlines()[:20]
        assert any("DeepSeek Harness" in line for line in head), relative


# ---------------------------------------------------------------------------
# Every new module declares its component and emits (AGENTS.md section 9)
# ---------------------------------------------------------------------------


def test_every_new_module_declares_its_registered_component_and_emits():
    for module, name in ((tph_loop, "tph.loop"), (tph_prompt, "tph.prompt"),
                        (tph_prune, "tph.prune"), (tph_tools, "tph.tools")):
        assert module.COMPONENT == name
        assert debuglog.COMPONENTS[name].strip()
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert "emit(" in source or "emit_blob(" in source


if __name__ == "__main__":
    raise SystemExit(pytest.main([str(Path(__file__).resolve()), "-q"]))


# ---------------------------------------------------------------------------
# What a step cost: the cache share reaches the session's row
# ---------------------------------------------------------------------------


def test_a_step_records_the_cache_share_its_reply_reported(conn, planner):
    """Found with the bmd comparison of 2026-12-09: the Planner's 1.36 million
    input tokens were recorded with no cache share, so its cost was only an
    upper bound (8.11 $) and nothing booked it. The loop now keeps what the
    client's reply said about the prompt cache."""
    from agentctl.agent.model import Reply

    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    sessions.append(planner, session_id, "user", {"content": "hello"})

    class CachingClient:
        def chat(self, messages, tools, *, endpoint=None):
            return Reply(content="", tool_calls=[_reply_call("hi")],
                         tokens_in=5_000, tokens_out=40,
                         finish_reason="tool_calls", cache_read=4_200,
                         cache_write=700)

    tph_loop.run_turn(conn=planner, session=session_id, client=CachingClient(),
                      endpoint_for=None, profile=PROFILE, tools=[], prompt=SYSTEM,
                      deadline_s=30)

    (row,) = [row for row in sessions.events(planner, session_id)
              if row["kind"] == "assistant"]
    assert (row["tokens_in"], row["tokens_out"]) == (5_000, 40)
    assert (row["tokens_cache_read"], row["tokens_cache_write"]) == (4_200, 700)


# ---------------------------------------------------------------------------
# A reply cut off at the output limit, and a turn's deadline
# ---------------------------------------------------------------------------


def _cut(reply: dict, tokens_out: int = 32000) -> dict:
    return {**reply, "finish_reason": "length",
            "usage": {"prompt_tokens": 10, "completion_tokens": tokens_out}}


def test_a_tool_call_cut_off_at_the_output_limit_is_not_run_and_says_so(conn, planner):
    """Found with the bmd comparison of 2026-12-09 (turn 3, events 87 to 89):
    `create_plan` arrived with no arguments after exactly 32,000 output tokens
    and was answered "`tasks` is required". The Planner then wrote the plan
    again from the start."""
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    sessions.append(planner, session_id, "user", {"content": "file the plan"})

    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        if responder.n == 1:
            return _cut(_reply(tool_calls=[{"name": "board_status", "arguments": {}}]))
        return _reply(tool_calls=[_reply_call("I will file it in parts")])

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"))
    finally:
        fake.stop()

    assert result.stop_reason == "answered" and result.steps == 2
    rows = sessions.events(planner, session_id)
    assert [row["kind"] for row in rows] == \
        ["user", "assistant", "tool_call", "tool_result", "assistant",
         "tool_call", "tool_result"]
    said = [row for row in rows if row["kind"] == "tool_result"][0]["payload"]["content"]
    assert said.startswith("not run:")
    assert "cut off at the output limit" in said and "32000" in said
    assert "smaller" in said or "less" in said
    assert "project" not in said          # board_status itself never answered


def test_a_question_cut_off_at_the_output_limit_is_not_put_to_the_human(conn, planner):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    sessions.append(planner, session_id, "user", {"content": "hello"})

    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        if responder.n == 1:
            return _cut(_reply(tool_calls=[{"name": tph_loop.ASK_USER_QUESTION,
                                           "arguments": {"question": "Which pro"}}]))
        return _reply(content="ok")

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=tph_tools.definitions(["planner"]))
    finally:
        fake.stop()

    assert result.stop_reason == "answered"
    assert "question" not in _kinds(planner, session_id)


def test_an_answer_cut_off_at_the_output_limit_leaves_a_notice(conn, planner):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    sessions.append(planner, session_id, "user", {"content": "explain"})

    fake = FakeModel(lambda request: _cut(_reply(content="The plan has ten Ta"), 4096))
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=[])
    finally:
        fake.stop()

    assert result.stop_reason == "answered"
    notices = [row["payload"]["content"] for row in sessions.events(planner, session_id)
               if row["kind"] == "notice"]
    assert len(notices) == 1 and "cut off at the output limit" in notices[0]
    assert "4096" in notices[0]


def test_a_step_is_not_started_when_less_time_is_left_than_a_step_has_taken(
        conn, planner, monkeypatch):
    """Turn 3 of the bmd comparison ran 12:20 min under a deadline of 600 s: the
    deadline was looked at between steps only, and a step that began with 2:19
    left took 4:39. A step that cannot finish in what is left is not begun —
    the turn ends there, saying what a step has cost in it."""
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    sessions.append(planner, session_id, "user", {"content": "plan it"})

    clock = {"now": 1000.0}
    monkeypatch.setattr(tph_loop.time, "monotonic", lambda: clock["now"])

    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        clock["now"] += 230.0                       # every step takes 3:50
        return _reply(tool_calls=[{"name": "board_status",
                                   "arguments": {"project": "trivia-game"}}])

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        # The rule under test is the step's; the continuation has its own tests.
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"), deadline_s=600,
                           continuations=0)
    finally:
        fake.stop()

    # 230 s, 460 s — and with 140 s left a third step of 230 s is not begun.
    assert result.stop_reason == "deadline" and result.steps == 2
    assert responder.n == 2
    (notice,) = [row["payload"]["content"] for row in sessions.events(planner, session_id)
                 if row["kind"] == "notice"]
    assert "deadline" in notice and "140" in notice and "230" in notice


def test_a_short_step_still_runs_close_to_the_deadline(conn, planner, monkeypatch):
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    sessions.append(planner, session_id, "user", {"content": "hello"})

    clock = {"now": 1000.0}
    monkeypatch.setattr(tph_loop.time, "monotonic", lambda: clock["now"])

    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        clock["now"] += 5.0
        if responder.n < 4:
            return _reply(tool_calls=[{"name": "board_status",
                                       "arguments": {"project": "trivia-game"}}])
        return _reply(tool_calls=[_reply_call("done")])

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"), deadline_s=60)
    finally:
        fake.stop()

    assert result.stop_reason == "answered" and result.steps == 4




# ---------------------------------------------------------------------------
# A deadline in the middle of tool work continues once; the human can stop
# ---------------------------------------------------------------------------
#
# Found with the bmd comparison of 2026-12-13: three turns ended at the deadline
# while the Planner was still at work — vm/squad/turn2.json, event 71: "the
# deadline ended this turn: 150 s are left of it and a step of this turn has
# taken 281 s — say "continue" for the next turn" — and each time the owner had
# to write "weiter" (turn3.json, event 72). The choice (2026-12-14): one more leg
# without a message, visible as a notice, rather than a per-project limit; the
# human keeps a stop.


def _slow_model(monkeypatch, *, step_s, answer_after=None, on_step=None):
    """A FakeModel whose every step takes ``step_s`` on the loop's clock and
    calls a tool, until step ``answer_after`` answers with ``reply``."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(tph_loop.time, "monotonic", lambda: clock["now"])

    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        clock["now"] += step_s
        if on_step is not None:
            on_step(responder.n)
        if answer_after is not None and responder.n >= answer_after:
            return _reply(tool_calls=[_reply_call("Alle Aufgaben sind angelegt.")])
        return _reply(tool_calls=[{"name": "board_status",
                                   "arguments": {"project": "trivia-game"}}])

    return FakeModel(responder), responder


def _notices(conn, session) -> list[str]:
    return [row["payload"]["content"] for row in sessions.events(conn, session)
            if row["kind"] == "notice"]


def _a_session(conn, planner) -> str:
    make_project(conn, "trivia-game")
    conn.commit()
    session_id = sessions.create(planner, "trivia-game", "t")
    sessions.append(planner, session_id, "user",
                    {"content": "Lege die Aufgaben in Teilen an."})
    return session_id


def test_a_deadline_in_the_middle_of_tool_work_continues_once_on_its_own(
        conn, planner, monkeypatch, events):
    session_id = _a_session(conn, planner)
    # Steps of 230 s: two fit in 600 s, the third is not begun — and the work
    # goes on in a second leg, where the fourth step answers.
    fake, responder = _slow_model(monkeypatch, step_s=230.0, answer_after=4)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"), deadline_s=600)
    finally:
        fake.stop()

    assert result.stop_reason == "answered" and result.steps == 4
    assert responder.n == 4
    assert _notices(planner, session_id) == [tph_loop.CONTINUED]
    assert not any("say \"continue\"" in notice
                   for notice in _notices(planner, session_id))
    continued = [fields for component, kind, fields in events
                 if component == "tph.loop" and kind == "turn.continued"]
    assert len(continued) == 1 and continued[0]["continuation"] == 1


def test_a_second_deadline_ends_the_turn_and_asks_the_human(conn, planner,
                                                            monkeypatch):
    session_id = _a_session(conn, planner)
    fake, responder = _slow_model(monkeypatch, step_s=230.0)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"), deadline_s=600)
    finally:
        fake.stop()

    # Two steps per leg, one continuation, then the deadline as before.
    assert result.stop_reason == "deadline" and result.steps == 4
    notices = _notices(planner, session_id)
    assert notices[0] == tph_loop.CONTINUED and len(notices) == 2
    assert "continue" in notices[1] and "deadline" in notices[1]


def test_a_turn_that_never_began_its_work_is_not_continued(conn, planner):
    session_id = _a_session(conn, planner)

    def responder(request):
        raise AssertionError("the model must not be called past a past deadline")

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"), deadline_s=0)
    finally:
        fake.stop()

    assert result.stop_reason == "deadline" and result.steps == 0
    assert tph_loop.CONTINUED not in _notices(planner, session_id)


def test_the_human_stops_a_running_turn_at_its_next_step(conn, planner,
                                                         monkeypatch, events):
    session_id = _a_session(conn, planner)
    stop = threading.Event()
    fake, responder = _slow_model(
        monkeypatch, step_s=5.0,
        on_step=lambda n: stop.set() if n == 2 else None)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"), deadline_s=600,
                           stop=stop.is_set)
    finally:
        fake.stop()

    # The second step finishes — its tool call runs — and no third begins.
    assert result.stop_reason == "stopped" and result.steps == 2
    assert responder.n == 2
    assert _notices(planner, session_id) == ["the human stopped this turn"]
    assert _kinds(planner, session_id)[-2:] == ["tool_result", "notice"]
    assert [kind for component, kind, _f in events
            if component == "tph.loop" and kind == "turn.stopped"] == ["turn.stopped"]


def test_a_stopped_turn_is_never_continued(conn, planner, monkeypatch):
    """A stop asked while the deadline ends the first leg wins over the
    continuation: the human's stop is never overridden by the harness."""
    session_id = _a_session(conn, planner)
    stop = threading.Event()
    fake, responder = _slow_model(
        monkeypatch, step_s=230.0,
        on_step=lambda n: stop.set() if n == 2 else None)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"), deadline_s=600,
                           stop=stop.is_set)
    finally:
        fake.stop()

    assert result.stop_reason == "stopped" and responder.n == 2
    assert tph_loop.CONTINUED not in _notices(planner, session_id)


def test_the_continuation_is_one_by_default():
    assert tph_loop.CONTINUATIONS == 1


# ---------------------------------------------------------------------------
# A turn ends on purpose: `reply` hands the message over, a plain reply gets
# one notice, and a malformed reply is sent once more
# ---------------------------------------------------------------------------
#
# Found in a benchmark run with a weaker Planner model: a reply with no tool
# call ended the turn as "answered", so a weak Planner that wrote "Let me read …" and
# stopped had ended its turn, four times, and the owner wrote "continue" five
# times; one malformed reply ended a turn as an error after twelve minutes.


def _requests(fake_requests: list) -> list:
    """The message lists the model was sent, in order."""
    return [request["messages"] for request in fake_requests]


def _recording(responder):
    """``responder``, with every request it was sent kept in ``.seen``."""
    def wrapped(request):
        wrapped.seen.append(request)
        return responder(request)

    wrapped.seen = []
    return wrapped


def _reply_call(message: str = "Two Tasks are filed: 12 and 13.") -> dict:
    return {"name": tph_tools.REPLY, "arguments": {"message": message}}


def test_reply_is_offered_on_every_turn_whatever_the_groups():
    for groups in ([], ["planner"], ["planner", "ask_user_question"]):
        names = [tool["function"]["name"] for tool in tph_tools.definitions(groups)]
        assert tph_tools.REPLY in names, groups
    schema = [tool for tool in tph_tools.definitions([])
              if tool["function"]["name"] == tph_tools.REPLY][0]["function"]
    assert schema["parameters"]["required"] == ["message"]
    assert "ends this turn" in schema["description"]


def test_the_notice_is_the_decided_sentence():
    assert tph_loop.NO_TOOL_CALL == (
        "You ended without a tool call. If you are done, hand your message to"
        " the owner with `reply`; if you meant to go on, go on.")


def test_a_plain_reply_gets_one_notice_and_a_second_plain_reply_ends_the_turn(
        conn, planner, events):
    session_id = _a_session(conn, planner)
    responder = _recording(lambda request: _reply(content="Let me read the file."))
    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"))
    finally:
        fake.stop()

    assert result.stop_reason == "answered" and result.steps == 2
    assert _kinds(planner, session_id) == ["user", "assistant", "notice",
                                           "assistant"]
    notice = [row for row in sessions.events(planner, session_id)
              if row["kind"] == "notice"][0]
    assert notice["payload"]["content"] == tph_loop.NO_TOOL_CALL
    # TPH's own event, told apart from every other notice by its cause, so a
    # report can count it from the session's own rows.
    assert notice["payload"]["cause"] == tph_loop.CAUSE_NO_TOOL_CALL
    # The model reads the notice as the next user message.
    second = responder.seen[1]["messages"]
    assert second[-1] == {"role": "user", "content": tph_loop.NO_TOOL_CALL}
    assert [kind for component, kind, _f in events
            if component == "tph.loop" and kind == "turn.no_tool_call"] == \
        ["turn.no_tool_call"]


def test_the_notice_is_given_once_per_turn_even_after_tool_work(conn, planner):
    session_id = _a_session(conn, planner)

    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        if responder.n == 2:
            return _reply(tool_calls=[{"name": "board_status",
                                       "arguments": {"project": "trivia-game"}}])
        return _reply(content="Let me look again.")

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"))
    finally:
        fake.stop()

    assert result.stop_reason == "answered" and result.steps == 3
    assert _notices(planner, session_id) == [tph_loop.NO_TOOL_CALL]


def test_the_next_turn_gets_its_own_notice(conn, planner):
    session_id = _a_session(conn, planner)
    fake = FakeModel(lambda request: _reply(content="Done, I think."))
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                  tools=_board_tools("board_status"))
        sessions.append(planner, session_id, "user", {"content": "and now?"})
        _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                  tools=_board_tools("board_status"))
    finally:
        fake.stop()

    assert _notices(planner, session_id) == [tph_loop.NO_TOOL_CALL] * 2


def test_reply_ends_the_turn_as_answered_without_a_notice(conn, planner, events):
    session_id = _a_session(conn, planner)
    fake = FakeModel(lambda request: _reply(tool_calls=[_reply_call()]))
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        # The tools a test offers need not name it: every turn offers `reply`,
        # and the loop acts on its name as it does on the question's.
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"))
    finally:
        fake.stop()

    assert result.stop_reason == "answered" and result.steps == 1
    rows = sessions.events(planner, session_id)
    assert [row["kind"] for row in rows] == ["user", "assistant", "tool_call",
                                             "tool_result"]
    call, answer = rows[2]["payload"], rows[3]["payload"]
    assert call["name"] == tph_tools.REPLY
    assert call["arguments"]["message"] == "Two Tasks are filed: 12 and 13."
    assert answer["id"] == call["id"]
    assert _notices(planner, session_id) == []
    assert [kind for component, kind, _f in events
            if component == "tph.loop" and kind == "turn.replied"] == ["turn.replied"]
    # The folded transcript stays one a provider accepts: the call is answered.
    folded = sessions.transcript(rows)
    assert folded[-1]["role"] == "tool"
    assert folded[-1]["tool_call_id"] == call["id"]


def test_the_calls_after_reply_in_the_same_reply_are_not_run(conn, planner,
                                                             monkeypatch):
    session_id = _a_session(conn, planner)
    ran = []
    monkeypatch.setattr(tph_tools, "execute",
                        lambda name, arguments, **kw: ran.append(name) or "ran")
    fake = FakeModel(lambda request: _reply(tool_calls=[
        _reply_call(), {"name": "board_status",
                        "arguments": {"project": "trivia-game"}}]))
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"))
    finally:
        fake.stop()

    assert result.stop_reason == "answered"
    assert ran == []
    rows = sessions.events(planner, session_id)
    results = [row["payload"] for row in rows if row["kind"] == "tool_result"]
    calls = [row["payload"] for row in rows if row["kind"] == "tool_call"]
    # Every call is answered, so the next request is one a provider accepts.
    assert [result["id"] for result in results] == [call["id"] for call in calls]
    assert "not run" in results[1]["content"]


def test_a_call_before_reply_in_the_same_reply_is_run(conn, planner):
    session_id = _a_session(conn, planner)
    fake = FakeModel(lambda request: _reply(tool_calls=[
        {"name": "board_status", "arguments": {"project": "trivia-game"}},
        _reply_call()]))
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"))
    finally:
        fake.stop()

    assert result.stop_reason == "answered" and result.steps == 1
    rows = sessions.events(planner, session_id)
    results = [row["payload"]["content"] for row in rows
               if row["kind"] == "tool_result"]
    assert "trivia-game" in results[0]


def test_a_reply_without_a_message_is_refused_and_the_turn_goes_on(conn, planner):
    session_id = _a_session(conn, planner)

    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        if responder.n == 1:
            return _reply(tool_calls=[{"name": tph_tools.REPLY, "arguments": {}}])
        return _reply(tool_calls=[_reply_call("Here it is.")])

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"))
    finally:
        fake.stop()

    assert result.stop_reason == "answered" and result.steps == 2
    results = [row["payload"]["content"] for row in sessions.events(planner, session_id)
               if row["kind"] == "tool_result"]
    assert "`message` is required" in results[0]


def test_a_malformed_reply_is_retried_once_with_the_same_request(conn, planner,
                                                                  events):
    session_id = _a_session(conn, planner)

    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        if responder.n == 1:
            return b"this is not a reply"
        return _reply(tool_calls=[_reply_call()])

    responder = _recording(responder)
    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"))
    finally:
        fake.stop()

    assert result.stop_reason == "answered" and result.steps == 1
    assert len(responder.seen) == 2
    # The same request again: the retry sends exactly what the first one sent.
    assert responder.seen[0]["messages"] == responder.seen[1]["messages"]
    rows = sessions.events(planner, session_id)
    assert [row["kind"] for row in rows] == ["user", "notice", "assistant",
                                             "tool_call", "tool_result"]
    retried = rows[1]["payload"]
    assert retried["cause"] == tph_loop.CAUSE_RETRIED
    assert "malformed" in retried["content"]
    assert [kind for component, kind, _f in events
            if component == "tph.loop" and kind == "turn.retried"] == ["turn.retried"]


def test_a_second_malformed_reply_ends_the_turn_as_error(conn, planner):
    session_id = _a_session(conn, planner)
    responder = _recording(lambda request: b"still not a reply")
    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"))
    finally:
        fake.stop()

    assert result.stop_reason == "error"
    assert len(responder.seen) == 2
    assert _kinds(planner, session_id) == ["user", "notice", "error"]


def test_an_endpoint_error_is_not_retried(conn, planner):
    """Only a malformed reply is sent again: a refusal of the request is not
    a reply at all, and the same bytes would be refused the same way."""
    session_id = _a_session(conn, planner)
    responder = _recording(lambda request: 400)
    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"))
    finally:
        fake.stop()

    assert result.stop_reason == "error"
    assert len(responder.seen) == 1
    assert _kinds(planner, session_id) == ["user", "error"]


def test_the_prompt_says_to_end_every_turn_with_one_of_the_two_tools():
    text = (ROOT / "prompts" / "planner.md").read_text(encoding="utf-8")
    sentence = [line for line in text.splitlines()
                if "`reply`" in line and "`ask_user_question`" in line]
    assert sentence, "the prompt names neither way to end a turn"
    assert "every turn" in sentence[0]


class _ScriptedClient:
    """A model client whose answers are a script: a reply, or an error raised."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.requests: list[list] = []

    def chat(self, messages, tools, *, endpoint=None):
        self.requests.append([dict(message) for message in messages])
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _handed_over(message: str = "done"):
    from agentctl.agent.model import Reply
    return Reply(content="", tool_calls=[{"id": "x", "name": tph_tools.REPLY,
                                          "arguments": {"message": message}}],
                 tokens_in=1, tokens_out=1, finish_reason="tool_calls")


def test_a_refusal_by_the_model_is_not_retried(conn, planner, events):
    """A 200 whose turn is the model's refusal is an answer that was read, not
    a reply that could not be: the turn ends as an error at once, as before,
    and no notice says the reply was unreadable."""
    session_id = _a_session(conn, planner)
    client = _ScriptedClient([ModelError("the model refused the request: no")])

    result = tph_loop.run_turn(conn=planner, session=session_id, client=client,
                               endpoint_for=None, profile=PROFILE, tools=[],
                               prompt=SYSTEM, deadline_s=30)

    assert result.stop_reason == "error"
    assert len(client.requests) == 1
    assert _kinds(planner, session_id) == ["user", "error"]
    assert not [kind for component, kind, _f in events
                if component == "tph.loop" and kind == "turn.retried"]


def test_a_malformed_reply_after_a_context_compaction_is_retried_once(
        conn, planner, monkeypatch):
    """The request a context refusal's compaction sends again is a request
    like any other: a reply to it that cannot be read is sent once more."""
    from agentctl.agent.model import MalformedReply, Reply
    from agentctl.tph import compact as tph_compact

    session_id = _a_session(conn, planner)
    client = _ScriptedClient([
        EndpointRefused("context", "the request length exceeds the context"),
        Reply("a summary", [], 5, 5, "stop"),
        MalformedReply("malformed reply: the body is not JSON"),
        _handed_over(),
    ])
    endpoint = _endpoint("http://127.0.0.1:1/v1")
    compacted = []

    def compact(conn_, session, client_, endpoint_):
        compacted.append(True)
        client_.chat([{"role": "user", "content": "summarise"}], [],
                     endpoint=endpoint_)
        return None

    monkeypatch.setattr(tph_compact, "compact", compact)
    result = tph_loop.run_turn(conn=planner, session=session_id, client=client,
                               endpoint_for=lambda: endpoint, profile=PROFILE,
                               tools=[], prompt=SYSTEM, deadline_s=30)

    assert result.stop_reason == "answered", _kinds(planner, session_id)
    assert compacted == [True]
    # the refused request, the summary, the retried request, and its retry
    assert len(client.requests) == 4
    assert client.requests[2] == client.requests[3]
    causes = [row["payload"].get("cause")
              for row in sessions.events(planner, session_id)
              if row["kind"] == "notice"]
    assert causes.count(tph_loop.CAUSE_RETRIED) == 1


def test_an_empty_reply_gets_the_notice(conn, planner):
    """A reply with no text and no tool call is a plain reply too."""
    session_id = _a_session(conn, planner)
    fake = FakeModel(lambda request: _reply(content=""))
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"))
    finally:
        fake.stop()

    assert result.stop_reason == "answered" and result.steps == 2
    assert _notices(planner, session_id) == [tph_loop.NO_TOOL_CALL]


def test_a_plain_reply_at_the_last_step_is_the_answer(conn, planner):
    """No step can follow it, so a notice could only end the turn as
    "max_steps" and ask the owner for the "continue" it exists to spare."""
    session_id = _a_session(conn, planner)
    fake = FakeModel(lambda request: _reply(content="Here is the plan."))
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"),
                           profile={**PROFILE, "max_steps": 1})
    finally:
        fake.stop()

    assert result.stop_reason == "answered" and result.steps == 1
    assert _notices(planner, session_id) == []
    assert _kinds(planner, session_id) == ["user", "assistant"]


def test_a_plain_reply_the_deadline_leaves_no_step_after_is_the_answer(
        conn, planner, monkeypatch):
    session_id = _a_session(conn, planner)
    clock = {"now": 1000.0}
    monkeypatch.setattr(tph_loop.time, "monotonic", lambda: clock["now"])

    def responder(request):
        clock["now"] += 230.0
        return _reply(content="Here is the plan.")

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        # 230 s of 300: the 70 s left cannot hold another step of 230 s.
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"), deadline_s=300)
    finally:
        fake.stop()

    assert result.stop_reason == "answered" and result.steps == 1
    assert _notices(planner, session_id) == []


def test_a_continued_turn_is_the_same_turn_for_the_one_notice(
        conn, planner, monkeypatch):
    """The automatic continuation goes on with the same turn, so a plain reply
    after it is the answer when the first leg already had its notice."""
    session_id = _a_session(conn, planner)
    clock = {"now": 1000.0}
    monkeypatch.setattr(tph_loop.time, "monotonic", lambda: clock["now"])

    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        clock["now"] += 230.0
        if responder.n == 2:
            return _reply(tool_calls=[{"name": "board_status",
                                       "arguments": {"project": "trivia-game"}}])
        return _reply(content="Let me see.")

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"), deadline_s=600)
    finally:
        fake.stop()

    # 230 s: a plain reply, the notice; 460 s: tool work, and 140 s cannot
    # hold a step, so the turn continues; the plain reply then is the answer.
    assert result.stop_reason == "answered" and responder.n == 3
    assert _notices(planner, session_id) == [tph_loop.NO_TOOL_CALL,
                                             tph_loop.CONTINUED]


def test_reply_after_a_refused_call_in_the_same_reply_is_not_carried_out(
        conn, planner):
    """A filing call refused in the reply that also hands a message over would
    never be read: the `reply` is answered "not run" and the turn goes on, so
    the Planner reads the refusal first."""
    session_id = _a_session(conn, planner)

    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        if responder.n == 1:
            return _reply(tool_calls=[
                {"name": "board_status", "arguments": {"project": "nowhere"}},
                _reply_call("Filed.")])
        return _reply(tool_calls=[_reply_call("The project name was wrong.")])

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"))
    finally:
        fake.stop()

    assert result.stop_reason == "answered" and result.steps == 2
    results = [row["payload"] for row in sessions.events(planner, session_id)
               if row["kind"] == "tool_result"]
    assert results[0]["content"].startswith("error:")
    assert results[1]["content"] == tph_loop.NOT_RUN_AFTER_REFUSAL
    assert not results[1].get("delivered")
    assert results[2]["content"] == tph_loop.REPLIED and results[2]["delivered"]


def test_the_calls_after_a_question_in_the_same_reply_are_recorded_not_run(
        conn, planner, monkeypatch):
    session_id = _a_session(conn, planner)
    ran = []
    monkeypatch.setattr(tph_tools, "execute",
                        lambda name, arguments, **kw: ran.append(name) or "ran")
    fake = FakeModel(lambda request: _reply(tool_calls=[
        {"name": tph_loop.ASK_USER_QUESTION,
         "arguments": {"questions": [{"id": "q", "question": "Which one?"}]}},
        _reply_call("Asked."),
        {"name": "board_status", "arguments": {"project": "trivia-game"}}]))
    base_url = fake.start()
    try:
        endpoint = _endpoint(base_url)
        result = _run_turn(planner, session_id, endpoint_for=lambda: endpoint,
                           tools=_board_tools("board_status"))
    finally:
        fake.stop()

    assert result.stop_reason == "question" and ran == []
    rows = sessions.events(planner, session_id)
    assert [row["kind"] for row in rows] == [
        "user", "assistant", "question", "tool_call", "tool_result",
        "tool_call", "tool_result"]
    calls = [row["payload"] for row in rows if row["kind"] == "tool_call"]
    results = [row["payload"] for row in rows if row["kind"] == "tool_result"]
    assert [call["id"] for call in calls] == [result["id"] for result in results]
    assert all(result["content"] == tph_loop.NOT_RUN_AFTER_QUESTION
               for result in results)
