"""tests/test_release_smoke.py — the smoke Task, and what "deployed" may mean.

`docker compose up -d` starting every container cannot tell "started" from
"broken": every container up and the engine
dead. Argo CD answers it with a post-sync hook that runs once every resource is
healthy; the smoke Task gives this deployment the same unit of work, in this repository's
own vocabulary:

- **The release files the Task and does not release it.** `smoke()` writes the
  intent under `config/release/smoke-task.yaml` as an ordinary parked Task in the
  `release-smoke` project, through `tomsquad_file_smoke_task` (0038) — a door
  narrower than the Planner's — and appends the `progressing` row naming it.
  Releasing is the human's, and no code path here calls it.
- **The consequence is stated, not hidden**: an unattended release stays
  `progressing` until a human presses release, and `await_smoke` then reads
  `timeout`, saying what it was still waiting on.
- **`deployed` means the Task reached `reviewing`.** `await_smoke` polls the
  queue itself — nothing observes a Task *arriving* at `reviewing`, because the
  reconciler only settles one *leaving* it — and appends the state it found. The
  appended row comes **after** the Task is reviewing, never before.
- **A failed smoke is `degraded`** and names the Task and the gate that failed it
  (the verdict is the gate's record to define).
- **`not smoked` is the fifth word**: a manifest with no `release_smoke` row reads
  that way, never as a state and never as a zero.

Two tiers live in this file, each in its own section and each saying so:

1. The **fast tier** — the two committed files and the intent, `smoke`,
   `await_smoke` and `smoke_state` against the queue (with a stand-in for the
   builder's outcome and for the clock), the CLI wiring, the grants and the tree
   walks. It needs a database — the suite's throwaway one — and no Docker
   socket, exactly as `tests/test_release_cli.py` does.
2. The **Docker tier** (`requires_docker`) — the smoke itself: a real
   fake-model Task carried by the real engine, the real Sandbox, the real gates
   and the real pull request, through the scaffolding `tests/test_carry.py` built.

**The release in the Docker tier is the test's own stand-in for the human.** The
`conn` fixture connects as the owner, whose `SELECT tomsquad_release(...)` is
neither the CLI's path nor the panel's. It is used for the one thing this file
has to prove — that the Task the release *filed*, once released, is carried to
`reviewing` by nothing but an ordinary builder — which is exactly why
`tests/test_carry.py:268` sets up the same way for a Task it needs released. Every
code path *under test* only files, and section 6 proves that by reading the source.

The suite's flakiness rule is honoured structurally: every test that counts rows
takes its own `(last task id, last smoke id)` marker at the start and reads
forward from it (`newest`, the pattern `tests/test_release_cli.py::newest_id`
established), so a parallel worker's rows can never be mistaken for this test's.
"""

from __future__ import annotations

import ast
import json
import re
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

from agentctl import (  # noqa: E402
    builder,
    carry,
    cli,
    config,
    db,
    projects,
    queue,
    release,
    stages,
)
from agentctl.agent.model import ModelClient  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import (  # noqa: E402,F401
    _branch,
    _project_row,
    _release_debug_sink,
    _remote_file,
    _remote_paths,
    _stage_of,
    events,
    image,
    requires_docker,
    start_server,
)

REVISION = "a" * 40
PANEL_DIGEST = "sha256:" + "c" * 64
BUILDER_DIGEST = "sha256:" + "d" * 64

#: The compose services, pinned as `tests/test_release_cli.py` pins them: what the
#: real file declares is the manifest tests' to prove, and this file's subject is what a
#: release does after it has deployed.
IMAGES = {"builder": "tomsquad-app:latest", "panel": "tomsquad-app:latest"}

SMOKE_PROJECT_FILE = REPO / "config" / "projects" / "smoke.yaml"
SMOKE_TASK_FILE = REPO / "config" / "release" / "smoke-task.yaml"

#: Exactly the arguments `create_task` accepts — no more and no fewer. The test
#: asserts the file carries this set and never a `stages` mapping;
#: `agentctl.planner_tools._task_arguments` is the other lock.
INTENT_KEYS = ("project", "title", "goal", "acceptance_criteria",
               "test_paths", "impl_paths", "acceptance")

#: The words 0038's CHECK allows, and the fifth word the panel needs for a
#: manifest nobody has smoked.
STATES = ("skipped", "progressing", "deployed", "degraded", "timeout")
NOT_SMOKED = "not smoked"


# --- counting only this test's rows --------------------------------------------------


def newest(conn, table: str) -> int:
    """The highest id ``table`` holds right now, or 0 — the marker a test counts from.

    The suite's database is session-scoped and shared by every test an xdist worker
    runs, so a count over a whole table asserts about that worker's history rather
    than about this test. Counting forward from a marker is this test's own fact.
    """
    found = conn.execute(f"SELECT COALESCE(max(id), 0) FROM {table}").fetchone()[0]
    conn.commit()
    return found


def smoke_rows(conn, manifest_id: int) -> list[dict]:
    """One manifest's smoke rows, oldest first, read by name and never by position."""
    columns = ("id", "manifest_id", "state", "task_id", "reason", "actor", "at")
    rows = conn.execute(
        f"SELECT {', '.join(columns)} FROM release_smoke"
        " WHERE manifest_id = %s ORDER BY id", (manifest_id,)).fetchall()
    conn.commit()
    return [dict(zip(columns, row)) for row in rows]


def state_of(conn, manifest_id: int) -> str:
    """The newest state for a manifest, or the fifth word when there is no row."""
    found = release.smoke_state(conn, manifest_id)
    return NOT_SMOKED if found is None else found["state"]


def smoke_task_id(conn, manifest_id: int) -> int:
    """The Task this manifest's smoke row names, or fail saying why there is none."""
    rows = smoke_rows(conn, manifest_id)
    assert rows, f"manifest {manifest_id} has no smoke row at all"
    assert rows[0]["task_id"] is not None, rows[0]
    return rows[0]["task_id"]


# --------------------------------------------------------------------------------------
# The seam: what a release reads and runs, handed in.
# --------------------------------------------------------------------------------------


class Runner:
    """A recorded runner: what the fake daemon holds, and every argv it was given.

    The same shape as `tests/test_release_cli.py`'s `Recorder`, written here so the
    two files do not import each other's internals. An image it does not hold
    answers with a non-zero exit, which is what a missing image does; a compose
    line answers with a success.
    """

    def __init__(self, digests):
        self.digests = dict(digests)
        self.calls: list[list[str]] = []

    def __call__(self, argv, *args, **kwargs):
        self.calls.append(list(argv))
        if argv[:3] == ["docker", "image", "inspect"]:
            name = argv[3]
            if name in self.digests:
                return SimpleNamespace(returncode=0,
                                       stdout=self.digests[name] + "\n", stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr="no such image")
        if "compose" in argv:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(f"an unexpected argv reached the runner: {argv!r}")

    def deploys(self) -> list[list[str]]:
        return [argv for argv in self.calls if "compose" in argv]


