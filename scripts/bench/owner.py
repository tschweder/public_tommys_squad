"""owner.py — the owner's actions in an order-driven run, one command each.

The owner of a benchmark run is an agent outside the product. Each thing it
may do is one method here and one command of `scripts/bench/drive.py`, and
each writes exactly one line to the run's Action Log (actions.py) with its
kind and its group, so that what the owner had to do can be counted.

**An action uses what the deployed product offers, and says so.** The product
changes under the harness from one benchmark to the next. Where a version has
its own route for an action — one "go" for a plan, "re-plan" for a failed
Task, one action that cancels a plan — the action is that one request, and the
line's `via` begins with `product:`. Where it has none, a step of the harness
stands in and `via` begins with `harness:`:

- **go** approves every draft of the plan, naming each Specification's hash,
  and releases them, in one step. It is one decision either way.
- **re-plan** has no stand-in that is a decision: without the product's
  action the failure is carried to the Planner by hand, as a message, and that
  is logged as what it is — overhead, kind `carry-failure`.
- **cancelling a plan** cancels every parked, queued or failed Task of the
  plan and files a Stop Request for every running one. Tasks whose pull
  request waits for the owner are left and named.

**A plan is every session the run started for it.** After `archive` and
`reorder` the plan goes on in a new Planner session, and the Tasks the
earlier ones filed stay the plan's: `plan`, the membership check of `merge`,
`cancel-plan` and `give-up` read every session the Action Log names for the
project and Wave — the product's cancel of a plan is asked once per session,
an archived one included. `go` and the messages are the last session's.

The product's routes are looked for at the paths in :data:`ROUTES` — go and
cancelling a plan are the panel's own, re-plan a later version's; a run may
name other paths in its `run.json` under `routes`. A go on a plan that holds a
Replacement — a parked Task naming the Task it replaces — is logged as
`go-replacement`.

**A link of a chain is given only when the link before it has its grade**
(:func:`link_ready`): a link starts from what the link before it left, and that
state is graded, and its commit stored, before anything is built on it. The
text an order was given as is stored with the run.

**The merge** is one pull request per call, through `merge_step.merge_one`,
which calls the human's own merge tool behind its guard with the owner's
token. The token is read when a merge or a commit needs it and is never
stored.

**Reading a pull request** before its merge is `pull`: the pull request's
state, whether it is a draft, its body and the files it changes, read from the
forge with the owner's token. It only reads, so it is no action and writes no
line.

**What the Owner Policy forbids is not offered.** A second requeue of a Task
is refused, and so is a third re-plan of a Task's line — the Task and its
replacements, whatever gate each failed at. A link of a Chain whose first
link was given up is refused: the Chain ends there. There is no command here
that changes a project's setting, a limit, a profile, a skill or a proposal,
or that writes a test.

**An Order marked incomplete** (:func:`mark_incomplete`) is one line of the
Action Log in a group of its own, no owner action: the Owner Policy marks an
Order so when a command it asked of the owner was blocked, or when the Money
Guard stopped the step while the Order was in work. The report then shows the
Order as incomplete — not solved, and no refusal in it met.

Before anything else every action checks that the stored Owner Policy is the
one the run began with, and every action that can spend asks the money guard.

Everything outside this file is in :class:`Deps`, so a test drives an owner
with no panel, no forge and no queue.
"""
from __future__ import annotations

import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from scripts.bench import actions, merge_step, money, orders

#: Where the product offers an action of its own: the go for a plan and the
#: end of a plan are the panel's routes; re-plan is where a later version is
#: expected to offer it. A path the router does not know answers 404 "not
#: found", and the harness's own step is used instead.
ROUTES = {
    "go": "/api/planning/sessions/{session}/go",
    "cancel-plan": "/api/planning/sessions/{session}/cancel",
    "replan": "/api/tasks/{task}/replan",
}

#: The kinds a message to the Planner may be logged as.
MESSAGE_KINDS = ("yes", "continue", "message", "carry-failure")
#: What `continue` sends when the owner gives no text: the word the Planner's
#: harness itself tells the human to say for the next turn. Its line keeps the
#: kind `continue` and records that the text was this fixed one.
CONTINUE_TEXT = "continue"

#: What a forge writes into a repository it initialises; a repository holding
#: nothing else is empty.
_INITIAL_FILES = {"README.md", "LICENSE", ".gitignore"}

VIA_ORDER = "product: a Planner session and its first message"
VIA_REORDER = ("product: a new Planner session with the same Order, after the"
               " first one died")
VIA_ARCHIVE = "product: the panel's archive of a Planner session"
VIA_APPROVE = "product: the single approval of a `protected` Task"
VIA_TASK = "harness: a pre-written Task filed through the Planner's door"
VIA_MESSAGE = "product: a message to the Planner"
VIA_ANSWER = "product: the answer to the Planner's open question"
VIA_GO = "product: go"
VIA_GO_STEP = ("harness: approve and release in one step (the product has no"
               " single go)")
VIA_MERGE = "harness: merge.merge, one pull request, with the owner's token"
VIA_REPLAN = "product: re-plan"
VIA_CARRY = ("harness: the product has no re-plan; the failure was carried to"
             " the Planner by hand")
VIA_CANCEL_PLAN = "product: cancel-plan"
VIA_CANCEL_STEP = ("harness: every open Task of the plan cancelled or stopped"
                   " (the product has no action for a plan)")
