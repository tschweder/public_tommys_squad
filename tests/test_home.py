"""tests/test_home.py — the home page: every project, on one screen.

Every other view answers for one project. ``GET /api/home`` answers the
question a person opens the panel with — is there anything I have to do, and
is anything wrong — across all of them, from what the queue and the
deployment's own records already hold. Proved here on a real queue:

- **Needs you** names each waiting thing once: the pull requests to merge, the
  failed Tasks with their reason, the Tasks that cannot start with what blocks
  them, the open Tasks that would collide at the merge — but not two a
  Blocking Relation orders — and the proposals waiting for a decision.
- **It crosses projects**, and a project whose file is gone is not on it.
- **Cost** is the cost module's own arithmetic, and a Task with no priced
  token is not among the dearest.
- **System** reads the deploy runner's record; the page asks nobody.
- **It is a read**: a GET, behind the session, that writes no row.
"""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import debuglog, deploys  # noqa: E402
from planner_panel import app, routes  # noqa: E402
from planner_panel.routes import deploy as deploy_routes  # noqa: E402
from planner_panel.routes import home as home_routes  # noqa: E402
from planner_panel.routes import metrics as metrics_routes  # noqa: E402


@pytest.fixture(autouse=True)
def _surroundings(monkeypatch, tmp_path):
    """No debug sink, no deploy record but the test's own, and one price."""
    debuglog._reset_state()
    monkeypatch.delenv("AGENTCTL_DEBUG", raising=False)
    monkeypatch.setattr(deploy_routes, "DIRECTORY", str(tmp_path / "deploys"))
    prices = tmp_path / "prices.yaml"
    prices.write_text("models:\n  opus:\n    input_per_million: 4\n"
                      "    output_per_million: 20\n    currency: USD\n",
                      encoding="utf-8")
    monkeypatch.setattr(metrics_routes, "PRICES_PATH", prices)
    yield
    debuglog._reset_state()


@contextmanager
def _db(connection):
    yield connection


def home(conn, *, session="test-session"):
    router = app.Router()
    home_routes.register(router, routes.Deps(db=lambda: _db(conn)))
    response = router.dispatch(app.Request(
        method="GET", path="/api/home", session=session,
        headers={"x-requested-with": "tomsquad"}))
    return response


def body(conn) -> dict:
    response = home(conn)
    assert response.status == 200, response.body
    return json.loads(response.body.decode("utf-8"))


# --- seeding ---------------------------------------------------------------------


def a_project(conn, slug="shop") -> int:
    project = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]
    conn.commit()
    return project


def a_task(conn, project, *, state="parked", title="a task", paths=(),
           reason=None, pr=None) -> int:
    task = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state,"
        " failure_reason, pr_number, pr_url) VALUES (%s, %s, 'true', 'planner',"
        " %s, %s, %s, %s) RETURNING id",
        (project, title, state, reason, pr,
         None if pr is None else f"http://forge/pulls/{pr}")).fetchone()[0]
    if paths:
        stage = conn.execute(
            "INSERT INTO task_stages (task_id, ordinal, type) VALUES"
            " (%s, 2, 'implementation') RETURNING id", (task,)).fetchone()[0]
        conn.execute(
            "INSERT INTO task_workers (stage_id, ordinal, profile, paths) VALUES"
            " (%s, 1, 'implementer', %s)", (stage, list(paths)))
    conn.commit()
    return task


def blocked_by(conn, blocked, blocker) -> None:
    conn.execute("INSERT INTO task_dependencies (blocker_id, blocked_id)"
                 " VALUES (%s, %s)", (blocker, blocked))
    conn.commit()


def an_attempt(conn, task, *, tokens_in, days_ago=0, model="opus") -> None:
    conn.execute(
        "INSERT INTO attempts (task_id, epoch, attempt_no, outcome, model_id,"
        " tokens_in, tokens_out, finished_at) VALUES (%s, 1, 1, 'pass', %s, %s, 0,"
        " now() - make_interval(days => %s))", (task, model, tokens_in, days_ago))
    conn.commit()


# --- needs you -------------------------------------------------------------------


def test_an_empty_deployment_answers_every_block_with_nothing_in_it(conn):
    answer = body(conn)

    assert sorted(answer) == ["cost", "needs_you", "projects", "running", "system"]
    needs = answer["needs_you"]
    for name in ("to_merge", "failed", "blocked", "conflicts"):
        assert needs[name] == {"count": 0, "items": []}
    assert needs["approvals"] == {"skills": 0, "workers": 0, "settings": 0, "total": 0}
    assert answer["running"] == {"tasks": [], "queued": 0, "builders_down": []}
    assert answer["cost"]["today"] == {} and answer["cost"]["top_tasks"] == []
    assert answer["system"]["deploy"] is None and answer["system"]["ci"] is None


