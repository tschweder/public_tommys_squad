"""tests/test_endpoints.py — the provider catalog and Endpoint
Settings.

Three properties, one file. The committed catalog describes each predefined
provider without naming a model; a profile's Endpoint Settings have exactly one
validation, which refuses every malformed shape by the key it is about; and a
key is only ever *named* — a variable ending in ``_API_KEY`` — so no key value
can reach a file, an event or a version.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentctl import config, endpoints, profiles  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
CATALOG_PATH = REPO / "config" / "providers.yaml"
EXAMPLE_PATH = REPO / "profiles" / "endpoints" / "_example.yaml"
PROVIDERS_ENV_EXAMPLE = REPO / "providers.env.example"

# The predefined providers, in the order the catalog lists them.
CATALOG = ("openai", "deepseek", "openrouter", "vllm", "llama-cpp", "ollama",
           # any other server that speaks Chat Completions, on this host or near
           "local",
           # Anthropic's own Messages API, sent with Anthropic's SDK.
           "anthropic-native")


@pytest.fixture(scope="module")
def catalog() -> dict:
    return endpoints.load_catalog(CATALOG_PATH)


def provider_data(**over) -> dict:
    """A valid custom provider, so each refusal is the one thing under test."""
    data = {
        "api": "openai-chat",
        "base_url": "https://gateway.example.invalid/v1",
        "api_key_env": "EXAMPLE_API_KEY",
        "thinking_format": "openai",
        "levels": {"off": None, "low": "low", "high": "high"},
        "temperature": "always",
        "tool_choice": True,
        "passback": "none",
    }
    data.update(over)
    return data


def endpoint_data(**over) -> dict:
    """Valid Endpoint Settings for the deepseek catalog entry."""
    data = {"provider": "deepseek", "model": "a-model"}
    data.update(over)
    return data


def refused(call, *args, key: str, **kwargs) -> str:
    """Call something that must refuse, and return the message naming ``key``."""
    with pytest.raises(endpoints.EndpointError) as excinfo:
        call(*args, **kwargs)
    message = str(excinfo.value)
    assert key in message, f"the refusal must name {key!r}: {message}"
    return message


# --- the committed catalog ------------------------------------------------------


def test_the_committed_catalog_validates(catalog):
    assert tuple(catalog) == CATALOG
    for name, provider in catalog.items():
        assert provider.name == name
        assert provider.api == ("anthropic-messages" if name == "anthropic-native"
                                else "openai-chat")
        assert endpoints.KEY_ENV_RE.match(provider.api_key_env)


def test_the_catalog_entries_carry_exactly_the_provider_keys(catalog):
    data = yaml.safe_load(CATALOG_PATH.read_text(encoding="utf-8"))
    assert tuple(data) == CATALOG
    for name, entry in data.items():
        assert (set(endpoints.PROVIDER_KEYS) <= set(entry)
                <= set(endpoints.PROVIDER_KEYS) | set(endpoints.OPTIONAL_PROVIDER_KEYS)), name
        assert "model" not in entry


def test_the_catalog_names_no_model_id():
    """A committed catalog entry says where its provider answers, never which
    model serves a profile."""
    text = CATALOG_PATH.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    for entry in data.values():
        assert not any(key in entry for key in ("model", "model_id", "models"))
    for pattern in ("qwen2", "llama3", "gpt-4", "gpt-3"):
        assert pattern not in text.lower()


def test_the_catalog_takes_the_value_that_sends_less_where_the_note_is_unverified(catalog):
    """The research note marks llama.cpp's effort set and every passback it does
    not state UNVERIFIED, so those entries send less."""
    assert catalog["llama-cpp"].levels is None
    assert catalog["llama-cpp"].tool_choice is False
    assert catalog["vllm"].levels is not None          # reasoning_effort is real
    assert catalog["ollama"].tool_choice is False      # Ollama refuses tool_choice
    for name in ("openai", "vllm", "llama-cpp", "ollama"):
        assert catalog[name].passback == "none", name
    # the two the note verifies and requires back
    assert catalog["deepseek"].passback == "reasoning_content"
    assert catalog["openrouter"].passback == "reasoning"
    # a self-hosted server has no public address in the catalog
    for name in ("vllm", "llama-cpp", "ollama"):
        assert catalog[name].base_url is None, name


def test_every_level_the_catalog_maps_is_a_level(catalog):
    for name, provider in catalog.items():
        for level in (provider.levels or {}):
            assert level in endpoints.LEVELS, f"{name}: {level}"


# --- validate_provider, one refusal at a time -----------------------------------


def test_validate_provider_refuses_an_unknown_key(catalog):
    refused(endpoints.validate_provider, "custom", provider_data(model="x"),
            catalog=catalog, key="model")


def test_validate_provider_refuses_a_missing_key(catalog):
    data = provider_data()
    del data["passback"]
    refused(endpoints.validate_provider, "custom", data, catalog=catalog, key="passback")


def test_validate_provider_refuses_an_api_the_client_does_not_speak(catalog):
    """Two are spoken: OpenAI Chat Completions, and Anthropic's Messages API
    (tests/test_anthropic_native.py). Anything else is refused where it is
    written."""
    refused(endpoints.validate_provider, "custom",
            provider_data(api="openai-responses"), catalog=catalog, key="api")


def test_validate_provider_refuses_a_thinking_format_outside_the_tuple(catalog):
    refused(endpoints.validate_provider, "custom",
            provider_data(thinking_format="qwen"), catalog=catalog,
            key="thinking_format")


def test_validate_provider_refuses_a_passback_outside_the_tuple(catalog):
    refused(endpoints.validate_provider, "custom",
            provider_data(passback="reasoning_text"), catalog=catalog, key="passback")


def test_validate_provider_refuses_a_temperature_rule_outside_the_tuple(catalog):
    refused(endpoints.validate_provider, "custom",
            provider_data(temperature="sometimes"), catalog=catalog, key="temperature")


def test_validate_provider_refuses_a_level_outside_levels(catalog):
    refused(endpoints.validate_provider, "custom",
            provider_data(levels={"ultra": "ultra"}), catalog=catalog, key="levels")


def test_validate_provider_refuses_a_key_variable_that_is_not_one(catalog):
    refused(endpoints.validate_provider, "custom",
            provider_data(api_key_env="DEEPSEEK_TOKEN"), catalog=catalog,
            key="api_key_env")
    refused(endpoints.validate_provider, "custom",
            provider_data(api_key_env="lower_api_key"), catalog=catalog,
            key="api_key_env")


def test_validate_provider_refuses_a_base_url_that_is_not_http(catalog):
    refused(endpoints.validate_provider, "custom",
            provider_data(base_url="ftp://gateway.example.invalid/v1"), catalog=catalog,
            key="base_url")


def test_validate_provider_refuses_a_name_that_shadows_the_catalog(catalog):
    refused(endpoints.validate_provider, "deepseek", provider_data(),
            catalog=catalog, key="deepseek")


def test_validate_provider_refuses_a_name_that_is_not_a_safe_file_name(catalog):
    refused(endpoints.validate_provider, "Lab VLLM", provider_data(),
            catalog=catalog, key="Lab VLLM")
    refused(endpoints.validate_provider, "../escape", provider_data(),
            catalog=catalog, key="../escape")


def test_validate_provider_reserves_the_planner_name(catalog):
    """The Planner's own settings live in profiles/endpoints/planner.yaml."""
    refused(endpoints.validate_provider, "planner", provider_data(),
            catalog=catalog, key="planner")


