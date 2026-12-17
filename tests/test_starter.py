"""tests/test_starter.py — the starter pull request of a new project.

A project created from now on keeps documentation and an Architecture Model, so
creating it asks for one pull request that adds their files: the docs
directory and an empty Structurizr workspace at the model's path. The builder
opens it with the Bot Account; the owner merges it or closes it.

These cases hold:

- the files: the workspace passes the product's own pre-screen and parses —
  against the pinned service in the Docker tier — to a model with no element,
  and the docs directory's file is not a Documentation Unit;
- the request: the panel's create files it on the owner's connection, the
  builder answers it and the panel reads it, each under its own role;
- the builder: it opens one pull request with exactly the missing files, says
  why a try failed and tries again later, opens none when the default branch
  already holds the files, and records a pull request the owner closed
  unmerged — and never one that was merged, which the files say;
- the reading: the builder records at each new default-branch head whether the
  files are there, from the export the outline is rendered from, and takes no
  Architecture Snapshot and reads no documentation while they are not;
- the claim: a project that asked and whose starting commit lacks the files
  waits for each such section; one that never asked reads no tree at all;
- the Task view: it says that the starter pull request is waiting, or that it
  was closed unmerged, and nothing once the files are on the default branch.

The run of a whole Task in such a project is ``tests/test_starter_task.py``.
"""

from __future__ import annotations

import json
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import architecture, outline_refresh, pdocs, projects, starter  # noqa: E402
from planner_panel import app, routes  # noqa: E402
from planner_panel.routes import projects as project_routes  # noqa: E402
from _support import _git, events, requires_docker  # noqa: E402,F401
from test_carry import FakeForgejo  # noqa: E402
from test_architecture_service import _probe, running  # noqa: E402,F401

OWNER, REPO, BRANCH, SLUG = "acme", "shop", "main", "shop"
MODEL = projects.DEFAULT_ARCHITECTURE_PATH
DOCS = {"enabled": True, "directory": "docs"}
ARCH = {"enabled": True, "path": MODEL}
OFF_DOCS = {"enabled": False, "directory": "docs"}
OFF_ARCH = {"enabled": False, "path": None}


# --- the files ----------------------------------------------------------------------


def test_the_workspace_passes_the_pre_screen():
    assert architecture.prescreen(starter.WORKSPACE) == starter.WORKSPACE


def test_the_workspace_parses_to_a_model_with_no_element():
    """Through the product's own parse, with the document the pinned service
    answers for a workspace whose model is empty (the Docker case below asks
    the service itself)."""
    class Service:
        def call(self, tool, arguments):
            assert tool == architecture.PARSE_TOOL
            assert arguments == {"dsl": starter.WORKSPACE}
            document = {"name": "Architecture", "model": {}, "views": {}}
            return {"content": [{"type": "text", "text": json.dumps(document)}],
                    "isError": False}

    graph = architecture.parse(starter.WORKSPACE, Service())

    assert graph.elements == () and graph.relationships == ()


def test_the_docs_directorys_file_is_not_a_documentation_unit(tmp_path):
    path = starter.docs_readme_path(DOCS)
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    target.write_text(starter.DOCS_README, encoding="utf-8")

    assert path == "docs/README.md"
    assert pdocs.load_unit(starter.DOCS_README) is None
    assert pdocs.units(tmp_path, "docs") == {}


def test_the_files_are_those_of_the_sections_the_project_keeps():
    assert starter.files(DOCS, ARCH) == {"docs/README.md": starter.DOCS_README,
                                         MODEL: starter.WORKSPACE}
    assert starter.files({"enabled": True, "directory": "handbook/"},
                         {"enabled": True, "path": "c4/model.dsl"}) == {
        "handbook/README.md": starter.DOCS_README, "c4/model.dsl": starter.WORKSPACE}
    assert starter.files(OFF_DOCS, ARCH) == {MODEL: starter.WORKSPACE}
    assert starter.files(OFF_DOCS, OFF_ARCH) == {}


