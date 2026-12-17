"""agentctl/queue.py — the queue store.

Every function takes the connection first and commits before it returns.
``claim`` takes the project's claim lock, then chooses and claims the workable
Task in a single UPDATE under FOR UPDATE SKIP LOCKED, and every later write by
the claimant is fenced with the claimant name and the claim epoch. The
builder role owns the guarded transitions; the reaper turns expired
leases back into work and poison pills into failures.

``claim`` also **pins** the Task's skills.
The claiming UPDATE resolves each name of the Task's list — or, when it names
none, every active skill its project and Stage types give it — to the current
approved version and the sha256 recorded at its approval, and writes
``[{name, version, sha256}]`` onto ``tasks.skill_pins`` in that same statement:
a read-then-write claim is forbidden, and a second statement could pin a Task
the claimant no longer holds. ``parse_skill_pins`` reads the shape the attempt
and a replay both load from.
"""

import json
import re
from dataclasses import dataclass

import psycopg
from psycopg.types.json import Jsonb

from . import briefing, debuglog

COMPONENT = "queue"

# The per-project claim lock's key prefix. Two claims that run at once
# each read the limit's count from a snapshot that predates the other's commit,
# so both pass the guard and the project runs over its limit; ordering one
# project's claimants through pg_advisory_xact_lock makes the count the truth.
# Different projects hash to different keys, so they never block each other.
CLAIM_LOCK_KEY = "tomsquad.claim"

# The builder rows of the lifecycle table, mirrored as the fences
# transition() writes under. An unlisted target is a programming error.
BUILDER_TRANSITIONS = {
    "queued": {"claimed"},
    "claimed": {"building", "queued", "failed"},
    "building": {"reviewing", "failed", "queued"},
    "reviewing": {"done", "cancelled"},
}

_TRANSITION_TARGETS = set().union(*BUILDER_TRANSITIONS.values())

# ``settle``'s own targets (the reconciler rows): the two states a
# reviewed pull request can reach, and nothing else.
REVIEW_TARGETS = {"done", "cancelled"}

_ATTEMPT_FACTS = (
    "head_sha", "exit_code", "tests_total", "tests_failed", "tests_errors",
    "tests_skipped", "tokens_in", "tokens_out", "turns", "model_id",
    "failure_report", "evidence", "skills",
    # A jsonb column. It is written through ``finish_attempt``'s own
    # ``model_usage`` argument, which is why it is listed here as a fact the
    # store owns rather than one a caller may pass as a raw value.
    "model_usage",
    # The programs this attempt asked its Sandbox for and did not find, as the
    # Sandbox's shell named them (``sandbox.missing_programs``); a text array.
    "missing_programs",
)


# --- the claim's skill pins --------------------------------

#: One pin's keys, in the order the claim writes them: the name, the version it
#: resolved to at the claim, and the sha256 the approval recorded for that
#: version. A pin names no Stage type — the version's own skill declares them —
#: and no scope: a name is the project's own skill when there is one.
SKILL_PIN_KEYS = ("name", "version", "sha256")

_PIN_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def parse_skill_pins(raw) -> tuple:
    """The claim's pinned skills as ``(name, version, sha256)`` triples.

    ``raw`` is ``tasks.skill_pins`` as the claim wrote it — the list
    ``[{name, version, sha256}]``, in name order — or a JSON text of it. A Task
    with no pin (``[]``, or ``None`` from a row that predates the column) reads
    as the empty tuple, which loads no skill at all: a pin is the whole set an
    attempt may carry.

    Anything else is one :class:`ValueError` naming the entry and what is wrong
    with it. A pin is a record, so an entry the store cannot read is a defect in
    the record and never something to skip quietly: silently dropping it would
    run an attempt with instructions the human did not see, which is the failure
    the pin exists to prevent.
    """
    if raw is None:
        return ()
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raise ValueError(f"skill pins must be a list of pins, got {raw!r}") from None
    if not isinstance(raw, (list, tuple)):
        raise ValueError(
            f"skill pins must be a list of {{'name', 'version', 'sha256'}},"
            f" got {raw!r}")

    pins: list[tuple] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError(
                f"a skill pin must be {{'name', 'version', 'sha256'}},"
                f" got {entry!r}")
        name = entry.get("name")
        version = entry.get("version")
        sha256 = entry.get("sha256")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"a skill pin names a non-empty skill, got {entry!r}")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise ValueError(
                f"a skill pin's version is an approved version (1 or more),"
                f" got {entry!r}")
        if not isinstance(sha256, str) or not _PIN_SHA256.match(sha256):
            raise ValueError(
                f"a skill pin's sha256 is 64 lower-case hex characters,"
                f" got {entry!r}")
        pins.append((name, version, sha256))
    return tuple(pins)


def claim_skill_pins(conn, task_id):
    """The pins the claim recorded on one Task's build state.

    ``tasks.skill_pins`` as the claiming statement wrote it — ``None`` when the
    queue holds no such Task — for the Scheduler to load the attempt's set from.
    The *row* is the claim's build state and this is its single reader: an
    attempt reads the record, never today's library, so what it runs cannot move
    between the claim and the attempt. Reading it here, rather
    than trusting the copy the claimant took at the claim, is what lets a record
    the queue cannot honour — a restored backup, a hand-run psql — be refused by
    ``carry._load_skills`` instead of silently replaced.
    """
    row = conn.execute("SELECT skill_pins FROM tasks WHERE id = %s",
                       (task_id,)).fetchone()
    conn.commit()
    return None if row is None else row[0]


@dataclass(frozen=True)
class Claim:
    task: dict
    epoch: int


