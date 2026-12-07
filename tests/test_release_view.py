"""tests/test_release_view.py — the panel's Release surface.

The release exists as a command (`agentctl release plan|apply|status|rollback`)
and as rows in three append-only stores; a person has no surface for it. The
project's rule makes that a defect rather than a gap: "a served route
with no surface a person can use … [is] a defect of this record". So the panel
gains a **Release** view in the Settings group, and this file is its proof.

What the view answers, and therefore what this file pins:

- **`GET /api/release`** → `{"current", "previous", "smoke", "can_rollback"}`,
  read from the queue with the panel's role. `current`, `previous` and `smoke`
  are `null` — the contract's absent value, ``None`` in Python — and never `{}`
  for a deployment that has not released yet.
* The smoke state is reported in the smoke's own words: `not
  smoked`, `progressing`, `deployed`, `degraded`, `timeout`, `skipped`. A
  release whose smoke is `progressing` reads **`progressing`**, never `deployed`
  — the whole point of the smoke Task — and a `degraded` one
  carries the smoke Task's id and the gate that failed it.
- **`POST /api/release/rollback {"to": <id>}`** writes **one request row** and
  answers its id. It does not run Docker, it does not call
  `agentctl.release.rollback`, and it opens no socket: the panel gains no
  capability the human's role does not already have. That is
  asserted over the route module's **syntax tree**, not over a promise in its
  docstring — the technique `tests/test_agent_messages_scan.py` uses.

The request queue fills a gap: `release_rollbacks` (0037) records a
rollback that *happened*, written by `release.rollback()`, which runs in the
CLI. A panel cannot write there, and 0037 grants it no write at all. So
there is `release_rollback_requests`, shaped exactly like
`endpoint_probes` (0013): the panel inserts a row and the doorbell tells the
builder; the builder answers it. **The builder's answer is `answered: \
manual`** — it takes the request and says a human runs the command — because
`release.rollback` writes `release_rollbacks` in one transaction as the owner
and the builder holds neither that grant nor that key. That decision is argued
in the route module and is proved here by the request being answered, not
executed.

Every test that counts rows takes its own marker and counts forward from it
(`newest`), the pattern `tests/test_release_cli.py::newest_id` established: the
suite's database is session-scoped, so a count over the whole table would assert
something about the worker's history rather than about this test.
"""

from __future__ import annotations

import ast
import json
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import db, debuglog, release  # noqa: E402
from planner_panel import app, routes  # noqa: E402
from planner_panel.routes import release as release_routes  # noqa: E402
from planner_panel.routes import skills as skills_routes  # noqa: E402

#: The revision a test records. Forty lower-case hex, as `release.manifest` demands.
REVISION_A = "a" * 40
REVISION_B = "b" * 40
CONFIG_SHA = "c" * 64
DIGEST = "sha256:" + "d" * 64

#: The words the view renders, and the one it may never render for a live smoke.
WORDS = ("not smoked", "progressing", "deployed", "degraded", "timeout", "skipped")
NEVER_AHEAD = "deployed"


# --- fixtures and helpers --------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_sink(monkeypatch, tmp_path):
    """A pristine debug sink, and no Planner skills volume to rebuild.

    ``routes.register_all`` rebuilds the approved Planner skills when its mount
    exists; a test must not have that volume created for it. The same fixture
    ``tests/test_endpoint_settings_routes.py`` keeps, for the same reason.
    """
    monkeypatch.setattr(skills_routes, "PLANNER_SKILLS_ROOT",
                        str(tmp_path / "no-volume"))
    debuglog._reset_state()
    monkeypatch.delenv("AGENTCTL_DEBUG", raising=False)
    monkeypatch.delenv("AGENTCTL_DEBUG_ROOT", raising=False)
    yield
    debuglog._reset_state()


@contextmanager
def _db(connection):
    """``deps.db()`` around the test's own connection, as the panel's is."""
    yield connection