def lister(*files):
    """``paths_under`` over a tree holding exactly ``files``."""
    def paths_under(prefix):
        return sorted(path for path in files
                      if path == prefix or path.startswith(prefix.rstrip("/") + "/"))
    return paths_under


def test_a_section_is_there_when_its_file_is_and_one_switched_off_awaits_nothing():
    assert starter.present(lister("docs/README.md", MODEL), DOCS, ARCH) == {
        "docs": True, "architecture": True}
    assert starter.present(lister("docs/README.md"), DOCS, ARCH) == {
        "docs": True, "architecture": False}
    # The model's own directory is not the documentation's.
    assert starter.present(lister(MODEL, "docs/architecture/notes.md"), DOCS, ARCH) == {
        "docs": False, "architecture": True}
    # Any other file in the docs directory is documentation: a unit, a fragment.
    assert starter.present(lister(MODEL, "docs/area.md"), DOCS, ARCH) == {
        "docs": True, "architecture": True}
    assert starter.present(lister("docs/changes/7.md"), DOCS, ARCH)["docs"] is True
    # A docs directory of its own counts once the model lives elsewhere.
    assert starter.present(lister("handbook/x.md"),
                           {"enabled": True, "directory": "handbook"}, ARCH) == {
        "docs": True, "architecture": False}
    assert starter.present(lister(), OFF_DOCS, OFF_ARCH) == {
        "docs": True, "architecture": True}
    # A model that sits directly in the docs directory hides nothing but itself.
    flat = {"enabled": True, "path": "docs/workspace.dsl"}
    assert starter.found(lister("docs/README.md", "docs/workspace.dsl"), DOCS, flat) == {
        "docs": True, "architecture": True}
    assert starter.found(lister("docs/workspace.dsl"), DOCS, flat) == {
        "docs": False, "architecture": True}
    # A model outside the docs directory hides nothing in it.
    outside = {"enabled": True, "path": "model/workspace.dsl"}
    assert starter.found(lister("docs/README.md", "model/workspace.dsl"), DOCS,
                         outside) == {"docs": True, "architecture": True}
    # What is found is found whatever the switches say.
    assert starter.found(lister(), OFF_DOCS, ARCH) == {"docs": False,
                                                        "architecture": False}


#: Asks the pinned service to parse the starter workspace and prints its answer.
PARSE_PROBE = r'''
import http.client, json, os, time

HOST = os.environ["ARCH_HOST"]
DSL = json.loads(%s)


def rpc(method, params):
    conn = http.client.HTTPConnection(HOST, 8080, timeout=60)
    try:
        conn.request("POST", "/mcp", body=json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}),
            headers={"Content-Type": "application/json",
                     "Accept": "application/json, text/event-stream"})
        return conn.getresponse().read().decode("utf-8", "replace")
    finally:
        conn.close()


started = time.monotonic()
while True:
    try:
        rpc("tools/list", {})
        break
    except OSError:
        if time.monotonic() - started > 120:
            raise SystemExit("structurizr never answered on /mcp")
        time.sleep(0.25)
print(rpc("tools/call", {"name": "parse", "arguments": {"dsl": DSL}}))
'''


@requires_docker
def test_the_pinned_service_parses_the_workspace_to_an_empty_model(running):
    """``running`` is the pinned service, started exactly as
    ``tests/test_architecture_service.py`` starts it."""
    program = PARSE_PROBE % json.dumps(json.dumps(starter.WORKSPACE))
    reply = json.loads(_probe(running["network"], program, host=running["name"]))
    result = reply["result"]
    assert result.get("isError") is False, result

    class Answered:
        def call(self, tool, arguments):
            return result

    graph = architecture.parse(starter.WORKSPACE, Answered())
    assert graph.elements == () and graph.relationships == ()


# --- the queue ----------------------------------------------------------------------


def as_role(dsn, role):
    connection = psycopg.connect(dsn)
    connection.execute(f"SET ROLE {role}")
    connection.commit()
    return connection


