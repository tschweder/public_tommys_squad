"""tests/test_anthropic_native.py — Anthropic's Messages API, natively.

A provider whose ``api`` is ``anthropic-messages`` is sent with Anthropic's own
SDK instead of an OpenAI Chat Completions body, for three things the compatible
layer cannot say: the prompt cache, ``output_config.effort`` and the refusal
stop reason. Proved here with no network — the SDK's client is a seam — and
with the SDK's own exception classes:

- **The request is the loop's conversation, translated.** The system prompt,
  the tool calls under the loop's own ids, and all results of one turn in one
  user message; nothing the current models refuse — no temperature, no
  tool_choice, no thinking — is sent.
- **The cache breakpoints sit where the prefix is stable,** and the
  conversation is append-only for such an endpoint, as for every other, until
  its context window forces an ageing: no old tool result is rewritten under a
  prefix the next request is about to read.
- **A refusal is a refusal,** not an empty turn; an SDK error is one of this
  client's own four, so the Scheduler spends the right budget.
- **Cached tokens are counted and priced as what they are,** and a model that
  cached and names no cache price is unpriced rather than guessed.
"""

from __future__ import annotations

import copy
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import anthropic  # noqa: E402
import httpx2  # noqa: E402

from agentctl import cost, debuglog, endpoints, queue  # noqa: E402
from agentctl.agent import anthropic_native as native  # noqa: E402
from agentctl.agent import loop, model  # noqa: E402
from scripts.bench import costs as bench_costs  # noqa: E402

KEY_ENV = "ANTHROPIC_API_KEY"