@pytest.fixture()
def compose(monkeypatch):
    """The compose file's services, pinned to two of this stack's own."""
    monkeypatch.setattr(release, "_declared", lambda deps: {
        name: {"image": spec} for name, spec in IMAGES.items()})
    monkeypatch.setattr(release, "services",
                        lambda path=release.COMPOSE_PATH: sorted(IMAGES))
    return dict(IMAGES)


@pytest.fixture(autouse=True)
def config_hash(monkeypatch):
    """The configuration hash, pinned: the real one needs the deployment's `.env`,
    and resolving it is the manifest tests' own to prove."""
    value = "e" * 64
    monkeypatch.setattr(release, "config_sha256", lambda knobs=None: value)
    return value


@pytest.fixture(autouse=True)
def pinned_revision(monkeypatch):
    """The revision every release here deploys, so no case needs a git checkout."""
    monkeypatch.setattr(release, "deployed_revision", lambda run=None: REVISION)


@pytest.fixture(autouse=True)
def no_project_image(monkeypatch):
    """The smoke project's own overlay image is built elsewhere; a release's smoke
    is filed into a queue and never carried in these cases, so nothing is built."""
    monkeypatch.setattr("agentctl.sandbox.ensure_project_image", lambda project: None)


@pytest.fixture()
def smoke_project(conn):
    """The committed smoke project, in the queue exactly as `bootstrap` copies it.

    Loaded by the loader bootstrap uses and synced by `sync_projects` — the same
    press — so a test's queue holds what a deployment's would. The release's
    `SMOKE_PROJECT` constant is checked against the file's own slug here, because
    the file is where the slug is decided.
    """
    loaded = projects.load_project(SMOKE_PROJECT_FILE)
    assert loaded["slug"] == release.SMOKE_PROJECT, (
        f"release.SMOKE_PROJECT is {release.SMOKE_PROJECT!r} and"
        f" {SMOKE_PROJECT_FILE.name} names {loaded['slug']!r}")
    projects.sync_projects(conn, [loaded])
    return loaded


def smoke_intent_file() -> dict:
    """The committed smoke intent, byte for byte, as YAML read it."""
    return yaml.safe_load(SMOKE_TASK_FILE.read_text(encoding="utf-8"))


def recorded(conn, *, actor="operator") -> int:
    """One manifest through the release's own `record`, as `apply` writes it."""
    return release.record(conn, release.manifest(
        revision=REVISION, schema=db.EXPECTED_SCHEMA_VERSION, config_sha="e" * 64,
        images={"builder": BUILDER_DIGEST, "panel": PANEL_DIGEST}), actor=actor)


def the_row(conn, manifest_id: int) -> dict:
    """One manifest, as `release.read` answers it."""
    [row] = release.read(conn, manifest_id)
    return row


def deps_for(runner, connect):
    """`release.Deps` over the recorded runner and the suite's connection factory."""
    return release.Deps(connect=connect, run=runner, revision=lambda: REVISION,
                        clock=time.monotonic)


def some_smoke_task(conn, smoke_project) -> int:
    """A Task the store may name: filed by the release's own door, so it is real.

    The `release_smoke` CHECK refuses `progressing` and `deployed` without a Task
    (0038), which is the store saying a state with nothing behind it is not a fact —
    so a case that writes one files a Task first, exactly as a release does.
    """
    return conn.execute(
        "SELECT tomsquad_file_smoke_task(%s, 'a title', 'a body', 'a command',"
        " %s::jsonb, 'release')",
        (release.SMOKE_PROJECT, ONE_STAGE)).fetchone()[0]


def project_id(conn, slug: str) -> int:
    row = conn.execute("SELECT id FROM projects WHERE slug = %s", (slug,)).fetchone()
    conn.commit()
    assert row is not None, f"no project {slug!r} in the queue"
    return row[0]


#: One Stage, as the filing door's `stages` argument takes it — the shape 0022 and 0038
#: both validate.
ONE_STAGE = ('[{"type": "report", "workers": [{"profile": "reporter",'
             ' "paths": []}]}]')


def _claim(conn, task_id: int, *, claimant: str = "stand-in") -> int:
    """The Task taken as a builder takes it; the claim epoch the claim wrote.

    The queue's own `claim` needs a workable Task and a project's limit; this writes
    the one row a claim is — `claimed`, its claimant and a moved epoch — so the
    transitions below can be fenced as the engine fences them.
    """
    row = queue.task(conn, task_id)
    assert row is not None, task_id
    conn.execute(
        "UPDATE tasks SET state = 'claimed', claimed_by = %s,"
        " claim_epoch = claim_epoch + 1, lease_expires_at = now() + interval '5 min'"
        " WHERE id = %s AND state = 'queued'", (claimant, task_id))
    conn.commit()
    return queue.task(conn, task_id)["claim_epoch"]


def arrive_at_reviewing(conn, task_id: int, *, pull: int) -> None:
    """A Task's ending *as the builder left it*, for the fast tier: `reviewing`.

    The transitions are `queue`'s own and are taken in its order, so the row left
    here is one the real engine could have left; what is fake is only *who* moved it,
    which is exactly what lets the fast tier prove the release's ordering without a
    Sandbox (the Docker tier drives the real engine).
    """
    epoch = _claim(conn, task_id)
    claimant = queue.task(conn, task_id)["claimed_by"]
    assert queue.transition(conn, task_id, "building", claimant=claimant, epoch=epoch)
    assert queue.set_pr(conn, task_id, claimant, epoch, pull,
                        f"http://forge.test/pull/{pull}", "f" * 40)
    assert queue.transition(conn, task_id, "reviewing", claimant=claimant, epoch=epoch)


def fail(conn, task_id: int, *, reason: str) -> None:
    """A Task's ending *as the builder left it*, for the fast tier: `failed`."""
    epoch = _claim(conn, task_id)
    claimant = queue.task(conn, task_id)["claimed_by"]
    assert queue.transition(conn, task_id, "building", claimant=claimant, epoch=epoch)
    assert queue.transition(conn, task_id, "failed", claimant=claimant, epoch=epoch,
                            reason=reason)


