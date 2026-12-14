"""tests/test_merge_follow.py — the follow-merge: a plan's pull requests, in order.

``agentctl merge <project> --plan <session> [--follow]`` is still the human's
own tool: it sends the one merge request of this code base
(``tests/test_merge.py``) once per Task of a plan, with the human's token, and
each time only after the guard. What it adds is the order and the waiting:

- **Dependency order.** A Task is merged after every Task of the plan it waits
  on, whatever their ids say.
- **Only the plan.** A Task of another plan, or of none, is never merged.
- **Rounds.** Each round reads the plan again, passes over done and cancelled
  Tasks and merges every reviewing Task whose blockers are merged; a ready Task
  does not wait behind unrelated ones still being built.
- **It stops** — after the merges that were ready — at a Task that is failed,
  needs a rebase, is back in draft or waits on a cancelled or failed Task; at a
  pull request the guard refuses (a draft among them); and at a Task whose pull
  request carries something written for the human to read first — an advisory
  Finding or an Independent Review — unless ``--read`` names it.
- **A forge that is busy** (HTTP 405 right after another merge) or out of reach
  is tried again a few times before it stops.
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

# What a person opens in a browser: on the test VM the `cli` service got
# `http://127.0.0.1:3200/`, which inside the container is the container itself.
# Port 9 (discard) answers nothing here either.
BROWSER_URL = "http://127.0.0.1:9/"


# --- the fake forge ---------------------------------------------------------


class _Forge:
    """Several pull requests, each open and clean until a test says otherwise."""

    def __init__(self):
        self.pulls = {}            # number -> pull
        self.merges = []           # numbers, in the order they were merged
        self.tokens = set()        # every token a request carried
        # number -> the forge's answer, default 200: a status, or a list the
        # forge answers in turn (the last one stays). "drop" cuts the connection
        # without an answer; "merge-drop" merges and then cuts it.
        self.merge_status = {}
        self.merge_requests = []   # numbers, every merge request that arrived

    def answer(self, number):
        status = self.merge_status.get(number, 200)
        if isinstance(status, list):
            return status.pop(0) if len(status) > 1 else status[0]
        return status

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
        forge.merge_requests.append(pull["number"])
        status = forge.answer(pull["number"])
        if status in ("drop", "merge-drop"):
            if status == "merge-drop":
                forge.merges.append(pull["number"])
                pull.update(state="closed", merged=True)
            self.close_connection = True       # no answer at all
            return
        if status < 300:
            forge.merges.append(pull["number"])
            pull.update(state="closed", merged=True)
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
         reviewer=False, released=True) -> int:
    """One Task of the plan, in ``state``, with its pull request number.

    ``released`` says whether the Task was ever released: a parked Task that
    was is back in draft, one that never was is a draft the human may release.
    """
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, state, created_by,"
        " pr_number, claim_epoch, planner_session, released_at)"
        " VALUES (%s, 'a task', 'true', %s, 'planner', %s, 1, %s,"
        " CASE WHEN %s THEN now() END) RETURNING id",
        (project_id, state, pull, plan, released)).fetchone()[0]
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


@pytest.mark.parametrize("stuck", ["failed", "needs_rebase", "parked"])
def test_it_stops_at_a_task_that_will_not_come_and_merges_nothing_after(
        conn, forge, stuck, emits):
    """A parked Task here was released before: it is back in draft."""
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
    """A refusal that does not pass by itself is not tried again."""
    state, client = forge
    pid = project(conn)
    first = task(conn, pid, pull=11)
    second = task(conn, pid, pull=12)
    waits_on(conn, second, first)
    state.open(11)
    state.open(12)
    state.merge_status[11] = 403

    merged, stopped, _ = follow(conn, client)       # `sleep` raises if called

    assert merged is None and "403" in stopped
    assert state.merges == [] and state.merge_requests == [11]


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


def test_a_reported_regression_is_read_by_the_human_first(conn, forge):
    # Task 110 of the bmd run broke two tests of Task 109 and nobody saw it:
    # under `advisory` the whole suite now names them, and the follow-merge
    # stops there like at a Finding until the human says they read it.
    state, client = forge
    pid = project(conn)
    regressed = task(conn, pid, pull=11)
    names = ["tests/test_waehrung.py::test_documenttype_creditmemo[4p3]",
             "tests/test_waehrung.py::test_waehrung_in_jeder_fassung[4p3]"]
    conn.execute(
        "INSERT INTO attempts (task_id, epoch, attempt_no, outcome, evidence)"
        " VALUES (%s, 1, 1, 'pass', %s)",
        (regressed, Jsonb({"findings": [], "regression": {
            "mode": "advisory", "count": 2, "tests": names}})))
    conn.commit()
    state.open(11)

    merged, stopped, _ = follow(conn, client)

    assert merged is None
    assert f"Task {regressed}" in stopped and "reported regression" in stopped
    assert names[0] in stopped
    assert state.merges == []

    merged, stopped, _ = follow(conn, client, read={regressed})

    assert stopped is None and merged == [11]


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
    """The cli's deployment values: the forge at its address inside the stack
    (``config.forgejo_address``), the browser's address a dead loopback port —
    the `cli` service's ``FORGEJO_ROOT_URL`` names the host, not the forge."""
    from agentctl import config

    state, client = forge
    monkeypatch.setattr(config, "forgejo_address", lambda: client.base)
    monkeypatch.setenv("FORGEJO_ROOT_URL", BROWSER_URL)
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



