"""night.py — the night trial's report: did the chain hold with a small model?

    python3 -m scripts.bench.night --project bench-shop [--run <run id>]
                                   [--model-log model.log] [--window 32768]

The night trial (phase E, docs/NIGHT.md) runs a few Tasks of a suite with a
small model on a CPU. How many turn green is not the question. The question
is whether the chain holds: every failure is put where it belongs — the
model's, the infrastructure's, the configuration's — every Execution left a
whole Evidence Package, and `verify` confirms each one. One unclear failure
or one package that is missing or not confirmed fails the trial.

It reads the queue as the panel's role does, runs `python3 -m agentctl.verify`
on every sealed package (the builder's evidence volume mounted where the
builder has it), reads the model server's own timings from its log, and
writes ``bench-results/night-<run>/night.json`` and ``night.md``.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

FAILED = ("fail", "infra_error")
KINDS = ("model", "infrastructure", "configuration", "unclear")
_GATE = re.compile(r"^([a-z][a-z_ -]*?): ")
_TIMING = re.compile(r"\|\s+(prompt eval|eval) time =\s+([\d.]+) ms /\s+(\d+) tokens")


def classify(outcome, reason) -> str | None:
    """Where an attempt's failure belongs; ``None`` for one that did not fail.

    The gate the Scheduler wrote in front of the reason decides. A refused
    endpoint or a window too small is ``config``; ``infra`` and every other
    infrastructure outcome is the infrastructure's; a gate that refused the
    Worker's work is the model's. A failure that names no gate is unclear.
    """
    if outcome not in FAILED:
        return None
    reason = (reason or "").strip()
    if not reason:
        return "unclear"
    found = _GATE.match(reason)
    gate = found.group(1) if found else ""
    if gate == "config":
        return "configuration"
    if outcome == "infra_error":
        return "infrastructure"
    return "model" if gate else "unclear"


def model_timings(log: str) -> dict:
    """A llama.cpp server's own measure: prompt and answer tokens per second."""
    sums = {"prompt eval": [0, 0.0], "eval": [0, 0.0]}
    requests = 0
    for kind, ms, tokens in _TIMING.findall(log or ""):
        sums[kind][0] += int(tokens)
        sums[kind][1] += float(ms) / 1000.0
        requests += kind == "prompt eval"
    prompt, output = sums["prompt eval"], sums["eval"]
    return {"requests": requests,
            "prompt_tokens": prompt[0], "prompt_seconds": round(prompt[1], 1),
            "prompt_per_second": round(prompt[0] / prompt[1], 1) if prompt[1] else None,
            "output_tokens": output[0], "output_seconds": round(output[1], 1),
            "output_per_second": round(output[0] / output[1], 1) if output[1] else None}


def turns(responses, *, window: int | None) -> dict:
    """The turns' sizes and times, from their ``model.response`` events."""
    rows = [r for r in responses if "tokens_in" in r]
    tokens_in = sum(int(r.get("tokens_in") or 0) for r in rows)
    cached = sum(int(r.get("tokens_cached") or 0) for r in rows)
    largest = max((int(r.get("tokens_in") or 0) for r in rows), default=0)
    seconds = [int(r.get("duration_ms") or 0) / 1000.0 for r in rows]
    return {"turns": len(rows), "tokens_in": tokens_in,
            "tokens_out": sum(int(r.get("tokens_out") or 0) for r in rows),
            "tokens_cached": cached,
            "cache_share": round(cached / tokens_in, 2) if tokens_in else None,
            "largest_prompt": largest, "window": window,
            "largest_prompt_share": round(largest / window, 2) if window else None,
            "seconds_per_turn": round(sum(seconds) / len(seconds), 1) if seconds else None,
            "longest_turn_s": round(max(seconds), 1) if seconds else None}