TOOLS = [{"type": "function", "function": {
    "name": "run", "description": "Run a command.",
    "parameters": {"type": "object", "properties": {"command": {"type": "string"}},
                   "required": ["command"]}}},
    {"type": "function", "function": {
        "name": "read_file", "description": "Read a file.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}]

MESSAGES = [
    {"role": "system", "content": "YOU ARE A WORKER"},
    {"role": "user", "content": "the briefing"},
    {"role": "assistant", "content": "I look first.", "tool_calls": [
        {"id": "call_1_0", "type": "function",
         "function": {"name": "run", "arguments": '{"command": "ls"}'}},
        {"id": "call_1_1", "type": "function",
         "function": {"name": "read_file", "arguments": '{"path": "a.py"}'}}]},
    {"role": "tool", "tool_call_id": "call_1_0", "content": "exit 0\na.py"},
    {"role": "tool", "tool_call_id": "call_1_1", "content": ""},
]


@pytest.fixture(autouse=True)
def _reset_sink():
    debuglog._reset_state()
    yield
    debuglog._reset_state()


@pytest.fixture(scope="module")
def provider() -> endpoints.Provider:
    return endpoints.load_catalog(REPO / "config" / "providers.yaml")[
        "anthropic-native"]


def an_endpoint(provider, *, reasoning=None, model_id="claude-opus-5-5"):
    return endpoints.Endpoint(
        profile="testwriter", provider=provider, base_url=None, model=model_id,
        api_key_env=KEY_ENV, temperature=None, reasoning=reasoning,
        context_window=None, version="v1", locality="remote")


def a_message(*, text="done", calls=(), stop="end_turn", usage=None, details=None):
    blocks = [SimpleNamespace(type="thinking", thinking="", signature="sig")]
    if text:
        blocks.append(SimpleNamespace(type="text", text=text))
    for index, (name, arguments) in enumerate(calls):
        blocks.append(SimpleNamespace(type="tool_use", id=f"toolu_{index}", name=name,
                                      input=arguments))
    return SimpleNamespace(
        content=blocks, stop_reason=stop, stop_details=details,
        usage=SimpleNamespace(**(usage or {
            "input_tokens": 40, "output_tokens": 7,
            "cache_read_input_tokens": 900, "cache_creation_input_tokens": 60})))


# --- the provider ------------------------------------------------------------------


def test_the_catalog_names_the_native_provider(provider):
    assert provider.api == "anthropic-messages"
    assert provider.base_url == "https://api.anthropic.com"
    assert provider.api_key_env == KEY_ENV
    assert provider.temperature == "never" and provider.tool_choice is False
    assert provider.passback == "none"
    assert provider.levels["off"] is None and provider.levels["minimal"] is None
    assert [provider.levels[level] for level in ("low", "medium", "high", "xhigh",
                                                 "max")] == [
        "low", "medium", "high", "xhigh", "max"]


def a_custom(**changes) -> dict:
    data = {"api": "anthropic-messages", "base_url": "https://api.anthropic.com",
            "api_key_env": "CLAUDE_API_KEY", "thinking_format": "anthropic-effort",
            "levels": {"high": "high"}, "temperature": "never",
            "tool_choice": False, "passback": "none"}
    data.update(changes)
    return data


def test_a_custom_provider_may_speak_the_messages_api():
    custom = endpoints.validate_provider("claude-direct", a_custom(), catalog=())
    assert custom.api == "anthropic-messages"


@pytest.mark.parametrize("changes, said", [
    ({"temperature": "always"}, "takes no temperature"),
    ({"tool_choice": True}, "never sent a tool_choice"),
    ({"passback": "reasoning"}, "sent no earlier reasoning back"),
    ({"thinking_format": "openai"}, "anthropic-effort"),
    ({"api": "grpc"}, "must be one of openai-chat, anthropic-messages"),
])
def test_what_the_messages_api_does_not_take_is_refused_where_it_is_written(
        changes, said):
    with pytest.raises(endpoints.EndpointError) as refusal:
        endpoints.validate_provider("claude-direct", a_custom(**changes), catalog=())
    assert said in str(refusal.value)


def test_the_effort_spelling_belongs_to_the_messages_api_alone():
    with pytest.raises(endpoints.EndpointError) as refusal:
        endpoints.validate_provider("other", a_custom(
            api="openai-chat", temperature="always", tool_choice=True), catalog=())
    assert "belongs to an anthropic-messages provider" in str(refusal.value)


# --- the request -------------------------------------------------------------------


def test_the_conversation_is_translated_and_what_the_loop_keeps_is_untouched():
    kept = copy.deepcopy(MESSAGES)

    system, messages = native.conversation(MESSAGES)

    assert MESSAGES == kept
    assert system == [{"type": "text", "text": "YOU ARE A WORKER"}]
    assert [message["role"] for message in messages] == ["user", "assistant", "user"]
    assert messages[1]["content"] == [
        {"type": "text", "text": "I look first."},
        {"type": "tool_use", "id": "call_1_0", "name": "run",
         "input": {"command": "ls"}},
        {"type": "tool_use", "id": "call_1_1", "name": "read_file",
         "input": {"path": "a.py"}}]


def test_every_result_of_one_turn_goes_back_in_one_user_message():
    """Split across several, the model stops calling tools in parallel."""
    _system, messages = native.conversation(MESSAGES)

    assert messages[2] == {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "call_1_0", "content": "exit 0\na.py"},
        # An empty result is still a result: the API refuses an empty block.
        {"type": "tool_result", "tool_use_id": "call_1_1", "content": "(no output)"}]}


def test_a_notice_after_the_results_is_its_own_user_turn():
    _system, messages = native.conversation(
        [*MESSAGES, {"role": "user", "content": "The turns above were written by x."}])

    assert [message["role"] for message in messages] == [
        "user", "assistant", "user", "user"]
    assert messages[3]["content"] == [
        {"type": "text", "text": "The turns above were written by x."}]


def test_an_assistant_turn_with_nothing_in_it_is_still_a_block():
    _system, messages = native.conversation(
        [{"role": "user", "content": "go"}, {"role": "assistant", "content": ""}])
    assert messages[1]["content"] == [{"type": "text", "text": "(no text)"}]


def test_the_request_names_nothing_the_current_models_refuse(provider):
    body = native.request(an_endpoint(provider), MESSAGES, TOOLS)

    assert sorted(body) == ["max_tokens", "messages", "model", "system", "tools"]
    assert body["model"] == "claude-opus-5-5"
    for refused in ("temperature", "tool_choice", "thinking", "top_p"):
        assert refused not in body
    assert body["tools"][0] == {
        "name": "run", "description": "Run a command.",
        "input_schema": TOOLS[0]["function"]["parameters"]}
    assert [tool["name"] for tool in body["tools"]] == ["run", "read_file"]


def test_the_cache_breakpoints_are_the_system_prompt_and_the_last_block(provider):
    """Tools render before the system prompt, so its breakpoint caches both;
    the second lets the next request read everything this one sent."""
    body = native.request(an_endpoint(provider), MESSAGES, TOOLS)

    marked = [("system", block) for block in body["system"]
              if "cache_control" in block]
    marked += [("tools", tool) for tool in body["tools"] if "cache_control" in tool]
    marked += [("messages", block) for message in body["messages"]
               for block in message["content"] if "cache_control" in block]
    assert [where for where, _block in marked] == ["system", "messages"]
    assert body["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert body["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in body["messages"][-1]["content"][0]


def test_the_prefix_of_the_next_request_is_this_request_byte_for_byte(provider):
    """Apart from the breakpoint that moves: what a cache read depends on."""
    endpoint = an_endpoint(provider)
    longer = [*MESSAGES,
              {"role": "assistant", "content": "now the file"},
              {"role": "user", "content": "go on"}]

    def bare(body):
        for message in body["messages"]:
            for block in message["content"]:
                block.pop("cache_control", None)
        return body

    first = bare(native.request(endpoint, MESSAGES, TOOLS))
    second = bare(native.request(endpoint, longer, TOOLS))

    assert second["system"] == first["system"] and second["tools"] == first["tools"]
    assert second["messages"][:len(first["messages"])] == first["messages"]


@pytest.mark.parametrize("level, sent", [(None, None), ("low", "low"),
                                         ("xhigh", "xhigh"), ("max", "max")])
def test_the_reasoning_level_is_sent_as_effort_and_none_sends_nothing(
        provider, level, sent):
    body = native.request(an_endpoint(provider, reasoning=level), MESSAGES, TOOLS)

    assert body.get("output_config") == (None if sent is None else {"effort": sent})


# --- the reply ---------------------------------------------------------------------


def test_a_reply_counts_the_whole_prompt_and_names_its_cached_parts():
    fields = native.reply_fields(a_message(calls=[("run", {"command": "ls"})],
                                           stop="tool_use"))

    assert fields["content"] == "done"
    assert fields["tool_calls"] == [{"id": "toolu_0", "name": "run",
                                     "arguments": {"command": "ls"}}]
    assert fields["tokens_in"] == 40 + 900 + 60 and fields["tokens_out"] == 7
    assert fields["cache_read"] == 900 and fields["cache_write"] == 60
    assert fields["finish_reason"] == "tool_calls"
    assert model.Reply(**fields).reasoning == ""


@pytest.mark.parametrize("stop, word", [("end_turn", "stop"), ("max_tokens", "length"),
                                        ("tool_use", "tool_calls")])
def test_stop_reasons_are_recorded_in_the_loops_words(stop, word):
    assert native.reply_fields(a_message(stop=stop))["finish_reason"] == word


# --- the client ----------------------------------------------------------------------


class Sdk:
    """What stands in for the SDK's client: it records and answers."""

    def __init__(self, answer):
        self.answer, self.sent, self.made = answer, [], []

    def install(self, monkeypatch):
        def make(**kwargs):
            self.made.append(kwargs)
            return self

        def send(client, body):
            self.sent.append(body)
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

        monkeypatch.setattr(native, "make_client", make)
        monkeypatch.setattr(native, "send", send)
        return self


def an_error(kind, status, message):
    response = httpx2.Response(status, request=httpx2.Request(
        "POST", "https://api.anthropic.com/v1/messages"))
    return kind(message, response=response, body=None)


def test_a_native_endpoint_is_sent_with_the_sdk_and_answers_a_reply(
        provider, monkeypatch):
    monkeypatch.setenv(KEY_ENV, "sk-ant-value")
    sdk = Sdk(a_message()).install(monkeypatch)
    client = model.ModelClient(None, timeout=42)

    reply = client.chat(MESSAGES, TOOLS, endpoint=an_endpoint(provider))
    client.chat(MESSAGES, TOOLS, endpoint=an_endpoint(provider))

    assert isinstance(reply, model.Reply) and reply.cache_read == 900
    assert sdk.made == [{"api_key": "sk-ant-value",
                         "base_url": "https://api.anthropic.com", "timeout": 42}], \
        "one client per address and key variable, with the key from the environment"
    assert sdk.sent[0]["model"] == "claude-opus-5-5"


def test_an_unset_key_is_refused_before_anything_is_sent(provider, monkeypatch):
    monkeypatch.delenv(KEY_ENV, raising=False)
    sdk = Sdk(a_message()).install(monkeypatch)

    with pytest.raises(model.EndpointRefused) as refusal:
        model.ModelClient(None).chat(MESSAGES, TOOLS, endpoint=an_endpoint(provider))

    assert refusal.value.reason == "key" and KEY_ENV in str(refusal.value)
    assert sdk.made == [] and sdk.sent == []


def test_what_leaves_the_host_is_redacted_like_every_request(provider, monkeypatch):
    monkeypatch.setenv(KEY_ENV, "sk-ant-value")
    sdk = Sdk(a_message()).install(monkeypatch)
    messages = [*MESSAGES[:2],
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "call_1_0", "type": "function", "function": {
                        "name": "run",
                        "arguments": '{"command": "export TOKEN=hunter2hunter2"}'}}]},
                {"role": "tool", "tool_call_id": "call_1_0",
                 "content": 'password = "hunter2hunter2"'}]

    model.ModelClient(None).chat(messages, TOOLS, endpoint=an_endpoint(provider))

    sent = repr(sdk.sent[0])
    assert "hunter2hunter2" not in sent and "<redacted>" in sent
    assert "sk-ant-value" not in sent


