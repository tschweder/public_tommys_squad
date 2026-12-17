"""agentctl command-line entry — the human's own commands.

`agentctl run` is the builder service's entry: it starts
``builder.main()``. `merge <project> <number>` is the human's merge route
(no agent merges), the second layer behind Forgejo's branch
protection. `release`, `requeue` and `cancel <task-id>` are the human's Task
actions: only the human performs them, and these three
commands are the CLI's half of them. `approve <task-id>` approves a parked
Task's specification — the step a release needs first — and `revise <task-id>`
brings a Task that is not running back to `parked`, as a draft. A running Task
is not cancelled but stopped: `stop <task-id> --epoch <n>` files the Stop
Request for the execution named, and `cancel` on such a Task names that
command. `cancel-plan <session>` ends every Task of one Planner session that
runs or waits, in one action; the release of a Task that replaces another ends
the replaced one in the same transaction. `status [--project <slug>]` is the
pull channel: it prints what is waiting on the human, read from the
queue and nothing else. `history [--project <slug>] [--task <id>]`
prints the run history from the `events` table: the executions,
newest first, or one Task's executions with their attempts and transitions.

`release plan` and `release apply` are the human's *deployment* commands:
`plan` computes the release manifest, runs its pre-flight
and prints what would change, writing nothing; `apply` re-runs the pre-flight,
records exactly one manifest, brings the stack up on exactly that manifest's
images with Compose's own `up -d`, and files the smoke Task — it files it
and does not release it, so its output names the Task a person has to
release. `release status` prints the last release and its smoke state. They run
in the `cli` service, the human's own, and nothing else calls them.

The `cli` service is the human's: the `tools` profile, no ports, no secrets
volume and no Docker socket. `merge` needs the human's own Forgejo token,
which is passed per run with ``-e FORGEJO_USER_TOKEN`` — never stored in the
stack, never read from a file, and never an argument that lands in a process
list.
"""

from __future__ import annotations

import argparse
import getpass
import os
import subprocess
import sys
import time

from . import (builder, config, db, debuglog, forgejo, history, merge, projects, queue,
               release, spec, status)

COMPONENT = "cli"

# The human's own Forgejo token, supplied when they run the tool.
# It is not a deployment value: it is not in .env, not in a file and not in
# the stack's secrets volume.
USER_TOKEN_VARIABLE = "FORGEJO_USER_TOKEN"

# The three human actions, and the word each reports with. Only the panel's
# routes and this module reach these functions: the database grants the
# SQL behind them to tomsquad_human alone.
HUMAN_ACTIONS = {
    "release": queue.release,
    "requeue": queue.requeue,
    "cancel": queue.cancel,
    # Bring a queued, failed or needs_rebase Task back to `parked`, as a draft.
    "revise": queue.revise,
}

HUMAN_DONE = {"release": "released", "requeue": "requeued", "cancel": "cancelled",
              "revise": "revised"}

# The release's own verbs, read from the release module so the parser
# and the dispatch below cannot name different ones. A release of the stack is the
# human's command like the three above, kept apart from them on purpose:
# `agentctl release <task-id>` releases a *Task*, and the verbs reach a
# parser of their own, never a Task id.
RELEASE_VERBS = release.RELEASE_VERBS

# What `release plan` and `release apply` say about themselves, by verb: the parser
# reads this dict, so a verb's help and its meaning stay one line.
RELEASE_VERB_HELP = {
    "plan": {"help": "Compute the release manifest and its pre-flight; print what"
                     " would change. Records nothing and starts nothing."},
    "apply": {"help": "Re-run the pre-flight, record one manifest, start the stack"
                      " on exactly its images, and file the smoke Task. A release"
                      " is deployed only once that Task reaches reviewing, and you"
                      " release it."},
    "status": {"help": "The last release and its smoke state — deployed,"
                       " progressing, degraded, timeout, skipped, or not smoked."},
    "rollback": {"help": "Restore a recorded release — the one before the release in"
                         " force, or --to <manifest-id> — and skip the smoke run."},
}


