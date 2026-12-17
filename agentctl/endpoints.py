"""agentctl/endpoints.py — the provider catalog and a profile's Endpoint
Settings.

An Agent Profile names its own endpoint beside itself, in
``profiles/endpoints/<profile>.yaml``: the provider, the model, and optionally a
base URL, the key's variable, a temperature, a reasoning level and a context
window. That file is a deployment value like ``.env`` and is never committed;
the profile itself keeps its six fields and names no model.

The providers those settings may name are described once, in the committed
catalog ``config/providers.yaml``, or added by the human as custom providers in
``profiles/endpoints/providers.yaml``. A provider says how its reasoning is
spelled on the wire, which levels it accepts, whether it honours ``temperature``
and ``tool_choice``, and what a tool loop must send back from an earlier turn.
It names no model id.

This module is the **one** validation for both files: the builder's resolver and
the panel's Settings tab call the same ``validate_provider`` and
``validate_endpoint``, so the panel can neither write a file the builder would
refuse nor refuse one it would accept. Nothing here sends a request; a provider
key is only ever *named* — a variable ending in ``_API_KEY`` — and its value is
read at request time by the client, never stored, versioned or emitted.

:class:`Resolver` is the builder's own reader of those files, asked for
a profile's endpoint before *every* model request. It re-reads a file
only when its size, its modification time or its inode changed — the panel saves
with ``os.replace``, and ``stat`` works on every Docker host, including Docker
Desktop's Windows bind mounts, where file-change notifications never arrive. A
file that cannot be read or does not validate never reaches a request: the last
good snapshot serves, and ``endpoint.invalid`` is emitted once per changed key.

The Planner's own settings live in ``profiles/endpoints/planner.yaml``, so the
name ``planner`` is reserved and no custom provider may take it.

**The Planner resolves like a Worker profile.** The Planner's runtime is
TPH, which asks :class:`Resolver` for the Planner's endpoint
before every request exactly as a Worker's loop asks for its own — so a saved
Planner endpoint reaches the Planner's next request with no restart, and the
patch layer a harness used to read at boot is gone. A Planner with
no Endpoint Settings falls back to ``PLANNER_*``, as a Worker falls back to
``WORKER_*``: planning and implementation are separate model settings.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from agentctl import config, debuglog

COMPONENT = "endpoints"

# A reasoning level, from none at all to the most effort a provider offers.
LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")

# How a provider spells a level on the wire. "none" sends no reasoning field.
THINKING_FORMATS = ("none", "openai", "openrouter", "deepseek", "qwen-chat-template",
                    # Anthropic's Messages API: the level is `output_config.effort`.
                    "anthropic-effort")

# Whether a provider honours `temperature` at all, or only while it is not
# reasoning.
TEMPERATURE_RULES = ("always", "never", "when_reasoning_off")

# What a tool loop must send back from an earlier turn, and in which field.
PASSBACK = ("none", "reasoning_content", "reasoning")

# A provider's keys, exactly — the catalog and a custom provider share the shape.
PROVIDER_KEYS = ("api", "base_url", "api_key_env", "thinking_format", "levels",
                 "temperature", "tool_choice", "passback")

# The keys a provider may add, each with the value an absent one means. A
# provider written before a key existed keeps the meaning it had.
OPTIONAL_PROVIDER_KEYS = {"prefix_cache": "none"}

# How a server reuses a prompt it has already read: `none` not at all;
# `automatic` on its own, as long as the conversation's start stays byte for
# byte the same; `cache_prompt` only when the request asks for it (llama.cpp's
# server). It does not decide which tool results the loop keeps: those are
# shortened only when the context window is nearly full, for every provider.
PREFIX_CACHE = ("none", "automatic", "cache_prompt")

# An endpoint's *declared* locality: whether a request
# leaves this host. It is declared, never inferred, and an undeclared one is
# refused rather than taken as `local`. A committed-catalog provider is
# `remote` by construction; a custom provider and the
# deployment provider declare it in their Endpoint Settings.
LOCALITIES = ("local", "remote")
LOCALITY_LOCAL = "local"
LOCALITY_REMOTE = "remote"

# An Endpoint Settings file's keys. Only `provider` and `model` are required:
# everything else falls back to the provider or to the deployment default.
# `locality` declares where this endpoint sends; it is required for a
# custom provider or the deployment provider and is not a declaration the
# committed catalog needs.
ENDPOINT_KEYS = ("provider", "model", "base_url", "api_key_env", "temperature",
                 "reasoning", "context_window", "locality", "max_output",
                 "request_timeout", "briefing")

# How much of the briefing a Worker is given: all of it, or the compact form
# for a model with a small context window (`agentctl/budget.py`).
BRIEFINGS = ("full", "compact")
BRIEFING_FULL = "full"

# The wire protocols the builder's client speaks: a provider whose protocol is
# anything else is refused where it is written, never at the first request.
# `openai-chat` is OpenAI Chat Completions, which every provider but one is
# reached by; `anthropic-messages` is Anthropic's own Messages API, sent with
# Anthropic's SDK (`agent/anthropic_native`).
API = "openai-chat"
ANTHROPIC_API = "anthropic-messages"
APIS = (API, ANTHROPIC_API)

# A key is a variable's name, never its value, and it is always one
# `agentctl/config.py` redacts.
KEY_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]*_API_KEY$")

# A provider name is a safe file name, like a profile's.
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")

# The name the deployment default's provider carries, and the variable holding
# the Workers' key.
DEPLOYMENT = "deployment"
WORKER_KEY_ENV = "WORKER_API_KEY"

# The Planner's Endpoint Settings are profiles/endpoints/planner.yaml: the name
# is reserved, and no custom provider may take it. The Planner's
# deployment default is its own pair, exactly as a Worker's is ``WORKER_*``.
PLANNER = "planner"
PLANNER_KEY_ENV = "PLANNER_API_KEY"
RESERVED_NAMES = (PLANNER,)

# The files, relative to the root the callers resolve.
ENDPOINTS_DIR = ("profiles", "endpoints")
CUSTOM_PROVIDERS_FILE = "providers.yaml"

MIN_CONTEXT_WINDOW = 1024
MIN_OUTPUT = 16
# Seconds one request may take: a CPU-served model reads a long prompt slowly,
# so the ceiling is the night a slow run may last.
TIMEOUT_RANGE = (10, 43200)
TEMPERATURE_RANGE = (0.0, 2.0)

_URL_RE = re.compile(r"^https?://[^\s/]+")


class EndpointError(ValueError):
    """A provider or Endpoint Settings file the one validation refuses."""


@dataclass(frozen=True)
class Provider:
    """A described model service: no model id, no key value.

    ``locality`` is the *declared* egress of an endpoint that uses this
    provider: ``"remote"`` for every committed-catalog provider by
    construction, ``None`` for a custom provider until its Endpoint Settings
    declare it, and the declaration for the deployment provider.
    """

    name: str
    api: str
    base_url: str | None
    api_key_env: str
    thinking_format: str
    levels: dict | None
    temperature: str
    tool_choice: bool
    passback: str
    locality: str | None = None
    prefix_cache: str = "none"


@dataclass(frozen=True)
class Endpoint:
    """One profile's endpoint, as its next request will use it."""

    profile: str
    provider: Provider
    base_url: str | None
    model: str
    api_key_env: str
    temperature: float | None
    reasoning: str | None
    context_window: int | None
    version: str
    locality: str | None = None
    max_output: int | None = None
    request_timeout: int | None = None
    briefing: str = BRIEFING_FULL


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _is_url(value) -> bool:
    """True for an http(s) address with a host."""
    return isinstance(value, str) and bool(_URL_RE.match(value))


