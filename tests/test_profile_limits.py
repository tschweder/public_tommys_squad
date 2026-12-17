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
`docwriter` and `holdout` had no measured attempts and keep their limits;
`modelwriter`, added later with none either, takes the docs Worker's.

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
    # New, with no attempts to measure: the docs Worker's limits, as it too
    # reads the files it describes and then writes one file.
    "modelwriter": (60, 1800),
}

PROFILES_DIR = REPO / "profiles"


def shipped_worker_profiles(profile_dir: Path) -> list[str]:
    """The Worker profiles this repository ships, by name, as ``profile_dir`` holds them.

    The panel writes an approved custom Worker's profile into the same
    ``profiles/`` directory, so a glob of every ``*.yaml`` is not "the shipped
    ones": a shipped file is the one that opens with the ``# audience:`` marker
    (``profiles.has_builtin_marker``), the set ``tests/test_profile_scopes.py``
    holds equal to ``profiles.BUILTIN_PROFILES``. ``planner.yaml`` is not a
    Worker profile and its deadline is not set by this rule.
    """
    return sorted(path.stem for path in profile_dir.glob("*.yaml")
                  if profiles.has_builtin_marker(path) and path.name != "planner.yaml")


def _shipped(name: str) -> dict:
    return profiles.load_profile(PROFILES_DIR / f"{name}.yaml")


def test_every_shipped_worker_profile_has_its_limits_pinned_here():
    """A new shipped profile gets its limits chosen by the rule above, and written here."""
    assert shipped_worker_profiles(PROFILES_DIR) == sorted(SHIPPED_LIMITS)


def test_a_custom_profile_beside_the_shipped_ones_is_not_asked_for_limits(tmp_path):
    """A panel-written custom profile is not pinned; a new shipped file still is.

    Built in a throwaway copy of ``profiles/``: a test never writes into the
    repository's own tree.
    """
    for path in PROFILES_DIR.glob("*.yaml"):
        (tmp_path / path.name).write_bytes(path.read_bytes())
    (tmp_path / "demo-linter.yaml").write_text(
        "name: demo-linter\n"
        "stages: [implementation]\n"
        "scope: project:demo\n"
        "system_prompt: prompts/implementer.md\n"
        "allowed_tools: [read_file, list_dir, run]\n"
        "max_turns: 12\n"
        "timeout: 300\n", encoding="utf-8")
    assert shipped_worker_profiles(tmp_path) == sorted(SHIPPED_LIMITS)

    (tmp_path / "newly-shipped.yaml").write_text(
        (PROFILES_DIR / "reporter.yaml").read_text(encoding="utf-8")
        .replace("name: reporter", "name: newly-shipped"), encoding="utf-8")
    assert "newly-shipped" in shipped_worker_profiles(tmp_path)
    assert shipped_worker_profiles(tmp_path) != sorted(SHIPPED_LIMITS)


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
