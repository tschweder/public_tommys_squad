"""tests/test_bench_owner.py — the owner of an order-driven run, and what is written down.

An order-driven benchmark has an owner: an agent outside the product that
gives the order, answers the Planner, gives go and merges. How much that owner
had to do is a measure of the product, so it is proved here, with no model, no
forge and no panel, that

- **every action is one line of the Action Log** with its kind, counted as a
  decision or as overhead, and that the two sums and a plan's target are
  computed from those lines alone;
- **an action uses what the deployed product offers and says so**: go, re-plan
  and cancelling a plan use the product's own route where it has one, and a
  step of the harness otherwise — and carrying a failure to the Planner by
  hand is overhead, because that is what it is;
- **the merge is one pull request per call**, through the human's own merge
  tool behind its guard, with the owner's token, and nothing merges a plan;
- **the Owner Policy is stored with the run before it starts**, and what it
  forbids the harness does not offer: a second requeue is refused, and there
  is no command that changes a setting, a limit or a test;
- **an action that can spend asks the money guard first.**
"""
from __future__ import annotations

import ast
import hashlib
import http.server
import json
import re
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import merge as product_merge  # noqa: E402
from scripts.bench import (actions, merge_step, orders, owner as owners,  # noqa: E402
                           panel as panels, record)

STANDING = orders.load("standing")
PROJECTS = {project.key: {"slug": f"bd-{project.key}", "owner": "bench",
                          "repo": f"bd-{project.key}"}
            for project in STANDING.projects}


# --- the Action Log --------------------------------------------------------------------


def test_every_kind_is_a_decision_or_overhead_as_the_decision_lists_them():
    assert actions.DECISIONS == (
        "order", "yes", "answer", "go", "merge", "requeue", "replan",
        "go-replacement", "cancel-plan", "commit")
    assert all(actions.group_of(kind) == "decision" for kind in actions.DECISIONS)
    assert all(actions.group_of(kind) == "overhead" for kind in actions.OVERHEADS)
    assert {"continue", "carry-failure", "cancel", "stop", "reorder",
            "approve-protected", "archive"} <= set(actions.OVERHEADS)
    assert "archive" not in actions.SPENDING
    # What the harness does that is no owner action is in neither sum.
    assert actions.group_of("seed") == "setup" and actions.group_of("halt") == "guard"


def test_a_line_carries_its_kind_its_group_and_what_it_used(tmp_path):
    log = tmp_path / "actions.jsonl"
    line = actions.append(log, kind="go", project="zins", wave=1, session="s1",
                          via="harness: approve and release", at=0.0)
    assert line["group"] == "decision" and line["at"] == "1970-01-01T00:00:00Z"
    actions.append(log, kind="continue", project="zins", wave=1, session="s1")
    assert [(row["kind"], row["group"]) for row in actions.read(log)] == [
        ("go", "decision"), ("continue", "overhead")]
    assert len(log.read_text().splitlines()) == 2


def test_a_kind_the_log_does_not_know_is_refused(tmp_path):
    with pytest.raises(actions.LogError, match="not a kind"):
        actions.append(tmp_path / "a.jsonl", kind="raise-limit")
    (tmp_path / "b.jsonl").write_text('{"kind": "tidy"}\n')
    with pytest.raises(actions.LogError, match="line 1"):
        actions.read(tmp_path / "b.jsonl")


def test_the_group_is_derived_and_cannot_be_edited_into_a_decision(tmp_path):
    log = tmp_path / "actions.jsonl"
    log.write_text(json.dumps({"kind": "continue", "group": "decision",
                               "project": "zins", "wave": 1}) + "\n")
    assert actions.read(log)[0]["group"] == "overhead"


def _lines(*kinds, project="zins", wave=1, **fields):
    return [{"at": f"2026-12-16T10:00:{index:02d}Z", "kind": kind,
             "group": actions.group_of(kind), "project": project, "wave": wave,
             "session": "s1", "ok": True, "detail": {}, **fields}
            for index, kind in enumerate(kinds)]


def test_a_clean_plan_of_n_tasks_costs_three_plus_n_decisions_and_no_overhead():
    lines = _lines("order", "yes", "go", "merge", "merge", "merge")
    plan = actions.plan_sums(lines, "zins", 1, tasks_merged=3, failed_executions=0)
    assert (plan["decisions"], plan["overhead"]) == (6, 0)
    assert plan["target_decisions"] == 6 and plan["decisions_against_target"] == 6
    assert (plan["against_target"], plan["difference"]) == ("exactly", 0)
    assert plan["owners_commits"] == 0


def test_a_failed_execution_allows_two_more_and_answers_have_no_target():
    lines = _lines("commit", "order", "answer", "answer", "yes", "go", "replan",
                   "go-replacement", "merge", "continue", "carry-failure")
    plan = actions.plan_sums(lines, "zins", 1, tasks_merged=1, failed_executions=1)
    assert plan["decisions"] == 9 and plan["answers"] == 2
    assert plan["overhead"] == 2
    assert [row["kind"] for row in plan["overhead_lines"]] == ["continue",
                                                               "carry-failure"]
    # The target is 3 + N and two for the failure. The owner's own commit and
    # the answers are decisions that stand beside it, not in it.
    assert plan["target_decisions"] == 3 + 1 + 2
    assert plan["owners_commits"] == 1 and plan["answers"] == 2
    assert plan["decisions_against_target"] == 9 - 2 - 1
    assert plan["against_target"] == "exactly"


def test_a_plan_is_said_to_be_over_or_under_its_target():
    over = actions.plan_sums(_lines("order", "yes", "go", "merge", "requeue",
                                    "requeue"), "zins", 1, tasks_merged=1,
                             failed_executions=0)
    assert (over["against_target"], over["difference"]) == ("over", 2)
    under = actions.plan_sums(_lines("order", "go", "merge"), "zins", 1,
                              tasks_merged=1, failed_executions=0)
    assert (under["against_target"], under["difference"]) == ("under", -1)


def test_the_sums_are_per_plan_and_setup_is_in_neither():
    lines = (_lines("order", "go") + _lines("order", "message", wave=2)
             + _lines("seed", "halt"))
    assert actions.sums(actions.of_plan(lines, "zins", 2)) | {"overhead_lines": []} == {
        "decisions": 1, "overhead": 1, "answers": 0, "refused": 0,
        "by_kind": {"message": 1, "order": 1}, "overhead_lines": []}
    assert actions.sums(lines)["decisions"] == 3
    assert actions.sums(lines)["overhead"] == 1


def test_an_action_the_product_refused_still_counts_and_is_named():
    lines = _lines("go", "go")
    lines[0]["ok"] = False
    assert actions.sums(lines)["decisions"] == 2 and actions.sums(lines)["refused"] == 1


# --- the run's directory and the Owner Policy ----------------------------------------------


def a_run(tmp_path, **changes) -> record.Run:
    options = {"run_id": "r1", "suite": "standing",
               "arm": {"name": "all-cheap", "kind": "squad"},
               "projects": PROJECTS, "clock": lambda: 0.0}
    options.update(changes)
    return record.create(tmp_path, **options)


def test_the_policy_is_stored_with_the_run_before_it_starts(tmp_path):
    run = a_run(tmp_path)
    stored = run.directory / "OWNER-POLICY.md"
    assert stored.read_bytes() == record.POLICY.read_bytes()
    assert run.doc["policy"] == {
        "file": "OWNER-POLICY.md",
        "sha256": hashlib.sha256(record.POLICY.read_bytes()).hexdigest()}
    assert record.load(tmp_path, "r1").doc == run.doc
    assert not run.actions.exists(), "nothing was done yet"


def test_the_shipped_policy_says_what_the_decision_asks_of_the_owner():
    text = " ".join(record.POLICY.read_text(encoding="utf-8").split())
    for sentence in ("only from the Order, the contract, the examples and the"
                     " Order's Answer Sheet",
                     "gives go to a plan as proposed",
                     "merges each pull request by itself",
                     "requeues a failed Task once",
                     "gives up a Wave after the third failed attempt at the same cause",
                     "does not weaken a gate", "does not write a test",
                     "does not raise a limit"):
        assert sentence in text, sentence
    assert "nobody answers questions" in text and "no turn limit" in text


def test_the_shipped_policy_says_what_the_owner_does_with_a_planner_that_cannot_file():
    """Two owners of the first paid checkpoint had to decide this on their own."""
    text = " ".join(record.POLICY.read_text(encoding="utf-8").split())
    for sentence in (
            "ends at its step limit after repeating one refused call",
            "one message that quotes the refusal word for word",
            "archives the session and gives the Order once more in a new one",
            "gives the Wave up, naming the cause",
            "does not start a later Wave that builds on it",
            "a project the Order does not name",
            "answers from the Order which repository is meant"):
        assert sentence in text, sentence


def test_a_policy_changed_after_the_start_refuses_the_run(tmp_path):
    run = a_run(tmp_path)
    run.check_policy()
    (run.directory / "OWNER-POLICY.md").write_text("The owner may do anything.\n")
    with pytest.raises(record.Refused, match="Owner Policy"):
        run.check_policy()


def test_a_run_is_not_created_twice_and_names_only_projects_of_its_suite(tmp_path):
    a_run(tmp_path)
    with pytest.raises(record.Refused, match="exists"):
        a_run(tmp_path)
    with pytest.raises(record.Refused, match="r/1"):
        a_run(tmp_path, run_id="r/1")
    with pytest.raises(record.Refused, match="no project"):
        record.load(tmp_path, "r1").project("shop")


# --- the product, as the owner's commands see it ---------------------------------------------