def _levels(value):
    """``(levels, errors)``: a mapping of a level to its wire value or null."""
    if value is None:
        return None, []
    if not isinstance(value, dict):
        return None, [f"levels {value!r} must be a mapping of a level to its wire "
                      f"value, or null when the provider accepts none"]
    errors: list[str] = []
    for level, wire in value.items():
        if level not in LEVELS:
            errors.append(f"levels: unknown level {level!r}, the levels are "
                          f"{', '.join(LEVELS)}")
        elif wire is not None and (not isinstance(wire, str) or not wire.strip()):
            errors.append(f"levels: {level} {wire!r} must be its wire spelling, or "
                          f"null when the provider has none")
    return dict(value), errors


def validate_provider(name, data, *, catalog) -> Provider:
    """The one validation a catalog or custom provider passes.

    ``catalog`` is the committed catalog's names: a custom provider may not
    shadow one, and may not take the reserved name. Raises
    :class:`EndpointError` naming every problem, and every key it is about.
    """
    if not isinstance(data, dict):
        raise EndpointError(
            f"provider {name!r} is a mapping of {', '.join(PROVIDER_KEYS)}")
    errors: list[str] = []

    for key in data:
        if key not in PROVIDER_KEYS and key not in OPTIONAL_PROVIDER_KEYS:
            errors.append(f"unknown key {key!r}: a provider names exactly "
                          f"{', '.join(PROVIDER_KEYS)}, and may add "
                          f"{', '.join(OPTIONAL_PROVIDER_KEYS)}")
    missing = [key for key in PROVIDER_KEYS if key not in data]
    if missing:
        errors.append(f"missing {missing}")

    clean = _text(name)
    if clean in RESERVED_NAMES:
        errors.append(f"name {clean!r} is reserved for the Planner's own Endpoint "
                      f"Settings in profiles/endpoints/{clean}.yaml")
    elif clean in catalog:
        errors.append(f"name {clean!r} is in the committed catalog: a custom "
                      f"provider may not shadow it")
    elif not NAME_RE.match(clean):
        errors.append(f"name {clean!r} must match {NAME_RE.pattern} (a safe file name)")

    api = data.get("api")
    if api not in APIS:
        errors.append(f"api {api!r} must be one of {', '.join(APIS)}: the builder"
                      f" speaks OpenAI Chat Completions and Anthropic's Messages API")
    elif api == ANTHROPIC_API:
        # What that API does not take is refused here, where the provider is
        # written, instead of as a 400 on a Worker's first request.
        if data.get("thinking_format") not in ("none", "anthropic-effort"):
            errors.append(f"an {ANTHROPIC_API} provider spells a reasoning level as"
                          f" `anthropic-effort`, or names `none`")
        if data.get("temperature") != "never":
            errors.append(f"an {ANTHROPIC_API} provider takes no temperature:"
                          f" `temperature` must be `never`")
        if data.get("tool_choice") is not False:
            errors.append(f"an {ANTHROPIC_API} provider is never sent a tool_choice:"
                          f" `tool_choice` must be false")
        if data.get("passback") != "none":
            errors.append(f"an {ANTHROPIC_API} provider is sent no earlier"
                          f" reasoning back: `passback` must be `none`")
    elif data.get("thinking_format") == "anthropic-effort":
        errors.append(f"thinking_format `anthropic-effort` belongs to an"
                      f" {ANTHROPIC_API} provider")

    base_url = data.get("base_url")
    if base_url is not None and not _is_url(base_url):
        errors.append(f"base_url {base_url!r} must start with http:// or https://")

    api_key_env = data.get("api_key_env")
    if not isinstance(api_key_env, str) or not KEY_ENV_RE.match(api_key_env):
        errors.append(f"api_key_env {api_key_env!r} must match {KEY_ENV_RE.pattern} "
                      f"— a provider names its key's variable, never the key")

    thinking_format = data.get("thinking_format")
    if thinking_format not in THINKING_FORMATS:
        errors.append(f"thinking_format {thinking_format!r} must be one of "
                      f"{', '.join(THINKING_FORMATS)}")

    temperature = data.get("temperature")
    if temperature not in TEMPERATURE_RULES:
        errors.append(f"temperature {temperature!r} must be one of "
                      f"{', '.join(TEMPERATURE_RULES)}")

    tool_choice = data.get("tool_choice")
    if not isinstance(tool_choice, bool):
        errors.append(f"tool_choice {tool_choice!r} must be true or false")

    passback = data.get("passback")
    if passback not in PASSBACK:
        errors.append(f"passback {passback!r} must be one of {', '.join(PASSBACK)}")

    levels, level_errors = _levels(data.get("levels"))
    errors += level_errors

    prefix_cache = data.get("prefix_cache", OPTIONAL_PROVIDER_KEYS["prefix_cache"])
    if prefix_cache not in PREFIX_CACHE:
        errors.append(f"prefix_cache {prefix_cache!r} must be one of "
                      f"{', '.join(PREFIX_CACHE)}")

    if errors:
        raise EndpointError(f"provider {clean!r}: " + "; ".join(errors))

    return Provider(
        name=clean,
        api=api,
        base_url=base_url,
        api_key_env=api_key_env,
        thinking_format=thinking_format,
        levels=levels,
        temperature=temperature,
        tool_choice=tool_choice,
        passback=passback,
        prefix_cache=prefix_cache,
    )


