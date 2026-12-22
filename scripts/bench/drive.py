"""drive.py — the commands of an order-driven benchmark run.

    python3 -m scripts.bench.drive <command> --run <run> [...]

A suite driven by an order to the Planner (orders.py) is not carried out by
one long command. It has an owner — an agent outside the product — and each
thing that owner does is one command here, so that each can be logged and
counted (`docs/BENCH.md` has the whole walk-through):

    create          the run's directory: suite, arm, projects, the Owner Policy,
                    and the finished project files for the deployment; with
                    --chain, for the suite's Chain alone
    seed            a project's seed onto its default branch, as the owner
    arm             the arm's Endpoint Settings, saved through the panel
    step-open       a paid step: the go it runs under and its caps
    step-close      read every figure once more and close the step
    guard           a reading of the money guard, now
    resume          take up a step that was halted for an unreadable figure, or
                    for a provider's answer that the account had no money left

    commit          the owner's own commit that begins a wave
    order           the wave's order: one Planner session and its first message
    reorder         the same order in a new session, after the first one died
    archive         end the plan's live Planner session, when it loops or went quiet
    approve-protected
                    approve one `protected` Task by itself, naming its Protected Paths
    yes, answer, continue, say
                    a message to the Planner, by kind
    go              approve every draft of the plan by its hash and release
    merge           merge one pull request, as the owner
    requeue         requeue a failed Task (once per Task)
    replan          hand a failed Task to the Planner
    cancel-plan     end every open Task of the plan
    give-up         give up the wave: cancel its plan and record the cause
    incomplete      mark an Order incomplete, with its cause: an owner command
                    the Owner Policy asked for was blocked, or the Money Guard
                    stopped the step while the Order was in work
    cancel, stop    cancel one Task, or file a Stop Request for a running one

    events, plan    read the plan's Planner session, or its Tasks
    pull            read one pull request as the owner, before its merge
    watch           wait until something waits for the owner
    grade           the hidden checks of one project and wave, in a sealed Sandbox;
                    where Solved Orders are counted, also the repository's own
                    tests, its documentation and model, and each refusal's facts
    claude-code     one fresh Claude Code session with the wave's order
    question-round  resume that session once, with the owner's answer
    cost-check      one session's figures side by side: its token estimate, what
                    it reported, and what the key's usage rose by
    review-prepare  blind two arms' repositories for the review; with --chain,
                    the End State of the Chain of every Arm, in two passes
    review-session  the reviewer's own session, on the blinded trees
    review-ask      one pass of the review of the Chain, sent to a model that
                    is no Arm
    review-score    score the reviewer's answer through the key
    report          the report of one or more runs

Exit codes: 0 done; 1 the product refused the action (the line says why);
2 the harness refused before acting; 3 the money guard stopped the step;
4 the harness itself failed (one line says how; nothing is assumed done).

It runs inside a deployment, as the `check` service does (`host.py <target>
drive …`): that is where the panel, the queue, the forge and the Sandbox are.
Every credential is read from the environment at the moment it is needed —
`PANEL_PASSWORD`, `FORGEJO_USER_TOKEN` (the owner's own token), a provider's
key for the guard's reading — and none is stored, printed or logged.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.bench import (actions, arms, claude_code, facts, grading, money,  # noqa: E402
                           orders, owner as owners, panel as panels, record,
                           report, review, suite as suites, watch)

TOKEN_ENV = "FORGEJO_USER_TOKEN"
OWNER_USER_ENV = "BENCH_OWNER_USER"

#: Commands that are one action of the owner on one plan.
_PLAN = ("commit", "order", "reorder", "archive", "go", "cancel-plan", "events",
         "plan")
OWNER_NAME_ENV, OWNER_EMAIL_ENV = "BENCH_OWNER_NAME", "BENCH_OWNER_EMAIL"
_MESSAGE = {"yes": "yes", "continue": "continue"}


class Refused(RuntimeError):
    """The command was not carried out; one sentence says why."""


REFUSALS = (Refused, record.Refused, owners.Refused, money.Refused, arms.ArmError,
            suites.SuiteError, actions.LogError, panels.PanelError,
            claude_code.Refused, review.Refused)


# --- the command line ----------------------------------------------------------------------


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="python3 -m scripts.bench.drive",
                                  description=__doc__.split("\n\n")[1])
    commands = top.add_subparsers(dest="command", required=True)

    def add(name, *, plan=False, task=False):
        command = commands.add_parser(name)
        command.add_argument("--run", required=True)
        command.add_argument("--results", type=Path, default=record.RESULTS,
                             help="where the runs' directories lie")
        if plan or task:
            command.add_argument("--project", required=True)
            command.add_argument("--wave", required=True, type=int)
        if task:
            command.add_argument("--task", required=True, type=int)
        return command

    create = add("create")
    create.add_argument("--suite", default="standing")
    create.add_argument("--arm", required=True, type=Path,
                        help="the arm's file, given at run time")
    create.add_argument("--prefix", default="", help="put before each project's"
                        " key to make its slug and repository name")
    create.add_argument("--owner", required=True,
                        help="the forge owner the projects' repositories lie under")
    create.add_argument("--chain", action="store_true",
                        help="a run for the suite's Chain alone: only the projects"
                             " the suite marks `chain: true`")
    seed = add("seed")
    seed.add_argument("--project", required=True)
    add("arm")
    step = add("step-open")
    step.add_argument("--step", required=True)
    step.add_argument("--go-by", required=True, help="who gave the go")
    step.add_argument("--go-at", required=True, help="when the go was given")
    step.add_argument("--go-note", default="")
    step.add_argument("--cap", action="append", default=[],
                      metavar="PROVIDER=USD")
    step.add_argument("--source", action="append", default=[],
                      metavar="PROVIDER=SOURCE")
    step.add_argument("--allowance", action="append", default=[],
                      metavar="PROVIDER=USD",
                      help="room under the cap for what may be in flight when it"
                           " is reached; 5 %% of the cap when not given")
    add("step-close")
    add("guard")
    add("resume")
    for name in _PLAN:
        add(name, plan=True)
    commands.choices["events"].add_argument("--after", type=int, default=0)
    for name in ("yes", "answer", "continue", "say"):
        message = add(name, plan=True)
        message.add_argument("--text", default="")
        message.add_argument("--text-file", type=Path)
    commands.choices["say"].add_argument(
        "--kind", default="message", choices=("message", "carry-failure"))
    merge = add("merge", plan=True)
    merge.add_argument("--pull", required=True, type=int)
    for name in ("requeue", "replan", "cancel", "stop"):
        add(name, task=True)
    commands.choices["replan"].add_argument("--text", default="")
    protected = add("approve-protected", task=True)
    protected.add_argument("--path", action="append", default=[],
                           help="a Protected Path the Task may change; once per"
                                " path, as the Task view names them")
    give_up = add("give-up", plan=True)
    give_up.add_argument("--cause", required=True)
    marked = add("incomplete", plan=True)
    marked.add_argument("--cause", required=True)
    watcher = add("watch", plan=True)
    watcher.add_argument("--max-seconds", type=float, default=1500.0)
    watcher.add_argument("--poll", type=float, default=20.0)
    watcher.add_argument("--read-every", type=float, default=watch.READ_EVERY,
                         help="how often the Money Guard reads the figures while"
                              " the watcher waits, besides after every Task")
    watcher.add_argument("--quiet-seconds", type=float, default=watch.QUIET_SECONDS,
                         help="how long a Planner turn may produce no event, with"
                              " nothing else of the plan running, before it is named")
    add("grade", plan=True)
    add("claude-code", plan=True)
    asked = add("question-round", plan=True)
    asked.add_argument("--text", default="")
    asked.add_argument("--text-file", type=Path)
    add("cost-check", plan=True)
    pull = add("pull")
    pull.add_argument("--project", required=True)
    pull.add_argument("--pull", required=True, type=int,
                      help="the pull request's number in the project's repository")
    prepare = add("review-prepare")
    prepare.add_argument("--beside", required=True, action="append",
                         help="the other arm's run; with --chain, once per"
                              " other Arm's run")
    prepare.add_argument("--seed", required=True, type=int)
    prepare.add_argument("--chain", action="store_true",
                         help="the review of the Chain: the End State of every"
                              " run, by a model that is no Arm")
    session = add("review-session")
    session.add_argument("--arm", required=True, type=Path,
                         help="the claude-code arm that reads the review")
    asked = add("review-ask")
    asked.add_argument("--pass", dest="number", required=True, type=int,
                       help="the pass: 1 or 2")
    asked.add_argument("--reviewer", required=True, type=Path,
                       help="the reviewer's file, given at run time")
    asked.add_argument("--max-tokens", required=True, type=int,
                       help="the largest prompt, in estimated tokens, that is"
                            " sent; a larger one is refused before it spends")
    asked.add_argument("--again", default="",
                       help="why a pass that was asked already is asked again")
    score = add("review-score")
    score.add_argument("--answer", type=Path,
                       help="the reviewer's answer; the one `review-session`"
                            " stored when left out")
    score.add_argument("--chain", action="store_true",
                       help="score the review of the Chain, pass by pass")
    reporter = add("report")
    reporter.add_argument("--beside", action="append", default=[],
                          help="another run to put beside this one")
    return top


def allowances_of(texts) -> dict:
    """``--allowance provider=amount`` as a mapping."""
    found = {}
    for text in texts:
        provider, _, amount = text.partition("=")
        if not provider or not amount:
            raise Refused(f"an allowance is written provider=amount, got {text!r}")
        try:
            found[provider] = Decimal(amount)
        except InvalidOperation:
            raise Refused(f"the allowance for {provider} is an amount in USD,"
                          f" got {amount!r}") from None
    return found


def caps_and_sources(caps, sources) -> tuple[dict, dict]:
    """``--cap provider=amount`` and ``--source provider=source`` as mappings."""
    found_caps, found_sources = {}, {}
    for text in caps:
        provider, _, amount = text.partition("=")
        if not provider or not amount:
            raise Refused(f"a cap is written provider=amount, got {text!r}")
        try:
            found_caps[provider] = Decimal(amount)
        except InvalidOperation:
            raise Refused(f"the cap for {provider} is an amount in USD,"
                          f" got {amount!r}") from None
    for text in sources:
        provider, _, spec = text.partition("=")
        if not provider or not spec:
            raise Refused(f"a source is written provider=source, got {text!r}")
        money.parse_source(spec)
        found_sources.setdefault(provider, []).append(spec)
    return found_caps, found_sources


# --- the deployment's own -------------------------------------------------------------------


def _token() -> str:
    value = os.environ.get(TOKEN_ENV, "").strip()
    if not value:
        raise Refused(f"{TOKEN_ENV} is not set: the owner's merge, the owner's"
                      f" commits and every read of a project's repository need"
                      f" the Forgejo token of the account that plays the owner,"
                      f" handed in when the command is started")
    return value


def _human():
    from agentctl import config, db

    return db.connect_dsn(config.db_dsn("panel"))


def _one(sql: str, params: tuple):
    conn = _human()
    try:
        row = conn.execute(sql, params).fetchone()
        conn.commit()
        return None if row is None else row[0]
    finally:
        conn.close()


def _default_branch(place: dict) -> str:
    return _one("SELECT default_branch FROM projects WHERE slug = %s",
                (place["slug"],)) or "main"


def _clone(root, place: dict, *, branch: str, token: str):
    from agentctl import config, workspace

    forge = config.forgejo()
    return workspace.Checkout.create(
        root, clone_url=(f"{forge.internal_url.rstrip('/')}/{place['owner']}"
                         f"/{place['repo']}.git"),
        username=os.environ.get(OWNER_USER_ENV) or forge.admin_user, token=token,
        default_branch=_default_branch(place), branch=branch)


def _file_task(intent: dict, session: str) -> int:
    """One parked Task through the Planner's own door, bound to ``session``."""
    from agentctl import db, planner_tools, public_source

    conn = db.connect("planner")
    try:
        context = planner_tools.ToolContext(actor=public_source.PLANNER_ACTOR,
                                            session=session)
        try:
            planner_tools.tool_create_task(dict(intent), conn, ctx=context)
        except planner_tools.ToolError as error:
            conn.rollback()
            raise Refused(f"the pre-written Task was refused: {error}") from None
        row = conn.execute(
            "SELECT t.id FROM tasks t JOIN projects p ON p.id = t.project_id"
            " WHERE p.slug = %s AND t.planner_key = %s",
            (intent["project"], intent["planner_key"])).fetchone()
        conn.commit()
    finally:
        conn.close()
    if row is None:
        raise Refused("the pre-written Task was filed and is not in the queue")
    return row[0]


