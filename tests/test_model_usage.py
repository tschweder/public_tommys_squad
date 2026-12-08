"""tests/test_model_usage.py — the tokens each model spent on one
attempt.

An attempt's requests can be served by more than one model,
while ``attempts`` holds one ``model_id`` — the model resolved when the attempt
started — and one pair of token totals. ``model_usage`` is
``{model: [tokens_in, tokens_out]}``, so cost can price each model's tokens by
its own price, and the totals stay the totals. A row written before the column
existed keeps the meaning it had: an empty object, priced by its ``model_id``
exactly as before.

Three things are pinned here, and each is read back from where the system
really keeps it:

- the loop sums the replies per model (the reload pattern: a ``Resolver``
  that serves a different model on the next turn), and the totals equal the
  sums of the per-model counts;
- ``finish_attempt`` writes the column when it is given, and a caller that
  gives none leaves the empty object the migration's default supplies;
- the migration applies to a database that was already at version 11, and the
  rows already in it keep their meaning.

The last two tests read the panel's own answers: metrics' ``models`` and the
Task view's ``model_usage``.
"""

from __future__ import annotations

import http.client
import json
import os
import secrets
import shutil
import sys
from pathlib import Path

import psycopg
import pytest
import yaml
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import config, db, metrics, queue  # noqa: E402
from agentctl.agent.loop import run_worker  # noqa: E402
from agentctl.agent.model import ModelClient  # noqa: E402
from agentctl.sandbox import ExecResult  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from planner_panel import server  # noqa: E402
from _support import _release_debug_sink, start_server  # noqa: E402,F401

REPO = Path(__file__).resolve().parent.parent
CATALOG_PATH = REPO / "config" / "providers.yaml"

# The Agent Profile the loop resolves Endpoint Settings for, and the
# migration — the one this file proves applies to a version-11 database.
PROFILE = "testwriter"
CARD_MIGRATION = "0012_model_usage.sql"

PASSWORD = "panel-pass-123"

# The deployment default, used when a profile has no Endpoint Settings at all.
DEPLOYMENT_BASE = "https://deployment.example.invalid/v1"
DEPLOYMENT_MODEL = "deployment-model"

BRIEFING = "Fix the bug in src/x.py"
ALL_TOOLS = ["read_file", "write_file", "list_dir", "run"]


@pytest.fixture(autouse=True)
def _deployment(monkeypatch):
    """The deployment's own settings and the provider's key name.

    The catalog names the *variable* that holds a provider's key; the key
    itself is a deployment value in the environment, never in a file.
    """
    monkeypatch.setenv("WORKER_BASE_URL", DEPLOYMENT_BASE)
    monkeypatch.setenv("WORKER_MODEL_ID", DEPLOYMENT_MODEL)
    monkeypatch.delenv("WORKER_API_KEY", raising=False)
    monkeypatch.setenv("VLLM_API_KEY", "sk-not-a-real-key")


# --- the tmp deployment: profiles/endpoints/<profile>.yaml ---------------------


def write_endpoint(root, base_url, model) -> Path:
    """Save Endpoint Settings the way the panel does: written, then replaced."""
    directory = Path(root) / "profiles" / "endpoints"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{PROFILE}.yaml"
    temporary = directory / f".{PROFILE}.yaml.new"
    temporary.write_text(yaml.safe_dump(
        {"provider": "vllm", "model": model, "base_url": base_url}),
        encoding="utf-8")
    os.replace(temporary, path)
    return path


def _resolver(root):
    from agentctl import endpoints

    return endpoints.Resolver(root, CATALOG_PATH)


# --- the loop: a scripted Worker, a fake Sandbox ------------------------------


class FakeSandbox:
    """The loop's tool calls, emulated in memory — no Docker in these tests."""

    def __init__(self):
        self.calls = []
        self.files = {}

    def exec(self, command, *, timeout, stdin=None):
        self.calls.append((command, timeout, stdin))
        if "cat > " in command:  # write_file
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


def _reply(content="", tool_calls=None, usage=None):
    return {"content": content,
            "tool_calls": tool_calls or [],
            "usage": usage or {"prompt_tokens": 10, "completion_tokens": 5}}


def _write(path, content):
    return {"name": "write_file", "arguments": {"path": path, "content": content}}


def _profile(tmp_path, *, max_turns=6):
    prompt = tmp_path / "sys.md"
    prompt.write_text("YOU ARE A WORKER", encoding="utf-8")
    return {"name": PROFILE, "stage": "test", "system_prompt": str(prompt),
            "allowed_tools": ALL_TOOLS, "max_turns": max_turns, "timeout": 60}


