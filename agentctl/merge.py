"""agentctl/merge.py — the human's merge tool and its guard.

No agent merges. `agentctl merge <project> <number>` is the human's
own tool, run with the human's own Forgejo token, and this module holds the
**only merge request in this code base**. The Forgejo client the builder uses
has no merge method, and never gains one.

The guard is the second layer behind Forgejo's branch protection. Before
this module sends anything it refuses:

- a pull request that is not open, or that is a draft — by Forgejo's ``draft``
  field or by the ``WIP:``/``[WIP]`` title prefix a Failure Report's draft pull
  request carries;
- a pull request that is not a Task's of this project — the queue is the
  authority, and this tool merges Task pull requests only;
- a diff that touches ``sorry/`` — a Failure Report cannot leak into a target
  project's main line;
- a frozen test file whose bytes at the pull request's head are missing or whose
  sha256 differs from the hash the queue recorded for the Task's latest
  execution.

The frozen set comes from the queue's insert-only record, never from the pull
request's body: the body is text anyone with push access can edit, so a
``Frozen:`` line in it decides nothing.

This module emits ``merge.refused`` (number, reason) and ``merge.merged``
(number, head sha). The token is never an event field, a log line or an
argument.

**The follow-merge** (:func:`follow`, ``agentctl merge <project> --plan
<session> [--follow]``) is the same tool run over a plan — the Tasks one
Planner session filed. It merges their pull requests in dependency order, each
through :func:`merge` and therefore each behind the guard, and with ``--follow``
it waits for the builder between two of them. It is the human's: it runs where
the human runs it, with the human's token, and it stops — merging nothing more —
at the first Task that is not simply ready: one that failed, needs a rebase, was
cancelled or parked again, a pull request the guard refuses, and a Task whose
pull request carries something written for the human to read first (an advisory
Finding, an Independent Review). It emits ``merge.follow_started``,
``merge.follow_stopped`` (task, reason, merged) and ``merge.follow_done``.
"""

from __future__ import annotations

import hashlib
import json
import time
import urllib.error
import urllib.request

from . import debuglog, queue, stages

COMPONENT = "merge"

# The one merge request of this code base. It is built and sent from
# this module, with the human's token, and nowhere else.
_MERGE_ROUTE = "/api/v1/repos/{owner}/{repo}/pulls/{number}/merge"
_MERGE_TIMEOUT = 30


class MergeRefused(Exception):
    """A refusal is a verdict, not a crash: the message names the pull request
    and the reason, and nothing was merged."""


def _field(project, name):
    """One attribute of a project, whether it is a mapping or an object."""
    if isinstance(project, dict):
        return project.get(name)
    return getattr(project, name, None)


def _task_of_pull(conn, slug, number):
    """``(task id, claim epoch)`` of the Task whose pull request is ``number``.

    The Task's latest execution is the one its current claim epoch names, and
    that is the execution whose frozen record the guard compares against.
    None when no Task of this project owns the pull request.
    """
    row = conn.execute(
        """
        SELECT t.id, t.claim_epoch
        FROM tasks t JOIN projects p ON p.id = t.project_id
        WHERE p.slug = %s AND t.pr_number = %s
        ORDER BY t.id DESC
        LIMIT 1
        """,
        (slug, number),
    ).fetchone()
    conn.commit()
    return None if row is None else (row[0], row[1])


def _is_draft(pull: dict) -> bool:
    """A draft is Forgejo's field or the prefix a Failure Report's title carries:
    `agentctl merge` refuses drafts, so a failure pull request
    cannot be merged by any route."""
    if pull.get("draft"):
        return True
    title = (pull.get("title") or "").lstrip()
    return title.startswith("WIP:") or title.startswith("[WIP]")


def _head_sha(pull: dict, number: int) -> str:
    """The commit the frozen files are compared at — the pull request's head."""
    head = ((pull.get("head") or {}).get("sha") or "").strip()
    if not head:
        raise MergeRefused(
            f"pull #{number} names no head commit — the frozen test files "
            f"cannot be compared with the queue's record"
        )
    return head


