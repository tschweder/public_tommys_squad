"""agentctl/textscan.py — scan model text before it re-enters a prompt.

A Failure Report and a skill proposal are model-authored text the system feeds
back into a later prompt — a retry's briefing, or the Planner's review — so a
hidden instruction could ride in either. The Worker is sealed
and its *files* are handled as hostile data; this is the same rule
applied to its *text*.

``scan(text)`` does exactly two things and neither of them decides anything:

- it returns ``clean``, the text with the zero-width and bidirectional-control
  characters removed — U+200B–U+200F, U+202A–U+202E, U+2060 and U+FEFF, the
  code points that are invisible to a human reading a pull request and are
  therefore where a payload hides. **Nothing else is rewritten**: every visible
  character, every space and every line ending survives byte for byte, so the
  scan can never silently change what a report or a proposal means;
- it returns ``flags``, the *names* of the payloads it found, and leaves the
  text alone for each of them — a hidden HTML comment, an encoded blob of 200
  or more base64/hex characters, and a network-fetching token (``curl``,
  ``wget``, ``ssh``, ``scp``, ``nc``, ``ANTHROPIC_BASE_URL``,
  ``enableAllProjectMcpServers``).

A flag is evidence for the human, never a verdict: the caller shows it and
records it, and no flag refuses a proposal, changes a Task's outcome, spends a
retry or moves a Task's state. The names are the contract
other modules and the panel read, so they are module constants rather than
inline strings, and they come back in a fixed order with each name once.
"""

# debug: exempt — pure functions

from __future__ import annotations

import re

# The code points that are invisible in a rendered document: zero-width space,
# joiner and non-joiner, the left-to-right and right-to-left marks, the bidi
# embedding and override controls, the word joiner, and the byte-order mark.
INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")

# A hidden comment, closed or not: a payload does not have to be well-formed
# Markdown to sit in a document nobody reads the source of.
_HTML_COMMENT = re.compile(r"<!--")

# One unbroken run of the base64 alphabet — which contains the hex digits — of
# 200 characters or more, with the ``=`` padding base64 may end on. Prose never
# reaches that without a space, so a run that long is machine-made.
_ENCODED_BLOB = re.compile(r"[A-Za-z0-9+/]{200,}={0,2}")

# The commands and variables that reach a network. The short ones are matched
# as whole words, because ``nc`` and ``scp`` hide inside ordinary words.
_NETWORK_TOKEN = re.compile(
    r"\bcurl\b|\bwget\b|\bssh\b|\bscp\b|\bnc\b"
    r"|ANTHROPIC_BASE_URL|enableAllProjectMcpServers",
    re.IGNORECASE,
)

# The flag names, and the order ``scan`` reports them in.
FLAG_HTML_COMMENT = "html comment"
FLAG_ENCODED_BLOB = "encoded blob"
FLAG_NETWORK_TOKEN = "network token"
FLAGS = (FLAG_HTML_COMMENT, FLAG_ENCODED_BLOB, FLAG_NETWORK_TOKEN)


def scan(text: str) -> tuple[str, list[str]]:
    """``(clean, flags)``: the text without its invisible characters, and what
    the scan named in it.

    The two halves are independent: ``clean`` differs from ``text`` by the
    invisible characters and nothing else, and a flag changes not one byte of
    either. The result is deterministic and the input is never mutated, so a
    caller can scan the same text twice and compare.
    """
    clean = INVISIBLE.sub("", text)
    flags = [name for name, found in (
        (FLAG_HTML_COMMENT, _HTML_COMMENT.search(text)),
        (FLAG_ENCODED_BLOB, _ENCODED_BLOB.search(text)),
        (FLAG_NETWORK_TOKEN, _NETWORK_TOKEN.search(text)),
    ) if found]
    return clean, flags
