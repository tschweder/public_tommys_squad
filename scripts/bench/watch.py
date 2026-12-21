"""watch.py — the watcher: it says when something waits for the owner.

The owner of an order-driven run acts only where a decision is needed, and
most of a run is waiting. The watcher does that waiting for one plan. It
reads the queue and the Planner's session and returns as soon as something
waits for the owner, naming each thing in one line:

- the Planner asked a question, or its turn ended and nobody answered — and
  how it ended: an answer, one cut off at the output limit, an error, a
  limit, a stop, or the step limit reached after refused calls of one tool
  again and again;
- the Planner's turn has produced no event for a stated time, no end of it is
  recorded and no Task of the plan is claimed or building: it may be dead;
- drafts wait for the go (never while the Planner's turn is still running;
  always when no turn was ever asked of the session, as for the pre-written
  Task the harness files itself);
- a pull request waits for its merge, its blockers merged before it — not one
  the owner has merged through the harness, which the Action Log knows, while
  the product settles its Task from `reviewing` to `done`;
- a Task failed or needs a rebase (one the owner already handed to the
  Planner is not named again);
- a Task waits on a blocker that is cancelled or failed and will never start;
- every Task of the plan is done or cancelled;
- the money guard stopped the step;
- a provider answered that the account has no money left — in a Task's last
  attempt, in the error that ended the Planner's turn, or in the guard's own
  reading — and the step is to be halted (:func:`account_empty`);
- or the time given to the watcher is up.

When it starts, after every Task that reached an end — a pull request, a
failure, a merge, a cancel — and every ``read_every`` seconds while it waits,
it has the money guard read the providers' figures, which is where "the sum
is checked after every Task" happens. The reading at the start covers a Task
that ended while nobody watched; the reading on the interval covers a figure
that rises while a Task runs for many minutes, since a provider posts its
figure in lumps.

Watching is no owner action and writes no line to the Action Log.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Callable

from scripts.bench import money

#: A Task that left the builder's hands, one way or the other.
ENDED = ("reviewing", "needs_rebase", "failed", "done", "cancelled")
#: The notice with which TPH carries a turn on; it does not end the turn.
_CONTINUED = "the deadline ended this turn in the middle of its tool work"

#: What the owner sends that starts a Planner turn.
TURN_STARTS = ("user", "attachment", "answer")
#: The tool whose delivered result ends a turn with its message.
REPLY = "reply"
#: The causes of the notices that do not end a turn: the one nudge after a
#: plain reply, and the request sent once more after an unreadable reply.
_NOT_ENDING_CAUSES = ("no_tool_call", "retried")
#: The notice after a context refusal that TPH answered by compacting.
_COMPACTED = "the endpoint refused this request for context"
#: The notice after an answer cut off at the output limit: the turn ended with
#: the answer it follows.
_CUT_OFF = "the answer was cut off at the output limit"
_STEPS = re.compile(r"\d+ steps ended this turn")
#: How the Planner's harness says a tool refused a call (`agentctl/tph/loop.py`).
_REFUSED = ("error:", "refused:")
#: How often one refused call must come back in a turn that ran into its step
#: limit before the turn is said to have looped on it.
LOOP_TIMES = 3
#: How long a Planner turn may produce no event, with nothing else of the plan
#: running, before the watcher names it: twice the model client's default
#: request timeout of 300 s, so one slow request alone does not trip it.
QUIET_SECONDS = 600.0
#: How often the watcher has the money guard read the figures while it waits,
#: besides at its start and after every Task that ended.
READ_EVERY = 60.0
#: A running Task: something of the plan that is not the Planner is at work.
RUNNING = ("claimed", "building")

#: How a turn ended, in the words the watcher says it with.
HOW = {"answered": "the Planner answered",
       "cut_off": "the Planner's answer was cut off at the output limit",
       "error": "the turn ended in an error",
       "max_steps": "the turn ended at its step limit",
       "deadline": "the turn ended at its time limit",
       "stopped": "the turn was stopped"}


def _notice_end(payload: dict):
    """How a notice ends the turn — ``max_steps``, ``deadline``, ``stopped`` —
    or ``None`` for one that does not. These notices carry no ``cause``, so
    their text is matched, the continuation's in full before the deadline's."""
    if payload.get("cause") in _NOT_ENDING_CAUSES:
        return None
    text = str(payload.get("content") or "")
    if text.startswith(_CONTINUED) or text.startswith(_COMPACTED):
        return None
    if _STEPS.match(text):
        return "max_steps"
    if text.startswith("the deadline ended this turn"):
        return "deadline"
    if text.startswith("the human stopped this turn"):
        return "stopped"
    return None

TASKS = (
    "SELECT t.id, t.title, t.state, t.pr_number, t.failure_reason,"
    " (SELECT count(*) FROM task_dependencies d JOIN tasks b ON b.id = d.blocker_id"
    "   WHERE d.blocked_id = t.id AND b.state <> 'done'),"
    " (SELECT count(*) FROM task_dependencies d JOIN tasks b ON b.id = d.blocker_id"
    "   WHERE d.blocked_id = t.id AND b.state IN ('cancelled', 'failed')),"
    " t.spec_version IS NOT NULL,"
    # The Task's last finished attempt: where a provider's answer is written.
    " last.reason, extract(epoch FROM last.finished_at)"
    " FROM tasks t LEFT JOIN LATERAL (SELECT a.reason, a.finished_at FROM attempts a"
    "   WHERE a.task_id = t.id AND a.finished_at IS NOT NULL"
    "   ORDER BY a.id DESC LIMIT 1) last ON true"
    " WHERE t.planner_session = ANY(%s) ORDER BY t.id")


def tasks_of(conn, sessions) -> list[dict]:
    """The plan's Tasks as the watcher needs them, from the queue.

    ``last_reason`` and ``last_at`` are the reason and the end, in seconds
    since the epoch, of each Task's last finished attempt ("" and None when
    none has finished).
    """
    if not sessions:
        return []
    rows = conn.execute(TASKS, (list(sessions),)).fetchall()
    conn.commit()
    return [{"id": row[0], "title": row[1], "state": row[2], "pr_number": row[3],
             "failure_reason": row[4] or "", "blockers_open": row[5],
             "blockers_dead": row[6], "approved": bool(row[7]),
             "last_reason": row[8] or "",
             "last_at": None if row[9] is None else float(row[9])} for row in rows]


def turn_state(events) -> dict:
    """Whether the Planner's turn has ended, from its session's events.

    The turn is what follows the owner's last message, answer or attachment
    (or the whole list, when it holds none). It has ended, in this order of
    reading:

    - ``answered`` by ``reply``: its result says ``delivered``, and the answer
      is the call's ``message``; calls answered "not run" may follow. When the
      events begin after the call, the turn has ended all the same and
      ``answer_outside`` says the answer is before them;
    - ``question``: a question event, whose ``id`` the answer must name;
    - ``answered`` by a plain reply: an assistant event that no tool call and
      no notice with the cause ``no_tool_call`` follows — the second plain
      reply of a turn, the last one a step could follow, or one cut off at the
      output limit; its ``content`` is the answer;
    - ``error``: any error event;
    - ``max_steps``, ``deadline``, ``stopped``: the notice that says so.

    A notice with the cause ``no_tool_call`` or ``retried``, the deadline's
    continuation, the compaction after a context refusal and a compaction
    event do not end it. ``replied`` says whether the owner has answered the
    turn's end; the reader that knows the Action Log may correct it, because a
    go or a merge answers the Planner too.

    ``idle`` says that the session holds no event at all: no turn was ever
    asked of it, as for the session that holds a pre-written Task.
    ``repeated`` names the refused call a turn that ended at its step limit
    kept making (:func:`repeated_refusal`), or is ``None``.
    """
    if not events:
        return {"ended": False, "question": None, "last_seq": 0, "replied": True,
                "how": None, "answer": None, "answer_outside": False, "idle": True,
                "repeated": None}
    start = 0
    for index, event in enumerate(events):
        if event.get("kind") in TURN_STARTS:
            start = index + 1
    ended, how, answer, question, outside = False, None, None, None, False
    plain, cut = None, False
    replies: dict = {}
    for event in events[start:]:
        if ended:
            break
        kind, payload = event.get("kind"), event.get("payload") or {}
        if kind == "tool_call":
            plain = None
            if payload.get("name") == REPLY:
                arguments = payload.get("arguments") or {}
                replies[payload.get("id")] = (arguments.get("message")
                                              if isinstance(arguments, dict) else None)
        elif kind == "tool_result":
            if payload.get("delivered"):
                # A delivered result is only ever a `reply`'s. Its call may lie
                # before the events read (`--after`): the turn has ended all
                # the same, and the answer is said to be outside them.
                ended, how = True, "answered"
                outside = payload.get("id") not in replies
                answer = replies.get(payload.get("id"))
        elif kind == "question":
            ended, how, question = True, "question", payload.get("id")
        elif kind == "assistant":
            plain = payload.get("content")
        elif kind == "error":
            ended, how = True, "error"
            answer = payload.get("content")
        elif kind == "notice":
            if payload.get("cause") == "no_tool_call":
                plain = None
            elif plain is not None and str(payload.get("content") or "").startswith(
                    _CUT_OFF):
                cut = True
            else:
                how = _notice_end(payload)
                ended = how is not None
    if not ended and plain is not None:
        ended, how, answer = True, "cut_off" if cut else "answered", plain
    return {"ended": ended, "question": question,
            "last_seq": events[-1].get("seq") or 0, "replied": not ended,
            "how": how if ended else None, "answer": answer if ended else None,
            "answer_outside": ended and outside, "idle": False,
            "repeated": (repeated_refusal(events[start:])
                         if ended and how == "max_steps" else None)}


def repeated_refusal(events) -> dict | None:
    """The refused call a turn kept making, or ``None``.

    A call is refused when its result begins as the Planner's harness writes
    a refusal (``error:`` or ``refused:``). Refusals are counted by tool,
    whatever their words: a turn whose refused calls hold :data:`LOOP_TIMES`
    or more of one tool has looped on it. ``{"tool", "times", "wordings",
    "refusal", "tied"}``: the tool refused most often — of two or more refused
    as often, the one refused last, the others under ``tied`` — how many
    times and in how many wordings, and its last refusal word for word, so
    that the owner can quote it.
    """
    names: dict = {}
    found: dict = {}
    for order, event in enumerate(events):
        kind, payload = event.get("kind"), event.get("payload") or {}
        if kind == "tool_call":
            names[payload.get("id")] = str(payload.get("name") or "")
        elif kind == "tool_result":
            content = str(payload.get("content") or "")
            if content.startswith(_REFUSED):
                tool = names.get(payload.get("id"), "")
                entry = found.setdefault(tool, {"times": 0, "wordings": set()})
                entry["times"] += 1
                entry["wordings"].add(content)
                entry["refusal"], entry["last"] = content, order
    if not found:
        return None
    most = max(entry["times"] for entry in found.values())
    if most < LOOP_TIMES:
        return None
    tied = sorted((tool for tool, entry in found.items() if entry["times"] == most),
                  key=lambda tool: -found[tool]["last"])
    chosen = found[tied[0]]
    return {"tool": tied[0], "times": most, "wordings": len(chosen["wordings"]),
            "refusal": chosen["refusal"], "tied": tied[1:]}


def ended_words(turn: dict) -> str:
    """How the turn ended, as one clause for the owner to read.

    An error's text is shortened to one line of at most 400 characters; the
    refusal a looping turn kept getting is given whole, word for word.
    """
    how = turn.get("how")
    words = HOW.get(how, "the Planner's turn has ended")
    if how == "error" and turn.get("answer"):
        words += f": {_short(turn['answer'])}"
    repeated = turn.get("repeated")
    if how == "max_steps" and repeated:
        words += (f" after {loop_words(repeated)} — the Owner Policy says what"
                  f" the owner does now")
    return words


def loop_words(repeated: dict) -> str:
    """The refused call a turn kept making, with its last refusal whole."""
    tools = f"`{repeated['tool']}`" + "".join(
        f", and `{tool}` as often" for tool in repeated.get("tied") or [])
    wordings = repeated.get("wordings") or 1
    quoted = (f" in {wordings} wordings; the last: {repeated['refusal']}"
              if wordings > 1 else f": {repeated['refusal']}")
    return f"repeating one refused call {repeated['times']} times ({tools}){quoted}"


def _short(text, most: int = 400) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= most else text[:most - 1] + "…"


def waiting(tasks, turn: dict) -> list[dict]:
    """Everything that waits for the owner, one entry each."""
    found: list[dict] = []
    if turn.get("ended") and not turn.get("replied"):
        if turn.get("question"):
            found.append({"what": "answer",
                          "say": f"the Planner asked a question ({turn['question']}):"
                                 f" answer it"})
        elif turn.get("how") is None:
            found.append({"what": "reply",
                          "say": f"the Planner's turn has ended (session event"
                                 f" {turn.get('last_seq')}): read it and answer"})
        else:
            item = {"what": "reply", "how": turn["how"],
                    "say": f"the Planner's turn has ended (session event"
                           f" {turn.get('last_seq')}): {ended_words(turn)}; read it"
                           f" and answer"}
            if turn.get("repeated"):
                item["repeated"] = dict(turn["repeated"])
            found.append(item)
    for task in tasks:
        state, name = task["state"], f"Task {task['id']} ({task['title']})"
        if (state == "reviewing" and task.get("pr_number") and not task["blockers_open"]
                and not task.get("merged")):
            found.append({"what": "merge", "task": task["id"],
                          "pull": task["pr_number"],
                          "say": f"{name}: pull request #{task['pr_number']} waits"
                                 f" for its merge"})
        elif state in ("failed", "needs_rebase") and not task.get("handed_over"):
            reason = task.get("failure_reason") or state
            found.append({"what": "failed", "task": task["id"],
                          "say": f"{name} is {state}: {reason}"})
        elif state == "parked" and not task["approved"] and (
                turn.get("ended") or turn.get("idle")):
            found.append({"what": "go", "task": task["id"],
                          "say": f"{name} is a draft that waits for the go"})
        elif state in ("parked", "queued") and task["blockers_dead"]:
            found.append({"what": "stalled", "task": task["id"],
                          "say": f"{name} waits on a blocker that is cancelled or"
                                 f" failed: it never starts by itself"})
    if tasks and not found and all(task["state"] in ("done", "cancelled")
                                   for task in tasks):
        found.append({"what": "complete",
                      "say": "every Task of the plan is done or cancelled"})
    return found


def account_empty(tasks, turn: dict, *, since: float | None = None) -> list[dict]:
    """A provider's answer that the account has no money left, where the plan
    met it: one entry, or none.

    It is read where the product writes an endpoint's answer: the last finished
    attempt of each Task — of one still building, whose next attempt could not
    succeed either, as of one that failed — and the error that ended the
    Planner's turn. An answer written before ``since`` (when the step was
    opened or last resumed) halts nothing again: the step was halted for it
    already, or it belongs to an earlier step. The entry says where it was met
    and what the provider said, and asks for the Money Guard's halt.
    """
    def fresh(at) -> bool:
        return since is None or at is None or at >= since

    for task in tasks:
        said = money.empty_account(task.get("last_reason"))
        if said and fresh(task.get("last_at")):
            return [_halt(f"the last attempt of Task {task['id']} ({task['title']})",
                          said)]
    if turn.get("how") == "error" and fresh(turn.get("last_at")):
        said = money.empty_account(turn.get("answer"))
        if said:
            return [_halt(f"the error that ended the Planner's turn, session event"
                          f" {turn.get('last_seq')}", said)]
    return []


def _halt(where: str, said: str) -> dict:
    return {"what": "guard", "halt": True, "cause": money.EMPTY_CAUSE,
            "say": money.empty_reason(where, said)}


@dataclass
class Deps:
    """``read()`` answers ``(tasks, turn)`` for the plan; ``check(when, …)``
    is the money guard's reading."""

    read: Callable[[], tuple]
    check: Callable[..., dict]
    clock: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    say: Callable[[str], None] = field(default=lambda text: print(text, flush=True))


