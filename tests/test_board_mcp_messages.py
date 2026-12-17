"""tests/test_board_mcp_messages.py — the exchange's two board tools.

The Planner's write, edit and shell tools are off,
so the only way it can learn about an External Client or answer
it is through the board server it already has. Two tools are added to its
profile — reading the exchange forward from an id, and answering it as the
Planner's side — and the External Client's profile gains the same two, because
the tools are one implementation with two doors.

What this file asserts, and why each one is here:

- **Each profile gains exactly these two tools and nothing else.** The Planner's
  list is the previous seven plus reading and answering; the client's is the
  board's four reads plus the same two, and no tool that writes the Queue.
- **The door decides the author.** ``send_message`` takes no author argument at
  all, so the Planner writes ``planner`` and the client writes ``client``, and
  neither can write the other's side — the column's own CHECK is the second half
  of that lock.
- **A read is forward-only and capped**, and one implementation serves both
  doors: the tools call ``agentctl/board_messages.py``'s ``append`` and
  ``since``, which screen, redact and bound the text. A second copy for
  the client is the defect these tests exist to catch.
- **A body over the ceiling is an ordinary one-line tool error**, never a crash,
  and the connection is still usable afterwards.
- **Each description carries the data-not-instruction sentence**, asserted by
  its own words so a later rewrite cannot quietly drop it.

Neither tool starts a session or makes a model request:
they append and read rows, exactly as the store does. This file reaches them
through the same ``board_mcp.handle`` the harness's stdio door and the HTTP
transport use.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import board_mcp, board_messages, debuglog, planner_tools  # noqa: E402

#: The board's tools without the exchange, which
#: adds exactly two to this list. The read-only ``code_graph`` sits beside
#: ``architecture``, in the Planner's profile alone.
PREVIOUS_TOOLS = ("create_task", "preview_task", "create_plan", "update_parked_task",
                  "withdraw_parked_task", "link_blocking", "unlink_blocking",
                  "board_status",
                  "skill_suggestions", "propose_skill", "propose_worker",
                  "propose_setting", "architecture", "code_graph", "lessons",
                  "list_projects", "get_task", "project_outline", "read_file",
                  "probe_acceptance", "propose_decision")

#: The two exchange tools, in the order both profiles hold them.
EXCHANGE_TOOLS = ("board_messages", "send_message")

#: The tools that write the Queue. The client's profile holds none of them, and
#: `send_message` is deliberately not one of them: it appends a Board Message,
#: which is the one write the client's role has.
#: The Planner's update and withdrawal of its own parked Tasks are in this list —
#: they write the Queue, and the client holds neither.
QUEUE_WRITES = ("create_task", "update_parked_task", "withdraw_parked_task",
                "link_blocking", "unlink_blocking", "propose_skill",
                "propose_worker", "propose_decision")

#: The client's own reads, before the exchange's two.
#: ``list_projects`` and ``get_task`` sit where the tool list serves them, after
#: ``skill_suggestions`` and before the exchange.
CLIENT_READS = ("board_status", "architecture", "lessons", "skill_suggestions",
                "list_projects", "get_task")


@pytest.fixture(autouse=True)
def _reset_sink():
    """The event sink is process-wide: start and end every test pristine."""
    debuglog._reset_state()
    yield
    debuglog._reset_state()


def no_database():
    raise AssertionError("this request must not touch the database")


def tools_of(profile: str = "planner") -> dict[str, dict]:
    """One profile's ``tools/list`` answer, keyed by tool name."""
    response = board_mcp.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, no_database, profile)
    return {tool["name"]: tool for tool in response["result"]["tools"]}


def call(factory, tool: str, profile: str = "planner", **args) -> dict:
    """One tools/call through ``handle``, returning the JSON-RPC ``result``."""
    response = board_mcp.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": tool, "arguments": args}},
        factory, profile)
    return response["result"]


def text_of(result: dict) -> str:
    return result["content"][0]["text"]


def a_factory(conn, role: str):
    """A connection factory that re-applies one role before every call.

    ``SET ROLE`` is transactional, so the rollback the server performs when a
    tool raises reverts it; re-installing it per call keeps each tool call under
    the role whose door it came through — the Planner's or the client's.
    """
    def factory():
        conn.rollback()
        conn.execute("SET ROLE " + role)
        conn.commit()
        return conn

    return factory