def _db_connection():
    """A connection with the panel's role — the human's services' role.

    Release, requeue and cancel are the panel's and the CLI's to run and no
    agent's; the merge tool reads the queue the same way, because
    reading the Task and its frozen record is what the guard is.
    """
    return db.connect_dsn(config.db_dsn("panel"))


def _project_row(conn, slug: str):
    """The queue's project row for ``slug``, or None. The cache bootstrap
    writes from the project files; the guard needs its owner/repo."""
    row = conn.execute(
        "SELECT slug, owner, repo, default_branch FROM projects WHERE slug = %s",
        (slug,),
    ).fetchone()
    conn.commit()
    if row is None:
        return None
    return {"slug": row[0], "owner": row[1], "repo": row[2], "default_branch": row[3]}


def _human_token() -> str:
    """The human's own Forgejo token: the environment, or a prompt.

    Never `.env`, never a file, never an argument and never the bot's token.
    An empty answer is a refusal, not an anonymous merge attempt.
    """
    token = (os.environ.get(USER_TOKEN_VARIABLE) or "").strip()
    if token:
        return token
    return getpass.getpass("Forgejo token: ").strip()


def _forge_url() -> str:
    """The forge's address for the merge tool: the one inside the stack.

    ``FORGEJO_ROOT_URL`` is the address a person opens in a browser; the `cli`
    service runs in a container, where a loopback root URL
    (`http://127.0.0.1:3200/`) is the container itself. The builder reaches the
    forge at its internal address, and so does the merge tool.
    """
    return config.forgejo_address()


def _read_marks(text: str | None) -> set[int] | None:
    """`--read 5,7` as ``{5, 7}``; None for anything else."""
    if text is None:
        return set()
    marks = set()
    for part in text.split(","):
        part = part.strip()
        if not part.isdigit() or int(part) <= 0:
            return None
        marks.add(int(part))
    return marks


def _say(line: str) -> None:
    """One line, out at once: without a terminal stdout is block-buffered, and a
    follow-merge's lines would arrive only when it ends."""
    print(line, flush=True)


def _merge(args: argparse.Namespace, connect) -> int:
    """`agentctl merge <project> <number>` — the human's own merge route.

    `agentctl merge <project> --plan <session> [--follow] [--read <task>,…]` is
    the same route over a plan: the pull requests of the Tasks one Planner
    session filed, as they become ready, each behind the guard; `--follow`
    waits for the builder, and `--read` names the Tasks whose Findings or
    Review the human has read, so the follow-merge merges them too.
    """
    if (args.number is None) == (args.plan is None):
        print("usage: give a pull request number or --plan <session>, not both",
              file=sys.stderr)
        return 2
    if args.follow and args.plan is None:
        print("usage: --follow follows a plan — give --plan <session>",
              file=sys.stderr)
        return 2
    read = _read_marks(args.read)
    if read is None or (read and args.plan is None):
        print("usage: --read <task>[,<task>] names Tasks of a plan — give --plan"
              " <session> and Task ids", file=sys.stderr)
        return 2
    web_url = config.optional("FORGEJO_ROOT_URL")
    token = _human_token()
    if not token:
        _say("refused: no Forgejo token was given")
        return 1

    connection = connect() if connect is not None else _db_connection()
    try:
        project = _project_row(connection, args.project)
        if project is None:
            _say(f"refused: no project {args.project!r} in the queue")
            return 1
        forge = forgejo.ForgejoClient(_forge_url(), token)
        if args.plan is not None:
            try:
                merged = merge.follow(connection, forge, project, args.plan,
                                      token=token, wait=args.follow, read=read,
                                      web_url=web_url, say=_say)
            except merge.MergeRefused as stopped:
                _say(f"stopped: {stopped}")
                return 1
            _say(f"the plan is merged: {len(merged)} pull request"
                 f"{'' if len(merged) == 1 else 's'} now")
            return 0
        try:
            merge.merge(connection, forge, project, args.number, token=token)
        except merge.MergeRefused as refused:
            _say(f"refused: {refused}")
            return 1
    finally:
        connection.close()

    _say(f"merged #{args.number}")
    return 0


