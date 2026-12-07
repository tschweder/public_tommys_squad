#!/usr/bin/env python3
"""measures.py — the same numbers the panel's Measures section shows.

A decision is measured the way a skill is
measured, and the command line is one of the two surfaces that
answer it. This script asks :mod:`agentctl.measures` for exactly what
``GET /api/measures`` answers — the Findings per rule, the pending
proposals, injected versions, hash mismatches and cap warnings (each with its
denominator and the events the sink dropped) — and prints it. It computes no figure of its own.

Read-only: it opens the panel's role, reads rows and events, and writes
nothing. It calls no model and decides nothing.

    python3 scripts/measures.py            # a readable table
    python3 scripts/measures.py --json     # the same answer as JSON

Run from anywhere; it resolves the repository root from its own location.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import db, measures  # noqa: E402


def answer(connection) -> dict:
    """The measures, as the route answers them."""
    return measures.all_measures(connection)


def _rate_line(label: str, rate: dict) -> str:
    return f"  {label:<44} {rate['count']:>6}  n={rate['n']}"


def render(counted: dict) -> str:
    """The answer as plain text, every rate beside its denominator."""
    lines: list[str] = []
    findings = counted["findings"]
    lines.append("Findings by rule")
    lines.append(f"  {'attempts a rule ran over':<44} {'':>6}  n={findings['n']}")
    for rule, number in findings["rules"].items():
        lines.append(_rate_line(rule, {"count": number, "n": findings["n"]}))
    lines.append("")

    skills = counted["skills"]
    lines.append("Skills")
    for key, label in (("pending_proposals", "proposals pending approval"),
                       ("versions_injected", "skill versions injected per attempt"),
                       ("hash_mismatches", "hash mismatches at injection"),
                       ("cap_warnings", "cap warnings")):
        lines.append(_rate_line(label, skills[key]))
    lines.append(f"  {'events the sink dropped':<44} {skills['sink_dropped']:>6}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    connection = db.connect("panel")
    try:
        counted = answer(connection)
    finally:
        connection.close()
    if "--json" in argv:
        print(json.dumps(counted, indent=2, sort_keys=True))
    else:
        print(render(counted))
    return 0


if __name__ == "__main__":
    sys.exit(main())