class FakePanel:
    """The panel's routes the owner uses, over an in-memory board.

    ``routes`` names the routes a later version of the product adds — go,
    cancelling a plan, re-plan; without one the router answers as the real one
    does for a path it does not know.
    """

    def __init__(self, routes=()):
        self.routes = set(routes)
        self.calls: list[tuple] = []
        self.sessions: dict = {}
        self.tasks: dict = {}
        self.refuse_approve = ""
        self.refuse_archive = ""
        self.control: dict = {}

    def task(self, task_id, session, state="parked", **fields):
        self.tasks[task_id] = {
            "id": task_id, "title": f"Task {task_id}", "state": state,
            "session": session, "approved": False, "sha256": f"hash-{task_id}",
            "failure_reason": "", "pr_number": None, "epoch": 1, **fields}

    def _plan(self, session):
        return [task for task in self.tasks.values() if task["session"] == session]

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        found = re.fullmatch(r"/tph/sessions", path)
        if found and method == "POST":
            session = f"00000000-0000-4000-8000-{len(self.sessions) + 1:012d}"
            self.sessions[session] = {"project": body["project"],
                                      "title": body["title"], "events": []}
            return 200, {"id": session}
        found = re.fullmatch(r"/tph/sessions/([^/]+)/(messages|answers|stop|archive)",
                             path)
        if found and method == "POST":
            session, what = found.groups()
            events = self.sessions[session]["events"]
            if what == "stop":
                return 409, {"error": "no turn is running"}
            if what == "archive":
                if self.refuse_archive:
                    return 404, {"error": self.refuse_archive}
                self.sessions[session]["archived_at"] = "2026-12-17T10:00:00Z"
                return 200, {"id": session,
                             "archived_at": self.sessions[session]["archived_at"]}
            kind = "user" if what == "messages" else "answer"
            events.append({"seq": len(events) + 1, "kind": kind, "payload": body})
            return 200, {"ok": True}
        found = re.fullmatch(r"/tph/sessions/([^/]+)/events\?after=(\d+)", path)
        if found and method == "GET":
            session, after = found.groups()
            return 200, {"events": [event for event in self.sessions[session]["events"]
                                    if event["seq"] > int(after)]}
        found = re.fullmatch(r"/api/planning/sessions/([^/]+)/(tasks|approve|release"
                             r"|go|cancel)", path)
        if found:
            session, what = found.groups()
            plan = self._plan(session)
            if what == "tasks" and method == "GET":
                return 200, {"session": session, "project": "bd-zins",
                             "archived_at": (self.sessions.get(session) or {}).get(
                                 "archived_at"),
                             "tasks": [
                    {"id": task["id"], "title": task["title"], "state": task["state"],
                     "type": task.get("type", "feature"),
                     "spec": {"sha256": task["sha256"], "approved": task["approved"]},
                     "blockers": [],
                     "replaces": ({"id": task["replaces"], "title": "",
                                   "state": "failed"}
                                  if task.get("replaces") else None)}
                    for task in plan]}
            if what in ("go", "cancel") and what not in self.routes:
                return 404, {"error": "not found"}
            approved = []
            if what in ("approve", "go"):
                problem = self.refuse_approve
                drafts = {str(task["id"]): task["sha256"] for task in plan
                          if task["state"] == "parked" and not task["approved"]}
                if not problem and any(task.get("type") == "protected"
                                       and str(task["id"]) in drafts for task in plan):
                    problem = "a protected Task is approved by itself"
                if not problem and (body or {}).get("specs") != drafts:
                    problem = "a draft is not named"
                if problem:
                    # Nothing is changed by a refused approval, or a refused go.
                    return 409, {"ok": False, "error": problem, "problems": [problem]}
                for task in plan:
                    task["approved"] = True
                approved = [{"task": int(task_id), "version": 1, "sha256": sha}
                            for task_id, sha in sorted(drafts.items())]
                if what == "approve":
                    return 200, {"ok": True, "approved": approved}
            if what in ("release", "go"):
                released = [task["id"] for task in plan
                            if task["state"] == "parked" and task["approved"]]
                for task in plan:
                    if task["id"] in released:
                        task["state"] = "queued"
                answer = {"ok": True, "released": released}
                if what == "go":
                    # The product's go ends what each released Task replaces.
                    answer["replaced"] = []
                    for task in plan:
                        if task["id"] in released and task.get("replaces"):
                            self.tasks[task["replaces"]]["state"] = "cancelled"
                            answer["replaced"].append(
                                {"task": task["id"], "replaced": task["replaces"],
                                 "state": "failed", "outcome": "cancelled",
                                 "request": None, "moved": []})
                return 200, {**answer, "approved": approved} if what == "go" else answer
            if what == "cancel":
                # The product's answer: what was cancelled, stopped and left.
                answer = {"ok": True, "cancelled": [], "stopped": [], "left": []}
                for task in plan:
                    if task["state"] in ("parked", "queued", "failed"):
                        task["state"] = "cancelled"
                        answer["cancelled"].append(task["id"])
                    elif task["state"] in ("claimed", "building"):
                        task["stop_requested"] = task["epoch"]
                        answer["stopped"].append({"task": task["id"],
                                                  "epoch": task["epoch"],
                                                  "request": 7})
                    elif task["state"] in ("reviewing", "needs_rebase"):
                        answer["left"].append({"task": task["id"],
                                               "state": task["state"]})
                return 200, answer
        found = re.fullmatch(r"/api/tasks/(\d+)(?:/(requeue|cancel|stop|replan|approve))?",
                             path)
        if found:
            task = self.tasks.get(int(found.group(1)))
            what = found.group(2)
            if what == "replan" and "replan" not in self.routes:
                return 404, {"error": "not found"}
            if task is None:
                return 404, {"ok": False, "error": f"Task {found.group(1)} is unknown"}
            if what is None:
                # The Task view's own shape: the Task under `task`, the epoch
                # a Stop Request is bound to under `stop`.
                running = task["state"] in ("claimed", "building")
                return 200, {"task": {"id": task["id"], "title": task["title"],
                                      "state": task["state"],
                                      "type": task.get("type", "feature"),
                                      "failure_reason": task["failure_reason"],
                                      "pr_number": task["pr_number"]},
                             "plan": [], "executions": [],
                             "spec": {"sha256": task["sha256"],
                                      "approved": task["approved"],
                                      "protected_named": task.get("protected", [])},
                             "stop": {"epoch": task["epoch"] if running else None,
                                      "requests": []}}
            if what == "requeue":
                if task["state"] != "failed":
                    return 409, {"ok": False,
                                 "error": f"Task {task['id']} is {task['state']}"}
                task["state"] = "queued"
            elif what == "cancel":
                if task["state"] in ("claimed", "building"):
                    return 409, {"ok": False,
                                 "error": f"Task {task['id']} is {task['state']}"}
                task["state"] = "cancelled"
            elif what == "stop":
                task["stop_requested"] = body["epoch"]
            elif what == "approve":
                if body.get("sha256") != task["sha256"]:
                    return 409, {"ok": False, "error": "the specification changed"}
                if sorted(body.get("protected_paths") or []) != sorted(
                        task.get("protected", [])):
                    return 409, {"ok": False, "error": f"Task {task['id']} changes"
                                 f" protected paths — the approval must name them"}
                task["approved"] = True
                return 200, {"ok": True, "version": 1, "sha256": task["sha256"]}
            elif what == "replan":
                return 200, {"ok": True, "session": task["session"]}
            return 200, {"ok": True}
        found = re.fullmatch(r"/api/builder/([^/]+)/control", path)
        if found and method == "POST":
            self.control[found.group(1)] = body["desired"]
            return 200, {"ok": True, "desired": body["desired"]}
        return 404, {"error": "not found"}

    def posts(self):
        return [(path, body) for method, path, body in self.calls if method == "POST"]


class FakeCheckout:
    def __init__(self, world, files):
        self.world, self.files = world, dict(files)

    def export_tree(self, dest, ref="HEAD"):
        for path, content in self.files.items():
            target = Path(dest) / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        return Path(dest)

    def import_tree(self, src):
        self.staged = {path.relative_to(src).as_posix(): path.read_bytes()
                       for path in sorted(Path(src).rglob("*")) if path.is_file()}

    def commit(self, message):
        raise AssertionError("the Scheduler's identity is not the owner's")

    def _git(self, *args, auth=False):
        return "c0ffee" * 6 + "c0ff\n" if args[0] == "rev-parse" else ""

    def _run(self, *args, auth=False, check=True):
        if "commit" in args:
            self.world.commits.append(args[args.index("-m") + 1])
            self.world.authors.append(tuple(
                arg.split("=", 1)[1] for arg in args if arg.startswith("user.")))
        elif args[0] == "diff":
            return SimpleNamespace(returncode=0 if self.staged == self.files else 1)
        elif args[0] == "push":
            self.world.pushes.append((args, auth))
            self.world.remote = dict(self.staged)
        return SimpleNamespace(returncode=0)


