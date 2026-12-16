"""agentctl/agent/loop.py — run_worker, the loop that drives a Worker.

The loop runs in the builder: it starts from the profile's system prompt
and the briefing, offers only the profile's tools, executes every tool
call in the Sandbox, and records every request, response and tool call
with blobs for the full transcripts. InfraError propagates
to the builder; a model failure or a budget ends the loop as a result.

The loop bounds what the conversation keeps, and notices a Worker that is not
getting anywhere. A tool result longer than ``RESULT_CAP`` is stored as its
head and its tail around a line naming what was left out — the untruncated
result still reaches the debug sink as a blob. ``read_file`` is given the cap
and answers under it — whole lines, and the line to read on from — so a file is
read on in pieces rather than lost in the middle. Old tool results are replaced by
one-line stubs only when the context window forces it: when a request's
estimate and the answer's room would fill more than ``AGE_ABOVE_PERCENT`` of
the endpoint's ``context_window``, the oldest results are stubbed until the
estimate alone fills at most ``AGE_DOWN_TO_PERCENT``, and the ageing is the
event ``agent.aged``. A result the model has not yet been shown is never
stubbed. The rule is the same for every provider, cache or not, and for the
compact form; an endpoint whose window is not known is never aged. The system message, the briefing and
every assistant message are never altered. And the loop decides a stall only
from the calls it executed, and only while the workspace does not change: the
same call ``STALL_REPEATS`` times **in a row**, or a
``run`` returning the same exit code and the same last characters that many
times with no write between them, ends the attempt with ``stop_reason``
``stalled``. A call that writes the workspace starts the run count again,
because the next ``run`` may answer differently — so ``write, run, write, run,
write, run`` is a Worker working, while ``run, run, run`` with nothing changing
in between is a Worker stuck — and the write's own identity still counts, so a
Worker rewriting the same bytes three times in a row is stalled too. A stall is
always the loop's own facts, never the model's own words.

The endpoint is a per-request fact. ``endpoint_for``, when
the caller gives one, is called before *every* ``client.chat`` and its result
is the snapshot that request is built from — so a save from the panel reaches
the next turn of a running attempt, and a request already in flight keeps the
snapshot it started with. Every request and response event names the profile,
the snapshot's version, the provider and the model, and the result lists the
distinct model ids that served the attempt, in first-use order.

The conversation stays valid across a switch. Tool-call ids are
recorded in one canonical form — ``call_<turn>_<index>`` — so no provider's own
id is ever stored or resent; each assistant turn keeps the reasoning that
produced it and the endpoint that wrote it, and the request carries the history
rendered for *this* endpoint's ``passback`` rule (``agentctl/agent/history``); a
change of provider or model adds one user-role notice naming the model that
wrote the turns above; and a history larger than the target's context window is
refused before it is sent, never truncated or summarised to fit.

The loop records what each of those models spent. Every reply's tokens are added to
the totals and, beside them, to the count of the model that served *that*
request, so an attempt's ``usage`` is ``{model id: [tokens_in, tokens_out]}``
and cost can price each model's tokens by its own price.

The profile's tools are a capability and not an advertisement.
The set the schemas were built from is retained, and every call a
reply returns is checked against it *before* ``tools.execute``: a name the
profile did not offer — a known tool outside its list, or a name no tool
answers to — is refused with one line as an ordinary tool result, emits
``tool.refused``, and touches no Sandbox method. The refusal is appended like
any other result, so the cap and the read-before-write rule are unchanged.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from .. import debuglog
from . import tools
from ..budget import OUTPUT_RESERVE
from .history import estimate_tokens, identity, render
from ..sandbox import SandboxError
from .model import (CUT_OFF, EndpointRefused, InfraError, ModelError,
                    cut_off_answer_note, cut_off_note)

COMPONENT = "agent"

# The cap: over this many characters, a tool result is stored as
# its first RESULT_HEAD and last RESULT_TAIL characters.
RESULT_CAP = 12_000
RESULT_HEAD = 8_000
RESULT_TAIL = 2_000

# The ageing: when a request's estimate and the answer's room would fill more
# than AGE_ABOVE_PERCENT of the endpoint's context window, the oldest tool
# results are stubbed until the estimate alone fills at most
# AGE_DOWN_TO_PERCENT. Both are starting values that a benchmark may move. The
# gap between them is room for the conversation to grow before the next
# ageing; it is smaller by the answer's room, and with an answer of a fifth of
# the window or more there is none.
AGE_ABOVE_PERCENT = 70
AGE_DOWN_TO_PERCENT = 50

# The cap for an endpoint whose briefing is compact — a model with a small
# context window: less of each result is kept. Its results are aged by the rule
# above, like every endpoint's.
COMPACT_RESULT_CAP = 3_000
COMPACT_RESULT_HEAD = 2_000
COMPACT_RESULT_TAIL = 800

# How much of a call's canonical arguments a stub names, so the stub stays a
# line and not a transcript.
ARGS_DIGEST_CHARS = 120

# The stall: the same call this many times IN A ROW, or the
# same `run` signature this many times with no write in between, ends the
# attempt. Consecutive means consecutive: a different call in between starts the
# count again, and a write clears both counts.
STALL_REPEATS = 3
RUN_TAIL = 500

# The tools that change the workspace. A call to one of these starts the run
# count again, because the next `run` may answer differently: what came before a
# write says nothing about what comes after it. The write's own call still
# counts, so three identical writes in a row are a stall and not an escape —
# and so are three identical edits: the first changes the file, the next two find
# nothing to replace. `run` is deliberately not here — the loop cannot know
# whether a command wrote anything, and the consecutive rule already stops
# `run, run, run` while letting `write, run` iterate.
WORKSPACE_WRITING_TOOLS = ("write_file", "edit_file")


@dataclass(frozen=True)
class WorkerResult:
    turns: int
    tokens_in: int
    tokens_out: int
    finished: bool
    stop_reason: str  # done | max_turns | deadline | stalled | error
    # The distinct model ids that served this attempt, in first-use order.
    models: list = field(default_factory=list)
    # What each of those models spent — model id -> [tokens_in, tokens_out].
    # The two fields above stay the totals, so a reader that never learned of
    # this one sees exactly the numbers it always saw. A model whose price has
    # a second tier gets two more counts once a request crosses it — the
    # tokens of the requests whose prompt was over the threshold, which are
    # part of the first two and never added to them.
    usage: dict = field(default_factory=dict)


def _served_model(endpoint, client) -> str:
    """The model id that serves one request.

    The endpoint the resolver handed the loop when there is one — the profile's
    Endpoint Settings, whose model id is the one the request names — else the
    deployment default the client itself would send.
    """
    if endpoint is not None:
        return endpoint.model
    settings = getattr(client, "settings", None)
    return getattr(settings, "model_id", "") or ""


def _endpoint_fields(profile, endpoint, model: str) -> dict:
    """What every request event says about what served it.

    The profile's name, the snapshot's version, the provider and the model — the
    four recorded facts, so a request can be read back against the save
    that produced it. A loop given no ``endpoint_for`` has no snapshot to name,
    and says so with ``None`` rather than with a guess.
    """
    return {"profile": profile.get("name"),
            "endpoint_version": endpoint.version if endpoint is not None else None,
            "provider": (endpoint.provider.name if endpoint is not None else None),
            "model": model}


def _parameters(client, endpoint) -> dict | None:
    """What this request carries besides the conversation, as the client says.

    Recorded with every request, so an Evidence Package names the model's
    parameters from the request itself and not from a settings file read
    later. A client that cannot say — a test's double — records ``None``.
    """
    describe = getattr(client, "parameters", None)
    if describe is None:
        return None
    try:
        return describe(endpoint)
    except Exception:  # noqa: BLE001 — a record, never a reason to fail a request
        return None


def _tool_schema(allowed: list[str]) -> list[dict]:
    return [schema for schema in tools.TOOLS
            if schema["function"]["name"] in allowed]


def _offered(tool_schemas: list[dict]) -> set[str]:
    """The names the profile actually offered.

    Read from the schemas the request carried rather than from the profile's
    list, so the two can never drift: a name the profile wrote that no tool
    answers to builds no schema, and so is not offered.
    """
    return {schema["function"]["name"] for schema in tool_schemas}


def _too_large(turn: int, estimated: int, answer: int, endpoint) -> str:
    """Why a request does not fit its window, in numbers and with the remedy.

    On the first turn the request is the system prompt, the briefing and the
    tools: that is a configuration error — the window is too small for the
    role — and it says so, never a model's failure. Later it is the history.
    """
    window = endpoint.context_window
    if turn == 1:
        remedy = ("set briefing: compact" if not _compact(endpoint)
                  else "the briefing is already compact")
        return (f"a configuration error: the system prompt, the briefing and the"
                f" tools are about {estimated} tokens, an answer needs {answer}"
                f" (max_output), and the context window of profile"
                f" {endpoint.profile} is {window} — {remedy}, use a model with a"
                f" larger window, or a smaller max_output")
    return (f"the history is about {estimated} tokens, an answer needs {answer},"
            f" and the context window is {window}")


def _refused(name: str) -> str:
    """The one-line tool result an unoffered call gets."""
    return f"refused: tool {name!r} was not offered by this profile"


# No assistant message has been recorded yet: there is nothing to switch from.
_NO_TURN = object()


def _call_id(turn: int, index: int) -> str:
    """A tool call's canonical id: ``call_<turn>_<index>``.

    One provider's ids are 450 characters long (OpenAI's Responses API) and
    another accepts at most 64 characters of its own alphabet, so
    the loop records its own form when the reply is recorded and never stores or
    resends the provider's.
    """
    return f"call_{turn}_{index}"


def _last_by(messages):
    """The ``_by`` of the last assistant message, or :data:`_NO_TURN`."""
    for message in reversed(messages):
        if message.get("role") == "assistant":
            return message.get("_by")
    return _NO_TURN


def _model_of(by) -> str:
    """The model id of an endpoint identity, or "" when there is none."""
    return by[2] if by else ""


def _switch_notice(previous: str, current: str) -> str:
    """The one user-role notice a change of model adds.

    The wording is the erased harness's (kept byte for byte, so a
    saved history still reads as it was written), and it names the model that
    wrote the turns above, so
    a Worker reading its own history is told why they look different. The notice
    is part of the conversation from then on; it is never repeated for the same
    switch, because the assistant message that follows carries the new ``_by``.
    """
    return (f"[model changed: the assistant turns above were written by "
            f"{previous}; the session continues with {current}]")


def _canonical(arguments) -> str:
    """One call's arguments as the canonical JSON every signature uses.

    Sorted keys and no whitespace, so the same call written two ways is one
    signature — and the loop never has to compare a model's spelling.
    """
    return json.dumps(arguments, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, default=str)


def _args_digest(arguments) -> str:
    """The arguments as a stub names them: one line, never a transcript."""
    canonical = _canonical(arguments)
    if len(canonical) <= ARGS_DIGEST_CHARS:
        return canonical
    return canonical[:ARGS_DIGEST_CHARS] + "..."


def _stub(name: str, arguments, size: int) -> str:
    """What an aged tool message is replaced by."""
    return f"[tool {name} {_args_digest(arguments)}: {size} bytes, elided]"


def _cap_result(result: str, *, compact: bool = False) -> str:
    """A tool result as the conversation keeps it.

    Over ``RESULT_CAP`` characters, the first ``RESULT_HEAD`` and the last
    ``RESULT_TAIL`` around a line naming how much was left out — the compact
    caps for a compact endpoint. This is only what the model is shown next
    turn: the caller still blobs the whole result.
    """
    cap, head, tail = ((COMPACT_RESULT_CAP, COMPACT_RESULT_HEAD, COMPACT_RESULT_TAIL)
                       if compact else (RESULT_CAP, RESULT_HEAD, RESULT_TAIL))
    if len(result) <= cap:
        return result
    elided = len(result) - head - tail
    marker = f"[... {elided} chars elided; full text in the debug sink ...]"
    return f"{result[:head]}\n{marker}\n{result[-tail:]}"


def _compact(endpoint) -> bool:
    """Whether this endpoint's briefing — and so its conversation — is compact."""
    return getattr(endpoint, "briefing", None) == "compact"


