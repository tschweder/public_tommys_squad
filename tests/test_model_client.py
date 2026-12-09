"""tests/test_model_client.py — a request built from
Endpoint Settings, a refused endpoint, and a reply that cannot be decoded.

The client speaks one wire protocol — OpenAI Chat Completions — to whichever
endpoint serves the profile, and the provider's rules decide what may be sent:
``temperature`` only where the provider honours it, a reasoning level in the
provider's own spelling, ``tool_choice`` omitted where the provider does not
take it, and the model's reasoning read back from ``reasoning_content`` or
``reasoning``.

An endpoint that refuses the request — an unset key variable, 401, 403, 404, a
400 naming the model or a parameter, an exceeded context window — is
configuration, never a model failure: the client raises ``EndpointRefused``,
which the Scheduler spends from the infrastructure budget with the gate
``config``.

A 200 whose body cannot be decoded — HTML, truncated JSON, bytes that are not
UTF-8 — is a *malformed reply*: the client raises ``ModelError`` at the
transport seam, so it spends the model budget and its diagnostics carry no
provider body.

What would reach the wire is read from a patched ``_request_json``; ``FakeModel``
serves the statuses a refusal is classified from, and proves that no request is
made at all without a key. ``RawEndpoint`` — a fake HTTP server that answers one
raw body — is the only double that can express a body the transport cannot
decode, because ``FakeModel`` always builds valid JSON.
"""

from __future__ import annotations

import io
import json
import sys
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import config, endpoints  # noqa: E402
from agentctl.agent import model as model_mod  # noqa: E402
from agentctl.agent.model import InfraError, ModelClient, ModelError  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import start_server  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
CATALOG_PATH = REPO / "config" / "providers.yaml"

# The deployment default a client without Endpoint Settings sends to.
DEPLOYMENT = "https://deployment.example.invalid/v1"

# A self-hosted provider names no public address, so its settings must give one.
LOCAL = "https://local.example.invalid/v1"

MESSAGES = [{"role": "user", "content": "hi"}]
TOOLS = [{"type": "function", "function": {"name": "run"}}]

# The body keys a reasoning level may be spelled in.
REASONING_KEYS = ("reasoning_effort", "reasoning", "thinking",
                  "chat_template_kwargs")


@pytest.fixture(scope="module")
def catalog() -> dict:
    return endpoints.load_catalog(CATALOG_PATH)


@pytest.fixture(autouse=True)
def _provider_keys(monkeypatch, catalog):
    """A deployment has its providers' keys in the environment; only
    the tests about the key itself are about its absence."""
    monkeypatch.setenv("EXAMPLE_API_KEY", "sk-example-not-a-real-key")
    for prov in catalog.values():
        monkeypatch.setenv(prov.api_key_env, "sk-example-not-a-real-key")


def settings(base_url=DEPLOYMENT, model_id="deployment-model", api_key=None):
    return config.ModelSettings(base_url=base_url, model_id=model_id,
                                api_key=api_key)


def client(**over) -> ModelClient:
    return ModelClient(settings(**over), timeout=5)


def provider(thinking_format="openai", *, levels=None, temperature="always",
             tool_choice=True, passback="none", base_url=LOCAL,
             api_key_env="EXAMPLE_API_KEY", name="test-provider"):
    """A provider of the catalog's own shape, for the rules under test."""
    return endpoints.Provider(
        name=name, api="openai-chat", base_url=base_url, api_key_env=api_key_env,
        thinking_format=thinking_format, levels=levels, temperature=temperature,
        tool_choice=tool_choice, passback=passback)


def endpoint_of(prov, **over):
    """An Endpoint as the resolver would hand the client."""
    fields = {"profile": "implementer", "provider": prov, "base_url": None,
              "model": "a-model", "api_key_env": prov.api_key_env,
              "temperature": None, "reasoning": None, "context_window": None,
              "version": "a-version"}
    fields.update(over)
    return endpoints.Endpoint(**fields)


def from_catalog(catalog, name, **given):
    """An Endpoint validated from the committed catalog, as a profile's is."""
    data = {"provider": name, "model": "a-model"}
    data.update(given)
    return endpoints.validate_endpoint("implementer", data, providers=catalog)