class World:
    """Everything an owner's command touches, with nothing real behind it."""

    def __init__(self, tmp_path, routes=()):
        self.panel = FakePanel(routes)
        self.run = a_run(tmp_path)
        self.merged: list[tuple] = []
        self.merge_refusal: Exception | None = None
        self.commits: list[str] = []
        self.authors: list[tuple] = []
        self.pushes: list[tuple] = []
        self.remote: dict = {}
        self.filed: list[tuple] = []
        self.allowed: list[str] = []
        self.block = ""
        self.tokens = 0
        world = self

        class Guard:
            def allow(self, kind, **where):
                if kind not in actions.SPENDING:
                    return
                if world.block:
                    raise owners.money.CapReached(world.block)
                world.allowed.append(kind)

            def check(self, when, **where):
                return {"stopped": bool(world.block)}

        self.guard = Guard()

    def token(self):
        self.tokens += 1
        return "owner-token"

    def merge(self, conn, forge, project, number, *, token):
        if self.merge_refusal is not None:
            raise self.merge_refusal
        self.merged.append((project["slug"], number, token, forge))
        return {"number": number, "head": {"sha": "abc"}}

    def clone(self, root, project, *, branch, token):
        self.cloned_with = token
        return FakeCheckout(self, self.remote)

    def file_task(self, intent, session):
        self.filed.append((intent, session))
        task_id = 900 + len(self.filed)
        self.panel.task(task_id, session)
        return task_id

    def owner(self) -> owners.Owner:
        deps = owners.Deps(
            panel=self.panel, human=lambda: SimpleNamespace(close=lambda: None),
            forge=lambda token: f"forge-as-{token}", token=self.token,
            clone=self.clone, file_task=self.file_task,
            identity=lambda: ("Ada Owner", "ada@owner.example"),
            pull_task=lambda slug, number: next(
                (task["id"] for task in self.panel.tasks.values()
                 if task["pr_number"] == number), None),
            merge=self.merge, clock=lambda: 1000.0, sleep=lambda seconds: None,
            say=lambda text: None)
        return owners.Owner(deps, self.run, STANDING, self.guard)

    def log(self):
        return actions.read(self.run.actions)


@pytest.fixture
def world(tmp_path) -> World:
    return World(tmp_path)


def ordered(world, project="zins", wave=1):
    """A plan the Planner filed two drafts for; ``(owner, session)``."""
    owner = world.owner()
    session = owner.order(project, wave)["session"]
    world.panel.task(11, session)
    world.panel.task(12, session)
    return owner, session


# --- the order, the messages ------------------------------------------------------------------


def test_the_order_starts_one_session_and_gives_the_suites_text_for_this_project(world):
    line = world.owner().order("zins", 1)
    (start, started), (message, sent) = world.panel.posts()
    assert start == "/tph/sessions" and started["project"] == "bd-zins"
    assert message == f"/tph/sessions/{line['session']}/messages"
    project = STANDING.project("zins")
    assert sent == {"content": orders.order_text(
        project, project.wave(1), "squad", repository="bench/bd-zins")}
    assert "bench/bd-zins" in sent["content"] and "{repository}" not in sent["content"]
    # Starting the session and the first message are one decision.
    assert [(row["kind"], row["group"]) for row in world.log()] == [
        ("order", "decision")]
    assert line["via"].startswith("product:")


def test_a_wave_that_begins_with_the_owners_commit_is_not_ordered_before_it(world):
    owner = world.owner()
    with pytest.raises(owners.Refused, match="commit"):
        owner.order("zins", 2)
    assert world.panel.calls == [] and world.log() == []
    project = STANDING.project("zins")
    world.remote = {**orders.seed_files(project), "zins/__init__.py": b"# built\n"}
    line = owner.commit("zins", 2)
    assert (line["kind"], line["group"]) == ("commit", "decision")
    wave = project.wave(2)
    assert world.commits == [wave.commit_message]
    assert world.authors == [("Ada Owner", "ada@owner.example")], (
        "the owner's commit is the owner's, not the Scheduler's")
    for path, content in orders.commit_files(wave).items():
        assert world.remote[path] == content
    assert world.remote["zins/__init__.py"] == b"# built\n", "the owner changes his files only"
    (args, auth), = world.pushes
    assert args[0] == "push" and auth and not any("force" in arg for arg in args)
    assert world.cloned_with == "owner-token"
    assert owner.order("zins", 2)["kind"] == "order"


def test_a_commit_replaces_the_directories_the_suite_says_it_replaces(world):
    project = STANDING.project("abgleich")
    wave = project.wave(2)
    assert "beispiele" in wave.commit_replaces
    world.remote = dict(orders.seed_files(project))
    old = [path for path in world.remote if path.startswith("beispiele/")]
    world.owner().commit("abgleich", 2)
    new = orders.commit_files(wave)
    assert old and not any(path in world.remote for path in old if path not in new)


def test_a_pre_written_task_is_filed_through_the_planners_door_and_no_model_is_asked(
        world):
    project = STANDING.project("ledger-refactor")
    wave = next(wave for wave in project.waves if wave.kind == "task")
    line = world.owner().order("ledger-refactor", wave.number)
    assert [path for path, _body in world.panel.posts()] == ["/tph/sessions"], (
        "a session to hold the plan, and no message")
    (intent, session), = world.filed
    assert session == line["session"] and line["task"] == 901
    assert intent["test_paths"] == list(wave.task["test_paths"])
    assert line["kind"] == "order" and "pre-written Task" in line["via"]


def test_a_pre_written_task_the_planners_door_refuses_is_logged_as_refused(world):
    def refuse(intent, session):
        raise owners.Refused("the pre-written Task was refused: no such project")

    world.file_task = refuse
    project = STANDING.project("ledger-refactor")
    wave = next(wave for wave in project.waves if wave.kind == "task")
    line = world.owner().order("ledger-refactor", wave.number)
    assert not line["ok"] and "no such project" in line["detail"]["error"]
    assert line["session"], "the session that was started is not lost"


@pytest.mark.parametrize("kind, group", [
    ("yes", "decision"), ("continue", "overhead"), ("message", "overhead"),
    ("carry-failure", "overhead")])
def test_a_message_is_logged_with_the_kind_the_owner_names(world, kind, group):
    owner, session = ordered(world)
    line = owner.say("zins", 1, "Ja, lege die Tasks so an.", kind=kind)
    assert world.panel.posts()[-1] == (
        f"/tph/sessions/{session}/messages", {"content": "Ja, lege die Tasks so an."})
    assert (line["kind"], line["group"], line["session"]) == (kind, group, session)


def test_continue_without_a_text_sends_its_own_fixed_text_and_stays_a_continue(world):
    owner, session = ordered(world)
    line = owner.say("zins", 1, "", kind="continue")
    assert world.panel.posts()[-1] == (f"/tph/sessions/{session}/messages",
                                       {"content": owners.CONTINUE_TEXT})
    assert owners.CONTINUE_TEXT == "continue"
    assert (line["kind"], line["group"]) == ("continue", "overhead")
    assert line["detail"] == {"fixed_text": "continue"}
    # A continue with a text of the owner's is sent as written and says so.
    assert owner.say("zins", 1, "Weiter.", kind="continue")["detail"] == {}


@pytest.mark.parametrize("kind", ["yes", "message", "carry-failure"])
def test_any_other_message_without_a_text_is_refused_saying_how_to_give_one(world, kind):
    owner, _session = ordered(world)
    with pytest.raises(owners.Refused, match="--text or --text-file"):
        owner.say("zins", 1, "  ", kind=kind)
    assert [line["kind"] for line in world.log()] == ["order"]


def test_the_continue_command_needs_no_text(tmp_path):
    from scripts.bench import drive

    args = drive.parser().parse_args(["continue", "--run", "r1", "--project", "zins",
                                      "--wave", "1"])
    assert args.text == "" and args.text_file is None


def test_say_takes_no_kind_that_is_not_a_message(world):
    owner, _session = ordered(world)
    for kind in ("go", "merge", "order", "seed"):
        with pytest.raises(owners.Refused, match="kind"):
            owner.say("zins", 1, "x", kind=kind)


def _asked(world, session, question):
    events = world.panel.sessions[session]["events"]
    events.append({"seq": len(events) + 1, "kind": "question",
                   "payload": {"id": question, "name": "ask_user_question",
                               "arguments": {}}})


def test_an_answer_goes_to_the_open_question_by_its_id(world):
    owner, session = ordered(world)
    _asked(world, session, "call_7_0")
    line = owner.answer("zins", 1, "Zwei Tasks wie empfohlen.")
    assert world.panel.posts()[-1] == (
        f"/tph/sessions/{session}/answers",
        {"id": "call_7_0", "content": "Zwei Tasks wie empfohlen."})
    assert (line["kind"], line["group"]) == ("answer", "decision")
    assert line["detail"] == {"question": "call_7_0"}


def test_a_question_is_open_until_an_answer_with_its_id_follows_it(world):
    """The Planner's harness numbers a question by the step of its turn, and
    every turn starts at step 0: the same id comes back in a later turn. An
    answer given to the first must not make the second look answered."""
    owner, session = ordered(world)
    _asked(world, session, "call_3_0")
    owner.answer("zins", 1, "Erstens.")
    _asked(world, session, "call_3_0")
    line = owner.answer("zins", 1, "Zweitens.")
    assert world.panel.posts()[-1] == (
        f"/tph/sessions/{session}/answers",
        {"id": "call_3_0", "content": "Zweitens."})
    assert line["ok"] and line["via"] == owners.VIA_ANSWER
    kinds = [event["kind"] for event in world.panel.sessions[session]["events"]]
    assert kinds[-4:] == ["question", "answer", "question", "answer"]


def test_an_answer_with_no_open_question_is_refused_and_nothing_is_logged(world):
    owner, session = ordered(world)
    posts, lines = len(world.panel.posts()), len(world.log())
    with pytest.raises(owners.Refused, match="no open question.*`say`"):
        owner.answer("zins", 1, "Nachtrag.")
    _asked(world, session, "call_1_0")
    owner.answer("zins", 1, "Ja.")
    with pytest.raises(owners.Refused, match="no open question"):
        owner.answer("zins", 1, "Noch etwas.")
    assert len(world.panel.posts()) == posts + 1
    assert [row["kind"] for row in world.log()][lines:] == ["answer"], (
        "nothing is logged as a decision that was not one")


# --- go ------------------------------------------------------------------------------------


