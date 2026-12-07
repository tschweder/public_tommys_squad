"""agentctl/measures.py — the measures a record declares.

A decision is *measured* the way a skill is
measured, and the difference is fixed: ``proof`` shows the rule is there,
``measure`` shows it is doing something. This module is the read-only
projection that answers those countable facts for the records that name them:

- how often each Finding rule fires, and how many rules have
  never fired, read from ``attempts.evidence.findings`` (the attempt's own
  column, never a blob or the JSONL sink);
- proposals pending approval, skill versions injected per attempt, hash
  mismatches at injection and cap warnings, read from ``skill_proposals``,
  ``skill_versions`` and the ``events`` table.

Every rate carries its denominator ``n``; an event-derived number states how
many events the sink dropped (``debug.dropped``'s own count). Nothing here
writes, calls a model, changes a verdict, a retry, a Task or a skill: the
functions read rows and return numbers, and the panel route and the command
line render what they returned.

The rule list is `agentctl.findings`' own constants, so a rule that never fired
is present with ``0`` rather than silently absent — a rule nobody can see a
count for is a rule nobody can decide to remove.
"""

# debug: exempt — a read-only projection: it counts rows and events and writes nothing.

from __future__ import annotations

from agentctl import findings

#: Every Finding rule declared, in the order the record's rules table
#: names them. It is ``agentctl.findings``' own tuple, imported and never
#: restated: a rule added there is counted here with no second list.
RULES = findings.RULES


# --- the Findings rules -------------------------------------


#: One row per Finding in an attempt's evidence. The CASE is what keeps an
#: attempt whose evidence carries no ``findings`` list (a test Worker, a
#: Reporter) out of the count without failing on a JSON type it did not expect.
_FINDINGS_SQL = """
SELECT finding->>'rule' AS rule, count(*)::int AS n
FROM attempts a
CROSS JOIN LATERAL jsonb_array_elements(
    CASE WHEN jsonb_typeof(a.evidence->'findings') = 'array'
         THEN a.evidence->'findings'
         ELSE '[]'::jsonb END) AS finding
GROUP BY 1
"""


def findings_by_rule(conn) -> dict[str, int]:
    """How often each Finding rule fired, over every attempt's evidence.

    A rule that never fired is present with ``0``: the answer is the whole rule
    table, which is what makes "is this rule still earning its place?" a
    question with an answer. An unknown rule name found in the
    evidence is kept rather than dropped, so a rule renamed later is
    visible as itself.
    """
    counted = {rule: 0 for rule in RULES}
    for rule, number in conn.execute(_FINDINGS_SQL).fetchall():
        if rule:
            counted[rule] = counted.get(rule, 0) + int(number)
    return counted


def findings_scanned(conn) -> int:
    """The denominator of :func:`findings_by_rule`: attempts a rule ran over.

    Only an attempt whose evidence carries a ``findings`` list is a scan — a
    clean scan carries ``[]`` and counts, while an attempt no rule ran against
    carries no key at all and does not.
    """
    row = conn.execute(
        "SELECT count(*) FROM attempts"
        " WHERE jsonb_typeof(evidence->'findings') = 'array'").fetchone()
    return int(row[0])


# --- the skill measures ----------------------------------------------


def _count(conn, sql: str, params=()) -> int:
    return int(conn.execute(sql, params).fetchone()[0])


def _payloads(conn, kind: str) -> list:
    """The payload of every event of one kind, in id order."""
    return [row[0] for row in
            conn.execute("SELECT payload FROM events WHERE kind = %s ORDER BY id",
                         (kind,)).fetchall()]


def skills(conn) -> dict:
    """The skill measures, each with its denominator and the sink's drops.

    Every number is one of the countable facts the record names: proposals
    pending approval (over every proposal row), skill versions injected per
    attempt (over every attempt row), hash mismatches at injection (over every
    version the queue considered), and cap warnings (over every approval). A
    cap warning is one approval that crossed the injected-size cap; it is
    reported and never refuses. ``sink_dropped`` is what the
    event numbers cannot see: the events the sink dropped, summed from its own
    ``debug.dropped`` reports (``count`` is what a report covers since the last
    one).
    """
    pending, proposals = conn.execute(
        "SELECT count(*) FILTER (WHERE state = 'pending'), count(*)"
        " FROM skill_proposals").fetchone()
    attempts = _count(conn, "SELECT count(*) FROM attempts")
    approvals = _count(conn, "SELECT count(*) FROM skill_versions")

    injected = 0
    for payload in _payloads(conn, "skills.injected"):
        if isinstance(payload, dict):
            injected += len(payload.get("skills") or [])
    mismatches = _count(conn, "SELECT count(*) FROM events"
                              " WHERE kind = 'skills.hash_mismatch'")
    cap_exceeded = _count(conn, "SELECT count(*) FROM events"
                                " WHERE kind = 'skills.cap_exceeded'")
    cap_warnings = _count(conn, "SELECT count(*) FROM events"
                                " WHERE kind = 'skill_cap_warning'")

    dropped = _count(
        conn,
        "SELECT COALESCE(sum(CASE WHEN (payload->>'count') ~ '^[0-9]+$'"
        " THEN (payload->>'count')::bigint ELSE 0 END), 0)"
        " FROM events WHERE kind = 'debug.dropped'")

    # Every version the queue considered at injection: the ones it carried,
    # the ones it left out for a hash mismatch and the ones it left out at the
    # cap.
    examined = injected + mismatches + cap_exceeded

    return {
        "pending_proposals": {"count": int(pending), "n": int(proposals)},
        "versions_injected": {"count": injected, "n": attempts},
        "hash_mismatches": {"count": mismatches, "n": examined},
        "cap_warnings": {"count": cap_warnings, "n": approvals},
        "sink_dropped": int(dropped),
    }


# --- the one shape the route and the script both render ---------------------


def all_measures(conn) -> dict:
    """The measures as one answer: what the route and the script print.

    ``findings.rules`` is the per-rule count and ``findings.n`` its shared
    denominator; ``skills`` is :func:`skills`. Nothing here decides anything.
    """
    return {
        "findings": {"rules": findings_by_rule(conn),
                     "n": findings_scanned(conn)},
        "skills": skills(conn),
    }
