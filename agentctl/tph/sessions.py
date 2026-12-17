"""agentctl/tph/sessions.py — the Planner's session store.

A Planner session is a
``planner_sessions`` row and an ordered, **append-only** list of
``planner_events`` rows: every user message, assistant message, tool call,
tool result, question, answer, notice, compaction and attachment is one
event. The state the loop and the panel need — the message list a model
request carries — is a projection folded from the events
(:func:`transcript`), never a mutable row (an idea ported from DeepSeek
Harness's event-sourced sessions, credited in ``THIRD_PARTY_NOTICES.md``;
nothing of DeepSeek Harness is installed here).

The Planner's role may insert and read both tables and may never update an
event or delete either table's rows; the two tables and
their grants are ``agentctl/migrations/0028_planner_sessions.sql``.

**Event payloads, the shape :func:`transcript` folds:**

- ``user``, ``notice``, ``attachment``, ``error`` — ``{"content": str}``: one
  user-role message. A notice TPH writes for its own reason also carries
  ``"cause"`` (``agentctl/tph/loop.py``), which the fold does not read.
- ``assistant`` — ``{"content": str | None}``: starts a new assistant turn
  that a following ``tool_call`` or ``question`` event attaches to.
- ``tool_call``, ``question`` — ``{"id": str, "name": str, "arguments": dict}``:
  attaches to the assistant turn it follows (DeepSeek Harness's
  ``ask_user_question`` is an ordinary tool call to the loop,
  so a question folds exactly like a tool call).
- ``tool_result``, ``answer`` — ``{"id": str, "content": str}``: the tool
  message that answers the call of the same ``id``.
- ``compaction`` — ``{"from_seq": int, "through_seq": int, "summary": str}``:
  every folded message whose event had ``from_seq <= seq <= through_seq`` is
  replaced by one user-role message carrying ``summary``. ``from_seq`` is the
  range's own first seq, so the compaction event names the **range** it
  replaces. A compaction that carries no
  ``from_seq`` still folds the same way it did: from the session's start
  (the ``from_seq`` of ``1`` that a missing key stands for).

:func:`append` assigns ``seq`` **inside the insert**, under a per-session
advisory lock — the same idiom ``agentctl/queue.py``'s ``claim`` orders a
project's claimants with — so two appends to the same session from two
connections never land on the same ``seq``; the table's own
``UNIQUE (session, seq)`` is the backstop.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from psycopg.types.json import Jsonb

from .. import debuglog

COMPONENT = "tph.sessions"

#: Exactly the event kinds the migration's CHECK constraint admits.
#: ``append`` refuses anything else before a statement runs.
KINDS = frozenset({
    "user", "assistant", "tool_call", "tool_result", "question", "answer",
    "notice", "compaction", "attachment", "error",
})

#: The kinds :func:`transcript` folds as an ordinary one-message turn: a
#: user-role message carrying the payload's own ``content``.
_PLAIN_USER_KINDS = frozenset({"user", "notice", "attachment", "error"})

#: The kinds that attach to the assistant turn they follow, as one more tool
#: call — a question is a call to ``ask_user_question`` and nothing else
#: distinguishes it here.
_CALL_KINDS = frozenset({"tool_call", "question"})

#: The kinds that answer a call of the same ``id`` as an ordinary tool result.
_RESULT_KINDS = frozenset({"tool_result", "answer"})

#: The keyword arguments :func:`append` accepts, and the only ones — the
#: usage columns ``planner_events`` carries beside ``kind`` and ``payload``.
_USAGE_KEYS = frozenset({"tokens_in", "tokens_out", "model_id",
                         "tokens_cache_read", "tokens_cache_write"})

#: The per-session advisory lock's key prefix (mirrors
#: ``agentctl/queue.py``'s ``CLAIM_LOCK_KEY``): two appends to the same
#: session are ordered by the lock, and a different session hashes to a
#: different key, so sessions never block each other.
_LOCK_KEY_PREFIX = "tph.events"


class SessionError(ValueError):
    """The Planner's session store cannot honour this call: one line, never
    a traceback."""


def create(conn, project, title) -> uuid.UUID:
    """Insert one session for ``project`` (its slug) and return its id.

    Refused before a row exists when the project is unknown — the same
    "refuse before a row exists" discipline every other Planner-facing
    request in this repository keeps (``agentctl/planner_requests.py``).
    """
    # A retired project's file is gone: its history stays and no
    # session is opened into it, because the Planner would plan into a project
    # no loop supervises.
    row = conn.execute("SELECT id FROM projects"
                       " WHERE slug = %s AND retired_at IS NULL",
                       (project,)).fetchone()
    if row is None:
        raise SessionError(f"unknown project {project!r}")
    project_id = row[0]

    session_id = conn.execute(
        "INSERT INTO planner_sessions (project_id, title) VALUES (%s, %s)"
        " RETURNING id", (project_id, title)).fetchone()[0]
    conn.commit()
    debuglog.emit(COMPONENT, "session.created", project=project_id,
                  session=str(session_id))
    return session_id


def append(conn, session, kind: str, payload: dict, **usage) -> int:
    """Insert one event, its ``seq`` assigned inside the insert; return it.

    ``usage`` is zero or more of ``tokens_in``, ``tokens_out``, ``model_id``,
    ``tokens_cache_read`` and ``tokens_cache_write`` — the columns a model's
    own reply carries; every other event kind leaves them ``NULL``. The two
    cache counts are the part of ``tokens_in`` the provider's prompt cache
    served and stored; a caller that does not know them leaves them out, and
    the row is then priced as uncached (``agentctl/cost.py``). An unknown keyword, or a ``kind`` outside :data:`KINDS`, is
    refused before any statement runs.

    The per-session advisory lock orders two appends to the same session so
    the ``(SELECT COALESCE(MAX(seq), 0) + 1 ...)`` subquery inside the insert
    never computes the same value twice: the lock is released at this
    function's own commit, exactly as ``queue.claim`` releases its project
    lock at its own.
    """
    unknown = set(usage) - _USAGE_KEYS
    if unknown:
        raise SessionError(f"append() does not know {sorted(unknown)!r}")
    if kind not in KINDS:
        raise SessionError(
            f"unknown event kind {kind!r}: a planner_events row is one of"
            f" {sorted(KINDS)}")

    session_id = str(session)
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                 (f"{_LOCK_KEY_PREFIX}:{session_id}",))
    row = conn.execute(
        "INSERT INTO planner_events (session, seq, kind, payload, tokens_in,"
        " tokens_out, model_id, tokens_cache_read, tokens_cache_write)"
        " VALUES (%s::uuid, (SELECT COALESCE(MAX(seq), 0)"
        " + 1 FROM planner_events WHERE session = %s::uuid), %s, %s, %s, %s, %s,"
        " %s, %s) RETURNING seq",
        (session_id, session_id, kind, Jsonb(payload if payload is not None else {}),
         usage.get("tokens_in"), usage.get("tokens_out"), usage.get("model_id"),
         usage.get("tokens_cache_read"), usage.get("tokens_cache_write")),
    ).fetchone()
    conn.commit()
    seq = row[0]
    debuglog.emit(COMPONENT, "event.appended", session=session_id,
                  event_kind=kind, seq=seq)
    return seq


def events(conn, session, after: int = 0) -> list[dict]:
    """Every event of ``session`` with ``seq > after``, in order.

    Each row is ``{"seq", "kind", "payload", "tokens_in", "tokens_out",
    "model_id", "created_at", "tokens_cache_read", "tokens_cache_write"}``;
    ``payload`` is the parsed jsonb (a dict), not its text.
    """
    rows = conn.execute(
        "SELECT seq, kind, payload, tokens_in, tokens_out, model_id, created_at,"
        " tokens_cache_read, tokens_cache_write"
        " FROM planner_events WHERE session = %s::uuid AND seq > %s ORDER BY seq",
        (str(session), after)).fetchall()
    conn.commit()
    result = []
    for (seq, kind, payload, tokens_in, tokens_out, model_id, created_at,
         cache_read, cache_write) in rows:
        rendered = payload if isinstance(payload, dict) else json.loads(payload or "{}")
        result.append({"seq": seq, "kind": kind, "payload": rendered,
                       "tokens_in": tokens_in, "tokens_out": tokens_out,
                       "model_id": model_id, "created_at": created_at,
                       "tokens_cache_read": cache_read,
                       "tokens_cache_write": cache_write})
    return result


def transcript(events) -> list[dict]:
    """Fold a session's events into the message list a model request needs.

    Pure: the same events always give the same messages — no file, no
    database, no clock, no model, and the input list and its dicts are never
    mutated.

    A ``tool_call`` or ``question`` attaches to the assistant message it
    follows (the OpenAI-shaped ``tool_calls`` list
    ``agentctl/agent/loop.py`` already builds); a ``tool_result`` or
    ``answer`` becomes the next ``role: tool`` message, matched by ``id``. A
    ``compaction`` event replaces every message folded from an event in its
    own range — ``from_seq`` to ``through_seq`` — with one ``role: user``
    message carrying its ``summary``, including an earlier compaction's own
    summary when that falls inside the range, so a second compaction over the
    first is one fresh message rather than two.
    """
    produced: list[tuple[int, dict]] = []
    summaries: set[int] = set()  # the seqs folded from a compaction's summary
    current: dict | None = None  # the assistant message a call/question attaches to

    for event in events:
        seq = event["seq"]
        kind = event["kind"]
        payload: dict[str, Any] = event["payload"] or {}

        if kind == "compaction":
            start = payload.get("from_seq", 1)
            through = payload.get("through_seq", 0)
            # the summary takes the place of the messages it replaces;
            # everything outside the range keeps its own position, and an
            # earlier compaction's summary the later range reaches is replaced
            # by this one rather than kept beside it
            produced = [(s, m) for s, m in produced
                        if not (start <= s <= through)]
            produced.append((start, {"role": "user",
                                     "content": payload.get("summary", "")}))
            produced.sort(key=lambda pair: pair[0])
            summaries = {s for s in summaries if s < start}
            summaries.add(start)
            current = None
            continue

        if kind == "assistant":
            message = {"role": "assistant", "content": payload.get("content")}
            produced.append((seq, message))
            current = message
        elif kind in _PLAIN_USER_KINDS:
            produced.append((seq, {"role": "user",
                                   "content": payload.get("content", "")}))
            current = None
        elif kind in _CALL_KINDS:
            if current is None:
                current = {"role": "assistant", "content": None}
                produced.append((seq, current))
            current.setdefault("tool_calls", []).append({
                "id": payload["id"], "type": "function",
                "function": {"name": payload["name"],
                            "arguments": json.dumps(payload.get("arguments", {}),
                                                    ensure_ascii=False)},
            })
        elif kind in _RESULT_KINDS:
            produced.append((seq, {"role": "tool", "tool_call_id": payload["id"],
                                   "content": payload.get("content", "")}))
            current = None
        else:
            raise SessionError(f"unknown event kind {kind!r}")

    return [message for _seq, message in produced]
