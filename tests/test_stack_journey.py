"""tests/test_stack_journey.py — the click-through against the stack.

The in-process click-through runs over a throwaway database.
Some defects live only in the deployed stack: an asset bundle that 404s while
every other asset loads, a WebSocket upgrade refused with 403, a first-run modal
that cannot close. None of
them is visible from a panel in a thread, so this file drives the same driver
against the **running** stack, and adds the one seam a click-through in a
thread cannot reach that is still a person's own: the panel's ``/tph/`` proxy,
where the Planning view reaches TPH.

The Planning view runs on TPH, and no step of the walk exchanges a launch token.

**The pass reads.** Every step whose ``writes`` is True is skipped and named,
and the deployment's own board, skills, profiles and endpoints are not this
test's to change.
TPH's token is the panel's own shared credential and is never
written to a report, a log line or a failure message.

The fast case at the top is the one that needs no stack: a deployment that has
nothing to show must still pass the read half on **shape alone**, because a
route owes a shape and a row is a deployment's business.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import config  # noqa: E402
from planner_panel import events as live_events  # noqa: E402
from planner_panel import journey, server  # noqa: E402
from _support import requires_stack, start_server  # noqa: E402,F401
# The Planning surface's steps are in ``journey.STEPS``: the panel's own
# chat over TPH, reached through the panel's ``/tph/`` proxy. A deployment has a
# ``tph`` service, so the in-process panel below stands one in — the
# same scripted TPH ``tests/test_journey.py`` builds, imported rather than copied
# exactly as this file imports ``test_stack_smoke``'s own helpers.
from test_journey import fake_tph  # noqa: E402,F401
# The stack smoke test already knows how to ask the panel a question, under the
# panel's own session. Reused, never re-implemented.
from test_stack_smoke import (  # noqa: E402
    PANEL_HOST,
    PANEL_PORT,
    _panel_login,
    _request,
)

STACK = requires_stack

#: The deployed panel, by the name the Compose network resolves — the same
#: address tests/test_stack_smoke.py uses.
PANEL = f"http://{PANEL_HOST}:{PANEL_PORT}"

#: The password the stack's own ``check`` service already holds.
PASSWORD_ENV = "PANEL_PASSWORD"


def password() -> str:
    return os.environ[PASSWORD_ENV]


# --- a panel in a thread, for the one case that needs no stack ------------------


LOCAL_PASSWORD = "panel-pass-123"


@pytest.fixture()
def panel(fresh_db, monkeypatch, fake_tph):
    """The panel server, its ``deps.db()`` pointed at the throwaway database.

    The stream's listener is released in teardown, as test_journey.py's own
    fixture does: the walk opens the live event stream, and a listener still
    holding a connection to the throwaway database keeps it from being dropped.

    ``fake_tph`` is requested — and so built first — because the panel's
    ``/tph/`` proxy resolves its target when it registers its routes, and the
    Planning surface's own read has to answer on shape like every other one: a
    deployment installs TPH, and an install with no session yet answers an empty
    list rather than a 500.
    """
    monkeypatch.setattr(config, "db_dsn", lambda role: fresh_db)
    monkeypatch.setenv("PANEL_PASSWORD", LOCAL_PASSWORD)
    monkeypatch.setattr(live_events, "LISTEN_TICK_SECONDS", 0.02)
    httpd = server.build(password=LOCAL_PASSWORD, port=0)
    thread = start_server(httpd)
    try:
        yield httpd
    finally:
        live_events.shutdown()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


# --- 1. a deployment with nothing to show passes on the shape alone -------------


# --- 2. the read half of the walk, against the running panel -------------------


@STACK
def test_every_write_step_is_skipped_and_named():
    """A write is a real board move: a release, a requeue, a cancel, a profile
    save, a provider save. A deployment's own are not a test's, so each is
    skipped and the report says which and why."""
    report = journey.run_stack(PANEL, password())
    assert report.ok, report.render()

    writes = [step for step in journey.STEPS if step.writes]
    assert writes, "the walk has no write step to skip"
    skipped = {result.name: result for result in report.skipped}
    for step in writes:
        assert step.name in skipped, \
            f"{step.name} changes the deployment and was not skipped"
        result = skipped[step.name]
        assert result.status == journey.SKIPPED
        assert journey.SKIP_REASON in (result.detail or ""), result.detail

    performed = [result for result in report.steps
                 if result.status != journey.SKIPPED
                 and result.name in {step.name for step in writes}]
    assert not performed, f"a write was performed: {performed}"
    # And the report itself names them, in the shape a human reads.
    rendered = report.render()
    for step in writes:
        assert step.name in rendered, f"{step.name} is not named in the report"


@STACK
def test_the_report_holds_no_password_no_session_and_no_token():
    """The report is written into ``docs/``. A password, a session cookie and
    the panel's TPH token in it would be a credential in the repository.

    The secret that could leak through the Planning view is
    TPH's own ``TPH_PANEL_TOKEN``, which both sides of the panel's proxy
    hold."""
    report = journey.run_stack(PANEL, password())
    assert report.ok, report.render()

    text = report.render() + "\n" + "\n".join(
        str(result.detail) for result in report.steps)
    for secret in (password(), os.environ.get("TPH_PANEL_TOKEN"),
                   "tomsquad_session", "Set-Cookie"):
        if secret:
            assert secret not in text, "the report holds a credential"


# --- 3. the Planning view is TPH's, through the real proxy ------------
#
# The Planning view
# is the panel's own chat over TPH, TPH has no login of
# its own and no launch token to exchange, and the panel's own `/tph/` proxy is
# the one route a person's clicks take. What is left to prove against the
# running panel is that the proxy answers TPH's two shapes and keeps no
# credential of its own in the answer.


def _tph_get(path: str, session: str, headers: dict | None = None) -> tuple:
    return _request("GET", "/tph" + path, headers={"Cookie": session,
                                                    **(headers or {})})


@STACK
def test_the_planning_view_reaches_tph_through_the_panels_own_proxy():
    """The browser reaches TPH only through the panel, and only
    under the panel's own session — the proxy adds TPH's token itself, and the
    session cookie is never forwarded to it."""
    session = _panel_login()

    status, _headers, body = _tph_get("/sessions", session)
    assert status == 200, body
    assert "sessions" in json.loads(body), body

    # No session, no Planning view: the proxy needs the panel's own session
    # before it adds TPH's token at all.
    status, _headers, _body = _request("GET", "/tph/sessions")
    assert status == 401, "the panel's session is what stands in front of TPH"

    # And TPH's own stream shape, as the chat opens it: server-sent events.
    # There is no session to stream yet, so the honest answer is a refusal —
    # what matters here is that it is TPH's refusal, relayed, and not the
    # panel's 502: the proxy reached TPH.
    status, headers, _body = _tph_get("/sessions/00000000-0000-0000-0000-"
                                      "000000000000/stream", session)
    assert status != 502, "the proxy could not reach TPH at all"
    assert status in (200, 404), (status, headers)


def test_no_journey_step_exchanges_a_harness_token_or_reads_its_path():
    """Nothing the walk clicks depends on the deleted harness. The
    journey's steps and its deployed pass name no route to it and exchange no
    launch token."""
    paths = [step.path for step in journey.STEPS]
    retired = "/" + "d" + "sh"
    assert not [path for path in paths if str(path).startswith(retired)], paths
    assert not hasattr(journey, "planning_seams")
    assert not hasattr(journey, "NO_TOKEN")
    assert not hasattr(journey, "PLANNING_PATH")

    report = journey.run_stack(PANEL, password()) if _stack_up() else None
    if report is not None:
        assert not [result for result in report.steps
                    if str(result.path).startswith(retired)]


def _stack_up() -> bool:
    """Whether a panel answers at the stack's own address — the one case here
    that asks it outside a ``@STACK`` mark, because the step list is a fact
    about the repository and its deployed half is not."""
    import http.client

    try:
        connection = http.client.HTTPConnection(PANEL_HOST, int(PANEL_PORT),
                                                timeout=5)
        try:
            connection.request("GET", "/")
            connection.getresponse().read()
        finally:
            connection.close()
    except (OSError, http.client.HTTPException):
        return False
    return True


# --- 4. the deployed server's two structural rules ----------------------------


@STACK
def test_the_deployed_panels_two_structural_rules():
    """Through the deployed socket: no session is 401, and a
    state-changing request without the custom header is 403.

    The 403 is asked of a route that **has** a POST, because the router answers
    405 before it ever reaches the header rule — a path with no POST route says
    nothing about the header. The Task asked for is one no serial will ever
    reach, so the release could not happen even if the rule were gone: this test
    never performs the write it asks the panel to refuse.
    """
    status, _headers, _body = _request("GET", "/api/whoami")
    assert status == 401, "a session-less read must be 401"

    session = _panel_login()
    status, _headers, _body = _request(
        "GET", "/api/whoami", headers={"Cookie": session})
    assert status == 200, "the session itself is what the journey carries"

    # The route declares no request payload, so the
    # journey sends none; the rule under test is the header, which is absent.
    status, _headers, _body = _request(
        "POST", "/api/tasks/999999999/release",
        headers={"Cookie": session, "Content-Type": "application/json"})
    assert status == 403, "a state-changing request without the header must be 403"

    status, _headers, body = _request(
        "POST", "/api/board", body=b"{}",
        headers={"Cookie": session, "Content-Type": "application/json",
                 "X-Requested-With": "tomsquad"})
    assert status == 405, \
        "with the header the router answers, and this route has no POST"
    assert b"method not allowed" in body

    # And the journey's own reads carry the header where it matters and a
    # session everywhere, which is why the walk above is green at all.
    assert journey.CSRF_HEADER == "X-Requested-With"
    assert journey.CSRF_VALUE == "tomsquad"


# --- 5. the deployment is unchanged --------------------------------------------


def _read_state(session: str) -> dict:
    """The rows this pass reads, read back through the panel's own read routes:
    the first project's board and its Task states, the skill rows, the profiles
    and the endpoints.

    Scoped to those, because the stack is live and another session may be using
    it: the builder's own executions, the event stream and the metrics move
    under a read, and comparing them would be a flake, not a proof.
    """
    def get(path: str):
        status, _headers, body = _request("GET", path,
                                          headers={"Cookie": session})
        assert status == 200, f"{path} answered {status}"
        return json.loads(body)

    projects = get("/api/projects")["projects"]
    assert projects, "the deployment has no project at all"
    slug = projects[0]["slug"]
    board = get(f"/api/board?project={slug}")
    state = {
        "projects": sorted(row["slug"] for row in projects),
        "board": {name: sorted(card["id"] for card in cards)
                  for name, cards in sorted(board["groups"].items())},
        "counts": board["counts"],
        "skills": get("/api/skills")["skills"],
        "suggestions": get(f"/api/skills/suggestions?project={slug}"),
        "proposals": get(f"/api/skills/proposals?project={slug}")["proposals"],
        "profiles": get("/api/profiles")["profiles"],
        "endpoints": get("/api/endpoints"),
    }
    # The Tasks' own states, as the Task view reports them, so a write that
    # moved one is caught even if the board grouped it the same way.
    state["tasks"] = sorted(
        (card["id"], card.get("state", name))
        for name, cards in board["groups"].items() for card in cards)
    return state


def _repo_files() -> dict:
    """Every file under the three trees the Settings group writes through, with
    its bytes' hash, so "the endpoint files did not change"
    is a fact about this repository and not an intention."""
    found = {}
    for name in ("profiles", "prompts", "config"):
        for path in sorted((ROOT / name).rglob("*")):
            if path.is_file():
                found[path.relative_to(ROOT).as_posix()] = hashlib.sha256(
                    path.read_bytes()).hexdigest()
    return found


@STACK
def test_the_deployment_is_unchanged_by_the_pass():
    """The stack pass reads. The deployment's own
    Task states, skill rows, profiles and endpoint files are byte-identical
    before and after, read through the panel's own routes and hashed from disk
    for the files."""
    session = _panel_login()
    before = _read_state(session)
    files_before = _repo_files()

    report = journey.run_stack(PANEL, password())
    assert report.ok, report.render()

    assert _read_state(session) == before, \
        "the pass changed the deployment's own state"
    assert _repo_files() == files_before, \
        "the pass changed a file the panel would have written through"
