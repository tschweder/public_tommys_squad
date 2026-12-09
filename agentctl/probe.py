"""agentctl/probe.py — one request through a profile's endpoint.

Endpoint Settings are written only after the builder has sent one
request through them — with one dummy tool, the exact parameters the profile
will send, and the builder's own key — and read back a well-formed answer. This
module is that request. It runs in the builder, which is the only process
holding a provider key; the panel reaches it through the
queue alone, never by calling it.

``run_probe`` validates the settings with the *same* function the panel uses, so
a refusal is the panel's own refusal; then it sends exactly one chat request and
one best-effort ``GET <base>/models``. A refusal, a model failure and an
unreachable endpoint are all answers — ``ok`` is false and ``detail`` says why —
so a probe never raises into the thread that runs it.

The probe also records what the model can do — its **capabilities**: whether it
answered, whether it called the dummy tool in the format the loop reads
(``native``), returned prose instead (``none``) or a call of the wrong shape
(``malformed``), how long the request took, the context window the settings
declare beside the one the server says it serves, and whether the profile's own
floor (``budget.profile_floor``) and room for an answer fit. A model that
cannot serve the profile it is saved for is refused with a ``warning:`` that
names the profile: every Worker and the Planner act only through tool calls,
and a briefing that cannot fit is a configuration error, not a model's.

The served window is read best-effort, the way each server publishes it: vLLM
names ``max_model_len`` in ``/v1/models``, llama.cpp's server ``n_ctx`` in
``/props``, Ollama ``num_ctx`` in ``/api/show`` (only when the model's
parameters set it — Ollama's default is small and silent). A server that says
nothing leaves it unknown, which refuses nothing.

A key is read from the environment at request time and is only ever *named*:
no key value reaches a probe row, an event or a message, and every
detail is redacted before it is returned. ``key_names`` publishes the names of
the ``*_API_KEY`` variables this process holds, and never a value.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.request

from . import budget, debuglog, endpoints
from .agent import model

COMPONENT = "probe"

# The channel the trigger on ``endpoint_probes`` notifies and the builder's
# probe thread listens to. The panel only inserts a row.
PROBE_CHANNEL = "tomsquad_probe"

# The one dummy tool the probe sends: the smallest thing a provider can be asked
# to call, with the string argument the user message names.
PING_TOOL = {
    "type": "function",
    "function": {
        "name": "ping",
        "description": "Answer the probe.",
        "parameters": {
            "type": "object",
            "properties": {"ok": {"type": "string"}},
            "required": ["ok"],
        },
    },
}

SYSTEM_MESSAGE = "Answer by calling the tool."
USER_MESSAGE = "Call ping with ok."

# The chat request's own timeout. A probe is one request — the client's own
# retries are the only ones — and it must answer inside the panel's
# window, so it is bounded well below the panel's own wait.
PROBE_TIMEOUT_S = 20.0
# A slow server's own request timeout raises the wait, never past this: the
# panel stops waiting after 45 seconds.
PROBE_TIMEOUT_MAX_S = 40.0

# ``GET <base>/models`` only lists what the endpoint serves: it is best-effort,
# and its failure never fails a probe.
MODELS_TIMEOUT_S = 10.0

# The words a refusal of capability starts with, so the panel shows a warning.
WARNING = "warning:"

_NUM_CTX_RE = re.compile(r"(?m)^\s*num_ctx\s+(\d+)\s*$")


def key_names() -> list[str]:
    """The *names* of the key variables this process holds, and never a value.

    A key variable's name ends in ``_API_KEY`` (``endpoints.KEY_ENV_RE``);
    one whose value is unset or empty is not published, because it holds nothing
    to offer.
    """
    return sorted(name for name, value in os.environ.items()
                  if name.endswith("_API_KEY") and (value or "").strip())


def started(profile) -> None:
    """One probe is about to be sent through ``profile``'s settings."""
    debuglog.emit(COMPONENT, "probe.started", profile=profile)


def finished(profile, ok, **fields) -> None:
    """One probe's verdict: the profile, and whether it passed."""
    debuglog.emit(COMPONENT, "probe.finished", profile=profile, ok=bool(ok),
                  **fields)


def run_probe(profile, settings, *, providers):
    """One tool request through ``settings``; ``(ok, detail, models, capabilities)``.

    ``providers`` is every provider a profile may name — the committed catalog
    merged with the human's custom ones — and ``settings`` the mapping the panel
    is about to save. The settings are validated first, so a refusal is the
    panel's own: ``ok`` is false and ``detail`` names the key or the field at
    fault, never a value. ``capabilities`` is what the probe learned, ``{}``
    when it learned nothing.
    """
    try:
        endpoint = endpoints.validate_endpoint(profile, settings, providers=providers)
    except endpoints.EndpointError as error:
        return False, _redact(str(error)), [], {}

    # The client's own settings are unused: with an endpoint given, the request
    # is built by that provider's rules and its key is resolved at request time.
    wait = min(endpoint.request_timeout or PROBE_TIMEOUT_S, PROBE_TIMEOUT_MAX_S)
    client = model.ModelClient(None, timeout=max(wait, PROBE_TIMEOUT_S))
    messages = [{"role": "system", "content": SYSTEM_MESSAGE},
                {"role": "user", "content": USER_MESSAGE}]
    started_at = time.monotonic()
    try:
        reply = client.chat(messages, [PING_TOOL], endpoint=endpoint)
    except (model.EndpointRefused, model.ModelError, model.InfraError) as error:
        return False, _redact(str(error)), [], {}
    except Exception as error:  # a probe is an answer, never an exception
        return False, _redact(f"{type(error).__name__}: {error}"), [], {}
    seconds = round(time.monotonic() - started_at, 3)

    if not reply.tool_calls and not (reply.content or "").strip():
        return (False, "the endpoint answered with neither a tool call nor content",
                [], {"answered": False, "seconds": seconds})

    listed, served = _models(endpoint)
    capabilities = {
        "answered": True,
        "tool_call": _tool_call(reply),
        "seconds": seconds,
        "context": {"declared": endpoint.context_window, **served},
    }
    refusal = _refusal(profile, endpoint, capabilities)
    if refusal is not None:
        return False, _redact(refusal), listed, capabilities
    return True, f"answered by {endpoint.model}", listed, capabilities


