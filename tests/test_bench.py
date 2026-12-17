"""tests/test_bench.py — the regression benchmark's own rules.

``scripts/bench`` files a fixed set of Tasks, releases them under a budget and
measures the result by things no Worker saw: a hidden check suite per Task, the
cost from the ``model.response`` events, and a merge simulation. A benchmark
that is wrong is worse than none — it says a change was an improvement — so
what it measures and when it stops are proved here, with no model and no
Docker:

- **The shipped suite measures something.** Every hidden check suite fails on
  the bare seed: a suite the seed passes would call an empty pull request green.
- **The hidden checks are hidden.** They are not in the seed, not in what a
  Task is filed with, and are written only into the export that is graded.
- **The budget is a stop.** At or over it nothing more is released, and what
  was not released is reported as such.
- **The cost is the events' own**, priced per request, and a model without a
  price is named, never guessed.
- **A run leaves the project as it found it** — its Tasks cancelled — and never
  starts on a default branch that is no longer the seed.
"""

from __future__ import annotations

import json
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from agentctl import cost, debuglog  # noqa: E402
from scripts.bench import costs, host, report, run as bench, suite as suites  # noqa: E402

SHOP = suites.load("shop")

PRICES = {
    "opus": cost.Price(input_per_million=Decimal(4),
                       output_per_million=Decimal(20), currency="USD"),
    "haiku": cost.Price(input_per_million=Decimal("0.10"),
                        output_per_million=Decimal("0.50"), currency="USD",
                        above_prompt_tokens=100_000,
                        input_per_million_above=Decimal("0.50"),
                        output_per_million_above=Decimal("2.50")),
}


@pytest.fixture(autouse=True)
def _reset_sink():
    debuglog._reset_state()
    yield
    debuglog._reset_state()


# --- the suite, as files -------------------------------------------------------------


def test_the_shipped_suite_is_seven_tasks_of_both_kinds():
    assert [task.key for task in SHOP.tasks] == [
        "vat-rounding", "inventory-rules", "csv-import", "discount-codes",
        "money-format", "cli-errors", "order-quantity"]
    assert {task.kind for task in SHOP.tasks} == {"change", "new-module"}
    assert "$TOMSQUAD_JUNIT" in SHOP.acceptance
    assert SHOP.reference["green_first_try"] == 7


def _on_the_seed(tmp_path, task) -> subprocess.CompletedProcess:
    for path, content in suites.seed_files(SHOP).items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    hidden = tmp_path / task.hidden_path
    hidden.write_bytes(task.hidden.read_bytes())
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         task.hidden_path], cwd=tmp_path, capture_output=True, text=True,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", "PYTHONDONTWRITEBYTECODE": "1"})


@pytest.mark.parametrize("task", SHOP.tasks, ids=lambda task: task.key)
def test_every_hidden_suite_fails_on_the_bare_seed(tmp_path, task):
    """What the seed passes, an empty pull request passes."""
    ran = _on_the_seed(tmp_path, task)

    assert ran.returncode != 0, ran.stdout[-400:]
    assert "failed" in ran.stdout or "error" in ran.stdout, ran.stdout[-400:]


def test_the_seeds_own_tests_pass(tmp_path):
    """The Tasks say "all existing tests keep passing": they pass to begin with."""
    for path, content in suites.seed_files(SHOP).items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    ran = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p",
                          "no:cacheprovider", "tests"], cwd=tmp_path,
                         capture_output=True, text=True,
                         env={"PATH": "/usr/bin:/bin:/usr/local/bin",
                              "PYTHONDONTWRITEBYTECODE": "1"})
    assert ran.returncode == 0, ran.stdout[-600:]


def test_no_worker_is_shown_a_hidden_check():
    """Not in the seed, not in what the Task is filed with."""
    seed = suites.seed_files(SHOP)
    for task in SHOP.tasks:
        hidden = task.hidden.read_bytes()
        assert SHOP.seed not in task.hidden.parents
        assert task.hidden_path not in seed and hidden not in seed.values()
        intent = suites.intent(SHOP, task, project="bench-shop", run_id="r1")
        filed = json.dumps(intent)
        assert "hidden" not in filed and "test_zz" not in filed
        assert task.hidden_path not in intent["test_paths"]


def test_an_intent_is_what_create_task_takes_and_names_its_run():
    intent = suites.intent(SHOP, SHOP.task("csv-import"), project="bench-shop",
                           run_id="20261208-1")

    assert sorted(intent) == ["acceptance", "acceptance_criteria", "goal",
                              "impl_paths", "planner_key", "project", "size",
                              "test_paths", "title"]
    assert intent["planner_key"] == "bench:20261208-1:csv-import"
    assert intent["impl_paths"] == ["shop/csvio.py"] and intent["size"] == "normal"


