"""tests/test_endpoint_reload.py — Endpoint Settings are resolved
before every request.

The loop asks for its profile's Endpoint Settings before *every*
model request, so a save from the panel reaches a running Worker without a
restart. ``endpoints.Resolver`` re-reads a file only when its size, its
modification time or its inode changed, keeps the last good snapshot when a file
is broken, and hands the loop an immutable :class:`endpoints.Endpoint`; a
request in flight keeps the snapshot it started with. Every request event names
the profile, the version, the provider and the model that served it.

The panel writes with ``os.replace``, which is why the resolver keys its cache
on ``st_ino`` as well: a same-size rewrite must still be seen.

Only two things here are fakes: the Workers' model (``FakeModel``, on
127.0.0.1) and the Sandbox's own exec (the loop's tool calls). The last test
runs the real Scheduler against a real bare repository and the queue, and reads
the attempt row PostgreSQL actually holds.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import attempt, carry, config, debuglog, endpoints, queue  # noqa: E402
from agentctl.agent.loop import run_worker  # noqa: E402
from agentctl.agent.model import EndpointRefused, ModelClient  # noqa: E402
from agentctl.builder import Project  # noqa: E402
from agentctl.sandbox import ExecResult  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import _git, _release_debug_sink  # noqa: E402,F401

REPO = Path(__file__).resolve().parent.parent
CATALOG_PATH = REPO / "config" / "providers.yaml"

# The Agent Profile these tests resolve Endpoint Settings for. The committed
# profile is what the Scheduler's own lookup finds; only its *endpoint* lives in
# the tmp tree below.
PROFILE = "testwriter"
# The profile the Scheduler test runs: a report Stage's Worker, so the carry
# needs no Acceptance Command and no test Stage.
CARRY_PROFILE = "reporter"

BRIEFING = "Fix the bug in src/x.py"
ALL_TOOLS = ["read_file", "write_file", "list_dir", "run"]

# The deployment default, which a profile without Endpoint Settings uses.
DEPLOYMENT_BASE = "https://deployment.example.invalid/v1"
DEPLOYMENT_MODEL = "deployment-model"

OWNER = "tommy"
REPO_NAME = "demo"
DEFAULT_BRANCH = "main"


@pytest.fixture(autouse=True)
def _deployment(monkeypatch):
    """The deployment's own settings and the providers' keys.

    A profile with no Endpoint Settings resolves to ``WORKER_*``, and the key a
    provider names is a variable in the deployment's environment — never in a
    file. The key's *name* is all the catalog holds.
    """
    monkeypatch.setenv("WORKER_BASE_URL", DEPLOYMENT_BASE)
    monkeypatch.setenv("WORKER_MODEL_ID", DEPLOYMENT_MODEL)
    monkeypatch.delenv("WORKER_API_KEY", raising=False)
    monkeypatch.setenv("VLLM_API_KEY", "sk-not-a-real-key")


# --- the tmp deployment: profiles/endpoints/<profile>.yaml ---------------------


def _endpoint_data(base_url, model, temperature=None) -> dict:
    """Valid Endpoint Settings for the catalog's ``vllm`` provider.

    ``vllm`` names no public address, so the settings give one — the
    ``FakeModel`` server's — and it honours ``temperature`` always.
    """
    return {"provider": "vllm", "model": model, "base_url": base_url,
            "temperature": temperature}


def write_endpoint(root, data, profile=PROFILE) -> Path:
    """Save Endpoint Settings the way the panel does: written, then replaced."""
    directory = Path(root) / "profiles" / "endpoints"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{profile}.yaml"
    temporary = directory / f".{profile}.yaml.new"
    temporary.write_text(yaml.safe_dump(data), encoding="utf-8")
    os.replace(temporary, path)
    return path


def truncate_endpoint(root, profile=PROFILE) -> Path:
    """Save a half-written file: a valid prefix, truncated mid-flow."""
    directory = Path(root) / "profiles" / "endpoints"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{profile}.yaml"
    temporary = directory / f".{profile}.yaml.new"
    temporary.write_text("provider: vllm\nmodel: [\n", encoding="utf-8")
    os.replace(temporary, path)
    return path


def _resolver(root) -> endpoints.Resolver:
    return endpoints.Resolver(root, CATALOG_PATH)


def _events(monkeypatch) -> list:
    """Every ``emit()``, so a test can assert what the resolver recorded."""
    records = []

    def sink(component, kind, **fields):
        records.append((component, kind, fields))

    monkeypatch.setattr(debuglog, "emit", sink)
    return records


def _of(records, kind) -> list:
    return [fields for _component, emitted, fields in records if emitted == kind]


# --- the loop: a scripted Worker, a fake Sandbox ------------------------------


class FakeSandbox:
    """The loop's tool calls, emulated in memory — no Docker in these tests."""

    def __init__(self):
        self.calls = []
        self.files = {}

    def exec(self, command, *, timeout, stdin=None):
        self.calls.append((command, timeout, stdin))
        if "cat > " in command:  # write_file, guarded or not
            path = command.split("cat > ", 1)[1].strip()
            self.files[path] = stdin or b""
        return ExecResult(0, "ok", False, False)

    def copy_out(self, dest, **kwargs):
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        for path, data in self.files.items():
            target = dest / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)