def test_what_waits_for_a_person_is_named_across_projects(conn):
    shop, blog = a_project(conn, "shop"), a_project(conn, "blog")
    merge = a_task(conn, shop, state="reviewing", title="Add discounts", pr=7)
    failed = a_task(conn, blog, state="failed", title="Fix the feed",
                    reason="implementation gate: 2 tests failed")
    a_task(conn, shop, state="done", title="finished")
    a_task(conn, shop, state="parked", title="waits for a release only")

    needs = body(conn)["needs_you"]

    assert needs["to_merge"]["count"] == 1
    item = needs["to_merge"]["items"][0]
    assert (item["task"], item["project"], item["title"]) == (merge, "shop",
                                                              "Add discounts")
    assert item["pr_number"] == 7 and item["pr_url"] == "http://forge/pulls/7"
    assert item["since"]
    assert needs["failed"]["items"] == [{
        "task": failed, "project": "blog", "title": "Fix the feed",
        "pr_number": None, "pr_url": None,
        "reason": "implementation gate: 2 tests failed",
        "since": needs["failed"]["items"][0]["since"]}]
    assert needs["blocked"]["count"] == 0


def test_a_task_that_cannot_start_names_what_blocks_it(conn):
    shop = a_project(conn)
    first = a_task(conn, shop, state="reviewing", title="the base")
    gone = a_task(conn, shop, state="cancelled", title="withdrawn")
    done = a_task(conn, shop, state="done", title="merged")
    waiting = a_task(conn, shop, state="queued", title="builds on the base")
    dead = a_task(conn, shop, state="parked", title="builds on nothing")
    free = a_task(conn, shop, state="queued", title="its blocker is merged")
    blocked_by(conn, waiting, first)
    blocked_by(conn, dead, gone)
    blocked_by(conn, free, done)

    blocked = {item["task"]: item for item in body(conn)["needs_you"]["blocked"]["items"]}

    assert sorted(blocked) == [waiting, dead]
    assert blocked[waiting]["blockers"] == [
        {"task": first, "title": "the base", "state": "reviewing"}]
    assert blocked[waiting]["never"] is False
    # A cancelled blocker is never done: this one can never start.
    assert blocked[dead]["never"] is True


def an_execution(conn, task, *, epoch=1, findings=0, review=None,
                 regressions=()) -> None:
    """What one execution's passed attempts recorded: the implementation's
    Findings and its run of the whole suite, and the reviewer's note."""
    conn.execute("UPDATE tasks SET claim_epoch = %s WHERE id = %s", (epoch, task))
    evidence = {"findings": [{"rule": "broad-except", "path": "a.py", "line": n,
                              "text": "except Exception:"} for n in range(findings)],
                "regression": {"mode": "advisory", "count": len(regressions),
                               "tests": list(regressions)}}
    conn.execute(
        "INSERT INTO attempts (task_id, epoch, attempt_no, outcome, evidence)"
        " VALUES (%s, %s, 1, 'pass', %s::jsonb)", (task, epoch, json.dumps(evidence)))
    if review is not None:
        conn.execute(
            "INSERT INTO attempts (task_id, epoch, attempt_no, outcome, evidence)"
            " VALUES (%s, %s, 2, 'pass', %s::jsonb)",
            (task, epoch, json.dumps({"review": {"note": review, "flags": []}})))
    conn.commit()


def test_a_pull_request_to_merge_says_what_its_reader_reads_first(conn):
    """A pull request that carries an advisory Finding, an Independent Review
    with a note or a reported regression is marked with the words its body
    opens with; one that carries none of them has no mark."""
    from agentctl import reports

    shop = a_project(conn)
    everything = a_task(conn, shop, state="reviewing", title="all three", pr=1)
    an_execution(conn, everything, findings=2, review=True,
                 regressions=["tests/test_a.py::test_one", "tests/test_a.py::test_two"])
    reviewed = a_task(conn, shop, state="reviewing", title="a note", pr=2)
    an_execution(conn, reviewed, review=True)
    silent = a_task(conn, shop, state="reviewing", title="an empty note", pr=3)
    an_execution(conn, silent, review=False)
    renewed = a_task(conn, shop, state="reviewing", title="built again", pr=4)
    # The Findings of an execution the pull request no longer proposes.
    an_execution(conn, renewed, epoch=1, findings=3)
    an_execution(conn, renewed, epoch=2)
    plain = a_task(conn, shop, state="reviewing", title="nothing", pr=5)

    items = {item["task"]: item
             for item in body(conn)["needs_you"]["to_merge"]["items"]}

    assert items[everything]["read_first"] == {
        "findings": 2, "review": True, "regressions": 2,
        "text": reports.read_first(findings=2, review=True, regressions=2)}
    assert items[reviewed]["read_first"] == {
        "findings": 0, "review": True, "regressions": 0,
        "text": "an Independent Review with a note"}
    for task in (silent, renewed, plain):
        assert items[task]["read_first"] is None, task


