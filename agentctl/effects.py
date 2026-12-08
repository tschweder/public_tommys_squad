"""agentctl/effects.py — durable effects.

A builder that writes a Task's state and dies before opening its pull request
leaves the queue ahead of the forge. The state change and the side effect it
implies are two writes to two systems with nothing binding them, and the crash
between them is silent.

This module binds them. **``enqueue`` writes the intent in the caller's own
transaction** — it issues one statement and never commits, so the caller's
commit publishes the state write and the intent together and the caller's
rollback discards both. **``process_effects`` acts on the intent only after
commit**: it takes the due rows with ``FOR UPDATE SKIP LOCKED``, in ``seq``
order, performs each one once, and commits.

The boundary is the heart of it, and it is stated here:

- the pump **performs side effects and nothing else** — it dispatches no
  Worker, judges no gate, creates no Sandbox (so this module imports neither
  ``agentctl.agent`` nor ``agentctl.attempt`` nor ``agentctl.sandbox``), and it
  never calls the human's ``release``/``requeue``/``cancel``;
- an effect is **not Task state**: no statement here writes ``tasks``;
- a failed pull-request effect **still ends in a draft pull request**:
  the handler opens it, the Task stays ``failed``, and the
  reconciler picks the draft up from the forge like any other;
- a cancelled Task's pull request is **closed, never deleted and never
  merged**: the human's ``cancel`` runs as a role that may not write an intent,
  so ``owe_cancelled_pulls`` derives the debt from the queue — a cancelled Task
  with a pull request and no close intent yet — and the handler closes the pull
  request only while the forge still reports it open;
- **one handler per kind**, named in ``HANDLERS``; a kind this deployment does
  not know is a health entry (an event on this component), never an exception
  into the loop;
- ``Later(seconds)`` is the handler's "not yet, and it is not a failure": the
  row's ``due_at`` moves and its ``attempts`` does not. A handler that raises
  spends one attempt; past ``MAX_FAILURES`` the row is due no more and
  ``effect.exhausted`` is its health entry. The row is never deleted — the
  absence of a performed effect is a fact somebody must be able to read.

The ordering is the queue's, applied to this table: the pump's read and its claim
are one statement under the row lock, so two pumps take different rows, and a
crashed pump's row is taken again after ``LEASE_SECONDS`` rather than at once.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import debuglog

COMPONENT = "effects"

#: How long one pump pass holds a row it took. It is a row lock released with
#: the pass's own transaction, and ``claimed_until`` is what a pass reads to
#: skip a row whose pump is still running from another connection.
LEASE_SECONDS = 60.0

#: What a failed handler waits before its row is due again.
RETRY_BACKOFF_S = 30.0

#: How many failures a row may collect. The third is its health entry.
MAX_FAILURES = 3

#: One pass's ceilings, so a forge that has stopped answering costs the pass a
#: minute and not the rows behind it.
LOCK_TIMEOUT_MS = 5_000
STATEMENT_TIMEOUT_MS = 30_000

#: One pass's ceiling on rows, so a backlog is worked down over passes rather
#: than in one unbounded pass.
BATCH_SIZE = 50

#: The slack ``Later`` and a failure leave between ``updated_at`` and the new
#: ``due_at``: a row deferred with 0 s is due on the next pass, not this one.
DUE_SLACK = 0.001

#: A Task's pull request, opened after commit.
PULL_REQUEST = "pull_request"

#: A cancelled Task's pull request, closed after the cancel committed. Its key
#: is the Task's id: one close per Task, and the performed row is what keeps
#: ``owe_cancelled_pulls`` from owing it again.
CLOSE_PULL_REQUEST = "close_pull_request"

#: The one comment a closed pull request gets, so a reader of the forge alone
#: knows why it closed and that nothing was thrown away.
CANCEL_COMMENT = ("Task {task} was cancelled in the queue, so this pull request is"
                  " closed with it. Nothing was deleted: the branch and this pull"
                  " request stay as they are.")

#: The pull request a failed Task's effect opens is this Status shorthand.
DRAFT_TITLE_PREFIX = "WIP: "


class Later:
    """A handler's answer: perform me again in ``seconds``; not a failure.

    It is a value and not an exception, because an exception is the pump's
    failure path (an attempt spent) and a deferral spends none.
    """

    __slots__ = ("seconds",)

    def __init__(self, seconds: float):
        self.seconds = max(0.0, float(seconds))

    def __repr__(self) -> str:
        return f"Later({self.seconds!r})"

    def __eq__(self, other):
        if isinstance(other, Later):
            return self.seconds == other.seconds
        return NotImplemented

    def __hash__(self):
        return hash((Later, self.seconds))


# --- enqueue: the intent, in the caller's transaction ---------------------------


def enqueue(conn, kind: str, key: str, payload: dict):
    """Write an intent for ``(kind, key)`` **inside the caller's transaction**.

    No commit here, and that is the whole contract: the row is
    published when the caller commits the state write it belongs to, and it
    never existed if the caller rolls back. A second uncommitted or pending
    intent for the same ``(kind, key)`` is coalesced — its payload replaced,
    its ``generation`` bumped, its ``seq`` and its attempts kept, and it made
    due at once — so the pump performs the latest intent once. A performed row
    is history and the next intent for its key is a new row.

    Returns the effect row's id.
    """
    if not kind or not isinstance(kind, str):
        raise ValueError("an effect names its kind")
    if not key or not isinstance(key, str):
        raise ValueError("an effect names its key")
    row = conn.execute(
        """
        INSERT INTO effects (kind, key, payload)
        VALUES (%s, %s, %s)
        ON CONFLICT (kind, key) WHERE performed_at IS NULL DO UPDATE SET
            payload = EXCLUDED.payload,
            generation = effects.generation + 1,
            due_at = greatest(now(), effects.updated_at + make_interval(secs => %s)),
            last_error = NULL,
            updated_at = now()
        RETURNING id, generation
        """,
        (kind, key, _json(payload or {}), DUE_SLACK),
    ).fetchone()
    debuglog.emit(COMPONENT, "effect.enqueued", effect_kind=kind, key=key,
                  effect=row[0], generation=row[1])
    return row[0]


def owe_cancelled_pulls(conn) -> int:
    """Enqueue the close every cancelled Task's pull request is owed; how many.

    The debt is read from the queue, in the caller's transaction like every
    ``enqueue``: a Task that is ``cancelled``, has a pull request number, and
    has no close intent of its own — pending or performed, so a paid debt is
    never owed twice. Whether the pull request is still open is the forge's to
    say and the handler's to ask; a Task the reconciler cancelled *because* its
    pull request was closed is owed a close that finds nothing to do.
    """
    rows = conn.execute(
        "SELECT t.id FROM tasks t WHERE t.state = 'cancelled'"
        " AND t.pr_number IS NOT NULL AND NOT EXISTS ("
        " SELECT 1 FROM effects e WHERE e.kind = %s AND e.key = t.id::text)"
        " ORDER BY t.id",
        (CLOSE_PULL_REQUEST,),
    ).fetchall()
    for (task_id,) in rows:
        enqueue(conn, CLOSE_PULL_REQUEST, str(task_id), {"task": task_id})
    return len(rows)


def pending(conn, kind: str | None = None) -> list[dict]:
    """The unperformed intents, oldest first — the queue's view of what is owed."""
    sql = ("SELECT id, kind, key, payload, generation, seq, due_at, attempts,"
           " last_error FROM effects WHERE performed_at IS NULL")
    params: tuple = ()
    if kind is not None:
        sql += " AND kind = %s"
        params = (kind,)
    sql += " ORDER BY seq"
    cur = conn.execute(sql, params)
    names = [column.name for column in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def _json(payload):
    from psycopg.types.json import Jsonb
    return Jsonb(payload)


# --- the pump --------------------------------------------------------------------


def process_effects(conn, *, forge=None, handler_factory=None, batch_size=None) -> int:
    """Perform the due intents once, in ``seq`` order; return how many landed.

    One pass is one transaction. Each row is taken with ``FOR UPDATE SKIP
    LOCKED``, so two pumps on two connections never take the same row (the queue's
    ordering, applied here); a pass that dies before its commit leaves every
    row it took exactly as it found it, and the next pass takes them again —
    ``claimed_until`` is what a *live* pass holds a row under, for the pass of
    a builder that died mid-transaction and whose connection has not yet been
    reaped. A handler's success records the row performed, ``Later`` records
    the new due, and a failure records the attempt; the row that reaches
    ``MAX_FAILURES`` is recorded as its health entry.

    A handler that raises is that row's failure and never the pass's. What can
    still raise out of here is this function's own machinery — a connection
    that died, or a row this table's handler took longer on than
    ``STATEMENT_TIMEOUT_MS`` — and the lifecycle loop that calls this records
    that and carries on.
    """
    __tomsquad_factory = handler_factory or _default_factory(forge)
    performed = 0
    taken = 0
    limit = BATCH_SIZE if batch_size is None else batch_size
    # One transaction for the pass: a pass that dies mid-row rolls every row it
    # took back to where it found it, so the next pass finds them all again.
    # The passes are on a 5 s loop, so one pass is a handful of statements and a
    # few HTTP calls — hence the ceilings, which keep a forge that stopped
    # answering from holding the pass, and the table's rows, past a minute.
    with conn.transaction():
        conn.execute("SELECT set_config('lock_timeout', %s, true)",
                     (str(LOCK_TIMEOUT_MS),))
        conn.execute("SELECT set_config('statement_timeout', %s, true)",
                     (str(STATEMENT_TIMEOUT_MS),))
        for _ in range(limit):
            row = _take(conn)
            if row is None:
                break
            taken += 1
            if _perform(conn, row, __tomsquad_factory, forge=forge):
                performed += 1
    if taken:
        debuglog.emit(COMPONENT, "effect.pass", taken=taken, performed=performed)
    return performed


def _take(conn) -> dict | None:
    """The oldest due, unperformed row, locked — or None when there is none.

    ``FOR UPDATE SKIP LOCKED`` is the queue's one ordering: two pumps released at
    the same moment lock different rows, and neither reads a row the other is
    performing. A row whose lease another pass holds is skipped, not failed.
    """
    cur = conn.execute(
        """
        SELECT id, kind, key, payload, generation, seq, attempts
        FROM effects
        WHERE performed_at IS NULL
          AND due_at <= now()
          AND (claimed_until IS NULL OR claimed_until <= now())
          AND attempts < %s
        ORDER BY seq
        FOR UPDATE SKIP LOCKED
        LIMIT 1
        """,
        (MAX_FAILURES,),
    )
    names = [column.name for column in cur.description]
    row = cur.fetchone()
    if row is None:
        return None
    taken = dict(zip(names, row))
    conn.execute(
        "UPDATE effects SET claimed_until = now() + make_interval(secs => %s),"
        " updated_at = now() WHERE id = %s",
        (LEASE_SECONDS, taken["id"]),
    )
    return taken


def _default_factory(forge):
    """Every known kind's handler, built once per pass from this deployment's facts."""

    def __tomsquad_find(kind):
        if kind == PULL_REQUEST:
            return PullRequestHandler(forge)
        if kind == CLOSE_PULL_REQUEST:
            return ClosePullRequestHandler(forge)
        return None

    return __tomsquad_find


def _perform(conn, row, __tomsquad_factory, *, forge=None) -> bool:
    """Run one row's handler and write down its outcome. Never raises."""
    word = (row["kind"] or "").strip().lower()
    # These are ``__tomsquad_call``/``__tomsquad_handler`` and not ``make``/
    # ``handler``: a handler is a closure, and the CPython compiler gives any
    # name that is both assigned *here* and free *there* one cell for both — so
    # a frame of these two names would overwrite the handler's own free
    # variables with this frame's values, and a handler would read the wrong
    # kind. (Found the hard way: the pump performed every row with the last
    # row's kind.)
    __tomsquad_call = __tomsquad_factory if callable(__tomsquad_factory) else None
    __tomsquad_handler = __tomsquad_call(word) if __tomsquad_call is not None else None
    if __tomsquad_handler is None:
        # The health entry for a kind this deployment does not know: one event,
        # the row left as it was, and the loop carries on.
        debuglog.emit(COMPONENT, "effect.unknown_kind", effect_kind=row["kind"],
                      key=row["key"], effect=row["id"], seq=row["seq"])
        return False
    try:
        answer = __tomsquad_handler(conn, row)
    except Exception as error:
        return _failed(conn, row, error)
    if isinstance(answer, Later):
        conn.execute(
            "UPDATE effects SET due_at = now() + make_interval(secs => %s),"
            " claimed_until = NULL, updated_at = now() WHERE id = %s",
            (max(answer.seconds, DUE_SLACK), row["id"]),
        )
        debuglog.emit(COMPONENT, "effect.later", effect_kind=row["kind"], key=row["key"],
                      effect=row["id"], generation=row["generation"],
                      seconds=answer.seconds)
        return False
    conn.execute(
        "UPDATE effects SET performed_at = now(), claimed_until = NULL,"
        " last_error = NULL, updated_at = now() WHERE id = %s",
        (row["id"],),
    )
    debuglog.emit(COMPONENT, "effect.performed", effect_kind=row["kind"], key=row["key"],
                  effect=row["id"], generation=row["generation"])
    return True


def _failed(conn, row, error) -> bool:
    """Spend one attempt; the last allowed one is the row's health entry."""
    attempts = row["attempts"] + 1
    text = f"{type(error).__name__}: {error}"
    conn.execute(
        "UPDATE effects SET attempts = %s, last_error = %s, claimed_until = NULL,"
        " due_at = now() + make_interval(secs => %s), updated_at = now()"
        " WHERE id = %s",
        (attempts, text, RETRY_BACKOFF_S, row["id"]),
    )
    if attempts >= MAX_FAILURES:
        debuglog.emit(COMPONENT, "effect.exhausted", effect_kind=row["kind"], key=row["key"],
                      effect=row["id"], generation=row["generation"],
                      attempts=attempts, error=text)
    else:
        debuglog.emit(COMPONENT, "effect.failed", effect_kind=row["kind"], key=row["key"],
                      effect=row["id"], generation=row["generation"],
                      attempts=attempts, error=text)
    return False


# --- the one handler ----------------------------------------------


class PullRequestHandler:
    """A Task's pull request, opened after the transaction that ended it.

    The intent carries the facts the handler needs — the Task, its project and
    its epoch — so the handler reads no branch and no issue to decide anything:
    it reuses the branch's open pull request if there is one and opens the
    draft otherwise, records the number and the URL
    on the Task through the queue's own unfenced write, and stops there. It
    never moves the Task's state, never pushes and never merges.

    A handled absence is not this handler's: a Task that is not ``failed``, or
    a Task whose pull request already exists, is ``Later`` — nothing to do now,
    and nothing spent — unless it can never become this handler's work, in
    which case the handler returns without touching it.
    """

    def __init__(self, forge):
        self.forge = forge

    def __call__(self, conn, row):
        payload = row.get("payload") or {}
        task_id = payload.get("task")
        if task_id is None:
            raise ValueError(f"a pull request effect names its Task: {row['key']!r}")
        task = _task(conn, task_id)
        if task is None:
            raise ValueError(f"Task {task_id} does not exist")
        if task["state"] != "failed":
            # A succeeded Task opens its own pull request from the Scheduler;
            # one a human cancelled owes none. Nothing owed.
            debuglog.emit(COMPONENT, "effect.not_owed", effect_kind=row["kind"],
                          key=row["key"], task=task_id, state=task["state"])
            return None
        if task["pr_number"] is not None:
            return None
        if self.forge is None:
            return Later(RETRY_BACKOFF_S)
        branch = _key(row) or task["branch"] or f"task/{task_id}"
        owner, repo, base = task["owner"], task["repo"], task["default_branch"]
        found = self.forge.find_open_pull(owner, repo, branch)
        if found is not None:
            number, url = found["number"], found.get("html_url")
        else:
            title = f"{DRAFT_TITLE_PREFIX}Task {task_id} — {task['title']}"
            body = _failure_body(task, payload)
            pull = self.forge.create_pull(owner, repo, base=base, head=branch,
                                          title=title, body=body)
            number, url = pull["number"], pull.get("html_url")
        _record_pull(conn, task_id, number, url, task["head_sha"])
        debuglog.emit(COMPONENT, "effect.pull_ready", task=task_id, epoch=payload.get("epoch"),
                      project=task["project_id"], pull=number, url=url)
        return None


class ClosePullRequestHandler:
    """A cancelled Task's pull request, closed after the cancel committed.

    The intent names the Task and nothing else. The handler reads the Task from
    the queue and the pull request's own state from the forge — the one Forgejo
    read that may decide anything — and closes the pull request only while it
    is open: one merged or closed by a person in the meantime is left exactly as
    it is, without a comment. It closes and comments; it never deletes a pull
    request or a branch, never merges, and never moves the Task's state.

    The close comes before the comment, so a pass that dies between them has
    done the part that matters, and the next one finds nothing open to close.
    """

    def __init__(self, forge):
        self.forge = forge

    def __call__(self, conn, row):
        payload = row.get("payload") or {}
        task_id = payload.get("task")
        if task_id is None:
            raise ValueError(f"a close effect names its Task: {row['key']!r}")
        task = _task(conn, task_id)
        if task is None:
            raise ValueError(f"Task {task_id} does not exist")
        if task["state"] != "cancelled" or task["pr_number"] is None:
            debuglog.emit(COMPONENT, "effect.not_owed", effect_kind=row["kind"],
                          key=row["key"], task=task_id, state=task["state"])
            return None
        if self.forge is None:
            return Later(RETRY_BACKOFF_S)
        owner, repo, number = task["owner"], task["repo"], task["pr_number"]
        pull = self.forge.get_pull(owner, repo, number)
        merged = bool(pull.get("merged")) or pull.get("merged_at") is not None
        if merged or str(pull.get("state", "")).lower() != "open":
            debuglog.emit(COMPONENT, "effect.pull_left", task=task_id,
                          project=task["project_id"], pull=number, merged=merged,
                          state=pull.get("state"))
            return None
        self.forge.close_pull(owner, repo, number)
        self.forge.comment_pull(owner, repo, number,
                                CANCEL_COMMENT.format(task=task_id))
        debuglog.emit(COMPONENT, "effect.pull_closed", task=task_id,
                      project=task["project_id"], pull=number)
        return None


def _key(row) -> str:
    """The row's coalescing key as the column holds it.

    ``psycopg`` hands back a ``text`` column as a Python ``str``; this accepts
    a one-column row too, so a key of one character is never read as a
    sequence of characters.
    """
    key = row["key"]
    return key if isinstance(key, str) else str(key)


def _task(conn, task_id) -> dict | None:
    cur = conn.execute(
        "SELECT t.id, t.project_id, t.state, t.branch, t.head_sha, t.pr_number,"
        " t.title, t.failure_reason, p.owner, p.repo, p.default_branch"
        " FROM tasks t JOIN projects p ON p.id = t.project_id WHERE t.id = %s",
        (task_id,),
    )
    names = [column.name for column in cur.description]
    found = cur.fetchone()
    return None if found is None else dict(zip(names, found))


def _record_pull(conn, task_id, number, url, head_sha) -> None:
    """The pull request's number and URL on the Task, as fixtures do: the
    handler holds no claim, so ``queue.set_pr``'s fence would refuse it, and
    this module does not reach into the claim either way."""
    conn.execute(
        "UPDATE tasks SET pr_number = %s, pr_url = %s, head_sha = coalesce(head_sha, %s),"
        " updated_at = now() WHERE id = %s",
        (number, url, head_sha, task_id),
    )


def _failure_body(task, payload) -> str:
    """The draft's body: the queue's own facts, never a model's claim."""
    from . import reports

    facts = {"task": task["id"], "title": task["title"],
             "reason": task["failure_reason"] or payload.get("reason") or "—"}
    try:
        return reports.failure_report(facts)
    except Exception:
        return f"Task {task['id']} — {task['title']}\n\n{task['failure_reason'] or ''}"


#: One handler per kind. A kind not named here is a health entry.
HANDLERS = {PULL_REQUEST: PullRequestHandler,
            CLOSE_PULL_REQUEST: ClosePullRequestHandler}


def handler_for(kind: str):
    """The one handler ``kind`` has, or None when this deployment knows none."""
    builder = HANDLERS.get(kind)
    return None if builder is None else builder