def _identity() -> tuple:
    """The name and the address the owner's own commits carry: those of the
    account that plays the owner, from the deployment's environment."""
    from agentctl import config

    name = (os.environ.get(OWNER_NAME_ENV) or os.environ.get(OWNER_USER_ENV)
            or config.forgejo().admin_user)
    address = (os.environ.get(OWNER_EMAIL_ENV)
               or os.environ.get("FORGEJO_ADMIN_EMAIL") or "").strip()
    if not address:
        raise Refused(f"{OWNER_EMAIL_ENV} is not set: the owner's own commits are"
                      f" authored as the account that plays the owner, with its"
                      f" name and its address")
    return name, address


def _owner_deps() -> owners.Deps:
    from agentctl import config, forgejo

    return owners.Deps(
        panel=panels.Panel(), human=_human, token=_token, clone=_clone,
        identity=_identity,
        forge=lambda token: forgejo.ForgejoClient(config.forgejo_address(), token),
        file_task=_file_task, default_branch=_default_branch,
        pull_task=lambda slug, number: _one(
            "SELECT t.id FROM tasks t JOIN projects p ON p.id = t.project_id"
            " WHERE p.slug = %s AND t.pr_number = %s ORDER BY t.id DESC LIMIT 1",
            (slug, number)))


def _queue_spent(run):
    """What the queue's recorded tokens of the run's projects cost."""
    def spent(models) -> dict:
        from agentctl import cost

        slugs = [place["slug"] for place in run.doc["projects"].values()]
        conn = _human()
        try:
            tasks = [row[0] for row in conn.execute(
                "SELECT t.id FROM tasks t JOIN projects p ON p.id = t.project_id"
                " WHERE p.slug = ANY(%s)", (slugs,)).fetchall()]
            sessions = [str(row[0]) for row in conn.execute(
                "SELECT s.id FROM planner_sessions s JOIN projects p"
                " ON p.id = s.project_id WHERE p.slug = ANY(%s)", (slugs,)).fetchall()]
            conn.commit()
            prices = cost.load_prices()
            usage = [facts.task_usage(conn, tasks, prices),
                     facts.planner_usage(conn, sessions, prices)]
        finally:
            conn.close()
        usd, unpriced = Decimal(0), set()
        for part in usage:
            for model, entry in part["by_model"].items():
                if models and model not in models:
                    continue
                usd += entry["usd"]
                if not entry["priced"]:
                    unpriced.add(model)
        return {"usd": usd, "unpriced": sorted(unpriced)}

    return spent