# --------------------------------------------------------------------------------------
# 1. The two committed files
# --------------------------------------------------------------------------------------


def test_the_smoke_project_is_one_loop_at_a_time_with_no_deliberate_mistake():
    """`config/projects/smoke.yaml`: the
    release's own project, loadable by the loader that discovers it.

    The mistakes the other project files carry on purpose are absent here, on
    purpose: this smoke runs after every release, and a Task designed to fail would
    make every release `degraded`.
    """
    loaded = projects.load_project(SMOKE_PROJECT_FILE)

    assert loaded["concurrency_limit"] == 1, "one smoke at a time"
    assert loaded["worker_image"] is None
    assert loaded["max_changed_files"] is None
    assert loaded["protected_paths"] == []
    assert loaded["docs"]["enabled"] is False
    assert loaded["architecture"]["enabled"] is False
    assert loaded["acceptance"]["runner"] == "pytest"
    assert stages.JUNIT_VARIABLE in loaded["acceptance"]["command"]


def test_the_smoke_project_is_discovered_by_load_all_like_every_other_project():
    """`load_all` scans `config/projects/` and
    nothing else, so this is the only directory in which the file is ever loaded —
    and it is, exactly once."""
    everything = projects.load_all(REPO / "config" / "projects")
    slugs = [project["slug"] for project in everything]

    assert slugs.count(release.SMOKE_PROJECT) == 1, slugs
    assert len(slugs) == len(set(slugs))


def test_the_smoke_project_is_a_permanent_repository_the_bootstrap_creates():
    """`repo_origin: bootstrap`: `bootstrap.run` creates this
    organisation and repository on every `up`, with the bot as a writer, the
    projection labels and branch protection — so the smoke Task has somewhere to
    push from the first release after an `up`, and nothing an operator must
    remember.

    It is **permanent, and not a throwaway**: nothing here deletes it, and it is a
    normal project — its own queue scope, its own loop, its own pull requests — in
    every sense. The alternative (`repo_origin: imported`) would
    leave the repository to an operator step, and this system has none that creates
    a smoke's repository, so a fresh deployment's first smoke would file a Task that
    could never be pushed — a smoke failing on its own scaffolding rather than on
    the release.
    """
    smoke = projects.load_project(SMOKE_PROJECT_FILE)

    assert smoke["repo_origin"] == "bootstrap"
    assert (smoke["owner"], smoke["repo"]) == ("tomsquad-smoke", "release-smoke")
    assert smoke["default_branch"] == "main"


def test_the_smoke_projects_pair_is_shared_with_no_other_project():
    """`UNIQUE (owner, repo)` in the queue's `projects` (0001): the smoke project's
    owner and repository name are its own, so registering it can neither collide
    with, nor silently take over, a project already in `config/projects/`."""
    everything = projects.load_all(REPO / "config" / "projects")
    smoke = projects.load_project(SMOKE_PROJECT_FILE)
    others = [p for p in everything if p["slug"] != smoke["slug"]]

    assert not [p for p in others if p["slug"] == smoke["slug"]]
    assert not [p for p in others
                if (p["owner"], p["repo"]) == (smoke["owner"], smoke["repo"])]


def test_the_smoke_project_is_in_the_directory_the_loader_reads():
    """`config/projects/`, not `config/release/`: `load_all` scans that
    directory only, so a project file anywhere else would never be loaded."""
    names = [path.name for path in (REPO / "config" / "projects").glob("*.yaml")]

    assert "smoke.yaml" in names, names
    assert not (REPO / "config" / "release" / "smoke-project.yaml").exists()


def test_the_smoke_intent_carries_exactly_the_arguments_create_task_accepts():
    """`config/release/smoke-task.yaml` is a Task's *intent*, not a plan: exactly the
    seven arguments `create_task` takes for one, and never a `stages` mapping — the
    Stages are built from the paths by `stages.plan_from_intent`, the same function
    a Planner's Task goes through."""
    intent = smoke_intent_file()

    assert set(intent) == set(INTENT_KEYS), sorted(intent)
    assert "stages" not in intent
    assert intent["project"] == release.SMOKE_PROJECT
    assert isinstance(intent["acceptance_criteria"], list) and intent["acceptance_criteria"]
    assert all(isinstance(criterion, str) and criterion.strip()
               for criterion in intent["acceptance_criteria"])
    assert isinstance(intent["test_paths"], list) and intent["test_paths"]
    assert isinstance(intent["impl_paths"], list) and intent["impl_paths"]
    assert stages.JUNIT_VARIABLE in intent["acceptance"]


def test_the_smoke_intent_builds_a_plan_the_scheduler_can_run():
    """The intent is validated by the engine's own function before it reaches the
    queue — the same one `create_task` runs — so a smoke Task that could not be
    carried is refused there, by name, rather than at a gate that would fail it."""
    intent = smoke_intent_file()
    plan, acceptance = stages.plan_from_intent(
        {key: intent[key] for key in ("test_paths", "impl_paths", "acceptance")},
        profiles_dir=REPO / "profiles", project=intent["project"])

    assert acceptance == intent["acceptance"]
    assert [stage["type"] for stage in plan] == ["test", "implementation", "report"]
    owned = {stage["type"]: stage["workers"][0]["paths"] for stage in plan[:2]}
    assert owned["test"] == intent["test_paths"]
    assert owned["implementation"] == intent["impl_paths"]
    # The implementation Worker owns no part of the frozen test file.
    for path in owned["implementation"]:
        assert not any(path == root or path.startswith(root.rstrip("/") + "/")
                       for root in owned["test"]), path

# --------------------------------------------------------------------------------------
# 2. Filing: the release writes a parked Task and appends `progressing`
# --------------------------------------------------------------------------------------


def test_a_release_files_the_smoke_task_and_does_not_release_it(
        compose, smoke_project, conn, db_connect):
    """`smoke()` files the committed intent as a **parked** Task and appends one
    `progressing` row naming it. It does not release it: what a release
    starts is a record of what it asked for, and the Task waits for the human."""
    manifest_id = recorded(conn)
    tasks_before = newest(conn, "tasks")
    smoke_before = newest(conn, "release_smoke")
    runner = Runner({spec: PANEL_DIGEST for spec in IMAGES.values()})

    filed = release.smoke(deps_for(runner, db_connect), the_row(conn, manifest_id))

    assert isinstance(filed, int), filed
    assert filed > tasks_before
    task = queue.task(conn, filed)
    assert task["state"] == "parked", (
        f"the release changed the Task's state to {task['state']!r}")
    assert task["created_by"] == "release"
    intent = smoke_intent_file()
    assert task["title"] == intent["title"]
    assert task["body"] == stages.render_body(intent["goal"],
                                              intent["acceptance_criteria"])
    assert task["acceptance"] == intent["acceptance"]
    assert task["project_id"] == project_id(conn, release.SMOKE_PROJECT)

    mine = [row for row in smoke_rows(conn, manifest_id) if row["id"] > smoke_before]
    assert len(mine) == 1, mine
    assert mine[0]["state"] == "progressing"
    assert mine[0]["task_id"] == filed
    assert state_of(conn, manifest_id) == "progressing"
    # Filing runs no command line at all: the deploy was the apply's, not the smoke's.
    assert runner.calls == [], runner.calls


