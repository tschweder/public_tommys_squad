"""tests/test_merge.py — the merge guard and the human's tool.

No agent merges. `agentctl merge <project> <number>` is the human's
own tool: the only merge request in the code base, sent with the human's token,
after the guard compares every frozen file of the Task's latest execution with
the queue's record.

The forge is a real HTTP server (``ThreadingHTTPServer``) that holds one pull
request and its files and records every request; the queue side runs against a
fresh, migrated throwaway database.
"""

import ast
import hashlib
import json
import os
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import forgejo, merge, queue  # noqa: E402
from _support import start_server  # noqa: E402,F401

REPO = Path(__file__).resolve().parent.parent

OWNER = "tsq-org"
REPO_NAME = "tsq-target"
NUMBER = 7
HEAD_SHA = "a" * 40

PROJECT = {"slug": "tsq", "owner": OWNER, "repo": REPO_NAME, "default_branch": "main"}

# Test-only values; never real credentials.
HUMAN_TOKEN = "human-token-1"


# --- the fake forge --------------------------------------------------------------


class _Forge:
    """One pull request, its files and their content at the head commit."""

    def __init__(self):
        self.pull = {
            "number": NUMBER,
            "state": "open",
            "draft": False,
            "title": f"Task {NUMBER} — thing",
            "body": f"Task {NUMBER} — thing\n\nWorker: 1 of 1\n",
            "head": {"ref": f"task/{NUMBER}", "sha": HEAD_SHA},
            "base": {"ref": "main"},
        }
        self.files = [{"filename": "src/app.py", "status": "modified"}]
        self.contents = {}         # path -> bytes at the head commit
        self.merge_status = 200    # the forge's answer to the one merge request
        self.requests = []         # (method, path, token)
        self.merges = []           # (number, token, body)

    def posts(self):
        return [entry for entry in self.requests if entry[0] == "POST"]


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # keep the test output readable
        pass

    def _record(self, status):
        token = self.headers.get("Authorization", "")
        token = token[6:].strip() if token.startswith("token ") else ""
        self.server.forge.requests.append(
            (self.command, self.path.split("?")[0], token))

    def _send(self, status, payload=None):
        self._record(status)
        body = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_bytes(self, status, content):
        self._record(status)
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        if content:
            self.wfile.write(content)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        return json.loads(raw) if raw else {}

    def do_GET(self):
        forge = self.server.forge
        path = urllib.parse.urlparse(self.path).path.removeprefix("/api/v1")
        if path == f"/repos/{OWNER}/{REPO_NAME}/pulls/{NUMBER}":
            self._send(200, dict(forge.pull))
        elif path == f"/repos/{OWNER}/{REPO_NAME}/pulls/{NUMBER}/files":
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            page = int(query.get("page", ["1"])[0])
            limit = int(query.get("limit", ["50"])[0])
            start = (page - 1) * limit
            self._send(200, [dict(entry) for entry in forge.files[start:start + limit]])
        elif path.startswith(f"/repos/{OWNER}/{REPO_NAME}/raw/"):
            name = path.split("/raw/", 1)[1]
            content = forge.contents.get(urllib.parse.unquote(name))
            if content is None:
                self._send(404, {"message": "no such file at that ref"})
            else:
                self._send_bytes(200, content)
        else:
            self._send(404, {"message": f"fake forge: no GET route {path}"})

    def do_POST(self):
        forge = self.server.forge
        path = urllib.parse.urlparse(self.path).path.removeprefix("/api/v1")
        body = self._body()
        if path == f"/repos/{OWNER}/{REPO_NAME}/pulls/{NUMBER}/merge":
            token = self.headers.get("Authorization", "")
            token = token[6:].strip() if token.startswith("token ") else ""
            forge.merges.append((NUMBER, token, body))
            self._send(forge.merge_status,
                       {"merged": forge.merge_status < 300})
        else:
            self._send(404, {"message": f"fake forge: no POST route {path}"})