def reply_payload(*, reasoning_content=None, reasoning=None):
    message = {"role": "assistant", "content": "hello"}
    if reasoning_content is not None:
        message["reasoning_content"] = reasoning_content
    if reasoning is not None:
        message["reasoning"] = reasoning
    return {"choices": [{"message": message, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 4}}


class Capture:
    """A patched ``_request_json``: records the request, answers or refuses."""

    def __init__(self, payload=None, *, status=None, body=b""):
        self.calls = []
        self.payload = payload
        self.status = status
        self.body = body

    def __call__(self, url, body, headers, timeout):
        self.calls.append({"url": url, "body": json.loads(body.decode("utf-8")),
                           "headers": dict(headers)})
        if self.status is not None:
            raise urllib.error.HTTPError(url, self.status, "refused", {},
                                         io.BytesIO(self.body))
        return self.payload if self.payload is not None else reply_payload()

    @property
    def request(self) -> dict:
        assert self.calls, "no request reached the endpoint"
        return self.calls[0]

    @property
    def sent(self) -> dict:
        return self.request["body"]


def captured(monkeypatch, *args, **kwargs) -> Capture:
    capture = Capture(*args, **kwargs)
    monkeypatch.setattr(model_mod, "_request_json", capture)
    return capture


class RawEndpoint:
    """A fake endpoint that answers one raw body, byte for byte.

    ``FakeModel`` builds valid JSON from a dict, so it cannot express a body the
    transport cannot decode. This server returns the bytes it was given behind
    the status it was given — the reply a real provider sends when a proxy
    answers HTML for it, when a stream is cut mid-object, or when the body is
    not UTF-8.
    """

    def __init__(self, body: bytes, status: int = 200):
        self.body = body
        self.status = status
        self.requests = 0
        self._httpd = None
        self._thread = None

    def start(self) -> str:
        endpoint = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # keep the test output clean
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                endpoint.requests += 1
                self.send_response(endpoint.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(endpoint.body)))
                self.end_headers()
                self.wfile.write(endpoint.body)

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


# --- the request a provider's rules build ---------------------------------------


@pytest.mark.parametrize("name, given, expected", [
    ("openai", {"reasoning": "high"}, {"reasoning_effort": "high"}),
    ("openai", {"reasoning": "minimal"}, {"reasoning_effort": "minimal"}),
    ("deepseek", {"reasoning": "low"},
     {"thinking": {"type": "enabled"}, "reasoning_effort": "low"}),
    ("deepseek", {"reasoning": "medium"},
     {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}),
    ("deepseek", {"reasoning": "off"}, {"thinking": {"type": "disabled"}}),
    ("openrouter", {"reasoning": "xhigh"}, {"reasoning": {"effort": "xhigh"}}),
    ("openrouter", {"reasoning": "off"}, {"reasoning": {"effort": "none"}}),
    ("vllm", {"reasoning": "off", "base_url": LOCAL},
     {"reasoning_effort": "none"}),
])
def test_a_reasoning_level_reaches_the_wire_in_the_providers_own_spelling(
        catalog, monkeypatch, name, given, expected):
    capture = captured(monkeypatch)
    client().chat(MESSAGES, TOOLS, endpoint=from_catalog(catalog, name, **given))

    for key, value in expected.items():
        assert capture.sent[key] == value
    for key in REASONING_KEYS:
        if key not in expected:
            assert key not in capture.sent, f"{name} {given} must not send {key}"


def test_the_qwen_chat_template_format_toggles_enable_thinking(monkeypatch):
    capture = captured(monkeypatch)
    prov = provider("qwen-chat-template", levels={"off": "none", "high": "high"})
    for level, enabled in (("high", True), ("off", False)):
        capture.calls.clear()
        client().chat(MESSAGES, TOOLS, endpoint=endpoint_of(prov, reasoning=level))
        assert capture.sent["chat_template_kwargs"] == {"enable_thinking": enabled}
        for key in REASONING_KEYS:
            if key != "chat_template_kwargs":
                assert key not in capture.sent


