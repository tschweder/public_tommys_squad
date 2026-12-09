"""report.py — a run as one JSON document, and that document as Markdown.

The document is the record: every number the Markdown shows is in it, so two
runs are compared by reading two files. The Markdown is for a person deciding
whether a change to prompts, profiles or providers made things better: the
totals beside the suite's reference values, then each Task, then why what
failed failed and which pull requests could not be merged together.
"""
from __future__ import annotations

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
