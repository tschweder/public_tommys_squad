"""tests/test_reprove.py — the merge queue: three open Tasks on one file.

The situation a benchmark run left behind: three Tasks, each green on its own
branch, each changing ``shop/pricing.py``, none merged. Every one of them was
proven — on the commit it started from. The human merges the first, and the
other two proofs are now about a default branch that no longer exists.

Here the three Tasks are carried for real (a scripted model, an in-memory
forge, real Sandboxes, gates, git and PostgreSQL), the first is merged, and
the merge queue is asked about the other two: one applies to the new default
branch and is proven on it again, with a new Evidence Package that names the
one it renews; the other conflicts and moves to ``needs_rebase``. Nothing is
merged by the queue.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import carry, evidence, queue, reprove, verify  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import (  # noqa: E402,F401
    _claim,
    _git,
    _project_row,
    _release_debug_sink,
    _remote_file,
    _stage_of,
    events,
    image,
    requires_docker,
)
from test_carry import (  # noqa: E402,F401
    DEFAULT_BRANCH,
    FakeForgejo,
    NOTE,
    OWNER,
    REPO_NAME,
    _deps,
    _project,
    forge_root,
)

pytestmark = requires_docker

ACCEPTANCE = "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT tests"

PRICING = '''RATE = 0.2


def gross(amount):
    return amount * (1 + RATE)


def describe(amount):
    return f"{amount} net"


def net(amount):
    return amount
'''
SEED_TEST = ("from shop import pricing\n\n\n"
             "def test_net():\n    assert pricing.net(5) == 5\n")

# Three Tasks, as three Planner sessions would have filed them without knowing
# of each other: two rewrite the same line, the third adds a function below.
ROUNDING = {
    "title": "round gross prices",
    "test": ("tests/test_rounding.py",
             "from shop import pricing\n\n\n"
             "def test_gross_is_rounded():\n    assert pricing.gross(2.675) == 3.21\n"),
    "impl": PRICING.replace("    return amount * (1 + RATE)",
                            "    return round(amount * (1 + RATE), 2)"),
}
MONEY = {
    "title": "format gross prices as money",
    "test": ("tests/test_money.py",
             "from shop import pricing\n\n\n"
             "def test_gross_has_two_places():\n    assert pricing.gross(2.675) == 3.21\n"),
    "impl": PRICING.replace("    return amount * (1 + RATE)",
                            "    return float(f\"{amount * (1 + RATE):.2f}\")"),
}
DISCOUNT = {
    "title": "add a discount",
    "test": ("tests/test_discount.py",
             "from shop import pricing\n\n\n"
             "def test_discount_takes_a_percentage():\n"
             "    assert pricing.discount(200, 50) == 100\n"),
    "impl": PRICING + ("\n\ndef discount(amount, percent):\n"
                       "    return amount * (1 - percent / 100)\n"),
}


def _seed(forge_root, tmp_path) -> Path:
    """The shop, on the default branch, as the three Tasks find it."""
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    work = tmp_path / "seed-shop"
    subprocess.run(["git", "clone", str(remote), str(work)], capture_output=True,
                   check=True)
    for name, content in (("shop/__init__.py", ""), ("shop/pricing.py", PRICING),
                          ("tests/test_pricing.py", SEED_TEST)):
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(content)
    _git("add", "-A", cwd=work)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed", "commit", "-m",
         "the shop", cwd=work)
    _git("push", "origin", DEFAULT_BRANCH, cwd=work)
    return remote


def _worker(files):
    """A scripted Worker that reads an existing file before it rewrites it, as
    the write tool asks: read, then write, then stop."""
    def respond(request):
        messages = request.get("messages") or []
        writes = files.get(_stage_of(messages)) or []
        called = [call["function"]["name"] for message in messages
                  for call in message.get("tool_calls") or ()]
        if "write_file" in called or not writes:
            return {"content": "done"}
        rewrites = [path for path, _content in writes if path == "shop/pricing.py"]
        if rewrites and "read_file" not in called:
            return {"tool_calls": [{"name": "read_file", "arguments": {"path": path}}
                                   for path in rewrites]}
        return {"tool_calls": [{"name": "write_file",
                                "arguments": {"path": path, "content": content}}
                               for path, content in writes]}
    return respond


def _carry(conn, forge_root, tmp_path, forge, project_id, spec) -> int:
    """File, release and carry one of the three Tasks to its pull request."""
    stages = [
        {"type": "test", "workers": [{"profile": "testwriter",
                                      "paths": [spec["test"][0]]}]},
        {"type": "implementation", "workers": [{"profile": "implementer-small",
                                                "paths": ["shop/pricing.py"]}]},
        {"type": "report", "workers": [{"profile": "reporter", "paths": []}]},
    ]
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task('demo', %s, 'a goal', %s, %s::jsonb, 0,"
        " 'planner')", (spec["title"], ACCEPTANCE, json.dumps(stages))).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    fake = FakeModel(_worker({"test": [spec["test"]],
                              "implementation": [("shop/pricing.py", spec["impl"])],
                              "report": [(".tomsquad/note.md", NOTE)]}))
    url = fake.start()
    try:
        claim = _claim(conn, project_id)
        project = _project_row(conn, project_id)
        outcome = carry.carry(conn, claim, project,
                              _deps(forge_root, tmp_path / f"t{task_id}", url, forge))
    finally:
        fake.stop()
    assert outcome == "reviewing", conn.execute(
        "SELECT reason FROM attempts WHERE task_id = %s ORDER BY id DESC LIMIT 1",
        (task_id,)).fetchone()
    return task_id


@pytest.fixture
def three_open_tasks(conn, forge_root, tmp_path, image):
    """Three reviewing Tasks on ``shop/pricing.py``, and the first one merged."""
    remote = _seed(forge_root, tmp_path)
    project_id = _project(conn)
    forge = FakeForgejo()
    rounding, money, discount = (
        _carry(conn, forge_root, tmp_path, forge, project_id, spec)
        for spec in (ROUNDING, MONEY, DISCOUNT))
    before = _git("rev-parse", f"refs/heads/{DEFAULT_BRANCH}", cwd=remote).stdout.strip()
    # The human merges the first pull request: the default branch moves on.
    merged = _git("rev-parse", f"refs/heads/task/{rounding}", cwd=remote).stdout.strip()
    _git("update-ref", f"refs/heads/{DEFAULT_BRANCH}", merged, cwd=remote)
    return {"remote": remote, "forge": forge, "project": project_id, "before": before,
            "main": merged, "rounding": rounding, "money": money, "discount": discount}


def _prove(conn, fresh_db, forge_root, tmp_path, forge, task_id) -> dict:
    """The human asks; the builder's merge queue answers. The request's row."""
    assert queue.request_proof(conn, task_id, "panel") is not None
    prover = reprove.Prover(lambda: psycopg.connect(fresh_db),
                            _deps(forge_root, tmp_path / "prover", "http://unused", forge))
    assert prover.run_once() == 1
    return queue.proofs(conn, task_id)[-1]


def _state(conn, task_id) -> tuple:
    row = conn.execute("SELECT state, base_sha, head_sha, failure_reason FROM tasks"
                       " WHERE id = %s", (task_id,)).fetchone()
    conn.commit()
    return row


def test_a_branch_that_still_applies_is_proven_again_on_the_new_default_branch(
        conn, fresh_db, forge_root, tmp_path, three_open_tasks):
    world = three_open_tasks
    task_id, remote = world["discount"], world["remote"]
    first = evidence.read_manifest(evidence.package_dir(world["project"], task_id, 1))
    assert first["commits"]["base"] == world["before"]

    answer = _prove(conn, fresh_db, forge_root, tmp_path, world["forge"], task_id)

    assert (answer["state"], answer["result"]) == ("done", "proven")
    assert answer["base_sha"] == world["main"]
    # The Task is still the human's to merge, now from the new default branch.
    state, base, head, reason = _state(conn, task_id)
    assert (state, base, reason) == ("reviewing", world["main"], None)
    assert _git("rev-parse", f"refs/heads/task/{task_id}", cwd=remote).stdout.strip() == head
    assert head != first["commits"]["head"]
    assert _git("merge-base", "--is-ancestor", world["main"], head,
                cwd=remote).returncode == 0
    # The branch now holds both changes: the merged one and its own.
    pricing = _remote_file(remote, f"task/{task_id}", "shop/pricing.py")
    assert "round(amount * (1 + RATE), 2)" in pricing and "def discount" in pricing
    # The queue merged nothing.
    assert _git("rev-parse", f"refs/heads/{DEFAULT_BRANCH}",
                cwd=remote).stdout.strip() == world["main"]

    # A new package, beside the first, that names the one it renews.
    package = evidence.package_dir(world["project"], task_id, 1, 1)
    manifest = evidence.read_manifest(package)
    assert manifest["outcome"] == "green"
    assert manifest["previous"]["root"] == first["chain"]["root"]
    assert manifest["onto"] == {"branch": DEFAULT_BRANCH, "commit": world["main"]}
    assert manifest["commits"]["base"] == world["main"]
    assert manifest["commits"]["head"] == head
    # The merged Task's test is an existing one now, green before and after.
    rows = {row["test"]: row for row in manifest["tests"]["matrix"]["rows"]}
    assert rows["tests.test_rounding::test_gross_is_rounded"]["kind"] == "existing"
    assert rows["tests.test_discount::test_discount_takes_a_percentage"] == {
        "test": "tests.test_discount::test_discount_takes_a_percentage", "kind": "new",
        "base": None, "red": "crashed", "stubbed": "assertion", "green": "passed"}
    # The renewed proof is read by today's red rule, and says so.
    assert manifest["tests"]["matrix"]["crash_is_red"] is True
    assert answer["root"] == manifest["chain"]["root"]
    # The pull request names the new root beside the old.
    body = world["forge"].get_pull(OWNER, REPO_NAME, 3)["body"]
    assert f"Proven on `{DEFAULT_BRANCH}` at `{world['main'][:12]}` — proof 1" in body
    assert manifest["chain"]["root"] in body and first["chain"]["root"] in body

    # And a third party confirms the new proof with the repository and Docker.
    points = verify.verify(package, repo=remote, root=manifest["chain"]["root"])
    assert verify.overall(points) == verify.CONFIRMED, [
        (point.name, point.detail) for point in points
        if point.verdict == verify.REFUTED]


def test_a_branch_that_conflicts_moves_to_needs_rebase_and_is_not_pushed(
        conn, fresh_db, forge_root, tmp_path, three_open_tasks):
    world = three_open_tasks
    task_id, remote = world["money"], world["remote"]
    head_before = _git("rev-parse", f"refs/heads/task/{task_id}",
                       cwd=remote).stdout.strip()

    answer = _prove(conn, fresh_db, forge_root, tmp_path, world["forge"], task_id)

    assert answer["result"] == "needs_rebase"
    assert answer["detail"].startswith("rebase: the branch does not apply to main")
    assert "shop/pricing.py" in answer["detail"]
    state, _, _, reason = _state(conn, task_id)
    assert state == "needs_rebase"
    assert reason.startswith("needs rebase — rebase: ") and "shop/pricing.py" in reason
    # Nothing was pushed, and the failed proof is a package of its own.
    assert _git("rev-parse", f"refs/heads/task/{task_id}",
                cwd=remote).stdout.strip() == head_before
    manifest = evidence.read_manifest(
        evidence.package_dir(world["project"], task_id, 1, 1))
    assert manifest["outcome"] == "needs_rebase"
    assert manifest["refusal"]["gate"] == "rebase"
    body = world["forge"].get_pull(OWNER, REPO_NAME, 2)["body"]
    assert "Not proven on `main`" in body and "conflict in shop/pricing.py" in body

    # The human's two ways on: requeue — a new execution from today's default
    # branch — or cancel.
    assert queue.requeue(conn, task_id, "panel") is True
    assert _state(conn, task_id)[0] == "queued"


def test_a_gate_that_refuses_on_the_new_default_branch_is_needs_rebase_too(
        conn, fresh_db, forge_root, tmp_path, three_open_tasks):
    """No conflict in git — and still not the same program: the default branch
    now holds a change that breaks this branch's test."""
    world = three_open_tasks
    task_id, remote = world["discount"], world["remote"]
    work = tmp_path / "breaker"
    subprocess.run(["git", "clone", str(remote), str(work)], capture_output=True,
                   check=True)
    # `percent` becomes a fraction on the default branch: the discount Task's
    # own line still applies cleanly, and its test no longer passes.
    (work / "shop" / "__init__.py").write_text("PERCENT_IS_A_FRACTION = True\n")
    (work / "tests" / "conftest_note.txt").write_text("see shop/__init__.py\n")
    (work / "tests" / "test_pricing.py").write_text(
        SEED_TEST + "\n\ndef test_no_discount_yet():\n"
                    "    assert not hasattr(pricing, 'discount')\n")
    _git("add", "-A", cwd=work)
    _git("-c", "user.email=o@localhost", "-c", "user.name=owner", "commit", "-m",
         "pin: no discount", cwd=work)
    _git("push", "origin", DEFAULT_BRANCH, cwd=work)

    answer = _prove(conn, fresh_db, forge_root, tmp_path, world["forge"], task_id)

    assert answer["result"] == "needs_rebase"
    assert answer["detail"].startswith("green: ")
    assert _state(conn, task_id)[0] == "needs_rebase"