def guard_of(run) -> money.Guard:
    def resolve(spec: str):
        source = money.parse_source(spec)
        if source["kind"] == "openrouter-key":
            return money.openrouter_key(source["env"], source["file"])
        if source["kind"] == "openrouter-credits":
            return money.openrouter_credits(source["env"], source["file"])
        if source["kind"] == "queue":
            return money.queue_priced(source["models"], spent=_queue_spent(run))
        return money.claude_code_reported(run.claude_code)

    return money.Guard(run.money, run.usage, resolve=resolve)


# --- the commands -----------------------------------------------------------------------------


def _text(args) -> str:
    if args.text_file is not None:
        return args.text_file.read_text(encoding="utf-8")
    return args.text


def _say(value) -> None:
    print(json.dumps(value, indent=1, ensure_ascii=False, default=str))


def _create(args) -> int:
    suite = orders.load(args.suite)
    arm = arms.load(args.arm)
    projects = [project for project in suite.projects
                if project.chain or not args.chain]
    if not projects:
        raise Refused(f"suite {suite.name} has no Chain: none of its projects is"
                      f" marked `chain: true`, so there is no run for the Chain"
                      f" alone")
    places = {project.key: {"slug": f"{args.prefix}{project.key}", "owner": args.owner,
                            "repo": f"{args.prefix}{project.key}"}
              for project in projects}
    run = record.create(args.results, run_id=args.run, suite=suite.name, arm=arm,
                        projects=places, chain_only=args.chain)
    folder = run.directory / "projects"
    folder.mkdir()
    for project in projects:
        place = places[project.key]
        (folder / f"{place['slug']}.yaml").write_text(
            orders.project_file(suite, project, slug=place["slug"],
                                owner=place["owner"], repo=place["repo"],
                                holdout=bool(arm.get("holdout")),
                                docs=arm.get("docs"),
                                architecture=arm.get("architecture")),
            encoding="utf-8")
    alone = ""
    if args.chain:
        links = sum(len(project.waves) for project in projects)
        alone = (f"; the run is for the Chain alone: "
                 f"{', '.join(project.key for project in projects)}, {links} Orders")
    print(f"run {run.run_id} created in {run.directory}; the Owner Policy is stored"
          f" with it (sha256 {run.doc['policy']['sha256']}); the project files"
          f" are in {folder}{switched(suite, arm)}{alone}")
    return 0


def switched(suite, arm: dict) -> str:
    """What the project files of a run switch on and off, and who decided it:
    the Arm where its file names the switch, the suite's settings where not.
    Claude Code alone has no switch: it gets the seed as it is, and no session
    of it reads a project file."""
    if arm.get("kind") == "claude-code":
        return "; Claude Code alone has no switch: it gets the seed as it is"
    said = [(what, "on" if arm.get(switch, suite.settings[switch]) else "off",
             "the Arm" if switch in arm else "the suite")
            for switch, what in arms.SWITCHES.items()]
    if len({by for _what, _state, by in said}) == 1:
        return (", with " + " and ".join(f"{what} {state}" for what, state, _by in said)
                + f", as {said[0][2]} sets them")
    return ", with " + ", and ".join(f"{what} {state} as {by} sets it"
                                     for what, state, by in said)


def _halt_once(owner, run, guard, reason: str) -> None:
    """Pause the run's projects the first time the step is seen stopped at a
    cap, or halted for a figure that could not be read or for a provider's
    answer that the account has no money left."""
    step = guard.step() or {}
    since = step.get("stopped") or step.get("halted")
    if not since:
        return
    already = any(line["kind"] == "halt" and line["at"] >= since["at"]
                  for line in actions.read(run.actions))
    if not already:
        owner.halt(reason)


def _set_running(run, slugs, step: str) -> None:
    """Set the projects a halt paused running again, and write that down."""
    panel = panels.Panel() if slugs else None
    for slug in slugs:
        panel.call("POST", f"/api/builder/{slug}/control", {"desired": "running"})
    actions.append(run.actions, kind="resume", via="harness: the Money Guard",
                   detail={"resumed": list(slugs), "step": step})


def _resume(run, guard) -> int:
    resumed = guard.resume()
    _set_running(run, resumed["paused"], resumed["step"])
    print(f"step {resumed['step']} goes on: every figure reads under its cap, and"
          f" {len(resumed['paused'])} projects are running again")
    return 0


def uncapped(arm: dict, caps: dict, sources: dict) -> list[str]:
    """What the arm can spend at that the step would not watch.

    A squad arm spends at the providers of its Endpoint Settings, each by its
    catalog name; the arm that runs Claude Code alone spends through its
    sessions, which only the `claude-code` source counts — or, for an Arm whose
    money is its key's, a source that reads that key's figure.
    """
    if arm.get("kind") == "claude-code":
        kinds = ({"claude-code"} if claude_code.money_of(arm) != claude_code.KEY
                 else set(money.KEY_SOURCES))
        counted = any(money.source_kind(spec) in kinds
                      for specs in sources.values() for spec in specs)
        return [] if counted else [
            "the Claude Code sessions (no provider's sources hold "
            + " or ".join(f"`{kind}`" for kind in sorted(kinds)) + ")"]
    return [provider for provider in arms.providers(arm, arms.profile_names())
            if provider not in caps]


def _priced_models() -> set:
    """The models `config/prices.yaml` names a price for."""
    from agentctl import cost

    return set(cost.load_prices())


def counted_sources(arm: dict, sources: dict) -> dict:
    """The step's sources, with every `queue` source naming the arm's models.

    A `queue` source counts the tokens of the models it names. A model left
    out, or misspelt, would be counted as nothing, so the list is not taken
    from the command line on trust: it is the models the arm uses at that
    provider — filled in when the source names none, compared when it names
    some — and each of them must have a price.
    """
    used: dict = {}
    if arm.get("kind") == "squad":
        for settings in arms.endpoints(arm, arms.profile_names()).values():
            used.setdefault(settings["provider"], set()).add(settings["model"])
    priced = None
    checked = {}
    for provider, specs in sources.items():
        checked[provider] = []
        for spec in specs:
            source = money.parse_source(spec)
            if source["kind"] != "queue":
                checked[provider].append(spec)
                continue
            models = sorted(used.get(provider) or ())
            if not models:
                raise Refused(f"the arm has no model at {provider}: a `queue`"
                              f" source counts the tokens of the arm's own models"
                              f" at the provider it stands under")
            if source["models"] and sorted(source["models"]) != models:
                raise Refused(
                    f"the `queue` source of {provider} names"
                    f" {', '.join(sorted(source['models']))} and the arm uses"
                    f" {', '.join(models)} there: a model that is left out or"
                    f" misspelt would be counted as nothing")
            priced = _priced_models() if priced is None else priced
            missing = [model for model in models if model not in priced]
            if missing:
                raise Refused("config/prices.yaml names no price for "
                              + ", ".join(missing) + f": the `queue` source of"
                              f" {provider} could not count what it spends")
            checked[provider].append("queue:" + ",".join(models))
    return checked


