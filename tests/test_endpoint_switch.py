"""tests/test_endpoint_switch.py — the conversation survives a switch
of endpoint.

The provider, the base URL and the model may change between two
requests of one attempt. Three things break a tool loop across that switch, and
this file pins all three:

- a tool-call id one provider issued and another refuses: the loop records
  ``call_<turn>_<index>`` when the reply is recorded, and never stores or
  resends the provider's own id (a Responses id is 450 characters long);
- a model's reasoning that one provider requires back — DeepSeek's thinking
  mode answers ``400`` to a tool loop whose assistant turns lack
  ``reasoning_content`` — and another does not accept: it is kept beside the
  turn that wrote it and rendered only where the target's ``passback`` rule
  asks for it;
- a history larger than the target's context window: refused before it is sent,
  naming both numbers, and spent from the infrastructure budget.

The conversation stays in one provider-neutral form (``agentctl/agent/history``)
and the loop renders it for the endpoint of each request. Two scripted servers
stand in for the models: a DeepSeek-thinking-mode one, and a plain
OpenAI-style one that records every body it receives. Both are test doubles in
this file, because the shared ``agentctl.testing.fake_model`` cannot carry a
model's ``reasoning_content``. No test here calls a model.

Nothing in this file is a Docker-tier test: the Sandbox's exec is emulated, and
the one Scheduler test replaces its dispatch seam, exactly as the model client's and the
endpoint reload's tests do.
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import attempt, carry, config, debuglog, endpoints, queue  # noqa: E402
from agentctl.agent import history  # noqa: E402
from agentctl.agent.loop import run_worker  # noqa: E402
from agentctl.agent.model import EndpointRefused, ModelClient  # noqa: E402
from agentctl.sandbox import ExecResult  # noqa: E402
from _support import _git, _project_row, _release_debug_sink, start_server  # noqa: E402,F401

REPO = Path(__file__).resolve().parent.parent
CATALOG_PATH = REPO / "config" / "providers.yaml"
#: The committed catalog: the passback rules under test are its own.
PROVIDERS = endpoints.load_catalog(CATALOG_PATH)

PROFILE = "testwriter"
BRIEFING = "Fix the bug in src/x.py"
SYSTEM = "YOU ARE A WORKER"
ALL_TOOLS = ["read_file", "write_file", "list_dir", "run"]

# The model ids the two scripted servers answer as.
THINKING_MODEL = "thinking-model"
PLAIN_MODEL = "plain-model"

# A provider-issued id in the shape the research note names: an OpenAI Responses
# id is 450+ characters, and Anthropic accepts at most 64 of its own alphabet —
# so the provider's own ids can never be the loop's canonical ones.
PROVIDER_ID = "resp_" + "z" * 450

# The endpoint that spends the infrastructure budget in the Scheduler test.
CONTEXT_WINDOW = 1024

OWNER = "tommy"
REPO_NAME = "demo"
DEFAULT_BRANCH = "main"
CARRY_PROFILE = "reporter"  # a report Stage: no Acceptance Command needed


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    """Every provider these tests name resolves a key *name*, never a value.

    The key is the deployment's, in the environment; the scripted
    servers ignore it.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-not-a-real-key")
    monkeypatch.setenv("VLLM_API_KEY", "sk-not-a-real-key")


def _endpoint(provider, base_url, model, **extra):
    """Valid Endpoint Settings for the committed catalog's ``provider``."""
    data = {"provider": provider, "model": model, "base_url": base_url}
    data.update(extra)
    return endpoints.validate_endpoint(PROFILE, data, providers=PROVIDERS)


def _fixed(endpoint):
    """One endpoint for every request of an attempt."""
    return lambda: endpoint


class Switcher:
    """The endpoint each request gets: one sequence entry each, the last repeating.

    The human saves Endpoint Settings between two turns of a running attempt;
    this is that save, without the files.
    """

    def __init__(self, *sequence):
        self.sequence = sequence
        self.calls = 0

    def __call__(self):
        endpoint = self.sequence[min(self.calls, len(self.sequence) - 1)]
        self.calls += 1
        return endpoint