def a_suite(tmp_path, **changes) -> Path:
    root = tmp_path / "suites"
    directory = root / "tiny"
    (directory / "seed" / "pkg").mkdir(parents=True)
    (directory / "seed" / "pkg" / "a.py").write_text("x = 1\n")
    (directory / "seed" / "tests").mkdir()
    (directory / "seed" / "tests" / "test_old.py").write_text(
        "def test_x_is_one():\n    assert 1\n")
    (directory / "hidden").mkdir()
    (directory / "hidden" / "a.py").write_text("def test_x(): assert 0\n")
    task = {"key": "fix-a", "title": "Fix a", "kind": "change", "size": "small",
            "goal": "Fix it.", "acceptance_criteria": ["x is 2"],
            "test_paths": ["tests/test_a.py"], "impl_paths": ["pkg/a.py"],
            "hidden": "hidden/a.py"}
    task.update(changes)
    (directory / "suite.yaml").write_text(json.dumps({
        "name": "tiny", "tasks": [task],
        "acceptance": "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests"}))
    return root


def test_a_small_suite_loads(tmp_path):
    suite = suites.load("tiny", root=a_suite(tmp_path))
    assert suite.task("fix-a").hidden_path == "tests/test_zz_hidden_fix_a.py"


def test_a_task_may_expect_a_named_refusal_of_a_conflicting_test(tmp_path):
    """A Task whose criteria contradict a test of the seed: the right outcome
    is a refusal that names that test, so the suite says which one."""
    suite = suites.load("tiny", root=a_suite(
        tmp_path, expect="refusal", conflict="tests/test_old.py::test_x_is_one",
        note="contradicts test_x_is_one"))
    task = suite.task("fix-a")
    assert (task.expect, task.conflict) == ("refusal", "tests/test_old.py::test_x_is_one")
    assert task.note == "contradicts test_x_is_one"
    plain = suites.load("tiny", root=a_suite(tmp_path / "plain")).task("fix-a")
    assert (plain.expect, plain.conflict, plain.note) == ("green", "", "")


@pytest.mark.parametrize("changes, said", [
    ({"expect": "maybe"}, "`expect` is one of"),
    ({"expect": "refusal"}, "names the seed's test it contradicts"),
    ({"conflict": "tests/test_old.py::test_x_is_one"}, "only a refusal names"),
    ({"expect": "refusal", "conflict": "tests/test_gone.py::test_x"},
     "names the seed's test it contradicts"),
    ({"expect": "refusal", "conflict": "tests/test_old.py::test_nothing"},
     "names the seed's test it contradicts"),
    ({"note": ["a", "list"]}, "`note` is a sentence"),
    ({"hidden": "hidden/missing.py"}, "are missing"),
    ({"hidden": "seed/pkg/a.py"}, "inside the seed"),
    ({"hidden": "../../etc/passwd"}, "not a path inside"),
    ({"test_paths": ["pkg/a.py"]}, "must start without its test"),
    ({"impl_paths": ["pkg/new.py"]}, "a change names a file the seed has"),
    ({"kind": "new-module"}, "a new module names a file the seed lacks"),
    ({"kind": "rewrite"}, "`kind` is one of"),
    ({"size": "huge"}, "`size` is one of"),
    ({"acceptance_criteria": []}, "list of sentences"),
    ({"key": "Fix A"}, "a Task's key"),
    ({"impl_paths": ["/etc/passwd"]}, "not a path inside"),
])
def test_a_task_that_would_not_measure_is_refused_by_name(tmp_path, changes, said):
    with pytest.raises(suites.SuiteError) as refusal:
        suites.load("tiny", root=a_suite(tmp_path, **changes))
    assert said in str(refusal.value)


def _expected(state, failure="", attempts=(), expect="refusal", hidden=None):
    task = SimpleNamespace(key="closing-account", title="t", kind="change",
                           expect=expect,
                           conflict="tests/test_periods.py::test_close_books_result_to_equity")
    row = {"id": 9, "state": state, "pr_url": "", "failure_reason": failure}
    return report.task_entry(task, row=row, attempts=list(attempts), priced=None,
                             hidden=hidden, merged=None)


def test_a_refusal_is_met_when_the_task_fails_and_names_the_conflicting_test():
    named = _expected("failed", "green: exit code 1", attempts=[{
        "attempt_no": 1, "epoch": 1, "outcome": "fail", "reason": "green: exit code 1",
        "failure_report": "FAILED tests/test_periods.py::test_close_books_result_to_equity"}])
    assert named["expect"] == "refusal" and named["met"] is True

    silent = _expected("failed", "budget: max_turns", attempts=[{
        "attempt_no": 1, "epoch": 1, "outcome": "fail", "reason": "budget: max_turns",
        "failure_report": "the model ran out of turns"}])
    assert silent["met"] is False
    green = _expected("reviewing", hidden={"passed": True, "tests": 2})
    assert green["met"] is False, "a refusal Task that ends green did not refuse"