@pytest.fixture()
def forge():
    """A running fake forge: ``(state, base_url)``."""
    state = _Forge()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.forge = state
    thread = start_server(server)
    try:
        yield state, f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


@pytest.fixture()
def emits(monkeypatch):
    """Recorded emit() calls, with the real sink still in place."""
    from agentctl import debuglog

    records = []
    original = debuglog.emit

    def sink(component, kind, **fields):
        records.append((component, kind, fields))
        return original(component, kind, **fields)

    monkeypatch.setattr(debuglog, "emit", sink)
    return records


def seed_task(conn, *, number=NUMBER, frozen=None, slug="tsq"):
    """A reviewing Task of one project with ``pr_number`` and its frozen record."""
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch)"
        " VALUES (%s, %s, %s, 'main') RETURNING id",
        (slug, OWNER, REPO_NAME)).fetchone()[0]
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, state, created_by,"
        " pr_number, claim_epoch) VALUES (%s, %s, 'true', 'reviewing', 'planner', %s, 1)"
        " RETURNING id",
        (project_id, f"Task {number} — thing", number)).fetchone()[0]
    if frozen:
        attempt_id = conn.execute(
            "INSERT INTO attempts (task_id, epoch, attempt_no, outcome)"
            " VALUES (%s, 1, 1, 'pass') RETURNING id", (task_id,)).fetchone()[0]
        queue.freeze(conn, task_id, 1, attempt_id, frozen)
    return task_id


def client(url):
    return forgejo.ForgejoClient(url, HUMAN_TOKEN)


# --- the guard's refusals --------------------------------------------------------


def test_a_pull_that_is_not_open_sends_no_merge_request(conn, forge):
    state, url = forge
    state.pull.update(state="closed")
    seed_task(conn)
    with pytest.raises(merge.MergeRefused, match="not open"):
        merge.guard(conn, client(url), PROJECT, NUMBER)
    assert state.merges == []


def test_a_draft_pull_sends_no_merge_request(conn, forge):
    state, url = forge
    state.pull.update(draft=True)
    seed_task(conn)
    with pytest.raises(merge.MergeRefused, match="draft"):
        merge.guard(conn, client(url), PROJECT, NUMBER)
    assert state.merges == []


def test_a_wip_title_sends_no_merge_request(conn, forge):
    """A draft is a title prefix too: failure pulls are drafts."""
    state, url = forge
    state.pull.update(title=f"WIP: Task {NUMBER} — failed thing")
    seed_task(conn)
    with pytest.raises(merge.MergeRefused, match="draft"):
        merge.guard(conn, client(url), PROJECT, NUMBER)
    assert state.merges == []


def test_a__wip__prefix_sends_no_merge_request(conn, forge):
    state, url = forge
    state.pull.update(title=f"[WIP] Task {NUMBER} — failed thing")
    seed_task(conn)
    with pytest.raises(merge.MergeRefused, match="draft"):
        merge.guard(conn, client(url), PROJECT, NUMBER)
    assert state.merges == []


def test_a_pull_that_is_no_task_sends_no_merge_request(conn, forge):
    """The tool merges Task pull requests only — the queue is the authority."""
    state, url = forge
    seed_task(conn, number=8)  # a Task of this project, but not this pull request
    with pytest.raises(merge.MergeRefused, match="not a Task"):
        merge.guard(conn, client(url), PROJECT, NUMBER)
    assert state.merges == []


def test_a_sorry_path_sends_no_merge_request(conn, forge):
    state, url = forge
    state.files = [{"filename": "sorry/reports/7.md", "status": "added"},
                   {"filename": "src/app.py", "status": "modified"}]
    seed_task(conn)
    with pytest.raises(merge.MergeRefused, match=r"sorry/reports/7\.md"):
        merge.guard(conn, client(url), PROJECT, NUMBER)
    assert state.merges == []