def _result_cap(endpoint) -> int:
    """How many characters of a tool result this endpoint's conversation keeps
    whole. ``read_file`` is told it, so a long file comes back as whole lines
    under it, naming the line to read on from, and never as a head and a tail."""
    return COMPACT_RESULT_CAP if _compact(endpoint) else RESULT_CAP


def _over(need: int, window: int, percent: int) -> bool:
    """Whether ``need`` tokens fill more than ``percent`` of ``window``."""
    return need * 100 > window * percent


def _age_tools(messages: list, history: list, endpoint, tool_schemas: list,
               unseen_from: int) -> tuple[list, int, int]:
    """Stub the oldest tool messages until the estimate fits the lower share.

    Called only when the rendered conversation and the answer's room fill more
    than ``AGE_ABOVE_PERCENT`` of the window. ``history`` is what the loop
    executed: the index of each tool message in ``messages`` and the stub that
    replaces it. They are stubbed oldest first until the estimate alone — the
    answer's room no longer counted — fills at most ``AGE_DOWN_TO_PERCENT``,
    or until only the
    results appended since the last request are left: those, at
    ``unseen_from`` and after, the model has never been shown, and a call
    answered with a stub of its own result would read as the Worker's failure
    when it is the window's. Whatever does not fit then is refused as too
    large. A result whose stub would be no shorter than what it holds is passed
    over, because writing it saves nothing. Only those indices are written, so
    the system message, the briefing and every assistant message stay byte for
    byte.

    Returns the conversation rendered for ``endpoint`` as it now stands, how
    many results were stubbed, and the estimate after.
    """
    window = endpoint.context_window
    rendered = render(messages, endpoint)
    estimated = estimate_tokens(rendered, tool_schemas)
    stubbed = 0
    for record in history:
        if not _over(estimated, window, AGE_DOWN_TO_PERCENT):
            break
        if record["index"] >= unseen_from:
            break
        if record["stubbed"]:
            continue
        message = messages[record["index"]]
        if len(record["stub"]) >= len(message["content"]):
            continue
        message["content"] = record["stub"]
        record["stubbed"] = True
        stubbed += 1
        rendered = render(messages, endpoint)
        estimated = estimate_tokens(rendered, tool_schemas)
    return rendered, stubbed, estimated


