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
<session> [--follow] [--read <task>[,<task>]]``) is the same tool run over a
plan — the Tasks one Planner session filed. It is the human's: it runs where the
human runs it, with the human's token, and each pull request it merges goes
through :func:`merge` and therefore behind the guard. Each round it reads the
plan again (a Task filed meanwhile is part of it), passes over done and
cancelled Tasks, merges — in dependency order, otherwise by id — every
reviewing Task whose Blocking Relations are settled, and with ``--follow`` waits
for the builder. An HTTP 405 (Forgejo re-checking mergeability right after
another merge) or a lost connection is tried again a few times before it stops.
It stops, after the merges that were ready, at a Task that failed, needs a
rebase, is back in draft or waits on a cancelled or failed Task, at a pull
request the guard refuses, and at a Task whose pull request carries something
written for the human to read first (an advisory Finding, an Independent
Review) — unless ``--read`` names that Task: the human has read it, and the
follow-merge merges it. It emits ``merge.follow_started`` (with the read marks),
``merge.follow_read`` (task, number, what was read), ``merge.follow_stopped``
(task, reason, merged) and ``merge.follow_done``.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import time
import urllib.error
import urllib.request

from . import debuglog, forgejo, queue, regression, stages, status

COMPONENT = "merge"

# The one merge request of this code base. It is built and sent from
# this module, with the human's token, and nowhere else.
_MERGE_ROUTE = "/api/v1/repos/{owner}/{repo}/pulls/{number}/merge"
_MERGE_TIMEOUT = 30


class MergeRefused(Exception):
    """A refusal is a verdict, not a crash: the message names the pull request
    and the reason, and nothing was merged."""

    #: The Task a follow-merge stopped at, when it stopped at one.
    task = None


class ForgeBusy(MergeRefused):
    """A refusal that may pass by itself: the forge answered HTTP 405 — what
    Forgejo says while it re-checks a pull request's mergeability, right after
    another merge — or could not be reached. :func:`merge` still sent nothing
    more than one request; the follow-merge tries again a few times."""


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
        try:
            pull = guard(conn, forge, project, number)
        except forgejo.ApiError as error:
            raise _unread(number, error) from None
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
        refusal = ForgeBusy if error.code in _BUSY_STATUS else MergeRefused
        raise refusal(
            f"the forge refused the merge of pull #{number}: HTTP {error.code}"
        ) from None
    except urllib.error.URLError as error:
        raise ForgeBusy(
            f"the forge could not be reached to merge pull #{number}: "
            f"{error.reason}"
        ) from None
    except (OSError, http.client.HTTPException) as error:
        # The connection was cut before an answer came: the merge may or may
        # not have happened, so whoever goes on looks at the pull request first.
        raise ForgeBusy(
            f"the forge gave no answer to the merge of pull #{number}: "
            f"{type(error).__name__}"
        ) from None
    return json.loads(payload) if payload else {}


#: The forge answers a merge of a pull request it is still re-checking with
#: 405; a few seconds later the same merge goes through.
_BUSY_STATUS = (405,)


def _unread(number, error) -> MergeRefused:
    """A forge read of the guard that failed: busy when no connection was made,
    a refusal when the forge answered with an error. Never the token: the
    client's message names the method, the path and the status or reason."""
    cause = error.__cause__
    lost = (isinstance(cause, (OSError, http.client.HTTPException))
            and not isinstance(cause, urllib.error.HTTPError))
    refusal = ForgeBusy if lost else MergeRefused
    return refusal(f"the forge could not be read for pull #{number}: {error}")


# --- the follow-merge ---------------------------------------------------------

#: The states a Task leaves by itself, with the builder running: the
#: follow-merge waits through them (``--follow``) or says so and stops.
_COMING = ("queued", "claimed", "building")

#: The states that never change by themselves: the human settles them.
_STUCK = ("failed", "needs_rebase")

#: The states the follow-merge passes over.
_SETTLED = ("done", "cancelled")

#: How often a waiting follow-merge looks at the queue, and how long it waits
#: on a plan in which nothing changes.
FOLLOW_POLL_S = 15.0
FOLLOW_IDLE_S = 3600.0