def test_a_branch_whose_base_is_still_the_default_branch_needs_no_new_proof(
        conn, fresh_db, forge_root, tmp_path, three_open_tasks):
    world = three_open_tasks
    _git("update-ref", f"refs/heads/{DEFAULT_BRANCH}", world["before"],
         cwd=world["remote"])        # as if nothing had been merged

    answer = _prove(conn, fresh_db, forge_root, tmp_path, world["forge"],
                    world["discount"])

    assert answer["result"] == "current"
    assert _state(conn, world["discount"])[0] == "reviewing"
    assert [item["proof"] for item in evidence.packages(
        project=world["project"], task=world["discount"])] == [0]


def test_the_queue_answers_one_request_at_a_time_oldest_first(
        conn, fresh_db, forge_root, tmp_path, three_open_tasks):
    world = three_open_tasks
    first = queue.request_proof(conn, world["money"], "panel")
    second = queue.request_proof(conn, world["discount"], "panel")
    # Asking twice is asking once.
    assert queue.request_proof(conn, world["money"], "panel") == first
    taken = queue.next_proof(conn)
    assert taken["id"] == first
    assert queue.next_proof(conn) is None           # one is running
    queue.finish_proof(conn, first, result="error", detail="stopped by the test")
    assert queue.next_proof(conn)["id"] == second


