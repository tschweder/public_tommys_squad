"""agentctl/agent/anthropic_native.py — Anthropic's Messages API, natively.

A provider whose ``api`` is ``anthropic-messages`` is not sent an OpenAI Chat
Completions body. Its request is built here and sent with Anthropic's own SDK,
because three things the compatibility layer cannot express decide what an
agent loop costs and how it fails:

- **Prompt caching.** The loop resends the whole conversation on every turn.
  A breakpoint on the system prompt caches it together with the tool list, and
  a second one on the last block of the conversation lets each request read
  everything the one before it sent. The conversation is append-only until the
  context window is nearly full (the loop ages old tool results only then, for
  every provider alike), so the prefix stays byte-identical and is read from
  the cache at a fraction of the price.
- **Effort.** The reasoning level a profile's Endpoint Settings name is sent
  as ``output_config.effort`` — the one control the current models take.
  ``thinking`` is never sent: on those models it cannot be switched off and
  adaptive is what omitting it means. No ``temperature``, and no
  ``tool_choice``: forcing a call is refused by them, and ``auto`` is the
  default.
- **Stop reasons.** A refusal is a 200 with ``stop_reason: "refusal"``; read
  as a reply it would be an empty turn. It is raised as what it is.

The conversation the loop keeps is provider-neutral (``agent/history``) and is
translated on the way out: leading ``system`` messages become the ``system``
parameter, an assistant turn's tool calls become ``tool_use`` blocks under the
loop's own canonical ids, and consecutive ``tool`` messages become the
``tool_result`` blocks of **one** user message — split across several, the
model stops calling tools in parallel.

A model's thinking blocks are not kept and not sent back. They are bound to
the exact conversation that produced them, and the loop's history is its own
form, not the provider's; each turn is answered from the text and the tool
calls of the turns before it, which is what every other provider is given.

What leaves the host is redacted like every other request. The key is read
from the environment at request time and only ever named.
"""
# debug: exempt — a translation and one request; the loop records every request and reply

from __future__ import annotations

import json
import os

from .. import debuglog

#: The provider API this module speaks, as the catalog names it.
API = "anthropic-messages"

#: Room for one turn's output — a whole source file — with the stream below.
MAX_TOKENS = 32000

#: One call and three retries, as the OpenAI-shaped client makes them. The SDK
#: retries a connection error, 408, 409, 429 and every 5xx with a backoff.
MAX_RETRIES = 3

CACHE = {"type": "ephemeral"}

#: What a turn with nothing in it is sent as: the API refuses an empty block.
NO_TEXT = "(no text)"
NO_OUTPUT = "(no output)"

#: The API's stop reasons in the words the loop already records.
FINISH = {"end_turn": "stop", "stop_sequence": "stop", "tool_use": "tool_calls",
          "max_tokens": "length", "pause_turn": "pause"}


def _text(value) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def tools_for(tools) -> list:
    """The loop's tool schemas in the Messages API's shape, in the order given.

    The order is part of the cached prefix: it is the loop's own, and is not
    sorted or filtered here.
    """
    converted = []
    for tool in tools or ():
        function = tool.get("function", tool)
        converted.append({
            "name": function["name"],
            "description": function.get("description", ""),
            "input_schema": function.get("parameters")
            or {"type": "object", "properties": {}},
        })
    return converted


def conversation(messages) -> tuple[list, list]:
    """``(system blocks, messages)`` for one request.

    New lists of new dicts: what the loop keeps is never touched. The leading
    ``system`` messages are the system prompt; one that appears later was
    written by the loop for the model and is sent as a user turn, which every
    model takes at any position.
    """
    system: list = []
    converted: list = []
    leading = True
    for message in messages:
        role = message.get("role")
        if role == "system" and leading:
            system.append({"type": "text", "text": _text(message.get("content") or "")
                           or NO_TEXT})
            continue
        leading = False
        if role == "assistant":
            blocks = []
            if message.get("content"):
                blocks.append({"type": "text", "text": _text(message["content"])})
            for call in message.get("tool_calls") or ():
                function = call.get("function", call)
                arguments = function.get("arguments")
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments or "{}")
                    except json.JSONDecodeError:
                        arguments = {"_unparsed": arguments}
                blocks.append({"type": "tool_use", "id": call["id"],
                               "name": function["name"],
                               "input": arguments if isinstance(arguments, dict)
                               else {}})
            converted.append({"role": "assistant",
                              "content": blocks or [{"type": "text", "text": NO_TEXT}]})
        elif role == "tool":
            block = {"type": "tool_result",
                     "tool_use_id": message.get("tool_call_id", ""),
                     "content": _text(message.get("content") or "") or NO_OUTPUT}
            last = converted[-1] if converted else None
            # Every result of one assistant turn goes back in one user message.
            if (last is not None and last["role"] == "user"
                    and all(part["type"] == "tool_result" for part in last["content"])):
                last["content"].append(block)
            else:
                converted.append({"role": "user", "content": [block]})
        else:
            converted.append({"role": "user", "content": [
                {"type": "text", "text": _text(message.get("content") or "") or NO_TEXT}]})
    return system, converted