def _unwindowed_refusal(error: EndpointRefused, endpoint) -> EndpointRefused:
    """A provider's "too large" for an endpoint whose window is not known.

    Such an endpoint is never aged, so the conversation grew until the provider
    refused it. The attempt ends as any refusal does; the reason the Failure
    Report carries says what to set, so the next attempt can be aged in time.
    """
    if (error.reason != "context" or endpoint is None
            or endpoint.context_window is not None):
        return error
    said = error.detail or "the provider refused the request for its size"
    renamed = EndpointRefused("context", (
        f"{said} — the context window is not known, so old tool results were"
        f" never shortened: set context_window in the Endpoint Settings"))
    for name in ("status", "body", "request"):
        setattr(renamed, name, getattr(error, name, None))
    if hasattr(error, "turn"):
        renamed.turn = error.turn
    return renamed


def _run_signature(result: str) -> tuple:
    """A ``run`` result's stall signature: its exit code and its last chars.

    ``tools.execute`` returns the exit code on the result's first line and the
    command's output after it; the signature is exactly two facts — the exit
    code and the last ``RUN_TAIL`` characters of the output —
    never the command that produced them.
    """
    head, newline, output = result.partition("\n")
    code = None
    if head.startswith("exit "):
        try:
            code = int(head[len("exit "):].strip())
        except ValueError:
            code = None
    else:
        newline = ""          # not an exit line: the whole result is the output
    return (code, (output if newline else result)[-RUN_TAIL:])


