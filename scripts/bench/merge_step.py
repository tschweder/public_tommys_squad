"""merge_step.py — the owner's merge of one pull request, for a benchmark run.

A plan with Blocking Relations needs its pull requests merged to proceed, and
in a benchmark the owner is an agent outside the product. This is that owner's
one merge: a single pull request, named by its number, sent through the
human's own merge tool (`agentctl.merge.merge`) behind that tool's guard, with
the token of the account that plays the owner. The token is handed in by the
caller, which reads it at run time; nothing here stores it.

It is deliberately this narrow. There is one function that merges, it takes
one number, and nothing in this module walks a plan, a list or a queue. No
module under `agentctl/` or `planner_panel/` imports it: the product itself
still merges nothing.

A forge that is busy — Forgejo answers HTTP 405 while it re-checks a pull
request right after another merge — is asked again a few times for the same
pull request. When the forge's answer was lost, the pull request is read
first: one the forge says is merged is not sent again. A refusal of the guard
is final and is the caller's to log.
"""
from __future__ import annotations

import time

#: How often a busy forge is asked for the same pull request, and the pause.
TRIES = 4
WAIT_S = 30.0


class Refused(RuntimeError):
    """The step was not taken; one sentence says why."""


def default_merge():
    """The human's own merge tool."""
    from agentctl import merge

    return merge.merge


def merge_one(conn, forge, project, number, *, token, merge=None,
              sleep=time.sleep) -> dict:
    """Merge pull request ``number`` of ``project`` as the owner; the pull.

    Raises ``agentctl.merge.MergeRefused`` when the guard or the forge refuses.
    """
    from agentctl.merge import ForgeBusy

    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise Refused(f"the merge step takes the number of one pull request,"
                      f" got {number!r}")
    if not token:
        raise Refused("the owner's Forgejo token is not set: the merge step"
                      " merges as the account that plays the owner")
    send = merge or default_merge()
    for attempt in range(1, TRIES + 1):
        try:
            return send(conn, forge, project, number, token=token)
        except ForgeBusy:
            # The answer may have been lost after the merge happened: look
            # before asking again.
            try:
                pull = forge.get_pull(project["owner"], project["repo"], number)
            except Exception:  # a forge that cannot be read says nothing
                pull = None
            if (pull or {}).get("merged"):
                return pull
            if attempt == TRIES:
                raise
            sleep(WAIT_S)
    raise AssertionError("unreachable")