# --- validate_endpoint, one refusal at a time -----------------------------------


def test_validate_endpoint_refuses_a_key_outside_endpoint_keys(catalog):
    refused(endpoints.validate_endpoint, "implementer",
            endpoint_data(harness="x"), providers=catalog, key="harness")


def test_validate_endpoint_refuses_an_unknown_provider(catalog):
    refused(endpoints.validate_endpoint, "implementer",
            endpoint_data(provider="nowhere"), providers=catalog, key="provider")


def test_validate_endpoint_refuses_an_empty_model(catalog):
    refused(endpoints.validate_endpoint, "implementer",
            endpoint_data(model="  "), providers=catalog, key="model")


def test_validate_endpoint_refuses_a_missing_base_url_when_the_provider_has_none(catalog):
    refused(endpoints.validate_endpoint, "implementer",
            endpoint_data(provider="vllm"), providers=catalog, key="base_url")


def test_validate_endpoint_refuses_a_key_variable_that_is_not_one(catalog):
    refused(endpoints.validate_endpoint, "implementer",
            endpoint_data(api_key_env="lower_case"), providers=catalog,
            key="api_key_env")


def test_validate_endpoint_refuses_a_temperature_outside_zero_to_two(catalog):
    refused(endpoints.validate_endpoint, "implementer",
            endpoint_data(temperature=2.5), providers=catalog, key="temperature")
    refused(endpoints.validate_endpoint, "implementer",
            endpoint_data(temperature=-0.1), providers=catalog, key="temperature")