def test_a_refusal_is_the_models_failure_and_never_an_empty_turn(provider, monkeypatch):
    monkeypatch.setenv(KEY_ENV, "sk-ant-value")
    Sdk(a_message(text="", stop="refusal", details=SimpleNamespace(
        category="cyber", explanation="declined by a safety classifier"))
        ).install(monkeypatch)

    with pytest.raises(model.ModelError) as failure:
        model.ModelClient(None).chat(MESSAGES, TOOLS, endpoint=an_endpoint(provider))

    assert "refused" in str(failure.value) and "cyber" in str(failure.value)
    assert not isinstance(failure.value, model.InfraError)


@pytest.mark.parametrize("error, raised, reason", [
    (an_error(anthropic.AuthenticationError, 401, "invalid x-api-key"),
     model.EndpointRefused, "auth"),
    (an_error(anthropic.PermissionDeniedError, 403, "not allowed"),
     model.EndpointRefused, "auth"),
    (an_error(anthropic.NotFoundError, 404, "model: claude-opus-5-5 not found"),
     model.EndpointRefused, "model"),
    (an_error(anthropic.BadRequestError, 400, "prompt is too long: 1200000 tokens"),
     model.EndpointRefused, "context"),
    (an_error(anthropic.BadRequestError, 400,
              "output_config.effort: unsupported value"),
     model.EndpointRefused, "parameter"),
    (an_error(anthropic.BadRequestError, 400, "messages.3: unexpected tool_use_id"),
     model.EndpointError, None),
    (an_error(anthropic.RateLimitError, 429, "rate limited"), model.InfraError, None),
    (an_error(anthropic.InternalServerError, 529, "overloaded"), model.InfraError, None),
    (anthropic.APIConnectionError(request=httpx2.Request(
        "POST", "https://api.anthropic.com/v1/messages")), model.InfraError, None),
])
def test_an_sdk_error_is_one_of_the_clients_own_four(provider, monkeypatch, error,
                                                     raised, reason):
    """So the Scheduler spends the budget it always spent: configuration and
    an endpoint that did not answer are never the model's fault."""
    monkeypatch.setenv(KEY_ENV, "sk-ant-value")
    Sdk(error).install(monkeypatch)

    with pytest.raises(raised) as failure:
        model.ModelClient(None).chat(MESSAGES, TOOLS, endpoint=an_endpoint(provider))

    assert not isinstance(failure.value, model.ModelError)
    if reason is not None:
        assert failure.value.reason == reason
    assert failure.value.request["roles"] == ["system", "user", "assistant", "tool",
                                              "tool"]
    assert failure.value.request["model"] == "claude-opus-5-5"
    assert "sk-ant-value" not in str(failure.value) + str(failure.value.body)


