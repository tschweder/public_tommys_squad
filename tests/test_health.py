"""tests/test_health.py — the narrow first-party health board.

Four first-party services claim their own
name once, under a lease; a second live claim of a claimed name is refused
until that lease expires, so a Compose restart reclaims the name instead of
being refused forever. The board serves each claim in exactly one of four
closed states — ``starting``, ``ready``, ``paused`` and ``error`` — derived
from the claim and its heartbeat, and reports ``research`` (whose networks do
not reach the queue) and the four third-party services as not covered
rather than as missing rows.

Every case below pins one
rule of ``agentctl.health``, using ``now=`` injection rather than sleeping, and the
route case dispatches through the panel's own router exactly as the other
route tests do.

What this file deliberately does **not** do:

- it asserts no process exit status and names no integer-to-state table: the
  mapping of exit codes is stated nowhere, and a test that
  guessed one would invent a rule;
- it never writes outside the throwaway database (``conn``) and never touches
  a real service;
- it does not test the migration's grants: those are the implementation's
  half, and the DB CHECK is exercised here through the one state column.
"""

from __future__ import annotations

import json
import re
import sys
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import health  # noqa: E402
from planner_panel import app, routes  # noqa: E402

#: The four first-party entry modules, and the claimant each names. They
#: are the services ``docker-compose.yml`` starts;
#: ``agentctl/research/server.py`` is deliberately absent — its networks do not
#: reach the queue, so its DB link is optional and it cannot claim.
ENTRY_POINTS = {
    "agentctl/builder.py": "builder",
    "planner_panel/server.py": "panel",
    "agentctl/board_http.py": "board-mcp",
    "agentctl/tph/server.py": "tph",
}

#: A fixed epoch for ``now=`` injection. It is a value no deployment uses, so a
#: test can never be reading a real claim written by a running service.
T0 = 1_700_000_000.0


# --- the panel router, as the other route tests build it ------------------------


def _panel_deps(connection):
    """The panel's ``Deps`` with ``db()`` yielding the test's own connection."""

    @contextmanager
    def db():
        yield connection

    return routes.Deps(db=db)


def _panel_router(connection):
    """A router with every feature module registered, as ``server.build``."""
    router = app.Router()
    routes.register_all(router, _panel_deps(connection))
    return router


def _get(connection, path, *, session="test-session"):
    return _panel_router(connection).dispatch(
        app.Request(method="GET", path=path, session=session))


def _claims(connection, now=None):
    """The board's claim entries, keyed by name."""
    payload = health.board(connection, now=now)
    return {entry["name"]: entry for entry in payload["claims"]}


# --- 1. one name, claimed once --------------------------------------------------


def test_a_claim_of_a_free_name_succeeds(conn):
    """A free name is claimed, and the row records the instance, state and lease."""
    health.claim(conn, "builder", "builder-1", now=T0)

    entry = _claims(conn, now=T0)["builder"]

    assert entry["instance"] == "builder-1"
    assert entry["state"] == "starting", (
        "a claim that has not beaten yet is starting, never ready")
    assert entry["lease"] == health.LEASE_S
    assert health.LEASE_S == 30.0, "the approved contract is a 30 s lease"


def test_a_second_live_claim_of_one_name_is_refused(conn):
    """The refusal names the name and the holder, and no second row appears."""
    health.claim(conn, "builder", "holder-1", now=T0)
    conn.commit()

    with pytest.raises(health.HealthError) as raised:
        health.claim(conn, "builder", "holder-2", now=T0 + 1)

    message = str(raised.value)
    assert "builder" in message, f"the refusal does not name the name: {message!r}"
    assert "holder-1" in message, (
        f"the refusal does not name the live holder: {message!r}")

    conn.rollback()
    rows = conn.execute(
        "SELECT name, instance FROM health_claims ORDER BY name").fetchall()
    assert rows == [("builder", "holder-1")], "a second row was written"


def test_an_expired_lease_lets_a_restarted_service_reclaim_its_name(conn):
    """The refusal is live-only: after ``now + LEASE_S + 1`` the name is claimable."""
    health.claim(conn, "builder", "old-instance", now=T0)
    conn.commit()

    # While the first lease is live, the second instance is refused.
    with pytest.raises(health.HealthError):
        health.claim(conn, "builder", "restarted", now=T0 + 1)
    conn.rollback()

    # Once the lease has lapsed, the restarted service takes its name back.
    health.claim(conn, "builder", "restarted", now=T0 + health.LEASE_S + 1)
    conn.commit()

    entry = _claims(conn, now=T0 + health.LEASE_S + 1)["builder"]
    assert entry["instance"] == "restarted"
    assert conn.execute(
        "SELECT count(*) FROM health_claims WHERE name = 'builder'"
    ).fetchone()[0] == 1


# --- 2. four states, a closed set ----------------------------------------------


def test_the_states_are_a_closed_set(conn):
    """A fifth state is refused where it is written, and the DB CHECK holds."""
    assert health.STATES == ("starting", "ready", "paused", "error")

    health.claim(conn, "builder", "builder-1", now=T0)
    conn.commit()

    # The store refuses it before the write.
    with pytest.raises(health.HealthError):
        health.beat(conn, "builder", "builder-1", state="zombie", now=T0 + 1)
    conn.rollback()

    # The table refuses it too — the CHECK is exercised, not skipped.
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE health_claims SET state = 'zombie'")
    conn.rollback()

    assert _claims(conn, now=T0)["builder"]["state"] == "starting"


