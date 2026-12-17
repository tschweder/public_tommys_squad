"""agentctl/lesson_detector.py — lessons from the pass's own facts.

The public-source pass measures the software with real work nobody here wrote,
and the point of it is what it teaches the system about itself. A
**Lesson** is one record of how the software failed, computed from the Queue's
own facts at no token cost, with a stable signature and its evidence
(``CONTEXT.md`` *Lesson*). This module is the detector that computes those
records.

It is the same shape as the skill detector, deliberately: fixed rules, no
tokens, a signature, and a record that decides nothing. Its facts are
the pass's own rows of ``pass_records`` joined to ``tasks`` and
``attempts`` — and, for the model that answered the Planner, ``planner_events``
— never an evidence file, never model-written text. Every fact it
reads is a fact the Scheduler recorded, and a model's own words are cited as
evidence and never used as a trigger.

**Seven rules, and no more**:

- ``gate`` — an attempt that failed a named gate: ``paths``, ``protected``,
  ``frozen``, ``red``, ``green``, ``report``, ``size``.
- ``stalled`` — a stop reason of ``stalled`` or ``max_turns``.
- ``grade`` — a case graded ``not-solved`` or ``regressed`` **while its own
  gates were green**: the software agreed with itself and reality disagreed.
  This is the most valuable lesson the pass produces, and the reason the pass
  exists.
- ``cost`` — a case whose tokens or wall time exceeded the pass's own median by
  :data:`COST_FACTOR`.
- ``unknown`` — a failure whose reason matches no rule. That is a lesson about
  the software, not a gap to hide, so it is recorded with the reason it could
  not classify.
- ``built-not-planned`` and ``planned-not-built`` — planned against built, as
  the Task's last Model Worker attempt kept it in its ``evidence``: elements or
  relationships the Task added to the Architecture Model that its statement did
  not name, or that it named and did not add. A plan that was unrealistic, or a
  Task the Workers misread. Each is recorded with the Task, the model that
  answered the Planner who filed it and the model of the Model Worker.

One lesson is produced per ``(case, gate, signature)`` and never per attempt, so
a retry does not inflate the count. The detector is deterministic: the same
queue facts produce the same lessons, in the same order, twice.

**It decides nothing.** :func:`detect` returns records; it changes no verdict,
retry, Task state or draft status, and ``agentctl/carry.py`` does not import it.
A lesson becomes work only as a change the human writes up or a skill proposal
the human approves. It spends no tokens and runs only when the human asks
(``scripts/run_public_source.py lessons --pass <id>``), never automatically
during a run.
"""

from __future__ import annotations

from statistics import median

from . import debuglog, lessons, textscan

COMPONENT = "lesson.detector"

#: The rules' own gate names, for the rules that are not a gate the Scheduler
#: itself recorded: the ``gate`` rule keeps the named gate it read.
STALLED = "stalled"
GRADE = "grade"
COST = "cost"
UNKNOWN = "unknown"
BUILT_NOT_PLANNED = "built-not-planned"
PLANNED_NOT_BUILT = "planned-not-built"

#: The two lists of planned against built a lesson is drawn from, by the key an
#: attempt's ``evidence`` keeps them under, with the rule and its fixed reason:
#: the reason is the failure's shape, so the same shape on two cases is one
#: signature, and what was built or planned is its evidence.
PLANNED_RULES = (("built_not_planned", BUILT_NOT_PLANNED, "built but not planned"),
                 ("planned_not_built", PLANNED_NOT_BUILT, "planned but not built"))

#: What the evidence says of a model the queue did not record.
NO_MODEL = "unknown"

#: The Stage type the Scheduler gives the Model Worker's position; its attempt
#: names no Stage of the plan, so a lesson drawn from it names this one.
MODEL_STAGE = "architecture"

#: The stop reasons the ``stalled`` rule names, exactly. Every other
#: stop — ``deadline`` included — falls to ``unknown``, because the rule is fixed
#: and a wider reading would be a different rule.
STOP_REASONS = ("stalled", "max_turns")

