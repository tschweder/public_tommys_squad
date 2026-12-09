"""tests/test_endpoint_probe.py — the builder probes an endpoint
before the panel saves it.

A save must not reach a Worker unless the endpoint answers a tool request with
the exact parameters the profile will send. Only the builder holds the provider
keys and the panel reaches it only through PostgreSQL, so the probe
is a queue row: the panel inserts it, the trigger on ``endpoint_probes``
notifies ``tomsquad_probe``, the builder's probe thread claims the row with
``FOR UPDATE SKIP LOCKED`` — once, never twice — sends one chat request with one
dummy tool and one best-effort ``GET /models`` with the same key, and writes the
verdict back.

The builder also publishes the *names* of the ``*_API_KEY`` variables it holds
on its heartbeat, so the panel can offer them. A key value never reaches a probe
row, an event or a message: it is read from the environment at request time and
only ever named.

Two things here are fakes: the endpoint (``FakeModel``, on 127.0.0.1) and the
probe itself, in the test that proves the claim is atomic. Everything else —
the queue, the trigger, the roles' grants, the claim — is real.
"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.request
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import builder, db, endpoints, probe  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from planner_panel import probes as panel_probes  # noqa: E402
from _support import _release_debug_sink  # noqa: E402,F401

REPO = Path(__file__).resolve().parent.parent
CATALOG_PATH = REPO / "config" / "providers.yaml"

# The Agent Profile a save is probed for; only the endpoint's settings matter to
# a probe, and the catalog's ``vllm`` entry names no address, so the settings
# below give the FakeModel's.
PROFILE = "testwriter"

# A key *variable* the catalog knows (``vllm``) and one this test invents; the
# values are never real keys and never reach a row.
FAKE_KEY = "sk-not-a-real-key"
UNSET_KEY = "PROBE_TEST_API_KEY"


def _wait_until(predicate, timeout=20.0, step=0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


@pytest.fixture
def providers():
    """Every provider a profile may name: the committed catalog."""
    return endpoints.load_catalog(CATALOG_PATH)


@pytest.fixture
def fake():
    """A scripted OpenAI-compatible endpoint that answers ``ping``."""
    seen = []

    def responder(request):
        seen.append(request)
        return {"tool_calls": [{"name": "ping", "arguments": {"ok": "yes"}}]}

    model = FakeModel(responder)
    model.base_url = model.start()
    model.seen = seen
    try:
        yield model
    finally:
        model.stop()


def settings_for(base_url, model="fake-model", **extra) -> dict:
    """Valid Endpoint Settings for the catalog's ``vllm`` provider."""
    data = {"provider": "vllm", "model": model, "base_url": base_url}
    data.update(extra)
    return data


def insert_pending(conn, settings=None) -> int:
    """One pending probe row, the way the panel inserts it."""
    row = conn.execute(
        "INSERT INTO endpoint_probes (profile, settings, requested_by)"
        " VALUES (%s, %s, 'panel') RETURNING id",
        (PROFILE, Jsonb(settings or settings_for("http://127.0.0.1:1/v1"))),
    ).fetchone()
    conn.commit()
    return row[0]


# --- run_probe: one chat request and one /models request ------------------------


def test_a_good_endpoint_passes_and_lists_the_fakes_models(fake, providers,
                                                           monkeypatch):
    monkeypatch.setenv("VLLM_API_KEY", FAKE_KEY)

    ok, detail, models, _ = probe.run_probe(
        PROFILE, settings_for(fake.base_url), providers=providers)

    assert ok is True
    assert models == ["fake-model"], "the probe lists what GET /models answered"
    assert "fake-model" in detail
    assert FAKE_KEY not in detail
    # One chat request, with the parameters the profile will send: the dummy
    # tool, the endpoint's model, and the provider's own rules (``vllm`` honours
    # tool_choice, so it is sent).
    assert len(fake.seen) == 1
    request = fake.seen[0]
    assert request["model"] == "fake-model"
    assert [tool["function"]["name"] for tool in request["tools"]] == ["ping"]
    assert request["tools"][0]["function"]["parameters"]["properties"] == {
        "ok": {"type": "string"}}
    assert request["tool_choice"] == "auto"
    assert request["messages"] == [
        {"role": "system", "content": "Answer by calling the tool."},
        {"role": "user", "content": "Call ping with ok."},
    ]


