"""tests/test_journey.py — the journey driver, every surface.

One click-through, the way a person drives the panel: sign in, walk the tabs in
the order the sidebar lists them, click every route the frontend calls, and
compare each answer with the shape the *Panel views* contract pins.
Every route has its own test; this file is the
composition — defects reach a
deployment through seams a single-route test cannot see.

The panel runs in a thread over a fresh, migrated throwaway database
(``fresh_db``), with ``deps.db()`` pointed at it, exactly as test_release.py's
and test_panel_board.py's do: ``tomsquad_panel`` is NOLOGIN outside
``bootstrap``, and the routes, the session and their JSON contracts are
what is under test.

The journey acts as the human, through the panel's own routes and the queue's
own human functions, and only against that throwaway database:
nothing here merges, pushes, or writes to a Target Project. The three roots the
pass *writes* through — the profile editor's tree, the endpoint settings' tree
and the debug sink — are rooted at ``tmp_path`` for the length of one test
(:data:`TREE`), because ``check`` bind-mounts this repository read-write and a
saved profile is a real file. Nothing this file writes lands in the repository,
and one case proves it.

The walk covers every surface and owns
the completeness cross-check — a route the frontend calls with no step, and a
step for a route the frontend no longer calls — computed with the route
checker's own parser, imported and never re-implemented.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import config, debuglog, evidence  # noqa: E402
from agentctl import endpoints as endpoint_spec  # noqa: E402
from agentctl import profiles as profile_spec  # noqa: E402
from agentctl.agent.model import ModelClient  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from agentctl.tph import server as tph_server  # noqa: E402
from planner_panel import journey, server  # noqa: E402
from planner_panel import proxy as panel_proxy  # noqa: E402
from planner_panel import events as live_events  # noqa: E402
from planner_panel.routes import endpoints as endpoint_routes
from planner_panel.routes import projects as project_routes  # noqa: E402
from planner_panel.routes import project_settings as project_settings_routes  # noqa: E402
from planner_panel.routes import profiles as profile_routes  # noqa: E402
from scripts import check_frontend_routes  # noqa: E402
from _support import events, start_server  # noqa: E402,F401

PASSWORD = "panel-pass-123"
SLUG = "journeyproj"

#: The fixed credential and the short, tool-less profile the journey's
#: own fake TPH runs the Planning surface's steps under — a scripted
#: :class:`FakeModel`, never a real endpoint, so the walk never spends a token
#: and never depends on a model being configured (``tests/test_tph_service.py``
#: PART ONE runs the same real ``agentctl.tph.server`` this way).
TPH_TOKEN = "journey-tph-token"  # noqa: S105 - a throwaway test credential
TPH_PROFILE = {"role": "planner", "tools": [], "max_steps": 5, "deadline_s": 20}
TPH_PROMPT = ROOT / "prompts" / "planner.md"


def _tph_endpoint(base_url: str) -> endpoint_spec.Endpoint:
    provider = endpoint_spec.Provider(
        name="fake", api="openai-chat", base_url=base_url, api_key_env="",
        thinking_format="none", levels=None, temperature="never",
        tool_choice=True, passback="none")
    return endpoint_spec.Endpoint(
        profile="planner", provider=provider, base_url=None,
        model="fake-model", api_key_env="", temperature=None, reasoning=None,
        context_window=None, version="v1")


def _tph_responder(request: dict) -> dict:
    """The Planner's one scripted reply: its message handed over with
    ``reply``, so the turn ends ``answered`` at once and the journey's stream
    has the events of one step to read."""
    return {"content": None, "tool_calls": [{
        "name": "reply",
        "arguments": {"message": "Hello — what would you like to plan?"}}]}


class TrackedConnections:
    """TPH's ``conn_factory`` for the fake TPH a test builds: every connection
    it opens, kept, so the fixture that opened them can let go.

    A stream's handler holds its database connection for the whole life of the
    stream, and a stream outlives the browser: the panel's ``/tph/`` relay is
    blocked on the upstream and only notices a client that went away when it
    next writes (``planner_panel/proxy.py``), so TPH keeps polling
    — and holding a connection — until its own ``STREAM_MAX_S``. Left alone,
    that connection is still there when the session-scoped throwaway database is
    dropped, and PostgreSQL refuses with ``ObjectInUse``: a red gate in a file
    that had nothing to do with the Planning view. ``agentctl.tph.server.build``
    documents ``conn_factory`` as exactly this seam.
    """

    def __init__(self):
        self.opened = []

    def __call__(self):
        conn = tph_server.planner_connection()
        self.opened.append(conn)
        return conn

    def close_all(self) -> None:
        """Let go of every connection this run opened, closing one twice being
        a no-op — a handler still awake then finds a closed connection on its
        next query and ends the way it always does."""
        opened, self.opened = self.opened, []
        for conn in opened:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 — a teardown never fails a pass
                pass


def _wait_for_tph_turns(timeout: float = 5.0) -> None:
    """Block until every ``agentctl.tph.server`` turn thread this process
    started has finished, so a fixture never closes the database out from
    under one still writing to it (``_spawn_turn``'s worker is a
    bare daemon thread, outside the HTTP server's own lifecycle).

    A short grace sleep follows: the journey's own stream step closes its
    client connection the moment it has read one frame, and TPH's own
    ``_get_stream`` thread — one per connection, never named and so never
    caught by the join above — notices a gone peer only on its next poll
    (``STREAM_POLL_S``). Without the grace period that thread's own database
    connection can still be open when this fixture drops the database.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        stragglers = [t for t in threading.enumerate()
                     if t.name.startswith("tph-turn-") and t.is_alive()]
        if not stragglers:
            break
        for straggler in stragglers:
            straggler.join(timeout=0.2)
    time.sleep(0.5)

#: The sidebar's own order, as app.js writes it: the groups, then each view's
#: ``order`` within its group. Both are read from the frontend below, so a view
#: that moves in the sidebar moves the journey with it.
GROUPS = re.compile(r"\[\s*'(\w+)',\s*'(\w+)'\s*\]")
VIEW_NAME = re.compile(r"^\s*name:\s*'([\w-]+)',\s*$", re.MULTILINE)
VIEW_GROUP = re.compile(r"^\s*group:\s*'(\w+)',\s*$", re.MULTILINE)
VIEW_ORDER = re.compile(r"^\s*order:\s*(\d+),\s*$", re.MULTILINE)


# --- the panel on an ephemeral port, with one route that fails ------------------


def _register_probe(router, store):
    """A route whose handler raises, so the router's own 500 path answers.

    Registered from the test, never from ``planner_panel/``: the route census reads
    the router's own registrations, and a probe route is not one of them.
    """
    def boom(request):
        raise RuntimeError("the handler is broken")

    router.add("GET", "/api/journey-boom", boom)


#: The throwaway tree one test's panel works on, filled by the ``panel`` fixture
#: and cleared after it: the profile editor, the endpoint settings and the debug
#: sink are all rooted here, so the Settings and Insight groups' own writes land
#: in ``tmp_path`` rather than in the repository ``check`` mounts read-write.
TREE: dict = {}


@pytest.fixture()
def fake_tph(monkeypatch):
    """A real TPH in a thread, scripted by a ``FakeModel``.

    The Planning view is the panel's own chat over TPH, so the panel's own
    ``/tph/`` proxy needs something real to reach. It runs over the same
    throwaway database (``config.db_dsn`` is monkeypatched by ``panel``, and
    TPH opens a connection per request) and answers from one fixed script —
    never a real endpoint, so a walk spends no token and needs no model
    configured. ``TPH_URL`` and ``TPH_PANEL_TOKEN`` are set here because
    ``planner_panel/proxy.py`` reads both when it registers its routes, which
    ``panel`` does only after this fixture has run.
    """
    fake_model = FakeModel(_tph_responder)
    model_base_url = fake_model.start()
    connections = TrackedConnections()
    tph_httpd = tph_server.build(
        token=TPH_TOKEN, client=ModelClient(None), conn_factory=connections,
        endpoint_for=lambda: _tph_endpoint(model_base_url),
        profile=TPH_PROFILE, prompt_path=TPH_PROMPT,
        bind="127.0.0.1", port=0)
    tph_thread = start_server(tph_httpd)
    monkeypatch.setenv(
        "TPH_URL", f"http://127.0.0.1:{tph_httpd.server_address[1]}")
    monkeypatch.setenv("TPH_PANEL_TOKEN", TPH_TOKEN)
    try:
        yield tph_httpd
    finally:
        _wait_for_tph_turns()
        tph_httpd.shutdown()
        tph_httpd.server_close()
        tph_thread.join(timeout=5)
        fake_model.stop()
        connections.close_all()


@pytest.fixture()
def panel(fresh_db, monkeypatch, tmp_path, fake_tph):
    """The panel server, its deps.db() pointed at the throwaway database, and the
    three trees it writes through pointed at a throwaway copy of this one's.

    ``fake_tph`` is requested (and so built first) because the panel's ``/tph/``
    proxy resolves its target when it registers its routes: a TPH set up
    afterwards would leave the proxy pointed at nothing.
    """
    monkeypatch.setattr(config, "db_dsn", lambda role: fresh_db)
    monkeypatch.setenv("PANEL_PASSWORD", PASSWORD)
    root = tmp_path / "tree"
    for name in ("profiles", "prompts", "config"):
        shutil.copytree(ROOT / name, root / name)
    # The Settings walk edits a profile through the six-field panel editor, the
    # shape a built-in has. A human-approved project-scoped custom profile
    # carries ``scope`` and is written by the approval route, not this editor,
    # so the throwaway deployment carries the shipped
    # profiles: the walk still clicks the editor, and no custom file it cannot
    # round-trip is offered to it.
    for path in sorted((root / "profiles").glob("*.yaml")):
        if not profile_spec.has_builtin_marker(path):
            path.unlink()
    # Which projects exist is answered by their files, and the
    # walk below makes one and removes one. The copy keeps the **template** and
    # not this deployment's own project files: the panel's New learns the whole
    # directory here, and a walk that learnt this deployment's projects would
    # write them into the throwaway queue the board is read from.
    projects_dir = root / "config" / "projects"
    for path in projects_dir.glob("*.yaml"):
        if path.name != "_example.yaml":
            path.unlink()
    monkeypatch.setattr(profile_routes, "ROOT", str(root))
    monkeypatch.setattr(endpoint_routes, "ROOT", str(root))
    # New and Delete project write `config/projects/`. The
    # journey creates and deletes one, so it writes into this test's copy and
    # never into the repository the suite is running from.
    monkeypatch.setattr(project_routes, "ROOT", str(root))
    # The settings control writes the same directory, through its own
    # module's root, and reads the profiles a project can run from beside it.
    monkeypatch.setattr(project_settings_routes, "ROOT", root)
    # ...and the queue copy the create writes: `sync_projects` reaches the
    # owner's database, which in this test is the throwaway `fresh_db`.
    monkeypatch.setenv("POSTGRES_PASSWORD", "panel-owner-copy")
    # `fresh_db` is already the owner's DSN — the role `sync_projects` runs as.
    # The panel's own connections take the same address: a server reads them
    # from its environment, which this composition never set, so they would
    # otherwise reach the deployment's own queue and write the walk's project
    # into it (and read that queue's projects back).
    owner_dsn = fresh_db
    connect = psycopg.connect

    def to_the_throwaway(dsn=None, **kwargs):
        """Whatever address a caller asks for, the throwaway is the answer.

        ``_learn`` asks for the owner's DSN and the server's ``panel_db`` asks
        for the panel role's; both are this test's throwaway database, so no
        connection the walk makes reaches the deployment's own queue."""
        return connect(owner_dsn)

    monkeypatch.setattr(psycopg, "connect", to_the_throwaway)
    # ``_learn`` reaches its owner connection through ``projects.psycopg``, and
    # ``agentctl.db`` reaches the role connections for the panel's server and for
    # TPH through the module object both import. The patch is on the module, so
    # every one of those reaches the throwaway and none reaches the deployment's
    # queue.
    monkeypatch.setattr(server.db, "connect",
                        lambda role: connect(owner_dsn))
    monkeypatch.setattr(project_routes.project_files, "db_dsn",
                        lambda role, password=None: fresh_db)
    # The forge half is not this test's: `ensure_repository` is a no-op here.
    monkeypatch.setattr(project_routes, "_forge", lambda: object())
    monkeypatch.setattr(project_routes.bootstrap, "ensure_repository",
                        lambda *args, **kwargs: True)
    # The stream's listener looks at its stop flag once per tick; the production
    # half second made every test that opens the stream wait for it in teardown.
    monkeypatch.setattr(live_events, "LISTEN_TICK_SECONDS", 0.02)
    monkeypatch.setenv("AGENTCTL_DEBUG_ROOT", str(root / "debug"))
    TREE.clear()
    TREE.update({"root": root, "debug": root / "debug"})

    httpd = server.build(password=PASSWORD, port=0, register=_register_probe)
    thread = start_server(httpd)
    try:
        yield httpd
    finally:
        TREE.clear()
        live_events.shutdown()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_the_journey_writes_no_project_into_the_repository_it_runs_from(panel, conn):
    """New project writes `config/projects/<slug>.yaml`, and the
    journey makes one. The fixture roots that route at a throwaway copy, because
    a journey that wrote into the repository's own `config/projects/` would
    leave a real project behind, and the next run would find its slug taken."""
    seed(conn)
    report = journey.Journey(base_url(panel), PASSWORD).run(journey.STEPS)

    assert report.ok, report.render()
    assert not (ROOT / "config" / "projects" / f"{journey.JOURNEY_SLUG}.yaml").exists()


def base_url(panel) -> str:
    host, port = panel.server_address[0], panel.server_address[1]
    return f"http://{host}:{port}"


# --- seeding the queue the way a deployment's queue looks -----------------------


def make_project(conn, slug=SLUG, *, docs=False, directory="docs") -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, docs_enabled, docs_dir)"
        " VALUES (%s, 'tommy', %s, %s, %s) RETURNING id",
        (slug, f"{slug}-repo", docs, directory),
    ).fetchone()[0]
    conn.commit()
    return project_id


