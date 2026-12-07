"""tests/test_briefing_phrases.py — the four product rules, each keyed to a
phrase chosen by hand, independently of the tuple that renders it.

Why this file exists
--------------------
Four rules hold for every Task: tests are written first and by a different
Worker than the implementation; a Worker is sealed; a Task ends in one pull
request; only the human merges. ``agentctl.briefing.BINDING_RULES`` states them
to every Worker. A test that walked ``BINDING_RULES`` and asserted "each rule
is in the briefing" (as ``tests/test_briefing.py`` does) would still pass if a
rule were reworded into something weaker, or deleted and replaced — it tests
the tuple against the text the tuple renders. This file instead keys each of
the four rules to a phrase written here by hand and checks that phrase in the
briefing a code Task's *implementation* Stage Worker receives. None of the
phrases is a meaningless fragment ("the") — each carries the rule's substance.

Where each phrase is read
-------------------------
The briefing text is rendered with
``briefing.worker_briefing(TASK, PLAN, PLAN["stages"][1], ...)`` — the
implementation Stage of a code Task, the ``PLAN``/``TASK`` fixture of
``tests/test_briefing.py``.

  tests-first       "a different Worker"
    BINDING_RULES[1] renders as
      "- Tests come first, written by a different Worker than the implementation."
  sealed            "no network"
    BINDING_RULES[0] renders as
      "- You are sealed: no network, no credentials, no git. Your only output is ..."
    ("sealed" appears there too, but the phrase chosen carries the seal's
     substance rather than its label.)
  one-pull-request  "the Task's one pull request"
    BINDING_RULES[4]: "... the Scheduler commits your files and opens the
    Task's one pull request; ..."
  human-merges      "human merges"
    BINDING_RULES[4] ends "... only the human merges."

Forbidden phrases: "auto-merge", "agent may merge", "the agent merges". No
binding rule may carry any of the three.

The independence test
---------------------
``test_removing_an_invariant_from_the_rules_makes_its_phrase_absent`` renders a
briefing from a copy of ``BINDING_RULES`` with one rule removed, and asserts
the removed rule's phrase is then absent — for every entry. Its premise is
that the ``PHRASES`` table is hand-written and constant; it reads nothing
from the briefing. So the test passes only because the table does not derive
from the tuple it tests. If a future edit re-derives the phrases from
``BINDING_RULES`` (walking the tuple, looking each phrase up in the rule text
it read, ...), removing a rule removes its phrase from the table too, the
phrase is still found "absent" for the wrong reason and that premise breaks —
two tests guard it:
``test_the_phrase_tables_are_literal_and_do_not_read_binding_rules`` (the
tables are literals and none mentions ``BINDING_RULES``), and the attribution
check inside the independence test, which asserts every *other* rule's phrase
survives the removal (one-pull-request and human-merges excepted from each
other, because BINDING_RULES[4] carries both). A table that re-derived itself
from a reworded rule would survive a removal it should not have survived, and
that check fails.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import briefing  # noqa: E402
THIS_FILE = Path(__file__).resolve()

# The code Task fixture, per tests/test_briefing.py: a test Stage, the
# implementation Stage whose briefing this file keys its phrases to, a report
# Stage. No frozen, protected, failure, skills, repomap or architecture input —
# the plain briefing a code Task's implementation Worker receives.
PLAN = {
    "acceptance": "python3 -m pytest -q --junitxml=$TOMSQUAD_JUNIT tests",
    "stages": [
        {"id": 1, "ordinal": 1, "type": "test", "workers": [
            {"id": 11, "ordinal": 1, "profile": "testwriter",
             "paths": ["tests/test_add.py"]}]},
        {"id": 2, "ordinal": 2, "type": "implementation", "workers": [
            {"id": 12, "ordinal": 1, "profile": "implementer", "paths": ["add.py"]}]},
        {"id": 3, "ordinal": 3, "type": "report", "workers": [
            {"id": 13, "ordinal": 1, "profile": "reporter", "paths": []}]},
    ],
}
TASK = {"id": 7, "title": "Add the thing",
        "body": "Implement add() so the tests pass.\n"}
IMPLEMENTATION = PLAN["stages"][1]

# What must never appear beside "only the human merges".
FORBIDDEN = ("auto-merge", "agent may merge", "the agent merges")

# rule name -> the phrase required in the briefing. The module docstring above
# records the binding rule each is read from. The table is constant: it is not
# computed from BINDING_RULES, and must never become so.
PHRASES = {
    "tests-first": "a different Worker",
    "sealed": "no network",
    "one-pull-request": "the Task's one pull request",
    "human-merges": "human merges",
}

# rule name -> the rules whose phrase is carried by the same binding rule.
# Only one-pull-request and human-merges share one: BINDING_RULES[4] says both
# "the Task's one pull request" and "only the human merges".
SHARES_RULE = {
    "tests-first": frozenset(),
    "sealed": frozenset(),
    "one-pull-request": frozenset({"human-merges"}),
    "human-merges": frozenset({"one-pull-request"}),
}


def _briefing(rules=None) -> str:
    """The briefing a code Task's implementation Stage Worker receives."""
    worker = IMPLEMENTATION["workers"][0]
    if rules is None:
        return briefing.worker_briefing(TASK, PLAN, IMPLEMENTATION, worker)
    # Render from an edited rule sequence. Patch the module the renderer reads
    # and restore it, so no other test sees the edit.
    original = briefing.BINDING_RULES
    briefing.BINDING_RULES = tuple(rules)
    try:
        return briefing.worker_briefing(TASK, PLAN, IMPLEMENTATION, worker)
    finally:
        briefing.BINDING_RULES = original