# --- the two scripted servers ---------------------------------------------------


def _respond(handler, code, payload):
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class ScriptedModel:
    """A scripted OpenAI-compatible server on 127.0.0.1, recording every body.

    ``reply(request)`` returns the assistant message to answer with — including
    ``reasoning_content``, which the shared ``FakeModel`` cannot express — or an
    int HTTP status to fail with.
    """

    def __init__(self, reply):
        self.reply = reply
        self.seen = []
        self._httpd = None
        self._thread = None

    def start(self) -> str:
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # keep the test output clean
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                request = json.loads(self.rfile.read(length) or b"{}")
                server.seen.append(request)
                answer = server.reply(request)
                if isinstance(answer, int):
                    _respond(self, answer, {"error": "the request was refused"})
                    return
                message = {"role": "assistant", "content": answer.get("content", "")}
                if answer.get("reasoning_content") is not None:
                    message["reasoning_content"] = answer["reasoning_content"]
                if answer.get("tool_calls"):
                    message["tool_calls"] = [
                        {"id": call.get("id") or f"provider-{index}",
                         "type": "function",
                         "function": {"name": call["name"],
                                      "arguments": json.dumps(call.get("arguments", {}))}}
                        for index, call in enumerate(answer["tool_calls"])
                    ]
                _respond(self, 200, {
                    "object": "chat.completion",
                    "model": request.get("model", "fake"),
                    "choices": [{
                        "index": 0,
                        "message": message,
                        "finish_reason": "tool_calls" if answer.get("tool_calls") else "stop",
                    }],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                })

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = start_server(self._httpd)
        return f"http://127.0.0.1:{self._httpd.server_address[1]}/v1"

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None


def _scripted(steps, *, thinking=False):
    """Answer each request with the next step: a tool call, or a final text.

    A step is ``(tool_name, arguments)`` for a tool call or a ``str`` for the
    final answer. ``thinking`` makes every answer carry ``reasoning_content``
    and answers ``400`` to a tool-carrying request whose assistant turns do not
    carry it back — DeepSeek's thinking mode, which requires exactly that (the
    research note's first pitfall).
    """
    def responder(request):
        responder.seen.append(request)
        index = len(responder.seen) - 1
        if thinking and request.get("tools"):
            for message in request["messages"]:
                if (message.get("role") == "assistant"
                        and "reasoning_content" not in message):
                    return 400
        step = steps[index] if index < len(steps) else steps[-1]
        if isinstance(step, str):
            answer = {"content": step}
        else:
            name, arguments = step
            answer = {"content": "",
                      "tool_calls": [{"id": PROVIDER_ID if thinking else "plain-1",
                                      "name": name, "arguments": arguments}]}
        if thinking:
            answer["reasoning_content"] = f"thinking {index + 1}"
        return answer

    responder.seen = []
    return responder


def _assistants(body) -> list:
    return [message for message in body["messages"]
            if message.get("role") == "assistant"]


def _tools(body) -> list:
    return [message for message in body["messages"] if message.get("role") == "tool"]


def _notices(body) -> list:
    return [message for message in body["messages"]
            if message.get("role") == "user"
            and str(message.get("content", "")).startswith("[model changed:")]


def _events(monkeypatch) -> list:
    """Every ``emit()``, so a test can assert what the loop recorded."""
    records = []

    def sink(component, kind, **fields):
        records.append((component, kind, fields))

    monkeypatch.setattr(debuglog, "emit", sink)
    return records


def _of(records, kind) -> list:
    return [fields for _component, emitted, fields in records if emitted == kind]


# --- the loop, with an emulated Sandbox ------------------------------------------


class FakeSandbox:
    """The loop's tool calls, emulated in memory — no Docker in these tests."""

    def __init__(self):
        self.calls = []

    def exec(self, command, *, timeout, stdin=None):
        self.calls.append((command, timeout, stdin))
        return ExecResult(0, "ok", False, False)