def make_task(conn, project_id, state="parked", **fields) -> int:
    columns = {"project_id": project_id, "title": "a task", "acceptance": "true",
               "created_by": "planner", "state": state}
    columns.update(fields)
    names = ", ".join(columns)
    placeholders = ", ".join(["%s"] * len(columns))
    task_id = conn.execute(
        f"INSERT INTO tasks ({names}) VALUES ({placeholders}) RETURNING id",
        tuple(columns.values()),
    ).fetchone()[0]
    conn.commit()
    return task_id


#: The three Stages `stages.plan_from_intent` writes for a code Task: the test
#: Worker owning its test paths, the implementation Worker owning its paths, and
#: the report Stage holding the Reporter. The edit step reads them
#: back, so the Task it edits must carry a plan a `create_task` would have filed.
JOURNEY_PLAN = (
    ("test", "testwriter", ["tests/test_thing.py"]),
    ("implementation", "implementer-small", ["src/thing.py"]),
    ("report", "reporter", []),
)


def file_a_plan(conn, task_id) -> None:
    """Give one seeded Task the plan the Planner's own ``create_task`` files."""
    for ordinal, (stage_type, profile, paths) in enumerate(JOURNEY_PLAN, 1):
        stage_id = conn.execute(
            "INSERT INTO task_stages (task_id, ordinal, type) VALUES (%s, %s, %s)"
            " RETURNING id", (task_id, ordinal, stage_type)).fetchone()[0]
        conn.execute(
            "INSERT INTO task_workers (stage_id, ordinal, profile, paths)"
            " VALUES (%s, 1, %s, %s)", (stage_id, profile, list(paths)))
    conn.commit()


#: The Acceptance Command every Task the shortened seed makes may carry, in the
#: shape ``stages.validate_plan`` admits: a command writing the gate's own JUnit
#: report. The edit step re-validates it, so a placeholder would be
#: refused by the validator rather than by the editor.
JOURNEY_ACCEPTANCE = ("python3 -m pytest --junitxml=$TOMSQUAD_JUNIT"
                      " tests/test_thing.py")


def make_status(conn, project_id) -> None:
    """A live builder, so the Builder tab answers with a heartbeat instead of
    ``down`` — the pinned shape is the one with a status row."""
    conn.execute(
        "INSERT INTO builder_status (project_id, builder_id, state, heartbeat_at,"
        " in_flight, queue_depth) VALUES (%s, 'host-1', 'running', now(),"
        " '[]', 0)", (project_id,),
    )
    conn.commit()


#: The Planner session whose Tasks are the seeded plan.
PLAN_SESSION = "33333333-3333-4333-8333-333333333333"

#: The Planner session whose Tasks are the plan the owner's go approves and
#: releases in one action. Created before ``PLAN_SESSION``, so the sessions list
#: (newest first) names it second.
GO_SESSION = "44444444-4444-4444-8444-444444444444"

#: The Planner session whose plan the owner ends with one action. Created
#: before ``GO_SESSION``, so the sessions list names it third.
CANCEL_SESSION = "55555555-5555-4555-8555-555555555555"