def _human(args: argparse.Namespace, connect, action: str) -> int:
    """`agentctl release|requeue|cancel <task-id>` — the human's own actions.

    Read over a connection with the panel's role, like the human's other
    commands: the panel's role is the one that may act as ``tomsquad_human``.
    A Task in the wrong state is reported, never forced.
    """
    connection = connect() if connect is not None else _db_connection()
    try:
        task = queue.task(connection, args.task)
        if task is None:
            print(f"Task {args.task} is unknown")
            return 1
        try:
            granted = HUMAN_ACTIONS[action](connection, args.task, "cli")
        except queue.ReleaseRefused as refused:
            # The queue's own sentence: a replaced Task that has a pull request.
            print(str(refused))
            return 1
        if not granted:
            current = queue.task(connection, args.task)
            state = "unknown" if current is None else current["state"]
            if (action == "release" and state == "parked"
                    and not spec.state(connection, args.task)["approved"]):
                print(f"Task {args.task}'s specification is not approved —"
                      f" `agentctl approve {args.task}` first")
            elif action == "cancel" and state in ("claimed", "building"):
                # A running Task is stopped, not cancelled: name the command
                # that files the Stop Request for the execution it runs now.
                epoch = current["claim_epoch"]
                print(f"Task {args.task} is {state} — a running Task is stopped,"
                      f" not cancelled: `agentctl stop {args.task} --epoch {epoch}`"
                      f" files a Stop Request for execution e{epoch}, which ends it"
                      f" at its next Worker boundary")
            else:
                print(f"Task {args.task} is {state}")
            return 1
        # A cancelled Task never becomes done: the Tasks waiting on it are
        # never workable until a relation is unlinked, so the answer names them.
        waiting = (status.stalled(connection, blocker_ids=[args.task])
                   if action == "cancel" else [])
        replaced = (queue.replaced_now(connection, args.task)
                    if action == "release" else None)
        connection.commit()
    finally:
        connection.close()
    print(f"{HUMAN_DONE[action]} Task {args.task}")
    if replaced is not None:
        if replaced["stopping"]:
            print(f"  it replaces Task {replaced['task']}, which is"
                  f" {replaced['state']}: a Stop Request for execution"
                  f" e{replaced['epoch']} ends it at its next Worker boundary; the"
                  f" Tasks that waited on it wait on Task {args.task}")
        else:
            print(f"  it replaces Task {replaced['task']}, which is"
                  f" {replaced['state']} now; the Tasks that waited on it wait on"
                  f" Task {args.task}")
    for entry in waiting:
        print(f"  Task {entry['id']} ({entry['state']}) now waits on cancelled"
              f" Task {args.task} — unlink it in the Task view, or cancel it")
    return 0


def _stop(args: argparse.Namespace, connect) -> int:
    """`agentctl stop <task-id> --epoch <n>` — the human stops a running Task.

    The Stop Request is bound to the execution the human names; a request for
    an epoch the Task no longer runs does nothing, and says why. The Scheduler
    ends the execution at its next Worker boundary.
    """
    connection = connect() if connect is not None else _db_connection()
    try:
        if queue.task(connection, args.task) is None:
            print(f"Task {args.task} is unknown")
            return 1
        request = queue.request_stop(connection, args.task, args.epoch, "cli")
        if request is None:
            filed = queue.stop_requests(connection, args.task)
            print(filed[-1]["reason"] if filed else
                  f"Task {args.task} cannot be stopped")
            return 1
    finally:
        connection.close()
    print(f"stop requested for Task {args.task}, execution e{args.epoch}"
          f" (request {request}): it ends at its next Worker boundary")
    return 0