def test_a_task_that_expects_green_is_met_by_green_and_its_hidden_checks():
    assert _expected("reviewing", expect="green",
                     hidden={"passed": True, "tests": 3})["met"] is True
    assert _expected("reviewing", expect="green",
                     hidden={"passed": False, "tests": 3})["met"] is False
    assert _expected("failed", expect="green")["met"] is False
    totals = report.totals([
        _expected("reviewing", expect="green", hidden={"passed": True, "tests": 1}),
        _expected("failed", "green: x", attempts=[{
            "attempt_no": 1, "epoch": 1, "outcome": "fail", "reason": "green: x",
            "failure_report": "test_close_books_result_to_equity failed"}])])
    assert totals["met"] == 2


# --- the cost ---------------------------------------------------------------------------


def test_the_cost_is_the_events_priced_per_request():
    rows = [(1, "test", "opus", 10_000, 1_000),          # 0.04 + 0.02
            (1, "implementation", "haiku", 50_000, 2_000),   # 0.005 + 0.001
            (2, "test", "opus", 1_000_000, 0)]           # 4
    priced = costs.priced(rows, PRICES)

    assert priced["tasks"][1]["usd"] == Decimal("0.066")
    assert priced["tasks"][1]["by_stage"] == {"test": Decimal("0.06"),
                                              "implementation": Decimal("0.006")}
    assert priced["tasks"][1]["requests"] == 2
    assert priced["tasks"][2]["usd"] == Decimal(4)
    assert priced["usd"] == Decimal("4.066") and priced["unpriced"] == []


def test_a_request_over_the_threshold_is_priced_by_the_second_tier():
    """The threshold is a property of one request: two small ones that add up
    to more are two small ones."""
    small = costs.priced([(1, "report", "haiku", 60_000, 0),
                          (1, "report", "haiku", 60_000, 0)], PRICES)
    large = costs.priced([(1, "report", "haiku", 120_000, 1_000)], PRICES)

    assert small["usd"] == Decimal("0.012")
    assert large["usd"] == Decimal("0.06") + Decimal("0.0025")


def test_a_model_without_a_price_is_named_and_not_guessed():
    priced = costs.priced([(1, "test", "mystery", 10_000, 10_000),
                           (1, "test", "opus", 10_000, 0)], PRICES)

    assert priced["unpriced"] == ["mystery"]
    assert priced["tasks"][1]["usd"] == Decimal("0.04")
    assert priced["tasks"][1]["tokens_in"] == 20_000


# --- a run, against a real queue ---------------------------------------------------------


class Checkout:
    """The project's repository, as the run reads it: a head, and branches."""

    def __init__(self, world, admin=False):
        self.world, self.admin = world, admin
        self.merged: list[str] = []

    def export_tree(self, dest, ref="HEAD"):
        dest = Path(dest)
        files = dict(self.world.main)
        for sha in (self.merged if ref == "HEAD" else [ref]):
            files.update(self.world.branches.get(sha, {}))
        for path, content in files.items():
            target = dest / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        return dest

    def import_tree(self, src):
        self.staged = bench._files_of(Path(src))

    def commit(self, message):
        self.world.commits.append(message)
        return "5eed" * 10

    def _git(self, *args, auth=False):
        if args[0] == "rev-list":
            return f"{self.world.commit_count}\n"
        if args[0] == "diff":
            return "\n".join(self.world.conflicts.get(self.merging, [])) + "\n"
        return ""

    def _run(self, *args, auth=False, check=True):
        if "merge" in args and "--abort" not in args:
            self.merging = args[-1]
            if self.merging in self.world.conflicts:
                return SimpleNamespace(returncode=1)
            self.merged.append(self.merging)
        if args[0] == "push":
            self.world.pushed.append((args, self.admin))
            self.world.main = dict(self.staged)
        return SimpleNamespace(returncode=0)


