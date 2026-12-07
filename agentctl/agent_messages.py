"""agentctl/agent_messages.py — the Agent Message store.

An **Agent Message** is one typed row of traffic that a Task produces — a
Worker's report, a note, a hand-back, an attention request, an answer.
It is **a record, never a conversation**: nothing read out of
this module is an instruction to anything, and no row can grant
a tool, a path, a release or a merge. There is no column that could carry one,
and ``append`` refuses any field it does not know.

Three properties are the table's and are proved in ``tests/test_agent_messages``
rather than promised here:

- **Insert-only.** The builder's role INSERTs and SELECTs; the panel's role
  SELECTs. Neither UPDATEs and neither DELETEs, and no other role holds
  anything. So this module has an append and a forward read, and no
  update or delete of any kind.
- **Dedupe on the source.** ``(source_kind, source_sha)`` is UNIQUE, so a retry
  that carries a new transport id but the same source content creates no second
  message: ``append`` returns the id the first append produced.
- **One owner.** ``owner_id`` is NOT NULL and references a Task.

Reading is forward from the last id, exactly as a Board Message's is
(``board_messages.since``): neither side marks anything read, because there is
no read flag and no column to update — the reason the grant is missing.
"""

from __future__ import annotations

from . import debuglog

COMPONENT = "agent_messages"

#: The closed sets the row's own CHECKs carry. ``instruction`` is deliberately
#: not a kind: a row cannot be, or claim to be, an order.
KINDS = ("report", "note", "hand_back", "attention_request", "answer")

#: A row's own life — ``state``. It is never a Task's state: a Task's state
#: lives in ``tasks``.
STATES = ("recorded", "acknowledged", "superseded")

#: The ceiling, in bytes, and the row's ``CHECK (octet_length(body) <= 65536)``
#: is the same number: the database is not the only bound and this is not the
#: only place it is written (0020's rule).
MAX_BODY_BYTES = 65536

#: The most rows one read returns, whatever a caller asks for. A read is
#: forward-only and bounded, because the caller is a model.
MAX_LIMIT = 100

#: Every field ``append`` accepts, by name. Closed on purpose: a field this
#: store does not know is refused, so nothing can be smuggled onto the row.
FIELDS = frozenset({
    "kind", "state", "owner_id", "target_owner_id", "reason", "body",
    "source_kind", "source_sha", "transport_id", "claim_kind", "source_ref",
})

#: The two **event** kinds this component emits. They are not a message's own
#: `kind`: `debuglog.emit` takes the event's kind as its second positional
#: argument, so a message's kind travels as `message_kind`.
KIND_APPENDED = "agent.message.appended"
KIND_READ = "agent.messages.read"

_COLUMNS = ("id, kind, state, owner_id, target_owner_id, reason, body,"
            " source_kind, source_sha, transport_id, claim_kind, source_ref,"
            " created_at")


class AgentMessageError(ValueError):
    """An Agent Message was refused — one line, never a traceback."""


def _over_ceiling(size: int) -> str:
    """The refusal, naming the ceiling and the size that crossed it."""
    return (f"an Agent Message body of {size} bytes is over the ceiling of"
            f" {MAX_BODY_BYTES} bytes (MAX_BODY_BYTES)")


def _reject_unknown(fields: dict) -> None:
    unknown = sorted(set(fields) - FIELDS)
    if unknown:
        raise AgentMessageError(
            "unknown field" + ("s" if len(unknown) > 1 else "")
            + f" for an Agent Message: {', '.join(unknown)} — an Agent Message"
              " carries the fields it declares and no others")


