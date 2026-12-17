"""agentctl/tph/loop.py — TPH's loop: one Planner turn.

The Planner's loop is this repository's code now. It reuses
what the Worker loop already has — :class:`agentctl.agent.model.ModelClient`,
the per-request ``endpoint_for``,
``agentctl.agent.history.render`` across an endpoint switch — and
adds what a planning session needs: tool dispatch through
``agentctl/tph/tools.py``, long tool results pruned
(``agentctl/tph/prune.py``, a DeepSeek Harness idea rewritten here), and a
question that ends the turn and waits for the human.

**One turn**: read the session's transcript (``agentctl/tph/sessions.py``), ask
the model, run every tool call the reply makes and append
its result, and repeat — until the model hands its message to the owner with
``reply`` (``"answered"``), asks a question (``"question"``), the human stops it
(``"stopped"``), or a budget ends it (``"max_steps"``, ``"deadline"``). A model failure the Worker loop would
spend a budget on ends a Planner turn the same honest way, as ``"error"``,
with the reply's own words recorded as one more event; an unreachable
endpoint (:class:`agentctl.agent.model.InfraError`) is not a Planner turn's
fact to swallow and propagates to :mod:`agentctl.tph.server` exactly as it
propagates to the builder from a Worker's loop.

**Every step is a session event** with its tokens and model id, so a human
rereading a session later sees exactly what TPH saw and sent
(the session store is Target Project source). ``ask_user_question`` is never
dispatched: the session store's own docstring already says why — "DeepSeek Harness's
``ask_user_question`` is an ordinary tool call to the loop" — so this loop
only ever has to recognise its name, append it as a ``question`` event
instead of a ``tool_call`` one, and stop; :func:`agentctl.tph.sessions.
transcript` folds the two identically; the human's answer, appended as an
``answer`` event, is what the next call to :func:`run_turn` resumes from.

**A turn ends on purpose.** ``reply`` is never dispatched either: its
message is the answer, the call is appended as a ``tool_call`` with a
``tool_result`` that says it was handed over, and the turn ends as
``"answered"``; a call after it in the same reply is answered "not run". A
``reply`` after a call of the same reply that was refused is not carried out:
it is answered "not run", so the Planner reads the refusal first, and the turn
goes on. A call after a question in the same reply is answered "not run" too. A
reply in plain text with no tool call used to end the turn as well, so a weak
model that wrote "Let me read …" and stopped had ended its turn and the human
had to write "continue". Such a reply now gets one ``notice`` per turn
(:data:`NO_TOOL_CALL`) and the turn goes on; a second plain reply in the same
turn — its automatic continuation included — is accepted as the answer, so the
notice cannot loop. A plain reply no further step could follow (the last of
``max_steps``, or a deadline with no room for another step) is the answer at
once, with no notice. Nothing is guessed from the reply's wording.

**A malformed reply is sent once more.** A reply the client cannot read
(:class:`agentctl.agent.model.MalformedReply`) is answered by sending the same
request again, once per turn — the request after a context refusal's
compaction included — with a ``notice`` recording it; a second one ends the
turn as ``"error"``, as before. A reply that was read and is the model's
refusal is not retried: it ends the turn as ``"error"`` at once. Each notice TPH writes for these two
carries a ``cause`` (:data:`CAUSE_NO_TOOL_CALL`, :data:`CAUSE_RETRIED`), so the
session's own rows say how often each happened.

A tool name this turn's ``tools`` did not offer is refused as an ordinary
tool result and never dispatched — the same discipline
``agentctl/agent/loop.py`` applies to a Worker, applied here to
the Planner (TPH gains facts, never capabilities beyond what
a profile actually offered).

**A long session stays inside its window**: a request already over
the endpoint's own threshold is preceded by one ``agentctl.tph.compact``
reduction, and an endpoint that refuses a request for context is answered once —
compact, then retry that same request — before a second refusal ends the turn as
``"error"`` with a notice. Compaction only ever appends; no event is updated.

**A turn the deadline ends in the middle of tool work continues once on its
own.** In the bmd comparison of 2026-12-13 three turns ended at the deadline
while the Planner was still reading and filing, and each time the human had to
write "continue". So when the deadline ends a turn whose last step made tool
calls, TPH appends a notice saying so and runs **one** more leg with a fresh
deadline — at most :data:`CONTINUATIONS` per message, each one a ``notice``
event the human reads in the session and a ``turn.continued`` event in the
sink. The step budget (``max_steps``) is shared by the legs, so the bound on a
message's work stays where it was. A second deadline ends the turn as before,
asking for "continue".

**The human can stop a running turn.** ``stop`` is a zero-argument callable
(``agentctl/tph/server.py`` answers it from ``POST /sessions/<id>/stop`` and
from archiving the session); it is asked before every step and before the
continuation, so a stopped turn ends at the next step boundary as
``"stopped"``, with a notice, and is never continued. A request already sent
to the model and a tool call already running finish first: nothing is cut off
halfway.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from .. import debuglog, planner_tools
from ..agent.history import estimate_tokens, render
from ..agent.model import (CUT_OFF, EndpointError, EndpointRefused,
                           MalformedReply, ModelError, cut_off_note)
from . import compact as tph_compact
from . import prune
from . import sessions
from . import tools as tph_tools

COMPONENT = "tph.loop"

#: DeepSeek Harness's own tool name, rewritten here (``agentctl/tph/tools.py``
#: builds its schema; this loop is the only thing that ever acts on its name).
ASK_USER_QUESTION = tph_tools.ASK_USER_QUESTION

#: The tool that ends a turn on purpose (``agentctl/tph/tools.py`` builds its
#: schema; this loop acts on its name and never dispatches it).
REPLY = tph_tools.REPLY

#: The one notice a plain reply with no tool call gets in a turn. The model
#: reads it as the next user message; the human reads it in the session.
NO_TOOL_CALL = ("You ended without a tool call. If you are done, hand your"
                " message to the owner with `reply`; if you meant to go on,"
                " go on.")

#: The notice a malformed reply leaves before its request is sent again.
RETRIED = ("the model's reply could not be read ({error}); TPH sent the same"
           " request once more")

#: What each notice of TPH's own records as its ``cause``: a report counts the
#: notices and the retries from the session's rows by these.
CAUSE_NO_TOOL_CALL = "no_tool_call"
CAUSE_RETRIED = "retried"

#: What the ``reply`` call is answered with, and a call after it in the same
#: reply.
REPLIED = "your message was handed to the owner; this turn has ended"
NOT_RUN = "not run: `reply` ended this turn before this call"
NOT_RUN_AFTER_QUESTION = ("not run: `ask_user_question` ended this turn before"
                          " this call")
NOT_RUN_AFTER_REFUSAL = ("not run: an earlier call in this reply was refused —"
                         " read its result first")

#: How a tool's answer says it refused the call (``agentctl/tph/tools.py``
#: answers a refusal with ``error:``, the loop and the sealed services with
#: ``refused:``).
REFUSED_PREFIXES = ("error:", "refused:")
NO_MESSAGE = ("error: `message` is required and must be your message to the"
              " owner, as non-empty text")

#: How many times one message's turn continues on its own after the deadline
#: ended it in the middle of tool work (the module docstring's reason). One:
#: the human's next word is never more than two deadlines away.
CONTINUATIONS = 1

#: The notice the continuation appends. It is a ``notice`` event, so the
#: model reads it as the next user message and the human reads it in the
#: session — the one record that the turn went on without a message.
CONTINUED = ("the deadline ended this turn in the middle of its tool work;"
             " TPH continues it once on its own — carry on with the work you"
             " had begun. The human can stop it.")


@dataclass(frozen=True)
class TurnResult:
    steps: int
    tokens_in: int
    tokens_out: int
    stop_reason: str  # answered | question | stopped | max_steps | deadline | error


def _served_model(endpoint, client) -> str:
    """The model id that serves one request — the same rule
    ``agentctl/agent/loop.py``'s own ``_served_model`` applies to a Worker."""
    if endpoint is not None:
        return endpoint.model
    settings = getattr(client, "settings", None)
    return getattr(settings, "model_id", "") or ""