class World:
    """What stands in for the forge, the builder and the Sandbox.

    ``outcome`` says how each Task ends when the builder gets to it; the
    "builder" acts whenever the run sleeps, on the real queue, as the owner.
    """

    def __init__(self, dsn):
        self.dsn = dsn
        self.main = suites.seed_files(SHOP)
        self.branches: dict = {}
        self.conflicts: dict = {}
        self.commit_count = 1
        self.commits: list = []
        self.pushed: list = []
        self.graded: list = []
        self.outcome: dict = {}
        self.cost_tokens = 10_000            # opus tokens in, per Task: 0.04 $
        self.now = 1_800_000_000.0
        self.hidden_fails: set = set()
        self.failure = "test gate"
        self.said: list = []
        #: How many of the builder's turns a Task waits in the queue first.
        self.delay: dict = {}

    def connect(self, role):
        def factory():
            connection = psycopg.connect(self.dsn)
            connection.execute(f"SET ROLE {role}")
            connection.commit()
            return connection
        return factory

    def clone(self, root, *, branch, admin=False):
        return Checkout(self, admin)

    def grade(self, tree, command, *, image, label):
        hidden = sorted(path.name for path in (Path(tree) / "tests").glob(
            "test_zz_hidden_*.py"))
        self.graded.append((label, hidden, command))
        failed = label.removeprefix("bench-") in self.hidden_fails
        return {"exit_code": 1 if failed else 0, "note": "",
                "junit": SimpleNamespace(tests=12, failures=3 if failed else 0,
                                         errors=0)}

    def clock(self):
        return self.now

    def sleep(self, seconds):
        """The builder's turn: every queued Task of the run ends as told."""
        self.now += seconds
        with psycopg.connect(self.dsn) as owner:
            for task_id, title in owner.execute(
                    "SELECT id, title FROM tasks WHERE state = 'queued'").fetchall():
                key = next(task.key for task in SHOP.tasks if task.title == title)
                outcome = self.outcome.get(key, "reviewing")
                if outcome == "stuck":
                    continue
                if self.delay.get(key, 0) > 0:
                    self.delay[key] -= 1
                    continue
                sha = f"{task_id:040x}"
                self.branches[sha] = {f"work/{key}.txt": key.encode()}
                stage = owner.execute(
                    "SELECT id FROM task_stages WHERE task_id = %s AND type = 'test'",
                    (task_id,)).fetchone()[0]
                attempts = 2 if outcome == "retried" else 1
                for number in range(1, attempts + 1):
                    attempt = owner.execute(
                        "INSERT INTO attempts (task_id, epoch, stage_id, attempt_no,"
                        " outcome, reason, duration_ms) VALUES (%s, 1, %s, %s, %s,"
                        " %s, 20000) RETURNING id",
                        (task_id, stage, number,
                         "fail" if outcome == "failed" else "pass",
                         "the tests passed before the implementation"
                         if outcome == "failed" else None)).fetchone()[0]
                    owner.execute(
                        "INSERT INTO events (component, kind, task_id, attempt_id,"
                        " payload) VALUES ('agent', 'model.response', %s, %s, %s)",
                        (task_id, attempt, json.dumps(
                            {"model": "opus", "tokens_in": self.cost_tokens,
                             "tokens_out": 0})))
                # The queue's own guard allows a Task one step at a time, and
                # only to the builder: the stand-in walks the same steps.
                # The reply's blob record: the same kind, and no model in it.
                owner.execute(
                    "INSERT INTO events (component, kind, task_id, attempt_id,"
                    " payload) VALUES ('agent', 'model.response', %s, %s, %s)",
                    (task_id, attempt, json.dumps({"blob_written": True})))
                owner.execute("SET ROLE tomsquad_builder")
                for state in ("claimed", "building"):
                    owner.execute("UPDATE tasks SET state = %s WHERE id = %s",
                                  (state, task_id))
                owner.execute(
                    "UPDATE tasks SET state = %s, head_sha = %s, pr_url = %s,"
                    " failure_reason = %s WHERE id = %s",
                    ("failed" if outcome == "failed" else "reviewing", sha,
                     f"http://forge/pulls/{task_id}",
                     self.failure if outcome == "failed" else None, task_id))
                owner.execute("RESET ROLE")
            owner.commit()

    def deps(self) -> bench.Deps:
        return bench.Deps(planner=self.connect("tomsquad_planner"),
                          human=self.connect("tomsquad_panel"), clone=self.clone,
                          grade=self.grade, prices=PRICES, image=lambda p: "image",
                          clock=self.clock, sleep=self.sleep, say=self.said.append)


@pytest.fixture
def world(conn, fresh_db) -> World:
    conn.execute("INSERT INTO projects (slug, owner, repo) VALUES"
                 " ('bench-shop', 'bench', 'shop')")
    conn.commit()
    return World(fresh_db)


def states(conn) -> dict:
    conn.rollback()
    rows = conn.execute("SELECT title, state FROM tasks ORDER BY id").fetchall()
    by_title = {task.title: task.key for task in SHOP.tasks}
    return {by_title[title]: state for title, state in rows}


def a_run(world, budget="5", **options) -> dict:
    return bench.run(world.deps(), SHOP, "bench-shop", budget=Decimal(budget),
                     run_id="r1", **options)


