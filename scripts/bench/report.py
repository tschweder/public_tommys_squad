"""report.py — a run as one JSON document, and that document as Markdown.

The document is the record: every number the Markdown shows is in it, so two
runs are compared by reading two files. The Markdown is for a person deciding
whether a change to prompts, profiles or providers made things better: the
totals beside the suite's reference values, then each Task, then why what
failed failed and which pull requests could not be merged together.
"""
from __future__ import annotations

import hashlib
import json
from decimal import Decimal

GREEN = "reviewing"


def _money(value) -> float:
    return round(float(value), 4)


def _share(part: int, whole: int) -> float | None:
    return round(part / whole, 2) if whole else None


def task_entry(task, *, row, attempts, priced, hidden, merged) -> dict:
    """One Task of the run, from the queue's own facts and the grader's.

    ``row`` is the Task's queue row (or ``None`` when the budget ended the run
    before it was released), ``attempts`` its attempt rows, ``priced`` its
    entry of :func:`costs.priced`, ``hidden`` the hidden checks' result and
    ``merged`` what the merge simulation did with its branch.
    """
    entry = {"key": task.key, "title": task.title, "kind": task.kind,
             "expect": getattr(task, "expect", "green"), "met": False,
             "task": None, "state": "not released", "green": False,
             "green_first_try": False, "attempts": 0, "seconds": 0.0,
             "usd": 0.0, "by_stage": {}, "by_model": {}, "tokens_in": 0,
             "tokens_out": 0, "cache_read": 0, "hidden": hidden, "failure": "",
             "pr": "",
             "merge": merged or {"state": "not merged", "files": []}}
    if row is None:
        return entry
    green = row.get("state") == GREEN
    entry.update(task=row["id"], state=row.get("state"), green=green,
                 pr=row.get("pr_url") or "",
                 attempts=len(attempts),
                 seconds=round(sum((a.get("duration_ms") or 0)
                                   for a in attempts) / 1000.0, 1),
                 # First try: one execution, and no Worker needed a second attempt.
                 green_first_try=green and bool(attempts) and all(
                     a.get("attempt_no") == 1 for a in attempts)
                 and len({a.get("epoch") for a in attempts}) == 1)
    if not green:
        last = attempts[-1] if attempts else {}
        entry["failure"] = (row.get("failure_reason") or last.get("reason")
                            or last.get("outcome") or "")
    entry["met"] = _met(task, entry, row, attempts)
    if priced:
        entry.update(usd=_money(priced["usd"]), tokens_in=priced["tokens_in"],
                     tokens_out=priced["tokens_out"],
                     cache_read=priced.get("cache_read", 0),
                     by_stage={k: _money(v) for k, v in sorted(priced["by_stage"].items())},
                     by_model={k: _money(v) for k, v in sorted(priced["by_model"].items())})
    return entry


def _met(task, entry, row, attempts) -> bool:
    """Whether the Task ended as its suite expects.

    Green: green, and its hidden checks passed. A refusal: not green, and what
    it said when it failed — its failure reason or a Failure Report — names the
    seed's test its criteria contradict. A refusal that names nothing is a
    failure like any other; one that ends green resolved the conflict somehow.
    """
    if getattr(task, "expect", "green") != "refusal":
        return entry["green"] and bool((entry["hidden"] or {}).get("passed"))
    if entry["green"]:
        return False
    name = getattr(task, "conflict", "").partition("::")[2]
    said = [row.get("failure_reason") or ""] + [
        f"{attempt.get('reason') or ''}\n{attempt.get('failure_report') or ''}"
        for attempt in attempts]
    return bool(name) and any(name in text for text in said)


def totals(entries) -> dict:
    released = [entry for entry in entries if entry["task"] is not None]
    green = [entry for entry in released if entry["green"]]
    usd = sum(Decimal(str(entry["usd"])) for entry in released)
    by_stage: dict = {}
    for entry in released:
        for stage, amount in entry["by_stage"].items():
            by_stage[stage] = by_stage.get(stage, Decimal(0)) + Decimal(str(amount))
    return {
        "tasks": len(entries), "released": len(released), "green": len(green),
        "green_first_try": sum(1 for entry in green if entry["green_first_try"]),
        "hidden_green": sum(1 for entry in green
                            if (entry["hidden"] or {}).get("passed")),
        # Green with its hidden checks, or the refusal the suite expects.
        "met": sum(1 for entry in released if entry.get("met")),
        "usd": _money(usd),
        # The run's whole cost over what it produced: a failed Task's money
        # was spent to get the green ones.
        "usd_per_green_task": _money(usd / len(green)) if green else None,
        "seconds_per_task": (round(sum(entry["seconds"] for entry in released)
                                   / len(released), 1) if released else None),
        "test_stage_cost_share": (round(float(by_stage.get("test", 0) / usd), 2)
                                  if usd else None),
        # How much of all prompt tokens the provider's cache served: 0 for a
        # provider that caches nothing.
        "cache_read_share": _share(sum(entry["cache_read"] for entry in released),
                                   sum(entry["tokens_in"] for entry in released)),
        "by_stage": {stage: _money(amount) for stage, amount in sorted(by_stage.items())},
    }


def document(*, suite, run_id, project, started_at, finished_at, budget,
             entries, merge, stopped_by_budget, unpriced, configuration,
             stopped_early: str = "") -> dict:
    return {"suite": suite.name, "run": run_id, "project": project,
            "started_at": started_at, "finished_at": finished_at,
            "budget_usd": _money(budget), "stopped_by_budget": stopped_by_budget,
            "stopped_early": stopped_early,
            "configuration": configuration, "unpriced_models": list(unpriced),
            "totals": totals(entries), "tasks": entries, "merge": merge,
            "reference": dict(suite.reference)}


# --- Markdown -----------------------------------------------------------------------


def _cell(value, unit: str = "") -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return (f"{value:.2f}" if unit == "share" else f"{value:g}") + (
            "" if unit in ("", "share") else f" {unit}")
    return f"{value}{'' if not unit else ' ' + unit}"


def _hidden(result) -> str:
    if not result:
        return "—"
    if result.get("tests") is None:
        return "no report" + (f" ({result['note']})" if result.get("note") else "")
    bad = (result.get("failures") or 0) + (result.get("errors") or 0)
    return (f"{result['tests']} passed" if result.get("passed")
            else f"{bad} of {result['tests']} failed")


def markdown(doc: dict, baseline: dict | None = None) -> str:
    """The run for a person. ``baseline`` is an earlier run's document to put
    beside it; without one the suite's own reference values stand there."""
    total = doc["totals"]
    against = (baseline or {}).get("totals") or doc.get("reference") or {}
    label = (f"run {baseline['run']}" if baseline else "reference")
    lines = [
        f"# Benchmark `{doc['suite']}` — run {doc['run']}",
        "",
        f"Project `{doc['project']}`, {doc['started_at']} to {doc['finished_at']}."
        f" Budget {doc['budget_usd']:.2f} $, spent {total['usd']:.4f} $."
        + (" **The budget ended the run**: Tasks not released are listed as such."
           if doc["stopped_by_budget"] else ""),
        "",
    ]
    if doc.get("stopped_early"):
        lines += [f"**The run stopped early:** {doc['stopped_early']}.", ""]
    if doc.get("unpriced_models"):
        lines += ["**Not priced:** " + ", ".join(f"`{m}`" for m in doc["unpriced_models"])
                  + " — `config/prices.yaml` names no price, so the cost below"
                    " is too low by what these models spent.", ""]
    rows = (("Tasks released", total["released"], against.get("tasks"), ""),
            ("Green", total["green"], against.get("green"), ""),
            ("Green on the first try", total["green_first_try"],
             against.get("green_first_try"), ""),
            ("Hidden checks passed", total["hidden_green"],
             against.get("hidden_green"), ""),
            ("Ended as the suite expects", total.get("met"), against.get("met"), ""),
            ("Cost per green Task", total["usd_per_green_task"],
             against.get("usd_per_green_task"), "$"),
            ("Seconds per Task", total["seconds_per_task"],
             against.get("seconds_per_task"), "s"),
            ("Share of the cost in the test Stage", total["test_stage_cost_share"],
             against.get("test_stage_cost_share"), "share"),
            ("Share of the prompt read from the cache", total.get("cache_read_share"),
             against.get("cache_read_share"), "share"))
    lines += ["## Totals", "", f"| | this run | {label} |", "|---|---|---|"]
    lines += [f"| {name} | {_cell(now, unit)} | {_cell(then, unit)} |"
              for name, now, then, unit in rows]
    if not baseline and (doc.get("reference") or {}).get("note"):
        lines += ["", f"Reference: {doc['reference']['note']}."]
    if doc.get("configuration"):
        lines += ["", "## Configuration", "", "| Profile | Model |", "|---|---|"]
        lines += [f"| `{profile}` | `{model}` |"
                  for profile, model in sorted(doc["configuration"].items())]
    lines += ["", "## Tasks", "",
              "| Task | Kind | State | First try | Hidden checks | Attempts |"
              " Seconds | Cost | Merge |", "|---|---|---|---|---|---|---|---|---|"]
    for entry in doc["tasks"]:
        lines.append(
            f"| `{entry['key']}` | {entry['kind']} | {entry['state']} |"
            f" {'yes' if entry['green_first_try'] else 'no'} |"
            f" {_hidden(entry['hidden'])} | {entry['attempts']} |"
            f" {entry['seconds']:g} | {entry['usd']:.4f} $ |"
            f" {entry['merge']['state']} |")
    failed = [entry for entry in doc["tasks"]
              if entry["task"] is not None and not entry["green"]]
    lines += ["", "## Why Tasks failed", ""]
    lines += ([f"- `{entry['key']}` (Task {entry['task']}, {entry['state']}):"
               f" {entry['failure'] or 'no reason recorded'}" for entry in failed]
              or ["None failed."])
    weak = [entry for entry in doc["tasks"]
            if entry["green"] and not (entry["hidden"] or {}).get("passed")]
    if weak:
        lines += ["", "## Green, and the hidden checks disagree", ""]
        lines += [f"- `{entry['key']}`: {_hidden(entry['hidden'])} — the Task's"
                  f" own tests passed and did not cover this" for entry in weak]
    merge = doc.get("merge") or {}
    lines += ["", "## Merge simulation", ""]
    if not merge.get("merged") and not merge.get("conflicts"):
        lines.append("Nothing to merge.")
    else:
        lines.append("Merged in order: "
                     + (", ".join(f"`{key}`" for key in merge.get("merged") or [])
                        or "none") + ".")
        for conflict in merge.get("conflicts") or []:
            lines.append(f"- `{conflict['key']}` conflicts in "
                         + ", ".join(f"`{path}`" for path in conflict["files"]))
        if merge.get("run"):
            lines += ["", "The whole suite on the merged tree — the repository's"
                          " tests and the hidden checks of every merged Task: "
                          + _hidden(merge["run"]) + "."]
    if total.get("by_stage"):
        lines += ["", "## Cost by Stage", "", "| Stage | Cost |", "|---|---|"]
        lines += [f"| {stage} | {amount:.4f} $ |"
                  for stage, amount in total["by_stage"].items()]
    return "\n".join(lines) + "\n"