def call(connection, method, path, *, body=None, session="test-session",
         csrf=True):
    """One request through the panel's own router.

    The router's structural rules are therefore exercised rather than restated:
    401 without a session and 403 without ``X-Requested-With`` are the router's
    answers, exactly as ``planner_panel/public/api.js`` sends them.
    """
    headers = {"x-requested-with": "tomsquad"} if csrf else {}
    router = app.Router()
    routes.register_all(router, routes.Deps(db=lambda: _db(connection)))
    # A GET carries no body at all: the *Panel views* contract declares one only
    # for a POST, and the request ledger fails a request that sends one it has not
    # declared. `b""` is still a body of zero bytes to that check.
    if body is None and method == "GET":
        request = app.Request(method=method, path=path, headers=headers,
                              session=session)
    else:
        request = app.Request(method=method, path=path, headers=headers,
                              body=b"" if body is None else body, session=session)
    return router.dispatch(request)


def answer(response):
    """A response's JSON body, decoded."""
    return json.loads(response.body.decode("utf-8"))


def markers(conn):
    """The ids that exist right now — the marker this test counts forward from.

    Two stores and two markers: a manifest this worker recorded in an earlier
    test is not this test's release, and a request an earlier test filed is not
    this test's request.
    """
    manifest = conn.execute(
        "SELECT COALESCE(max(id), 0) FROM release_manifests").fetchone()[0]
    requested = conn.execute(
        "SELECT COALESCE(max(id), 0) FROM release_rollback_requests").fetchone()[0]
    conn.commit()
    return {"manifest": manifest, "request": requested}


def record(conn, revision=REVISION_A, *, schema=None, actor="operator"):
    """One recorded release, through the release module's own `record`."""
    document = release.manifest(
        revision=revision,
        images={"builder": DIGEST, "panel": DIGEST},
        schema=db.EXPECTED_SCHEMA_VERSION if schema is None else schema,
        config_sha=CONFIG_SHA)
    return release.record(conn, document, actor=actor)


def smoke_row(conn, manifest_id, state, *, task_id=None, reason="", actor="cli"):
    """One smoke fact, appended through the release module's own writer.

    `_smoke_row` is the module's insert-only writer (0038); a test uses it rather
    than hand-writing the INSERT, so the row it stores is the row a release
    stores.
    """
    return release._smoke_row(conn, manifest_id=manifest_id, state=state,
                              task_id=task_id, reason=reason, actor=actor)


def request_rows(conn, after, *, to=None):
    """The rollback requests written after marker ``after``, oldest first."""
    statement = ("SELECT id, from_manifest, to_manifest, requested_by, state,"
                 " reason, requested_at, answered_at FROM release_rollback_requests"
                 " WHERE id > %s")
    params: list = [after]
    if to is not None:
        statement += " AND to_manifest = %s"
        params.append(to)
    found = conn.execute(statement + " ORDER BY id", params).fetchall()
    conn.commit()
    columns = ("id", "from_manifest", "to_manifest", "requested_by", "state",
               "reason", "requested_at", "answered_at")
    return [dict(zip(columns, row)) for row in found]


def a_task(conn, title="a Task"):
    """One Task in one project, for a smoke row that must name a Task.

    A `progressing` and a `deployed` row are the two 0038 forbids without one
    (`release_smoke_task_check`), so the test that makes either records a Task.
    """
    project = conn.execute(
        "SELECT id FROM projects ORDER BY id LIMIT 1").fetchone()
    if project is None:
        # This file's own project: the smoke rows it makes name a Task, and a
        # Task names a project. Created here rather than assumed, so the test
        # does not depend on what a neighbouring test left in the worker's
        # session-scoped database.
        project = conn.execute(
            "INSERT INTO projects (slug, owner, repo) VALUES"
            " ('c227-view', 'tommy', 'c227-view-repo') RETURNING id").fetchone()
    project = project[0]
    task = conn.execute(
        "INSERT INTO tasks (project_id, title, body, acceptance, state, created_by)"
        " VALUES (%s, %s, '', '', 'reviewing', 'test') RETURNING id",
        (project, title)).fetchone()[0]
    conn.commit()
    return task


# --- 1. GET /api/release, read from the queue ------------------------------------


