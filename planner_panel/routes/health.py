"""planner_panel/routes/health.py — the narrow first-party health board.

``GET /api/health`` is the panel's read of ``agentctl.health.board``: every
claim the four first-party services hold — its name, instance and served state —
and the names reported **not covered** (``research`` and the four third-party
services). It reads the queue and writes nothing; the services themselves claim
and beat through their own roles, never through this route.

The route needs a signed-in session like every other panel route beyond the
shell: the router enforces it, not this module. Nothing here
maps a state to a process exit code: no record states that mapping.
"""

from __future__ import annotations

from agentctl import health

from ..app import Response

COMPONENT = "panel"


def _board_handler(deps):
    def handle(request) -> Response:
        with deps.db() as connection:
            return Response.json(health.board(connection))
    return handle


def register(router, deps) -> None:
    """The Debug view's health read, from the queue's own claims."""
    router.add("GET", "/api/health", _board_handler(deps))