class _StubSandbox:
    """The one Attempt seam's container, stood in for — still no Docker.

    The seam creates the Sandbox itself, so a test that replaces the Worker's
    loop replaces this too: the export, the briefing and the cleanup around it
    stay the real ones.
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


def _profile(tmp_path, *, allowed_tools=None, max_turns=8):
    prompt = tmp_path / "sys.md"
    prompt.write_text(SYSTEM, encoding="utf-8")
    return {"name": PROFILE, "stage": "test", "system_prompt": str(prompt),
            "allowed_tools": ALL_TOOLS if allowed_tools is None else allowed_tools,
            "max_turns": max_turns, "timeout": 60}


def _loop(tmp_path, endpoint_for, *, briefing=BRIEFING, allowed_tools=None,
          base_url="http://127.0.0.1:1/v1"):
    return run_worker(
        sandbox=FakeSandbox(),
        briefing=briefing,
        profile=_profile(tmp_path, allowed_tools=allowed_tools),
        client=ModelClient(config.ModelSettings(base_url=base_url,
                                                model_id=PLAIN_MODEL,
                                                api_key=None), timeout=10),
        correlation={"project": 1, "task": 7, "epoch": 2},
        deadline_s=30,
        endpoint_for=endpoint_for,
    )


def _write(path) -> tuple:
    return ("write_file", {"path": path, "content": path})


# --- the whole tool loop on a thinking endpoint ----------------------------------


def test_a_whole_tool_loop_on_a_thinking_endpoint_passes(tmp_path):
    """Reasoning is kept beside its turn and passed back verbatim."""
    thinking = ScriptedModel(_scripted([_write("a.txt"), _write("b.txt"), "done"],
                                       thinking=True))
    base_url = thinking.start()
    try:
        endpoint = _endpoint("deepseek", base_url, THINKING_MODEL)
        result = _loop(tmp_path, _fixed(endpoint), base_url=base_url)
    finally:
        thinking.stop()

    assert result.stop_reason == "done" and result.finished is True
    assert len(thinking.seen) == 3

    second = thinking.seen[1]
    assistant = _assistants(second)[0]
    assert assistant["reasoning_content"] == "thinking 1"
    assert assistant["tool_calls"][0]["id"] == "call_1_0"
    assert _tools(second)[0]["tool_call_id"] == "call_1_0"
    assert result.models == [THINKING_MODEL]


# --- a switch, mid-attempt --------------------------------------------------------


def test_a_switch_mid_attempt_renders_for_the_new_endpoint(tmp_path, monkeypatch):
    """Canonical ids, no reasoning field, and exactly one notice per switch."""
    records = _events(monkeypatch)
    thinking = ScriptedModel(_scripted([_write("a.txt"), _write("b.txt")],
                                       thinking=True))
    plain = ScriptedModel(_scripted([_write("c.txt"), "done"]))
    thinking_url, plain_url = thinking.start(), plain.start()
    try:
        deepseek = _endpoint("deepseek", thinking_url, THINKING_MODEL)
        vllm = _endpoint("vllm", plain_url, PLAIN_MODEL)
        result = _loop(tmp_path, Switcher(deepseek, deepseek, vllm),
                       base_url=plain_url)
    finally:
        thinking.stop()
        plain.stop()

    assert result.stop_reason == "done" and result.finished is True
    assert result.models == [THINKING_MODEL, PLAIN_MODEL]
    assert len(plain.seen) == 2, "the last two turns are the plain endpoint's"

    body = plain.seen[1]
    # the target's own passback rule: the field is not sent at all
    for assistant in _assistants(body):
        assert "reasoning_content" not in assistant
        assert "reasoning" not in assistant

    # canonical ids, on both sides of every call
    assert [call["id"] for assistant in _assistants(body)
            for call in assistant["tool_calls"]] == ["call_1_0", "call_2_0", "call_3_0"]
    assert [message["tool_call_id"] for message in _tools(body)] == \
        ["call_1_0", "call_2_0", "call_3_0"]

    # one notice per switch, naming the model that wrote the turns above
    notices = _notices(body)
    assert len(notices) == 1
    assert THINKING_MODEL in notices[0]["content"]
    assert PLAIN_MODEL in notices[0]["content"]

    # the provider's own id never reaches a request, in either direction
    assert PROVIDER_ID not in json.dumps(thinking.seen + plain.seen)

    switched = _of(records, "agent.endpoint_switched")
    assert len(switched) == 1
    assert switched[0]["old"] == THINKING_MODEL
    assert switched[0]["new"] == PLAIN_MODEL


def test_a_switch_back_carries_empty_reasoning_on_foreign_turns(tmp_path):
    """The foreign turn is passed back as "", and the thinking server accepts it."""
    thinking = ScriptedModel(_scripted([_write("a.txt"), "done"], thinking=True))
    plain = ScriptedModel(_scripted([_write("b.txt")]))
    thinking_url, plain_url = thinking.start(), plain.start()
    try:
        deepseek = _endpoint("deepseek", thinking_url, THINKING_MODEL)
        vllm = _endpoint("vllm", plain_url, PLAIN_MODEL)
        result = _loop(tmp_path, Switcher(deepseek, vllm, deepseek),
                       base_url=plain_url)
    finally:
        thinking.stop()
        plain.stop()

    # the third request goes back to the thinking endpoint and gets no 400
    assert result.stop_reason == "done" and result.finished is True
    assert len(thinking.seen) == 2

    back = thinking.seen[1]
    own, foreign = _assistants(back)
    assert own["reasoning_content"] == "thinking 1", "its own turn comes back verbatim"
    assert foreign["reasoning_content"] == "", "another model wrote that turn"

    assert len(_notices(plain.seen[0])) == 1
    assert len(_notices(back)) == 2, "one notice per switch, and there were two"


def test_provider_issued_ids_never_reach_a_request(tmp_path):
    """A 450-character Responses id is recorded as ``call_<turn>_<index>``."""
    thinking = ScriptedModel(_scripted([_write("a.txt"), "done"], thinking=True))
    base_url = thinking.start()
    try:
        endpoint = _endpoint("deepseek", base_url, THINKING_MODEL)
        result = _loop(tmp_path, _fixed(endpoint), base_url=base_url)
    finally:
        thinking.stop()

    assert result.stop_reason == "done"
    assert len(PROVIDER_ID) > 64
    assert PROVIDER_ID not in json.dumps(thinking.seen)
    assert [call["id"] for body in thinking.seen for assistant in _assistants(body)
            for call in assistant["tool_calls"]] == ["call_1_0"]
    assert [message["tool_call_id"] for body in thinking.seen
            for message in _tools(body)] == ["call_1_0"]


# --- a history the target cannot hold --------------------------------------------


def test_a_history_larger_than_the_context_window_is_refused(tmp_path):
    """Refused before it is sent, naming both numbers — never truncated."""
    plain = ScriptedModel(_scripted(["done"]))
    plain_url = plain.start()
    briefing = "x" * 40_000
    try:
        endpoint = _endpoint("vllm", plain_url, PLAIN_MODEL,
                             context_window=CONTEXT_WINDOW)
        with pytest.raises(EndpointRefused) as refused:
            _loop(tmp_path, _fixed(endpoint), briefing=briefing,
                  allowed_tools=[], base_url=plain_url)
    finally:
        plain.stop()

    assert refused.value.reason == "context"
    # The first request did not fit: the Scheduler reads the turn to know that
    # no second attempt can (carry._refusal_is_final).
    assert refused.value.turn == 1
    assert plain.seen == [], "a refused history is never sent"

    rendered = history.render([{"role": "system", "content": SYSTEM},
                               {"role": "user", "content": briefing}], endpoint)
    estimated = history.estimate_tokens(rendered, [])
    assert estimated > CONTEXT_WINDOW
    assert str(estimated) in str(refused.value), "the history's size is named"
    assert str(CONTEXT_WINDOW) in str(refused.value), "the window is named"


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


def test_a_context_refusal_spends_the_infrastructure_budget(conn, forge_root,
                                                            tmp_path, monkeypatch):
    """A refused history is configuration: the infra budget, never the model's."""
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

    project = _project_row(conn, project_id)
    engine = config.EngineSettings()
    deps = carry.Deps(
        engine=engine,
        forge=FakeForgejo(),
        model=ModelClient(config.ModelSettings(base_url="http://127.0.0.1:1/v1",
                                               model_id=PLAIN_MODEL, api_key=None),
                          timeout=5),
        model_id=PLAIN_MODEL,
        git_user="tomsquad-bot",
        git_token="not-a-real-token",
        forge_url=str(forge_root),
        root=tmp_path / "checkouts",
        paused=lambda project_id: False,
        clock=time.monotonic,
    )

    def refuse(*args, **kwargs):
        raise EndpointRefused("context", "the history is about 12000 tokens and"
                                         " the profile's context window is 1024")

    # One attempt runs through the Attempt seam, so the refusal is raised
    # inside it — the real ordering and the real cleanup — with only the
    # container standing in, because this test is about the budget it spends.
    monkeypatch.setattr(attempt, "Sandbox", _StubSandbox)
    monkeypatch.setattr(attempt, "run_worker", refuse)

    claim = queue.claim(conn, project_id, "tester-1", 300, 1)
    assert claim is not None
    assert carry.carry(conn, claim, project, deps) == "failed"

    rows = conn.execute(
        "SELECT outcome, reason FROM attempts WHERE task_id = %s AND epoch = %s"
        " ORDER BY id", (task_id, claim.epoch)).fetchall()
    assert len(rows) == engine.infra_retry_max, \
        "the infrastructure budget is spent, not the model's"
    assert engine.retry_max_attempts != engine.infra_retry_max
    assert {row[0] for row in rows} == {"infra_error"}
    assert all("context" in row[1] for row in rows)