#: The held-back verdicts the ``grade`` rule fires on. ``solved`` is not one.
GRADE_RULES = ("not-solved", "regressed")

#: How far above the pass's own median a case's tokens or wall time must be to
#: be a ``cost`` lesson. It is "a documented factor", so it is
#: documented here and nowhere else: twice the median.
COST_FACTOR = 2.0

#: The evidence excerpt is a short quoted fragment of the system's own recorded
#: fact — a gate reason, a stop reason, a JUnit count line — capped here. It is
#: data: nothing in this module parses it into an instruction.
EVIDENCE_CHARS = 300

#: What ``attempts.outcome`` means. A ``fail`` or an ``infra_error`` attempt is a
#: failure the pass observes; ``running`` has not ended and ``pass`` is green.
FAILURES = ("fail", "infra_error")
PASS = "pass"
RUNNING = "running"

#: The gate an attempt records when the human's stop kept it from running
#: (``agentctl.queue.STOP_GATE``). No Worker ran and the software did not fail:
#: such an attempt is no lesson under any rule.
HUMAN_STOP = "stopped"


class LessonDetectorRefused(RuntimeError):
    """The detector was asked something it cannot answer."""


def detect(conn, pass_id) -> list[dict]:
    """This pass's lessons, computed from the Queue's own facts and nothing else.

    ``pass_id`` names the rows of ``pass_records`` to read — the case's slug
    unless the operator named one. Each returned dict carries
    ``case_slug``, ``task_id``, ``epoch``, ``stage``, ``gate``, ``reason``,
    ``signature`` and ``evidence``, one lesson per ``(case, gate, signature)``
    and never per attempt, ordered by ``(case, gate, signature)`` so the same
    facts produce the same order twice. Nothing is written and nothing is
    decided.
    """
    identifier = _named(pass_id)
    cases = _cases(conn, identifier)

    found: list[dict] = []
    for case_slug in sorted(cases):
        case = cases[case_slug]
        found.extend(_gate_lessons(case))
        found.extend(_stalled_lessons(case))
        found.extend(_grade_lessons(case))
        found.extend(_unknown_lessons(case))
        found.extend(_planned_lessons(case))
    found.extend(_cost_lessons(cases))

    unique = _one_per_key(found)
    result = sorted(unique, key=lambda lesson: (lesson["case_slug"], lesson["gate"],
                                                lesson["signature"]))
    debuglog.emit(COMPONENT, "lesson.detected", pass_id=identifier,
                  cases=len(cases), lessons=len(result),
                  signatures=[lesson["signature"] for lesson in result])
    return result


# --- the queue facts -----------------------------------------------------------


def _named(pass_id) -> str:
    """The pass the caller named, refused by name when it names none."""
    if isinstance(pass_id, str) and pass_id.strip():
        return pass_id.strip()
    raise LessonDetectorRefused("the detector names no pass to read")


def _cases(conn, pass_id: str) -> dict:
    """The pass's own rows, joined to ``tasks`` and ``attempts``.

    One entry per case, holding the pass records (the Task and the grade the
    pass computed) and every attempt of those Tasks. Ordered by case, Task and
    attempt id, so the representative a deduplicated lesson keeps is
    deterministic.
    """
    rows = conn.execute(
        "SELECT pr.case_slug, pr.task_id, pr.grade, pr.head_sha,"
        " a.id, a.epoch, a.attempt_no, a.outcome, a.reason, s.type,"
        " a.tests_total, a.tests_failed, a.tests_errors,"
        " a.tokens_in, a.tokens_out, a.duration_ms,"
        " a.model_id, a.evidence -> 'model' -> 'planned', " + PLANNER_MODEL +
        " FROM pass_records pr"
        " JOIN tasks t ON t.id = pr.task_id"
        " LEFT JOIN attempts a ON a.task_id = pr.task_id"
        " LEFT JOIN task_stages s ON s.id = a.stage_id"
        " WHERE pr.pass = %s"
        " ORDER BY pr.case_slug, pr.task_id, a.id",
        (pass_id,)).fetchall()

    cases: dict = {}
    for (case_slug, task_id, grade, head_sha, attempt_id, epoch, attempt_no,
         outcome, reason, stage, tests_total, tests_failed, tests_errors,
         tokens_in, tokens_out, duration_ms, model, planned, planner) in rows:
        case = cases.setdefault(case_slug, {"case_slug": case_slug,
                                            "records": {}, "attempts": []})
        case["records"].setdefault(task_id, {"task_id": task_id, "grade": grade,
                                             "head_sha": head_sha,
                                             "planner_model": planner})
        if attempt_id is not None:
            case["attempts"].append({
                "id": attempt_id, "task_id": task_id, "epoch": epoch,
                "attempt_no": attempt_no, "outcome": outcome,
                "reason": reason or "", "stage": stage,
                "tests_total": tests_total, "tests_failed": tests_failed,
                "tests_errors": tests_errors,
                "tokens_in": tokens_in, "tokens_out": tokens_out,
                "duration_ms": duration_ms,
                "model": model, "planned": planned,
            })
    return cases