def _wire(provider: Provider, level: str):
    """The wire spelling of ``level`` for ``provider``, or None when it has none."""
    if not provider.levels:
        return None
    return provider.levels.get(level)


def validate_endpoint(profile, data, *, providers) -> Endpoint:
    """The one validation a profile's Endpoint Settings pass.

    ``providers`` is every provider a profile may name — the catalog merged with
    the custom ones. Raises :class:`EndpointError` naming every problem, and
    every key it is about. The returned :class:`Endpoint` is frozen, and its
    ``version`` is the sha256 of its canonical form — which holds no key value.
    """
    if not isinstance(data, dict):
        raise EndpointError(
            f"Endpoint Settings for {profile!r} are a mapping of "
            f"{', '.join(ENDPOINT_KEYS)}")
    errors: list[str] = []

    for key in data:
        if key not in ENDPOINT_KEYS:
            errors.append(f"unknown key {key!r}: Endpoint Settings name exactly "
                          f"{', '.join(ENDPOINT_KEYS)}")

    declared = data.get("locality")
    if declared is not None and declared not in LOCALITIES:
        errors.append(f"locality {declared!r} must be one of "
                      f"{', '.join(LOCALITIES)}: it says whether this endpoint"
                      f" sends a project's source off this host")

    name = data.get("provider")
    if name == DEPLOYMENT:
        # The deployment provider — the WORKER_* or PLANNER_*
        # pair — declares its own locality in its Endpoint Settings. It names
        # no address and no model here: those are the deployment's own values,
        # which the builder resolves and the panel never holds.
        extra = sorted(key for key in data if key not in ("provider", "locality"))
        if extra:
            errors.append(f"the deployment provider declares only provider and"
                          f" locality: {', '.join(extra)} is not its to set here"
                          f" — its address and model come from the deployment")
        if declared not in LOCALITIES:
            errors.append(f"locality is required for the deployment provider:"
                          f" declare {', '.join(LOCALITIES)} — an undeclared"
                          f" locality is refused, never assumed local")
        if errors:
            raise EndpointError(
                f"Endpoint Settings for {profile!r}: " + "; ".join(errors))
        provider = _deployment_provider(declared)
        endpoint = Endpoint(
            profile=profile, provider=provider, base_url=None, model="",
            api_key_env="", temperature=None, reasoning=None,
            context_window=None, version="", locality=declared)
        return replace(endpoint, version=_sha256(canonical(endpoint)))

    provider = providers.get(name) if isinstance(name, str) else None
    if provider is None:
        errors.append(f"provider {name!r} is neither in the catalog nor a custom "
                      f"provider")
    else:
        # A committed-catalog provider with a public address is remote by
        # construction and says so. A self-hosted one from the catalog — a
        # server whose address the profile gives — may declare `local`, and
        # silence leaves it remote. A custom provider declares its own locality
        # here. Silence is never an assumption of `local`.
        if (provider.locality == LOCALITY_REMOTE and provider.base_url is None
                and declared in LOCALITIES):
            locality = declared
        elif provider.locality == LOCALITY_REMOTE:
            locality = LOCALITY_REMOTE
            if declared is not None and declared != LOCALITY_REMOTE:
                errors.append(
                    f"locality {declared!r} is not this provider's: the committed"
                    f" catalog's provider {provider.name!r} is remote by"
                    f" construction")
        else:
            locality = declared if declared in LOCALITIES else None
            if declared not in LOCALITIES:
                errors.append(
                    f"locality is required: the provider {provider.name!r} is"
                    f" not in the committed catalog, so its Endpoint Settings"
                    f" declare {', '.join(LOCALITIES)}")

    model = data.get("model")
    if not isinstance(model, str) or not model.strip():
        errors.append(f"model {model!r} must be the model id this profile asks for")

    base_url = data.get("base_url")
    if base_url is not None and not _is_url(base_url):
        errors.append(f"base_url {base_url!r} must start with http:// or https://")
    if provider is not None and provider.base_url is None and base_url is None:
        errors.append(f"base_url is required: the provider {provider.name!r} names "
                      f"no public address, so a profile must give one")

    api_key_env = data.get("api_key_env")
    if api_key_env is not None and (not isinstance(api_key_env, str)
                                    or not KEY_ENV_RE.match(api_key_env)):
        errors.append(f"api_key_env {api_key_env!r} must match {KEY_ENV_RE.pattern} "
                      f"— a name, never a key")

    temperature = data.get("temperature")
    number = (not isinstance(temperature, bool)
              and isinstance(temperature, (int, float)))
    if temperature is not None and not number:
        errors.append(f"temperature {temperature!r} must be a number between "
                      f"{TEMPERATURE_RANGE[0]} and {TEMPERATURE_RANGE[1]}")
    elif number and not (TEMPERATURE_RANGE[0] <= temperature <= TEMPERATURE_RANGE[1]):
        errors.append(f"temperature {temperature!r} must be between "
                      f"{TEMPERATURE_RANGE[0]} and {TEMPERATURE_RANGE[1]}")

    reasoning = data.get("reasoning")
    if reasoning is not None:
        if reasoning not in LEVELS:
            errors.append(f"reasoning {reasoning!r} must be one of {', '.join(LEVELS)}")
        elif provider is not None and _wire(provider, reasoning) is None:
            errors.append(f"reasoning {reasoning!r} is not a level the provider "
                          f"{provider.name!r} accepts")

    if number and provider is not None:
        if provider.temperature == "never":
            errors.append(f"temperature is not accepted: the provider "
                          f"{provider.name!r} never honours it")
        elif (provider.temperature == "when_reasoning_off" and reasoning is not None
              and reasoning != "off"):
            errors.append(f"temperature is sent only with reasoning off: the "
                          f"provider {provider.name!r} does not honour it while "
                          f"reasoning is {reasoning!r}")

    context_window = data.get("context_window")
    if context_window is not None:
        if (isinstance(context_window, bool) or not isinstance(context_window, int)
                or context_window < MIN_CONTEXT_WINDOW):
            errors.append(f"context_window {context_window!r} must be a whole number "
                          f"of at least {MIN_CONTEXT_WINDOW} tokens")

    max_output = data.get("max_output")
    if max_output is not None:
        if (isinstance(max_output, bool) or not isinstance(max_output, int)
                or max_output < MIN_OUTPUT):
            errors.append(f"max_output {max_output!r} must be a whole number of at"
                          f" least {MIN_OUTPUT} tokens")
        elif isinstance(context_window, int) and max_output >= context_window:
            errors.append(f"max_output {max_output} must leave room for the"
                          f" prompt in the context window of {context_window}")

    request_timeout = data.get("request_timeout")
    if request_timeout is not None and (
            isinstance(request_timeout, bool) or not isinstance(request_timeout, int)
            or not TIMEOUT_RANGE[0] <= request_timeout <= TIMEOUT_RANGE[1]):
        errors.append(f"request_timeout {request_timeout!r} must be a whole number of seconds"
                      f" between {TIMEOUT_RANGE[0]} and {TIMEOUT_RANGE[1]}")

    briefing = data.get("briefing", BRIEFING_FULL)
    if briefing not in BRIEFINGS:
        errors.append(f"briefing {briefing!r} must be one of {', '.join(BRIEFINGS)}")

    if errors:
        raise EndpointError(f"Endpoint Settings for {profile!r}: " + "; ".join(errors))

    endpoint = Endpoint(
        profile=profile,
        provider=replace(provider, locality=locality),
        base_url=base_url,
        model=model.strip(),
        api_key_env=api_key_env if api_key_env is not None else provider.api_key_env,
        temperature=float(temperature) if number else None,
        reasoning=reasoning,
        context_window=context_window,
        version="",
        locality=locality,
        max_output=max_output,
        request_timeout=request_timeout,
        briefing=briefing,
    )
    return replace(endpoint, version=_sha256(canonical(endpoint)))