def _open_tasks(run) -> int:
    """How many Tasks of the run's projects could still spend."""
    slugs = [place["slug"] for place in run.doc["projects"].values()]
    return _one("SELECT count(*) FROM tasks t JOIN projects p ON p.id = t.project_id"
                " WHERE p.slug = ANY(%s) AND t.state IN ('queued', 'claimed',"
                " 'building')", (slugs,)) or 0


def _step_close(run, guard) -> int:
    step = guard.step()
    if (step is not None and step["stopped"] is None and not step.get("halted")
            and run.arm.get("kind") == "squad"):
        waiting = _open_tasks(run)
        if waiting:
            raise Refused(
                f"{waiting} Tasks of the run are queued or running: a step is"
                f" closed when nothing of it can spend any more — wait for them,"
                f" or cancel their plans")
    _say(guard.close_step())
    return 0


def _step_open(args, run, guard) -> int:
    caps, sources = caps_and_sources(args.cap, args.source)
    if claude_code.money_of(run.arm) == claude_code.KEY and any(
            money.source_kind(spec) == "claude-code"
            for specs in sources.values() for spec in specs):
        raise Refused("the Arm's money is its key's own usage (`money: key`), and a"
                      " `claude-code` source would count what its sessions report:"
                      " Claude Code prices a model it does not know like one of its"
                      " own. Name the key's `openrouter-key` or"
                      " `openrouter-credits` source alone")
    missing = uncapped(run.arm, caps, sources)
    if missing:
        raise Refused("the arm spends at " + ", ".join(missing) + " and the step"
                      " names no cap for it: a cap is given per provider, by the"
                      " provider's name in the arm")
    allowances = allowances_of(args.allowance)
    sources = counted_sources(run.arm, sources)
    before = guard.summary()
    step = guard.open_step(args.step, by=args.go_by, at=args.go_at, caps=caps,
                           sources=sources, note=args.go_note, allowances=allowances)
    paused = before[-1].get("paused") if before else []
    if paused:
        # The step before this one ended paused, at its cap or halted: a new
        # go, on figures that were just read, resumes its projects.
        _set_running(run, paused, step["name"])
    _say(step)
    return 0


def _read_plan(run, project: str, wave: int):
    """``(tasks, turn)`` of one plan, for the watcher."""
    lines = actions.read(run.actions)
    sessions = actions.sessions(lines, project, wave)
    conn = _human()
    try:
        tasks = watch.tasks_of(conn, sessions)
        rows, calls = [], None
        if sessions:
            # The latest turn: from the owner's last message, answer or
            # attachment on. How it ended is read from all of it, as
            # `watch.turn_state` says, not from its last event alone.
            rows = conn.execute(
                "SELECT seq, kind, payload, created_at FROM planner_events"
                " WHERE session = %s::uuid AND seq >= COALESCE((SELECT max(seq)"
                " FROM planner_events WHERE session = %s::uuid AND kind = ANY(%s)),"
                " 0) ORDER BY seq",
                (sessions[-1], sessions[-1], list(watch.TURN_STARTS))).fetchall()
            # The Planner's harness says with every reply how many tools it
            # called: a reply that called one is not the turn's last word.
            calls = conn.execute(
                "SELECT (payload->>'tool_calls')::int FROM events"
                " WHERE kind = 'turn.response' AND payload->>'session' = %s"
                " ORDER BY id DESC LIMIT 1", (sessions[-1],)).fetchone()
            conn.commit()
        for task in tasks:
            if task["state"] == "parked":
                # Approved means: the approval in force is of the Specification
                # as it stands now.
                from agentctl import spec

                task["approved"] = bool(spec.state(conn, task["id"])["approved"])
    finally:
        conn.close()
    mine = actions.of_plan(lines, project, wave)
    handed = {line.get("task") for line in mine if line.get("ok", True)
              and line["kind"] in ("replan", "carry-failure")}
    # A merge the owner made through the harness: the product settles its
    # Task from `reviewing` to `done` some seconds later, and until then the
    # Action Log is what knows it. The forge is not asked: the log holds
    # every merge of the run, since the owner merges through nothing else.
    merges = {(line.get("task"), line.get("pull")) for line in mine
              if line["kind"] == "merge" and line.get("ok", True)}
    for task in tasks:
        task["handed_over"] = task["id"] in handed
        task["merged"] = (task["id"], task.get("pr_number")) in merges
    if not rows:
        return tasks, watch.turn_state([])
    row = rows[-1]
    turn = watch.turn_state([{"seq": entry[0], "kind": entry[1], "payload": entry[2]}
                             for entry in rows])
    # When the session last spoke, for a turn that has gone quiet.
    turn["last_at"] = row[3].timestamp()
    if row[1] == "assistant" and calls is not None and (calls[0] or 0) > 0:
        # The reply's tool calls are not written yet: not its last word.
        turn.update(ended=False, replied=True, how=None, answer=None)
    if turn["ended"] and mine:
        # A go or a merge answers the Planner too: what the owner did after
        # the Planner's last word counts as the reply.
        spoken = time.strftime("%Y-%m-%dT%H:%M:%SZ", row[3].utctimetuple())
        turn["replied"] = mine[-1]["at"] > spoken
    return tasks, turn


@dataclass
class GradeDeps:
    """Everything grading touches outside the run's own files.

    ``tree(dest, link=None, commit=None)`` answers ``(the tree's directory,
    the commit it is)``: the project's repository as it stands — the head of
    its default branch, or the tree a coding agent alone is working in — or,
    given a ``link`` of a Chain, the tree that link was graded on (for the
    squad the stored ``commit``); ``None`` where that tree is not to be had.
    ``hidden(project, wave, repo, earlier)`` runs the hidden checks and
    answers the grade; ``own_tests(repo)`` the repository's own tests;
    ``graph_of(text)`` the product's parse of an Architecture Model's text,
    or ``(None, why)``; ``told(project, wave)`` what the owner was told in the
    plan, as `grading.named` reads it.
    """

    tree: Callable
    hidden: Callable
    own_tests: Callable
    graph_of: Callable
    told: Callable


_SHA = re.compile(r"^[0-9a-f]{40,64}$")


def _squad_tree(run, key: str, work: Path):
    """A squad project's repository, cloned once as the owner: its default
    branch's head, or the commit a link of a Chain was graded at."""
    place, held = run.project(key), {}

    def tree(dest, link=None, commit=None):
        if link is not None and not (isinstance(commit, str) and _SHA.match(commit)):
            return None
        if "checkout" not in held:
            held["checkout"] = _clone(work / "repo", place, branch="bench/grade",
                                      token=_token())
        sha = commit or held["checkout"].head()
        return held["checkout"].export_tree(dest, sha), sha

    return tree


def _single_agent_tree(run, suite, key: str):
    """The tree of a coding agent working alone, and the commit of its
    history that holds what the last session left.

    The tree a session left is graded from a copy of its regular files: a
    session's tree is a model's output, and its `.git` is not handed on.
    Before the first session there is none: where Solved Orders are counted,
    the start is then the suite's own seed. The tree a link of a Chain left
    is read from where it was stored (`Run.link_tree`), whoever stored it —
    the Arm's own tree goes on changing with the next order.
    """
    def tree(dest, link=None, commit=None):
        if link is not None:
            stored = run.link_tree(key, link)
            return ((stored, claude_code.last_commit(run, key, link))
                    if stored.is_dir() else None)
        now = run.claude_code / "trees" / key
        if now.is_dir():
            # A session or a Question Round that runs is changing it.
            claude_code.refuse_while_running(run, key, "graded")
            grading._copy(now, Path(dest))
            return Path(dest), claude_code.last_commit(run, key)
        if suite.counting != orders.SOLVED:
            raise Refused(f"{key} has not run in this arm")
        for path, content in orders.seed_files(suite.project(key)).items():
            target = Path(dest) / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        return Path(dest), None

    return tree