def test_validate_endpoint_refuses_a_reasoning_level_outside_levels(catalog):
    refused(endpoints.validate_endpoint, "implementer",
            endpoint_data(reasoning="ultra"), providers=catalog, key="reasoning")


def test_validate_endpoint_refuses_a_level_the_provider_maps_to_null(catalog):
    """The openai entry has no "off": its reasoning_effort has no such value."""
    refused(endpoints.validate_endpoint, "implementer",
            endpoint_data(provider="openai", reasoning="off"), providers=catalog,
            key="reasoning")


def test_validate_endpoint_refuses_a_level_when_the_provider_maps_none(catalog):
    """llama.cpp's effort set is UNVERIFIED, so its entry maps levels to null."""
    refused(endpoints.validate_endpoint, "implementer",
            endpoint_data(provider="llama-cpp",
                          base_url="https://gateway.example.invalid/v1",
                          reasoning="low"),
            providers=catalog, key="reasoning")


def test_validate_endpoint_refuses_a_temperature_a_never_provider_refuses(catalog):
    providers = dict(catalog)
    providers["strict"] = endpoints.validate_provider(
        "strict", provider_data(temperature="never"), catalog=catalog)
    refused(endpoints.validate_endpoint, "implementer",
            endpoint_data(provider="strict",
                          base_url="https://gateway.example.invalid/v1",
                          temperature=0.2),
            providers=providers, key="temperature")


def test_validate_endpoint_refuses_a_temperature_while_reasoning_is_on(catalog):
    """deepseek accepts a temperature and ignores it while thinking."""
    refused(endpoints.validate_endpoint, "implementer",
            endpoint_data(temperature=0.2, reasoning="high"),
            providers=catalog, key="temperature")
    # …and accepts it with reasoning off, which is the rule's other half
    endpoint = endpoints.validate_endpoint(
        "implementer", endpoint_data(temperature=0.2, reasoning="off"),
        providers=catalog)
    assert endpoint.temperature == 0.2


def test_validate_endpoint_refuses_a_context_window_below_1024(catalog):
    refused(endpoints.validate_endpoint, "implementer",
            endpoint_data(context_window=512), providers=catalog, key="context_window")


# --- a valid file, its version, and the key it never holds ----------------------


def test_a_valid_file_round_trips_with_a_stable_version(catalog):
    settings = {"provider": "deepseek", "model": "a-model", "temperature": 0.2,
                "reasoning": "off", "context_window": 65536}
    first = endpoints.validate_endpoint("implementer", settings, providers=catalog)
    second = endpoints.validate_endpoint("implementer", dict(settings), providers=catalog)

    assert first == second
    assert first.version == second.version
    assert first.profile == "implementer"
    assert first.provider.name == "deepseek"
    assert first.model == "a-model"
    assert first.base_url is None                     # the provider's own address
    assert first.api_key_env == "DEEPSEEK_API_KEY"    # inherited from the provider
    assert first.temperature == 0.2
    assert first.reasoning == "off"
    assert first.context_window == 65536

    rendered = json.dumps(endpoints.canonical(first), sort_keys=True,
                          separators=(",", ":"))
    assert first.version == hashlib.sha256(rendered.encode("utf-8")).hexdigest()


