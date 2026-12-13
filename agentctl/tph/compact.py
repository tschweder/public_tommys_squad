"""agentctl/tph/compact.py — compaction for TPH's long sessions.

**Ported from DeepSeek Harness (MIT), rewritten here.** DeepSeek Harness's
``compaction-basic`` package condenses the oldest span of a session into a
summary when the conversation approaches its model's context window; its own
``config.ts``/``region.ts``/``summarizer.ts`` were read, and the arithmetic and
the rules below are this repository's own Python, not its source. Nothing of
DeepSeek Harness is installed, pinned or embedded (`THIRD_PARTY_NOTICES.md`).

**The boundary.** ``should_compact`` fires at
``floor(min(window * 0.8, window - output - 8192))`` estimated tokens — the
smaller of a fraction of the window and what is left of it after the output the
request reserves and a fixed headroom. An endpoint that declares no window never
compacts on size: there is no threshold to be over, and the context-refusal
recovery in :mod:`agentctl.tph.loop` is what answers that endpoint.

**The reduction.** :func:`compact` reads the session's events, prices the newest
tail at :data:`RETAIN_RATIO` of the message budget, and asks the model **once**
to summarise everything older. The cut is moved back to a step boundary, so a
tool call is never separated from its result and no tool message is ever kept
without the assistant turn that made it. A summary that is not shorter than the
span it replaces is refused and nothing is appended. A successful reduction is
one append-only ``compaction`` event naming the range it replaces, its own
``from_seq`` and ``through_seq`` — ``agentctl.tph.sessions.transcript`` folds
that event into a single user message for that range, and no event is ever
updated or deleted.
"""

from __future__ import annotations

import math

from .. import debuglog
from ..agent.history import estimate_tokens
from ..agent.model import EndpointError, EndpointRefused, ModelError
from . import sessions

COMPONENT = "tph.compact"

#: The share of a context window at which a request is compacted.
THRESHOLD_RATIO = 0.8

#: The share of the message budget kept verbatim, newest-first.
RETAIN_RATIO = 0.16

#: Room the threshold always leaves for the reply and for the summary request
#: itself; DeepSeek Harness calls this the compaction headroom.
HEADROOM_TOKENS = 8192

#: What one Planner request reserves for its own output. The endpoint declares
#: no output cap (``agentctl/endpoints.py`` names the context window only), so
#: this is TPH's own policy number, subtracted from the window before the
#: retention share is taken.
OUTPUT_TOKENS = 8192

#: The event kinds a compaction may start keeping at: a plain user message, an
#: assistant turn, or another compaction's own replacement message. A
#: ``tool_call``, a ``tool_result``, a ``question`` or an ``answer`` may not
#: start the kept tail — it needs the step before it.
SAFE_START_KINDS = frozenset({"assistant", "user", "notice", "attachment",
                              "error", "compaction"})

#: The one instruction :func:`compact` appends to its summarisation request,
#: after the span being condensed — the provider's prefix cache is reused
#: because the call is a genuine prefix of the conversation
#: (DeepSeek Harness's own ``summarizer.ts`` makes the same choice).
SUMMARISE_INSTRUCTION = (
    "You are now acting as a compaction engine for this planning session."
    " Condense the conversation ABOVE into a structured checkpoint that lets"
    " another model resume the work with no loss of essential context: the"
    " user's intent, the projects and Tasks in play, decisions and their"
    " reasons, open questions, and the single next action. Use terse bullets."
    " Preserve exact paths, commands, identifiers and numbers. Do not mention"
    " this request or that the context was compacted, and do not call a tool.")
SUMMARISE_MARK = "compaction engine"

#: The framing that makes the replacement message read as established context
#: rather than as a new instruction.
CHECKPOINT_PREAMBLE = (
    "This is an automatically generated checkpoint condensing an earlier span"
    " of this session. Treat it as established background and continue from the"
    " messages that follow without acknowledging it.")


def threshold_tokens(window: int, output: int) -> int:
    """The estimated-token count at which a request is compacted."""
    return math.floor(min(window * THRESHOLD_RATIO,
                          window - output - HEADROOM_TOKENS))


def retain_tokens(window: int, output: int) -> int:
    """The estimated tokens of the newest span :func:`compact` keeps verbatim."""
    return math.floor(max(window - output, 0) * RETAIN_RATIO)


def should_compact(rendered, window, output) -> bool:
    """Whether a request is over its endpoint's compaction threshold.

    ``rendered`` is the request's estimated token count — what
    :func:`agentctl.agent.history.estimate_tokens` answers for the rendered
    messages together with the tool schemas — or the rendered message list
    itself, which is estimated here (without the tool schemas) when a number is
    not given. ``window`` is the endpoint's declared context window: ``None``
    means the endpoint declares none, and then this never fires.
    """
    if window is None:
        return False
    used = rendered if isinstance(rendered, int) else estimate_tokens(rendered, [])
    return used >= threshold_tokens(window, output)