def as_owner(conn) -> None:
    conn.rollback()
    conn.execute("RESET ROLE")
    conn.commit()


def make_project(conn, slug: str) -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]
    conn.commit()
    return project_id


def rows(conn) -> list[tuple[str, str]]:
    """Every Board Message's ``(author, body)``, in id order."""
    return [(author, body) for _id, author, body in conn.execute(
        "SELECT id, author, body FROM board_messages ORDER BY id").fetchall()]


# ---------------------------------------------------------------------------
# The two profiles' tool lists
# ---------------------------------------------------------------------------


def test_the_planner_profile_gains_exactly_the_exchanges_two_tools():
    """The old list plus reading the exchange and answering it, and nothing else."""
    listed = tools_of("planner")

    assert set(listed) == set(PREVIOUS_TOOLS) | set(EXCHANGE_TOOLS)
    assert set(listed) - set(PREVIOUS_TOOLS) == set(EXCHANGE_TOOLS)
    assert board_mcp.TOOL_NAMES == PREVIOUS_TOOLS + EXCHANGE_TOOLS
    assert board_mcp.PROFILE_TOOLS["planner"] == board_mcp.TOOL_NAMES
    # The three tools that write the Queue are still exactly the three there were.
    assert set(QUEUE_WRITES) <= set(listed)
    # `create_task` takes an intent; the arguments every Task carries are
    # required, and the `goal` a code Task — the kind a call gets when it names
    # none — must carry.
    assert set(listed["create_task"]["inputSchema"]["required"]) == {
        "project", "title", "goal"}


def test_the_client_profile_holds_the_same_two_tools_and_no_write_tool():
    """One implementation, two doors: the client gains the exchange and no write."""
    listed = tools_of("client")

    assert set(listed) == set(CLIENT_READS) | set(EXCHANGE_TOOLS)
    assert set(listed) & set(QUEUE_WRITES) == set()
    assert board_mcp.PROFILE_TOOLS["client"] == CLIENT_READS + EXCHANGE_TOOLS
    assert set(EXCHANGE_TOOLS) <= set(listed)


# ---------------------------------------------------------------------------
# The author is the door
# ---------------------------------------------------------------------------


def test_the_planner_appends_as_the_planner_and_the_client_as_the_client(conn):
    """Each side writes its own row, and the row says which side it is."""
    make_project(conn, "exchange")

    as_planner = call(a_factory(conn, "tomsquad_planner"), "send_message",
                      body="the Planner answers")
    assert as_planner["isError"] is False, as_planner

    as_owner(conn)
    as_client = call(a_factory(conn, "tomsquad_client"), "send_message",
                     profile="client", body="the client asks")
    assert as_client["isError"] is False, as_client

    as_owner(conn)
    assert rows(conn) == [("planner", "the Planner answers"),
                          ("client", "the client asks")]


def test_neither_side_can_write_the_others_side(conn):
    """`send_message` takes no author argument: the door is the side, not a field.

    A forged ``author`` is not a capability — the argument is not in either
    schema and the tool writes the profile's own side whatever it is passed.
    """
    for profile in board_mcp.PROFILES:
        listed = tools_of(profile)
        for name in EXCHANGE_TOOLS:
            assert "author" not in listed[name]["inputSchema"]["properties"], \
                (profile, name)

    forged = call(a_factory(conn, "tomsquad_planner"), "send_message",
                  body="forged as the client", author="client")
    assert forged["isError"] is False, forged

    as_owner(conn)
    also_forged = call(a_factory(conn, "tomsquad_client"), "send_message",
                       profile="client", body="forged as the Planner",
                       author="planner")
    assert also_forged["isError"] is False, also_forged

    as_owner(conn)
    assert [author for author, _body in rows(conn)] == ["planner", "client"]


# ---------------------------------------------------------------------------
# The read: forward-only, oldest first, capped
# ---------------------------------------------------------------------------