def test_an_openai_shaped_endpoint_is_sent_as_it_always_was(monkeypatch):
    """The native path is one provider's: every other request is untouched."""
    sdk = Sdk(a_message()).install(monkeypatch)
    openai = endpoints.load_catalog(REPO / "config" / "providers.yaml")["openrouter"]
    endpoint = endpoints.Endpoint(
        profile="p", provider=openai, base_url=None, model="some/model",
        api_key_env="OPENROUTER_API_KEY", temperature=None, reasoning=None,
        context_window=None, version="v1", locality="remote")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    with pytest.raises(model.EndpointRefused):
        model.ModelClient(None).chat(MESSAGES, TOOLS, endpoint=endpoint)

    assert sdk.made == [] and sdk.sent == []


# --- the loop --------------------------------------------------------------------------


class Scripted:
    """A model client that answers a tool call per turn, then stops."""

    settings = None

    def __init__(self, turns: int):
        self.turns, self.seen = turns, []

    def chat(self, messages, tools, *, endpoint=None):
        self.seen.append(copy.deepcopy(messages))
        if len(self.seen) <= self.turns:
            return model.Reply(content="", tokens_in=1000, tokens_out=10,
                               finish_reason="tool_calls", cache_read=800,
                               cache_write=100, tool_calls=[
                                   {"id": "x", "name": "run", "arguments": {
                                       "command": f"echo {len(self.seen)}"}}])
        return model.Reply(content="done", tool_calls=[], tokens_in=1000,
                           tokens_out=10, finish_reason="stop", cache_read=900)


