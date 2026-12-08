"""tests/test_projection.py — the Forgejo projection.

Issues are a projection of the queue, so a human can browse a board in Forgejo;
nothing reads them to decide anything, because a projection that is read becomes
a second authority. This module proves the projector is the only
writer of issues, that it is idempotent by a hash of what it last wrote and
restartable from the queue alone, and that no code path — here or anywhere under
``agentctl/`` or ``planner_panel/`` — reads an issue.

The Forgejo side is a fake **transport**: ``FakeForgejo`` is a real
``ForgejoClient`` whose ``request()`` is answered in memory, so
``ensure_labels``, ``create_issue`` and ``edit_issue`` are the client's own
methods and every request they build is recorded — which is how the test that
nothing GETs an issues path is read. The queue side is a fresh, migrated
throwaway database (``fresh_db``), seeded through the owner connection.
"""

from __future__ import annotations

import ast
import re
import sys
import threading
import time
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import debuglog, forgejo, projector  # noqa: E402
from _support import events  # noqa: E402,F401

REPO = Path(__file__).resolve().parent.parent

OWNER = "tsq-org"
REPO_NAME = "tsq-target"
OTHER_REPO = "tsq-other"

STAGES = [
    {"type": "test",
     "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer", "paths": ["app.py", "lib/"]}]},
    {"type": "report",
     "workers": [{"profile": "reporter", "paths": []}]},
]

PR_URL = "http://forgejo:3000/tsq-org/tsq-target/pulls/9"
FAILURE_REASON = "green: tests 3 < red 5"
NOTE = "This issue is a projection of the queue. Editing it changes nothing."


# ---------------------------------------------------------------------------
# The fake forge: a ForgejoClient whose transport is in memory
# ---------------------------------------------------------------------------


class FakeForgejo(forgejo.ForgejoClient):
    """A ``ForgejoClient`` whose ``request()`` never reaches the network.

    Every request is recorded as ``(method, path, body)``, so a test can assert
    what the projector asked the forge for — including that it never GETs an
    issues path. ``fail_tasks`` names the Tasks whose issue write answers 500,
    once, which is how the "a 500 on one Task" case is staged.
    """

    def __init__(self):
        super().__init__("http://forge.invalid", "test-token")
        self.requests: list[tuple[str, str, dict | None]] = []
        self.labels: dict[tuple[str, str], dict[str, int]] = {}
        self.issues: dict[tuple[str, str, int], dict] = {}
        self.fail_tasks: set[int] = set()
        self._next_label = 1
        self._next_issue = 1

    # -- the transport --------------------------------------------------------

    def request(self, method, path, body=None, *, basic=None):
        self.requests.append((method, path, body))
        return self._dispatch(method, path, body)

    def _dispatch(self, method, path, body):
        labels = re.fullmatch(r"/repos/([^/]+)/([^/]+)/labels(?:\?.*)?", path)
        if labels:
            owner, repo = labels.group(1), labels.group(2)
            if method == "GET":
                store = self.labels.get((owner, repo), {})
                return [{"id": number, "name": name, "color": "#cccccc"}
                        for name, number in sorted(store.items(), key=lambda item: item[1])]
            if method == "POST":
                store = self.labels.setdefault((owner, repo), {})
                if body["name"] in store:
                    raise forgejo.ApiError(f"{method} {path} -> HTTP 422: label exists")
                store[body["name"]] = self._next_label
                self._next_label += 1
                return {"id": store[body["name"]], "name": body["name"]}
        created = re.fullmatch(r"/repos/([^/]+)/([^/]+)/issues", path)
        if created and method == "POST":
            owner, repo = created.group(1), created.group(2)
            self._maybe_fail(body["title"], method, path)
            number = self._next_issue
            self._next_issue += 1
            issue = {"number": number, "title": body["title"], "body": body["body"],
                     "labels": list(body.get("labels") or []), "state": "open"}
            self.issues[(owner, repo, number)] = issue
            return issue
        edited = re.fullmatch(r"/repos/([^/]+)/([^/]+)/issues/(\d+)", path)
        if edited and method == "PATCH":
            owner, repo = edited.group(1), edited.group(2)
            self._maybe_fail(body["title"], method, path)
            issue = self.issues[(owner, repo, int(edited.group(3)))]
            # As the forge itself: its `EditIssueOption` has no `labels` field,
            # so one sent here is dropped without an error and the issue keeps
            # the labels it had.
            issue.update({"title": body["title"], "body": body["body"],
                          "state": body.get("state", issue["state"])})
            return issue
        relabelled = re.fullmatch(r"/repos/([^/]+)/([^/]+)/issues/(\d+)/labels", path)
        if relabelled and method == "PUT":
            owner, repo = relabelled.group(1), relabelled.group(2)
            issue = self.issues[(owner, repo, int(relabelled.group(3)))]
            self._maybe_fail(issue["title"], method, path)
            issue["labels"] = list(body["labels"])  # replaced, never added to
            return [{"id": number} for number in issue["labels"]]
        raise AssertionError(f"the projector made an unexpected request: {method} {path}")

    def _maybe_fail(self, title, method, path):
        """The one Task whose write answers 500, once — the next pass retries."""
        match = re.match(r"Task (\d+) — ", title)
        if match is None:
            return
        task = int(match.group(1))
        if task in self.fail_tasks:
            self.fail_tasks.discard(task)
            raise forgejo.ApiError(f"{method} {path} -> HTTP 500: the forge is unwell")

    # -- what the test reads --------------------------------------------------

    def issues_in(self, owner, repo) -> list[dict]:
        return [issue for (o, r, _n), issue in sorted(self.issues.items())
                if (o, r) == (owner, repo)]

    def label_names(self, owner, repo, issue) -> list[str]:
        store = self.labels.get((owner, repo), {})
        by_id = {number: name for name, number in store.items()}
        return [by_id[number] for number in issue["labels"]]

    def issue_writes(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _body in self.requests
                if "/issues" in path]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def forge():
    return FakeForgejo()