def silent(tasks, turn: dict, *, quiet: float, since: float, now: float) -> list:
    """The Planner's turn, when it has been silent too long: one entry or none.

    A turn that has begun and not ended, whose last event lies ``quiet``
    seconds or more back — by the event's own time (``last_at``), or else by
    ``since``, when the watcher first saw it — while no Task of the plan runs.
    """
    if turn.get("ended") or turn.get("idle") or any(
            task["state"] in RUNNING for task in tasks):
        return []
    last = turn.get("last_at")
    gone = now - (since if last is None else last)
    if gone < quiet:
        return []
    return [{"what": "silent", "how": "silent",
             "say": f"the Planner's turn has produced no event for {gone:.0f} s (the"
                    f" last is session event {turn.get('last_seq')}), no end of it is"
                    f" recorded, and no Task of the plan is claimed or building. It"
                    f" may still be waiting on a slow endpoint or a retry, which"
                    f" write no event: read it with `events`; if it is dead,"
                    f" `archive` ends it, and `reorder` gives the Order again"}]


def watch(deps: Deps, *, project: str, wave: int, max_seconds: float,
          poll: float = 20.0, quiet: float = QUIET_SECONDS,
          read_every: float = READ_EVERY,
          answers_since: float | None = None) -> list[dict]:
    """Wait until something waits for the owner; what waits.

    A reply of the Planner is believed only when the session has not moved for
    one poll: the events of a tool call land a moment after the reply that
    makes them. A turn that has produced no event for ``quiet`` seconds while
    nothing else of the plan runs is named too (:func:`silent`). A provider's
    answer that the account has no money left, written at or after
    ``answers_since``, comes before everything else that waits
    (:func:`account_empty`).
    """
    deadline = deps.clock() + max_seconds
    states: dict | None = None
    seen_line, last_seq = None, None
    since = deps.clock()
    last_reading = None
    while True:
        tasks, turn = deps.read()
        line = " ".join(f"{task['id']}:{task['state']}" for task in tasks)
        if line != seen_line:
            deps.say(time.strftime("%H:%M:%S", time.gmtime(deps.clock()))
                     + " " + (line or "no Task yet"))
            seen_line = line
        now = {task["id"]: task["state"] for task in tasks}
        readings = [("watch-start", None)] if states is None else [
            ("after-task", task_id) for task_id, state in now.items()
            if state in ENDED and states.get(task_id) != state]
        if not readings and deps.clock() - last_reading >= read_every:
            readings = [("interval", None)]
        if readings:
            last_reading = deps.clock()
        for when, task_id in readings:
            status = deps.check(when, project=project, wave=wave, task=task_id)
            if status.get("stopped") or status.get("empty"):
                return [{"what": "guard", "say": status.get("reason") or
                         "the Money Guard stopped the step"}]
        empty = account_empty(tasks, turn, since=answers_since)
        if empty:
            return empty
        states = now
        settled = dict(turn)
        if turn.get("ended") and not turn.get("question") and last_seq != turn.get(
                "last_seq"):
            settled["ended"] = False
        if last_seq != turn.get("last_seq"):
            since = deps.clock()
        last_seq = turn.get("last_seq")
        found = waiting(tasks, settled) or silent(
            tasks, turn, quiet=quiet, since=since, now=deps.clock())
        if found:
            return found
        if deps.clock() >= deadline:
            return [{"what": "time", "say": f"nothing waited for the owner within"
                                            f" {max_seconds:g} s"}]
        deps.sleep(poll)
