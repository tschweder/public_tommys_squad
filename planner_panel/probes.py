"""planner_panel/probes.py — the panel's half of an endpoint probe.

Endpoint Settings are written only after the builder has sent one
request through them. The panel never holds a provider key and never calls the
builder, so ``request_probe`` **inserts a row** into
``endpoint_probes`` — the trigger notifies ``tomsquad_probe`` — and then waits
for the verdict the builder writes back. With the builder down the wait ends in
``timeout`` and says why, which is the refusal a save gets.

``key_names`` reads the *names* of the ``*_API_KEY`` variables the builder holds
from its newest heartbeat, so the Settings tab can offer them. A value is never
read here, because none is ever written.
"""

from __future__ import annotations

import time

from psycopg.types.json import Jsonb

COMPONENT = "panel"

# The panel polls the row it inserted until the builder answers, and gives up
# after ``TIMEOUT_SECONDS`` (45 s).
POLL_SECONDS = 0.5
TIMEOUT_SECONDS = 45.0

# What a save is refused with when no builder answered.
NO_BUILDER = "the builder did not answer — is it running?"

_INSERT = ("INSERT INTO endpoint_probes (profile, settings, requested_by)"
           " VALUES (%s, %s, %s) RETURNING id")
_READ = ("SELECT state, detail, models, capabilities FROM endpoint_probes"
         " WHERE id = %s")
# The newest heartbeat, whatever project it belongs to: the key names are the
# builder process's own, not a project's.
_NEWEST_KEYS = ("SELECT key_names FROM builder_status"
                " ORDER BY heartbeat_at DESC NULLS LAST, updated_at DESC LIMIT 1")


def read_probe(conn, probe_id) -> dict:
    """One probe row as the panel answers it: ``{state, detail, models, capabilities}``."""
    state, detail, models, capabilities = conn.execute(_READ, (probe_id,)).fetchone()
    conn.commit()
    return {"state": state, "detail": detail, "models": list(models or []),
            "capabilities": dict(capabilities or {})}


def request_probe(conn, profile, settings, actor, timeout=TIMEOUT_SECONDS) -> dict:
    """Ask the builder to probe ``settings``; ``{state, detail, models, capabilities}``.

    The row is the whole request: it is inserted with the settings the panel is
    about to save, the trigger on the table notifies the builder, and this waits
    for ``passed`` or ``failed``. A builder that never answers leaves the row
    ``pending`` and this returns ``timeout`` — the panel writes nothing on it.
    """
    probe_id = conn.execute(_INSERT, (profile, Jsonb(settings), actor)).fetchone()[0]
    conn.commit()

    deadline = time.monotonic() + timeout
    while True:
        answer = read_probe(conn, probe_id)
        if answer["state"] != "pending":
            return answer
        if time.monotonic() >= deadline:
            return {"state": "timeout", "detail": NO_BUILDER, "models": [],
                    "capabilities": {}}
        time.sleep(POLL_SECONDS)


def key_names(conn) -> list[str]:
    """The key *names* the builder holds, from its newest heartbeat.

    ``[]`` before the builder has beaten once: a panel that has never heard from
    a builder offers no key variable, rather than inventing one.
    """
    row = conn.execute(_NEWEST_KEYS).fetchone()
    conn.commit()
    return list(row[0] or []) if row is not None else []