def _loop(tmp_path, base_url, *, endpoint_for):
    return run_worker(
        sandbox=FakeSandbox(),
        briefing=BRIEFING,
        profile=_profile(tmp_path),
        client=ModelClient(config.ModelSettings(base_url=base_url,
                                                model_id=DEPLOYMENT_MODEL,
                                                api_key=None), timeout=10),
        correlation={"project": 1, "task": 7, "epoch": 2},
        deadline_s=30,
        endpoint_for=endpoint_for,
    )


def test_an_attempt_served_by_two_models_records_each_ones_tokens(tmp_path):
    """The reload pattern: the second turn's request is served by another
    model, and both are recorded with the tokens their own replies carried."""
    resolver = _resolver(tmp_path)
    seen = []
    fake = FakeModel(None)
    base_url = fake.start()

    def responder(request):
        seen.append(request)
        if len(seen) == 1:
            # the human saves new Endpoint Settings between two turns
            write_endpoint(tmp_path, base_url, "second-model")
            return _reply(tool_calls=[_write("a.txt", "a")],
                          usage={"prompt_tokens": 10, "completion_tokens": 5})
        if len(seen) == 2:
            return _reply(tool_calls=[_write("b.txt", "b")],
                          usage={"prompt_tokens": 3, "completion_tokens": 7})
        return _reply(content="done",
                      usage={"prompt_tokens": 1, "completion_tokens": 6})

    try:
        write_endpoint(tmp_path, base_url, "first-model")
        fake.responder = responder
        result = _loop(tmp_path, base_url,
                       endpoint_for=lambda: resolver.resolve(PROFILE))
    finally:
        fake.stop()

    assert [request["model"] for request in seen] == [
        "first-model", "second-model", "second-model"]
    # the first model served turn 1; the second served turns 2 and 3
    assert result.usage == {"first-model": [10, 5], "second-model": [4, 13]}
    # ... and the totals are still the totals
    assert result.tokens_in == 14
    assert result.tokens_out == 18
    assert sum(counts[0] for counts in result.usage.values()) == result.tokens_in
    assert sum(counts[1] for counts in result.usage.values()) == result.tokens_out


def test_one_model_that_served_every_turn_is_named_once(tmp_path):
    """A single-model attempt records its own totals under the one model id."""
    resolver = _resolver(tmp_path)
    seen = []
    fake = FakeModel(None)
    base_url = fake.start()

    def responder(request):
        seen.append(request)
        if len(seen) == 1:
            return _reply(tool_calls=[_write("a.txt", "a")],
                          usage={"prompt_tokens": 4, "completion_tokens": 6})
        return _reply(content="done",
                      usage={"prompt_tokens": 2, "completion_tokens": 3})

    try:
        write_endpoint(tmp_path, base_url, "only-model")
        fake.responder = responder
        result = _loop(tmp_path, base_url,
                       endpoint_for=lambda: resolver.resolve(PROFILE))
    finally:
        fake.stop()

    assert result.usage == {"only-model": [6, 9]}
    assert (result.tokens_in, result.tokens_out) == (6, 9)


# --- the queue: the column the Scheduler writes -------------------------------


def make_project(conn, slug="usage") -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s) RETURNING id",
        (slug, "tommy", f"{slug}-repo"),
    ).fetchone()[0]
    conn.commit()
    return project_id


def make_task(conn, project_id, state="building") -> int:
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, 'a task', 'true', 'planner', %s) RETURNING id",
        (project_id, state),
    ).fetchone()[0]
    conn.commit()
    return task_id


def make_attempt(conn, task_id, *, model_id="small-model", model_usage=None) -> int:
    columns = {"task_id": task_id, "epoch": 1, "attempt_no": 1,
               "outcome": "running", "model_id": model_id}
    if model_usage is not None:
        columns["model_usage"] = Jsonb(model_usage)
    names = ", ".join(columns)
    placeholders = ", ".join(["%s"] * len(columns))
    attempt_id = conn.execute(
        f"INSERT INTO attempts ({names}) VALUES ({placeholders}) RETURNING id",
        tuple(columns.values()),
    ).fetchone()[0]
    conn.commit()
    return attempt_id


def usage_of(conn, attempt_id):
    return conn.execute("SELECT model_usage FROM attempts WHERE id = %s",
                        (attempt_id,)).fetchone()[0]