def test_go_without_the_products_route_approves_and_releases_in_one_step(world):
    owner, session = ordered(world)
    line = owner.go("zins", 1)
    posts = world.panel.posts()[-3:]
    assert [path.rsplit("/", 1)[1] for path, _body in posts] == [
        "go", "approve", "release"]
    assert posts[1][1] == {"specs": {"11": "hash-11", "12": "hash-12"}}
    assert {task["state"] for task in world.panel.tasks.values()} == {"queued"}
    assert (line["kind"], line["group"], line["ok"]) == ("go", "decision", True)
    assert "harness" in line["via"] and "no single go" in line["via"]
    assert line["detail"]["released"] == [11, 12]
    assert [row["kind"] for row in world.log()] == ["order", "go"], "one line, one decision"


def test_go_uses_the_products_one_route_when_it_has_it(tmp_path):
    world = World(tmp_path, routes={"go"})
    owner, session = ordered(world)
    line = owner.go("zins", 1)
    assert world.panel.posts()[-1] == (
        f"/api/planning/sessions/{session}/go",
        {"specs": {"11": "hash-11", "12": "hash-12"}})
    assert line["via"] == "product: go" and line["ok"]
    assert {task["state"] for task in world.panel.tasks.values()} == {"queued"}
    assert line["detail"] == {"approved": [11, 12], "released": [11, 12]}


def test_the_products_go_releases_drafts_that_are_approved_already_and_refuses_whole(
        tmp_path):
    world = World(tmp_path, routes={"go"})
    owner, session = ordered(world)
    world.panel.tasks[11]["approved"] = world.panel.tasks[12]["approved"] = True
    line = owner.go("zins", 1)
    assert world.panel.posts()[-1] == (f"/api/planning/sessions/{session}/go",
                                       {"specs": {}})
    assert line["ok"] and line["detail"] == {"approved": [], "released": [11, 12]}
    world.panel.task(13, session)
    world.panel.refuse_approve = "the Planner has an open question"
    refused = owner.go("zins", 1)
    assert not refused["ok"] and refused["kind"] == "go"
    assert refused["detail"] == {"error": "the Planner has an open question",
                                 "problems": ["the Planner has an open question"]}
    assert world.panel.tasks[13]["state"] == "parked", "nothing was changed"


def test_a_refused_go_releases_nothing_and_is_logged_as_refused(world):
    owner, _session = ordered(world)
    world.panel.refuse_approve = "the Planner has an open question"
    line = owner.go("zins", 1)
    assert not line["ok"] and "open question" in line["detail"]["error"]
    assert {task["state"] for task in world.panel.tasks.values()} == {"parked"}
    assert not any(path.endswith("/release") for path, _body in world.panel.posts())


def test_the_go_on_a_plan_that_holds_a_replacement_is_the_go_on_a_replacement(world):
    """A plan whose parked Tasks name the Task they replace: the go ends that
    Task too, and is logged as the go on a replacement. A second go on a plan
    that holds none is a go."""
    owner, session = ordered(world)
    owner.go("zins", 1)
    world.panel.task(13, session)
    assert owner.go("zins", 1)["kind"] == "go"
    world.panel.tasks[11]["state"] = "failed"
    world.panel.task(14, session, replaces=11)
    assert owner.go("zins", 1)["kind"] == "go-replacement"
    assert actions.group_of("go-replacement") == "decision"


def test_the_products_go_on_a_replacement_logs_what_it_ended(tmp_path):
    world = World(tmp_path, routes={"go"})
    owner, session = ordered(world)
    owner.go("zins", 1)
    world.panel.tasks[11]["state"] = "failed"
    world.panel.task(13, session, replaces=11)
    line = owner.go("zins", 1)
    assert (line["kind"], line["via"], line["ok"]) == (
        "go-replacement", "product: go", True)
    assert line["detail"]["replaced"] == [
        {"task": 13, "replaced": 11, "outcome": "cancelled"}]
    assert world.panel.tasks[11]["state"] == "cancelled"


def test_go_with_nothing_to_approve_is_refused_before_anything_is_sent(world):
    owner = world.owner()
    owner.order("zins", 1)
    before = len(world.panel.posts())
    with pytest.raises(owners.Refused, match="no draft"):
        owner.go("zins", 1)
    assert len(world.panel.posts()) == before


# --- a protected Task, and a dead Planner session ----------------------------------------------


def test_a_protected_task_is_approved_by_itself_naming_its_protected_paths(world):
    owner, session = ordered(world)
    world.panel.tasks[12].update(type="protected",
                                 protected=["pyproject.toml", "conftest.py"])
    refused = owner.go("zins", 1)
    assert not refused["ok"] and "approved by itself" in refused["detail"]["error"]
    line = owner.approve_protected("zins", 1, 12, ["conftest.py", "pyproject.toml"])
    assert world.panel.posts()[-1] == (
        "/api/tasks/12/approve",
        {"sha256": "hash-12", "protected_paths": ["conftest.py", "pyproject.toml"]})
    assert (line["kind"], line["group"], line["task"], line["ok"]) == (
        "approve-protected", "overhead", 12, True)
    assert line["detail"] == {"protected_paths": ["conftest.py", "pyproject.toml"]}
    assert line["via"].startswith("product:")
    assert line["session"] == session, "the single approval names the plan's session"
    # The plan's go then takes the rest and releases all of it.
    assert owner.go("zins", 1)["ok"]
    assert {task["state"] for task in world.panel.tasks.values()} == {"queued"}


def test_the_single_approval_is_for_a_protected_task_and_says_its_paths_back(world):
    owner, session = ordered(world)
    with pytest.raises(owners.Refused, match="not of type `protected`"):
        owner.approve_protected("zins", 1, 11, ["pyproject.toml"])
    world.panel.tasks[12].update(type="protected", protected=["pyproject.toml"])
    with pytest.raises(owners.Refused, match="names the Protected Paths"):
        owner.approve_protected("zins", 1, 12, [])
    wrong = owner.approve_protected("zins", 1, 12, ["setup.cfg"])
    assert not wrong["ok"] and "protected paths" in wrong["detail"]["error"]
    assert world.panel.tasks[12]["approved"] is False


def test_a_dead_planner_session_gets_a_second_order_and_that_is_overhead(world):
    owner, session = ordered(world)
    with pytest.raises(owners.Refused, match="is alive"):
        owner.reorder("zins", 1)
    world.panel.sessions[session]["events"].append(
        {"seq": 2, "kind": "error", "payload": {"content": "malformed reply"}})
    line = owner.reorder("zins", 1)
    assert (line["kind"], line["group"]) == ("reorder", "overhead")
    assert line["session"] != session and line["detail"] == {"after": session}
    (start, started), (message, sent) = world.panel.posts()[-2:]
    assert start == "/tph/sessions" and started["project"] == "bd-zins"
    project = STANDING.project("zins")
    assert sent == {"content": orders.order_text(
        project, project.wave(1), "squad", repository="bench/bd-zins")}
    # The plan goes on in the new session, and the report keeps both.
    assert owner.say("zins", 1, "Ja.", kind="yes")["session"] == line["session"]
    assert actions.sessions(world.log(), "zins", 1) == [session, line["session"]]
    assert world.allowed[-2:] == ["reorder", "yes"], "a second order can spend"


def test_an_archived_session_is_dead_too_and_a_wave_never_ordered_has_none(world):
    owner, session = ordered(world)
    world.panel.sessions[session]["archived_at"] = "2026-12-17T10:00:00Z"
    assert owner.reorder("zins", 1)["ok"]
    with pytest.raises(owners.Refused, match="give the order first"):
        owner.reorder("abgleich", 1)


def test_a_live_session_that_loops_is_archived_by_its_own_command_and_that_is_overhead(
        world):
    """A Planner that repeats one refused call turn after turn neither ends
    in an error nor gets archived by itself: the owner archives it through
    the panel's own route, and the Order can then be given again."""
    owner, session = ordered(world)
    with pytest.raises(owners.Refused, match="`archive` ends it"):
        owner.reorder("zins", 1)
    line = owner.archive("zins", 1)
    assert (line["kind"], line["group"], line["ok"]) == ("archive", "overhead", True)
    assert line["session"] == session and line["via"] == owners.VIA_ARCHIVE
    assert line["via"].startswith("product:")
    assert world.panel.posts()[-1] == (f"/tph/sessions/{session}/archive", {})
    assert "archive" not in world.allowed, "archiving spends nothing"
    # Archived, the session is dead, and the Order is given once more.
    again = owner.reorder("zins", 1)
    assert again["ok"] and again["detail"] == {"after": session}
    assert [line["kind"] for line in world.log()] == ["order", "archive", "reorder"]


def _restarted(world):
    """A plan whose first session filed 11 and 12 and was archived, and whose
    second session, after `reorder`, filed the draft 21."""
    owner, first = ordered(world)
    world.panel.tasks[11].update(state="reviewing", pr_number=5)
    world.panel.tasks[12].update(state="queued")
    owner.archive("zins", 1)
    second = owner.reorder("zins", 1)["session"]
    world.panel.task(21, second)
    return owner, first, second


def test_after_a_reorder_the_plan_is_every_session_the_run_started_for_it(world):
    owner, first, second = _restarted(world)
    assert [task["id"] for task in owner.plan("zins", 1)] == [11, 12, 21]
    # The first session's pull request is the plan's, and is merged.
    line = owner.merge("zins", 1, 5)
    assert line["ok"] and line["task"] == 11
    # The go stays the last session's: its drafts alone are approved.
    go = owner.go("zins", 1)
    assert go["ok"] and go["detail"]["approved"] == [21]
    assert world.panel.tasks[12]["state"] == "queued"


