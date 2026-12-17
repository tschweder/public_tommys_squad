"""tests/e2e/test_tracer.py — the fake-model end-to-end tracer.

One Task, driven from `queued` to an open pull request through the real thing:
the stack's Forgejo, the real Scheduler, real sealed Sandboxes built from the
Worker base image, the real gates and real commits. The only fake is the
Workers' model — a scripted OpenAI-compatible server on 127.0.0.1 — because a
tracer must be deterministic and must not spend tokens.

This is the reference later changes are verified against. Skipped unless
``TOMSQUAD_E2E == "1"``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

import pytest

import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from agentctl import (  # noqa: E402
    builder, carry, config, db, debuglog, evidence, forgejo, pdocs, queue, verify,
)
from agentctl.agent.model import ModelClient  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import _release_debug_sink, requires_e2e  # noqa: E402,F401

# Inside the stack the forge is reached by its service name; its port is never
# published for the manager's own use.
FORGEJO_URL = "http://forgejo:3000"
DEFAULT_BRANCH = "main"

# The tracer Task's Acceptance Command, verbatim.
ACCEPTANCE = "python3 -m pytest -q --junitxml=$TOMSQUAD_JUNIT tests"

TEST_PATH = "tests/test_add.py"
TEST_SOURCE = ("def test_add():\n"
               "    import add\n"
               "    assert add.add(1, 2) == 3\n")
IMPL_PATH = "add.py"
IMPL_SOURCE = "def add(a, b):\n    return a + b\n"
NOTE = "Added add() and the test that covers it.\n"

STAGES = [
    {"type": "test", "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": ["add.py"]}]},
    {"type": "report", "workers": [{"profile": "reporter", "paths": []}]},
]

# A global Worker skill for the implementation Stage, approved before the
# run and carried into the implementation attempt's briefing as text.
SKILL_NAME = "e2e-retry-lesson"
SKILL_BODY = ("---\n"
              f"name: {SKILL_NAME}\n"
              "description: Run the gate before you push.\n"
              "stages: [implementation]\n"
              "---\n"
              "Run the gate before you push.\n")

WAIT_SECONDS = 300.0

# The project opted into documentation, and its one unit covers the module
# the Task writes. It starts fresh — its stamp is the stamp of a tree in which
# `add.py` does not exist yet — so the Task that adds `add.py` is what makes it
# stale.
UNIT_PATH = "docs/add.md"
UNIT_BODY = "# add\n\n`add(a, b)` returns the sum of two numbers.\n"


def _unit_text(stamp: str) -> str:
    """The unit's text, with the four front matter keys in their fixed order."""
    return ("---\n"
            "covers:\n"
            "  - add.py\n"
            f"stamp: {stamp}\n"
            "status: fresh\n"
            "stale_since: null\n"
            "---\n" + UNIT_BODY)


pytestmark = requires_e2e


def _responder():
    """The scripted Worker: the test, then the implementation, then the note."""
    def respond(request):
        messages = request.get("messages") or []
        if any(message.get("role") == "tool" for message in messages):
            return {"content": "done"}
        briefing = next((message.get("content") or "" for message in messages
                         if message.get("role") == "user"), "")
        if "Your tests must fail now" in briefing:
            return _write(TEST_PATH, TEST_SOURCE)
        if "Make the tests pass without changing them" in briefing:
            return _write(IMPL_PATH, IMPL_SOURCE)
        if ".tomsquad/facts.md" in briefing:
            return _write(".tomsquad/note.md", NOTE)
        return {"content": "nothing to do"}
    return respond


def _write(path, content):
    return {"tool_calls": [{"name": "write_file",
                            "arguments": {"path": path, "content": content}}]}


def _wait_for_state(conn, task_id, timeout):
    """Poll the queue until the Task leaves `building`, or the cap expires."""
    deadline = time.monotonic() + timeout
    state = None
    while time.monotonic() < deadline:
        conn.rollback()  # read fresh; the loop writes on its own connection
        state = conn.execute("SELECT state FROM tasks WHERE id = %s",
                             (task_id,)).fetchone()[0]
        if state not in ("queued", "claimed", "building"):
            return state
        time.sleep(1.0)
    return state


