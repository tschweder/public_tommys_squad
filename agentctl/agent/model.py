"""agentctl/agent/model.py — the model client.

ModelClient POSTs to the endpoint ``config.worker_model()`` resolves from the
deployment (.env) when it is given none, and to the Endpoint Settings
a profile names when it is: the body is built by that provider's own rules —
``temperature`` only where the provider honours it, a reasoning level in the
provider's own wire spelling, ``tool_choice`` omitted where the provider does
not take it — and the model's reasoning is read back from
``reasoning_content`` or ``reasoning``. No model id or URL is committed.

A provider whose ``api`` is ``anthropic-messages`` is the one exception to the
wire format: its request is built by ``agent/anthropic_native`` and sent with
Anthropic's own SDK, for prompt caching, ``output_config.effort`` and the
refusal stop reason. What comes back is the same :class:`Reply`, and what goes
wrong is raised as the same four errors.

Every request and its reply are recorded by the loop. The client raises
``InfraError`` when the endpoint stayed unreachable or kept answering 5xx or 429
after its own retries, ``EndpointError`` — an ``InfraError`` — when it answered
any other error status without a model reply, ``ModelError`` when the reply
itself is at fault (it cannot be decoded or read), and ``EndpointRefused`` when
the endpoint refused the request as configuration: an unset key variable, a 401,
403 or 404, a 400 naming the model or a parameter, or an exceeded context window.
Every one of them that came from an HTTP status carries ``status``, ``body`` —
what the endpoint said, redacted and bounded — and ``request``, the *shape* of
what was sent (:func:`request_shape`), so the loop can record why. A refused endpoint is never a model failure — the
Scheduler spends it from the infrastructure budget with the gate ``config``
— so a typo in the panel costs a bounded number of attempts
and never a burned model budget or a false verdict.

A key is read from the environment at request time and is only ever *named*: the
name must end in ``_API_KEY``, and no value ever reaches an exception,
an event or a log line.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from .. import debuglog
from . import anthropic_native

COMPONENT = "agent"

_BACKOFF = (2.0, 4.0, 8.0)  # seconds before retry 2, 3 and 4

# How much of a refused endpoint's own words an exception carries.
DETAIL_LIMIT = 300

# How much of an error status's body is kept for the record: enough for a
# provider's whole error object, bounded so a gateway's HTML page cannot grow an
# event or a Failure Report.
BODY_LIMIT = 4000

# The statuses the client retries itself: the endpoint is there and busy.
_RETRIED = (429,)

# Why an endpoint refused a request: one of these, and nothing else.
REASONS = ("key", "auth", "model", "parameter", "context")

# The body keys this client may send, so a 400 that names one of them is a
# parameter refusal rather than a model failure. `tool_choice` is always a
# candidate because a provider that honours it gets it on every request.
_PARAMETER_KEYS = ("temperature", "reasoning_effort", "reasoning", "thinking",
                   "chat_template_kwargs", "tool_choice", "max_tokens",
                   "cache_prompt")

# What a 400 says when it is about a parameter it does not accept…
_PARAMETER_WORDS = ("unsupported", "not supported", "unknown parameter")

# …and when it is about the context window.
_CONTEXT_WORDS = ("length", "window", "maximum")


class InfraError(RuntimeError):
    """The endpoint stayed unreachable or kept answering 5xx."""

    # What the endpoint answered, when it answered a status at all: set by
    # ``_described`` and read by the loop's ``model.error`` event.
    status = None
    body = ""
    request = None
    turn = None   # the turn a context refusal happened on, when the loop knows it


class EndpointError(InfraError):
    """The endpoint answered an error status and no model reply.

    A 4xx that is not configuration: nothing a model wrote was judged, so it
    spends the infrastructure budget like every other :class:`InfraError`. It
    is not retried by the client — the same bytes would be refused the same way
    — and it names the status and what the endpoint said.
    """


class ModelError(RuntimeError):
    """A malformed reply — a model failure."""

    status = None
    body = ""
    request = None


class MalformedReply(ModelError):
    """A reply that could not be read at all: a body that is not UTF-8 or not
    JSON, or one that is not a chat completion's shape.

    Still a :class:`ModelError` to every caller that spends a budget on one; the
    Planner's loop alone tells it apart from a reply that was read and is the
    model's refusal, because only an unreadable reply is worth the same request
    again.
    """


class EndpointRefused(RuntimeError):
    """The endpoint refused the request as configuration.

    Deliberately neither a :class:`ModelError` nor an :class:`InfraError`: the
    caller decides what it costs. The Scheduler records it with the gate
    ``config`` and ends the position at once when no second attempt can
    change it (``carry._refusal_is_final``); otherwise it spends the
    infrastructure budget. ``reason`` is one of
    :data:`REASONS` and ``detail`` carries at most :data:`DETAIL_LIMIT`
    characters of what the endpoint said — a key's *name*, never its value.
    """

    status = None
    body = ""
    request = None

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


#: How a reply ends when the provider stopped it at the output limit — the
#: spelling both wire protocols are read into (``anthropic_native.FINISH``).
CUT_OFF = "length"


def cut_off_note(reply) -> str:
    """What a tool call of a reply that ended at the output limit is answered with.

    The call's arguments may stop anywhere, so it is never run: an argument
    that was cut would be executed as if it were whole, and the tool's own
    refusal ("`tasks` is required") would name a reason that is not the reason.
    """
    return (f"not run: your reply was cut off at the output limit after"
            f" {getattr(reply, 'tokens_out', 0)} output tokens, so this call may be"
            " incomplete and nothing was executed. Send it again with less in it:"
            " one file, one Task or one part per call.")


def cut_off_answer_note(reply) -> str:
    """The same for a reply that was all text and ended at the limit."""
    return (f"Your reply was cut off at the output limit after"
            f" {getattr(reply, 'tokens_out', 0)} output tokens. Continue in"
            " smaller steps: one tool call at a time.")


@dataclass(frozen=True)
class Reply:
    content: str
    tool_calls: list  # [{"id": ..., "name": ..., "arguments": dict}]
    tokens_in: int
    tokens_out: int
    finish_reason: str
    reasoning: str = ""  # the model's own reasoning, when it returns any
    # The part of ``tokens_in`` read from, and written to, the provider's
    # prompt cache — priced apart from the rest. Zero where nothing is cached.
    cache_read: int = 0
    cache_write: int = 0
    # The part of ``tokens_in`` a server's own prefix cache served, as an
    # OpenAI-compatible server answers it. Counted, never priced.
    cached: int = 0


def _request_json(url: str, body: bytes, headers: dict, timeout: float):
    """POST one request and return its decoded JSON body.

    A body that cannot be decoded — not UTF-8, or not JSON — is a *malformed
    reply*, and it is classified here, at the seam where the decode happens:
    a :class:`ModelError` spends the model budget and finishes
    the Attempt on the bounded retry path, where the raw ``JSONDecodeError`` or
    ``UnicodeDecodeError`` this used to raise was none of the three failures a
    caller classifies and escaped the execution to the lease reaper. The message
    names what was wrong and never carries the provider's body.
    """
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = response.read()
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        raise MalformedReply("malformed reply: the body is not UTF-8") from None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        raise MalformedReply("malformed reply: the body is not JSON") from None


def _sleep_real(seconds: float) -> None:
    time.sleep(seconds)  # resolved at call time, so tests can patch it


def _endpoint_body(endpoint, messages, tools) -> dict:
    """The request one provider's rules build.

    One wire protocol, one body: the model and the conversation, then only what
    the provider accepts — ``tool_choice`` where it honours it, ``temperature``
    where it honours it and the reasoning rule allows, and the reasoning level in
    the provider's own spelling.
    """
    provider = endpoint.provider
    body = {"model": endpoint.model, "messages": messages, "tools": tools}

    if provider.tool_choice:
        body["tool_choice"] = "auto"

    if endpoint.max_output is not None:
        body["max_tokens"] = endpoint.max_output

    if provider.prefix_cache == "cache_prompt":
        body["cache_prompt"] = True

    if _temperature_sent(endpoint, provider):
        body["temperature"] = endpoint.temperature

    _reasoning(body, endpoint, provider)
    return body


def _temperature_sent(endpoint, provider) -> bool:
    """Whether this request may carry ``temperature``.

    ``always`` sends it whenever the profile set one; ``when_reasoning_off``
    sends it only while the provider is not reasoning; ``never`` never sends it.
    Validation refuses the two combinations a provider cannot take, so this is
    the second, mechanical guard on the way out.
    """
    if endpoint.temperature is None:
        return False
    if provider.temperature == "always":
        return True
    if provider.temperature == "when_reasoning_off":
        return endpoint.reasoning in (None, "off")
    return False


def _reasoning(body: dict, endpoint, provider) -> None:
    """Write the reasoning level in the provider's own spelling.

    ``none`` sends nothing at all — the level is still recorded on the endpoint,
    it is simply not this provider's business — and a level the provider maps to
    null has no wire spelling to send.
    """
    level = endpoint.reasoning
    if level is None:
        return
    wire = (provider.levels or {}).get(level)
    spelling = provider.thinking_format

    if spelling == "openai":
        if wire is not None:
            body["reasoning_effort"] = wire
    elif spelling == "openrouter":
        body["reasoning"] = {"effort": wire}
    elif spelling == "deepseek":
        body["thinking"] = {"type": "disabled" if level == "off" else "enabled"}
        if level != "off" and wire is not None:
            body["reasoning_effort"] = wire
    elif spelling == "qwen-chat-template":
        body["chat_template_kwargs"] = {"enable_thinking": level != "off"}


def _endpoint_headers(endpoint) -> dict:
    """The headers for one endpoint, resolving its key at request time.

    A provider that names no key variable sends no ``Authorization`` header — a
    keyless local server — and one that names a variable whose value is unset or
    empty is refused *before any I/O*, naming the variable and never a value.
    """
    headers = {"Content-Type": "application/json"}
    name = endpoint.api_key_env
    if not name:
        return headers
    value = os.environ.get(name) or ""
    if not value.strip():
        raise EndpointRefused("key", f"key {name} is unset or empty")
    headers["Authorization"] = f"Bearer {value}"
    return headers


def _error_body(error) -> str:
    """What the endpoint said, at most :data:`BODY_LIMIT` characters of it.

    Redacted by the one redaction function before anything keeps it: a gateway
    that echoes a request header must not put a key into an event.
    """
    try:
        raw = error.read()
    except Exception:
        return ""
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw or "")
    return debuglog._redact(text.strip())[:BODY_LIMIT]


def request_shape(body: dict) -> dict:
    """The shape of one request, with nothing a message says.

    What a refused request is diagnosed from: the model, the parameters sent,
    how many tools were offered, and for every message its role, its size, the
    ids of the calls it makes and the id of the call it answers. No content, no
    arguments and no tool schema — a Target Project's source never enters it.
    """
    messages = []
    for message in body.get("messages") or []:
        content = message.get("content")
        entry = {"role": message.get("role"),
                 "chars": len(content) if isinstance(content, str)
                 else len(json.dumps(content))}
        calls = message.get("tool_calls")
        if calls:
            entry["tool_calls"] = [call.get("id") for call in calls]
            entry["argument_chars"] = sum(
                len((call.get("function") or {}).get("arguments") or "")
                for call in calls)
        if "tool_call_id" in message:
            entry["tool_call_id"] = message.get("tool_call_id")
        messages.append(entry)
    return {"model": body.get("model"),
            "parameters": sorted(key for key in body
                                 if key not in ("model", "messages", "tools")),
            "tools": len(body.get("tools") or []),
            "roles": [entry["role"] for entry in messages],
            "chars": sum(entry["chars"] for entry in messages),
            "messages": messages}


def _described(failure: Exception, *, status, said: str, shape) -> Exception:
    """``failure`` with what the endpoint answered and what it was sent."""
    failure.status = status
    failure.body = said
    failure.request = shape
    return failure


def _mentions_parameter(body: str, model_id: str, sent) -> bool:
    """Whether a 400 is about the model or about a parameter this request sent."""
    if model_id and model_id.lower() in body:
        return True
    if any(key in body for key in sent):
        return True
    return any(word in body for word in _PARAMETER_WORDS)


def _not_found(detail: str, model_id: str) -> str:
    """What a 404 said, and whether the provider or the address said it.

    A 404 stays a *refused endpoint* with the reason word ``model``: the
    request never reached a model, so it is configuration. But "the model is
    missing" is only the provider's way to answer 404; an address that does not
    match the path answers the same status, and this client used to pin both on
    the model without a word.

    On 2026-09-27 every Worker attempt was refused with
    ``{"error": {"message": "Not Found", "code": 404}}`` — a body that names no
    model — because the endpoint path sent a doubled slash: the deployment's
    base URL ends in ``/`` and only the no-endpoint path stripped it. The same
    request with one slash answered 200, from the same container. A 404 whose
    body names the model is the provider's own words
    and is handed on unchanged; one that names nothing is the *address*
    answering, and the detail says so rather than blaming the model.
    """
    said = detail or "the endpoint answered 404"
    if model_id and model_id.lower() in said.lower():
        return said
    return (f"{said} — the 404 named no model: the address answered, not the "
            f"provider's model list — check the base URL's path before the "
            f"model id")


def _http_failure(error, *, model_id: str, sent) -> Exception:
    """Classify a non-5xx HTTP error; the second value is the body it read.

    A 401, 403 or 404, a 400 about the model, a parameter or the context window
    is a *refused endpoint*: configuration, never the model's fault. Every other
    4xx is an :class:`EndpointError`: the endpoint answered without a model
    reply, so no work was judged and the model budget is not what it costs.

    A 404 is the one status that says nothing about who answered it, so its
    detail carries the provenance :func:`_not_found` reads from the body:
    the reason word stays ``model`` — the record's vocabulary has no
    other — but a 404 that named no model is not reported as if the provider
    had said its model was gone.
    """
    code = error.code
    said = _error_body(error)
    detail = said[:DETAIL_LIMIT]
    if code in (401, 403):
        return EndpointRefused("auth", detail), said
    if code == 404:
        return EndpointRefused("model", _not_found(detail, model_id)), said
    if code == 400:
        body = said.lower()
        if _mentions_parameter(body, model_id, sent):
            return EndpointRefused("parameter", detail), said
        if "context" in body and any(word in body for word in _CONTEXT_WORDS):
            return EndpointRefused("context", detail), said
    words = f"HTTP {code}: {error.reason}"
    return EndpointError(f"{words}: {detail}" if detail else words), said


def _redacted(value):
    """``value`` with the one redaction function applied to every string in it.

    The redaction is applied to each string *before* it is serialised, never to
    the serialised text: its patterns stop at a quote or a newline, and in JSON
    text both are escapes — so a rule that consumed the backslash of ``\\"`` ended
    the string early and the request left the host as broken JSON, which the
    endpoint answered with a bare ``400 Bad Request``. A tool call's
    ``arguments`` is itself JSON in a string, so it is decoded, redacted value
    by value, and encoded again for the same reason.
    """
    if isinstance(value, str):
        return debuglog._redact(value)
    if isinstance(value, list):
        return [_redacted(item) for item in value]
    if isinstance(value, dict):
        clean = {}
        for key, item in value.items():
            if key == "arguments" and isinstance(item, str):
                clean[key] = _redacted_arguments(item)
            else:
                clean[key] = _redacted(item)
        return clean
    return value


def _redacted_arguments(arguments: str) -> str:
    """A tool call's ``arguments`` string, redacted inside its own JSON."""
    try:
        decoded = json.loads(arguments)
    except (TypeError, ValueError):
        return debuglog._redact(arguments)
    return json.dumps(_redacted(decoded))