#: The model that answered the Planner session which filed the Task: the last
#: one that session recorded before the Task was filed, or its last one at all.
#: ``NULL`` for a Task no Planner session filed.
PLANNER_MODEL = (
    "COALESCE("
    "(SELECT e.model_id FROM planner_events e"
    " WHERE e.session::text = t.planner_session AND e.model_id IS NOT NULL"
    " AND e.created_at <= t.created_at ORDER BY e.id DESC LIMIT 1),"
    " (SELECT e.model_id FROM planner_events e"
    " WHERE e.session::text = t.planner_session AND e.model_id IS NOT NULL"
    " ORDER BY e.id DESC LIMIT 1))")


# --- the rules -----------------------------------------------------------------


def _gate_lessons(case: dict) -> list[dict]:
    """``gate``: every failed attempt that named one of the seven gates."""
    found: list[dict] = []
    for attempt in case["attempts"]:
        if attempt["outcome"] != "fail":
            continue
        parsed = _reason(attempt["reason"])
        if parsed is None or parsed[0] not in lessons.LESSON_GATES:
            continue
        gate, detail = parsed
        found.append(_lesson(case, attempt, gate, detail or gate,
                             _excerpt(attempt["reason"])))
    return found


def _stalled_lessons(case: dict) -> list[dict]:
    """``stalled``: a stop reason of ``stalled`` or ``max_turns``, and no other."""
    found: list[dict] = []
    for attempt in case["attempts"]:
        if attempt["outcome"] not in FAILURES:
            continue
        stop = _stop_reason(attempt["reason"])
        if stop not in STOP_REASONS:
            continue
        found.append(_lesson(case, attempt, STALLED, stop,
                             _excerpt(attempt["reason"])))
    return found


def _grade_lessons(case: dict) -> list[dict]:
    """``grade``: a held-back verdict against gates the software itself passed.

    The Task's own gates were green when the newest finished attempt is a
    ``pass``. That is the same final verdict the Scheduler records and the pass
    reads back as the system's own opinion; a Task whose last attempt
    failed its own gate is not this lesson, whatever the held-back test said.
    """
    found: list[dict] = []
    for record in case["records"].values():
        grade = record["grade"]
        if grade not in GRADE_RULES:
            continue
        green = _last_green(case, record["task_id"])
        if green is None:
            continue
        reason = f"graded {grade} while the system's own gates were green"
        evidence = (f"graded {grade}; the system's own last attempt was green"
                    f" ({_counts(green)}); head {record['head_sha'] or 'unknown'}")
        found.append({
            "case_slug": case["case_slug"],
            "task_id": record["task_id"],
            "epoch": green["epoch"],
            "stage": green["stage"],
            "gate": GRADE,
            "reason": reason,
            "signature": lessons.signature(GRADE, reason),
            "evidence": _excerpt(evidence),
        })
    return found


