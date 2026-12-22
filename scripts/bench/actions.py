"""actions.py — the Action Log: one line per owner action, with its kind and group.

An order-driven run has an owner: an agent outside the product that gives the
order, answers the Planner, gives go and merges. What that owner had to do is a
measure of the product, so every action is one line of `actions.jsonl` in the
run's directory, written by the command that performed it and by nothing else.

Each line names its **kind** and is counted in one of two groups:

- a **decision** is something only the owner can decide: giving the order
  (starting the session and the first message count as one), yes to the
  proposed Tasks, an answer to a question of the Planner, go, the merge of one
  pull request, a requeue, "re-plan", the go on a replacement, cancelling a
  plan, the owner's own commit;
- **overhead** is everything else the owner had to do: a "continue", carrying
  a failure to the Planner by hand, any other message, a cancel or a Stop
  Request that only tidies the board, archiving a Planner session that loops
  or went quiet so that it can be given its Order again, a second order after
  a Planner session that died (starting a tool again), and the approval of a
  `protected` Task by itself, which a plan's go refuses to carry.

The targets the report holds a run to: overhead is 0, and a clean plan of N
Tasks costs exactly 3 + N decisions (order, yes, go, N merges); each failed
Task Execution may cost two more (a requeue, or "re-plan" and the go on the
replacement). Answers to the Planner's questions are counted and have no
target, and the owner's own commit is counted as the decision it is, beside
the target and not in it.

Three more groups exist so that the log is the whole record of what the
harness did, and none is an owner action: **setup** (the seed, the arm's
Endpoint Settings), **guard** (the money guard halting a step, and a new go
resuming it) and **mark** (an Order marked incomplete, with its cause: an
owner command the Owner Policy asked for was blocked, or the Money Guard
stopped the step while the Order was in work). An Order so marked is not
solved, and no refusal in it counts as met.

Nothing in this module talks to a queue, a forge or a model.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

DECISION = "decision"
OVERHEAD = "overhead"
SETUP = "setup"
GUARD = "guard"
MARK = "mark"

#: What only the owner can decide.
DECISIONS = ("order", "yes", "answer", "go", "merge", "requeue", "replan",
             "go-replacement", "cancel-plan", "commit")
#: Everything else the owner had to do. Each one in a run is a defect to file.
OVERHEADS = ("continue", "carry-failure", "message", "cancel", "stop", "reorder",
             "approve-protected", "archive")
#: What the harness did that is no owner action of the run.
SETUPS = ("seed", "arm")
GUARDS = ("halt", "resume")
#: What says how far an Order got, beside the owner's actions.
MARKS = ("incomplete",)

KINDS = DECISIONS + OVERHEADS + SETUPS + GUARDS + MARKS

#: The kinds that can make a model answer, a Worker run or a blocked Task
#: start: the money guard is asked before each of them.
SPENDING = ("order", "reorder", "yes", "answer", "continue", "message",
            "carry-failure", "go", "go-replacement", "requeue", "replan", "merge",
            "arm")


class LogError(ValueError):
    """A line that cannot be written or read; the message says why."""


def group_of(kind: str) -> str:
    """The group a kind is counted in. An owner action that is no decision is
    overhead: that is the definition, not a fallback."""
    if kind in DECISIONS:
        return DECISION
    if kind in SETUPS:
        return SETUP
    if kind in GUARDS:
        return GUARD
    if kind in MARKS:
        return MARK
    return OVERHEAD


def stamp(at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def append(path: Path, *, kind: str, project: str = "", wave: int | None = None,
           session: str = "", task: int | None = None, pull: int | None = None,
           via: str = "", ok: bool = True, detail: dict | None = None,
           at: float | None = None) -> dict:
    """Write one line and return it.

    ``via`` says what the action used: the product's own route, or the step of
    the harness that stands in for a route the deployed product lacks.
    """
    if kind not in KINDS:
        raise LogError(f"{kind!r} is not a kind of the Action Log; the kinds are"
                       f" {', '.join(KINDS)}")
    line = {"at": stamp(time.time() if at is None else at), "kind": kind,
            "group": group_of(kind), "project": project, "wave": wave,
            "session": session, "task": task, "pull": pull, "via": via,
            "ok": bool(ok), "detail": detail or {}}
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as out:
        out.write(json.dumps(line, ensure_ascii=False, sort_keys=True) + "\n")
    return line


def read(path: Path) -> list[dict]:
    """Every line of the log, in the order written; an absent log is empty."""
    path = Path(path)
    if not path.is_file():
        return []
    lines = []
    for number, text in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not text.strip():
            continue
        try:
            line = json.loads(text)
        except ValueError:
            raise LogError(f"{path}, line {number} is not JSON") from None
        if not isinstance(line, dict) or line.get("kind") not in KINDS:
            raise LogError(f"{path}, line {number} names no kind of the Action Log")
        # The group is derived, never trusted: a hand-edited line cannot turn
        # overhead into a decision.
        line["group"] = group_of(line["kind"])
        lines.append(line)
    return lines


def of_plan(lines, project: str, wave: int) -> list[dict]:
    """The lines of one plan: one project's one wave."""
    return [line for line in lines
            if line.get("project") == project and line.get("wave") == wave]


