"""planner_panel/routes/__init__.py — one module per later feature.

Each feature of the panel lands here as a module with
``register(router, deps)`` and one import line in ``register_all``.
``deps.db()`` is wired to the panel's database role.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, ContextManager

from . import (board, board_messages, builder, debug, deploy, docs, endpoints,
               events, evidence, health, home, lessons, mcp, metrics, profiles,
               project_settings, projects, release, replay, skills, task_messages, tasks,
               worker_proposals)

COMPONENT = "panel"


@dataclass
class Deps:
    """What feature modules run against. ``db()`` yields a connection
    with the panel's role."""
    db: Callable[[], ContextManager] | None = None


def register_all(router, deps: Deps) -> None:
    """A new feature adds one import line and one register call."""
    tasks.register(router, deps)    # the human's Task actions
    builder.register(router, deps)  # the control plane's panel side
    board.register(router, deps)    # the board, read from the queue
    metrics.register(router, deps)  # the metrics, read from the queue
    lessons.register(router, deps)  # the public-source pass's lessons
    events.register(router, deps)  # the live event stream
    profiles.register(router, deps)  # the profile editor
    debug.register(router, deps)  # the debug view and the sink's health
    evidence.register(router, deps)  # a Task's Evidence Packages, read
    skills.register(router, deps)  # skill review, and the Planner volume
    docs.register(router, deps)  # stale documentation, and the Refresh action
    replay.register(router, deps)  # replay runs, and the human's promotion
    endpoints.register(router, deps)  # the Settings tab
    mcp.register(router, deps)  # the MCP servers the Planner has
    release.register(router, deps)  # the Release view
    deploy.register(router, deps)  # the Deploy view: asks the host's runner, shows its record
    board_messages.register(router, deps)  # the exchange, and the reach
    projects.register(router, deps)  # new and archived projects, as files
    project_settings.register(router, deps)  # a project's settings and their proposals
    task_messages.register(router, deps)  # a Task's messages and the human's note
    worker_proposals.register(router, deps)  # the worker bundle review surface
    health.register(router, deps)  # the first-party health board
    home.register(router, deps)  # the home page: every project on one screen