def test_the_smoke_task_is_filed_byte_for_byte_from_the_committed_intent(
        compose, smoke_project, conn, db_connect):
    """The test files the Task from the committed intent
    and compares it with what the release wrote. Nothing is improvised — the body is
    the one layout the engine renders from the goal and the criteria, and the
    Acceptance Command is the file's own string."""
    manifest_id = recorded(conn)
    runner = Runner({spec: PANEL_DIGEST for spec in IMAGES.values()})
    intent = smoke_intent_file()

    filed = release.smoke(deps_for(runner, db_connect), the_row(conn, manifest_id))

    task = queue.task(conn, filed)
    assert task["body"] == stages.render_body(intent["goal"],
                                              intent["acceptance_criteria"])
    plan = queue.plan(conn, filed)
    paths = {stage["type"]: stage["workers"][0]["paths"] for stage in plan["stages"]}
    assert paths["test"] == intent["test_paths"]
    assert paths["implementation"] == intent["impl_paths"]
    assert plan["acceptance"] == intent["acceptance"]
    assert [stage["type"] for stage in plan["stages"]] == [
        "test", "implementation", "report"]


def test_the_smoke_task_is_workable_for_no_one_until_it_is_released(
        compose, smoke_project, conn, db_connect):
    """A parked Task is not workable: the builder claims `queued` Tasks and nothing
    else, so nothing can run the smoke before the human's own press."""
    manifest_id = recorded(conn)
    runner = Runner({spec: PANEL_DIGEST for spec in IMAGES.values()})

    release.smoke(deps_for(runner, db_connect), the_row(conn, manifest_id))

    assert queue.workable(conn, project_id(conn, release.SMOKE_PROJECT)) == []


def test_the_smoke_project_refuses_a_second_smoke_while_one_is_still_running(
        compose, smoke_project, conn, db_connect):
    """One scope per project: while a smoke Task stands undone in the smoke
    project, a new smoke is refused by name rather than filed behind it — the second
    release fails loudly, and the first release's own smoke is untouched."""
    runner = Runner({spec: PANEL_DIGEST for spec in IMAGES.values()})
    first = recorded(conn)
    filed = release.smoke(deps_for(runner, db_connect), the_row(conn, first))
    second = recorded(conn)
    tasks_before = newest(conn, "tasks")

    with pytest.raises(release.ReleaseRefused) as caught:
        release.smoke(deps_for(runner, db_connect), the_row(conn, second))

    assert str(filed) in str(caught.value)
    assert newest(conn, "tasks") == tasks_before, "a second Task was filed anyway"
    assert smoke_rows(conn, second) == []


def test_a_finished_smoke_lets_the_next_one_file(compose, smoke_project, conn,
                                                 db_connect):
    """The refusal is about a smoke still running; once its Task is settled the next
    release files its own."""
    runner = Runner({spec: PANEL_DIGEST for spec in IMAGES.values()})
    first = recorded(conn)
    filed = release.smoke(deps_for(runner, db_connect), the_row(conn, first))
    queue.approve(conn, filed, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (filed,))
    conn.execute("SELECT tomsquad_cancel(%s, 'human')", (filed,))
    conn.commit()

    second = recorded(conn)
    again = release.smoke(deps_for(runner, db_connect), the_row(conn, second))

    assert again != filed
    assert state_of(conn, second) == "progressing"


def test_a_smoke_filed_before_the_project_registered_refuses_by_name(
        compose, conn, db_connect):
    """The filing door raises `unknown project` from the migration; the release says so
    in its own words, naming the slug a bootstrap has not registered yet."""
    manifest_id = recorded(conn)
    runner = Runner({spec: PANEL_DIGEST for spec in IMAGES.values()})

    with pytest.raises(release.ReleaseRefused) as caught:
        release.smoke(deps_for(runner, db_connect), the_row(conn, manifest_id))

    assert release.SMOKE_PROJECT in str(caught.value)
    assert "project" in str(caught.value)

# --------------------------------------------------------------------------------------
# 3. What an outcome means: `deployed`, `degraded`, `timeout`, and the fifth word
# --------------------------------------------------------------------------------------


def test_the_fifth_word_is_the_absence_of_a_row(conn):
    """A manifest with no `release_smoke` row reads `not smoked`, and
    that is a display rule, not a state: no row is ever written to say it."""
    manifest_id = recorded(conn)

    assert release.smoke_state(conn, manifest_id) is None
    assert smoke_rows(conn, manifest_id) == []
    assert state_of(conn, manifest_id) == NOT_SMOKED


def test_the_smoke_state_is_read_forward_never_rewritten(conn, smoke_project):
    """Append-only, and read forward: the newest row is the state and the older ones
    are history. The same `progressing` row the release wrote still says
    `progressing` after a later fact is appended."""
    manifest_id = recorded(conn)
    conn.execute(
        "INSERT INTO release_smoke (manifest_id, state, task_id, reason, actor)"
        " VALUES (%s, 'progressing', %s, '', 'release')",
        (manifest_id, some_smoke_task(conn, smoke_project)))
    conn.execute(
        "INSERT INTO release_smoke (manifest_id, state, reason, actor)"
        " VALUES (%s, 'skipped', 'restoring a release that passed one', 'cli')",
        (manifest_id,))
    conn.commit()

    assert [row["state"] for row in smoke_rows(conn, manifest_id)] == [
        "progressing", "skipped"]
    assert release.smoke_state(conn, manifest_id)["state"] == "skipped"


