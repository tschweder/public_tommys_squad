"""tests/test_merge_follow.py — the follow-merge: a plan's pull requests, in order.

``agentctl merge <project> --plan <session> [--follow]`` is still the human's
own tool: it sends the one merge request of this code base
(``tests/test_merge.py``) once per Task of a plan, with the human's token, and
each time only after the guard. What it adds is the order and the waiting:

- **Dependency order.** A Task is merged after every Task of the plan it waits
  on, whatever their ids say.
- **Only the plan.** A Task of another plan, or of none, is never merged.
- **It stops and merges nothing more** at a Task that is failed, needs a
  rebase, is cancelled or parked again; at a pull request the guard refuses (a
  draft among them); and at a Task whose pull request carries something written
  for the human to read first — an advisory Finding or an Independent Review.
- **The token is in no event and no line it prints.**

The forge is a real HTTP server holding several pull requests; the queue runs
against a fresh, migrated throwaway database; the builder is whatever the
test's own ``sleep`` does between two looks at the queue.
"""

import json
import os
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import forgejo, merge  # noqa: E402
from _support import start_server  # noqa: E402,F401

OWNER = "tsq-org"
REPO_NAME = "tsq-target"
PROJECT = {"slug": "tsq", "owner": OWNER, "repo": REPO_NAME, "default_branch": "main"}
PLAN = "11111111-1111-4111-8111-111111111111"
OTHER_PLAN = "22222222-2222-4222-8222-222222222222"

# Test-only values; never real credentials.
HUMAN_TOKEN = "human-token-2"


# --- the fake forge ---------------------------------------------------------


class _Forge:
    """Several pull requests, each open and clean until a test says otherwise."""

    def __init__(self):
        self.pulls = {}            # number -> pull
        self.merges = []           # numbers, in the order they were merged
        self.tokens = set()        # every token a request carried
        self.merge_status = {}     # number -> the forge's answer, default 200

    def open(self, number, **fields):
        self.pulls[number] = {
            "number": number, "state": "open", "draft": False,
            "title": f"Task pull {number}", "body": "",
            "head": {"ref": f"task/{number}", "sha": f"{number:040x}"},
            "base": {"ref": "main"}, **fields}


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, status, payload):
        token = self.headers.get("Authorization", "")
        self.server.forge.tokens.add(
            token[6:].strip() if token.startswith("token ") else "")
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _pull(self, path):
        prefix = f"/repos/{OWNER}/{REPO_NAME}/pulls/"
        if not path.startswith(prefix):
            return None, ""
        number, _, rest = path[len(prefix):].partition("/")
        return self.server.forge.pulls.get(int(number)), rest

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path.removeprefix("/api/v1")
        pull, rest = self._pull(path)
        if pull is None:
            self._send(404, {"message": f"fake forge: no GET route {path}"})
        elif rest == "":
            self._send(200, dict(pull))
        elif rest == "files":
            page = int(urllib.parse.parse_qs(
                urllib.parse.urlparse(self.path).query).get("page", ["1"])[0])
            self._send(200, [{"filename": "src/app.py", "status": "modified"}]
                       if page == 1 else [])
        else:
            self._send(404, {"message": f"fake forge: no GET route {path}"})

    def do_POST(self):
        forge = self.server.forge
        path = urllib.parse.urlparse(self.path).path.removeprefix("/api/v1")
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        pull, rest = self._pull(path)
        if pull is None or rest != "merge":
            self._send(404, {"message": f"fake forge: no POST route {path}"})
            return
        status = forge.merge_status.get(pull["number"], 200)
        if status < 300:
            forge.merges.append(pull["number"])
            pull["state"] = "closed"
        self._send(status, {"merged": status < 300})


@pytest.fixture()
def forge():
    """A running fake forge: ``(state, client)``."""
    state = _Forge()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.forge = state
    thread = start_server(server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield state, forgejo.ForgejoClient(url, HUMAN_TOKEN)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


@pytest.fixture()
def emits(monkeypatch):
    from agentctl import debuglog

    records = []
    original = debuglog.emit

    def sink(component, kind, **fields):
        records.append((component, kind, fields))
        return original(component, kind, **fields)

    monkeypatch.setattr(debuglog, "emit", sink)
    return records


# --- the queue side ---------------------------------------------------------


def project(conn, slug="tsq") -> int:
    return conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch)"
        " VALUES (%s, %s, %s, 'main') RETURNING id",
        (slug, OWNER, REPO_NAME)).fetchone()[0]


