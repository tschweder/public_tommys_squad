# planner_panel — the control plane

The panel is the human's interface to the system. It runs no execution pipeline of its own, calls no model, and never talks to Forgejo: it reads and writes the queue in PostgreSQL with its own database role, and reaches the builder only through that database, and the Planner only through its proxy to `tph`.

What it serves:

- **The board**, rendered from the queue, with the human's three actions — release, requeue and cancel — and a Task view with the plan, every execution and every attempt, which offers a failed Task a Planner session filed **re-plan** beside requeue: one turn of that session, started with a message the system writes.
- **Builder control** per project: start, pause and stop, through control rows in PostgreSQL. A pause takes effect at the next Worker boundary and never kills a running Worker.
- **The planning view**: the panel's own chat over TPH, under `/tph/` through the panel's reverse proxy and session — sessions, the streamed conversation, the tool calls and the Tasks the session filed. Nothing starts a planning session but the human.
- **Metrics, cost, live events and the debug view**.
- **The Agent Profile editor**, which writes `profiles/*.yaml`.
- **Skill review**: suggestions and proposals with their evidence and a diff, approved, rejected with a reason, edited or retired by the human; approved Planner skills are written to a volume that TPH mounts read-only.
- **Stale documentation**: every flagged unit of an opted-in Target Project, and a Refresh action that creates a parked docs Task.

## The frontend

Everything under `public/` is the frontend: the shell, every tab above, the Task view and `api.js`, one function per route. The design follows the system's light or dark setting, with a switch in the sidebar, and renders every value from the API as text.

Authentication is one password from `.env`, exchanged at login for an `HttpOnly`, `SameSite=Strict` session cookie; state-changing requests also carry a custom header, and no credential ever travels in a URL. The panel is published on the host's loopback unless `PANEL_PUBLISH` says otherwise.

## What it no longer is

The panel used to hold a hand-written Planner — an OpenAI-compatible chat call plus a JSON extractor with fence-stripping, trailing-comma repair and bracket balancing — and a Forgejo client that created issues labelled `task` and `ready`. Both are removed with no fallback: a plan becomes parked Tasks in the queue through the Planner's MCP tools, and releasing one is a separate human action.

## Where to read more

- The rules for working in this repository: [`../AGENTS.md`](../AGENTS.md)