def _stalled(signature, repeats: int, correlation, *, source: str) -> None:
    """Record the repeat that ends the attempt, with the signature itself.

    ``source`` is ``call`` for a repeated tool call and ``run`` for a repeated
    ``run`` result — never guessed from the signature, which is a pair of the
    facts the loop executed either way.
    """
    if source == "run":
        code, tail = signature
        tool, text = "run", f"run exit={code} {tail}"
    else:
        tool, text = signature[0], f"{signature[0]} {signature[1]}"
    debuglog.emit(COMPONENT, "agent.stalled", tool=tool, source=source,
                  signature=text, repeats=repeats, **correlation)


TARGET_CAP = 200     # characters of a call's target an event carries


def _target(arguments) -> str:
    """What one tool call was aimed at: its path, or the start of its command.

    Enough for "what did the Worker last do?" to be answered from the events
    alone — a file's content and a command's output stay in the blobs.
    """
    if not isinstance(arguments, dict):
        return ""
    return str(arguments.get("path") or arguments.get("command") or "")[:TARGET_CAP]


# What an aged or capped tool message may never become: an endpoint that maps
# a tool message onto its own content blocks refuses an empty one, and a file
# that is empty has a result worth saying.
EMPTY_RESULT = "(empty)"

# Why an attempt that raised stopped: its ``partial`` result's ``stop_reason``.
ERROR = "error"


