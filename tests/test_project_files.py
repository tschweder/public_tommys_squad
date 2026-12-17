"""tests/test_project_files.py — the panel's New and Delete project controls.

``config/projects/<slug>.yaml`` is the one source of truth for which projects
exist (``bootstrap`` copies the files into the queue). The panel writes
and removes that one file, and a create **learns** it in the same press:
``sync_projects`` — the bootstrap's own function — copies it into the queue as
the owner, whose password lives for that one connection, and the project's
Forgejo organisation and repository are created. A delete is an **archive**: the
Tasks, history and repository stay.

Three properties hold this file together:

- **One validation, shared.** A created file goes back through
  ``agentctl.projects.load_project`` — the function ``bootstrap`` itself
  reads every project file with — so the panel cannot write a file the next
  ``up`` would refuse.
- **The write stays inside ``config/projects/`` and is atomic.** The slug is
  matched against ``^[a-z0-9-]+$`` and the file's stem, so no value a person
  types can reach any other path. The bytes land through a temp file in the
  same directory and ``os.replace``.
- **Matched text in a YAML file.** A name such as ``yes`` stays the string
  ``yes``; YAML 1.1's booleans do not take a project down on the next load.

The route cases dispatch through the panel's own router (``app.Router``), so
401 without a session and 403 without ``X-Requested-With`` are the router's
answers, exactly as ``planner_panel/public/api.js`` sends them.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import bootstrap, debuglog, projects  # noqa: E402
from planner_panel import app, routes  # noqa: E402
from planner_panel.routes import board  # noqa: E402
from planner_panel.routes import projects as project_routes  # noqa: E402
from _support import events  # noqa: E402,F401 — the recorded emit() calls


# --- the fixture: a throwaway repository root ----------------------------------


@pytest.fixture
def root(tmp_path):
    """A ``config/projects/`` tree with the template, and nothing else."""
    directory = tmp_path / "config" / "projects"
    directory.mkdir(parents=True)
    (directory / "_example.yaml").write_text(
        (REPO / "config" / "projects" / "_example.yaml").read_text(encoding="utf-8"),
        encoding="utf-8")
    (directory / "existing.yaml").write_text(
        "slug: existing\n"
        "owner: tomsquad-public\n"
        "repo: existing\n"
        "default_branch: main\n"
        "concurrency_limit: 1\n"
        "worker_image: null\n"
        "protected_paths: []\n",
        encoding="utf-8")
    return tmp_path


@pytest.fixture(autouse=True)
def _clean_sink(monkeypatch):
    debuglog._reset_state()
    monkeypatch.delenv("AGENTCTL_DEBUG", raising=False)
    monkeypatch.delenv("AGENTCTL_DEBUG_ROOT", raising=False)
    yield
    debuglog._reset_state()


@pytest.fixture(autouse=True)
def _deployment_queue_is_never_reached(monkeypatch):
    """The gate's ``check`` service carries the deployment's own
    ``POSTGRES_PASSWORD`` (the compose file passes it). A create that
    inherits it learns this test's temporary directory into *that* queue, and
    every project the deployment has is retired by the file's absence. So no
    test in this file sees it: it is absent unless a test sets its own, and the
    tests that exercise ``_learn`` hand it their own DSN and Forgejo client."""
    monkeypatch.delenv(projects.OWNER_PASSWORD_ENV, raising=False)


def test_no_test_in_this_file_inherits_the_deployments_owner_password():
    """The guard above, and the reason for it: on 2026-11-07 a check run inside
    the gate inherited ``POSTGRES_PASSWORD``, and one create in this file synced
    its two-file directory into the live queue — retiring all ten projects."""
    assert projects.OWNER_PASSWORD_ENV not in os.environ


def fields(**overrides):
    """The body the New project dialog sends, with anything overridden."""
    body = {
        "slug": "my-app",
        "owner": "tomsquad-public",
        "repo": "my-app",
        "default_branch": "main",
    }
    body.update(overrides)
    return body


def call(root, method, path, *, body=None, session=None, csrf=True,
         monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.setattr(project_routes, "ROOT", root)
    headers = {"x-requested-with": "tomsquad"} if csrf else {}
    request = app.Request(method=method, path=path,
                          headers=headers, body=body, session=session)
    router = app.Router()
    routes.register_all(router, routes.Deps(db=None))
    return router.dispatch(request)


def post(root, body, *, session="test-session", csrf=True, monkeypatch=None):
    return call(root, "POST", "/api/projects",
                body=json.dumps(body).encode("utf-8"), session=session,
                csrf=csrf, monkeypatch=monkeypatch)


def delete(root, slug, *, session="test-session", csrf=True, monkeypatch=None):
    return call(root, "DELETE", f"/api/projects/{slug}", session=session,
                csrf=csrf, monkeypatch=monkeypatch)


def project_file(root, slug):
    return root / "config" / "projects" / f"{slug}.yaml"


def payload(response):
    return json.loads(response.body.decode("utf-8"))


# --- 1. creating: the file the bootstrap can read ------------------------------


def test_a_new_project_lands_as_a_file_the_loader_accepts(root, monkeypatch):
    monkeypatch.setattr(project_routes, "ROOT", root)
    monkeypatch.setattr(project_routes, "_learn", lambda slug: {"synced": True})
    response = post(root, fields())

    assert response.status == 201, payload(response)
    loaded = projects.load_project(project_file(root, "my-app"))
    assert loaded["slug"] == "my-app"
    assert loaded["owner"] == "tomsquad-public"
    assert loaded["repo"] == "my-app"
    assert loaded["default_branch"] == "main"
    assert loaded["concurrency_limit"] == 1
    assert loaded["worker_image"] is None


def test_the_answer_names_the_step_that_follows(root, monkeypatch):
    """A create learns the project itself; the answer says so, and names the one
    thing `bootstrap` still adds (the bot, the labels, the protection)."""
    monkeypatch.setattr(project_routes, "ROOT", root)
    monkeypatch.setattr(project_routes, "_learn", lambda slug: {"synced": True})
    body = payload(post(root, fields()))

    assert body["ok"] is True
    assert body["queued"] is True
    assert body["project"]["slug"] == "my-app"
    assert body["file"] == "config/projects/my-app.yaml"
    assert "learned" in body["next_step"]
    assert "bootstrap" in body["next_step"]


def test_a_create_without_the_owner_password_keeps_the_file_and_says_so(
        root, monkeypatch):
    """The route learns a project as the owner; when the deployment gives it no
    owner password that step is refused, the file stays (it is what bootstrap
    reads), and a 503 says what is missing rather than claiming success."""
    from agentctl import projects as project_files

    monkeypatch.setattr(project_routes, "ROOT", root)
    # The route reads the owner's password from `os.environ` at call time, so the
    # deployment's own value (the gate's `check` service carries one) is removed
    # for this call only and restored by monkeypatch.
    monkeypatch.delenv(project_files.OWNER_PASSWORD_ENV, raising=False)

    response = post(root, fields())

    assert response.status == 503, payload(response)
    assert project_file(root, "my-app").is_file()
    assert "POSTGRES_PASSWORD" in payload(response)["error"]


def test_the_template_is_never_written(root, monkeypatch):
    monkeypatch.setattr(project_routes, "ROOT", root)
    before = (root / "config" / "projects" / "_example.yaml").read_bytes()

    post(root, fields())

    assert (root / "config" / "projects" / "_example.yaml").read_bytes() == before


def test_an_existing_slug_is_refused_and_the_file_is_untouched(root, monkeypatch):
    monkeypatch.setattr(project_routes, "ROOT", root)
    before = project_file(root, "existing").read_bytes()

    response = post(root, fields(slug="existing", repo="existing"))

    assert response.status == 409, payload(response)
    assert "existing" in payload(response)["error"]
    assert project_file(root, "existing").read_bytes() == before


@pytest.mark.parametrize("slug", [
    "Upper", "has space", "dot.ted", "under_score", "", "  ", "../escape",
    "a/b", "x" * 65,
])
def test_a_slug_outside_lower_case_letters_digits_and_hyphens_is_refused(
        root, slug, monkeypatch):
    monkeypatch.setattr(project_routes, "ROOT", root)
    monkeypatch.setattr(project_routes, "_learn",
                        lambda s: pytest.fail("a refused slug was learned"))

    response = post(root, fields(slug=slug))

    assert response.status == 400, payload(response)
    assert "slug" in payload(response)["error"]
    # Nothing was written anywhere under config/projects/.
    assert sorted(p.name for p in (root / "config" / "projects").glob("*.yaml")) \
        == ["_example.yaml", "existing.yaml"]


@pytest.mark.parametrize("field", ["owner", "repo"])
@pytest.mark.parametrize("value", ["", "  ", "change-me"])
def test_a_missing_or_placeholder_owner_or_repo_is_refused(root, field, value,
                                                           monkeypatch):
    monkeypatch.setattr(project_routes, "ROOT", root)

    response = post(root, fields(**{field: value}))

    assert response.status == 400, payload(response)
    assert field in payload(response)["error"]
    assert not project_file(root, "my-app").exists()


VIEW_REQUIRED = ("slug", "owner", "repo", "default_branch")


def test_every_validated_field_is_the_loader_s_own(root, monkeypatch):
    """The route writes what `load_project` returns, key by key — so the file a
    person creates is exactly the file bootstrap would have validated."""
    monkeypatch.setattr(project_routes, "ROOT", root)

    post(root, fields())

    loaded = projects.load_project(project_file(root, "my-app"))
    for key in VIEW_REQUIRED:
        assert loaded[key] == fields()[key]


@pytest.mark.parametrize("word", ["yes", "no", "on", "off", "true", "null"])
def test_a_name_yaml_would_read_as_a_boolean_stays_a_string(root, word,
                                                            monkeypatch):
    """owner: yes must stay the string ``yes`` for the next bootstrap."""
    monkeypatch.setattr(project_routes, "ROOT", root)
    slug = f"app-{word}"
    monkeypatch.setattr(project_routes, "_learn", lambda slug: {})

    response = post(root, fields(slug=slug, owner=word, repo=word))

    assert response.status == 201, payload(response)
    loaded = projects.load_project(project_file(root, slug))
    assert loaded["owner"] == word
    assert loaded["repo"] == word


def test_no_project_row_and_no_forgejo_call_is_made(root, monkeypatch):
    """The form's own validation path reaches neither the queue nor the forge:
    a body the loader refuses never gets as far as `_learn`."""
    calls = []

    class NoDb:
        def __call__(self):
            calls.append("db")
            raise AssertionError("the route never writes the projects table itself")

    monkeypatch.setattr(project_routes, "ROOT", root)
    monkeypatch.setattr(project_routes, "_learn", lambda slug: {"synced": True})
    router = app.Router()
    routes.register_all(router, routes.Deps(db=NoDb()))
    request = app.Request(method="POST", path="/api/projects",
                          headers={"x-requested-with": "tomsquad"},
                          body=json.dumps(fields()).encode("utf-8"),
                          session="test-session")
    response = router.dispatch(request)

    assert response.status == 201, payload(response)
    assert calls == []


# --- 2. the structural rules of the router -------------------------------------


def test_a_create_without_a_session_is_refused(root, monkeypatch):
    monkeypatch.setattr(project_routes, "ROOT", root)

    response = call(root, "POST", "/api/projects",
                    body=json.dumps(fields()).encode("utf-8"), session=None)

    assert response.status == 401
    assert not project_file(root, "my-app").exists()


def test_a_create_without_the_custom_header_is_refused(root, monkeypatch):
    monkeypatch.setattr(project_routes, "ROOT", root)

    response = post(root, fields(), csrf=False)

    assert response.status == 403
    assert not project_file(root, "my-app").exists()


def test_a_delete_without_the_custom_header_is_refused(root, monkeypatch):
    monkeypatch.setattr(project_routes, "ROOT", root)

    response = delete(root, "existing", csrf=False)

    assert response.status == 403
    assert project_file(root, "existing").exists()


def test_a_body_that_is_not_a_json_object_is_refused(root, monkeypatch):
    monkeypatch.setattr(project_routes, "ROOT", root)

    response = call(root, "POST", "/api/projects", body=b"[]",
                    session="test-session", monkeypatch=monkeypatch)

    assert response.status == 400
    assert not project_file(root, "my-app").exists()


# --- 3. deleting is archiving ---------------------------------------------------


def test_a_delete_removes_the_file_and_says_the_history_stays(root, monkeypatch):
    monkeypatch.setattr(project_routes, "ROOT", root)

    response = delete(root, "existing", monkeypatch=monkeypatch)

    assert response.status == 200, payload(response)
    body = payload(response)
    assert body["ok"] is True
    assert body["slug"] == "existing"
    assert "bootstrap" in body["next_step"]
    assert not project_file(root, "existing").exists()


def test_a_deleted_project_is_gone_from_the_loader(root, monkeypatch):
    monkeypatch.setattr(project_routes, "ROOT", root)

    delete(root, "existing", monkeypatch=monkeypatch)

    assert projects.load_all(root / "config" / "projects") == []


def test_deleting_a_project_that_does_not_exist_is_a_404(root, monkeypatch):
    monkeypatch.setattr(project_routes, "ROOT", root)

    response = delete(root, "absent", monkeypatch=monkeypatch)

    assert response.status == 404
    assert "absent" in payload(response)["error"]


@pytest.mark.parametrize("slug", ["_example", "..", "a/b", "Upper"])
def test_a_delete_that_is_not_a_project_slug_is_refused(root, slug, monkeypatch):
    """The template and every path out of config/projects/ are not deletable."""
    monkeypatch.setattr(project_routes, "ROOT", root)

    response = delete(root, slug, monkeypatch=monkeypatch)

    assert response.status in (400, 404)
    assert (root / "config" / "projects" / "_example.yaml").exists()


class _Control:
    """A ``deps.db`` that answers the control row the way the panel reads it."""

    def __init__(self, state):
        self.state = state
        self.writes = []

    def __call__(self):
        control = self

        class Connection:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=()):
                assert sql.lstrip().upper().startswith("SELECT"), sql
                control.writes.append((sql, params))

                class Cursor:
                    def fetchone(self):
                        return None if control.state is None else (control.state,)
                return Cursor()

        return Connection()


def _delete_with(root, slug, deps, monkeypatch):
    monkeypatch.setattr(project_routes, "ROOT", root)
    router = app.Router()
    routes.register_all(router, routes.Deps(db=deps))
    request = app.Request(method="DELETE", path=f"/api/projects/{slug}",
                          headers={"x-requested-with": "tomsquad"},
                          session="test-session")
    return router.dispatch(request)


def test_a_project_whose_loop_is_running_is_not_removed(root, monkeypatch):
    """The builder reads its control row before every claim,
    so a loop left running would keep claiming for a project no file names."""
    db = _Control("running")

    response = _delete_with(root, "existing", db, monkeypatch)

    assert response.status == 409, payload(response)
    assert "stop" in payload(response)["error"].lower()
    assert project_file(root, "existing").exists()


def test_a_stopped_loop_is_removed_and_the_route_writes_no_row(root, monkeypatch):
    db = _Control("stopped")

    response = _delete_with(root, "existing", db, monkeypatch)

    assert response.status == 200, payload(response)
    assert payload(response)["loop_state"] == "stopped"
    assert not project_file(root, "existing").exists()
    # Every statement the route ran was a read.
    assert db.writes and all(sql.lstrip().upper().startswith("SELECT")
                             for sql, _ in db.writes)


def test_a_project_with_no_control_row_is_removed(root, monkeypatch):
    db = _Control(None)

    response = _delete_with(root, "existing", db, monkeypatch)

    assert response.status == 200, payload(response)
    assert payload(response)["loop_state"] is None


def test_the_delete_says_what_the_human_still_has_to_do(root, monkeypatch):
    """The panel cannot stop a loop (that is the builder's control row and the
    builder's next claim), and it prunes no row of the queue, so the answer names
    both orders instead of pretending the project vanished from everywhere.

    The second order is not decoration: ``bootstrap`` is what retires the queue
    row (``sync_projects``), so the sentence promises exactly
    what the next ``up`` does — and the row's history is kept, because
    the attempt rows are the evidence a gate read.
    """
    monkeypatch.setattr(project_routes, "ROOT", root)

    body = payload(delete(root, "existing", monkeypatch=monkeypatch))

    assert "stop" in body["next_step"].lower()
    assert "bootstrap" in body["next_step"]
    # The queue keeps the row and the history: the answer promises an archive.
    assert "history" in body["next_step"].lower()
    assert "delete" not in body["next_step"].lower()


# --- 4. the bootstrap retires the row of a project whose file is gone ----------
#
# The delete's second order ("then run `bootstrap`") is promised to
# finish the archive. It removed the file and nothing else, so the queue kept
# a row the files no longer name — and the board, the builder and the Planner
# went on listing a project nobody has a file for. The files are the source of
# truth and the row is their cache: a row whose file is gone is a cache
# entry with no source, and ``sync_projects`` — the one writer of that table —
# retires it on the same press.
#
# Retired, never deleted: a ``DELETE FROM projects`` is refused by the
# ``tasks_project_id_fkey`` foreign key, and a ``TRUNCATE ... CASCADE`` — the
# one route a delete could take — would erase the Tasks, the attempts and the
# events the record says stay. So the row keeps its id and its history and says
# when it was retired, and every reader that decides "which projects exist"
# excludes it: the board's list and board, the Builder tab, the Debug view's
# project names, the Planner's own tools, a Planner session, and (in the
# database itself) the two functions that create a docs Task.

PROJECT_FILE = """slug: {slug}
owner: tomsquad-public
repo: {slug}
default_branch: main
concurrency_limit: 1
worker_image: null
protected_paths: []
"""


def _bootstrap(root, conn, slug, *, monkeypatch):
    """The production order: ``load_all``, then ``sync_projects``.

    ``bootstrap.run``'s own tail, without the forge or the role passwords: the
    failure this file holds shut is entirely in those two calls, and a fake
    Forgejo would prove nothing about the queue.
    """
    monkeypatch.setattr(project_routes, "ROOT", root)
    discovered = projects.load_all(root / "config" / "projects")
    assert slug in [project["slug"] for project in discovered]
    bootstrap._copy_projects(conn, discovered)


def _board_projects(conn):
    """What the board's ``GET /api/projects`` lists, through its own query."""
    return [project["slug"] for project in board._projects(conn)]


@pytest.fixture()
def two_projects(conn, root, monkeypatch):
    """``existing`` as a person created it, and ``doomed`` too, both in the queue."""
    directory = root / "config" / "projects"
    (directory / "doomed.yaml").write_text(PROJECT_FILE.format(slug="doomed"),
                                           encoding="utf-8")
    for slug in ("existing", "doomed"):
        _bootstrap(root, conn, slug, monkeypatch=monkeypatch)
    assert _board_projects(conn) == ["doomed", "existing"]
    return directory


def _history(conn, slug):
    """One Task of the project's, with its attempt and its event."""
    project_id = conn.execute("SELECT id FROM projects WHERE slug = %s",
                              (slug,)).fetchone()[0]
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by)"
        " VALUES (%s, 'a task', 'true', 'planner') RETURNING id",
        (project_id,)).fetchone()[0]
    attempt_id = conn.execute(
        "INSERT INTO attempts (task_id, epoch, attempt_no) VALUES (%s, 1, 1)"
        " RETURNING id", (task_id,)).fetchone()[0]
    conn.execute(
        "INSERT INTO events (component, kind, project_id, task_id, attempt_id)"
        " VALUES ('test', 'test.event', %s, %s, %s)",
        (project_id, task_id, attempt_id))
    conn.commit()
    return task_id, attempt_id