@pytest.mark.parametrize("routes", [(), ("cancel",)])
def test_giving_up_after_a_reorder_ends_the_tasks_of_every_session(tmp_path, routes):
    world = World(tmp_path, routes=routes)
    owner, first, second = _restarted(world)
    line = owner.give_up("zins", 1, "the Planner looped twice on create_task")
    assert line["ok"] and line["kind"] == "cancel-plan"
    assert sorted(line["detail"]["cancelled"]) == [12, 21]
    assert line["detail"]["left"] == [11]
    assert line["detail"]["sessions"] == [first, second]
    assert world.panel.tasks[12]["state"] == "cancelled"
    assert world.panel.tasks[21]["state"] == "cancelled"
    assert [entry["kind"] for entry in world.log()].count("cancel-plan") == 1


def test_a_session_is_archived_once_and_only_one_that_holds_a_conversation(world):
    owner, session = ordered(world)
    owner.archive("zins", 1)
    with pytest.raises(owners.Refused, match="archived already"):
        owner.archive("zins", 1)
    task_wave = world.owner()
    task_wave.order("ledger-refactor", 2)
    with pytest.raises(owners.Refused, match="pre-written Task"):
        task_wave.archive("ledger-refactor", 2)
    with pytest.raises(owners.Refused, match="give the order first"):
        owner.archive("abgleich", 1)
    assert [line["kind"] for line in world.log()] == ["order", "archive", "order"]


def test_an_archive_the_product_refuses_is_logged_as_refused(world):
    owner, session = ordered(world)
    world.panel.refuse_archive = "no such session"
    line = owner.archive("zins", 1)
    assert line["ok"] is False and line["detail"] == {"error": "no such session"}


# --- the merge ---------------------------------------------------------------------------------


def test_a_merge_is_one_pull_request_with_the_owners_token_and_one_line(world):
    owner, session = ordered(world)
    world.panel.tasks[11].update(state="reviewing", pr_number=5)
    line = owner.merge("zins", 1, 5)
    assert world.merged == [("bd-zins", 5, "owner-token", "forge-as-owner-token")]
    assert (line["kind"], line["group"], line["pull"], line["task"]) == (
        "merge", "decision", 5, 11)
    assert "merge.merge" in line["via"]
    assert world.tokens == 1, "the token is read when it is needed, once"


def test_the_lines_of_a_plans_task_actions_carry_the_plans_session(world):
    """Every line of an action on a plan's Task names the session the plan
    lives in. The owner's commit begins a Wave before its session exists
    and carries none."""
    owner, session = ordered(world)
    world.panel.tasks[11].update(state="reviewing", pr_number=5)
    world.panel.tasks[12].update(state="failed", failure_reason="matrix: x")
    world.panel.task(13, session, state="building", epoch=2)
    world.panel.task(14, session)
    lines = [owner.merge("zins", 1, 5), owner.requeue("zins", 1, 12),
             owner.stop("zins", 1, 13), owner.cancel("zins", 1, 14)]
    assert [(line["kind"], line["session"]) for line in lines] == [
        ("merge", session), ("requeue", session), ("stop", session),
        ("cancel", session)]


def test_the_document_says_what_left_means_on_a_give_up_and_why_a_commit_has_no_session():
    text = " ".join((ROOT / "docs" / "BENCH.md").read_text(encoding="utf-8").split())
    assert ("under `left` only the Tasks left as they are because a ready pull"
            " request of theirs waits for the owner's merge") in text
    assert "a failed Task among them, whose draft pull request its cancel closes" in text
    assert "The one line without a session is the owner's `commit`" in text


def test_the_documents_way_to_read_a_pull_request_is_the_harnesss_own_command():
    """Reading a pull request before its merge is a command of the harness,
    `pull`, with the owner's token read as for every other command: the
    document names no second script beside the wrapper and no request an owner
    would send by hand."""
    text = (ROOT / "docs" / "BENCH.md").read_text(encoding="utf-8")
    section = text[text.index("**Reading a pull request as the owner, before"
                              " merging it.**"):]
    section = section[:section.index("\n## ")]
    assert "drive pull --run cp1 --project zins --pull 3" in section
    assert "bench-drive pull --run cp1 --project zins --pull 3" in section
    assert "curl" not in text and "bench-read-pull" not in text
    assert "owner-auth-header" not in text


def _bench_document() -> str:
    return (ROOT / "docs" / "BENCH.md").read_text(encoding="utf-8")


def _drive_commands() -> dict:
    """``{command: [its long options]}`` as `drive`'s own parser has them."""
    import argparse

    from scripts.bench import drive
    found = {}
    for action in drive.parser()._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, command in action.choices.items():
                found[name] = sorted(option for each in command._actions
                                     for option in each.option_strings
                                     if option.startswith("--") and option != "--help")
    return found


def test_the_document_shows_every_command_of_drive_as_it_is_given():
    """A person who runs a benchmark for the first time reads `docs/BENCH.md`,
    not the parser: every command of `drive` stands there as a command line,
    `drive <command> --…`, and every option a command takes is named."""
    text = _bench_document()
    commands = _drive_commands()
    assert len(commands) > 30
    missing = [name for name in commands
               if not re.search(rf"drive\s+{re.escape(name)}\s+--", text)]
    assert not missing, f"commands the document never shows: {missing}"
    unnamed = sorted({option for options in commands.values() for option in options
                      if not re.search(rf"{re.escape(option)}(?![\w-])", text)})
    assert not unnamed, f"options the document never names: {unnamed}"


def test_the_document_shows_no_command_that_drive_does_not_have():
    text = _bench_document()
    commands = _drive_commands()
    shown = set(re.findall(r"(?:^|[\s`])drive\s+([a-z][a-z-]*)\s+--", text,
                           flags=re.MULTILINE))
    assert shown, "the document shows no command at all"
    assert not shown - set(commands), f"shown but not in drive: {shown - set(commands)}"


def test_the_document_names_every_key_of_an_arm_file():
    from scripts.bench import arms
    text = _bench_document()
    keys = set(arms.SQUAD_KEYS) | set(arms.CLAUDE_CODE_KEYS)
    unnamed = sorted(key for key in keys
                     if not re.search(rf"(?m)(`{re.escape(key)}`|^\s*{re.escape(key)}:)",
                                      text))
    assert not unnamed, f"Arm keys the document never names: {unnamed}"
    for shape in arms.SHAPES:
        assert f"`{shape}`" in text, shape


def test_every_key_of_a_suite_file_is_described_where_the_document_says():
    """The keys a larger suite adds are described in `docs/BENCH.md`; the
    others at the head of the Standing Suite's `suite.yaml`, and the document
    says so. A key that stands in neither place is described nowhere."""
    text = _bench_document()
    standing = (ROOT / "scripts" / "bench" / "suites" / "standing"
                / "suite.yaml").read_text(encoding="utf-8")
    head = "\n".join(line for line in standing.splitlines() if line.startswith("#"))
    assert "head of the Standing Suite's `suite.yaml`" in " ".join(text.split())
    keys = set()
    for name in dir(orders):
        if name.startswith("_") and name.endswith("_KEYS"):
            keys |= set(getattr(orders, name))
    assert {"seed", "frames", "counting", "chain", "may_change", "rule"} <= keys
    nowhere = sorted(key for key in keys
                     if f"`{key}`" not in text and f"`{key}`" not in head
                     and not re.search(rf"(?m)^#\s+{re.escape(key)}\b", head))
    assert not nowhere, f"suite keys described nowhere: {nowhere}"


def test_model_names_stand_only_in_the_rows_of_the_table_of_measured_runs():
    """Which model a profile uses is a deployment value; the document names
    models only in the rows of its table of measured runs, not in the prose
    around it."""
    import yaml
    text = _bench_document()
    prices = yaml.safe_load((ROOT / "config" / "prices.yaml").read_text(encoding="utf-8"))
    models = {str(model) for model in prices["models"]}
    assert models
    start = text.index("### Measured runs of the Standing Suite")
    end = text.index("\n## ", start)
    rows = {index for index, line in enumerate(text.splitlines())
            if line.startswith("| 2026-")
            and start <= text.index(line) < end}
    assert rows, "the table of measured runs has rows"
    outside = "\n".join(line for index, line in enumerate(text.splitlines())
                         if index not in rows)
    named = sorted(model for model in models if model in outside)
    assert not named, f"model ids outside the rows of the measured runs: {named}"


def test_the_table_of_measured_runs_names_a_commit_and_its_sources():
    text = _bench_document()
    start = text.index("### Measured runs of the Standing Suite")
    section = text[start:text.index("\n## ", start)]
    rows = [line for line in section.splitlines() if line.startswith("| 2026-")]
    assert len(rows) >= 10, "a row for every measured run"
    assert "| Cut short by |" in section
    for row in rows:
        assert re.search(r"`[0-9a-f]{7}`|—", row.split("|")[3]), row
    for source in ("report.json", "money.json", "grades/"):
        assert source in section, source


class ReadingForge:
    """A forge that is only read: one pull request and its files."""

    def __init__(self, token, pulls):
        self.token, self.pulls, self.asked = token, pulls, []

    def get_pull(self, owner, repo, number):
        self.asked.append(("get_pull", owner, repo, number))
        if number not in self.pulls:
            from agentctl import forgejo
            raise forgejo.ApiError(f"GET /repos/{owner}/{repo}/pulls/{number} ->"
                                   f" HTTP 404: no such pull, {self.token}")
        return self.pulls[number]

    def pull_files(self, owner, repo, number):
        self.asked.append(("pull_files", owner, repo, number))
        return [{"filename": "zins/rounding.py", "status": "changed",
                 "additions": 12, "deletions": 3},
                {"filename": "tests/test_rounding.py", "status": "added",
                 "additions": 40, "deletions": 0}]


PULLS = {
    3: {"number": 3, "title": "Task 11: half-up rounding", "state": "open",
        "merged": False, "draft": False, "body": "## What changed\n\nRounding.",
        "base": {"ref": "main"}, "head": {"ref": "task-11"}},
    4: {"number": 4, "title": "WIP: Task 12 failed", "state": "open", "merged": False,
        "body": "## Failure Report\n\nThe green gate refused.",
        "base": {"ref": "main"}, "head": {"ref": "task-12"}},
}