VIA_TASK_ACTION = "product: the Task's own action"
VIA_COMMIT = "harness: the suite's change pushed to the default branch as the owner"
VIA_INCOMPLETE = "harness: the Order marked incomplete, with its cause"

#: How many times the Owner Policy lets a Task and its replacements be
#: re-planned, whatever gate each of them failed at.
REPLANS = 2


class Refused(RuntimeError):
    """The harness did not act; one sentence says why. Nothing was logged."""


@dataclass
class Deps:
    """Everything an owner's action touches outside this file.

    ``panel.call(method, path, body)`` answers ``(status, body)``.
    ``human()`` opens a connection with the human's database role, which the
    merge tool's guard reads with. ``forge(token)`` is a Forgejo client that
    acts as the owner; ``token()`` reads the owner's token at that moment.
    ``clone(root, place, branch=, token=)`` is a checkout of a project's
    repository as the owner. ``file_task(intent, session)`` files one parked
    Task through the Planner's door and answers its id. ``pull_task(slug,
    number)`` is the Task a pull request belongs to.
    """

    panel: Any
    human: Callable[[], Any]
    forge: Callable[[str], Any]
    token: Callable[[], str]
    clone: Callable[..., Any]
    file_task: Callable[[dict, str], int]
    pull_task: Callable[[str, int], Any]
    #: The name and the address the owner's own commits are authored with.
    identity: Callable[[], tuple] = field(
        default=lambda: ("the owner", "owner@bench.invalid"))
    merge: Callable[..., dict] = merge_step.merge_one
    default_branch: Callable[[dict], str] = field(default=lambda place: "main")
    clock: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    say: Callable[[str], None] = field(default=lambda text: print(text, flush=True))


def link_ready(run, project, number: int) -> None:
    """Refuse a link of a chain while the link before it has no grade.

    A grade made before a link's order was given is its start, kept apart, and
    does not count here: a chain is a project of a suite that counts Solved
    Orders — the loader refuses one elsewhere — and such a suite keeps the
    two grades apart. The grade has to be of what the link left: one made
    before the owner's last merge of the project is refused too, by the
    number of merges the grade names (a grade that names none is not held to
    it; one that names more than the Action Log holds is not of this log, and
    is refused in those words). A project that is no chain is not held to
    this: its waves are ordered as they always were.
    """
    if not getattr(project, "chain", False) or number <= 1:
        return
    if actions.gave_up(actions.read(run.actions), project.key, 1):
        raise Refused(
            f"link 1 of {project.key} was given up, so the Chain ends there: no"
            f" later link is given. A later link that was given up does not end"
            f" the Chain; the first one does")
    grade = run.graded(project.key, number - 1)
    again = f"`grade --project {project.key} --wave {number - 1}`"
    if grade is None:
        raise Refused(
            f"{project.key}, link {number} is given only when link {number - 1}"
            f" has its grade: run {again} first. A link starts from what the"
            f" link before it left, and that state is graded, and its commit"
            f" stored, before anything is built on it")
    # The grade says how many pull requests of the project the owner had
    # merged when it read the tree. One merged since is in what this link
    # would start from and not in what was graded.
    seen = (grade.get("graded") or {}).get("merges")
    if not isinstance(seen, int) or isinstance(seen, bool):
        return
    held = actions.merges(actions.read(run.actions), project.key)
    if held < seen:
        # `grade` counts from this log, so it never writes such a grade.
        raise Refused(
            f"{project.key}, link {number} is given only on what link"
            f" {number - 1} was graded on: the grade of link {number - 1} names"
            f" {seen} merged pull request{'' if seen == 1 else 's'} of"
            f" {project.key}, and the Action Log holds {held}, so the grade was"
            f" not made from this run's log as it stands. Run {again} again, and"
            f" then give this link")
    since = held - seen
    if since:
        raise Refused(
            f"{project.key}, link {number} is given only on what link"
            f" {number - 1} was graded on:"
            f" {since} pull request{'' if since == 1 else 's'} of {project.key}"
            f" {'was' if since == 1 else 'were'} merged after link {number - 1}"
            f" was graded. Run {again} again, after the last merge, and then give"
            f" this link")


def mark_incomplete(run, suite, project: str, wave: int, cause: str, *,
                    clock: Callable[[], float] = time.time) -> dict:
    """Mark one Order of the run incomplete, with its cause, once.

    The Owner Policy asks for it when a command it asked of the owner was
    blocked, and when the Money Guard stopped the step while the Order was in
    work. It is no owner action and spends nothing: the Money Guard is not
    asked, and it is no decision and no overhead. The Order stays as it is;
    the report shows it as incomplete, not solved, with no refusal in it met.
    """
    run.check_policy()
    suite.project(project).wave(wave)
    run.project(project)
    if not (cause or "").strip():
        raise Refused("an Order is marked incomplete with its cause: the command"
                      " that was blocked and why, or the Money Guard's stop")
    found = actions.incomplete(actions.read(run.actions), project, wave)
    if found is not None:
        raise Refused(f"{project}, wave {wave} was already marked incomplete:"
                      f" {found}")
    return actions.append(run.actions, kind="incomplete", project=project,
                          wave=wave, via=VIA_INCOMPLETE,
                          detail={"cause": cause.strip()}, at=clock())


def _files_of(tree: Path) -> dict:
    return {path.relative_to(tree).as_posix(): path.read_bytes()
            for path in sorted(Path(tree).rglob("*")) if path.is_file()}