def append(conn, *, kind, owner_id, body, source_kind, source_sha,
           state="recorded", target_owner_id=None, reason=None,
           transport_id=None, claim_kind=None, source_ref=None, **unexpected) -> int:
    """Store one Agent Message and return its id.

    ``conn`` is positional and every field is keyword-only, so an unexpected
    keyword is refused by Python before anything is written; ``**unexpected``
    exists only so the refusal is this store's own single line, naming the
    fields, rather than a traceback. A field dict handed in with an extra key
    is refused by :func:`_reject_unknown` before it reaches this signature.

    **A second append of the same source is not a second row.** The insert is
    ``ON CONFLICT (source_kind, source_sha) DO NOTHING RETURNING id``; when it
    returns nothing the existing row's id is read back and returned, so the
    caller — a retry with a new transport id and the same content — learns the
    id it would have had. That is one statement and a read of a row the
    statement just contended for, never a read-then-write.

    The first row is never rewritten: a second append with the same source and a
    different body keeps the body that was stored first, because a message is
    evidence of what was said.
    """
    _reject_unknown(unexpected)
    if kind not in KINDS:
        raise AgentMessageError(
            f"`kind` must be one of {', '.join(KINDS)}, got {kind!r}")
    if state not in STATES:
        raise AgentMessageError(
            f"`state` must be one of {', '.join(STATES)}, got {state!r}")
    if owner_id is None:
        raise AgentMessageError("`owner_id` is required: an Agent Message has one owner")
    if not isinstance(body, str):
        raise AgentMessageError(f"`body` must be a string, got {type(body).__name__}")
    if not isinstance(source_kind, str) or not source_kind:
        raise AgentMessageError("`source_kind` must be a non-empty string")
    if not isinstance(source_sha, str) or not source_sha:
        raise AgentMessageError("`source_sha` must be a non-empty string")

    sent = len(body.encode("utf-8"))
    if sent > MAX_BODY_BYTES:
        raise AgentMessageError(_over_ceiling(sent))

    fields = {
        "kind": kind,
        "state": state,
        "owner_id": owner_id,
        "target_owner_id": target_owner_id,
        "reason": reason,
        "body": body,
        "source_kind": source_kind,
        "source_sha": source_sha,
        "transport_id": transport_id,
        "claim_kind": claim_kind,
        "source_ref": source_ref,
    }
    columns = ", ".join(fields)
    placeholders = ", ".join(["%s"] * len(fields))
    row = conn.execute(
        f"INSERT INTO agent_messages ({columns}) VALUES ({placeholders})"
        " ON CONFLICT (source_kind, source_sha) DO NOTHING RETURNING id",
        tuple(fields.values())).fetchone()

    if row is not None:
        message_id = row[0]
        deduplicated = False
    else:
        message_id = conn.execute(
            "SELECT id FROM agent_messages WHERE source_kind = %s"
            " AND source_sha = %s", (source_kind, source_sha)).fetchone()[0]
        deduplicated = True
    conn.commit()

    # The event's kind is the second positional argument; a message's own kind
    # is a field of the event and is named `message_kind` — passing it as `kind`
    # collides with `emit`'s own parameter and raises before anything is emitted.
    debuglog.emit(COMPONENT, KIND_APPENDED, message=message_id,
                  message_kind=kind, state=state, owner=owner_id,
                  source_kind=source_kind, source_sha=source_sha,
                  deduplicated=deduplicated, bytes=sent)
    return message_id


def _row(row) -> dict:
    """One row, as a plain record. ``claim_kind`` absent is ``None``: unclassified."""
    (message_id, kind, state, owner_id, target_owner_id, reason, body,
     source_kind, source_sha, transport_id, claim_kind, source_ref,
     created_at) = row
    return {
        "id": message_id,
        "kind": kind,
        "state": state,
        "owner_id": owner_id,
        "target_owner_id": target_owner_id,
        "reason": reason,
        "body": body,
        "source_kind": source_kind,
        "source_sha": source_sha,
        "transport_id": transport_id,
        "claim_kind": claim_kind,
        "source_ref": source_ref,
        "created_at": created_at.isoformat(),
    }


def read_forward(conn, after_id, limit) -> list[dict]:
    """The Agent Messages newer than ``after_id``, oldest first, at most ``limit``.

    Forward-only on purpose: no side marks anything read, so there is no read
    receipt and no UPDATE for anyone to make. ``limit`` is clamped to
    :data:`MAX_LIMIT`, like a Board Message's read. ``owner_id`` narrows the
    read to one Task's traffic when it is given; it never widens it.

    Each row is a plain record. ``claim_kind`` is ``None`` when the row was
    written without one, which reads as **unclassified** and never as a fact.
    """
    if isinstance(after_id, bool) or not isinstance(after_id, int):
        raise AgentMessageError(f"`after_id` must be an integer, got {after_id!r}")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise AgentMessageError(
            f"`limit` must be an integer of 1 or more, got {limit!r}")
    capped = min(limit, MAX_LIMIT)

    rows = conn.execute(
        f"SELECT {_COLUMNS} FROM agent_messages WHERE id > %s"
        " ORDER BY id LIMIT %s", (after_id, capped)).fetchall()
    conn.commit()

    messages = [_row(row) for row in rows]
    debuglog.emit(COMPONENT, KIND_READ, after=after_id, limit=capped,
                  returned=len(messages))
    return messages