def _tool_call(reply) -> str:
    """How the reply answered the probe: ``native``, ``malformed`` or ``none``."""
    calls = reply.tool_calls or []
    if not calls:
        return "none"
    first = calls[0]
    arguments = first.get("arguments")
    if (first.get("name") == "ping" and isinstance(arguments, dict)
            and isinstance(arguments.get("ok"), str)):
        return "native"
    return "malformed"


def _refusal(profile, endpoint, capabilities) -> str | None:
    """Why this model cannot serve ``profile``, as a warning; None when it can.

    It also completes ``capabilities`` with the profile's floor and whether the
    window fits it.
    """
    if capabilities["tool_call"] != "native":
        said = ("answered in prose" if capabilities["tool_call"] == "none"
                else "called the tool in the wrong shape")
        return (f"{WARNING} {endpoint.model} {said} instead of a tool call in the"
                f" expected format, and profile {profile} acts only through tool"
                f" calls — this model cannot serve it")
    context = capabilities["context"]
    declared, served = context["declared"], context.get("served")
    if declared is not None and served is not None and declared > served:
        return (f"{WARNING} the settings declare a context window of {declared}"
                f" tokens and the server serves {served} — declare {served} or"
                f" start the server with a larger window")
    window = declared if declared is not None else served
    floor = budget.profile_floor(profile)
    capabilities["floor"] = floor
    if window is None or floor is None:
        return None
    needed = floor + budget.room_for_output(endpoint)
    capabilities["fits"] = needed <= window
    if not capabilities["fits"]:
        return (f"{WARNING} profile {profile} needs about {floor} tokens for its"
                f" prompt and tools and {budget.room_for_output(endpoint)} for an"
                f" answer before any Task text, and the context window is"
                f" {window} — this model cannot serve it; use a larger window, a"
                f" smaller max_output, or another model for this profile")
    return None


def _get_json(url, endpoint, *, body=None):
    """One best-effort JSON request with the endpoint's key; None on any failure."""
    try:
        request = urllib.request.Request(
            url, method="POST" if body is not None else "GET",
            data=json.dumps(body).encode("utf-8") if body is not None else None,
            headers=model._endpoint_headers(endpoint))
        with urllib.request.urlopen(request, timeout=MODELS_TIMEOUT_S) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception:
        return None


def _whole(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _models(endpoint) -> tuple[list[str], dict]:
    """``(ids, served)``: what ``GET <base>/models`` lists, and the served window.

    The same key as the chat request, ten seconds a request, and every failure
    ignored: a provider that serves no model list is not a failed probe, and a
    server that names no window leaves it unknown (``served`` None).
    """
    unknown = {"served": None, "source": None}
    base = (endpoint.base_url or endpoint.provider.base_url or "").rstrip("/")
    if not base:
        return [], unknown
    payload = _get_json(base + "/models", endpoint)
    data = payload.get("data") if isinstance(payload, dict) else None
    ids = [entry["id"] for entry in data or []
           if isinstance(entry, dict) and isinstance(entry.get("id"), str)]
    if endpoint.provider.api != endpoints.API:
        return ids, unknown
    for entry in data or []:
        if isinstance(entry, dict) and entry.get("id") == endpoint.model:
            served = _whole(entry.get("max_model_len"))
            if served:
                return ids, {"served": served, "source": "models"}
    # Only a server someone runs is asked where it publishes its window: a
    # provider with a public address is not sent requests it does not serve.
    if (endpoint.provider.base_url is not None
            and endpoint.locality != endpoints.LOCALITY_LOCAL):
        return ids, unknown
    root = base[:-len("/v1")] if base.endswith("/v1") else base
    props = _get_json(root + "/props", endpoint)
    if isinstance(props, dict):
        settings = props.get("default_generation_settings")
        served = _whole(settings.get("n_ctx")) if isinstance(settings, dict) else None
        if served:
            return ids, {"served": served, "source": "props"}
    shown = _get_json(root + "/api/show", endpoint, body={"model": endpoint.model})
    if isinstance(shown, dict) and isinstance(shown.get("parameters"), str):
        match = _NUM_CTX_RE.search(shown["parameters"])
        if match:
            return ids, {"served": int(match.group(1)), "source": "ollama"}
    return ids, unknown


def _redact(text: str) -> str:
    """``text`` with every configured secret value removed.

    The endpoint's own words go into a row the panel reads, so they pass the
    sink's redaction first: an answer that echoed a credential is stored
    without it.
    """
    try:
        return debuglog._redact(text)
    except Exception:
        return text