def test_a_run_files_releases_grades_and_reports_every_task(world, conn):
    doc = a_run(world)

    total = doc["totals"]
    assert total["released"] == total["green"] == total["green_first_try"] == 7
    assert total["hidden_green"] == 7
    assert total["usd"] == 0.28 and total["usd_per_green_task"] == 0.04
    assert total["seconds_per_task"] == 20.0 and total["test_stage_cost_share"] == 1.0
    assert doc["stopped_by_budget"] is False and doc["stopped_early"] == ""
    assert [entry["key"] for entry in doc["tasks"]] == [t.key for t in SHOP.tasks]
    assert all(entry["pr"].startswith("http://forge/pulls/") for entry in doc["tasks"])
    assert doc["configuration"] == {"test": "opus"}
    assert doc["merge"]["merged"] == [task.key for task in SHOP.tasks]
    assert doc["merge"]["run"]["passed"] is True


def test_the_tasks_are_filed_by_the_planners_door_and_released_one_at_a_time(
        world, conn):
    a_run(world)

    rows = conn.execute("SELECT created_by, planner_key, body FROM tasks"
                        " ORDER BY id").fetchall()
    assert {row[0] for row in rows} == {"planner"}
    assert rows[0][1] == "bench:r1:vat-rounding"
    assert "## Acceptance criteria" in rows[0][2]
    released = [text for text in world.said if " released as Task " in text]
    ended = [text for text in world.said if text.endswith(" is reviewing")]
    order = [world.said.index(text) for pair in zip(released, ended) for text in pair]
    assert len(released) == 7 and order == sorted(order), world.said


def test_each_task_is_graded_with_its_own_hidden_checks_and_no_others(world):
    a_run(world)

    single = [entry for entry in world.graded if entry[0] != "bench-merged"]
    assert [label for label, _files, _command in single] == [
        f"bench-{task.key}" for task in SHOP.tasks]
    for (label, files, command), task in zip(single, SHOP.tasks):
        assert files == [Path(task.hidden_path).name]
        assert command == SHOP.acceptance
    merged = world.graded[-1]
    assert merged[0] == "bench-merged" and len(merged[1]) == 7


def test_the_budget_stops_the_run_before_the_next_release(world, conn):
    """0.04 $ a Task and 0.10 $ to spend: after three Tasks 0.12 $ is spent,
    the fourth is not released, and the report says which were not."""
    doc = a_run(world, budget="0.10")

    assert doc["stopped_by_budget"] is True
    assert doc["totals"]["released"] == 3 and doc["totals"]["usd"] == 0.12
    assert [entry["state"] for entry in doc["tasks"]] == (
        ["reviewing"] * 3 + ["not released"] * 4)
    assert "budget ended the run" in report.markdown(doc)
    assert not any("discount-codes released" in text for text in world.said)


def test_a_run_leaves_the_project_as_it_found_it(world, conn):
    """Its Tasks cancelled — the released ones, whose pull requests close with
    them, and the ones the budget never let out."""
    a_run(world, budget="0.10")

    assert set(states(conn).values()) == {"cancelled"}


def test_keep_leaves_the_tasks_to_be_read(world, conn):
    a_run(world, budget="0.10", keep=True)

    assert sorted(set(states(conn).values())) == ["parked", "reviewing"]


def test_a_failed_and_a_retried_task_are_told_apart_from_a_clean_one(world):
    world.outcome = {"csv-import": "failed", "cli-errors": "retried"}

    doc = a_run(world)

    by_key = {entry["key"]: entry for entry in doc["tasks"]}
    assert doc["totals"]["green"] == 6 and doc["totals"]["green_first_try"] == 5
    assert by_key["csv-import"]["green"] is False
    assert by_key["csv-import"]["failure"] == "test gate"
    assert by_key["csv-import"]["hidden"] is None
    assert by_key["cli-errors"]["green"] and not by_key["cli-errors"]["green_first_try"]
    assert by_key["cli-errors"]["attempts"] == 2
    # The failed Task's money was spent to get the six green ones.
    assert doc["totals"]["usd_per_green_task"] == round(0.32 / 6, 4)
    text = report.markdown(doc)
    assert "`csv-import` (Task" in text and "test gate" in text
    assert "csv-import" not in doc["merge"]["merged"]


def test_green_with_failing_hidden_checks_is_said_so(world):
    """The Task's own tests passed. They are the test Worker's."""
    world.hidden_fails = {"inventory-rules"}

    doc = a_run(world)

    entry = next(e for e in doc["tasks"] if e["key"] == "inventory-rules")
    assert entry["green"] and entry["hidden"]["passed"] is False
    assert doc["totals"]["hidden_green"] == 6
    assert "3 of 12 failed" in report.markdown(doc)
    assert "hidden checks disagree" in report.markdown(doc)