def task(conn, project_id, *, state="reviewing", pull=None, plan=PLAN,
         reviewer=False) -> int:
    """One Task of the plan, in ``state``, with its pull request number."""
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, state, created_by,"
        " pr_number, claim_epoch, planner_session)"
        " VALUES (%s, 'a task', 'true', %s, 'planner', %s, 1, %s) RETURNING id",
        (project_id, state, pull, plan)).fetchone()[0]
    stage = conn.execute(
        "INSERT INTO task_stages (task_id, ordinal, type) VALUES (%s, 3, 'report')"
        " RETURNING id", (task_id,)).fetchone()[0]
    profiles = (["reviewer"] if reviewer else []) + ["reporter"]
    for ordinal, profile in enumerate(profiles, 1):
        conn.execute("INSERT INTO task_workers (stage_id, ordinal, profile, paths)"
                     " VALUES (%s, %s, %s, '{}')", (stage, ordinal, profile))
    conn.commit()
    return task_id


def waits_on(conn, blocked, blocker) -> None:
    conn.execute("INSERT INTO task_dependencies (blocker_id, blocked_id)"
                 " VALUES (%s, %s)", (blocker, blocked))
    conn.commit()


def set_state(conn, task_id, state, *, pull=None) -> None:
    conn.execute("UPDATE tasks SET state = %s, pr_number = COALESCE(%s, pr_number)"
                 " WHERE id = %s", (state, pull, task_id))
    conn.commit()


def finding(conn, task_id) -> None:
    conn.execute(
        "INSERT INTO attempts (task_id, epoch, attempt_no, outcome, evidence)"
        " VALUES (%s, 1, 1, 'pass', %s)",
        (task_id, Jsonb({"findings": [{"rule": "broad-except", "path": "a.py"}]})))
    conn.commit()


def follow(conn, client, **options):
    """Run the follow-merge; ``(merged pull numbers, the stop or None, lines)``."""
    lines = []
    options.setdefault("say", lines.append)
    options.setdefault("sleep", _never)
    try:
        merged = merge.follow(conn, client, PROJECT, PLAN, token=HUMAN_TOKEN,
                              **options)
    except merge.MergeRefused as stopped:
        return None, str(stopped), lines
    return merged, None, lines


def _never(_seconds):
    raise AssertionError("the follow-merge waited, and nothing asked it to")


# --- the order ---------------------------------------------------------------


def test_a_plan_is_merged_in_dependency_order_whatever_the_ids_say(conn, forge):
    state, client = forge
    pid = project(conn)
    first, second, third = (task(conn, pid, pull=number) for number in (11, 12, 13))
    waits_on(conn, first, second)          # Task 1 waits on Task 2
    for number in (11, 12, 13):
        state.open(number)

    merged, stopped, lines = follow(conn, client)

    assert stopped is None
    assert merged == [12, 11, 13] and state.merges == [12, 11, 13]
    assert state.tokens == {HUMAN_TOKEN}
    assert any("#12" in line and f"Task {second}" in line for line in lines)


def test_a_task_of_another_plan_or_of_none_is_never_merged(conn, forge):
    state, client = forge
    pid = project(conn)
    task(conn, pid, pull=11)
    task(conn, pid, pull=12, plan=OTHER_PLAN)
    task(conn, pid, pull=13, plan=None)
    for number in (11, 12, 13):
        state.open(number)

    merged, stopped, _ = follow(conn, client)

    assert (merged, stopped) == ([11], None)
    assert state.merges == [11]


def test_a_plan_with_no_task_in_this_project_is_refused(conn, forge):
    state, client = forge
    project(conn)
    merged, stopped, _ = follow(conn, client)
    assert merged is None and "no Task" in stopped


def test_a_done_task_is_passed_over_so_a_second_run_goes_on(conn, forge):
    state, client = forge
    pid = project(conn)
    task(conn, pid, state="done", pull=11)
    task(conn, pid, pull=12)
    state.open(11, state="closed")
    state.open(12)

    merged, stopped, _ = follow(conn, client)

    assert (merged, stopped) == ([12], None)