def test_finish_attempt_writes_the_tokens_per_model(conn):
    task_id = make_task(conn, make_project(conn))
    attempt_id = make_attempt(conn, task_id)

    assert queue.finish_attempt(
        conn, attempt_id, outcome="pass", tokens_in=14, tokens_out=16,
        model_usage={"first-model": [10, 5], "second-model": [4, 9]}) is True

    # One shape, with names: what the queue stores is what the Task view and
    # the cost breakdown hand on, whatever shape the loop counted in.
    assert usage_of(conn, attempt_id) == {
        "first-model": {"tokens_in": 10, "tokens_out": 5},
        "second-model": {"tokens_in": 4, "tokens_out": 9}}


def test_finish_attempt_without_usage_leaves_the_empty_object(conn):
    """Every caller that has no per-model counts — and every row written before
    the column existed — keeps the empty object the migration's default supplies."""
    task_id = make_task(conn, make_project(conn))
    attempt_id = make_attempt(conn, task_id)

    assert queue.finish_attempt(conn, attempt_id, outcome="pass",
                                tokens_in=14, tokens_out=16) is True

    assert usage_of(conn, attempt_id) == {}


# --- the migration on a database that was already at version 11 ----------------


def owner_dsn(database: str) -> str:
    """The owner's DSN for one database, or a skip outside the check service."""
    values = {name: os.environ.get(name) for name in
              ("POSTGRES_HOST", "POSTGRES_USER", "POSTGRES_PASSWORD")}
    missing = [name for name, value in values.items() if not value]
    if missing:
        pytest.skip(f"database tests need {', '.join(missing)} set"
                    " (the check service provides them)")
    return (f"postgresql://{values['POSTGRES_USER']}:{values['POSTGRES_PASSWORD']}"
            f"@{values['POSTGRES_HOST']}:5432/{database}")


@pytest.fixture()
def version_eleven_db(tmp_path, monkeypatch):
    """A throwaway database migrated to version 11, and its migrations directory.

    The directory holds every migration *below* ``model_usage``'s, so that
    file can be added later and applied to a database that already holds rows —
    exactly what ``bootstrap`` does to a live queue. A later migration
    (0013) is left out too: this database is at version 11, and nothing
    above it has run.
    """
    real = Path(db.MIGRATIONS_DIR)
    admin = psycopg.connect(owner_dsn("postgres"), autocommit=True)
    name = f"tomsquad_test_v11_{secrets.token_hex(4)}"
    try:
        admin.execute(f'CREATE DATABASE "{name}"')
    finally:
        admin.close()

    directory = tmp_path / "migrations"
    directory.mkdir()
    for path in db.migration_files():
        if path.name < CARD_MIGRATION:
            shutil.copy(path, directory / path.name)
    monkeypatch.setattr(db, "MIGRATIONS_DIR", directory)
    connection = psycopg.connect(owner_dsn(name))
    db.migrate(connection)
    connection.commit()
    try:
        yield connection, directory, real
    finally:
        connection.close()
        admin = psycopg.connect(owner_dsn("postgres"), autocommit=True)
        try:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
        finally:
            admin.close()