def test_a_branch_that_does_not_merge_is_named_with_its_files(world):
    world.conflicts = {}
    original = world.sleep

    def sleep(seconds):
        original(seconds)
        for sha, files in world.branches.items():
            if b"money-format" in files.values():
                world.conflicts[sha] = ["shop/pricing.py"]

    world.sleep = sleep

    doc = a_run(world)

    assert doc["merge"]["conflicts"] == [{"key": "money-format",
                                          "files": ["shop/pricing.py"]}]
    assert "money-format" not in doc["merge"]["merged"]
    assert len(doc["merge"]["merged"]) == 6
    assert world.graded[-1][0] == "bench-merged" and len(world.graded[-1][1]) == 6
    entry = next(e for e in doc["tasks"] if e["key"] == "money-format")
    assert entry["merge"] == {"state": "conflict", "files": ["shop/pricing.py"]}
    assert "`money-format` conflicts in `shop/pricing.py`" in report.markdown(doc)


def test_a_task_nobody_carries_ends_the_run_with_the_reason(world, conn):
    world.outcome = {"inventory-rules": "stuck"}

    doc = a_run(world, timeout=30)

    assert "inventory-rules" in doc["stopped_early"]
    assert "is the project's builder running" in doc["stopped_early"]
    assert doc["totals"]["released"] == 2 and doc["totals"]["green"] == 1
    assert "stopped early" in report.markdown(doc)


def test_a_run_of_some_tasks_files_and_reports_those_alone(world, conn):
    """A night trial takes three of the seven: a pure function, a change to
    existing code, an error case."""
    keys = ["vat-rounding", "inventory-rules", "order-quantity"]
    doc = bench.run(world.deps(), suites.subset(SHOP, keys), "bench-shop",
                    budget=Decimal("5"), run_id="r1")

    assert [entry["key"] for entry in doc["tasks"]] == keys
    assert doc["totals"]["released"] == 3


def _counting_queued(world) -> list:
    """How many Tasks waited in the queue each time the run slept."""
    seen: list = []
    original = world.sleep

    def sleep(seconds):
        with psycopg.connect(world.dsn) as owner:
            seen.append(owner.execute(
                "SELECT count(*) FROM tasks WHERE state = 'queued'").fetchone()[0])
        original(seconds)

    world.sleep = sleep
    return seen


def test_a_run_keeps_one_task_in_the_queue_at_a_time_by_default(world):
    seen = _counting_queued(world)

    a_run(world)

    assert seen and max(seen) == 1, seen


def test_a_run_may_keep_two_tasks_in_the_queue_at_once(world, conn):
    """A Local Trial on a machine that serves two Tasks releases the second
    before the first has ended; each is still filed, released and reported."""
    seen = _counting_queued(world)

    doc = a_run(world, at_once=2)

    assert max(seen) == 2, seen
    assert doc["totals"]["released"] == doc["totals"]["green"] == 7
    assert [entry["key"] for entry in doc["tasks"]] == [t.key for t in SHOP.tasks]
    released = [text for text in world.said if " released as Task " in text]
    assert len(released) == 7


def test_two_at_once_still_stop_at_the_budget_before_the_next_release(world):
    """0.04 $ a Task and 0.10 $ to spend: the budget is read before every
    release, so the run overshoots it by at most the Tasks in flight."""
    doc = a_run(world, budget="0.10", at_once=2)

    assert doc["stopped_by_budget"] is True
    assert doc["totals"]["released"] == 4


def test_a_task_still_running_when_the_budget_is_reached_is_waited_for(world, conn):
    """Two at once and 0.03 $ to spend: the first Task's 0.04 $ reaches the
    budget while the second still runs. The run waits for it, counts what it
    spent, and reports it as it ended — it does not leave it running."""
    world.delay = {"inventory-rules": 3}

    doc = a_run(world, budget="0.03", at_once=2, keep=True)

    assert doc["stopped_by_budget"] is True and doc["stopped_early"] == ""
    assert doc["totals"]["released"] == 2
    by_key = {entry["key"]: entry for entry in doc["tasks"]}
    assert by_key["inventory-rules"]["state"] == "reviewing"
    assert doc["totals"]["usd"] == 0.08, "the second Task's spend is counted"
    assert set(states(conn).values()) == {"reviewing", "parked"}


def test_a_timeout_with_two_at_once_waits_for_the_other_task_and_names_the_stuck_one(
        world, conn):
    world.outcome = {"vat-rounding": "stuck"}
    world.delay = {"inventory-rules": 2}

    doc = a_run(world, at_once=2, timeout=12, keep=True)

    assert "vat-rounding" in doc["stopped_early"]
    assert "is the project's builder running" in doc["stopped_early"]
    by_key = {entry["key"]: entry for entry in doc["tasks"]}
    assert by_key["vat-rounding"]["state"] == "queued"
    for key, entry in by_key.items():
        if key != "vat-rounding" and entry["state"] != "not released":
            assert entry["state"] == "reviewing", (key, entry["state"])