#: How often one merge is sent again after an answer that passes by itself
#: (:class:`ForgeBusy`), and the pause before each. In the run of 2026-12-13 a
#: start seconds after the 405 went through.
MERGE_RETRIES = 3
MERGE_RETRY_S = 20.0

_PLAN_TASKS = """
    SELECT t.id FROM tasks t JOIN projects p ON p.id = t.project_id
    WHERE p.slug = %s AND t.planner_session = %s ORDER BY t.id
"""

_PLAN_ORDER = """
    SELECT d.blocked_id, d.blocker_id FROM task_dependencies d
    WHERE d.blocked_id = ANY(%s) AND d.blocker_id = ANY(%s)
"""

_PLAN_NOW = """
    SELECT t.id, t.state, t.pr_number, t.claim_epoch, t.released_at IS NOT NULL,
           EXISTS (SELECT 1 FROM proof_requests r
                   WHERE r.task_id = t.id AND r.state <> 'done')
    FROM tasks t WHERE t.id = ANY(%s)
"""

_BLOCKERS = """
    SELECT d.blocked_id, b.id, b.state, b.id = ANY(%s)
    FROM task_dependencies d JOIN tasks b ON b.id = d.blocker_id
    WHERE d.blocked_id = ANY(%s) AND b.state <> 'done'
    ORDER BY d.blocked_id, b.id
"""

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


def _pause(seconds) -> None:
    """The follow-merge's wait; the tests' seam for the builder."""
    time.sleep(seconds)


def _stop(task_id, text) -> MergeRefused:
    stop = MergeRefused(text)
    stop.task = task_id
    return stop


def follow(conn, forge, project, session, *, token, wait=False, read=(),
           web_url=None, poll_s=FOLLOW_POLL_S, idle_s=FOLLOW_IDLE_S,
           retries=MERGE_RETRIES, retry_s=MERGE_RETRY_S, sleep=None,
           clock=time.monotonic, say=print) -> list[int]:
    """Merge a plan's pull requests as they become ready; the numbers merged.

    Each one goes through :func:`merge` — the guard, then the one merge request
    with the human's ``token``. A round reads the plan again, passes over done
    and cancelled Tasks, and merges every reviewing Task whose blockers are done
    (or merged in this run), in dependency order and otherwise by id. Then, if
    a Task stopped it, it raises :class:`MergeRefused` naming the Task and the
    reason; if nothing is left, it returns; otherwise it waits (``wait``) or
    says where the plan stands and stops. ``read`` is the Tasks whose advisory
    Findings or Independent Review the human has read: those it merges itself,
    as long as the Task is not built again during the run. ``web_url`` is the
    forge's address in a browser, for the page a stop asks the human to read.
    """
    sleep = sleep or _pause
    slug = _field(project, "slug")
    read = set(read)
    tasks = plan_order(conn, slug, session)
    if not tasks:
        raise MergeRefused(f"no Task of {slug} belongs to the plan {session}")
    strangers = sorted(read - set(tasks))
    if strangers:
        raise MergeRefused(
            f"--read names Task {', '.join(map(str, strangers))}, which is not of"
            f" this plan")
    debuglog.emit(COMPONENT, "merge.follow_started", project=slug, session=session,
                  tasks=tasks, wait=bool(wait), read=sorted(read))
    run = _Run(conn, forge, project, token=token, read=read, web_url=web_url,
               retries=retries, retry_s=retry_s, sleep=sleep, say=say)
    seen, since = None, clock()
    try:
        while True:
            pending = run.round(plan_order(conn, slug, session))
            if not pending:
                break
            if not wait:
                task_id, waiting_for = pending[0]
                raise _stop(task_id, f"{waiting_for} — not ready to merge; run"
                                     f" this again later, or with --follow to wait"
                                     f" for it")
            now = [text for _, text in pending]
            if now != seen:
                seen, since = now, clock()
                say(f"waiting: {'; '.join(now)}")
            elif clock() - since > idle_s:
                raise _stop(pending[0][0],
                            f"{'; '.join(now)}, and there was no change for"
                            f" {int(idle_s)} s — is the builder running?")
            sleep(poll_s)
    except MergeRefused as stopped:
        debuglog.emit(COMPONENT, "merge.follow_stopped", project=slug,
                      session=session, task=stopped.task, reason=str(stopped),
                      merged=list(run.merged))
        raise
    debuglog.emit(COMPONENT, "merge.follow_done", project=slug, session=session,
                  merged=list(run.merged))
    return run.merged


