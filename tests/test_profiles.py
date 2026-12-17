"""tests/test_profiles.py — one name per profile.

The one property under test: for every ``profiles/*.yaml`` the file's stem
equals its declared ``name``. ``stages.validate_plan`` looks a profile up as
``<profiles_dir>/<name>.yaml``; ``profiles.select_by_name`` looks it up by
the ``name`` inside the file. Only when the two agree does a plan the
validator accepts name a profile the Worker loader can find.

The other direction of the same fact is proved too: the registry
projection has one record per profile file, and the profiles it calls
``active`` are exactly the ones ``stages.profile_names`` offers a plan.

A profile and its prompt are a pair: the profile records the
sha256 of the prompt bytes it was written against (the one additive key,
``prompt_base_sha256``), and ``briefing.default_changed`` says what moved —
``{prompt, base, current}``, ``{prompt, removed}``, or nothing when they agree.
A profile with no recorded base is reported as "no baseline recorded" and is
never reported as changed.
"""

import hashlib
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import briefing, profiles, stages, worker_registry  # noqa: E402

# profiles/planner.yaml is not a Worker profile: it names no Stage and is
# validated by profiles.validate_planner, never profiles.validate or
# select_by_name's Worker-profile lookup.
PROFILE_FILES = sorted(path for path in (REPO / "profiles").glob("*.yaml")
                       if path.name != "planner.yaml")


def test_there_are_profiles():
    assert PROFILE_FILES


@pytest.mark.parametrize("path", PROFILE_FILES, ids=lambda p: p.name)
def test_file_stem_is_the_declared_name(path):
    assert path.stem == profiles.load_profile(path)["name"]


@pytest.mark.parametrize("path", PROFILE_FILES, ids=lambda p: p.name)
def test_select_by_name_finds_it_by_its_declared_name(path):
    name = profiles.load_profile(path)["name"]
    assert Path(profiles.select_by_name(name, REPO / "profiles")["path"]) == path


def test_validate_plan_accepts_every_profile_by_its_declared_name(monkeypatch):
    """A plan may name every profile that exists — each on its own project.

    ``validate_plan`` refuses a project-scoped profile on a plan that names no
    project or another project, so one plan cannot name the
    human-approved project-scoped profiles beside the built-ins: each profile
    is validated in its own plan, with ``project=<its scope slug>`` for a
    scoped one and no project for a built-in. The docs Stage
    and the single-Reporter rule are unchanged.
    """
    monkeypatch.chdir(REPO)  # profiles_dir="profiles" is relative, as in board_mcp
    # A docs profile names no code Task's Stage: `validate_plan` builds a plan of
    # test, implementation and report only, so its own Stage is collected
    # and left out of the plan.
    # …and so are the holdout Worker's and the Model Worker's, which run
    # outside every plan.
    by_stage = {"test": [], "implementation": [], "report": [], "docs": [],
                "holdout": [], "architecture": []}
    by_name = {}
    for path in PROFILE_FILES:
        prof = profiles.load_profile(path)
        by_stage[prof["stage"]].append(prof["name"])
        by_name[prof["name"]] = prof
    assert all(by_stage[stage] for stage in ("test", "implementation", "report")), by_stage
    # The report Stage ends with exactly one Reporter, with at most one
    # reviewer before it, so each report profile is validated as a
    # plan's own Reporter rather than all of them in one Stage.
    reporters = [name for name in by_stage["report"]
                 if name not in stages.BEFORE_REPORTER]
    assert reporters, by_stage

    acceptance = "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests"

    def plan_naming(name, stage_type):
        """A three-Stage plan with ``name`` in its own Stage and built-ins elsewhere."""
        fallback = {"test": "testwriter", "implementation": "implementer-small"}
        return [
            {"type": "test", "workers": [
                {"profile": name if stage_type == "test" else fallback["test"],
                 "paths": ["tests/test_0.py"]}]},
            {"type": "implementation", "workers": [
                {"profile": name if stage_type == "implementation"
                 else fallback["implementation"], "paths": ["src/m0.py"]}]},
            {"type": "report", "workers": [
                {"profile": name if stage_type == "report" else reporters[0],
                 "paths": []}]},
        ]

    def project_of(name):
        """The project slug a scoped profile belongs to, or None for a built-in."""
        scope = by_name[name].get("scope")
        return scope[len(profiles.SCOPE_PREFIX):] if scope else None

    for stage_type in ("test", "implementation"):
        for name in by_stage[stage_type]:
            stages.validate_plan(plan_naming(name, stage_type), acceptance,
                                 profiles_dir="profiles", project=project_of(name))

    for name in reporters:
        stages.validate_plan(plan_naming(name, "report"), acceptance,
                             profiles_dir="profiles", project=project_of(name))

    if stages.REVIEWER_PROFILE in by_stage["report"]:
        # …and the reviewer is accepted where the plan lets it stand: before the one
        # Reporter, in the report Stage the plan already has.
        plan = plan_naming(reporters[0], "report")
        plan[2] = {"type": "report", "workers": [
            {"profile": stages.REVIEWER_PROFILE, "paths": []},
            {"profile": reporters[0], "paths": []}]}
        stages.validate_plan(plan, acceptance, profiles_dir="profiles")