def test_a_smoke_that_reaches_reviewing_is_deployed_and_only_then(
        compose, smoke_project, conn, db_connect):
    """The required order: the release is `progressing` while the Task is
    waiting, and the `deployed` row is written by `await_smoke` **after** the Task is
    `reviewing` — never before, and never by the release itself."""
    manifest_id = recorded(conn)
    runner = Runner({spec: PANEL_DIGEST for spec in IMAGES.values()})
    filed = release.smoke(deps_for(runner, db_connect), the_row(conn, manifest_id))
    queue.approve(conn, filed, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (filed,))
    conn.commit()

    assert [row["state"] for row in smoke_rows(conn, manifest_id)] == ["progressing"]
    assert state_of(conn, manifest_id) == "progressing"

    arrive_at_reviewing(conn, filed, pull=7)
    outcome = release.await_smoke(conn, filed, manifest_id=manifest_id, timeout=5.0)

    assert outcome == "reviewing"
    states = [row["state"] for row in smoke_rows(conn, manifest_id)]
    assert states == ["progressing", "deployed"]
    newest_row = release.smoke_state(conn, manifest_id)
    assert newest_row["task_id"] == filed
    assert newest_row["id"] > min(row["id"] for row in smoke_rows(conn, manifest_id))


def test_a_smoke_that_fails_is_degraded_and_names_its_gate(
        compose, smoke_project, conn, db_connect):
    """A failed smoke is `degraded`, and it names the Task and the gate: an operator
    reads why from the row, not from a log."""
    manifest_id = recorded(conn)
    runner = Runner({spec: PANEL_DIGEST for spec in IMAGES.values()})
    filed = release.smoke(deps_for(runner, db_connect), the_row(conn, manifest_id))
    queue.approve(conn, filed, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (filed,))
    conn.commit()

    fail(conn, filed, reason="test: 0 of 1 tests passed")

    outcome = release.await_smoke(conn, filed, manifest_id=manifest_id, timeout=5.0)
    row = release.smoke_state(conn, manifest_id)

    assert outcome == "failed"
    assert row["state"] == "degraded"
    assert str(filed) in row["reason"]
    assert "test: 0 of 1 tests passed" in row["reason"]


def test_a_deadline_with_no_reviewing_task_reads_timeout_and_says_what_waited(
        compose, smoke_project, conn, db_connect):
    """The deadline ends the wait as `timeout`; the row says what the release was still
    waiting for — the Task, its state and its pull request — not a bare timestamp."""
    manifest_id = recorded(conn)
    runner = Runner({spec: PANEL_DIGEST for spec in IMAGES.values()})
    filed = release.smoke(deps_for(runner, db_connect), the_row(conn, manifest_id))

    outcome = release.await_smoke(conn, filed, manifest_id=manifest_id, timeout=0.0)
    row = release.smoke_state(conn, manifest_id)

    assert outcome == "timeout"
    assert row["state"] == "timeout"
    assert str(filed) in row["reason"]
    assert "deadline" in row["reason"], row["reason"]
    assert "release" in row["reason"].lower(), row["reason"]


def test_the_only_words_the_outcomes_produce_are_the_stores_own():
    """The outcome vocabulary is a closed set: `await_smoke` answers one of three words
    and each maps to one of the record's five — `not smoked` is never among them,
    because it names the absence of a row and is never written."""
    assert release.OUTCOMES == ("reviewing", "failed", "timeout")
    assert set(release.STATE_OF) == set(release.OUTCOMES)
    assert set(release.STATE_OF.values()) <= set(STATES)
    assert release.NOT_SMOKED not in set(release.STATE_OF.values())

# --------------------------------------------------------------------------------------
# 4. The CLI: `apply` ends by calling `smoke`; `status` prints the last smoke state
# --------------------------------------------------------------------------------------
#
# The CLI's own gateway (`_release_deps`) is replaced, as tests/test_release_cli.py replaces it: the
# endpoint is a runner this file writes, and the rest of the path — `plan`, `apply`,
# `smoke`, the pre-flight — is the real one.


@pytest.fixture(autouse=True)
def the_preflights_own_code(monkeypatch):
    """`EXPECTED` is this release's code's own answer, pinned to what the database is.

    The constant is read from ``db.EXPECTED_SCHEMA_VERSION`` and belongs to the
    migration that raises it.
    What this file proves is what a release does
    once its pre-flight agrees — filing, waiting and the five words — not which
    migration landed last, so the constant is pinned to the live database's version
    for these cases; ``tests/test_release_manifest.py`` and ``tests/test_release_cli.py``
    own the constant itself.
    """
    monkeypatch.setattr(release, "EXPECTED", db.EXPECTED_SCHEMA_VERSION)


@pytest.fixture()
def cli_release(monkeypatch):
    """The CLI's own release seam, with every fact but the database handed in.

    `_release_deps` builds `Deps` from `_db_connection` and `subprocess.run` in
    production; this hands in the same connection the command was given and a recorded
    runner, so a release runs with no daemon, no compose and no network — the release tests' own
    convention, and the reason every case here can assert on the argv list.
    """

    def install(digests):
        runner = Runner(digests)
        real = cli._release_deps

        def factory(connect):
            borrowed = dict(vars(real(connect)))
            return release.Deps(connect=borrowed["connect"], run=runner,
                                revision=lambda: REVISION,
                                clock=time.monotonic, owns=borrowed["owns"])

        monkeypatch.setattr(cli, "_release_deps", factory)
        return runner

    return install


def run(capsys, *argv, connect=None):
    code = cli.main(list(argv), connect=connect)
    captured = capsys.readouterr()
    return code, captured.out


def test_release_status_is_one_of_the_releases_verbs():
    """`status` joins `plan` and `apply` in the release module's own list, which the
    CLI reads — so the parser and the dispatch cannot name different verbs."""
    assert "status" in release.RELEASE_VERBS
    assert cli.RELEASE_VERBS == release.RELEASE_VERBS


def test_release_apply_files_the_smoke_and_says_which_task_to_release(
        compose, cli_release, capsys, smoke_project, conn, db_connect):
    """`release apply` records, deploys once, then calls `smoke`: the manifest's row
    reads `progressing`, the smoke Task exists parked, and the output names it, so a
    person knows which Task the human's press is for."""
    runner = cli_release({spec: PANEL_DIGEST for spec in IMAGES.values()})
    manifests_before = newest(conn, "release_manifests")

    code, out = run(capsys, "release", "apply", connect=db_connect)

    assert code == 0, out
    mine = [row for row in release.read(conn) if row["id"] > manifests_before]
    assert len(mine) == 1, mine
    manifest_id = mine[0]["id"]
    row = release.smoke_state(conn, manifest_id)
    assert row is not None and row["state"] == "progressing"
    assert queue.task(conn, row["task_id"])["state"] == "parked"
    assert f"Task {row['task_id']}" in out, out
    assert len(runner.deploys()) == 1, runner.calls
    assert "progressing" in out, out