def _offered(tool_schemas) -> set[str]:
    """The names this turn actually offered."""
    return {schema["function"]["name"] for schema in tool_schemas}


def _notice(conn, session, text: str, cause: str | None = None) -> None:
    payload = {"content": text}
    if cause is not None:
        payload["cause"] = cause
    sessions.append(conn, session, "notice", payload)


def _not_run(conn, session, step: int, calls, index: int, text: str) -> None:
    """Answer every call after ``calls[index]`` with ``text``, never running it,
    so every call of the reply has its result and the next request is one a
    provider accepts."""
    for later, rest in enumerate(calls[index + 1:], index + 1):
        later_id = f"call_{step}_{later}"
        sessions.append(conn, session, "tool_call",
                        {"id": later_id, "name": str(rest.get("name", "")),
                         "arguments": rest.get("arguments") or {}})
        sessions.append(conn, session, "tool_result",
                        {"id": later_id, "content": text})


def _ask(client, rendered, tools, endpoint, retry: dict, *, conn, session,
         step: int):
    """One request, and once per turn the same request again for a reply
    that could not be read.

    Only :class:`MalformedReply` is sent again: a reply that was read and is
    the model's refusal (a :class:`ModelError` of its own) is its answer, and
    the same request would earn the same refusal. ``retry`` is the turn's own
    record that its one retry was spent. ``rendered`` is sent again as it was,
    so the notice is the session's record and not part of the retried request.
    """
    try:
        return client.chat(rendered, tools, endpoint=endpoint)
    except MalformedReply as malformed:
        if retry["spent"]:
            raise
        retry["spent"] = True
        _notice(conn, session, RETRIED.format(error=malformed),
                cause=CAUSE_RETRIED)
        debuglog.emit(COMPONENT, "turn.retried", session=str(session),
                      step=step, error=str(malformed))
        return client.chat(rendered, tools, endpoint=endpoint)