# --- the run of 2026-12-13 (bmd-v2): six ways the follow-merge failed --------
#
# Each case below is one of them, from `vm/squad/follow-*.log` and
# `vm/owner_follow.py` of that run; the docstring names the evidence.


def test_1_a_cancelled_task_is_passed_over_and_its_replacement_merged(
        conn, forge):
    """owner-follow-1.log: wave 2 was re-cut — Task 111 and 116 cancelled, 117
    filed as a replacement. The old follow-merge stopped at a cancelled Task
    of the plan ("is cancelled — nothing after it is merged"), so the operator
    replaced it with `owner_follow.py` (eingriffe.jsonl 20:53:11, "the
    follow-merge stops at a cancelled Task of the plan")."""
    state, client = forge
    pid = project(conn)
    cancelled = task(conn, pid, state="cancelled", pull=37)
    ready = task(conn, pid, pull=38)
    task(conn, pid, state="cancelled")                 # never built at all
    replacement = task(conn, pid, pull=43)
    after = task(conn, pid, pull=44)
    waits_on(conn, after, replacement)
    for number in (37, 38, 43, 44):
        state.open(number)

    merged, stopped, lines = follow(conn, client)

    assert (merged, stopped) == ([38, 43, 44], None)
    assert state.merges == [38, 43, 44]
    assert any(f"Task {cancelled}" in line and "cancelled" in line
               for line in lines)
    assert ready and after


def test_1_a_task_waiting_on_a_cancelled_one_stops_it_after_the_ready_ones(
        conn, forge, emits):
    """Task 113 waited two hours on cancelled 111 (package 1's stall): that
    never passes by itself, so it is a stop — after what is ready now."""
    state, client = forge
    pid = project(conn)
    cancelled = task(conn, pid, state="cancelled")
    stalled = task(conn, pid, state="queued")
    waits_on(conn, stalled, cancelled)
    task(conn, pid, pull=21)
    state.open(21)

    merged, stopped, _ = follow(conn, client, wait=True)   # `sleep` raises

    assert merged is None
    assert f"Task {stalled}" in stopped and f"Task {cancelled}" in stopped
    assert "cancelled" in stopped
    assert state.merges == [21]
    stops = [fields for _, kind, fields in emits if kind == "merge.follow_stopped"]
    assert stops[-1]["task"] == stalled and stops[-1]["merged"] == [21]


def test_2_a_reviewed_pull_request_merged_by_hand_is_passed_over(conn, forge):
    """follow-7.log: the human read Task 96's Independent Review and merged
    #14 by hand (eingriffe.jsonl 17:44:08); the follow-merge started two
    seconds later stopped at the same Review again, because it asked "read it
    first" before "merged already" and the builder had not marked 96 done."""
    state, client = forge
    pid = project(conn)
    reviewed = task(conn, pid, pull=14, reviewer=True)
    finding(conn, reviewed)
    after = task(conn, pid, pull=15)
    waits_on(conn, after, reviewed)
    state.open(14, state="closed", merged=True)
    state.open(15)

    merged, stopped, lines = follow(conn, client)

    assert (merged, stopped) == ([15], None)
    assert state.merges == [15] and state.merge_requests == [15]
    assert any("#14" in line and "merged already" in line for line in lines)