def seed(conn) -> dict:
    """One project's queue with what every surface has to offer.

    The journey follows a person: it reads the project list, then the board,
    then acts on the Tasks the board showed — and then walks the rest of the
    sidebar, where each view needs an object of its own to open. So the seed
    holds the Work group's Tasks (a live one, two parked ones to release and to
    cancel, a failed one to requeue), the skills queue's four suggestions and
    four proposals with one already approved, a stale documentation unit, one
    execution with an event and a blob, and one attempt to suggest from. The
    profiles and the endpoint settings come from the throwaway tree, which the
    ``panel`` fixture copied out of this repository.

    The project's **file** is part of the seed too. The
    board lists only the rows whose file still exists, and the bootstrap retires
    a row whose file is gone: a throwaway whose seeded project had no file in
    the throwaway tree would be retired by the next sync — and, worse, a
    deployment's own ``config/projects/`` would then be read from the copy and
    the seeded project would vanish from the board in the real tree too.
    """
    config_dir = TREE["root"] / "config" / "projects"
    if config_dir.is_dir():
        (config_dir / f"{SLUG}.yaml").write_text(
            f"slug: {SLUG}\nowner: tommy\nrepo: {SLUG}-repo\n"
            "default_branch: main\nconcurrency_limit: 1\n"
            "worker_image: null\nprotected_paths: []\n"
            # The seed holds a stale documentation unit and the
            # human's Refresh, so the project opts into documentation — in its
            # file as well as its row, because the file is what the loader
            # reads.
            "docs:\n  enabled: true\n  directory: docs\n", encoding="utf-8")
    project_id = make_project(conn, docs=True)
    make_status(conn, project_id)
    # Two Settings Proposals an agent filed, so the walk has one to
    # approve and one to reject — through the Planner's own function.
    for key, value in (("retries.model", "3"), ("sandbox.memory", '"4g"')):
        conn.execute(
            "SELECT tomsquad_propose_setting(%s, %s, %s::jsonb, %s, 'planner', NULL)",
            (SLUG, key, value, "seeded for the walk"))
    conn.commit()
    # The failed Task is one the seeded plan's session filed, so the walk can
    # re-plan it before it requeues it.
    failed = make_task(conn, project_id, state="failed",
                       title="a failed task",
                       failure_reason="green: 2 < red 5",
                       planner_session=PLAN_SESSION)
    ids = {
        "project": project_id,
        "live": make_task(conn, project_id, state="queued", title="a live task"),
        "release": make_task(conn, project_id, title="a parked task"),
        "cancel": make_task(conn, project_id, title="another parked task"),
        # The edit step edits a parked Task through the human's own function, and the
        # other two parked Tasks are released and cancelled before that step
        # runs — so the walk needs one that is still parked when it gets there.
        # It carries the plan `create_task` files and a real Acceptance Command,
        # because the edit re-validates what it writes and reads back the intent
        # it is not given — `make_task`'s own ``acceptance`` placeholder is not a
        # command the validator would admit.
        "edit": make_task(conn, project_id, title="a third parked task",
                          acceptance=JOURNEY_ACCEPTANCE),
        "failed": failed,
        # A Task whose pull request is open: the one the human asks the merge
        # queue about.
        "reviewing": make_task(conn, project_id, state="reviewing",
                               title="a reviewing task", pr_number=7,
                               pr_url="http://forge.test/pulls/7"),
        # A Task a builder is working on, in its second execution: the one the
        # human asks to stop. The click files a request bound to that epoch.
        "building": make_task(conn, project_id, state="building",
                              title="a building task", claimed_by="builder-1",
                              claim_epoch=2),
    }
    file_a_plan(conn, ids["edit"])
    # A plan: one Planner session and the two drafts it filed, the second
    # waiting on the first — what the rail's two plan actions approve and
    # release. Filed after the board's own parked Tasks, so those stay the
    # first three the board lists.
    conn.execute("INSERT INTO planner_sessions (id, project_id, title)"
                 " VALUES (%s, %s, 'a seeded plan')", (PLAN_SESSION, project_id))
    plan = [make_task(conn, project_id, title=title, planner_session=PLAN_SESSION)
            for title in ("a plan's first task", "a plan's second task")]
    conn.execute("INSERT INTO task_dependencies (blocker_id, blocked_id)"
                 " VALUES (%s, %s)", tuple(plan))
    conn.commit()
    ids["plan"] = plan
    # A second plan, for the owner's go: two drafts, the second waiting on the
    # first, approved and released by one action.
    conn.execute("INSERT INTO planner_sessions (id, project_id, title, created_at)"
                 " VALUES (%s, %s, 'a seeded plan to go', now() - interval '1 minute')",
                 (GO_SESSION, project_id))
    go_plan = [make_task(conn, project_id, title=title, planner_session=GO_SESSION)
               for title in ("a go plan's first task", "a go plan's second task")]
    conn.execute("INSERT INTO task_dependencies (blocker_id, blocked_id)"
                 " VALUES (%s, %s)", tuple(go_plan))
    conn.commit()
    ids["go_plan"] = go_plan
    # A third plan, for the owner's end of a plan: two drafts the one action
    # cancels.
    conn.execute("INSERT INTO planner_sessions (id, project_id, title, created_at)"
                 " VALUES (%s, %s, 'a seeded plan to give up',"
                 " now() - interval '2 minutes')", (CANCEL_SESSION, project_id))
    ids["cancel_plan"] = [
        make_task(conn, project_id, title=title, planner_session=CANCEL_SESSION)
        for title in ("a given-up plan's first task", "a given-up plan's second task")]
    conn.commit()

    # Review → skills: one suggestion per proposal, so a rejection
    # suppresses its own signature and never another's, and one suggestion no
    # proposal cites, which is the one a human can still dismiss — filing a
    # proposal moves its suggestion out of ``open``. The queue holds at
    # most three pending proposals, so the two the pass decides are filed last.
    ids["dismiss"] = raise_suggestion(conn, "docs: a unit went stale twice")
    ids["suggestion"] = raise_suggestion(conn, "paths: a frozen file changed")
    ids["other"] = raise_suggestion(conn, "green: two of five tests failed")
    spent = raise_suggestion(conn, "parse: the evidence was not json")
    seed_skill = propose(conn, "read-the-failure-report",
                         raise_suggestion(conn, "red: the red run never parsed"))
    decide(conn, "SELECT tomsquad_approve_skill(%s, NULL, 'panel')", seed_skill)
    # A rejection the human made before this pass, so there is something to
    # reopen: ``tomsquad_reopen`` refuses a key nothing is suppressed under.
    decide(conn, "SELECT tomsquad_reject_skill(%s, 'a reason', 'panel')",
           propose(conn, "never-approved", spent))
    ids["seed_skill"] = seed_skill
    ids["proposal"] = propose(conn, "run-the-gate-first", ids["suggestion"])
    ids["reject_proposal"] = propose(conn, "keep-the-old-order", ids["other"])
    ids["attempt"] = make_attempt(conn, failed)

    # Review → docs: a unit a Task made stale, which is what the
    # human's Refresh is for.
    make_unit(conn, project_id, "docs/overview.md", status="stale",
              stamp="0" * 64, stale_since=ids["live"])
    make_unit(conn, project_id, "docs/install.md")

    # Insight → events and debug: one event row carries both, and the blob under
    # it is what the Debug tab's third route reads.
    ids["blob"] = seed_execution(conn, project_id, failed)

    # Review → replay: a curated set of two cases, the configuration
    # in force and a candidate whose runs beat it on both, so the human's
    # promotion has a measured candidate to promote and the deployment's own
    # thresholds are really met rather than asserted here.
    ids["replay_candidate"], ids["replay_baseline"] = seed_replay(
        conn, (failed, ids["live"]))

    # Settings → endpoints: one profile's saved settings and one custom
    # provider, so the list has entries to show, the human's Reset has a file to
    # remove and the provider save has a row the route will accept.
    profiles = sorted((TREE["root"] / "profiles").glob("*.yaml"))
    example = ROOT / "profiles" / "endpoints" / "_example.yaml"
    (TREE["root"] / "profiles" / "endpoints" / f"{profiles[0].stem}.yaml").write_text(
        example.read_text(encoding="utf-8"), encoding="utf-8")
    (TREE["root"] / "profiles" / "endpoints" / "providers.yaml").write_text(
        CUSTOM_PROVIDER, encoding="utf-8")
    ids["endpoint_profile"] = profiles[0].stem
    return ids


#: One custom provider, in the eight keys of ``PROVIDER_KEYS`` and nothing else —
#: a catalog provider may not be shadowed, so the save step acts on this one.
CUSTOM_PROVIDER = """
local-llm:
  api: openai-chat
  base_url: https://models.invalid/v1
  api_key_env: LOCAL_LLM_API_KEY
  thinking_format: none
  levels: null
  temperature: never
  tool_choice: false
  passback: none
"""


def raise_suggestion(conn, signature, *, kind="gate_repeat") -> int:
    """One suggestion through the skill function, as the builder raises one."""
    suggestion = conn.execute(
        "SELECT tomsquad_raise_suggestion(%s, %s, %s, 'worker', 'project',"
        " %s::jsonb, 'builder')",
        (SLUG, kind, signature, json.dumps({"attempts": 3, "tasks": 2})),
    ).fetchone()[0]
    conn.commit()
    return suggestion


def propose(conn, name: str, suggestion: int) -> int:
    """One proposal through the *Planner* function, as the owner may.

    The test's connection is the owner, so the function itself is what is
    exercised; the audience is ``worker``, so approving one in the seed never
    reaches for the Planner's published volume.
    """
    proposal = conn.execute(
        "SELECT tomsquad_propose_skill(%s, 'worker', %s, ARRAY['implementation'],"
        " %s, %s, NULL, 'planner')",
        (SLUG, name, document(name), suggestion),
    ).fetchone()[0]
    conn.commit()
    return proposal


def document(name: str) -> str:
    """A skill as the one Markdown text it is: front matter and body, and the
    body names the skill, which the approval route requires."""
    return ("---\n"
            f"name: {name}\n"
            "description: a lesson worth keeping\n"
            "stages: [implementation]\n"
            "---\n"
            "Run the gate before you push.\n")


def decide(conn, sql: str, *args) -> None:
    """One human decision the queue's own function makes, as the seed makes it."""
    conn.execute(sql, args)
    conn.commit()


def make_attempt(conn, task_id, epoch=1, attempt_no=1, outcome="fail",
                 reason="paths: a frozen file changed") -> int:
    """One attempt of the failed Task, so a human can suggest from it."""
    attempt_id = conn.execute(
        "INSERT INTO attempts (task_id, epoch, attempt_no, outcome, reason,"
        " failure_report, started_at, finished_at)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (task_id, epoch, attempt_no, outcome, reason,
         "## Failure Report\n", datetime.now(timezone.utc),
         datetime.now(timezone.utc)),
    ).fetchone()[0]
    conn.commit()
    return attempt_id


def make_unit(conn, project_id, path, *, status="fresh", stamp=None,
              stale_since=None) -> None:
    """One documentation unit, as ``agentctl/pdocs.py``'s front matter records it."""
    conn.execute(
        "INSERT INTO doc_units (project_id, path, status, stamp, stale_since_task)"
        " VALUES (%s, %s, %s, %s, %s)",
        (project_id, path, status, stamp, stale_since),
    )
    conn.commit()


def seed_execution(conn, project_id, task_id, epoch=1) -> str:
    """One execution the Debug tab can open, and the blob it points at.

    The event row is what the live stream replays and what the Debug tab lists,
    and its ``blob_path`` is the root-relative path ``routes/debug.py`` resolves
    — so one row serves both views, as it does in a deployment.
    """
    directory = TREE["debug"] / f"p{project_id}" / f"t{task_id}-e{epoch}"
    (directory / "blobs").mkdir(parents=True, exist_ok=True)
    (directory / "blobs" / "gate.log").write_text(
        "the gate said no\n", encoding="utf-8")
    blob = f"p{project_id}/t{task_id}-e{epoch}/blobs/gate.log"
    conn.execute(
        "INSERT INTO events (component, kind, project_id, task_id, epoch, payload)"
        " VALUES ('builder', 'gate.failed', %s, %s, %s, %s::jsonb)",
        (project_id, task_id, epoch,
         json.dumps({"blob_path": blob, "gate": "paths"})))
    conn.commit()
    # And what the execution left to be checked: a sealed Evidence Package, so
    # the Task's evidence is a list with something to open and download.
    evidence.begin(project=project_id, task=task_id, epoch=epoch).seal(
        {"outcome": "refused"})
    return blob


#: The two candidate configurations the replay seed stores, addressed by the
#: sha256 of their canonical form. They are literal 64-character
#: digests: a candidate is *addressed* by its hash, and a seed that derived one
#: would be writing the runner's own canonicalisation a second time. The pair is
#: what a promotion compares — the one in force and the one measured against it.
REPLAY_BASELINE_SHA = "0" * 64
REPLAY_CANDIDATE_SHA = "1" * 64


def seed_replay(conn, task_ids) -> tuple:
    """One curated replay set, the baseline in force, and a candidate that beats it.

    Two cases, each with a run under both configurations: the baseline's verdict
    is ``fail`` (a score of 0) and the candidate's ``pass`` (1), so the paired
    mean delta is 1.0 and the win rate is 1.0 — above the deployment's own
    defaults, so the human's promotion really promotes something the thresholds
    admit rather than a candidate this seed asserts is admissible.

    Returns ``(candidate, baseline)``.
    """
    cases = [
        conn.execute(
            "INSERT INTO replay_cases (task_id, base_sha, acceptance)"
            " VALUES (%s, %s, 'pytest --junitxml=$TOMSQUAD_JUNIT') RETURNING id",
            (task_id, "0" * 40)).fetchone()[0]
        for task_id in task_ids
    ]
    conn.execute("INSERT INTO replay_sets (name, case_ids) VALUES ('journey', %s)",
                 (cases,))
    for sha in (REPLAY_BASELINE_SHA, REPLAY_CANDIDATE_SHA):
        conn.execute(
            "INSERT INTO replay_candidates (sha256, config) VALUES (%s, '{}'::jsonb)",
            (sha,))
    for case_id in cases:
        for sha, verdict in ((REPLAY_BASELINE_SHA, "fail"),
                             (REPLAY_CANDIDATE_SHA, "pass")):
            conn.execute(
                "INSERT INTO replay_runs (candidate, case_id, verdict, attempts)"
                " VALUES (%s, %s, %s, 1)", (sha, case_id, verdict))
    conn.execute("INSERT INTO replay_baseline (id, sha256, actor)"
                 " VALUES (1, %s, 'panel')", (REPLAY_BASELINE_SHA,))
    conn.commit()
    return REPLAY_CANDIDATE_SHA, REPLAY_BASELINE_SHA