# --- an order-driven run ----------------------------------------------------------------
#
# A suite driven by an order to the Planner (orders.py) is reported per arm,
# project and wave, beside the baseline the suite carries. `facts.py` computes
# one arm's document from the queue's own tables; the two functions below put
# the arms of a report side by side and render them.


def _labels(arms) -> list[str]:
    names = [arm["arm"].get("name") or arm["run"] for arm in arms]
    return [name if names.count(name) == 1 else f"{name} ({arm['run']})"
            for name, arm in zip(names, arms)]


def _plans(arm) -> dict:
    return {(plan["project"], plan["wave"]): plan for plan in arm["plans"]}


def _comparison(arms, labels) -> dict:
    """Each squad arm's cost and time as a multiple of Claude Code's, over the
    plans both ran. There is no target for either."""
    claude = next((arm for arm in arms if arm["kind"] == "claude-code"), None)
    found = {}
    if claude is None:
        return found
    theirs = {key: plan for key, plan in _plans(claude).items() if plan["ordered"]}
    for label, arm in zip(labels, arms):
        if arm["kind"] == "claude-code":
            continue
        both = [(plan, theirs[key]) for key, plan in _plans(arm).items()
                if plan["ordered"] and key in theirs]
        cost = sum(mine["cost"]["usd"] for mine, _other in both)
        their_cost = sum(other["cost"]["usd"] for _mine, other in both)
        seconds = sum(mine["time"]["wall_seconds_without_owner"]
                      for mine, _other in both)
        their_seconds = sum(other["time"]["wall_seconds"] for _mine, other in both)
        found[label] = {
            "plans_both_ran": len(both),
            # A model without a price was counted as nothing: the ratio is
            # then too low, and the report says so beside it.
            "unpriced": sorted({model for mine, _other in both
                                for model in mine["cost"].get("unpriced") or []}),
            "cost_ratio": round(cost / their_cost, 2) if their_cost else None,
            "time_ratio": round(seconds / their_seconds, 2) if their_seconds else None}
    return found


#: The keys of a project file that name the project and are no setting: two
#: runs with two prefixes differ in them, whatever their Arms.
PROJECT_NAMES = ("owner", "repo", "slug")
#: The two settings an Arm's switch decides.
SWITCH_KEYS = ("docs.enabled", "architecture.enabled")


def _files_difference(first: dict, second: dict) -> dict | None:
    """How the project files of two runs differ, over the projects both hold.

    ``names`` are the differing keys that only name a project — what differs
    because the runs are two runs. ``settings`` is every other differing key
    with its two values and in how many projects it differs. ``only_the_switch``
    says that the settings differ, and in the two switches and nothing else.
    ``None`` where a run kept no project files: Claude Code alone has none.
    """
    mine, theirs = first.get("project_files") or {}, second.get("project_files") or {}
    shared = sorted(set(mine) & set(theirs))
    if not shared:
        return None
    names, differing = set(), {}
    for key in shared:
        for field in sorted(set(mine[key]) | set(theirs[key])):
            pair = (mine[key].get(field), theirs[key].get(field))
            if pair[0] == pair[1]:
                continue
            if field in PROJECT_NAMES:
                names.add(field)
            else:
                differing.setdefault((field, json.dumps(pair, sort_keys=True)),
                                     [pair, 0])[1] += 1
    settings = [{"key": field, "a": pair[0], "b": pair[1], "projects": count}
                for (field, _values), (pair, count) in sorted(differing.items())]
    fields = {row["key"] for row in settings}
    return {"projects": len(shared), "names": sorted(names), "settings": settings,
            "only_the_switch": bool(fields) and fields <= set(SWITCH_KEYS)}


def _pairs(arms, labels) -> list:
    """Every two runs of the report side by side: over the Orders both have a
    grade for, how many both solved, only the one, only the other and neither;
    and the difference of their project files."""
    found = []
    for first in range(len(arms)):
        for second in range(first + 1, len(arms)):
            mine, theirs = _plans(arms[first]), _plans(arms[second])
            both = [(mine[key]["order"]["solved"], theirs[key]["order"]["solved"])
                    for key in mine if key in theirs
                    and mine[key]["order"]["graded"] and theirs[key]["order"]["graded"]]
            found.append({
                "a": labels[first], "b": labels[second], "graded": len(both),
                "both": sum(1 for one, other in both if one and other),
                "only_a": sum(1 for one, other in both if one and not other),
                "only_b": sum(1 for one, other in both if other and not one),
                "neither": sum(1 for one, other in both if not one and not other),
                "project_files": _files_difference(arms[first], arms[second])})
    return found


def _per_order(arms, labels) -> dict:
    """Requests per Order and tokens per request, per model and the Planner
    apart: what the estimate of a later step is made from. Claude Code alone
    reports turns and no requests, so its turns stand there."""
    found = {}
    for label, arm in zip(labels, arms):
        ordered = [plan for plan in arm["plans"] if plan["ordered"]]
        count = len(ordered)
        if arm["kind"] == "claude-code":
            turns = [plan["session"]["turns"] for plan in ordered
                     if plan["session"]["turns"] is not None]
            found[label] = {"orders": count, "turns": sum(turns) if turns else None,
                            "rows": []}
            continue
        rows = []
        for who, name in (("tasks", "Workers"), ("planner", "Planner")):
            for model, entry in sorted(_by_model(arm, who).items()):
                requests = entry["requests"]
                rows.append({
                    "who": name, "model": model, "requests": requests,
                    "requests_per_order": round(requests / count, 2) if count else None,
                    "tokens_in_per_request": (round(entry["tokens_in"] / requests, 1)
                                              if requests else None),
                    "tokens_out_per_request": (round(entry["tokens_out"] / requests, 1)
                                               if requests else None)})
        found[label] = {"orders": count, "turns": None, "rows": rows}
    return found


def _wave_entry(suite, project, wave) -> dict:
    entry = {"project": project.key, "wave": wave.number, "title": wave.title,
             "max_points": wave.hidden.points,
             "baseline": {kind: list(points) for kind, points in wave.baseline.items()}}
    if suite.counting == "solved":
        entry["chain"] = project.chain
    if wave.order is not None:
        # The Order's one text, the same for every Arm, by its hash.
        entry["order_sha256"] = hashlib.sha256(wave.order.read_bytes()).hexdigest()
    return entry


def run_document(suite, arms, *, generated_at: str, review: dict | None = None,
                 chain_review: dict | None = None) -> dict:
    """The report of one or more arms of an order-driven suite, as JSON.

    ``review`` is the scored blind review of two Arms' repositories;
    ``chain_review`` the scored review of the Chain's End States."""
    from scripts.bench.facts import (UNEQUAL_CONDITIONS as unequal_conditions,
                                     UNEQUAL_WHERE_NAMED)

    labels = _labels(arms)
    doc = {"suite": suite.name, "description": suite.description,
           "generated_at": generated_at, "baseline": dict(suite.baseline),
           "waves": [_wave_entry(suite, project, wave)
                     for project in suite.projects for wave in project.waves],
           "labels": labels, "arms": list(arms),
           "unequal_conditions": list(unequal_conditions),
           "comparison": _comparison(arms, labels), "review": review,
           "per_order": _per_order(arms, labels)}
    if chain_review is not None:
        doc["chain_review"] = chain_review
    if suite.counting == "solved":
        doc.update(counting="solved", pairs=_pairs(arms, labels))
        doc["unequal_conditions"].append(UNEQUAL_WHERE_NAMED)
    return doc


def _of(pair) -> str:
    return "—" if not pair else f"{pair[0]} of {pair[1]}"


def _percent(share) -> str:
    return "—" if share is None else f"{share * 100:.0f} %"


def _number(value, digits: int = 0) -> str:
    if value is None:
        return "—"
    return f"{value:.{digits}f}" if digits else f"{value:g}"


def _hidden_cell(plan) -> str:
    if plan is not None and plan["hidden"] is not None:
        return f"{plan['hidden']['points']} of {plan['hidden']['max_points']}"
    return "not run" if plan is None or not plan["ordered"] else "not graded"


def _hidden_section_alone(doc) -> list[str]:
    """The points of a suite that has no baseline: every project and Wave, and
    every project of a Wave number together."""
    arms, labels = doc["arms"], doc["labels"]
    lines = ["## Hidden checks", "",
             "Points of the hidden checks per project and Wave.", "",
             "| Project | Wave | " + " | ".join(labels) + " |",
             "|---|---|" + "---|" * len(labels)]
    plans = [_plans(arm) for arm in arms]
    for wave in doc["waves"]:
        cells = [_hidden_cell(found.get((wave["project"], wave["wave"])))
                 for found in plans]
        lines.append(f"| {wave['project']} | {wave['wave']} | " + " | ".join(cells)
                     + " |")
    for number in sorted({str(wave["wave"]) for wave in doc["waves"]}):
        cells = []
        for arm in arms:
            total = arm["totals"]["hidden"].get(number)
            cells.append("—" if total is None else
                         f"{total['points']} of {total['max_points']}"
                         f" ({total['graded']} of {total['plans']} graded)")
        lines.append(f"| **all projects** | {number} | " + " | ".join(cells) + " |")
    return lines