def _rows(cur) -> list[dict]:
    names = [column.name for column in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def _row(cur) -> dict | None:
    names = [column.name for column in cur.description]
    row = cur.fetchone()
    return None if row is None else dict(zip(names, row))


def _task_project(conn, task_id):
    row = conn.execute("SELECT project_id FROM tasks WHERE id = %s", (task_id,)).fetchone()
    return None if row is None else row[0]


def claim(conn, project_id, claimant, lease_seconds, limit):
    """Claim the next workable Task of the project in one statement.

    The project's claimants are ordered first, by an advisory lock that this
    function's own commit releases: the claim below is still the one statement
    that takes the work, and the count it reads is now taken after every
    claimant before it has committed.

    The workable set is the `workable_tasks` view, but the row is locked through
    `tasks` itself (`FOR UPDATE OF w`, joined to the view for its predicate):
    PostgreSQL checks a locking clause against the relation it locks, and the
    builder role holds SELECT only on that view — the per-service grants —
    so locking the view is a permission error in the deployed stack, which no
    owner-connected test can see.

    The same statement pins the Task's skills. ``skill_pins`` is assigned
    ``tomsquad_pin_task_skills``'s answer over the row being taken — the Task's
    own names, or its project's and Stage types' set when it names none — so the
    pin is resolved against the moment the Task was claimed and never by a
    statement that could run against a Task this claimant no longer holds.
    The Task's Stage types are read in the same statement, so a pin and
    the frame that took the Task are one fact.
    """
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                 (f"{CLAIM_LOCK_KEY}:{project_id}",))
    cur = conn.execute(
        """
        UPDATE tasks t
        SET state = 'claimed', claimed_by = %s,
            claim_epoch = t.claim_epoch + 1, claimed_at = now(),
            lease_expires_at = now() + make_interval(secs => %s),
            skill_pins = tomsquad_pin_task_skills(
                t.project_id, t.skills,
                ARRAY(SELECT s.type FROM task_stages s WHERE s.task_id = t.id))
        WHERE t.id = (
            SELECT w.id FROM tasks w
            JOIN workable_tasks v ON v.id = w.id
            WHERE w.project_id = %s
              AND (SELECT count(*) FROM tasks f
                   WHERE f.project_id = %s AND f.state IN ('claimed', 'building')) < %s
            ORDER BY w.priority DESC, w.id
            FOR UPDATE OF w SKIP LOCKED
            LIMIT 1
        )
        RETURNING t.*
        """,
        (claimant, lease_seconds, project_id, project_id, limit),
    )
    row = _row(cur)
    conn.commit()
    if row is None:
        return None
    pins = parse_skill_pins(row.get("skill_pins"))
    debuglog.emit(COMPONENT, "claim.won", project=project_id, task=row["id"],
                  epoch=row["claim_epoch"], claimant=claimant)
    # What this execution is pinned to, recorded where a reader looking
    # for "why did this attempt carry that instruction?" finds it. The sha256
    # values live on the row; the event names the versions.
    debuglog.emit(COMPONENT, "claim.skills_pinned", project=project_id,
                  task=row["id"], epoch=row["claim_epoch"],
                  skills=[{"skill": name, "version": version}
                          for name, version, _sha256 in pins])
    return Claim(task=row, epoch=row["claim_epoch"])


def heartbeat(conn, task_id, claimant, epoch, lease_seconds) -> bool:
    """Extend the lease; a stale claimant or epoch changes nothing."""
    cur = conn.execute(
        """
        UPDATE tasks SET lease_expires_at = now() + make_interval(secs => %s)
        WHERE id = %s AND claimed_by = %s AND claim_epoch = %s
          AND state IN ('claimed', 'building')
        """,
        (lease_seconds, task_id, claimant, epoch),
    )
    changed = cur.rowcount == 1
    conn.commit()
    if not changed:
        debuglog.emit(COMPONENT, "lease.lost", task=task_id, epoch=epoch,
                      claimant=claimant, op="heartbeat")
    return changed


def transition(conn, task_id, to_state, *, claimant, epoch, reason=None) -> bool:
    """One fenced builder transition; to 'failed' stores the reason."""
    if to_state not in _TRANSITION_TARGETS:
        raise ValueError(f"no builder transition to {to_state!r}")
    from_states = sorted(
        from_state for from_state, targets in BUILDER_TRANSITIONS.items()
        if to_state in targets
    )
    failure_reason = reason if to_state == "failed" else None
    cur = conn.execute(
        """
        WITH prev AS (
            SELECT id, state FROM tasks
            WHERE id = %s AND claimed_by = %s AND claim_epoch = %s
              AND state = ANY(%s)
        )
        UPDATE tasks t SET state = %s, failure_reason = %s
        FROM prev
        WHERE t.id = prev.id
        RETURNING prev.state AS from_state, t.id, t.project_id, t.claim_epoch
        """,
        (task_id, claimant, epoch, from_states, to_state, failure_reason),
    )
    row = _row(cur)
    conn.commit()
    if row is None:
        debuglog.emit(COMPONENT, "lease.lost", task=task_id, epoch=epoch,
                      claimant=claimant, op="transition", attempted_to=to_state)
        return False
    debuglog.emit(COMPONENT, "task.transition", project=row["project_id"],
                  task=row["id"], epoch=row["claim_epoch"],
                  **{"from": row["from_state"], "to": to_state, "reason": reason})
    return True


def settle(conn, task_id, to_state, *, reason=None) -> bool:
    """End a Task whose pull request has been decided.

    The reconciler's write: ``reviewing`` — or ``needs_rebase``, whose pull
    request is just as open — → ``done`` or ``cancelled`` only. It
    is **not fenced** — the claim is over once a pull request is open, so there
    is no claimant and no epoch to compare against — and the Task's state is the
    fence instead: the statement matches only a Task in one of those two, so
    any other state is refused without a write. ``reason`` is stored as
    ``failure_reason`` for ``cancelled``, and ignored for ``done``.
    """
    if to_state not in REVIEW_TARGETS:
        raise ValueError(f"no settle transition to {to_state!r}")
    failure_reason = reason if to_state == "cancelled" else None
    cur = conn.execute(
        """
        WITH prev AS (
            SELECT id, state FROM tasks
            WHERE id = %s AND state IN ('reviewing', 'needs_rebase')
        )
        UPDATE tasks t SET state = %s, failure_reason = %s
        FROM prev
        WHERE t.id = prev.id
        RETURNING prev.state AS from_state, t.id, t.project_id, t.claim_epoch
        """,
        (task_id, to_state, failure_reason),
    )
    row = _row(cur)
    conn.commit()
    if row is None:
        debuglog.emit(COMPONENT, "task.settle_missed", task=task_id,
                      attempted_to=to_state)
        return False
    debuglog.emit(COMPONENT, "task.transition", project=row["project_id"],
                  task=row["id"], epoch=row["claim_epoch"],
                  **{"from": row["from_state"], "to": to_state, "reason": reason})
    return True