def columns_of(conn, table) -> set:
    return {row[0] for row in conn.execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = 'public' AND table_name = %s", (table,)).fetchall()}


def test_the_migration_applies_on_a_database_at_version_eleven(version_eleven_db):
    connection, directory, real = version_eleven_db
    assert db.schema_version(connection) == 11
    project_id = make_project(connection, slug="v11")
    task_id = make_task(connection, project_id)
    attempt_id = make_attempt(connection, task_id, model_id="before-model")
    assert "model_usage" not in columns_of(connection, "attempts")

    shutil.copy(real / CARD_MIGRATION, directory / CARD_MIGRATION)

    assert db.migrate(connection) == [12]
    assert db.schema_version(connection) == 12
    # The constant names the newest migration; this migration still
    # applies to a database that was already at version 11.
    assert db.EXPECTED_SCHEMA_VERSION == 54
    assert "model_usage" in columns_of(connection, "attempts")
    # the row written before the migration keeps its meaning: no usage, priced
    # by the model_id it recorded
    assert usage_of(connection, attempt_id) == {}
    assert connection.execute(
        "SELECT model_id FROM attempts WHERE id = %s",
        (attempt_id,)).fetchone()[0] == "before-model"


def test_finish_attempt_keeps_the_tokens_of_requests_over_a_price_tier(conn):
    attempt_id = make_attempt(conn, make_task(conn, make_project(conn)))

    queue.finish_attempt(conn, attempt_id, outcome="pass",
                         model_usage={"big-model": [250_000, 900, 150_000, 400]})
    conn.commit()

    assert usage_of(conn, attempt_id) == {"big-model": {
        "tokens_in": 250_000, "tokens_out": 900,
        "tokens_in_above": 150_000, "tokens_out_above": 400}}


def test_the_loop_counts_the_requests_over_a_models_tier_apart(tmp_path):
    """Two requests on one model, one of them with a prompt over the tier the
    deployment's prices name for it: the totals stay the totals, and the tokens
    of the request over the threshold are counted a second time, apart."""
    replies = iter([
        _reply(tool_calls=[_write("a.txt", "a")],
               usage={"prompt_tokens": 90, "completion_tokens": 5}),
        _reply(content="done", usage={"prompt_tokens": 150, "completion_tokens": 7}),
    ])
    fake = FakeModel(lambda request: next(replies))
    base_url = fake.start()
    try:
        result = run_worker(
            sandbox=FakeSandbox(), briefing=BRIEFING, profile=_profile(tmp_path),
            client=ModelClient(config.ModelSettings(
                base_url=base_url, model_id="only-model", api_key=None), timeout=10),
            correlation={"project": 1, "task": 7, "epoch": 2}, deadline_s=30,
            tiers={"only-model": 100})
    finally:
        fake.stop()

    assert result.usage == {"only-model": [240, 12, 150, 7]}
    assert (result.tokens_in, result.tokens_out) == (240, 12)


# --- metrics' "models" and the Task view's "model_usage" -----------------------


def test_metrics_lists_every_model_in_model_usage_falling_back_to_model_id(conn):
    project_id = make_project(conn)
    task_id = make_task(conn, project_id, state="done")
    make_attempt(conn, task_id, model_id="first-model",
                 model_usage={"first-model": [10, 5], "second-model": [4, 9]})
    # an attempt written before the column has no usage: its model_id is the model
    old = make_attempt(conn, task_id, model_id="old-model")
    conn.execute("UPDATE attempts SET model_usage = '{}' WHERE id = %s", (old,))
    conn.commit()

    row = [entry for entry in metrics.task_metrics(conn) if entry["id"] == task_id][0]

    assert row["models"] == ["first-model", "old-model", "second-model"]


@pytest.fixture()
def panel(fresh_db, monkeypatch):
    """The panel server, its deps.db() pointed at the throwaway database."""
    monkeypatch.setattr(config, "db_dsn", lambda role: fresh_db)
    monkeypatch.setenv("PANEL_PASSWORD", PASSWORD)
    httpd = server.build(password=PASSWORD, port=0)
    thread = start_server(httpd)
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _login(port) -> str:
    payload = json.dumps({"password": PASSWORD}).encode()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("POST", "/api/login", body=payload,
                           headers={"Content-Type": "application/json",
                                    "X-Requested-With": "tomsquad"})
        response = connection.getresponse()
        assert response.status == 200
        for name, value in response.getheaders():
            if name.lower() == "set-cookie" and value.startswith("tomsquad_session="):
                return value.split(";")[0]
        raise AssertionError("no session cookie")
    finally:
        connection.close()


def _get(port, path, cookie):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("GET", path, headers={"Cookie": cookie})
        response = connection.getresponse()
        body = response.read()
        return response.status, (json.loads(body) if body else None)
    finally:
        connection.close()


def test_the_task_view_answers_each_attempts_tokens_per_model(panel, conn):
    """The *Panel views* contract's line: ``{model: {"tokens_in",
    "tokens_out"}}`` per attempt, and ``{}`` for a row written before it."""
    project_id = make_project(conn, slug="view")
    task_id = make_task(conn, project_id, state="building")
    served = make_attempt(conn, task_id, model_id="first-model",
                          model_usage={"first-model": [10, 5],
                                       "second-model": [4, 9]})
    old = make_attempt(conn, task_id, model_id="old-model")
    conn.execute("UPDATE attempts SET model_usage = '{}' WHERE id = %s", (old,))
    conn.commit()
    port = panel.server_address[1]

    status, data = _get(port, f"/api/tasks/{task_id}", _login(port))

    assert status == 200
    attempts = {attempt["id"]: attempt
                for execution in data["executions"]
                for attempt in execution["attempts"]}
    assert attempts[served]["model_usage"] == {
        "first-model": {"tokens_in": 10, "tokens_out": 5},
        "second-model": {"tokens_in": 4, "tokens_out": 9}}
    assert attempts[old]["model_usage"] == {}