def _cancel_plan(args: argparse.Namespace, connect) -> int:
    """`agentctl cancel-plan <session>` — the owner ends a plan in one action.

    Every Task the Planner session filed that is parked, queued or failed is
    cancelled, every claimed or building one gets a Stop Request, and the ones
    waiting with a pull request are named and left alone.
    """
    connection = connect() if connect is not None else _db_connection()
    try:
        known = connection.execute(
            "SELECT 1 FROM planner_sessions WHERE id::text = %s",
            (args.session,)).fetchone()
        connection.commit()
        if known is None:
            print(f"Session {args.session} is unknown")
            return 1
        answer = queue.cancel_plan(connection, args.session, "cli")
    finally:
        connection.close()
    for task_id in answer["cancelled"]:
        print(f"cancelled Task {task_id}")
    for entry in answer["stopped"]:
        print(f"stop requested for Task {entry['task']}, execution e{entry['epoch']}")
    for entry in answer["left"]:
        print(f"left Task {entry['task']} ({entry['state']}): its pull request is"
              f" yours to merge or close")
    if not (answer["cancelled"] or answer["stopped"] or answer["left"]):
        print("nothing to end: every Task of this plan is done or cancelled")
    return 0


def _approve(args: argparse.Namespace, connect) -> int:
    """`agentctl approve <task-id>` — the owner approves the specification.

    What is approved is the specification the queue holds now; the command
    prints its version and hash. A `protected` Task needs `--allow-protected`,
    the owner's word for the Protected Paths it names.
    """
    connection = connect() if connect is not None else _db_connection()
    try:
        task = queue.task(connection, args.task)
        if task is None:
            print(f"Task {args.task} is unknown")
            return 1
        named = []
        if task["task_type"] == spec.PROTECTED:
            slug = connection.execute("SELECT slug FROM projects WHERE id = %s",
                                      (task["project_id"],)).fetchone()[0]
            named = spec.protected_named(queue.plan(connection, args.task),
                                         projects.protected_for(slug))
            if not args.allow_protected:
                print(f"Task {args.task} changes protected paths"
                      f" ({', '.join(named) or 'none named'}) — approve it with"
                      f" --allow-protected")
                return 1
        try:
            version = queue.approve(connection, args.task, "cli", protected=named)
        except queue.SpecRefused as refused:
            print(str(refused))
            return 1
        sha256 = spec.state(connection, args.task)["sha256"]
    finally:
        connection.close()
    print(f"approved Task {args.task}: specification version {version}, sha256 {sha256}")
    return 0


def _release_deps(connect):
    """The `release` module's seam, as the CLI builds it: the panel's connection.

    The injection point. `release.Deps` wants the connection factory and
    the runner side by side, and the CLI hands in its own `connect` when it has
    one — a test's — and its own database role otherwise (`_db_connection`).

    `owns=False`: `_release` opens the one connection the command needs, closes it
    at the end like the human's other commands, and the release module must not
    close a connection it was lent.
    """
    factory = connect if connect is not None else _db_connection
    return release.Deps(
        connect=factory,
        run=subprocess.run,
        # The runner is the seam: a revision is one more command it answers.
        revision=lambda: _revision(subprocess.run),
        clock=time.monotonic,
        owns=False,
    )


def _revision(run) -> str:
    """The commit a release deploys, through the release module's own reading."""
    return release.deployed_revision(run=run)