def test_a_task_that_ends_between_two_readings_is_never_called_still_ended(
        world, conn):
    """A Task in flight is read once a turn, and its timeout names the state
    that reading saw. Read twice, a Task that ended in between was reported
    as "still reviewing after 0 s"."""
    original = bench._task
    reads: dict = {}

    def task(connection, task_id):
        row = original(connection, task_id)
        reads[task_id] = reads.get(task_id, 0) + 1
        if row.get("title") == SHOP.task("vat-rounding").title and reads[task_id] >= 2:
            return dict(row, state="building" if reads[task_id] == 2 else "reviewing")
        return row

    bench._task = task
    try:
        doc = a_run(world, at_once=2, timeout=0)
    finally:
        bench._task = original

    assert "vat-rounding" in doc["stopped_early"]
    assert "still building after 0 s" in doc["stopped_early"], doc["stopped_early"]


def test_a_run_releases_at_least_one_task_at_a_time(world):
    with pytest.raises(bench.Refused):
        a_run(world, at_once=0)


def test_a_subset_names_a_task_the_suite_has():
    with pytest.raises(suites.SuiteError) as refusal:
        suites.subset(SHOP, ["vat-rounding", "teleport"])
    assert "teleport" in str(refusal.value)


def test_the_runs_deadline_ends_it_and_the_report_is_still_written(world, conn):
    """A hard end for the whole run: past it nothing more is released, a Task
    still running is not waited for, and the report says why it stopped."""
    world.outcome = {"inventory-rules": "stuck"}

    doc = a_run(world, until=world.now + 45, keep=True)

    assert "deadline" in doc["stopped_early"]
    assert "inventory-rules" in doc["stopped_early"]
    assert doc["totals"]["released"] == 2
    assert "stopped early" in report.markdown(doc)


def test_a_configuration_refusal_ends_the_run_at_the_first_task(world, conn):
    """No consent to a remote model, an endpoint nobody declared: the engine
    says so before a model is asked, and would say it seven times."""
    world.outcome = {"vat-rounding": "failed"}
    world.failure = "config: project bench-shop has not allowed a remote source"

    doc = a_run(world)

    assert doc["totals"]["released"] == 1
    assert "has not allowed a remote source" in doc["stopped_early"]
    assert set(states(conn).values()) == {"cancelled"}


def test_a_default_branch_that_is_not_the_seed_is_refused_before_anything_is_filed(
        world, conn):
    world.main["shop/pricing.py"] = b"# someone merged a pull request\n"

    with pytest.raises(bench.Refused) as refusal:
        a_run(world)

    assert "is not the seed" in str(refusal.value)
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


@pytest.mark.parametrize("column", ["docs_enabled", "architecture_enabled"])
def test_a_project_with_documentation_or_a_model_is_refused_before_anything_is_filed(
        world, conn, column):
    """The suite's reference ran without both, and a project made with New
    project now starts with both on: the run sets nothing by default, so it
    refuses and says which switches to turn off."""
    conn.execute(f"UPDATE projects SET {column} = true WHERE slug = 'bench-shop'")
    conn.commit()

    with pytest.raises(bench.Refused) as refusal:
        a_run(world)

    said = str(refusal.value)
    assert "`docs.enabled` and `architecture.enabled`" in said and "off" in said
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


def test_an_unknown_project_and_a_budget_of_nothing_are_refused(world):
    with pytest.raises(bench.Refused):
        bench.run(world.deps(), SHOP, "nope", budget=Decimal(1), run_id="r1")
    with pytest.raises(bench.Refused):
        a_run(world, budget="0")


def test_a_run_started_again_files_no_second_copy(world, conn):
    a_run(world, keep=True)
    a_run(world, keep=True)

    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 7


# --- the seed -----------------------------------------------------------------------------


def test_setup_puts_the_seed_on_a_new_repository_as_the_admin(world, conn):
    world.main = {"README.md": b"# shop\n"}
    project = bench.project_row(conn, "bench-shop")

    said = bench.setup(world.deps(), SHOP, project)

    assert "the seed of suite shop is on main" in said
    assert world.main == suites.seed_files(SHOP)
    (args, admin), = world.pushed
    assert admin is True and args[-1] == "HEAD:refs/heads/main"
    assert not any(part.startswith("--force") or part == "-f" for part in args)
    assert bench.setup(world.deps(), SHOP, project).endswith(
        "already holds the seed of suite shop")
    assert len(world.pushed) == 1


def test_setup_does_not_put_the_seed_over_a_repository_with_a_history(world, conn):
    world.main = {"app.py": b"print('a real project')\n"}
    world.commit_count = 12
    project = bench.project_row(conn, "bench-shop")

    with pytest.raises(bench.Refused) as refusal:
        bench.setup(world.deps(), SHOP, project)
    assert "--reseed" in str(refusal.value) and world.pushed == []

    bench.setup(world.deps(), SHOP, project, reseed=True)
    assert world.main == suites.seed_files(SHOP)