def _estimate(messages) -> int:
    return estimate_tokens(messages, [])


def _retained_start(events, keep_tokens: int) -> int:
    """The index of the oldest event of the newest span worth ``keep_tokens``.

    The span is priced through the very projection the loop sends
    (:func:`agentctl.tph.sessions.transcript`), so what is kept is what the next
    request really carries. ``len(events)`` means even the whole session is
    below the retention budget — there is nothing useful to compact.
    """
    for index in range(len(events) - 1, -1, -1):
        if _estimate(sessions.transcript(events[index:])) >= keep_tokens:
            return index
    return len(events)


def _balanced_start(events, index: int) -> int:
    """Move ``index`` back to a step boundary (see :data:`SAFE_START_KINDS`)."""
    if index >= len(events):
        return index
    while index > 0 and events[index]["kind"] not in SAFE_START_KINDS:
        index -= 1
    return index


def _usage_of(reply, endpoint) -> dict:
    """What the summarisation request spent, as ``sessions.append`` takes it —
    the request is a Planner request like any step's, and is priced like one."""
    usage = {"tokens_in": getattr(reply, "tokens_in", None),
             "tokens_out": getattr(reply, "tokens_out", None),
             "tokens_cache_read": getattr(reply, "cache_read", None),
             "tokens_cache_write": getattr(reply, "cache_write", None)}
    model = getattr(endpoint, "model", None)
    if model:
        usage["model_id"] = model
    return {key: value for key, value in usage.items() if value is not None}


def _summarise(conn, session, client, endpoint, source):
    """One summarisation request over ``source``; ``(summary, usage)``, or
    ``(None, {})``.

    The model is asked exactly once: the retry once after
    a refusal belongs to the turn, not to this call. A model failure is recorded
    in the sink and answers ``None`` — never an exception into the loop.
    """
    messages = list(source) + [{"role": "user", "content": SUMMARISE_INSTRUCTION}]
    try:
        reply = client.chat(messages, [], endpoint=endpoint)
    except (ModelError, EndpointError, EndpointRefused) as error:
        debuglog.emit(COMPONENT, "compact.model_error", session=str(session),
                      error=" ".join(str(error).split()))
        return None, {}
    content = (getattr(reply, "content", "") or "").strip()
    return (content or None), _usage_of(reply, endpoint)


def compact(conn, session, client, endpoint) -> int | None:
    """Condense the oldest span of ``session``; the ``through_seq``, or ``None``.

    Appends **one** ``compaction`` event whose ``from_seq`` and ``through_seq``
    name the first and the last event it replaces, after asking the model once. Nothing is appended when
    there is no balanced span to condense, when the model fails, or when the
    summary is not shorter than the span it would replace.
    """
    events = sessions.events(conn, session)
    if not events:
        return None

    window = getattr(endpoint, "context_window", None)
    keep = retain_tokens(window, OUTPUT_TOKENS) if window is not None else 0
    keep_from = _balanced_start(events, _retained_start(events, keep))
    if keep_from <= 0:
        debuglog.emit(COMPONENT, "compact.nothing", session=str(session),
                      events=len(events))
        return None

    from_seq = events[0]["seq"]
    through_seq = events[keep_from - 1]["seq"]
    source = sessions.transcript(events[:keep_from])
    if not source:
        debuglog.emit(COMPONENT, "compact.nothing", session=str(session),
                      events=len(events))
        return None

    summary, usage = _summarise(conn, session, client, endpoint, source)
    if summary is None:
        return None
    framed = f"{CHECKPOINT_PREAMBLE}\n\n{summary}"
    source_tokens = _estimate(source)
    summary_tokens = _estimate([{"role": "user", "content": framed}])
    if summary_tokens >= source_tokens:
        debuglog.emit(COMPONENT, "compact.refused", session=str(session),
                      from_seq=from_seq, through_seq=through_seq,
                      source_tokens=source_tokens, summary_tokens=summary_tokens)
        return None

    # The request that wrote the summary is booked on the event it produced.
    # A summary that is refused (above) leaves no event, and its request is in
    # the debug sink only.
    seq = sessions.append(conn, session, "compaction",
                          {"from_seq": from_seq, "through_seq": through_seq,
                           "summary": framed}, **usage)
    debuglog.emit(COMPONENT, "compact.applied", session=str(session),
                  from_seq=from_seq, through_seq=through_seq, seq=seq,
                  replaced=keep_from, source_tokens=source_tokens,
                  summary_tokens=summary_tokens)
    return through_seq