def canonical(endpoint: Endpoint) -> dict:
    """The endpoint's canonical form, which its version hashes.

    It holds the *name* of every key variable, never a value, so a version may
    be recorded in an event, a file or a row without a secret in it.
    """
    provider = endpoint.provider
    return {
        "profile": endpoint.profile,
        "provider": {
            "name": provider.name,
            "api": provider.api,
            "base_url": provider.base_url,
            "api_key_env": provider.api_key_env,
            "thinking_format": provider.thinking_format,
            "levels": provider.levels,
            "temperature": provider.temperature,
            "tool_choice": provider.tool_choice,
            "passback": provider.passback,
            # Only where it says something, so a provider written before the
            # key existed keeps its version.
            **({"prefix_cache": provider.prefix_cache}
               if provider.prefix_cache != OPTIONAL_PROVIDER_KEYS["prefix_cache"]
               else {}),
        },
        "base_url": endpoint.base_url,
        "model": endpoint.model,
        "api_key_env": endpoint.api_key_env,
        "temperature": endpoint.temperature,
        "reasoning": endpoint.reasoning,
        "context_window": endpoint.context_window,
        # The declared egress is part of what a version covers, so a
        # declaration change is a new endpoint and is re-resolved with it.
        "locality": endpoint.locality,
        # The settings added for a local server, only where one is set, so an
        # endpoint that names none keeps the version it had.
        **{key: value for key, value in (("max_output", endpoint.max_output),
                                         ("request_timeout",
                                          endpoint.request_timeout))
           if value is not None},
        **({"briefing": endpoint.briefing}
           if endpoint.briefing != BRIEFING_FULL else {}),
    }