def test_only_a_task_with_an_open_pull_request_can_be_asked_about(conn):
    project_id = _project(conn)
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, 't', 'true', 'planner', 'parked') RETURNING id",
        (project_id,)).fetchone()[0]
    conn.commit()

    assert queue.request_proof(conn, task_id, "panel") is None


# --- who may do what, as the deployed roles -------------------------------------


def _open_task(conn) -> int:
    project_id = _project(conn)
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state, pr_number)"
        " VALUES (%s, 't', 'true', 'planner', 'reviewing', 4) RETURNING id",
        (project_id,)).fetchone()[0]
    conn.commit()
    return task_id


def test_the_panel_asks_and_the_builder_answers_and_neither_does_the_other_s(conn):
    task_id = _open_task(conn)

    conn.execute("SET ROLE tomsquad_panel")
    request = conn.execute("SELECT tomsquad_request_proof(%s, 'panel')",
                           (task_id,)).fetchone()[0]
    assert request is not None
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("UPDATE proof_requests SET result = 'proven' WHERE id = %s",
                     (request,))
    conn.rollback()
    conn.execute("RESET ROLE")
    request = queue.request_proof(conn, task_id, "panel")

    conn.execute("SET ROLE tomsquad_builder")
    assert queue.next_proof(conn)["id"] == request
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("SELECT tomsquad_request_proof(%s, 'builder')", (task_id,))
    conn.rollback()
    conn.execute("RESET ROLE")
    conn.commit()


def test_the_builder_moves_a_task_to_needs_rebase_and_only_the_human_requeues_it(conn):
    task_id = _open_task(conn)

    conn.execute("SET ROLE tomsquad_builder")
    assert queue.proof_verdict(conn, task_id, "needs_rebase",
                               reason="needs rebase — rebase: conflict in a.py")
    with pytest.raises(psycopg.errors.RaiseException):
        conn.execute("UPDATE tasks SET state = 'queued' WHERE id = %s", (task_id,))
    conn.rollback()
    conn.execute("RESET ROLE")
    conn.commit()

    assert _state(conn, task_id)[0] == "needs_rebase"
    assert queue.cancel(conn, task_id, "panel") is True
    assert _state(conn, task_id)[0] == "cancelled"


def test_a_pull_request_merged_while_the_task_needs_a_rebase_still_settles_it(conn):
    task_id = _open_task(conn)
    queue.proof_verdict(conn, task_id, "needs_rebase", reason="needs rebase — x")

    assert queue.settle(conn, task_id, "done") is True
    assert _state(conn, task_id)[0] == "done"