def _unknown_lessons(case: dict) -> list[dict]:
    """``unknown``: a failure whose reason matches no other rule.

    A named gate's failure and a stalled or max-turns stop are the other four
    rules' business; everything else is recorded as it was read, because a
    reason the software cannot classify is itself a finding.
    """
    found: list[dict] = []
    for attempt in case["attempts"]:
        if attempt["outcome"] not in FAILURES or _stopped(attempt):
            continue
        reason = _reason_text(attempt)
        parsed = _reason(attempt["reason"])
        if parsed is not None and parsed[0] in lessons.LESSON_GATES:
            continue
        if _stop_reason(attempt["reason"]) in STOP_REASONS:
            continue
        found.append(_lesson(case, attempt, UNKNOWN, reason, _excerpt(reason)))
    return found


def _stopped(attempt: dict) -> bool:
    """Whether the human's stop kept this attempt from running."""
    parsed = _reason(attempt["reason"])
    return parsed is not None and parsed[0] == HUMAN_STOP


def _cost_lessons(cases: dict) -> list[dict]:
    """``cost``: a case above the pass's own median by :data:`COST_FACTOR`.

    The median is over the pass's own cases — its tokens and its wall time — so
    the comparison is against what this pass cost, never a constant this system
    invented. A case with nothing to compare against (a zero median) cannot
    exceed it.
    """
    totals = {slug: _totals(case) for slug, case in cases.items()}
    if not totals:
        return []  # a pass with no records has no median to exceed
    token_median = median([total[0] for total in totals.values()])
    wall_median = median([total[1] for total in totals.values()])

    found: list[dict] = []
    for slug in sorted(totals):
        tokens, wall = totals[slug]
        over_tokens = token_median > 0 and tokens > token_median * COST_FACTOR
        over_wall = wall_median > 0 and wall > wall_median * COST_FACTOR
        if not (over_tokens or over_wall):
            continue
        reason = _cost_reason(over_tokens, over_wall)
        evidence = (f"tokens {tokens} against the pass's median {token_median:g};"
                    f" wall {wall / 1000.0:.1f}s against the pass's median"
                    f" {wall_median / 1000.0:.1f}s")
        found.append({
            "case_slug": slug,
            "task_id": _first_task(cases[slug]),
            "epoch": None,
            "stage": None,
            "gate": COST,
            "reason": reason,
            "signature": lessons.signature(COST, reason),
            "evidence": _excerpt(evidence),
        })
    return found


def _planned_lessons(case: dict) -> list[dict]:
    """``built-not-planned`` and ``planned-not-built``: planned against built,
    read from the Task's last attempt that kept it — a Model Worker's, which
    holds no Stage. An attempt that kept no lists is no Model Worker's and
    teaches nothing here; a list that is empty is no lesson."""
    found: list[dict] = []
    for record in case["records"].values():
        kept = [attempt for attempt in case["attempts"]
                if attempt["task_id"] == record["task_id"]
                and isinstance(attempt.get("planned"), dict)]
        if not kept:
            continue
        last = max(kept, key=lambda attempt: attempt["id"])
        for key, gate, reason in PLANNED_RULES:
            listed = last["planned"].get(key) or {}
            # The names come from the model a Worker wrote: scanned, and each
            # one code span on one line.
            named = "; ".join(
                f"{kind} " + ", ".join(f"`{_scanned(item)}`"
                                       for item in listed.get(kind) or ())
                for kind in ("elements", "relationships") if listed.get(kind))
            if not named:
                continue
            evidence = (f"Task {record['task_id']}; the Planner's model"
                        f" {record.get('planner_model') or NO_MODEL}; the Worker's"
                        f" model {last.get('model') or NO_MODEL}; {reason}: {named}")
            found.append({
                "case_slug": case["case_slug"],
                "task_id": record["task_id"],
                "epoch": last["epoch"],
                "stage": last["stage"] or MODEL_STAGE,
                "gate": gate,
                "reason": reason,
                "signature": lessons.signature(gate, reason),
                "evidence": _excerpt(evidence),
            })
    return found


# --- the lesson's shape --------------------------------------------------------