def _sha256(form: dict) -> str:
    rendered = json.dumps(form, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=True)
    return hashlib.sha256(rendered.encode("utf-8")).hexdigest()


def endpoint_host(endpoint) -> str:
    """The host of an endpoint, and nothing else.

    A refusal message names the endpoint's host so a person can see which
    destination was refused. This returns only the hostname: the userinfo, the
    port and the path stay out of the message, so a message can name the
    destination without also carrying a credential a URL happened to hold.
    An endpoint with no address answers ``""``.
    """
    url = endpoint.base_url or endpoint.provider.base_url or ""
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


def _read_yaml(path: Path):
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        raise EndpointError(f"{path}: bad YAML: {error}") from None
    except OSError as error:
        raise EndpointError(f"{path}: {error}") from None


def _endpoints_dir(root) -> Path:
    return Path(root).joinpath(*ENDPOINTS_DIR)


def load_catalog(path) -> dict[str, Provider]:
    """The committed catalog: a mapping of provider name to :class:`Provider`."""
    data = _read_yaml(Path(path))
    if not isinstance(data, dict):
        raise EndpointError(f"the provider catalog {path} is a mapping of name to "
                            f"provider")
    return {name: replace(validate_provider(name, entry, catalog={}),
                          locality=LOCALITY_REMOTE)
            for name, entry in data.items()}


