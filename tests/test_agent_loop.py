"""tests/test_agent_loop.py — the agent loop in the builder.

The loop runs in the builder: it calls the model endpoint with
the builder's own credential and puts every tool call in the Sandbox. The
endpoint, the key and the transcript never reach the Sandbox. A scripted
FakeModel serves OpenAI-compatible replies; a fake Sandbox records every
exec; the Docker test proves the same Worker against a real Sandbox.

The loop bounds what it keeps: a tool result is capped, old tool results are
aged into one-line stubs only when the context window forces it, a repeated
call or a repeated `run` failure ends the attempt as `stalled`, and the builder's watchdog destroys an
attempt's Sandbox past its deadline and on lease loss.
"""

import copy
import json
import os
import re
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import builder, carry, config, debuglog, endpoints, sandbox  # noqa: E402
from agentctl.agent import loop  # noqa: E402
from agentctl.agent import model as model_mod  # noqa: E402
from agentctl.agent.history import estimate_tokens  # noqa: E402
from agentctl.agent.model import (EndpointRefused, InfraError, ModelError,  # noqa: E402
                                  ModelClient, Reply)
from agentctl.budget import OUTPUT_RESERVE  # noqa: E402
from agentctl.agent.tools import execute  # noqa: E402
from agentctl.carry import Deps  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from agentctl.sandbox import ExecResult  # noqa: E402
from _support import requires_docker  # noqa: E402,F401

REPO = Path(__file__).resolve().parent.parent
ALL_TOOLS = ["read_file", "write_file", "list_dir", "run"]
BRIEFING = "Fix the bug in src/x.py"

# What the run tool puts in front of every command, so a Worker can run the
# Acceptance Command exactly as its briefing shows it.
TOMSQUAD_PREFIX = ("mkdir -p /tmp/tomsquad"
                   " && export TOMSQUAD_JUNIT=/tmp/tomsquad/junit.xml && ")

# The guarded write_file command: the same `cat >` as before, behind a
# shell test for the path's existence. The path is quoted twice by the tool.
GUARDED_WRITE = re.compile(r"if \[ -e (\S+) \]; then echo \S+; exit \d+; else cat > \1; fi")


class FakeSandbox:
    """Records every exec call and emulates the tools' commands in memory."""

    def __init__(self):
        self.calls = []  # (command, timeout, stdin)
        self.files = {}

    def exec(self, command, *, timeout, stdin=None):
        self.calls.append((command, timeout, stdin))
        if command.startswith(TOMSQUAD_PREFIX):  # the run tool's prefix
            command = command[len(TOMSQUAD_PREFIX):]
        guarded = GUARDED_WRITE.search(command)
        if guarded is not None:  # A blind overwrite writes nothing
            path = guarded.group(1)
            if path in self.files:
                return ExecResult(3, "tomsquad:refused", False, False)
            self.files[path] = stdin or b""
            return ExecResult(0, "ok", False, False)
        if "&& cat > " in command and command.startswith("mkdir -p "):
            path = command.split("&& cat > ", 1)[1].strip()
            self.files[path] = stdin or b""
            return ExecResult(0, "ok", False, False)
        if command.startswith("cat > "):
            path = command[len("cat > "):].strip()
            self.files[path] = stdin or b""
            return ExecResult(0, "ok", False, False)
        if command.startswith("boom"):  # the same failure, whatever the command
            return ExecResult(2, "the same failure", False, False)
        if command.startswith("cat "):
            path = command[len("cat "):].strip()
            data = self.files.get(path)
            if data is None:
                return ExecResult(1, f"cat: {path}: No such file", False, False)
            return ExecResult(0, data.decode("utf-8", "replace"), False, False)
        if command.startswith("mkdir -p "):
            return ExecResult(0, "", False, False)
        if command.startswith("ls"):
            return ExecResult(0, "src", False, False)
        return ExecResult(0, command, False, False)

    def copy_out(self, dest, **kwargs):
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        for path, data in self.files.items():
            target = dest / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)


def _reply(content="", tool_calls=None, usage=None):
    """A responder body in FakeModel's simplified shape."""
    return {
        "content": content,
        "tool_calls": tool_calls or [],
        "usage": usage or {"prompt_tokens": 10, "completion_tokens": 5},
    }


def _profile(tmp_path, *, max_turns=4, allowed_tools=None):
    prompt = tmp_path / "sys.md"
    prompt.write_text("YOU ARE A WORKER", encoding="utf-8")
    return {
        "name": "test-profile",
        "stage": "test",
        "system_prompt": str(prompt),
        "allowed_tools": allowed_tools if allowed_tools is not None else ALL_TOOLS,
        "max_turns": max_turns,
        "timeout": 60,
    }


def _settings(base_url, api_key=None):
    from agentctl.config import ModelSettings

    return ModelSettings(base_url=base_url, model_id="fake-model", api_key=api_key)


def _run(tmp_path, responder, *, deadline_s=30, sandbox=None, api_key=None,
         profile=None):
    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        from agentctl.agent.loop import run_worker

        return run_worker(
            sandbox=sandbox or FakeSandbox(),
            briefing=BRIEFING,
            profile=profile or _profile(tmp_path),
            client=ModelClient(_settings(base_url, api_key=None if api_key is None
                                         else "sk-supersecret-key"), timeout=10),
            correlation={"project": 1, "task": 7, "epoch": 2},
            deadline_s=deadline_s,
        ), base_url
    finally:
        fake.stop()