def request(endpoint, messages, tools) -> dict:
    """The keyword arguments of one ``messages.stream`` call.

    Two cache breakpoints: the end of the system prompt — which caches the
    tools with it, because tools render first — and the last block of the
    conversation, so the next request reads this one's whole prefix.
    """
    system, converted = conversation(messages)
    limit = getattr(endpoint, "max_output", None) or MAX_TOKENS
    body = {"model": endpoint.model, "max_tokens": limit, "messages": converted}
    if system:
        system[-1] = {**system[-1], "cache_control": dict(CACHE)}
        body["system"] = system
    native_tools = tools_for(tools)
    if native_tools:
        if not system:
            native_tools[-1] = {**native_tools[-1], "cache_control": dict(CACHE)}
        body["tools"] = native_tools
    if converted:
        last = converted[-1]["content"]
        last[-1] = {**last[-1], "cache_control": dict(CACHE)}
    level = endpoint.reasoning
    wire = (endpoint.provider.levels or {}).get(level) if level else None
    if wire:
        body["output_config"] = {"effort": wire}
    return body


def reply_fields(message) -> dict:
    """What the loop reads of one answer, as the fields of its ``Reply``.

    ``tokens_in`` is the whole prompt — the uncached remainder and what was
    read from and written to the cache — because that is the size the context
    window and a price tier are measured by; the two cached parts are named
    beside it so that they can be priced as what they are.
    """
    text, calls = [], []
    for block in message.content or ():
        kind = getattr(block, "type", None)
        if kind == "text":
            text.append(block.text or "")
        elif kind == "tool_use":
            calls.append({"id": block.id, "name": block.name,
                          "arguments": dict(block.input or {})})
    usage = message.usage
    read = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
    written = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
    return {"content": "".join(text), "tool_calls": calls,
            "tokens_in": int(usage.input_tokens or 0) + read + written,
            "tokens_out": int(usage.output_tokens or 0),
            "finish_reason": FINISH.get(message.stop_reason, message.stop_reason or ""),
            "cache_read": read, "cache_write": written}


def refusal_of(message) -> str | None:
    """Why the model declined, or ``None`` when it did not."""
    if message.stop_reason != "refusal":
        return None
    details = getattr(message, "stop_details", None)
    category = getattr(details, "category", None) or "no category given"
    explanation = getattr(details, "explanation", None) or ""
    return f"{category}" + (f": {explanation}" if explanation else "")


def make_client(*, api_key: str, base_url: str | None, timeout: float):
    """The SDK's client for one endpoint. A seam: a test hands in its own."""
    import anthropic

    return anthropic.Anthropic(api_key=api_key, base_url=base_url or None,
                               timeout=timeout, max_retries=MAX_RETRIES)


def send(client, body: dict):
    """One request, streamed and read to its end.

    Streamed because a turn may write a whole file: the SDK refuses a
    non-streaming request it expects to outlast its timeout.
    """
    with client.messages.stream(**body) as stream:
        return stream.get_final_message()


def key_for(endpoint) -> str | None:
    """The key's value, or ``None`` when its variable is unset or empty."""
    value = os.environ.get(endpoint.api_key_env or "") or ""
    return value.strip() or None


def said(error) -> str:
    """What the API said, redacted — never a key, never unbounded."""
    return debuglog._redact(str(getattr(error, "message", "") or error).strip())