def load_custom(root, *, catalog) -> dict[str, Provider]:
    """The human's custom providers, from ``profiles/endpoints/providers.yaml``.

    An absent file is an empty mapping: a deployment that adds no provider is
    the normal case.
    """
    path = _endpoints_dir(root) / CUSTOM_PROVIDERS_FILE
    if not path.is_file():
        return {}
    data = _read_yaml(path)
    if not isinstance(data, dict):
        raise EndpointError(f"{path} is a mapping of name to provider")
    return {name: validate_provider(name, entry, catalog=catalog)
            for name, entry in data.items()}


def load_endpoint(root, profile, *, providers) -> Endpoint | None:
    """A profile's Endpoint Settings, or None when it has none.

    The file is ``profiles/endpoints/<profile>.yaml`` under ``root`` — a
    deployment value, never committed, and read by the builder's resolver before
    every request.
    """
    path = _endpoints_dir(root) / f"{profile}.yaml"
    if not path.is_file():
        return None
    data = _read_yaml(path)
    try:
        return validate_endpoint(profile, data, providers=providers)
    except EndpointError as error:
        raise EndpointError(f"{path}: {error}") from None


def _planner_settings() -> config.ModelSettings:
    """The Planner's deployment default: the ``PLANNER_*`` pair, resolved here.

    The same three names a Worker's pair carries, read through
    ``agentctl.config``'s own resolution so an unset or placeholder value is
    still refused by name ("``PLANNER_BASE_URL`` is unset") before a request is
    ever built.
    """
    return config.ModelSettings(
        base_url=config.require("PLANNER_BASE_URL"),
        model_id=config.require("PLANNER_MODEL_ID"),
        api_key=config.optional(PLANNER_KEY_ENV),
    )