def document(*, tasks, attempts, packages, turns, timings, started, finished) -> dict:
    """The trial as one document, with its verdict and why it is that."""
    failures = dict.fromkeys(KINDS, 0)
    entries, why_not = [], []
    for task in tasks:
        own = [a for a in attempts if a["task"] == task["id"]]
        kinds = [k for k in (classify(a["outcome"], a["reason"]) for a in own) if k]
        for kind in kinds:
            failures[kind] += 1
        sealed = [p for p in packages if p["task"] == task["id"]]
        entries.append({**task, "attempts": len(own), "failures": kinds,
                        "seconds": round(sum(a.get("seconds") or 0 for a in own), 1),
                        "attempt_seconds": [a.get("seconds") for a in own],
                        "packages": sealed})
        if "unclear" in kinds:
            why_not.append(f"Task {task['id']} ({task['key']}) has an unclear failure")
        if own and not sealed:
            why_not.append(f"Task {task['id']} ({task['key']}) left no Evidence Package")
        for package in sealed:
            if package["verify"] != 0:
                why_not.append(f"Task {task['id']} ({task['key']}): verify did not"
                               f" confirm package {package['root'][:12]}"
                               f" (exit {package['verify']})")
    return {"started_at": started, "finished_at": finished, "tasks": entries,
            "failures": failures, "turns": turns, "model": timings,
            "success": not why_not, "why_not": why_not}


def markdown(doc: dict) -> str:
    verdict = "success" if doc["success"] else "not a success"
    lines = [f"# Night trial: {verdict}", "",
             f"{doc['started_at']} – {doc['finished_at']}", ""]
    lines += [f"- {reason}" for reason in doc["why_not"]] or [
        "No unclear failure; every package is whole and confirmed by `verify`."]
    lines += ["", "| Task | Key | State | Attempts | Failures | Seconds | Packages (verify) | PR |",
              "|---|---|---|---|---|---|---|---|"]
    for task in doc["tasks"]:
        packages = ", ".join(f"{p['root'][:12]} ({p['verify']})" for p in task["packages"])
        lines.append(f"| {task['id']} | {task['key']} | {task['state']} |"
                     f" {task['attempts']} | {', '.join(task['failures']) or '–'} |"
                     f" {task['seconds']} | {packages or '–'} | {task.get('pr') or '–'} |")
    f, t, m = doc["failures"], doc["turns"], doc["model"]
    lines += ["", "Failures: " + ", ".join(f"{k} {f[k]}" for k in KINDS), "",
              "| Measure | Value |", "|---|---|",
              f"| prompt tokens per second (server) | {m.get('prompt_per_second')} |",
              f"| output tokens per second (server) | {m.get('output_per_second')} |",
              f"| requests (server) | {m.get('requests')} |",
              f"| turns | {t.get('turns')} |",
              f"| prompt tokens / served by the prefix cache | {t.get('tokens_in')}"
              f" / {t.get('tokens_cached')} ({t.get('cache_share')}) |",
              f"| largest prompt / window | {t.get('largest_prompt')} / {t.get('window')}"
              f" ({t.get('largest_prompt_share')}) |",
              f"| seconds per turn (mean, longest) | {t.get('seconds_per_turn')},"
              f" {t.get('longest_turn_s')} |"]
    return "\n".join(lines) + "\n"


# --- reading the deployment -----------------------------------------------------------


def newest_run(keys) -> str | None:
    """The newest benchmark run among Tasks' planner keys (``bench:<run>:<key>``)."""
    runs = [key.split(":")[1] for key in keys
            if key and key.startswith("bench:") and key.count(":") >= 2]
    return max(runs) if runs else None


def collect(conn, slug: str, run_id: str) -> tuple[list, list, list, list]:
    """``(tasks, attempts, sealed packages, model responses)`` of one run."""
    prefix = f"bench:{run_id}:"
    rows = conn.execute(
        "SELECT t.id, t.planner_key, t.state, t.pr_url FROM tasks t"
        " JOIN projects p ON p.id = t.project_id"
        " WHERE p.slug = %s AND t.planner_key LIKE %s ORDER BY t.id",
        (slug, prefix + "%")).fetchall()
    tasks = [{"id": r[0], "key": r[1][len(prefix):], "state": r[2], "pr": r[3] or ""}
             for r in rows]
    ids = [task["id"] for task in tasks]
    attempts = [{"task": r[0], "outcome": r[1], "reason": r[2],
                 "seconds": round((r[3] or 0) / 1000.0, 1)}
                for r in conn.execute(
                    "SELECT task_id, outcome, reason, duration_ms FROM attempts"
                    " WHERE task_id = ANY(%s) ORDER BY id", (ids,)).fetchall()]
    sealed = [{"task": r[0], **r[1]} for r in conn.execute(
        "SELECT task_id, payload FROM events WHERE kind = 'evidence.sealed'"
        " AND task_id = ANY(%s) ORDER BY id", (ids,)).fetchall()]
    responses = [r[0] for r in conn.execute(
        "SELECT payload FROM events WHERE kind = 'model.response'"
        " AND task_id = ANY(%s) AND payload ? 'tokens_in' ORDER BY id",
        (ids,)).fetchall()]
    conn.commit()
    return tasks, attempts, sealed, responses