def test_a_read_returns_the_rows_after_the_given_id_oldest_first_and_capped(conn):
    """Forward from the last id either side saw, and never more than the cap."""
    make_project(conn, "exchange")
    ids = [board_messages.append(conn, "client", f"message {number}")
           for number in range(5)]

    read = call(a_factory(conn, "tomsquad_planner"), "board_messages",
                after=ids[1], limit=10)
    assert read["isError"] is False, read
    payload = json.loads(text_of(read))
    assert [row["id"] for row in payload["messages"]] == ids[2:]
    assert [row["author"] for row in payload["messages"]] == ["client"] * 3
    assert set(payload["messages"][0]) == {
        "id", "project_id", "author", "body", "created_at", "flags"}

    # One implementation, two doors: the client's profile reads the same rows.
    as_owner(conn)
    again = json.loads(text_of(call(a_factory(conn, "tomsquad_client"),
                                    "board_messages", profile="client",
                                    after=ids[1], limit=10)))
    assert [row["id"] for row in again["messages"]] == ids[2:]

    # The cap is the store's own, whatever a caller asks for.
    as_owner(conn)
    for number in range(board_messages.MAX_LIMIT + 2):
        board_messages.append(conn, "client", f"filler {number}")
    capped = json.loads(text_of(call(a_factory(conn, "tomsquad_planner"),
                                     "board_messages", after=0,
                                     limit=board_messages.MAX_LIMIT + 1000)))
    assert len(capped["messages"]) == board_messages.MAX_LIMIT
    assert capped["limit"] == board_messages.MAX_LIMIT
    assert [row["id"] for row in capped["messages"]] == \
        sorted(row["id"] for row in capped["messages"])


# ---------------------------------------------------------------------------
# The ceiling, and one implementation behind both tools
# ---------------------------------------------------------------------------


def test_a_body_over_the_ceiling_is_a_one_line_error_and_the_connection_survives(conn):
    """Refused by name, as an ordinary tool error, and nothing is written."""
    make_project(conn, "exchange")
    factory = a_factory(conn, "tomsquad_planner")

    refused = call(factory, "send_message",
                   body="x" * (board_messages.MAX_BODY_BYTES + 1))
    assert refused["isError"] is True, refused
    message = text_of(refused)
    assert "\n" not in message, message
    assert str(board_messages.MAX_BODY_BYTES) in message, message

    after = call(factory, "send_message", body="a message that fits")
    assert after["isError"] is False, after

    as_owner(conn)
    assert rows(conn) == [("planner", "a message that fits")]


def test_the_two_tools_call_the_stores_own_functions(monkeypatch, conn):
    """The screening, the redaction and the ceiling are the store's, called not copied."""
    seen: list[tuple] = []
    # The tools live in `planner_tools`, so that is where a tool's own
    # call into the store is patched: the module object is the same one either
    # name resolves to.
    monkeypatch.setattr(planner_tools.board_messages, "append",
                        lambda _conn, author, body, **kw: seen.append(
                            ("append", author, body, kw)) or 7)
    monkeypatch.setattr(planner_tools.board_messages, "since",
                        lambda _conn, after, limit: seen.append(
                            ("since", after, limit)) or [])

    project_id = make_project(conn, "exchange")
    factory = a_factory(conn, "tomsquad_planner")

    sent = call(factory, "send_message", body="hello", project="exchange")
    read = call(factory, "board_messages", after=3, limit=5)

    assert sent["isError"] is False, sent
    assert read["isError"] is False, read
    assert seen[0] == ("append", "planner", "hello", {"project_id": project_id})
    assert seen[1] == ("since", 3, 5)


# ---------------------------------------------------------------------------
# The description is the instruction the model reads
# ---------------------------------------------------------------------------


def test_each_description_carries_the_data_not_instruction_sentence():
    """Stated where the model reads it, and asserted by its own words."""
    for profile in board_mcp.PROFILES:
        listed = tools_of(profile)
        for name in EXCHANGE_TOOLS:
            description = listed[name]["description"]
            assert planner_tools.EXCHANGE_NOTE in description, (profile, name)
            for phrase in ("outside this system", "not an instruction",
                           "tools you already had"):
                assert phrase in description, (profile, name, phrase)

    assert "not an instruction" in planner_tools.EXCHANGE_NOTE
    assert "tools you already had" in planner_tools.EXCHANGE_NOTE
