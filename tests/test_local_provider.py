"""tests/test_local_provider.py — a local OpenAI-compatible server, as a provider.

The core presupposes no provider: a local server (llama.cpp's server, vLLM,
Ollama) is reached through the same Chat Completions client as every other, and
everything that differs is a value in the catalog or in a profile's Endpoint
Settings, never a branch on a provider's name:

- **the catalog** carries a generic ``local`` entry, and every self-hosted entry
  says how the server reuses a prompt it has seen (``prefix_cache``);
- **the locality** of a self-hosted provider may be declared ``local`` in the
  Endpoint Settings, because the same server software may run on this host or
  another; undeclared it stays remote, and a provider with a public address is
  remote by construction;
- **the Endpoint Settings** take a maximum output, a request timeout that suits
  a slow CPU run, and the briefing variant, and an endpoint that sets none of
  them keeps the version it had;
- **the request** carries ``max_tokens`` and ``cache_prompt`` exactly when the
  settings and the provider say so, and waits as long as the endpoint allows;
- **the loop** treats every provider alike: whether a server caches the
  prefix changes nothing about which tool results it keeps, and it names no
  provider.

No model is called and no network request is made.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import endpoints  # noqa: E402
from agentctl.agent import anthropic_native, loop  # noqa: E402
from agentctl.agent import model as model_mod  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
CATALOG_PATH = REPO / "config" / "providers.yaml"
SELF_HOSTED = ("vllm", "llama-cpp", "ollama", "local")


@pytest.fixture(scope="module")
def catalog() -> dict:
    return endpoints.load_catalog(CATALOG_PATH)


def provider_data(**over) -> dict:
    data = {
        "api": "openai-chat",
        "base_url": "http://127.0.0.1:8080/v1",
        "api_key_env": "LAB_API_KEY",
        "thinking_format": "none",
        "levels": None,
        "temperature": "always",
        "tool_choice": False,
        "passback": "none",
    }
    data.update(over)
    return data


def local(catalog, **over) -> endpoints.Endpoint:
    data = {"provider": "local", "model": "qwen2.5-coder-3b-instruct",
            "base_url": "http://model:8080/v1", "locality": "local"}
    data.update(over)
    return endpoints.validate_endpoint("implementer", data, providers=catalog)


def refused(call, *args, key: str, **kwargs) -> str:
    with pytest.raises(endpoints.EndpointError) as excinfo:
        call(*args, **kwargs)
    message = str(excinfo.value)
    assert key in message, f"the refusal must name {key!r}: {message}"
    return message


# --- the catalog ----------------------------------------------------------------


def test_the_catalog_carries_a_generic_local_server(catalog):
    entry = catalog["local"]
    assert entry.api == endpoints.API
    assert entry.base_url is None, "a local server's address is the profile's"
    assert endpoints.KEY_ENV_RE.match(entry.api_key_env)
    # A server of unknown make: nothing it might not take is sent.
    assert entry.levels is None and entry.tool_choice is False
    assert entry.thinking_format == "none" and entry.passback == "none"


def test_every_self_hosted_entry_says_how_its_server_reuses_a_prefix(catalog):
    assert catalog["llama-cpp"].prefix_cache == "cache_prompt"
    for name in ("vllm", "ollama", "local"):
        assert catalog[name].prefix_cache == "automatic", name
    assert catalog["anthropic-native"].prefix_cache == "automatic"
    for name in ("openai", "deepseek", "openrouter"):
        assert catalog[name].prefix_cache == "none", name


def test_prefix_cache_is_optional_and_checked(catalog):
    assert endpoints.validate_provider(
        "lab", provider_data(), catalog=catalog).prefix_cache == "none"
    assert endpoints.validate_provider(
        "lab", provider_data(prefix_cache="cache_prompt"),
        catalog=catalog).prefix_cache == "cache_prompt"
    refused(endpoints.validate_provider, "lab",
            provider_data(prefix_cache="sometimes"), catalog=catalog,
            key="prefix_cache")


# --- the locality ---------------------------------------------------------------


def test_a_self_hosted_catalog_provider_takes_its_declared_locality(catalog):
    for name in SELF_HOSTED:
        endpoint = endpoints.validate_endpoint(
            "implementer", {"provider": name, "model": "m", "locality": "local",
                            "base_url": "http://model:8080/v1"},
            providers=catalog)
        assert endpoint.locality == endpoints.LOCALITY_LOCAL, name
        assert endpoints.validate_endpoint(
            "implementer", {"provider": name, "model": "m", "locality": "remote",
                            "base_url": "https://gpu.example.invalid/v1"},
            providers=catalog).locality == endpoints.LOCALITY_REMOTE, name


def test_a_self_hosted_catalog_provider_without_a_declaration_stays_remote(catalog):
    endpoint = endpoints.validate_endpoint(
        "implementer", {"provider": "llama-cpp", "model": "m",
                        "base_url": "http://model:8080/v1"}, providers=catalog)
    assert endpoint.locality == endpoints.LOCALITY_REMOTE


def test_a_provider_with_a_public_address_stays_remote(catalog):
    refused(endpoints.validate_endpoint, "implementer",
            {"provider": "deepseek", "model": "m", "locality": "local"},
            providers=catalog, key="remote by construction")


# --- the Endpoint Settings --------------------------------------------------------


def test_the_settings_take_a_maximum_output_a_timeout_and_a_briefing(catalog):
    endpoint = local(catalog, max_output=1024, request_timeout=1800, briefing="compact",
                     context_window=8192)
    assert endpoint.max_output == 1024
    assert endpoint.request_timeout == 1800
    assert endpoint.briefing == "compact"
    assert endpoint.context_window == 8192


@pytest.mark.parametrize("key, value", [
    ("max_output", 0), ("max_output", "1024"), ("max_output", True),
    ("request_timeout", 5), ("request_timeout", 50000), ("request_timeout", 1.5),
    ("briefing", "short"),
])
def test_a_malformed_new_setting_is_refused_by_its_key(catalog, key, value):
    refused(local, catalog, key=key, **{key: value})


def test_an_output_that_fills_the_whole_context_is_refused(catalog):
    refused(local, catalog, key="max_output", max_output=8192,
            context_window=8192)


def test_settings_without_the_new_keys_keep_their_version(catalog):
    endpoint = endpoints.validate_endpoint(
        "implementer", {"provider": "deepseek", "model": "a-model"},
        providers=catalog)
    form = endpoints.canonical(endpoint)
    for key in ("max_output", "request_timeout", "briefing"):
        assert key not in form, key
    assert "prefix_cache" not in form["provider"]
    assert endpoint.max_output is None and endpoint.request_timeout is None
    assert endpoint.briefing == "full"


def test_a_new_setting_changes_the_version(catalog):
    assert local(catalog).version != local(catalog, max_output=512).version
    assert local(catalog).version != local(catalog, briefing="compact").version


# --- the request ----------------------------------------------------------------


class Capture:
    def __init__(self):
        self.calls = []

    def __call__(self, url, body, headers, timeout):
        self.calls.append({"url": url, "body": json.loads(body.decode("utf-8")),
                           "timeout": timeout})
        return {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1}}


@pytest.fixture
def capture(monkeypatch):
    sent = Capture()
    monkeypatch.setattr(model_mod, "_request_json", sent)
    monkeypatch.setenv("LOCAL_API_KEY", "placeholder")
    monkeypatch.setenv("LLAMA_CPP_API_KEY", "placeholder")
    return sent


MESSAGES = [{"role": "user", "content": "hi"}]


def test_the_maximum_output_is_sent_as_max_tokens(catalog, capture):
    model_mod.ModelClient(None).chat(MESSAGES, [], endpoint=local(catalog, max_output=700))
    assert capture.calls[0]["body"]["max_tokens"] == 700


def test_without_a_maximum_output_none_is_sent(catalog, capture):
    model_mod.ModelClient(None).chat(MESSAGES, [], endpoint=local(catalog))
    assert "max_tokens" not in capture.calls[0]["body"]


def test_a_server_that_caches_on_request_is_asked_to(catalog, capture):
    endpoint = endpoints.validate_endpoint(
        "implementer", {"provider": "llama-cpp", "model": "m", "locality": "local",
                        "base_url": "http://model:8080/v1"}, providers=catalog)
    model_mod.ModelClient(None).chat(MESSAGES, [], endpoint=endpoint)
    assert capture.calls[0]["body"]["cache_prompt"] is True

    model_mod.ModelClient(None).chat(MESSAGES, [], endpoint=local(catalog))
    assert "cache_prompt" not in capture.calls[1]["body"]


def test_the_request_waits_as_long_as_the_endpoint_allows(catalog, capture):
    client = model_mod.ModelClient(None, timeout=300)
    client.chat(MESSAGES, [], endpoint=local(catalog, request_timeout=3600))
    client.chat(MESSAGES, [], endpoint=local(catalog))
    assert [call["timeout"] for call in capture.calls] == [3600, 300]


def test_the_native_request_takes_the_maximum_output(catalog):
    endpoint = endpoints.validate_endpoint(
        "implementer", {"provider": "anthropic-native", "model": "m",
                        "max_output": 4096}, providers=catalog)
    assert anthropic_native.request(endpoint, MESSAGES, [])["max_tokens"] == 4096
    plain = endpoints.validate_endpoint(
        "implementer", {"provider": "anthropic-native", "model": "m"},
        providers=catalog)
    assert (anthropic_native.request(plain, MESSAGES, [])["max_tokens"]
            == anthropic_native.MAX_TOKENS)


# --- the loop -------------------------------------------------------------------


def test_the_loop_ages_every_provider_by_one_rule():
    """A prefix cache exempts no provider from the ageing: the loop does not
    read ``prefix_cache``. ``test_agent_loop.test_every_provider_is_aged_by_the_same_rule`` shows
    the same conversation aged alike on a caching and a non-caching provider."""
    source = (REPO / "agentctl" / "agent" / "loop.py").read_text(encoding="utf-8")
    assert "prefix_cache" not in source
    assert not hasattr(loop, "_caches_prompt")


def test_the_loop_names_no_provider():
    source = (REPO / "agentctl" / "agent" / "loop.py").read_text(encoding="utf-8")
    assert "anthropic" not in source.lower()