# --- the renderer itself ----------------------------------------------------------


def test_render_never_mutates_its_input_and_drops_every_private_key():
    endpoint = _endpoint("deepseek", "https://example.invalid/v1", THINKING_MODEL)
    messages = [
        {"role": "system", "content": "s"},
        {"role": "assistant", "content": "a", "_reasoning": "why",
         "_by": history.identity(endpoint),
         "tool_calls": [{"id": "call_1_0", "type": "function",
                         "function": {"name": "run", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_1_0", "content": "t"},
    ]
    before = copy.deepcopy(messages)
    rendered = history.render(messages, endpoint)

    assert messages == before, "render never mutates its input"
    assert rendered is not messages
    for original, clean in zip(messages, rendered):
        assert clean is not original
        assert not [key for key in clean if key.startswith("_")]
    assert rendered[1]["reasoning_content"] == "why"
    assert rendered[1]["tool_calls"] == messages[1]["tool_calls"]

    # a turn another model wrote is passed back as an empty string
    foreign = _endpoint("deepseek", "https://example.invalid/v1", "another-model")
    assert history.render(messages, foreign)[1]["reasoning_content"] == ""

    # the field a provider wants is the one its passback rule names
    openrouter = _endpoint("openrouter", "https://example.invalid/v1", THINKING_MODEL)
    assert history.render(messages, openrouter)[1]["reasoning"] == ""

    # a provider whose rule is "none" gets no reasoning field at all
    plain = _endpoint("vllm", "https://example.invalid/v1", PLAIN_MODEL)
    assert "reasoning_content" not in history.render(messages, plain)[1]

    # the estimate is the characters of the rendered history and the tools, / 4
    tools = [{"type": "function", "function": {"name": "run"}}]
    assert history.estimate_tokens(rendered, tools) == (
        len(json.dumps(rendered, ensure_ascii=False))
        + len(json.dumps(tools, ensure_ascii=False))) // 4