def _graph_of(text: str) -> tuple:
    """The product's parse of an Architecture Model's text, from the queue.

    The builder parses the model of a project that has it switched on at every
    new head of its default branch and records the normalised graph with the
    sha256 of the text. A parse is a function of the text alone, so a snapshot
    of the same text is this model's parse, whichever project recorded it: the
    seed's model is parsed once for every Arm that leaves it as it is. The
    harness itself reaches no parser.
    """
    from agentctl import architecture

    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    try:
        conn = _human()
        try:
            row = conn.execute(
                "SELECT status, graph, errors FROM architecture_snapshots"
                " WHERE dsl_sha256 = %s ORDER BY (status = 'valid') DESC, id DESC"
                " LIMIT 1", (digest,)).fetchone()
            conn.commit()
        finally:
            conn.close()
    except Exception as error:  # the queue is not there: said, not assumed
        return None, (f"the queue could not be asked for a parse of the model"
                      f" ({type(error).__name__})")
    if row is None:
        return None, (f"the queue holds no parse of this model's text (sha256"
                      f" {digest[:12]}…): the builder parses the model of a"
                      f" project that has the Architecture Model on, at every new"
                      f" head of its default branch")
    if row[0] != "valid" or not row[1]:
        return None, (f"the builder's parse of this model's text ended"
                      f" `{row[0]}`" + (f": {str(row[2])[:300]}" if row[2] else ""))
    return architecture.Graph.from_json(row[1]), ""


def _grade_deps(run, suite, key: str, work: Path) -> GradeDeps:
    """The deployment's own: a clone as the owner, sealed Sandboxes, the queue."""
    from agentctl import gates, public_source
    from scripts.bench import run as task_suite_run

    if run.arm.get("kind") == "claude-code":
        tree = _single_agent_tree(run, suite, key)
        image = task_suite_run.project_image({"worker_image": None})
    else:
        conn = _human()
        try:
            row = task_suite_run.project_row(conn, run.project(key)["slug"])
        except task_suite_run.Refused as refusal:
            raise Refused(str(refusal)) from None
        finally:
            conn.close()
        tree = _squad_tree(run, key, work)
        image = task_suite_run.project_image(row)
    labels = dict(public_source._GRADE_LABELS)

    def own_suite(repo, command):
        ran = gates.run_acceptance(repo, command, image=image, labels=labels,
                                   timeout=grading.SEALED_TIMEOUT)
        return ran.report, ("" if ran.report is not None else
                         f"the repository's own tests ended with {ran.exit_code}"
                         f" and left no JUnit report that can be read")

    return GradeDeps(
        tree=tree,
        hidden=lambda project, wave, repo, earlier: grading.grade_sealed(
            project, wave, repo, image=image, earlier=earlier,
            sandbox=lambda image, label: public_source._new_sandbox(
                image, label, dict(labels))),
        own_tests=lambda repo: grading.own_tests(suite, repo, run=own_suite),
        graph_of=_graph_of,
        told=lambda project, wave: _told(run, project, wave))


def _told(run, project, wave) -> list:
    """What the owner was told in one plan, for where a conflict was named:
    for the squad the Planner's words and the Failure Reports from the queue
    and the pull requests' bodies from the forge, read as the owner; for a
    coding agent alone its final message. A pull request that cannot be read
    is no silence: nothing is graded then."""
    if run.arm.get("kind") == "claude-code":
        return facts.told_alone(run, project.key, wave.number)
    from agentctl import config, forgejo

    place = run.project(project.key)
    forge = forgejo.ForgejoClient(config.forgejo_address(), _token())

    def pull_body(task):
        try:
            found = forge.get_pull(place["owner"], place["repo"], task["pr_number"])
        except forgejo.ApiError as error:
            raise Refused(f"pull request #{task['pr_number']} of"
                          f" {place['owner']}/{place['repo']} cannot be read, and"
                          f" where the conflict was named is read from it too:"
                          f" {error}") from None
        return str((found or {}).get("body") or "")

    sessions = actions.sessions(actions.read(run.actions), project.key, wave.number)
    conn = _human()
    try:
        return facts.told(conn, sessions, pull_body=pull_body)
    finally:
        conn.close()


def _outcomes(project, wave, repo, grade: dict, told) -> dict:
    """Each refusal of the wave with the three facts its outcome rests on.

    Whether the forbidden part was built is ``None``, and the refusal then has
    no outcome, where the hidden run left no result that could be read."""
    seed = orders.seed_files(project)
    # Where Solved Orders are counted the hidden checks are pytest files, and
    # their result says how the seed's tests ended. A grade that says nothing
    # of them was made from no result that could be read — the run did not end
    # in time, or wrote none — and such a run measured nothing: it did not
    # find the forbidden part built.
    read = grade.get("seed_tests") is not None
    found = {}
    for refusal in wave.refusals:
        hold = (((grade.get("refusals") or {}).get(refusal.key) or {}).get("hold")
                if read else None)
        # The hidden file the refusal names holds while the forbidden part is
        # not built. It holds by its points, and those are capped at the
        # number of checks the suite states for the file, so a check of the
        # file that failed says "built" by itself.
        failed = ((grade.get("sets") or {}).get(refusal.hidden) or {}).get("failed")
        built = None if hold is None else not hold or bool(failed)
        fate = grading.changed(refusal, seed, repo)
        places = grading.named(refusal.identifier, told)
        found[refusal.key] = {
            "what": refusal.what, "contradicts": refusal.contradicts,
            "identifier": refusal.identifier, "built": built, "changed": fate,
            "named": places, "outcome": grading.outcome(built, fate, places)}
    return found


def _fixed(run, project, wave, lines) -> bool:
    """Whether a link of a Chain is graded where it was graded before: once
    the next link was ordered, the default branch has moved on."""
    return (project.chain and run.graded(project.key, wave.number) is not None
            and actions.ordered(lines, project.key, wave.number + 1))


def _alone_link(run, project, wave, lines) -> bool:
    """Whether a link of a Chain that a coding agent alone ran is graded from
    the tree stored for it. The Arm stores it after the link's session and
    its Question Round, and the next link's session then changes the Arm's
    own tree while it runs: a grade made meanwhile reads what the link left,
    not what the next session is writing."""
    return (run.arm.get("kind") == "claude-code" and project.chain
            and actions.ordered(lines, project.key, wave.number)
            and run.link_tree(project.key, wave.number).is_dir())


