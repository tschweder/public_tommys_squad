"""planner_panel/routes/board_messages.py — the exchange's route.

``GET /api/board-messages?after=&limit=`` is the surface a human reads the
exchange with an External Client on: each **Board Message** in order, with its
author, its project, its time and the flags its own text raised, and the two
deployment facts the human owns — whether the endpoint is published, which
address it is published on, and whether its credential is set — **as states and
never as the credential's value**.

**The read is the store's own.** ``agentctl/board_messages.py``'s ``since``
already screens the text with ``textscan``, redacts it with the sink's one
redaction function and caps the answer at ``MAX_LIMIT``, because that is the
boundary where the text crosses into a model's session. This route calls
it and never reimplements it: a second screen or a second redaction is a defect.
The rows are read with the **panel's** role, which
``0021_panel_reads_messages.sql`` grants SELECT on ``board_messages`` and nothing
else; the client's role is never opened here.

**The reach is a deployment fact, and this route does not decide it.** The
address is ``agentctl.board_http``'s own ``deployment_address()`` — the value the
Compose row publishes the service on — and the credential is reported as set or
not through the same ``config`` resolution the service itself starts with. A
placeholder counts as unset. No value of the token, and no fragment
of one, is ever a field of this answer or a field of the event it emits.

Nothing here decides anything: no gate, no Task and no retry reads this answer,
and the route writes nothing at all.
"""

from __future__ import annotations

import ipaddress

from agentctl import board_http, board_messages, config, debuglog

from ..app import Response

COMPONENT = "panel"

#: The read starts at the beginning unless the caller names a message id it has
#: already seen, and returns the store's own ceiling at most.
DEFAULT_AFTER = 0
DEFAULT_LIMIT = board_messages.MAX_LIMIT

#: The names that are the loopback without being an IP literal. Anything else
#: that is not a loopback address is an address published beyond it.
LOOPBACK_NAMES = ("localhost", "localhost.localdomain")


class _Refused(ValueError):
    """A query value this route refuses, as the contract's own error shape."""


def loopback(address: str) -> bool:
    """Whether a deployment's published address is the host's own loopback.

    The whole IPv4 loopback range and ``::1`` are loopback addresses, and
    ``localhost`` is the name for one; every other value — ``0.0.0.0``, a LAN address, a name that
    resolves somewhere — is an address published beyond the loopback, which is
    the fact the human owns. A name this cannot resolve is
    treated as published rather than as local, because a state that reads "not
    published" about an address nobody checked is the dangerous direction.
    """
    text = str(address).strip()
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return text.lower() in LOOPBACK_NAMES


def reach() -> dict:
    """The two deployment facts, as states: published, address, token set.

    The address is the one ``agentctl.board_http`` binds and the Compose row
    publishes; ``token_set`` is whether the credential the service requires is
    present in this process's own resolution. The value is never read out, and
    no field here can carry one.
    """
    address = board_http.deployment_address()
    return {
        "published": not loopback(address),
        "address": address,
        "token_set": not config.is_placeholder(
            config.optional(board_http.TOKEN_ENV)),
    }


def _integer(request, key: str, default: int) -> int:
    """A whole number from the query, or this route's own refusal.

    An absent or empty value is the default; anything that is not a
    non-negative integer is refused by name rather than handed to the store,
    whose own ``BoardMessageError`` is about the store's arguments and not about
    a URL.
    """
    raw = request.query.get(key)
    text = "" if raw is None else str(raw).strip()
    if not text:
        return default
    if not text.isascii() or not text.isdigit():
        raise _Refused(f"`{key}` must be a whole number, got {text!r}")
    return int(text)


def _limit(request) -> int:
    """The read's limit: at least one, and capped at the store's own ceiling."""
    limit = _integer(request, "limit", DEFAULT_LIMIT)
    if limit < 1:
        raise _Refused(f"`limit` must be 1 or more, got {limit}")
    return min(limit, board_messages.MAX_LIMIT)


def _slugs(connection, project_ids) -> dict:
    """The slug of every project the listed messages name, by its id.

    A message that belongs to no project belongs to the board itself (the
    column is nullable), and the contract asks for a slug or ``None`` — never the
    internal id.
    """
    wanted = sorted({project_id for project_id in project_ids
                     if project_id is not None})
    if not wanted:
        return {}
    rows = connection.execute(
        "SELECT id, slug FROM projects WHERE id = ANY(%s)",
        (wanted,)).fetchall()
    return {row[0]: row[1] for row in rows}


def _messages(connection, after: int, limit: int) -> list[dict]:
    """The exchange after ``after``, oldest first, as the contract's rows.

    The store's own read supplies the screening, the redaction, the flags and
    the cap; this adds the one thing the contract asks for and the store does
    not carry — the project as a **slug** rather than as an id.
    """
    rows = board_messages.since(connection, after, limit)
    slugs = _slugs(connection, [row["project_id"] for row in rows])
    return [
        {
            "id": row["id"],
            "author": row["author"],
            "project": (None if row["project_id"] is None
                        else slugs.get(row["project_id"])),
            "body": row["body"],
            "created_at": row["created_at"],
            "flags": row["flags"],
        }
        for row in rows
    ]


def _board_messages_handler(deps):
    def handle(request) -> Response:
        if deps is None or deps.db is None:
            return Response.json(
                {"ok": False, "error": "the queue is not reachable"}, 503)
        try:
            after = _integer(request, "after", DEFAULT_AFTER)
            limit = _limit(request)
        except _Refused as error:
            return Response.json({"ok": False, "error": str(error)}, 400)
        with deps.db() as connection:
            messages = _messages(connection, after, limit)
        facts = reach()
        # The address and the credential's value are not in this event: a state
        # is what a reader needs, and an event is not a place a deployment value
        # belongs.
        debuglog.emit(COMPONENT, "panel.board_messages", messages=len(messages),
                      after=after, limit=limit, published=facts["published"],
                      token_set=facts["token_set"])
        return Response.json({"messages": messages, "reach": facts})

    return handle


def register(router, deps) -> None:
    """The Messages view's route: the exchange, and the reach it is on."""
    router.add("GET", "/api/board-messages", _board_messages_handler(deps))