def test_a_level_the_provider_maps_to_null_sends_nothing(monkeypatch):
    """The openai format omits reasoning_effort when the level has no value."""
    capture = captured(monkeypatch)
    client().chat(MESSAGES, TOOLS, endpoint=endpoint_of(
        provider("openai", levels={"off": None}), reasoning="off"))
    assert "reasoning_effort" not in capture.sent


def test_a_provider_that_maps_no_level_sends_no_reasoning_field(monkeypatch):
    capture = captured(monkeypatch)
    client().chat(MESSAGES, TOOLS, endpoint=endpoint_of(
        provider("openai", levels=None), reasoning="high"))
    for key in REASONING_KEYS:
        assert key not in capture.sent


def test_the_none_format_sends_no_reasoning_field(monkeypatch):
    """The deployment default's format: the level is recorded, never sent."""
    capture = captured(monkeypatch)
    client().chat(MESSAGES, TOOLS, endpoint=endpoint_of(
        provider("none", levels={"high": "high"}), reasoning="high"))
    for key in REASONING_KEYS:
        assert key not in capture.sent


def test_no_reasoning_level_sends_no_reasoning_field(monkeypatch):
    capture = captured(monkeypatch)
    client().chat(MESSAGES, TOOLS, endpoint=endpoint_of(
        provider("deepseek", levels={"high": "high"})))
    for key in REASONING_KEYS:
        assert key not in capture.sent


@pytest.mark.parametrize("rule, reasoning, value, sent", [
    ("always", None, 0.2, True),
    ("always", "high", 0.2, True),
    ("always", None, None, False),
    ("never", None, 0.2, False),
    ("when_reasoning_off", None, 0.2, True),
    ("when_reasoning_off", "off", 0.2, True),
    ("when_reasoning_off", "high", 0.2, False),
])
def test_the_temperature_is_sent_only_where_the_provider_honours_it(
        monkeypatch, rule, reasoning, value, sent):
    capture = captured(monkeypatch)
    ep = endpoint_of(provider("openai", levels={"off": None, "high": "high"},
                              temperature=rule),
                     temperature=value, reasoning=reasoning)
    client().chat(MESSAGES, TOOLS, endpoint=ep)

    if sent:
        assert capture.sent["temperature"] == 0.2
    else:
        assert "temperature" not in capture.sent


def test_tool_choice_is_sent_only_where_the_provider_honours_it(monkeypatch):
    capture = captured(monkeypatch)
    for honoured in (True, False):
        capture.calls.clear()
        client().chat(MESSAGES, TOOLS, endpoint=endpoint_of(
            provider("openai", levels=None, tool_choice=honoured)))
        if honoured:
            assert capture.sent["tool_choice"] == "auto"
        else:
            assert "tool_choice" not in capture.sent


def test_the_catalog_entry_that_refuses_tool_choice_does_not_get_it(catalog,
                                                                    monkeypatch):
    capture = captured(monkeypatch)
    client().chat(MESSAGES, TOOLS,
                  endpoint=from_catalog(catalog, "ollama", base_url=LOCAL))
    assert "tool_choice" not in capture.sent


def test_the_url_is_the_endpoints_address_else_the_providers(monkeypatch):
    capture = captured(monkeypatch)
    prov = provider("openai", levels=None,
                    base_url="https://provider.example.invalid/v1")

    client().chat(MESSAGES, TOOLS, endpoint=endpoint_of(prov))
    assert capture.request["url"] == \
        "https://provider.example.invalid/v1/chat/completions"

    capture.calls.clear()
    client().chat(MESSAGES, TOOLS, endpoint=endpoint_of(
        prov, base_url="https://endpoint.example.invalid/v2"))
    assert capture.request["url"] == \
        "https://endpoint.example.invalid/v2/chat/completions"