def _reading(world):
    owner, _session = ordered(world)
    world.panel.tasks[11].update(state="reviewing", pr_number=3)
    forges = []

    def forge(token):
        forges.append(ReadingForge(token, PULLS))
        return forges[-1]

    owner.deps.forge = forge
    return owner, forges


def test_the_owner_reads_a_pull_request_before_merging_it_and_that_is_no_action(world):
    owner, forges = _reading(world)
    before, allowed = world.log(), list(world.allowed)
    found = owner.pull("zins", 3)
    assert found == {
        "project": "zins", "repository": "bench/bd-zins", "pull": 3, "task": 11,
        "title": "Task 11: half-up rounding", "state": "open", "draft": False,
        "merged": False, "base": "main", "head": "task-11",
        "body": "## What changed\n\nRounding.",
        "files": [{"path": "zins/rounding.py", "status": "changed", "additions": 12,
                   "deletions": 3},
                  {"path": "tests/test_rounding.py", "status": "added",
                   "additions": 40, "deletions": 0}]}
    # It reads, and only that: the pull request and its files, as the owner.
    assert forges[0].token == "owner-token"
    assert forges[0].asked == [("get_pull", "bench", "bd-zins", 3),
                               ("pull_files", "bench", "bd-zins", 3)]
    assert world.log() == before and world.allowed == allowed
    assert world.merged == [] and "owner-token" not in json.dumps(found)


def test_a_draft_is_read_as_one_by_the_rule_the_merge_tool_refuses_it_by(world):
    owner, _forges = _reading(world)
    found = owner.pull("zins", 4)
    assert found["draft"] is True and found["task"] is None
    assert found["body"].startswith("## Failure Report")


def test_a_pull_request_that_cannot_be_read_is_refused_without_the_token(world):
    owner, _forges = _reading(world)
    with pytest.raises(owners.Refused) as refused:
        owner.pull("zins", 9)
    said = str(refused.value)
    assert "pull request #9 of bench/bd-zins cannot be read" in said
    assert "HTTP 404" in said and "owner-token" not in said
    with pytest.raises(owners.Refused, match="the number of one pull request"):
        owner.pull("zins", 0)
    with pytest.raises(record.Refused, match="has no project 'nowhere'"):
        owner.pull("nowhere", 3)


def test_the_pull_command_prints_what_the_owner_reads_and_never_the_token(
        tmp_path, monkeypatch, capsys):
    from scripts.bench import drive

    world = World(tmp_path)
    owner, forges = _reading(world)
    monkeypatch.setattr(drive, "_owner_deps", lambda: owner.deps)
    common = ["--run", "r1", "--results", str(tmp_path), "--project", "zins"]
    assert drive.main(["pull", *common, "--pull", "3"]) == 0
    said = capsys.readouterr().out
    assert said.splitlines()[:2] == [
        "pull request #3 of bench/bd-zins (Task 11): Task 11: half-up rounding",
        "state: open; draft: no; merged: no; base main, head task-11"]
    assert "files (2):" in said
    assert "  changed  zins/rounding.py  +12 -3" in said
    assert "  added  tests/test_rounding.py  +40 -0" in said
    assert said.rstrip().endswith("body:\n## What changed\n\nRounding.")
    assert "owner-token" not in said
    assert drive.main(["pull", *common, "--pull", "4"]) == 0
    said = capsys.readouterr().out
    assert "(no Task of the queue)" in said
    assert ("draft: yes — a draft pull request carries a Failure Report and is never"
            " merged") in said
    assert drive.main(["pull", *common, "--pull", "9"]) == 2
    failed = capsys.readouterr()
    assert "cannot be read" in failed.err and "owner-token" not in failed.err
    assert world.log() == [line for line in world.log() if line["kind"] == "order"]
    # The token is given by name in the environment, never as an argument.
    commands = drive.parser()._subparsers._group_actions[0].choices
    assert "pull" in commands
    assert not any("token" in option for action in commands["pull"]._actions
                   for option in action.option_strings)


def test_a_refused_merge_is_logged_with_the_guards_reason(world):
    owner, session = ordered(world)
    world.panel.tasks[11].update(state="failed", pr_number=5)
    world.merge_refusal = product_merge.MergeRefused("pull #5 is a draft")
    line = owner.merge("zins", 1, 5)
    assert not line["ok"] and line["detail"]["error"] == "pull #5 is a draft"
    assert line["session"] == session, "a refused merge names the plan's session too"
    assert world.merged == []


def test_a_pull_request_of_no_task_of_the_plan_is_not_merged(world):
    owner, session = ordered(world)
    world.panel.task(77, "another-session", state="reviewing", pr_number=9)
    for pull in (9, 404):
        with pytest.raises(owners.Refused, match="belongs to no Task"):
            owner.merge("zins", 1, pull)
    assert world.merged == [] and world.tokens == 0
    assert [row["kind"] for row in world.log()] == ["order"]


def test_a_message_sent_into_a_running_turn_was_not_sent_and_is_not_logged(world):
    owner, session = ordered(world)
    real = world.panel.call

    def busy(method, path, body=None):
        if method == "POST" and path.endswith(("/messages", "/answers")):
            return 409, {"error": "a turn is already running for this session"}
        return real(method, path, body)

    _asked(world, session, "call_1_0")
    world.panel.call = busy
    for act in (lambda: owner.say("zins", 1, "Ja.", kind="yes"),
                lambda: owner.answer("zins", 1, "Zwei.")):
        with pytest.raises(owners.Refused, match="still running"):
            act()
    assert [row["kind"] for row in world.log()] == ["order"]


def test_the_merge_step_sends_one_request_for_one_pull_request():
    calls = []

    def fake(conn, forge, project, number, *, token):
        calls.append((conn, forge, project["slug"], number, token))
        return {"number": number}

    done = merge_step.merge_one("conn", "forge", {"slug": "bd-zins"}, 7,
                                token="t0", merge=fake)
    assert done == {"number": 7}
    assert calls == [("conn", "forge", "bd-zins", 7, "t0")]


@pytest.mark.parametrize("number", [0, -1, True, "7", None, [7, 8]])
def test_the_merge_step_takes_one_number_and_nothing_else(number):
    with pytest.raises(merge_step.Refused, match="one pull request"):
        merge_step.merge_one(None, None, {"slug": "x"}, number, token="t0",
                             merge=lambda *a, **k: pytest.fail("merged"))


def test_the_merge_step_needs_the_owners_token():
    with pytest.raises(merge_step.Refused, match="token"):
        merge_step.merge_one(None, None, {"slug": "x"}, 7, token="",
                             merge=lambda *a, **k: pytest.fail("merged"))


def test_a_busy_forge_is_asked_again_a_bounded_number_of_times_for_the_same_pull():
    asked, slept = [], []

    def busy_twice(conn, forge, project, number, *, token):
        asked.append(number)
        if len(asked) < 3:
            raise product_merge.ForgeBusy("HTTP 405")
        return {"number": number}

    merge_step.merge_one(None, None, {"slug": "x"}, 7, token="t", merge=busy_twice,
                         sleep=slept.append)
    assert asked == [7, 7, 7] and len(slept) == 2

    def always_busy(conn, forge, project, number, *, token):
        asked.append(number)
        raise product_merge.ForgeBusy("HTTP 405")

    asked.clear()
    with pytest.raises(product_merge.ForgeBusy):
        merge_step.merge_one(None, None, {"slug": "x"}, 7, token="t",
                             merge=always_busy, sleep=slept.append)
    assert len(asked) == merge_step.TRIES


def test_a_merge_whose_answer_was_lost_is_not_sent_a_second_time():
    sent = []

    class Forge:
        def get_pull(self, owner, repo, number):
            return {"number": number, "merged": True, "seen": (owner, repo)}

    def lost(conn, forge, project, number, *, token):
        sent.append(number)
        raise product_merge.ForgeBusy("the forge gave no answer")

    done = merge_step.merge_one(None, Forge(), {"slug": "x", "owner": "bench",
                                                "repo": "bd-x"}, 7, token="t",
                                merge=lost, sleep=lambda seconds: pytest.fail("waited"))
    assert sent == [7] and done["merged"] and done["seen"] == ("bench", "bd-x")


def test_a_refusal_of_the_guard_is_not_asked_again():
    asked = []

    def refuse(conn, forge, project, number, *, token):
        asked.append(number)
        raise product_merge.MergeRefused("frozen file changed")

    with pytest.raises(product_merge.MergeRefused):
        merge_step.merge_one(None, None, {"slug": "x"}, 7, token="t", merge=refuse)
    assert asked == [7]


def test_the_merge_step_goes_through_the_humans_own_merge_tool():
    assert merge_step.default_merge() is product_merge.merge


BENCH = ROOT / "scripts" / "bench"


#: The names through which the harness merges: the step, the owner's action
#: that calls it, the human's own tool and the owner's dependency for it.
_MERGING = {"merge_one", "default_merge", "merge"}

#: Everything that runs a body once per item.
_LOOPS = (ast.For, ast.AsyncFor, ast.While, ast.ListComp, ast.SetComp,
          ast.DictComp, ast.GeneratorExp)

#: The calls that apply a function they are handed to every item.
_ITERATORS = {"map", "filter", "starmap"}

#: The one function of the harness whose loop may send a merge: the step's
#: retry of the one pull request it was given.
_RETRY = ("merge_step.py", "merge_one")