def _deployment_provider(locality: str | None) -> Provider:
    """The ``deployment`` provider's rules, with its declared locality.

    Its address comes from the deployment (``WORKER_*`` or ``PLANNER_*``) and
    is filled in by :func:`default_endpoint`; this object carries the wire
    rules and the declaration alone, so a settings file that declares the
    deployment provider's locality needs no address or model of its own.
    """
    return Provider(
        name=DEPLOYMENT,
        api=API,
        base_url=None,
        api_key_env="",
        thinking_format="none",
        levels=None,
        temperature="always",
        tool_choice=True,
        passback="none",
        locality=locality,
    )


def default_endpoint(profile) -> Endpoint:
    """The endpoint a profile with no Endpoint Settings uses.

    ``WORKER_*`` for a Worker position, and ``PLANNER_*`` for the Planner:
    the Planner resolves like a Worker profile, with its own
    deployment pair as the fallback. A deployment that never opens the Settings
    tab sees no change.

    Its locality is **undeclared** here: the deployment
    provider's locality is a field of its Endpoint Settings, and an undeclared
    locality is a configuration refusal, never an assumption of ``local``. The
    declaration itself is a settings file naming ``provider: deployment`` and
    ``locality``, which :class:`Resolver` merges with these deployment values.
    """
    if profile == PLANNER:
        settings = _planner_settings()
        key_env = PLANNER_KEY_ENV
    else:
        settings = config.worker_model()
        key_env = WORKER_KEY_ENV
    provider = replace(_deployment_provider(None), base_url=settings.base_url,
                       api_key_env=key_env)
    endpoint = Endpoint(
        profile=profile,
        provider=provider,
        base_url=None,
        model=settings.model_id,
        api_key_env=key_env,
        temperature=None,
        reasoning=None,
        context_window=None,
        version="",
        locality=None,
    )
    return replace(endpoint, version=_sha256(canonical(endpoint)))


def _merge_deployment(profile, declaration) -> Endpoint:
    """The deployment endpoint with the declaration's locality.

    ``declaration`` is a settings file that names ``provider: deployment`` and
    its locality. The deployment's address, key variable and model come from
    the deployment, so they are read here — never from the file, and never by
    the panel — and the version is recomputed over the merged snapshot.
    """
    deployed = default_endpoint(profile)
    provider = replace(deployed.provider, locality=declaration.locality)
    merged = replace(deployed, provider=provider,
                     locality=declaration.locality, version="")
    return replace(merged, version=_sha256(canonical(merged)))


# --- the resolver ---------------------------------------
#
# The loop asks for a profile's Endpoint Settings before every model request, so
# a save from the panel reaches a running Worker without a restart. Nothing here
# writes: the resolver only reads the files, and the panel is their only writer.


def unusable(root, catalog_path, profile, *, slug, remote_allowed) -> str | None:
    """Why the builder would refuse every Worker of ``profile`` in project
    ``slug`` as its Endpoint Settings stand now, or ``None``.

    Asked when a Task is filed, so a Task that needs a Worker the builder can
    only refuse — a cross-check, a holdout suite — is refused there, in one
    sentence, and does not end as a "did not finish" in its pull request. It is
    the builder's own rule read ahead (``carry._locality_refusal`` over what
    :class:`Resolver` serves), and ``tests/test_filing_endpoints.py`` holds the
    two to the same answer:

    - no settings file: the deployment default, whose locality is undeclared —
      the builder refuses it, never assuming ``local``;
    - a file that does not load: the resolver would serve the deployment default
      too (a builder that read a good version earlier serves that one, but a
      Task filed now cannot count on it);
    - a remote endpoint: refused unless the project file allows a remote source
      (``remote_allowed(slug)``).

    Only files are read — no key value and no deployment variable — so the
    Planner's and the External Client's processes can ask it as well. The
    answer is a clause that names the profile, for the caller's sentence.
    """
    path = _endpoints_dir(root) / f"{profile}.yaml"
    try:
        catalog = load_catalog(catalog_path)
        providers = dict(catalog)
        providers.update(load_custom(root, catalog=catalog))
        endpoint = load_endpoint(root, profile, providers=providers)
    except (EndpointError, OSError) as error:
        return (f"the Endpoint Settings of profile {profile} do not load"
                f" ({error})")
    if endpoint is None:
        return (f"profile {profile} has no Endpoint Settings ({path.name} under"
                f" profiles/endpoints/), and the builder refuses a Worker whose"
                f" endpoint's locality is undeclared")
    if endpoint.locality == LOCALITY_LOCAL:
        return None
    if endpoint.locality is None:
        return (f"the Endpoint Settings of profile {profile} declare no"
                f" locality, and the builder refuses an undeclared one")
    if remote_allowed(slug):
        return None
    return (f"profile {profile} uses a remote endpoint and project {slug} has"
            f" not allowed a remote source (allow_remote_source: true in its"
            f" project file)")


