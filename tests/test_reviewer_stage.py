"""tests/test_reviewer_stage.py — the independent reviewer.

A code Task's **report** Stage may hold, before the single Reporter, one Worker
whose profile is ``reviewer``: it starts from a fresh context, reads the
Scheduler's own facts and the Task's diff, changes no tracked file, and writes
its findings to ``.tomsquad/note.md``. The Scheduler places that note in the
pull request body under *Independent review — untrusted model text*, below the
Findings and above the Reporter's note. Nothing it says gates anything: a
reviewer that fails leaves the section saying so — ``Independent review: failed
(<reason>)`` — and the Task's verdict, state, retry budget and draft status are
untouched. A pull request whose reviewer left a note says so in its first line,
so an owner who merges by hand knows to read it.

The plan, profile and report tests need nothing but the repository. The tests
that drive the real ``carry`` through real Sandboxes are skipped unless
``TOMSQUAD_DOCKER == "1"``, which the check service sets.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import (  # noqa: E402
    attempt, builder, carry, config, debuglog, profiles, queue, reports,
    sandbox as sb, stages,
)
from agentctl.agent.model import ModelClient  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import (  # noqa: E402,F401
    _branch,
    _git,
    _project_row,
    _release_debug_sink,
    _remote_file,
    _remote_paths,
    events,
    image,
    requires_docker,
)

REPO = Path(__file__).resolve().parent.parent

OWNER = "tommy"
REPO_NAME = "demo"
DEFAULT_BRANCH = "main"

PROFILES = REPO / "profiles"

ACCEPTANCE = "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT tests"

TEST_PATH = "tests/test_add.py"
TEST_SOURCE = ("def test_add():\n"
               "    import add\n"
               "    assert add.add(1, 2) == 3\n")
IMPL_PATH = "add.py"
IMPL_SOURCE = "def add(a, b):\n    return a + b\n"
NOTE = "Added add() and the test that covers it.\n"
REVIEW_NOTE = "Look at add(): the retry loop swallows the timeout."
REVIEW_MARK = "# Independent reviewer"

# The section headings the templates carry, in their fixed order.
FINDINGS_HEADING = "Findings — advisory (they change no verdict):"
REVIEW_HEADING = "Independent review — untrusted model text:"
REPORTER_HEADING = "Reporter's note:"

STAGES = [
    {"type": "test",
     "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": ["add.py"]}]},
    {"type": "report",
     "workers": [{"profile": "reporter", "paths": []}]},
]

REVIEWER = {"profile": stages.REVIEWER_PROFILE, "paths": []}
REPORTER = {"profile": "reporter", "paths": []}

REVIEWER_STAGES = [
    STAGES[0], STAGES[1],
    {"type": "report", "workers": [REVIEWER, REPORTER]},
]

DOCKER_ONLY = requires_docker


# ---------------------------------------------------------------------------
# The plan — no Docker, no database


def _plan(report_workers):
    return [STAGES[0], STAGES[1],
            {"type": "report", "workers": list(report_workers)}]


def test_a_reviewer_before_the_reporter_is_accepted():
    out = stages.validate_plan(_plan([REVIEWER, REPORTER]), ACCEPTANCE,
                               profiles_dir=PROFILES)
    assert len(out) == 3                       # still exactly three Stages
    assert [stage["type"] for stage in out] == list(stages.PLAN_STAGE_TYPES)
    assert [worker["profile"] for worker in out[2]["workers"]] == [
        stages.REVIEWER_PROFILE, "reporter"]
    # both report Workers take no paths, the reviewer included
    assert all(worker["paths"] == [] for worker in out[2]["workers"])


def test_two_reporters_do_not_validate():
    with pytest.raises(stages.StagesError) as caught:
        stages.validate_plan(_plan([REPORTER, REPORTER]), ACCEPTANCE,
                             profiles_dir=PROFILES)
    assert "reporter" in str(caught.value)


def test_a_reviewer_alone_is_no_report_stage():
    """The report Stage still ends with exactly one Reporter."""
    with pytest.raises(stages.StagesError) as caught:
        stages.validate_plan(_plan([REVIEWER]), ACCEPTANCE, profiles_dir=PROFILES)
    assert stages.REVIEWER_PROFILE in str(caught.value)


def test_a_reviewer_after_the_reporter_does_not_validate():
    with pytest.raises(stages.StagesError):
        stages.validate_plan(_plan([REPORTER, REVIEWER]), ACCEPTANCE,
                             profiles_dir=PROFILES)


def test_two_reviewers_do_not_validate():
    with pytest.raises(stages.StagesError):
        stages.validate_plan(_plan([REVIEWER, REVIEWER, REPORTER]), ACCEPTANCE,
                             profiles_dir=PROFILES)


def test_a_report_stage_with_one_reporter_is_byte_for_byte_what_it_was():
    out = stages.validate_plan(_plan([REPORTER]), ACCEPTANCE, profiles_dir=PROFILES)
    assert out == _plan([REPORTER])
    assert out[2]["workers"] == [{"profile": "reporter", "paths": []}]


# ---------------------------------------------------------------------------
# The profile and its prompt — data the loop reads


def test_the_reviewer_profile_is_a_report_stage_worker_that_cannot_write():
    prof = profiles.load_profile(PROFILES / "reviewer.yaml")
    assert prof["name"] == stages.REVIEWER_PROFILE
    assert prof["stage"] == "report"
    assert prof["allowed_tools"] == ["read_file", "list_dir", "run"]
    # it changes nothing, and it says what it found with `run`
    assert "write_file" not in prof["allowed_tools"]
    assert prof["max_turns"] >= 1
    assert prof["timeout"] >= 10
    # A profile names no model, and all Workers share one
    assert "model" not in prof


def test_the_reviewer_prompt_names_its_one_output_and_forbids_changes():
    text = (REPO / "prompts" / "reviewer.md").read_text(encoding="utf-8")
    assert ".tomsquad/note.md" in text
    assert "change" in text.lower()
    assert REVIEW_MARK in text


# ---------------------------------------------------------------------------
# The reports — the section, its heading and its place


def test_the_success_report_carries_the_review_under_its_own_heading():
    body = reports.success_report({"task_id": 7, "task_title": "Add the thing",
                                   "review": REVIEW_NOTE, "note": NOTE})
    assert REVIEW_HEADING in body
    assert REVIEW_NOTE in body
    assert body.index(REVIEW_HEADING) < body.index(REPORTER_HEADING)
    assert body.index(FINDINGS_HEADING) < body.index(REVIEW_HEADING)


def test_the_failure_report_carries_the_review_too():
    body = reports.failure_report({"task_id": 7, "task_title": "Add the thing",
                                   "review": REVIEW_NOTE, "note": NOTE})
    assert REVIEW_HEADING in body
    assert REVIEW_NOTE in body
    assert body.index(FINDINGS_HEADING) < body.index(REVIEW_HEADING)
    assert body.index(REVIEW_HEADING) < body.index("Worker's note:")


def test_a_report_with_no_review_reads_none():
    for body in (reports.success_report({"task_id": 7, "task_title": "Add"}),
                 reports.failure_report({"task_id": 7, "task_title": "Add"})):
        assert REVIEW_HEADING in body
        _before, _heading, tail = body.partition(REVIEW_HEADING)
        assert tail.strip().startswith("(none)")


# ---------------------------------------------------------------------------
# The whole path: carry, the Sandbox, the queue and the pull request body
#
# Every test below drives the real `carry` through real Sandboxes, so each
# carries `@DOCKER_ONLY` rather than a module-level `pytestmark`: the plan,
# profile and report tests above need nothing but the repository and must run
# everywhere the suite does.


@pytest.fixture
def forge_root(tmp_path):
    """`<root>/<owner>/<repo>.git` — the shape `deps.forge_url` prefixes."""
    root = tmp_path / "forge"
    remote = root / OWNER / f"{REPO_NAME}.git"
    remote.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "--bare", "-b", DEFAULT_BRANCH, str(remote)],
                   capture_output=True, check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(remote), str(seed)],
                   capture_output=True, check=True)
    (seed / "README.md").write_text("hello\n", encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed",
         "commit", "-m", "seed", cwd=seed)
    _git("push", "origin", DEFAULT_BRANCH, cwd=seed)
    return root


class FakeForgejo:
    """An in-memory `ForgejoClient`; the point is what `carry()` asks of it."""

    def __init__(self):
        self.pulls = []
        self.created = []
        self.edited = []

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
        self.edited.append((number, fields))
        return pull

    def get_pull(self, owner, repo, number):
        for pull in self.pulls:
            if pull["number"] == number:
                return pull
        raise KeyError(number)


# --- the scripted Workers -------------------------------------------------------
#
# The one fake is the Workers' model. It picks its turn from what the request
# says about itself: the reviewer is the profile whose own system prompt is
# `prompts/reviewer.md`, and the rest are read from the briefing's Stage line,
# exactly as the other carry tests do.


def _role(messages) -> str:
    system = " ".join(message.get("content") or "" for message in messages
                      if message.get("role") == "system")
    user = next((message.get("content") or "" for message in messages
                 if message.get("role") == "user"), "")
    if REVIEW_MARK in system:
        return "reviewer"
    if "Your tests must fail now" in user:
        return "test"
    if "Make the tests pass without changing them" in user:
        return "implementation"
    if ".tomsquad/facts.md" in user:
        return "reporter"
    return None


def _note_command(text) -> str:
    """The `run` command a reviewer writes its note with — no `write_file`."""
    return ("mkdir -p .tomsquad && cat > .tomsquad/note.md <<'TOMSQUAD'\n"
            f"{text}\nTOMSQUAD\n")


def _read(path):
    return [("read_file", {"path": path})]


def _write(path, content):
    return [("write_file", {"path": path, "content": content})]


def _run(command):
    return [("run", {"command": command})]


def _reviewer(note=REVIEW_NOTE, reads=(".tomsquad/facts.md",)):
    """The reviewer's turns: read the Scheduler's facts and the diff, then say
    what it found. It never writes a tracked file."""
    turns = [_read(path) for path in reads]
    turns.append(_run(_note_command(note)))
    return turns


def _script(reviewer=None, *, files=None, reviewer_turns=None):
    """One role -> its turns, each turn a list of calls. A role with no script
    does nothing and stops."""
    files = files or {
        "test": [_write(TEST_PATH, TEST_SOURCE)],
        "implementation": [_write(IMPL_PATH, IMPL_SOURCE)],
        "reporter": [_write(".tomsquad/note.md", NOTE)],
    }
    script = dict(files)
    if reviewer_turns is not None:
        script["reviewer"] = reviewer_turns
    elif reviewer:
        script["reviewer"] = _reviewer(reviewer)
    else:
        script["reviewer"] = []
    return script


def _responder(script, capture):
    def respond(request):
        messages = request.get("messages") or []
        capture.append(messages)
        turns = script.get(_role(messages)) or []
        used = sum(1 for message in messages if message.get("role") == "tool")
        if used >= len(turns):
            return {"content": "nothing to do"}
        return {"tool_calls": [{"name": name, "arguments": args}
                               for name, args in turns[used]]}
    return respond


@pytest.fixture
def capture():
    return []


@pytest.fixture
def model_server(capture):
    servers = []

    def start(script):
        fake = FakeModel(_responder(script, capture))
        url = fake.start()
        servers.append(fake)
        return fake, url

    yield start
    for fake in servers:
        fake.stop()


def _project(conn, slug="demo") -> int:
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch)"
        " VALUES (%s, %s, %s, %s) RETURNING id",
        (slug, OWNER, REPO_NAME, DEFAULT_BRANCH),
    ).fetchone()[0]


def _task(conn, slug="demo", *, stages=None) -> int:
    import json
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task(%s, 'add a function', 'a goal', %s,"
        " %s::jsonb, 0, 'planner')",
        (slug, ACCEPTANCE, json.dumps(stages or STAGES)),
    ).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    return task_id


def _deps(forge_root, tmp_path, model_url, forge):
    return carry.Deps(
        engine=config.EngineSettings(),
        forge=forge,
        model=ModelClient(config.ModelSettings(
            base_url=model_url, model_id="fake-model", api_key=None)),
        model_id="fake-model",
        git_user="tomsquad-bot",
        git_token="bot-token",
        forge_url=str(forge_root),
        root=tmp_path / "checkouts",
        paused=lambda project_id: False,
        clock=time.monotonic,
    )


def _status(conn, task_id) -> dict:
    row = conn.execute(
        "SELECT state, branch, pr_number, pr_url FROM tasks WHERE id = %s",
        (task_id,)).fetchone()
    return dict(zip(("state", "branch", "pr_number", "pr_url"), row))


def _attempts(conn, task_id, epoch) -> list:
    rows = conn.execute(
        "SELECT a.id, a.attempt_no, s.type, w.ordinal, a.outcome, a.reason,"
        " a.base_sha, a.head_sha FROM attempts a"
        " JOIN task_stages s ON s.id = a.stage_id"
        " JOIN task_workers w ON w.id = a.worker_id"
        " WHERE a.task_id = %s AND a.epoch = %s ORDER BY a.id",
        (task_id, epoch)).fetchall()
    names = ("id", "attempt_no", "stage", "worker", "outcome", "reason",
             "base_sha", "head_sha")
    return [dict(zip(names, row)) for row in rows]


def _reviewer_requests(capture) -> list:
    """Every request the fake model answered for the reviewer."""
    return [messages for messages in capture
            if any(message.get("role") == "system"
                   and REVIEW_MARK in (message.get("content") or "")
                   for message in messages)]


# --- a planned reviewer: the note, the body and the untouched branch -----------


@DOCKER_ONLY
def test_the_reviewers_note_reaches_the_body_below_the_findings(
        conn, forge_root, tmp_path, image, model_server, capture, events):
    project_id = _project(conn)
    task_id = _task(conn, stages=REVIEWER_STAGES)
    project = _project_row(conn, project_id)
    _, url = model_server(_script(REVIEW_NOTE))
    forge = FakeForgejo()
    claim = queue.claim(conn, project_id, "tester-1", 300, 1)

    assert carry.carry(conn, claim, project,
                       _deps(forge_root, tmp_path, url, forge)) == "reviewing"

    # one open, non-draft pull request carrying the Success Report
    assert len(forge.created) == 1
    pull = forge.created[0]
    assert not pull["title"].startswith("WIP: ")
    body = pull["body"]
    assert REVIEW_HEADING in body
    assert REVIEW_NOTE in body
    assert NOTE.strip() in body
    # Below the Findings and above the Reporter's note
    assert body.index(FINDINGS_HEADING) < body.index(REVIEW_HEADING)
    assert body.index(REVIEW_HEADING) < body.index(REPORTER_HEADING)
    # the two notes are separate: the Reporter's section is the Reporter's text
    own = body.split(REPORTER_HEADING, 1)[1]
    assert NOTE.strip() in own and REVIEW_NOTE not in own
    under_review = body.split(REVIEW_HEADING, 1)[1].split(REPORTER_HEADING, 1)[0]
    assert REVIEW_NOTE in under_review and NOTE.strip() not in under_review

    # four positions: the reviewer and the Reporter are both report Workers
    attempts = _attempts(conn, task_id, claim.epoch)
    assert [attempt["stage"] for attempt in attempts] == [
        "test", "implementation", "report", "report"]
    assert [attempt["worker"] for attempt in attempts] == [1, 1, 1, 2]
    assert all(attempt["outcome"] == "pass" for attempt in attempts)
    reviewer, reporter = attempts[2], attempts[3]
    assert reviewer["reason"] is None
    # the reviewer committed nothing: the Reporter starts from the same commit
    assert reviewer["base_sha"] == attempts[1]["head_sha"]
    assert reviewer["head_sha"] == reviewer["base_sha"]
    assert reporter["base_sha"] == reviewer["base_sha"]

    # nothing the reviewer left reached the branch — the note is not committed
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    assert _remote_paths(remote, _branch(task_id)) == [
        "README.md", IMPL_PATH, TEST_PATH]
    assert ".tomsquad/note.md" not in (_remote_file(
        remote, _branch(task_id), ".tomsquad/note.md") or "")

    # gates.review (attempt, bytes), and the bytes are the note's own
    emitted = [fields for _component, kind, fields in events if kind == "gates.review"]
    assert len(emitted) == 1
    assert emitted[0]["attempt"] == reviewer["id"]
    assert emitted[0]["bytes"] == len(REVIEW_NOTE) + 1

    # the reviewer read the Scheduler's own facts, the diff included
    requests = _reviewer_requests(capture)
    assert requests, "the reviewer never ran"
    read_result = next(message.get("content") or ""
                       for message in requests[1] if message.get("role") == "tool")
    assert "## Diff against the base" in read_result
    assert "def add(a, b):" in read_result


@DOCKER_ONLY
def test_a_reviewed_pull_request_says_so_in_its_first_line(
        conn, forge_root, tmp_path, image, model_server):
    """What the owner reads first stands at the top of the body, in the
    Scheduler's own words: the reviewer's note stays in its own section."""
    project_id = _project(conn)
    _task(conn, stages=REVIEWER_STAGES)
    project = _project_row(conn, project_id)
    _, url = model_server(_script(REVIEW_NOTE))
    forge = FakeForgejo()
    claim = queue.claim(conn, project_id, "tester-1", 300, 1)

    assert carry.carry(conn, claim, project,
                       _deps(forge_root, tmp_path, url, forge)) == "reviewing"

    body = forge.created[0]["body"]
    first, _rest = body.split("\n", 1)
    assert first.startswith("**Read this first:**")
    assert reports.read_first(findings=0, review=True, regressions=0) in first
    assert REVIEW_NOTE not in first
    assert body.index(first) < body.index("# Task ")


@DOCKER_ONLY
def test_a_reviewer_that_writes_nothing_leaves_the_section_none(
        conn, forge_root, tmp_path, image, model_server):
    project_id = _project(conn)
    task_id = _task(conn, stages=REVIEWER_STAGES)
    project = _project_row(conn, project_id)
    _, url = model_server(_script(None, reviewer_turns=[]))
    forge = FakeForgejo()
    claim = queue.claim(conn, project_id, "tester-1", 300, 1)

    assert carry.carry(conn, claim, project,
                       _deps(forge_root, tmp_path, url, forge)) == "reviewing"

    body = forge.created[0]["body"]
    assert REVIEW_HEADING in body
    _before, _heading, tail = body.partition(REVIEW_HEADING)
    assert tail.strip().startswith("(none)")
    # the Reporter still wrote its own note, and the Task still succeeded
    assert NOTE.strip() in body
    assert _status(conn, task_id)["state"] == "reviewing"


@DOCKER_ONLY
def test_a_reviewer_that_touches_a_tracked_file_fails_alone(
        conn, forge_root, tmp_path, image, model_server, events):
    """A non-empty diff is a model failure for the reviewer and nothing else:
    no retry, no budget, no verdict, no draft, and the branch is untouched."""
    project_id = _project(conn)
    task_id = _task(conn, stages=REVIEWER_STAGES)
    project = _project_row(conn, project_id)
    _, url = model_server(_script(
        None,
        reviewer_turns=[
            # The reviewer's profile offers `run` and not `write_file`,
            # so it touches the tracked file the way it can — the loop would
            # refuse an unoffered `write_file` before the gate ever saw it.
            _run(f"cat > {IMPL_PATH} <<'TOMSQUAD'\n"
                 "def add(a, b):\n    return 0\nTOMSQUAD\n"),
        ]))
    forge = FakeForgejo()
    claim = queue.claim(conn, project_id, "tester-1", 300, 1)

    assert carry.carry(conn, claim, project,
                       _deps(forge_root, tmp_path, url, forge)) == "reviewing"

    attempts = _attempts(conn, task_id, claim.epoch)
    assert [attempt["stage"] for attempt in attempts] == [
        "test", "implementation", "report", "report"]
    reviewer, reporter = attempts[2], attempts[3]
    # a model failure for that Worker, recorded as its own attempt's outcome
    assert reviewer["outcome"] == "fail"
    assert reviewer["reason"].startswith("report: ")
    assert reviewer["attempt_no"] == 1          # never retried
    # and the Task is otherwise untouched: the Reporter ran, the pull request
    # is not a draft, and the reviewer's change never reached the branch
    assert reporter["outcome"] == "pass"
    assert _status(conn, task_id)["state"] == "reviewing"
    assert not forge.created[0]["title"].startswith("WIP: ")
    remote = forge_root / OWNER / f"{REPO_NAME}.git"
    assert _remote_file(remote, _branch(task_id), IMPL_PATH) == IMPL_SOURCE

    # the section says the review failed, and why, where it said `(none)`
    body = forge.created[0]["body"]
    _before, _heading, tail = body.partition(REVIEW_HEADING)
    assert tail.strip().startswith(f"Independent review: failed ({reviewer['reason']})")
    assert not tail.strip().startswith("(none)")
    # a failed review is no note to read first
    assert body.startswith("# Task ")

    emitted = [fields for _component, kind, fields in events if kind == "gates.review"]
    assert len(emitted) == 1
    assert emitted[0]["attempt"] == reviewer["id"]
    assert emitted[0]["bytes"] == 0


@DOCKER_ONLY
def test_a_reviewer_that_runs_out_of_budget_leaves_the_task_alone(
        conn, forge_root, tmp_path, image, model_server, monkeypatch):
    """The reviewer's own budget failure is the reviewer's: the note is empty,
    the section says the review failed and why, and the Task still reaches
    `reviewing`."""
    project_id = _project(conn)
    task_id = _task(conn, stages=REVIEWER_STAGES)
    project = _project_row(conn, project_id)
    _, url = model_server(_script(REVIEW_NOTE))
    forge = FakeForgejo()
    claim = queue.claim(conn, project_id, "tester-1", 300, 1)

    real = attempt.run_worker

    def out_of_turns(**kwargs):
        result = real(**kwargs)
        if kwargs["profile"]["name"] == stages.REVIEWER_PROFILE:
            return result.__class__(turns=result.turns, tokens_in=result.tokens_in,
                                    tokens_out=result.tokens_out, finished=False,
                                    stop_reason="max_turns")
        return result

    monkeypatch.setattr(attempt, "run_worker", out_of_turns)
    assert carry.carry(conn, claim, project,
                       _deps(forge_root, tmp_path, url, forge)) == "reviewing"

    attempts = _attempts(conn, task_id, claim.epoch)
    reviewer = attempts[2]
    assert (reviewer["outcome"], reviewer["attempt_no"]) == ("fail", 1)
    assert reviewer["reason"].startswith("budget: ")
    body = forge.created[0]["body"]
    _before, _heading, tail = body.partition(REVIEW_HEADING)
    assert tail.strip().startswith(f"Independent review: failed ({reviewer['reason']})")
    assert not forge.created[0]["title"].startswith("WIP: ")
    assert _status(conn, task_id)["state"] == "reviewing"


# --- a Task that names no reviewer runs exactly as before ----------------------


@DOCKER_ONLY
def test_a_task_without_a_reviewer_is_unchanged(conn, forge_root, tmp_path,
                                                image, model_server):
    project_id = _project(conn)
    task_id = _task(conn)
    project = _project_row(conn, project_id)
    _, url = model_server(_script(None))
    forge = FakeForgejo()
    claim = queue.claim(conn, project_id, "tester-1", 300, 1)

    assert carry.carry(conn, claim, project,
                       _deps(forge_root, tmp_path, url, forge)) == "reviewing"

    attempts = _attempts(conn, task_id, claim.epoch)
    assert [attempt["stage"] for attempt in attempts] == [
        "test", "implementation", "report"]
    assert [attempt["worker"] for attempt in attempts] == [1, 1, 1]
    assert all(attempt["outcome"] == "pass" for attempt in attempts)
    assert len(forge.created) == 1
    pull = forge.created[0]
    assert not pull["title"].startswith("WIP: ")
    assert _remote_paths(forge_root / OWNER / f"{REPO_NAME}.git",
                         _branch(task_id)) == ["README.md", IMPL_PATH, TEST_PATH]
    # the report is the one it always was, plus the section that says there was
    # no review — the note is the Reporter's own
    assert REVIEW_HEADING in pull["body"]
    assert NOTE.strip() in pull["body"]
    _before, _heading, tail = pull["body"].partition(REVIEW_HEADING)
    assert tail.strip().startswith("(none)")