def test_a_base_url_that_ends_in_a_slash_is_not_doubled(monkeypatch):
    """A deployment may configure a base URL with a trailing slash.

    ``WORKER_BASE_URL`` did, and every Worker attempt was refused with a bare
    ``404 Not Found`` while ``scripts/probe_model.py`` — sending the same model
    to the same host — was green: the endpoint path built
    ``/v1//chat/completions``, because only the no-endpoint path stripped the
    slash. Both paths must build one URL.
    """
    capture = captured(monkeypatch)
    client(base_url=DEPLOYMENT + "/").chat(MESSAGES, TOOLS)
    assert capture.request["url"] == DEPLOYMENT + "/chat/completions"

    capture.calls.clear()
    client().chat(MESSAGES, TOOLS,
                  endpoint=endpoint_of(provider("openai", levels=None,
                                                base_url=LOCAL + "/")))
    assert capture.request["url"] == LOCAL + "/chat/completions"

    capture.calls.clear()
    client().chat(MESSAGES, TOOLS, endpoint=endpoint_of(
        provider("openai", levels=None),
        base_url="https://endpoint.example.invalid/v2/"))
    assert capture.request["url"] == \
        "https://endpoint.example.invalid/v2/chat/completions"


def test_the_body_names_the_endpoints_model_and_the_messages(monkeypatch):
    capture = captured(monkeypatch)
    client().chat(MESSAGES, TOOLS,
                  endpoint=endpoint_of(provider("openai", levels=None)))
    assert capture.sent["model"] == "a-model"
    assert capture.sent["messages"] == MESSAGES
    assert capture.sent["tools"] == TOOLS


# --- the key: a name resolved at request time -----------------------------------