def _stat_key(path) -> tuple | str:
    """One file's cache key: its modification time, its size and its inode.

    ``os.replace`` — how the panel saves — gives the new file a new inode and a
    new modification time even when the bytes are the same length, so a rewrite
    is never missed. A file that is not there is a state like any other, and its
    key is ``"absent"``.
    """
    try:
        info = Path(path).stat()
    except OSError:
        return "absent"
    return (info.st_mtime_ns, info.st_size, info.st_ino)


class Resolver:
    """A profile's Endpoint Settings, re-read only when a file changed.

    ``root`` is the directory ``profiles/endpoints/`` lives under and
    ``catalog_path`` the committed provider catalog. :meth:`resolve` is asked
    before every model request and returns an immutable :class:`Endpoint`:

    - the ``(mtime, size, inode)`` of the profile's file, of the custom
      providers' file and of the catalog are the cache key — unchanged keys
      return the cached endpoint without reading anything;
    - a changed key re-reads and validates; a profile with no file gets
      :func:`default_endpoint` — the deployment's ``WORKER_*``;
    - a file that cannot be read or does not validate keeps the last good
      endpoint for that profile (the deployment default when there never was
      one) and emits ``endpoint.invalid`` once per changed key, never once per
      request — the broken key is cached like any other, so a half-written save
      is not re-read on every request either;
    - a new version emits ``endpoint.changed`` with the old and the new one.

    One lock guards the cache, so two Workers resolving at once see one
    snapshot each and never a half-updated cache.
    """

    def __init__(self, root, catalog_path):
        self.root = Path(root)
        self.catalog_path = Path(catalog_path)
        self._lock = threading.Lock()
        self._cache: dict[str, tuple] = {}  # profile -> (keys, the endpoint in use)

    def resolve(self, profile) -> Endpoint:
        """The endpoint this profile's next request uses."""
        keys = self._keys(profile)
        with self._lock:
            cached = self._cache.get(profile)
            if cached is not None and cached[0] == keys:
                return cached[1]

            previous = cached[1] if cached is not None else None
            endpoint, error = self._load(profile, previous)
            if error is not None:
                # The last good snapshot serves, and the broken key is cached:
                # one `stat` per request, one event per changed key.
                debuglog.emit(COMPONENT, "endpoint.invalid", profile=profile,
                              error=str(error))
            elif previous is not None and previous.version != endpoint.version:
                debuglog.emit(COMPONENT, "endpoint.changed", profile=profile,
                              old_version=previous.version,
                              new_version=endpoint.version,
                              provider=endpoint.provider.name,
                              model=endpoint.model)
            self._cache[profile] = (keys, endpoint)
            return endpoint

    def _keys(self, profile) -> tuple:
        """What the cache is keyed on: the three files one snapshot is read from."""
        directory = _endpoints_dir(self.root)
        return (_stat_key(directory / f"{profile}.yaml"),
                _stat_key(directory / CUSTOM_PROVIDERS_FILE),
                _stat_key(self.catalog_path))

    def _load(self, profile, previous) -> tuple[Endpoint, Exception | None]:
        """``(endpoint, error)``: the profile's endpoint, or the last good one."""
        try:
            catalog = load_catalog(self.catalog_path)
            providers = dict(catalog)
            providers.update(load_custom(self.root, catalog=catalog))
            endpoint = load_endpoint(self.root, profile, providers=providers)
        except (EndpointError, OSError) as error:
            return self._last_good(profile, previous), error
        if endpoint is None:
            return default_endpoint(profile), None
        if endpoint.provider.name == DEPLOYMENT:
            # The file declares the deployment provider's
            # locality only; its address, key and model remain the deployment's
            # own values, which the panel never holds and this resolver fills
            # in from WORKER_* / PLANNER_*.
            endpoint = _merge_deployment(profile, endpoint)
        return endpoint, None

    @staticmethod
    def _last_good(profile, previous) -> Endpoint:
        """The endpoint that served before the broken save, or the default."""
        return previous if previous is not None else default_endpoint(profile)