def test_a_changed_frozen_file_sends_no_merge_request(conn, forge):
    state, url = forge
    frozen = {"tests/test_core.py": hashlib.sha256(b"original\n").hexdigest()}
    state.files = [{"filename": "tests/test_core.py", "status": "modified"}]
    state.contents = {"tests/test_core.py": b"tampered\n"}
    seed_task(conn, frozen=frozen)
    with pytest.raises(merge.MergeRefused, match="frozen.test.file|differs"):
        merge.guard(conn, client(url), PROJECT, NUMBER)
    assert state.merges == []


def test_a_missing_frozen_file_sends_no_merge_request(conn, forge):
    state, url = forge
    frozen = {"tests/test_core.py": hashlib.sha256(b"original\n").hexdigest()}
    state.files = [{"filename": "src/app.py", "status": "modified"}]
    state.contents = {}  # the frozen file is not at the pull request's head
    seed_task(conn, frozen=frozen)
    with pytest.raises(merge.MergeRefused, match="missing"):
        merge.guard(conn, client(url), PROJECT, NUMBER)
    assert state.merges == []


def test_a_frozen_line_in_the_body_changes_nothing(conn, forge):
    """The frozen set comes from the queue's record, never from the body."""
    state, url = forge
    state.pull.update(body=f"Task {NUMBER} — thing\n\nFrozen: tests/test_core.py\n")
    state.files = [{"filename": "tests/test_core.py", "status": "modified"}]
    state.contents = {"tests/test_core.py": b"whatever\n"}
    seed_task(conn)  # nothing is frozen for this execution
    merge.guard(conn, client(url), PROJECT, NUMBER)


# --- the guard's clean path ------------------------------------------------------


def test_an_unchanged_frozen_file_merges(conn, forge):
    state, url = forge
    content = b"assert True\n"
    frozen = {"tests/test_core.py": hashlib.sha256(content).hexdigest()}
    state.files = [{"filename": "tests/test_core.py", "status": "modified"}]
    state.contents = {"tests/test_core.py": content}
    seed_task(conn, frozen=frozen)
    merge.merge(conn, client(url), PROJECT, NUMBER, token=HUMAN_TOKEN)
    assert state.merges == [(NUMBER, HUMAN_TOKEN, {"Do": "merge"})]


def test_pull_files_reads_every_page(forge):
    """All pages of the files endpoint, not just the first."""
    state, url = forge
    state.files = [{"filename": f"f{index}.py", "status": "modified"}
                   for index in range(60)]
    assert len(client(url).pull_files(OWNER, REPO_NAME, NUMBER)) == 60


# --- the one merge request -------------------------------------------------------


def test_a_clean_pull_sends_exactly_one_merge_request_with_the_token(conn, forge):
    state, url = forge
    seed_task(conn)
    merge.merge(conn, client(url), PROJECT, NUMBER, token=HUMAN_TOKEN)

    assert len(state.merges) == 1
    number, token, body = state.merges[0]
    assert (number, token) == (NUMBER, HUMAN_TOKEN)
    assert body == {"Do": "merge"}
    # the guard's reads carried the same token, and the merge was the only POST
    assert [entry for entry in state.posts()
            if not entry[1].endswith(f"/pulls/{NUMBER}/merge")] == []
    assert all(entry[2] == HUMAN_TOKEN for entry in state.requests)


def test_a_forge_refusal_is_a_refusal(conn, forge):
    state, url = forge
    state.merge_status = 405
    seed_task(conn)
    with pytest.raises(merge.MergeRefused, match="405"):
        merge.merge(conn, client(url), PROJECT, NUMBER, token=HUMAN_TOKEN)
    assert len(state.merges) == 1  # the request was sent, and it was refused


# --- the events ------------------------------------------------------------------


def test_a_refusal_is_recorded(conn, forge, emits):
    state, url = forge
    state.pull.update(draft=True)
    seed_task(conn)
    with pytest.raises(merge.MergeRefused):
        merge.merge(conn, client(url), PROJECT, NUMBER, token=HUMAN_TOKEN)
    refusals = [fields for component, kind, fields in emits
                if (component, kind) == ("merge", "merge.refused")]
    assert refusals and refusals[-1]["number"] == NUMBER
    assert "draft" in refusals[-1]["reason"]