def _redacted_payload(body: dict) -> bytes:
    """The body's bytes with the one redaction function applied.

    ``debuglog._redact`` is the repository's one redaction: the sink uses it,
    the panel's endpoint route uses it, and this is the same function on every
    string of the request body (:func:`_redacted`), so the JSON that leaves is
    well formed whatever a message contains. A body without credentials says
    exactly what the client always sent.
    """
    return json.dumps(_redacted(body)).encode("utf-8")


def _native_failure(error, *, model_id: str) -> Exception:
    """Classify what Anthropic's SDK raised, in this client's own four errors.

    The SDK has already retried what can be retried — a connection error, 408,
    409, 429 and every 5xx — so what arrives here stayed that way. The rest is
    read like any endpoint's answer: 401 and 403 are the key, 404 the model, a
    400 about the prompt's size the context window and one naming the model or
    a parameter the configuration; any other status is the endpoint answering
    without a model reply.
    """
    import anthropic

    words = anthropic_native.said(error)
    detail = words[:DETAIL_LIMIT]
    if isinstance(error, anthropic.APIStatusError):
        code = error.status_code
        if code in (401, 403):
            return EndpointRefused("auth", detail)
        if code == 404:
            return EndpointRefused("model", _not_found(detail, model_id))
        if code == 400:
            lowered = words.lower()
            if "prompt is too long" in lowered or (
                    "context" in lowered
                    and any(word in lowered for word in _CONTEXT_WORDS)):
                return EndpointRefused("context", detail)
            if _mentions_parameter(lowered, model_id, ("output_config", "effort",
                                                       "max_tokens", "tools")):
                return EndpointRefused("parameter", detail)
        if code >= 500 or code in (408, 409, 429):
            return InfraError(f"the model endpoint did not answer: HTTP {code}"
                              + (f": {detail}" if detail else ""))
        return EndpointError(f"HTTP {code}" + (f": {detail}" if detail else ""))
    return InfraError(f"the model endpoint did not answer: {detail}")


