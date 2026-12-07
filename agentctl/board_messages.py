"""agentctl/board_messages.py — the exchange with an external client.

A **Board Message** is one row of the exchange between an External Client and
the Planner. Both sides read it and both sides
write it; neither side's text is ever an instruction to the other, and this
module is where that is made mechanical rather than promised.

**Two models read this text and a third party wrote it**, so it is screened and
redacted at **both** of its boundaries:

- ``append`` screens the body with :func:`textscan.scan` — the invisible
  characters go and the payloads it names are reported — redacts it with the
  sink's one redaction function, refuses it when it is
  over :data:`MAX_BODY_BYTES`, and only then inserts the row;
- ``since`` screens and redacts again on the way out, because the row's own
  writer is not the only path a deployment's database can have.

**A flag is evidence for the human, never a verdict**: a flagged
body is stored, its flags are recorded on the event a human reads, and its text
goes to a blob rather than inline into an event. Nothing here refuses a message
because of what it says, and nothing here acts on it.

**Neither function makes a model request or starts a session**.
This module imports no model client, no Sandbox and no harness:
a Board Message is a row, and the Planner sees it inside a session a human
started. That absence is asserted over this file's own syntax tree, not
described — ``tests/test_agent_messages_scan.py``.

The scan and the redaction are **called and never reimplemented**: a second
implementation of either is the defect this module exists to avoid.
"""

from __future__ import annotations

from . import debuglog, textscan

COMPONENT = "board_messages"

#: The two sides, by the names the row's own CHECK carries.
AUTHORS = ("client", "planner")

#: The ceiling, in bytes, and the row's ``CHECK (octet_length(body) <= 16384)``
#: is the same number: the database is not the only bound and this is not the
#: only place it is written.
MAX_BODY_BYTES = 16384

#: The most rows one read returns, whatever a caller asks for. A read is
#: forward-only and bounded, because the caller is a model.
MAX_LIMIT = 100

#: What a flagged body's blob is called, and the two kinds this component emits.
BLOB_NAME = "board message"
KIND_APPENDED = "board.message.appended"
KIND_READ = "board.messages.read"

_COLUMNS = "id, project_id, author, body, created_at"


class BoardMessageError(ValueError):
    """A Board Message was refused — one line, never a traceback."""


def _redact(text: str) -> str:
    """``text`` with every configured secret and credential shape removed.

    The sink's own implementation, called rather than copied:
    one redaction is the rule, and a second one would drift from it.
    """
    return debuglog._redact(text)


def _over_ceiling(size: int) -> str:
    """The refusal, naming the ceiling and the size that crossed it."""
    return (f"a Board Message body of {size} bytes is over the ceiling of"
            f" {MAX_BODY_BYTES} bytes (MAX_BODY_BYTES)")


def append(conn, author, body, *, project_id=None) -> int:
    """Store one Board Message and return its id.

    The order is the rule: refuse what is over the ceiling, screen the text,
    redact it, insert the row, and record what the scan named. The stored body
    is what the scan returned, so a payload that hid in invisible characters is
    gone from the row as well as from every event.

    A flagged body's text is emitted as a blob reference — a payload is not
    carried inline into an event — and an unflagged one is
    recorded with its (redacted) text, so a human reading the events table sees
    the exchange and not only its metadata. A flag decides nothing: the row is
    written either way.
    """
    if author not in AUTHORS:
        raise BoardMessageError(
            f"`author` must be one of {', '.join(AUTHORS)}, got {author!r}")
    if not isinstance(body, str):
        raise BoardMessageError(
            f"`body` must be a string, got {type(body).__name__}")

    sent = len(body.encode("utf-8"))
    if sent > MAX_BODY_BYTES:
        raise BoardMessageError(_over_ceiling(sent))

    clean, flags = textscan.scan(body)
    stored = _redact(clean)
    size = len(stored.encode("utf-8"))
    if size > MAX_BODY_BYTES:
        # Redaction replaces a secret with a longer marker, so a body that fitted
        # can stop fitting; the row's CHECK counts the bytes that are inserted,
        # and a refusal by name is better than the database's own error.
        raise BoardMessageError(_over_ceiling(size))

    message_id = conn.execute(
        "INSERT INTO board_messages (project_id, author, body)"
        " VALUES (%s, %s, %s) RETURNING id",
        (project_id, author, stored)).fetchone()[0]
    conn.commit()

    if flags:
        debuglog.emit_blob(COMPONENT, KIND_APPENDED, BLOB_NAME, stored,
                           project=project_id, message=message_id, author=author,
                           flags=flags, bytes=size)
    else:
        debuglog.emit(COMPONENT, KIND_APPENDED, project=project_id,
                      message=message_id, author=author, flags=[], bytes=size,
                      body=stored)
    return message_id


def since(conn, after_id, limit) -> list[dict]:
    """The Board Messages newer than ``after_id``, oldest first, at most ``limit``.

    Forward-only on purpose: neither side marks anything read, so there is no
    read flag, no delivery column and no UPDATE for anyone to make. The
    rows come back as plain records — ``id``, ``project_id``, ``author``,
    ``body``, ``created_at`` and the ``flags`` the scan raises on the stored
    text — with the body screened and redacted a second time, because this is
    where the text crosses into a model's session.
    """
    if isinstance(after_id, bool) or not isinstance(after_id, int):
        raise BoardMessageError(f"`after_id` must be an integer, got {after_id!r}")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise BoardMessageError(f"`limit` must be an integer of 1 or more, got {limit!r}")
    capped = min(limit, MAX_LIMIT)

    rows = conn.execute(
        f"SELECT {_COLUMNS} FROM board_messages WHERE id > %s ORDER BY id LIMIT %s",
        (after_id, capped)).fetchall()
    conn.commit()

    messages = []
    for message_id, project_id, author, body, created_at in rows:
        clean, flags = textscan.scan(body)
        messages.append({
            "id": message_id,
            "project_id": project_id,
            "author": author,
            "body": _redact(clean),
            "created_at": created_at.isoformat(),
            "flags": flags,
        })

    debuglog.emit(COMPONENT, KIND_READ, after=after_id, limit=capped,
                  returned=len(messages))
    return messages
