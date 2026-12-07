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

A key is read from the environment at request time and is only ever *named*:
no key value reaches a probe row, an event or a message, and every
detail is redacted before it is returned. ``key_names`` publishes the names of
the ``*_API_KEY`` variables this process holds, and never a value.
"""

from __future__ import annotations

import json
import os
import urllib.request

from . import debuglog, endpoints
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

# ``GET <base>/models`` only lists what the endpoint serves: it is best-effort,
# and its failure never fails a probe.
MODELS_TIMEOUT_S = 10.0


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
    """Send one tool request through ``settings``; ``(ok, detail, models)``.

    ``providers`` is every provider a profile may name — the committed catalog
    merged with the human's custom ones — and ``settings`` the mapping the panel
    is about to save. The settings are validated first, so a refusal is the
    panel's own: ``ok`` is false and ``detail`` names the key or the field at
    fault, never a value.
    """
    try:
        endpoint = endpoints.validate_endpoint(profile, settings, providers=providers)
    except endpoints.EndpointError as error:
        return False, _redact(str(error)), []

    # The client's own settings are unused: with an endpoint given, the request
    # is built by that provider's rules and its key is resolved at request time.
    client = model.ModelClient(None, timeout=PROBE_TIMEOUT_S)
    messages = [{"role": "system", "content": SYSTEM_MESSAGE},
                {"role": "user", "content": USER_MESSAGE}]
    try:
        reply = client.chat(messages, [PING_TOOL], endpoint=endpoint)
    except (model.EndpointRefused, model.ModelError, model.InfraError) as error:
        return False, _redact(str(error)), []
    except Exception as error:  # a probe is an answer, never an exception
        return False, _redact(f"{type(error).__name__}: {error}"), []

    if not reply.tool_calls and not (reply.content or "").strip():
        return False, "the endpoint answered with neither a tool call nor content", []
    return True, f"answered by {endpoint.model}", _models(endpoint)


def _models(endpoint) -> list[str]:
    """The ids ``GET <base>/models`` lists, or ``[]`` when it cannot say.

    The same key as the chat request, ten seconds, and every failure ignored: a
    provider that serves no model list is not a failed probe.
    """
    base = (endpoint.base_url or endpoint.provider.base_url or "").rstrip("/")
    if not base:
        return []
    try:
        request = urllib.request.Request(
            base + "/models", method="GET", headers=model._endpoint_headers(endpoint))
        with urllib.request.urlopen(request, timeout=MODELS_TIMEOUT_S) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:
        return []
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return []
    return [entry["id"] for entry in data
            if isinstance(entry, dict) and isinstance(entry.get("id"), str)]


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