#: The two states a Task's pull request is open in: what the merge queue
#: moves a Task between, and nothing else.
PROOF_STATES = ("reviewing", "needs_rebase")


def proof_verdict(conn, task_id, to_state, *, reason=None, base_sha=None,
                  head_sha=None) -> bool:
    """Record what a proof on the default branch showed, on the Task.

    The merge queue's write. ``needs_rebase`` with its reason when the branch
    could not be put onto the default branch or a gate refused it there;
    ``reviewing`` — with the branch's new base and head — when it holds. Like
    ``settle`` it is unfenced and matches only a Task whose pull request is
    open, so a Task that was merged or requeued meanwhile is left alone.
    """
    if to_state not in PROOF_STATES:
        raise ValueError(f"no proof verdict {to_state!r}")
    cur = conn.execute(
        """
        WITH prev AS (
            SELECT id, state FROM tasks
            WHERE id = %s AND state IN ('reviewing', 'needs_rebase')
        )
        UPDATE tasks t SET state = %s, failure_reason = %s,
            base_sha = COALESCE(%s, t.base_sha), head_sha = COALESCE(%s, t.head_sha)
        FROM prev
        WHERE t.id = prev.id
        RETURNING prev.state AS from_state, t.id, t.project_id, t.claim_epoch
        """,
        (task_id, to_state, reason if to_state == "needs_rebase" else None,
         base_sha, head_sha),
    )
    row = _row(cur)
    conn.commit()
    if row is None:
        debuglog.emit(COMPONENT, "task.settle_missed", task=task_id,
                      attempted_to=to_state)
        return False
    if row["from_state"] != to_state:
        debuglog.emit(COMPONENT, "task.transition", project=row["project_id"],
                      task=row["id"], epoch=row["claim_epoch"],
                      **{"from": row["from_state"], "to": to_state, "reason": reason})
    return True


def request_proof(conn, task_id, actor):
    """File a request to prove a Task on the current default branch.

    The human's act, through ``tomsquad_request_proof``: the id of the request
    that now stands for the Task — a new one, or the one already waiting — or
    ``None`` when the Task has no open pull request to prove.
    """
    project_id = _task_project(conn, task_id)
    found = conn.execute("SELECT tomsquad_request_proof(%s, %s)",
                         (task_id, actor)).fetchone()[0]
    conn.commit()
    debuglog.emit(COMPONENT, "human.prove", project=project_id, task=task_id,
                  actor=actor, result=found is not None, request=found)
    return found


def next_proof(conn) -> dict | None:
    """Take the oldest waiting proof request, or None. One at a time: a request
    is taken only while none is running."""
    cur = conn.execute(
        """
        UPDATE proof_requests SET state = 'running'
        WHERE id = (SELECT id FROM proof_requests WHERE state = 'queued'
                    AND NOT EXISTS (SELECT 1 FROM proof_requests WHERE state = 'running')
                    ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)
        RETURNING id, task_id, requested_by
        """)
    row = _row(cur)
    conn.commit()
    return row


def finish_proof(conn, request_id, *, result, detail="", base_sha=None,
                 head_sha=None, package=None, root=None) -> None:
    conn.execute(
        "UPDATE proof_requests SET state = 'done', finished_at = now(), result = %s,"
        " detail = %s, base_sha = %s, head_sha = %s, package = %s, root = %s"
        " WHERE id = %s",
        (result, detail, base_sha, head_sha, package, root, request_id))
    conn.commit()


def proofs(conn, task_id) -> list[dict]:
    """A Task's proof requests, oldest first."""
    rows = _rows(conn.execute(
        "SELECT id, state, requested_by, requested_at, finished_at, result, detail,"
        " base_sha, head_sha, package, root FROM proof_requests"
        " WHERE task_id = %s ORDER BY id", (task_id,)))
    conn.commit()
    return rows


def reap_expired(conn, max_reclaims) -> list[tuple[int, str]]:
    """Requeue expired leases; fail the Tasks that outlive max_reclaims."""
    cur = conn.execute(
        """
        WITH victims AS (
            SELECT id, reclaims FROM tasks
            WHERE state IN ('claimed', 'building')
              AND lease_expires_at IS NOT NULL AND lease_expires_at < now()
            ORDER BY id
            FOR UPDATE SKIP LOCKED
        )
        UPDATE tasks t
        SET reclaims = v.reclaims + 1,
            state = CASE WHEN v.reclaims + 1 > %s THEN 'failed' ELSE 'queued' END,
            failure_reason = CASE WHEN v.reclaims + 1 > %s
                             THEN 'reclaimed ' || (v.reclaims + 1) || ' times: lease expired'
                             ELSE NULL END,
            claimed_by = NULL,
            lease_expires_at = NULL
        FROM victims v
        WHERE t.id = v.id
        RETURNING t.id, t.state, t.reclaims, t.project_id, t.claim_epoch
        """,
        (max_reclaims, max_reclaims),
    )
    reaped = _rows(cur)
    conn.commit()
    for row in reaped:
        debuglog.emit(COMPONENT, "task.reaped", project=row["project_id"],
                      task=row["id"], epoch=row["claim_epoch"],
                      state=row["state"], reclaims=row["reclaims"])
    return [(row["id"], row["state"]) for row in reaped]


def task(conn, task_id) -> dict | None:
    cur = conn.execute("SELECT * FROM tasks WHERE id = %s", (task_id,))
    row = _row(cur)
    conn.commit()
    return row


def plan(conn, task_id) -> dict:
    acceptance = conn.execute(
        "SELECT acceptance FROM tasks WHERE id = %s", (task_id,)
    ).fetchone()
    if acceptance is None:
        raise ValueError(f"task {task_id} does not exist")
    stages = _rows(conn.execute(
        "SELECT id, ordinal, type FROM task_stages WHERE task_id = %s ORDER BY ordinal",
        (task_id,),
    ))
    plan_stages = []
    for stage in stages:
        workers = _rows(conn.execute(
            "SELECT id, ordinal, profile, paths FROM task_workers"
            " WHERE stage_id = %s ORDER BY ordinal",
            (stage["id"],),
        ))
        plan_stages.append({
            "id": stage["id"], "ordinal": stage["ordinal"],
            "type": stage["type"], "workers": workers,
        })
    conn.commit()
    return {"acceptance": acceptance[0], "stages": plan_stages}


