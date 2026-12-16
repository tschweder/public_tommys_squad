"""tests/test_profile_limits.py — the turn limit and the timeout each shipped Agent Profile carries.

How the numbers are chosen (read this before you change one):

    Per profile, each limit is about twice the highest 90th percentile seen in
    passing attempts of any measured model. The limits are derived again from
    every benchmark; a limit is raised when the rule asks for more, and lowered
    only on the maintainer's word.

The benchmark report prints, per profile and model, the median, the 90th
percentile and the most turns and seconds of passing attempts, and how many
attempts each limit ended, so the rule can be applied again from it.

The values below came from the benchmark of 2026-12 (Tasks 96–162): a cheap
model takes about twice the turns of a strong one and ended at the turn limit,
the strong one takes two to nine times the seconds and ended at the deadline,
and both limits sat at the edge of what passing attempts of one of them needed.
`docwriter` and `holdout` had no measured attempts and keep their limits.

A project's own `roles.<profile>.max_turns` and `roles.<profile>.timeout` still
win over these numbers; the stall guard and `limits.task_tokens` stay the brakes
on an attempt that goes nowhere.
"""

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import profiles, settings  # noqa: E402

# profile name -> (max_turns, timeout in seconds)
SHIPPED_LIMITS = {
    "testwriter": (80, 1800),
    "testwriter-small": (80, 1800),
    "testwriter-security": (80, 1800),
    "implementer-small": (60, 1200),
    "crosscheck": (60, 1200),
    "reviewer": (30, 600),
    "reporter": (20, 300),
    "reporter-small": (20, 300),
    # No measured attempts: unchanged.
    "docwriter": (60, 1800),
    "holdout": (30, 900),
}

# profiles/planner.yaml is not a Worker profile and its deadline is not set by
# this rule.
WORKER_PROFILE_FILES = sorted(path for path in (REPO / "profiles").glob("*.yaml")
                              if path.name != "planner.yaml")


def _shipped(name: str) -> dict:
    return profiles.load_profile(REPO / "profiles" / f"{name}.yaml")


def test_every_shipped_worker_profile_has_its_limits_pinned_here():
    """A new shipped profile gets its limits chosen by the rule above, and written here."""
    assert sorted(path.stem for path in WORKER_PROFILE_FILES) == sorted(SHIPPED_LIMITS)


@pytest.mark.parametrize("name", sorted(SHIPPED_LIMITS))
def test_the_shipped_profile_carries_its_turn_limit_and_timeout(name):
    profile = _shipped(name)
    assert (profile["max_turns"], profile["timeout"]) == SHIPPED_LIMITS[name]


@pytest.mark.parametrize("name", sorted(SHIPPED_LIMITS))
def test_the_shipped_limits_lie_inside_what_a_profile_and_a_project_setting_allow(name):
    max_turns, timeout = SHIPPED_LIMITS[name]
    assert profiles.MAX_TURNS[0] <= max_turns <= profiles.MAX_TURNS[1]
    assert profiles.TIMEOUT_SECONDS[0] <= timeout <= profiles.TIMEOUT_SECONDS[1]
    turns_setting = settings.entry_for(f"roles.{name}.max_turns")
    timeout_setting = settings.entry_for(f"roles.{name}.timeout")
    assert turns_setting.low <= max_turns <= turns_setting.high
    assert timeout_setting.low <= timeout <= timeout_setting.high


def test_a_projects_own_role_limits_still_win_over_the_shipped_profile():
    shipped = _shipped("testwriter")
    resolved = settings.resolve({"roles.testwriter.max_turns": 25,
                                 "roles.testwriter.timeout": 400})
    effective = resolved.profile(shipped)
    assert (effective["max_turns"], effective["timeout"]) == (25, 400)
    untouched = settings.resolve({}).profile(shipped)
    assert (untouched["max_turns"], untouched["timeout"]) == SHIPPED_LIMITS["testwriter"]
