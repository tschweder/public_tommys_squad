"""tests/test_probe_capabilities.py — what a probe learns about a model.

Saving an endpoint sends one probe through it. Beside its old verdict — did the
endpoint answer — the probe now records what the model can do, and refuses,
with a warning that names the profile, a model that cannot serve the profile it
is saved for:

- **answered**: the model replied at all;
- **tool call**: it called the one dummy tool, by name, with the argument the
  message asked for — the format the loop reads. A reply in prose, or a call
  with the wrong shape, cannot drive a Worker or the Planner, whose every step
  is a tool call;
- **context**: the window the profile's settings declare, and the one the server
  actually serves where it says so (vLLM's ``max_model_len`` in ``/v1/models``,
  llama.cpp's ``n_ctx`` in ``/props``, Ollama's ``num_ctx`` in ``/api/show``). A
  declaration larger than what is served is refused, and so is a window too
  small for the profile's own prompt and tools plus room for an answer;
- **speed**: how long the probe's request took.

The capabilities are stored in the probe's row and answered to the panel.
The endpoint is a fake on 127.0.0.1; the queue in the last test is real.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import budget, builder, db, endpoints, probe  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from planner_panel import probes as panel_probes  # noqa: E402
from _support import _release_debug_sink  # noqa: E402,F401

REPO = Path(__file__).resolve().parent.parent
CATALOG_PATH = REPO / "config" / "providers.yaml"
WORKER = "testwriter"


@pytest.fixture
def providers():
    return endpoints.load_catalog(CATALOG_PATH)


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv("LOCAL_API_KEY", "placeholder")
    model = FakeModel(lambda request: {
        "tool_calls": [{"name": "ping", "arguments": {"ok": "yes"}}]})
    model.base_url = model.start()
    try:
        yield model
    finally:
        model.stop()


def settings(fake, **extra) -> dict:
    data = {"provider": "local", "model": "fake-model", "base_url": fake.base_url,
            "locality": "local"}
    data.update(extra)
    return data


def examine(profile, data, providers):
    ok, detail, models, capabilities = probe.run_probe(
        profile, data, providers=providers)
    return ok, detail, capabilities


# --- the tool call --------------------------------------------------------------


def test_a_model_that_calls_the_tool_passes_and_says_so(fake, providers):
    ok, detail, capabilities = examine(WORKER, settings(fake), providers)
    assert ok is True, detail
    assert capabilities["answered"] is True
    assert capabilities["tool_call"] == "native"
    assert capabilities["seconds"] >= 0


def test_a_model_that_answers_in_prose_is_refused_for_a_worker(fake, providers):
    fake.responder = lambda request: {"content": "pong"}
    ok, detail, capabilities = examine(WORKER, settings(fake), providers)
    assert ok is False
    assert capabilities["answered"] is True
    assert capabilities["tool_call"] == "none"
    assert detail.startswith("warning:"), detail
    assert WORKER in detail and "tool call" in detail


def test_a_call_in_the_wrong_shape_is_refused(fake, providers):
    fake.responder = lambda request: {
        "tool_calls": [{"name": "ping", "arguments": {"answer": "yes"}}]}
    ok, detail, capabilities = examine(WORKER, settings(fake), providers)
    assert ok is False
    assert capabilities["tool_call"] == "malformed"
    assert "warning:" in detail


# --- the context window ---------------------------------------------------------


def test_vllm_names_what_it_serves_in_its_model_list(fake, providers):
    fake.model_fields = {"max_model_len": 16384}
    ok, detail, capabilities = examine(WORKER, settings(fake), providers)
    assert ok is True, detail
    assert capabilities["context"] == {"declared": None, "served": 16384,
                                       "source": "models"}


def test_llama_cpp_names_what_it_serves_in_its_props(fake, providers):
    fake.routes = {"GET /props": {"default_generation_settings": {"n_ctx": 8192}}}
    ok, detail, capabilities = examine(WORKER, settings(fake), providers)
    assert ok is True, detail
    assert capabilities["context"]["served"] == 8192
    assert capabilities["context"]["source"] == "props"


def test_ollama_names_what_it_serves_in_its_model_parameters(fake, providers):
    fake.routes = {"POST /api/show": {"parameters": "num_ctx                        12288\ntemperature 0.2"}}
    ok, detail, capabilities = examine(WORKER, settings(fake), providers)
    assert ok is True, detail
    assert capabilities["context"]["served"] == 12288
    assert capabilities["context"]["source"] == "ollama"


def test_a_server_that_says_nothing_leaves_the_window_unknown(fake, providers):
    ok, detail, capabilities = examine(WORKER, settings(fake), providers)
    assert ok is True, detail
    assert capabilities["context"]["served"] is None


def test_a_declaration_larger_than_the_server_serves_is_refused(fake, providers):
    fake.routes = {"GET /props": {"default_generation_settings": {"n_ctx": 4096}}}
    ok, detail, capabilities = examine(
        WORKER, settings(fake, context_window=32768), providers)
    assert ok is False
    assert "32768" in detail and "4096" in detail
    assert detail.startswith("warning:")


def test_a_window_too_small_for_the_profile_is_refused(fake, providers):
    needed = budget.profile_floor(WORKER)
    ok, detail, capabilities = examine(
        WORKER, settings(fake, context_window=max(1024, needed - 512),
                         max_output=256), providers)
    assert ok is False
    assert WORKER in detail and str(needed) in detail
    assert capabilities["fits"] is False


def test_the_planner_does_not_fit_a_small_window(fake, providers):
    """The Planner's prompt and its tools alone fill a small model's window."""
    assert budget.profile_floor("planner") > 8192
    fake.routes = {"GET /props": {"default_generation_settings": {"n_ctx": 8192}}}
    ok, detail, capabilities = examine("planner", settings(fake), providers)
    assert ok is False
    assert "planner" in detail


def test_a_window_that_fits_says_how_much_is_left(fake, providers):
    ok, detail, capabilities = examine(
        WORKER, settings(fake, context_window=32768), providers)
    assert ok is True, detail
    assert capabilities["fits"] is True
    assert capabilities["floor"] == budget.profile_floor(WORKER)


# --- the row --------------------------------------------------------------------


def test_the_capabilities_reach_the_row_and_the_panel(conn, fresh_db, providers):
    found = {"answered": True, "tool_call": "native", "seconds": 1.5,
             "context": {"declared": 8192, "served": 8192, "source": "props"},
             "floor": 3000, "fits": True}
    runner = builder.ProbeRunner(
        lambda: db.connect_dsn(fresh_db),
        run=lambda profile, data, *, providers: (True, "answered", ["m"], found),
        providers=lambda: providers)
    probe_id = conn.execute(
        "INSERT INTO endpoint_probes (profile, settings, requested_by)"
        " VALUES (%s, %s, 'panel') RETURNING id",
        (WORKER, Jsonb({"provider": "local", "model": "m"}))).fetchone()[0]
    conn.commit()
    connection = db.connect_dsn(fresh_db)
    connection.autocommit = True
    try:
        assert runner.run_once(connection) == [probe_id]
    finally:
        connection.close()
    assert conn.execute("SELECT capabilities FROM endpoint_probes WHERE id = %s",
                        (probe_id,)).fetchone()[0] == found
    conn.commit()
    assert panel_probes.read_probe(conn, probe_id)["capabilities"] == found


def test_an_older_probe_function_without_capabilities_still_answers(
        conn, fresh_db, providers):
    runner = builder.ProbeRunner(
        lambda: db.connect_dsn(fresh_db),
        run=lambda profile, data, *, providers: (True, "ok", ["m"]),
        providers=lambda: providers)
    probe_id = conn.execute(
        "INSERT INTO endpoint_probes (profile, settings, requested_by)"
        " VALUES (%s, %s, 'panel') RETURNING id",
        (WORKER, Jsonb({"provider": "local", "model": "m"}))).fetchone()[0]
    conn.commit()
    connection = db.connect_dsn(fresh_db)
    connection.autocommit = True
    try:
        assert runner.run_once(connection) == [probe_id]
    finally:
        connection.close()
    assert panel_probes.read_probe(conn, probe_id)["capabilities"] == {}