def test_a_project_whose_file_is_gone_is_no_longer_listed_by_the_board(
        conn, two_projects, monkeypatch):
    """The delete answers "run bootstrap" — so after it, the next press finishes
    the job: the board lists the projects whose files exist and no others."""
    _history(conn, "doomed")
    (two_projects / "doomed.yaml").unlink()

    _bootstrap(two_projects.parent.parent, conn, "existing", monkeypatch=monkeypatch)

    assert _board_projects(conn) == ["existing"]


def test_the_row_is_retired_rather_than_deleted(conn, two_projects, monkeypatch):
    """The row keeps its id — which is what the Tasks, the attempts and the
    events point at — and records when it was retired."""
    project_id = conn.execute("SELECT id FROM projects WHERE slug = 'doomed'"
                              ).fetchone()[0]
    (two_projects / "doomed.yaml").unlink()

    _bootstrap(two_projects.parent.parent, conn, "existing", monkeypatch=monkeypatch)

    row = conn.execute(
        "SELECT id, retired_at FROM projects WHERE slug = 'doomed'").fetchone()
    assert row is not None, "the row was deleted; its history would go with it"
    assert row[0] == project_id
    assert row[1] is not None


def test_the_retired_projects_tasks_attempts_and_events_are_all_still_there(
        conn, two_projects, monkeypatch):
    """The promise is "its Tasks, attempts, events ... stay". The row is
    retired, not deleted, so the history keeps its project and its evidence."""
    task_id, attempt_id = _history(conn, "doomed")
    (two_projects / "doomed.yaml").unlink()

    _bootstrap(two_projects.parent.parent, conn, "existing", monkeypatch=monkeypatch)

    assert conn.execute("SELECT title FROM tasks WHERE id = %s",
                        (task_id,)).fetchone() == ("a task",)
    assert conn.execute("SELECT outcome FROM attempts WHERE id = %s",
                        (attempt_id,)).fetchone() == ("running",)
    assert conn.execute(
        "SELECT count(*) FROM events WHERE project_id ="
        " (SELECT id FROM projects WHERE slug = 'doomed')").fetchone()[0] == 1