def test_3_a_405_right_after_another_merge_is_tried_again(conn, forge):
    """follow-9.log and follow-13.log: "merged #18 (Task 99)", then "the forge
    refused the merge of pull #16: HTTP 405" — Forgejo re-checking #16's
    mergeability after #18 landed. A start seconds later went through."""
    state, client = forge
    pid = project(conn)
    task(conn, pid, pull=18)
    task(conn, pid, pull=16)
    state.open(18)
    state.open(16)
    state.merge_status[16] = [405, 200]
    waited = []

    merged, stopped, lines = follow(conn, client, sleep=waited.append, retry_s=4)

    assert (merged, stopped) == ([18, 16], None)
    assert state.merges == [18, 16]
    assert state.merge_requests.count(16) == 2
    assert waited == [4]
    assert any("405" in line and "again" in line for line in lines)


def test_3_a_405_that_stays_stops_it_after_a_few_tries(conn, forge, emits):
    state, client = forge
    pid = project(conn)
    stuck = task(conn, pid, pull=17)
    state.open(17)
    state.merge_status[17] = 405
    waited = []

    merged, stopped, _ = follow(conn, client, sleep=waited.append)

    assert merged is None
    assert "405" in stopped and "#17" in stopped
    assert state.merges == []
    assert state.merge_requests == [17] * (merge.MERGE_RETRIES + 1)
    assert waited == [merge.MERGE_RETRY_S] * merge.MERGE_RETRIES
    stops = [fields for _, kind, fields in emits if kind == "merge.follow_stopped"]
    assert stops[-1]["task"] == stuck


def test_3_a_lost_connection_is_tried_again(conn, forge):
    state, client = forge
    pid = project(conn)
    task(conn, pid, pull=11)
    state.open(11)
    state.merge_status[11] = ["drop", 200]

    merged, stopped, _ = follow(conn, client, sleep=lambda _s: None)

    assert (merged, stopped) == ([11], None)
    assert state.merge_requests == [11, 11]


def test_3_a_merge_whose_answer_was_lost_is_not_sent_again(conn, forge):
    """The forge merged and the answer never arrived: the next try finds the
    pull request merged and sends nothing more."""
    state, client = forge
    pid = project(conn)
    task(conn, pid, pull=11)
    state.open(11)
    state.merge_status[11] = "merge-drop"

    merged, stopped, _ = follow(conn, client, sleep=lambda _s: None)

    assert (merged, stopped) == ([11], None)
    assert state.merge_requests == [11]


def test_4_a_ready_task_is_not_held_behind_earlier_unready_ones(conn, forge):
    """Task 106 was reviewing and waited on nothing, but the old follow-merge
    walked strictly in order and kept it behind 101 to 105 while those were
    still being built."""
    state, client = forge
    pid = project(conn)
    chain = [task(conn, pid, state="building" if n == 0 else "queued")
             for n in range(5)]
    for blocker, blocked in zip(chain, chain[1:]):
        waits_on(conn, blocked, blocker)
    task(conn, pid, pull=106)
    state.open(106)

    merged, stopped, _ = follow(conn, client)       # `sleep` raises if called

    assert merged is None
    assert f"Task {chain[0]}" in stopped and "building" in stopped
    assert state.merges == [106]


def test_4_with_follow_each_task_is_merged_when_it_is_ready(conn, forge):
    state, client = forge
    pid = project(conn)
    slow = task(conn, pid, state="building")
    after = task(conn, pid, state="queued")
    waits_on(conn, after, slow)
    task(conn, pid, pull=30)
    state.open(30)
    script = iter([
        lambda: (state.open(31), set_state(conn, slow, "reviewing", pull=31)),
        lambda: (set_state(conn, slow, "done"), set_state(conn, after, "claimed"),
                 set_state(conn, after, "building")),
        lambda: (state.open(32), set_state(conn, after, "reviewing", pull=32)),
    ])
    merges_at_sleep = []

    def builder(_seconds):
        merges_at_sleep.append(list(state.merges))
        next(script)()

    merged, stopped, _ = follow(conn, client, wait=True, sleep=builder)

    assert (merged, stopped) == ([30, 31, 32], None)
    assert merges_at_sleep == [[30], [30, 31], [30, 31]]