def state_of(conn, task_id) -> str:
    state = conn.execute("SELECT state FROM tasks WHERE id = %s",
                         (task_id,)).fetchone()[0]
    conn.commit()
    return state


def desired_of(conn, project_id):
    row = conn.execute("SELECT desired FROM builder_control WHERE project_id = %s",
                       (project_id,)).fetchone()
    conn.commit()
    return None if row is None else row[0]


def named(name) -> journey.Step:
    for step in journey.STEPS:
        if step.name == name:
            return step
    raise AssertionError(f"no step named {name!r} in STEPS")


# --- 1. the whole run, and what it really changed ------------------------------


def test_the_journey_runs_green_and_really_changed_the_queue(panel, conn):
    """One run signs in, walks the Work surfaces, and the human's own actions
    really happened — through the panel's routes and the queue's human
    functions, not by a test writing a row."""
    ids = seed(conn)

    driver = journey.Journey(base_url(panel), PASSWORD)
    report = driver.run(journey.STEPS)

    assert report.ok, report.render()
    assert [result.name for result in report.steps] == [
        step.name for step in journey.STEPS]
    # Every step that ran answered 2xx and held its shape, and the one that did
    # not is named in its own case: it waits for a builder this tier has not got.
    # A skipped step carries the reason it was skipped.
    performed = [result for result in report.steps if result.status != 0]
    assert all(200 <= result.status < 300 for result in performed)
    assert all(result.detail is None for result in performed)
    # Three kinds of skip are legitimate in this tier: the steps that wait for a
    # builder it has not got (the endpoint probe's save and the
    # rollback), and the bundle's detail and its two decisions, whose
    # premise is a bundle a fresh queue does not hold.
    premised = {"Roll back"}
    without_a_bundle = {"Open a worker bundle", "Approve the worker bundle",
                        "Reject the worker bundle",
                        # Deprecation's two wrote acts need the approved
                        # bundle the bundle's own steps already need.
                        "Deprecate the worker profile",
                        "Un-deprecate the worker profile"}
    # A deploy needs a target, and only a host with a deploy runner publishes
    # one: the request, its read and its withdrawal have no premise here.
    without_a_target = {"Deploy", "One deploy", "Withdraw the deploy"}
    for result in report.steps:
        if result.status != 0:
            continue
        if result.name in without_a_bundle | without_a_target:
            assert "because the step before it was skipped" in result.detail
        else:
            # The rollback is skipped because the builder answers it — the
            # same reason as the endpoint probe's save.
            assert result.detail == journey.BUILDER_REASON, result.detail
    assert len(performed) == (len(journey.STEPS) - 1 - len(premised)
                              - len(without_a_bundle) - len(without_a_target))

    # Release moved a parked Task to queued, requeue moved a failed one back to
    # queued, cancel moved the other parked one to cancelled — the
    # lifecycle, reached the way the human reaches it.
    assert state_of(conn, ids["release"]) == "queued"
    assert state_of(conn, ids["failed"]) == "queued"
    assert state_of(conn, ids["cancel"]) == "cancelled"
    # Asking the merge queue moved nothing: it filed one request for the
    # reviewing Task, which waits for a builder.
    assert state_of(conn, ids["reviewing"]) == "reviewing"
    assert conn.execute("SELECT task_id, state FROM proof_requests").fetchall() == [
        (ids["reviewing"], "queued")]
    # The stop moved nothing either: one granted request, bound to the epoch the
    # Task view named, which the builder honours at its next Worker boundary.
    assert state_of(conn, ids["building"]) == "building"
    assert conn.execute("SELECT task_id, epoch, requested_by, granted"
                        " FROM stop_requests").fetchall() == [
        (ids["building"], 2, "panel", True)]
    # The Builder tab's control is the panel's own write of its own row.
    assert desired_of(conn, ids["project"]) == "paused"


def test_the_journey_acted_on_the_tasks_the_board_showed(panel, conn):
    """The driver's own learning: the project came out of the project list and
    every Task off the board, so the pass follows where one answer leads rather
    than being handed an id."""
    ids = seed(conn)
    # Three parked Tasks: the journey names two of them, so the third is not
    # touched.
    untouched = make_task(conn, ids["project"], title="a third parked task")

    driver = journey.Journey(base_url(panel), PASSWORD)
    report = driver.run(journey.STEPS)

    assert report.ok, report.render()
    assert driver.vars["project"] == SLUG
    assert set(driver.vars) >= {"project", "task", "release_task", "cancel_task",
                                "failed_task"}
    assert state_of(conn, untouched) == "parked"
    assert state_of(conn, ids["release"]) == "queued"


def test_the_project_the_walk_opens_is_the_one_that_still_exists(panel, conn):
    """The walk makes a project of its own and deletes it again,
    and every read after that opens a project the queue still holds.

    ``GET /api/projects`` is ordered by slug under the database's own
    collation, and the walk's own slug sorts **after** the seeded one: the list
    teaches the seeded project, which the walk opens for the rest of the run.
    The walk's project is then made, opened and deleted — a project that really
    was there while the board was opened on it, read from the control's own
    answer because the person had already opened the seeded one — and the read
    that follows Delete still names the seeded project, which the walk never
    removes. A slug that sorted first would open the board on a project the next
    step takes away, and on a deployment, where both controls are skipped, on a
    slug this station has already deleted.
    """
    seed(conn)
    driver = journey.Journey(base_url(panel), PASSWORD)
    report = driver.run(journey.STEPS)

    assert report.ok, report.render()
    assert driver.vars["project"] == journey.SEEDED_PROJECT
    board = [result for result in report.steps if result.name == "Open the board"]
    assert board[0].path == f"/api/board?project={SLUG}", board[0]
    removed = [result for result in report.steps
               if result.name == "Delete project"]
    assert removed and removed[0].ok, report.render()
    # The read that follows the Delete still opens the seeded project.
    suggestions = [result for result in report.steps
                   if result.name == "The suggestions"]
    assert suggestions[0].path == f"/api/skills/suggestions?project={SLUG}", \
        suggestions[0]


def test_the_journeys_own_project_is_opened_before_it_is_deleted(panel, conn):
    """The New and Delete controls, on a throwaway:
    New's answer names the project it wrote, and the person opens that project
    — by selecting it on the surface, from its own answer — before Delete
    removes it. The walk makes a project and removes it;
    that the project was also opened while it existed is what makes the pair a
    walk rather than two requests.
    """
    seed(conn)
    driver = journey.Journey(base_url(panel), PASSWORD)
    made = driver.click(named("Sign in"))
    assert made.ok
    made = driver.click(named("The projects"))
    assert made.ok and driver.vars["project"] == journey.SEEDED_PROJECT
    made = driver.click(named("New project"))
    assert made.ok and made.status == 201, made
    # The person picks the project New just made, from its own answer.
    opened = driver.request("GET", "/api/board",
                            query={"project": journey.JOURNEY_SLUG},
                            expect=journey.expects.has_keys("project", "groups",
                                                            "counts"))
    assert opened.ok and opened.path == \
        f"/api/board?project={journey.JOURNEY_SLUG}", opened
    # The board it opened is that project's own answer.
    assert opened.path == f"/api/board?project={journey.JOURNEY_SLUG}"
    removed = driver.click(named("Delete project"))
    assert removed.ok and removed.status == 200, removed


# --- 2. a failing click names its route and its field ---------------------------


def test_a_wrong_expect_fails_naming_the_route_and_the_field(panel, conn):
    """A step whose expect is wrong is a failed step with a sentence, not an
    exception — the whole point of a click-through a person can read."""
    seed(conn)
    broken = journey.Step("Open the board", "GET", "/api/board",
                          query={"project": "<project>"},
                          expect=journey.expects.has_keys("cards"))
    walk = (named("Sign in"), named("Is this session good?"),
            named("The projects"), named("Open the board"))

    report = journey.Journey(base_url(panel), PASSWORD).run(walk + (broken,))

    assert not report.ok
    assert report.failed == [report.steps[-1]]
    # The route, the status and the field, in that order, and no traceback.
    assert report.steps[-1].detail == (
        "GET /api/board?project=journeyproj → 200: body has no 'cards' key"
    ), report.steps[-1].detail
    assert "Traceback" not in report.render()


def test_a_broken_expect_names_its_own_step_rather_than_raising(panel, conn):
    """A step's own callable may be broken; the run says which, and does not
    raise it into the caller."""
    seed(conn)

    def wrong(data):
        raise ValueError("I expected a list")

    result = journey.Journey(base_url(panel), PASSWORD).run((
        named("Sign in"),
        journey.Step("The projects", "GET", "/api/projects", expect=wrong),
    ))

    assert not result.ok
    assert result.steps[1].detail == (
        "GET /api/projects → 200: the step's own expect raised ValueError:"
        " I expected a list"
    )


def test_a_missing_variable_fails_the_step_that_needs_it(panel, conn):
    """A hole with nothing to fill it is a failed step naming the hole, never a
    request for a path with ``<task>`` in it."""
    seed(conn)

    report = journey.Journey(base_url(panel), PASSWORD).run((
        named("Open a Task"),))

    assert not report.ok
    assert report.steps[0].status == 0
    assert report.steps[0].detail == (
        "GET /api/tasks/<task> → 0: no 'task' in vars — the step before it did "
        "not learn one"
    )


# --- 3. the three answers a person meets that are not 200 -----------------------


def test_a_404_a_401_and_a_500_each_fail_the_step_and_say_which(panel, conn):
    seed(conn)
    driver = journey.Journey(base_url(panel), PASSWORD)
    assert driver.run((named("Sign in"),)).ok

    missing = driver.request("GET", "/api/nothing-is-here")
    assert not missing.ok and missing.status == 404
    assert missing.detail == (
        'GET /api/nothing-is-here → 404: {"error": "not found"}')

    # No session: the router's own structural rule, not a route's.
    anonymous = journey.Journey(base_url(panel), PASSWORD)
    denied = anonymous.request("GET", "/api/whoami")
    assert not denied.ok and denied.status == 401
    assert denied.detail == (
        'GET /api/whoami → 401: {"error": "authentication required"}')

    # A handler that raises: the router answers 500 and the journey says so.
    broken = driver.request("GET", "/api/journey-boom")
    assert not broken.ok and broken.status == 500
    assert broken.detail == 'GET /api/journey-boom → 500: {"error": "internal error"}'

    # One refused request does not poison the ones after it.
    assert driver.request("GET", "/api/whoami").ok
    assert driver.request("GET", "/api/whoami").detail is None