def _project(conn, *, docs=True, architecture_=True, slug=SLUG) -> int:
    projects.sync_projects(conn, [{
        "slug": slug, "owner": OWNER, "repo": REPO, "default_branch": BRANCH,
        "concurrency_limit": 1, "worker_image": None, "protected_paths": [],
        "docs": DOCS if docs else OFF_DOCS,
        "architecture": ARCH if architecture_ else OFF_ARCH,
    }])
    project_id = conn.execute("SELECT id FROM projects WHERE slug = %s",
                              (slug,)).fetchone()[0]
    conn.commit()
    return project_id


def _asked(conn, project_id) -> None:
    starter.request(conn, project_id)
    conn.commit()


def test_the_owner_asks_the_builder_answers_and_the_panel_reads(conn, fresh_db):
    project_id = _project(conn)
    starter.request_for(conn, SLUG)
    starter.request_for(conn, SLUG)  # a project has one request
    conn.commit()

    builder = as_role(fresh_db, "tomsquad_builder")
    panel = as_role(fresh_db, "tomsquad_panel")
    try:
        assert starter.record(builder, project_id)["state"] == starter.PENDING
        assert starter.record(panel, project_id)["state"] == starter.PENDING
        builder.execute("UPDATE starter_pulls SET error = 'x' WHERE project_id = %s",
                        (project_id,))
        builder.commit()
        for role in (builder, panel):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                role.execute("INSERT INTO starter_pulls (project_id) VALUES (%s)",
                             (project_id,))
            role.rollback()
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                role.execute("DELETE FROM starter_pulls")
            role.rollback()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            panel.execute("UPDATE starter_pulls SET state = 'closed'")
        panel.rollback()
    finally:
        builder.close()
        panel.close()
    assert conn.execute("SELECT count(*) FROM starter_pulls").fetchone()[0] == 1


def test_an_opened_pull_request_names_itself(conn):
    project_id = _project(conn)
    _asked(conn, project_id)

    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE starter_pulls SET state = 'opened' WHERE project_id = %s",
                     (project_id,))
    conn.rollback()


# --- the claim ----------------------------------------------------------------------


def test_a_project_that_never_asked_reads_no_tree(conn):
    project_id = _project(conn)

    def never(path):
        raise AssertionError(f"read {path}")

    assert starter.at_claim(conn, project_id, never, DOCS, ARCH) == {
        "docs": False, "architecture": False}


def test_a_project_that_asked_waits_for_each_section_its_start_lacks(conn, events):
    project_id = _project(conn)
    _asked(conn, project_id)

    assert starter.at_claim(conn, project_id, lister(), DOCS, ARCH) == {
        "docs": True, "architecture": True}
    assert starter.at_claim(conn, project_id, lister("docs/README.md"),
                            DOCS, ARCH) == {"docs": False, "architecture": True}
    assert starter.at_claim(conn, project_id, lister("docs/README.md", MODEL),
                            DOCS, ARCH) == {"docs": False, "architecture": False}
    # A section switched off awaits nothing.
    assert starter.at_claim(conn, project_id, lister(), OFF_DOCS, ARCH) == {
        "docs": False, "architecture": True}
    assert any(kind == "starter.waiting" for _c, kind, _f in events)


# --- the builder: the pull request --------------------------------------------------


def write_tree(root: Path, files: dict) -> Path:
    for name, content in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return root


@pytest.fixture()
def forge(tmp_path):
    """A bare repository on disk whose default branch holds what a new one does."""
    root = tmp_path / "forge"
    remote = root / OWNER / f"{REPO}.git"
    remote.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "--bare", "-b", BRANCH, str(remote)],
                   capture_output=True, check=True)

    def push(files: dict) -> str:
        seed = tmp_path / f"seed-{len(list(tmp_path.glob('seed-*')))}"
        subprocess.run(["git", "clone", str(remote), str(seed)],
                       capture_output=True, check=True)
        write_tree(seed, files)
        _git("add", "-A", cwd=seed)
        _git("-c", "user.email=owner@shop.test", "-c", "user.name=Owner",
             "commit", "-m", "owner's commit", cwd=seed)
        _git("push", "origin", BRANCH, cwd=seed)
        return _git("rev-parse", BRANCH, cwd=remote).stdout.strip()

    push({"README.md": "# shop\n"})
    return SimpleNamespace(root=root, remote=remote, push=push)


