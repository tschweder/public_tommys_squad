#!/usr/bin/env python3
"""briefing_budget.py — what each role's first request costs a context window.

A model with a small context window (8k to 32k tokens) can serve a role only if
the role's first request fits with room for an answer. This script measures it,
per role, in the loop's own estimate (JSON characters // 4,
``agentctl/budget.py``):

- ``prompt``   the system prompt;
- ``tools``    the tool schemas the role is offered;
- ``full``     prompt, tools and a sample briefing in the full form;
- ``compact``  the same with ``briefing: compact``.

The sample Task is deliberately a heavy one — the repository map and the
Architecture Excerpt at their caps, one skill, a previous attempt's report and
a message — so ``full`` is near the most a Worker's first request costs, and a
real Task's first request costs less. The Planner has no briefing: its two
columns are its prompt and its tools, which is also its floor in the endpoint
probe.

Read-only: it reads the committed profiles and prompts, calls no model and
writes nothing.

    python3 scripts/briefing_budget.py            # a readable table
    python3 scripts/briefing_budget.py --json     # the same rows as JSON
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import architecture, briefing, budget, profiles, repomap  # noqa: E402

# A heavy Task, as the Scheduler would brief it.
TASK = {"id": 1, "title": "Price an order with its discounts",
        "body": ("Add `price(order)` to shop/pricing.py.\n\n"
                 "Acceptance criteria:\n"
                 "- K1: an empty order costs 0\n"
                 "- K2: a line costs quantity times unit price\n"
                 "- K3: a discount code takes its percentage off the total\n"
                 "- K4: an unknown code raises ValueError naming it\n")}
PLAN = {"acceptance": "python3 -m pytest -q --junitxml=$TOMSQUAD_JUNIT tests/test_pricing.py",
        "stages": [
            {"id": 1, "ordinal": 1, "type": "test", "workers": [
                {"id": 1, "ordinal": 1, "profile": "testwriter",
                 "paths": ["tests/test_pricing.py"]}]},
            {"id": 2, "ordinal": 2, "type": "implementation", "workers": [
                {"id": 2, "ordinal": 1, "profile": "implementer-small",
                 "paths": ["shop/pricing.py"]}]},
            {"id": 3, "ordinal": 3, "type": "report", "workers": [
                {"id": 3, "ordinal": 1, "profile": "reporter", "paths": []}]}]}
REPOMAP = ("## Repository map\n" + "".join(
    f"shop/module_{i}.py: def handle_{i}(order, *, session=None) -> Result\n"
    for i in range(400)))[:repomap.MAP_LIMIT]
ARCHITECTURE = ("container shop: Python service; component pricing uses"
                " component catalog. " * 200)[:architecture.EXCERPT_LIMIT]
SKILLS = (("pytest-house-style", 1,
           "Write one assertion per behaviour and name the criterion. " * 40),)
FAILURE = ("Gate: green failed — 2 of 6 tests failed.\n"
           "tests/test_pricing.py::test_k3_discount AssertionError: 90 != 81\n") * 25
MESSAGES = {"incoming": [{"sender": "the human",
                          "text": "Prices are in cents; never use floats."}],
            "outbox": True}


def _briefing(stage_type: str, *, compact: bool) -> str:
    stage = next(entry for entry in PLAN["stages"] if entry["type"] == stage_type)
    return briefing.worker_briefing(
        TASK, PLAN, stage, stage["workers"][0], repomap=REPOMAP,
        architecture=ARCHITECTURE, skills=SKILLS, failure=FAILURE,
        messages=MESSAGES, compact=compact)


def measure() -> list[dict]:
    """One row per role the Scheduler briefs, and one for the Planner."""
    rows = []
    for name in profiles.BUILTIN_PROFILES:
        if name == budget.PLANNER:
            continue
        try:
            profile = profiles.select_by_name(name)
        except profiles.ProfileError:
            continue
        if profile["stage"] not in briefing.STAGE_LINES:
            continue  # briefed by its own renderer (docs) or not by a Task's
        prompt = briefing.prompt_bytes(profile).decode("utf-8", "replace")
        schemas = briefing.tool_definitions(profile)
        system = [{"role": "system", "content": prompt}]

        def first(compact):
            return budget.request_tokens(
                [*system, {"role": "user",
                           "content": _briefing(profile["stage"], compact=compact)}],
                schemas)
        rows.append({"role": name, "stage": profile["stage"],
                     "prompt": budget.tokens(prompt), "tools": budget.tokens(schemas),
                     "full": first(False), "compact": first(True)})
    planner = profiles.load_planner_profile()
    text, schemas = budget._planner_surface(planner)
    floor = budget.profile_floor(budget.PLANNER)
    rows.append({"role": budget.PLANNER, "stage": "-", "prompt": budget.tokens(text),
                 "tools": budget.tokens(schemas), "full": floor, "compact": floor})
    return rows


def render(rows) -> str:
    lines = [f"{'role':<22} {'stage':<15} {'prompt':>7} {'tools':>7} {'full':>7} {'compact':>8}"]
    for row in rows:
        lines.append(f"{row['role']:<22} {row['stage']:<15} {row['prompt']:>7}"
                     f" {row['tools']:>7} {row['full']:>7} {row['compact']:>8}")
    lines.append(f"(tokens, estimated as characters // 4; an answer needs"
                 f" max_output or {budget.OUTPUT_RESERVE} more)")
    return "\n".join(lines)


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    rows = measure()
    print(json.dumps(rows, indent=2) if "--json" in argv else render(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