def a_loop(tmp_path, endpoint, *, turns=10, tiers=None):
    from test_agent_loop import BRIEFING, FakeSandbox, _profile

    client = Scripted(turns)
    result = loop.run_worker(
        sandbox=FakeSandbox(), briefing=BRIEFING,
        profile=_profile(tmp_path, max_turns=turns + 2), client=client,
        correlation={"project": 1, "task": 7, "epoch": 2}, deadline_s=30,
        endpoint_for=lambda: endpoint, tiers=tiers)
    return result, client


def test_the_conversation_is_append_only_for_an_endpoint_that_caches(
        tmp_path, provider):
    """A stub written into the middle would make every later turn pay for the
    rest of the prompt again: each request must begin with the one before it."""
    result, client = a_loop(tmp_path, an_endpoint(provider))

    assert result.stop_reason == "done" and len(client.seen) == 11
    for earlier, later in zip(client.seen, client.seen[1:]):
        assert later[:len(earlier)] == earlier
    assert not any("elided]" in str(message.get("content"))
                   for message in client.seen[-1])


def test_a_provider_without_a_cache_keeps_its_old_tool_results_too(tmp_path):
    """One rule for every provider, whether it caches the prefix or not: a
    provider that declares no prefix cache is no longer stubbed from the ninth
    turn on. Its window is not known,
    so it is never aged, and its conversation is append-only as well."""
    openai = endpoints.load_catalog(REPO / "config" / "providers.yaml")["openrouter"]
    endpoint = endpoints.Endpoint(
        profile="p", provider=openai, base_url=None, model="some/model",
        api_key_env="OPENROUTER_API_KEY", temperature=None, reasoning=None,
        context_window=None, version="v1", locality="remote")

    result, client = a_loop(tmp_path, endpoint)

    assert result.stop_reason == "done" and len(client.seen) == 11
    for earlier, later in zip(client.seen, client.seen[1:]):
        assert later[:len(earlier)] == earlier
    assert not any("elided]" in str(message.get("content"))
                   for message in client.seen[-1])


def test_cached_tokens_are_counted_beside_the_totals(tmp_path, provider):
    result, _client = a_loop(tmp_path, an_endpoint(provider), turns=2)

    assert result.usage == {"claude-opus-5-5": [3000, 30, 0, 0, 2500, 200, 0, 0]}
    assert queue.usage_fact(result.usage) == {"claude-opus-5-5": {
        "tokens_in": 3000, "tokens_out": 30,
        "tokens_cache_read": 2500, "tokens_cache_write": 200}}


def test_a_request_over_the_tier_counts_its_cached_part_there_too(tmp_path, provider):
    result, _client = a_loop(tmp_path, an_endpoint(provider, model_id="m"), turns=1,
                             tiers={"m": 500})

    assert result.usage == {"m": [2000, 20, 2000, 20, 1700, 100, 1700, 100]}


def test_a_reply_without_cached_tokens_keeps_the_usage_it_always_had(tmp_path):
    from test_agent_loop import _reply, _run

    result, _ = _run(tmp_path, lambda request: _reply(content="done"))

    assert result.usage == {"fake-model": [10, 5]}


# --- the price -------------------------------------------------------------------------


OPUS = cost.Price(input_per_million=Decimal(4), output_per_million=Decimal(20),
                  currency="USD", cache_read_per_million=Decimal("0.20"),
                  cache_write_per_million=Decimal(5))