def test_a_retired_projects_board_still_opens_with_its_history(
        conn, two_projects, monkeypatch):
    """The Tasks stay readable through the board's own route: the project is
    off the selector, and everything it ever did is still there when asked by
    name — what a person needs to read after an archive."""
    task_id, _ = _history(conn, "doomed")
    (two_projects / "doomed.yaml").unlink()
    _bootstrap(two_projects.parent.parent, conn, "existing", monkeypatch=monkeypatch)

    class Deps:
        db = staticmethod(lambda: _Connections(conn))

    request = app.Request(method="GET", path="/api/board",
                          query={"project": "doomed"}, session="test-session")
    router = app.Router()
    board.register(router, Deps())
    response = router.dispatch(request)

    body = payload(response)
    assert response.status == 200, body
    ids = [card["id"] for group in body["groups"].values() for card in group]
    assert task_id in ids, ids


class _Connections:
    """A ``deps.db()`` that yields one connection and never closes it."""

    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self.connection

    def __exit__(self, *exc):
        return False

    def __call__(self):
        return self


def test_the_builder_starts_no_loop_for_a_retired_project(
        conn, two_projects, monkeypatch):
    """The builder supervises the cache's rows; a retired one is supervised by
    nobody, or the next ``up`` would start the loop the human stopped."""
    from agentctl import builder

    (two_projects / "doomed.yaml").unlink()
    _bootstrap(two_projects.parent.parent, conn, "existing", monkeypatch=monkeypatch)

    assert [project.slug for project in builder._load_projects(conn)] == ["existing"]