def test_pull_requests_to_merge_come_in_the_order_of_their_blocking_relations(conn):
    """A blocker's pull request comes before the ones that wait on it, also
    through a Task that is not waiting for a merge; where the relations leave
    a choice, the list is as it was: the latest first."""
    shop = a_project(conn)
    base = a_task(conn, shop, state="reviewing", title="the base", pr=1)
    unrelated = a_task(conn, shop, state="reviewing", title="elsewhere", pr=2)
    on_base = a_task(conn, shop, state="reviewing", title="on the base", pr=3)
    between = a_task(conn, shop, state="queued", title="in between")
    far = a_task(conn, shop, state="reviewing", title="two links away", pr=4)
    blocked_by(conn, on_base, base)
    blocked_by(conn, between, on_base)
    blocked_by(conn, far, between)

    items = body(conn)["needs_you"]["to_merge"]["items"]

    assert [item["task"] for item in items] == [unrelated, base, on_base, far]
    waits = {item["task"]: item["waits_on"] for item in items}
    assert waits == {unrelated: [], base: [], on_base: [base], far: [on_base]}


def test_with_no_relation_the_order_to_merge_is_the_latest_first(conn):
    shop = a_project(conn)
    first = a_task(conn, shop, state="reviewing", title="first", pr=1)
    second = a_task(conn, shop, state="reviewing", title="second", pr=2)

    items = body(conn)["needs_you"]["to_merge"]["items"]

    assert [item["task"] for item in items] == [second, first]


def test_two_open_tasks_on_one_file_are_one_conflict_and_an_ordered_pair_is_none(conn):
    shop = a_project(conn)
    rounding = a_task(conn, shop, state="reviewing", title="VAT rounding",
                      paths=["shop/pricing.py"])
    discounts = a_task(conn, shop, state="queued", title="Discounts",
                       paths=["shop/discounts.py", "shop/pricing.py"])
    money = a_task(conn, shop, state="parked", title="Money format",
                   paths=["shop/"])
    a_task(conn, shop, state="done", title="merged", paths=["shop/pricing.py"])
    a_task(conn, shop, state="parked", title="elsewhere", paths=["docs/"])
    # Ordered by a Blocking Relation: the blocked one starts from the merge.
    blocked_by(conn, money, rounding)

    conflicts = body(conn)["needs_you"]["conflicts"]

    assert [(item["project"], item["tasks"]) for item in conflicts["items"]] == [
        ("shop", [rounding, discounts]), ("shop", [discounts, money])]
    assert conflicts["items"][0]["path"] == "shop/pricing.py"
    assert conflicts["items"][0]["titles"] == ["VAT rounding", "Discounts"]


def test_proposals_waiting_for_a_decision_are_counted_by_kind(conn):
    shop = a_project(conn)
    conn.execute(
        "INSERT INTO setting_proposals (project_id, key, value, reason, created_by)"
        " VALUES (%s, 'retries.model', '3'::jsonb, 'it needs one more', 'planner'),"
        " (%s, 'retries.model', '4'::jsonb, 'or two', 'planner')", (shop, shop))
    conn.execute("UPDATE setting_proposals SET state = 'rejected', decided_by = 'x',"
                 " decided_at = now(), decision_reason = 'no'"
                 " WHERE value = '4'::jsonb")
    conn.commit()

    approvals = body(conn)["needs_you"]["approvals"]

    assert approvals == {"skills": 0, "workers": 0, "settings": 1, "total": 1}


def test_a_retired_project_is_not_on_the_page(conn):
    gone = a_project(conn, "gone")
    a_task(conn, gone, state="failed", title="in a project whose file is gone")
    conn.execute("UPDATE projects SET retired_at = now() WHERE id = %s", (gone,))
    conn.commit()

    answer = body(conn)

    assert answer["projects"] == 0
    assert answer["needs_you"]["failed"]["count"] == 0


def test_a_long_list_is_cut_and_its_count_is_the_whole(conn):
    shop = a_project(conn)
    for number in range(home_routes.LIST_LIMIT + 5):
        a_task(conn, shop, state="failed", title=f"failed {number}")

    failed = body(conn)["needs_you"]["failed"]

    assert failed["count"] == home_routes.LIST_LIMIT + 5
    assert len(failed["items"]) == home_routes.LIST_LIMIT


# --- running ---------------------------------------------------------------------