def test_the_version_changes_when_any_value_changes(catalog):
    settings = {"provider": "deepseek", "model": "a-model", "temperature": 0.2,
                "reasoning": "off", "context_window": 65536}
    base = endpoints.validate_endpoint("implementer", settings, providers=catalog)

    # Every variant is itself valid: deepseek sends a temperature only with
    # reasoning off, so the reasoning variant drops it.
    variants = (
        {"provider": "openrouter"},
        {"model": "another-model"},
        {"base_url": "https://gateway.example.invalid/v1"},
        {"api_key_env": "OTHER_API_KEY"},
        {"temperature": 0.7},
        {"reasoning": "high", "temperature": None},
        {"context_window": 32768},
    )
    for change in variants:
        changed = dict(settings)
        changed.update(change)
        assert endpoints.validate_endpoint("implementer", changed,
                                           providers=catalog).version != base.version, change

    assert endpoints.validate_endpoint("other", settings,
                                       providers=catalog).version != base.version


def test_canonical_holds_no_key_value(monkeypatch, catalog):
    """A version, an event and a file carry the key's *name*, never its value."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-not-a-real-secret")
    endpoint = endpoints.validate_endpoint("implementer", endpoint_data(),
                                           providers=catalog)
    rendered = json.dumps(endpoints.canonical(endpoint), sort_keys=True)

    assert "sk-not-a-real-secret" not in rendered
    assert "sk-not-a-real-secret" not in endpoint.version
    assert "DEEPSEEK_API_KEY" in rendered
    for value in config.secret_values():
        assert value not in rendered


# --- the deployment default -----------------------------------------------------


def test_default_endpoint_matches_the_worker_settings(monkeypatch):
    monkeypatch.setenv("WORKER_BASE_URL", "https://worker.example.invalid/v1")
    monkeypatch.setenv("WORKER_MODEL_ID", "a-worker-model")
    monkeypatch.delenv("WORKER_API_KEY", raising=False)

    endpoint = endpoints.default_endpoint("implementer")

    assert endpoint.profile == "implementer"
    assert endpoint.provider.name == "deployment"
    assert endpoint.provider.api == "openai-chat"
    assert endpoint.provider.base_url == "https://worker.example.invalid/v1"
    assert endpoint.provider.thinking_format == "none"
    assert endpoint.provider.levels is None
    assert endpoint.provider.temperature == "always"
    assert endpoint.provider.tool_choice is True
    assert endpoint.provider.passback == "none"
    assert endpoint.base_url is None
    assert endpoint.model == "a-worker-model"
    assert endpoint.api_key_env == "WORKER_API_KEY"
    assert endpoint.temperature is None
    assert endpoint.reasoning is None

    monkeypatch.setenv("WORKER_MODEL_ID", "another-worker-model")
    assert endpoints.default_endpoint("implementer").version != endpoint.version


def test_default_endpoint_needs_the_worker_settings(monkeypatch):
    monkeypatch.delenv("WORKER_BASE_URL", raising=False)
    monkeypatch.delenv("WORKER_MODEL_ID", raising=False)
    with pytest.raises(config.ConfigError):
        endpoints.default_endpoint("implementer")


# --- reading the files ----------------------------------------------------------


def write_settings(root: Path, name: str, text: str) -> Path:
    directory = root / "profiles" / "endpoints"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_load_endpoint_returns_none_when_the_file_does_not_exist(tmp_path, catalog):
    assert endpoints.load_endpoint(tmp_path, "implementer", providers=catalog) is None


def test_load_endpoint_reads_the_settings_beside_the_profile(tmp_path, catalog):
    write_settings(tmp_path, "implementer",
                   "provider: deepseek\nmodel: a-model\nreasoning: high\n")
    endpoint = endpoints.load_endpoint(tmp_path, "implementer", providers=catalog)
    assert endpoint.profile == "implementer"
    assert endpoint.provider.name == "deepseek"
    assert endpoint.model == "a-model"
    assert endpoint.reasoning == "high"


def test_load_endpoint_refuses_a_file_the_validation_refuses(tmp_path, catalog):
    write_settings(tmp_path, "implementer", "provider: nowhere\nmodel: a-model\n")
    with pytest.raises(endpoints.EndpointError) as excinfo:
        endpoints.load_endpoint(tmp_path, "implementer", providers=catalog)
    assert "implementer.yaml" in str(excinfo.value)
    assert "provider" in str(excinfo.value)


def test_load_endpoint_reads_the_planner_settings(tmp_path, catalog):
    write_settings(tmp_path, "planner", "provider: deepseek\nmodel: a-model\n")
    assert endpoints.load_endpoint(tmp_path, "planner", providers=catalog).model == "a-model"


def test_load_custom_returns_nothing_without_the_file(tmp_path, catalog):
    assert endpoints.load_custom(tmp_path, catalog=catalog) == {}


def test_load_custom_reads_the_custom_providers(tmp_path, catalog):
    directory = tmp_path / "profiles" / "endpoints"
    directory.mkdir(parents=True)
    (directory / "providers.yaml").write_text(
        yaml.safe_dump({"lab-vllm": provider_data(base_url=None)}), encoding="utf-8")
    custom = endpoints.load_custom(tmp_path, catalog=catalog)
    assert set(custom) == {"lab-vllm"}
    assert custom["lab-vllm"].name == "lab-vllm"
    assert custom["lab-vllm"].base_url is None


def test_load_custom_refuses_a_name_that_shadows_the_catalog(tmp_path, catalog):
    directory = tmp_path / "profiles" / "endpoints"
    directory.mkdir(parents=True)
    (directory / "providers.yaml").write_text(
        yaml.safe_dump({"deepseek": provider_data()}), encoding="utf-8")
    with pytest.raises(endpoints.EndpointError) as excinfo:
        endpoints.load_custom(tmp_path, catalog=catalog)
    assert "deepseek" in str(excinfo.value)


# --- the committed templates ----------------------------------------------------


def test_the_example_settings_name_every_key_and_validate(catalog):
    data = yaml.safe_load(EXAMPLE_PATH.read_text(encoding="utf-8"))
    # `locality` is deliberately not in the example: it names a
    # committed-catalog provider, which is remote by construction and needs no
    # declaration. Every other Endpoint Settings key has to be shown here.
    assert set(data) == set(endpoints.ENDPOINT_KEYS) - {"locality"}
    assert "locality" not in data, "a catalog provider needs no declaration"
    assert data["base_url"] is None            # names no real host
    assert "your-model" in data["model"]       # names no real model
    endpoint = endpoints.validate_endpoint("implementer", data, providers=catalog)
    assert endpoint.provider.name in catalog
    assert endpoint.locality == "remote"       # by construction


def test_providers_env_example_leaves_every_key_empty():
    text = PROVIDERS_ENV_EXAMPLE.read_text(encoding="utf-8")
    assert "never commit" in text.lower()
    lines = [line for line in text.splitlines()
             if line.strip() and not line.lstrip().startswith("#")]
    assert lines
    for line in lines:
        name, _, value = line.partition("=")
        assert name.endswith("_API_KEY"), line
        assert value == "", f"{name} must be empty in providers.env.example"


# --- every committed profile is untouched ---------------------------------------


def test_every_committed_profile_still_passes_profiles_validate():
    """Endpoint Settings are a separate file: a shipped profile keeps its six fields.

    Human-approved custom profiles validate too, but they are not the
    committed baseline this test proves untouched: a custom profile returns its
    ``scope`` beside the six fields, and ``stages`` is a key of the file rather
    than of the validated dict. So the check is over the files
    this repository ships — the ``# audience:`` marker's own set, which
    ``profiles.BUILTIN_PROFILES`` pins and ``tests/test_profile_scopes.py``
    cross-checks — not every ``profiles/*.yaml``.
    """
    # profiles/planner.yaml is the Planner's own profile, not a Worker's: it
    # names no Stage and passes profiles.validate_planner instead.
    files = sorted(path for path in (REPO / "profiles").glob("*.yaml")
                   if path.name != "planner.yaml"
                   and profiles.has_builtin_marker(path))
    assert files
    for path in files:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        validated = profiles.validate(data, root=REPO)
        assert set(validated) == set(profiles.REQUIRED), path.name
        assert not (set(data) & set(endpoints.ENDPOINT_KEYS)), path.name


if __name__ == "__main__":
    raise SystemExit(pytest.main([str(Path(__file__).resolve()), "-q"]))