def _file_at(remote, ref, path) -> str | None:
    proc = _git("cat-file", "-p", f"{ref}:{path}", cwd=remote)
    return proc.stdout if proc.returncode == 0 else None


@pytest.fixture()
def world(conn, fresh_db, forge, tmp_path):
    starter._last.clear()
    project_id = _project(conn)
    _asked(conn, project_id)
    deps = SimpleNamespace(root=tmp_path / "checkouts", forge_url=str(forge.root),
                           git_user="tomsquad-bot", git_token="bot-token",
                           forge=FakeForgejo())
    builder = as_role(fresh_db, "tomsquad_builder")
    project = SimpleNamespace(id=project_id, slug=SLUG, owner=OWNER, repo=REPO,
                              default_branch=BRANCH)
    try:
        yield SimpleNamespace(project=project, deps=deps, builder=builder,
                              forge=forge, conn=conn)
    finally:
        builder.close()
        starter._last.clear()


def test_the_builder_opens_one_pull_request_with_both_files(world, events):
    did = starter.answer(world.builder, world.deps, world.project, now=1000.0)

    assert did == starter.OPENED
    row = starter.record(world.builder, world.project.id)
    assert row["state"] == starter.OPENED and row["branch"] == starter.BRANCH
    assert row["pr_number"] == 1 and row["error"] is None
    pulls = world.deps.forge.created
    assert len(pulls) == 1
    assert pulls[0]["base"]["ref"] == BRANCH and pulls[0]["head"]["ref"] == starter.BRANCH
    assert pulls[0]["title"] == ("Starter: the documentation directory and an empty"
                                 " Architecture Model")
    assert f"`{MODEL}`" in pulls[0]["body"] and "`docs/README.md`" in pulls[0]["body"]
    assert "Nothing in tommy's squad merges it" in pulls[0]["body"]
    remote = world.forge.remote
    assert _file_at(remote, starter.BRANCH, MODEL) == starter.WORKSPACE
    assert _file_at(remote, starter.BRANCH, "docs/README.md") == starter.DOCS_README
    # The default branch is never written.
    assert _file_at(remote, BRANCH, MODEL) is None
    assert any(kind == "starter.opened" for _c, kind, _f in events)

    # The next pass does not open a second one.
    assert starter.answer(world.builder, world.deps, world.project,
                          now=1000.0 + starter.WATCH_S + 1) is None
    assert len(world.deps.forge.created) == 1


def test_a_file_the_default_branch_holds_is_left_as_it_is(world):
    world.forge.push({MODEL: "workspace {}\n"})

    assert starter.answer(world.builder, world.deps, world.project, now=1.0) == \
        starter.OPENED
    remote = world.forge.remote
    assert _file_at(remote, starter.BRANCH, MODEL) == "workspace {}\n"
    assert _file_at(remote, starter.BRANCH, "docs/README.md") == starter.DOCS_README
    assert f"`{MODEL}`" not in world.deps.forge.created[0]["body"]
    # It says only what it adds, and what a Task runs without until then.
    assert world.deps.forge.created[0]["title"] == "Starter: the documentation directory"
    assert "Model Worker" not in world.deps.forge.created[0]["body"]


def test_a_default_branch_that_holds_both_gets_no_pull_request(world):
    world.forge.push({MODEL: "workspace {}\n", "docs/README.md": "# Docs\n"})

    assert starter.answer(world.builder, world.deps, world.project, now=1.0) == \
        starter.PRESENT
    assert world.deps.forge.created == []
    assert starter.record(world.builder, world.project.id)["state"] == starter.PRESENT