def guard(conn, forge, project, number) -> dict:
    """Run every refusal, then return the pull request. Raises MergeRefused.

    It reads the pull request, its diff and the frozen files' bytes at its head,
    and compares the frozen set with the queue's record. Nothing is merged here:
    the caller merges only after this returned.
    """
    slug = _field(project, "slug")
    owner = _field(project, "owner")
    repo = _field(project, "repo")

    pull = forge.get_pull(owner, repo, number)

    state = (pull or {}).get("state")
    if state != "open":
        raise MergeRefused(
            f"pull #{number} is {state or 'unknown'}, not open — there is "
            f"nothing to merge"
        )
    if _is_draft(pull):
        raise MergeRefused(
            f"pull #{number} is a draft — a failure pull request cannot be "
            f"merged by any route; close it instead"
        )

    owned = _task_of_pull(conn, slug, number)
    if owned is None:
        raise MergeRefused(
            f"pull #{number} is not a Task pull request of {slug} — this tool "
            f"merges Task pull requests only"
        )
    task_id, epoch = owned

    files = forge.pull_files(owner, repo, number) or []
    changed = [entry.get("filename") or "" for entry in files]
    sorry = [path for path in changed if path == "sorry" or path.startswith("sorry/")]
    if sorry:
        raise MergeRefused(
            f"pull #{number} touches sorry/: {', '.join(sorted(sorry))} — a "
            f"Failure Report cannot leak into the main line"
        )

    frozen = queue.frozen(conn, task_id, epoch)
    if frozen:
        head = _head_sha(pull, number)
        for path, recorded in sorted(frozen.items()):
            content = forge.file_at(owner, repo, path, head)
            if content is None:
                raise MergeRefused(
                    f"pull #{number} is missing the frozen test file {path} at "
                    f"{head} — the frozen set is immutable"
                )
            if hashlib.sha256(content).hexdigest() != recorded:
                raise MergeRefused(
                    f"pull #{number} changes the frozen test file {path} — its "
                    f"content at {head} differs from the queue's record"
                )

    return pull


def merge(conn, forge, project, number, *, token) -> dict:
    """Guard, then send the human's one merge request. Raises MergeRefused.

    ``token`` is the human's own Forgejo token, supplied by the person running
    the tool. This tool never reads the bot's token: the bot cannot merge, and
    the human's tool is not a way around that.
    """
    try:
        pull = guard(conn, forge, project, number)
    except MergeRefused as refused:
        _refused(number, str(refused))
        raise

    owner = _field(project, "owner")
    repo = _field(project, "repo")
    try:
        _merge_request(forge, owner, repo, number, token)
    except MergeRefused as refused:
        _refused(number, str(refused))
        raise

    head = (pull.get("head") or {}).get("sha")
    debuglog.emit(COMPONENT, "merge.merged", number=number, head_sha=head)
    return pull


def _refused(number, reason) -> None:
    debuglog.emit(COMPONENT, "merge.refused", number=number, reason=reason)


