"""tests/test_settings_plan.py — the settings a plan is built under.

Two of a project's settings act when a Task is *filed*, not
when it is claimed: the Worker each Stage gets when the Task names none
(``stages.<type>.profile``) and whether a Task that does not say gets an
advisory review (``stages.review``). They are defaults in the strict sense — a
Task that pins a profile or states ``review`` is planned exactly as before.

The first block is a defect repair the settings made visible. With no default
set, a Stage's Worker was "the alphabetically first profile that can run it",
so a project that owned a specialist named ``api-expert`` got that specialist
for every test and every implementation — a Worker that runs only in a
Task that names it. A shipped profile now wins over a specialist.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from agentctl import settings, stages  # noqa: E402
from test_plan_intent import an_intent, profiles_of  # noqa: E402


def _profiles(directory: Path) -> Path:
    """The shipped names, plus one specialist scoped to ``demo`` that sorts first."""
    directory.mkdir(parents=True, exist_ok=True)
    for name, stage in (("testwriter", "test"), ("implementer-small", "implementation"),
                        ("reporter", "report"), ("reviewer", "report")):
        (directory / f"{name}.yaml").write_text(
            f"name: {name}\nstage: {stage}\n", encoding="utf-8")
    (directory / "api-expert.yaml").write_text(
        "name: api-expert\nstage: test\nstages: [test, implementation]\n"
        "scope: project:demo\n", encoding="utf-8")
    return directory


def _plan(directory, *, defaults=None, **intent):
    plan, _ = stages.plan_from_intent(an_intent(**intent), profiles_dir=directory,
                                      project="demo", defaults=defaults)
    return profiles_of(plan)


def test_a_specialist_is_not_the_default_worker_of_its_own_project(tmp_path):
    directory = _profiles(tmp_path / "profiles")
    assert _plan(directory) == {"test": ["testwriter"],
                                "implementation": ["implementer-small"],
                                "report": ["reporter"]}


def test_a_task_that_names_the_specialist_still_gets_it(tmp_path):
    directory = _profiles(tmp_path / "profiles")
    assert _plan(directory, profiles={"test": "api-expert"})["test"] == ["api-expert"]


def test_the_projects_default_worker_is_used_when_the_task_names_none(tmp_path):
    directory = _profiles(tmp_path / "profiles")
    defaults = settings.resolve({"stages.implementation.profile": "api-expert"})
    assert _plan(directory, defaults=defaults) == {
        "test": ["testwriter"], "implementation": ["api-expert"], "report": ["reporter"]}


def test_a_task_that_pins_a_worker_overrides_the_projects_default(tmp_path):
    directory = _profiles(tmp_path / "profiles")
    defaults = settings.resolve({"stages.test.profile": "api-expert"})
    assert _plan(directory, defaults=defaults,
                 profiles={"test": "testwriter"})["test"] == ["testwriter"]


def test_a_default_that_names_a_profile_the_project_cannot_run_is_refused_by_name(tmp_path):
    directory = _profiles(tmp_path / "profiles")
    defaults = settings.resolve({"stages.test.profile": "gone"})
    with pytest.raises(stages.StagesError) as refused:
        _plan(directory, defaults=defaults)
    assert "stages.test.profile" in str(refused.value) and "gone" in str(refused.value)


def test_the_projects_review_default_applies_only_when_the_task_does_not_say(tmp_path):
    directory = _profiles(tmp_path / "profiles")
    defaults = settings.resolve({"stages.review": True})
    assert _plan(directory, defaults=defaults, review=None)["report"] == [
        "reviewer", "reporter"]
    assert _plan(directory, defaults=defaults, review=False)["report"] == ["reporter"]
    assert _plan(directory, review=None)["report"] == ["reporter"]