def test_a_merge_is_recorded_with_the_head_sha(conn, forge, emits):
    state, url = forge
    seed_task(conn)
    merge.merge(conn, client(url), PROJECT, NUMBER, token=HUMAN_TOKEN)
    merged = [fields for component, kind, fields in emits
              if (component, kind) == ("merge", "merge.merged")]
    assert merged and merged[-1]["number"] == NUMBER
    assert merged[-1]["head_sha"] == HEAD_SHA


def test_the_token_never_reaches_an_event(conn, forge, emits):
    state, url = forge
    seed_task(conn)
    merge.merge(conn, client(url), PROJECT, NUMBER, token=HUMAN_TOKEN)
    for _, _, fields in emits:
        assert HUMAN_TOKEN not in json.dumps(fields)


# --- the cli ---------------------------------------------------------------------


@pytest.fixture()
def cli_env(forge, monkeypatch):
    """The cli's deployment values: the fake forge is the forge's address inside
    the stack, which the merge tool uses; ``FORGEJO_ROOT_URL`` is only what a
    person opens in a browser."""
    from agentctl import config

    state, url = forge
    monkeypatch.setattr(config, "forgejo_address", lambda: url)
    monkeypatch.setenv("FORGEJO_ROOT_URL", "http://127.0.0.1:9/")
    monkeypatch.setenv("FORGEJO_USER_TOKEN", HUMAN_TOKEN)
    return state


def test_the_cli_merges_with_the_human_token_from_the_environment(conn, cli_env, capsys):
    from agentctl import cli

    seed_task(conn)
    code = cli.main(["merge", "tsq", str(NUMBER)], connect=lambda: conn)
    assert code == 0
    assert f"merged #{NUMBER}" in capsys.readouterr().out
    assert cli_env.merges == [(NUMBER, HUMAN_TOKEN, {"Do": "merge"})]


def test_the_cli_prints_a_refusal_and_exits_nonzero(conn, cli_env, capsys):
    from agentctl import cli

    cli_env.pull.update(draft=True)
    seed_task(conn)
    code = cli.main(["merge", "tsq", str(NUMBER)], connect=lambda: conn)
    assert code == 1
    assert "refused: " in capsys.readouterr().out
    assert cli_env.merges == []


def test_the_cli_refuses_an_unknown_project(conn, cli_env, capsys):
    from agentctl import cli

    seed_task(conn)
    code = cli.main(["merge", "nope", str(NUMBER)], connect=lambda: conn)
    assert code == 1
    assert "refused: " in capsys.readouterr().out
    assert cli_env.merges == []


# --- the static locks ------------------------------------------------------------


def _function_names(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [node.name for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]


def test_no_function_or_method_in_the_forge_client_contains_merge():
    names = _function_names(REPO / "agentctl" / "forgejo.py")
    assert [name for name in names if "merge" in name.lower()] == []


def test_the_only_merge_request_lives_in_the_merge_module():
    offenders = []
    for area in ("agentctl", "planner_panel"):
        for path in sorted((REPO / area).rglob("*.py")):
            if path == REPO / "agentctl" / "merge.py":
                continue
            if "/merge" in path.read_text(encoding="utf-8"):
                offenders.append(path.relative_to(REPO).as_posix())
    assert offenders == []


def test_the_tool_never_reads_the_bot_token():
    text = (REPO / "agentctl" / "merge.py").read_text(encoding="utf-8")
    assert "bot_token" not in text
    assert "BOT_TOKEN" not in text
    assert "secrets" not in text


def test_the_builder_service_holds_no_user_token():
    compose = yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))
    assert "FORGEJO_USER_TOKEN" not in compose["services"]["builder"]["environment"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([os.path.abspath(__file__), "-q"]))