def test_5_a_task_filed_while_it_waits_is_merged_too(conn, forge):
    """The old follow-merge read the plan once at its start; a Task the Planner
    filed during the run was unknown to it. A new draft is waited for: the
    human may approve and release it."""
    state, client = forge
    pid = project(conn)
    first = task(conn, pid, state="building")
    filed = []

    def file_one():
        filed.append(task(conn, pid, state="parked", released=False))

    script = iter([
        file_one,
        lambda: (state.open(11), set_state(conn, first, "reviewing", pull=11)),
        lambda: set_state(conn, filed[0], "queued"),
        lambda: (set_state(conn, filed[0], "claimed"),
                 set_state(conn, filed[0], "building"),
                 state.open(12), set_state(conn, filed[0], "reviewing", pull=12)),
    ])
    lines = []
    merged, stopped, _ = follow(conn, client, wait=True, say=lines.append,
                                sleep=lambda _s: next(script)())

    assert (merged, stopped) == ([11, 12], None)
    assert any(f"Task {filed[0]}" in line and "draft" in line for line in lines)


def test_5_a_task_back_in_draft_still_stops_it(conn, forge):
    state, client = forge
    pid = project(conn)
    first = task(conn, pid, state="queued")

    def park_again(_seconds):
        set_state(conn, first, "parked")

    merged, stopped, _ = follow(conn, client, wait=True, sleep=park_again)

    assert merged is None
    assert f"Task {first}" in stopped and "parked" in stopped


def test_6_its_lines_reach_a_pipe_while_it_runs(conn, cli_env, monkeypatch):
    """Run without a terminal (`docker compose run -T … > follow-N.log`), the
    old follow-merge's lines arrived when it ended: Python buffers stdout
    that is not a terminal. Each line is out before the next wait."""
    import io

    from agentctl import cli

    class Pipe(io.RawIOBase):
        def __init__(self):
            self.data = b""

        def writable(self):
            return True

        def write(self, chunk):
            self.data += bytes(chunk)
            return len(chunk)

    pipe = Pipe()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(
        io.BufferedWriter(pipe, buffer_size=1 << 16), encoding="utf-8"))
    pid = project(conn)
    task(conn, pid, pull=11)
    second = task(conn, pid, state="building")
    cli_env.open(11)
    seen = []

    def builder(_seconds):
        seen.append(pipe.data.decode())
        cli_env.open(12)
        set_state(conn, second, "reviewing", pull=12)

    monkeypatch.setattr(merge, "_pause", builder)

    code = cli.main(["merge", "tsq", "--plan", PLAN, "--follow"],
                    connect=lambda: conn)

    assert code == 0
    assert "merged #11" in seen[0] and f"waiting: Task {second}" in seen[0]
    assert "the plan is merged" in pipe.data.decode()


# --- the forge's address ------------------------------------------------------


def test_the_plain_merge_reaches_the_forge_with_a_loopback_root_url(
        conn, cli_env, capsys):
    """On the test VM `cli merge bmd2 14` answered "Connection refused": the
    `cli` service's FORGEJO_ROOT_URL is the host's `http://127.0.0.1:3200/`,
    and inside the container that is the container. The merge tool talks to
    the forge at its address inside the stack, as the builder does."""
    from agentctl import cli

    assert BROWSER_URL.startswith("http://127.0.0.1")
    pid = project(conn)
    task(conn, pid, pull=14)
    cli_env.open(14)

    code = cli.main(["merge", "tsq", "14"], connect=lambda: conn)

    assert code == 0 and cli_env.merges == [14]
    assert "merged #14" in capsys.readouterr().out


def test_the_merge_tool_reads_the_internal_address_from_config(monkeypatch):
    from agentctl import cli, config

    monkeypatch.setenv("FORGEJO_ROOT_URL", BROWSER_URL)
    assert cli._forge_url() == config.forgejo_address() == "http://forgejo:3000"


# --- --read: "I have read these" ---------------------------------------------


def test_read_lets_it_merge_a_reviewed_task_itself(conn, forge, emits):
    """Task 103's Independent Review (follow-10) took two actions: a merge by
    hand and a new start. With `--read` it takes one."""
    state, client = forge
    pid = project(conn)
    reviewed = task(conn, pid, pull=22, reviewer=True)
    flagged = task(conn, pid, pull=19)
    finding(conn, flagged)
    after = task(conn, pid, pull=23)
    waits_on(conn, after, reviewed)
    for number in (19, 22, 23):
        state.open(number)

    merged, stopped, _ = follow(conn, client, read={reviewed, flagged})

    assert (merged, stopped) == ([22, 19, 23], None)
    assert state.merges == [22, 19, 23]
    marks = [fields for _, kind, fields in emits if kind == "merge.follow_read"]
    assert {(m["task"], m["number"]) for m in marks} == {(reviewed, 22), (flagged, 19)}
    assert {tuple(m["read"]) for m in marks} == {("an Independent Review",),
                                                ("advisory Findings",)}
    started = [fields for _, kind, fields in emits if kind == "merge.follow_started"]
    assert started[-1]["read"] == sorted([reviewed, flagged])


