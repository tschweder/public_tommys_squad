"""agentctl/tph/ — TPH, tommy's planner harness.

The service and the code this repository owns that run the Planner's
sessions: its loop, its session store, its tool calls and the stream the
panel's Planning view shows. It has no upstream and holds no repository,
checkout, Forgejo token, Docker socket or internet route — the Planner gains
facts, never capabilities.
"""