def _merge_request(forge, owner, repo, number, token) -> dict:
    """**The only merge request in this code base**.

    Sent with ``urllib`` from this module, with ``Authorization: token
    <token>``. A non-2xx answer is a refusal carrying the forge's status; the
    token is never logged.
    """
    url = str(getattr(forge, "base", "")).rstrip("/") + _MERGE_ROUTE.format(
        owner=owner, repo=repo, number=number
    )
    request = urllib.request.Request(
        url, data=json.dumps({"Do": "merge"}).encode(), method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("Authorization", f"token {token}")
    try:
        with urllib.request.urlopen(request, timeout=_MERGE_TIMEOUT) as response:
            payload = response.read().decode()
    except urllib.error.HTTPError as error:
        raise MergeRefused(
            f"the forge refused the merge of pull #{number}: HTTP {error.code}"
        ) from None
    except urllib.error.URLError as error:
        raise MergeRefused(
            f"the forge could not be reached to merge pull #{number}: "
            f"{error.reason}"
        ) from None
    return json.loads(payload) if payload else {}


# --- the follow-merge ---------------------------------------------------------

#: The states a Task leaves by itself, with the builder running: the
#: follow-merge waits through them (``--follow``) or says so and stops.
_COMING = ("queued", "claimed", "building")

#: How often a waiting follow-merge looks at the queue, and how long it waits
#: on a queue in which nothing about the Task it waits for changes.
FOLLOW_POLL_S = 15.0
FOLLOW_IDLE_S = 3600.0

_PLAN_TASKS = """
    SELECT t.id FROM tasks t JOIN projects p ON p.id = t.project_id
    WHERE p.slug = %s AND t.planner_session = %s ORDER BY t.id
"""

_PLAN_ORDER = """
    SELECT d.blocked_id, d.blocker_id FROM task_dependencies d
    WHERE d.blocked_id = ANY(%s) AND d.blocker_id = ANY(%s)
"""

_OUTSIDE_BLOCKERS = """
    SELECT b.id, b.state FROM task_dependencies d
    JOIN tasks b ON b.id = d.blocker_id
    WHERE d.blocked_id = %s AND NOT (b.id = ANY(%s)) AND b.state <> 'done'
    ORDER BY b.id
"""

_TASK_NOW = "SELECT state, pr_number, claim_epoch FROM tasks WHERE id = %s"

_OPEN_PROOF = ("SELECT 1 FROM proof_requests WHERE task_id = %s AND state <> 'done'"
               " LIMIT 1")

_FINDINGS = """
    SELECT count(*) FROM attempts
    WHERE task_id = %s AND epoch = %s
      AND jsonb_typeof(evidence->'findings') = 'array'
      AND jsonb_array_length(evidence->'findings') > 0
"""

_REVIEWED = """
    SELECT 1 FROM task_stages s JOIN task_workers w ON w.stage_id = s.id
    WHERE s.task_id = %s AND s.type = 'report' AND w.profile = %s LIMIT 1
"""


def plan_order(conn, slug, session) -> list[int]:
    """The plan's Tasks of this project, every Task after the ones it waits on.

    A plan is the Tasks one Planner session filed. The order is the Blocking
    Relations among them and, where those leave a choice, the Task id — so the
    same plan is always walked the same way.
    """
    tasks = [row[0] for row in conn.execute(_PLAN_TASKS, (slug, session)).fetchall()]
    waits = {task_id: set() for task_id in tasks}
    for blocked, blocker in conn.execute(_PLAN_ORDER, (tasks, tasks)).fetchall():
        waits[blocked].add(blocker)
    conn.commit()
    ordered: list[int] = []
    while waits:
        free = sorted(task_id for task_id, blockers in waits.items()
                      if not blockers & waits.keys())
        if not free:   # a cycle cannot be stored, and is not walked if one is
            raise MergeRefused(
                f"the Tasks {sorted(waits)} of this plan wait on each other")
        ordered.append(free[0])
        del waits[free[0]]
    return ordered


def follow(conn, forge, project, session, *, token, wait=False,
           poll_s=FOLLOW_POLL_S, idle_s=FOLLOW_IDLE_S, sleep=time.sleep,
           clock=time.monotonic, say=print) -> list[int]:
    """Merge a plan's pull requests in dependency order; the numbers merged.

    Each one goes through :func:`merge` — the guard, then the one merge request
    with the human's ``token``. With ``wait`` the tool waits for a Task the
    builder is still bringing; without it a Task that is not ready is where the
    tool stops. Every stop raises :class:`MergeRefused` naming the Task and the
    reason, after the merges before it were said through ``say`` and recorded:
    nothing after the stop is merged, and a second run passes over what is done.
    """
    slug = _field(project, "slug")
    tasks = plan_order(conn, slug, session)
    if not tasks:
        raise MergeRefused(f"no Task of {slug} belongs to the plan {session}")
    debuglog.emit(COMPONENT, "merge.follow_started", project=slug, session=session,
                  tasks=tasks, wait=bool(wait))
    merged: list[int] = []
    for task_id in tasks:
        try:
            number = _ready(conn, slug, task_id, tasks, wait=wait, poll_s=poll_s,
                            idle_s=idle_s, sleep=sleep, clock=clock, say=say)
            if number is None:
                say(f"Task {task_id} is done already")
                continue
            if _merged_already(forge, project, number):
                # Merged by an earlier run or by hand, and the builder has not
                # marked the Task done yet: nothing to merge, nothing to stop at.
                say(f"#{number} (Task {task_id}) is merged already")
                continue
            merge(conn, forge, project, number, token=token)
        except MergeRefused as stopped:
            debuglog.emit(COMPONENT, "merge.follow_stopped", project=slug,
                          session=session, task=task_id, reason=str(stopped),
                          merged=list(merged))
            raise
        merged.append(number)
        say(f"merged #{number} (Task {task_id})")
    debuglog.emit(COMPONENT, "merge.follow_done", project=slug, session=session,
                  merged=list(merged))
    return merged


def _merged_already(forge, project, number) -> bool:
    """Whether the forge says this pull request is merged."""
    pull = forge.get_pull(_field(project, "owner"), _field(project, "repo"), number)
    return bool((pull or {}).get("merged"))


def _ready(conn, slug, task_id, plan, *, wait, poll_s, idle_s, sleep, clock, say):
    """The pull request number of a Task that may be merged now, or None if done.

    Raises :class:`MergeRefused` for a Task that will not become ready by
    itself, for one the human reads first, and — without ``wait``, or when
    nothing changed for ``idle_s`` — for one that is not ready yet.
    """
    seen = None
    since = clock()
    while True:
        row = conn.execute(_TASK_NOW, (task_id,)).fetchone()
        proving = conn.execute(_OPEN_PROOF, (task_id,)).fetchone() is not None
        conn.commit()
        if row is None:
            raise MergeRefused(f"Task {task_id} is gone from the queue")
        state, number, epoch = row
        if state == "done":
            return None
        if state == "reviewing" and not proving:
            if number is None:
                raise MergeRefused(f"Task {task_id} is reviewing and has no pull"
                                   f" request")
            _read_first(conn, slug, task_id, epoch, number)
            return number
        if state == "reviewing":
            waiting_for = (f"Task {task_id} is being proven on the default branch"
                           f" — its proof is not finished")
        elif state in _COMING:
            outside = conn.execute(_OUTSIDE_BLOCKERS, (task_id, plan)).fetchall()
            conn.commit()
            if outside:
                blocker, blocker_state = outside[0]
                raise MergeRefused(
                    f"Task {task_id} waits on Task {blocker}, which is not of this"
                    f" plan and is {blocker_state} — this tool brings no Task of"
                    f" another plan")
            waiting_for = f"Task {task_id} is {state}"
        else:
            raise MergeRefused(
                f"Task {task_id} is {state} — nothing after it is merged; settle"
                f" it and run this again")
        if not wait:
            raise MergeRefused(f"{waiting_for} — not ready to merge; run this"
                               f" again later, or with --follow to wait for it")
        if (state, proving) != seen:
            seen, since = (state, proving), clock()
            say(f"waiting: {waiting_for}")
        elif clock() - since > idle_s:
            raise MergeRefused(f"{waiting_for}, and there was no change for"
                               f" {int(idle_s)} s — is the builder running?")
        sleep(poll_s)


def _read_first(conn, slug, task_id, epoch, number) -> None:
    """Refuse a pull request that carries something for the human to read.

    An advisory Finding and an Independent Review decide nothing by
    themselves: they are text in the pull request, written for the person who
    merges. A tool that merged past them would make them decoration, so the
    follow-merge stops there and names the single merge that goes on.
    """
    findings = conn.execute(_FINDINGS, (task_id, epoch)).fetchone()[0]
    reviewed = conn.execute(
        _REVIEWED, (task_id, stages.REVIEWER_PROFILE)).fetchone() is not None
    conn.commit()
    what = []
    if findings:
        what.append("advisory Findings")
    if reviewed:
        what.append("an Independent Review")
    if what:
        raise MergeRefused(
            f"Task {task_id}'s pull request #{number} carries {' and '.join(what)}"
            f" — read it, merge it yourself (`agentctl merge {slug} {number}`)"
            f" and run this again")