@pytest.fixture
def connect(fresh_db):
    """One connection per pass, from the throwaway database. The projector
    opens and closes it, exactly as the builder's projector thread will."""
    return lambda: psycopg.connect(fresh_db)


# ---------------------------------------------------------------------------
# Seeding the queue
# ---------------------------------------------------------------------------


def seed_project(conn, slug="tsq", owner=OWNER, repo=REPO_NAME) -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch)"
        " VALUES (%s, %s, %s, 'main') RETURNING id",
        (slug, owner, repo),
    ).fetchone()[0]
    conn.commit()
    return project_id


def seed_task(conn, project_id, *, title, state="queued", priority=0,
              pr_url=None, failure_reason=None) -> int:
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, state, priority,"
        " pr_url, failure_reason, created_by)"
        " VALUES (%s, %s, 'true', %s, %s, %s, %s, 'planner') RETURNING id",
        (project_id, title, state, priority, pr_url, failure_reason),
    ).fetchone()[0]
    conn.commit()
    return task_id


def seed_stages(conn, task_id, stages=STAGES) -> None:
    for ordinal, stage in enumerate(stages, 1):
        stage_id = conn.execute(
            "INSERT INTO task_stages (task_id, ordinal, type) VALUES (%s, %s, %s)"
            " RETURNING id",
            (task_id, ordinal, stage["type"]),
        ).fetchone()[0]
        for worker_ordinal, worker in enumerate(stage["workers"], 1):
            conn.execute(
                "INSERT INTO task_workers (stage_id, ordinal, profile, paths)"
                " VALUES (%s, %s, %s, %s)",
                (stage_id, worker_ordinal, worker["profile"], worker["paths"]),
            )
    conn.commit()


def seed_dependency(conn, blocker_id, blocked_id) -> None:
    conn.execute("INSERT INTO task_dependencies (blocker_id, blocked_id) VALUES (%s, %s)",
                 (blocker_id, blocked_id))
    conn.commit()


def set_state(conn, task_id, state) -> None:
    conn.execute("UPDATE tasks SET state = %s WHERE id = %s", (state, task_id))
    conn.commit()


def projection_rows(conn) -> dict[int, tuple[int, str]]:
    rows = conn.execute(
        "SELECT task_id, issue_number, last_written_hash FROM projection_state"
    ).fetchall()
    return {row[0]: (row[1], row[2]) for row in rows}


def _one_task(conn, *, title="Add a function", state="queued", slug="tsq",
              repo=REPO_NAME, **fields) -> tuple[int, int]:
    """One project, one Task with STAGES; (project_id, task_id)."""
    project_id = seed_project(conn, slug=slug, repo=repo)
    task_id = seed_task(conn, project_id, title=title, state=state, **fields)
    seed_stages(conn, task_id)
    return project_id, task_id