def test_the_bootstrap_says_which_project_it_retired(
        conn, two_projects, monkeypatch, capsys, events):
    """A step is what a person and the debug view read: the archive says whose."""
    (two_projects / "doomed.yaml").unlink()

    _bootstrap(two_projects.parent.parent, conn, "existing", monkeypatch=monkeypatch)

    said = capsys.readouterr().out
    assert "retired doomed" in said, said
    retired = {fields.get("project") for component, kind, fields in events
               if component == "bootstrap" and kind == "bootstrap.project_retired"}
    assert retired == {"doomed"}, retired


def test_a_project_learned_again_is_no_longer_retired(
        conn, two_projects, monkeypatch):
    """Writing the file back is how a project comes back: the next press clears
    the retirement, and the board lists it again with its old history intact."""
    task_id, _ = _history(conn, "doomed")
    (two_projects / "doomed.yaml").unlink()
    _bootstrap(two_projects.parent.parent, conn, "existing", monkeypatch=monkeypatch)
    (two_projects / "doomed.yaml").write_text(PROJECT_FILE.format(slug="doomed"),
                                              encoding="utf-8")

    _bootstrap(two_projects.parent.parent, conn, "doomed", monkeypatch=monkeypatch)

    assert _board_projects(conn) == ["doomed", "existing"]
    assert conn.execute("SELECT retired_at FROM projects WHERE slug = 'doomed'"
                        ).fetchone() == (None,)
    assert conn.execute("SELECT count(*) FROM tasks WHERE id = %s",
                        (task_id,)).fetchone()[0] == 1