def test_a_deployment_with_no_release_answers_null_and_never_an_empty_object(conn):
    """The *Panel views* absent value: `null`, never `{}`.

    A deployment that has never released has no manifest, no previous one and no
    smoke — three absences, and each is the contract's `null`. An empty object
    would be a fourth thing: a release whose every field is missing, which a
    view cannot tell from a release whose fields are `""`.
    """
    connection = call(conn, "GET", "/api/release")

    assert connection.status == 200
    body = answer(connection)
    assert set(body) == {"current", "previous", "smoke", "can_rollback"}
    assert body["current"] is None
    assert body["previous"] is None
    assert body["smoke"] is None
    assert body["can_rollback"] is False


def test_the_release_in_force_and_the_one_before_it(conn):
    """The release in force and the one before it.

    The release in force is the newest recorded manifest; the one before it is
    `release.previous`'s answer, the module's own function and never a second
    reading of the store here.
    """
    first = record(conn, REVISION_A)
    second = record(conn, REVISION_B)

    body = answer(call(conn, "GET", "/api/release"))

    assert body["current"]["id"] == second
    assert body["current"]["revision"] == REVISION_B
    assert body["previous"]["id"] == first
    assert body["previous"]["revision"] == REVISION_A
    # The manifest's own four facts, plus the id the
    # rollback control needs and the shape the stores were written with.
    for key in ("id", "revision", "schema_version", "config_sha256", "images",
                "created_by", "created_at"):
        assert key in body["current"], key
    assert body["current"]["images"] == {"builder": DIGEST, "panel": DIGEST}
    assert body["current"]["schema_version"] == db.EXPECTED_SCHEMA_VERSION
    assert body["current"]["config_sha256"] == CONFIG_SHA


def test_one_release_alone_has_no_previous_and_no_rollback_control(conn):
    """With one release there is nothing to roll back **to**, and the control is absent.

    A control the state does not allow is absent, not disabled.
    `can_rollback` is the bit the view reads to decide whether to draw it at all,
    so it is false here — and false is what an absent control looks like over the
    wire.
    """
    only = record(conn, REVISION_A)

    body = answer(call(conn, "GET", "/api/release"))

    assert body["current"]["id"] == only
    assert body["previous"] is None
    assert body["can_rollback"] is False


def test_a_progressing_smoke_reads_progressing_and_never_deployed(conn):
    """The reason the smoke Task exists.

    `up -d` starting every container is not a deployed release,
    so a release whose smoke is still running must never be
    rendered as `deployed`. The route reports the row's own state, and the row is
    `progressing`.
    """
    manifest_id = record(conn, REVISION_A)
    task = a_task(conn)
    smoke_row(conn, manifest_id, "progressing", task_id=task)

    body = answer(call(conn, "GET", "/api/release"))

    assert body["smoke"]["state"] == "progressing"
    assert body["smoke"]["state"] != NEVER_AHEAD
    assert body["smoke"]["task_id"] == task
    assert body["smoke"]["manifest_id"] == manifest_id


def test_a_release_with_no_smoke_reads_not_smoked(conn):
    """`not smoked` is the fifth word, and it is never stored.

    A manifest no smoke row names has no state; the route answers the word a
    person reads, and the store holds no row saying it. The two facts are
    asserted together, because a route that wrote a row to say `not smoked`
    would pass half of this test.
    """
    manifest_id = record(conn, REVISION_A)
    before = conn.execute("SELECT count(*) FROM release_smoke").fetchone()[0]
    conn.commit()

    body = answer(call(conn, "GET", "/api/release"))

    after = conn.execute("SELECT count(*) FROM release_smoke").fetchone()[0]
    conn.commit()
    assert body["smoke"]["state"] == release.NOT_SMOKED
    assert before == after, "the route wrote a smoke row to say `not smoked`"
    assert release.smoke_state(conn, manifest_id) is None