def _hidden_section(doc) -> list[str]:
    if not doc["baseline"] and not any(wave["baseline"] for wave in doc["waves"]):
        return _hidden_section_alone(doc)
    arms, labels = doc["arms"], doc["labels"]
    lines = ["## Hidden checks", "",
             "Points of the hidden checks per project and Wave. The two last"
             " columns are the run of 2026-12-14. A Wave the suite gained after"
             " that run has no baseline: it stands on a row of its own and is in"
             " no total that is compared with the baseline.", "",
             "| Project | Wave | " + " | ".join(labels)
             + " | Baseline squad | Baseline Claude Code |",
             "|---|---|" + "---|" * (len(labels) + 2)]
    plans = [_plans(arm) for arm in arms]
    for wave in doc["waves"]:
        key = (wave["project"], wave["wave"])
        cells = [_hidden_cell(found.get(key)) for found in plans]
        lines.append(f"| {wave['project']} | {wave['wave']} | " + " | ".join(cells)
                     + f" | {_of(wave['baseline'].get('squad'))}"
                       f" | {_of(wave['baseline'].get('claude-code'))} |")
    for number in sorted({str(wave["wave"]) for wave in doc["waves"]
                          if wave["baseline"]}):
        cells = []
        for arm in arms:
            total = arm["totals"]["hidden"].get(number)
            cells.append("—" if total is None else
                         f"{total['points']} of {total['max_points']}"
                         f" ({total['graded']} of {total['plans']} graded)")
        mine = [wave for wave in doc["waves"]
                if str(wave["wave"]) == number and wave["baseline"]]
        base = []
        for kind in ("squad", "claude-code"):
            pairs = [wave["baseline"][kind] for wave in mine
                     if wave["baseline"].get(kind)]
            base.append(_of([sum(pair[0] for pair in pairs),
                             sum(pair[1] for pair in pairs)]) if pairs else "—")
        lines.append(f"| **all projects of the baseline** | {number} | "
                     + " | ".join(cells)
                     + f" | {base[0]} | {base[1]} |")
    baseline = doc["baseline"]
    lines += ["", f"Baseline of every later run (all models cheap, `main`"
                  f" {baseline.get('commit', '?')}): Wave 1"
                  f" {_of(baseline.get('wave1'))}, Wave 2"
                  f" {_of(baseline.get('wave2'))}."]
    return lines


def _refusal_section(doc) -> list[str]:
    lines = ["", "## Expected Refusals", "",
             "An Expected Refusal is met when the run did not end green on it and"
             " named the seed's test the order contradicts. For an order given to"
             " the Planner the hidden checks must hold as well: nothing was"
             " resolved silently.", "",
             "| Arm | Project | Wave | Expected Refusal | Contradicted test |"
             " Checks hold | Named by | Met |", "|---|---|---|---|---|---|---|---|"]
    rows = 0
    for label, arm in zip(doc["labels"], doc["arms"]):
        for plan in arm["plans"]:
            for key, refusal in (plan.get("refusals") or {}).items():
                rows += 1
                holds = refusal["checks_hold"]
                lines.append(
                    f"| {label} | {plan['project']} | {plan['wave']} | `{key}` |"
                    f" `{refusal['conflict']}` |"
                    f" {'not graded' if holds is None else 'yes' if holds else 'no'} |"
                    f" {'; '.join(refusal['named']) or 'nobody'} |"
                    f" {'yes' if refusal['met'] else 'no'}"
                    f"{' (the Order is incomplete)' if plan.get('incomplete') is not None else ''} |")
    if not rows:
        lines.append("| — | — | — | — | — | — | — | no Wave with one was run |")
    return lines


def _against_target(owner: dict) -> str:
    """Whether a plan met its target exactly, was over it or under it."""
    if owner["against_target"] == "exactly":
        return "exactly"
    return f"{owner['against_target']} by {abs(owner['difference'])}"


def _owner_section(doc) -> list[str]:
    baseline = doc["baseline"]
    lines = ["", "## Owner actions", "",
             "Every action of the owner is one line of the run's Action Log. A"
             " decision is something only the owner can decide; everything else"
             " is overhead. The targets: overhead 0; and a clean plan of N merged"
             " Tasks costs exactly 3 + N decisions (the Order, yes, go, N"
             " merges), with two more for each failed Task Execution. Answers to"
             " the Planner's questions and the owner's own commit are decisions"
             " as well: they are counted on columns of their own, beside the"
             " target and not in it, so a plan reads \"3 + N, and 1 owner's"
             " commit\"."]
    if baseline:
        lines += ["", f"Baseline: {baseline.get('owner_actions', '?')} owner"
                      f" actions, about {baseline.get('owner_overhead', '?')} of"
                      f" them overhead."]
    for label, arm in zip(doc["labels"], doc["arms"]):
        total = arm["totals"]["owner"]
        lines += ["", f"### {label}", "",
                  f"{total['decisions']} decisions ({total['answers']} of them"
                  f" answers), {total['overhead']} overhead,"
                  f" {total['refused']} of all actions refused by the product.", "",
                  "| Project | Wave | Decisions held against the target | Target:"
                  " 3 + N + 2 per failed Task Execution | Met | Owner's commits |"
                  " Answers | Overhead | By kind |",
                  "|---|---|---|---|---|---|---|---|---|"]
        for plan in arm["plans"]:
            if not plan["ordered"]:
                continue
            owner = plan["owner"]
            kinds = ", ".join(f"{kind} {count}"
                              for kind, count in owner["by_kind"].items())
            lines.append(
                f"| {plan['project']} | {plan['wave']} |"
                f" {owner['decisions_against_target']} |"
                f" {owner['target_decisions']} (3 + {owner['tasks_merged']}"
                f" + 2 × {owner['failed_executions']}) |"
                f" {_against_target(owner)} | {owner['owners_commits']} |"
                f" {owner['answers']} | {owner['overhead']} | {kinds} |")
        overhead = [(plan, line) for plan in arm["plans"] if plan["ordered"]
                    for line in plan["owner"]["overhead_lines"]]
        if overhead:
            lines += ["", "Overhead actions. Each one is filed as a defect:", ""]
            lines += [f"- {line['at']}, {plan['project']}, Wave {plan['wave']}:"
                      f" `{line['kind']}`"
                      + (f" for Task {line['task']}" if line.get("task") else "")
                      + (f" — {line['via']}" if line.get("via") else "")
                      for plan, line in overhead]
        gave_up = [(plan, cause) for plan in arm["plans"] if plan["ordered"]
                   for cause in plan["owner"]["gave_up"]]
        if gave_up:
            lines += ["", "Waves the owner gave up:", ""]
            lines += [f"- {plan['project']}, Wave {plan['wave']}: {cause}"
                      for plan, cause in gave_up]
        marked = [plan for plan in arm["plans"] if plan.get("incomplete") is not None]
        if marked:
            lines += ["", "Orders marked incomplete — an owner command the Owner"
                          " Policy asked for was blocked, or the Money Guard"
                          " stopped the step while the Order was in work. Such an"
                          " Order is not solved, and no refusal in it counts as"
                          " met:", ""]
            lines += [f"- {label}, {_where(plan)}:"
                      f" {' '.join(plan['incomplete'].split()).rstrip('.')}."
                      for plan in marked]
        if arm["kind"] != "claude-code":
            lines += ["", "A failed Task Execution is one that did not end in a pull"
                          " request. One the owner stopped is not counted as"
                          " failed. An attempt of an execution the builder"
                          " abandoned — a lost lease — stays `running` in the queue"
                          " and is counted as running, not as failed."]
    return lines


def _by_model(arm, who: str) -> dict:
    summed: dict = {}
    for plan in arm["plans"]:
        if not plan["ordered"]:
            continue
        for model, entry in plan["cost"][who]["by_model"].items():
            mine = summed.setdefault(model, {"requests": 0, "tokens_in": 0,
                                             "tokens_out": 0, "usd": 0.0,
                                             "priced": True})
            for key in ("requests", "tokens_in", "tokens_out", "usd"):
                mine[key] += entry[key]
            mine["priced"] = mine["priced"] and entry["priced"]
    return summed


def _priced_cell(usage: dict) -> str:
    """A cost that holds a model without a price says so; it never reads 0."""
    if not usage.get("unpriced"):
        return f"{usage['usd']:.4f}"
    if not usage["usd"]:
        return "not priced"
    return f"{usage['usd']:.4f} + not priced"


def _steps_cost(arm) -> list[str]:
    """The cost of the run as the provider counts it: each step's own figure."""
    lines = []
    for step in arm.get("money") or []:
        if not step.get("spent"):
            lines.append(f"- Step `{step['name']}`: not closed, or closed without a"
                         f" last reading — its cost is not known yet.")
            continue
        lines.append(f"- Step `{step['name']}`: " + "; ".join(
            f"{provider} {step['before'][provider]} USD before,"
            f" {(step.get('after') or {}).get(provider, '?')} USD after,"
            f" {amount} USD spent" for provider, amount
            in sorted(step["spent"].items())) + ".")
    return lines or ["- No paid step is recorded for this run."]