def set_branch(conn, task_id, claimant, epoch, branch, base_sha) -> bool:
    cur = conn.execute(
        "UPDATE tasks SET branch = %s, base_sha = %s"
        " WHERE id = %s AND claimed_by = %s AND claim_epoch = %s",
        (branch, base_sha, task_id, claimant, epoch),
    )
    changed = cur.rowcount == 1
    conn.commit()
    if not changed:
        debuglog.emit(COMPONENT, "lease.lost", task=task_id, epoch=epoch,
                      claimant=claimant, op="set_branch")
    return changed


def set_specification_hint(conn, task_id, claimant, epoch, hint) -> bool:
    """Store the hint "possible Specification problem" of the execution that is
    ending failed — or None, which clears the one an earlier execution left.

    Fenced like every build-state write: only the claimant of this epoch writes
    it (``0068_specification_hint.sql``). The hint decides nothing; it is kept
    for the Task view, the next execution's briefings and the Planner.
    """
    cur = conn.execute(
        "UPDATE tasks SET specification_hint = %s"
        " WHERE id = %s AND claimed_by = %s AND claim_epoch = %s",
        (Jsonb(hint) if hint is not None else None, task_id, claimant, epoch),
    )
    changed = cur.rowcount == 1
    conn.commit()
    if not changed:
        debuglog.emit(COMPONENT, "lease.lost", task=task_id, epoch=epoch,
                      claimant=claimant, op="set_specification_hint")
    return changed


def set_pr(conn, task_id, claimant, epoch, pr_number, pr_url, head_sha) -> bool:
    cur = conn.execute(
        "UPDATE tasks SET pr_number = %s, pr_url = %s, head_sha = %s"
        " WHERE id = %s AND claimed_by = %s AND claim_epoch = %s",
        (pr_number, pr_url, head_sha, task_id, claimant, epoch),
    )
    changed = cur.rowcount == 1
    conn.commit()
    if not changed:
        debuglog.emit(COMPONENT, "lease.lost", task=task_id, epoch=epoch,
                      claimant=claimant, op="set_pr")
    return changed


def start_attempt(conn, *, task_id, epoch, stage_id, worker_id, attempt_no,
                  base_sha, model_id, profile=None) -> int:
    """Record a new attempt; ``profile`` pins the instructions it runs under.

    Given the Agent Profile this attempt runs with, its row also carries
    the sha256 of the prompt's bytes, of the profile's canonical fields and of
    the tool definitions the loop offers. They are resolved here
    by the one function that defines them (``briefing.instructions``), so the
    row and the briefing name the same values. The approved skills are not
    pinned here — ``finish_attempt`` records them on ``skills``.
    The hashes are data: they change no verdict, no claim and no retry.
    """
    project_id = _task_project(conn, task_id)
    pins = briefing.instructions(profile) if profile else {}
    cur = conn.execute(
        "INSERT INTO attempts (task_id, epoch, stage_id, worker_id, attempt_no,"
        " base_sha, model_id, prompt_sha256, profile_sha256, tool_contract_sha256,"
        " spec_version)"
        # The version of the specification this attempt runs against.
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s,"
        " (SELECT spec_version FROM tasks WHERE id = %s)) RETURNING id",
        (task_id, epoch, stage_id, worker_id, attempt_no, base_sha, model_id,
         pins.get("prompt_sha256"), pins.get("profile_sha256"),
         pins.get("tool_contract_sha256"), task_id),
    )
    attempt_id = cur.fetchone()[0]
    conn.commit()
    debuglog.emit(COMPONENT, "attempt.started", project=project_id, task=task_id,
                  epoch=epoch, attempt=attempt_id, stage_id=stage_id,
                  worker_id=worker_id, attempt_no=attempt_no,
                  instructions=bool(pins), **pins)
    return attempt_id


#: The names one model's counts carry in ``attempts.model_usage``, in the
#: order the loop counts them: the totals, then the part of them spent in
#: requests whose prompt was over the model's price tier.
USAGE_KEYS = ("tokens_in", "tokens_out", "tokens_in_above", "tokens_out_above",
              # The part of the prompt read from and written to the provider's
              # prompt cache: in every request, then in those over the tier.
              "tokens_cache_read", "tokens_cache_write",
              "tokens_cache_read_above", "tokens_cache_write_above")


def usage_fact(model_usage) -> dict:
    """``model_usage`` in the one shape the column holds.

    ``{model: {"tokens_in", "tokens_out"}}``, plus ``tokens_in_above`` and
    ``tokens_out_above`` when a request crossed the model's price tier, and
    the ``tokens_cache_*`` pairs when a prompt was read from or written to the
    provider's cache — the
    shape the Task view always answered, so the column, the route and the cost
    breakdown say the same thing. The loop counts in lists (``[tokens_in,
    tokens_out, …]``); a mapping that already carries the names is kept. Rows
    written before this hold the bare pair, and every reader still takes it.
    """
    shaped = {}
    for model, counts in dict(model_usage or {}).items():
        if isinstance(counts, dict):
            named = {key: int(counts.get(key) or 0) for key in USAGE_KEYS}
        else:
            values = [*counts, *([0] * len(USAGE_KEYS))]
            named = {key: int(values[index] or 0)
                     for index, key in enumerate(USAGE_KEYS)}
        # The two totals are always there; what a request never did is left out.
        for first, second in (("tokens_in_above", "tokens_out_above"),
                              ("tokens_cache_read", "tokens_cache_write"),
                              ("tokens_cache_read_above", "tokens_cache_write_above")):
            if not (named[first] or named[second]):
                del named[first], named[second]
        shaped[str(model)] = named
    return shaped


