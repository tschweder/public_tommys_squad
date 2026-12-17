"""The approved tool list narrows, it never grants.

``config/tool_lists.yaml`` names one entry per Stage type, and every tool in an
entry must be one that every **shipped** profile for that Stage type already
carries in ``allowed_tools``. A human-approved project-scoped custom profile
may carry fewer tools than its Stage type's entry — the tools a Task offers are
the profile's tools intersected with that entry — so the list is the
intersection over the shipped baseline and a custom profile narrows it.
A tool named in an entry that no shipped
profile carries, or that one of them does not carry, fails the build: the list
is a ceiling a Stage may use less of, never a grant of something it did not
hold.
"""

# debug: exempt — a pure test module
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

import check_model_surface  # noqa: E402  — the one SURFACES table
from agentctl import profiles  # noqa: E402  — the ``# audience:`` marker

LISTS = ROOT / "config" / "tool_lists.yaml"
PROFILES = ROOT / "profiles"
ENDPOINTS = PROFILES / "endpoints"


def _load_lists() -> dict:
    return yaml.safe_load(LISTS.read_text(encoding="utf-8"))


def _profiles_by_stage(directory: Path = PROFILES) -> dict[str, list[dict]]:
    """Every Worker profile, keyed by its ``stage:`` (endpoints are not profiles).

    ``shipped`` is the file's own ``# audience:`` marker, the set this
    repository ships and ``profiles.BUILTIN_PROFILES`` pins: the list's
    invariant is over that baseline, because a human-approved project-scoped
    profile may make the same Stage type's set narrower.
    """
    found: dict[str, list[dict]] = {}
    for path in sorted(Path(directory).glob("*.yaml")):
        if path.parent == ENDPOINTS:
            continue
        profile = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if "stage" not in profile:
            continue
        found.setdefault(profile["stage"], []).append(
            {"file": path.name, "name": profile.get("name"),
             "allowed": set(profile.get("allowed_tools") or []),
             "shipped": profiles.has_builtin_marker(path)})
    return found


def _shipped_profiles_by_stage(directory: Path = PROFILES) -> dict[str, list[dict]]:
    """The shipped profiles only — the marker's own set."""
    return {stage: [p for p in found if p["shipped"]]
            for stage, found in _profiles_by_stage(directory).items()}


def _entry_problems(by_stage: dict[str, list[dict]]) -> list[str]:
    """Every tool an entry names that one of ``by_stage``'s profiles lacks."""
    problems = []
    for stage, tools in _entries().items():
        carried = list(by_stage.get(stage, []))
        if not carried:
            continue
        shared = set.intersection(*(p["allowed"] for p in carried))
        for tool in tools or []:
            if tool not in shared:
                holders = sorted(p["file"] for p in carried if tool in p["allowed"])
                problems.append(
                    f"{stage}: names {tool!r}, which"
                    f" {'only ' + ', '.join(holders) + ' carries' if holders
                       else 'no profile for that Stage carries'}")
    return problems


def _entries() -> dict:
    return (_load_lists() or {}).get("stage_types") or {}


def test_the_list_file_exists_and_has_entries():
    assert LISTS.is_file()
    assert _entries(), "config/tool_lists.yaml names no Stage type"


def test_every_entry_names_a_stage_type_a_profile_carries():
    known = set(_profiles_by_stage())
    unknown = sorted(set(_entries()) - known)
    assert not unknown, (
        f"config/tool_lists.yaml names Stage types no profile carries: {unknown};"
        f" profiles carry {sorted(known)}")


def test_every_profile_stage_type_has_an_entry():
    missing = sorted(set(_profiles_by_stage()) - set(_entries()))
    assert not missing, f"config/tool_lists.yaml has no entry for {missing}"


def test_every_tool_in_an_entry_is_one_every_profile_of_that_stage_carries():
    """The entry is the intersection over the shipped baseline.

    A human-approved project-scoped profile may carry fewer tools than its
    Stage type's entry and narrows the Task's set; only a shipped profile
    defines the list.
    """
    problems = _entry_problems(_shipped_profiles_by_stage())
    assert not problems, "\n".join(problems)


def test_a_custom_profile_that_narrows_a_stage_does_not_break_the_list(tmp_path):
    """A human-approved custom profile narrows the list; it does not define it.

    ``c246-probe-specialist`` is the real case: a test-stage profile the human
    approved without ``run``. The entry stays the shipped baseline's
    intersection, so the custom file's narrower set is expected rather than a
    violation.
    """
    directory = tmp_path / "profiles"
    directory.mkdir()
    (directory / "testwriter.yaml").write_text(
        "# audience: runtime Worker profile — data the agent loop reads.\n"
        "name: testwriter\nstage: test\n"
        "allowed_tools: [read_file, write_file, edit_file, list_dir, run]\n",
        encoding="utf-8")
    (directory / "c246-probe-specialist.yaml").write_text(
        "name: c246-probe-specialist\nscope: project:lunch-order-app\n"
        "stage: test\nstages: [test]\n"
        "allowed_tools: [read_file, write_file, list_dir]\n",
        encoding="utf-8")

    assert not _entry_problems(_shipped_profiles_by_stage(directory))

    all_profiles = _profiles_by_stage(directory)["test"]
    assert {p["file"] for p in all_profiles} == {
        "testwriter.yaml", "c246-probe-specialist.yaml"}
    custom = next(p for p in all_profiles
                  if p["file"] == "c246-probe-specialist.yaml")
    assert custom["allowed"] < set(_entries()["test"])


def test_every_tool_in_an_entry_is_a_worker_tool():
    """The list narrows the Worker's own tools; it cannot name a board tool."""
    tools = check_model_surface.worker_tool_names()
    problems = [f"{stage}: {tool!r} is not a TOOLS name"
                for stage, names in _entries().items()
                for tool in names or [] if tool not in tools]
    assert not problems, "\n".join(problems)


#: The tools that change a file of the workspace.
WRITING_TOOLS = {"write_file", "edit_file"}


def test_every_stage_type_that_writes_a_file_can_edit_a_passage_of_one():
    """A Stage type that has ``write_file`` has ``edit_file`` beside it: a
    Worker that could only write a file whole rewrote a test file to add one
    test, and read long files through `run` to do it."""
    for stage, tools in _entries().items():
        if "write_file" in (tools or []):
            assert "edit_file" in tools, stage
    assert {"test", "implementation", "docs", "holdout"} <= {
        stage for stage, tools in _entries().items() if "edit_file" in (tools or [])}


def test_the_report_stage_has_no_writing_tool():
    assert not WRITING_TOOLS & set(_entries()["report"])


def test_every_shipped_profile_that_writes_a_file_can_edit_one():
    """The shipped profiles only: a custom profile a human approved before the
    tool existed keeps the tools it has."""
    for stage, found in _shipped_profiles_by_stage().items():
        for profile in found:
            if "write_file" in profile["allowed"]:
                assert "edit_file" in profile["allowed"], profile["file"]