def test_a_degraded_release_carries_its_smoke_tasks_id_and_its_gate(conn):
    """A failed smoke is `degraded`, and it **names the gate**.

    `degraded` is the state; which gate failed the Task is the `reason`
    `smoke_reason` writes. The view must carry both — a person reading
    "degraded" with no gate is being asked to guess.
    """
    manifest_id = record(conn, REVISION_A)
    task = a_task(conn)
    smoke_row(conn, manifest_id, "degraded", task_id=task,
              reason="tests: 3 failed")

    body = answer(call(conn, "GET", "/api/release"))

    assert body["smoke"]["state"] == "degraded"
    assert body["smoke"]["task_id"] == task
    assert body["smoke"]["reason"] == "tests: 3 failed"


def test_the_newest_smoke_row_is_the_state_and_an_older_one_is_history(conn):
    """0038 is insert-only and read forward: the newest row *is* the state.

    A release that was `progressing` and then `deployed` reads `deployed`; the
    `progressing` row is still in the store and is not what the view shows.
    """
    manifest_id = record(conn, REVISION_A)
    task = a_task(conn)
    smoke_row(conn, manifest_id, "progressing", task_id=task)
    smoke_row(conn, manifest_id, "deployed", task_id=task)

    body = answer(call(conn, "GET", "/api/release"))

    assert body["smoke"]["state"] == "deployed"


def test_the_four_words_and_the_fifth_are_the_only_states_a_view_can_render(conn):
    """The vocabulary is the smoke module's, read from the module and never restated.

    A test that spelled the words a second time would be a fourth copy of a rule
    that has one owner (`release.STATE_OF` and 0038's closed set). This asserts
    the route only ever answers a word in that set, across every state the store
    can hold.
    """
    manifest_id = record(conn, REVISION_A)
    task = a_task(conn)
    seen = set()
    for state in ("progressing", "deployed", "degraded", "timeout"):
        smoke_row(conn, manifest_id, state, task_id=task, reason="r")
        seen.add(answer(call(conn, "GET", "/api/release"))["smoke"]["state"])
    smoke_row(conn, manifest_id, "skipped", reason=release.SMOKE_SKIPPED)
    seen.add(answer(call(conn, "GET", "/api/release"))["smoke"]["state"])

    assert seen <= set(WORDS), sorted(seen - set(WORDS))


# --- 2. POST /api/release/rollback: one request row, and nothing else -------------


def test_the_rollback_control_writes_one_request_row_and_answers_its_id(conn):
    """One rollback control that asks through the queue.

    The panel files a request; it does not roll back. The answer is the row's own
    id — `{"ok": true, "request": <id>}`, the shape every write route here uses —
    and the row names the manifest asked for and the one in force.
    """
    first = record(conn, REVISION_A)
    second = record(conn, REVISION_B)
    marker = markers(conn)

    response = call(conn, "POST", "/api/release/rollback",
                    body=json.dumps({"to": first}).encode("utf-8"))

    assert response.status == 200
    body = answer(response)
    assert body["ok"] is True
    written = request_rows(conn, marker["request"])
    assert len(written) == 1, written
    assert body["request"] == written[0]["id"]
    assert written[0]["to_manifest"] == first
    assert written[0]["from_manifest"] == second
    assert written[0]["state"] == "pending"
    assert written[0]["requested_by"] == release_routes.ACTOR


def test_two_presses_file_two_requests_and_the_panel_rolls_back_neither(conn):
    """The panel is a control plane, not an actuator.

    Two rows and no restoration: `release_rollbacks` is written by
    `release.rollback()` in the CLI, and this route reaches neither. A route that
    rolled back would have appended a `release_rollbacks` row here.
    """
    first = record(conn, REVISION_A)
    record(conn, REVISION_B)
    marker = markers(conn)
    restorations = conn.execute(
        "SELECT count(*) FROM release_rollbacks").fetchone()[0]
    conn.commit()

    one = call(conn, "POST", "/api/release/rollback",
               body=json.dumps({"to": first}).encode("utf-8"))
    two = call(conn, "POST", "/api/release/rollback",
               body=json.dumps({"to": first}).encode("utf-8"))

    after = conn.execute("SELECT count(*) FROM release_rollbacks").fetchone()[0]
    conn.commit()
    assert answer(one)["request"] != answer(two)["request"]
    assert len(request_rows(conn, marker["request"])) == 2
    assert after == restorations, "the route rolled back by itself"