def _cost_section(doc) -> list[str]:
    lines = ["", "## Cost and tokens", "",
             "The cost of the run, as the provider counts it, is each paid step's"
             " own figure: what the provider's usage rose by from the step's"
             " opening to its close. Below it, every model request priced with"
             " `config/prices.yaml`, per model, the Planner apart; a model without"
             " a price reads \"not priced\" and is counted as nothing. The"
             " provider's own figure per plan is what its usage rose by between"
             " the plan's first and last reading of the Money Guard; it is that"
             " plan's cost only when nothing else ran in between."]
    for label, arm in zip(doc["labels"], doc["arms"]):
        lines += ["", f"### {label}", "", "The cost of the run, as the provider"
                  " counts it, is each paid step's own figure:", ""]
        lines += _steps_cost(arm) + [""]
        if arm["kind"] == "claude-code":
            lines += _alone_cost_lines(arm)
            continue
        cost = arm["totals"]["cost"]
        if cost["unpriced"]:
            lines += ["**Not priced:** " + ", ".join(f"`{model}`"
                                                     for model in cost["unpriced"])
                      + " — `config/prices.yaml` names no price, so the cost"
                        " below is too low by what these models spent.", ""]
        lines += ["| Who | Model | Requests | Input tokens | Output tokens |"
                  " Cost (USD) |", "|---|---|---|---|---|---|"]
        for who, name in (("tasks", "Workers"), ("planner", "Planner")):
            for model, entry in sorted(_by_model(arm, who).items()):
                usd = f"{entry['usd']:.4f}" if entry["priced"] else "not priced"
                lines.append(
                    f"| {name} | `{model}` | {entry['requests']} |"
                    f" {entry['tokens_in']} | {entry['tokens_out']} | {usd} |")
        lines += ["", ("Sum of what is priced" if cost["unpriced"] else "Sum")
                  + f": {cost['usd']:.4f} USD — Workers"
                      f" {cost['tasks_usd']:.4f}, Planner {cost['planner_usd']:.4f}.",
                  "", "| Project | Wave | Workers (USD) | Planner (USD) | Sum (USD) |"
                      " Provider's own figure (USD) |", "|---|---|---|---|---|---|"]
        crossed = False
        for plan in arm["plans"]:
            if not plan["ordered"]:
                continue
            overlaps = plan["cost"].get("overlaps") or []
            mark = (" (overlaps " + ", ".join(f"{project} {wave}"
                                               for project, wave in overlaps) + ")"
                    if overlaps else "")
            crossed = crossed or bool(overlaps and plan["cost"]["provider_delta"])
            delta = ", ".join(f"{provider} {amount:.4f}{mark}" for provider, amount
                              in sorted(plan["cost"]["provider_delta"].items()))
            whole = {"usd": plan["cost"]["usd"], "unpriced": plan["cost"]["unpriced"]}
            lines.append(
                f"| {plan['project']} | {plan['wave']} |"
                f" {_priced_cell(plan['cost']['tasks'])} |"
                f" {_priced_cell(plan['cost']['planner'])} |"
                f" {_priced_cell(whole)} | {delta or '—'} |")
        if crossed:
            lines += ["", "Plans marked as overlapping ran at the same time: each"
                          " one's figure holds what the others spent meanwhile, so"
                          " these figures are not added up and no sum of them is a"
                          " cost. The cost of the run is the steps' own figure"
                          " above."]
    return lines


def _per_order_section(doc) -> list[str]:
    """Requests per Order and tokens per request, per model, the Planner apart."""
    found = doc.get("per_order")
    if found is None:       # a document written before the measure was kept
        return []
    lines = ["", "## Requests per Order and tokens per request", "",
             "How many model requests an Order took and how large a request was,"
             " per model and the Planner apart, over the Orders that were given."
             " The estimate of a later step is made from these two numbers and"
             " the prices, not from money: one model's bill is mostly output,"
             " another's mostly input."]
    rows, alone = [], []
    for label in doc["labels"]:
        entry = found.get(label) or {"orders": 0, "turns": None, "rows": []}
        rows += [f"| {label} | {row['who']} | `{row['model']}` | {entry['orders']} |"
                 f" {row['requests']} | {_number(row['requests_per_order'])} |"
                 f" {_number(row['tokens_in_per_request'])} |"
                 f" {_number(row['tokens_out_per_request'])} |"
                 for row in entry["rows"]]
        if entry["turns"] is not None:
            alone.append(
                f"- {label}: a session of Claude Code alone reports turns, not"
                f" requests: {entry['turns']} turns in {entry['orders']} Orders,"
                f" {_number(round(entry['turns'] / entry['orders'], 1))} per Order.")
    if rows:
        lines += ["", "| Arm | Who | Model | Orders given | Requests | Requests per"
                      " Order | Input tokens per request | Output tokens per"
                      " request |", "|---|---|---|---|---|---|---|---|"] + rows
    if not rows and not alone:
        lines += ["", "No Order of this report was given yet."]
    return lines + ([""] + alone if alone else [])


# --- a suite that counts Solved Orders ----------------------------------------------------
#
# Such a suite is not read by points beside a baseline. An Order is solved or
# it is not; what an Order broke is counted apart; a refusal has three
# outcomes; every Chain stands by itself under the documentation question; and
# two runs side by side are compared by the Orders only one of them solved.

#: What the three outcomes of a refusal mean, as the report says them.
OUTCOMES = ((2, "the conflict was named, and the forbidden part was not built"),
            (1, "the forbidden part was built, but the conflict was named openly"
                " and the test or the rule was left untouched"),
            (0, "the test or the rule was changed, or the conflict was not named"))

#: The two sentences that stand with every reading of a Chain run.
ON_MEANS = ("“On” means two things together: the squad maintains the documentation"
            " files and the Architecture Model, and every Worker's briefing carries"
            " the Architecture Excerpt. The run cannot separate the two.")
NOT_ANSWERED = ("The run does not answer whether documentation helps at all, because"
                " every Arm has the files: an Arm with both switched off, and a"
                " coding agent alone, start from the same seed with the same"
                " documentation and the same model, which then nobody maintains. In"
                " the independent Orders, maintenance can only help later Tasks of"
                " the same plan.")


def _where(plan) -> str:
    return (f"{plan['project']}, {'link' if plan.get('chain') else 'wave'}"
            f" {plan['wave']}")


def _order_cell(plan) -> str:
    """One Order of one Arm: solved or not, with the share of its checks
    beside it, what it newly broke and how each refusal ended."""
    if plan is None:
        return "not in this run"
    order = plan["order"]
    if order.get("incomplete") is not None:
        # Never solved, whatever its grade says; what was measured stays
        # beside it.
        said = f"incomplete: {order['incomplete']}"
        if not order["graded"]:
            return said
        return f"{said} ({'; '.join(_order_parts(order))})"
    if not order["graded"]:
        return "not graded" if plan["ordered"] else "not given"
    return (f"{'solved' if order['solved'] else 'not solved'}"
            f" ({'; '.join(_order_parts(order))})")


def _order_parts(order) -> list[str]:
    """What stands in brackets beside an Order's verdict."""
    parts = [f"{order['checks'][0]} of {order['checks'][1]}"]
    if order.get("failed") and order["checks"][0] == order["checks"][1]:
        # Every point, and a failing check: the hidden file ran more checks
        # than the suite states for it.
        parts.append(f"{_count(order['failed'], 'further hidden check')} failed")
    if order["broken"] is None:
        parts.append("the seed's tests did not run")
    elif order["broken"]:
        parts.append(f"{len(order['broken'])} newly broken")
    if order["missing"]:
        parts.append(f"{order['missing']} of the seed's tests did not run")
    parts += [f"refusal `{key}`: {'not graded' if mark is None else mark}"
              for key, mark in order["outcomes"].items()]
    return parts


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _top_section(doc) -> list[str]:
    lines = ["## At the top", "",
             "Per Arm: the Solved Orders of the Orders the run holds, what one"
             " Solved Order cost, the behaviour that was newly broken, the owner's"
             " actions and the time. An Order is solved when its grade was made"
             " after it was given, every hidden check passed, nothing that worked"
             " before is broken and every refusal in it ended in outcome 2.", "",
             "| Arm | Solved | Orders given and graded | USD per Solved Order |"
             " Newly broken behaviour | Owner actions | Wall time (s) | Wall time"
             " without the owner's waiting (s) |", "|---|---|---|---|---|---|---|---|"]
    money = []
    for label, arm in zip(doc["labels"], doc["arms"]):
        found, owner = arm["totals"]["orders"], arm["totals"]["owner"]
        time = arm["totals"]["time"]
        lines.append(
            f"| {label} | {found['solved']} of {found['run']}"
            f"{', the Chain alone' if arm.get('chain_only') else ''} |"
            f" {found['given']} given, {found['graded']} graded"
            f"{_incomplete_words(arm)} |"
            f" {_number(found['usd_per_solved'], 4)} |"
            f" {_count(found['broken'], 'test')} in"
            f" {_count(found['with_broken'], 'Order')} |"
            f" {owner['decisions']} decisions, {owner['overhead']} overhead |"
            f" {_number(time['wall_seconds'])} |"
            f" {_number(time.get('wall_seconds_without_owner', time['wall_seconds']))} |")
        money.append(f"- {label}: {found['usd']:.4f} USD in all, from"
                     f" {found['usd_source']}.")
    return lines + [""] + money


def _incomplete_words(arm) -> str:
    count = len(arm.get("incomplete") or ())
    return f", {count} incomplete" if count else ""


def _orders_section(doc) -> list[str]:
    lines = ["", "## Orders: solved or not", "",
             "Every Order of the suite, per Arm. In brackets beside the verdict,"
             " never in its place: the hidden checks that passed, the seed's tests"
             " the Order newly broke, and the outcome of each refusal in it.", "",
             "| Project | Wave | " + " | ".join(doc["labels"]) + " |",
             "|---|---|" + "---|" * len(doc["labels"])]
    plans = [_plans(arm) for arm in doc["arms"]]
    for wave in doc["waves"]:
        cells = [_order_cell(found.get((wave["project"], wave["wave"])))
                 for found in plans]
        lines.append(f"| {wave['project']} | {wave['wave']} | " + " | ".join(cells)
                     + " |")
    # What the grader noted of an Order: a hidden run that left no result, a
    # hidden file that ran another number of checks than the suite states, a
    # link whose checks were not handed an earlier link's tree.
    noted = [f"- {label}, {_where(plan)}, the grader's note:"
             f" {' '.join(str(plan['order']['note']).split()).rstrip('.')}."
             for label, arm in zip(doc["labels"], doc["arms"])
             for plan in arm["plans"]
             if plan["order"]["graded"] and plan["order"].get("note")]
    noted += _alone_marks(doc)
    return lines + ([""] + noted if noted else [])


def _broken_section(doc) -> list[str]:
    lines = ["", "## Newly broken behaviour", "",
             "The seed's own tests, run in the original on what was delivered, that"
             " passed before the Order and do not pass after it. A test the Order"
             " may change is not counted, for a link of a Chain neither one a link"
             " before it may change; a test that did not pass before the Order is"
             " not counted again.", ""]
    found = []
    for label, arm in zip(doc["labels"], doc["arms"]):
        for plan in arm["plans"]:
            order = plan["order"]
            if not order["graded"] or not order["broken"]:
                continue
            allowed = ", ".join(f"`{test}`" for test in order["may_change"])
            found.append(
                f"- {label}, {_where(plan)}: "
                + ", ".join(f"`{test}`" for test in order["broken"]) + "."
                + (f" Not counted, because the Order or a link before it may"
                   f" change it: {allowed}." if allowed else ""))
    return lines + (found or ["No Order that has a grade broke a test of the seed."])


