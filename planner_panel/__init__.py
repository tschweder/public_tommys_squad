"""planner_panel — the panel: the human's control plane.

It renders the board from the queue, takes the human's actions —
release, requeue and cancel — controls the builder, and hosts the planning view
and the debug, metrics and profile surfaces. It runs no execution
pipeline of its own: the Stage model in ``agentctl`` is the sole engine.

The planning view is the panel's own chat over TPH, which the panel reaches
through its reverse proxy; the Planner reaches the board through its own
board tools, never through the panel.
"""