def test_an_unset_key_variable_is_refused_before_any_request(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-not-a-real-secret")
    monkeypatch.delenv("MISSING_API_KEY", raising=False)
    capture = captured(monkeypatch)
    ep = endpoint_of(provider("deepseek", levels=None,
                              api_key_env="MISSING_API_KEY"))

    with pytest.raises(model_mod.EndpointRefused) as excinfo:
        client().chat(MESSAGES, TOOLS, endpoint=ep)

    assert excinfo.value.reason == "key"
    assert capture.calls == []                       # refused before any I/O
    assert "MISSING_API_KEY" in str(excinfo.value)   # the name, never the value
    for value in config.secret_values():
        assert value not in str(excinfo.value)


def test_an_empty_key_variable_is_refused_too(monkeypatch):
    monkeypatch.setenv("EMPTY_API_KEY", "")
    capture = captured(monkeypatch)
    ep = endpoint_of(provider("deepseek", levels=None,
                              api_key_env="EMPTY_API_KEY"))

    with pytest.raises(model_mod.EndpointRefused) as excinfo:
        client().chat(MESSAGES, TOOLS, endpoint=ep)

    assert excinfo.value.reason == "key"
    assert "EMPTY_API_KEY" in str(excinfo.value)
    assert capture.calls == []


def test_no_request_reaches_a_live_endpoint_without_a_key(monkeypatch):
    monkeypatch.delenv("MISSING_API_KEY", raising=False)
    fake = FakeModel(lambda request: {"content": "hi"})
    url = fake.start()
    try:
        ep = endpoint_of(provider("deepseek", levels=None,
                                  api_key_env="MISSING_API_KEY", base_url=url))
        with pytest.raises(model_mod.EndpointRefused):
            client().chat(MESSAGES, TOOLS, endpoint=ep)
        assert fake.requests == 0
    finally:
        fake.stop()


def test_the_key_is_read_at_request_time(monkeypatch):
    capture = captured(monkeypatch)
    ep = endpoint_of(provider("deepseek", levels=None))

    monkeypatch.setenv("EXAMPLE_API_KEY", "sk-first")
    client().chat(MESSAGES, TOOLS, endpoint=ep)
    assert capture.request["headers"]["Authorization"] == "Bearer sk-first"

    capture.calls.clear()
    monkeypatch.setenv("EXAMPLE_API_KEY", "sk-second")
    client().chat(MESSAGES, TOOLS, endpoint=ep)
    assert capture.request["headers"]["Authorization"] == "Bearer sk-second"


def test_a_provider_without_a_key_variable_sends_no_authorization(monkeypatch):
    capture = captured(monkeypatch)
    ep = endpoint_of(provider("vllm", levels=None, api_key_env=""),
                     api_key_env="")

    client().chat(MESSAGES, TOOLS, endpoint=ep)

    assert "Authorization" not in capture.request["headers"]
    assert capture.sent["model"] == "a-model"


# --- a refused endpoint is configuration ----------------------------------------


REFUSALS = [
    (401, b'{"error": "invalid api key"}', "auth"),
    (403, b'{"error": "forbidden"}', "auth"),
    (404, b'{"error": "no such model"}', "model"),
    (400, b'{"error": "a-model does not exist"}', "parameter"),
    (400, b'{"error": "unsupported value for temperature"}', "parameter"),
    (400, b'{"error": "unknown parameter: thinking"}', "parameter"),
    (400, b'{"error": "reasoning_effort is not supported here"}', "parameter"),
    (400, b'{"error": "maximum context length is 8192 tokens"}', "context"),
    (400, b'{"error": "this model\'s context window is 8192"}', "context"),
]


@pytest.mark.parametrize("status, body, reason", REFUSALS)
def test_a_refused_endpoint_is_classified_by_its_status_and_body(
        monkeypatch, status, body, reason):
    capture = captured(monkeypatch, status=status, body=body)
    ep = endpoint_of(provider("deepseek", levels={"high": "high"}),
                     reasoning="high")

    with pytest.raises(model_mod.EndpointRefused) as excinfo:
        client().chat(MESSAGES, TOOLS, endpoint=ep)

    assert excinfo.value.reason == reason
    assert len(capture.calls) == 1      # a refusal is never retried


def test_a_refused_endpoint_is_neither_a_model_nor_an_infrastructure_error():
    assert issubclass(model_mod.EndpointRefused, RuntimeError)
    assert not issubclass(model_mod.EndpointRefused, ModelError)
    assert not issubclass(model_mod.EndpointRefused, InfraError)


@pytest.mark.parametrize("status", [400, 418])
def test_every_other_4xx_is_an_endpoint_error_and_never_a_model_failure(
        monkeypatch, status):
    """A status with no model reply judged no work: it is the endpoint's own
    failure, spent from the infrastructure budget, and it is not retried here —
    the same request would be refused the same way."""
    capture = captured(monkeypatch, status=status,
                       body=b'{"error": "scripted failure"}')

    with pytest.raises(model_mod.EndpointError) as excinfo:
        client().chat(MESSAGES, TOOLS,
                      endpoint=endpoint_of(provider("openai", levels=None)))

    assert isinstance(excinfo.value, InfraError)
    assert not isinstance(excinfo.value, ModelError)
    assert len(capture.calls) == 1


def test_a_429_is_retried_like_a_5xx_and_ends_as_infrastructure(monkeypatch):
    monkeypatch.setattr(model_mod.time, "sleep", lambda _s: None)
    capture = captured(monkeypatch, status=429, body=b'{"error": "slow down"}')

    with pytest.raises(InfraError) as excinfo:
        client().chat(MESSAGES, TOOLS,
                      endpoint=endpoint_of(provider("openai", levels=None)))

    assert excinfo.value.status == 429
    assert len(capture.calls) == 4


def test_an_endpoint_error_carries_the_status_the_body_and_the_requests_shape(
        monkeypatch):
    """What the next 400 is diagnosed from: the status, what the endpoint
    said, and the *shape* of what was sent — roles, sizes and call ids, never a
    message's content."""
    body = json.dumps({"error": {"message": "messages.3: unexpected tool_use_id"}})
    captured(monkeypatch, status=400, body=body.encode("utf-8"))
    messages = [
        {"role": "system", "content": "SECRET-SYSTEM-TEXT"},
        {"role": "user", "content": "SECRET-BRIEFING"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_1_0", "type": "function",
             "function": {"name": "run", "arguments": "{\"command\": \"ls\"}"}}]},
        {"role": "tool", "tool_call_id": "call_1_0", "content": "SECRET-OUTPUT"},
    ]

    with pytest.raises(model_mod.EndpointError) as excinfo:
        client().chat(messages, TOOLS,
                      endpoint=endpoint_of(provider("openai", levels=None)))

    error = excinfo.value
    assert error.status == 400
    assert "unexpected tool_use_id" in error.body
    assert "unexpected tool_use_id" in str(error)
    shape = error.request
    assert shape["model"] == "a-model"
    assert shape["roles"] == ["system", "user", "assistant", "tool"]
    assert shape["messages"][2]["tool_calls"] == ["call_1_0"]
    assert shape["messages"][3]["tool_call_id"] == "call_1_0"
    assert shape["messages"][3]["chars"] == len("SECRET-OUTPUT")
    assert "SECRET" not in json.dumps(shape)