def test_a_failed_try_says_why_and_is_tried_again_later(world, events):
    world.deps.forge_url = str(world.forge.root / "nowhere")

    assert starter.answer(world.builder, world.deps, world.project, now=10.0) == "failed"
    row = starter.record(world.builder, world.project.id)
    assert row["state"] == starter.PENDING and "git clone failed" in row["error"]
    assert any(kind == "starter.open_failed" for _c, kind, _f in events)

    world.deps.forge_url = str(world.forge.root)
    # Not before the wait is over.
    assert starter.answer(world.builder, world.deps, world.project,
                          now=10.0 + starter.RETRY_S - 1) is None
    assert starter.answer(world.builder, world.deps, world.project,
                          now=10.0 + starter.RETRY_S) == starter.OPENED
    assert starter.record(world.builder, world.project.id)["error"] is None


def test_a_pull_request_closed_unmerged_is_recorded(world, events):
    starter.answer(world.builder, world.deps, world.project, now=0.0)
    world.deps.forge.pulls[0]["state"] = "closed"
    world.deps.forge.pulls[0]["merged"] = False

    assert starter.answer(world.builder, world.deps, world.project,
                          now=starter.WATCH_S) == starter.CLOSED
    assert starter.record(world.builder, world.project.id)["state"] == starter.CLOSED
    assert any(kind == "starter.closed" for _c, kind, _f in events)
    # Closed is final: nothing more is asked of the forge.
    assert starter.answer(world.builder, world.deps, world.project,
                          now=10 * starter.WATCH_S) is None


def test_a_pull_request_opened_again_is_watched_as_open(world):
    starter.answer(world.builder, world.deps, world.project, now=0.0)
    world.deps.forge.pulls[0].update(state="closed", merged=False)
    starter.answer(world.builder, world.deps, world.project, now=starter.WATCH_S)
    world.deps.forge.pulls[0].update(state="open")

    assert starter.answer(world.builder, world.deps, world.project,
                          now=2 * starter.WATCH_S) == starter.OPENED
    assert starter.record(world.builder, world.project.id)["state"] == starter.OPENED


def test_nothing_is_watched_once_the_files_were_read_on_the_default_branch(
        world, monkeypatch, tmp_path):
    starter.answer(world.builder, world.deps, world.project, now=0.0)
    refresh_at(world, monkeypatch, tmp_path, "e" * 40,
               {MODEL: starter.WORKSPACE, "docs/README.md": starter.DOCS_README}, [])

    def unasked(*args, **kwargs):
        raise AssertionError("the forge was asked")

    world.deps.forge.get_pull = unasked
    assert starter.answer(world.builder, world.deps, world.project,
                          now=10 * starter.WATCH_S) is None


def test_a_merged_pull_request_is_not_a_record_the_files_are(world):
    starter.answer(world.builder, world.deps, world.project, now=0.0)
    world.deps.forge.pulls[0]["state"] = "closed"
    world.deps.forge.pulls[0]["merged"] = True

    assert starter.answer(world.builder, world.deps, world.project,
                          now=starter.WATCH_S) is None
    assert starter.record(world.builder, world.project.id)["state"] == starter.OPENED


def test_a_project_that_switched_both_off_before_it_was_opened_gets_none(world):
    _project(world.conn, docs=False, architecture_=False)

    assert starter.answer(world.builder, world.deps, world.project, now=0.0) is None
    assert world.deps.forge.created == []


# --- the builder: each new head -----------------------------------------------------


def refresh_at(world, monkeypatch, tmp_path, head, files, snapshots):
    """One outline refresh at ``head`` whose export holds ``files``."""
    outline_refresh._attempted.clear()
    monkeypatch.setattr(outline_refresh, "head_of", lambda project: head)
    monkeypatch.setattr(outline_refresh, "export",
                        lambda project, commit, work: write_tree(
                            Path(work) / "tree", files))
    monkeypatch.setattr(outline_refresh.carry, "_record_snapshot",
                        lambda conn, **kwargs: snapshots.append(kwargs["commit_sha"]))
    outline_refresh.refresh(world.builder, world.project, tmp_path / "outline")
    outline_refresh._attempted.clear()