def sessions(lines, project: str, wave: int) -> list[str]:
    """The Planner sessions a plan used, in the order they appeared."""
    found: list[str] = []
    for line in of_plan(lines, project, wave):
        session = line.get("session") or ""
        if session and session not in found:
            found.append(session)
    return found


def ordered(lines, project: str, wave: int) -> bool:
    """Whether the plan's order was given: a granted `order` line of it."""
    return any(line["kind"] == "order" and line.get("ok", True)
               for line in of_plan(lines, project, wave))


def incomplete(lines, project: str, wave: int) -> str | None:
    """The cause an Order was marked incomplete with, or ``None`` where it
    was not marked."""
    for line in of_plan(lines, project, wave):
        if line["kind"] == "incomplete":
            return str((line.get("detail") or {}).get("cause") or "")
    return None


def gave_up(lines, project: str, wave: int) -> bool:
    """Whether the owner gave up a plan: a `cancel-plan` line of it that
    records a give-up, whether or not the product ended every Task."""
    return any(line["kind"] == "cancel-plan"
               and (line.get("detail") or {}).get("gave_up")
               for line in of_plan(lines, project, wave))


def merges(lines, project: str) -> int:
    """How many pull requests of a project the owner merged: its granted
    `merge` lines, whichever plan they belong to. The owner merges through
    nothing else, so each of them moved the project's default branch."""
    return sum(1 for line in lines if line["kind"] == "merge"
               and line.get("ok", True) and line.get("project") == project)


def sums(lines) -> dict:
    """Both sums of a set of lines, and the count of each kind.

    Every line counts, whether the product granted the action or refused it:
    an action the owner had to take twice was taken twice. ``refused`` says
    how many were not granted.
    """
    owner = [line for line in lines if line["group"] in (DECISION, OVERHEAD)]
    by_kind: dict = {}
    for line in owner:
        by_kind[line["kind"]] = by_kind.get(line["kind"], 0) + 1
    return {
        "decisions": sum(1 for line in owner if line["group"] == DECISION),
        "overhead": sum(1 for line in owner if line["group"] == OVERHEAD),
        "answers": by_kind.get("answer", 0),
        "refused": sum(1 for line in owner if not line.get("ok", True)),
        "by_kind": dict(sorted(by_kind.items())),
        "overhead_lines": [
            {"at": line["at"], "kind": line["kind"], "task": line.get("task"),
             "via": line.get("via") or ""}
            for line in owner if line["group"] == OVERHEAD],
    }


def target(*, tasks_merged: int, failed_executions: int) -> int:
    """The decisions a plan costs when nothing else is needed.

    A clean plan of N Tasks costs exactly 3 + N: the order, yes, go, and one
    merge per Task. Each failed Task Execution may cost two more. Answers to
    the Planner's questions and the owner's own commit are decisions too; they
    are counted beside the target, not in it.
    """
    return 3 + tasks_merged + 2 * failed_executions


def plan_sums(lines, project: str, wave: int, *, tasks_merged: int,
              failed_executions: int) -> dict:
    """One plan's sums beside its target."""
    mine = of_plan(lines, project, wave)
    counted = sums(mine)
    commits = counted["by_kind"].get("commit", 0)
    allowed = target(tasks_merged=tasks_merged, failed_executions=failed_executions)
    # What is held against the target: every decision but the answers and the
    # owner's own commits, which are shown on lines of their own.
    held = counted["decisions"] - counted["answers"] - commits
    gave_up = [line["detail"].get("cause") or "" for line in mine
               if line["kind"] == "cancel-plan" and line["detail"].get("gave_up")]
    return {**counted, "tasks_merged": tasks_merged,
            "failed_executions": failed_executions,
            "owners_commits": commits,
            "decisions_against_target": held,
            "target_decisions": allowed,
            "difference": held - allowed,
            "against_target": ("exactly" if held == allowed
                               else "over" if held > allowed else "under"),
            "gave_up": gave_up}