def test_a_failed_run_keeps_walking_so_the_report_covers_the_rest(panel, conn):
    """A run is a value, not an exception: the steps after a failed one still
    happened, and the report says which of them failed."""
    ids = seed(conn)
    broken = journey.Step("Broken", "GET", "/api/whoami",
                          expect=journey.expects.has_keys("nope"))
    steps = (named("Sign in"), broken, named("The projects"))

    report = journey.Journey(base_url(panel), PASSWORD).run(steps)

    assert not report.ok
    assert [result.ok for result in report.steps] == [True, False, True]
    assert report.failed[0].name == "Broken"
    assert ids["project"]  # the seed was there, the walk went past the break


def test_a_refusal_names_the_state_the_task_is_in(panel, conn):
    """A 409 is a route's own answer — the journey reports what the panel said,
    so the human reads ``Task 3 is queued`` rather than a traceback."""
    ids = seed(conn)
    driver = journey.Journey(base_url(panel), PASSWORD)
    assert driver.run(journey.STEPS).ok
    # The run signed out, so the browser signs in again — then releases the Task
    # the walk already released, which is a 409.
    assert driver.run((named("Sign in"),)).ok
    again = driver.request("POST", f"/api/tasks/{ids['release']}/release")

    assert again.status == 409
    assert again.detail == (
        f"POST /api/tasks/{ids['release']}/release → 409: "
        f'{{"ok": false, "error": "Task {ids["release"]} is queued"}}'
    )


# --- 4. the shapes are the contract's, against this repository's real routes ---


def test_every_expect_holds_against_the_real_routes(panel, conn):
    """The expects are written from the *Panel views* contract, and a green run
    is that claim's proof: the repository's own routes answer every one of
    them. The steps that change state are run too — this is the human's own
    database, and the write half is what a deployment answers with."""
    seed(conn)

    report = journey.Journey(base_url(panel), PASSWORD).run(journey.STEPS)

    assert report.ok, report.render()
    assert len(report.steps) == len(journey.STEPS)


def test_the_expects_assert_what_the_contract_pins():
    """The shared checks, proven against the shape and against a wrong one, so a
    check that stopped asserting cannot pass quietly."""
    board = {"project": "p", "groups": {}, "counts": {}}
    assert journey.expects.has_keys("project", "groups", "counts")(board) is None
    problem = journey.expects.has_keys("project", "groups", "counts")(
        {"project": "p"})
    assert problem == "body has no 'groups', 'counts' keys"

    assert journey.expects.non_empty_list("projects")(
        {"projects": [{"slug": "p"}]}) is None
    assert journey.expects.non_empty_list("projects")({"projects": []}) == (
        "'projects' is empty — the journey has nothing to click")
    assert journey.expects.non_empty_list("projects")({}) == (
        "body has no 'projects' key")

    assert journey.expects.true("ok")({"ok": True}) is None
    assert journey.expects.true("ok")({"ok": False}) == "'ok' is False, not true"
    assert journey.expects.true("ok")([]) == "body is not an object ([])"

    assert journey.expects.text_contains("<html")("<html lang='en'>") is None
    assert journey.expects.text_contains("<html")("{}") == (
        "body does not contain '<html' ({})")
    assert journey.expects.text_contains("<html")(None) == "body is not text (null)"

    assert journey.expects.value_is("desired", "paused")({"desired": "paused"}) \
        is None
    assert journey.expects.value_is("desired", "paused")({"desired": "running"}) == (
        "'desired' is 'running', not 'paused'")
    assert journey.expects.value_is("desired", "paused")({}) == (
        "body has no 'desired' key")

    both = journey.expects.all_of(journey.expects.true("ok"),
                                  journey.expects.value_is("desired", "paused"))
    assert both({"ok": True, "desired": "paused"}) is None
    assert both({"ok": True, "desired": "running"}) == (
        "'desired' is 'running', not 'paused'")
    assert both({"desired": "paused"}) == "'ok' is None, not true"


def test_a_deliberately_wrong_expect_fails_against_a_real_route(panel, conn):
    """The other half of "the expects hold": an expect that does not hold fails
    the run against a route that really answered."""
    seed(conn)
    wrong = journey.Step("A wrong board", "GET", "/api/board",
                         query={"project": "<project>"},
                         expect=journey.expects.has_keys("cards", "lanes"))
    driver = journey.Journey(base_url(panel), PASSWORD)
    driver.run((named("Sign in"), named("The projects")))

    result = driver.click(wrong)

    assert not result.ok and result.status == 200
    assert result.detail == ("GET /api/board?project=journeyproj → 200: body has"
                             " no 'cards', 'lanes' keys")


def test_a_body_that_is_not_the_contract_shape_is_named_as_such(panel, conn):
    """A break is reported as
    ``POST /api/board → 405: {"error": "method not allowed"}`` — the route and
    what it said — and never as a traceback."""
    seed(conn)

    result = journey.Journey(base_url(panel), PASSWORD).request(
        "POST", "/api/board", body={"nope": True})

    assert not result.ok and result.status == 405
    assert result.detail == (
        'POST /api/board → 405: {"error": "method not allowed"}')


# --- 5. SURFACES: the Work group, in the sidebar's order -----------------------


def registered_views() -> dict:
    """Every view the frontend registers, with its group and its order, read
    from the frontend itself."""
    public = ROOT / "planner_panel" / "public"
    views = {}
    for path in sorted(public.glob("view-*.js")):
        text = path.read_text(encoding="utf-8")
        name, group = VIEW_NAME.search(text), VIEW_GROUP.search(text)
        order = VIEW_ORDER.search(text)
        if name and group and order:
            views[name.group(1)] = (group.group(1), int(order.group(1)))
    return views


def sidebar_order() -> list:
    """The views in the order the sidebar lists them: app.js's GROUPS, then
    each group's own ``order``."""
    app = (ROOT / "planner_panel" / "public" / "app.js").read_text(encoding="utf-8")
    groups = [name for name, _label in GROUPS.findall(app)]
    views = registered_views()
    return [name for group in groups
            for name, (_owner, _order) in
            sorted(views.items(), key=lambda item: item[1][1])
            if views[name][0] == group]


def test_surfaces_are_registered_views_in_the_sidebars_order():
    """Every surface the journey walks is a view the frontend registers, and it
    walks them in the order the sidebar lists them.

    With it comes the assertion
    that SURFACES is the *whole* set of registered views — a view no step
    reaches fails the gate there, not here.
    """
    views = registered_views()
    order = sidebar_order()

    assert journey.SURFACES, "SURFACES is empty"
    for name in journey.SURFACES:
        assert name in views, f"{name!r} is not a view the frontend registers"
    # The whole set, in the sidebar's order. A view added to
    # the frontend and never walked fails here, in the one place that says so.
    assert list(journey.SURFACES) == order
    # The Work group is filled in full.
    work = [n for n in order if views[n][0] == "work"]
    assert [n for n in journey.SURFACES if views[n][0] == "work"] == work


def test_every_step_clicks_a_route_the_router_really_registers():
    """One step per route, and the route is one the panel really serves: the
    registrations are read from ``planner_panel/routes/*.py``, with a hole
    matched the way the router matches it."""
    registered = registered_routes()

    for step in journey.STEPS:
        # A step's hole is a value, so the route's hole matches it.
        path = re.sub(r"<\w+>", "1", step.path)
        assert any(method == step.method and pattern.match(path)
                   for method, pattern in registered), \
            f"{step.name} clicks {step.method} {step.path}, which no route serves"


#: A router hole, matched the way ``app.Router._match`` matches it: an int is
#: digits, a rest is the rest, and a plain parameter is one segment.
HOLE = re.compile(r"<int:\w+>|<path:\w+>|<\w+>|\{\w+\}")


def _pattern(template: str):
    parts, last = [], 0
    for hole in HOLE.finditer(template):
        parts.append(re.escape(template[last:hole.start()]))
        parts.append(r"\d+" if hole.group(0).startswith("<int:") else
                     r".+" if hole.group(0).startswith("<path:") else r"[^/]+")
        last = hole.end()
    parts.append(re.escape(template[last:]))
    return re.compile("^" + "".join(parts) + "$")


def registered_routes() -> list:
    """Every ``router.add(...)`` the panel makes, as a compiled pattern: the
    session routes in ``auth.py``, the shell's in ``static.py`` and the rest in
    ``routes/``, read from the modules themselves.

    ``proxy.py``'s ``/tph/`` registration builds its pattern by concatenating
    a module constant with a literal (``TPH_PREFIX + "/<path:rest>"``), which
    the literal-string reader above cannot see, so it is named here from the
    module's own constants instead of guessed at.
    """
    found = []
    for module in sorted((ROOT / "planner_panel").rglob("*.py")):
        for method, template in re.findall(
                r'router\.add\("(\w+)",\s*f?"([^"]+)"',
                module.read_text(encoding="utf-8")):
            found.append((method, _pattern(template)))
    for method in panel_proxy.TPH_METHODS:
        found.append((method, _pattern(panel_proxy.TPH_PREFIX + "/<path:rest>")))
    return found


# --- 6. nothing outside the throwaway database moved ---------------------------


def test_nothing_outside_the_throwaway_database_changed(panel, conn):
    """The journey is the human's route under test, not an agent acting:
    no merge, no branch, no write outside this
    database — and no write outside the throwaway tree either, since
    the Settings group saves real files."""
    ids = seed(conn)
    before = {row[0]: row[1:] for row in conn.execute(
        "SELECT id, state, branch, pr_number FROM tasks ORDER BY id").fetchall()}
    conn.commit()
    repo_before = _repo_files()

    driver = journey.Journey(base_url(panel), PASSWORD)
    report = driver.run(journey.STEPS)

    assert report.ok, report.render()
    after = {row[0]: row[1:] for row in conn.execute(
        "SELECT id, state, branch, pr_number FROM tasks ORDER BY id").fetchall()}
    conn.commit()
    # No Task was merged or given a branch, and the only Task *added* is the
    # human's own docs Task: one Refresh, one parked Task.
    assert set(after) - set(before) == {driver.vars["docs_task"]}
    for task_id, (_state, branch, pr_number) in before.items():
        assert after[task_id][1:] == (branch, pr_number)
    # The Tasks the human acted on moved, and only those: the three, the
    # queued one that was revised back to parked, the plan's two, which one
    # approval and one release queued, the second plan's two, which one go
    # approved and queued, and the third plan's two, which the owner's end of
    # that plan cancelled.
    moved = {task_id for task_id, (_state, _b, _p) in before.items()
             if after[task_id][0] != _state}
    assert moved == {ids["release"], ids["failed"], ids["cancel"], ids["live"],
                     *ids["plan"], *ids["go_plan"], *ids["cancel_plan"]}
    assert [state_of(conn, task_id) for task_id in ids["plan"]] == ["queued"] * 2
    assert [state_of(conn, task_id) for task_id in ids["go_plan"]] == ["queued"] * 2
    assert [state_of(conn, task_id) for task_id in ids["cancel_plan"]] == [
        "cancelled"] * 2
    assert state_of(conn, ids["live"]) == "parked"
    # The new Task is parked, which is what a human's Task is.
    assert state_of(conn, driver.vars["docs_task"]) == "parked"
    # And the repository itself is byte for byte what it was: the profile save,
    # the provider save and the endpoint reset all landed in ``tmp_path``.
    assert _repo_files() == repo_before