def test_each_new_head_is_read_and_nothing_is_recorded_while_the_files_are_missing(
        world, monkeypatch, tmp_path, events):
    snapshots: list = []
    refresh_at(world, monkeypatch, tmp_path, "a" * 40, {"README.md": "# shop\n"},
               snapshots)

    row = starter.record(world.builder, world.project.id)
    assert (row["read_commit"], row["docs_present"], row["model_present"]) == (
        "a" * 40, False, False)
    assert starter.read_at(world.builder, world.project, "a" * 40) == {
        "docs": True, "architecture": True}
    # No Architecture Snapshot of the head and no documentation record.
    assert snapshots == []
    assert world.conn.execute("SELECT count(*) FROM doc_units").fetchone()[0] == 0
    # The outline itself is rendered as for every project.
    assert world.conn.execute("SELECT commit_sha FROM project_outlines"
                              " WHERE project_id = %s",
                              (world.project.id,)).fetchone()[0] == "a" * 40

    unit = ("---\ncovers:\n  - src/**\n---\n# Source\n")
    refresh_at(world, monkeypatch, tmp_path, "b" * 40,
               {"README.md": "# shop\n", MODEL: starter.WORKSPACE,
                "docs/README.md": starter.DOCS_README, "docs/source.md": unit},
               snapshots)

    row = starter.record(world.builder, world.project.id)
    assert (row["read_commit"], row["docs_present"], row["model_present"]) == (
        "b" * 40, True, True)
    assert snapshots == ["b" * 40]
    assert world.conn.execute("SELECT path FROM doc_units").fetchall() == [
        ("docs/source.md",)]
    assert any(kind == "starter.read" for _c, kind, _f in events)


def test_a_section_switched_on_after_its_head_was_read_waits_at_once(
        world, monkeypatch, tmp_path):
    """The reading holds what the tree holds, not what the switches said."""
    _project(world.conn, docs=True, architecture_=False)
    refresh_at(world, monkeypatch, tmp_path, "f" * 40,
               {"docs/README.md": starter.DOCS_README}, [])
    assert starter.read_at(world.builder, world.project, "f" * 40) == {
        "docs": False, "architecture": False}

    _project(world.conn, docs=True, architecture_=True)

    assert starter.read_at(world.builder, world.project, "f" * 40) == {
        "docs": False, "architecture": True}
    row = starter.record(world.builder, world.project.id)
    assert starter.notice(row, DOCS, ARCH) is not None


def test_the_task_view_says_nothing_when_the_files_were_there_before_any_read():
    row = {"state": starter.PRESENT, "read_commit": None, "pr_number": None}
    assert starter.notice(row, DOCS, ARCH) is None


def test_a_project_that_never_asked_is_read_as_before(conn, fresh_db, monkeypatch,
                                                      tmp_path):
    project_id = _project(conn)
    builder = as_role(fresh_db, "tomsquad_builder")
    try:
        world = SimpleNamespace(builder=builder, conn=conn, project=SimpleNamespace(
            id=project_id, slug=SLUG, owner=OWNER, repo=REPO, default_branch=BRANCH))
        snapshots: list = []
        refresh_at(world, monkeypatch, tmp_path, "c" * 40, {"README.md": "x\n"},
                   snapshots)
    finally:
        builder.close()
    # The missing model is snapshotted as it always was (and so reported).
    assert snapshots == ["c" * 40]


# --- the panel: the create asks, the Task view says ---------------------------------


class _Recording:
    """An owner connection that takes the create's statements and keeps them."""

    def __init__(self):
        self.statements = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.statements.append((" ".join(str(sql).split()), params))

        class Cursor:
            def fetchall(self):
                return []
        return Cursor()

    def commit(self):
        return None