def test_a_project_directory_with_one_missing_file_retires_only_that_project(
        conn, two_projects, monkeypatch):
    """The retirement is the difference between the files and the rows, so a
    second read of the same files retires nothing and lists the same projects —
    the press is idempotent, which is what a next ``up`` needs."""
    root = two_projects.parent.parent
    _bootstrap(root, conn, "existing", monkeypatch=monkeypatch)

    _bootstrap(root, conn, "doomed", monkeypatch=monkeypatch)

    assert _board_projects(conn) == ["doomed", "existing"]
    assert conn.execute("SELECT count(*) FROM projects WHERE retired_at IS NULL"
                        ).fetchone()[0] == 2


def test_the_panel_role_cannot_retire_a_project(conn, two_projects):
    """The panel writes no row of its own. The retirement is the
    bootstrap's, written as the owner inside ``sync_projects``: the role the panel
    connects with holds no UPDATE on ``projects`` — not on the table, and not on
    the column this migration adds — so ``0035`` grants nothing new to it."""
    refused = conn.execute(
        "SELECT has_table_privilege('tomsquad_panel', 'projects', 'UPDATE'),"
        " has_column_privilege('tomsquad_panel', 'projects', 'retired_at', 'UPDATE')"
    ).fetchone()
    assert refused == (False, False), refused
    # The owner, which is the bootstrap's own connection, may retire a row.
    owner = conn.execute(
        "SELECT has_table_privilege(current_user, 'projects', 'UPDATE')"
    ).fetchone()[0]
    assert owner is True
    assert projects.ROLE_PASSWORDS["panel"] == "PANEL_DB_PASSWORD"