def test_a_refusal_and_a_5xx_carry_the_status_and_the_body_too(monkeypatch):
    monkeypatch.setattr(model_mod.time, "sleep", lambda _s: None)
    ep = endpoint_of(provider("openai", levels=None))
    captured(monkeypatch, status=401, body=b'{"error": "invalid api key"}')
    with pytest.raises(model_mod.EndpointRefused) as refused:
        client().chat(MESSAGES, TOOLS, endpoint=ep)
    captured(monkeypatch, status=503, body=b'{"error": "unavailable"}')
    with pytest.raises(InfraError) as down:
        client().chat(MESSAGES, TOOLS, endpoint=ep)

    assert (refused.value.status, down.value.status) == (401, 503)
    assert "invalid api key" in refused.value.body
    assert "unavailable" in down.value.body
    assert refused.value.request["roles"] and down.value.request["roles"]


def test_the_recorded_body_is_bounded_and_redacted(monkeypatch):
    body = ("Authorization: Bearer abcdef123456\n" + "x" * 9000).encode("utf-8")
    captured(monkeypatch, status=400, body=body)

    with pytest.raises(model_mod.EndpointError) as excinfo:
        client().chat(MESSAGES, TOOLS,
                      endpoint=endpoint_of(provider("openai", levels=None)))

    assert len(excinfo.value.body) <= model_mod.BODY_LIMIT
    assert "abcdef123456" not in excinfo.value.body


# --- the redaction never breaks the request it protects -------------------------

# Source a Worker really writes — a tokenizer — and what the pattern redaction
# makes of it. On 2026-12-08 two attempts at a calculator Task died of
# ``HTTP 400: Bad Request``: the redaction ran over the *serialised* body, its
# ``token = …`` rule consumed the backslash of an escaped quote, and the JSON
# that left the host ended its string early.
TOKENIZER = 'token = "+"\nif token == "(":\n    password = "x"\nAuthorization: yes\n'


def test_a_request_whose_text_trips_the_redaction_is_still_valid_json(monkeypatch):
    sent = []

    def record(url, body, headers, timeout):
        sent.append(body)
        return reply_payload()

    monkeypatch.setattr(model_mod, "_request_json", record)
    arguments = json.dumps({"path": "calc.py", "content": TOKENIZER})
    messages = [
        {"role": "user", "content": "write a tokenizer"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_1_0", "type": "function",
             "function": {"name": "write_file", "arguments": arguments}}]},
        {"role": "tool", "tool_call_id": "call_1_0", "content": TOKENIZER},
    ]

    client().chat(messages, TOOLS,
                  endpoint=endpoint_of(provider("openai", levels=None)))

    body = json.loads(sent[0].decode("utf-8"))      # the wire body parses
    assert [m["role"] for m in body["messages"]] == ["user", "assistant", "tool"]
    call = body["messages"][1]["tool_calls"][0]
    inner = json.loads(call["function"]["arguments"])   # and so do the arguments
    assert inner["path"] == "calc.py"
    assert body["messages"][2]["tool_call_id"] == "call_1_0"


def test_a_secret_in_a_message_is_still_redacted_on_the_wire(monkeypatch):
    sent = []

    def record(url, body, headers, timeout):
        sent.append(body)
        return reply_payload()

    monkeypatch.setattr(model_mod, "_request_json", record)
    messages = [{"role": "user",
                 "content": "curl -H 'Authorization: Bearer abcdef123456' x"}]

    client().chat(messages, TOOLS,
                  endpoint=endpoint_of(provider("openai", levels=None)))

    assert b"abcdef123456" not in sent[0]
    assert b"<redacted>" in sent[0]


def test_a_malformed_reply_stays_a_model_failure(monkeypatch):
    captured(monkeypatch, {"choices": []})

    with pytest.raises(ModelError):
        client().chat(MESSAGES, TOOLS,
                      endpoint=endpoint_of(provider("openai", levels=None)))