# ---------------------------------------------------------------------------
# The first pass: one issue per Task, with its one state label
# ---------------------------------------------------------------------------


def test_the_first_pass_creates_one_issue_per_task_in_its_own_project(conn, connect, forge):
    """Every project's every Task gets exactly one issue, in that project's
    repository, titled for the Task and labelled with its one state."""
    first = seed_project(conn, slug="tsq", repo=REPO_NAME)
    second = seed_project(conn, slug="other", repo=OTHER_REPO)
    one = seed_task(conn, first, title="Add a function", state="queued")
    two = seed_task(conn, first, title="Fix the parser", state="building")
    three = seed_task(conn, second, title="Ship the docs", state="parked")

    assert projector.Projector(connect, forge).run_once() == 3

    assert len(forge.issues_in(OWNER, REPO_NAME)) == 2
    assert len(forge.issues_in(OWNER, OTHER_REPO)) == 1
    rows = projection_rows(conn)
    assert set(rows) == {one, two, three}

    for task_id, title, state in ((one, "Add a function", "queued"),
                                  (two, "Fix the parser", "building"),
                                  (three, "Ship the docs", "parked")):
        repo = REPO_NAME if task_id != three else OTHER_REPO
        number, _digest = rows[task_id]
        issue = forge.issues[(OWNER, repo, number)]
        assert issue["title"] == f"Task {task_id} — {title}"
        assert issue["state"] == "open"
        # exactly one label, and it is the Task's state
        assert len(issue["labels"]) == 1
        assert forge.label_names(OWNER, repo, issue) == [f"state/{state}"]


def test_the_body_carries_the_queue_facts_and_the_projection_note(conn, connect, forge):
    """The body is the queue's own facts: state, priority, every Stage with its
    Workers' profiles and paths, the blockers with their states, the pull
    request URL, the failure reason, and the line that says what this is."""
    project_id = seed_project(conn)
    blocker = seed_task(conn, project_id, title="Land the schema", state="done")
    task_id = seed_task(conn, project_id, title="Add a function", state="failed",
                        priority=7, pr_url=PR_URL, failure_reason=FAILURE_REASON)
    seed_stages(conn, task_id)
    seed_dependency(conn, blocker, task_id)

    assert projector.Projector(connect, forge).run_once() == 2

    number, _digest = projection_rows(conn)[task_id]
    body = forge.issues[(OWNER, REPO_NAME, number)]["body"]
    assert "State: failed" in body
    assert "Priority: 7" in body
    for stage_type in ("test", "implementation", "report"):
        assert stage_type in body
    assert "testwriter" in body and "tests/" in body
    assert "implementer" in body and "app.py" in body and "lib/" in body
    assert "reporter" in body
    assert f"- Task {blocker} — Land the schema (done)" in body
    assert f"Pull request: {PR_URL}" in body
    assert f"Failure reason: {FAILURE_REASON}" in body
    assert body.endswith(NOTE + "\n")


def test_a_task_with_nothing_to_report_says_so(conn, connect, forge):
    """No blockers, no pull request, no failure: the body names no absent fact
    as if it were one."""
    _, task_id = _one_task(conn, title="Add a function", state="queued")

    projector.Projector(connect, forge).run_once()

    number, _digest = projection_rows(conn)[task_id]
    body = forge.issues[(OWNER, REPO_NAME, number)]["body"]
    assert "- Task " not in body
    assert "Pull request: —" in body
    assert "Failure reason: —" in body