def _name_of(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _bound_to(value, names) -> bool:
    """Whether ``value`` is a merging function: one of ``names``, either side of
    an ``or`` or an ``if`` expression, or what a factory among them returns
    (``default_merge()``)."""
    if value is None:
        return False
    if _name_of(value) in names:
        return True
    if isinstance(value, ast.BoolOp):
        return any(_bound_to(operand, names) for operand in value.values)
    if isinstance(value, ast.IfExp):
        return _bound_to(value.body, names) or _bound_to(value.orelse, names)
    return (isinstance(value, ast.Call) and _name_of(value.func) in names
            and not value.args and not value.keywords)


def _is_merging_call(node, names) -> bool:
    return isinstance(node, ast.Call) and (
        _name_of(node.func) in names
        or (_name_of(node.func) in _ITERATORS and bool(node.args)
            and _bound_to(node.args[0], names)))


def _merging_names(modules) -> set:
    """The merging names, and every name bound to one or naming a function of
    the harness that makes a merging call — to a fixed point, across modules."""
    names = set(_MERGING)
    while True:
        before = len(names)
        for _path, tree in modules:
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign) and _bound_to(node.value, names):
                    names.update(_name_of(target) for target in node.targets)
                elif isinstance(node, ast.AnnAssign) and _bound_to(node.value, names):
                    names.add(_name_of(node.target))
                elif (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                      and any(_is_merging_call(inner, names)
                              for inner in ast.walk(node))):
                    names.add(node.name)
        names.discard(None)
        if len(names) == before:
            return names


def _merges_in_a_loop(modules) -> list:
    """``(module, line)`` of every loop, comprehension or ``map`` that reaches a
    merging call — directly, through a name bound to one, or through a function
    of the harness that makes one — outside the step's own retry."""
    names = _merging_names(modules)
    found = []

    def visit(path, node, looped, function):
        if function != _RETRY and isinstance(node, ast.Call):
            through = (_name_of(node.func) in _ITERATORS and bool(node.args)
                       and _bound_to(node.args[0], names))
            if through or (looped and _name_of(node.func) in names):
                found.append((path, node.lineno))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # a definition calls nothing; its body runs where it is called
            function, looped = (path, node.name), False
        inner = looped or isinstance(node, _LOOPS)
        for child in ast.iter_child_nodes(node):
            visit(path, child, inner, function)

    for path, tree in modules:
        visit(path, tree, False, None)
    return found


def _retry_problems(modules) -> list:
    """Inside the step's retry, every merging call sends the pull request the
    step was given: its ``number`` parameter, never bound to anything else."""
    names = _merging_names(modules)
    problems = []
    for path, tree in modules:
        for function in ast.walk(tree):
            if not (isinstance(function, ast.FunctionDef)
                    and (path, function.name) == _RETRY):
                continue
            for node in ast.walk(function):
                rebound = (isinstance(node, (ast.Name, ast.arg))
                           and getattr(node, "id", getattr(node, "arg", None)) == "number"
                           and isinstance(getattr(node, "ctx", None), (ast.Store, ast.Del)))
                if rebound:   # `number = …`, `number += …`, a loop over it
                    problems.append((path, node.lineno, "number is bound again"))
                if _is_merging_call(node, names) and (node.args or node.keywords):
                    # (a call with no argument is the factory, default_merge())
                    sent = node.args[3] if len(node.args) > 3 else None
                    if _name_of(node.func) in _ITERATORS or not (
                            isinstance(sent, ast.Name) and sent.id == "number"):
                        problems.append((path, node.lineno,
                                         "sends another pull request than its number"))
    return problems


def _modules(sources: dict) -> list:
    return [(name, ast.parse(text)) for name, text in sorted(sources.items())]


def test_the_loop_check_finds_a_walk_over_a_plans_pull_requests():
    direct = ("def merge_plan(owner, pulls):\n"
              "    for pull in pulls:\n"
              "        owner.merge('zins', 1, pull)\n")
    assert _merges_in_a_loop(_modules({"a.py": direct})) == [("a.py", 3)]
    listed = "[merge_step.merge_one(c, f, p, n, token=t) for n in numbers]\n"
    assert _merges_in_a_loop(_modules({"a.py": listed})) == [("a.py", 1)]
    alias = ("def walk(owner, pulls):\n"
             "    send = owner.merge\n"
             "    while pulls:\n"
             "        send('zins', 1, pulls.pop())\n")
    assert _merges_in_a_loop(_modules({"a.py": alias})) == [("a.py", 4)]
    mapped = "def walk(owner, pulls):\n    return list(map(owner.merge, pulls))\n"
    assert _merges_in_a_loop(_modules({"a.py": mapped})) == [("a.py", 2)]
    # through a helper of another module of the harness
    helper = {"one.py": "def one(owner, pull):\n    return owner.merge('z', 1, pull)\n",
              "walk.py": "def walk(owner, pulls):\n"
                         "    for pull in pulls:\n"
                         "        one(owner, pull)\n"}
    assert _merges_in_a_loop(_modules(helper)) == [("walk.py", 3)]
    # a loop that never reaches a merge is none
    quiet = "def walk(pulls):\n    for pull in pulls:\n        print(pull)\n"
    assert _merges_in_a_loop(_modules({"a.py": quiet})) == []


def test_the_retry_check_finds_a_step_that_sends_another_pull_request():
    walking = ("def merge_one(conn, forge, project, number, *, token, merge=None):\n"
               "    send = merge\n"
               "    for other in (number, number + 1):\n"
               "        send(conn, forge, project, other, token=token)\n")
    assert _retry_problems(_modules({"merge_step.py": walking})) == [
        ("merge_step.py", 4, "sends another pull request than its number")]
    counting = ("def merge_one(conn, forge, project, number, *, token, merge=None):\n"
                "    while True:\n"
                "        merge(conn, forge, project, number, token=token)\n"
                "        number += 1\n")
    assert _retry_problems(_modules({"merge_step.py": counting})) == [
        ("merge_step.py", 4, "number is bound again")]


def test_nothing_in_the_harness_merges_a_plan_or_sends_its_own_merge_request():
    sources = {path.name: path.read_text(encoding="utf-8")
               for path in sorted(BENCH.glob("*.py"))}
    for name, text in sources.items():
        assert "/pulls/" not in text, f"{name} names /pulls/"
    modules = _modules(sources)
    assert _merges_in_a_loop(modules) == [], (
        "a loop of the harness reaches a merge: one pull request per command")
    assert _retry_problems(modules) == [], (
        "the step's retry sends one pull request, the one it was given")
    step = sources["merge_step.py"]
    assert re.findall(r"^\s*def (\w+)\(", step, flags=re.M) == [
        "default_merge", "merge_one"], (
        "the step and the tool it calls, and no third function")