def test_a_pull_request_merged_before_the_builder_noticed_is_passed_over(
        conn, forge):
    """A second run right after a first one: the Task is still `reviewing`, its
    pull request is merged. That is nothing to merge and nothing to stop at."""
    state, client = forge
    pid = project(conn)
    task(conn, pid, pull=11)
    task(conn, pid, pull=12)
    state.open(11, state="closed", merged=True)
    state.open(12)

    merged, stopped, lines = follow(conn, client)

    assert (merged, stopped) == ([12], None)
    assert state.merges == [12]
    assert any("#11" in line and "merged already" in line for line in lines)


# --- what stops it -----------------------------------------------------------


@pytest.mark.parametrize("stuck", ["failed", "needs_rebase", "cancelled", "parked"])
def test_it_stops_at_a_task_that_will_not_come_and_merges_nothing_after(
        conn, forge, stuck, emits):
    state, client = forge
    pid = project(conn)
    first = task(conn, pid, pull=11)
    second = task(conn, pid, state=stuck, pull=12)
    third = task(conn, pid, pull=13)
    waits_on(conn, second, first)
    waits_on(conn, third, second)
    for number in (11, 12, 13):
        state.open(number)

    merged, stopped, lines = follow(conn, client, wait=True)

    assert merged is None
    assert f"Task {second}" in stopped and stuck in stopped
    assert state.merges == [11]
    stops = [fields for _, kind, fields in emits if kind == "merge.follow_stopped"]
    assert stops and stops[-1]["task"] == second and stops[-1]["merged"] == [11]


def test_a_draft_pull_request_stops_it(conn, forge):
    state, client = forge
    pid = project(conn)
    first = task(conn, pid, pull=11)
    second = task(conn, pid, pull=12)
    waits_on(conn, second, first)
    state.open(11, draft=True)
    state.open(12)

    merged, stopped, _ = follow(conn, client)

    assert merged is None and "draft" in stopped
    assert state.merges == []


def test_a_merge_the_forge_refuses_stops_it(conn, forge):
    state, client = forge
    pid = project(conn)
    task(conn, pid, pull=11)
    task(conn, pid, pull=12)
    state.open(11)
    state.open(12)
    state.merge_status[11] = 405

    merged, stopped, _ = follow(conn, client)

    assert merged is None and "405" in stopped
    assert state.merges == []


def test_an_advisory_finding_is_read_by_the_human_first(conn, forge):
    state, client = forge
    pid = project(conn)
    first = task(conn, pid, pull=11)
    second = task(conn, pid, pull=12)
    waits_on(conn, second, first)
    finding(conn, first)
    state.open(11)
    state.open(12)

    merged, stopped, _ = follow(conn, client)

    assert merged is None
    assert f"Task {first}" in stopped and "Finding" in stopped
    assert "merge tsq 11" in stopped       # how the human goes on
    assert state.merges == []


def test_an_independent_review_is_read_by_the_human_first(conn, forge):
    state, client = forge
    pid = project(conn)
    reviewed = task(conn, pid, pull=11, reviewer=True)
    state.open(11)

    merged, stopped, _ = follow(conn, client)

    assert merged is None
    assert f"Task {reviewed}" in stopped and "Independent Review" in stopped
    assert state.merges == []


def test_a_proof_still_running_is_waited_for_never_merged_past(conn, forge):
    state, client = forge
    pid = project(conn)
    proving = task(conn, pid, pull=11)
    conn.execute("INSERT INTO proof_requests (task_id, state, requested_by)"
                 " VALUES (%s, 'running', 'panel')", (proving,))
    conn.commit()
    state.open(11)

    merged, stopped, _ = follow(conn, client)
    assert merged is None and "proof" in stopped and state.merges == []

    def builder(_seconds):
        conn.execute("UPDATE proof_requests SET state = 'done', result = 'current',"
                     " finished_at = now() WHERE task_id = %s", (proving,))
        conn.commit()

    merged, stopped, _ = follow(conn, client, wait=True, sleep=builder)
    assert (merged, stopped) == ([11], None)


# --- waiting -----------------------------------------------------------------


def test_without_follow_it_says_where_it_stands_and_does_not_wait(conn, forge):
    state, client = forge
    pid = project(conn)
    first = task(conn, pid, pull=11)
    second = task(conn, pid, state="queued")
    waits_on(conn, second, first)
    state.open(11)

    merged, stopped, _ = follow(conn, client)       # `sleep` raises if called

    assert merged is None
    assert f"Task {second}" in stopped and "queued" in stopped
    assert "--follow" in stopped
    assert state.merges == [11]