def verify_argv(package: dict, *, repo) -> list:
    """The command that checks one package: its root, and the project's
    repository beside the package's thin bundle when there is one."""
    argv = [sys.executable, "-m", "agentctl.verify", package["package"],
            "--root", package["root"], "--json"]
    return argv + ["--repo", str(repo)] if repo else argv


def verify(package: dict, *, repo=None) -> dict:
    """``agentctl.verify`` on one sealed package."""
    ran = subprocess.run(verify_argv(package, repo=repo), capture_output=True, text=True)
    try:
        points = json.loads(ran.stdout or "null")
    except json.JSONDecodeError:
        points = None
    return {"task": package["task"], "root": package["root"],
            "package": package["package"], "outcome": package.get("outcome"),
            "verify": ran.returncode, "points": points,
            "stderr": (ran.stderr or "")[-2000:]}


def _clone(slug: str, root: Path) -> Path | None:
    """The project's repository, as the benchmark reads it; ``None`` if not."""
    from agentctl import db, config
    from scripts.bench.run import default_deps, project_row

    conn = db.connect_dsn(config.db_dsn("panel"))
    try:
        project = project_row(conn, slug)
    finally:
        conn.close()
    try:
        default_deps(project).clone(root, branch="night/verify")
    except Exception as error:  # noqa: BLE001 — the bundle alone is checked then
        print(f"night: the repository could not be cloned: {error}", file=sys.stderr)
        return None
    return root


def main(argv=None) -> int:
    from agentctl import config, db

    parser = argparse.ArgumentParser(prog="python3 -m scripts.bench.night",
                                     description=__doc__.split("\n\n")[0])
    parser.add_argument("--project", required=True)
    parser.add_argument("--run", help="the benchmark run's id (default: the newest)")
    parser.add_argument("--model-log", type=Path, help="the model server's log")
    parser.add_argument("--window", type=int, help="the context window served")
    parser.add_argument("--started", default="")
    args = parser.parse_args(argv)
    conn = db.connect_dsn(config.db_dsn("panel"))
    try:
        if not args.run:
            args.run = newest_run([row[0] for row in conn.execute(
                "SELECT t.planner_key FROM tasks t JOIN projects p ON p.id = t.project_id"
                " WHERE p.slug = %s", (args.project,)).fetchall()])
            if args.run is None:
                print(f"night: no benchmark run in {args.project}", file=sys.stderr)
                return 2
        tasks, attempts, sealed, responses = collect(conn, args.project, args.run)
    finally:
        conn.close()
    with tempfile.TemporaryDirectory(prefix="tomsquad-night-") as work:
        repo = _clone(args.project, Path(work) / "repo")
        packages = [verify(package, repo=repo) for package in sealed]
    log = args.model_log.read_text("utf-8", "replace") if args.model_log else ""
    doc = document(tasks=tasks, attempts=attempts, packages=packages,
                   turns=turns(responses, window=args.window),
                   timings=model_timings(log), started=args.started or args.run,
                   finished=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    directory = Path("bench-results") / f"night-{args.run}"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "night.json").write_text(json.dumps(doc, indent=1), "utf-8")
    (directory / "night.md").write_text(markdown(doc), "utf-8")
    print(markdown(doc))
    print(f"written to {directory}")
    return 0 if doc["success"] else 1


if __name__ == "__main__":
    sys.exit(main())