def test_a_content_only_reply_is_refused_with_a_warning(fake, providers,
                                                       monkeypatch):
    """A reply with content and no tool call is an answer, and a Worker cannot
    act on it: the probe says so instead of passing it
    (tests/test_probe_capabilities.py)."""
    monkeypatch.setenv("VLLM_API_KEY", FAKE_KEY)
    fake.responder = lambda request: {"content": "pong"}

    ok, detail, models, _ = probe.run_probe(
        PROFILE, settings_for(fake.base_url), providers=providers)

    assert ok is False
    assert detail.startswith(probe.WARNING)
    assert models == ["fake-model"]


def test_a_401_fails_with_auth(fake, providers, monkeypatch):
    monkeypatch.setenv("VLLM_API_KEY", FAKE_KEY)
    fake.responder = lambda request: 401

    ok, detail, models, _ = probe.run_probe(
        PROFILE, settings_for(fake.base_url), providers=providers)

    assert ok is False
    assert "auth" in detail, "a refused endpoint is named by its reason"
    assert models == []
    assert FAKE_KEY not in detail


def test_an_unset_key_variable_fails_without_a_request(providers, monkeypatch):
    """The key is refused before any I/O — naming the variable, never a value."""
    monkeypatch.delenv(UNSET_KEY, raising=False)
    sent = []

    def refuse(*args, **kwargs):
        sent.append(args)
        raise AssertionError("the probe sent a request with no key")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)

    ok, detail, models, _ = probe.run_probe(
        PROFILE, settings_for("http://127.0.0.1:1/v1", api_key_env=UNSET_KEY),
        providers=providers)

    assert ok is False
    assert UNSET_KEY in detail, "the refusal names the variable"
    assert sent == [], "no chat request and no /models request"
    assert models == []


def test_invalid_settings_are_refused_by_name(providers):
    """Validation is the same one the panel uses, and it names the problem."""
    ok, detail, models, _ = probe.run_probe(
        PROFILE, {"provider": "no-such-provider", "model": "fake-model"},
        providers=providers)

    assert ok is False
    assert "no-such-provider" in detail
    assert models == []


# --- the claim is atomic -------------------------------------------------------


def test_a_pending_row_is_claimed_exactly_once_by_two_probe_threads(
        conn, fresh_db, providers):
    probe_id = insert_pending(conn)
    started = threading.Event()
    release = threading.Event()
    calls = []

    def run(profile, settings, *, providers):
        calls.append(profile)
        started.set()
        assert release.wait(30), "the probe was never released"
        return True, "ok", ["fake-model"]

    first = builder.ProbeRunner(lambda: db.connect_dsn(fresh_db), run=run,
                                providers=lambda: providers)
    second = builder.ProbeRunner(lambda: db.connect_dsn(fresh_db), run=run,
                                 providers=lambda: providers)
    connection_a = db.connect_dsn(fresh_db)
    connection_b = db.connect_dsn(fresh_db)
    connection_a.autocommit = True
    connection_b.autocommit = True
    thread = threading.Thread(target=first.run_once, args=(connection_a,),
                              daemon=True)
    try:
        thread.start()
        assert started.wait(30), "the first probe never started"
        # The row is claimed, and locked, by the first thread: the second claim
        # finds nothing pending and never touches the same row.
        assert second.run_once(connection_b) == []
        assert calls == [PROFILE]
    finally:
        release.set()
        thread.join(timeout=30)
        connection_a.close()
        connection_b.close()

    assert calls == [PROFILE], "the row was probed once, not twice"
    assert conn.execute("SELECT state, detail FROM endpoint_probes WHERE id = %s",
                        (probe_id,)).fetchone() == ("passed", "ok")