def test_a_5xx_is_still_an_infrastructure_failure(monkeypatch):
    monkeypatch.setattr(model_mod.time, "sleep", lambda _s: None)
    capture = captured(monkeypatch, status=503, body=b'{"error": "unavailable"}')

    with pytest.raises(InfraError):
        client().chat(MESSAGES, TOOLS,
                      endpoint=endpoint_of(provider("openai", levels=None)))

    assert len(capture.calls) == 4      # one call plus the client's three retries


def test_the_detail_carries_at_most_300_characters_of_the_body(monkeypatch):
    body = json.dumps({"error": "temperature " + "x" * 400}).encode("utf-8")
    captured(monkeypatch, status=400, body=body)

    with pytest.raises(model_mod.EndpointRefused) as excinfo:
        client().chat(MESSAGES, TOOLS, endpoint=endpoint_of(
            provider("openai", levels=None), temperature=0.2))

    assert excinfo.value.reason == "parameter"
    assert len(excinfo.value.detail) == 300
    assert excinfo.value.detail in body.decode("utf-8")


def test_a_400_naming_a_key_this_request_did_not_send_is_no_parameter_refusal(
        monkeypatch):
    """Only a body key *this request sent* makes a 400 a parameter refusal: a
    provider that was never asked for a temperature did not refuse one. It is
    the endpoint's own error, never configuration and never the model's."""
    captured(monkeypatch, status=400,
             body=b'{"error": "temperature is out of range"}')

    with pytest.raises(model_mod.EndpointError):
        client().chat(MESSAGES, TOOLS,
                      endpoint=endpoint_of(provider("openai", levels=None)))


# --- a reply that cannot be decoded is a model failure --------------------------

HTML_BODY = b"<!doctype html><html><body>502 Bad Gateway</body></html>"
# A stream cut mid-object: the bytes end where more were expected.
TRUNCATED_JSON = b'{"choices": [{"message": {"content": "hi"'
# Valid JSON bytes that are not valid UTF-8.
INVALID_UTF8 = b'{"choices": [{"message": {"content": "\xff\xfe"}}]}'

UNDECODABLE = [("html", HTML_BODY), ("truncated json", TRUNCATED_JSON),
               ("invalid utf-8", INVALID_UTF8)]


@pytest.mark.parametrize("label, body", UNDECODABLE, ids=[case[0] for case in UNDECODABLE])
def test_a_body_that_cannot_be_decoded_is_a_model_failure(label, body):
    """A 200 whose body is not UTF-8 or not JSON is a malformed reply:
    the client raises ``ModelError`` at the transport seam, so
    the Scheduler spends the model budget instead of crashing to the reaper.
    It is neither an ``InfraError`` nor an ``EndpointRefused`` — those spend the
    other budget and mean something else — and no raw provider body reaches the
    exception's text."""
    server = RawEndpoint(body)
    url = server.start()
    try:
        with pytest.raises(ModelError) as excinfo:
            client(base_url=url).chat(MESSAGES, TOOLS)
    finally:
        server.stop()

    error = excinfo.value
    assert not isinstance(error, InfraError), f"{label} is not infrastructure"
    assert not isinstance(error, model_mod.EndpointRefused), f"{label} is not a refusal"
    # The provider's own words never reach an exception, an event or a log line.
    assert body.decode("utf-8", "replace") not in str(error)
    assert server.requests == 1, "a malformed reply is not retried"


def test_a_valid_body_with_no_choices_is_still_a_model_failure():
    """The shape check that has always been there keeps working (``_parse``)."""
    server = RawEndpoint(b'{"id": "x", "choices": []}')
    url = server.start()
    try:
        with pytest.raises(ModelError):
            client(base_url=url).chat(MESSAGES, TOOLS)
    finally:
        server.stop()
    assert server.requests == 1


# --- the model's own reasoning, read back (FILE 1b) ----------------------------