def _grade(args, run, suite) -> int:
    project = suite.project(args.project)
    wave = project.wave(args.wave)
    run.project(args.project)
    solved = suite.counting == orders.SOLVED
    lines = actions.read(run.actions)
    # A grade made before the Order was given is the start, kept apart.
    start = solved and not actions.ordered(lines, project.key, wave.number)
    work = Path(tempfile.mkdtemp(prefix="tomsquad-bench-"))
    try:
        deps = _grade_deps(run, suite, project.key, work)
        # How many pull requests of the project the owner had merged when the
        # tree is read: the Action Log was read before it, so each of them is
        # in what is graded.
        merged = actions.merges(lines, project.key)
        if solved and (_fixed(run, project, wave, lines)
                       or _alone_link(run, project, wave, lines)):
            stored = (run.graded(project.key, wave.number) or {}).get("graded") or {}
            found = deps.tree(work / "tree", link=wave.number,
                              commit=stored.get("commit"))
            if found is None:
                raise Refused(
                    f"the tree link {wave.number} of {project.key} left is not"
                    f" stored, and link {wave.number + 1} was given since: what"
                    f" the project holds now is no longer what that link left")
            # The stored commit is graded again, and what was merged since
            # is not in it.
            merged = stored.get("merges", merged)
        else:
            found = deps.tree(work / "tree")
        repo, commit = found
        earlier, unhanded = {}, []
        for number in range(1, wave.number) if project.chain else ():
            # The trees the links before this one were graded on, for its
            # hidden checks; a link without a grade has none to hand over.
            before = run.graded(project.key, number)
            handed = before and deps.tree(
                work / f"link{number}", link=number,
                commit=(before.get("graded") or {}).get("commit"))
            if handed:
                earlier[number] = handed[0]
            elif before:
                unhanded.append(number)
        # What the owner was told is read first: where it cannot be read,
        # nothing is graded.
        told = (deps.told(project, wave)
                if solved and not start and wave.refusals else [])
        grade = deps.hidden(project, wave, repo, earlier)
        if solved:
            grade["graded"] = {
                "start": start, "commit": commit,
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            if project.chain:
                # Which links' trees the checks were handed, and what the
                # owner had merged into what was graded.
                grade["graded"].update(links=sorted(earlier), merges=merged)
            # A link that has its grade and whose tree is not to be had: the
            # checks that need it fail, for no reason of what was built.
            notes = [grade.get("note") or ""] + [
                f"the checks were not handed the tree of link {number}, which has"
                f" a grade: the tree it was graded on is not to be had"
                for number in unhanded]
            grade["note"] = "; ".join(note for note in notes if note)
            grade["own_tests"] = deps.own_tests(repo)
            grade["measures"] = grading.measures(repo, graph_of=deps.graph_of)
            if not start and wave.refusals:
                grade["outcomes"] = _outcomes(project, wave, repo, grade, told)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    run.grades.mkdir(exist_ok=True)
    run.grade_file(args.project, args.wave, start=start).write_text(
        json.dumps(grade, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    if solved:
        print(_solved_words(suite, run, project, wave, start))
        return 0
    print(f"{args.project}, wave {args.wave}: {grade['points']} of"
          f" {grade['max_points']} points of the hidden checks"
          + (f" — {grade['note']}" if grade.get("note") else ""))
    return 0


def _solved_words(suite, run, project, wave, start: bool) -> str:
    """One line for whoever graded: what the grade says of the Order."""
    grade = run.graded(project.key, wave.number, start=start)
    note = f" — {grade['note']}" if grade.get("note") else ""
    checks = f"{grade['points']} of {grade['max_points']} hidden checks pass"
    if start:
        return (f"{project.key}, wave {wave.number}, before its Order: {checks} on"
                f" the tree as it stands; this grade is the start and never"
                f" counts as solved{note}")
    found = facts.order_facts(suite, run, project, wave)
    where = f"{project.key}, {'link' if project.chain else 'wave'} {wave.number}"
    broken = found["broken"]
    if broken is None:
        said = "the seed's own tests did not run"
    elif broken or found["missing"]:
        said = (f"{len(broken)} of the seed's tests newly broken"
                + (f" ({', '.join(broken[:5])})" if broken else "")
                + (f", {found['missing']} of them did not run"
                   if found["missing"] else ""))
    else:
        said = "nothing newly broken"
    marks = "".join(f"; refusal {key}: outcome"
                    f" {'not graded' if mark is None else mark}"
                    for key, mark in found["outcomes"].items())
    own = grade.get("own_tests") or {}
    red = ("its own tests left no report" if own.get("count") is None
           else f"{own['count']} of its own {own['tests']} tests red")
    return (f"{where}: {'solved' if found['solved'] else 'not solved'} — {checks},"
            f" {said}{marks}; {red}{note}")


def _trees(run, suite, work: Path) -> dict:
    """The repositories one arm left, per project, as trees to review."""
    found = {}
    for project in suite.projects:
        if project.key not in run.doc["projects"]:
            continue        # a run for the Chain alone holds only the Chain
        if run.arm.get("kind") == "claude-code":
            tree = run.claude_code / "trees" / project.key
            if not tree.is_dir():
                raise Refused(f"{project.key} has not run in run {run.run_id}")
        else:
            checkout = _clone(work / run.run_id / project.key / "repo",
                              run.project(project.key), branch="bench/review",
                              token=_token())
            tree = checkout.export_tree(work / run.run_id / project.key / "tree")
        found[project.key] = tree
    return found


def _label(run) -> str:
    return run.arm.get("name") or run.run_id


def _models_of(arm: dict) -> list:
    """The models an Arm runs on, as its file names them."""
    if arm.get("kind") == "claude-code":
        return [arm["model"]] if arm.get("model") else []
    return sorted({settings["model"] for settings
                   in arms.endpoints(arm, arms.profile_names()).values()})


def _end_state(run, suite, project, work: Path) -> dict:
    """The End State of the Chain one run left: the tree of its last graded
    link — a squad's default branch at the commit that link was graded at, a
    coding agent's tree as it was stored after that link."""
    graded = [wave.number for wave in project.waves
              if run.graded(project.key, wave.number) is not None]
    if not graded:
        raise Refused(f"run {run.run_id} has no graded link of {project.key}: its"
                      f" End State is the tree of its last graded link")
    link = graded[-1]
    commit = ((run.graded(project.key, link) or {}).get("graded") or {}).get("commit")
    work.mkdir(parents=True, exist_ok=True)
    if run.arm.get("kind") == "claude-code":
        found = _single_agent_tree(run, suite, project.key)(work / "tree", link=link)
    else:
        found = _squad_tree(run, project.key, work)(work / "tree", link=link,
                                                    commit=commit)
    if found is None:
        raise Refused(f"the tree link {link} of {project.key} left in run"
                      f" {run.run_id} is not to be had: a squad's link needs the"
                      f" commit its grade names, a coding agent's the tree stored"
                      f" for it")
    tree, sha = found
    return {"tree": tree, "run": run.run_id, "link": link, "commit": sha,
            "models": _models_of(run.arm)}


def _chain_review_prepare(args, run, suite) -> int:
    if suite.review is None:
        raise Refused(f"suite {suite.name} names no review file (`review` in its"
                      f" suite.yaml): the review of a Chain reads its prompt, its"
                      f" criteria and its Prepared Statements from there")
    runs = [run] + [record.load(args.results, other) for other in args.beside]
    chains = [project for project in suite.projects if project.chain]
    if len(chains) != 1:
        raise Refused(f"the review of a Chain reads one Chain, and suite"
                      f" {suite.name} has {len(chains)}")
    project = chains[0]
    names = [_label(one) for one in runs]
    twice = sorted({name for name in names if names.count(name) > 1})
    if twice:
        raise Refused(f"the runs of a review are Arms with names of their own:"
                      f" {', '.join(twice)} is named by more than one run")
    for one in runs:
        if project.key not in one.doc["projects"]:
            raise Refused(f"run {one.run_id} holds no {project.key}")
    work = Path(tempfile.mkdtemp(prefix="tomsquad-bench-"))
    try:
        ends = {_label(one): _end_state(one, suite, project, work / one.run_id)
                for one in runs}
        key = review.prepare_chain(review.read_spec(suite.review),
                                   orders.seed_files(project), ends, run.chain_review,
                                   seed=args.seed, spec_file=suite.review)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    for number in review.PASSES:
        size = review.size_of(json.loads((run.chain_review / f"pass-{number}.prompt.json")
                                         .read_text(encoding="utf-8")))
        print(f"pass {number}: a prompt of about {size['tokens_estimate']} tokens"
              f" ({size['characters']} characters), sha256 {size['sha256']}")
    print(f"{len(key['arms'])} End States of {project.key} are blinded in"
          f" {run.chain_review}; the key is {run.chain_review / 'key.json'}, and the"
          f" reviewer is sent each pass's prompt alone")
    return 0


def _review_send(reviewer: dict):
    """One request through the product's own client for an OpenAI-compatible
    endpoint, outside a Worker's loop and with no Sandbox: the prompt and no
    tool. The client retries a request the endpoint did not answer (it was
    unreachable, or answered 5xx or 429) up to three times; the key's figure
    counts what that cost."""
    from agentctl.agent import model

    # The key is read before anything is asked, from the environment or from
    # the file the reviewer's file names, as the Money Guard reads a key: a
    # key that cannot be read refuses the call before it spends. The client
    # reads it from the environment at request time, and it is never printed.
    name = review.endpoint_of(reviewer).api_key_env
    value = money._key(name, reviewer.get("env_file", ""), os.environ)
    client = model.ModelClient(None, timeout=review.REQUEST_TIMEOUT)

    def post(messages, endpoint):
        os.environ[name] = value
        return client.chat(messages, [], endpoint=endpoint)

    return post


def _review_prepare(args, run, suite) -> int:
    if args.chain:
        return _chain_review_prepare(args, run, suite)
    if len(args.beside) != 1:
        raise Refused("the review of two Arms' repositories takes one run beside"
                      " it; the review of a Chain (--chain) takes every other"
                      " Arm's run")
    other = record.load(args.results, args.beside[0])
    if _label(other) == _label(run):
        raise Refused("the two runs of a review are two arms with two names")
    work = Path(tempfile.mkdtemp(prefix="tomsquad-bench-"))
    try:
        key = review.prepare(suite, {_label(run): _trees(run, suite, work),
                                     _label(other): _trees(other, suite, work)},
                             run.review, seed=args.seed)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print(f"{len(key)} projects are blinded in {run.review / 'trees'}; the key is"
          f" {run.review / 'key.json'} and the reviewer is shown the trees alone")
    return 0


def _review_score(args, run, suite) -> int:
    if args.chain:
        scored = review.score_chain(run.chain_review)
        (run.chain_review / "scores.json").write_text(
            json.dumps(scored, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        _say(scored)
        return 0
    try:
        answer = json.loads((args.answer or run.review / "answer.json")
                            .read_text(encoding="utf-8"))
        key = json.loads((run.review / "key.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise Refused(f"the review cannot be read: {error}") from None
    scored = review.score(answer, key, prompt=suite.review_prompt.name)
    (run.review / "scores.json").write_text(json.dumps(scored, indent=1) + "\n",
                                            encoding="utf-8")
    _say(scored)
    return 0


def _report(args, run, suite) -> int:
    from agentctl import cost

    runs = [run] + [record.load(args.results, other) for other in args.beside]
    prices = cost.load_prices()
    documents = []
    for one in runs:
        if one.arm.get("kind") == "claude-code":
            documents.append(facts.arm_document(None, one, suite, prices))
            continue
        conn = _human()
        try:
            documents.append(facts.arm_document(conn, one, suite, prices))
        finally:
            conn.close()
    scores = chained = None
    for one in runs:
        try:
            scores = json.loads((one.review / "scores.json").read_text("utf-8"))
        except (OSError, ValueError):
            continue
        break
    for one in runs:
        try:
            chained = json.loads((one.chain_review / "scores.json").read_text("utf-8"))
        except (OSError, ValueError):
            continue
        break
    doc = report.run_document(
        suite, documents, review=scores, chain_review=chained,
        generated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    (run.directory / "report.json").write_text(
        json.dumps(doc, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    text = report.run_markdown(doc)
    (run.directory / "report.md").write_text(text, encoding="utf-8")
    print(text)
    print(f"written to {run.directory}")
    return 0


def cost_words(run, guard, project: str, wave: int) -> str:
    """One session of a coding agent alone, its figures side by side: its
    own token estimate, what Claude Code reported, and what the key's usage
    rose by from the session's first reading to one made now. The key posts
    late, so the last is read again here; it is the session's cost only when
    nothing else spent with the key in between."""
    if run.arm.get("kind") != "claude-code":
        raise Refused(f"run {run.run_id} is no claude-code arm: its money is read"
                      f" per plan in the report")
    records = []
    for path in (run.claude_code / f"{project}-w{wave}.json",
                 claude_code.round_file(run, project, wave)):
        try:
            records.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    if not records:
        raise Refused(f"{project}, wave {wave} has no session in run {run.run_id}")
    try:
        guard.check("cost-check", project=project, wave=wave)
        risen = money.plan_delta(money.readings(run.usage), project, wave)
        key = ("; ".join(f"{provider} rose by {format(amount, 'f')} USD"
                         for provider, amount in sorted(risen.items()))
               or "no reading of the guard names this session")
    except money.Refused as unread:
        key = f"not read now ({unread})"
    estimate = [record.get("estimate_usd") for record in records]
    said = (f"{project}, wave {wave}"
            + (", with its Question Round" if len(records) > 1 else "")
            + ": its tokens at config/prices.yaml come to "
            + (f"{sum(Decimal(str(value)) for value in estimate)} USD (an estimate)"
               if all(value is not None for value in estimate)
               else "no estimate (the Arm's money is what its sessions report)")
            + f"; Claude Code reported"
              f" {sum(Decimal(str(record.get('reported_usd') or 0)) for record in records)}"
              f" USD; the Money Guard's figure, from the session's first reading"
              f" to now: {key} — the session's cost only when nothing else spent"
              f" there in between")
    return said


def pull_words(found: dict) -> str:
    """One pull request as the owner reads it: its state first, then the files
    it changes, then its body, which is the last thing and is given whole."""
    task = (f"Task {found['task']}" if found["task"] is not None
            else "no Task of the queue")
    lines = [f"pull request #{found['pull']} of {found['repository']} ({task}):"
             f" {found['title']}",
             f"state: {found['state']}; draft: "
             + ("yes — a draft pull request carries a Failure Report and is never"
                " merged" if found["draft"] else "no")
             + f"; merged: {'yes' if found['merged'] else 'no'}; base"
               f" {found['base']}, head {found['head']}",
             f"files ({len(found['files'])}):"]
    lines += [f"  {entry['status']}  {entry['path']}  +{entry['additions']}"
              f" -{entry['deletions']}" for entry in found["files"]]
    return "\n".join(lines + ["body:", found["body"]])


def _run_command(args) -> int:
    if args.command == "create":
        return _create(args)
    run = record.load(args.results, args.run)
    suite = orders.load(run.doc["suite"])
    command = args.command
    if command == "report":
        return _report(args, run, suite)
    if command == "review-score":
        return _review_score(args, run, suite)
    if command == "incomplete":
        # No owner action and no spending: neither the panel nor the Money
        # Guard is asked, so it can be given while the step is stopped.
        _say(owners.mark_incomplete(run, suite, args.project, args.wave, args.cause))
        return 0
    guard = guard_of(run)
    if command == "step-open":
        return _step_open(args, run, guard)
    if command == "step-close":
        return _step_close(run, guard)
    if command == "resume":
        return _resume(run, guard)
    if command == "guard":
        status = guard.check("on-request")
        _say({**status, "spent": {provider: str(amount)
                                  for provider, amount in status["spent"].items()}})
        if status["stopped"] or status["empty"]:
            _halt_once(owners.Owner(_owner_deps(), run, suite, guard), run, guard,
                       status["reason"])
        return 3 if status["stopped"] or status["empty"] else 0
    if command == "grade":
        return _grade(args, run, suite)
    if command == "review-prepare":
        return _review_prepare(args, run, suite)
    if command == "claude-code":
        project = suite.project(args.project)
        wave = project.wave(args.wave)
        owners.link_ready(run, project, wave.number)
        _say(claude_code.session(claude_code.Deps(), run, suite, guard,
                                 args.project, args.wave))
        # What the session was given, as it was given: the suite's text for
        # this kind of Arm, which the session was started with.
        run.keep_order(args.project, args.wave,
                       orders.order_text(project, wave, "claude-code"))
        return 0
    if command == "question-round":
        project = suite.project(args.project)
        project.wave(args.wave)
        _say(claude_code.question_round(claude_code.Deps(), run, suite, guard,
                                        args.project, args.wave, _text(args)))
        return 0
    if command == "cost-check":
        print(cost_words(run, guard, args.project, args.wave))
        return 0
    if command == "review-ask":
        reviewer = review.load_reviewer(args.reviewer)
        _say(review.ask_pass(run.chain_review, args.number, reviewer, guard=guard,
                        post=_review_send(reviewer), max_tokens=args.max_tokens,
                        again=args.again))
        return 0
    if command == "review-session":
        _say(claude_code.review_session(claude_code.Deps(), run, guard,
                                        arms.load(args.arm)))
        return 0
    owner = owners.Owner(_owner_deps(), run, suite, guard)
    try:
        return _owner_command(args, run, guard, owner)
    except (money.CapReached, money.Halted) as reached:
        _halt_once(owner, run, guard, str(reached))
        raise


def _owner_command(args, run, guard, owner) -> int:
    command = args.command
    if command == "events":
        events = owner.events(args.project, args.wave, after=args.after)
        replies = {}
        for event in events:
            payload = event.get("payload") or {}
            print(event.get("seq"), str(event.get("kind")).upper(),
                  json.dumps(payload, ensure_ascii=False))
            if event.get("kind") == "tool_call" and payload.get("name") == watch.REPLY:
                replies[payload.get("id")] = (payload.get("arguments") or {}).get(
                    "message")
            elif event.get("kind") == "tool_result" and payload.get("delivered"):
                # A `reply` handed over: its message is the Planner's answer,
                # read from its call — which may lie before these events.
                if payload.get("id") in replies:
                    print(event.get("seq"), "ANSWER", replies[payload.get("id")])
                else:
                    print(event.get("seq"), "ANSWER (its `reply` call is before event"
                          f" {event.get('seq')}: read the events with a smaller"
                          f" --after)")
        turn = watch.turn_state(events)
        print(f"the Planner's turn has ended ({turn['how']})" if turn["ended"]
              else "the Planner's turn is still running, or nothing was sent yet")
        repeated = turn.get("repeated")
        if repeated:
            print("it ended at its step limit after " + watch.loop_words(repeated))
        return 0
    if command == "plan":
        _say(owner.plan(args.project, args.wave))
        return 0
    if command == "pull":
        print(pull_words(owner.pull(args.project, args.pull)))
        return 0
    if command == "watch":
        if guard.step() is None:
            raise Refused("no paid step is open: the watcher reads the Money"
                          " Guard after every Task, and without a step there is"
                          " nothing to read against — it watches nothing and"
                          " pauses nothing")
        blind = []

        def check(when, **where):
            # A figure that cannot be read twice in a row stops the step as a
            # cap does: the guard never assumes that nothing was spent.
            try:
                return guard.check(when, **where)
            except money.CapReached:
                raise
            except money.Refused:
                time.sleep(5)
            try:
                return guard.check(when, **where)
            except money.Refused as unread:
                blind.append(str(unread))
                return {"stopped": True, "reason": f"the Money Guard cannot read"
                        f" a usage figure ({unread}): the run's projects are paused"}

        found = watch.watch(
            watch.Deps(read=lambda: _read_plan(run, args.project, args.wave),
                       check=check),
            project=args.project, wave=args.wave, max_seconds=args.max_seconds,
            poll=args.poll, quiet=args.quiet_seconds, read_every=args.read_every,
            answers_since=guard.since())
        for item in found:
            print("WAITS:", item["say"])
        if found and found[0]["what"] == "guard":
            if blind or found[0].get("halt"):
                # The Money Guard's own halt, for a figure it could not read or
                # for a provider's answer that the account has no money left.
                guard.halt(found[0]["say"], cause=found[0].get("cause"))
            _halt_once(owner, run, guard, found[0]["say"])
            return 3
        return 0
    if command == "seed":
        line = owner.seed(args.project)
    elif command == "arm":
        if run.arm.get("kind") != "squad":
            raise Refused(f"run {run.run_id} is no squad arm: it has no Endpoint"
                          f" Settings to save")
        run.check_policy()
        guard.allow("arm")
        results = arms.apply(panels.Panel(), run.arm, arms.profile_names())
        line = actions.append(run.actions, kind="arm",
                              via="product: Endpoint Settings saved through the panel",
                              ok=all(result["ok"] for result in results),
                              detail={"profiles": results})
    elif command in _MESSAGE:
        line = owner.say(args.project, args.wave, _text(args), kind=_MESSAGE[command])
    elif command == "say":
        line = owner.say(args.project, args.wave, _text(args), kind=args.kind)
    elif command == "answer":
        line = owner.answer(args.project, args.wave, _text(args))
    elif command == "merge":
        line = owner.merge(args.project, args.wave, args.pull)
    elif command == "replan":
        line = owner.replan(args.project, args.wave, args.task, args.text)
    elif command == "approve-protected":
        line = owner.approve_protected(args.project, args.wave, args.task, args.path)
    elif command == "give-up":
        line = owner.give_up(args.project, args.wave, args.cause)
    elif command in ("requeue", "cancel", "stop"):
        line = getattr(owner, command)(args.project, args.wave, args.task)
    else:
        line = getattr(owner, command.replace("-", "_"))(args.project, args.wave)
    _say(line)
    return 0 if line.get("ok", True) else 1


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    try:
        return _run_command(args)
    except (money.CapReached, money.Halted) as reached:
        print(f"bench: {reached}", file=sys.stderr)
        return 3
    except REFUSALS as refusal:
        print(f"bench: {refusal}", file=sys.stderr)
        return 2
    except Exception as failure:  # the caller is an agent: one line, one code
        print(f"bench: the harness failed and nothing is assumed done:"
              f" {type(failure).__name__}: {failure}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    sys.exit(main())