def _repo_files() -> dict:
    """Every file under the three trees the Settings and Insight groups write
    through, with its bytes' hash — so "nothing outside the throwaway tree
    changed" is a fact about this repository, not an intention."""
    found = {}
    for name in ("profiles", "prompts", "config"):
        for path in sorted((ROOT / name).rglob("*")):
            if path.is_file():
                found[path.relative_to(ROOT).as_posix()] = hashlib.sha256(
                    path.read_bytes()).hexdigest()
    return found


def test_the_report_holds_no_credential(panel, conn):
    """A report is shown to a human and may be written to a file: a password,
    a session id or a cookie never appears in it. Signing out is what proves the
    session was held at all — the browser forgets the cookie the panel expires."""
    seed(conn)
    driver = journey.Journey(base_url(panel), PASSWORD)
    walk = tuple(step for step in journey.STEPS if step.name != "Sign out")
    report = driver.run(walk)

    assert report.ok, report.render()
    assert driver.session, "the run held no session"
    rendered = report.render()
    assert PASSWORD not in rendered
    assert "tomsquad_session" not in rendered
    assert driver.session not in rendered
    assert PASSWORD not in "\n".join(
        str(result.detail) for result in report.steps)

    # The last step of the walk is signing out, and it forgets the cookie.
    assert driver.click(named("Sign out")).ok
    assert driver.session is None
    assert not driver.request("GET", "/api/whoami").ok


def test_the_totals_never_count_a_skipped_step_as_one_that_ran(panel, conn):
    """A skipped step is not an ok step. A reader of these totals
    would otherwise have recorded 43 passes out of 21 clicks: the deployed pass
    skips every write, and a figure that counted those as ok claims work the run
    never did."""
    seed(conn)
    driver = journey.Journey(base_url(panel), PASSWORD)
    report = driver.run(tuple(step for step in journey.STEPS
                              if step.name != "Sign out"))

    assert report.ok, report.render()
    performed = [result for result in report.steps if result.status != 0]
    assert len(performed) < len(report.steps), "this case needs a skipped step"

    totals = report.render().rsplit("\n", 1)[-1]
    numbers = {label: int(count) for count, label
               in re.findall(r"(\d+) (ok|failed|skipped)", totals)}
    assert numbers["ok"] == len(performed), totals
    assert numbers["ok"] + numbers["skipped"] == len(report.steps), totals
    assert numbers["ok"] + numbers["failed"] == len(performed), totals


# --- 7. the deployed pass skips the write steps by name -----------------------


def test_the_deployed_walk_skips_every_write_step_and_names_it(panel, conn):
    """The pass against a running stack: the read half runs, and every step
    that would change the deployment's own state is skipped *and named*.

    This is the walk half of ``run_stack``, built here rather than called,
    because the Planning view's seams are the other half and they need a TPH to
    talk to — a panel in a thread has none, and ``tests/test_stack_journey.py``
    is where they are run.
    """
    ids = seed(conn)
    before = dict(conn.execute("SELECT id, state FROM tasks").fetchall())
    conn.commit()

    driver = journey.Journey(base_url(panel), PASSWORD)
    driver.permits_writes = False
    driver.asks_builder = True
    # A planning session is itself a write, so a read that depends on
    # one it skipped — reading its events, reading its stream — has nothing to
    # click either, exactly like a Task the board never showed.
    driver.may_have_nothing = True
    report = driver.run(journey.rows_optional(journey.STEPS))

    assert report.ok, report.render()
    performed = [r for r in report.steps if r.status != 0]
    skipped = [r for r in report.steps if r.status == 0]
    assert performed, "the stack pass performed nothing"
    # Two more names join the skipped set, neither a write itself —
    # reading a planning session's events and its stream, both skipped
    # because "Start a planning session" (the write that would have learned
    # `tph_session`) was.
    assert {result.name for result in skipped} == {
        step.name for step in journey.STEPS if step.writes} | {
        "The session's events", "The session streams",
        "The Tasks this session filed",
        # The read that finds the project New made, skipped
        # because New itself was — a deployment whose writes are skipped has no
        # such project to find.
        "The project that was made",
        # The bundle's own read, skipped for the same shape of reason —
        # a deployment has no bundle until the Planner files one.
        "Open a worker bundle",
        # The two deprecation writes, skipped because the bundle they
        # would deprecate is not here either.
        "Deprecate the worker profile",
        "Un-deprecate the worker profile",
        # The read of the deploy request the walk would have filed.
        "One deploy"}
    # Every write step really is the human's: the three Task actions and the
    # builder's control, the skills decisions, the docs Refresh, the profile
    # save, the two endpoint writes, the stocktake verdict, the human's own
    # proposal, the promotion of a replay candidate, the Planning view's own
    # two (start a session and send a message), the edit of a parked Task, New
    # project and Delete project, "Roll back", the bundle's approve and reject,
    # retire and un-retire a profile, deprecate and un-deprecate the profile an
    # approved bundle wrote, the human's note on a Task, a save of a project's
    # settings and the two decisions on a Settings Proposal, and the Deploy
    # view's three (ask the runner, the request, its withdrawal) — plus the
    # reads that had nothing to click because the write that would have
    # supplied their premise was skipped. Together that was 43, asking the
    # merge queue about a Task is a forty-fourth write, the approval of a
    # specification and the revision of a queued Task are two more, a
    # plan's one approval and one release are the forty-seventh and -eighth,
    # the unlink of a Blocking Relation is the forty-ninth, the stop of a
    # building Task is the fiftieth, the owner's go for a plan is the
    # fifty-first, the owner's end of a plan is the fifty-second, and the
    # owner's re-plan of a failed Task is the fifty-third.
    assert len(skipped) == 53
    nothing_to_click = {"The session's events", "The session streams",
                        "The Tasks this session filed"}
    # The read that finds New's project is skipped because New
    # itself was, and it says so with the reason its own premise gives. The
    # bundle read is the same shape: its premise is a bundle the queue has not
    # been given.
    premise_skipped = {"The project that was made", "Open a worker bundle",
                       "One deploy"}
    for result in skipped:
        assert result.ok, "a skipped step is not a failed step"
        if result.name in nothing_to_click:
            assert result.detail == journey.NO_ROWS + " — no 'tph_session' in vars"
        elif result.name in premise_skipped:
            assert "because the step before it was skipped" in result.detail
        else:
            assert result.detail == "skipped: the deployment's state is not this test's"
    assert "Pause the builder" in report.render()
    assert "Approve the proposal" in report.render()
    assert desired_of(conn, ids["project"]) is None
    assert dict(conn.execute("SELECT id, state FROM tasks").fetchall()) == before
    conn.commit()
    # The read half opens a project this deployment really
    # holds. New and Delete are writes, so a read half that waited on either of
    # them to teach it `project` would open the board on the slug Delete
    # answers with — a project it has just removed — unless this pass skipped
    # the board too. The list it does read is ordered by slug before any control
    # has made one, and the board is that project's. Which slug that is is the
    # panel's answer, not this file's to assume: the walk's own project sorts
    # against the seeded one by the database's collation.
    listed = [result for result in performed if result.name == "The projects"]
    assert listed, "the read half never read the list of projects"
    assert driver.vars["project"] != journey.JOURNEY_SLUG, (
        "the list named the project the walk makes and removes")
    board = [result for result in performed if result.name == "Open the board"]
    assert board and board[0].path == \
        f"/api/board?project={driver.vars['project']}", board


def test_a_step_the_builder_answers_is_skipped_and_named(panel, conn):
    """The route whose answer is the builder's — a probe — is a request
    the panel files and waits on. There is no builder in this tier, so the fast
    pass skips it and says so, rather than waiting for a reply that cannot come.

    The walk has no restart step: the
    Planner's endpoint is resolved before every request like a Worker's."""
    ids = seed(conn)
    driver = journey.Journey(base_url(panel), PASSWORD)

    report = driver.run(journey.STEPS)

    assert report.ok, report.render()
    skipped = [r for r in report.steps if r.status == 0]
    # The rollback control is the same shape of step: the panel files a
    # request the builder answers, so a pass with no builder names it skipped
    # rather than filing an order nobody takes.
    # The bundle steps are the other shape: their premise is a bundle this
    # throwaway queue has not been given, so they name that rather than a
    # builder.
    without_a_bundle = {"Open a worker bundle", "Approve the worker bundle",
                        "Reject the worker bundle",
                        "Deprecate the worker profile",
                        "Un-deprecate the worker profile",
                        # And a deploy's premise is a target only a host with
                        # a deploy runner publishes.
                        "Deploy", "One deploy", "Withdraw the deploy"}
    names = {r.name for r in skipped}
    assert names == {"Save the endpoint", "Roll back"} | without_a_bundle, \
        [(r.name, r.status, r.detail) for r in report.steps
         if r.name in {"Save the endpoint", "Roll back"} | without_a_bundle]
    for result in skipped:
        if result.name in without_a_bundle:
            assert "because the step before it was skipped" in result.detail
        else:
            assert result.detail == (
                "skipped: the builder answers this, and this pass has no builder")
    # The rest of the walk really happened, writes and all: this pass permits
    # them, which is the difference from the deployed pass.
    assert desired_of(conn, ids["project"]) == "paused"

    # The pass asks the builder only where there is one: the deployed pass
    # performs it, and the run_stack write rule is what skips it there.
    assert journey.Journey.asks_builder is False
    assert {"Save the endpoint", "Roll back"} == {
        step.name for step in journey.STEPS
        if (step.method, step.path) in journey.BUILDER_ANSWERS}
    # It is also the human's own write, so the deployed pass skips it under
    # the write rule as well as under this one.
    for step in journey.STEPS:
        if (step.method, step.path) in journey.BUILDER_ANSWERS:
            assert step.writes, f"{step.name} waits for a builder but writes nothing"


# --- 8. the surfaces that are not JSON -----------------------------------------