def test_nothing_in_the_product_can_reach_the_harness():
    for area in ("agentctl", "planner_panel"):
        for path in sorted((ROOT / area).rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            assert "scripts.bench" not in text and "merge_step" not in text, path


# --- a failed Task ---------------------------------------------------------------------------


def test_a_requeue_is_one_decision_and_the_policy_allows_it_once_per_task(world):
    owner, _session = ordered(world)
    world.panel.tasks[11].update(state="failed", failure_reason="matrix: x")
    line = owner.requeue("zins", 1, 11)
    assert (line["kind"], line["group"], line["task"], line["ok"]) == (
        "requeue", "decision", 11, True)
    assert world.panel.tasks[11]["state"] == "queued"
    world.panel.tasks[11]["state"] = "failed"
    before = len(world.panel.calls)
    with pytest.raises(owners.Refused, match="once"):
        owner.requeue("zins", 1, 11)
    assert len(world.panel.calls) == before and world.panel.tasks[11]["state"] == "failed"
    assert [row["kind"] for row in world.log()].count("requeue") == 1


def test_replan_uses_the_products_action_when_it_exists(tmp_path):
    world = World(tmp_path, routes={"replan"})
    owner, session = ordered(world)
    world.panel.tasks[11].update(state="failed", failure_reason="matrix: x")
    line = owner.replan("zins", 1, 11)
    assert world.panel.posts()[-1][0] == "/api/tasks/11/replan"
    assert (line["kind"], line["group"], line["via"]) == (
        "replan", "decision", "product: re-plan")
    assert line["session"] == session


def test_without_it_the_failure_is_carried_by_hand_and_that_is_overhead(world):
    owner, session = ordered(world)
    world.panel.tasks[11].update(
        state="failed", failure_reason="budget: max_turns", title="Zinstage")
    line = owner.replan("zins", 1, 11)
    path, body = world.panel.posts()[-1]
    assert path == f"/tph/sessions/{session}/messages"
    assert "Task 11" in body["content"] and "budget: max_turns" in body["content"]
    assert (line["kind"], line["group"]) == ("carry-failure", "overhead")
    assert "no re-plan" in line["via"] and line["detail"]["wanted"] == "replan"


def test_replan_is_for_a_failed_task(world):
    owner, _session = ordered(world)
    with pytest.raises(owners.Refused, match="parked"):
        owner.replan("zins", 1, 11)


def test_cancelling_a_plan_is_one_decision_whatever_the_product_offers(world):
    owner, session = ordered(world)
    world.panel.task(13, session, state="building", epoch=3)
    world.panel.task(14, session, state="reviewing")
    world.panel.task(15, session, state="done")
    world.panel.tasks[12]["state"] = "failed"
    line = owner.cancel_plan("zins", 1)
    states = {task_id: task["state"] for task_id, task in world.panel.tasks.items()}
    assert states == {11: "cancelled", 12: "cancelled", 13: "building",
                      14: "reviewing", 15: "done"}
    assert world.panel.tasks[13]["stop_requested"] == 3
    assert (line["kind"], line["group"]) == ("cancel-plan", "decision")
    assert line["detail"] == {"cancelled": [11, 12], "stopped": [13], "left": [14]}
    assert "harness" in line["via"]
    assert [row["kind"] for row in world.log()].count("cancel-plan") == 1


def test_cancelling_a_plan_uses_the_products_one_action_when_it_has_it(tmp_path):
    world = World(tmp_path, routes={"cancel"})
    owner, session = ordered(world)
    world.panel.task(13, session, state="building", epoch=3)
    world.panel.task(14, session, state="reviewing")
    line = owner.cancel_plan("zins", 1)
    assert world.panel.posts()[-1] == (f"/api/planning/sessions/{session}/cancel", {})
    assert line["via"] == "product: cancel-plan" and line["ok"]
    # The product's answer, in the shape the harness's own step logs.
    assert line["detail"] == {"cancelled": [11, 12], "stopped": [13], "left": [14]}


def test_giving_up_a_wave_cancels_its_plan_and_records_the_cause(world):
    owner, _session = ordered(world)
    line = owner.give_up("zins", 1, "matrix, three times at the same existing test")
    assert line["kind"] == "cancel-plan" and line["detail"]["gave_up"] is True
    assert line["detail"]["cause"].startswith("matrix")
    assert actions.plan_sums(world.log(), "zins", 1, tasks_merged=0,
                             failed_executions=3)["gave_up"] == [line["detail"]["cause"]]
    with pytest.raises(owners.Refused, match="cause"):
        owner.give_up("zins", 1, " ")


def test_a_cancel_or_a_stop_request_of_one_task_only_tidies_and_is_overhead(world):
    owner, session = ordered(world)
    world.panel.task(13, session, state="building", epoch=2)
    cancelled = owner.cancel("zins", 1, 11)
    stopped = owner.stop("zins", 1, 13)
    assert (cancelled["kind"], cancelled["group"]) == ("cancel", "overhead")
    assert (stopped["kind"], stopped["group"]) == ("stop", "overhead")
    assert world.panel.tasks[11]["state"] == "cancelled"
    assert world.panel.posts()[-1] == ("/api/tasks/13/stop", {"epoch": 2})


# --- what the policy forbids is not offered -----------------------------------------------------


def test_the_owner_has_no_command_that_changes_a_setting_a_limit_or_a_proposal():
    source = (BENCH / "owner.py").read_text(encoding="utf-8")
    for route in ("/api/projects", "/api/settings", "/api/endpoints", "/api/profiles",
                  "/api/skills", "/api/worker-proposals", "/edit", "/unlink",
                  "/revise", "/prove", "/note"):
        assert route not in source, f"owner.py names {route}"
    commands = {name for name in vars(owners.Owner) if not name.startswith("_")}
    assert commands == {"order", "reorder", "archive", "commit", "say", "answer", "go",
                        "approve_protected", "merge", "requeue", "replan",
                        "cancel_plan", "give_up", "cancel", "stop", "seed", "halt",
                        "events", "plan", "pull"}
    # The one that reads the forge reads it, and sends nothing to it.
    reading = source[source.index("    def pull("):source.index(
        "    # --- the repository's own files")]
    assert "get_pull(" in reading and "pull_files(" in reading
    for writing in ("edit_pull", "close_pull", "comment_pull", "create_pull",
                    ".post(", ".patch(", ".put(", ".delete(", "self._line(",
                    "self._begin("):
        assert writing not in reading, writing


def test_every_action_checks_the_stored_policy_first(world):
    owner, _session = ordered(world)
    (world.run.directory / "OWNER-POLICY.md").write_text("anything goes\n")
    before = len(world.panel.calls)
    for act in (lambda: owner.go("zins", 1), lambda: owner.merge("zins", 1, 5),
                lambda: owner.say("zins", 1, "x", kind="yes"),
                lambda: owner.cancel_plan("zins", 1)):
        with pytest.raises(record.Refused, match="Owner Policy"):
            act()
    assert len(world.panel.calls) == before and world.merged == []


# --- the money guard is asked first ---------------------------------------------------------------


def test_an_action_that_can_spend_asks_the_guard_and_is_not_taken_at_the_cap(world):
    owner, session = ordered(world)
    world.panel.tasks[11].update(state="failed", failure_reason="x")
    assert world.allowed == ["order"]
    world.block = "the cap of 8.00 USD for openrouter is reached"
    calls, lines = len(world.panel.calls), len(world.log())
    for act in (lambda: owner.order("abgleich", 1), lambda: owner.go("zins", 1),
                lambda: owner.say("zins", 1, "x", kind="continue"),
                lambda: owner.answer("zins", 1, "x"),
                lambda: owner.requeue("zins", 1, 11),
                lambda: owner.replan("zins", 1, 11),
                lambda: owner.merge("zins", 1, 5)):
        with pytest.raises(owners.money.CapReached, match="cap"):
            act()
    assert len(world.panel.calls) == calls and len(world.log()) == lines
    assert world.merged == []
    # Ending work costs nothing and stays possible.
    assert owner.cancel_plan("zins", 1)["ok"]


def test_the_guards_halt_pauses_the_runs_projects_and_is_no_owner_action(world):
    owner, session = ordered(world)
    line = owner.halt("the cap of 8.00 USD for openrouter is reached")
    assert set(world.panel.control) == {entry["slug"] for entry in PROJECTS.values()}
    assert set(world.panel.control.values()) == {"paused"}
    assert (f"/tph/sessions/{session}/stop", None) in world.panel.posts()
    assert (line["kind"], line["group"]) == ("halt", "guard")
    assert actions.sums(world.log())["overhead"] == 0


# --- the seed --------------------------------------------------------------------------------------


def test_the_seed_is_pushed_as_the_owner_onto_an_empty_repository_and_is_setup(world):
    line = world.owner().seed("zins")
    assert world.remote == orders.seed_files(STANDING.project("zins"))
    assert (line["kind"], line["group"]) == ("seed", "setup")
    (args, auth), = world.pushes
    assert auth and not any("force" in arg for arg in args)
    # Asked again, it finds the seed and pushes nothing.
    assert "already" in world.owner().seed("zins")["via"]
    assert len(world.pushes) == 1


def test_the_seed_is_not_put_over_a_repository_that_holds_something_else(world):
    world.remote = {"README.md": b"another project\n", "src/app.py": b"x = 1\n"}
    with pytest.raises(owners.Refused, match="neither empty nor the seed"):
        world.owner().seed("zins")
    assert world.pushes == []


# --- the panel, over HTTP ----------------------------------------------------------------------------


class _PanelHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _answer(self, status, body, cookie=""):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        if cookie:
            self.send_header("Set-Cookie", f"tomsquad_session={cookie}; HttpOnly; Path=/")
        self.end_headers()
        self.wfile.write(data)

    def _handle(self):
        state = self.server.state
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"null") if length else None
        state["seen"].append((self.command, self.path, body,
                              self.headers.get("X-Requested-With"),
                              self.headers.get("Cookie")))
        if self.path == "/api/login":
            if body == {"password": "pw"}:
                state["logins"] += 1
                return self._answer(200, {"ok": True}, cookie=f"sid{state['logins']}")
            return self._answer(401, {"error": "authentication required"})
        if self.headers.get("Cookie") != f"tomsquad_session=sid{state['logins']}":
            return self._answer(401, {"error": "authentication required"})
        if self.path == "/api/tasks/1/release":
            return self._answer(409, {"ok": False, "error": "Task 1 is done"})
        return self._answer(200, {"path": self.path, "body": body})

    do_GET = do_POST = _handle


@pytest.fixture
def http_panel():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _PanelHandler)
    server.state = {"seen": [], "logins": 0}
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def test_the_panel_client_logs_in_once_and_carries_the_session(http_panel):
    client = panels.Panel(f"http://127.0.0.1:{http_panel.server_address[1]}",
                          password=lambda: "pw")
    assert client.call("GET", "/api/home") == (200, {"path": "/api/home", "body": None})
    status, body = client.call("POST", "/tph/sessions", {"project": "p", "title": "t"})
    assert status == 200 and body["body"] == {"project": "p", "title": "t"}
    seen = http_panel.state["seen"]
    assert [entry[1] for entry in seen] == ["/api/login", "/api/home", "/tph/sessions"]
    assert seen[0][3] == "tomsquad" and seen[2][3] == "tomsquad", (
        "every write carries the header the panel asks for")
    assert seen[1][4] == seen[2][4] == "tomsquad_session=sid1"
    assert http_panel.state["logins"] == 1


def test_a_refusal_of_the_panel_is_an_answer_and_a_lost_session_is_renewed(http_panel):
    client = panels.Panel(f"http://127.0.0.1:{http_panel.server_address[1]}",
                          password=lambda: "pw")
    assert client.call("POST", "/api/tasks/1/release") == (
        409, {"ok": False, "error": "Task 1 is done"})
    http_panel.state["logins"] += 1      # the panel restarted: every session is gone
    assert client.call("GET", "/api/home")[0] == 200
    assert http_panel.state["logins"] == 3


def test_the_panels_address_is_a_deployment_value_with_no_default_here(monkeypatch):
    monkeypatch.delenv(panels.URL_ENV, raising=False)
    with pytest.raises(panels.PanelError, match="BENCH_PANEL_URL is not set"):
        panels.Panel(password=lambda: "pw")
    monkeypatch.setenv(panels.URL_ENV, "http://a-panel.example:1234/")
    assert panels.Panel(password=lambda: "pw").base == "http://a-panel.example:1234"
    source = (BENCH / "panel.py").read_text(encoding="utf-8")
    assert "http://" not in source and "https://" not in source


def test_a_wrong_password_is_said_without_the_password(http_panel):
    client = panels.Panel(f"http://127.0.0.1:{http_panel.server_address[1]}",
                          password=lambda: "not-the-password")
    with pytest.raises(panels.PanelError) as refused:
        client.call("GET", "/api/home")
    assert "not-the-password" not in str(refused.value)
    assert "PANEL_PASSWORD" in str(refused.value)
