"""run.py — one benchmark run, inside a deployment.

    python3 -m scripts.bench setup --project bench-shop [--suite shop] [--reseed]
    python3 -m scripts.bench run   --project bench-shop --budget 2.00
                                   [--suite shop] [--baseline report.json] [--keep]
                                   [--only key,key] [--until <epoch seconds>]

**`setup`** puts the suite's seed on the project's default branch — one commit
on top of whatever is there, pushed as the forge's admin, never forced. The
project itself is the owner's to make: New project in the panel, and the
consent to send its source to a remote model in its settings.

**`run`**, in order:

1. checks that the default branch still *is* the seed (a merged pull request
   would make every Task start from another repository than the reference did);
2. files every Task parked, through the Planner's own door, so the same
   validation runs that a Planner's Task goes through;
3. releases them **one at a time**, as the human's command does, and waits for
   each to end. Before every release the money spent so far is read from the
   events and compared with the budget: at or over it, nothing more is released
   and the run ends as *stopped by the budget*. A Task that runs is never
   interrupted, so a run can overshoot by at most the one Task in flight. A
   Task the engine refuses for the project's configuration ends the run: the
   others would be refused in the same words;
4. grades every green Task: its branch exported, its hidden checks written
   into the export, the suite's command run in a sealed Sandbox;
5. merges every green branch in order into one tree — a conflict is recorded
   and that branch left out — and runs the whole suite on the result;
6. cancels the run's Tasks, which closes their pull requests, so the project
   is as it was for the next run (`--keep` leaves them to be read);
7. writes `bench-results/<run>/report.json` and `report.md`.

It never merges anything in the forge and never pushes to a Task's branch. The
Tasks it files are ordinary Tasks: every gate that judges them is the engine's.

Every outside thing — the two database roles, the forge, the Sandbox, the
clock — is in :class:`Deps`, so a test runs a whole run with none of them.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import (config, cost, db, planner_tools, public_source, queue,  # noqa: E402
                      sandbox, workspace)
from scripts.bench import costs, report, suite as suites  # noqa: E402

#: The actor the run's releases and cancels are recorded under: the human's
#: command line, which is what starts a run. The queue records a release under
#: one of the human's two doors and takes no third name.
ACTOR = "cli"
#: The Planner's door takes the Planner's actor and no other; what marks a
#: Task as the benchmark's is its `planner_key`, `bench:<run>:<task>`.
FILED_AS = public_source.PLANNER_ACTOR

#: A Task that left the builder's hands, one way or the other.
ENDED = ("reviewing", "failed", "cancelled", "done")

#: How a Task's failure reason begins when the engine refused the project's
#: configuration — no consent to a remote model, an endpoint nobody declared.
CONFIG_REFUSAL = "config:"

POLL_S = 5.0
TASK_TIMEOUT_S = 1800.0

RESULTS = ROOT / "bench-results"

#: The identity of the merge simulation's own commits. They are never pushed.
_MERGE_IDENTITY = ("-c", "user.name=tomsquad-bench",
                   "-c", "user.email=bench@tomsquad.invalid")


class Refused(RuntimeError):
    """The run will not start, or cannot go on; one sentence says why."""


@dataclass
class Deps:
    """Everything a run touches outside this file.

    ``planner()`` and ``human()`` open a connection with that role: Tasks are
    filed as the Planner's role and released and cancelled as the human's, the
    two locks the queue has. ``clone(root, branch)`` is a checkout of the
    project's repository; ``grade(tree, command, image, label)`` runs a command
    on a tree in a sealed Sandbox and answers its JUnit counts.
    """

    planner: Callable[[], Any]
    human: Callable[[], Any]
    clone: Callable[..., Any]
    grade: Callable[..., dict]
    prices: dict
    image: Callable[[dict], str] = field(default=lambda project: project_image(project))
    clock: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    say: Callable[[str], None] = field(default=lambda text: print(text, flush=True))


def project_image(project: dict) -> str:
    """The image a project's hidden checks are graded in.

    The base image, or — for a project with an overlay of its own — the
    overlay's image, built here when the daemon does not hold it under the
    name this process computes. Found on the test bench of the bmd comparison
    (2026-12-10): the grading ended in "Unable to find image
    'tomsquad-worker-bmd79:…'" after every Task of the run had gone green.
    """
    if not project.get("worker_image"):
        return sandbox.image_for(project)
    return sandbox.ensure_project_image(project)


# --- the project and its seed ---------------------------------------------------------


def project_row(conn, slug: str) -> dict:
    row = conn.execute(
        "SELECT id, slug, owner, repo, default_branch, worker_image FROM projects"
        " WHERE slug = %s", (slug,)).fetchone()
    conn.commit()
    if row is None:
        raise Refused(f"the queue has no project {slug!r} — make it in the panel"
                      f" (New project) and let bootstrap run once (docs/BENCH.md)")
    return {"id": row[0], "slug": row[1], "owner": row[2], "repo": row[3],
            "default_branch": row[4], "worker_image": row[5]}


def _without_docs_and_model(conn, slug: str) -> None:
    """Refuse a project that keeps documentation or an Architecture Model.

    The suite's reference values were measured without both, and a project made
    with New project starts with both on. A run does not depend on that
    default: the project's own settings must say off, or nothing is filed.
    """
    row = conn.execute(
        "SELECT docs_enabled, architecture_enabled FROM projects WHERE slug = %s",
        (slug,)).fetchone()
    conn.commit()
    if row is not None and (row[0] or row[1]):
        raise Refused(
            f"{slug} keeps documentation or an Architecture Model, and the suite's"
            f" reference ran without both: switch `docs.enabled` and"
            f" `architecture.enabled` off in its Project settings (and close its"
            f" starter pull request), then start the run again (docs/BENCH.md)")


def _files_of(tree: Path) -> dict:
    return {path.relative_to(tree).as_posix(): path.read_bytes()
            for path in sorted(Path(tree).rglob("*")) if path.is_file()}


def is_seeded(checkout, suite, work: Path) -> bool:
    """Whether the checkout's head is the suite's seed, file for file."""
    tree = checkout.export_tree(work / "seed-check")
    return _files_of(tree) == suites.seed_files(suite)


def setup(deps: Deps, suite, project: dict, *, reseed: bool = False) -> str:
    """Put the seed on the default branch; what was done, as a sentence."""
    work = Path(tempfile.mkdtemp(prefix="tomsquad-bench-"))
    try:
        checkout = deps.clone(work / "repo", branch="bench/seed", admin=True)
        if is_seeded(checkout, suite, work):
            return f"{project['slug']} already holds the seed of suite {suite.name}"
        first = checkout._git("rev-list", "--count", "HEAD").strip() == "1"
        if not first and not reseed:
            raise Refused(
                f"{project['owner']}/{project['repo']} is neither new nor the"
                f" seed — a pull request was merged there, or it is another"
                f" project's repository. `setup --reseed` puts the seed on top"
                f" as a new commit; nothing is ever overwritten")
        staged = work / "seed"
        for path, content in suites.seed_files(suite).items():
            target = staged / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        checkout.import_tree(staged)
        sha = checkout.commit(f"bench: the seed of suite {suite.name}")
        checkout._run("push", "origin", f"HEAD:refs/heads/{project['default_branch']}",
                      auth=True)
        return (f"the seed of suite {suite.name} is on"
                f" {project['default_branch']} of {project['slug']} ({sha[:12]})")
    finally:
        shutil.rmtree(work, ignore_errors=True)


# --- filing, releasing, waiting ---------------------------------------------------------


def file_tasks(deps: Deps, suite, project: dict, run_id: str) -> dict:
    """Every Task of the suite, parked; ``{key: task id}``.

    Filed through ``create_task`` itself, as the Planner's role: a Task the
    Planner's door would refuse is refused here in the same words.
    """
    conn = deps.planner()
    filed = {}
    try:
        ctx = planner_tools.ToolContext(actor=FILED_AS)
        for task in suite.tasks:
            args = suites.intent(suite, task, project=project["slug"], run_id=run_id)
            try:
                planner_tools.tool_create_task(args, conn, ctx=ctx)
            except planner_tools.ToolError as error:
                conn.rollback()
                raise Refused(f"Task {task.key} was refused: {error}") from None
            row = conn.execute(
                "SELECT id FROM tasks WHERE project_id = %s AND planner_key = %s",
                (project["id"], args["planner_key"])).fetchone()
            conn.commit()
            if row is None:
                raise Refused(f"Task {task.key} was filed and is not in the queue")
            filed[task.key] = row[0]
    finally:
        conn.close()
    return filed


def _task(conn, task_id: int) -> dict:
    return queue.task(conn, task_id) or {}


def _attempts(conn, task_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT a.epoch, a.attempt_no, a.outcome, a.reason, a.duration_ms, s.type,"
        " a.failure_report"
        " FROM attempts a LEFT JOIN task_stages s ON s.id = a.stage_id"
        " WHERE a.task_id = %s ORDER BY a.id", (task_id,)).fetchall()
    conn.commit()
    return [{"epoch": row[0], "attempt_no": row[1], "outcome": row[2],
             "reason": row[3], "duration_ms": row[4], "stage": row[5],
             "failure_report": row[6]}
            for row in rows]


def carry_out(deps: Deps, conn, suite, filed: dict, budget: Decimal, *,
              timeout: float = TASK_TIMEOUT_S,
              until: float | None = None,
              at_once: int = 1) -> tuple[list, bool, str]:
    """Release the Tasks in the suite's order under the budget.

    ``(the keys released, whether the budget ended it, why it stopped early)``.
    ``until`` is the run's hard end: past it nothing more is released and a
    Task still running is no longer waited for. ``at_once`` is how many of the
    run's Tasks may be released and not yet ended at the same time: one for
    the benchmark, two for a Local Trial on a machine that serves two
    (``scripts/bench/trial.py``). The budget is read before every release
    either way, so a run can overshoot it by the Tasks in flight.

    A stop — the budget, a refusal, a Task nobody carries — releases nothing
    more, and returns only once every other Task in flight has ended or passed
    its own wait, so what they spent is counted and they are reported as they
    ended. The run does not stop a Task it released: a Stop Request is the
    owner's own action. Only the run's hard end leaves Tasks running, and the
    sentence names them.
    """
    if at_once < 1:
        raise Refused("at least one Task is released at a time")
    released: list = []
    running: dict = {}          # key -> the moment it is no longer waited for
    waiting = list(suite.tasks)

    def poll() -> tuple[dict, str]:
        """Read each Task in flight once: ``({key: state} still running, a refusal)``."""
        still, refusal = {}, ""
        for key in list(running):
            task_id = filed[key]
            row = _task(conn, task_id)
            state = row.get("state")
            if state not in ENDED:
                still[key] = state
                continue
            deps.say(f"bench: {key} is {state}")
            del running[key]
            reason = row.get("failure_reason") or ""
            if state == "failed" and reason.startswith(CONFIG_REFUSAL) and not refusal:
                # The engine refused the project's configuration before any
                # model was asked: every other Task would be refused in the
                # same words.
                refusal = (f"Task {task_id} ({key}) was refused by the engine —"
                           f" {reason} — and the Tasks after it would be too")
        return still, refusal

    def past_end() -> bool:
        return until is not None and deps.clock() >= until

    def at_end(still: dict) -> str:
        return (f"the run's deadline {_stamp(until)} passed while "
                + ", ".join(f"Task {filed[key]} ({key}) was {state}"
                            for key, state in still.items()))

    def too_long(key: str, state) -> str:
        return (f"Task {filed[key]} ({key}) was still {state} after"
                f" {timeout:g} s — is the project's builder running?")

    def finish(over_budget: bool, why: str) -> tuple[list, bool, str]:
        """Wait for the Tasks in flight, each under its own wait, then stop."""
        notes = [why] if why else []
        while running:
            still, refusal = poll()
            if refusal and refusal not in notes:
                notes.append(refusal)
            if not still:
                break
            if past_end():
                notes.append(at_end(still))
                break
            late = [key for key in still if deps.clock() >= running[key]]
            if late:
                notes += [too_long(key, still[key]) for key in late]
                for key in late:
                    del running[key]
                continue
            deps.sleep(POLL_S)
        return released, over_budget, "; ".join(notes)

    while waiting or running:
        while waiting and len(running) < at_once:
            task = waiting[0]
            task_id = filed[task.key]
            if past_end():
                return finish(False, f"the run's deadline {_stamp(until)} passed"
                                     f" before {task.key} was released")
            spent = costs.spent(conn, [filed[key] for key in released],
                                deps.prices)["usd"]
            if spent >= budget:
                deps.say(f"bench: {spent:.4f} $ spent of {budget:.2f} $ — the budget"
                         f" is reached, nothing more is released")
                return finish(True, "")
            state = _task(conn, task_id).get("state")
            if state == "parked":
                # The bench is the owner's own run of a suite he chose: starting
                # it is his approval of every specification in it.
                try:
                    queue.approve(conn, task_id, ACTOR)
                except queue.SpecRefused as refused:
                    return finish(False, f"Task {task_id} ({task.key}): {refused}")
                if not queue.release(conn, task_id, ACTOR):
                    return finish(False, f"Task {task_id} ({task.key}) could not be"
                                         f" released")
            elif state not in ENDED and state not in ("queued", "claimed", "building"):
                return finish(False, f"Task {task_id} ({task.key}) is {state}")
            waiting.pop(0)
            released.append(task.key)
            running[task.key] = deps.clock() + timeout
            deps.say(f"bench: {task.key} released as Task {task_id}"
                     f" ({spent:.4f} $ spent so far)")
        before = len(running)
        still, refusal = poll()
        if refusal:
            return finish(False, refusal)
        if len(running) < before or not running:
            continue
        if past_end():
            # The run's hard end: what still runs is named, not waited for.
            return released, False, at_end(still)
        for key, state in still.items():
            if deps.clock() >= running[key]:
                del running[key]
                return finish(False, too_long(key, state))
        deps.sleep(POLL_S)
    return released, False, ""


# --- grading and the merge simulation -----------------------------------------------------


def _counts(run: dict) -> dict:
    summary = run.get("junit")
    if summary is None:
        return {"tests": None, "failures": None, "errors": None, "passed": False,
                "note": run.get("note") or "no JUnit report"}
    return {"tests": summary.tests, "failures": summary.failures,
            "errors": summary.errors,
            "passed": (run.get("exit_code") == 0 and summary.tests > 0
                       and summary.failures == 0 and summary.errors == 0),
            "note": run.get("note") or ""}


def _with_hidden(tree: Path, tasks) -> None:
    for task in tasks:
        target = Path(tree) / task.hidden_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(task.hidden.read_bytes())


def grade(deps: Deps, suite, project: dict, heads: dict, work: Path) -> tuple[dict, dict]:
    """``(hidden results by key, the merge simulation)`` for the green Tasks.

    ``heads`` maps a green Task's key to its branch's head commit, in the
    suite's order. Nothing here is pushed: the merges are commits in a
    scratch clone that is removed with ``work``.
    """
    hidden, merge = {}, {"merged": [], "conflicts": [], "run": None}
    if not heads:
        return hidden, merge
    image = deps.image(project)
    checkout = deps.clone(work / "repo", branch="bench/merge")
    checkout._run("fetch", "--quiet", "origin",
                  "+refs/heads/*:refs/remotes/origin/*", auth=True)
    for key, sha in heads.items():
        task = suite.task(key)
        tree = checkout.export_tree(work / f"head-{key}", sha)
        _with_hidden(tree, [task])
        hidden[key] = _counts(deps.grade(tree, suite.acceptance, image=image,
                                         label=f"bench-{key}"))
        deps.say(f"bench: hidden checks of {key}: "
                 + report._hidden(hidden[key]))
    for key, sha in heads.items():
        merged = checkout._run(*_MERGE_IDENTITY, "merge", "--no-ff", "--no-edit",
                               "-m", f"bench: merge {key}", sha, check=False)
        if merged.returncode == 0:
            merge["merged"].append(key)
            continue
        files = checkout._git("diff", "--name-only", "--diff-filter=U").split()
        checkout._run("merge", "--abort", check=False)
        merge["conflicts"].append({"key": key, "files": sorted(files)})
        deps.say(f"bench: {key} does not merge: {', '.join(sorted(files)) or 'conflict'}")
    if merge["merged"]:
        tree = checkout.export_tree(work / "merged")
        _with_hidden(tree, [suite.task(key) for key in merge["merged"]])
        merge["run"] = _counts(deps.grade(tree, suite.acceptance, image=image,
                                          label="bench-merged"))
    return hidden, merge


def _merge_state(key: str, merge: dict) -> dict | None:
    if key in merge["merged"]:
        return {"state": "merged", "files": []}
    for conflict in merge["conflicts"]:
        if conflict["key"] == key:
            return {"state": "conflict", "files": conflict["files"]}
    return None


# --- the run ---------------------------------------------------------------------------


def _configuration(conn, task_ids) -> dict:
    """Which model answered for which Stage type — read from what happened,
    not from what the profiles say should."""
    if not task_ids:
        return {}
    rows = conn.execute(
        "SELECT DISTINCT COALESCE(s.type, 'other'), e.payload->>'model'"
        " FROM events e LEFT JOIN attempts a ON a.id = e.attempt_id"
        " LEFT JOIN task_stages s ON s.id = a.stage_id"
        # The same kind names the reply's blob record, which carries no model.
        " WHERE e.kind = 'model.response' AND e.payload ? 'tokens_in'"
        " AND e.task_id = ANY(%s) ORDER BY 1, 2", (list(task_ids),)).fetchall()
    conn.commit()
    found: dict = {}
    for stage, model in rows:
        found[stage] = ", ".join(filter(None, [found.get(stage), str(model)]))
    return found


def run(deps: Deps, suite, slug: str, *, budget: Decimal, run_id: str,
        keep: bool = False, timeout: float = TASK_TIMEOUT_S,
        until: float | None = None, at_once: int = 1) -> dict:
    """One whole run; its report document. ``at_once`` as :func:`carry_out`."""
    if budget <= 0:
        raise Refused("the budget is an amount above 0")
    started = deps.clock()
    conn = deps.human()
    work = Path(tempfile.mkdtemp(prefix="tomsquad-bench-"))
    try:
        project = project_row(conn, slug)
        _without_docs_and_model(conn, slug)
        if not is_seeded(deps.clone(work / "seed", branch="bench/check"), suite, work):
            raise Refused(
                f"{project['default_branch']} of {slug} is not the seed of suite"
                f" {suite.name}: every Task would start from another repository"
                f" than the reference did. `setup` puts it there")
        filed = file_tasks(deps, suite, project, run_id)
        deps.say(f"bench: {len(filed)} Tasks filed in {slug}, parked")
        try:
            released, over_budget, stopped = carry_out(
                deps, conn, suite, filed, budget, timeout=timeout, until=until,
                at_once=at_once)
            ids = [filed[key] for key in released]
            rows = {key: _task(conn, filed[key]) for key in released}
            heads = {key: rows[key]["head_sha"] for key in released
                     if rows[key].get("state") == report.GREEN
                     and rows[key].get("head_sha")}
            hidden, merge = grade(deps, suite, project, heads, work)
            priced = costs.spent(conn, ids, deps.prices)
            entries = [report.task_entry(
                task, row=rows.get(task.key),
                attempts=_attempts(conn, filed[task.key]) if task.key in rows else [],
                priced=priced["tasks"].get(filed[task.key]),
                hidden=hidden.get(task.key), merged=_merge_state(task.key, merge))
                for task in suite.tasks]
            configuration = _configuration(conn, ids)
        finally:
            if not keep:
                # Whatever happened: the project is left as it was found, with
                # no parked Task of this run and no open pull request.
                for task_id in filed.values():
                    if _task(conn, task_id).get("state") in (
                            "parked", "queued", "failed", "reviewing"):
                        queue.cancel(conn, task_id, ACTOR)
        doc = report.document(
            suite=suite, run_id=run_id, project=slug,
            started_at=_stamp(started), finished_at=_stamp(deps.clock()),
            budget=budget, entries=entries, merge=merge,
            stopped_by_budget=over_budget, unpriced=priced["unpriced"],
            configuration=configuration, stopped_early=stopped)
        return doc
    finally:
        conn.close()
        shutil.rmtree(work, ignore_errors=True)


def _stamp(at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def write(doc: dict, baseline: dict | None = None, *, root: Path = RESULTS) -> Path:
    directory = Path(root) / doc["run"]
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "report.json").write_text(
        json.dumps(doc, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    (directory / "report.md").write_text(report.markdown(doc, baseline),
                                         encoding="utf-8")
    return directory


# --- the real seams ----------------------------------------------------------------------


def default_deps(project: dict) -> Deps:
    """The deployment's own: its queue roles, its forge, its Sandbox."""
    settings = config.forgejo()
    url = (f"{settings.internal_url.rstrip('/')}/{project['owner']}"
           f"/{project['repo']}.git")

    def clone(root, *, branch: str, admin: bool = False):
        # The forge's admin, for reading as for the seed's push: the `check`
        # service this runs in holds the admin's credentials and not the bot's
        # token, and the admin is the one account the default branch's
        # protection lets push. Nothing but the seed is ever pushed.
        return workspace.Checkout.create(
            root, clone_url=url, username=settings.admin_user,
            token=config.require("FORGEJO_ADMIN_PASSWORD"),
            default_branch=project["default_branch"], branch=branch)

    return Deps(planner=lambda: db.connect("planner"),
                human=lambda: db.connect_dsn(config.db_dsn("panel")),
                clone=clone, grade=public_source._grade_run,
                prices=cost.load_prices())


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m scripts.bench",
                                     description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("setup", "run"):
        command = commands.add_parser(name)
        command.add_argument("--project", required=True)
        command.add_argument("--suite", default="shop")
    commands.choices["setup"].add_argument(
        "--reseed", action="store_true",
        help="put the seed on top of a branch that is no longer the seed")
    runner = commands.choices["run"]
    runner.add_argument("--budget", required=True, type=Decimal,
                        help="USD; at or over it nothing more is released")
    runner.add_argument("--run", default="", help="resume this run's Tasks")
    runner.add_argument("--baseline", type=Path,
                        help="an earlier report.json to compare with")
    runner.add_argument("--keep", action="store_true",
                        help="leave the Tasks and their pull requests open")
    runner.add_argument("--timeout", type=float, default=TASK_TIMEOUT_S,
                        help="seconds to wait for one Task")
    runner.add_argument("--only", default="",
                        help="the keys of the Tasks to run, comma-separated")
    runner.add_argument("--until", type=float,
                        help="the run's hard end, seconds since the epoch")
    args = parser.parse_args(argv)
    try:
        suite = suites.load(args.suite)
        if getattr(args, "only", ""):
            suite = suites.subset(suite, [key for key in args.only.split(",") if key])
        probe = db.connect_dsn(config.db_dsn("panel"))
        try:
            project = project_row(probe, args.project)
        finally:
            probe.close()
        deps = default_deps(project)
        if args.command == "setup":
            print(setup(deps, suite, project, reseed=args.reseed))
            return 0
        baseline = None
        if args.baseline:
            baseline = json.loads(args.baseline.read_text(encoding="utf-8"))
        run_id = args.run or time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        doc = run(deps, suite, args.project, budget=args.budget, run_id=run_id,
                  keep=args.keep, timeout=args.timeout, until=args.until)
        directory = write(doc, baseline)
        print(report.markdown(doc, baseline))
        print(f"written to {directory}")
        if doc["stopped_by_budget"]:
            return 3
        return 4 if doc.get("stopped_early") else 0
    except (Refused, suites.SuiteError) as refusal:
        print(f"bench: {refusal}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