class _Run:
    """One follow-merge: what it merged, what it found merged, what it said."""

    def __init__(self, conn, forge, project, *, token, read, web_url, retries,
                 retry_s, sleep, say):
        self.conn, self.forge, self.project = conn, forge, project
        self.token, self.read, self.web_url = token, read, web_url
        self.retries, self.retry_s, self.sleep, self.say = (
            retries, retry_s, sleep, say)
        self.merged: list[int] = []        # pull request numbers, in order
        self.settled: set[int] = set()     # Tasks whose pull request is merged
        self.read_epoch: dict[int, int] = {}
        self.told: set[int] = set()

    def round(self, order) -> list[tuple[int, str]]:
        """Merge what is ready; ``(task, what it waits for)`` of what is not.

        Raises the stop once the round's merges are done.
        """
        conn = self.conn
        rows = {row[0]: row[1:] for row in conn.execute(_PLAN_NOW, (order,))}
        open_blockers: dict[int, list] = {}
        for blocked, blocker, state, inside in conn.execute(
                _BLOCKERS, (order, order)).fetchall():
            open_blockers.setdefault(blocked, []).append((blocker, state, inside))
        stalled = {item["id"]: item for item in status.stalled(conn)
                   if item["id"] in rows}
        conn.commit()
        stops: list[tuple[int, str]] = []
        pending: list[tuple[int, str]] = []
        for task_id in order:
            state, number, epoch, released, proving = rows[task_id]
            if task_id in self.read:
                self.read_epoch.setdefault(task_id, epoch)
            if task_id in self.settled:
                continue
            if state in _SETTLED:
                if task_id not in self.told:
                    self.told.add(task_id)
                    self.say(f"Task {task_id} is {state} already" if state == "done"
                             else f"Task {task_id} is cancelled — passed over")
                continue
            if task_id in stalled:
                dead = stalled[task_id]["blockers"][0]
                stops.append((task_id,
                    f"Task {task_id} waits on Task {dead['id']}, which is"
                    f" {dead['state']} — it never comes by itself; unlink it or"
                    f" settle Task {dead['id']}, and run this again"))
                continue
            if state in _STUCK:
                stops.append((task_id, f"Task {task_id} is {state} — settle it and"
                                       f" run this again"))
                continue
            if state == "parked" and released:
                stops.append((task_id, f"Task {task_id} is parked again, back in"
                                       f" draft — settle it and run this again"))
                continue
            if state in _COMING or state == "parked":
                outside = [b for b in open_blockers.get(task_id, ()) if not b[2]]
                if state in ("queued", "parked") and outside:
                    blocker, blocker_state, _ = outside[0]
                    stops.append((task_id,
                        f"Task {task_id} waits on Task {blocker}, which is not of"
                        f" this plan and is {blocker_state} — this tool brings no"
                        f" Task of another plan"))
                elif state == "parked":
                    pending.append((task_id, f"Task {task_id} is a draft —"
                                             f" approve and release it"))
                else:
                    pending.append((task_id, f"Task {task_id} is {state}"))
                continue
            if state != "reviewing":
                stops.append((task_id, f"Task {task_id} is {state} — settle it and"
                                       f" run this again"))
                continue
            if number is None:
                stops.append((task_id, f"Task {task_id} is reviewing and has no"
                                       f" pull request"))
                continue
            # Merged already comes before anything else: a pull request the
            # human merged by hand a moment ago is done, whatever it carries.
            if self._merged_already(number):
                self.settled.add(task_id)
                self.say(f"#{number} (Task {task_id}) is merged already")
                continue
            if proving:
                pending.append((task_id, f"Task {task_id} is being proven on the"
                                         f" default branch — its proof is not"
                                         f" finished"))
                continue
            waiting = [b for b in open_blockers.get(task_id, ())
                       if b[0] not in self.settled]
            if waiting:
                pending.append((task_id, f"Task {task_id} waits on Task"
                                         f" {waiting[0][0]}"))
                continue
            stop = self._read_first(task_id, epoch, number)
            if stop is not None:
                stops.append((task_id, stop))
                continue
            try:
                self._merge(task_id, number)
            except MergeRefused as refused:
                # A refusal of the guard or the forge stops it at once: what
                # the forge does with the next pull request is not known.
                raise _stop(task_id, str(refused)) from None
        if stops:
            text = "; ".join(text for _, text in stops)
            raise _stop(stops[0][0], text)
        return pending

    def _merged_already(self, number) -> bool:
        """Whether the forge says this pull request is merged. A forge that
        cannot be read says no: the merge then finds out, behind the guard."""
        try:
            pull = self.forge.get_pull(_field(self.project, "owner"),
                                       _field(self.project, "repo"), number)
        except forgejo.ApiError:
            return False
        return bool((pull or {}).get("merged"))

    def _read_first(self, task_id, epoch, number) -> str | None:
        """Why the human reads this pull request first, or None.

        An advisory Finding, an Independent Review and a regression the whole
        suite reported under ``gates.regression.mode: advisory`` decide nothing
        by themselves: they are text in the pull request, written for the
        person who merges. A tool that merged past them would make them decoration, so
        the follow-merge stops there — unless the human said, with ``--read``,
        that they read them, for the execution they read them in.
        """
        conn = self.conn
        findings = conn.execute(_FINDINGS, (task_id, epoch)).fetchone()[0]
        reviewed = conn.execute(
            _REVIEWED, (task_id, stages.REVIEWER_PROFILE)).fetchone() is not None
        conn.commit()
        regressed = regression.reported(conn, task_id, epoch)
        what = []
        if findings:
            what.append("advisory Findings")
        if reviewed:
            what.append("an Independent Review")
        if regressed:
            what.append("a reported regression ("
                        + ", ".join(f"`{name}`" for name in regressed[:3])
                        + (" …" if len(regressed) > 3 else "") + ")")
        if not what:
            return None
        carries = " and ".join(what)
        if task_id in self.read and self.read_epoch.get(task_id) == epoch:
            debuglog.emit(COMPONENT, "merge.follow_read", task=task_id,
                          number=number, epoch=epoch, read=what)
            self.say(f"#{number} (Task {task_id}) carries {carries}, read by you")
            return None
        slug = _field(self.project, "slug")
        page = ""
        if self.web_url:
            page = (f" ({self.web_url.rstrip('/')}/{_field(self.project, 'owner')}"
                    f"/{_field(self.project, 'repo')}/pulls/{number})")
        again = (" — it was built again since you named it in --read"
                 if task_id in self.read else "")
        return (f"Task {task_id}'s pull request #{number}{page} carries {carries}"
                f"{again} — read it and run this again with --read {task_id},"
                f" or merge it yourself (`agentctl merge {slug} {number}`)")

    def _merge(self, task_id, number) -> None:
        """:func:`merge`, sent again after an answer that passes by itself.

        Before each new try the pull request is read: a merge whose answer was
        lost may have gone through, and is not sent twice.
        """
        for attempt in range(1, self.retries + 2):
            try:
                merge(self.conn, self.forge, self.project, number,
                      token=self.token)
                break
            except ForgeBusy as busy:
                if attempt > self.retries:
                    raise MergeRefused(
                        f"{busy} — still after {attempt} tries; run this again"
                        f" later") from None
                self.say(f"{busy} — trying again in {self.retry_s:g} s"
                         f" ({attempt}/{self.retries})")
                self.sleep(self.retry_s)
                if self._merged_already(number):
                    break
        self.merged.append(number)
        self.settled.add(task_id)
        self.say(f"merged #{number} (Task {task_id})")