def finish_attempt(conn, attempt_id, *, outcome, reason=None, model_usage=None,
                   **facts) -> bool:
    if outcome not in ("pass", "fail", "infra_error"):
        raise ValueError(f"outcome must be pass, fail or infra_error, not {outcome!r}")
    unknown = set(facts) - set(_ATTEMPT_FACTS)
    if unknown:
        raise ValueError(f"unknown attempt facts: {', '.join(sorted(unknown))}")
    if "evidence" in facts:
        # `evidence` is a jsonb column: the store owns that, so its callers pass
        # a plain dict and never the driver's adapter.
        facts["evidence"] = Jsonb(facts["evidence"])
    if "skills" in facts:
        # `skills` is the attempts table's other jsonb column: the same
        # rule, on the same grounds — a list of {"skill", "version"}.
        facts["skills"] = Jsonb(facts["skills"])
    if model_usage is not None:
        # The tokens each model spent on this attempt. Given, it is written;
        # not given, the column keeps the empty object the migration's default
        # supplies, which is what every row written without it carries.
        facts["model_usage"] = Jsonb(usage_fact(model_usage))
    assignments = ", ".join(f"{name} = %s" for name in facts)
    values = list(facts.values())
    # The statement's placeholders are outcome, reason, each fact, then the id —
    # so the id goes last, after the fact values.
    cur = conn.execute(
        "UPDATE attempts SET outcome = %s, reason = %s, finished_at = now(),"
        " duration_ms = (EXTRACT(EPOCH FROM (now() - started_at)) * 1000)::int"
        + (f", {assignments}" if facts else "")
        + " WHERE id = %s RETURNING task_id, epoch",
        (outcome, reason, *values, attempt_id),
    )
    row = _row(cur)
    conn.commit()
    if row is None:
        return False
    project_id = _task_project(conn, row["task_id"])
    debuglog.emit(COMPONENT, "attempt.finished", project=project_id, task=row["task_id"],
                  epoch=row["epoch"], attempt=attempt_id, outcome=outcome, reason=reason)
    return True


def attempts_for(conn, task_id, epoch, worker_id) -> list[dict]:
    cur = conn.execute(
        "SELECT * FROM attempts WHERE task_id = %s AND epoch = %s AND worker_id = %s"
        " ORDER BY attempt_no",
        (task_id, epoch, worker_id),
    )
    rows = _rows(cur)
    conn.commit()
    return rows


def freeze(conn, task_id, epoch, attempt_id, files) -> None:
    """Record the test files' hashes for one execution."""
    # executemany on a cursor: psycopg3's execute() takes one parameter set for
    # the statement's placeholders, so a list of rows needs executemany.
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO frozen_files (task_id, epoch, path, sha256, attempt_id)"
            " VALUES (%s, %s, %s, %s, %s)",
            [(task_id, epoch, path, sha256, attempt_id)
             for path, sha256 in sorted(files.items())],
        )
    conn.commit()
    debuglog.emit(COMPONENT, "frozen.recorded", task=task_id, epoch=epoch,
                  attempt=attempt_id, paths=sorted(files))


def frozen(conn, task_id, epoch) -> dict[str, str]:
    """The execution's frozen test files, each with its newest hash.

    A path has one record, or two when a cross-check extended the file after
    the implementation was green: the later one is the file as every gate after
    it, the merge guard and ``verify`` must find it.
    """
    cur = conn.execute(
        "SELECT DISTINCT ON (path) path, sha256 FROM frozen_files"
        " WHERE task_id = %s AND epoch = %s ORDER BY path, attempt_id DESC",
        (task_id, epoch),
    )
    files = dict(cur.fetchall())
    conn.commit()
    return files


def red_tests(conn, task_id, epoch) -> int:
    cur = conn.execute(
        "SELECT a.tests_total FROM attempts a JOIN task_stages s ON s.id = a.stage_id"
        " WHERE a.task_id = %s AND a.epoch = %s AND s.type = 'test'"
        " AND a.outcome = 'pass' AND a.tests_total IS NOT NULL"
        " ORDER BY a.id DESC LIMIT 1",
        (task_id, epoch),
    )
    row = cur.fetchone()
    conn.commit()
    return 0 if row is None else row[0]


def red_skipped(conn, task_id, epoch) -> int:
    """How many tests the red run skipped — the baseline green's skip bound reads."""
    cur = conn.execute(
        "SELECT a.tests_skipped FROM attempts a JOIN task_stages s ON s.id = a.stage_id"
        " WHERE a.task_id = %s AND a.epoch = %s AND s.type = 'test'"
        " AND a.outcome = 'pass' AND a.tests_total IS NOT NULL"
        " ORDER BY a.id DESC LIMIT 1",
        (task_id, epoch),
    )
    row = cur.fetchone()
    conn.commit()
    return 0 if row is None or row[0] is None else row[0]


def in_flight(conn, project_id) -> int:
    cur = conn.execute(
        "SELECT count(*) FROM tasks WHERE project_id = %s AND state IN ('claimed', 'building')",
        (project_id,),
    )
    count = cur.fetchone()[0]
    conn.commit()
    return count


def workable(conn, project_id) -> list[dict]:
    cur = conn.execute(
        "SELECT * FROM workable_tasks WHERE project_id = %s ORDER BY priority DESC, id",
        (project_id,),
    )
    rows = _rows(cur)
    conn.commit()
    return rows


def _human(conn, task_id, actor, function: str, kind: str, read_back=None) -> bool:
    project_id = _task_project(conn, task_id)
    result = conn.execute(f"SELECT tomsquad_{function}(%s, %s)", (task_id, actor)).fetchone()[0]
    conn.commit()
    # A granted release names the basis row it just caused. The read is
    # not a write — `tomsquad_release` stays the only writer — and a refused
    # release carries neither field, because it caused no row.
    fields = read_back(conn, task_id) if (result and read_back is not None) else {}
    debuglog.emit(COMPONENT, kind, project=project_id, task=task_id,
                  actor=actor, result=result, **fields)
    return result