def test_with_follow_it_waits_for_the_builder_and_merges_what_comes(conn, forge):
    state, client = forge
    pid = project(conn)
    first = task(conn, pid, pull=11)
    second = task(conn, pid, state="queued")
    waits_on(conn, second, first)
    state.open(11)
    script = iter([
        lambda: set_state(conn, first, "done"),
        lambda: set_state(conn, second, "claimed"),
        lambda: set_state(conn, second, "building"),
        lambda: (state.open(12), set_state(conn, second, "reviewing", pull=12)),
    ])
    waited = []

    def builder(seconds):
        waited.append(seconds)
        next(script)()

    merged, stopped, _ = follow(conn, client, wait=True, sleep=builder, poll_s=7)

    assert (merged, stopped) == ([11, 12], None)
    assert waited == [7, 7, 7, 7]


def test_a_follow_that_sees_no_change_for_too_long_stops(conn, forge):
    state, client = forge
    pid = project(conn)
    stuck = task(conn, pid, state="queued")
    ticks = iter(range(0, 10_000, 400))

    merged, stopped, _ = follow(conn, client, wait=True, sleep=lambda _s: None,
                                idle_s=1000, clock=lambda: next(ticks))

    assert merged is None
    assert f"Task {stuck}" in stopped and "no change" in stopped


def test_a_task_waiting_on_a_task_outside_the_plan_stops_it(conn, forge):
    state, client = forge
    pid = project(conn)
    outside = task(conn, pid, state="parked", plan=OTHER_PLAN)
    inside = task(conn, pid, state="queued")
    waits_on(conn, inside, outside)

    merged, stopped, _ = follow(conn, client, wait=True, sleep=lambda _s: None)

    assert merged is None
    assert f"Task {inside}" in stopped and f"Task {outside}" in stopped
    assert "not of this plan" in stopped


# --- the token ---------------------------------------------------------------


def test_the_token_is_in_no_event_and_no_line(conn, forge, emits):
    state, client = forge
    pid = project(conn)
    task(conn, pid, pull=11)
    task(conn, pid, state="failed", pull=12)
    state.open(11)
    state.open(12)

    merged, stopped, lines = follow(conn, client)

    assert state.merges == [11] and stopped
    assert emits
    for _, _, fields in emits:
        assert HUMAN_TOKEN not in json.dumps(fields, default=str)
    assert HUMAN_TOKEN not in "\n".join(lines) + stopped


# --- the cli -----------------------------------------------------------------


@pytest.fixture()
def cli_env(forge, monkeypatch):
    state, client = forge
    monkeypatch.setenv("FORGEJO_ROOT_URL", client.base)
    monkeypatch.setenv("FORGEJO_USER_TOKEN", HUMAN_TOKEN)
    return state


def test_the_cli_merges_a_plan_and_says_each_merge(conn, cli_env, capsys):
    from agentctl import cli

    pid = project(conn)
    first = task(conn, pid, pull=11)
    second = task(conn, pid, pull=12)
    waits_on(conn, first, second)
    cli_env.open(11)
    cli_env.open(12)

    code = cli.main(["merge", "tsq", "--plan", PLAN], connect=lambda: conn)

    out = capsys.readouterr().out
    assert code == 0
    assert cli_env.merges == [12, 11]
    assert out.index("merged #12") < out.index("merged #11")
    assert HUMAN_TOKEN not in out


def test_the_cli_prints_the_stop_and_exits_nonzero(conn, cli_env, capsys):
    from agentctl import cli

    pid = project(conn)
    task(conn, pid, pull=11)
    failed = task(conn, pid, state="failed", pull=12)
    cli_env.open(11)

    code = cli.main(["merge", "tsq", "--plan", PLAN, "--follow"],
                    connect=lambda: conn)

    out = capsys.readouterr().out
    assert code == 1
    assert "merged #11" in out
    assert "stopped: " in out and f"Task {failed}" in out
    assert cli_env.merges == [11]


@pytest.mark.parametrize("arguments", [
    ["merge", "tsq"],                              # neither a number nor a plan
    ["merge", "tsq", "7", "--plan", PLAN],         # both
    ["merge", "tsq", "7", "--follow"],             # --follow follows a plan
])
def test_the_cli_takes_a_number_or_a_plan_never_both(conn, cli_env, capsys,
                                                    arguments):
    from agentctl import cli

    code = cli.main(arguments, connect=lambda: conn)

    assert code == 2
    assert cli_env.merges == []


if __name__ == "__main__":
    raise SystemExit(pytest.main([os.path.abspath(__file__), "-q"]))