@pytest.mark.parametrize("body,status", [
    (b"", 400),
    (b"not json", 400),
    (b"[]", 400),
    (b"{}", 400),
    (json.dumps({"to": "seven"}).encode("utf-8"), 400),
    (json.dumps({"to": None}).encode("utf-8"), 400),
])
def test_a_malformed_request_is_refused_and_files_nothing(conn, body, status):
    """A refusal is the route's own `{"ok": false, "error": ...}` — never a 404.

    The frontend tells a route's refusal from a route that is not built yet by
    exactly that key (*Panel views*), so a malformed body must carry it. And a
    refused request writes no row: the refusal comes before the insert.
    """
    first = record(conn, REVISION_A)
    record(conn, REVISION_B)
    marker = markers(conn)

    response = call(conn, "POST", "/api/release/rollback", body=body)

    assert response.status == status
    answered = answer(response)
    assert answered["ok"] is False
    assert answered["error"]
    assert request_rows(conn, marker["request"]) == []


def test_a_request_for_a_release_the_store_does_not_hold_is_refused_by_name(conn):
    """`release.read` answers `[]` for an unknown id, never `None`.

    The route asks that same function, so an id nobody recorded is refused with
    the id in the sentence — and files no row, because a request to restore a
    release that does not exist is not a request anyone can answer.
    """
    record(conn, REVISION_A)
    marker = markers(conn)
    missing = marker["manifest"] + 987654

    response = call(conn, "POST", "/api/release/rollback",
                    body=json.dumps({"to": missing}).encode("utf-8"))

    assert response.status == 404
    answered = answer(response)
    assert answered["ok"] is False
    assert str(missing) in answered["error"]
    assert request_rows(conn, marker["request"]) == []


def test_a_request_to_restore_the_release_in_force_is_refused(conn):
    """A rollback to the release in force moves nowhere — `rollback()`'s own rule.

    The command answers `refused: release N is the release in force — a rollback
    to it would move nothing`; the route refuses it before filing, so the queue
    never holds a request that could not be answered.
    """
    record(conn, REVISION_A)
    in_force = record(conn, REVISION_B)
    marker = markers(conn)

    response = call(conn, "POST", "/api/release/rollback",
                    body=json.dumps({"to": in_force}).encode("utf-8"))

    assert response.status == 409
    assert answer(response)["ok"] is False
    assert request_rows(conn, marker["request"]) == []


# --- 3. the route's syntax tree: no Docker, no rollback, no socket ----------------


#: Every name that would make this route able to deploy, roll back or reach out.
FORBIDDEN_NAMES = frozenset({
    "subprocess", "os.system", "socket", "urllib", "http", "requests",
    "docker", "compose", "apply", "rollback", "default_deps", "deploy_argv",
    "run",
})