class _StubSandbox:
    """The one Attempt seam's container, stood in for — still no Docker.

    The seam creates the Sandbox itself, so a test that replaces the
    Worker's loop replaces this too: the export, the briefing, the import and
    the cleanup around it stay the real ones.
    """

    @classmethod
    def create(cls, image, *, name, labels):
        return cls()

    def copy_in(self, src):
        pass

    def copy_out(self, dest):
        pass

    def destroy(self):
        pass


def _reply(content="", tool_calls=None, usage=None):
    return {"content": content,
            "tool_calls": tool_calls or [],
            "usage": usage or {"prompt_tokens": 10, "completion_tokens": 5}}


def _profile(tmp_path, *, name=PROFILE, max_turns=6):
    prompt = tmp_path / "sys.md"
    prompt.write_text("YOU ARE A WORKER", encoding="utf-8")
    return {"name": name, "stage": "test", "system_prompt": str(prompt),
            "allowed_tools": ALL_TOOLS, "max_turns": max_turns, "timeout": 60}


def _settings(base_url=DEPLOYMENT_BASE, model_id=DEPLOYMENT_MODEL):
    return config.ModelSettings(base_url=base_url, model_id=model_id, api_key=None)


def _write(path, content):
    return {"name": "write_file", "arguments": {"path": path, "content": content}}


def _loop(tmp_path, base_url, *, responder, endpoint_for, client=None, sandbox=None):
    return run_worker(
        sandbox=sandbox or FakeSandbox(),
        briefing=BRIEFING,
        profile=_profile(tmp_path),
        client=client or ModelClient(_settings(base_url), timeout=10),
        correlation={"project": 1, "task": 7, "epoch": 2},
        deadline_s=30,
        endpoint_for=endpoint_for,
    )


# --- the resolver -------------------------------------------------------------


def test_an_absent_file_resolves_to_the_deployment_default(tmp_path):
    """A deployment that never opens the Settings tab sees no change."""
    endpoint = _resolver(tmp_path).resolve(PROFILE)
    assert endpoint.profile == PROFILE
    assert endpoint.provider.name == "deployment"
    assert endpoint.model == DEPLOYMENT_MODEL
    assert endpoint.provider.base_url == DEPLOYMENT_BASE
    assert endpoint.version


def test_an_unchanged_file_is_not_re_read(tmp_path, monkeypatch):
    """One ``stat`` per request; the file is read once and then cached."""
    resolver = _resolver(tmp_path)
    write_endpoint(tmp_path, _endpoint_data(DEPLOYMENT_BASE, "first-model"))

    reads = []
    original = endpoints._read_yaml

    def counting(path):
        reads.append(str(path))
        return original(path)

    monkeypatch.setattr(endpoints, "_read_yaml", counting)

    first = resolver.resolve(PROFILE)
    assert reads, "the first resolve reads the files"
    reads.clear()

    for _ in range(5):
        assert resolver.resolve(PROFILE) is first
    assert reads == [], "an unchanged file must cost one stat, not a read"