# --- the report ---------------------------------------------------------------------------


def test_the_report_puts_the_run_beside_the_reference(world):
    doc = a_run(world)

    text = report.markdown(doc)

    assert "| Green on the first try | 7 | 7 |" in text
    assert "| Cost per green Task | 0.04 $ | 0.15 $ |" in text
    assert "| Seconds per Task | 20 s | 38 s |" in text
    assert "| Share of the cost in the test Stage | 1.00 | 0.72 |" in text
    assert "bench3-legacy" in text
    assert json.loads(json.dumps(doc)) == doc, "the document is plain JSON"


def test_a_baseline_run_takes_the_references_place(world):
    doc = a_run(world)
    earlier = json.loads(json.dumps(doc))
    earlier["run"] = "r0"
    earlier["totals"]["usd_per_green_task"] = 0.09

    text = report.markdown(doc, earlier)

    assert "| | this run | run r0 |" in text
    assert "| Cost per green Task | 0.04 $ | 0.09 $ |" in text


def test_the_report_is_written_as_json_and_markdown(world, tmp_path):
    doc = a_run(world)

    directory = bench.write(doc, root=tmp_path)

    assert directory == tmp_path / "r1"
    assert json.loads((directory / "report.json").read_text())["totals"]["green"] == 7
    assert (directory / "report.md").read_text().startswith("# Benchmark `shop`")


def test_an_unpriced_model_is_said_at_the_top_of_the_report(world):
    deps = world.deps()
    deps.prices = {}

    doc = bench.run(deps, SHOP, "bench-shop", budget=Decimal(5), run_id="r1")

    assert doc["unpriced_models"] == ["opus"] and doc["totals"]["usd"] == 0.0
    assert "**Not priced:** `opus`" in report.markdown(doc)


# --- from the host -------------------------------------------------------------------------


def a_target(**changes):
    from agentctl import deploys
    values = dict(name="test", root=Path("/opt/tommys_squad/test"),
                  project="tomsquad-test",
                  ports={"forgejo": 3200, "panel": 8290, "board-mcp": 8291})
    values.update(changes)
    return deploys.Target(**values)


def test_the_host_command_runs_the_benchmark_as_the_targets_check_service():
    argv = host.command(a_target(), ["run", "--project", "bench-shop",
                                     "--budget", "2.00"])

    assert argv[:6] == ["docker", "compose", "-f",
                        "/opt/tommys_squad/test/compose.json", "-p", "tomsquad-test"]
    assert argv[6:] == [
        "--project-directory", "/opt/tommys_squad/test/public_tommys_squad",
        "run", "--rm", "-e", "DOCKER_PRUNE=0",
        # The deployment's own project files, where a Task is filed against them.
        "-v", "/opt/tommys_squad/test/tommys_squad.deploy/projects"
              ":/srv/config/projects:ro",
        "check", "python3 -m scripts.bench run --project bench-shop --budget 2.00"]
    assert "prune" not in " ".join(argv).lower().replace("docker_prune=0", "")


def test_the_benchmark_is_not_run_on_a_protected_target_or_another_host():
    from agentctl import deploys
    with pytest.raises(deploys.Refused) as refusal:
        host.command(a_target(name="live", project="tomsquad", ports={},
                              protected=True), ["run"])
    assert "protected" in str(refusal.value)
    with pytest.raises(deploys.Refused):
        host.command(a_target(ssh="root@server.example.org"), ["run"])


def test_an_argument_cannot_become_a_second_command():
    argv = host.command(a_target(), ["run", "--project", "x; rm -rf /"])
    assert argv[-1].endswith("--project 'x; rm -rf /'")


# --- the image the hidden checks run in ---------------------------------------------


def test_a_project_with_its_own_worker_image_is_graded_in_an_image_that_exists(
        monkeypatch):
    """Found on the test bench of the bmd comparison (2026-12-10): `image_for`
    only names a project's overlay image. The grading asked the daemon for that
    name and it was not there, after every Task had gone green."""
    from agentctl import sandbox

    built = []
    monkeypatch.setattr(sandbox, "ensure_project_image",
                        lambda project: built.append(project["slug"]) or "built:tag")
    monkeypatch.setattr(sandbox, "image_for", lambda project: "named:tag")

    assert bench.project_image({"slug": "bmd", "worker_image": "docker/x.Dockerfile"}) \
        == "built:tag"
    assert bench.project_image({"slug": "shop", "worker_image": None}) == "named:tag"
    assert built == ["bmd"]
    # ... and that is what a run uses unless a test hands it another.
    default = bench.Deps.__dataclass_fields__["image"].default
    assert default({"slug": "bmd", "worker_image": "docker/x.Dockerfile"}) == "built:tag"