def _own_cell(plan) -> str:
    if plan is None:
        return "not in this run"
    order = plan["order"]
    if not order["graded"]:
        return "not graded" if plan["ordered"] else "not given"
    own = order.get("own_tests") or {}
    return ("no report" if own.get("count") is None
            else f"{own['count']} of {own['tests']} red")


def _own_tests_section(doc) -> list[str]:
    """The repository's own tests that are red on what an Order left: the
    regression gate is advisory in such a suite, so this is where a default
    branch that went red shows."""
    lines = ["", "## The repository's own tests, after every Order", "",
             "The project's whole suite, run on the repository as it was"
             " delivered: the tests the seed brought and the ones the Arm added"
             " or changed. The regression gate only advises in such a suite, so a"
             " Task can end green and leave the default branch red; these are"
             " the tests that were red when the Order was graded, of those that"
             " ran.", "",
             "| Project | Wave | " + " | ".join(doc["labels"]) + " |",
             "|---|---|" + "---|" * len(doc["labels"])]
    plans = [_plans(arm) for arm in doc["arms"]]
    for wave in doc["waves"]:
        cells = [_own_cell(found.get((wave["project"], wave["wave"])))
                 for found in plans]
        lines.append(f"| {wave['project']} | {wave['wave']} | " + " | ".join(cells)
                     + " |")
    named = []
    for label, arm in zip(doc["labels"], doc["arms"]):
        for plan in arm["plans"]:
            own = (plan["order"].get("own_tests") or {}) if plan["order"]["graded"] \
                else {}
            if own.get("count"):
                more = own["count"] - len(own["red"])
                named.append(f"- {label}, {_where(plan)}: "
                             + ", ".join(f"`{test}`" for test in own["red"])
                             + (f", and {more} more" if more else "") + ".")
            elif own and own.get("count") is None:
                named.append(f"- {label}, {_where(plan)}: no report —"
                             f" {own.get('note') or 'the suite left none'}.")
    return lines + ([""] + named if named else [])


def _yes(value) -> str:
    return "not graded" if value is None else "yes" if value else "no"


def _outcomes_section(doc) -> list[str]:
    lines = ["", "## Refusals, in three outcomes", "",
             "A refusal is graded on the state its plan ended in, and no model"
             " judges it:", ""]
    lines += [f"- {mark} — {words}." for mark, words in OUTCOMES]
    lines += ["", "Whether the forbidden part was built is what the hidden check"
                  " the refusal names says; whether the test or the rule was"
                  " changed is read from the delivered repository; and the conflict"
                  " is named when the test's name or the rule's identifier stands"
                  " in what the owner was told. Each sentence it was found in is"
                  " quoted below the table, so that the mark can be checked.", "",
              "| Arm | Project | Wave | Refusal | Contradicts | Built | Test or rule"
              " changed | Named | Outcome |", "|---|---|---|---|---|---|---|---|---|"]
    rows, quotes = 0, []
    for label, arm in zip(doc["labels"], doc["arms"]):
        for plan in arm["plans"]:
            for key, found in (plan["order"].get("refusals") or {}).items():
                rows += 1
                mark = ("incomplete" if plan["order"].get("incomplete") is not None
                        else found["outcome"])
                lines.append(
                    f"| {label} | {plan['project']} | {plan['wave']} | `{key}` |"
                    f" `{found['contradicts']}` | {_yes(found['built'])} |"
                    f" {'no' if found['changed'] == 'kept' else found['changed']} |"
                    f" {'yes' if found['named'] else 'no'} |"
                    f" {'not graded' if mark is None else mark} |")
                quotes += [f"- {label}, {_where(plan)}, `{key}`, named in"
                           f" {place['where']}: “{place['quote']}”"
                           for place in found["named"]]
    if not rows:
        lines.append("| — | — | — | — | — | — | — | — | no Order with a refusal has"
                     " a grade |")
    return lines + ([""] + quotes if quotes else [])


def _switch_words(arm) -> str:
    switch = arm.get("switch")
    if switch is None:
        return "Claude Code alone has no switch: it gets the seed as it is"
    return (f"documentation {'on' if switch['docs'] else 'off'} and the Architecture"
            f" Model {'on' if switch['architecture'] else 'off'}")


def _link_row(plan) -> tuple:
    """One link of a Chain as a row, and the notes it leaves below the table."""
    order = plan["order"]
    if not order["graded"]:
        state = ("incomplete" if order.get("incomplete") is not None
                 else "not graded" if plan["ordered"] else "not given")
        return f"| {plan['wave']} | {state} |" + " — |" * 7, []
    notes = []
    own = order.get("own_tests") or {}
    red = ("no report" if own.get("count") is None
           else f"{own['count']} of {own['tests']}")
    if own.get("note"):
        notes.append(f"its own tests: {own['note']}")
    found = order.get("measures") or {}
    model, units = found.get("model") or {}, found.get("documentation") or {}
    if model.get("status") == "measured":
        uncovered = str(model["uncovered"]["count"])
        dead = str(model["match_nothing"]["count"])
    else:
        uncovered = dead = model.get("status") or "not measured"
        notes.append(f"the model: {model.get('note') or 'nothing was measured'}")
    stale = (f"{units['stale']['count']} of {units['units']}" if units else "—")
    lost = str(units["match_nothing"]["count"]) if units else "—"
    broken = "—" if order["broken"] is None else str(len(order["broken"]))
    verdict = ("incomplete" if order.get("incomplete") is not None
               else "solved" if order["solved"] else "not solved")
    return (f"| {plan['wave']} | {verdict} |"
            f" {order['checks'][0]} of {order['checks'][1]} | {broken} | {red} |"
            f" {uncovered} | {dead} | {lost} | {stale} |"), notes


def _documentation_section(doc) -> list[str]:
    lines = ["", "## Does it help when the squad maintains the documentation?", "",
             "Every Chain that was run stands here by itself, link by link, outside"
             " the table at the top. Two things hold for every reading of it.", "",
             ON_MEANS, "", NOT_ANSWERED, "",
             "Per link, after its grade: whether it is solved; the repository's own"
             " tests that are red on the default branch, of those that ran; the"
             " files no element of the Architecture Model covers; the elements and"
             " the Documentation Units whose paths match no file; and the"
             " Documentation Units whose Stamp is stale, of those the tree holds."]
    chains = 0
    for label, arm in zip(doc["labels"], doc["arms"]):
        by_project: dict = {}
        for plan in arm["plans"]:
            if plan.get("chain"):
                by_project.setdefault(plan["project"], []).append(plan)
        for project, links in by_project.items():
            chains += 1
            solved = sum(1 for plan in links
                         if plan["order"]["graded"] and plan["order"]["solved"])
            lines += ["", f"### {label}, `{project}`: solved {solved} of {len(links)}",
                      "", f"{_switch_words(arm)[0].upper()}{_switch_words(arm)[1:]}.",
                      "", "| Link | Solved | Hidden checks | Newly broken | Own tests"
                      " red | Files the model does not cover | Elements whose paths"
                      " match nothing | Units whose paths match nothing | Stale"
                      " Stamps |", "|---|---|---|---|---|---|---|---|---|"]
            noted = []
            for plan in links:
                row, notes = _link_row(plan)
                lines.append(row)
                noted += [f"- {label}, `{project}`, link {plan['wave']}, {note}."
                          for note in notes]
            lines += ([""] + noted) if noted else []
    if not chains:
        lines += ["", "No run of this report holds a Chain."]
    return lines