def _release(args: argparse.Namespace, connect) -> int:
    """`agentctl release plan|apply|status|rollback` — the human's commands.

    `plan` writes nothing and says what would change. `apply` re-runs the
    pre-flight against the facts now, refuses (exit 1, naming each disagreement)
    a manifest that has gone stale since it was planned, records one manifest,
    starts the stack on exactly its images and **files** the smoke Task —
    files it and never releases it, so the output names the Task a person has to
    release. `status` reads the last release and its smoke state from the
    two stores and writes nothing. `rollback` restores the release before
    the one in force — or the one `--to` names — in the pre-flight's backward mode,
    records the restoration as a step and **skips the smoke run**, because the
    release it restores already passed one; a target ahead of the database is
    refused by name, with the restore procedure named as the answer. A deploy that
    failed exits 1 with what it printed, and no verb merges, pushes or releases a
    Task.
    """
    deps = _release_deps(connect)
    if args.verb == "rollback":
        rolled = release.rollback(deps, args.to)
        print(rolled.text(), end="")
        return 0 if rolled.deployed else 1
    if args.verb == "status":
        connection = deps.connect()
        try:
            print(release.status_text(connection), end="")
        finally:
            close = getattr(connection, "close", None)
            if close is not None:
                close()
        return 0
    # `apply --dry-run` is `plan`, so it takes the same path,
    # before any connection is opened and long before a row could be written.
    if args.verb == "plan" or args.dry_run:
        planned = release.plan(deps)
        print(planned.text(), end="")
        return 0 if planned.allowed else 1
    # One connection for the whole command, as the human's other commands take one.
    connection = deps.connect()
    try:
        planned = release.plan(deps)
        print(planned.text(), end="")
        if not planned.allowed:
            return 1
        applied = release.apply(deps, planned.manifest)
        print(applied.text(), end="")
        return 0 if applied.deployed else 1
    finally:
        close = getattr(connection, "close", None)
        if close is not None:
            close()


def _status(args: argparse.Namespace, connect) -> int:
    """`agentctl status [--project <slug>]` — the pull channel.

    Read over a connection with the panel's role, like the human's other
    commands: the queue is the board and `status` never asks Forgejo
    anything.
    """
    connection = connect() if connect is not None else _db_connection()
    try:
        print(status.render(status.collect(connection, args.project)), end="")
    finally:
        connection.close()
    return 0


def _stamp(value) -> str:
    """One history timestamp for the terminal; an absent time reads '-'."""
    return "-" if value is None else value.isoformat()


def _print_executions(rows) -> None:
    """The run history's executions, one line each, as ``history.executions``
    returns them — newest first."""
    if not rows:
        print("no executions.")
        return
    for row in rows:
        count = row["events"]
        print(f"{row['project']} task {row['task']} e{row['epoch']}: "
              f"{count} event{'s' if count != 1 else ''} from "
              f"{', '.join(row['components'])} - {row['state']} - "
              f"{_stamp(row['first_ts'])} .. {_stamp(row['last_ts'])}")


def _print_timeline(task, rows) -> None:
    """One Task's executions, oldest first, with their attempts and
    transitions."""
    if not rows:
        print(f"Task {task} has no executions.")
        return
    print(f"Task {task}: {len(rows)} execution{'s' if len(rows) != 1 else ''}")
    for execution in rows:
        print(f"  e{execution['epoch']}: {len(execution['attempts'])} attempt(s), "
              f"{len(execution['transitions'])} transition(s) - "
              f"{_stamp(execution['started_at'])} .. "
              f"{_stamp(execution['finished_at'])}")
        for attempt in execution["attempts"]:
            reason = f" - {attempt['reason']}" if attempt["reason"] else ""
            print(f"    attempt {attempt['id']} {attempt['stage']}/"
                  f"{attempt['worker']} #{attempt['attempt_no']}: "
                  f"{attempt['outcome']}{reason}")
        for transition in execution["transitions"]:
            print(f"    transition {_stamp(transition['ts'])}: "
                  f"{transition['from']} -> {transition['to']}")