# ---------------------------------------------------------------------------
# The registry projection and the loader answer the same names


def test_the_registry_has_one_record_for_every_profile_file():
    records = worker_registry.registry(REPO, conn=None)

    assert sorted(record["name"] for record in records) == sorted(
        path.stem for path in PROFILE_FILES)


def test_the_profiles_a_plan_may_name_are_exactly_the_active_records():
    """Both directions, per project, for the tree the Planner actually reads.

    ``stages.profile_names`` refuses a project-scoped profile when the probe
    names no project, so an unscoped call cannot compare the whole
    registry with what a plan may name. Each probe asks the registry its own
    question: with no project the active built-ins, and for every distinct
    scope in the records the active built-ins plus that project's profiles.

    ``docwriter`` is the one profile outside ``profile_names``: a docs Task's
    Stages are built by its own function and no Task plan names one, so
    it is a Worker profile the plan cannot offer and not a disagreement. The
    same holds for ``holdout`` and ``modelwriter``, which the Scheduler runs
    outside every plan.
    """
    records = {record["name"]: record
               for record in worker_registry.registry(REPO, conn=None)}
    active = {name for name, record in records.items()
              if record["status"] == "active"}

    def offered_for(project):
        return set().union(*stages.profile_names(
            REPO / "profiles", project=project).values())

    expected_default = {name for name in active
                        if records[name]["scope"] is None} - {"docwriter", "holdout", "modelwriter"}
    assert offered_for(None) == expected_default   # nothing hidden, nothing invented

    probes = [(None, expected_default)]
    for scope in sorted({record["scope"] for record in records.values()
                         if record["scope"]}):
        slug = scope[len(profiles.SCOPE_PREFIX):]
        expected = {name for name in active
                    if records[name]["scope"] in (None, scope)} - {"docwriter", "holdout", "modelwriter"}
        probes.append((slug, expected))
    for project, expected in probes:
        assert offered_for(project) == expected, project

    # …and the other way: every active profile is offered exactly where its
    # scope allows it, and never on another project's plan.
    for name in active - {"docwriter", "holdout", "modelwriter"}:
        for project, _ in probes:
            allowed = records[name]["scope"] in (
                None, f"{profiles.SCOPE_PREFIX}{project}" if project else None)
            assert (name in offered_for(project)) == allowed, (name, project)


# ---------------------------------------------------------------------------
# The prompt base hash, and the report that says what moved
#
# A profile and its prompt are one decision: the profile records the sha256 of
# the prompt bytes it was written against, and the report here is the only
# statement that a prompt file no longer holds them. The base grants nothing —
# it changes no tool, path, limit or gate — and the panel is the only writer.

#: The prompt bytes the profiles in this section are written against.
PROMPT_BYTES = b"You are the implementer.\n"


def _digest(data: bytes) -> str:
    """The sha256 of exactly these bytes, as a profile records it."""
    return hashlib.sha256(bytes(data)).hexdigest()


def _base_body(**over) -> dict:
    """A profile's fields as the validator reads a *body*, with a base if asked."""
    data = {
        "name": "implementer",
        "stage": "implementation",
        "scope": "project:acme",       # A custom profile names its project
        "system_prompt": "prompts/implementer.md",
        "allowed_tools": ["read_file"],
        "max_turns": 10,
        "timeout": 60,
    }
    data.update(over)
    return data


def _tree(tmp_path, *, prompt: bytes = PROMPT_BYTES) -> Path:
    """A throwaway ``prompts/`` and ``profiles/`` with one prompt file."""
    (tmp_path / "prompts").mkdir()
    (tmp_path / "profiles").mkdir()
    (tmp_path / "prompts" / "implementer.md").write_bytes(prompt)
    return tmp_path


def _written_profile(tree: Path, **over) -> Path:
    """A full profile file on disk, carrying ``prompt_base_sha256`` when asked."""
    data = _base_body(**over)
    lines = [f"{key}: {value!r}" for key, value in data.items()]
    path = tree / "profiles" / f"{data['name']}.yaml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# --- 1. the one additive key -------------------------------------------------


def test_a_profile_may_record_the_sha256_of_the_prompt_it_was_written_against(
        tmp_path):
    tree = _tree(tmp_path)
    base = _digest(PROMPT_BYTES)

    validated = profiles.validate(_base_body(prompt_base_sha256=base), root=tree)
    assert validated["prompt_base_sha256"] == base
    # The six fields plus the scope and the prompt's base — a fresh dict, and
    # nothing else.
    assert set(validated) == set(profiles.REQUIRED) | {"scope",
                                                       "prompt_base_sha256"}

    # …and the loader reads the key back from a file, so a plan's profile and
    # the report see the same record.
    path = _written_profile(tree, prompt_base_sha256=base)
    assert profiles.load_profile(path, root=tree)["prompt_base_sha256"] == base