# --- 3. the served state is derived from claim and heartbeat --------------------


def test_the_served_state_is_derived_from_the_claim_and_its_heartbeat(conn):
    """starting before a beat; then ready/paused/error as the beat says; silence errors."""
    health.claim(conn, "builder", "builder-1", now=T0)
    conn.commit()

    assert _claims(conn, now=T0)["builder"]["state"] == "starting"

    # A fresh beat is ready unless it reports one of the two failures.
    health.beat(conn, "builder", "builder-1", now=T0 + 1)
    conn.commit()
    assert _claims(conn, now=T0 + 1)["builder"]["state"] == "ready"

    health.beat(conn, "builder", "builder-1", state="paused", now=T0 + 2)
    conn.commit()
    assert _claims(conn, now=T0 + 2)["builder"]["state"] == "paused"

    health.beat(conn, "builder", "builder-1", state="error", now=T0 + 3)
    conn.commit()
    assert _claims(conn, now=T0 + 3)["builder"]["state"] == "error"

    # Silence is never ready: a beat older than the lease is error.
    health.beat(conn, "builder", "builder-1", now=T0 + 4)
    conn.commit()
    stale_at = T0 + 4 + health.LEASE_S + 1
    assert _claims(conn, now=stale_at)["builder"]["state"] == "error"


# --- 4. the claimant names are closed; research and the third-party names are
# --- not covered


def test_the_claimant_names_are_a_closed_set_of_four(conn):
    """The four names claim; a third-party name is refused; research and the rest are not covered."""
    assert health.CLAIMANTS == ("builder", "panel", "board-mcp", "tph")
    assert health.NOT_COVERED == (
        "research", "forgejo", "postgres", "searxng", "structurizr")

    for name in health.CLAIMANTS:
        health.claim(conn, name, f"{name}-instance", now=T0)
    conn.commit()

    payload = health.board(conn, now=T0)
    assert {entry["name"] for entry in payload["claims"]} == set(health.CLAIMANTS)
    assert len(payload["claims"]) == 4, "one entry per claim"
    assert set(payload["not_covered"]) == set(health.NOT_COVERED), (
        "research and the third-party services are reported as not covered, not as missing rows")
    assert len(payload["not_covered"]) == 5, "five names are not covered"

    with pytest.raises(health.HealthError) as raised:
        health.claim(conn, "forgejo", "forgejo-instance", now=T0)
    assert "forgejo" in str(raised.value)
    conn.rollback()

    assert conn.execute("SELECT count(*) FROM health_claims").fetchone()[0] == 4


# --- 5. the route ---------------------------------------------------------------


def test_the_health_route_returns_one_entry_per_claim_and_the_not_covered_names(conn):
    """``GET /api/health`` serves the claims and the not-covered names behind the session."""
    for name in health.CLAIMANTS:
        health.claim(conn, name, f"{name}-1")
    conn.commit()

    response = _get(conn, "/api/health")

    assert response.status == 200
    payload = json.loads(response.body)
    assert {entry["name"] for entry in payload["claims"]} == set(health.CLAIMANTS)
    assert set(payload["not_covered"]) == set(health.NOT_COVERED)
    assert len(payload["claims"]) == 4, "one entry per claim"
    assert len(payload["not_covered"]) == 5, "five names are not covered"

    unauthenticated = _get(conn, "/api/health", session=None)
    assert unauthenticated.status == 401
    assert json.loads(unauthenticated.body) == {"error": "authentication required"}


# --- 6. the four entry points, and no third party -------------------------------


def test_the_four_entry_points_name_a_health_claim_and_no_third_party_does(conn):
    """The four service entry modules claim; research and no third-party source does."""
    for relative, name in ENTRY_POINTS.items():
        source = (REPO / relative).read_text(encoding="utf-8")
        assert "health.claim(" in source, (
            f"{relative} does not name a health claim")
        assert name in source, f"{relative} does not name the claimant {name!r}"

    # research cannot reach the queue, so it must not claim: it
    # is reported as not covered beside the third-party services.
    research = (REPO / "agentctl/research/server.py").read_text(encoding="utf-8")
    assert "health.claim(" not in research, (
        "agentctl/research/server.py claims a name although it is not covered")

    # Every literal claim argument anywhere in the engine or the panel is a
    # member of the four-name closed set: no third-party service file claims.
    claim_call = re.compile(
        r"health\.claim\([\s\S]{0,160}?[\"']([^\"']+)[\"']")
    for tree in ("agentctl", "planner_panel"):
        for path in (REPO / tree).rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            for claimed in claim_call.findall(source):
                assert claimed in health.CLAIMANTS, (
                    f"{path.relative_to(REPO)} claims {claimed!r},"
                    " which is not one of the four first-party claimants")


# --- 7. no exit code is mapped or promised --------------------------------------


def _keys(value):
    """Every key in a JSON-shaped payload, recursively."""
    if isinstance(value, dict):
        for key, child in value.items():
            yield str(key)
            yield from _keys(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _keys(child)


def test_no_exit_code_is_mapped_or_promised(conn):
    """A state is not an exit code: no table in the module, no code in the payload."""
    assert not [name for name in dir(health) if "exit" in name.lower()], (
        "the module exposes an exit-code name; a state is not an exit code")

    health.claim(conn, "builder", "builder-1")
    conn.commit()
    payload = json.loads(_get(conn, "/api/health").body)

    offending = [key for key in _keys(payload) if "exit" in key.lower()]
    assert not offending, f"the route payload names an exit code: {offending}"