def test_creating_a_project_asks_for_its_starter_pull_request(tmp_path, monkeypatch):
    directory = tmp_path / "config" / "projects"
    directory.mkdir(parents=True)
    (directory / "_example.yaml").write_text(
        (ROOT / "config" / "projects" / "_example.yaml").read_text(encoding="utf-8"),
        encoding="utf-8")
    recording = _Recording()
    created = []
    monkeypatch.setattr(project_routes, "ROOT", tmp_path)
    monkeypatch.setenv("POSTGRES_PASSWORD", "owner-for-one-statement")
    monkeypatch.setenv("FORGEJO_ADMIN_USER", "gate-admin")
    monkeypatch.setattr(project_routes.project_files, "db_dsn",
                        lambda role, password=None: "postgresql://x:y@db/z")
    monkeypatch.setattr(project_routes.psycopg, "connect", lambda dsn: recording)
    monkeypatch.setattr(project_routes, "_forge", lambda: object())
    monkeypatch.setattr(project_routes.bootstrap, "ensure_repository",
                        lambda *args, **kwargs: created.append(args[1]["slug"]) or True)

    request = app.Request(method="POST", path="/api/projects",
                          headers={"x-requested-with": "tomsquad"},
                          body=json.dumps({"slug": "my-app", "owner": "acme",
                                           "repo": "my-app"}).encode("utf-8"),
                          session="test-session")
    router = app.Router()
    routes.register_all(router, routes.Deps(db=None))
    response = router.dispatch(request)

    body = json.loads(response.body.decode("utf-8"))
    assert response.status == 201, body
    assert created == ["my-app"]
    asked = [params for sql, params in recording.statements
             if sql.startswith("INSERT INTO starter_pulls")]
    assert asked == [("my-app",)]
    assert "starter pull request" in body["next_step"]


def _view(fresh_db, task_id):
    @contextmanager
    def panel_db():
        with psycopg.connect(fresh_db) as connection:
            connection.execute("SET ROLE tomsquad_panel")
            connection.commit()
            yield connection

    request = app.Request(method="GET", path=f"/api/tasks/{task_id}",
                          headers={}, body=None, session="test-session")
    router = app.Router()
    routes.register_all(router, routes.Deps(db=panel_db))
    response = router.dispatch(request)
    assert response.status == 200, response.body
    return json.loads(response.body.decode("utf-8"))


def _task(conn, slug=SLUG) -> int:
    stages = [{"type": "test", "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
              {"type": "implementation",
               "workers": [{"profile": "implementer-small", "paths": ["src/a.py"]}]},
              {"type": "report", "workers": [{"profile": "reporter", "paths": []}]}]
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task(%s, 'a task', 'a goal', 'pytest -q',"
        " %s::jsonb, 0, 'planner')", (slug, json.dumps(stages))).fetchone()[0]
    conn.commit()
    return task_id


def test_the_task_view_says_the_starter_pull_request_is_waiting(world, fresh_db):
    task_id = _task(world.conn)
    assert _view(fresh_db, task_id)["starter"]["state"] == starter.PENDING

    starter.answer(world.builder, world.deps, world.project, now=0.0)
    said = _view(fresh_db, task_id)["starter"]
    assert said["state"] == starter.OPENED and said["pr_number"] == 1
    assert said["pr_url"].endswith("/pulls/1")
    assert "is waiting" in said["title"]
    assert "no Model Worker" in said["text"] and "no Docs Worker" in said["text"]


def test_the_task_view_says_the_starter_pull_request_was_closed_unmerged(
        world, fresh_db):
    task_id = _task(world.conn)
    starter.answer(world.builder, world.deps, world.project, now=0.0)
    world.deps.forge.pulls[0].update(state="closed", merged=False)
    starter.answer(world.builder, world.deps, world.project, now=starter.WATCH_S)

    said = _view(fresh_db, task_id)["starter"]
    assert said["state"] == starter.CLOSED
    assert "closed without being merged" in said["title"]
    assert "switch docs.enabled and architecture.enabled off" in said["text"]


def test_the_task_view_says_nothing_once_the_files_are_on_the_default_branch(
        world, fresh_db, monkeypatch, tmp_path):
    task_id = _task(world.conn)
    starter.answer(world.builder, world.deps, world.project, now=0.0)
    refresh_at(world, monkeypatch, tmp_path, "d" * 40,
               {MODEL: starter.WORKSPACE, "docs/README.md": starter.DOCS_README}, [])

    assert _view(fresh_db, task_id)["starter"] is None


def test_the_task_view_of_a_project_that_never_asked_says_nothing(conn, fresh_db):
    _project(conn, slug="other")
    assert _view(fresh_db, _task(conn, slug="other"))["starter"] is None