def _rendered(conn, session, prompt, endpoint):
    """The request as the session's events render for ``endpoint``.

    Read once per step, and again after a compaction, so the request always
    folds the events the session really holds at that moment.
    """
    events = sessions.events(conn, session)
    messages = [{"role": "system", "content": prompt}] + sessions.transcript(events)
    return render(messages, endpoint)


def run_turn(*, conn, session, client, endpoint_for, profile, tools, prompt,
            deadline_s, stop=None, continuations=CONTINUATIONS) -> TurnResult:
    """One Planner turn over ``session``'s own events.

    ``profile`` is ``profiles/planner.yaml``'s own validated dict
    (``role``, ``tools``, ``max_steps``, ``deadline_s``) — only
    ``max_steps`` is read here, because ``tools`` (the OpenAI-shaped schema
    list this turn offers — built by ``agentctl.tph.tools.definitions``) and
    ``deadline_s`` are the caller's own explicit arguments, exactly as the
    contract names them. ``prompt`` is the system message
    ``agentctl.tph.prompt.system_message`` rendered.

    The caller appends the triggering ``user`` (or ``answer``) event before
    calling this function; ``run_turn`` reads the transcript as it finds it
    and keeps appending to the same session until it stops.

    ``stop`` answers whether the human asked this turn to stop; ``continuations``
    is how many more legs a deadline in the middle of tool work may start (the
    module docstring's two paragraphs).
    """
    offered = _offered(tools)
    max_steps = int(profile["max_steps"])
    deadline = time.monotonic() + float(deadline_s)
    ctx = planner_tools.ToolContext(planner_tools.ACTOR, session=str(session),
                                    profile="planner")

    tokens_in_total = 0
    tokens_out_total = 0
    steps = 0
    # One recovery from a context refusal per turn — the first refusal
    # compacts and retries, a second ends the turn.
    recovered_from_overflow = False

    # What the longest step of this turn has taken. The deadline is looked at
    # before a step begins, so a step that cannot finish in what is left is
    # the one thing that runs a turn past it: turn 3 of the bmd comparison of
    # 2026-12-09 ran 12:20 min under 600 s, because a step that began with
    # 2:19 left took 4:39. A step is therefore not begun when less is left than
    # a step has already taken here.
    longest_step_s = 0.0
    # Whether the last step of this leg made tool calls: only then did the
    # deadline end the turn "in the middle of its tool work".
    working = False
    continued = 0
    # The one notice a plain reply gets, and the one retry a malformed reply
    # gets, in this turn.
    noticed = False
    retry = {"spent": False}

    while steps < max_steps:
        if stop is not None and stop():
            _notice(conn, session, "the human stopped this turn")
            debuglog.emit(COMPONENT, "turn.stopped", session=str(session),
                          steps=steps)
            return TurnResult(steps, tokens_in_total, tokens_out_total, "stopped")
        left = deadline - time.monotonic()
        if (left <= 0 or left < longest_step_s) and working \
                and continued < continuations:
            continued += 1
            _notice(conn, session, CONTINUED)
            debuglog.emit(COMPONENT, "turn.continued", session=str(session),
                          steps=steps, left_s=round(left, 1),
                          longest_step_s=round(longest_step_s, 1),
                          continuation=continued)
            deadline = time.monotonic() + float(deadline_s)
            longest_step_s = 0.0
            working = False
            continue
        if left <= 0 or left < longest_step_s:
            _notice(conn, session, "the deadline ended this turn" if left <= 0 else (
                f"the deadline ended this turn: {left:.0f} s are left of it and a"
                f" step of this turn has taken {longest_step_s:.0f} s — say"
                f" \"continue\" for the next turn"))
            debuglog.emit(COMPONENT, "turn.deadline", session=str(session),
                          steps=steps, left_s=round(left, 1),
                          longest_step_s=round(longest_step_s, 1))
            return TurnResult(steps, tokens_in_total, tokens_out_total, "deadline")
        steps += 1
        step_began = time.monotonic()

        # Resolved before *every* request, so a save
        # from the panel reaches this turn's next step with no restart.
        endpoint = endpoint_for() if endpoint_for is not None else None
        model = _served_model(endpoint, client)

        rendered = _rendered(conn, session, prompt, endpoint)
        window = getattr(endpoint, "context_window", None)
        if window is not None:
            # Over the endpoint's own threshold, the oldest span is
            # summarised *before* the request — one extra request that keeps the
            # turn inside the window instead of refusing it.
            estimated = estimate_tokens(rendered, tools)
            if tph_compact.should_compact(estimated, window,
                                          tph_compact.OUTPUT_TOKENS):
                tph_compact.compact(conn, session, client, endpoint)
                rendered = _rendered(conn, session, prompt, endpoint)
                estimated = estimate_tokens(rendered, tools)
            if estimated > window:
                sessions.append(conn, session, "error", {
                    "content": f"the history is about {estimated} tokens and"
                               f" the context window is {window}"})
                debuglog.emit(COMPONENT, "turn.context_exceeded",
                              session=str(session), estimated=estimated,
                              context_window=window)
                return TurnResult(steps, tokens_in_total, tokens_out_total,
                                 "error")

        debuglog.emit(COMPONENT, "turn.request", session=str(session),
                      step=steps, model=model)
        try:
            reply = _ask(client, rendered, tools, endpoint, retry,
                         conn=conn, session=session, step=steps)
        except (ModelError, EndpointError, EndpointRefused) as error:
            # Only the endpoint's own *context* refusal is recovered
            # from; any other model failure is the turn's own error and ends it.
            context_refusal = (isinstance(error, EndpointRefused)
                               and error.reason == "context")
            if not (context_refusal and not recovered_from_overflow):
                sessions.append(conn, session, "error", {"content": str(error)})
                debuglog.emit(COMPONENT, "turn.model_error", session=str(session),
                              step=steps, error=str(error))
                return TurnResult(steps, tokens_in_total, tokens_out_total,
                                 "error")

            # The endpoint's own context refusal — compact once, retry
            # the request once, and end the turn honestly if it refuses again.
            recovered_from_overflow = True
            _notice(conn, session, "the endpoint refused this request for"
                                   " context; TPH compacted the oldest span and"
                                   " retried once")
            debuglog.emit(COMPONENT, "turn.context_refused",
                          session=str(session), step=steps)
            tph_compact.compact(conn, session, client, endpoint)
            rendered = _rendered(conn, session, prompt, endpoint)
            try:
                reply = _ask(client, rendered, tools, endpoint, retry,
                             conn=conn, session=session, step=steps)
            except (ModelError, EndpointError, EndpointRefused) as again:
                _notice(conn, session, "the retried request failed again;"
                                       " this turn ends")
                sessions.append(conn, session, "error", {"content": str(again)})
                debuglog.emit(COMPONENT, "turn.model_error", session=str(session),
                              step=steps, error=str(again))
                return TurnResult(steps, tokens_in_total, tokens_out_total,
                                 "error")

        tokens_in_total += reply.tokens_in
        tokens_out_total += reply.tokens_out
        sessions.append(conn, session, "assistant", {"content": reply.content},
                        tokens_in=reply.tokens_in, tokens_out=reply.tokens_out,
                        model_id=model or None,
                        # What the prompt cache served of this step: priced
                        # apart from the rest of its prompt (agentctl/cost.py).
                        tokens_cache_read=getattr(reply, "cache_read", 0),
                        tokens_cache_write=getattr(reply, "cache_write", 0))
        debuglog.emit(COMPONENT, "turn.response", session=str(session),
                      step=steps, model=model, tool_calls=len(reply.tool_calls))

        # A reply the provider stopped at the output limit: its last call may
        # end anywhere, so no call of it is run and each is answered with
        # that fact — never with the tool's own refusal of half its arguments.
        cut = getattr(reply, "finish_reason", "") == CUT_OFF
        if cut:
            debuglog.emit(COMPONENT, "turn.cut_off", session=str(session),
                          step=steps, tokens_out=reply.tokens_out,
                          tool_calls=len(reply.tool_calls))

        if not reply.tool_calls:
            if cut:
                _notice(conn, session,
                        f"the answer was cut off at the output limit after"
                        f" {reply.tokens_out} output tokens")
                return TurnResult(steps, tokens_in_total, tokens_out_total,
                                 "answered")
            longest_step_s = max(longest_step_s,
                                 time.monotonic() - step_began)
            left = deadline - time.monotonic()
            # A plain reply no further step could follow — the last step, or
            # a deadline with no room for another — is the answer: a notice
            # would only end the turn on a budget and ask for "continue".
            last = (steps >= max_steps or left <= 0 or left < longest_step_s)
            if not noticed and not last:
                # Once per turn: a second plain reply is the answer.
                noticed = True
                _notice(conn, session, NO_TOOL_CALL, cause=CAUSE_NO_TOOL_CALL)
                debuglog.emit(COMPONENT, "turn.no_tool_call",
                              session=str(session), step=steps)
                working = False
                continue
            return TurnResult(steps, tokens_in_total, tokens_out_total, "answered")

        # Whether a call before this one in the same reply was refused: a
        # `reply` after it is not carried out, so the refusal is read first.
        refused_before = False
        for index, call in enumerate(reply.tool_calls):
            name = str(call.get("name", ""))
            arguments = call.get("arguments") or {}
            # TPH's own canonical id — never a provider's own, which can
            # run to hundreds of characters or outlive the provider that sent it.
            call_id = f"call_{steps}_{index}"

            if cut:
                sessions.append(conn, session, "tool_call",
                                {"id": call_id, "name": name, "arguments": arguments})
                sessions.append(conn, session, "tool_result",
                                {"id": call_id, "content": cut_off_note(reply)})
                continue

            if name == ASK_USER_QUESTION:
                sessions.append(conn, session, "question",
                                {"id": call_id, "name": name,
                                 "arguments": arguments})
                _not_run(conn, session, steps, reply.tool_calls, index,
                         NOT_RUN_AFTER_QUESTION)
                debuglog.emit(COMPONENT, "turn.question", session=str(session),
                              step=steps)
                return TurnResult(steps, tokens_in_total, tokens_out_total,
                                 "question")

            if name == REPLY:
                message = (arguments.get("message")
                           if isinstance(arguments, dict) else None)
                sessions.append(conn, session, "tool_call",
                                {"id": call_id, "name": name,
                                 "arguments": arguments})
                if not isinstance(message, str) or not message.strip():
                    refused_before = True
                    sessions.append(conn, session, "tool_result",
                                    {"id": call_id, "content": NO_MESSAGE})
                    debuglog.emit(COMPONENT, "tool.refused",
                                  session=str(session), step=steps, tool=name)
                    continue
                if refused_before:
                    sessions.append(conn, session, "tool_result",
                                    {"id": call_id,
                                     "content": NOT_RUN_AFTER_REFUSAL})
                    debuglog.emit(COMPONENT, "turn.reply_held",
                                  session=str(session), step=steps)
                    continue
                # ``delivered`` is what the Planning view and any reader of the
                # session go by: this message is the turn's answer.
                sessions.append(conn, session, "tool_result",
                                {"id": call_id, "content": REPLIED,
                                 "delivered": True})
                # Every later call of this reply is answered, never run: the
                # owner already has the message, and an unanswered call would
                # make the next request one a provider refuses.
                _not_run(conn, session, steps, reply.tool_calls, index, NOT_RUN)
                debuglog.emit(COMPONENT, "turn.replied", session=str(session),
                              step=steps,
                              not_run=len(reply.tool_calls) - index - 1)
                return TurnResult(steps, tokens_in_total, tokens_out_total,
                                 "answered")

            if name not in offered:
                result_text = f"refused: tool {name!r} was not offered this turn"
                debuglog.emit(COMPONENT, "tool.refused", session=str(session),
                              step=steps, tool=name)
            else:
                raw = tph_tools.execute(name, arguments, conn=conn, ctx=ctx)
                # The whole result reaches the sink; the session event (and so
                # the next request) gets the capped text (a
                # DeepSeek Harness idea rewritten in agentctl/tph/prune.py).
                debuglog.emit_blob(COMPONENT, "tool.result", "result", raw,
                                   session=str(session))
                result_text = prune.cap_result(raw)
            if result_text.startswith(REFUSED_PREFIXES):
                refused_before = True

            sessions.append(conn, session, "tool_call",
                            {"id": call_id, "name": name, "arguments": arguments})
            sessions.append(conn, session, "tool_result",
                            {"id": call_id, "content": result_text})

        longest_step_s = max(longest_step_s, time.monotonic() - step_began)
        working = True

    _notice(conn, session, f"{max_steps} steps ended this turn")
    debuglog.emit(COMPONENT, "turn.max_steps", session=str(session), steps=steps)
    return TurnResult(steps, tokens_in_total, tokens_out_total, "max_steps")