@pytest.mark.parametrize("value", [
    "abc",                 # too short
    "0" * 63,              # one character short
    "0" * 65,              # one character long
    "g" * 64,              # 64 characters, but not hex
    "0" * 64 + " ",        # padded
    " " + "0" * 64,
    7,                     # a number is not a hash
    ["0" * 64],
])
def test_a_malformed_prompt_base_is_refused_by_its_own_name(tmp_path, value):
    tree = _tree(tmp_path)

    with pytest.raises(profiles.ProfileError) as error:
        profiles.validate(_base_body(prompt_base_sha256=value), root=tree)

    assert "prompt_base_sha256" in str(error.value), str(error.value)


def test_a_prompt_base_is_hex_whatever_its_letter_case(tmp_path):
    """A sha256 is 64 hex characters; the digest's letter case is not a fact."""
    tree = _tree(tmp_path)
    upper = _digest(PROMPT_BYTES).upper()

    validated = profiles.validate(_base_body(prompt_base_sha256=upper), root=tree)

    assert validated["prompt_base_sha256"] == upper
    # …and the same bytes still agree with it (the report compares the value,
    # not the spelling).
    report = briefing.default_changed(
        dict(_base_body(prompt_base_sha256=upper), system_prompt=str(
            tree / "prompts" / "implementer.md")))
    assert report == {}, report


def test_a_built_in_profile_without_the_key_validates_exactly_as_before():
    """The shipped profiles carry no base, and their dict is what it was.

    No key is invented for a profile that does not record one, so every reader
    that says "a profile is its six fields" keeps meaning it.
    """
    path = REPO / "profiles" / "testwriter.yaml"
    profile = profiles.load_profile(path)

    assert set(profile) == set(profiles.REQUIRED) | {"path"}
    assert "prompt_base_sha256" not in profile
    fields = {key: profile[key] for key in profiles.REQUIRED}

    assert profiles.validate(fields, root=REPO) == fields


# --- 2. the report: what moved, and what moved nowhere ------------------------


def test_the_report_names_the_base_and_the_current_hash_when_the_prompt_moved(
        tmp_path):
    prompt = tmp_path / "prompt.md"
    prompt.write_bytes(b"the text as it is now\n")
    base = _digest(b"the text the profile was written against\n")

    report = briefing.default_changed(_base_body(
        system_prompt=str(prompt), prompt_base_sha256=base))

    assert report == {"prompt": str(prompt), "base": base,
                      "current": _digest(b"the text as it is now\n")}


def test_the_report_names_a_prompt_file_that_is_gone(tmp_path):
    missing = tmp_path / "gone.md"

    report = briefing.default_changed(_base_body(
        system_prompt=str(missing), prompt_base_sha256=_digest(PROMPT_BYTES)))

    assert set(report) == {"prompt", "removed"}, report
    assert report["prompt"] == str(missing)
    assert report["removed"] is True


def test_the_report_is_empty_when_the_prompt_still_holds_its_base(tmp_path):
    prompt = tmp_path / "prompt.md"
    prompt.write_bytes(PROMPT_BYTES)

    assert briefing.default_changed(_base_body(
        system_prompt=str(prompt),
        prompt_base_sha256=_digest(PROMPT_BYTES))) == {}


def test_a_profile_with_no_recorded_base_is_never_reported_as_changed(tmp_path):
    """The state is named, and it is never a change: there is nothing to move from."""
    prompt = tmp_path / "prompt.md"
    prompt.write_bytes(b"whatever bytes these are\n")

    report = briefing.default_changed(_base_body(system_prompt=str(prompt)))

    assert report == {"prompt": str(prompt), "baseline": "no baseline recorded"}
    assert "base" not in report and "current" not in report and "removed" not in report


def test_a_gone_prompt_with_no_recorded_base_is_still_no_baseline(tmp_path):
    """A missing file with nothing recorded is not "removed": nothing was recorded."""
    missing = tmp_path / "gone.md"

    report = briefing.default_changed(_base_body(system_prompt=str(missing)))

    assert report == {"prompt": str(missing), "baseline": "no baseline recorded"}
    assert "removed" not in report


def test_the_report_hashes_the_prompt_file_s_bytes_not_its_decoded_text(tmp_path):
    """The pin is the bytes the loader resolves (``prompt_sha256``)."""
    prompt = tmp_path / "prompt.md"
    prompt.write_bytes(b"line\r\n\xc3\xa9\x00tail")

    assert briefing.default_changed(_base_body(
        system_prompt=str(prompt),
        prompt_base_sha256=_digest(b"line\r\n\xc3\xa9\x00tail"))) == {}