def _history(args: argparse.Namespace, connect) -> int:
    """`agentctl history [--project <slug>] [--task <id>]` — the run history.

    Read over a connection with the panel's role, like the human's other
    commands: the events table is the run history and the panel's
    role may read it. Without ``--task`` it prints the executions, newest
    first; with one it prints that Task's executions, oldest first, with
    their attempts and transitions. History is read-only: it writes nothing.
    """
    connection = connect() if connect is not None else _db_connection()
    try:
        if args.task is not None:
            _print_timeline(args.task, history.timeline(connection, args.task))
        else:
            _print_executions(history.executions(connection, project=args.project))
    finally:
        connection.close()
    return 0


def _release_task_parser(sub) -> None:
    """`agentctl release <task-id>` — the human's Task action.

    One integer position and no sub-command, so a verb is never taken for a Task id.
    A bare `release` is this parser's line, and argparse refuses it for the missing id
    — the answer it has always given.
    """
    task_p = sub.add_parser(
        "release",
        help="Release a Task, as the human. A release of the *stack* is"
             " `release plan` / `release apply`.")
    task_p.add_argument("task", type=int, help="Task id.")
    task_p.set_defaults(task_action="release")


def _release_stack_parser(sub) -> None:
    """`agentctl release plan|apply|status|rollback` — the stack's parser.

    A second parser for the one command name `release`: this one takes only
    the verbs, so a line that reaches it can start a release and nothing else —
    `status` and `rollback` sit beside the two. `main` builds one of
    the two, chosen by the line's first argument (`_release_parser`), and they share
    no grammar at all.
    """
    stack_p = sub.add_parser(
        "release",
        help="Release the *stack*: `release plan` (writes nothing), `release"
             " apply` (records, deploys, files the smoke Task), `release status`"
             " (the last release and its smoke state) or `release rollback"
             " [--to <id>]` (restores a recorded release, no smoke). A release of"
             " a Task is `release <task-id>`.")
    verbs = stack_p.add_subparsers(dest="verb", required=True)
    for verb in RELEASE_VERBS:
        verb_p = verbs.add_parser(verb, **RELEASE_VERB_HELP[verb])
        verb_p.set_defaults(task_action=None, verb=verb, to=None)
        if verb == "apply":
            verb_p.add_argument(
                "--dry-run", action="store_true",
                help="Behave exactly as `release plan`: record nothing, start"
                     " nothing.")
        if verb == "rollback":
            verb_p.add_argument(
                "--to", type=int, default=None, metavar="MANIFEST-ID",
                help="The recorded release to restore (default: the one before the"
                     " release in force). An id the store does not hold is refused"
                     " by name.")


def _release_parser(argv: list | None) -> bool:
    """Whether this line names a release of the stack rather than a Task's.

    The word after `release` decides: a Task id is an integer and a verb is not, so
    the two grammars never meet — a verb cannot be a Task id and a Task id cannot be
    a verb. The decision is made on the line, before argparse reads it, so no
    abbreviation, ``nargs="?"`` default or positional ordering can blur it.
    ``argv is None`` means ``sys.argv[1:]``, which is what argparse would read.

    A bare `release` is the Task action's, so argparse refuses it for the missing
    Task id — the answer it has always given; a word that is neither is neither, and the Task
    action's parser says so.
    """
    words = list(sys.argv[1:] if argv is None else argv)
    if "release" not in words:
        return False
    after = words[words.index("release") + 1:]
    return bool(after) and not after[0].isdigit()