def _release_basis(conn, task_id) -> dict:
    """The basis row the release function wrote, for the `human.release` event.

    A read of the row the function's own statement inserted:
    the surface, time and plan were recorded by the function, not here.
    """
    row = conn.execute(
        "SELECT task_id, plan_sha256, spec_version, spec_sha256 FROM task_releases"
        " WHERE task_id = %s ORDER BY spec_version DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    conn.commit()
    return {"release_id": row[0], "plan_sha256": row[1],
            "spec_version": row[2], "spec_sha256": row[3]} if row else {}


class ReleaseRefused(RuntimeError):
    """A release the queue refused in a sentence of its own, not by its state.

    Raised for a Task that replaces another which has a pull request — it is
    reviewing, needs a rebase or is done — so the owner reads why; nothing was
    released, cancelled or moved.
    """


def _replacement(conn, task_id) -> dict:
    """The Task ``task_id`` replaces, for the ``human.release`` event, or
    nothing when it replaces none: what its release ended is in the audit rows
    ``tomsquad_replace`` wrote in the release's own transaction."""
    row = conn.execute("SELECT replaces FROM tasks WHERE id = %s", (task_id,)).fetchone()
    conn.commit()
    if row is None or row[0] is None:
        return {}
    return {"replaced": row[0]}


def release(conn, task_id, actor) -> bool:
    """Release a parked Task whose Specification is approved; whether it was.

    A Task that replaces another carries the replacement out in the same
    transaction (``tomsquad_replace``, ``0067_replace_and_cancel_plan.sql``):
    the replaced Task is cancelled or stopped, and its dependents move to the
    Tasks that replace it. A replaced Task with a pull request refuses the
    release: :class:`ReleaseRefused`, with the queue's sentence, and nothing was
    written.
    """
    try:
        return _human(conn, task_id, actor, "release", "human.release",
                      read_back=lambda c, t: {**_release_basis(c, t),
                                              **_replacement(c, t)})
    except psycopg.errors.RaiseException as error:
        conn.rollback()
        reason = str(error).splitlines()[0]
        debuglog.emit(COMPONENT, "human.release", project=_task_project(conn, task_id),
                      task=task_id, actor=actor, result=False, reason=reason)
        raise ReleaseRefused(reason) from None


class SpecRefused(RuntimeError):
    """An approval the queue refused, in the queue's own words."""


def approve(conn, task_id, actor, *, protected=()) -> int:
    """Approve the specification the queue holds for this Task; its version.

    The specification is read, hashed and handed to ``tomsquad_approve_spec``
    together, and the function refuses one that moved in between — as it
    refuses a Task that is not parked, one with an open question of the
    Planner, and a `protected` Task whose approval names no path. A refusal is
    :class:`SpecRefused` with the function's sentence.
    """
    from . import spec

    project_id = _task_project(conn, task_id)
    row = task(conn, task_id)
    if row is None:
        raise SpecRefused(f"Task {task_id} does not exist")
    current = spec.of(row, plan(conn, task_id))
    sha256 = spec.digest(current)
    try:
        version = conn.execute(
            "SELECT tomsquad_approve_spec(%s, %s, %s, %s, %s)",
            (task_id, Jsonb(current), sha256, actor, list(protected))).fetchone()[0]
    except psycopg.errors.RaiseException as error:
        conn.rollback()
        reason = str(error).splitlines()[0]
        debuglog.emit(COMPONENT, "human.approve", project=project_id, task=task_id,
                      actor=actor, result=False, reason=reason)
        raise SpecRefused(reason) from None
    conn.commit()
    debuglog.emit(COMPONENT, "human.approve", project=project_id, task=task_id,
                  actor=actor, result=True, spec_version=version,
                  spec_sha256=sha256, protected=list(protected))
    return version


class GoRefused(RuntimeError):
    """A go the queue refused, in its own words; nothing was approved or released.

    ``task`` is the Task the refusal is about, and ``step`` is ``"approve"`` or
    ``"release"``: which of the go's two steps refused it. ``stated`` is true
    when the queue said why in a sentence of its own — a replaced Task with a
    pull request — and false when a release was refused by the Task's state
    alone, which the caller reads and says.
    """

    def __init__(self, message: str, *, task=None, step: str = "approve",
                 stated: bool = True):
        super().__init__(message)
        self.task = task
        self.step = step
        self.stated = stated


class _ReleaseRefused(Exception):
    """``tomsquad_release`` answered false inside a go: roll the go back."""


def go(conn, read: dict, release, actor) -> dict:
    """The owner's go for a plan: approve, then release, in one transaction.

    ``read`` maps each draft to approve to the ``sha256`` of the specification
    the owner read; ``release`` is every Task to release, in order, the drafts
    among them. Each draft is approved by ``tomsquad_approve_spec`` and each Task
    released by ``tomsquad_release`` — the functions :func:`approve` and
    :func:`release` call, which the panel's role may execute and the Planner's
    may not — and all of it commits together or not at all. A hash that is no
    longer the queue's, a refusal of the approval function (a Task that is not
    parked, an open question of the Planner, a `protected` Task, which names no
    paths here) and a release the function refuses are each
    :class:`GoRefused`, and the queue then holds what it held before.

    A Task that replaces another carries the replacement out inside the same
    transaction, as its single release does. A Task of ``release`` that another
    Task of ``release`` replaces is not released first: its replacement cancels
    it, so the go does not queue what it ends in the same breath.

    The audit is that of the single actions: after the commit, one
    ``human.approve`` per approval and one ``human.release`` per release, each
    with the fields the single action records; each cancel, Stop Request and
    moved relation of a replacement is a row the queue wrote itself. A refused
    go records one ``human.go`` event instead, with ``result=False``, the
    ``step`` that refused (``"approve"`` or ``"release"``), the Task and the
    ``reason``; a hash that moved before anything was written raises without
    one. Returns ``{"approved": [{"task", "version", "sha256"}], "released":
    [ids], "replaced": [{"task", "replaced", "state", "outcome", "request",
    "moved"}]}``.
    """
    from . import spec

    staged = []
    for task_id in sorted(read):
        row = task(conn, task_id)
        if row is None:
            raise GoRefused(f"Task {task_id} does not exist", task=task_id)
        current = spec.of(row, plan(conn, task_id))
        sha256 = spec.digest(current)
        if sha256 != str(read[task_id]).strip():
            raise GoRefused(f"the specification of Task {task_id} changed since it"
                            f" was read — read it again", task=task_id)
        staged.append((task_id, current, sha256))
    release = list(release)
    named = dict(conn.execute("SELECT id, replaces FROM tasks WHERE id = ANY(%s)",
                              (release,)).fetchall())
    ended = replaced_among(conn, release)
    release = [task_id for task_id in release if task_id not in ended]
    projects = {task_id: _task_project(conn, task_id)
                for task_id in [entry[0] for entry in staged] + release}
    # Every read above may have committed; the go's writes are one transaction
    # of their own, opened here and committed when the block ends.
    conn.commit()
    approved, released, replaced = [], [], []
    current_task, step = None, "approve"
    try:
        with conn.transaction():
            for task_id, current, sha256 in staged:
                current_task = task_id
                version = conn.execute(
                    "SELECT tomsquad_approve_spec(%s, %s, %s, %s, %s)",
                    (task_id, Jsonb(current), sha256, actor, [])).fetchone()[0]
                approved.append({"task": task_id, "version": version,
                                 "sha256": sha256})
            step = "release"
            # Every audit row this go's replacements write comes after this one.
            marker = conn.execute("SELECT COALESCE(max(id), 0) FROM events").fetchone()[0]
            for task_id in release:
                current_task = task_id
                granted = conn.execute("SELECT tomsquad_release(%s, %s)",
                                       (task_id, actor)).fetchone()[0]
                if not granted:
                    raise _ReleaseRefused()
                released.append(task_id)
            # What each replacement did, read back inside the transaction from
            # the rows the queue's own function wrote.
            replaced = [_carried_out(conn, task_id, marker) for task_id in released
                        if named.get(task_id) is not None]
    except psycopg.errors.RaiseException as error:
        reason = str(error).splitlines()[0]
        debuglog.emit(COMPONENT, "human.go", project=projects.get(current_task),
                      task=current_task, actor=actor, result=False, step=step,
                      reason=reason)
        raise GoRefused(reason, task=current_task, step=step) from None
    except _ReleaseRefused:
        state = (task(conn, current_task) or {}).get("state")
        reason = f"Task {current_task} is {state}"
        debuglog.emit(COMPONENT, "human.go", project=projects.get(current_task),
                      task=current_task, actor=actor, result=False, step=step,
                      reason=reason)
        raise GoRefused(reason, task=current_task, step=step,
                        stated=False) from None
    for entry in approved:
        debuglog.emit(COMPONENT, "human.approve", project=projects.get(entry["task"]),
                      task=entry["task"], actor=actor, result=True,
                      spec_version=entry["version"], spec_sha256=entry["sha256"],
                      protected=[])
    for task_id in released:
        debuglog.emit(COMPONENT, "human.release", project=projects.get(task_id),
                      task=task_id, actor=actor, result=True,
                      **_release_basis(conn, task_id), **_replacement(conn, task_id))
    return {"approved": approved, "released": released, "replaced": replaced}


def replaced_now(conn, task_id) -> dict | None:
    """The Task ``task_id`` replaces as it stands now, or None when it names none.

    ``{"task", "state", "stopping", "epoch"}``: ``stopping`` is true when the
    replaced Task runs and a granted Stop Request for its current execution
    ``epoch`` waits for the Scheduler — what a release of a Replacement leaves
    behind for a running Task, said to the owner as the go's answer says it.
    """
    row = conn.execute(
        "SELECT r.id, r.state, r.claim_epoch FROM tasks t JOIN tasks r"
        " ON r.id = t.replaces WHERE t.id = %s", (task_id,)).fetchone()
    conn.commit()
    if row is None:
        return None
    replaced, state, epoch = row
    running = state in ("claimed", "building")
    stopping = running and pending_stop(conn, replaced, epoch) is not None
    return {"task": replaced, "state": state, "stopping": stopping,
            "epoch": epoch if running else None}


def replaced_among(conn, task_ids) -> set:
    """The Tasks of ``task_ids`` that another Task of ``task_ids`` replaces.

    A release of all of them — the go, the plan's release — does not release
    these: the release of their Replacement ends them, so releasing them first
    would queue a Task, workable for a moment, only to cancel it.
    """
    task_ids = list(task_ids)
    rows = conn.execute("SELECT replaces FROM tasks WHERE id = ANY(%s)"
                        " AND replaces = ANY(%s)", (task_ids, task_ids)).fetchall()
    conn.commit()
    return {row[0] for row in rows}


def _carried_out(conn, task_id, marker) -> dict:
    """What the release of ``task_id`` did to the Task it replaces.

    Read, inside the release's transaction, from the queue's own audit rows
    written after ``marker`` — the cancel or the Stop Request of the replaced
    Task, and every relation moved — so it says what the function wrote and
    nothing a caller supposed. The Task's row lock keeps a second release of it
    out of this transaction's rows.
    """
    replaced = conn.execute("SELECT replaces FROM tasks WHERE id = %s",
                            (task_id,)).fetchone()[0]
    rows = conn.execute(
        "SELECT kind, task_id, payload FROM events WHERE id > %s"
        " AND component = 'queue'"
        " AND kind IN ('human.cancel', 'human.stop', 'blocking.moved')"
        " AND payload->>'by' = 'replace' AND (payload->>'replacement')::bigint = %s"
        " ORDER BY id", (marker, task_id)).fetchall()
    outcome, request, state, moved = "ended", None, None, []
    for kind, subject, payload in rows:
        if kind == "human.cancel" and subject == replaced:
            outcome, state = "cancelled", payload.get("from")
        elif kind == "human.stop" and subject == replaced:
            outcome, state = "stopped", payload.get("state")
            request = payload.get("request")
        elif kind == "blocking.moved":
            moved.append({"blocked": payload.get("blocked"), "to": payload.get("to")})
    return {"task": task_id, "replaced": replaced, "state": state,
            "outcome": outcome, "request": request, "moved": moved}


def revise(conn, task_id, actor) -> bool:
    """Bring a queued, failed or needs_rebase Task back to ``parked``, a draft."""
    return _human(conn, task_id, actor, "revise", "human.revise")


def requeue(conn, task_id, actor) -> bool:
    return _human(conn, task_id, actor, "requeue", "human.requeue")


def cancel(conn, task_id, actor) -> bool:
    return _human(conn, task_id, actor, "cancel", "human.cancel")


def cancel_plan(conn, session: str, actor) -> dict:
    """The owner's one action that ends a plan: what it ended and what it left.

    Every Task the Planner session ``session`` filed that is not done, cancelled
    or waiting with a pull request is ended by ``tomsquad_cancel_plan``, in one
    transaction: parked, queued and failed Tasks are cancelled, claimed and
    building ones get a Stop Request for their current epoch, and the Scheduler
    ends those at their next Worker boundary. Reviewing and needs_rebase Tasks
    are named and left to the owner. The function writes one audit row per
    cancel and per Stop Request; ``human.cancel_plan`` names the whole.
    Returns ``{"cancelled": [ids], "stopped": [{"task", "epoch", "request"}],
    "left": [{"task", "state"}]}``.
    """
    answer = conn.execute("SELECT tomsquad_cancel_plan(%s, %s)",
                          (session, actor)).fetchone()[0]
    conn.commit()
    debuglog.emit(COMPONENT, "human.cancel_plan", session=session, actor=actor,
                  cancelled=answer["cancelled"],
                  stopped=[entry["task"] for entry in answer["stopped"]],
                  left=[entry["task"] for entry in answer["left"]])
    return answer

class UnlinkRefused(RuntimeError):
    """An unlink the queue refused, in the queue's own words."""


def unlink_blocking(conn, blocked, blocker, actor) -> bool:
    """Remove the Blocking Relation "``blocked`` waits on ``blocker``".

    The write is ``tomsquad_unlink_blocking``'s, which reads the role it runs
    for: the panel's role may unlink any relation, the Planner's only one whose
    blocked Task is parked (``0066_planner_unlinks_parked.sql``: a queued Task
    with no blocker left would start at once). The function writes the audit
    row in the same transaction. A refusal is :class:`UnlinkRefused` with the
    function's sentence, and nothing changed. Returns whether ``blocked`` is
    workable now.
    """
    project_id = _task_project(conn, blocked)
    try:
        conn.execute("SELECT tomsquad_unlink_blocking(%s, %s, %s)",
                     (blocked, blocker, actor))
    except psycopg.errors.RaiseException as error:
        conn.rollback()
        reason = str(error).splitlines()[0]
        debuglog.emit(COMPONENT, "human.unlink", project=project_id, task=blocked,
                      actor=actor, blocker=blocker, result=False, reason=reason)
        raise UnlinkRefused(reason) from None
    conn.commit()
    workable_now = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM workable_tasks WHERE id = %s)",
        (blocked,)).fetchone()[0]
    conn.commit()
    debuglog.emit(COMPONENT, "human.unlink", project=project_id, task=blocked,
                  actor=actor, blocker=blocker, result=True, workable=workable_now)
    return workable_now