def test_proxy_step_asserts_a_page_rather_than_an_api_answer(panel, conn):
    """A click on a surface that answers with a page: the shell a person
    reaches before they have a session, judged the way a route is judged."""
    seed(conn)
    base = base_url(panel)
    driver = journey.Journey(base, PASSWORD)
    driver.run(journey.STEPS)
    assert driver.run((named("Sign in"),)).ok

    shell = journey.proxy_step("The shell", "/", session=driver.session,
                               base_url=base,
                               expect=journey.expects.text_contains("<html"))
    assert shell.ok, shell.detail
    assert shell.status == 200

    # A page step carries the session as the browser has it, so a seam that
    # needs one is refused without it and answers through with it.
    refused = journey.proxy_step("The Task view without a session",
                                 "/api/whoami", session=None, base_url=base,
                                 expect=journey.expects.text_contains("<html"))
    assert not refused.ok and refused.status == 401
    assert refused.detail == (
        'GET /api/whoami → 401: {"error": "authentication required"}')

    wrong = journey.proxy_step("The shell", "/", session=None, base_url=base,
                               expect=journey.expects.text_contains("nope"))
    assert not wrong.ok and wrong.detail.startswith(
        "GET / → 200: body does not contain 'nope' (")

    # A base_url the driver cannot open is a failed step, not an exception.
    unreachable = journey.proxy_step("Nowhere", "/", session=None,
                                    base_url="ftp://panel")
    assert not unreachable.ok and unreachable.status == 0
    assert unreachable.detail == (
        "GET / → 0: base_url must be http or https, not 'ftp://panel'")


def test_a_text_step_hands_its_expect_the_page(panel, conn):
    """``text=True`` is the debug blob's flag: the body comes back as
    text, so a text expect is what judges it."""
    seed(conn)

    result = journey.Journey(base_url(panel), PASSWORD).request(
        "GET", "/public/style.css", text=True,
        expect=journey.expects.text_contains("{"))

    assert result.ok and result.status == 200 and result.detail is None


# --- 9. the event, and the rule that it can never raise ------------------------


def test_one_event_per_run_and_never_one_per_step(panel, conn, events):
    """The journey is a component, so it is instrumented —
    one event per run, never one per step."""
    seed(conn)

    report = journey.Journey(base_url(panel), PASSWORD).run(journey.STEPS)

    assert report.ok, report.render()
    runs = [fields for component, kind, fields in events
            if component == "panel.journey" and kind == "journey.run"]
    assert len(runs) == 1
    assert runs[0]["steps"] == len(journey.STEPS)
    assert runs[0]["failed"] is None
    assert debuglog.COMPONENTS["panel.journey"]


def test_a_failed_run_reports_its_first_failure(panel, conn, events):
    seed(conn)
    broken = journey.Step("Broken", "GET", "/api/whoami",
                          expect=journey.expects.has_keys("nope"))

    report = journey.Journey(base_url(panel), PASSWORD).run((
        named("Sign in"), broken))

    assert not report.ok
    runs = [fields for component, kind, fields in events
            if component == "panel.journey" and kind == "journey.run"]
    assert len(runs) == 1
    assert runs[0]["failed"] == "Broken"
    assert runs[0]["steps"] == 2


def test_an_emit_failure_never_reaches_the_caller(panel, conn, monkeypatch):
    """Instrumentation never changes behaviour. A sink that
    raises for this component must not turn a green run red."""
    seed(conn)
    real = debuglog.emit

    def explode(component, kind, **fields):
        if component == "panel.journey":
            raise RuntimeError("the sink is broken")
        return real(component, kind, **fields)

    monkeypatch.setattr(debuglog, "emit", explode)
    report = journey.Journey(base_url(panel), PASSWORD).run(journey.STEPS)

    assert report.ok, report.render()


# --- 10. the rest of the sidebar, and the check that it is all of it -----------


def coverage_of(steps=journey.STEPS, panel=check_frontend_routes.PANEL):
    """The two sides of the completeness comparison, as sets of routes.

    Left: the routes the steps click, read the way the route checker's own
    ``calls`` decides that a path the frontend writes reaches a route the router
    serves — so a step's hole (``<task>``, ``<proposal>``) matches a route's
    parameter and a step's literal (``/release``) does not stand in for
    ``/<action>``. Right: the routes under ``/api/`` the frontend can reach,
    which is the checker's census minus its recorded gaps.

    Nothing here parses a path a second time: every read is the checker's function.
    """
    found = check_frontend_routes.census(panel)
    api = [route for route in found.routes
           if route.pattern.startswith("/api/")]
    clicked = {(route.method, route.pattern) for route in api for step in steps
               if check_frontend_routes.calls(
                   check_frontend_routes.segments_of(step.path), route,
                   found.routes)}
    reachable = {(route.method, route.pattern) for route in api
                 if not check_frontend_routes.is_gap(route)}
    return clicked, reachable


def test_the_steps_cover_every_route_the_frontend_calls():
    """The completeness case, as one assertion over two sets: a route the
    frontend can reach with no step is a click nobody makes, and a step for a
    route the frontend no longer calls is a click nothing renders."""
    clicked, reachable = coverage_of()

    assert clicked == reachable


def test_the_completeness_case_fails_in_both_directions(tmp_path):
    """The same comparison, with one step taken away and with one route added to
    a fixture frontend — so a case that cannot fail is not a case."""
    fewer = tuple(step for step in journey.STEPS
                  if step.path != "/api/cost")
    clicked, reachable = coverage_of(fewer)
    assert ("GET", "/api/cost") in reachable
    assert ("GET", "/api/cost") not in clicked
    assert clicked != reachable

    panel = tmp_path / "panel"
    (panel / "public").mkdir(parents=True)
    (panel / "public" / "view-extra.js").write_text(
        "const route = '/api/extra';\n", encoding="utf-8")
    (panel / "extra.py").write_text(
        'router.add("GET", "/api/extra", handler)\n', encoding="utf-8")
    clicked, reachable = coverage_of(panel=panel)
    assert reachable == {("GET", "/api/extra")}
    assert clicked == set()
    assert clicked != reachable


def test_every_surface_has_its_steps_and_they_come_in_surfaces_order():
    """One comment block per surface, one Step per route inside it, and the
    blocks in the order ``SURFACES`` names — so the module reads as the walk a
    person makes down the sidebar."""
    grouped = _surface_names()

    assert [name for name, steps in grouped.items() if steps] == [
        name for name in journey.SURFACES if grouped.get(name)]
    # Every surface has a Step of its own: the Planning view is the
    # panel's own chat over TPH, so none is empty.
    assert [name for name in journey.SURFACES if not grouped.get(name)] == []

    walked = [name for surface in journey.SURFACES
              for name in grouped.get(surface, ())]
    outside = [step.name for step in journey.STEPS
               if step.name not in set(walked)]
    # The session routes bracket the walk and belong to no view, exactly as the
    # module's own comment says.
    assert outside == ["Sign in", "Is this session good?", "Sign out"]
    assert walked == [step.name for step in journey.STEPS
                      if step.name in set(walked)]


def _surface_names() -> dict:
    """The step names under each surface, read off the module's own comment
    blocks.

    A **one-word** comment names the group the steps under it belong to — the
    surface's own name opens one, and a name that is no surface closes it — and
    a longer comment is prose about the group above, so it opens nothing.
    """
    source = (ROOT / "planner_panel" / "journey.py").read_text(encoding="utf-8")
    body = source.split("STEPS = (", 1)[1]
    grouped: dict = {}
    current = None
    for line in body.splitlines():
        stripped = line.strip()
        comment = re.fullmatch(r"#\s*([a-z][a-z-]*)", stripped)
        if comment:
            current = (comment.group(1)
                       if comment.group(1) in journey.SURFACES else None)
            if current is not None:
                grouped.setdefault(current, [])
            continue
        found = re.match(r'Step\("([^"]+)"', stripped)
        if found and current:
            grouped[current].append(found.group(1))
    return grouped


def test_a_view_the_frontend_registers_is_walked(panel, conn):
    """The other half of the same promise, said once: ``SURFACES`` is the whole
    set of views the sidebar lists, so a view nobody walks fails here."""
    views = registered_views()
    grouped = _surface_names()

    assert set(journey.SURFACES) == set(views)
    for surface, step in (("skills", "Approve the proposal"),
                          ("docs", "Refresh the stale unit"),
                          ("events", "The live events"),
                          ("debug", "Read a blob"),
                          ("profiles", "Save the profile"),
                          ("endpoints", "Save the provider")):
        assert step in grouped[surface], f"{step!r} is not grouped under {surface!r}"
        assert named(step).path, f"{step!r} is not a step at all"


def test_a_shape_the_contract_pins_and_the_route_omits_fails_naming_it(panel, conn):
    """The answer really
    carries the contract's keys, and a check for a key that is not there fails
    the run with a sentence naming the key — not a traceback."""
    seed(conn)
    driver = journey.Journey(base_url(panel), PASSWORD)
    driver.run((named("Sign in"), named("The projects")))

    real = driver.request("GET", "/api/docs/units",
                          query={"project": SLUG})
    assert real.ok and real.status == 200

    broken = journey.Step("The units", "GET", "/api/docs/units",
                          query={"project": "<project>"},
                          expect=journey.expects.has_keys(
                              "project", "enabled", "units", "cover"))
    result = driver.click(broken)

    assert not result.ok and result.status == 200
    assert result.detail == (
        f"GET /api/docs/units?project={SLUG} → 200: body has no 'cover' key")


def test_the_skill_decisions_really_changed_the_rows(panel, conn):
    """The seven human decisions, through the queue's own functions: the rows say
    what happened, and the pass did not write them."""
    ids = seed(conn)
    driver = journey.Journey(base_url(panel), PASSWORD)

    report = driver.run(journey.STEPS)

    assert report.ok, report.render()
    def row(sql, *args):
        found = conn.execute(sql, args).fetchone()
        conn.commit()
        return found

    # Approved: a new skill, version 1, still active — and the skill list step
    # is what named it, off the skills the list returned.
    approved = row("SELECT state FROM skill_proposals WHERE id = %s",
                   ids["proposal"])
    assert approved[0] == "approved"
    assert row("SELECT count(*) FROM skill_versions WHERE approved_by = 'panel'"
               )[0] == 2  # the seeded one and the one this pass approved
    assert driver.vars["approved_skill"] != ids["seed_skill"]

    # Rejected, retired, dismissed: each with the reason the human gave, and
    # each a row the route wrote through the function.
    assert row("SELECT state, reason FROM skill_proposals WHERE id = %s",
               ids["reject_proposal"]) == ("rejected", "not the lesson I wanted")
    retired = row("SELECT active, retired_reason FROM skills WHERE id = %s",
                 driver.vars["skill"])
    assert retired == (False, "it did not help")
    assert row("SELECT state, reason FROM skill_suggestions WHERE id = %s",
               ids["dismiss"]) == ("dismissed", "we solved it another way")

    # Reopened: the key the suggestions route returned is gone from the table.
    key = driver.vars["suppression_key"]
    assert key and row("SELECT count(*) FROM skill_suppressions WHERE key = %s",
                       key)[0] == 0

    # The human's own suggestion came from the Task, raised by the panel.
    assert row("SELECT kind, raised_by FROM skill_suggestions"
               " WHERE evidence->>'task' = %s", str(ids["release"])) == (
        "human", "panel")