def _content(admin, owner, repo, path, ref) -> bytes:
    """One file's bytes on a branch, straight from the forge."""
    quoted = urllib.parse.quote(path)
    payload = admin.get(f"/repos/{owner}/{repo}/contents/{quoted}"
                        f"?ref={urllib.parse.quote(ref)}")
    return base64.b64decode(payload["content"])


def test_one_task_travels_from_queued_to_an_open_pull_request(conn, fresh_db, tmp_path):
    for name in ("FORGEJO_ADMIN_USER", "FORGEJO_ADMIN_PASSWORD"):
        if not os.environ.get(name):
            pytest.skip(f"{name} is unset (the check service provides it)")
    admin_user = os.environ["FORGEJO_ADMIN_USER"]
    admin_password = os.environ["FORGEJO_ADMIN_PASSWORD"]

    suffix = uuid.uuid4().hex[:8]
    repo = f"e2e-{suffix}"
    token_name = f"e2e-{suffix}"
    slug = f"e2e-{suffix}"
    admin = forgejo.ForgejoClient(FORGEJO_URL, basic=(admin_user, admin_password))
    token = None
    fake = None
    stop = threading.Event()
    thread = None

    try:
        # A throwaway repository with one commit on the default branch, and a
        # token for the run. Both are deleted at the end.
        admin.ensure_repo(admin_user, repo, default_branch=DEFAULT_BRANCH, is_org=False)
        token = admin.post(
            f"/users/{admin_user}/tokens",
            {"name": token_name,
             "scopes": ["write:repository", "write:issue", "read:user"]})["sha1"]

        # The repository carries one documentation unit covering the module
        # the Task writes, stamped fresh against a tree without it, so the Task
        # is what makes it stale.
        empty = tmp_path / "empty"
        empty.mkdir()
        seed_stamp = pdocs.stamp(empty, ["add.py"])
        admin.post(f"/repos/{admin_user}/{repo}/contents/{UNIT_PATH}",
                   {"content": base64.b64encode(
                       _unit_text(seed_stamp).encode()).decode(),
                    "message": "seed the documentation unit"})

        # The Task, in the queue, released by the human.
        project_id = conn.execute(
            "INSERT INTO projects (slug, owner, repo, default_branch, docs_enabled,"
            " docs_dir) VALUES (%s, %s, %s, %s, true, 'docs') RETURNING id",
            (slug, admin_user, repo, DEFAULT_BRANCH)).fetchone()[0]
        task_id = conn.execute(
            "SELECT tomsquad_create_parked_task(%s, 'add a function', 'a goal', %s,"
            " %s::jsonb, 0, 'planner')",
            (slug, ACCEPTANCE, json.dumps(STAGES))).fetchone()[0]
        queue.approve(conn, task_id, "panel")
        conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
        conn.commit()

        # One approved global Worker skill for the implementation Stage,
        # filed and approved through the queue's own functions before the run. The
        # implementation attempt must record that it carried it.
        proposal = conn.execute(
            "SELECT tomsquad_propose_skill(NULL, 'worker', %s, ARRAY['implementation'],"
            " %s, NULL, 'the planner saw this repeat', 'planner')",
            (SKILL_NAME, SKILL_BODY)).fetchone()[0]
        skill_id = conn.execute(
            "SELECT tomsquad_approve_skill(%s, NULL, %s)",
            (proposal, admin_user)).fetchone()[0]
        conn.commit()

        # The event stream is the run history: it must be on for the assertions
        # about who took part.
        debuglog.configure_db(fresh_db)
        fake = FakeModel(_responder())
        base_url = fake.start()

        project = builder.Project(id=project_id, slug=slug, owner=admin_user, repo=repo,
                                  default_branch=DEFAULT_BRANCH, concurrency_limit=1,
                                  worker_image=None, protected_paths=())
        deps = carry.Deps(
            engine=config.engine(),
            forge=forgejo.ForgejoClient(FORGEJO_URL, token),
            model=ModelClient(config.ModelSettings(base_url=base_url,
                                                   model_id="fake-model",
                                                   api_key=None)),
            model_id="fake-model", git_user=admin_user, git_token=token,
            forge_url=FORGEJO_URL, root=tmp_path / "checkouts",
            paused=lambda project_id: False, clock=time.monotonic)

        # One loop, one Task: the same code the builder service runs.
        loop = builder.ProjectLoop(project, deps,
                                   connect=lambda: db.connect_dsn(fresh_db),
                                   claimant="e2e-tracer")
        thread = threading.Thread(target=loop.run, args=(stop,), daemon=True,
                                  name="e2e-project-loop")
        thread.start()
        try:
            state = _wait_for_state(conn, task_id, WAIT_SECONDS)
        finally:
            stop.set()
            thread.join(timeout=60)
            thread = None

        assert state == "reviewing", f"the Task ended {state!r}, not reviewing"

        branch = f"task/{task_id}"

        # exactly one open, non-draft pull request, from the Task's branch
        pulls = admin.get(f"/repos/{admin_user}/{repo}/pulls?state=open")
        mine = [pull for pull in pulls if (pull.get("head") or {}).get("ref") == branch]
        assert len(mine) == 1, f"expected one pull request, got {len(mine)}"
        pull = mine[0]
        assert not pull["title"].startswith("WIP: "), "a passing Task opened a draft"
        assert pull["title"] == f"Task {task_id} — add a function"

        # both files are on the branch, and the frozen hash is the branch's
        on_the_branch = _content(admin, admin_user, repo, TEST_PATH, branch)
        assert on_the_branch.decode() == TEST_SOURCE
        assert _content(admin, admin_user, repo, IMPL_PATH, branch).decode() == IMPL_SOURCE

        epoch = conn.execute("SELECT claim_epoch FROM tasks WHERE id = %s",
                             (task_id,)).fetchone()[0]
        assert queue.frozen(conn, task_id, epoch) == {
            TEST_PATH: hashlib.sha256(on_the_branch).hexdigest()}

        # three positions, three passing attempts, in Stage order
        attempts = conn.execute(
            "SELECT s.type, a.outcome, a.tokens_in, a.model_id, a.skills"
            " FROM attempts a JOIN task_stages s ON s.id = a.stage_id"
            " WHERE a.task_id = %s ORDER BY a.id", (task_id,)).fetchall()
        assert [row[0] for row in attempts] == ["test", "implementation", "report"]
        assert all(row[1] == "pass" for row in attempts)
        assert all(row[2] for row in attempts)
        assert all(row[3] == "fake-model" for row in attempts)
        # The approved global skill reached the implementation attempt and
        # only it, and the attempt row is the record of what its briefing carried
        assert [row[4] for row in attempts] == [
            [], [{"skill": SKILL_NAME, "version": 1}], []]
        assert conn.execute(
            "SELECT current_version FROM skills WHERE id = %s",
            (skill_id,)).fetchone()[0] == 1

        # every component that took part left events for this Task
        debuglog.flush()
        components = {row[0] for row in conn.execute(
            "SELECT DISTINCT component FROM events WHERE task_id = %s",
            (task_id,)).fetchall()}
        assert {"scheduler", "sandbox", "agent", "gates", "checkout"} <= components, \
            f"components that reported: {sorted(components)}"

        # the pull request body is the Success Report, built from the Scheduler's
        # facts, with the Reporter's one line of free text
        assert NOTE.strip() in pull["body"]

        # The code Task of an opted-in project keeps the documentation honest
        # in its own pull request. The fragment is the Scheduler's. The unit
        # the Task made stale is handed to the docs Worker, and the scripted
        # model answers that briefing — it carries none of the three phrases
        # `_responder` reads — with "nothing to do": the Worker leaves the unit
        # unchanged, so it stays stale and names the Task, its stamp and body
        # are the seed's, and the pull request says so at its top and lists it.
        fragment = _content(admin, admin_user, repo,
                            f"docs/changes/{task_id}.md", branch).decode()
        assert f"Task {task_id} — add a function" in fragment
        assert "A add.py" in fragment

        unit_text = _content(admin, admin_user, repo, UNIT_PATH, branch).decode()
        unit = pdocs.load_unit(unit_text)
        assert (unit.status, unit.stale_since) == ("stale", task_id)
        assert unit.covers == ("add.py",)
        # the front matter moved and nothing else: the unit still carries the
        # stamp of the revision it describes, and the branch's add.py no longer
        # hashes to it — which is what flagged the unit
        assert unit.stamp == seed_stamp
        add_bytes = _content(admin, admin_user, repo, IMPL_PATH, branch)
        assert unit.stamp != hashlib.sha256(
            f"{IMPL_PATH}\0{hashlib.sha256(add_bytes).hexdigest()}\n"
            .encode()).hexdigest()
        assert unit_text.endswith(UNIT_BODY)

        assert f"- {UNIT_PATH}" in pull["body"].split("Stale documentation units:")[1]
        top = pull["body"].split("## ")[0]
        assert f"`{UNIT_PATH}` — the docs Worker left it unchanged" in top

        # The docs Worker ran once: one passing attempt on its profile, outside
        # the plan.
        from agentctl import briefing as briefings, carry as carrying
        from agentctl.profiles import select_by_name
        prompt = briefings.instructions(
            select_by_name(carrying.DOCS_PROFILE))["prompt_sha256"]
        assert conn.execute(
            "SELECT outcome, stage_id, worker_id FROM attempts"
            " WHERE task_id = %s AND prompt_sha256 = %s",
            (task_id, prompt)).fetchall() == [("pass", None, None)]

        # The queue's own record follows the default branch, which this Task
        # has not reached: the record is what the default branch holds. The
        # loop's own refresh reads it from the default branch's head in a
        # thread of its own, so it holds either no row yet or the seed unit's
        # row read at that head — never anything of the Task's branch.
        head = admin.get(f"/repos/{admin_user}/{repo}/branches/{DEFAULT_BRANCH}"
                         )["commit"]["id"]
        rows = conn.execute(
            "SELECT path, status, stale_since_task, stamp, read_commit FROM doc_units"
            " WHERE project_id = %s", (project_id,)).fetchall()
        assert rows in ([], [(UNIT_PATH, "fresh", None, seed_stamp, head)]), rows
        # and the default branch is untouched: the unit there is still the one
        # the repository was seeded with
        assert admin.file_at(admin_user, repo, UNIT_PATH,
                             DEFAULT_BRANCH).decode() == _unit_text(seed_stamp)
        assert admin.file_at(admin_user, repo, f"docs/changes/{task_id}.md",
                             DEFAULT_BRANCH) is None

        # What the execution left is checked the way a third party would check
        # it: the Evidence Package, the repository as the forge holds it, and
        # Docker — no queue and no model. The root is the one the pull request
        # names, and the two acceptance runs are made again in the image the
        # package names by its id.
        package = evidence.package_dir(project_id, task_id, epoch)
        manifest = evidence.read_manifest(package)
        assert manifest["outcome"] == "green"
        assert manifest["chain"]["root"] in pull["body"]
        clone = (f"http://{urllib.parse.quote(admin_user)}:{token}@forgejo:3000/"
                 f"{admin_user}/{repo}.git")
        points = verify.verify(package, repo=clone, root=manifest["chain"]["root"])
        assert verify.overall(points) == verify.CONFIRMED, [
            (point.name, point.verdict, point.detail) for point in points
            if point.verdict != verify.CONFIRMED]
        assert {"red run", "green run"} <= {
            point.name for point in points if point.verdict == verify.CONFIRMED}
    finally:
        stop.set()
        if fake is not None:
            fake.stop()
        if token is not None:
            try:
                admin.delete(f"/users/{admin_user}/tokens/{token_name}")
            except forgejo.ApiError:
                pass
        try:
            admin.delete(f"/repos/{admin_user}/{repo}")
        except forgejo.ApiError:
            pass
        debuglog._reset_state()