def _absent(status: int, body: dict) -> bool:
    """Whether the panel's router knows no such route."""
    return status == 405 or (status == 404 and (body or {}).get("error") == "not found")


def _ok(status: int) -> bool:
    return 200 <= status < 300


def _error(status: int, body: dict) -> str:
    return str((body or {}).get("error") or f"HTTP {status}")


def _not_while_a_turn_runs(status: int, body: dict) -> None:
    """A message the Planner's harness did not take because its turn is still
    running was not sent: that is no owner action, and nothing is logged."""
    if status == 409 and "turn is already running" in _error(status, body):
        raise Refused("the Planner's turn is still running: nothing was sent;"
                      " wait for the watcher to say that it has ended")


class Owner:
    """The owner of one run."""

    def __init__(self, deps: Deps, run, suite, guard):
        self.deps, self.run, self.suite, self.guard = deps, run, suite, guard

    # --- what every action shares ---------------------------------------------------

    def _plan_of(self, project: str, wave: int):
        found = self.suite.project(project)
        return found, found.wave(wave), self.run.project(project)

    def _log(self) -> list[dict]:
        return actions.read(self.run.actions)

    def _granted(self, kind: str, project: str, wave: int, **match) -> list[dict]:
        return [line for line in actions.of_plan(self._log(), project, wave)
                if line["kind"] == kind and line.get("ok", True)
                and all(line.get(key) == value for key, value in match.items())]

    def _plan_session(self, project: str, wave: int) -> str:
        """The session the plan lives in, for a line about one of its Tasks;
        empty before the plan has one."""
        found = actions.sessions(self._log(), project, wave)
        return found[-1] if found else ""

    def _session(self, project: str, wave: int) -> str:
        found = actions.sessions(self._log(), project, wave)
        if not found:
            raise Refused(f"{project}, wave {wave} has no Planner session yet:"
                          f" give the order first")
        return found[-1]

    def _begin(self, kind: str, project: str = "", wave: int | None = None) -> None:
        self.run.check_policy()
        self.guard.allow(kind, project=project, wave=wave)

    def _line(self, kind: str, project: str, wave: int | None, **fields) -> dict:
        return actions.append(self.run.actions, kind=kind, project=project,
                              wave=wave, at=self.deps.clock(), **fields)

    def _route(self, name: str, **where) -> str:
        template = (self.run.doc.get("routes") or {}).get(name) or ROUTES[name]
        return template.format(**where)

    def _task(self, task: int) -> dict:
        """One Task as the panel's Task view answers it: the Task's own
        fields, and beside them the epoch a Stop Request would be bound to."""
        status, body = self.deps.panel.call("GET", f"/api/tasks/{task}")
        if not _ok(status):
            raise Refused(f"Task {task}: {_error(status, body)}")
        return {**(body.get("task") or {}), "stop": body.get("stop") or {},
                "spec": body.get("spec") or {}}

    def _own_checkout(self, work: Path, place: dict, branch: str):
        return self.deps.clone(work / "repo", place, branch=branch,
                               token=self.deps.token())

    def _commit(self, checkout, message: str) -> str:
        """Commit the checkout's tree as the account that plays the owner.

        The checkout's own commit is the Scheduler's, with the Scheduler's
        identity. The seed and a Wave's change are the owner's files, and the
        history of the project says so.
        """
        name, address = self.deps.identity()
        checkout._git("add", "-A")
        if checkout._run("diff", "--cached", "--quiet", check=False).returncode == 1:
            checkout._run("-c", f"user.name={name}", "-c", f"user.email={address}",
                          "commit", "-m", message)
        return checkout._git("rev-parse", "HEAD").strip()

    def _push(self, checkout, place: dict) -> None:
        checkout._run("push", "origin",
                      f"HEAD:refs/heads/{self.deps.default_branch(place)}", auth=True)

    # --- reading ----------------------------------------------------------------------

    def events(self, project: str, wave: int, after: int = 0) -> list[dict]:
        """The plan's Planner session, event by event. Reading is no action."""
        session = self._session(project, wave)
        status, body = self.deps.panel.call(
            "GET", f"/tph/sessions/{session}/events?after={int(after)}")
        if not _ok(status):
            raise Refused(f"session {session}: {_error(status, body)}")
        return list(body.get("events") or [])

    def _sessions(self, project: str, wave: int) -> list[str]:
        """Every Planner session the run started for the plan, oldest first:
        a `reorder` adds one, and the Tasks the earlier ones filed stay the
        plan's."""
        self._session(project, wave)
        return actions.sessions(self._log(), project, wave)

    def _filed(self, session: str) -> list[dict]:
        """The Tasks one session filed, each with its session."""
        status, body = self.deps.panel.call(
            "GET", f"/api/planning/sessions/{session}/tasks")
        if not _ok(status):
            raise Refused(f"session {session}: {_error(status, body)}")
        return [{**task, "session": session} for task in body.get("tasks") or []]

    def plan(self, project: str, wave: int) -> list[dict]:
        """The Tasks every session of the plan filed. Reading is no action."""
        found: dict = {}
        for session in self._sessions(project, wave):
            for task in self._filed(session):
                found[task["id"]] = task
        return [found[task_id] for task_id in sorted(found)]

    def pull(self, project: str, number: int) -> dict:
        """What the owner reads of one pull request before merging it: its
        state, whether it is a draft, its body and the files it changes.

        Read from the forge as the owner, with the owner's token, which is read
        when it is needed and is in nothing this answers or refuses with. It
        only reads: nothing is merged, changed or logged, and the Money Guard
        is not asked. A draft is one by the rule the merge tool refuses it by:
        the forge's own field, or the title prefix a Failure Report's pull
        request carries.
        """
        from agentctl import merge as merge_tool

        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise Refused(f"`pull` takes the number of one pull request,"
                          f" got {number!r}")
        place = self.run.project(project)
        repository = f"{place['owner']}/{place['repo']}"
        token = self.deps.token()
        forge = self.deps.forge(token)
        try:
            found = forge.get_pull(place["owner"], place["repo"], number) or {}
            files = forge.pull_files(place["owner"], place["repo"], number)
        except Exception as error:  # the forge's refusal, said without the token
            said = str(error).replace(token, "<the owner's token>")
            raise Refused(f"pull request #{number} of {repository} cannot be"
                          f" read: {said}") from None
        return {"project": project, "repository": repository, "pull": number,
                "task": self.deps.pull_task(place["slug"], number),
                "title": str(found.get("title") or ""),
                "state": str(found.get("state") or ""),
                "draft": merge_tool._is_draft(found),
                "merged": bool(found.get("merged")),
                "base": (found.get("base") or {}).get("ref"),
                "head": (found.get("head") or {}).get("ref"),
                "body": str(found.get("body") or ""),
                "files": [{"path": entry.get("filename") or "",
                           "status": entry.get("status") or "",
                           "additions": entry.get("additions") or 0,
                           "deletions": entry.get("deletions") or 0}
                          for entry in files or ()]}

    # --- the repository's own files ------------------------------------------------------

    def seed(self, project: str) -> dict:
        """Put the project's seed on its default branch, as the owner.

        One commit, never forced, and only onto a repository that holds
        nothing yet. It is setup, not an owner action of the run.
        """
        self.run.check_policy()
        found, place = self.suite.project(project), self.run.project(project)
        seed = orders.seed_files(found)
        work = Path(tempfile.mkdtemp(prefix="tomsquad-bench-"))
        try:
            checkout = self._own_checkout(work, place, "bench/seed")
            now = _files_of(checkout.export_tree(work / "now"))
            if now == seed:
                return self._line("seed", project, None,
                                  via="harness: the repository already holds the seed")
            if not set(now) <= _INITIAL_FILES:
                raise Refused(
                    f"{place['owner']}/{place['repo']} is neither empty nor the"
                    f" seed of {project}: the seed is never put over another"
                    f" repository's files")
            staged = work / "seed"
            for path, content in seed.items():
                target = staged / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            checkout.import_tree(staged)
            sha = self._commit(checkout, f"Seed of {project}: the order, the"
                                         f" contract and the examples, from the"
                                         f" owner")
            self._push(checkout, place)
            return self._line("seed", project, None, detail={"commit": sha[:12]},
                              via="harness: the seed pushed to the default branch"
                                  " as the owner")
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def commit(self, project: str, wave: int) -> dict:
        """The owner's own commit that begins a wave: the suite's change."""
        found, its_wave, place = self._plan_of(project, wave)
        if its_wave.commit is None:
            raise Refused(f"{project}, wave {wave} begins with no commit of the owner")
        if self._granted("commit", project, wave):
            raise Refused(f"the owner's commit of {project}, wave {wave} is"
                          f" already on the default branch")
        self._begin("commit", project, wave)
        work = Path(tempfile.mkdtemp(prefix="tomsquad-bench-"))
        try:
            checkout = self._own_checkout(work, place, f"bench/wave-{wave}")
            staged = checkout.export_tree(work / "staged")
            for directory in its_wave.commit_replaces:
                shutil.rmtree(Path(staged) / directory, ignore_errors=True)
            for path, content in orders.commit_files(its_wave).items():
                target = Path(staged) / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            checkout.import_tree(staged)
            sha = self._commit(checkout, its_wave.commit_message)
            self._push(checkout, place)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        # The commit begins the Wave, before the Wave's session exists: its
        # line carries no session.
        return self._line("commit", project, wave, via=VIA_COMMIT,
                          detail={"commit": sha[:12],
                                  "message": its_wave.commit_message})

    # --- the order and the conversation ---------------------------------------------------

    def order(self, project: str, wave: int) -> dict:
        """Give the wave's order: one session and its first message.

        A wave that is one pre-written Task gets a session to hold its plan,
        and the Task is filed through the Planner's door; no model is asked.
        """
        found, its_wave, place = self._plan_of(project, wave)
        if its_wave.commit is not None and not self._granted("commit", project, wave):
            raise Refused(f"{project}, wave {wave} begins with the owner's commit:"
                          f" run `commit` before the order")
        if self._granted("order", project, wave):
            raise Refused(f"{project}, wave {wave} was ordered already")
        link_ready(self.run, found, wave)
        self._begin("order", project, wave)
        panel = self.deps.panel
        status, body = panel.call("POST", "/tph/sessions", {
            "project": place["slug"], "title": f"{project}: {its_wave.title}"})
        if not _ok(status) or not body.get("id"):
            return self._line("order", project, wave, ok=False, via=VIA_ORDER,
                              detail={"error": _error(status, body)})
        session = body["id"]
        if its_wave.kind == "task":
            intent = orders.task_intent(self.suite, found, its_wave,
                                        slug=place["slug"], run_id=self.run.run_id)
            try:
                task = self.deps.file_task(intent, session)
            except RuntimeError as refused:
                # The session exists already: the line says what became of it.
                return self._line("order", project, wave, session=session,
                                  ok=False, via=VIA_TASK,
                                  detail={"error": str(refused)})
            return self._line("order", project, wave, session=session, task=task,
                              via=VIA_TASK)
        text = orders.order_text(found, its_wave, "squad",
                                 repository=f"{place['owner']}/{place['repo']}")
        status, body = panel.call("POST", f"/tph/sessions/{session}/messages",
                                  {"content": text})
        if not _ok(status):
            return self._line("order", project, wave, session=session, ok=False,
                              via=VIA_ORDER, detail={"error": _error(status, body)})
        # What the Planner was given, as it was given: the report shows from
        # it that every Arm was given the same order.
        self.run.keep_order(project, wave, text)
        return self._line("order", project, wave, session=session, via=VIA_ORDER)

    def reorder(self, project: str, wave: int) -> dict:
        """Give the Wave's Order once more, in a new session, after the Planner
        session it was given in died: it ended in an error, or was archived.

        The plan goes on in the new session; the Tasks the first one filed
        stay the plan's. This is starting a tool again — overhead, and the
        report lists it.
        """
        found, its_wave, place = self._plan_of(project, wave)
        session = self._session(project, wave)
        if its_wave.kind != "order":
            raise Refused(f"{project}, wave {wave} is a pre-written Task: it has"
                          f" no Planner conversation to start again")
        self._begin("reorder", project, wave)
        events = self.events(project, wave)
        status, body = self.deps.panel.call(
            "GET", f"/api/planning/sessions/{session}/tasks")
        dead = ((events and events[-1].get("kind") == "error")
                or (_ok(status) and body.get("archived_at")))
        if not dead:
            raise Refused(f"the Planner session of {project}, wave {wave} is alive:"
                          f" it neither ended in an error nor was archived —"
                          f" `continue` goes on in it, and `archive` ends it when"
                          f" it loops or has gone quiet")
        panel = self.deps.panel
        status, body = panel.call("POST", "/tph/sessions", {
            "project": place["slug"], "title": f"{project}: {its_wave.title}"})
        if not _ok(status) or not body.get("id"):
            return self._line("reorder", project, wave, ok=False, via=VIA_REORDER,
                              detail={"after": session,
                                      "error": _error(status, body)})
        text = orders.order_text(found, its_wave, "squad",
                                 repository=f"{place['owner']}/{place['repo']}")
        return self._send("reorder", project, wave, body["id"], text,
                          via=VIA_REORDER, detail={"after": session})

    def archive(self, project: str, wave: int) -> dict:
        """Archive the plan's live Planner session, through the panel's own
        route, so that `reorder` can give the Order again in a new one.

        A Planner that repeats one refused call turn after turn, or a turn
        that went quiet, neither ends in an error nor archives itself. The
        product's archive stops a turn that still runs. The Tasks the session
        filed stay the plan's. This is overhead with a kind of its own, and
        it spends nothing.
        """
        _found, its_wave, _place = self._plan_of(project, wave)
        session = self._session(project, wave)
        if its_wave.kind != "order":
            raise Refused(f"{project}, wave {wave} is a pre-written Task: it has"
                          f" no Planner conversation to end")
        self._begin("archive", project, wave)
        status, body = self.deps.panel.call(
            "GET", f"/api/planning/sessions/{session}/tasks")
        if _ok(status) and body.get("archived_at"):
            raise Refused(f"the Planner session of {project}, wave {wave} was"
                          f" archived already, at {body['archived_at']}: `reorder`"
                          f" gives the Order again")
        status, body = self.deps.panel.call(
            "POST", f"/tph/sessions/{session}/archive", {})
        if _absent(status, body):
            # No step of the harness can stand in for ending a session.
            return self._line("archive", project, wave, session=session, ok=False,
                              via=VIA_ARCHIVE,
                              detail={"error": "the product has no route that"
                                               " archives a Planner session"})
        return self._line("archive", project, wave, session=session, via=VIA_ARCHIVE,
                          ok=_ok(status),
                          detail={} if _ok(status) else {"error": _error(status, body)})

    def say(self, project: str, wave: int, text: str, *, kind: str) -> dict:
        """A message to the Planner, logged with the kind the owner names:
        `yes` to the proposed Tasks, a `continue`, a failure carried by hand
        (`carry-failure`), or any other `message`."""
        if kind not in MESSAGE_KINDS:
            raise Refused(f"a message's kind is one of {', '.join(MESSAGE_KINDS)},"
                          f" got {kind!r}")
        detail = {}
        if not (text or "").strip():
            if kind != "continue":
                raise Refused(f"a message of the kind {kind} has a text: give it"
                              f" with --text or --text-file (only `continue` has a"
                              f" fixed text of its own, {CONTINUE_TEXT!r})")
            text, detail = CONTINUE_TEXT, {"fixed_text": CONTINUE_TEXT}
        session = self._session(project, wave)
        self._begin(kind, project, wave)
        return self._send(kind, project, wave, session, text, via=VIA_MESSAGE,
                          detail=detail)

    def _send(self, kind, project, wave, session, text, *, via, **fields) -> dict:
        status, body = self.deps.panel.call(
            "POST", f"/tph/sessions/{session}/messages", {"content": text})
        _not_while_a_turn_runs(status, body)
        if not _ok(status):
            detail = {**fields.pop("detail", {}), "error": _error(status, body)}
            return self._line(kind, project, wave, session=session, ok=False,
                              via=via, detail=detail, **fields)
        return self._line(kind, project, wave, session=session, via=via, **fields)

    def answer(self, project: str, wave: int, text: str) -> dict:
        """Answer the Planner's open question, by the question's id.

        A question is open until an answer with its id follows it in the
        session: the Planner's harness numbers a question by the step of its
        turn, so the same id returns in a later turn, and only the order of
        the events says which one is open. With no open question nothing is
        sent and nothing is logged — a message that answers nothing the
        Planner asked through its question tool is no decision.
        """
        if not (text or "").strip():
            raise Refused("an answer has a text")
        session = self._session(project, wave)
        self._begin("answer", project, wave)
        question = None
        for event in self.events(project, wave):
            payload = event.get("payload") or {}
            if event.get("kind") == "question":
                question = payload.get("id")
            elif event.get("kind") == "answer" and payload.get("id") == question:
                question = None
        if question is None:
            raise Refused(
                f"{project}, wave {wave}: the Planner has no open question. What"
                f" it asked in plain text is answered with `say` (or `yes`, when"
                f" it proposed Tasks); `answer` is for a question it asked"
                f" through its question tool")
        status, body = self.deps.panel.call(
            "POST", f"/tph/sessions/{session}/answers",
            {"id": question, "content": text})
        _not_while_a_turn_runs(status, body)
        return self._line("answer", project, wave, session=session, via=VIA_ANSWER,
                          ok=_ok(status),
                          detail={"question": question} if _ok(status)
                          else {"question": question, "error": _error(status, body)})

    # --- go --------------------------------------------------------------------------------

    def go(self, project: str, wave: int) -> dict:
        """Give go to the plan as proposed: every draft approved by its hash
        and released. A go on a plan that holds a parked Task naming the Task
        it replaces is the go on a replacement: the product's release ends the
        replaced Task in the same action."""
        session = self._session(project, wave)
        # The policy and the guard first, before the panel is asked anything:
        # both kinds can spend, and which one it is shows only in the plan.
        self._begin("go", project, wave)
        # The go is the last session's: an earlier session's drafts were never
        # proposed to the owner in the conversation that goes on.
        parked = [task for task in self._filed(session) if task["state"] == "parked"]
        kind = ("go-replacement" if any(task.get("replaces") for task in parked)
                else "go")
        if not parked:
            raise Refused(f"{project}, wave {wave}: the plan holds no draft to"
                          f" give go to")
        specs = {str(task["id"]): task["spec"]["sha256"] for task in parked
                 if not task["spec"]["approved"]}
        panel = self.deps.panel
        status, body = panel.call("POST", self._route("go", session=session),
                                  {"specs": specs})
        if not _absent(status, body):
            granted = _ok(status) and body.get("ok", True)
            detail = ({"approved": [entry["task"] if isinstance(entry, dict) else entry
                                    for entry in body.get("approved") or []],
                       "released": body.get("released") or []} if granted
                      else {"error": _error(status, body),
                            "problems": body.get("problems") or []})
            if granted and body.get("replaced"):
                # What the go ended: each replaced Task and how.
                detail["replaced"] = [{"task": entry.get("task"),
                                       "replaced": entry.get("replaced"),
                                       "outcome": entry.get("outcome")}
                                      for entry in body["replaced"]]
            return self._line(kind, project, wave, session=session, via=VIA_GO,
                              ok=granted, detail=detail)
        base = f"/api/planning/sessions/{session}"
        if specs:
            status, body = panel.call("POST", base + "/approve", {"specs": specs})
            if not _ok(status):
                return self._line(kind, project, wave, session=session, ok=False,
                                  via=VIA_GO_STEP,
                                  detail={"error": _error(status, body)})
        status, body = panel.call("POST", base + "/release", {})
        detail = {"approved": sorted(int(task) for task in specs),
                  "released": body.get("released") or []}
        if not _ok(status):
            detail["error"] = _error(status, body)
        return self._line(kind, project, wave, session=session, via=VIA_GO_STEP,
                          ok=_ok(status), detail=detail)

    def approve_protected(self, project: str, wave: int, task: int, paths) -> dict:
        """Approve one `protected` Task by itself, saying its Protected Paths back.

        A plan's approval, and so its go, refuses a plan that holds a draft of
        type `protected`: such a Task is approved alone, by an approval that
        names the Protected Paths it may change. This is that approval, through
        the product's own route; the plan's go then carries the rest and
        releases all of it.
        """
        paths = sorted(path for path in paths if (path or "").strip())
        self._session(project, wave)
        self._begin("approve-protected", project, wave)
        found = self._task(task)
        if found.get("type") != "protected":
            raise Refused(f"Task {task} is not of type `protected`: the plan's go"
                          f" approves it")
        if not paths:
            raise Refused(f"the approval of Task {task} names the Protected Paths"
                          f" it may change, as the Task view lists them:"
                          f" {', '.join(found['spec'].get('protected_named') or [])}")
        status, body = self.deps.panel.call(
            "POST", f"/api/tasks/{task}/approve",
            {"sha256": found["spec"].get("sha256"), "protected_paths": paths})
        detail = {"protected_paths": paths}
        if not _ok(status):
            detail["error"] = _error(status, body)
        return self._line("approve-protected", project, wave, task=task,
                          session=self._plan_session(project, wave),
                          via=VIA_APPROVE, ok=_ok(status), detail=detail)

    # --- the merge ---------------------------------------------------------------------------

    def merge(self, project: str, wave: int, pull: int) -> dict:
        """Merge one pull request of the plan, as the owner."""
        from agentctl.merge import MergeRefused

        _found, _wave, place = self._plan_of(project, wave)
        self._begin("merge", project, wave)
        task = self.deps.pull_task(place["slug"], pull)
        if task is None or task not in [entry["id"] for entry
                                        in self.plan(project, wave)]:
            raise Refused(f"pull request #{pull} belongs to no Task of {project},"
                          f" wave {wave}")
        token = self.deps.token()
        conn = self.deps.human()
        try:
            try:
                self.deps.merge(conn, self.deps.forge(token), place, pull, token=token)
            except merge_step.Refused as refusal:
                raise Refused(str(refusal)) from None
            except MergeRefused as refusal:
                return self._line("merge", project, wave, pull=pull, task=task,
                                  session=self._plan_session(project, wave),
                                  ok=False, via=VIA_MERGE,
                                  detail={"error": str(refusal)})
        finally:
            conn.close()
        return self._line("merge", project, wave, pull=pull, task=task,
                          session=self._plan_session(project, wave), via=VIA_MERGE)

    # --- a failed Task -------------------------------------------------------------------------

    def _task_action(self, kind, project, wave, task, action, body=None) -> dict:
        status, answer = self.deps.panel.call(
            "POST", f"/api/tasks/{task}/{action}", body)
        return self._line(kind, project, wave, task=task, via=VIA_TASK_ACTION,
                          session=self._plan_session(project, wave), ok=_ok(status),
                          detail={} if _ok(status)
                          else {"error": _error(status, answer)})

    def requeue(self, project: str, wave: int, task: int) -> dict:
        """Requeue a failed Task. The Owner Policy allows it once per Task."""
        if self._granted("requeue", project, wave, task=task):
            raise Refused(f"Task {task} was requeued once already: the Owner"
                          f" Policy allows one requeue per Task, then re-plan")
        self._begin("requeue", project, wave)
        return self._task_action("requeue", project, wave, task, "requeue")

    def replan(self, project: str, wave: int, task: int, text: str = "") -> dict:
        """Hand a failed Task to the Planner.

        With the product's own action this is the decision "re-plan". Without
        it the failure is carried to the Task's session by hand — ``text``, or
        the Scheduler's own reason — and that is overhead.
        """
        session = self._session(project, wave)
        self._begin("replan", project, wave)
        # The limit is read from the plan, after the guard: at a cap the panel
        # is not asked anything.
        self._replans_left(project, wave, task)
        found = self._task(task)
        if found.get("state") != "failed":
            raise Refused(f"Task {task} is {found.get('state')}: re-plan is for"
                          f" a failed Task")
        status, body = self.deps.panel.call("POST", self._route("replan", task=task))
        if not _absent(status, body):
            return self._line("replan", project, wave, task=task, via=VIA_REPLAN,
                              session=body.get("session") or session,
                              ok=_ok(status),
                              detail={} if _ok(status)
                              else {"error": _error(status, body)})
        message = (text or "").strip() or (
            f"Task {task} ({found.get('title') or 'no title'}) failed. The"
            f" Scheduler's reason: {found.get('failure_reason') or 'none recorded'}."
            f" Please look at it and say how to go on.")
        return self._send("carry-failure", project, wave, session, message,
                          via=VIA_CARRY, task=task, detail={"wanted": "replan"})

    def _line_of(self, project: str, wave: int, task: int) -> set:
        """A Task's line: the Task, the Task it replaces and so on back, and
        every Task that replaces one of them — read from the plan's Tasks."""
        replaces = {}
        for entry in self.plan(project, wave):
            named = entry.get("replaces")
            named = named.get("id") if isinstance(named, dict) else named
            if named is not None:
                replaces[int(entry["id"])] = int(named)
        root, seen = int(task), set()
        while root in replaces and root not in seen:
            seen.add(root)
            root = replaces[root]
        line = {root}
        grown = True
        while grown:
            grown = False
            for entry, replaced in replaces.items():
                if replaced in line and entry not in line:
                    line.add(entry)
                    grown = True
        return line | {int(task)}

    def _replans_left(self, project: str, wave: int, task: int) -> None:
        """Refuse a third re-plan of a Task's line. A re-plan is the product's
        own, granted, or a failure carried to the Planner by hand in its
        place; a re-plan the product refused re-planned nothing."""
        line = self._line_of(project, wave, task)
        done = sorted(entry["task"] for entry in actions.of_plan(self._log(),
                                                                 project, wave)
                      if entry.get("ok", True) and entry.get("task") in line
                      and (entry["kind"] == "replan"
                           or (entry["kind"] == "carry-failure"
                               and (entry.get("detail") or {}).get("wanted")
                               == "replan")))
        if len(done) < REPLANS:
            return
        named = " and ".join(str(number) for number in done)
        raise Refused(
            f"Task {task} is of the line of Task {min(line)}, which was re-planned"
            f" twice already (Tasks {named}): the Owner Policy allows two re-plans"
            f" for a Task and its replacements, whatever the gate. Requeue it once"
            f" if it was not requeued yet; after that, give the Wave up with"
            f" `give-up`, naming the cause")

    def cancel_plan(self, project: str, wave: int) -> dict:
        """End every Task of the plan that is not done, cancelled or waiting
        for the owner with a pull request. One decision."""
        return self._cancel_plan(project, wave, {})

    def give_up(self, project: str, wave: int, cause: str) -> dict:
        """Give up a wave: cancel its plan and record the cause."""
        if not (cause or "").strip():
            raise Refused("giving up a wave names its cause: the gate or budget"
                          " the attempts failed at")
        return self._cancel_plan(project, wave,
                                 {"gave_up": True, "cause": cause.strip()})

    def _cancel_plan(self, project: str, wave: int, extra: dict) -> dict:
        """The line's ``cancelled`` are the Tasks cancelled — a failed Task
        among them, whose draft pull request its cancel closes; ``stopped``
        the running ones a Stop Request was filed for; ``left`` only the
        Tasks left as they are because a ready pull request of theirs waits
        for the owner's merge. An empty ``left`` says that no such pull
        request was there, not that no draft pull request was."""
        sessions = self._sessions(project, wave)
        self._begin("cancel-plan", project, wave)
        panel = self.deps.panel
        cancelled, stopped, left, errors, vias = [], [], [], [], []
        for session in sessions:
            # The product's one action per session, an archived one included;
            # where the product has none, the harness's own step.
            status, body = panel.call(
                "POST", self._route("cancel-plan", session=session), {})
            if _absent(status, body):
                vias.append(VIA_CANCEL_STEP)
                ended = self._end_one_by_one(self._filed(session))
                cancelled += ended["cancelled"]
                stopped += ended["stopped"]
                left += ended["left"]
                errors += ended["errors"]
                continue
            vias.append(VIA_CANCEL_PLAN)
            if not _ok(status):
                errors.append(f"session {session}: {_error(status, body)}")
                continue
            # The product's answer, in the shape the harness's own step logs:
            # the Tasks cancelled, stopped and left, by id.
            cancelled += list(body.get("cancelled") or [])
            stopped += [entry["task"] if isinstance(entry, dict) else entry
                        for entry in body.get("stopped") or []]
            left += [entry["task"] if isinstance(entry, dict) else entry
                     for entry in body.get("left") or []]
        detail = {"cancelled": cancelled, "stopped": stopped, "left": left, **extra}
        if len(sessions) > 1:
            detail["sessions"] = list(sessions)
        if errors:
            detail["error"] = "not ended: " + ", ".join(errors)
        via = VIA_CANCEL_PLAN if set(vias) == {VIA_CANCEL_PLAN} else VIA_CANCEL_STEP
        return self._line("cancel-plan", project, wave, session=sessions[-1],
                          via=via, ok=not errors, detail=detail)

    def _end_one_by_one(self, tasks) -> dict:
        """The harness's step for a session's Tasks: cancel what waits, a Stop
        Request for what runs, and leave what has a pull request for the merge."""
        panel = self.deps.panel
        ended = {"cancelled": [], "stopped": [], "left": [], "errors": []}
        for task in tasks:
            state, task_id = task["state"], task["id"]
            if state in ("parked", "queued", "failed"):
                status, _body = panel.call("POST", f"/api/tasks/{task_id}/cancel")
                ended["cancelled" if _ok(status) else "errors"].append(
                    task_id if _ok(status) else f"Task {task_id}")
            elif state in ("claimed", "building"):
                epoch = (self._task(task_id).get("stop") or {}).get("epoch")
                status, _body = panel.call("POST", f"/api/tasks/{task_id}/stop",
                                           {"epoch": epoch})
                ended["stopped" if _ok(status) else "errors"].append(
                    task_id if _ok(status) else f"Task {task_id}")
            elif state in ("reviewing", "needs_rebase"):
                ended["left"].append(task_id)
        return ended

    def cancel(self, project: str, wave: int, task: int) -> dict:
        """Cancel one Task. This only tidies the board, and is overhead."""
        self._begin("cancel", project, wave)
        return self._task_action("cancel", project, wave, task, "cancel")

    def stop(self, project: str, wave: int, task: int) -> dict:
        """File a Stop Request for one running Task. Overhead, as a cancel is."""
        self._begin("stop", project, wave)
        epoch = (self._task(task).get("stop") or {}).get("epoch")
        if epoch is None:
            raise Refused(f"Task {task} is not running: a Stop Request ends a"
                          f" Task Execution")
        return self._task_action("stop", project, wave, task, "stop", {"epoch": epoch})

    # --- the guard's halt ----------------------------------------------------------------------

    def halt(self, reason: str) -> dict:
        """Stop the step when a cap is reached.

        Every project of the run is paused in the builder's control row — no
        new claim, and a running Task waits at its next Worker boundary — and
        a running Planner turn is stopped. Nothing is cancelled: a new go
        resumes where the step stood. This is the guard's line, not the
        owner's.
        """
        panel = self.deps.panel
        paused = []
        for key in sorted(self.run.doc["projects"]):
            slug = self.run.project(key)["slug"]
            status, _body = panel.call("POST", f"/api/builder/{slug}/control",
                                       {"desired": "paused"})
            if _ok(status):
                paused.append(slug)
        seen = []
        for line in self._log():
            session = line.get("session") or ""
            if session and session not in seen:
                seen.append(session)
                panel.call("POST", f"/tph/sessions/{session}/stop")
        remember = getattr(self.guard, "paused", None)
        if remember is not None:
            remember(paused)
        return self._line("halt", "", None, via="harness: the Money Guard",
                          detail={"reason": reason, "paused": paused})