def test_the_migration_registers_the_column_and_the_version():
    """``0035_project_archive.sql`` is in the tree and the code requires a version
    at or above it. Not "the newest file": a migration that lands after this one moves
    the newest without touching the column this test is about."""
    from agentctl import db

    names = [path.name for path in db.migration_files()]
    assert "0035_project_archive.sql" in names, names[-4:]
    assert db.EXPECTED_SCHEMA_VERSION >= 35


# --- 4. the deployment must let the panel write the file ------------------------


def test_the_panel_mounts_config_read_write_and_the_others_read_only():
    """The file the two controls write is the one write the panel
    makes under config/ — every other service still reads that directory."""
    import yaml

    compose = yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]

    def config_mount(name):
        return [m for m in services[name].get("volumes", [])
                if isinstance(m, str) and m.split(":")[1] == "/srv/config"]

    def projects_mount(name):
        return [m for m in services[name].get("volumes", [])
                if isinstance(m, str) and m.split(":")[1] == "/srv/config/projects"]

    readers = [name for name in services if config_mount(name) and name != "panel"]
    assert readers, "the stack's services read config/"
    assert config_mount("panel") == ["./config:/srv/config"]
    for name in readers:
        assert config_mount(name) == ["./config:/srv/config:ro"], name

    # The file the two controls write is in the deployment's own folder,
    # mounted over `config/projects/`. The panel writes it, the bootstrap installs
    # a rig the deployment lacks, and every other service still only reads.
    deployment = "../tommys_squad.deploy/projects:/srv/config/projects"
    assert projects_mount("panel") == [deployment]
    assert projects_mount("bootstrap") == [deployment]
    for name in readers:
        if name != "bootstrap":
            assert projects_mount(name) == [deployment + ":ro"], name


# --- 5. the queue learns of the file, in the same press -------------------------


def test_the_panel_carries_the_owner_password_only_for_this_one_call():
    """The owner's password is a capability the panel does not hold. It is
    handed to the one call that needs it — `sync_projects` writes the `projects`
    table, which is the bootstrap's — and a second role gets the panel's own."""
    from agentctl import projects as project_files
    from agentctl import config as config_module

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv("POSTGRES_HOST", "db.example")
    monkeypatch.setenv("POSTGRES_DB", "queue")
    monkeypatch.setenv("POSTGRES_USER", "owner_user")
    monkeypatch.setenv("POSTGRES_PASSWORD", "owner-secret")
    monkeypatch.setenv("PANEL_DB_PASSWORD", "panel-secret")
    monkeypatch.setattr(config_module, "_ROLE_PASSWORDS",
                        {"owner": "POSTGRES_PASSWORD", "panel": "PANEL_DB_PASSWORD"})
    try:
        carried = project_files.db_dsn("owner", password="owner-secret")
        own = project_files.db_dsn("panel")
    finally:
        monkeypatch.undo()

    assert "owner_user:owner-secret@db.example:5432/queue" in carried
    assert "tomsquad_panel:panel-secret@db.example:5432/queue" in own


def test_a_project_is_learned_in_the_same_press(root, monkeypatch):
    """Create writes the file **and** copies it into the queue, so the builder's
    next scan (its rescan interval) starts the loop with no human step."""
    from agentctl import bootstrap

    synced = []
    monkeypatch.setattr(project_routes, "ROOT", root)
    monkeypatch.setattr(project_routes, "_learn",
                        lambda slug: synced.append(slug) or {"synced": True})

    body = payload(post(root, fields()))

    assert body["ok"] is True
    assert synced == ["my-app"]
    assert body["next_step"].startswith("Written")


def test_the_loop_starts_without_a_human_step(root, monkeypatch):
    """What the answer promises: the builder rescans the projects table itself,
    so a synced project needs nothing else pressed."""
    from agentctl import builder

    source = (REPO / "agentctl" / "builder.py").read_text(encoding="utf-8")

    assert "while not stop.wait(rescan_interval):" in source
    assert "builder.start_loop(project)  # new rows since the last scan" in source
    assert builder.RESCAN_INTERVAL <= 60