def test_a_new_version_emits_endpoint_changed(tmp_path, monkeypatch):
    records = _events(monkeypatch)
    resolver = _resolver(tmp_path)
    write_endpoint(tmp_path, _endpoint_data(DEPLOYMENT_BASE, "first-model"))
    first = resolver.resolve(PROFILE)

    write_endpoint(tmp_path, _endpoint_data(DEPLOYMENT_BASE, "second-model"))
    second = resolver.resolve(PROFILE)
    assert second.version != first.version

    changed = _of(records, "endpoint.changed")
    assert len(changed) == 1
    assert changed[0]["profile"] == PROFILE
    assert changed[0]["old_version"] == first.version
    assert changed[0]["new_version"] == second.version
    assert changed[0]["provider"] == "vllm"
    assert changed[0]["model"] == "second-model"

    resolver.resolve(PROFILE)  # the same version again: no second event
    assert len(_of(records, "endpoint.changed")) == 1


def test_a_broken_file_keeps_the_last_good_endpoint(tmp_path, monkeypatch):
    """A half-written save never reaches a request, and says so exactly once."""
    records = _events(monkeypatch)
    resolver = _resolver(tmp_path)
    write_endpoint(tmp_path, _endpoint_data(DEPLOYMENT_BASE, "first-model"))
    good = resolver.resolve(PROFILE)

    truncate_endpoint(tmp_path)
    for _ in range(6):
        endpoint = resolver.resolve(PROFILE)
        assert endpoint.version == good.version
        assert endpoint.model == "first-model"

    invalid = _of(records, "endpoint.invalid")
    assert len(invalid) == 1, "once per changed key, never once per request"
    assert invalid[0]["profile"] == PROFILE
    assert invalid[0]["error"]

    # a later valid write is picked up
    write_endpoint(tmp_path, _endpoint_data(DEPLOYMENT_BASE, "third-model"))
    assert resolver.resolve(PROFILE).model == "third-model"
    assert len(_of(records, "endpoint.invalid")) == 1


def test_a_broken_file_with_no_last_good_serves_the_default(tmp_path, monkeypatch):
    """There never was a good one: the deployment default serves instead."""
    records = _events(monkeypatch)
    resolver = _resolver(tmp_path)
    truncate_endpoint(tmp_path)
    endpoint = resolver.resolve(PROFILE)
    assert endpoint.provider.name == "deployment"
    assert endpoint.model == DEPLOYMENT_MODEL
    assert len(_of(records, "endpoint.invalid")) == 1


def test_a_broken_custom_provider_file_keeps_the_last_good_endpoint(
        tmp_path, monkeypatch):
    """``profiles/endpoints/providers.yaml`` is part of the same snapshot."""
    records = _events(monkeypatch)
    resolver = _resolver(tmp_path)
    write_endpoint(tmp_path, _endpoint_data(DEPLOYMENT_BASE, "first-model"))
    good = resolver.resolve(PROFILE)

    custom = tmp_path / "profiles" / "endpoints" / "providers.yaml"
    custom.write_text("broken: [\n", encoding="utf-8")
    assert resolver.resolve(PROFILE).version == good.version
    assert len(_of(records, "endpoint.invalid")) == 1


# --- the loop resolves before every request -----------------------------------


def test_a_saved_file_reaches_the_next_request(tmp_path):
    """No restart and no new Resolver: the next turn's request carries it."""
    resolver = _resolver(tmp_path)
    seen = []
    fake = FakeModel(None)
    base_url = fake.start()
    try:
        write_endpoint(tmp_path, _endpoint_data(base_url, "first-model", 0.2))

        def responder(request):
            seen.append(request)
            if len(seen) == 1:
                # the human saves new Endpoint Settings between two turns
                write_endpoint(tmp_path, _endpoint_data(base_url, "second-model", 0.7))
                return _reply(tool_calls=[_write("a.txt", "a")])
            if len(seen) == 2:
                return _reply(tool_calls=[_write("b.txt", "b")])
            return _reply(content="done")

        fake.responder = responder
        result = _loop(tmp_path, base_url, responder=responder,
                       endpoint_for=lambda: resolver.resolve(PROFILE))
    finally:
        fake.stop()

    assert [request["model"] for request in seen] == [
        "first-model", "second-model", "second-model"]
    assert seen[0]["temperature"] == 0.2
    assert seen[1]["temperature"] == 0.7
    assert result.models == ["first-model", "second-model"]