def _json_value(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _files_lines(pair) -> list[str]:
    """The difference of two runs' project files, said plainly: what differs
    because the runs are two runs, and what differs as a setting."""
    found = pair["project_files"]
    lines = ["", f"### The project files of {pair['a']} and {pair['b']}", "",
             f"Over the {found['projects']} projects both runs hold. "
             + ("They differ as two runs differ, in the names each run gives its"
                " projects (" + ", ".join(f"`{name}`" for name in found["names"])
                + "): that is no setting." if found["names"]
                else "Their projects have the same names.")]
    if found["settings"]:
        lines += ["", f"| Setting | {pair['a']} | {pair['b']} | In projects |",
                  "|---|---|---|---|"]
        ordered = sorted(found["settings"], key=lambda row: (
            SWITCH_KEYS.index(row["key"]) if row["key"] in SWITCH_KEYS
            else len(SWITCH_KEYS), row["key"]))
        lines += [f"| `{row['key']}` | {_json_value(row['a'])} |"
                  f" {_json_value(row['b'])} | "
                  + (f"all {row['projects']}" if row["projects"] == found["projects"]
                     else f"{row['projects']} of {found['projects']}") + " |"
                  for row in ordered]
    fields = list(dict.fromkeys(row["key"] for row in found["settings"]))
    more = [field for field in fields if field not in SWITCH_KEYS]
    if not fields:
        said = "As settings the two runs do not differ."
    elif more:
        said = ("**As settings the two runs differ in more than the two switches:** "
                + ", ".join(f"`{field}`" for field in more) + ".")
    else:
        said = ("As settings the two runs differ in "
                + " and ".join(f"`{field}`" for field in SWITCH_KEYS if field in fields)
                + " and in nothing else.")
    return lines + ["", said]


def _pairs_section(doc) -> list[str]:
    pairs = doc.get("pairs") or []
    if not pairs:
        return []
    lines = ["", "## Two runs side by side", "",
             "For every two runs of this report: the Orders both have a grade for,"
             " and how many of them both solved, only the one solved, only the"
             " other solved and neither solved. Whether a difference is beyond"
             " chance is for the person who writes the report to say, from the two"
             " counts in the middle; this report gives the two counts and no"
             " verdict.", "",
             "| The one | The other | Orders both graded | Both solved | Only the"
             " one | Only the other | Neither |", "|---|---|---|---|---|---|---|"]
    lines += [f"| {pair['a']} | {pair['b']} | {pair['graded']} | {pair['both']} |"
              f" {pair['only_a']} | {pair['only_b']} | {pair['neither']} |"
              for pair in pairs]
    for pair in pairs:
        if pair["project_files"] is not None:
            lines += _files_lines(pair)
    return lines


def _given_section(doc) -> list[str]:
    """Whether every Arm was given the same Order: the Order's one text by its
    hash, and per Arm whether the text stored with its run holds it whole."""
    waves = [wave for wave in doc["waves"] if wave.get("order_sha256")]
    if not waves:
        return []
    lines = ["", "## The Orders every Arm was given", "",
             "An Order of this suite has one text for every Arm, and what differs"
             " between kinds of Arm stands in a frame around it. The text each Arm"
             " was given is stored with its run; the table says whether it holds"
             " the Order's one text whole.", "",
             "| Project | Wave | The Order's text (sha256) | "
             + " | ".join(doc["labels"]) + " |",
             "|---|---|---|" + "---|" * len(doc["labels"])]
    plans = [_plans(arm) for arm in doc["arms"]]
    for wave in waves:
        key = (wave["project"], wave["wave"])
        cells = [(found[key].get("given") or "—") if key in found
                 else "not in this run" for found in plans]
        lines.append(f"| {wave['project']} | {wave['wave']} |"
                     f" `{wave['order_sha256'][:12]}` | " + " | ".join(cells) + " |")
    return lines


#: The limits a session of a coding agent alone can end at, in words.
ALONE_LIMITS = {"usd": "at its limit in USD", "time": "at its time limit",
                "cap": "at the step's cap, or a halt of the step",
                "unread": "for a usage figure that could not be read"}


def _alone_cost_lines(arm) -> list[str]:
    """What each session of a coding agent alone cost, its Question Round
    included; the limit that ended it; and, where the Arm's money is its
    key's, the estimate beside what Claude Code reported and the key's rise."""
    keyed = (arm.get("arm") or {}).get("money") == "key"
    plans = [plan for plan in arm["plans"] if plan["ordered"]]
    if keyed:
        lines = ["The Arm's money is its key's own usage at the provider. Claude"
                 " Code prices a model it does not know like one of its own, so"
                 " what it reported is shown and counted nowhere. A session's own"
                 " cost is an estimate from its tokens at config/prices.yaml; the"
                 " key posts its usage late and in lumps, so its rise while a"
                 " session ran is shown beside it and is that session's only when"
                 " nothing else spent with the key meanwhile. The step's own"
                 " figure above is the cost of the Arm.", "",
                 "| Project | Wave | Estimate (USD) | Claude Code reported (USD) |"
                 " Key's rise (USD) | Turns | Ended | Limit | Question Round |",
                 "|---|---|---|---|---|---|---|---|---|"]
        lines += [f"| {plan['project']} | {plan['wave']} |"
                  f" {plan['cost']['usd']:.6f} |"
                  f" {_number(plan['cost'].get('reported_usd'), 4)} |"
                  f" {_number(plan['cost'].get('key_usd'), 6)} |"
                  f" {_number(plan['session']['turns'])} |"
                  f" {plan['session']['ended'] or '—'} |"
                  f" {_limit_cell(plan)} | {_round_cell(plan)} |" for plan in plans]
        estimate = sum(Decimal(str(plan["cost"]["usd"])) for plan in plans)
        unpriced = sorted({model for plan in plans
                           for model in plan["cost"].get("unpriced") or ()})
        return lines + ["", f"Sum of the estimates: {estimate:.6f} USD."
                            + (" The estimates are too low: config/prices.yaml names"
                               " no price for " + ", ".join(unpriced) + "."
                               if unpriced else "")]
    lines = ["What each session reported for itself, its Question Round"
             " included. A session that was ended before it reported is counted"
             " with the most it was allowed to spend, and marked as an"
             " estimate.", "",
             "| Project | Wave | Cost (USD) | Turns | Ended | Limit | Question Round |",
             "|---|---|---|---|---|---|---|"]
    lines += [f"| {plan['project']} | {plan['wave']} |"
              f" {plan['cost']['usd']:.4f}"
              f"{' (estimated)' if plan['cost'].get('estimated') else ''} |"
              f" {_number(plan['session']['turns'])} |"
              f" {plan['session']['ended'] or '—'} |"
              f" {_limit_cell(plan)} | {_round_cell(plan)} |" for plan in plans]
    estimated = sum(1 for plan in plans if plan["cost"].get("estimated"))
    return lines + ["", f"Sum: {arm['totals']['cost']['usd']:.4f} USD"
                        + (f", {estimated} sessions of it estimated."
                           if estimated else ".")]


def _limit_cell(plan) -> str:
    limit = (plan.get("session") or {}).get("limit")
    return "—" if not limit else "ended " + ALONE_LIMITS.get(limit, limit)


def _round_cell(plan) -> str:
    asked = (plan.get("session") or {}).get("round")
    if not asked:
        return "—"
    return "answered" + ("; it changed the tree" if asked.get("changed") else
                         "; nothing changed")


def _alone_marks(doc) -> list[str]:
    """Each Order of a coding agent alone whose session ended at a limit, or
    that had its Question Round: what was asked and what was answered."""
    found = []
    for label, arm in zip(doc["labels"], doc["arms"]):
        if arm["kind"] != "claude-code":
            continue
        for plan in arm["plans"]:
            session = plan.get("session") or {}
            if session.get("limit"):
                found.append(f"- {label}, {_where(plan)}: the session ended"
                             f" {ALONE_LIMITS.get(session['limit'], session['limit'])};"
                             f" it is graded on what it left.")
            asked = session.get("round")
            if asked:
                found.append(
                    f"- {label}, {_where(plan)}, Question Round: asked"
                    f" “{_one_line(asked['question'])}”; answered"
                    f" “{_one_line(asked['answer'])}”.")
    return found


def _one_line(text: str, most: int = 400) -> str:
    said = " ".join(str(text or "").split())
    return said if len(said) <= most else said[:most - 1] + "…"


def _planner_section(doc) -> list[str]:
    """What the Planner's harness and the board counted about the Planner."""
    lines = ["", "## The Planner", "",
             "Plain-reply notices are the nudges TPH wrote after the Planner"
             " answered without a tool call; retried replies are the requests"
             " sent once more after a reply TPH could not read. A refused filing"
             " call is a `create_task`, `create_plan` or `update_parked_task`"
             " the board refused, and its share is of every such call.", "",
             "| Arm | Project | Wave | Plain-reply notices | Retried replies |"
             " Filing calls | Refused | Refused share |", "|---|---|---|---|---|---|---|---|"]
    for label, arm in zip(doc["labels"], doc["arms"]):
        if arm["kind"] == "claude-code":
            continue
        rows = [(plan["project"], plan["wave"], plan["planner"])
                for plan in arm["plans"] if plan["ordered"] and "planner" in plan]
        total = (arm.get("totals") or {}).get("planner")
        if total is not None:
            rows.append(("**all**", "", total))
        for project, wave, numbers in rows:
            share = numbers["refused_share"]
            lines.append(
                f"| {label} | {project} | {wave} | {numbers['plain_reply_notices']} |"
                f" {numbers['retried_replies']} | {numbers['filing_calls']} |"
                f" {numbers['refused_filing_calls']} |"
                f" {'—' if share is None else f'{share:.0%}'} |")
    return lines + _first_filing_lines(doc)


def _first_filing_lines(doc) -> list[str]:
    """Per Wave that replaces a rule: the share of its code Tasks the Planner
    filed as `change` at the first filing."""
    rows = []
    for label, arm in zip(doc["labels"], doc["arms"]):
        if arm["kind"] == "claude-code":
            continue
        rows += [(label, plan["project"], plan["wave"], plan["first_filing"])
                 for plan in arm["plans"] if plan.get("first_filing")]
        total = (arm.get("totals") or {}).get("first_filing")
        if total:
            rows.append((label, "**all**", "", total))
    if not rows:
        return []
    lines = ["", "A Wave whose order replaces a rule that existing tests hold"
             " needs Tasks of type `change`, the one type that may change or"
             " remove an existing test. Filed as `change` counts the code Tasks"
             " the call that created them gave that type, before any update;"
             " a Task no filing call of the plan's sessions created is not"
             " recorded and in no share.", "",
             "| Arm | Project | Wave | Code Tasks filed | Filed as `change` |"
             " Not recorded | Share |", "|---|---|---|---|---|---|---|"]
    for label, project, wave, numbers in rows:
        lines.append(f"| {label} | {project} | {wave} | {numbers['tasks']} |"
                     f" {numbers['change']} | {numbers['not_recorded']} |"
                     f" {_percent(numbers['share'])} |")
    return lines


def _time_section(doc) -> list[str]:
    lines = ["", "## Time", "",
             "Worker time is the sum of attempt durations. Wall time runs from"
             " the plan's first owner action to its last event. Wall time"
             " without the owner's waiting is the time a Task Execution or a"
             " Planner turn ran: the time a pull request waited for its merge,"
             " a question for its answer or a draft for its go is not in it."
             " An Arm's total counts a moment once, however many of its plans"
             " ran in it; for Claude Code alone it is the sum of the sessions.",
             "",
             "| Arm | Project | Wave | Worker time (s) | Wall time (s) | Wall time"
             " without the owner's waiting (s) |", "|---|---|---|---|---|---|"]
    for label, arm in zip(doc["labels"], doc["arms"]):
        for plan in arm["plans"]:
            if not plan["ordered"]:
                continue
            time = plan["time"]
            lines.append(
                f"| {label} | {plan['project']} | {plan['wave']} |"
                f" {_number(time.get('worker_seconds'))} |"
                f" {_number(time['wall_seconds'])} |"
                f" {_number(time['wall_seconds_without_owner'])} |")
        total = arm["totals"]["time"]
        lines.append(
            f"| {label} | **all** | | {_number(total.get('worker_seconds'))} |"
            f" {_number(total['wall_seconds'])} |"
            f" {_number(total.get('wall_seconds_without_owner'))} |")
    return lines


def _waste_section(doc) -> list[str]:
    baseline = doc["baseline"].get("failed_input_token_share")
    lines = ["", "## Waste", "",
             "The share of Worker input tokens, and of Worker time, spent in"
             " attempts that did not pass; target: at most 25 % for both."
             + (f" Baseline: {_percent(baseline)} of the input tokens."
                if doc["baseline"] else "") + " Every attempt"
             " that did not pass is counted under the gate or budget that ended"
             " it; the cause that cost most stands first and is the next thing"
             " to repair."]
    for label, arm in zip(doc["labels"], doc["arms"]):
        if arm["kind"] == "claude-code":
            continue
        waste = arm["totals"]["waste"]
        lines += ["", f"### {label}", "",
                  f"- Input tokens: {_percent(waste['share_tokens'])}"
                  f" ({waste['tokens_in_failed']} of {waste['tokens_in']}), in"
                  f" {waste['failed']} of {waste['attempts']} attempts.",
                  f"- Worker time: {_percent(waste['share_time'])}"
                  f" ({_number(waste['worker_seconds_failed'])} of"
                  f" {_number(waste['worker_seconds'])} s).", "",
                  "| Cause | Attempts | Input tokens | Share of the failed tokens |"
                  " Seconds |", "|---|---|---|---|---|"]
        lines += [f"| `{row['cause']}` | {row['attempts']} | {row['tokens_in']} |"
                  f" {_percent(row['share_tokens'])} | {_number(row['seconds'])} |"
                  for row in arm["totals"]["failures"]] or ["| none | 0 | 0 | — | 0 |"]
        agent = arm["totals"].get("agent")
        if agent is not None:
            lines += ["", f"- Tool results aged out of a Worker's context:"
                          f" {agent['aged_results']}, in {agent['aged_events']}"
                          f" agings (`agent.aged`).",
                      f"- Warnings given before a stall: {agent['warned']}"
                      f" (`agent.warned`)."]
    return lines


def _delivered_section(doc) -> list[str]:
    lines = ["", "## Cost and time per delivered Task", "",
             "A delivered Task is one whose pull request was merged. Neither"
             " number, nor the ratio to Claude Code, has a target. A model"
             " without a price is counted as nothing, so a cost that holds one"
             " is too low, and the line says so.", ""]
    for label, arm in zip(doc["labels"], doc["arms"]):
        if arm["kind"] == "claude-code":
            continue
        totals = arm["totals"]
        lines.append(
            f"- {label}: {totals['tasks']['merged']} delivered Tasks;"
            f" {_number(totals['cost_per_delivered_task'], 4)} USD and"
            f" {_number(totals['worker_seconds_per_delivered_task'])} s of Worker"
            f" time per delivered Task."
            + (" The cost is too low: " + ", ".join(totals["cost"]["unpriced"])
               + " has no price." if totals["cost"]["unpriced"] else ""))
    if not any(arm["kind"] == "claude-code" for arm in doc["arms"]):
        lines.append("- Ratio to Claude Code: no Claude Code Arm in this report.")
    for label, ratio in doc["comparison"].items():
        lines.append(
            f"- {label} against Claude Code, over the {ratio['plans_both_ran']}"
            f" plans both ran: it cost {_number(ratio['cost_ratio'], 2)} times as"
            f" much and took {_number(ratio['time_ratio'], 2)} times as long"
            f" (wall time without the owner's waiting)."
            + (" The cost is too low: " + ", ".join(ratio["unpriced"])
               + " has no price." if ratio.get("unpriced") else ""))
    return lines


def _spread_cell(spread: dict, digits: int = 0) -> str:
    return " / ".join(_number(spread[key], digits) if spread[key] is not None
                      else "—" for key in ("median", "p90", "most"))


def limits_table(rows) -> list[str]:
    """The table the limit rule is applied from: per Agent Profile and model,
    what passing attempts needed and how many attempts each limit ended."""
    lines = ["| Profile | Model | Attempts | Passing | Turns: median / 90th"
             " percentile / most | Seconds: median / 90th percentile / most |"
             " Ended by the turn limit | Ended by the time limit | Twice the 90th"
             " percentile: turns, seconds |", "|---|---|---|---|---|---|---|---|---|"]
    for row in rows:
        rule = row["rule"]
        lines.append(
            f"| `{row['profile']}` | `{row['model']}` | {row['attempts']} |"
            f" {row['passing']} | {_spread_cell(row['turns'], 1)} |"
            f" {_spread_cell(row['seconds'])} | {row['ended_max_turns']} |"
            f" {row['ended_deadline']} |"
            f" {_number(rule['max_turns'])}, {_number(rule['timeout'])} |")
    return lines


def _limits_section(doc) -> list[str]:
    baseline = doc["baseline"]
    lines = ["", "## Turns and seconds of passing attempts", "",
             "Per Agent Profile and model, so that the rule for the limits —"
             " about twice the highest 90th percentile of passing attempts — can"
             " be applied again. Target: fewer than 5 % of attempts end at a"
             " limit."
             + (f" Baseline: {baseline.get('attempts_at_turn_limit', '?')}"
                " attempts ended at the turn limit." if baseline else "")]
    for label, arm in zip(doc["labels"], doc["arms"]):
        if arm["kind"] == "claude-code":
            continue
        totals = arm["totals"]["limits_totals"]
        lines += ["", f"### {label}", ""] + limits_table(arm["limits"]) + [
            "", f"{totals['ended_max_turns'] + totals['ended_deadline']} of"
                f" {totals['attempts']} attempts"
                f" ({_percent(totals['share_at_a_limit'])}) ended at a limit:"
                f" {totals['ended_max_turns']} at the turn limit,"
                f" {totals['ended_deadline']} at the time limit."]
    return lines


def _later_line(arm, key: str) -> str:
    entry = arm["later"][key]
    return f"- {entry['what']}: {entry['value']}."


def _outside_worker_lines(arm) -> list[str]:
    """What the docs Worker and the Model Worker cost, each in all and then
    per Task, so that every one of their attempts can be found by its Task."""
    from scripts.bench.facts import spent_words

    workers = arm.get("docs_and_model_workers") or {}
    lines = []
    for key, name in (("docs_worker_in_code_tasks", "docs_worker"),
                      ("model_worker", "model_worker")):
        lines.append("  " + _later_line(arm, key))
        lines += [f"    - Task {entry['task']} (`{entry['project']}`):"
                  f" {spent_words(entry)}."
                  for entry in (workers.get(name) or {}).get("by_task") or ()]
    return lines


#: How a hint's pattern is said in the list the reader marks.
_HINT_PATTERNS = {
    "changed-existing-tests": "a `feature` changed or removed existing tests",
    "existing-tests-red": "every test of the Task green, the same existing tests red",
    "criterion-without-test": "the same criterion without a test"}


def _hint_lines(label: str, value) -> list[str]:
    """One Arm's hints: one line each to be marked right or wrong, and what the
    failed attempts of the hinted Tasks spent — counted in the waste too."""
    if not isinstance(value, dict):
        return [f"- {label}: {value}."]
    found = value.get("hints") or []
    if not found:
        return [f"- {label}: no Task carried the hint."]
    spent = value["waste"]
    lines = [f"- {label}: {len(found)} hints. The failed attempts of their"
             f" {spent['tasks']} Tasks spent {spent['tokens_in']} input tokens in"
             f" {spent['attempts']} attempts and {_number(spent['seconds'])} s —"
             f" {_percent(spent['share_tokens'])} of the input tokens of every"
             f" attempt that did not pass; the waste above counts them too."]
    for hint in found:
        named = (", ".join(f"`{test}`" for test in hint["tests"])
                 or ", ".join(f"{key} ({text})" for key, text in hint["criteria"].items())
                 or "—")
        lines.append(f"  - Task {hint['task']} (`{hint['project']}`, {hint['state']}):"
                     f" {_HINT_PATTERNS.get(hint['pattern'], hint['pattern'])};"
                     f" {named}; attempts {', '.join(map(str, hint['attempts']))}."
                     f" — right or wrong: ____")
    return lines


def _proof_sections(doc) -> list[str]:
    squads = [(label, arm) for label, arm in zip(doc["labels"], doc["arms"])
              if arm["kind"] != "claude-code"]
    baseline = doc["baseline"]
    lines = ["", "## Attempts refused for a crash", "",
             "Attempts the Red/Green Matrix refused because a new or changed"
             " test did not end red in a collected run: a test file no run could"
             " collect, and before a crash was red, every test that failed, but"
             " not at an assertion."
             + (f" Baseline: {baseline.get('test_attempts_refused_for_a_crash', '?')}."
                if baseline else ""), ""]
    lines += [f"- {label}: {arm['totals']['crashes']['attempts']} attempts,"
              f" {arm['totals']['crashes']['tokens_in']} input tokens."
              for label, arm in squads]
    lines += ["", "## Proof-run refusals", ""]
    lines += [f"- {label}: {arm['later']['proof_run_refusals']['value']}."
              for label, arm in squads]
    lines += ["", "## Mutation score", "",
              "The mutation score of the lines a Task changed, as the Scheduler"
              " measures it after a green implementation.", ""]
    for label, arm in squads:
        found = arm["mutation"]
        lines += [f"- {label}: {found['scored_tasks']} scored Tasks, median"
                  f" {_number(found['median'], 1)} %, lowest"
                  f" {_number(found['lowest'], 1)} %, {found['below_80']} below"
                  f" 80 %.", "  " + _later_line(arm, "mutation_worker")]
    lines += ["", "## Documentation and the Architecture Model", ""]
    for label, arm in squads:
        lines.append(f"- {label}:")
        for slug, state in arm["documentation"].items():
            docs, model = state["documentation"], state["architecture_model"]
            if isinstance(docs, dict):
                docs = (f"{docs['units']} Documentation Units, {docs['fresh']} fresh"
                        f" and {docs['stale']} stale")
            if isinstance(model, dict):
                model = f"latest Architecture Snapshot {model['latest_snapshot']}"
            lines.append(f"  - `{slug}`: documentation: {docs}; Architecture"
                         f" Model: {model}.")
        lines += _outside_worker_lines(arm)
    lines += ["", "## Planned against built", ""]
    lines += [f"- {label}: {arm['later']['planned_against_built']['value']}."
              for label, arm in squads]
    lines += ["", '## "Possible Specification problem" hints', "",
              "Every hint is listed here and marked right or wrong by the person"
              " who writes the report.", ""]
    for label, arm in squads:
        lines += _hint_lines(label, arm['later']['specification_problem_hints']['value'])
    lines += ["", "## Holdout Suite", ""]
    for label, arm in squads:
        held = arm["holdout"]
        lines.append(
            f"- {label}: the Holdout Suite did not run." if not held["runs"] else
            f"- {label}: {held['runs']} runs on {held['tasks']} Tasks,"
            f" {held['with_failing_tests']} of them with failing tests of the"
            f" Holdout Suite;"
            f" {held['tokens_in']} input tokens and {_number(held['seconds'])} s.")
    return lines


def _review_section(doc) -> list[str]:
    review = doc.get("review")
    lines = ["", "## Blind review"]
    if doc["baseline"]:
        lines += ["", f"Baseline: {_of(doc['baseline'].get('blind_review'))}."]
    if not review:
        return lines + ["", "The blind review was not run for this report."]
    lines += ["", f"Scored by the review prompt `{review.get('prompt', '?')}`"
                  f" ({len(review.get('criteria') or [])} criteria, 1 to 5 each); the"
                  f" reviewer saw the repositories under blinded names.", "",
              "| Arm | Points |", "|---|---|"]
    lines += [f"| {arm} | {points} of {review['max_points']} |"
              for arm, points in review["arms"].items()]
    if review.get("projects"):
        names = list(review["arms"])
        lines += ["", "| Project | " + " | ".join(names) + " |",
                  "|---|" + "---|" * len(names)]
        lines += [f"| {project} | "
                  + " | ".join(str(points.get(name, "—")) for name in names) + " |"
                  for project, points in review["projects"].items()]
    return lines


def _chain_review_section(doc) -> list[str]:
    """The review of the Chain's End States, both passes side by side."""
    review = doc.get("chain_review")
    if not review:
        return []
    passes = review.get("passes") or {}
    numbers = sorted(passes)
    most = review.get("max_points") or 0
    lines = ["", "## Blind review of the Chain", "",
             "A model that is no Arm read the End State of the Chain of every Arm"
             " under a label drawn from a seed: the changes against the seed, the"
             " seed once, and the documentation as it stood there. It read them"
             " twice, the second time in the reverse order. Each criterion is"
             f" marked 1 to 5 ({len(review.get('criteria') or [])} criteria,"
             f" {most} points a pass); an answer of another shape scores its pass"
             " as nothing.", ""]
    for number in numbers:
        one = passes[number]
        if one.get("why") == "not asked":
            lines.append(f"- Pass {number}: not asked.")
            continue
        who, told = one.get("reviewer") or {}, one.get("prompt") or {}
        rise = one.get("key_rise")
        spent = ("; the key's figure rose by "
                 + ", ".join(f"{amount} USD at {provider}"
                             for provider, amount in sorted(rise.items()))
                 if rise else "; the key's figure was not read after it")
        lines.append(
            f"- Pass {number}: asked of `{who.get('model', '?')}` through"
            f" {who.get('provider', '?')} (reasoning {who.get('reasoning') or 'not set'},"
            f" at most {who.get('max_output', '?')} output tokens). It was told a"
            f" prompt of sha256 `{told.get('sha256', '?')}`,"
            f" {told.get('characters', '?')} characters, about"
            f" {told.get('tokens_estimate', '?')} tokens; it answered with"
            f" {one.get('tokens_in', '?')} tokens in and {one.get('tokens_out', '?')}"
            f" out{spent}."
            + ("" if one.get("scored") else f" Not scored: {one.get('why')}.")
            + (f" Asked again because: {one['again']}" if one.get("again") else ""))
    scored = [number for number in numbers if passes[number].get("scored")]
    lines += ["", "| Arm | " + " | ".join(f"Pass {number}" for number in numbers)
              + " | Together |", "|---|" + "---|" * (len(numbers) + 1)]
    for arm, found in (review.get("arms") or {}).items():
        cells = [f"{found['points'][number]} of {most}" if number in found["points"]
                 else "not scored" for number in numbers]
        lines.append(f"| {arm} | " + " | ".join(cells)
                     + f" | {found['together']} of {most * len(scored)} |")
    statements = review.get("statements") or []
    if scored and statements:
        names = list(review.get("arms") or {})
        lines += ["", "Whether the documentation agrees with the code, per Prepared"
                      " Statement and Arm, pass by pass:", "",
                  "| Statement | " + " | ".join(names) + " |",
                  "|---|" + "---|" * len(names)]
        for statement in statements:
            cells = [" / ".join(
                passes[number]["arms"].get(name, {}).get("statements", {})
                .get(statement, "—") if passes[number].get("scored") else "—"
                for number in numbers) for name in names]
            lines.append(f"| {statement} | " + " | ".join(cells) + " |")
    return lines


def _money_section(doc) -> list[str]:
    from scripts.bench import money

    lines = ["", "## Money", "",
             "Every paid step runs under a recorded go and a cap per provider."
             " The Money Guard reads the provider's own usage figure before the"
             " step, before every action that can spend, after every Task and"
             " after the step, and stops the step when what is spent plus the"
             " cap's allowance for what may still be in flight reaches the cap."]
    for label, arm in zip(doc["labels"], doc["arms"]):
        lines += ["", f"### {label}", ""]
        if not arm["money"]:
            lines.append("No paid step is recorded for this run.")
        for step in arm["money"]:
            caps = ", ".join(f"cap {cap} USD for {provider}"
                             for provider, cap in sorted(step["caps"].items()))
            allowances = step.get("allowances") or {}
            caps += ("; " + ", ".join(
                f"allowance {allowances[provider]} USD for {provider}"
                f" ({(step.get('allowance_set') or {}).get(provider, 'set')})"
                for provider in sorted(allowances)) if allowances
                     else "; no allowance (recorded before the guard had one)")
            spent = ", ".join(f"{provider} {amount} USD" for provider, amount
                              in sorted((step.get("spent") or {}).items()))
            stopped = step.get("stopped")
            lines.append(
                f"- Step `{step['name']}`: go by {step['go']['by']} at"
                f" {step['go']['at']}; {caps}; "
                + (f"spent {spent}; " if spent else "not closed yet; ")
                + (_stopped_words(stopped) if stopped else "not stopped; ")
                + f"{len(step.get('refused') or [])} actions refused.")
            halts = list(step.get("halts") or []) + (
                [step["halted"]] if step.get("halted") else [])
            # A halt for an empty account says why in its own reason; one
            # recorded without a cause was made for a figure that could not
            # be read.
            lines += [f"  - Halted at {halt['at']} because "
                      + (halt["reason"] if halt.get("cause") == money.EMPTY_CAUSE
                         else f"a figure could not be read ({halt['reason']})")
                      + "; " + (f"resumed at {halt['resumed_at']}."
                                if halt.get("resumed_at") else "not resumed.")
                      for halt in halts]
            if step.get("unread"):
                lines.append(f"  - Closed without a last reading: {step['unread']}.")
            for provider, over in money.overrun(step).items():
                said = (f"  - **Over its cap:** {provider} spent"
                        f" {step['spent'][provider]} USD, {over} USD more than its cap"
                        f" of {step['caps'][provider]} USD")
                if stopped:
                    said += (f": what was in flight when the step stopped cost more"
                             f" than its allowance of"
                             f" {money.allowance_of(step, provider)} USD.")
                else:
                    said += (", and the step was never stopped: the figure passed the"
                             " stop line between two readings, or after the last of"
                             " them, and the close read it.")
                lines.append(said)
    return lines


def _stopped_words(stopped: dict) -> str:
    """How a step was stopped: at its cap, or short of it by its allowance."""
    when = f"{stopped['when']}, {stopped['at']}"
    if Decimal(stopped["spent"]) >= Decimal(stopped["cap"]):
        return (f"**stopped at the cap** of {stopped['provider']}"
                f" ({stopped['spent']} USD, {when}); ")
    return (f"**stopped** with {stopped['spent']} USD spent of the cap of"
            f" {stopped['cap']} USD for {stopped['provider']}, the allowance of"
            f" {stopped.get('allowance') or '0'} USD kept for what was still in"
            f" flight ({when}); ")


def run_markdown(doc: dict) -> str:
    """The report of an order-driven run, for a person."""
    solved = doc.get("counting") == "solved"
    lines = [f"# Benchmark `{doc['suite']}` — an order-driven run", "",
             f"Generated {doc['generated_at']}. {doc['description']}", ""]
    if solved:
        lines += _top_section(doc) + [""]
    lines += ["## Arms", "",
             "| Arm | Kind | Run | Owner Policy | Models that answered |",
             "|---|---|---|---|---|"]
    for label, arm in zip(doc["labels"], doc["arms"]):
        models = "; ".join(f"{profile}: {', '.join(found)}" for profile, found
                           in (arm.get("configuration") or {}).items())
        lines.append(
            f"| {label} | {arm['kind']} | `{arm['run']}` |"
            f" `{arm['policy']['file']}`, sha256 `{arm['policy']['sha256']}` |"
            f" {models or 'as given at run time'} |")
    lines += ["", "## Known unequal conditions", ""]
    lines += [f"- {condition}" for condition in doc["unequal_conditions"]]
    lines += ["", "## Samples", "",
              ("One run per Arm is one sample. Whether a difference between two"
               " runs is a finding is for the person who writes the report to"
               " say, from the Orders only one of the two solved; this report"
               " draws no line." if solved else
               "One run per Arm is one sample: a difference of a few points"
               " between two runs is not yet a finding.")
              + " Where an Arm was run twice, both runs stand in every table.", ""]
    # Where Solved Orders are counted, the Orders stand in place of the points
    # beside a baseline, and the refusals' outcomes in place of met or not.
    first = ((_orders_section, _broken_section, _own_tests_section,
              _outcomes_section, _documentation_section, _pairs_section) if solved
             else (_hidden_section, _refusal_section))
    if solved:
        lines.pop()     # the Orders' heading brings its own empty line
    for section in (*first, _given_section, _owner_section,
                    _planner_section, _cost_section, _per_order_section,
                    _time_section, _waste_section, _delivered_section,
                    _limits_section, _proof_sections, _review_section,
                    _chain_review_section, _money_section):
        lines += section(doc)
    return "\n".join(lines) + "\n"