def test_the_repository_is_still_the_bootstraps(root, monkeypatch):
    """The panel copies the file into the queue and creates nothing else: the
    Forgejo organisation, the repository and its protection stay `bootstrap`'s,
    and the answer says where they come from."""
    monkeypatch.setattr(project_routes, "ROOT", root)
    monkeypatch.setattr(project_routes, "_learn", lambda slug: {})

    body = payload(post(root, fields()))

    assert "bootstrap" in body["next_step"]
    assert "repository" in body["next_step"].lower()


def test_a_failed_sync_is_not_a_failed_file(root, monkeypatch):
    """The file is what the bootstrap reads, so it is kept even when the queue
    copy fails — and the answer is the route's own refusal, with the file
    named, so a person knows the half that did happen."""

    def refuses(slug):
        raise project_routes.PanelError("the database is down")

    monkeypatch.setattr(project_routes, "ROOT", root)
    monkeypatch.setattr(project_routes, "_learn", refuses)

    response = post(root, fields())

    body = payload(response)
    assert response.status == 502, body
    assert body["ok"] is False
    assert body["queued"] is False
    assert body["file"] == "config/projects/my-app.yaml"
    assert "database is down" in body["error"]
    # The file is still there, which is the part `bootstrap` reads.
    assert project_file(root, "my-app").is_file()


def test_a_create_that_was_not_learned_says_its_starter_pull_request_was_not_asked_for(
        root, monkeypatch):
    """The file is written with documentation and the model on, and only a
    create that learns the project asks for the starter pull request that
    adds their files. One that was not learned says so, and what to do."""
    def refuses(slug):
        raise project_routes.PanelError("the database is down")

    monkeypatch.setattr(project_routes, "ROOT", root)
    monkeypatch.setattr(project_routes, "_learn", refuses)

    body = payload(post(root, fields()))

    loaded = projects.load_project(project_file(root, "my-app"))
    assert loaded["docs"]["enabled"] and loaded["architecture"]["enabled"]
    assert "starter pull request was not asked for" in body["error"]
    assert "docs.enabled" in body["error"] and "architecture.enabled" in body["error"]


def test_the_sync_reads_the_file_the_bootstrap_reads(root, monkeypatch):
    """`_learn` validates through `load_project` before it writes a row, so the
    queue can never learn a project the next `up` would refuse."""
    from agentctl import bootstrap

    seen = []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, *args, **kwargs):
            return None

        def commit(self):
            return None

    monkeypatch.setattr(project_routes, "ROOT", root)
    monkeypatch.setattr(project_routes, "_forge", lambda: object())
    monkeypatch.setattr(project_routes, "bootstrap", type(
        "B", (), {"ensure_repository": staticmethod(lambda *a, **k: seen.append(a) or True)}))
    written_file = project_file(root, "my-app")
    written_file.write_text("slug: my-app\nowner: change-me\nrepo: my-app\n"
                            "default_branch: main\nconcurrency_limit: 1\n",
                            encoding="utf-8")

    # The loader's own refusal, raised before either write ran.
    with pytest.raises(ValueError) as refused:
        project_routes._learn("my-app")

    assert "owner" in str(refused.value)
    assert seen == []  # nothing reached the forge


def test_learning_needs_the_admin_account_and_not_the_bots(monkeypatch):
    """The panel's env carries the admin's credentials, not the bot's: a create
    that resolved the whole `forgejo()` would refuse for a field it never uses
    (this happened live — the queue learned the project and the repository did
    not)."""
    for name in ("FORGEJO_ROOT_URL", "FORGEJO_BOT_USER", "FORGEJO_ADMIN_USER",
                 "FORGEJO_ADMIN_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FORGEJO_ADMIN_USER", "gate-admin")
    monkeypatch.setenv("FORGEJO_ADMIN_PASSWORD", "secret")

    client = project_routes._forge()

    assert client is not None
    assert client.basic == ("gate-admin", "secret")
    assert client.base == "http://forgejo:3000"


def test_a_deployment_without_the_admin_credentials_says_so(monkeypatch):
    monkeypatch.delenv("FORGEJO_ADMIN_PASSWORD", raising=False)

    assert project_routes._forge() is None



class _Connection:
    """A database connection that takes `sync_projects`' statements and keeps none."""
    #: What `sync_projects`' retirement statement answers. The create hands it
    #: the whole discovery, so it names every other project's row and retires none.
    retired = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *args, **kwargs):
        conn = self

        class Cursor:
            def fetchall(self):
                return list(conn.retired)
        return Cursor()

    def commit(self):
        return None


def test_a_forge_refusal_is_the_routes_own_refusal_and_not_a_500(root, monkeypatch):
    """The live defect this case holds shut: the handler caught an exception
    type that does not exist (`forgejo.ForgejoError`), so every forge refusal
    became "internal error". A refusal is now 502, with the forge's own words,
    and the file is kept."""
    from agentctl import forgejo

    def refuses(*args, **kwargs):
        raise forgejo.ApiError("POST /orgs -> HTTP 403: the token may not create")

    monkeypatch.setattr(project_routes, "ROOT", root)
    monkeypatch.setenv("POSTGRES_PASSWORD", "owner-for-one-statement")
    monkeypatch.setenv("FORGEJO_ADMIN_USER", "gate-admin")
    monkeypatch.setattr(project_routes.project_files, "db_dsn",
                        lambda role, password=None: "postgresql://x:y@db/z")
    monkeypatch.setattr(project_routes.psycopg, "connect", lambda dsn: _Connection())
    monkeypatch.setattr(project_routes, "_forge", lambda: object())
    monkeypatch.setattr(project_routes.bootstrap, "ensure_repository", refuses)

    response = post(root, fields())

    body = payload(response)
    assert response.status == 502, body
    assert body["ok"] is False
    assert "the forge refused the repository" in body["error"]
    assert "403" in body["error"]
    # The file is the half that `bootstrap` reads, so it stays.
    assert project_file(root, "my-app").is_file()