def main(argv: list | None = None, *, connect=None) -> int:
    parser = argparse.ArgumentParser(
        prog="agentctl",
        description="The Scheduler — deterministic, no language model.",
    )
    # The one command name with two meanings — `release` — is declared once: its
    # parser takes a Task id (the human's Task action) and, below, the stack's own
    # `plan` / `apply` as sub-commands. One `add_parser("release")`, two jobs.
    sub = parser.add_subparsers(dest="command", required=True)
    run_p = sub.add_parser(
        "run",
        help="Run the builder service: one supervised loop per project.")
    merge_p = sub.add_parser(
        "merge",
        help="Merge a Task's pull request, as the human, with the human's token.",
    )
    merge_p.add_argument("project", help="Project slug (config/projects/<slug>.yaml).")
    merge_p.add_argument("number", type=int, nargs="?", default=None,
                         help="Pull request number.")
    merge_p.add_argument("--plan", default=None, metavar="SESSION",
                         help="Merge the pull requests of the Tasks one Planner"
                              " session filed, in dependency order.")
    merge_p.add_argument("--follow", action="store_true",
                         help="With --plan: wait for the builder between merges.")
    merge_p.add_argument("--read", default=None, metavar="TASK[,TASK]",
                         help="With --plan: these Tasks' advisory Findings and"
                              " Independent Review are read; merge them too.")
    for action in HUMAN_ACTIONS:
        if action == "release":
            # One command name, two meanings, and two parsers for it, so
            # neither form can ever be read as the other:
            #
            #   agentctl release <task-id>          the Task action
            #   agentctl release plan               the stack's release
            #   agentctl release apply [--dry-run]  the stack's release
            #
            # The Task action's parser is unchanged: one integer position and
            # no sub-command. The stack's takes only the verbs. `_release_parser` picks
            # by the line's first argument — a Task id is an integer, a verb is not —
            # so no abbreviation, `nargs="?"` default or positional ordering can turn
            # one into the other: a release of the stack is never an accident of
            # spelling. A bare `release` is the Task action's, and argparse refuses it
            # for the missing id, the answer it has always given.
            if _release_parser(argv):
                _release_stack_parser(sub)
            else:
                _release_task_parser(sub)
            continue
        action_p = sub.add_parser(
            action,
            help=f"{action.capitalize()} a Task, as the human.")
        action_p.set_defaults(task_action=action)
        action_p.add_argument("task", type=int, help="Task id.")
    approve_p = sub.add_parser(
        "approve",
        help="Approve a parked Task's specification, as the owner.")
    approve_p.add_argument("task", type=int, help="Task id.")
    approve_p.add_argument("--allow-protected", action="store_true",
                           help="Allow the protected paths a `protected` Task names.")
    stop_p = sub.add_parser(
        "stop",
        help="Stop a claimed or building Task at its next Worker boundary, as the"
             " human: a Stop Request for the execution you name.")
    stop_p.add_argument("task", type=int, help="Task id.")
    stop_p.add_argument("--epoch", type=int, required=True,
                        help="The execution to stop, as the Task shows it.")
    cancel_plan_p = sub.add_parser(
        "cancel-plan",
        help="End every Task one Planner session filed that runs or waits, as the"
             " human; Tasks with a pull request are named and left.")
    cancel_plan_p.add_argument("session", help="The Planner session's id.")
    status_p = sub.add_parser(
        "status",
        help="What is waiting on you — the pull channel.",
    )
    status_p.add_argument("--project", default=None,
                          help="One project slug (default: every project).")
    history_p = sub.add_parser(
        "history",
        help="The run history from the events table.",
    )
    history_p.add_argument("--project", default=None,
                           help="One project slug (default: every project).")
    history_p.add_argument("--task", type=int, default=None,
                           help="One Task's executions, oldest first.")
    args = parser.parse_args(argv)

    debuglog.emit(COMPONENT, "command", name=args.command)

    if args.command == "run":
        return builder.main()
    if args.command == "merge":
        return _merge(args, connect)
    if args.command == "release" and getattr(args, "verb", None) in RELEASE_VERBS:
        return _release(args, connect)
    if args.command in HUMAN_ACTIONS:
        return _human(args, connect, args.command)
    if args.command == "approve":
        return _approve(args, connect)
    if args.command == "stop":
        return _stop(args, connect)
    if args.command == "cancel-plan":
        return _cancel_plan(args, connect)
    if args.command == "status":
        return _status(args, connect)
    if args.command == "history":
        return _history(args, connect)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