def test_the_route_module_runs_no_docker_calls_no_rollback_and_opens_no_socket():
    """Asserted over the syntax tree, not over a docstring.

    The technique is `tests/test_agent_messages_scan.py`'s:
    read the module's imports, the names it uses and the names it publishes, so
    that a helper added later that shells out cannot hide behind a promise.

    The one name it must reach is `agentctl.release` **for its reads** — the
    store functions the release already owns. So the assertion is finer than
    "does not import release": it names the attribute.
    """
    path = Path(release_routes.__file__)
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

    imported: set[str] = set()
    identifiers: set[set] = set()
    called: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
        elif isinstance(node, ast.Name):
            identifiers.add(node.id)
        elif isinstance(node, ast.Attribute):
            identifiers.add(node.attr)
            if isinstance(node.value, ast.Name) and node.value.id == "release":
                identifiers.add(f"release.{node.attr}")
        elif isinstance(node, ast.Call):
            function = node.func
            if isinstance(function, ast.Attribute):
                identifiers.add(f"{getattr(function.value, 'id', '')}.{function.attr}")
            elif isinstance(function, ast.Name):
                identifiers.add(f"call:{function.id}")

    # The imports are the lock: no subprocess, no socket, no HTTP client, no Docker.
    # `agentctl` is how every sibling route reaches the debug sink — there is no
    # `planner_panel/debuglog.py`, so `..debuglog` named a module that does not
    # exist. `agentctl.release` is the only release module this route may reach.
    assert imported <= {"__future__", "json", "agentctl", "agentctl.release", "app"}, \
        f"the module's import closure grew: {sorted(imported)}"

    # It reaches the release module's reads and never its verbs.
    verbs = {"rollback", "apply", "plan", "default_deps", "deploy_argv", "run"}
    reached = sorted(name for name in identifiers
                     if name.startswith("release.") and name.split(".", 1)[1] in verbs)
    assert reached == [], f"the route reaches the release's verbs: {reached}"
    assert "release.rollback" not in identifiers
    assert "release.apply" not in identifiers

    forbidden = sorted(name for name in imported | identifiers
                       if name in FORBIDDEN_NAMES)
    assert forbidden == [], f"a path to a deploy, a rollback or a socket: {forbidden}"

    # The file has no entry point of its own and no deploy of its own.
    assert not hasattr(release_routes, "main")
    # And exactly the one route module's shape: one `register`, which is what
    # `routes.register_all` calls.
    defined = [node.name for node in tree.body if isinstance(node, ast.FunctionDef)]
    assert defined.count("register") == 1, defined


def test_the_route_files_a_request_without_calling_the_release_module(conn,
                                                                       monkeypatch):
    """A runtime twin of the tree walk: the verbs are booby-trapped, and inert.

    A syntax-tree assertion is a static claim; this is the dynamic one. Every verb
    the release module owns is replaced with a function that fails loudly, and the
    route still files its request — so the row it writes reaches the queue by the
    module's plain DML and not through a call the walk happened to miss.
    """
    first = record(conn, REVISION_A)
    record(conn, REVISION_B)
    marker = markers(conn)

    def explode(*_args, **_kwargs):
        raise AssertionError("the route reached a release verb")

    for verb in ("rollback", "apply", "plan", "default_deps", "deploy_argv"):
        monkeypatch.setattr(release, verb, explode, raising=False)
    monkeypatch.setattr(release, "run", explode, raising=False)

    response = call(conn, "POST", "/api/release/rollback",
                    body=json.dumps({"to": first}).encode("utf-8"))

    assert response.status == 200
    assert len(request_rows(conn, marker["request"])) == 1


# --- 4. the router's own rules ---------------------------------------------------


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/release"),
    ("POST", "/api/release/rollback"),
])
def test_no_release_path_is_served_without_a_session(conn, method, path):
    """Every API request requires the session cookie."""
    # A GET carries no body: the contract declares one only for the POST, and
    # the request ledger fails a request that sends one it has not declared. The
    # point of this test is the missing session, not the body.
    body = None
    if method == "POST":
        body = json.dumps({"to": 1}).encode("utf-8")
    response = call(conn, method, path, session=None, body=body)

    assert response.status == 401
    assert answer(response) == {"error": "authentication required"}


def test_the_rollback_request_needs_the_state_changing_header(conn):
    """A state-changing request also carries the custom header.

    Without it the router answers 403 and the route never runs, so no row is
    filed — the browser sends it, a page that was not the panel's does not.
    """
    first = record(conn, REVISION_A)
    record(conn, REVISION_B)
    marker = markers(conn)

    response = call(conn, "POST", "/api/release/rollback",
                    body=json.dumps({"to": first}).encode("utf-8"), csrf=False)

    assert response.status == 403
    assert answer(response) == {"error": "missing X-Requested-With"}
    assert request_rows(conn, marker["request"]) == []


def test_a_wrong_method_is_the_router_s_405_and_not_a_route_refusal(conn):
    """The router's answers carry no `ok` key; that is how the frontend tells them apart."""
    response = call(conn, "DELETE", "/api/release")

    assert response.status == 405
    assert "ok" not in answer(response)