def test_a_request_in_flight_keeps_its_snapshot(tmp_path):
    """The snapshot a request started with is not changed under it."""
    resolver = _resolver(tmp_path)
    seen = []
    fake = FakeModel(None)
    base_url = fake.start()
    entered, release = threading.Event(), threading.Event()
    handed = []

    class BlockingClient:
        """The real client, with the first request held open mid-flight."""

        def __init__(self, client):
            self.client = client

        def chat(self, messages, tools, *, endpoint=None):
            handed.append(endpoint)
            if len(handed) == 1:
                entered.set()
                release.wait(timeout=10)
            return self.client.chat(messages, tools, endpoint=endpoint)

    def responder(request):
        seen.append(request)
        if len(seen) == 1:
            return _reply(tool_calls=[_write("a.txt", "a")])
        return _reply(content="done")

    fake.responder = responder
    results = {}

    def worker():
        results["result"] = _loop(
            tmp_path, base_url, responder=responder,
            client=BlockingClient(ModelClient(_settings(base_url), timeout=10)),
            endpoint_for=lambda: resolver.resolve(PROFILE))

    try:
        write_endpoint(tmp_path, _endpoint_data(base_url, "first-model", 0.2))
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        assert entered.wait(timeout=10), "the first request never started"

        # the save lands while that request is in flight
        write_endpoint(tmp_path, _endpoint_data(base_url, "second-model", 0.7))
        release.set()
        thread.join(timeout=30)
    finally:
        release.set()
        fake.stop()

    assert not thread.is_alive()
    assert handed[0].model == "first-model"
    assert seen[0]["model"] == "first-model"
    assert seen[0]["temperature"] == 0.2
    assert seen[1]["model"] == "second-model"
    assert results["result"].models == ["first-model", "second-model"]


def test_the_request_events_name_the_endpoint(tmp_path, monkeypatch):
    """Profile, version, provider and model on every request."""
    records = _events(monkeypatch)
    resolver = _resolver(tmp_path)
    seen = []
    fake = FakeModel(None)
    base_url = fake.start()

    def responder(request):
        seen.append(request)
        if len(seen) == 1:
            return _reply(tool_calls=[_write("a.txt", "a")])
        return _reply(content="done")

    try:
        write_endpoint(tmp_path, _endpoint_data(base_url, "first-model", 0.2))
        served = resolver.resolve(PROFILE)
        fake.responder = responder
        _loop(tmp_path, base_url, responder=responder,
              endpoint_for=lambda: resolver.resolve(PROFILE))
    finally:
        fake.stop()

    for kind in ("model.request", "model.response"):
        named = _of(records, kind)
        assert named, f"no {kind} event was emitted"
        for fields in named:
            assert fields["profile"] == PROFILE
            assert fields["provider"] == "vllm"
            assert fields["model"] == "first-model"
            assert fields["endpoint_version"] == served.version


def test_models_lists_each_serving_model_once_in_first_use_order(tmp_path):
    """The distinct model ids that served the attempt, in first-use order."""
    resolver = _resolver(tmp_path)
    seen = []
    fake = FakeModel(None)
    base_url = fake.start()

    def responder(request):
        seen.append(request)
        if len(seen) == 1:
            return _reply(tool_calls=[_write("a.txt", "a")])
        if len(seen) == 2:
            return _reply(tool_calls=[_write("b.txt", "b")])
        return _reply(content="done")

    try:
        write_endpoint(tmp_path, _endpoint_data(base_url, "first-model", 0.2))
        fake.responder = responder
        result = _loop(tmp_path, base_url, responder=responder,
                       endpoint_for=lambda: resolver.resolve(PROFILE))
    finally:
        fake.stop()

    assert len(seen) == 3
    # one model served all three turns: it is named once, in first-use order
    assert result.models == ["first-model"]