def test_release_apply_names_the_smoke_task_in_the_line_a_person_reads(
        compose, cli_release, capsys, smoke_project, conn, db_connect):
    """The sentence says what the state is and what feeds it: a release is not
    deployed until its smoke Task reaches `reviewing`, and the Task's id is named so
    the reader can release it."""
    runner = cli_release({spec: PANEL_DIGEST for spec in IMAGES.values()})
    assert runner is not None

    code, out = run(capsys, "release", "apply", connect=db_connect)

    assert code == 0, out
    assert "reviewing" in out, out
    assert "smoke" in out.lower(), out


def test_release_status_prints_the_last_releases_smoke_state(conn, smoke_project):
    """`release status` is a read of the two stores: the last manifest and its newest
    smoke row, so a person sees what the last release's smoke decided."""
    manifest_id = recorded(conn)
    task = some_smoke_task(conn, smoke_project)
    conn.execute(
        "INSERT INTO release_smoke (manifest_id, state, task_id, reason, actor)"
        " VALUES (%s, 'deployed', %s, %s, 'release')",
        (manifest_id, task, f"Task {task} reached reviewing with pull request 2"))
    conn.commit()

    text = "\n".join(release.status(conn))

    assert f"release {manifest_id}" in text, text
    assert "deployed" in text, text
    assert "pull request 2" in text, text


def test_release_status_of_a_manifest_nobody_smoked_reads_the_fifth_word(conn):
    """The fifth word: a release with no smoke reads `not smoked`
    rather than printing nothing where a state goes."""
    manifest_id = recorded(conn)

    text = "\n".join(release.status(conn))

    assert f"release {manifest_id}" in text, text
    assert NOT_SMOKED in text, text


def test_release_status_with_no_release_at_all_is_a_sentence(conn):
    """No release has ever been recorded: the answer is a sentence, not an empty print
    and not a traceback."""
    if release.read(conn):
        pytest.skip("this worker's database already holds a release")

    lines = release.status(conn)

    assert len(lines) == 1, lines
    assert "no release" in lines[0].lower(), lines

# --------------------------------------------------------------------------------------
# 5. The grants: the panel's door files a Task, and neither door is wider than that
# --------------------------------------------------------------------------------------


def test_the_panel_role_may_execute_the_smoke_door(smoke_project, conn):
    """A function with a name and a purpose, granted to the role that
    needs it — the release runs as the panel's role, so this door must be in its
    reach — and not one line of the Planner's door beside it."""
    conn.rollback()
    privileges = conn.execute(
        "SELECT has_function_privilege('tomsquad_panel',"
        " 'tomsquad_file_smoke_task(text, text, text, text, jsonb, text)', 'EXECUTE'),"
        " has_function_privilege('tomsquad_panel',"
        " 'tomsquad_create_parked_task(text, text, text, text, jsonb, integer, text, text, text)',"
        " 'EXECUTE')").fetchone()
    conn.commit()

    assert tuple(privileges) == (True, False), privileges


def test_the_panel_role_cannot_execute_the_planners_door(conn):
    """The Planner's `tomsquad_create_parked_task` takes a priority and a planner key,
    so it can file any Task. The panel's role does not get it (0022), and nothing here
    widens that."""
    conn.rollback()
    conn.execute("SET ROLE tomsquad_panel")
    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT tomsquad_create_parked_task('x', 't', 'b', 'a',"
                         " '[]'::jsonb, 0, 'planner')")
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")
        conn.commit()


def test_the_smoke_store_grants_reads_forward_and_no_write_back(conn):
    """Insert-only through the grants: the panel inserts and selects, the builder
    selects, and neither may update or delete a row."""
    conn.rollback()
    grants = conn.execute(
        "SELECT grantee, privilege_type FROM information_schema.role_table_grants"
        " WHERE table_name = 'release_smoke'").fetchall()
    conn.commit()
    tables = {(grantee, privilege) for grantee, privilege in grants
              if grantee in ("tomsquad_panel", "tomsquad_builder")}

    assert ("tomsquad_panel", "SELECT") in tables
    assert ("tomsquad_panel", "INSERT") in tables
    assert ("tomsquad_panel", "UPDATE") not in tables
    assert ("tomsquad_panel", "DELETE") not in tables
    assert ("tomsquad_builder", "SELECT") in tables
    assert not {p for g, p in tables if g == "tomsquad_builder"} & {
        "INSERT", "UPDATE", "DELETE"}


def test_the_panel_role_cannot_update_or_delete_a_smoke_row(conn, smoke_project):
    """The absence is a privilege, not a convention: an UPDATE as the panel's role is
    refused by the database itself."""
    manifest_id = recorded(conn)
    conn.execute(
        "INSERT INTO release_smoke (manifest_id, state, reason, actor)"
        " VALUES (%s, 'skipped', 'why', 'cli')", (manifest_id,))
    conn.commit()

    conn.execute("SET ROLE tomsquad_panel")
    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE release_smoke SET state = 'deployed'")
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")
        conn.commit()

    assert state_of(conn, manifest_id) == "skipped"
# --------------------------------------------------------------------------------------
# 6. Nothing in the release releases, and nothing outside the command files a smoke
# --------------------------------------------------------------------------------------


def _called_names(target: Path) -> set:
    """Every function this module *calls*, by bare name or by attribute — a word in a
    docstring is never a call."""
    tree = ast.parse(target.read_text(encoding="utf-8"), filename=str(target))
    names = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            names.add(func.id)
        elif isinstance(func, ast.Attribute):
            names.add(func.attr)
    return names


def test_agentctl_release_never_releases_a_task():
    """The hard rule: the release **files** the Task.
    Its module calls no release function at all, and does not name the SQL either."""
    target = REPO / "agentctl" / "release.py"
    called = _called_names(target)
    for name in ("release", "requeue", "cancel", "HUMAN_ACTIONS"):
        assert name not in called, f"agentctl/release.py calls {name}"
    text = target.read_text(encoding="utf-8")
    for statement in ("tomsquad_release", "tomsquad_cancel", "tomsquad_requeue"):
        assert f"SELECT {statement}(" not in text, statement


def test_the_cli_reaches_the_human_actions_only_through_its_own_table():
    """The CLI's one route to a Task action is `HUMAN_ACTIONS[action]`, which is the
    human's `agentctl release <task-id>`; no release verb enters that table, so a
    release of the stack can never release a Task by a name collision."""
    assert cli.HUMAN_ACTIONS["release"] is queue.release
    assert not set(release.RELEASE_VERBS) & set(cli.HUMAN_ACTIONS)