def test_the_recorded_hash_is_the_hash_of_the_desired_issue(conn, connect, forge):
    """``projection_state.last_written_hash`` is the sha256 of the issue the
    queue wants (the idempotence key)."""
    _, task_id = _one_task(conn, title="Add a function", state="queued")

    projector.Projector(connect, forge).run_once()

    _number, digest = projection_rows(conn)[task_id]
    assert len(digest) == 64
    assert digest == projector.issue_hash(projector.desired_issue({
        "id": task_id, "title": "Add a function", "state": "queued", "priority": 0,
        "pr_url": None, "failure_reason": None,
        "stages": [{"type": "test", "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
                   {"type": "implementation",
                    "workers": [{"profile": "implementer", "paths": ["app.py", "lib/"]}]},
                   {"type": "report", "workers": [{"profile": "reporter", "paths": []}]}],
        "blockers": [],
    }))
    # and the key moves when the queue's facts move
    other = projector.desired_issue({
        "id": task_id, "title": "Add a function", "state": "done", "priority": 0,
        "pr_url": None, "failure_reason": None, "stages": [], "blockers": [],
    })
    assert projector.issue_hash(other) != digest


# ---------------------------------------------------------------------------
# Idempotence, edits, and the terminal states
# ---------------------------------------------------------------------------


def test_a_second_pass_with_unchanged_queue_writes_nothing(conn, connect, forge):
    """The same queue projects to the same hash: no create, no edit, no row
    write — the projector is idempotent."""
    project_id = seed_project(conn)
    first = seed_task(conn, project_id, title="Add a function", state="queued")
    seed_stages(conn, first)
    second = seed_task(conn, project_id, title="Fix the parser", state="reviewing")
    seed_stages(conn, second)
    speaker = projector.Projector(connect, forge)

    assert speaker.run_once() == 2
    before = projection_rows(conn)
    issues = dict(forge.issues)
    writes = forge.issue_writes()

    assert speaker.run_once() == 0
    assert projection_rows(conn) == before
    assert forge.issues == issues
    assert forge.issue_writes() == writes
    assert second in before


def test_a_state_change_edits_exactly_that_task_s_issue(conn, connect, forge):
    """One Task moves; only its issue is edited, its state label changes, and
    the other Task's issue is not touched."""
    project_id = seed_project(conn)
    moved = seed_task(conn, project_id, title="Add a function", state="building")
    seed_stages(conn, moved)
    still = seed_task(conn, project_id, title="Fix the parser", state="queued")
    seed_stages(conn, still)
    speaker = projector.Projector(connect, forge)
    assert speaker.run_once() == 2
    moved_number = projection_rows(conn)[moved][0]
    still_number = projection_rows(conn)[still][0]
    untouched = dict(forge.issues[(OWNER, REPO_NAME, still_number)])

    set_state(conn, moved, "reviewing")
    assert speaker.run_once() == 1

    assert forge.issue_writes()[-2:] == [
        ("PATCH", f"/repos/{OWNER}/{REPO_NAME}/issues/{moved_number}"),
        ("PUT", f"/repos/{OWNER}/{REPO_NAME}/issues/{moved_number}/labels")]
    issue = forge.issues[(OWNER, REPO_NAME, moved_number)]
    assert "State: reviewing" in issue["body"]
    assert forge.label_names(OWNER, REPO_NAME, issue) == ["state/reviewing"]
    assert forge.issues[(OWNER, REPO_NAME, still_number)] == untouched
    assert projection_rows(conn)[moved][0] == moved_number  # the same issue, edited


def test_an_edit_sets_the_label_through_the_issue_s_labels_route(conn, connect, forge):
    """The forge's issue edit takes no labels — it drops the field without an
    error — so an edit is two requests: the PATCH without `labels`, and the PUT
    that replaces the issue's labels with the one the queue wants."""
    _project_id, task_id = _one_task(conn, title="Add a function", state="parked")
    speaker = projector.Projector(connect, forge)
    speaker.run_once()
    number = projection_rows(conn)[task_id][0]
    forge.requests.clear()

    set_state(conn, task_id, "queued")
    assert speaker.run_once() == 1

    queued = forge.labels[(OWNER, REPO_NAME)]["state/queued"]
    writes = [(method, path, body) for method, path, body in forge.requests
              if "/issues" in path]
    assert [(method, path) for method, path, _body in writes] == [
        ("PATCH", f"/repos/{OWNER}/{REPO_NAME}/issues/{number}"),
        ("PUT", f"/repos/{OWNER}/{REPO_NAME}/issues/{number}/labels")]
    assert "labels" not in writes[0][2], "the issue edit has no labels field"
    assert writes[1][2] == {"labels": [queued]}
    issue = forge.issues[(OWNER, REPO_NAME, number)]
    assert forge.label_names(OWNER, REPO_NAME, issue) == ["state/queued"]


@pytest.mark.parametrize("states", [
    ("parked", "queued", "claimed", "building", "reviewing", "done"),
    ("parked", "queued", "claimed", "building", "failed", "cancelled"),
])
def test_the_issue_carries_exactly_one_label_through_a_task_s_life(conn, connect,
                                                                    forge, states):
    _project_id, task_id = _one_task(conn, title="Add a function", state=states[0])
    speaker = projector.Projector(connect, forge)
    speaker.run_once()
    number = projection_rows(conn)[task_id][0]

    for state in states[1:]:
        set_state(conn, task_id, state)
        speaker.run_once()
        issue = forge.issues[(OWNER, REPO_NAME, number)]
        assert forge.label_names(OWNER, REPO_NAME, issue) == [f"state/{state}"]


def test_an_issue_written_before_the_labels_route_is_written_again(conn, connect, forge):
    """The issues an earlier writer left behind carry the label they were
    created with, under a hash that says they are right. The hash names the
    writer's version, so the next pass rewrites each of them once."""
    import hashlib
    import json

    _project_id, task_id = _one_task(conn, title="Add a function", state="building")
    speaker = projector.Projector(connect, forge)
    speaker.run_once()
    number = projection_rows(conn)[task_id][0]
    # What that writer left for a Task now reviewing: the label of the create,
    # and the hash of the desired issue as it computed it.
    set_state(conn, task_id, "reviewing")
    with connect() as reader:  # closed again: an open one blocks the drop
        desired = projector.desired_issue(projector._tasks(reader, _project_id)[0])
    earlier = hashlib.sha256(json.dumps(
        desired, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    conn.execute("UPDATE projection_state SET last_written_hash = %s WHERE task_id = %s",
                 (earlier, task_id))
    conn.commit()
    issue = forge.issues[(OWNER, REPO_NAME, number)]
    assert forge.label_names(OWNER, REPO_NAME, issue) == ["state/building"]

    assert speaker.run_once() == 1

    assert forge.label_names(OWNER, REPO_NAME, issue) == ["state/reviewing"]
    assert projection_rows(conn)[task_id][1] == projector.issue_hash(desired)
    assert speaker.run_once() == 0  # and only once


@pytest.mark.parametrize("state", ["done", "cancelled"])
def test_a_terminal_task_s_issue_is_closed(conn, connect, forge, state):
    """``done`` and ``cancelled`` are the closed states; a Task that reaches one
    has its issue closed on that pass."""
    _project_id, task_id = _one_task(conn, title="Add a function", state="reviewing")
    speaker = projector.Projector(connect, forge)
    speaker.run_once()
    number = projection_rows(conn)[task_id][0]
    assert forge.issues[(OWNER, REPO_NAME, number)]["state"] == "open"

    set_state(conn, task_id, state)
    assert speaker.run_once() == 1

    assert forge.issues[(OWNER, REPO_NAME, number)]["state"] == "closed"
    assert forge.label_names(OWNER, REPO_NAME, forge.issues[(OWNER, REPO_NAME, number)]) == \
        [f"state/{state}"]


def test_a_task_already_terminal_is_created_closed(conn, connect, forge):
    """A pass that projects a Task with no row is still the desired issue — a
    Task already ``done`` gets a closed issue, never an open one left behind."""
    _project_id, task_id = _one_task(conn, title="Add a function", state="done")

    assert projector.Projector(connect, forge).run_once() == 1

    number = projection_rows(conn)[task_id][0]
    assert forge.issues[(OWNER, REPO_NAME, number)]["state"] == "closed"


# ---------------------------------------------------------------------------
# Restartability, and one Task's failure
# ---------------------------------------------------------------------------


def test_deleting_the_projection_rows_makes_the_next_pass_write_again(conn, connect, forge):
    """Restartable from the queue alone: with its rows gone the projector writes
    again and restores them — it never reads an issue to find what it wrote."""
    _project_id, task_id = _one_task(conn, title="Add a function", state="queued")
    speaker = projector.Projector(connect, forge)
    assert speaker.run_once() == 1
    first_number = projection_rows(conn)[task_id][0]

    conn.execute("DELETE FROM projection_state")
    conn.commit()
    assert projection_rows(conn) == {}

    assert speaker.run_once() == 1

    second_number = projection_rows(conn)[task_id][0]
    assert second_number != first_number
    assert len(forge.issues_in(OWNER, REPO_NAME)) == 2


def test_a_500_on_one_task_leaves_the_others_written_and_is_retried(conn, connect, forge, events):
    """A forge error on one Task emits ``projector.error``, writes no row for it
    and moves on; the next pass retries it and succeeds."""
    project_id = seed_project(conn)
    first = seed_task(conn, project_id, title="Add a function", state="queued")
    broken = seed_task(conn, project_id, title="Fix the parser", state="queued")
    third = seed_task(conn, project_id, title="Ship the docs", state="queued")
    speaker = projector.Projector(connect, forge)
    forge.fail_tasks = {broken}

    assert speaker.run_once() == 2

    rows = projection_rows(conn)
    assert set(rows) == {first, third}
    assert broken not in rows
    assert len(forge.issues_in(OWNER, REPO_NAME)) == 2
    errors = [fields for component, kind, fields in events
              if component == "projector" and kind == "projector.error"]
    assert [fields["task"] for fields in errors] == [broken]

    assert speaker.run_once() == 1

    assert set(projection_rows(conn)) == {first, broken, third}
    assert len(forge.issues_in(OWNER, REPO_NAME)) == 3


def test_losing_the_whole_forge_defers_every_task_without_a_row(conn, connect, forge, events):
    """The labels are read before any Task is written: a forge that refuses the
    label listing defers the project's Tasks, and the rows stay absent."""
    _project_id, task_id = _one_task(conn, title="Add a function", state="queued")

    class Broken(FakeForgejo):
        def _dispatch(self, method, path, body):
            self.fail_tasks.clear()
            raise forgejo.ApiError(f"{method} {path} -> HTTP 503: the forge is down")

    broken = Broken()
    assert projector.Projector(connect, broken).run_once() == 0

    assert projection_rows(conn) == {}
    assert broken.issues == {}
    errors = [fields for component, kind, fields in events
              if component == "projector" and kind == "projector.error"]
    assert [fields["task"] for fields in errors] == [task_id]


# ---------------------------------------------------------------------------
# The component's own events, and its loop
# ---------------------------------------------------------------------------


def test_the_writes_and_the_pass_are_emitted(conn, connect, forge, events):
    """The projector emits created, updated and pass — with the
    Task, the issue and the pass's writes and duration."""
    _project_id, task_id = _one_task(conn, title="Add a function", state="building")
    speaker = projector.Projector(connect, forge)
    speaker.run_once()

    set_state(conn, task_id, "reviewing")
    speaker.run_once()

    created = [fields for component, kind, fields in events
               if component == "projector" and kind == "projector.created"]
    updated = [fields for component, kind, fields in events
               if component == "projector" and kind == "projector.updated"]
    passes = [fields for component, kind, fields in events
              if component == "projector" and kind == "projector.pass"]
    assert [fields["task"] for fields in created] == [task_id]
    assert created[0]["issue"] == updated[0]["issue"] == projection_rows(conn)[task_id][0]
    assert [fields["task"] for fields in updated] == [task_id]
    assert [fields["writes"] for fields in passes] == [1, 1]
    assert all(isinstance(fields["duration_ms"], int) for fields in passes)


def test_run_passes_on_the_interval_until_stopped(monkeypatch):
    """``run(stop)`` is the thread's body: a pass, a wait, and it returns when
    the stop is set — every 10 s in the builder."""
    assert projector.INTERVAL_S == 10.0
    monkeypatch.setattr(projector, "INTERVAL_S", 0.01)
    passes = []
    speaker = projector.Projector(lambda: None, None)
    monkeypatch.setattr(speaker, "run_once", lambda: (passes.append(1), 0)[1])

    stop = threading.Event()
    thread = threading.Thread(target=speaker.run, args=(stop,))
    thread.start()
    deadline = time.monotonic() + 5.0
    while len(passes) < 2 and time.monotonic() < deadline:
        time.sleep(0.005)
    stop.set()
    thread.join(timeout=5.0)

    assert len(passes) >= 2, "run() never repeated a pass"
    assert not thread.is_alive(), "run() did not return when the stop was set"


# ---------------------------------------------------------------------------
# Static: no code path reads an issue, and the projector is the one writer
# ---------------------------------------------------------------------------

SCAN_ROOTS = ("agentctl", "planner_panel")

# Modules other than the projector that are still allowed to write issues,
# mapped to the reason. The one module it once exempted is gone, so it is
# empty: the projector is the only writer. Do not add to it.
LEGACY_WRITERS: dict[str, str] = {}


def _module_paths() -> list[Path]:
    found: list[Path] = []
    for area in SCAN_ROOTS:
        base = REPO / area
        if base.is_dir():
            found += [path for path in sorted(base.rglob("*.py"))
                      if "__pycache__" not in path.parts]
    return found


def _relative(path: Path) -> str:
    return path.relative_to(REPO).as_posix()


def _text(node) -> str | None:
    """A call argument's own text: a literal, or an f-string's literal parts."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(part.value for part in node.values
                       if isinstance(part, ast.Constant) and isinstance(part.value, str))
    return None


_HTTP_METHODS = {"get": "GET", "_get_bytes": "GET", "post": "POST", "patch": "PATCH",
                 "put": "PUT", "delete": "DELETE"}


def _request_of(node: ast.Call) -> tuple[str | None, str | None]:
    """(HTTP method, path) for one call, when both are written down."""
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else (
        func.id if isinstance(func, ast.Name) else None)
    if name in _HTTP_METHODS:
        return _HTTP_METHODS[name], (_text(node.args[0]) if node.args else None)
    if name == "request":
        keywords = {kw.arg: kw.value for kw in node.keywords}
        method = _text(node.args[0]) if node.args else None
        path = _text(node.args[1]) if len(node.args) > 1 else (
            _text(keywords["path"]) if "path" in keywords else None)
        return method, path
    return None, None


def _issue_write_calls(path: Path) -> set[str]:
    """The issue-writing methods this module calls."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    called: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else (
            func.id if isinstance(func, ast.Name) else None)
        if name in ("create_issue", "edit_issue"):
            called.add(name)
    return called


def test_forgejo_never_requests_an_issues_path_with_get():
    """The AST check of the client's own request calls: it builds issue writes
    (POST, PATCH, and the PUT that replaces an issue's labels) and no issue
    read, ever."""
    source = (REPO / "agentctl" / "forgejo.py").read_text(encoding="utf-8")
    tree = ast.parse(source, filename="agentctl/forgejo.py")
    reads = []
    issue_paths = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        method, path = _request_of(node)
        if path is None or "/issues" not in path:
            continue
        issue_paths.append((method, path))
        if method == "GET":
            reads.append(path)
    assert reads == [], f"forgejo.py GETs an issues path: {reads}"
    assert issue_paths, "the check found no issues path at all — it would pass vacuously"
    assert {method for method, _path in issue_paths} == {"POST", "PATCH", "PUT"}


def test_no_other_module_names_an_issues_path():
    """The text scan outside the client: a module that names an issues path is
    a module that could read one."""
    offenders = [_relative(path) for path in _module_paths()
                 if path.name != "forgejo.py" and "/issues" in path.read_text(encoding="utf-8")]
    assert offenders == []


def test_the_projector_is_the_only_module_that_writes_issues():
    """One writer: ``create_issue`` and ``edit_issue``
    are called by the projector alone — the client defines them and no other
    module calls them."""
    offenders = {_relative(path) for path in _module_paths() if _issue_write_calls(path)}
    assert offenders - set(LEGACY_WRITERS) == {"agentctl/projector.py"}


def test_the_legacy_writer_exemption_is_not_stale():
    """An exemption whose file is gone is finished work; one whose file is
    still here must still be a writer, or it is a stale exemption."""
    for path, reason in LEGACY_WRITERS.items():
        if not (REPO / path).exists():
            continue
        assert _issue_write_calls(REPO / path), (
            f"{path} no longer writes issues; drop it from LEGACY_WRITERS ({reason})")


def test_the_write_scan_finds_a_second_writer(tmp_path):
    """The scan is not vacuous: a module that calls create_issue is one."""
    decoy = tmp_path / "decoy.py"
    decoy.write_text("def go(client):\n    return client.create_issue('t', 'b')\n",
                     encoding="utf-8")
    assert _issue_write_calls(decoy) == {"create_issue"}


def test_the_projector_never_reads_an_issue(conn, connect, forge):
    """Every pass, edit and restart the fake served: the requests it recorded
    hold no GET on any path containing ``/issues`` — the only reads are the
    repository's labels."""
    _project_id, task_id = _one_task(conn, title="Add a function", state="building")
    speaker = projector.Projector(connect, forge)
    speaker.run_once()
    set_state(conn, task_id, "reviewing")
    set_state(conn, task_id, "done")
    speaker.run_once()
    conn.execute("DELETE FROM projection_state")
    conn.commit()
    speaker.run_once()

    issue_reads = [(method, path) for method, path, _body in forge.requests
                   if method == "GET" and "/issues" in path]
    assert issue_reads == []
    assert forge.issue_writes(), "no issue was written — the assertion is vacuous"
    gets = {path for method, path, _body in forge.requests if method == "GET"}
    assert all("/labels" in path for path in gets), f"an unexpected read: {gets}"