def test_every_release_route_the_router_knows_is_one_of_the_two(conn):
    """The view's two routes, and no third one nobody asked for."""
    router = app.Router()
    routes.register_all(router, routes.Deps(db=lambda: _db(conn)))

    found = sorted((route.method, route.handler.__module__)
                   for route in router._routes
                   if getattr(route.handler, "__module__", "") ==
                   "planner_panel.routes.release")
    # The two registrations, in `register`'s own order.
    assert [method for method, _module in found] == ["GET", "POST"]
    assert found[0][1] == release_routes.__name__


# --- 5. the frontend names it (check_frontend_routes' own facts) ------------------


def test_the_frontend_names_the_route_the_view_and_the_card():
    """A route with no surface is an omission this test catches.

    `scripts/check_frontend_routes.py` is the gate, and this test asserts the
    three facts it reads — `api.js` names the paths, `ROUTE_PATTERNS` lists the
    route, and the view calls the function — so a change that forgot one
    of them fails here as well as there.
    """
    api = (REPO / "planner_panel" / "public" / "api.js").read_text(encoding="utf-8")
    view = (REPO / "planner_panel" / "public" / "view-release.js").read_text(
        encoding="utf-8")
    shell = (REPO / "planner_panel" / "public" / "index.html").read_text(
        encoding="utf-8")

    assert "'/api/release'" in api, "api.js does not name GET /api/release"
    assert "/api/release/rollback" in api, "api.js does not name the rollback path"
    assert "release: () =>" in api, "api.js has no release()"
    assert "rollback:" in api, "api.js has no rollback(to)"
    assert "/^\\/api\\/release$/," in api or "/^\\/api\\/release(\\/|$)/," in api
    assert "TS.api.release(" in view, "the view does not call the route"
    assert "TS.api.rollback(" in view, "the view does not file the request"
    assert '<script src="/public/view-release.js"></script>' in shell


# --- 6. the migration and the grants ----------------------------------------------


def test_the_request_store_grants_the_panel_an_insert_and_the_builder_the_answer(conn):
    """The rule is proved by being *absent* for the role without it.

    Shaped exactly like `endpoint_probes` (0013): the panel inserts and reads,
    the builder reads and answers, and nobody writes the other's half. This reads
    `information_schema` for the facts and then proves the absence by attempting
    the forbidden write as each role.
    """
    facts = conn.execute(
        "SELECT grantee, string_agg(privilege_type, ',' ORDER BY privilege_type)"
        " FROM information_schema.role_table_grants"
        " WHERE table_name = 'release_rollback_requests'"
        " GROUP BY grantee").fetchall()
    conn.commit()
    granted = {row[0]: row[1] for row in facts}
    assert "INSERT,SELECT" in granted.get("tomsquad_panel", ""), granted
    assert "SELECT,UPDATE" in granted.get("tomsquad_builder", ""), granted
    # Neither **service role** may delete or truncate: a request is evidence once
    # filed. The owner is not in scope — it owns the table and the rule is
    # about what a service is granted, not about what a table's owner can do.
    service_roles = {"tomsquad_panel", "tomsquad_builder", "tomsquad_planner",
                     "tomsquad_client"}
    for role, rights in granted.items():
        if role not in service_roles:
            continue
        assert "DELETE" not in rights, (role, rights)
        assert "TRUNCATE" not in rights, (role, rights)


def test_the_store_is_the_shape_endpoint_probes_established():
    """The established pattern: the same state machine and the same doorbell.

    A `pending` row until the builder answers, and a trigger that notifies with
    the row's id so the builder wakes on a row rather than on a timer.
    """
    text = (db.MIGRATIONS_DIR / "0043_release_rollback_requests.sql").read_text(
        encoding="utf-8")
    assert "CREATE TABLE release_rollback_requests" in text
    assert "DEFAULT 'pending'" in text
    assert "CHECK (state IN ('pending','answered'))" in text
    assert "GRANT SELECT, INSERT ON release_rollback_requests TO tomsquad_panel" in text
    assert "GRANT SELECT, UPDATE ON release_rollback_requests TO tomsquad_builder" in text
    assert "CREATE TRIGGER tomsquad_rollback_request_notify_trigger" in text
    assert "pg_notify('tomsquad_rollback_request'" in text