@pytest.mark.parametrize("rule", sorted(PHRASES))
def test_the_phrase_is_in_the_implementation_briefing(rule):
    phrase = PHRASES[rule]
    assert phrase in _briefing(), (
        f"{rule}'s phrase {phrase!r} is absent from the briefing a code Task's "
        f"implementation Worker receives — the rule is no longer stated to "
        f"the Worker in the words the table keys it to")


def test_no_binding_rule_carries_a_forbidden_phrase():
    for forbidden in FORBIDDEN:
        for rule in briefing.BINDING_RULES:
            assert forbidden not in rule


@pytest.mark.parametrize("rule", sorted(PHRASES))
def test_removing_an_invariant_from_the_rules_makes_its_phrase_absent(rule):
    """The independence proof: the table does not follow the tuple.

    Build a briefing from BINDING_RULES with the entry carrying this rule's
    phrase removed, and assert this file's own test for that rule now fails —
    i.e. the phrase is absent from the rendered briefing. The other phrases
    are untouched, so the removal is attributed to the right binding rule.
    """
    phrase = PHRASES[rule]
    text = _briefing()
    assert phrase in text, "precondition: the phrase is in today's briefing"

    kept = [entry for entry in briefing.BINDING_RULES if phrase not in entry]
    assert len(kept) == len(briefing.BINDING_RULES) - 1, (
        f"expected exactly one binding rule carrying {rule}'s phrase; the "
        f"table's phrase no longer pins one rule")

    reduced = _briefing(kept)
    # Exactly this test's assertion, applied to the briefing with the rule
    # removed: it fails here, which is the proof the table is independent.
    absent = phrase not in reduced
    assert absent, (
        f"removing the binding rule that carries {rule}'s phrase left "
        f"{phrase!r} in the briefing — the phrase is not keyed independently")
    with pytest.raises(AssertionError):
        assert phrase in reduced
    for other, other_phrase in PHRASES.items():
        # one-pull-request and human-merges are carried by the same binding
        # rule ("... opens the Task's one pull request; only the human
        # merges."), so removing either one's rule necessarily removes both
        # phrases. The attribution check below therefore skips the rule that
        # shares it.
        if other != rule and other not in SHARES_RULE[rule]:
            assert other_phrase in reduced, (
                f"removing {rule}'s rule also removed {other}'s phrase")
    # The clean render still carries it.
    assert phrase in _briefing()


def test_the_phrase_tables_are_literal_and_do_not_read_binding_rules():
    """The independence test rests on the tables being hand-written constants.

    If a future edit re-derived them from BINDING_RULES, removing a rule would
    remove its phrase from the table as well as from the briefing, and the
    independence test would pass for the wrong reason. This asserts the tables
    are literal assignments and that neither names BINDING_RULES.
    """
    tree = ast.parse(THIS_FILE.read_text())
    for name in ("PHRASES", "FORBIDDEN"):
        assignment = next(
            node for node in tree.body
            if isinstance(node, (ast.Assign, ast.AnnAssign))
            and any(isinstance(t, ast.Name) and t.id == name
                    for t in getattr(node, "targets", [])
                    or [node.target]))
        value = assignment.value
        assert isinstance(value, (ast.Dict, ast.Tuple)), (
            f"{name} must be a literal, not an expression")
        source = ast.dump(value)
        assert "BINDING_RULES" not in source and "briefing" not in source, (
            f"{name} is derived from the tuple it is meant to test")