def test_what_the_builders_carry_is_named_with_its_task(conn):
    shop, blog = a_project(conn, "shop"), a_project(conn, "blog")
    task = a_task(conn, shop, state="building", title="Add discounts")
    conn.execute(
        "INSERT INTO builder_status (project_id, builder_id, state, heartbeat_at,"
        " in_flight, queue_depth) VALUES (%s, 'b', 'running', now(), %s::jsonb, 3),"
        " (%s, 'b', 'running', now() - interval '5 minutes', '[]'::jsonb, 1)",
        (shop, json.dumps([{"task": task, "epoch": 1, "stage": "test",
                            "worker": 1, "attempt": 2,
                            "started_at": "2026-12-08T10:00:00+00:00"}]), blog))
    conn.commit()

    running = body(conn)["running"]

    assert running["tasks"] == [{
        "project": "shop", "task": task, "title": "Add discounts", "stage": "test",
        "worker": 1, "attempt": 2, "started_at": "2026-12-08T10:00:00+00:00"}]
    assert running["queued"] == 4
    # A heartbeat older than the Builder view's own threshold.
    assert running["builders_down"] == ["blog"]


# --- cost ------------------------------------------------------------------------


def test_cost_is_today_the_week_each_project_and_the_dearest_tasks(conn):
    shop, blog = a_project(conn, "shop"), a_project(conn, "blog")
    cheap = a_task(conn, shop, title="cheap")
    dear = a_task(conn, shop, title="dear")
    middle = a_task(conn, blog, title="middle")
    old = a_task(conn, blog, title="last month")
    unpriced = a_task(conn, blog, title="a model with no price")
    an_attempt(conn, cheap, tokens_in=250_000)               # 1 $
    an_attempt(conn, dear, tokens_in=1_000_000, days_ago=3)  # 4 $
    an_attempt(conn, middle, tokens_in=500_000, days_ago=2)  # 2 $
    an_attempt(conn, old, tokens_in=1_000_000, days_ago=30)
    an_attempt(conn, unpriced, tokens_in=9_000_000, model="mystery")

    cost = body(conn)["cost"]

    assert cost["today"] == {"USD": "1"} and cost["week"] == {"USD": "7"}
    assert cost["week_days"] == 7 and cost["unpriced_tokens"] == 9_000_000
    assert [(p["project"], p["cost"]) for p in cost["projects"]] == [
        ("blog", {"USD": "2"}), ("shop", {"USD": "5"})]
    assert [(t["task"], t["cost"]) for t in cost["top_tasks"]] == [
        (dear, {"USD": "4"}), (middle, {"USD": "2"}), (cheap, {"USD": "1"})]
    assert unpriced not in [t["task"] for t in cost["top_tasks"]]


# --- system ------------------------------------------------------------------------


def test_the_last_deploy_and_the_ci_come_from_the_runners_record(conn, tmp_path):
    store = deploys.Store(tmp_path / "deploys")
    for at, state in ((100, "succeeded"), (200, "rolled_back")):
        job = deploys.new_job({"id": deploys.new_id("live", at), "target": "live",
                               "ref": "main", "requested_by": "panel"})
        job.update(state=state, commit="b" * 40)
        store.save(job)
    store.publish_refs({"refreshed_at": "2026-12-08T10:00:00Z",
                        "ci": {"commit": "b" * 40, "state": "success"}})

    system = body(conn)["system"]

    assert system["deploy"]["state"] == "rolled_back"
    assert system["deploy"]["target"] == "live"
    assert system["ci"] == {"commit": "b" * 40, "state": "success"}
    assert system["ci_asked_at"] == "2026-12-08T10:00:00Z"
    assert system["health"] == []


# --- it is a read --------------------------------------------------------------------


def test_the_page_needs_a_session_and_writes_nothing(conn):
    shop = a_project(conn)
    a_task(conn, shop, state="failed", title="x", paths=["a.py"])
    assert home(conn, session=None).status == 401

    def rows():
        conn.rollback()
        return {table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in ("tasks", "events", "attempts", "builder_control",
                              "builder_status", "setting_proposals")}

    before = rows()
    body(conn)
    assert rows() == before


def test_the_frontend_names_the_route_and_starts_on_the_view():
    public = REPO / "planner_panel" / "public"
    api = (public / "api.js").read_text(encoding="utf-8")
    shell = (public / "app.js").read_text(encoding="utf-8")
    view = (public / "view-home.js").read_text(encoding="utf-8")

    assert "home: () => call('GET', '/api/home')" in api
    assert "/public/view-home.js" in (public / "index.html").read_text("utf-8")
    assert "name: 'home'" in view and "order: 0" in view
    assert "const START = '#/home';" in shell and "'#/board'" not in shell