def test_read_covers_only_the_tasks_it_names(conn, forge):
    state, client = forge
    pid = project(conn)
    reviewed = task(conn, pid, pull=22, reviewer=True)
    other = task(conn, pid, pull=26, reviewer=True)
    state.open(22)
    state.open(26)

    merged, stopped, _ = follow(conn, client, read={reviewed})

    assert merged is None
    assert f"Task {other}" in stopped and "Independent Review" in stopped
    assert f"--read {other}" in stopped
    assert state.merges == [22]


def test_read_lapses_when_the_task_is_built_again(conn, forge):
    """The mark is for the Review the human read: a Task built again in the
    meantime carries a new one."""
    state, client = forge
    pid = project(conn)
    reviewed = task(conn, pid, state="building", reviewer=True)

    def rebuilt(_seconds):
        conn.execute("UPDATE tasks SET claim_epoch = 2 WHERE id = %s", (reviewed,))
        state.open(22)
        set_state(conn, reviewed, "reviewing", pull=22)

    merged, stopped, _ = follow(conn, client, wait=True, read={reviewed},
                                sleep=rebuilt)

    assert merged is None and "Independent Review" in stopped
    assert "built again" in stopped
    assert state.merges == []


def test_read_of_a_task_outside_the_plan_is_refused(conn, forge):
    state, client = forge
    pid = project(conn)
    task(conn, pid, pull=11)
    outside = task(conn, pid, pull=12, plan=OTHER_PLAN, reviewer=True)
    state.open(11)
    state.open(12)

    merged, stopped, _ = follow(conn, client, read={outside})

    assert merged is None and f"Task {outside}" in stopped
    assert "not of this plan" in stopped
    assert state.merges == []


def test_the_cli_takes_read_and_names_the_page_to_read(conn, db_connect, cli_env,
                                                       capsys):
    from agentctl import cli

    pid = project(conn)
    reviewed = task(conn, pid, pull=22, reviewer=True)
    other = task(conn, pid, pull=26, reviewer=True)
    cli_env.open(22)
    cli_env.open(26)

    code = cli.main(["merge", "tsq", "--plan", PLAN, "--read", str(reviewed)],
                    connect=db_connect)

    out = capsys.readouterr().out
    assert code == 1 and cli_env.merges == [22]
    assert f"Task {other}" in out
    assert f"{BROWSER_URL}{OWNER}/{REPO_NAME}/pulls/26" in out
    assert HUMAN_TOKEN not in out

    code = cli.main(["merge", "tsq", "--plan", PLAN, "--read",
                     f"{reviewed},{other}"], connect=db_connect)
    assert code == 0 and cli_env.merges == [22, 26]


@pytest.mark.parametrize("arguments", [
    ["merge", "tsq", "7", "--read", "5"],          # --read goes with a plan
    ["merge", "tsq", "--plan", PLAN, "--read", "five"],
    ["merge", "tsq", "--plan", PLAN, "--read", "5,,6"],
])
def test_the_cli_refuses_a_read_it_cannot_take(conn, cli_env, arguments):
    from agentctl import cli

    assert cli.main(arguments, connect=lambda: conn) == 2
    assert cli_env.merges == []


def test_the_token_is_in_no_event_and_no_line_through_retries_and_reads(
        conn, forge, emits):
    state, client = forge
    pid = project(conn)
    reviewed = task(conn, pid, pull=11, reviewer=True)
    task(conn, pid, pull=12)
    state.open(11)
    state.open(12)
    state.merge_status[12] = [405, "drop", 405]

    merged, stopped, lines = follow(conn, client, read={reviewed},
                                    sleep=lambda _s: None)

    assert stopped and state.merges == [11]
    for _, _, fields in emits:
        assert HUMAN_TOKEN not in json.dumps(fields, default=str)
    assert HUMAN_TOKEN not in "\n".join(lines) + stopped


if __name__ == "__main__":
    raise SystemExit(pytest.main([os.path.abspath(__file__), "-q"]))