def _wait_until(predicate, timeout=5.0, step=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


# --- the loop against the scripted model --------------------------------------


def test_write_then_done(tmp_path):
    state = {"n": 0}

    def responder(request):
        state["n"] = state.get("n", 0) + 1
        if state["n"] == 1:
            return _reply(tool_calls=[{"name": "write_file",
                                       "arguments": {"path": "src/x.py",
                                                     "content": "print(1)\n"}}])
        return _reply(content="wrote the file")

    box = FakeSandbox()
    result, _ = _run(tmp_path, responder, sandbox=box)
    assert result.stop_reason == "done" and result.finished is True
    assert result.turns == 2
    assert box.files.get("src/x.py") == b"print(1)\n"
    assert any("src/x.py" in command for command, _t, _s in box.calls)
    assert state["n"] == 2  # one tool round, then the final answer


def test_absolute_and_dotdot_paths_are_refused(tmp_path):
    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        if responder.n == 1:
            return _reply(tool_calls=[
                {"name": "read_file", "arguments": {"path": "/etc/passwd"}},
                {"name": "read_file", "arguments": {"path": "../x.py"}},
            ])
        return _reply(content="done trying")

    box = FakeSandbox()
    result, _ = _run(tmp_path, responder, sandbox=box)
    assert result.stop_reason == "done"
    assert box.calls == []  # the Sandbox was never touched


def test_unknown_tool_is_an_error_string(tmp_path):
    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        if responder.n == 1:
            return _reply(tool_calls=[{"name": "deploy", "arguments": {}}])
        return _reply(content="ok")

    box = FakeSandbox()
    result, _ = _run(tmp_path, responder, sandbox=box)
    assert result.stop_reason == "done"
    assert box.calls == []


# --- the profile's tools are a capability, not an advertisement -------

# The one-line refusal an unoffered call gets, whatever the name: a known tool
# outside the profile's list is refused exactly like a name no tool answers to.
FORBIDDEN_RUN = "refused: tool 'run' was not offered by this profile"


def test_a_forbidden_run_is_refused_without_touching_the_sandbox(tmp_path,
                                                                monkeypatch):
    """The profile offers only read_file; a returned `run` never executes."""
    emitted = []
    monkeypatch.setattr(
        debuglog, "emit",
        lambda component, kind, **fields: emitted.append((component, kind, fields)))
    seen = []

    def responder(request):
        seen.append(request)
        if len(seen) == 1:
            return _reply(tool_calls=[{"name": "run",
                                       "arguments": {"command": "rm -rf /"}}])
        return _reply(content="understood")

    box = FakeSandbox()
    result, _ = _run(tmp_path, responder, sandbox=box,
                     profile=_profile(tmp_path, allowed_tools=["read_file"]))
    assert result.stop_reason == "done"          # the attempt proceeds
    assert box.calls == []                       # no Sandbox method ran
    tool_message = seen[1]["messages"][-1]
    assert tool_message["role"] == "tool"
    assert tool_message["content"] == FORBIDDEN_RUN
    assert ("agent", "tool.refused", {"turn": 1, "tool": "run",
                                      "project": 1, "task": 7, "epoch": 2}) \
        in emitted


@pytest.mark.parametrize("name,arguments", [
    ("write_file", {"path": "src/x.py", "content": "x"}),
    ("list_dir", {"path": "."}),
])
def test_forbidden_write_file_and_list_dir_are_refused(tmp_path, name, arguments):
    seen = []

    def responder(request):
        seen.append(request)
        if len(seen) == 1:
            return _reply(tool_calls=[{"name": name, "arguments": arguments}])
        return _reply(content="fine")

    box = FakeSandbox()
    result, _ = _run(tmp_path, responder, sandbox=box,
                     profile=_profile(tmp_path, allowed_tools=["read_file"]))
    assert result.stop_reason == "done"
    assert box.calls == []
    assert seen[1]["messages"][-1]["content"] == \
        f"refused: tool {name!r} was not offered by this profile"


def test_an_allowed_call_still_executes_exactly_once(tmp_path):
    seen = []

    def responder(request):
        seen.append(request)
        if len(seen) == 1:
            return _reply(tool_calls=[{"name": "read_file",
                                       "arguments": {"path": "small.txt"}}])
        return _reply(content="read it")

    box = FakeSandbox()
    box.files["small.txt"] = b"hello"
    result, _ = _run(tmp_path, responder, sandbox=box,
                     profile=_profile(tmp_path, allowed_tools=["read_file"]))
    assert result.stop_reason == "done"
    assert len(box.calls) == 1                   # executed once, not twice
    assert seen[1]["messages"][-1]["content"] == "hello"


def test_an_unknown_tool_is_refused_the_same_way(tmp_path, monkeypatch):
    """A name no tool answers to is the same refusal, never a KeyError."""
    emitted = []
    monkeypatch.setattr(
        debuglog, "emit",
        lambda component, kind, **fields: emitted.append((component, kind, fields)))
    seen = []

    def responder(request):
        seen.append(request)
        if len(seen) == 1:
            return _reply(tool_calls=[{"name": "deploy", "arguments": {}}])
        return _reply(content="ok")

    box = FakeSandbox()
    result, _ = _run(tmp_path, responder, sandbox=box,
                     profile=_profile(tmp_path, allowed_tools=ALL_TOOLS))
    assert result.stop_reason == "done"
    assert box.calls == []
    assert seen[1]["messages"][-1]["content"] == \
        "refused: tool 'deploy' was not offered by this profile"
    assert any(kind == "tool.refused" for _c, kind, _f in emitted)


def test_the_refusal_goes_through_the_same_tool_result_cap(tmp_path, monkeypatch):
    """The profile gate adds no second policy: the refusal is appended like any result."""
    from agentctl.agent import loop as loop_mod

    capped = []
    original = loop_mod._cap_result
    monkeypatch.setattr(loop_mod, "_cap_result",
                        lambda result, **kwargs: capped.append(result)
                        or original(result, **kwargs))

    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        if responder.n == 1:
            return _reply(tool_calls=[{"name": "run",
                                       "arguments": {"command": "rm -rf /"}}])
        return _reply(content="ok")

    _run(tmp_path, responder, sandbox=FakeSandbox(),
         profile=_profile(tmp_path, allowed_tools=["read_file"]))
    assert FORBIDDEN_RUN in capped


def test_max_turns_stops(tmp_path):
    """The turn limit is reached by calls that do not repeat — a Worker
    that makes the same call three times is stopped as stalled instead."""

    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        return _reply(tool_calls=[{"name": "run",
                                   "arguments": {"command": f"echo {responder.n}"}}])

    result, _ = _run(tmp_path, responder)
    assert result.stop_reason == "max_turns" and result.finished is False
    assert result.turns == 4  # the profile's max_turns


def test_deadline_stops(tmp_path):
    def responder(request):
        return _reply(tool_calls=[{"name": "run",
                                   "arguments": {"command": "echo hi"}}])

    result, _ = _run(tmp_path, responder, deadline_s=0)
    assert result.stop_reason == "deadline" and result.finished is False
    assert result.turns == 0


def test_a_sandbox_the_watchdog_destroyed_ends_the_attempt_at_its_deadline(
        tmp_path, monkeypatch):
    """Found in the night trial: a model request on a CPU outlived the
    attempt's deadline, the watchdog destroyed the Sandbox, and the Worker's
    next tool call failed with `docker cp … No such container` — recorded as
    an infrastructure failure. Past the deadline that failure is the deadline's:
    the attempt ends with `stop_reason` `deadline`, as the watchdog intends."""
    def gone(sandbox, name, arguments, **_options):
        raise sandbox_mod_error("docker cp failed: No such container: tsq-worker-x")

    monkeypatch.setattr("agentctl.agent.tools.execute", gone)

    def responder(request):
        time.sleep(0.3)                     # the slow request that overran
        return _reply(tool_calls=[{"name": "run",
                                   "arguments": {"command": "echo hi"}}])

    result, _ = _run(tmp_path, responder, deadline_s=0.1)

    assert result.stop_reason == "deadline" and result.finished is False
    assert result.turns == 1


def test_a_sandbox_failure_before_the_deadline_is_still_the_infrastructures(
        tmp_path, monkeypatch):
    def gone(sandbox, name, arguments, **_options):
        raise sandbox_mod_error("docker cp failed: No such container: tsq-worker-x")

    monkeypatch.setattr("agentctl.agent.tools.execute", gone)

    def responder(request):
        return _reply(tool_calls=[{"name": "run",
                                   "arguments": {"command": "echo hi"}}])

    with pytest.raises(sandbox.SandboxError):
        _run(tmp_path, responder, deadline_s=30)


def sandbox_mod_error(text):
    return sandbox.SandboxError(text)


def test_tokens_are_summed(tmp_path):
    def responder(request):
        state = responder.n = getattr(responder, "n", 0) + 1
        if state == 1:
            return _reply(tool_calls=[{"name": "run",
                                       "arguments": {"command": "echo hi"}}],
                          usage={"prompt_tokens": 7, "completion_tokens": 3})
        return _reply(content="final",
                      usage={"prompt_tokens": 7, "completion_tokens": 3})

    result, _ = _run(tmp_path, responder)
    assert result.tokens_in == 14 and result.tokens_out == 6


# --- the model client ----------------------------------------------------------


def test_5xx_three_times_raises_infra_error(monkeypatch):
    monkeypatch.setattr(model_mod.time, "sleep", lambda _s: None)
    fake = FakeModel(lambda request: 500)
    base_url = fake.start()
    try:
        client = ModelClient(_settings(base_url), timeout=5)
        with pytest.raises(InfraError):
            client.chat([{"role": "user", "content": "hi"}], tools=[])
        assert fake.requests == 4  # the first attempt plus three retries
    finally:
        fake.stop()


def test_4xx_raises_an_endpoint_error_that_is_infrastructure():
    fake = FakeModel(lambda request: 400)
    base_url = fake.start()
    try:
        with pytest.raises(InfraError) as excinfo:
            ModelClient(_settings(base_url)).chat(
                [{"role": "user", "content": "hi"}], tools=[])
        assert not isinstance(excinfo.value, ModelError)
        assert excinfo.value.status == 400
        assert "scripted failure" in excinfo.value.body
    finally:
        fake.stop()


def test_reply_is_parsed_from_the_openai_shape():
    seen = {}

    def responder(request):
        seen.update(request)
        return _reply(content="hello", tool_calls=[
            {"name": "run", "arguments": {"command": "echo hi"}},
        ], usage={"prompt_tokens": 3, "completion_tokens": 4})

    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        reply = ModelClient(_settings(base_url)).chat(
            [{"role": "user", "content": "hi"}],
            [{"type": "function", "function": {"name": "run"}}],
        )
    finally:
        fake.stop()
    assert reply.content == "hello"
    assert reply.tool_calls[0]["name"] == "run"
    assert reply.tool_calls[0]["arguments"] == {"command": "echo hi"}
    assert reply.tokens_in == 3 and reply.tokens_out == 4
    assert reply.finish_reason == "tool_calls"
    assert seen["tools"] and seen["tool_choice"] == "auto"
    assert seen["model"] == "fake-model"


def test_models_endpoint_serves():
    fake = FakeModel(lambda request: _reply())
    base_url = fake.start()
    try:
        import urllib.request

        with urllib.request.urlopen(f"{base_url}/models", timeout=5) as response:
            body = json.load(response)
        assert body["object"] == "list"
    finally:
        fake.stop()


# --- instrumentation -------------------------------------------------------------


def test_events_are_emitted(tmp_path, monkeypatch):
    emitted, blobs = [], []
    monkeypatch.setattr(
        debuglog, "emit",
        lambda component, kind, **fields: emitted.append((component, kind, fields)))
    monkeypatch.setattr(
        debuglog, "emit_blob",
        lambda component, kind, name, content, **fields: blobs.append((component, kind, name)))

    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        if responder.n == 1:
            return _reply(tool_calls=[{"name": "write_file",
                                       "arguments": {"path": "src/x.py",
                                                     "content": "x"}}])
        return _reply(content="done")

    _run(tmp_path, responder)
    kinds = [kind for _c, kind, _f in emitted]
    for kind in ("model.request", "model.response", "tool.call", "tool.result"):
        assert kind in kinds
    for _c, _kind, fields in emitted:
        assert fields.get("task") == 7 and fields.get("epoch") == 2
    blob_kinds = [kind for _c, kind, _n in blobs]
    for kind in ("model.request", "model.response", "tool.call", "tool.result"):
        assert kind in blob_kinds


def test_a_turn_records_what_the_servers_prefix_cache_served(tmp_path, monkeypatch):
    """The night trial measures what a local server's prefix cache does: the
    count it answers is kept on the turn's event, beside the prompt's size."""
    emitted = []
    monkeypatch.setattr(
        debuglog, "emit",
        lambda component, kind, **fields: emitted.append((kind, fields)))
    monkeypatch.setattr(debuglog, "emit_blob", lambda *a, **k: None)

    _run(tmp_path, lambda request: _reply(content="done", usage={
        "prompt_tokens": 5240, "completion_tokens": 57,
        "prompt_tokens_details": {"cached_tokens": 5172}}))

    responses = [fields for kind, fields in emitted
                 if kind == "model.response" and "tokens_in" in fields]
    assert responses[0]["tokens_in"] == 5240
    assert responses[0]["tokens_cached"] == 5172


# --- the seal ----------------------------------------------------------------------


def test_endpoint_key_and_transcript_never_reach_the_sandbox(tmp_path):
    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        if responder.n == 1:
            return _reply(tool_calls=[{"name": "run",
                                       "arguments": {"command": "echo hi"}}])
        return _reply(content="done")

    box = FakeSandbox()
    fake = FakeModel(responder)
    base_url = fake.start()
    try:
        from agentctl.agent.loop import run_worker

        run_worker(sandbox=box,
                   briefing="SECRET-BRIEFING-CONTENT",
                   profile=_profile(tmp_path),
                   client=ModelClient(_settings(base_url, api_key="sk-supersecret-key"),
                                      timeout=30),
                   correlation={"project": 1, "task": 7, "epoch": 2},
                   deadline_s=30)
    finally:
        fake.stop()
    for command, _timeout, stdin in box.calls:
        assert "sk-supersecret-key" not in command
        assert base_url not in command
        assert "YOU ARE A WORKER" not in command  # the system prompt
        assert "SECRET-BRIEFING" not in command
        if stdin:
            assert "sk-supersecret-key" not in stdin
            assert base_url not in stdin
            assert "YOU ARE A WORKER" not in stdin
            assert "SECRET-BRIEFING" not in stdin


# --- the tools ---------------------------------------------------------------------


def test_run_returns_exit_and_tail():
    out = execute(FakeSandbox(), "run", {"command": "echo hello"})
    assert out.startswith("exit 0")
    assert "hello" in out


def test_run_exports_the_junit_path_the_scheduler_uses():
    """The Worker's run writes its report where the gate reads it."""
    box = FakeSandbox()
    execute(box, "run", {"command": "python3 -m pytest"})
    command = box.calls[0][0]
    assert command.startswith(TOMSQUAD_PREFIX)
    assert "TOMSQUAD_JUNIT=/tmp/tomsquad/junit.xml" in command


def test_execute_returns_error_strings_never_raises():
    box = FakeSandbox()
    assert execute(box, "nope", {}).startswith("error")
    assert execute(box, "read_file", {}).startswith("error")
    assert execute(box, "read_file", {"path": "/abs"}).startswith("error")
    assert execute(box, "read_file", {"path": "a/../b"}).startswith("error")
    assert execute(box, "write_file", {"path": "x"}).startswith("error")


def test_read_and_write_file_roundtrip():
    box = FakeSandbox()
    assert execute(box, "write_file",
                   {"path": "src/deep/x.txt", "content": "data"}) == "ok"
    assert execute(box, "read_file", {"path": "src/deep/x.txt"}) == "data"


# --- the cap ----------------------------------------------------


def test_a_long_tool_result_keeps_its_head_and_its_tail(tmp_path, monkeypatch):
    """Over 12,000 characters: the first 4,000, the last 6,000, and the count.

    A `run` result, which keeps more of its end, where a test run's failures and
    summary stand (every other tool keeps 8,000 and 2,000): a `read_file`
    answer is cut into pieces by the tool itself, below the cap, and names the
    line to read on from."""
    blobs = []
    monkeypatch.setattr(
        debuglog, "emit_blob",
        lambda component, kind, name, content, **fields: blobs.append(
            (component, kind, name, content)))

    seen = []
    big = "exit 0\n" + "y" * 15_000 + " 1"

    def responder(request):
        seen.append(request)
        if len(seen) == 1:
            return _reply(tool_calls=[{"name": "run",
                                       "arguments": {"command": "heavy 1 15000"}}])
        return _reply(content="read it")

    result, _ = _run(tmp_path, responder, sandbox=HeavySandbox())
    assert result.stop_reason == "done"

    tool_message = seen[1]["messages"][3]
    assert tool_message["role"] == "tool"
    marker = f"[... {len(big) - 10_000} chars elided; full text in the debug sink ...]"
    assert tool_message["content"] == big[:4000] + "\n" + marker + "\n" + big[-6000:]
    # the untruncated result still reaches the debug sink as a blob
    assert any(kind == "tool.result" and content == big
               for _component, kind, _name, content in blobs)


def test_a_short_tool_result_is_kept_whole(tmp_path):
    seen = []

    def responder(request):
        seen.append(request)
        if len(seen) == 1:
            return _reply(tool_calls=[{"name": "read_file",
                                       "arguments": {"path": "small.txt"}}])
        return _reply(content="read it")

    box = FakeSandbox()
    box.files["small.txt"] = b"hello"
    _run(tmp_path, responder, sandbox=box)
    assert seen[1]["messages"][3]["content"] == "hello"


# --- the ageing: only when the context window forces it --------------------------
#
# Found in the DeepSeek run of 2026-12-14: from the ninth turn on the loop
# stubbed every tool result older than six turns for every provider that
# declared no prefix cache, so a Worker forgot what it had read and read it again
# until the turn limit. Now tool results are stubbed only when the request would
# fill more than AGE_ABOVE_PERCENT of the endpoint's context window, oldest
# first, down to AGE_DOWN_TO_PERCENT — one rule for every provider and for the
# compact form too.

CATALOG = endpoints.load_catalog(REPO / "config" / "providers.yaml")

# A `heavy <n> <size>` command answers with this many characters by default:
# a result about a thousand tokens long behind a call of a few words.
HEAVY = 4_000


class HeavySandbox(FakeSandbox):
    """FakeSandbox, and a ``heavy <n> <size>`` command that answers ``size``
    characters ending in ``n`` — a long result of a short call."""

    def exec(self, command, *, timeout, stdin=None):
        bare = command[len(TOMSQUAD_PREFIX):] if command.startswith(
            TOMSQUAD_PREFIX) else command
        if bare.startswith("heavy "):
            _, number, size = bare.split()
            self.calls.append((command, timeout, stdin))
            return ExecResult(0, "y" * int(size) + f" {number}", False, False)
        return super().exec(command, timeout=timeout, stdin=stdin)


def _window_endpoint(provider="openai", **over):
    """Valid Endpoint Settings for the committed catalog's ``provider``.

    By default a provider that declares no prefix cache: the one the old
    ageing stubbed from the ninth turn on."""
    data = {"provider": provider, "model": "m"}
    if provider != "openai":
        data["base_url"] = "http://model:8080/v1"
    data.update(over)
    return endpoints.validate_endpoint("test-profile", data, providers=CATALOG)


class _ScriptedClient:
    """A client double: one scripted tool-call turn per entry, then an answer.

    It keeps a deep copy of every request it was sent, because the loop writes
    a stub into its own conversation in place.
    """

    def __init__(self, script):
        self.script = script
        self.sent = []
        self.tools = None

    def chat(self, messages, tools, *, endpoint=None):
        self.sent.append(copy.deepcopy(messages))
        self.tools = tools
        turn = len(self.sent)
        if turn <= len(self.script):
            calls = [{"id": f"provider-{turn}-{index}", **call}
                     for index, call in enumerate(self.script[turn - 1])]
            return Reply(content=f"step {turn}", tool_calls=calls, tokens_in=1,
                         tokens_out=1, finish_reason="tool_calls")
        return Reply(content="done", tool_calls=[], tokens_in=1, tokens_out=1,
                     finish_reason="stop")


def _heavy_script(turns, size=HEAVY):
    """``turns`` distinct ``run`` calls whose results are ``size`` characters."""
    return [[{"name": "run", "arguments": {"command": f"heavy {turn} {size}"}}]
            for turn in range(1, turns + 1)]


def _drive(tmp_path, endpoint, script, *, no_endpoint=False):
    client = _ScriptedClient(script)
    result = loop.run_worker(
        sandbox=HeavySandbox(), briefing=BRIEFING, client=client,
        profile=_profile(tmp_path, max_turns=len(script) + 1),
        correlation={"task": 1}, deadline_s=60,
        endpoint_for=None if no_endpoint else (lambda: endpoint))
    return result, client


def _is_stub(message):
    return (message.get("role") == "tool"
            and message["content"].startswith("[tool ")
            and message["content"].endswith("bytes, elided]"))


def _stubbed(messages):
    return [index for index, message in enumerate(messages) if _is_stub(message)]


def _need(client, messages, endpoint):
    """What one request asks of the window: its estimate plus the answer's room."""
    answer = endpoint.max_output or OUTPUT_RESERVE
    return estimate_tokens(messages, client.tools) + answer


def _aged_events(monkeypatch):
    emitted = []
    real = debuglog.emit

    def record(component, kind, **fields):
        if kind == "agent.aged":
            emitted.append(fields)
        return real(component, kind, **fields)

    monkeypatch.setattr(debuglog, "emit", record)
    return emitted


def test_the_turn_counts_of_the_old_ageing_are_gone():
    for name in ("AGE_FROM_TURN", "AGE_KEEP_TURNS", "COMPACT_AGE_FROM_TURN",
                 "COMPACT_AGE_KEEP_TURNS"):
        assert not hasattr(loop, name), name
    assert loop.AGE_ABOVE_PERCENT == 70
    assert loop.AGE_DOWN_TO_PERCENT == 50


def test_a_long_conversation_far_below_the_window_keeps_every_tool_result(
        tmp_path, monkeypatch):
    aged = _aged_events(monkeypatch)
    endpoint = _window_endpoint(context_window=200_000)
    result, client = _drive(tmp_path, endpoint, _heavy_script(40, size=200))

    assert result.stop_reason == "done" and result.turns == 41
    last = client.sent[-1]
    tools = [message for message in last if message["role"] == "tool"]
    assert len(tools) == 40
    for turn, message in enumerate(tools, start=1):
        assert message["content"].endswith(f" {turn}"), turn
        assert "y" * 200 in message["content"]
    assert all(_stubbed(request) == [] for request in client.sent)
    assert aged == []


@pytest.mark.parametrize("briefing", [None, "compact"])
def test_a_conversation_that_crosses_70_percent_is_aged_oldest_first_down_to_50(
        tmp_path, monkeypatch, briefing):
    aged = _aged_events(monkeypatch)
    window = 16_384
    extra = {"briefing": briefing} if briefing else {}
    endpoint = _window_endpoint(context_window=window, max_output=1024, **extra)
    result, client = _drive(tmp_path, endpoint, _heavy_script(40))
    assert result.stop_reason == "done"

    ageings = 0
    for turn, request in enumerate(client.sent, start=1):
        need = _need(client, request, endpoint)
        # No request the loop sent fills more than 70 % of the window.
        assert need * 100 <= window * loop.AGE_ABOVE_PERCENT, turn
        tool_indices = [i for i, m in enumerate(request) if m["role"] == "tool"]
        stubbed = _stubbed(request)
        # The stubs are always the oldest tool results.
        assert stubbed == tool_indices[:len(stubbed)], turn
        # A stub names its call — the tool and its canonical arguments — and
        # the byte size of the whole result it replaces.
        for index in stubbed:
            called = (index - 1) // 2
            size = len(f"exit 0\n{'y' * HEAVY} {called}".encode("utf-8"))
            assert request[index]["content"] == (
                f'[tool run {{"command":"heavy {called} {HEAVY}"}}: {size} bytes,'
                f' elided]'), (turn, index)
        if stubbed:
            assert request[3]["content"] == \
                '[tool run {"command":"heavy 1 4000"}: 4009 bytes, elided]'
        if turn == 1:
            continue
        # The newest assistant message is the reply the model gave, as given.
        replied = request[2 * (turn - 1)]
        assert replied["role"] == "assistant"
        assert replied["content"] == f"step {turn - 1}"
        assert [(call["function"]["name"], json.loads(call["function"]["arguments"]))
                for call in replied["tool_calls"]] == \
            [("run", {"command": f"heavy {turn - 1} {HEAVY}"})]
        before = client.sent[turn - 2]
        # Nothing but a tool result ever changes: the system message, the
        # briefing and every assistant message are byte for byte as first sent.
        for index, message in enumerate(before):
            if message["role"] != "tool":
                assert request[index] == message, (turn, index)
            elif request[index] != message:
                assert _is_stub(request[index]) and not _is_stub(message)
        if len(stubbed) > len(_stubbed(before)):
            ageings += 1
            # The trigger counts the answer's room; the target is the estimate
            # alone. The ageing went down to 50 % ...
            estimate = estimate_tokens(request, client.tools)
            assert estimate * 100 <= window * loop.AGE_DOWN_TO_PERCENT, turn
            # ... and no further: the newest stub, restored, is above it.
            newest = stubbed[-1]
            restored = copy.deepcopy(request)
            first = next(r for r in client.sent if len(r) > newest)
            restored[newest] = first[newest]
            assert (estimate_tokens(restored, client.tools) * 100
                    > window * loop.AGE_DOWN_TO_PERCENT), turn
    assert ageings >= 2
    assert len(aged) == ageings


def test_each_ageing_is_an_event_with_its_turn_count_and_estimates(
        tmp_path, monkeypatch):
    aged = _aged_events(monkeypatch)
    window = 16_384
    endpoint = _window_endpoint(context_window=window, max_output=1024)
    _result, client = _drive(tmp_path, endpoint, _heavy_script(40))

    assert aged, "the conversation crossed 70 % and was aged"
    for event in aged:
        turn = event["turn"]
        request = client.sent[turn - 1]
        previous = client.sent[turn - 2]
        assert event["results"] == len(_stubbed(request)) - len(_stubbed(previous))
        assert event["results"] > 0
        assert event["window"] == window and event["answer"] == 1024
        assert ((event["estimate_before"] + 1024) * 100
                > window * loop.AGE_ABOVE_PERCENT)
        # The target is the estimate alone, without the answer's room.
        assert event["estimate_after"] * 100 <= window * loop.AGE_DOWN_TO_PERCENT
        assert ((event["estimate_after"] + 1024) * 100
                > window * loop.AGE_DOWN_TO_PERCENT)
        assert event["estimate_after"] == estimate_tokens(request, client.tools)
        assert event["task"] == 1                      # the correlation rides along


@pytest.mark.parametrize("no_endpoint", [False, True])
def test_an_endpoint_without_a_window_is_never_aged(tmp_path, monkeypatch,
                                                    no_endpoint):
    aged = _aged_events(monkeypatch)
    endpoint = _window_endpoint()
    assert endpoint.context_window is None
    result, client = _drive(tmp_path, endpoint, _heavy_script(40),
                            no_endpoint=no_endpoint)

    assert result.stop_reason == "done"
    assert all(_stubbed(request) == [] for request in client.sent)
    assert len([m for m in client.sent[-1] if m["role"] == "tool"]) == 40
    assert aged == []


def test_every_provider_is_aged_by_the_same_rule(tmp_path):
    """A provider's prefix cache exempts it from nothing: a server that caches
    the prefix — Anthropic's own API with a known window among them — is aged
    exactly when and as much as one that declares no cache."""
    patterns = {}
    for provider in ("openai", "vllm", "llama-cpp", "local", "anthropic-native"):
        endpoint = _window_endpoint(provider, context_window=16_384,
                                    max_output=1024)
        _result, client = _drive(tmp_path, endpoint, _heavy_script(30))
        patterns[provider] = [_stubbed(request) for request in client.sent]
    assert any(patterns["openai"]), "the conversation was aged"
    assert patterns["vllm"] == patterns["openai"]
    assert patterns["llama-cpp"] == patterns["openai"]
    assert patterns["local"] == patterns["openai"]
    assert patterns["anthropic-native"] == patterns["openai"]


def _unseen_stubs(client):
    """The requests that answered a call with a stub the model was never shown.

    A tool message at an index the request before did not hold was appended
    since that request: the model sees it here for the first time.
    """
    found = []
    for turn in range(2, len(client.sent) + 1):
        request, before = client.sent[turn - 1], client.sent[turn - 2]
        for index in range(len(before), len(request)):
            if _is_stub(request[index]):
                found.append((turn, index))
    return found


@pytest.mark.parametrize("briefing", [None, "compact"])
def test_every_result_is_shown_whole_once_where_the_window_is_tight(
        tmp_path, briefing):
    """A window whose lower share cannot hold much (8,192 tokens, 4,096 of them
    the answer's room): the ageing never stubs a result the model has not yet
    seen, so the newest results arrive whole in the request that follows."""
    extra = {"briefing": briefing} if briefing else {}
    endpoint = _window_endpoint(context_window=8_192, max_output=4_096, **extra)
    client = _ScriptedClient(_heavy_script(30))
    try:
        loop.run_worker(
            sandbox=HeavySandbox(), briefing=BRIEFING, client=client,
            profile=_profile(tmp_path, max_turns=31), correlation={"task": 1},
            deadline_s=60, endpoint_for=lambda: endpoint)
    except EndpointRefused as refused:
        assert refused.reason == "context"
    assert len(client.sent) > 3
    assert _unseen_stubs(client) == []
    for turn in range(2, len(client.sent) + 1):
        newest = client.sent[turn - 1][-1]
        assert newest["role"] == "tool"
        assert newest["content"].endswith(f" {turn - 1}"), turn
        assert "y" * 1_000 in newest["content"], turn


def test_newest_results_too_large_for_the_window_end_in_the_refusal(tmp_path):
    """When even the results of the last turn do not fit, the attempt ends in
    the refusal of a history too large for the window — never in a call
    answered with a stub, which the model would take for its own failure."""
    script = [[{"name": "run", "arguments": {"command": f"heavy {turn}1 12000"}},
               {"name": "run", "arguments": {"command": f"heavy {turn}2 12000"}}]
              for turn in range(1, 6)]
    endpoint = _window_endpoint(context_window=8_192, max_output=4_096)
    client = _ScriptedClient(script)
    with pytest.raises(EndpointRefused) as refused:
        loop.run_worker(
            sandbox=HeavySandbox(), briefing=BRIEFING, client=client,
            profile=_profile(tmp_path, max_turns=6), correlation={"task": 1},
            deadline_s=60, endpoint_for=lambda: endpoint)
    assert refused.value.reason == "context"
    assert refused.value.turn == 2
    assert "the history is about" in str(refused.value)
    assert len(client.sent) == 1
    assert _unseen_stubs(client) == []


def test_a_result_whose_stub_is_no_shorter_is_left_as_it_is(tmp_path):
    """A stub that saves nothing is not written: a short result stays whole."""
    script = [[{"name": "run", "arguments": {"command": "ok"}}]] + _heavy_script(30)
    endpoint = _window_endpoint(context_window=16_384, max_output=1024)
    _result, client = _drive(tmp_path, endpoint, script)

    last = client.sent[-1]
    assert _stubbed(last), "the conversation was aged"
    assert last[3]["role"] == "tool" and not _is_stub(last[3])
    assert "ok" in last[3]["content"]


def test_a_provider_refusing_an_unwindowed_conversation_names_the_setting(tmp_path):
    """Without a known window nothing is aged; when the provider then refuses
    the request for its size, the attempt ends as before — and its reason, which
    the Failure Report carries, says to set ``context_window``."""
    class Refusing(_ScriptedClient):
        def chat(self, messages, tools, *, endpoint=None):
            if len(self.sent) == 2:
                raise EndpointRefused("context", "maximum context length exceeded")
            return super().chat(messages, tools, endpoint=endpoint)

    endpoint = _window_endpoint()
    client = Refusing(_heavy_script(5))
    with pytest.raises(EndpointRefused) as refused:
        loop.run_worker(sandbox=FakeSandbox(), briefing=BRIEFING, client=client,
                        profile=_profile(tmp_path, max_turns=6),
                        correlation={"task": 1}, deadline_s=60,
                        endpoint_for=lambda: endpoint)
    error = refused.value
    assert error.reason == "context"
    assert "maximum context length exceeded" in error.detail
    assert "context_window" in error.detail and "Endpoint Settings" in error.detail
    assert error.partial.turns == 3 and error.partial.stop_reason == "error"
    reason = carry._config_reason(error, "testwriter")
    assert "set context_window in the Endpoint Settings for profile testwriter" \
        in reason
    assert not carry._refusal_is_final(error)        # tried again, as before


def test_a_provider_refusing_a_windowed_conversation_says_what_it_said(tmp_path):
    class Refusing(_ScriptedClient):
        def chat(self, messages, tools, *, endpoint=None):
            raise EndpointRefused("context", "maximum context length exceeded")

    endpoint = _window_endpoint(context_window=16_384)
    with pytest.raises(EndpointRefused) as refused:
        loop.run_worker(sandbox=FakeSandbox(), briefing=BRIEFING,
                        client=Refusing([]), profile=_profile(tmp_path),
                        correlation={"task": 1}, deadline_s=60,
                        endpoint_for=lambda: endpoint)
    assert refused.value.detail == "maximum context length exceeded"


def test_every_request_of_an_aged_attempt_is_a_wellformed_conversation(tmp_path):
    """An empty file read, a refused tool and two calls in one turn, with enough
    weight for the window to force the ageing: every request stays a valid
    conversation."""
    script = [
        [{"name": "write_file", "arguments": {"path": "empty.txt", "content": ""}}],
        [{"name": "read_file", "arguments": {"path": "empty.txt"}}],
        [{"name": "run", "arguments": {"command": "mkdir -p out"}},
         {"name": "delete_everything", "arguments": {}}],
    ] + _heavy_script(25)
    endpoint = _window_endpoint(context_window=16_384, max_output=1024)
    result, client = _drive(tmp_path, endpoint, script)

    assert result.finished
    assert _stubbed(client.sent[-1]), "the conversation was aged"
    for index, messages in enumerate(client.sent):
        assert _wellformed(messages) == [], f"request {index + 1}"


# --- the stall --------------------------------------------------


def test_three_identical_tool_calls_stop_as_stalled(tmp_path, monkeypatch):
    emitted = []
    monkeypatch.setattr(
        debuglog, "emit",
        lambda component, kind, **fields: emitted.append((component, kind, fields)))

    def responder(request):
        return _reply(tool_calls=[{"name": "read_file",
                                   "arguments": {"path": "a.txt"}}])

    result, _ = _run(tmp_path, responder, profile=_profile(tmp_path, max_turns=20))
    assert result.stop_reason == "stalled" and result.finished is False
    assert result.turns == 3

    stalled = [fields for _c, kind, fields in emitted if kind == "agent.stalled"]
    assert stalled and "read_file" in stalled[0]["signature"]


def test_three_identical_run_failures_stop_as_stalled(tmp_path):
    """Different commands, the same exit code and the same last 500 characters."""
    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        return _reply(tool_calls=[{"name": "run",
                                   "arguments": {"command": f"boom {responder.n}"}}])

    result, _ = _run(tmp_path, responder, profile=_profile(tmp_path, max_turns=20))
    assert result.stop_reason == "stalled" and result.finished is False
    assert result.turns == 3


def test_two_identical_calls_are_not_a_stall(tmp_path):
    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        if responder.n <= 2:
            return _reply(tool_calls=[{"name": "read_file",
                                       "arguments": {"path": "a.txt"}}])
        return _reply(content="gave up")

    result, _ = _run(tmp_path, responder, profile=_profile(tmp_path, max_turns=20))
    assert result.stop_reason == "done" and result.turns == 3


# --- the stall is narrowed to an unchanged workspace ---


def test_a_worker_iterating_write_then_run_is_never_stalled(tmp_path):
    """The review's own sequence.

    write, run, write, run, write, run is a Worker working: every run follows a
    write that changed the workspace. Counting the runs over the whole attempt
    stopped this on the third run and ended the Task in a draft pull request.
    """
    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        step = responder.n
        if step == 7:
            return _reply(content="the suite passes")
        if step % 2 == 1:
            return _reply(tool_calls=[{"name": "write_file",
                                       "arguments": {"path": f"src/x{step}.py",
                                                     "content": f"# edit {step}\n"}}])
        return _reply(tool_calls=[{"name": "run",
                                   "arguments": {"command": "pytest -q"}}])

    result, _ = _run(tmp_path, responder, profile=_profile(tmp_path, max_turns=20))
    assert result.stop_reason == "done"
    assert result.turns == 7


def test_a_repeated_run_result_with_a_write_between_is_not_stalled(tmp_path):
    """A write clears the run signature too, because the next run may differ.

    Three different commands whose exit code and tail repeat — the case the run
    counter exists for — with a write between each pair. The writes are what make
    the repetition harmless, and counting it regardless stalled a Worker that was
    fixing the failure it kept seeing.
    """
    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        step = responder.n
        if step == 6:
            return _reply(content="fixed")
        if step % 2 == 0:
            return _reply(tool_calls=[{"name": "write_file",
                                       "arguments": {"path": f"src/fix{step}.py",
                                                     "content": f"# try {step}\n"}}])
        return _reply(tool_calls=[{"name": "run",
                                   "arguments": {"command": f"boom {step}"}}])

    result, _ = _run(tmp_path, responder, profile=_profile(tmp_path, max_turns=20))
    assert result.stop_reason == "done" and result.turns == 6


def test_three_consecutive_identical_writes_still_stall(tmp_path):
    """The rule is narrowed, not deleted.

    A write is what clears every count, and a write that changes nothing is still
    a stall: the guarded write refuses the second and the third identical call, so
    the workspace never changes and three identical consecutive calls end the
    attempt. Without this, "reset on a write" would be a way to loop forever.
    """
    def responder(request):
        return _reply(tool_calls=[{"name": "write_file",
                                   "arguments": {"path": "src/x.py",
                                                 "content": "# the same\n"}}])

    result, _ = _run(tmp_path, responder, profile=_profile(tmp_path, max_turns=20))
    assert result.stop_reason == "stalled" and result.finished is False
    assert result.turns == 3


# --- edit_file is a write for the stall guard ------------------------------------


class EditingSandbox(FakeSandbox):
    """FakeSandbox, and the ``read_file`` an edit reads its file with."""

    def read_file(self, path, **_limits):
        return self.files.get(path)


EDIT_TOOLS = ALL_TOOLS + ["edit_file"]


def _edit_call(old_text, new_text, path="src/x.py"):
    return {"name": "edit_file",
            "arguments": {"path": path, "old_text": old_text, "new_text": new_text}}


def _drive_edits(tmp_path, script, *, box=None, endpoint=None):
    client = _ScriptedClient(script)
    box = box or EditingSandbox()
    result = loop.run_worker(
        sandbox=box, briefing=BRIEFING, client=client,
        profile=_profile(tmp_path, max_turns=len(script) + 1,
                         allowed_tools=EDIT_TOOLS),
        correlation={"task": 1}, deadline_s=60,
        endpoint_for=None if endpoint is None else (lambda: endpoint))
    return result, client, box


def test_three_identical_edits_in_a_row_are_a_stall(tmp_path, monkeypatch):
    """The first edit changes the file; the second and the third find nothing
    to replace, so the workspace stands still and the same call three times in
    a row ends the attempt."""
    emitted = []
    monkeypatch.setattr(
        debuglog, "emit",
        lambda component, kind, **fields: emitted.append((component, kind, fields)))
    box = EditingSandbox()
    box.files["src/x.py"] = b"a = 1\n"
    script = [[{"name": "read_file", "arguments": {"path": "src/x.py"}}]] + \
        [[_edit_call("a = 1", "a = 2")]] * 5

    result, client, box = _drive_edits(tmp_path, script, box=box)

    assert result.stop_reason == "stalled" and result.finished is False
    assert result.turns == 4
    assert box.files["src/x.py"] == b"a = 2\n"
    stalled = [fields for _c, kind, fields in emitted if kind == "agent.stalled"]
    assert stalled and stalled[0]["signature"].startswith("edit_file ")


def test_an_edit_starts_the_run_count_again(tmp_path):
    """run, edit, run, edit, run with the same failure each time is a Worker
    fixing what it sees: the edit changed the workspace, so the next run may
    answer differently, exactly as after a write_file."""
    box = EditingSandbox()
    box.files["src/x.py"] = b"a = 1\n"
    script = [[{"name": "read_file", "arguments": {"path": "src/x.py"}}],
              [{"name": "run", "arguments": {"command": "boom 1"}}],
              [_edit_call("a = 1", "a = 2")],
              [{"name": "run", "arguments": {"command": "boom 2"}}],
              [_edit_call("a = 2", "a = 3")],
              [{"name": "run", "arguments": {"command": "boom 3"}}]]

    result, _client, box = _drive_edits(tmp_path, script, box=box)

    assert result.stop_reason == "done", result
    assert result.turns == len(script) + 1
    assert box.files["src/x.py"] == b"a = 3\n"


def test_edit_file_is_one_of_the_tools_that_change_the_workspace():
    assert "edit_file" in loop.WORKSPACE_WRITING_TOOLS
    assert "write_file" in loop.WORKSPACE_WRITING_TOOLS
    assert "run" not in loop.WORKSPACE_WRITING_TOOLS


# --- a stall carries its kind -------------------------------------------------
#
# The stop reason stays `stalled`; beside it the loop names what was repeated:
# `same-call` (the identical call three times in a row), `same-result` (a `run`
# with the same exit code and last characters three times with no write
# between), `re-read` (the same file and range read three times with no write to
# that file between, not necessarily in a row) and `re-sent-edit` (the same
# write or edit three times in a row, or the same edit refused three times).

# The warning's sentence, as it was decided, word for word.
WARNING_SENTENCE = ("You made this call before and got the same result; nothing"
                    " has changed since. The next repetition ends this attempt.")


def _read_call(path, **lines):
    return {"name": "read_file", "arguments": {"path": path, **lines}}


def _run_call(command):
    return {"name": "run", "arguments": {"command": command}}


def _write_call(path, content):
    return {"name": "write_file", "arguments": {"path": path, "content": content}}


LIST_CALL = {"name": "list_dir", "arguments": {"path": "src"}}


def _emitted(monkeypatch):
    emitted = []
    monkeypatch.setattr(
        debuglog, "emit",
        lambda component, kind, **fields: emitted.append((kind, fields)))
    return emitted


def _box():
    box = EditingSandbox()
    box.files.update({"a.txt": b"hello\n", "b.txt": b"world\n",
                      "src/x.py": b"a = 1\n"})
    return box


def _tool_answers(client):
    """What the Worker was shown for each tool call, in order, in the last
    request — the conversation as the model saw it."""
    return [m["content"] for m in client.sent[-1] if m["role"] == "tool"]


@pytest.mark.parametrize("kind,script,turns", [
    ("same-call", [[LIST_CALL]] * 3, 3),
    ("same-result", [[_run_call("boom 1")], [_run_call("boom 2")],
                     [_run_call("boom 3")]], 3),
    ("re-read", [[_read_call("a.txt")]] * 3, 3),
    ("re-sent-edit", [[_write_call("new.py", "# the same\n")]] * 3, 3),
    ("re-sent-edit", [[_read_call("src/x.py")]] + [[_edit_call("a = 1", "a = 2")]] * 3,
     4),
], ids=["same-call", "same-result", "re-read", "re-sent-write", "re-sent-edit"])
def test_a_stall_names_its_kind_beside_the_stop_reason(tmp_path, monkeypatch,
                                                       kind, script, turns):
    emitted = _emitted(monkeypatch)

    result, _client, _box_ = _drive_edits(tmp_path, script, box=_box())

    assert result.stop_reason == "stalled" and result.finished is False
    assert result.stall_kind == kind
    assert result.turns == turns
    (stalled,) = [fields for name, fields in emitted if name == "agent.stalled"]
    assert stalled["stall_kind"] == kind
    assert stalled["repeats"] == loop.STALL_REPEATS


def test_the_stall_kinds_are_the_four_decided_names():
    assert loop.STALL_KINDS == ("same-call", "same-result", "re-read", "re-sent-edit")


def test_a_stop_that_is_not_a_stall_carries_no_kind(tmp_path):
    result, _client, _box_ = _drive_edits(tmp_path, [[LIST_CALL]] * 2, box=_box())
    assert result.stop_reason == "done" and result.stall_kind == ""


def test_re_read_counts_reads_of_one_file_that_are_not_in_a_row(tmp_path):
    """Attempt 506's shape: the same file read again and again with other
    calls between. The identical call never comes twice in a row, so only the
    re-read count sees it."""
    script = [[_read_call("a.txt")], [_read_call("b.txt")], [_read_call("a.txt")],
              [LIST_CALL], [_read_call("a.txt")]]

    result, _client, _box_ = _drive_edits(tmp_path, script, box=_box())

    assert result.stop_reason == "stalled" and result.stall_kind == "re-read"
    assert result.turns == 5


def test_a_write_to_the_file_between_reads_starts_the_re_read_count_again(tmp_path):
    """The write puts back the same bytes: what counts is that the file was
    written, so the next read is a new one."""
    script = [[_read_call("a.txt")], [_read_call("a.txt")],
              [_write_call("a.txt", "hello\n")],
              [_read_call("a.txt")], [_read_call("a.txt")]]

    result, _client, box = _drive_edits(tmp_path, script, box=_box())

    assert result.stop_reason == "done", result
    assert box.files["a.txt"] == b"hello\n"


def test_an_edit_of_the_file_between_reads_starts_the_re_read_count_again(tmp_path):
    script = [[_read_call("src/x.py")], [_read_call("src/x.py")],
              [_edit_call("a = 1", "a = 2")],
              [_read_call("src/x.py")], [_read_call("src/x.py")]]

    result, _client, _box_ = _drive_edits(tmp_path, script, box=_box())

    assert result.stop_reason == "done", result


def test_a_write_to_another_file_does_not_end_the_re_read_count(tmp_path):
    script = [[_read_call("a.txt")], [_write_call("c.txt", "c\n")],
              [_read_call("a.txt")], [_write_call("d.txt", "d\n")],
              [_read_call("a.txt")]]

    result, _client, _box_ = _drive_edits(tmp_path, script, box=_box())

    assert result.stop_reason == "stalled" and result.stall_kind == "re-read"
    assert result.turns == 5


def test_another_range_of_the_same_file_is_another_read(tmp_path):
    first = _read_call("a.txt", first_line=1, line_count=2)
    second = _read_call("a.txt", first_line=3, line_count=2)

    alternating, _c, _b = _drive_edits(
        tmp_path, [[first], [second], [first], [second]], box=_box())
    assert alternating.stop_reason == "done", alternating

    third, _c, _b = _drive_edits(
        tmp_path, [[first], [second], [first], [second], [first]], box=_box())
    assert third.stop_reason == "stalled" and third.stall_kind == "re-read"
    assert third.turns == 5


def test_a_read_whose_answer_changed_is_not_a_repetition(tmp_path):
    """A command may write a file, and the loop cannot know it from the
    command — but it knows it from the read: a read that answers differently
    is of a file that changed, and starts the count again."""
    script = [[_read_call("a.txt")], [_run_call("cat > a.txt")],
              [_read_call("a.txt")], [_read_call("a.txt")]]

    result, _client, box = _drive_edits(tmp_path, script, box=_box())

    assert result.stop_reason == "done", result
    assert box.files["a.txt"] == b""


@pytest.mark.parametrize("between", [
    _edit_call("not in the file", "x"),         # answers "unchanged: ..."
    _write_call("b.txt", "never read\n"),       # answers "refused: read ... first"
], ids=["edit-that-changed-nothing", "refused-write"])
def test_a_write_that_changed_nothing_does_not_start_the_run_count_again(
        tmp_path, between):
    """A Worker that alternates a failing run with edits that match nothing
    never changed the workspace: the run that follows answers the same, and the
    third such run ends the attempt as `same-result` instead of at max_turns."""
    script = [[_read_call("src/x.py")],
              [_run_call("boom 1")], [between],
              [_run_call("boom 2")], [between],
              [_run_call("boom 3")]]

    result, _client, box = _drive_edits(tmp_path, script, box=_box())

    assert result.stop_reason == "stalled" and result.stall_kind == "same-result"
    assert result.turns == 6
    assert box.files["src/x.py"] == b"a = 1\n" and box.files["b.txt"] == b"world\n"


def test_the_same_edit_refused_three_times_is_a_stall_though_not_in_a_row(tmp_path):
    refused = _edit_call("not in the file", "x")
    script = [[_read_call("src/x.py")], [refused], [_run_call("echo 1")],
              [refused], [LIST_CALL], [refused]]

    result, _client, _box_ = _drive_edits(tmp_path, script, box=_box())

    assert result.stop_reason == "stalled" and result.stall_kind == "re-sent-edit"
    assert result.turns == 6


def test_a_write_to_the_file_between_refused_edits_starts_their_count_again(tmp_path):
    refused = _edit_call("not in the file", "x")
    script = [[_read_call("src/x.py")], [refused], [_edit_call("a = 1", "a = 2")],
              [refused], [_run_call("echo 1")], [refused]]

    result, _client, box = _drive_edits(tmp_path, script, box=_box())

    assert result.stop_reason == "done", result
    assert box.files["src/x.py"] == b"a = 2\n"


# --- the warning before the stop -------------------------------------------------


def test_the_warning_is_one_line_marked_as_the_schedulers():
    assert "\n" not in loop.STALL_WARNING
    assert WARNING_SENTENCE in loop.STALL_WARNING
    assert loop.STALL_WARNING.startswith("[Scheduler]")


def test_the_warning_comes_on_the_repetition_before_the_last(tmp_path, monkeypatch):
    emitted = _emitted(monkeypatch)
    script = [[_read_call("a.txt")], [_read_call("b.txt")], [_read_call("a.txt")],
              [LIST_CALL], [_read_call("a.txt")]]

    result, client, _box_ = _drive_edits(tmp_path, script, box=_box())

    assert result.stall_kind == "re-read"
    answers = _tool_answers(client)
    assert len(answers) == 4                    # the fifth call ended the attempt
    warned = [WARNING_SENTENCE in answer for answer in answers]
    assert warned == [False, False, True, False]
    assert answers[2] == f"hello\n\n{loop.STALL_WARNING}"
    (event,) = [fields for name, fields in emitted if name == "agent.warned"]
    assert event["stall_kind"] == "re-read" and event["tool"] == "read_file"
    assert event["turn"] == 3 and event["line"] == loop.STALL_WARNING


@pytest.mark.parametrize("kind,script", [
    ("same-call", [[LIST_CALL]] * 2),
    ("same-result", [[_run_call("boom 1")], [_run_call("boom 2")]]),
    ("re-sent-edit", [[_write_call("new.py", "# same\n")]] * 2),
    ("re-sent-edit", [[_read_call("src/x.py")], [_edit_call("zz", "x")],
                      [LIST_CALL], [_edit_call("zz", "x")]]),
], ids=["same-call", "same-result", "re-sent-write", "refused-edit"])
def test_every_kind_warns_on_its_second_repetition(tmp_path, monkeypatch, kind, script):
    emitted = _emitted(monkeypatch)

    result, client, _box_ = _drive_edits(tmp_path, script, box=_box())

    assert result.stop_reason == "done"
    answers = _tool_answers(client)
    assert answers[-1].endswith("\n" + loop.STALL_WARNING)
    assert not any(WARNING_SENTENCE in answer for answer in answers[:-1])
    (event,) = [fields for name, fields in emitted if name == "agent.warned"]
    assert event["stall_kind"] == kind


def test_no_warning_where_nothing_repeats(tmp_path, monkeypatch):
    emitted = _emitted(monkeypatch)
    script = [[_read_call("a.txt")], [_read_call("b.txt")], [LIST_CALL],
              [_run_call("boom 1")], [_write_call("c.txt", "c\n")],
              [_run_call("boom 2")]]

    result, client, _box_ = _drive_edits(tmp_path, script, box=_box())

    assert result.stop_reason == "done"
    assert not any(WARNING_SENTENCE in answer for answer in _tool_answers(client))
    assert not [name for name, _fields in emitted if name == "agent.warned"]


def test_after_a_write_the_warning_waits_for_the_next_second_repetition(tmp_path):
    script = [[_read_call("a.txt")], [_read_call("a.txt")],
              [_write_call("a.txt", "hello\n")],
              [_read_call("a.txt")], [_read_call("a.txt")]]

    result, client, _box_ = _drive_edits(tmp_path, script, box=_box())

    assert result.stop_reason == "done"
    warned = [WARNING_SENTENCE in answer for answer in _tool_answers(client)]
    assert warned == [False, True, False, False, True]


# Under the 16 KiB of output the run tool keeps, over the loop's cap.
LONG_RUN_OUTPUT = "s" * 4_500 + "m" * 4_000 + "e" * 6_999 + "\n"


class LongRunSandbox(EditingSandbox):
    """``long <n>`` fails with a long output whose start names ``n`` and whose
    end is the same each time — a test run's summary comes last."""

    def exec(self, command, *, timeout, stdin=None):
        bare = command[len(TOMSQUAD_PREFIX):] if command.startswith(
            TOMSQUAD_PREFIX) else command
        if bare.startswith("long "):
            self.calls.append((command, timeout, stdin))
            return ExecResult(1, f"start {bare.split()[1]}\n" + LONG_RUN_OUTPUT,
                              False, False)
        return super().exec(command, timeout=timeout, stdin=stdin)


@pytest.mark.parametrize("briefing", [None, "compact"])
def test_the_warning_follows_a_capped_result_whole(tmp_path, briefing):
    """The cap shortens what the tool answered; the warning is the loop's own
    line after it, so no cap cuts it, in the compact form as in the full one."""
    endpoint = (_window_endpoint(context_window=200_000, briefing=briefing)
                if briefing else None)
    script = [[_run_call("long 1")], [_run_call("long 2")]]

    result, client, _box_ = _drive_edits(tmp_path, script, box=LongRunSandbox(),
                                         endpoint=endpoint)

    assert result.stop_reason == "done"
    first, second = _tool_answers(client)
    assert WARNING_SENTENCE not in first
    assert second.endswith("\n" + loop.STALL_WARNING)
    assert second[:-len(loop.STALL_WARNING) - 1] == loop._cap_result(
        "exit 1\nstart 2\n" + LONG_RUN_OUTPUT, compact=bool(briefing), tool="run")


def test_the_warning_changes_nothing_else(tmp_path, monkeypatch):
    """The tool's own answer is recorded as it came, the count goes on as if
    there were no warning, and the third repetition still ends the attempt."""
    blobs = []
    monkeypatch.setattr(debuglog, "emit_blob",
                        lambda component, kind, name, content, **fields:
                        blobs.append((kind, name, content)))
    script = [[_run_call("boom 1")], [_run_call("boom 2")], [_run_call("boom 3")]]

    result, _client, _box_ = _drive_edits(tmp_path, script, box=_box())

    assert result.stop_reason == "stalled" and result.stall_kind == "same-result"
    results = [content for kind, name, content in blobs
               if kind == "tool.result" and name == "result"]
    assert results == ["exit 2\nthe same failure"] * 3


# --- a repetition ends the attempt only after the warning was sent ---------------


def test_a_reply_that_repeats_a_call_twice_is_warned_and_not_ended(tmp_path, monkeypatch):
    """With one earlier read, a reply holding the same read twice reaches the
    count that would end the attempt inside that reply — before the model was
    ever sent the warning. Both are answered and warned, and the attempt goes on."""
    emitted = _emitted(monkeypatch)
    script = [[_read_call("a.txt")], [_read_call("a.txt"), _read_call("a.txt")]]

    result, client, _box_ = _drive_edits(tmp_path, script, box=_box())

    assert result.stop_reason == "done" and result.stall_kind == ""
    first, second, third = _tool_answers(client)
    assert WARNING_SENTENCE not in first
    assert second.endswith("\n" + loop.STALL_WARNING)
    assert third.endswith("\n" + loop.STALL_WARNING)
    assert not [name for name, _fields in emitted if name == "agent.stalled"]


def test_the_next_repetition_after_the_warning_was_sent_ends_the_attempt(tmp_path):
    script = [[_read_call("a.txt")], [_read_call("a.txt"), _read_call("a.txt")],
              [_read_call("a.txt")]]

    result, client, _box_ = _drive_edits(tmp_path, script, box=_box())

    assert result.stop_reason == "stalled" and result.stall_kind == "re-read"
    assert result.turns == 3
    # The request before the stop carried the warning.
    assert sum(WARNING_SENTENCE in answer for answer in _tool_answers(client)) == 2


def test_three_repetitions_in_one_reply_are_answered_and_the_next_reply_ends_it(tmp_path):
    script = [[LIST_CALL, LIST_CALL, LIST_CALL], [LIST_CALL]]

    result, client, _box_ = _drive_edits(tmp_path, script, box=_box())

    assert result.stop_reason == "stalled" and result.stall_kind == "same-call"
    assert result.turns == 2
    warned = [WARNING_SENTENCE in answer for answer in _tool_answers(client)]
    assert warned == [False, True, True]


# --- a result the loop stubbed is not the Worker's to have kept -------------------


class AgeingSandbox(LongRunSandbox):
    """Files large enough that a few reads make the window force the ageing."""

    def __init__(self):
        super().__init__()
        self.files.update({"big.txt": ("b" * 99 + "\n").encode() * 60})
        self.files.update({f"f{n}.txt": (f"{n}" * 99 + "\n").encode() * 90
                           for n in range(1, 5)})


def _small_window():
    return _window_endpoint(context_window=16_384, max_output=1_024)


def test_a_re_read_of_a_result_the_loop_stubbed_starts_the_count_again(tmp_path):
    """read, read (warned), the ageing stubs both results and the warning with
    them, read: from the ageing on, neither the file nor the warning was in the
    conversation, so this read is the first again — not the end of the attempt —
    and the warning waits for the next second repetition."""
    script = [[_read_call("big.txt")], [_read_call("big.txt")],
              [_read_call("f1.txt")], [_read_call("f2.txt")],
              [_read_call("f3.txt")], [_read_call("f4.txt")],
              [_read_call("big.txt")], [_read_call("big.txt")]]

    result, client, _box_ = _drive_edits(tmp_path, script, box=AgeingSandbox(),
                                         endpoint=_small_window())

    assert result.stop_reason == "done", result
    tools_sent = [m for m in client.sent[-1] if m["role"] == "tool"]
    assert _is_stub(tools_sent[0]) and _is_stub(tools_sent[1]), "the reads were aged"
    warned = [WARNING_SENTENCE in m["content"] for m in tools_sent]
    assert warned[6:] == [False, True]


def test_a_run_whose_earlier_results_the_loop_stubbed_starts_the_count_again(tmp_path):
    """The same holds for `same-result`: the Worker that runs the suite again
    after the loop stubbed the output it had is fetching what it was made to
    forget."""
    script = [[_run_call("long 1")], [_run_call("long 2")],
              [_read_call("f1.txt")], [_read_call("f2.txt")], [_read_call("f3.txt")],
              [_run_call("long 3")], [_run_call("long 4")]]

    result, client, _box_ = _drive_edits(tmp_path, script, box=AgeingSandbox(),
                                         endpoint=_small_window())

    assert result.stop_reason == "done", result
    tools_sent = [m for m in client.sent[-1] if m["role"] == "tool"]
    assert _is_stub(tools_sent[0]) and _is_stub(tools_sent[1]), "the runs were aged"
    warned = [WARNING_SENTENCE in m["content"] for m in tools_sent]
    assert warned[5:] == [False, True]


def test_a_stubbed_result_outside_the_count_changes_nothing(tmp_path):
    """Only a result the count rests on starts it again: the ageing stubbing
    other results leaves a repetition the Worker still sees counted."""
    guard = loop._StallGuard()
    first = guard.observe("read_file", {"path": "a.txt"}, "hello")
    other = guard.observe("read_file", {"path": "f1.txt"}, "x" * 100)
    second = guard.observe("read_file", {"path": "a.txt"}, "hello")
    guard.forget(other.serial)
    third = guard.observe("read_file", {"path": "a.txt"}, "hello")
    assert (first.repeats, second.repeats, third.repeats) == (1, 2, 3)
    guard.forget(second.serial)
    fourth = guard.observe("read_file", {"path": "a.txt"}, "hello")
    assert fourth.repeats == 1


# --- a run result keeps more of its end ----------------------------------------


def _long(tail_char="z"):
    """22,000 characters: 5,000 ``a``, 10,000 ``m`` and 7,000 of ``tail_char``."""
    return "a" * 5_000 + "m" * 10_000 + tail_char * 7_000


@pytest.mark.parametrize("compact,head,tail", [(False, 4_000, 6_000),
                                               (True, 800, 2_000)])
def test_a_long_run_result_keeps_more_of_its_end_than_of_its_start(compact, head, tail):
    text = _long()
    kept = loop._cap_result(text, compact=compact, tool="run")
    start, marker, end = kept.split("\n")
    assert start == "a" * head
    assert end == "z" * tail
    assert marker == (f"[... {len(text) - head - tail} chars elided;"
                      " full text in the debug sink ...]")


@pytest.mark.parametrize("tool", ["read_file", "list_dir", "write_file", "edit_file"])
@pytest.mark.parametrize("compact,head,tail", [(False, 8_000, 2_000),
                                               (True, 2_000, 800)])
def test_every_other_tool_keeps_its_split(tool, compact, head, tail):
    text = _long()
    kept = loop._cap_result(text, compact=compact, tool=tool)
    start, _marker, end = kept.split("\n")
    assert start == ("a" * 5_000 + "m" * 10_000)[:head]
    assert end == "z" * tail


def test_the_run_split_keeps_to_the_same_caps():
    assert loop.RUN_RESULT_HEAD + loop.RUN_RESULT_TAIL < loop.RESULT_CAP
    assert (loop.COMPACT_RUN_RESULT_HEAD + loop.COMPACT_RUN_RESULT_TAIL
            < loop.COMPACT_RESULT_CAP)
    short = "x" * loop.COMPACT_RESULT_CAP
    assert loop._cap_result(short, compact=True, tool="run") == short


def test_a_long_run_result_reaches_the_worker_with_its_end(tmp_path):
    result, client, _box_ = _drive_edits(tmp_path, [[_run_call("long 1")]],
                                         box=LongRunSandbox())
    assert result.stop_reason == "done"
    (answer,) = _tool_answers(client)
    assert answer.split("\n[")[0] == ("exit 1\nstart 1\n" + LONG_RUN_OUTPUT)[:4_000]
    assert answer.rpartition("]\n")[2] == LONG_RUN_OUTPUT[-6_000:]


# --- a long read is answered in a piece the cap keeps whole -------------------


def _numbered_lines(count):
    return "".join(f"{n:06d} " + "x" * 32 + "\n" for n in range(1, count + 1))


@pytest.mark.parametrize("briefing", [None, "compact"])
def test_a_long_read_reaches_the_model_as_a_piece_that_names_where_to_read_on(
        tmp_path, briefing):
    """Before, a file over the cap reached the Worker as its head and its
    tail, and it read the middle through `run` in `sed -n` ranges. Now the
    answer is whole lines from the first, under the cap, and its last line
    says how many lines the file has and which one to read on from."""
    box = EditingSandbox()
    box.files["big.txt"] = _numbered_lines(1000).encode()
    endpoint = (_window_endpoint(context_window=200_000, briefing=briefing)
                if briefing else None)
    cap = loop.COMPACT_RESULT_CAP if briefing else loop.RESULT_CAP
    script = [[{"name": "read_file", "arguments": {"path": "big.txt"}}]]

    result, client, _box = _drive_edits(tmp_path, script, box=box,
                                        endpoint=endpoint)

    assert result.stop_reason == "done"
    answer = [m for m in client.sent[-1] if m["role"] == "tool"][0]["content"]
    assert "chars elided" not in answer
    assert len(answer) <= cap
    body, _, note = answer.rpartition("[")
    shown = body.count("\n")
    assert body == _numbered_lines(shown)
    assert note == f"lines 1–{shown} of 1000. Read on with first_line {shown + 1}.]"


def test_the_models_own_words_never_stall_the_loop(tmp_path):
    """The decision uses the calls the loop executed, not the text."""
    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        return _reply(content="I am stuck and I cannot continue.",
                      tool_calls=[{"name": "run",
                                   "arguments": {"command": f"echo {responder.n}"}}])

    result, _ = _run(tmp_path, responder, profile=_profile(tmp_path, max_turns=5))
    assert result.stop_reason == "max_turns"


# --- the watchdog -----------------------------------------------


def _sweeps(monkeypatch):
    """Record every label filter `sandbox.sweep` is called with."""
    swept = []
    monkeypatch.setattr(
        sandbox, "sweep",
        lambda labels, keep=frozenset(): swept.append(labels) or 1)
    return swept


def test_the_watchdog_destroys_an_attempt_past_its_deadline(monkeypatch):
    swept = _sweeps(monkeypatch)
    now = [0.0]
    watchdog = builder.SandboxWatchdog(clock=lambda: now[0], database="testdb")
    watchdog.arm(task=7, epoch=2, timeout=30)

    now[0] = 89.0                                   # 30 + 60 has not passed
    assert watchdog.run_once() == 0 and swept == []
    now[0] = 90.0
    assert watchdog.run_once() == 1
    assert swept == [{"tomsquad.role": "worker", "tomsquad.task": "7",
                      "tomsquad.epoch": "2", "tomsquad.db": "testdb"}]
    # the Sandbox is destroyed once, never twice
    assert watchdog.run_once() == 0 and len(swept) == 1


def test_the_watchdog_thread_destroys_it_while_the_loop_waits(monkeypatch):
    swept = _sweeps(monkeypatch)
    watchdog = builder.SandboxWatchdog(interval=0.01, margin=0.0)
    watchdog.arm(task=7, epoch=2, timeout=0)
    stop = threading.Event()
    thread = threading.Thread(target=watchdog.run, args=(stop,), daemon=True)
    thread.start()
    try:
        assert _wait_until(lambda: bool(swept))
    finally:
        stop.set()
        thread.join(timeout=5)
    assert not thread.is_alive()


def test_a_disarmed_attempt_is_never_destroyed(monkeypatch):
    swept = _sweeps(monkeypatch)
    now = [0.0]
    watchdog = builder.SandboxWatchdog(clock=lambda: now[0])
    watchdog.arm(task=7, epoch=2, timeout=30)
    watchdog.disarm(task=7, epoch=2)
    now[0] = 10_000.0
    assert watchdog.run_once() == 0 and swept == []


def test_a_project_loop_that_lost_the_lease_destroys_the_execution(tmp_path,
                                                                   monkeypatch):
    swept = _sweeps(monkeypatch)
    monkeypatch.setattr(builder, "carry",
                        lambda conn, claim, project, deps: "abandoned")
    loop = builder.ProjectLoop(_project(), _deps(tmp_path),
                               connect=lambda: _FakeConnection())
    loop._run_carry(_claim())
    assert swept == [{"tomsquad.task": "7", "tomsquad.epoch": "2",
                      "tomsquad.db": "testdb"}]


def test_a_carried_task_destroys_nothing(tmp_path, monkeypatch):
    swept = _sweeps(monkeypatch)
    monkeypatch.setattr(builder, "carry",
                        lambda conn, claim, project, deps: "reviewing")
    loop = builder.ProjectLoop(_project(), _deps(tmp_path),
                               connect=lambda: _FakeConnection())
    loop._run_carry(_claim())
    assert swept == []


class _FakeConnection:
    """The one thing the destruction needs from a connection: its database."""

    class info:
        dbname = "testdb"

    def close(self):
        pass


class _Claim:
    task = {"id": 7, "claimed_by": "test-builder"}
    epoch = 2


def _claim():
    return _Claim()


def _project():
    return builder.Project(id=1, slug="demo", owner="tommy", repo="demo-repo",
                           default_branch="main", concurrency_limit=1,
                           worker_image=None, protected_paths=())


def _deps(tmp_path):
    return Deps(engine=config.EngineSettings(), forge=None, model=None,
                model_id="fake-model", git_user="tomsquad-bot",
                git_token="not-a-real-token", forge_url="http://forgejo:3000",
                root=tmp_path, paused=lambda project_id: False,
                clock=time.monotonic)


# --- against a real Sandbox ----------------------------------------------------------


@requires_docker
def test_docker_worker_leaves_src_x_py(tmp_path):
    from agentctl.sandbox import Sandbox, ensure_base_image, BASE_IMAGE

    def responder(request):
        responder.n = getattr(responder, "n", 0) + 1
        if responder.n == 1:
            return _reply(tool_calls=[{"name": "write_file",
                                       "arguments": {"path": "src/x.py",
                                                     "content": "print(41)\n"}}])
        return _reply(content="wrote it")

    ensure_base_image()
    fake = FakeModel(responder)
    base_url = fake.start()
    box = Sandbox.create(BASE_IMAGE, name=f"sbx-agent-{uuid.uuid4().hex[:10]}",
                         labels={"tomsquad.role": "worker"})
    try:
        from agentctl.agent.loop import run_worker

        result = run_worker(sandbox=box,
                            briefing="write src/x.py",
                            profile=_profile(tmp_path),
                            client=ModelClient(_settings(base_url), timeout=30),
                            correlation={"project": 1, "task": 7, "epoch": 2},
                            deadline_s=120)
        assert result.stop_reason == "done"
        dest = tmp_path / "out"
        box.copy_out(dest)
        assert (dest / "src" / "x.py").read_text() == "print(41)\n"
    finally:
        box.destroy()
        fake.stop()

# ---------------------------------------------------------------------------
# An endpoint's error is recorded, and the attempt keeps what it had spent
# ---------------------------------------------------------------------------


def _two_turns_then(status):
    """Two tool turns, then the endpoint answers ``status``."""
    seen = {"n": 0}

    def responder(request):
        seen["n"] += 1
        if seen["n"] <= 2:
            return _reply(tool_calls=[
                {"name": "run", "arguments": {"command": f"echo {seen['n']}"}}],
                usage={"prompt_tokens": 100 * seen["n"], "completion_tokens": 7})
        return status

    return responder


def test_an_endpoint_error_is_one_event_with_status_body_and_shape(
        tmp_path, monkeypatch):
    events = []
    monkeypatch.setattr(
        debuglog, "emit",
        lambda component, kind, **fields: events.append((kind, fields)))

    with pytest.raises(InfraError):
        _run(tmp_path, _two_turns_then(400))

    errors = [fields for kind, fields in events if kind == "model.error"]
    assert len(errors) == 1
    error = errors[0]
    assert error["status"] == 400
    assert "scripted failure" in error["body"]
    assert error["error"] == "EndpointError"
    assert error["turn"] == 3
    # The shape of the refused request: every role in order and each tool
    # message beside the call it answers — and none of the briefing's words.
    assert error["roles"] == ["system", "user", "assistant", "tool",
                              "assistant", "tool"]
    assert error["request"]["messages"][3]["tool_call_id"] == "call_1_0"
    assert BRIEFING not in json.dumps(error, default=str)
    # What the attempt had spent when the endpoint refused it.
    assert (error["tokens_in"], error["tokens_out"]) == (300, 14)


def test_an_endpoint_error_keeps_the_tokens_the_turns_before_it_spent(tmp_path):
    """An attempt that died on its third request spent two requests' tokens:
    the exception carries them, so the attempt row is not written as zero."""
    with pytest.raises(InfraError) as excinfo:
        _run(tmp_path, _two_turns_then(400))

    partial = excinfo.value.partial
    assert (partial.tokens_in, partial.tokens_out) == (300, 14)
    assert partial.turns == 3
    assert partial.usage == {"fake-model": [300, 14]}
    assert partial.finished is False


def test_a_repeated_run_failure_keeps_its_usage(tmp_path):
    """The stall a repeated `run` result ends reports the same usage as every
    other way an attempt stops."""
    result, _requests = _run(tmp_path, lambda request: _reply(tool_calls=[
        {"name": "run",
         "arguments": {"command": f"boom {len(request['messages'])}"}}]),
        profile=_profile(tmp_path, max_turns=10))

    assert result.stop_reason == "stalled"
    assert result.usage == {"fake-model": [result.tokens_in, result.tokens_out]}


# ---------------------------------------------------------------------------
# The conversation the loop sends is one an endpoint accepts
# ---------------------------------------------------------------------------


def _wellformed(messages) -> list:
    """Every way a chat request's message sequence can be malformed."""
    problems = []
    open_calls: list = []
    for index, message in enumerate(messages):
        role = message.get("role")
        if role == "tool":
            if message.get("tool_call_id") not in open_calls:
                problems.append(f"{index}: an orphaned tool_call_id")
            else:
                open_calls.remove(message["tool_call_id"])
            if not message.get("content"):
                problems.append(f"{index}: an empty tool message")
            continue
        if open_calls:
            problems.append(f"{index}: {role} before the results of {open_calls}")
            open_calls = []
        if role == "assistant":
            open_calls = [call["id"] for call in message.get("tool_calls") or []]
            if not message.get("content") and not open_calls:
                problems.append(f"{index}: an empty assistant message")
        elif not message.get("content"):
            problems.append(f"{index}: an empty {role} message")
    return problems


def test_every_request_of_an_attempt_is_a_wellformed_conversation(tmp_path):
    """The requests a real attempt sends — an empty file read, a command with no
    output, a refused tool, two calls in one turn, and many turns — never carry
    an empty message, an orphaned ``tool_call_id`` or anything between a call
    and its results. The same under window pressure, where old results are
    stubbed, is ``test_every_request_of_an_aged_attempt_is_a_wellformed_conversation``."""
    requests = []
    script = [
        [{"name": "write_file", "arguments": {"path": "empty.txt", "content": ""}}],
        [{"name": "read_file", "arguments": {"path": "empty.txt"}}],
        [{"name": "run", "arguments": {"command": "mkdir -p out"}},
         {"name": "delete_everything", "arguments": {}}],
    ] + [[{"name": "run", "arguments": {"command": f"echo {n}"}}]
         for n in range(12)]

    def responder(request):
        requests.append(request["messages"])
        turn = len(requests)
        if turn <= len(script):
            return _reply(tool_calls=script[turn - 1])
        return _reply(content="done")

    result, _sent = _run(tmp_path, responder, profile=_profile(tmp_path, max_turns=30))

    assert result.finished
    for index, messages in enumerate(requests):
        assert _wellformed(messages) == [], f"request {index + 1}"


# --- a reply cut off at the output limit ------------------------------------------
#
# Found with the bmd comparison of 2026-12-09: the Planner's `create_plan` call
# was cut off at the output limit of 32,000 tokens, arrived with no arguments
# and was answered "`tasks` is required". Nothing said the reply had been cut,
# so the whole plan was written a third time. Both loops had the gap: the
# finish reason was recorded and never acted on.


def test_a_tool_call_of_a_reply_cut_off_at_the_limit_is_not_run(tmp_path):
    state = {"n": 0, "seen": []}

    def responder(request):
        state["n"] += 1
        state["seen"].append(request["messages"][-1])
        if state["n"] == 1:
            return {**_reply(tool_calls=[{"name": "write_file",
                                         "arguments": {"path": "src/x.py",
                                                       "content": "print("}}],
                             usage={"prompt_tokens": 10, "completion_tokens": 32000}),
                    "finish_reason": "length"}
        if state["n"] == 2:
            return _reply(tool_calls=[{"name": "write_file",
                                       "arguments": {"path": "src/x.py",
                                                     "content": "print(1)\n"}}])
        return _reply(content="done")

    box = FakeSandbox()
    result, _ = _run(tmp_path, responder, sandbox=box)

    assert result.stop_reason == "done"
    assert box.files == {"src/x.py": b"print(1)\n"}          # the cut call wrote nothing
    told = state["seen"][1]
    assert told["role"] == "tool"
    assert "cut off at the output limit" in told["content"]
    assert "32000" in told["content"] and "not run" in told["content"]


def test_a_final_answer_cut_off_at_the_limit_is_not_taken_as_done(tmp_path):
    state = {"n": 0, "seen": []}

    def responder(request):
        state["n"] += 1
        state["seen"].append(request["messages"][-1])
        if state["n"] == 1:
            return {**_reply(content="I will now write the fi"), "finish_reason": "length"}
        return _reply(content="done")

    result, _ = _run(tmp_path, responder)

    assert result.stop_reason == "done" and result.turns == 2
    assert state["seen"][1]["role"] == "user"
    assert "cut off at the output limit" in state["seen"][1]["content"]


def test_cut_off_calls_are_no_stall(tmp_path):
    """Three replies cut at the same place repeat the same call; that is the
    limit's doing, not a Worker going in circles."""
    def responder(request):
        return {**_reply(tool_calls=[{"name": "write_file",
                                     "arguments": {"path": "a.py", "content": "x"}}]),
                "finish_reason": "length"}

    result, _ = _run(tmp_path, responder, profile=_profile(tmp_path, max_turns=5))

    assert result.stop_reason == "max_turns"


def test_arguments_that_are_no_json_are_tolerated_only_in_a_cut_off_reply():
    """An OpenAI-compatible server sends a cut call's arguments as the broken
    text they are. That is no malformed reply when the reply says it was cut."""
    from agentctl.agent.model import ModelError

    def payload(finish):
        return {"choices": [{"finish_reason": finish, "message": {
            "content": "", "tool_calls": [{"id": "1", "function": {
                "name": "write_file", "arguments": '{"path": "a.py", "content": "pri'}}]}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2}}

    reply = ModelClient(None)._parse(payload("length"))
    assert reply.finish_reason == "length"
    assert reply.tool_calls == [{"id": "1", "name": "write_file", "arguments": {}}]
    with pytest.raises(ModelError):
        ModelClient(None)._parse(payload("tool_calls"))



# --- the warning is on the record as the Worker saw it ----------------------------


def test_the_evidence_package_holds_the_warning_as_the_worker_saw_it(
        tmp_path, monkeypatch):
    """The warning is the loop's text inside a tool result: the package keeps the
    `agent.warned` event that says so, the next request's messages carry the
    line where the Worker read it, the tool's own answer stays as it came, and
    `verify` accepts the package."""
    from agentctl import evidence, verify

    monkeypatch.setenv("AGENTCTL_EVIDENCE_ROOT", str(tmp_path / "evidence"))
    monkeypatch.delenv("EVIDENCE_SIGNING_KEY", raising=False)
    recorder = evidence.begin(project=1, task=7, epoch=2)
    client = _ScriptedClient([[_read_call("a.txt")], [_read_call("a.txt")]])
    loop.run_worker(sandbox=_box(), briefing=BRIEFING, client=client,
                    profile=_profile(tmp_path, max_turns=5,
                                     allowed_tools=EDIT_TOOLS),
                    correlation={"project": 1, "task": 7, "epoch": 2, "attempt": 5},
                    deadline_s=60)
    sealed = recorder.seal({})

    entries = [json.loads(line) for line in
               (Path(recorder.directory) / evidence.LOG).read_text().splitlines()]
    (warned,) = [entry for entry in entries if entry["kind"] == "agent.warned"]
    assert warned["fields"]["line"] == loop.STALL_WARNING
    assert warned["fields"]["stall_kind"] == "re-read"
    requests = [json.loads(evidence.read_blob(recorder.directory, entry["blob"]))
                for entry in entries if entry["kind"] == "model.request"
                and entry.get("blob")]
    last_tool = [m for m in requests[-1] if m["role"] == "tool"][-1]
    assert last_tool["content"] == f"hello\n\n{loop.STALL_WARNING}"
    results = [evidence.read_blob(recorder.directory, entry["blob"])
               for entry in entries if entry["kind"] == "tool.result"
               and entry.get("blob") and entry["fields"].get("name", "result")
               == "result"]
    assert b"hello\n" in results and not any(b"[Scheduler]" in r for r in results)
    points = verify.chain_points(recorder.directory, root=sealed.root)
    assert verify.overall(points) == verify.CONFIRMED, points
