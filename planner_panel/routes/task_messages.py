"""planner_panel/routes/task_messages.py — a Task's messages, and the human's note.

Agents speak through the Scheduler's message gate, and
everything that passed through it is an Agent Message owned by its Task. The
panel is where a person reads that traffic and answers it:

- ``GET /api/tasks/<id>/messages`` — the Task's Agent Messages, oldest first.
  Each says its kind (a Worker's ``note``, an ``attention_request``, the
  human's ``answer``), who it is from, whether the gate passed it on to a
  Worker, and its text. A Worker's text is a model's and is marked
  ``untrusted``; the view renders it as text and never as markup;
- ``POST /api/tasks/<id>/note`` — ``{"note"}``, the human's note for the next
  execution's Workers. It is written through ``tomsquad_task_note`` — the
  one row this surface can add, as a function only the panel's role executes —
  and it changes no Task state: requeueing stays its own press.

Nothing here decides anything. A message moves no gate, verdict, budget or
state, and neither does reading one.
"""

from __future__ import annotations

import json
import re

import psycopg

from agentctl import debuglog, queue

from ..app import Response

COMPONENT = "panel"
ACTOR = "panel"

MAX_NOTE_CHARS = 4000
HUMAN_SOURCE = "human_note"
APPLIES = ("Kept. The Workers of this Task's next execution read it first, before"
           " any note another Worker leaves — requeue the Task for it to run.")

_MESSAGES = ("SELECT id, kind, body, source_kind, reason, created_at"
             " FROM agent_messages WHERE owner_id = %s ORDER BY id LIMIT 200")
_SENDER = re.compile(r"(?:from|by) ((?:test|implementation|report|docs) Worker \d+ \([^)]*\))")


def _refusal(message: str, status: int = 400) -> Response:
    return Response.json({"ok": False, "error": message}, status)


def _message(row) -> dict:
    message_id, kind, body, source_kind, reason, created_at = row
    human = source_kind == HUMAN_SOURCE
    reason = reason or ""
    sender = _SENDER.search(reason)
    return {
        "id": message_id,
        "kind": kind,
        "sender": "the human" if human else (sender.group(1) if sender else "a Worker"),
        "text": body,
        # Whether a Worker reads it: the human's note always, a Worker's note
        # only when the gate passed it on, an attention request never.
        "delivered": human or reason.startswith("passed on"),
        "gate": "" if human else reason,
        "untrusted": not human,
        "created_at": created_at.isoformat(),
    }


def _read_handler(deps):
    def handle(request) -> Response:
        task_id = request.params["id"]
        with deps.db() as connection:
            if queue.task(connection, task_id) is None:
                return _refusal(f"Task {task_id} not found", 404)
            rows = connection.execute(_MESSAGES, (task_id,)).fetchall()
        return Response.json({"ok": True, "task": task_id,
                              "messages": [_message(row) for row in rows]})

    return handle


def _note_handler(deps):
    def handle(request) -> Response:
        task_id = request.params["id"]
        try:
            data = json.loads((request.body or b"{}").decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return _refusal("the body must be a JSON object")
        note = data.get("note") if isinstance(data, dict) else None
        note = note.strip() if isinstance(note, str) else ""
        if not note:
            return _refusal("a note has text")
        if len(note) > MAX_NOTE_CHARS:
            return _refusal(f"a note is at most {MAX_NOTE_CHARS} characters,"
                            f" got {len(note)}")
        with deps.db() as connection:
            if queue.task(connection, task_id) is None:
                return _refusal(f"Task {task_id} not found", 404)
            try:
                message = connection.execute(
                    "SELECT tomsquad_task_note(%s, %s, %s)",
                    (task_id, note, ACTOR)).fetchone()[0]
                connection.commit()
            except psycopg.Error as error:
                connection.rollback()
                return _refusal(str(error).splitlines()[0], 409)
        debuglog.emit(COMPONENT, "panel.task_note", task=task_id, message=message,
                      chars=len(note))
        return Response.json({"ok": True, "task": task_id, "message": message,
                              "applies": APPLIES}, 201)

    return handle


def register(router, deps) -> None:
    """A Task's messages, and the human's one write to them."""
    router.add("GET", "/api/tasks/<int:id>/messages", _read_handler(deps))
    router.add("POST", "/api/tasks/<int:id>/note", _note_handler(deps))
