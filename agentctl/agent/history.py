"""agentctl/agent/history.py — the provider-neutral conversation.

A running attempt may be served by more than one endpoint: the loop resolves the
profile's Endpoint Settings before every request, and the human may change
the provider, the base URL, the model, the temperature or the reasoning level
between two of them. The conversation the loop built was shaped by the endpoint
that answered it, so it is kept in one provider-neutral form and *rendered* for
the endpoint of each request, as DeepSeek Harness renders its own.

Two keys on an assistant message are the loop's own and never reach a provider:
``_reasoning``, the model's own reasoning, and ``_by``, the
``(provider, base URL, model)`` triple that wrote the turn. :func:`render` drops
every ``_``-prefixed key and applies the target provider's ``passback`` rule —
DeepSeek's thinking mode refuses a tool loop whose assistant turns lack
``reasoning_content``, and a turn another model wrote is passed back as an empty
string rather than as text that model never produced.

Nothing here calls a model, summarises a turn or truncates a history: a history
too large for the target's context window is refused by the loop, never made to
fit. Both functions are pure.
"""

# debug: exempt — pure functions

from __future__ import annotations

import json


def identity(endpoint) -> tuple | None:
    """The ``(provider, base URL, model)`` triple that serves a request.

    The base URL is the one the client will POST to — the Endpoint Settings'
    when they give one, else the provider's own public address — so a turn is
    attributed to the endpoint that really answered it. ``None`` means a loop
    with no resolver: it has no endpoint to name.
    """
    if endpoint is None:
        return None
    return (endpoint.provider.name,
            endpoint.base_url or endpoint.provider.base_url,
            endpoint.model)


def render(messages, endpoint) -> list[dict]:
    """The conversation as one endpoint's request carries it.

    A new list of new dicts: the loop's stored messages are never mutated, and
    no ``_``-prefixed key ever leaves this process. Every assistant message
    carries the target's reasoning field when the provider's ``passback`` rule
    asks for one — its own ``_reasoning`` when *this* endpoint wrote the turn,
    and an empty string when another model did, which is what a provider that
    requires the field on every assistant turn accepts.
    """
    passback = endpoint.provider.passback if endpoint is not None else "none"
    here = identity(endpoint)
    rendered = []
    for message in messages:
        clean = {key: value for key, value in message.items()
                 if not key.startswith("_")}
        if message.get("role") == "assistant" and passback != "none":
            reasoning = message.get("_reasoning") or ""
            clean[passback] = reasoning if message.get("_by") == here else ""
        rendered.append(clean)
    return rendered


def estimate_tokens(rendered, tools) -> int:
    """What one request costs its context window: JSON characters // 4.

    A deliberate over-estimate, and a cheap one: it needs no tokeniser, no model
    and no dependency, and the loop refuses a history it cannot fit rather than
    truncating it.
    """
    characters = (len(json.dumps(rendered, ensure_ascii=False))
                  + len(json.dumps(tools, ensure_ascii=False)))
    return characters // 4