# --- the Scheduler records the resolved model ---------------------------------


class FakeForgejo:
    """The one Forgejo client the failure path needs, in memory."""

    def __init__(self):
        self.pulls = []

    def find_open_pull(self, owner, repo, head):
        return None

    def create_pull(self, owner, repo, *, base, head, title, body):
        pull = {"number": len(self.pulls) + 1, "state": "open", "title": title,
                "body": body, "head": {"ref": head}, "base": {"ref": base},
                "html_url": f"http://forge.test/{owner}/{repo}/pulls/1"}
        self.pulls.append(pull)
        return pull

    def edit_pull(self, owner, repo, number, **fields):
        raise AssertionError("no pull request exists to edit")


@pytest.fixture
def forge_root(tmp_path):
    """``<root>/<owner>/<repo>.git`` — the shape ``deps.forge_url`` prefixes."""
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


def test_the_attempt_row_records_the_resolved_model(conn, forge_root, tmp_path,
                                                    monkeypatch):
    """``start_attempt`` records the profile's resolved model, not ``WORKER_*``.

    The Worker's own dispatch is replaced — this test is about the row the
    Scheduler writes when the attempt starts — and the profile's Endpoint
    Settings name ``second-model`` while the deployment default is
    ``deployment-model``.
    """
    root = tmp_path / "deployment"
    write_endpoint(root, _endpoint_data(DEPLOYMENT_BASE, "second-model"),
                   profile=CARRY_PROFILE)

    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, default_branch)"
        " VALUES ('demo', %s, %s, %s) RETURNING id",
        (OWNER, REPO_NAME, DEFAULT_BRANCH)).fetchone()[0]
    stages = [{"type": "report",
               "workers": [{"profile": CARRY_PROFILE, "paths": []}]}]
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task('demo', 'write the note', 'a goal',"
        " '', %s::jsonb, 0, 'planner')", (json.dumps(stages),)).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()

    row = conn.execute(
        "SELECT id, slug, owner, repo, default_branch, concurrency_limit,"
        " worker_image, protected_paths FROM projects WHERE id = %s",
        (project_id,)).fetchone()
    project = Project(id=row[0], slug=row[1], owner=row[2], repo=row[3],
                      default_branch=row[4], concurrency_limit=row[5],
                      worker_image=row[6], protected_paths=tuple(row[7] or ()))

    deps = carry.Deps(
        engine=config.EngineSettings(),
        forge=FakeForgejo(),
        model=ModelClient(_settings(), timeout=5),
        model_id=DEPLOYMENT_MODEL,
        git_user="tomsquad-bot",
        git_token="not-a-real-token",
        forge_url=str(forge_root),
        root=tmp_path / "checkouts",
        paused=lambda project_id: False,
        clock=time.monotonic,
        endpoints=_resolver(root),
    )

    def refuse(*args, **kwargs):
        raise EndpointRefused("key", "key VLLM_API_KEY is unset or empty")

    # One attempt runs through the Attempt seam, so the refusal is raised
    # inside it — the real ordering, the real cleanup — with only the container
    # standing in, because this test is about the row the Scheduler writes.
    monkeypatch.setattr(attempt, "Sandbox", _StubSandbox)
    monkeypatch.setattr(attempt, "run_worker", refuse)

    claim = queue.claim(conn, project_id, "tester-1", 300, 1)
    assert claim is not None
    assert carry.carry(conn, claim, project, deps) == "failed"

    rows = conn.execute(
        "SELECT model_id, outcome FROM attempts WHERE task_id = %s AND epoch = %s"
        " ORDER BY id", (task_id, claim.epoch)).fetchall()
    assert rows, "the Scheduler recorded no attempt"
    assert {row[0] for row in rows} == {"second-model"}, \
        "the attempt row must name the resolved endpoint's model"
    assert {row[1] for row in rows} == {"infra_error"}