# --- the human's stop of a running Task ---------------------------------------
#
# A claimed or building Task is stopped, never cancelled from outside: the human
# files a request bound to the claim epoch they saw (``tomsquad_request_stop``,
# the panel's alone), and the Scheduler that holds the execution ends it at its
# next Worker boundary (``stop``). A request for an epoch the Task no longer
# runs does nothing; every request, granted or not, is a row.

#: The gate an attempt that a stop kept from running records, as the first
#: word of its ``reason``. It is an infrastructure outcome: no Worker ran and
#: no gate judged anything.
STOP_GATE = "stopped"


def request_stop(conn, task_id, epoch, actor) -> int | None:
    """File the human's request to stop this Task Execution; its id or None.

    The id is the granted request that stands for (Task, ``epoch``) — the new
    one, or the one already standing — and ``None`` means the request does
    nothing: the Task is not claimed or building, or it runs another epoch.
    The function writes a row either way, and ``human.stop`` names the result.
    """
    project_id = _task_project(conn, task_id)
    found = conn.execute("SELECT tomsquad_request_stop(%s, %s, %s)",
                         (task_id, epoch, actor)).fetchone()[0]
    # The row this call wrote: the function holds the Task's row lock until
    # this transaction commits, so the newest request for it is this one. A
    # Task that does not exist got no row.
    row = None if project_id is None else conn.execute(
        "SELECT id, state_seen, epoch_seen, granted, reason FROM stop_requests"
        " WHERE task_id = %s ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
    conn.commit()
    debuglog.emit(COMPONENT, "human.stop", project=project_id, task=task_id,
                  epoch=epoch, actor=actor, result=found is not None,
                  request=found, row=row[0] if row else None,
                  state=row[1] if row else None,
                  current_epoch=row[2] if row else None,
                  reason=row[4] if row else None)
    return found


def stop_requests(conn, task_id) -> list[dict]:
    """Every stop request filed for this Task, oldest first."""
    cur = conn.execute(
        "SELECT id, epoch, requested_by, requested_at, state_seen, epoch_seen,"
        " granted, reason, honoured_at, honoured_before, honoured_attempt"
        " FROM stop_requests WHERE task_id = %s ORDER BY id", (task_id,))
    rows = _rows(cur)
    conn.commit()
    return rows


def pending_stop(conn, task_id, epoch) -> dict | None:
    """The granted, not yet honoured stop request of this execution, or None."""
    cur = conn.execute(
        "SELECT id, epoch, requested_by, requested_at FROM stop_requests"
        " WHERE task_id = %s AND epoch = %s AND granted AND honoured_at IS NULL",
        (task_id, epoch))
    row = _row(cur)
    conn.commit()
    return row


def stop(conn, task_id, *, claimant, epoch, request_id, before, reason,
         attempt_id=None) -> bool:
    """End this Task Execution as the human asked: ``cancelled``, fenced.

    One transaction: the request is marked honoured — before which Worker,
    and the attempt that never ran — and the Task moves from ``claimed`` or
    ``building`` to ``cancelled`` with ``reason``, under this claimant and
    epoch. The lifecycle trigger admits that edge only beside a granted
    request for the Task's current epoch. ``False`` when the fence refused:
    the Task is no longer this execution's, and nothing was written.
    """
    marked = conn.execute(
        "UPDATE stop_requests SET honoured_at = now(), honoured_before = %s,"
        " honoured_attempt = %s"
        " WHERE id = %s AND task_id = %s AND epoch = %s AND granted"
        " AND honoured_at IS NULL RETURNING id",
        (before, attempt_id, request_id, task_id, epoch)).fetchone()
    row = None
    if marked is not None:
        cur = conn.execute(
            """
            WITH prev AS (
                SELECT id, state FROM tasks
                WHERE id = %s AND claimed_by = %s AND claim_epoch = %s
                  AND state IN ('claimed', 'building')
            )
            UPDATE tasks t SET state = 'cancelled', failure_reason = %s
            FROM prev
            WHERE t.id = prev.id
            RETURNING prev.state AS from_state, t.id, t.project_id, t.claim_epoch
            """,
            (task_id, claimant, epoch, reason))
        row = _row(cur)
    if row is None:
        conn.rollback()
        debuglog.emit(COMPONENT, "lease.lost", task=task_id, epoch=epoch,
                      claimant=claimant, op="stop", attempted_to="cancelled")
        return False
    conn.commit()
    debuglog.emit(COMPONENT, "task.transition", project=row["project_id"],
                  task=row["id"], epoch=row["claim_epoch"],
                  **{"from": row["from_state"], "to": "cancelled", "reason": reason})
    return True