def _interrupted(error, *, turns, tokens_in, tokens_out, models, usage, named,
                 correlation) -> None:
    """Record a request that ended in an exception, and what it had cost.

    One ``model.error`` event carries the status and the endpoint's own words
    where it answered any, and the *shape* of the request — roles, sizes and
    call ids from :func:`agentctl.agent.model.request_shape`, never a message's
    content. They are fields, not a blob, so they are on the record with the
    sink switched off. The exception leaves with ``partial``: the turns and the
    tokens the attempt had spent, which the Scheduler writes on the attempt row
    — an attempt that died on its tenth request did not cost nothing.
    """
    error.partial = WorkerResult(turns=turns, tokens_in=tokens_in,
                                 tokens_out=tokens_out, finished=False,
                                 stop_reason=ERROR, models=list(models),
                                 usage={model: list(counted)
                                        for model, counted in usage.items()})
    shape = getattr(error, "request", None) or {}
    debuglog.emit(COMPONENT, "model.error", turn=turns,
                  error=type(error).__name__, message=str(error),
                  status=getattr(error, "status", None),
                  body=getattr(error, "body", "") or "",
                  roles=shape.get("roles"), request=shape or None,
                  tokens_in=tokens_in, tokens_out=tokens_out,
                  **named, **correlation)


