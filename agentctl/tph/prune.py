"""agentctl/tph/prune.py — pruning a long tool result for TPH's loop.

**Ported from DeepSeek Harness (MIT), rewritten here**: a tool result the
Planner's conversation would otherwise keep whole is capped at
:data:`PRUNE_CAP` characters, kept as its first :data:`PRUNE_HEAD` and its
last :data:`PRUNE_TAIL` around a marker naming what was left out — the same
idea ``agentctl/agent/loop.py``'s own ``_cap_result`` applies to a Worker's
tool results, under TPH's own, smaller numbers. Nothing
of DeepSeek Harness is installed; only the rule was read and rewritten in
Python here. Credited in ``THIRD_PARTY_NOTICES.md``.

:func:`cap_result` only ever shortens what the **session event** keeps and
what the model is shown on its next request — the caller still sends the
whole, untruncated text to the debug sink as a blob, exactly as the Worker
loop does, so nothing the Planner saw is ever really lost, only paid for
once.
"""

from __future__ import annotations

from .. import debuglog

COMPONENT = "tph.prune"

#: Over this many characters, a tool result is pruned to its head and tail.
PRUNE_CAP = 8192
PRUNE_HEAD = 4096
PRUNE_TAIL = 1024


def cap_result(text: str) -> str:
    """A tool result as TPH's conversation keeps it.

    ``text`` unchanged at or under :data:`PRUNE_CAP` characters; over it, the
    first :data:`PRUNE_HEAD` and the last :data:`PRUNE_TAIL`, around one line
    naming how many characters were left out and that the full text is in the
    debug sink. Pure except for the one ``emit`` below, which never changes
    the return value and never raises into its caller.
    """
    if len(text) <= PRUNE_CAP:
        return text
    elided = len(text) - PRUNE_HEAD - PRUNE_TAIL
    marker = f"[... {elided} chars elided; full text in the debug sink ...]"
    capped = f"{text[:PRUNE_HEAD]}\n{marker}\n{text[-PRUNE_TAIL:]}"
    # debuglog.emit() never raises into its caller and never changes a
    # return value, so this is the one, plain call.
    debuglog.emit(COMPONENT, "prune.capped",
                  original_chars=len(text), kept_chars=len(capped))
    return capped
