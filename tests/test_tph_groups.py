"""tests/test_tph_groups.py — the Planner's tool groups: a small default set,
the architecture tools by the project, and the groups the owner switches on.

A Planner session offers by default the board's planning tools and the two
tools that end a turn (``reply`` and ``ask_user_question``). The architecture
tools come in a session of a project with ``architecture.enabled`` and
nowhere else; web research and the tools that propose skills, Workers and
settings are groups the owner switches on for one session. Nothing is removed
from the product: every board tool is in exactly one group, and the board's
MCP door serves every one of them as before. What a proposal may never ask for
is refused by the tool itself, whichever groups a session holds.

The first half is pure (the groups, the profile, the schemas); the second
runs a real ``agentctl.tph.server`` against a throwaway database and a scripted
model, and reads which tools a turn really offered.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentctl import board_mcp, planner_tools, profiles  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from agentctl.tph import sessions  # noqa: E402
from agentctl.tph import tools as tph_tools  # noqa: E402

from test_tph_service import (_done, _endpoint, make_project,  # noqa: E402,F401
                              planner_conn_factory, tph_servers, wait_until)

PROPOSALS = {"skill_suggestions", "propose_skill", "propose_worker", "propose_setting"}
ARCHITECTURE = {"architecture", *tph_tools.STRUCTURIZR_TOOL_NAMES}
RESEARCH = {"web_search", "web_read"}
ENDS_A_TURN = {"reply", "ask_user_question"}

COMMITTED = profiles.load_planner_profile()


def names(groups) -> set[str]:
    return {tool["function"]["name"] for tool in tph_tools.definitions(groups)}


def schema_of(groups, tool: str) -> dict:
    for entry in tph_tools.definitions(groups):
        if entry["function"]["name"] == tool:
            return entry["function"]["parameters"]
    raise AssertionError(f"{tool} is not offered")


# --- the profile ---------------------------------------------------------------


def test_the_committed_profile_offers_the_planning_tools_and_the_question_by_default():
    assert COMMITTED["tools"] == ["planner", "ask_user_question"]
    assert COMMITTED["switchable"] == ["research", "proposals"]


def test_the_default_set_holds_the_planning_tools_and_the_two_that_end_a_turn():
    offered = names(COMMITTED["tools"])
    assert ENDS_A_TURN <= offered
    assert {"create_task", "preview_task", "create_plan", "update_parked_task",
            "read_file", "project_outline", "board_status", "code_graph"} <= offered
    assert not offered & (PROPOSALS | ARCHITECTURE | RESEARCH)


def test_every_board_tool_is_in_exactly_one_group_so_nothing_is_removed():
    groups = [set(tph_tools.PLANNING_TOOLS),
              *(set(found) for found in tph_tools.GROUP_BOARD_TOOLS.values())]
    seen = [name for group in groups for name in group]
    assert sorted(seen) == sorted(planner_tools.TOOL_NAMES)
    every = names(list(profiles.PLANNER_TOOL_GROUPS))
    assert set(planner_tools.TOOL_NAMES) | RESEARCH | ARCHITECTURE | ENDS_A_TURN <= every
    # The board's own door still serves every tool it served.
    assert {tool["name"] for tool in board_mcp.definitions("planner")} \
        == set(planner_tools.TOOL_NAMES)


def test_each_group_holds_its_own_tools():
    assert names(["proposals"]) - {"reply", "read_attachment"} == PROPOSALS
    assert names(["architecture"]) - {"reply", "read_attachment"} == ARCHITECTURE
    assert names(["research"]) - {"reply", "read_attachment"} == RESEARCH


def test_the_intended_architecture_is_offered_only_with_the_architecture_group():
    for tool in ("create_task", "preview_task", "update_parked_task"):
        assert planner_tools.INTENDED not in schema_of(["planner"], tool)["properties"]
        assert planner_tools.INTENDED in schema_of(
            ["planner", "architecture"], tool)["properties"]
    entry = schema_of(["planner"], "create_plan")["properties"]["tasks"]["items"]
    assert planner_tools.INTENDED not in entry["properties"]
    entry = schema_of(["planner", "architecture"], "create_plan")["properties"]["tasks"]["items"]
    assert planner_tools.INTENDED in entry["properties"]


@pytest.mark.parametrize("profile, problem", [
    ({"tools": ["planner", "architecture"]}, "added by the session's project"),
    ({"tools": ["planner"], "switchable": ["architecture"]}, "added by the session's project"),
    ({"tools": ["planner", "research"], "switchable": ["research"]}, "in `tools` already"),
    ({"tools": ["planner"], "switchable": ["web"]}, "unknown switchable group"),
    ({"tools": ["planner"], "switchable": ["research", "research"]}, "listed twice"),
    ({"tools": ["planner", "structurizr"]}, "unknown tool group"),
])
def test_the_profile_refuses_a_group_it_may_not_name(profile, problem):
    data = {"role": "planner", "max_steps": 40, "deadline_s": 600, **profile}
    with pytest.raises(profiles.ProfileError, match=problem):
        profiles.validate_planner(data)


def test_a_profile_without_switchable_offers_no_switch():
    validated = profiles.validate_planner(
        {"role": "planner", "tools": ["planner"], "max_steps": 40, "deadline_s": 600})
    assert validated["switchable"] == []


# --- one session's groups ------------------------------------------------------


def test_a_session_holds_the_default_set_and_nothing_else_by_default():
    assert tph_tools.session_groups(COMMITTED, architecture=False) \
        == ["planner", "ask_user_question"]


def test_a_project_with_architecture_enabled_adds_the_architecture_tools():
    assert tph_tools.session_groups(COMMITTED, architecture=True) \
        == ["planner", "architecture", "ask_user_question"]


def test_the_owner_switches_on_a_group_the_profile_offers_and_no_other():
    assert tph_tools.session_groups(
        COMMITTED, architecture=False, switched=["proposals", "research"]) \
        == ["planner", "research", "proposals", "ask_user_question"]
    # An old event naming a group the profile no longer offers widens nothing.
    narrow = {"tools": ["planner", "ask_user_question"], "switchable": ["research"]}
    assert tph_tools.session_groups(
        narrow, architecture=False, switched=["proposals", "architecture"]) \
        == ["planner", "ask_user_question"]


def test_the_latest_switch_of_a_session_is_in_force():
    events = [
        {"kind": "user", "payload": {"content": "hello"}},
        {"kind": "notice", "payload": tph_tools.groups_notice(["research"], COMMITTED)},
        {"kind": "notice", "payload": {"content": "something else", "cause": "stop"}},
        {"kind": "notice", "payload": tph_tools.groups_notice(["proposals"], COMMITTED)},
    ]
    assert tph_tools.switched_of(events) == ["proposals"]
    assert tph_tools.switched_of(events[:1]) == []


def test_the_notice_tells_the_planner_which_tools_it_holds_now():
    notice = tph_tools.groups_notice(["research"], COMMITTED)
    assert notice["cause"] == tph_tools.GROUPS_CAUSE
    assert notice["groups"] == ["research"]
    assert notice["content"].startswith(
        "For this session the owner switched on: `web_search`, `web_read`.")
    # What is off is named too, so a switch off is said as plainly as one on.
    assert "These are off: `skill_suggestions`" in notice["content"]
    off = tph_tools.groups_notice([], COMMITTED)
    assert off["groups"] == []
    assert "switched on" not in off["content"]
    assert "`web_search`" in off["content"] and "`propose_setting`" in off["content"]
    # The fold reads it as one more user-role message.
    assert sessions.transcript([{"seq": 1, "kind": "notice", "payload": notice}]) \
        == [{"role": "user", "content": notice["content"]}]


# --- the service ---------------------------------------------------------------


def _session(server, slug="groups-game") -> str:
    return server.request(
        "POST", "/sessions",
        body=json.dumps({"project": slug, "title": "t"}).encode())[1]["id"]


def _offered(request) -> set[str]:
    return {tool["function"]["name"] for tool in request.get("tools") or ()}


def test_get_groups_answers_the_default_set(conn, planner_conn_factory, tph_servers):
    make_project(conn, "groups-game")
    conn.commit()
    server = tph_servers(conn_factory=planner_conn_factory, profile=COMMITTED)
    session_id = _session(server)

    status, answer = server.request("GET", f"/sessions/{session_id}/groups")

    assert status == 200
    assert answer["switchable"] == ["research", "proposals"]
    assert answer["on"] == [] and answer["architecture"] is False
    assert answer["groups"] == ["planner", "ask_user_question"]
    assert not set(answer["tools"]) & (PROPOSALS | RESEARCH | ARCHITECTURE)


def test_switching_a_group_on_is_stored_in_the_session_and_offered_next_turn(
        conn, planner_conn_factory, tph_servers):
    make_project(conn, "groups-game")
    conn.commit()
    seen: list[set] = []

    def responder(request):
        seen.append(_offered(request))
        return _done("done")

    fake = FakeModel(responder)
    endpoint = _endpoint(fake.start())
    try:
        server = tph_servers(conn_factory=planner_conn_factory, profile=COMMITTED,
                             endpoint_for=lambda: endpoint)
        session_id = _session(server)

        status, answer = server.request(
            "POST", f"/sessions/{session_id}/groups",
            body=json.dumps({"groups": ["research"]}).encode())
        assert status == 200
        assert answer["on"] == ["research"]
        assert RESEARCH <= set(answer["tools"])

        probe = planner_conn_factory()
        try:
            events = sessions.events(probe, session_id)
        finally:
            probe.close()
        assert [event["kind"] for event in events] == ["notice"]
        assert events[0]["payload"]["groups"] == ["research"]

        server.request("POST", f"/sessions/{session_id}/messages",
                       body=json.dumps({"content": "look it up"}).encode())
        wait_until(lambda: seen, what="the turn's first request")
        assert RESEARCH <= seen[0]
        assert not seen[0] & PROPOSALS

        # Switched off again: the next turn holds the default set.
        probe = planner_conn_factory()
        try:
            wait_until(lambda: sessions.events(probe, session_id)[-1]["kind"]
                       == "tool_result", what="the turn to end")
        finally:
            probe.close()
        status, answer = server.request(
            "POST", f"/sessions/{session_id}/groups",
            body=json.dumps({"groups": []}).encode())
        assert status == 200 and answer["on"] == []
        server.request("POST", f"/sessions/{session_id}/messages",
                       body=json.dumps({"content": "again"}).encode())
        wait_until(lambda: len(seen) == 2, what="the second turn's request")
        assert not seen[1] & RESEARCH
    finally:
        fake.stop()


def test_a_project_with_architecture_enabled_offers_its_tools_in_every_turn(
        conn, planner_conn_factory, tph_servers):
    make_project(conn, "groups-game")
    conn.execute("UPDATE projects SET architecture_enabled = true,"
                 " architecture_path = 'docs/architecture.dsl' WHERE slug = 'groups-game'")
    conn.commit()
    seen: list[set] = []

    def responder(request):
        seen.append(_offered(request))
        return _done("done")

    fake = FakeModel(responder)
    endpoint = _endpoint(fake.start())
    try:
        server = tph_servers(conn_factory=planner_conn_factory, profile=COMMITTED,
                             endpoint_for=lambda: endpoint)
        session_id = _session(server)
        answer = server.request("GET", f"/sessions/{session_id}/groups")[1]
        assert answer["architecture"] is True
        assert answer["groups"] == ["planner", "architecture", "ask_user_question"]

        server.request("POST", f"/sessions/{session_id}/messages",
                       body=json.dumps({"content": "plan it"}).encode())
        wait_until(lambda: seen, what="the turn's first request")
        assert ARCHITECTURE <= seen[0]
    finally:
        fake.stop()


def test_the_architecture_tools_wait_while_the_starter_pull_request_holds_the_model_back(
        conn, planner_conn_factory, tph_servers):
    """A project whose starter pull request is not merged works without the
    model, as its Tasks and the Filing Hints do: the group is not offered."""
    from agentctl import starter
    make_project(conn, "groups-game")
    project_id = conn.execute("SELECT id FROM projects WHERE slug = 'groups-game'"
                              ).fetchone()[0]
    conn.execute("UPDATE projects SET architecture_enabled = true,"
                 " architecture_path = 'docs/architecture.dsl' WHERE id = %s",
                 (project_id,))
    conn.commit()
    starter.request(conn, project_id)
    conn.commit()
    server = tph_servers(conn_factory=planner_conn_factory, profile=COMMITTED)
    session_id = _session(server)

    answer = server.request("GET", f"/sessions/{session_id}/groups")[1]

    assert answer["architecture"] is False
    assert "architecture" not in answer["groups"]
    assert not set(answer["tools"]) & ARCHITECTURE


def test_a_group_the_profile_does_not_offer_is_refused(conn, planner_conn_factory,
                                                       tph_servers):
    make_project(conn, "groups-game")
    conn.commit()
    server = tph_servers(conn_factory=planner_conn_factory, profile=COMMITTED)
    session_id = _session(server)

    for wanted in (["architecture"], ["planner"], ["nothing"], "research"):
        status, answer = server.request(
            "POST", f"/sessions/{session_id}/groups",
            body=json.dumps({"groups": wanted}).encode())
        assert status == 400, wanted

    probe = planner_conn_factory()
    try:
        assert sessions.events(probe, session_id) == []
    finally:
        probe.close()


def test_a_switch_while_a_turn_runs_is_409(conn, planner_conn_factory, tph_servers):
    make_project(conn, "groups-game")
    conn.commit()
    entered, released = threading.Event(), threading.Event()

    def responder(request):
        entered.set()
        released.wait(timeout=10)
        return _done("done")

    fake = FakeModel(responder)
    endpoint = _endpoint(fake.start())
    try:
        server = tph_servers(conn_factory=planner_conn_factory, profile=COMMITTED,
                             endpoint_for=lambda: endpoint)
        session_id = _session(server)
        server.request("POST", f"/sessions/{session_id}/messages",
                       body=json.dumps({"content": "go"}).encode())
        assert entered.wait(timeout=10)

        status, answer = server.request(
            "POST", f"/sessions/{session_id}/groups",
            body=json.dumps({"groups": ["research"]}).encode())
        assert status == 409
        assert "turn is running" in answer["error"]
    finally:
        released.set()
        probe = planner_conn_factory()
        try:
            wait_until(lambda: sessions.events(probe, session_id)[-1]["kind"]
                       == "tool_result", what="the turn to end", timeout=10)
        finally:
            probe.close()
        fake.stop()


@pytest.mark.parametrize("switched, refusal", [
    ([], "was not offered this turn"),
    (["proposals"], "owner"),
])
def test_a_proposal_that_weakens_a_gate_is_refused_with_or_without_the_group(
        conn, planner_conn_factory, tph_servers, switched, refusal):
    """Without the group the loop refuses a tool the turn did not offer; with
    it the tool's own guard rail refuses the proposal. What the Planner may
    never propose does not depend on the group."""
    make_project(conn, "groups-game")
    conn.commit()
    steps = iter([
        {"tool_calls": [{"name": "propose_setting", "arguments": {
            "project": "groups-game", "key": "gates.matrix.mode",
            "value": "advisory", "reason": "the gate keeps refusing"}}]},
        _done("done"),
    ])

    def responder(request):
        return next(steps)

    fake = FakeModel(responder)
    endpoint = _endpoint(fake.start())
    try:
        server = tph_servers(conn_factory=planner_conn_factory, profile=COMMITTED,
                             endpoint_for=lambda: endpoint)
        session_id = _session(server)
        if switched:
            assert server.request(
                "POST", f"/sessions/{session_id}/groups",
                body=json.dumps({"groups": switched}).encode())[0] == 200
        server.request("POST", f"/sessions/{session_id}/messages",
                       body=json.dumps({"content": "weaken it"}).encode())
        probe = planner_conn_factory()
        try:
            wait_until(lambda: len([e for e in sessions.events(probe, session_id)
                                    if e["kind"] == "tool_result"]) == 2,
                       what="both steps", timeout=10)
            results = [e["payload"]["content"] for e in sessions.events(probe, session_id)
                       if e["kind"] == "tool_result"]
            proposals = conn.execute("SELECT count(*) FROM setting_proposals").fetchone()[0]
        finally:
            probe.close()
        assert refusal in results[0]
        assert proposals == 0
    finally:
        fake.stop()