def test_a_rejection_a_retirement_and_a_dismissal_all_need_a_reason(panel, conn):
    """The human says why, and a decision without a reason is refused
    with a sentence — read off the route, not off the journey's own expects."""
    ids = seed(conn)
    driver = journey.Journey(base_url(panel), PASSWORD)
    driver.run((named("Sign in"), named("The projects"), named("Open the board"),
                named("The suggestions"), named("The proposals"),
                named("The skills")))

    for method, path, body, what in (
            ("POST", f"/api/skills/proposals/{ids['reject_proposal']}/reject",
             {"reason": "  "}, "rejection"),
            ("POST", f"/api/skills/{driver.vars['skill']}/retire", {},
             "retirement"),
            ("POST", f"/api/skills/suggestions/{ids['dismiss']}/dismiss", {},
             "dismissal")):
        result = driver.request(method, path, body=body)
        assert result.status == 400, f"a {what} without a reason: {result.detail}"
        assert result.detail.endswith(
            f"→ 400: {json.dumps({'ok': False, 'error': 'a reason is required'})}")

    # Nothing was decided: the three rows are exactly as the seed left them.
    assert driver.vars["proposal"] == ids["proposal"]


def test_the_event_stream_carried_an_event_and_the_blob_came_back_as_text(panel, conn):
    """The two surfaces that answer with something other than a JSON body. The
    stream is read over the route the view uses — never a poll of a file — and
    the blob is text, which is what the Debug tab shows."""
    ids = seed(conn)
    driver = journey.Journey(base_url(panel), PASSWORD)
    driver.run((named("Sign in"), named("The projects"),
                named("The executions"), named("One execution's events")))

    stream = driver.click(named("The live events"))
    assert stream.ok, stream.detail
    assert stream.status == 200

    blob = driver.click(named("Read a blob"))
    assert blob.ok and blob.status == 200 and blob.detail is None
    assert driver.vars["blob"] == ids["blob"]

    # The checks themselves, so a step that stopped asserting cannot pass
    # quietly: an event is the stream's shape, and text is text.
    check = journey.expects.event_stream()
    assert check("") == "the stream carried no event"
    assert check(": ping\n\n") == "the stream carried no event"
    frame = f"id: 1\ndata: {json.dumps(_event())}\n\n"
    assert check(frame) is None
    assert check("id: 1\ndata: {\n\n").startswith("a data line is not JSON")
    assert check(frame.replace('"fields"', '"payload"')).startswith(
        "the first event has no 'fields'")
    assert journey.expects.is_text()("x") is None
    assert journey.expects.is_text()("") == "the body is empty"
    assert journey.expects.is_text()({"ok": True}).startswith("body is not text")


def _event() -> dict:
    """One event as the stream gives it — the ``events`` row's own columns, the
    project as a slug and the payload as ``fields``."""
    return {"id": 1, "ts": "2026-09-25T10:00:00+00:00", "component": "builder",
            "kind": "gate.failed", "project": SLUG, "task": 1, "epoch": 1,
            "attempt": None, "fields": {"gate": "paths"}}


def test_the_endpoint_writes_reuse_what_the_list_returned(panel, conn):
    """The Settings group's own rule: never invent a model id, a base URL or a
    key name. The provider saved is the row the list returned, field for field,
    and the profile save is the six fields its own read returned."""
    seed(conn)
    driver = journey.Journey(base_url(panel), PASSWORD)
    driver.run((named("Sign in"), named("The profiles"), named("Open a profile"),
                named("The endpoints")))

    # The provider saved is the list's own row with its two bookkeeping keys
    # dropped — the eight of ``PROVIDER_KEYS``, the optional ones, and nothing
    # else.
    provider = driver.vars["provider_fields"]
    assert set(provider) == {*endpoint_spec.PROVIDER_KEYS,
                             *endpoint_spec.OPTIONAL_PROVIDER_KEYS}
    assert provider == {key: value for key, value
                        in driver.vars["provider_row"].items()
                        if key not in ("name", "source")}

    written = TREE["root"] / "profiles" / "endpoints" / "providers.yaml"
    assert written.is_file()
    assert driver.vars["provider"] in written.read_text(encoding="utf-8")

    # The six fields came from the profile's own read, so the file on disk is
    # still the profile the list named — and the repository is untouched, which
    # the tree case says about every file of it.
    saved = driver.vars["profile_fields"]
    assert set(saved) == set(profile_spec.REQUIRED)
    assert (TREE["root"] / "profiles" / f"{saved['name']}.yaml").is_file()


def test_the_settings_writes_land_in_the_throwaway_tree(panel, conn):
    """The seed's one endpoint entry is real, the reset really removes it, and
    the route answered from the file rather than from the database.

    The repository's ``profiles/endpoints/`` is not assumed empty:
    Endpoint Settings are deployment files, so a configured deployment legitimately
    keeps its own there and never commits them. The snapshot proves the walk
    wrote only the throwaway tree and left every repository file as it was.
    """
    seed(conn)
    driver = journey.Journey(base_url(panel), PASSWORD)
    repository_endpoints = {
        path.name: path.read_bytes()
        for path in (ROOT / "profiles" / "endpoints").iterdir() if path.is_file()}

    report = driver.run(journey.STEPS)

    assert report.ok, report.render()
    settings = (TREE["root"] / "profiles" / "endpoints"
                / f"{driver.vars['endpoint_profile']}.yaml")
    assert not settings.exists()
    # The repository's Endpoint Settings are untouched, whatever the deployment
    # keeps there: the walk writes only the throwaway tree.
    assert {path.name: path.read_bytes()
            for path in (ROOT / "profiles" / "endpoints").iterdir()
            if path.is_file()} == repository_endpoints


# --- 11. the five served routes with no view ------------------------------------

#: What the human records against a skill in the stocktake, and the
#: note the verdict carries: a reason the human really writes, never a model's.
KEPT_VERDICT = "keep"
VERDICT_NOTE = "it earns its place"

#: The skill the human writes by hand in the panel: front matter and
#: body, a name nothing else holds and the one Stage type that audience allows.
HUMAN_PROPOSAL_NAME = "journey-human-draft"
HUMAN_PROPOSAL_BODY = (
    "---\n"
    f"name: {HUMAN_PROPOSAL_NAME}\n"
    "description: a lesson the human wrote down\n"
    "stages: [implementation]\n"
    "---\n"
    "Read the Failure Report before you change a path.\n")


def test_the_five_unrouted_routes_are_clicked_and_no_longer_gaps():
    """Every route the census once recorded as served-with-no-caller is a click
    the walk makes, and the census's gap list names none of them.

    The five are the stocktake and its verdict, the human proposal, and the
    replay and its promote; the census's ``NO_FRONTEND`` tuple is the one way
    such a route may pass, and it is empty: the census names no gap at all.
    """
    found = check_frontend_routes.census()

    # Every unmentioned route is one ``NO_FRONTEND`` names — none is a gap the
    # gate would fail — and every entry of that list is one of them.
    assert [route.pattern for route in found.gaps
            if not check_frontend_routes.is_gap(route)] == []
    assert check_frontend_routes.NO_FRONTEND == ()
    # One step per route, and the step's own path really reaches it, judged by
    # the checker's own ``calls`` rather than by a second comparison written here.
    for pattern, step in UNROUTED:
        route = next(route for route in found.routes
                     if (route.method, route.pattern) == pattern)
        assert check_frontend_routes.calls(
            check_frontend_routes.segments_of(named(step).path), route,
            found.routes), f"{step!r} does not reach {route.pattern}"


#: The five routes that were given a surface, and the click the journey makes for each.
UNROUTED = (
    (("GET", "/api/skills/stocktake"), "Take the stocktake"),
    (("POST", "/api/skills/<int:id>/verdict"), "Record the verdict"),
    (("POST", "/api/skills/proposals/human"), "File your own proposal"),
    (("GET", "/api/replay"), "The replay runs"),
    (("POST", "/api/replay/promote"), "Promote the candidate"),
)


def test_the_stocktake_the_verdict_the_proposal_and_the_promotion_really_happened(
        panel, conn):
    """The five surfaces are not merely rendered: the human's own functions
    really ran. A verdict writes one ``skill_stocktake`` row and changes no
    skill, the hand-written proposal waits ``pending``, and the promotion moved
    the active baseline to the candidate the panel's own thresholds admitted.
    """
    ids = seed(conn)
    driver = journey.Journey(base_url(panel), PASSWORD)

    report = driver.run(journey.STEPS)

    assert report.ok, report.render()
    # The stocktake taught the verdict which skill to record it against, so the
    # row below is about a skill the panel's own route listed.
    assert isinstance(driver.vars.get("stocktake_skill"), int)

    verdicts = conn.execute(
        "SELECT skill_id, verdict, note FROM skill_stocktake").fetchall()
    conn.commit()
    assert len(verdicts) == 1, verdicts
    assert (verdicts[0][1], verdicts[0][2]) == (KEPT_VERDICT, VERDICT_NOTE)
    # A verdict is evidence: it changes no skill's active flag.
    assert conn.execute("SELECT active FROM skills WHERE id = %s",
                        (verdicts[0][0],)).fetchone()[0] is True
    conn.commit()

    filed = conn.execute(
        "SELECT state, body FROM skill_proposals WHERE name = %s",
        (HUMAN_PROPOSAL_NAME,)).fetchone()
    conn.commit()
    assert filed is not None, "the human's proposal was not filed"
    assert filed[0] == "pending", filed[0]

    baseline = conn.execute(
        "SELECT sha256, actor FROM replay_baseline WHERE id = 1").fetchone()
    conn.commit()
    assert baseline[0] == ids["replay_candidate"], baseline
    assert baseline[1] == "panel"
    # The candidate was promoted, so the human's function really ran — and the
    # audit row is there with it.
    promoted = conn.execute(
        "SELECT count(*) FROM replay_promotions WHERE sha256 = %s",
        (ids["replay_candidate"],)).fetchone()[0]
    conn.commit()
    assert promoted == 1