TREE = ("agentctl/builder.py", "agentctl/lifecycle.py", "planner_panel", "agentctl/tph")


def _python_files(path: Path):
    if path.is_dir():
        yield from sorted(path.rglob("*.py"))
    elif path.is_file():
        yield path


def _names_the_function(path: Path, function: str) -> bool:
    """Whether a module *calls* ``<something>.<function>(...)`` — a tree walk."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules = {"release"}
    functions = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("release"):
            for alias in node.names:
                if alias.name == function:
                    functions.add(alias.asname or alias.name)
                elif alias.name == "*":
                    functions.add(function)
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.endswith("release"):
                    modules.add(alias.asname or alias.name.split(".")[-1])
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = node.func
        if isinstance(target, ast.Attribute) and target.attr == function:
            owner = target.value
            while isinstance(owner, ast.Attribute):
                owner = owner.value
            if isinstance(owner, ast.Name) and owner.id in modules:
                return True
        if isinstance(target, ast.Name) and target.id in functions:
            return True
    return False


@pytest.mark.parametrize("relative", TREE)
def test_no_module_outside_the_cli_files_or_waits_for_a_smoke(relative):
    """The builder, the lifecycle loops, the panel and TPH name
    neither `smoke` nor `await_smoke` as a call — a smoke starts only from the
    human's release command, and only the command waits for one.

    `smoke_state` is **not** one of those two. It starts nothing and waits for
    nothing: it reads the newest row of an insert-only store, and the Release
    view is required by its own contract to read it (it shows "the smoke
    Task with its state"). Forbidding the *read* would forbid the surface the
    record demands.
    """
    path = REPO / relative
    assert path.exists(), relative
    offenders = []
    for module in _python_files(path):
        for function in ("smoke", "await_smoke"):
            if _names_the_function(module, function):
                offenders.append((module.relative_to(REPO).as_posix(), function))
    assert offenders == []


def test_they_are_called_from_the_command_and_the_module_alone():
    """Walked over the whole package: only `agentctl/cli.py` and `agentctl/release.py`
    itself **start or wait for** a smoke.

    `smoke_state` is deliberately outside this set: it reads the newest row of an
    insert-only store and starts nothing, and the Release view must read it to
    show the state.
    """
    starters = set()
    readers = set()
    for base in (REPO / "agentctl", REPO / "planner_panel"):
        for module in _python_files(base):
            if "__pycache__" in module.parts or "migrations" in module.parts:
                continue
            for function in ("smoke", "await_smoke"):
                if _names_the_function(module, function):
                    starters.add(module.relative_to(REPO).as_posix())
            if _names_the_function(module, "smoke_state"):
                readers.add(module.relative_to(REPO).as_posix())
    assert starters <= {"agentctl/cli.py", "agentctl/release.py"}, starters
    # The readers: the module that owns the store, the command, and the one
    # surface the contract requires.
    assert readers <= {"agentctl/cli.py", "agentctl/release.py",
                       "planner_panel/routes/release.py"}, readers

# --------------------------------------------------------------------------------------
# 7. The Docker tier: a real fake-model Task through the real gates (requires_docker)
# --------------------------------------------------------------------------------------
#
# The scaffolding is `tests/test_carry.py`'s, copied deliberately: a bare
# repository standing in for the forge's remote, an in-memory `ForgejoClient`, a
# `FakeModel` on 127.0.0.1 as the endpoint, and the builder's own per-claim
# execution — its thread, its heartbeat and its own connection. The only thing the
# test does not start is the process's loop; it starts the thread the loop would.

OWNER = "tomsquad-smoke"
REPO_NAME = "release-smoke"
DEFAULT_BRANCH = "main"
NOTE = "Added the smoke probe and the test that covers it.\n"


@pytest.fixture()
def forge_root(tmp_path):
    """`<root>/<owner>/<repo>.git` — the shape `deps.forge_url` prefixes."""
    import subprocess

    from _support import _git

    root = tmp_path / "forge"
    remote = root / OWNER / f"{REPO_NAME}.git"
    remote.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "--bare", "-b", DEFAULT_BRANCH, str(remote)],
                   capture_output=True, check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(remote), str(seed)],
                   capture_output=True, check=True)
    (seed / "README.md").write_text("the smoke project\n", encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed",
         "commit", "-m", "seed", cwd=seed)
    _git("push", "origin", DEFAULT_BRANCH, cwd=seed)
    return root


class FakeForgejo:
    """An in-memory `ForgejoClient`: a pull request is the only thing that matters.

    The real client is exercised elsewhere; here the point is that the smoke Task
    ends in exactly one open pull request, and that nothing reads an issue.
    """

    def __init__(self):
        self.pulls = []
        self.created = []

    def find_open_pull(self, owner, repo, head):
        for pull in self.pulls:
            if pull["state"] == "open" and pull["head"]["ref"] == head:
                return pull
        return None

    def create_pull(self, owner, repo, *, base, head, title, body):
        number = len(self.pulls) + 1
        pull = {"number": number, "state": "open", "title": title, "body": body,
                "head": {"ref": head}, "base": {"ref": base},
                "html_url": f"http://forge.test/{owner}/{repo}/pulls/{number}"}
        self.pulls.append(pull)
        self.created.append(pull)
        return pull

    def edit_pull(self, owner, repo, number, **fields):
        pull = self.get_pull(owner, repo, number)
        pull.update(fields)
        return pull

    def get_pull(self, owner, repo, number):
        for pull in self.pulls:
            if pull["number"] == number:
                return pull
        raise KeyError(number)


def _worker(script):
    """A scripted Worker: ``script[stage]`` is the list of files that Stage writes."""

    def respond(request):
        messages = request.get("messages") or []
        if any(message.get("role") == "tool" for message in messages):
            return {"content": "done"}
        writes = script.get(_stage_of(messages)) or []
        if not writes:
            return {"content": "nothing to do"}
        return {"tool_calls": [{"name": "write_file",
                                "arguments": {"path": path, "content": content}}
                               for path, content in writes]}
    return respond


def _deps(forge_root, tmp_path, url, forge):
    """The Scheduler's seam, as the builder builds it, with the endpoint handed in."""
    return carry.Deps(
        engine=config.EngineSettings(),
        forge=forge,
        model=ModelClient(config.ModelSettings(
            base_url=url, model_id="fake-model", api_key=None)),
        model_id="fake-model",
        git_user="tomsquad-bot",
        git_token="bot-token",
        forge_url=str(forge_root),
        root=tmp_path / "checkouts",
        paused=lambda project_id: False,
        clock=time.monotonic,
    )


def _carry_it(conn, fresh_db, project, deps, *, patience=180.0) -> int:
    """Carry the project's one released Task through the builder's own execution.

    `ProjectLoop` starts one thread per claim, with its own connection and its own
    heartbeat; the smoke project's limit is 1, so this is exactly one of them. The
    heartbeat, the Sandbox sweep and the carry are the builder's own.
    """
    from _support import _claim

    loop = builder.ProjectLoop(project, deps, connect=lambda: db.connect_dsn(fresh_db),
                               claimant="smoke-test")
    claim = _claim(conn, project.id, "smoke-test")
    assert claim is not None, "nothing was workable: the smoke was never released"
    loop._start(claim)
    deadline = time.monotonic() + patience
    while time.monotonic() < deadline:
        threads = list(loop._running.values())
        for thread in threads:
            thread.join(timeout=0.2)
        if not any(thread.is_alive() for thread in threads):
            return claim.task["id"]
    raise AssertionError(f"the smoke Task did not end within {patience}s")


def _smoke_ready(conn, db_connect, forge_root):
    """A recorded manifest, the release's filed smoke Task, and the project pointing
    at the remote this test stands up. Returns the project and the Task's id."""
    manifest_id = recorded(conn)
    runner = Runner({spec: PANEL_DIGEST for spec in IMAGES.values()})
    filed = release.smoke(deps_for(runner, db_connect), the_row(conn, manifest_id))
    project_id = conn.execute(
        "SELECT id FROM projects WHERE slug = %s",
        (release.SMOKE_PROJECT,)).fetchone()[0]
    conn.execute(
        "UPDATE projects SET owner = %s, repo = %s, default_branch = %s WHERE id = %s",
        (OWNER, REPO_NAME, DEFAULT_BRANCH, project_id))
    conn.commit()
    assert (forge_root / OWNER / f"{REPO_NAME}.git").exists()
    return _project_row(conn, project_id), manifest_id, filed


@requires_docker
def test_a_real_smoke_is_deployed_only_once_its_task_is_reviewing(
        conn, fresh_db, forge_root, tmp_path, image, smoke_project, db_connect):
    """The acceptance criterion, driven for real.

    A release files the smoke Task; **the test** then releases it as the human would
    — `queue.release`, on the owner's connection, standing in for the human's press
    exactly as `tests/test_carry.py:268` does — and an ordinary builder carries it
    through the real Sandbox and the real gates. It reaches `reviewing` with exactly
    one open pull request nobody merges, and only then does `await_smoke` append
    `deployed`, on a row whose id is greater than the `progressing` row's.
    """
    project, manifest_id, filed = _smoke_ready(conn, db_connect, forge_root)
    before = release.smoke_state(conn, manifest_id)
    assert before["state"] == "progressing"
    assert queue.task(conn, filed)["state"] == "parked"
    queue.approve(conn, filed, "panel")
    assert queue.release(conn, filed, "panel") is True

    test_path = smoke_intent_file()["test_paths"][0]
    impl_path = smoke_intent_file()["impl_paths"][0]
    fake = FakeModel(_worker({
        "test": [(test_path,
                  "def test_k1_probe():\n"
                  "    import smoke_probe\n"
                  "    assert smoke_probe.probe() == 1\n"
                  "\n\ndef test_k2_docstring():\n"
                  "    import smoke_probe\n"
                  "    assert smoke_probe.probe.__doc__\n")],
        "implementation": [(impl_path,
                            "def probe():\n"
                            "    \"\"\"Return 1, which is the whole smoke.\"\"\"\n"
                            "    return 1\n")],
        "report": [(".tomsquad/note.md", NOTE)],
    }))
    url = fake.start()
    forge = FakeForgejo()
    try:
        _carry_it(conn, fresh_db, project, _deps(forge_root, tmp_path, url, forge))
    finally:
        fake.stop()

    task = queue.task(conn, filed)
    assert task["state"] == "reviewing", task["state"]
    assert task["pr_number"] == 1
    assert len(forge.created) == 1, forge.created
    assert not forge.created[0]["title"].startswith("WIP: "), "a success is no draft"
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    assert smoke_intent_file()["impl_paths"][0] in _remote_paths(remote, _branch(filed))

    assert release.await_smoke(conn, filed, manifest_id=manifest_id,
                               timeout=1.0) == "reviewing"

    after = release.smoke_state(conn, manifest_id)
    assert after["state"] == "deployed"
    assert after["id"] > before["id"], "the deployed row was not appended after"
    assert "pull request 1" in after["reason"], after["reason"]


@requires_docker
def test_a_real_smoke_that_fails_its_gate_is_degraded(
        conn, fresh_db, forge_root, tmp_path, image, smoke_project, db_connect):
    """The failure half, driven for real.

    The fake test Worker writes a file outside the path it owns, so the real path
    gate refuses the attempt: the Task ends `failed` with its gate's reason, one
    *draft* pull request carries the Failure Report, and the release reads
    `degraded` — naming the Task and the gate, and never `deployed`.
    """
    project, manifest_id, filed = _smoke_ready(conn, db_connect, forge_root)
    queue.approve(conn, filed, "panel")
    assert queue.release(conn, filed, "panel") is True

    test_path = smoke_intent_file()["test_paths"][0]
    impl_path = smoke_intent_file()["impl_paths"][0]
    # The test Worker reaches a file it does not own: the real path gate refuses it
    # (tests/test_carry.py's own case), and the Task ends `failed` with its gate.
    fake = FakeModel(_worker({
        "test": [(test_path, "def test_probe():\n    assert True\n"),
                 (impl_path, "def probe():\n    return 1\n")],
        "implementation": [(impl_path, "def probe():\n    return 1\n")],
        "report": [(".tomsquad/note.md", "done\n")],
    }))
    url = fake.start()
    forge = FakeForgejo()
    try:
        _carry_it(conn, fresh_db, project, _deps(forge_root, tmp_path, url, forge))
    finally:
        fake.stop()

    task = queue.task(conn, filed)
    assert task["state"] == "failed", task["state"]
    assert task["failure_reason"], "a failed smoke names its cause in the queue"
    assert len(forge.created) == 1, forge.created
    assert forge.created[0]["title"].startswith("WIP: "), "a failure opens a draft"

    assert release.await_smoke(conn, filed, manifest_id=manifest_id,
                               timeout=1.0) == "failed"

    row = release.smoke_state(conn, manifest_id)
    assert row["state"] == "degraded"
    assert f"Task {filed}" in row["reason"], row["reason"]
    assert task["failure_reason"] in row["reason"], row["reason"]