def test_a_probe_that_raises_leaves_the_row_pending(conn, fresh_db, providers):
    """A probe that dies rolls its claim back: the row is retried, never lost."""
    probe_id = insert_pending(conn)

    def explode(profile, settings, *, providers):
        raise RuntimeError("boom")

    runner = builder.ProbeRunner(lambda: db.connect_dsn(fresh_db), run=explode,
                                 providers=lambda: providers)
    connection = db.connect_dsn(fresh_db)
    connection.autocommit = True
    try:
        # The claim and the write share one transaction, so the failure rolls
        # the claim back — and the row is still there for the next pass.
        with pytest.raises(RuntimeError):
            runner.run_once(connection)
        assert conn.execute("SELECT state FROM endpoint_probes WHERE id = %s",
                            (probe_id,)).fetchone()[0] == "pending"

        # The next pass takes it, and the row is answered.
        retry = builder.ProbeRunner(
            lambda: db.connect_dsn(fresh_db),
            run=lambda profile, settings, *, providers: (True, "ok", ["fake-model"]),
            providers=lambda: providers)
        assert retry.run_once(connection) == [probe_id]
    finally:
        connection.close()

    assert conn.execute("SELECT state, detail FROM endpoint_probes WHERE id = %s",
                        (probe_id,)).fetchone() == ("passed", "ok")


def test_an_expired_pending_row_is_failed(conn, fresh_db, providers):
    """A row no builder ever answered is failed, so the panel stops waiting."""
    probe_id = insert_pending(conn)
    conn.execute("UPDATE endpoint_probes SET requested_at = now() - interval '11 minutes'"
                 " WHERE id = %s", (probe_id,))
    conn.commit()

    runner = builder.ProbeRunner(lambda: db.connect_dsn(fresh_db),
                                 providers=lambda: providers)
    connection = db.connect_dsn(fresh_db)
    connection.autocommit = True
    try:
        assert runner.run_once(connection) == []
    finally:
        connection.close()

    assert conn.execute("SELECT state, detail FROM endpoint_probes WHERE id = %s",
                        (probe_id,)).fetchone() == ("failed", "expired")


# --- the builder publishes the key names, never a value -------------------------


def test_key_names_publishes_names_and_never_a_value(conn, fresh_db, monkeypatch):
    monkeypatch.setenv("WORKER_API_KEY", FAKE_KEY)
    monkeypatch.setenv("VLLM_API_KEY", "another-not-a-real-key")
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo)"
        " VALUES ('probes', 'tommy', 'probes-repo') RETURNING id").fetchone()[0]
    conn.commit()

    supervisor = builder.Builder(lambda: db.connect_dsn(fresh_db),
                                 rescan_interval=60, heartbeat_interval=60)
    beat = db.connect_dsn(fresh_db)
    try:
        supervisor._beat(beat)
        beat.commit()
    finally:
        beat.close()

    names = conn.execute("SELECT key_names FROM builder_status WHERE project_id = %s",
                         (project_id,)).fetchone()[0]
    assert isinstance(names, list)
    assert {"WORKER_API_KEY", "VLLM_API_KEY"} <= set(names)
    assert names == sorted(names)
    assert names == probe.key_names(), "the heartbeat writes what key_names() names"
    for value in (FAKE_KEY, "another-not-a-real-key"):
        assert value not in json.dumps(names), "a key value reached the row"

    # The panel reads the same names from the newest builder_status row.
    assert panel_probes.key_names(conn) == names


def test_key_names_ignores_an_empty_value(monkeypatch):
    monkeypatch.setenv("EMPTY_API_KEY", "")
    monkeypatch.setenv("SET_API_KEY", "not-a-real-key")
    names = probe.key_names()
    assert "SET_API_KEY" in names
    assert "EMPTY_API_KEY" not in names
    assert all(name.endswith("_API_KEY") for name in names)