# --- 6. the template on a deployment: shipped, never installed ------------------
#
# A deployment's `projects/` folder is mounted over `config/projects/`, and
# `install_rigs` copies the rigs into it and never the template ("a template is
# not a rig"). So the folder a create writes into holds no `_example.yaml`, and
# the template is read from the directory the repository ships it in.


@pytest.fixture
def deployment(tmp_path):
    """A deployment's tree: an empty `config/projects/` and the shipped
    directory beside it, which holds the template."""
    (tmp_path / "config" / "projects").mkdir(parents=True)
    shipped = tmp_path / "shipped" / "projects"
    shipped.mkdir(parents=True)
    (shipped / "_example.yaml").write_text(
        (REPO / "config" / "projects" / "_example.yaml").read_text(encoding="utf-8"),
        encoding="utf-8")
    return tmp_path


def test_a_deployment_without_the_template_takes_the_shipped_one(deployment):
    directory = deployment / "config" / "projects"
    written = projects.create_project_file(
        directory, fields(), shipped=deployment / "shipped" / "projects")

    loaded = projects.load_project(written["path"])
    assert loaded["slug"] == "my-app"
    assert loaded["concurrency_limit"] == 1
    assert sorted(path.name for path in directory.iterdir()) == ["my-app.yaml"], (
        "the template is read where it is shipped and never copied in")


def test_the_deployments_own_template_wins_over_the_shipped_one(deployment):
    directory = deployment / "config" / "projects"
    (directory / "_example.yaml").write_text(
        (REPO / "config" / "projects" / "_example.yaml").read_text(encoding="utf-8")
        .replace("concurrency_limit: 1", "concurrency_limit: 3"),
        encoding="utf-8")

    written = projects.create_project_file(
        directory, fields(), shipped=deployment / "shipped" / "projects")

    assert projects.load_project(written["path"])["concurrency_limit"] == 3


def test_no_template_anywhere_is_said_and_nothing_is_written(tmp_path):
    directory = tmp_path / "config" / "projects"
    directory.mkdir(parents=True)

    with pytest.raises(projects.ProjectFileError) as refused:
        projects.create_project_file(directory, fields(),
                                     shipped=tmp_path / "shipped" / "projects")

    assert "_example.yaml" in str(refused.value)
    assert "concurrency_limit" not in str(refused.value), (
        "the refusal names the missing template, not the first key it would have set")
    assert refused.value.status == 503
    assert list(directory.iterdir()) == []


def test_a_template_that_is_not_a_mapping_is_said(deployment):
    directory = deployment / "config" / "projects"
    (directory / "_example.yaml").write_text("- not\n- a mapping\n", encoding="utf-8")

    with pytest.raises(projects.ProjectFileError) as refused:
        projects.create_project_file(
            directory, fields(), shipped=deployment / "shipped" / "projects")

    assert "_example.yaml" in str(refused.value)
    assert sorted(path.name for path in directory.iterdir()) == ["_example.yaml"]


def test_the_route_creates_a_project_on_a_deployment(deployment, monkeypatch):
    monkeypatch.setattr(project_routes, "ROOT", deployment)
    monkeypatch.setattr(project_routes, "SHIPPED", deployment / "shipped" / "projects")
    monkeypatch.setattr(project_routes, "_learn", lambda slug: {"synced": True})

    response = post(deployment, fields())

    assert response.status == 201, payload(response)
    assert projects.load_project(project_file(deployment, "my-app"))["slug"] == "my-app"


def test_the_route_says_when_the_deployment_ships_no_template(tmp_path, monkeypatch):
    (tmp_path / "config" / "projects").mkdir(parents=True)
    monkeypatch.setattr(project_routes, "ROOT", tmp_path)
    monkeypatch.setattr(project_routes, "SHIPPED", tmp_path / "shipped" / "projects")
    monkeypatch.setattr(project_routes, "_learn", lambda slug: {"synced": True})

    response = post(tmp_path, fields())

    assert response.status == 503, payload(response)
    assert "_example.yaml" in payload(response)["error"]
    assert not project_file(tmp_path, "my-app").exists()


def test_the_panel_reads_the_shipped_template_where_the_bootstrap_reads_the_rigs():
    """The panel's own mount of the shipped directory: read-only, and the
    path `bootstrap.SHIPPED_PROJECTS_DIR` names."""
    compose = yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))
    mount = f"./config/projects:{bootstrap.SHIPPED_PROJECTS_DIR}:ro"

    assert mount in compose["services"]["panel"]["volumes"]
    assert mount in compose["services"]["bootstrap"]["volumes"]
    assert project_routes.SHIPPED == Path(bootstrap.SHIPPED_PROJECTS_DIR)