class ModelClient:
    def __init__(self, settings, timeout: float = 300, sleep=_sleep_real):
        self.settings = settings
        self.timeout = timeout
        self._sleep = sleep
        self._native_clients: dict = {}

    def _native(self, messages, tools, endpoint) -> Reply:
        """One request to a provider that speaks Anthropic's Messages API."""
        import anthropic

        key = anthropic_native.key_for(endpoint)
        if key is None:
            raise EndpointRefused("key", f"key {endpoint.api_key_env} is unset or empty")
        # Redacted string by string before it is sent, like every request.
        body = _redacted(anthropic_native.request(endpoint, messages, tools))
        shape = request_shape({"model": endpoint.model, "messages": messages,
                               "tools": tools,
                               **{name: True for name in body
                                  if name not in ("model", "messages", "tools")}})
        base = endpoint.base_url or endpoint.provider.base_url
        # One SDK client per address, key variable and wait: it holds the
        # connection.
        timeout = endpoint.request_timeout if endpoint.request_timeout is not None else self.timeout
        cached = (base, endpoint.api_key_env, timeout)
        if cached not in self._native_clients:
            self._native_clients[cached] = anthropic_native.make_client(
                api_key=key, base_url=base, timeout=timeout)
        try:
            message = anthropic_native.send(self._native_clients[cached], body)
        except anthropic.APIError as error:
            raise _described(
                _native_failure(error, model_id=endpoint.model),
                status=getattr(error, "status_code", None),
                said=anthropic_native.said(error)[:BODY_LIMIT], shape=shape) from None
        refused = anthropic_native.refusal_of(message)
        if refused is not None:
            # A 200 whose turn is a refusal. It is the model's answer to this
            # prompt, so it is the model's failure and is never read as an
            # empty turn the loop would answer with another request.
            raise ModelError(f"the model refused the request: {refused}")
        return Reply(**anthropic_native.reply_fields(message))

    def parameters(self, endpoint=None) -> dict:
        """What a request to this endpoint carries besides the conversation.

        The wire protocol, the model and every parameter the provider's rules
        send — built by the functions that build the request itself, with an
        empty conversation, so the record cannot drift from what is sent. A
        parameter that is not here is not sent: the provider's default applies.
        """
        if endpoint is None:
            # The deployment default speaks Chat Completions (`endpoints.API`).
            return {"api": "openai-chat", "model": self.settings.model_id,
                    "tool_choice": "auto"}
        if endpoint.provider.api == anthropic_native.API:
            body = anthropic_native.request(endpoint, [], [])
        else:
            body = _endpoint_body(endpoint, [], [])
        return {"api": endpoint.provider.api,
                **{name: value for name, value in body.items()
                   if name not in ("messages", "tools", "system")}}

    def chat(self, messages, tools, *, endpoint=None) -> Reply:
        """One request, built for ``endpoint`` or for the deployment default.

        With no endpoint the request is exactly the one this client has always
        sent, so an existing caller keeps working; with one, the provider's rules
        decide the body.
        """
        if endpoint is not None and endpoint.provider.api == anthropic_native.API:
            return self._native(messages, tools, endpoint)
        if endpoint is None:
            url = self.settings.base_url.rstrip("/") + "/chat/completions"
            body = {"model": self.settings.model_id, "messages": messages,
                    "tools": tools, "tool_choice": "auto"}
            headers = {"Content-Type": "application/json"}
            if self.settings.api_key:
                headers["Authorization"] = f"Bearer {self.settings.api_key}"
            model_id = self.settings.model_id
        else:
            provider = endpoint.provider
            # The strip is load-bearing, not tidiness. The deployment's
            # base URL ends in "/", and without this ``rstrip`` the endpoint
            # path sent ".../v1//chat/completions" — which the provider
            # answered with a bare 404 Not Found while the identical request
            # with one slash answered 200. Every Worker attempt of 2026-09-27
            # died on that doubled slash, and three readers went looking for a
            # missing model instead. Pinned by
            # tests/workflow/test_endpoint_bisect.py.
            base = (endpoint.base_url or provider.base_url).rstrip("/")
            url = base + "/chat/completions"
            body = _endpoint_body(endpoint, messages, tools)
            headers = _endpoint_headers(endpoint)
            model_id = endpoint.model
        # A slow server's endpoint names its own wait; every other request
        # waits as long as this client was built to.
        timeout = (endpoint.request_timeout if endpoint is not None
                   and endpoint.request_timeout is not None else self.timeout)

        sent = tuple(key for key in _PARAMETER_KEYS if key in body)
        # What leaves the host is the sink's own
        # redaction of the same text — one implementation, `debuglog._redact`,
        # so a rule added there protects both the log and the wire. The body
        # is rendered once, redacted once, and then sent; a retry re-sends the
        # redacted payload, never the raw one.
        payload = _redacted_payload(body)
        shape = request_shape(body)

        last_error: Exception | None = None
        status, said = None, ""
        for attempt in range(4):  # one call plus three retries
            try:
                answer = _request_json(url, payload, headers, timeout)
                return self._parse(answer)
            except urllib.error.HTTPError as error:
                if 500 <= error.code < 600 or error.code in _RETRIED:
                    last_error = error
                    status, said = error.code, _error_body(error)
                else:
                    failure, said = _http_failure(error, model_id=model_id,
                                                  sent=sent)
                    raise _described(failure, status=error.code, said=said,
                                     shape=shape) from None
            except (urllib.error.URLError, TimeoutError, OSError) as error:
                last_error = error
                status, said = None, ""
            if attempt < 3:
                self._sleep(_BACKOFF[attempt])
        raise _described(
            InfraError(f"the model endpoint did not answer: {last_error}"),
            status=status, said=said, shape=shape)

    def _parse(self, payload) -> Reply:
        try:
            choice = payload["choices"][0]
            message = choice["message"]
            usage = payload.get("usage") or {}
            cut = choice.get("finish_reason", "") == CUT_OFF
            tool_calls = []
            for call in message.get("tool_calls") or []:
                function = call["function"]
                try:
                    arguments = json.loads(function.get("arguments") or "{}")
                except ValueError:
                    # A reply cut off at the output limit carries its last
                    # call's arguments as the broken text they are. The loop
                    # does not run such a call, so nothing reads them.
                    if not cut:
                        raise
                    arguments = {}
                tool_calls.append({
                    "id": call.get("id", ""),
                    "name": function["name"],
                    "arguments": arguments,
                })
            return Reply(
                content=message.get("content") or "",
                tool_calls=tool_calls,
                tokens_in=int(usage.get("prompt_tokens", 0)),
                tokens_out=int(usage.get("completion_tokens", 0)),
                cached=int((usage.get("prompt_tokens_details") or {})
                           .get("cached_tokens") or 0),
                finish_reason=choice.get("finish_reason", ""),
                # The model's own reasoning, whichever field this provider uses:
                # vLLM answers `reasoning` and used to answer an empty
                # `reasoning_content` (the research note's pitfall 8).
                reasoning=(message.get("reasoning_content")
                           or message.get("reasoning") or ""),
            )
        except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise MalformedReply(f"malformed reply: {error}") from None