HAIKU = cost.Price(input_per_million=Decimal("0.10"),
                   output_per_million=Decimal("0.50"), currency="USD",
                   above_prompt_tokens=100_000,
                   input_per_million_above=Decimal("0.50"),
                   output_per_million_above=Decimal("2.50"),
                   cache_read_per_million=Decimal("0.01"),
                   cache_write_per_million=Decimal("0.125"))
PLAIN = cost.Price(input_per_million=Decimal(4), output_per_million=Decimal(20),
                   currency="USD")


def test_a_cached_prompt_is_priced_part_by_part():
    """1M prompt tokens: 800k read, 100k written, 100k neither."""
    amount = cost._cost_of(1_000_000, 0, OPUS, cache=(800_000, 100_000, 0, 0))

    assert amount == Decimal("0.16") + Decimal("0.5") + Decimal("0.4")
    assert amount < cost._cost_of(1_000_000, 0, OPUS)


def test_over_the_threshold_a_cached_token_scales_as_an_uncached_one_does():
    amount = cost._cost_of(200_000, 0, HAIKU, 200_000, 0,
                           cache=(100_000, 0, 100_000, 0))

    # 100k uncached at 0.50, 100k read at 0.01 x (0.50 / 0.10).
    assert amount == Decimal("0.05") + Decimal("0.005")


def test_a_model_that_cached_and_has_no_cache_price_is_unpriced():
    """A cached token priced as an uncached one would be a guess."""
    assert cost._cost_of(1000, 10, PLAIN, cache=(800, 0, 0, 0)) is None

    attempt = {"model_id": "m", "model_usage": {"m": {
        "tokens_in": 1000, "tokens_out": 10, "tokens_cache_read": 800,
        "tokens_cache_write": 0}}}
    assert cost.attempt_cost(attempt, {"m": PLAIN}) is None
    assert cost.task_cost([attempt], {"m": PLAIN}) == {
        "cost": {}, "unpriced_tokens": 1010}
    assert cost.attempt_cost(attempt, {"m": OPUS}) is not None


def test_a_row_written_before_there_was_a_cache_is_priced_as_it_was():
    attempt = {"model_id": "m", "model_usage": {"m": [1_000_000, 0]}}
    assert cost.attempt_cost(attempt, {"m": OPUS}) == Decimal(4)
    assert cost.attempt_cost({"model_id": "m", "tokens_in": 1_000_000,
                              "tokens_out": 0}, {"m": PLAIN}) == Decimal(4)


def test_the_shipped_prices_name_both_cache_prices_or_neither(tmp_path):
    prices = cost.load_prices(REPO / "config" / "prices.yaml")
    assert prices["claude-opus-5-5"].cache_read_per_million == Decimal("0.20")
    assert prices["claude-opus-5-5"].cache_write_per_million == Decimal(5)

    half = tmp_path / "prices.yaml"
    half.write_text("models:\n  m:\n    input_per_million: 1\n"
                    "    output_per_million: 2\n    cache_read_per_million: 0.1\n"
                    "    currency: USD\n", encoding="utf-8")
    with pytest.raises(ValueError) as refusal:
        cost.load_prices(half)
    assert "cache_write_per_million" in str(refusal.value)


def test_the_benchmark_prices_an_events_cached_part():
    priced = bench_costs.priced(
        [(1, "test", "opus", 1_000_000, 0, 800_000, 100_000),
         (1, "test", "opus", 1_000_000, 0)], {"opus": OPUS})

    assert priced["tasks"][1]["usd"] == Decimal("1.06") + Decimal(4)
    assert priced["tasks"][1]["cache_read"] == 800_000

    unpriced = bench_costs.priced(
        [(1, "test", "plain", 1000, 0, 800, 0)], {"plain": PLAIN})
    assert unpriced["unpriced"] == ["plain"]


def test_the_parameters_a_native_request_carries_are_named(provider):
    """For the Evidence Package: the wire protocol, the model, the output cap
    and the effort — and no conversation, no tools, no key."""
    client = model.ModelClient(None)

    assert client.parameters(an_endpoint(provider, reasoning="high")) == {
        "api": "anthropic-messages", "model": "claude-opus-5-5",
        "max_tokens": native.MAX_TOKENS,
        "output_config": {"effort": "high"}}
    assert "output_config" not in client.parameters(an_endpoint(provider))