# --- the roles' grants are the lock --------------------------------------------


def test_the_panel_role_cannot_update_a_probe_and_the_builder_role_cannot_insert_one(
        conn):
    """The panel asks, the builder answers — and nothing else."""
    probe_id = insert_pending(conn)

    conn.execute("SET ROLE tomsquad_panel")
    try:
        with pytest.raises(psycopg.Error):
            conn.execute("UPDATE endpoint_probes SET state = 'passed' WHERE id = %s",
                         (probe_id,))
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")

    conn.execute("SET ROLE tomsquad_builder")
    try:
        with pytest.raises(psycopg.Error):
            conn.execute(
                "INSERT INTO endpoint_probes (profile, settings, requested_by)"
                " VALUES ('testwriter', '{}'::jsonb, 'builder')")
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")

    # The grants each role does need are there: the panel inserts and reads,
    # the builder reads and writes the verdict.
    conn.execute("SET ROLE tomsquad_panel")
    try:
        inserted = conn.execute(
            "INSERT INTO endpoint_probes (profile, settings, requested_by)"
            " VALUES ('testwriter', '{}'::jsonb, 'panel') RETURNING id").fetchone()[0]
        assert conn.execute("SELECT state FROM endpoint_probes WHERE id = %s",
                            (inserted,)).fetchone()[0] == "pending"
        conn.commit()
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")

    conn.execute("SET ROLE tomsquad_builder")
    try:
        assert conn.execute("SELECT profile FROM endpoint_probes WHERE id = %s",
                            (inserted,)).fetchone()[0] == "testwriter"
        assert conn.execute(
            "UPDATE endpoint_probes SET state = 'passed', detail = 'ok',"
            " models = '[]'::jsonb, finished_at = now() WHERE id = %s",
            (inserted,)).rowcount == 1
        conn.commit()
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")

    assert conn.execute("SELECT state FROM endpoint_probes WHERE id = %s",
                        (inserted,)).fetchone()[0] == "passed"


# --- the panel's own half: insert, poll, time out -------------------------------


def test_request_probe_returns_timeout_with_no_builder(conn):
    """With the builder down, a save is refused and says why."""
    answer = panel_probes.request_probe(
        conn, PROFILE, settings_for("http://127.0.0.1:1/v1"), "panel", timeout=0.6)

    assert answer == {"state": "timeout",
                      "detail": "the builder did not answer — is it running?",
                      "models": [], "capabilities": {}}
    row = conn.execute("SELECT profile, requested_by, state, settings"
                       " FROM endpoint_probes").fetchall()
    assert len(row) == 1
    assert row[0][:3] == (PROFILE, "panel", "pending")
    assert row[0][3]["provider"] == "vllm", "the settings are what is probed"


def test_the_panel_asks_the_builder_through_the_queue(conn, fresh_db, fake,
                                                      providers, monkeypatch):
    """The whole channel: a row, a notification, a probe, the answer written back.

    Nothing here calls the builder: the panel inserts a row and polls it, and
    the builder's own thread learns of it from PostgreSQL.
    """
    monkeypatch.setenv("VLLM_API_KEY", FAKE_KEY)
    runner = builder.ProbeRunner(lambda: db.connect_dsn(fresh_db),
                                 providers=lambda: providers, interval=1.0)
    stop = threading.Event()
    thread = threading.Thread(target=runner.run, args=(stop,), daemon=True)
    thread.start()
    try:
        assert _wait_until(lambda: runner.ready, timeout=30), \
            "the probe thread never started listening"
        answer = panel_probes.request_probe(
            conn, PROFILE, settings_for(fake.base_url), "panel", timeout=30)
    finally:
        stop.set()
        thread.join(timeout=30)

    assert answer["state"] == "passed"
    assert answer["models"] == ["fake-model"]
    assert "fake-model" in answer["detail"]
    assert len(fake.seen) == 1, "one chat request, and one /models request"