@pytest.mark.parametrize("message, expected", [
    ({"reasoning_content": "the thought"}, "the thought"),
    ({"reasoning": "the thought"}, "the thought"),
    ({"reasoning_content": "first", "reasoning": "second"}, "first"),
    ({}, ""),
])
def test_the_models_reasoning_is_read_from_both_fields(monkeypatch, message,
                                                       expected):
    captured(monkeypatch, reply_payload(**message))

    reply = client().chat(MESSAGES, TOOLS,
                          endpoint=endpoint_of(provider("openai", levels=None)))

    assert reply.reasoning == expected


def test_an_empty_reasoning_content_falls_through_to_reasoning(monkeypatch):
    """vLLM answers in ``reasoning`` and used to answer an empty
    ``reasoning_content`` (the research note's pitfall 8)."""
    captured(monkeypatch, reply_payload(reasoning_content="", reasoning="the thought"))

    reply = client().chat(MESSAGES, TOOLS,
                          endpoint=endpoint_of(provider("openai", levels=None)))

    assert reply.reasoning == "the thought"


# --- a call with no endpoint is the deployment default (FILE 1c) ---------------


def test_a_call_without_an_endpoint_sends_exactly_todays_body(monkeypatch):
    capture = captured(monkeypatch)

    reply = client(base_url=DEPLOYMENT + "/", api_key="sk-deployment").chat(
        MESSAGES, TOOLS)

    assert capture.request["url"] == DEPLOYMENT + "/chat/completions"
    assert capture.request["headers"] == {"Content-Type": "application/json",
                                          "Authorization": "Bearer sk-deployment"}
    assert capture.sent == {"model": "deployment-model", "messages": MESSAGES,
                            "tools": TOOLS, "tool_choice": "auto"}
    assert reply.reasoning == ""


def test_a_call_without_an_endpoint_ignores_the_environment(monkeypatch):
    """The deployment default's key is the client's own setting:
    a provider variable in the environment changes nothing."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-not-a-real-secret")
    capture = captured(monkeypatch)

    client().chat(MESSAGES, TOOLS)

    assert "Authorization" not in capture.request["headers"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([str(Path(__file__).resolve()), "-q"]))


# --- what a request carries, as a record -----------------------------------------


def test_the_parameters_of_a_request_are_the_ones_it_sends(monkeypatch):
    """An Evidence Package names the model's parameters from the client itself:
    the same rules that build the body build the record, so one cannot say what
    the other does not send."""
    capture = captured(monkeypatch)
    ep = endpoint_of(provider("openai", levels={"off": None, "high": "high"},
                              temperature="always", tool_choice=True),
                     temperature=0.2, reasoning="high")

    named = client().parameters(ep)
    client().chat(MESSAGES, TOOLS, endpoint=ep)

    sent = {key: value for key, value in capture.sent.items()
            if key not in ("messages", "tools")}
    assert named == {"api": "openai-chat", **sent}
    assert named["temperature"] == 0.2 and named["reasoning_effort"] == "high"
    # What is not sent is not named: the provider's own default applies.
    assert "seed" not in named and "max_tokens" not in named


def test_the_deployment_default_names_its_own_parameters():
    assert client().parameters(None) == {
        "api": "openai-chat", "model": "deployment-model", "tool_choice": "auto"}


def test_a_servers_own_prefix_cache_is_counted_and_not_priced(monkeypatch):
    """llama.cpp, vLLM and others answer how much of the prompt their prefix
    cache served (`usage.prompt_tokens_details.cached_tokens`). It is counted
    so a run can say what the cache did, and kept apart from `cache_read`,
    which is priced: a provider's cache price is the catalog's to name."""
    payload = reply_payload()
    payload["usage"] = {"prompt_tokens": 5240, "completion_tokens": 57,
                        "prompt_tokens_details": {"cached_tokens": 5172}}
    captured(monkeypatch, payload)

    reply = client().chat(MESSAGES, TOOLS,
                          endpoint=endpoint_of(provider("openai", levels=None)))

    assert reply.cached == 5172
    assert reply.cache_read == 0 and reply.tokens_in == 5240


def test_a_reply_without_cache_details_counts_none(monkeypatch):
    captured(monkeypatch, reply_payload())

    reply = client().chat(MESSAGES, TOOLS,
                          endpoint=endpoint_of(provider("openai", levels=None)))

    assert reply.cached == 0