def run_worker(*, sandbox, briefing, profile, client, correlation, deadline_s,
               endpoint_for=None, tiers=None) -> WorkerResult:
    system_path = Path(profile["system_prompt"])
    if not system_path.is_absolute():
        system_path = Path(__file__).resolve().parent.parent.parent / system_path
    system = system_path.read_text(encoding="utf-8")

    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": briefing},
    ]
    tool_schemas = _tool_schema(list(profile.get("allowed_tools") or []))
    offered = _offered(tool_schemas)
    max_turns = int(profile["max_turns"])
    deadline = time.monotonic() + float(deadline_s)

    tokens_in = tokens_out = 0
    turns = 0
    history: list[dict] = []          # the tool messages the ageing may stub,
                                      # oldest first
    shown = 0                         # how much of `messages` the last request held
    tool_repeats: dict[tuple, int] = {}
    run_repeats: dict[tuple, int] = {}
    previous_call: tuple | None = None   # the call just executed
    previous_run: tuple | None = None    # the last `run` signature
    models: list[str] = []            # the models that served this attempt
    # What each of those models spent, summed over the requests it served.
    usage: dict[str, list[int]] = {}
    while turns < max_turns:
        if time.monotonic() >= deadline:
            return WorkerResult(turns, tokens_in, tokens_out, False, "deadline",
                                models, usage=usage)
        turns += 1
        started = time.monotonic()
        # The profile's Endpoint Settings are resolved before *every*
        # request, so a save from the panel reaches this attempt's next turn.
        # The snapshot is the one this request uses, start to
        # finish: nothing re-resolves under a request already in flight.
        endpoint = endpoint_for() if endpoint_for is not None else None
        model = _served_model(endpoint, client)
        if model and model not in models:
            models.append(model)
        named = _endpoint_fields(profile, endpoint, model)
        here = identity(endpoint)

        # A change of provider or model adds one user-role notice naming
        # the model that wrote the turns above. It is added once per
        # switch: the assistant message that follows carries the new `_by`, so
        # the next request finds them equal. A temperature- or reasoning-only
        # change is not a change of model and adds nothing.
        previous_by = _last_by(messages)
        if previous_by is not _NO_TURN and previous_by != here:
            old, new = _model_of(previous_by), _model_of(here)
            messages.append({"role": "user",
                             "content": _switch_notice(old, new)})
            debuglog.emit(COMPONENT, "agent.endpoint_switched", old=old, new=new,
                          **correlation)

        # The request carries the conversation rendered for *this*
        # endpoint, and a history larger than its context window is refused
        # before it is sent — never truncated, and never summarised by a model.
        rendered = render(messages, endpoint)
        if endpoint is not None and endpoint.context_window is not None:
            estimated = estimate_tokens(rendered, tool_schemas)
            # The answer needs its room in the same window.
            answer = getattr(endpoint, "max_output", None) or OUTPUT_RESERVE
            # Old tool results are stubbed only when the window forces it, by
            # one rule for every provider: a Worker that is made to forget
            # what it read reads it again. When the estimate and the answer's
            # room are above the upper share, the oldest are stubbed until the
            # estimate alone is at the lower one; the gap is room to grow, so
            # a prefix cache is broken now and then rather than every turn.
            if _over(estimated + answer, endpoint.context_window,
                     AGE_ABOVE_PERCENT):
                before = estimated
                rendered, stubbed, estimated = _age_tools(
                    messages, history, endpoint, tool_schemas, shown)
                if stubbed:
                    debuglog.emit(COMPONENT, "agent.aged", turn=turns,
                                  results=stubbed, estimate_before=before,
                                  estimate_after=estimated, answer=answer,
                                  window=endpoint.context_window, **correlation)
            if estimated + answer > endpoint.context_window:
                refusal = EndpointRefused("context", _too_large(
                    turns, estimated, answer, endpoint))
                refusal.turn = turns
                _interrupted(refusal, turns=turns, tokens_in=tokens_in,
                             tokens_out=tokens_out, models=models, usage=usage,
                             named=named, correlation=correlation)
                raise refusal

        debuglog.emit(COMPONENT, "model.request", turn=turns, messages=len(messages),
                      parameters=_parameters(client, endpoint),
                      tools=sorted(offered), **named, **correlation)
        debuglog.emit_blob(COMPONENT, "model.request", "messages",
                           json.dumps(messages, ensure_ascii=False), **correlation)
        shown = len(messages)
        try:
            reply = client.chat(rendered, tool_schemas, endpoint=endpoint)
        except EndpointRefused as error:
            refusal = _unwindowed_refusal(error, endpoint)
            _interrupted(refusal, turns=turns, tokens_in=tokens_in,
                         tokens_out=tokens_out, models=models, usage=usage,
                         named=named, correlation=correlation)
            if refusal is error:
                raise
            raise refusal from error
        except (InfraError, ModelError) as error:
            _interrupted(error, turns=turns, tokens_in=tokens_in,
                         tokens_out=tokens_out, models=models, usage=usage,
                         named=named, correlation=correlation)
            raise
        duration_ms = int((time.monotonic() - started) * 1000)
        tokens_in += reply.tokens_in
        tokens_out += reply.tokens_out
        # The same tokens, counted under the model that served this
        # request — the endpoint's own model id.
        cache_read = getattr(reply, "cache_read", 0) or 0
        cache_write = getattr(reply, "cache_write", 0) or 0
        if model:
            counted = usage.setdefault(model, [0, 0])
            counted[0] += reply.tokens_in
            counted[1] += reply.tokens_out
            # A price tier is decided per request, by that request's own
            # prompt, and only the loop sees one request at a time: ``tiers``
            # is ``{model: prompt tokens}`` from the deployment's prices.
            threshold = (tiers or {}).get(model)
            above = threshold is not None and reply.tokens_in > threshold
            if above:
                counted.extend([0, 0][len(counted) - 2:])
                counted[2] += reply.tokens_in
                counted[3] += reply.tokens_out
            # The part of this prompt the provider's cache served or stored,
            # counted apart because it is priced apart — and, like the totals,
            # once more when the request was over the tier.
            if cache_read or cache_write:
                counted.extend([0] * (8 - len(counted)))
                counted[4] += cache_read
                counted[5] += cache_write
                if above:
                    counted[6] += cache_read
                    counted[7] += cache_write
        cached = ({"tokens_cache_read": cache_read, "tokens_cache_write": cache_write}
                  if cache_read or cache_write else {})
        if getattr(reply, "cached", 0):
            cached["tokens_cached"] = reply.cached
        debuglog.emit(COMPONENT, "model.response", turn=turns,
                      tokens_in=reply.tokens_in, tokens_out=reply.tokens_out,
                      finish_reason=reply.finish_reason, duration_ms=duration_ms,
                      **cached, **named, **correlation)
        debuglog.emit_blob(COMPONENT, "model.response", "reply",
                           json.dumps({"content": reply.content,
                                       "tool_calls": reply.tool_calls,
                                       # The reasoning the provider returned
                                       # with the turn, where it returns any.
                                       "reasoning": reply.reasoning},
                                      ensure_ascii=False), **correlation)

        # The turn keeps the reasoning that produced it and the endpoint
        # that wrote it; the ids are the loop's own canonical form, so nothing a
        # provider issued is ever stored or resent.
        assistant = {"role": "assistant", "content": reply.content,
                     "_reasoning": reply.reasoning, "_by": here}
        if reply.tool_calls:
            assistant["tool_calls"] = [
                {"id": _call_id(turns, index), "type": "function",
                 "function": {"name": call["name"],
                              "arguments": json.dumps(call["arguments"])}}
                for index, call in enumerate(reply.tool_calls)
            ]
        messages.append(assistant)

        # A reply the provider stopped at the output limit is not what the
        # model meant to send: its last call may end anywhere, and a text that
        # stops mid-sentence is no final answer.
        cut = reply.finish_reason == CUT_OFF
        if cut:
            debuglog.emit(COMPONENT, "agent.cut_off", turn=turns,
                          tokens_out=reply.tokens_out,
                          tool_calls=len(reply.tool_calls), **correlation)

        if not reply.tool_calls:
            if cut:
                messages.append({"role": "user", "content": cut_off_answer_note(reply)})
                continue
            return WorkerResult(turns=turns, tokens_in=tokens_in,
                                tokens_out=tokens_out, finished=True,
                                stop_reason="done", models=models, usage=usage)

        results_blob = []
        for index, call in enumerate(reply.tool_calls):
            name = str(call.get("name", ""))
            arguments = call.get("arguments") or {}
            if cut:
                # Not run, not counted as a repeat: the same call cut at the
                # same place is the limit's doing, and `max_turns` bounds it.
                result = cut_off_note(reply)
                results_blob.append({"tool": name, "result": result})
                messages.append({"role": "tool",
                                 "tool_call_id": _call_id(turns, index),
                                 "content": result})
                history.append({"index": len(messages) - 1, "turn": turns,
                                "stubbed": False,
                                "stub": _stub(name, arguments,
                                              len(result.encode("utf-8")))})
                previous_call = None
                continue
            debuglog.emit(COMPONENT, "tool.call", turn=turns, tool=name,
                          argument_bytes=len(json.dumps(arguments).encode()),
                          target=_target(arguments), **correlation)
            debuglog.emit_blob(COMPONENT, "tool.call", "arguments",
                               json.dumps(arguments, ensure_ascii=False), **correlation)
            # The profile's tools are enforced here, where the call is
            # dispatched. A name it did not offer is refused by name, as an
            # ordinary tool result, and no Sandbox method runs for it.
            if name not in offered:
                result = _refused(name)
                debuglog.emit(COMPONENT, "tool.refused", turn=turns, tool=name,
                              **correlation)
            else:
                try:
                    result = tools.execute(sandbox, name, arguments,
                                           cap=_result_cap(endpoint))
                except SandboxError:
                    # Past the deadline the watchdog destroys the Sandbox
                    # (builder.SandboxWatchdog): a call that finds it gone then
                    # is the deadline's, not the infrastructure's.
                    if time.monotonic() < deadline:
                        raise
                    debuglog.emit(COMPONENT, "agent.deadline", turn=turns, tool=name,
                                  source="sandbox gone", **correlation)
                    return WorkerResult(turns, tokens_in, tokens_out, False,
                                        "deadline", models, usage=usage)
                debuglog.emit(COMPONENT, "tool.result", turn=turns, tool=name,
                              result_bytes=len(result.encode("utf-8")), **correlation)
                # The whole result reaches the sink; the conversation gets the cap.
                debuglog.emit_blob(COMPONENT, "tool.result", "result",
                                   result, **correlation)
            results_blob.append({"tool": name, "result": result})
            messages.append({"role": "tool",
                             "tool_call_id": _call_id(turns, index),
                             "content": _cap_result(result, compact=_compact(endpoint))
                                        or EMPTY_RESULT})
            history.append({"index": len(messages) - 1, "turn": turns,
                            "stubbed": False,
                            "stub": _stub(name, arguments,
                                          len(result.encode("utf-8")))})

            # A stall is decided from the calls
            # this loop executed, and only while the workspace does not change.
            # The identical calls must be CONSECUTIVE — a different call in
            # between starts the count again. So write, run, write, run, write,
            # run is a Worker working; run, run, run with nothing changing in
            # between is a Worker stuck. The decision is never the model's words.
            signature = (name, _canonical(arguments))
            if signature == previous_call:
                tool_repeats[signature] = tool_repeats.get(signature, 1) + 1
            else:
                tool_repeats[signature] = 1
            if name in WORKSPACE_WRITING_TOOLS:
                # The workspace changed, so what came before says nothing about
                # the next `run`: the run-signature run starts again here. The
                # write's own identity still counts above, which is what stops a
                # Worker rewriting the same bytes from looping forever.
                run_repeats.clear()
                previous_run = None
            previous_call = signature
            if tool_repeats[signature] >= STALL_REPEATS:
                _stalled(signature, tool_repeats[signature], correlation,
                         source="call")
                return WorkerResult(turns=turns, tokens_in=tokens_in,
                                    tokens_out=tokens_out, finished=False,
                                    stop_reason="stalled", models=models,
                                    usage=usage)
            if name == "run":
                run_signature = _run_signature(result)
                if run_signature == previous_run:
                    run_repeats[run_signature] = run_repeats.get(run_signature, 1) + 1
                else:
                    run_repeats[run_signature] = 1
                previous_run = run_signature
                if run_repeats[run_signature] >= STALL_REPEATS:
                    _stalled(run_signature, run_repeats[run_signature],
                             correlation, source="run")
                    return WorkerResult(turns=turns, tokens_in=tokens_in,
                                        tokens_out=tokens_out, finished=False,
                                        stop_reason="stalled", models=models,
                                        usage=usage)
        debuglog.emit_blob(COMPONENT, "tool.result", "turn",
                           json.dumps(results_blob, ensure_ascii=False), **correlation)
    return WorkerResult(turns=turns, tokens_in=tokens_in, tokens_out=tokens_out,
                        finished=False, stop_reason="max_turns", models=models,
                        usage=usage)