def _lesson(case: dict, attempt: dict, gate: str, reason: str,
            evidence: str) -> dict:
    """One lesson drawn from one attempt. The signature is the failure's identity."""
    return {
        "case_slug": case["case_slug"],
        "task_id": attempt["task_id"],
        "epoch": attempt["epoch"],
        "stage": attempt["stage"],
        "gate": gate,
        "reason": reason,
        "signature": lessons.signature(gate, reason),
        "evidence": evidence,
    }


def _one_per_key(found: list[dict]) -> list[dict]:
    """Keep the first lesson per ``(case, gate, signature)``, in the order read.

    A retry that fails the same way is one lesson, not two: the count is about
    the software's weaknesses, not about how often it was made to try.
    """
    unique: dict = {}
    for lesson in found:
        key = (lesson["case_slug"], lesson["gate"], lesson["signature"])
        unique.setdefault(key, lesson)
    return list(unique.values())


def _last_green(case: dict, task_id: int):
    """The newest finished attempt of this Task, when it passed its own gate."""
    finished = [attempt for attempt in case["attempts"]
                if attempt["task_id"] == task_id and attempt["outcome"] != RUNNING]
    if not finished:
        return None
    newest = max(finished, key=lambda attempt: attempt["id"])
    return newest if newest["outcome"] == PASS else None


def _totals(case: dict) -> tuple:
    """One case's own tokens and wall time, summed over its attempts."""
    tokens = sum((attempt["tokens_in"] or 0) + (attempt["tokens_out"] or 0)
                 for attempt in case["attempts"])
    wall = sum(attempt["duration_ms"] or 0 for attempt in case["attempts"])
    return tokens, wall


def _first_task(case: dict):
    """The case's own first Task, for a lesson that is about the case."""
    return min(case["records"]) if case["records"] else None


def _cost_reason(over_tokens: bool, over_wall: bool) -> str:
    if over_tokens and over_wall:
        return "tokens and wall time above the pass's own median"
    if over_tokens:
        return "tokens above the pass's own median"
    return "wall time above the pass's own median"


# --- small helpers -------------------------------------------------------------


def _reason(reason: str):
    """``"<gate>: <detail>"`` as ``(gate, detail)``, or None when it has none.

    The split is on the first ``": "`` only: a gate's own detail may contain
    colons of its own (the builder writes the reason), exactly as the skill detector reads
    the same column.
    """
    if not reason:
        return None
    gate, separator, detail = reason.partition(": ")
    if not separator:
        return None
    return gate.strip(), detail.strip()


def _stop_reason(reason: str) -> str:
    """The stop reason an attempt's own reason records, or ``""``.

    A Worker that stopped before it finished is recorded with the loop's stop
    reason as the detail of its gate — ``stalled: stalled``, ``budget:
    max_turns`` — so the detail is the stop reason. A stall's kind stands after
    it in brackets (``stalled: stalled (re-read)``) and is not part of it: every
    kind of stall is the one ``stalled`` lesson, and the reason that names the
    kind is the lesson's evidence.
    """
    parsed = _reason(reason)
    return parsed[1].split(" (", 1)[0] if parsed is not None else ""


def _reason_text(attempt: dict) -> str:
    """The reason a lesson records: the system's own words, never empty.

    A failure whose reason the queue does not carry is still a fact — it is the
    ``unknown`` rule's whole point — and the store refuses an empty reason, so
    the absence is named rather than hidden.
    """
    text = (attempt["reason"] or "").strip()
    if text:
        return text
    return f"attempt {attempt['id']} failed and recorded no reason"


def _counts(attempt: dict) -> str:
    """The attempt's own JUnit count line, or the absence of one."""
    if attempt["tests_total"] is None:
        return "no JUnit counts recorded"
    return (f"{attempt['tests_total']} tests/{attempt['tests_failed'] or 0}"
            f" failures/{attempt['tests_errors'] or 0} errors")


def _scanned(name) -> str:
    """One name a model wrote, its invisible characters removed, on one line."""
    return " ".join(textscan.scan(str(name))[0].split()).replace("`", "'")


def _excerpt(text: str, *, limit: int = EVIDENCE_CHARS) -> str:
    """A short quoted fragment of the system's own fact, capped and unparsed."""
    return (text or "").strip()[:limit]
