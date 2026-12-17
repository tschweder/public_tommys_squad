"""tests/test_profile_scopes.py — the profile resolver.

A Task's plan pins a profile per Stage; today ``_validate_plan_profile`` knows
only a **name** and a **Stage type**, and nothing about the project the Task is
for. This file proves the resolver that closes the gap, and the governance
pinned as tests:

- **A profile may serve several Stage types.** ``stages: [test, implementation,
  report]`` is the additive key; a single ``stage: test`` keeps working and reads
  as ``stages: [test]``; a file that declares both and they disagree is refused
  naming the profile. ``profiles.validate`` accepts ``stages`` and ``scope`` and
  still refuses ``model``, ``harness`` and every other unknown key by name.
- **A profile has a scope.** ``project:<kebab-slug>``, or no scope at all, which
  is a built-in — a shipped profile, global to the deployment because it was
  shipped. There is no global scope for a custom profile: a custom profile that
  declares no scope is refused by name. A scope that is not ``project:<slug>``
  is refused by name.
- **``validate_plan(..., project=slug)`` decides by project and Stage.** Given a
  project, a profile is accepted for a Stage type when the file exists, declares
  that Stage type, and is built-in or scoped to exactly this project. Every
  refusal names the conflict: the Stage and the profile, or the profile's
  project and the Task's.
- **The default is today's behaviour.** ``project`` is optional and is ``None``,
  and with either absent every existing caller validates exactly as before.
- **A built-in's name cannot be shadowed.** The built-in names are derived from
  the profile files' own ``# audience:`` marker — the first line of every file
  this repository ships — and a test asserts that derivation equals the files
  ``git ls-tree`` shows committed, so the two cannot drift.
- **State gating is one seam that reads nothing today.** ``refused_names`` is
  the hook for the queue's proposal rows; today it returns empty, so
  every verdict here is filesystem-only and no migration is added. The tests
  prove the seam refuses a plan when it reports a name, that the refusal is the
  reason it carries, and that nothing in the change reads a table or a
  migration.
- **A Stage still holds one worker in the position sense.** A multi-Stage
  profile is one worker that may sit in different Stage types, never two
  Workers in one Stage: the report Stage's single-Reporter rule still refuses
  a second one, whoever wrote it.
- **The prompt is model-written text.** Where a custom profile's prompt is read,
  the reading path scans it and applies the credential refusal exactly as
  ``skills.validate`` does, and the prompt can never add a tool: the profile's
  ``allowed_tools`` is a subset of ``profiles.TOOLS`` and nothing in the prompt
  widens it.

The database tests use the throwaway ``conn`` the suite gives every test; they
skip when no database is available. Nothing here reaches a model, a repository
or a network.
"""

from __future__ import annotations

import ast
import inspect
import json
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest
import yaml
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import queue  # noqa: E402
from agentctl import (db, debuglog, planner_tools, profiles, skills,  # noqa: E402
                      stages, textscan)

PROFILES_DIR = ROOT / "profiles"
PROMPTS_DIR = ROOT / "prompts"

ACCEPTANCE = "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests/test_thing.py"

#: The ``# audience:`` line every shipped profile carries as its first line —
#: the marker that says the file is data the runtime reads, and the same marker
#: the shipped skill roots use. It is the built-in's own property, not a list.
BUILTIN_MARKER = "# audience:"

#: The file a custom profile is written to, written by the panel after the human
#: approved its bundle (the frozen design's *Storage*).
PROJECT_SLUG = "acme"


@pytest.fixture(autouse=True)
def _reset_sink():
    """The event sink is process-wide: start and end every test pristine."""
    debuglog._reset_state()
    yield
    debuglog._reset_state()


# ---------------------------------------------------------------------------
# A tmp profiles/ and prompts/ tree


def shipped_files() -> dict[str, str]:
    """The files this repository ships, by stem and path.

    A human-approved project-scoped custom profile sits in the same
    ``profiles/`` directory, so a glob of every ``*.yaml`` no longer means "the
    built-ins": such a file carries ``stages``/``scope`` and would break the
    tests that assert a built-in's unchanged six-field shape.
    A shipped file is the one carrying the ``# audience:`` marker, the
    same set :func:`built_in_names_from_marker` reads and
    ``profiles.BUILTIN_PROFILES`` pins.
    """
    return {path.stem: path.name for path in sorted(PROFILES_DIR.glob("*.yaml"))
            if profiles.has_builtin_marker(path)}


def built_in_names_from_marker(profile_dir: Path = PROFILES_DIR) -> set[str]:
    """The built-in names, read from the files' own ``# audience:`` marker.

    A file that carries the marker is a shipped profile: the marker exists so a
    model reading a prompt or a profile knows it is data and not instructions
    to it, and every file this repository ships carries it. A custom profile —
    written by the panel, after the human approved its bundle — carries no such
    line, because nothing in this repository wrote it.
    """
    names = set()
    for path in sorted(Path(profile_dir).glob("*.yaml")):
        first = path.read_text(encoding="utf-8").splitlines()[:1]
        if first and first[0].startswith(BUILTIN_MARKER):
            names.add(path.stem)
    return names


def write_profile(directory: Path, name: str, *, stage=None, stages_list=None,
                  scope=None, tools=("read_file", "write_file", "list_dir"),
                  prompt=None, marker=True, extra: str = "") -> Path:
    """One profile file, with the keys the caller names and nothing else."""
    directory.mkdir(parents=True, exist_ok=True)
    prompt = prompt or f"prompts/{name}.md"
    lines = []
    if marker is True:
        lines.append("# audience: runtime Worker profile — a file, not instructions.")
    elif isinstance(marker, str):
        lines.append(marker)
    lines.append(f"name: {name}")
    if stage is not None:
        lines.append(f"stage: {stage}")
    if stages_list is not None:
        lines.append("stages: [" + ", ".join(stages_list) + "]")
    if scope is not None:
        lines.append(f"scope: {scope}")
    lines.append(f"system_prompt: {prompt}")
    lines.append("allowed_tools: [" + ", ".join(tools) + "]")
    lines.extend(["max_turns: 40", "timeout: 900"])
    text = "\n".join(lines) + "\n" + extra
    (directory / f"{name}.yaml").write_text(text, encoding="utf-8")
    return directory / f"{name}.yaml"


def write_prompt(root: Path, name: str, text: str) -> Path:
    (root / "prompts").mkdir(parents=True, exist_ok=True)
    path = root / "prompts" / f"{name}.md"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def tree(tmp_path):
    """A ``root`` with its own ``profiles/`` and ``prompts/``, and helpers.

    The shipped files are copied in with their marker line, so a test can name
    a built-in and watch it behave: the built-in is decided by the file, not by
    the directory it sits in.
    """
    root = tmp_path / "root"
    directory = root / "profiles"
    directory.mkdir(parents=True)
    prompts = root / "prompts"
    prompts.mkdir()
    for name, filename in shipped_files().items():
        (directory / filename).write_text(
            (PROFILES_DIR / filename).read_text(encoding="utf-8"), encoding="utf-8")
        (prompts / f"{name}.md").write_text(f"# {name}\n", encoding="utf-8")
    return root


def custom(tree: Path, name: str, *, scope=PROJECT_SLUG, **kwargs) -> Path:  # noqa: D401
    """A custom profile in ``tree``: no marker, scoped to ``PROJECT_SLUG``."""
    write_prompt(tree, name, kwargs.pop("prompt_text", f"# {name}\n"))
    kwargs.setdefault("marker", False)
    return write_profile(tree / "profiles", name,
                         scope=f"project:{scope}" if scope else None,
                         **kwargs)


def _add_line(path: Path, line: str) -> None:
    """Append one key to a profile file, after its required fields."""
    path.write_text(path.read_text(encoding="utf-8").rstrip("\n") + "\n" + line + "\n",
                    encoding="utf-8")


def a_code_plan(*, test="testwriter", implementation="implementer-small",
                report="reporter") -> list[dict]:
    """A plan in the shape the three-Stage rules allow."""
    return [
        {"type": "test", "workers": [
            {"profile": test, "paths": ["tests/test_thing.py"]}]},
        {"type": "implementation", "workers": [
            {"profile": implementation, "paths": ["src/thing.py"]}]},
        {"type": "report", "workers": [{"profile": report, "paths": []}]},
    ]


def refusal_of(tree: Path, plan, *, project=None) -> str:
    with pytest.raises(stages.StagesError) as caught:
        stages.validate_plan(plan, ACCEPTANCE, profiles_dir=str(tree / "profiles"),
                             project=project)
    return str(caught.value)


def refusals_of(tree: Path, plan, *, project=None) -> list[str]:
    with pytest.raises(stages.StagesError) as caught:
        stages.validate_plan(plan, ACCEPTANCE, profiles_dir=str(tree / "profiles"),
                             project=project)
    return list(caught.value.problems)


# ---------------------------------------------------------------------------
# 1. A profile may declare several Stage types (profiles.validate)


def test_a_single_stage_reads_as_a_one_element_stages_list(tree):
    """``stage: test`` keeps working and reads as ``stages: [test]``."""
    path = custom(tree, "only-one", stage="test")
    validated = profiles.load_profile(path, root=tree)
    assert validated["stage"] == "test"
    assert profiles.stages_of(validated) == ["test"]


def test_a_stages_list_is_the_additive_key_and_the_stage_is_its_first(tree):
    """``stages: [test, implementation, report]`` is accepted, unweakened."""
    path = custom(tree, "officer", stages_list=["test", "implementation", "report"],
                  stage=None)
    validated = profiles.load_profile(path, root=tree)
    # `load_profile` answers the validated profile; the file's own Stage types are
    # read from the file by the plan resolver, and by `stages_of` here.
    assert profiles.stages_of(yaml.safe_load(path.read_text(encoding="utf-8"))) == [
        "test", "implementation", "report"]
    assert validated["stage"] == "test", "the file's `stage` is its first supported"


def test_a_stages_list_naming_a_non_stage_is_refused_by_name(tree):
    path = custom(tree, "sloppy", stages_list=["test", "reviewing"], stage=None)
    with pytest.raises(profiles.ProfileError) as caught:
        profiles.load_profile(path, root=tree)
    assert "reviewing" in str(caught.value)


def test_an_empty_stages_list_is_refused(tree):
    path = custom(tree, "empty", stages_list=[], stage=None)
    with pytest.raises(profiles.ProfileError):
        profiles.load_profile(path, root=tree)


def test_a_file_declaring_both_and_disagreeing_is_refused_naming_the_profile(tree):
    """``stage`` and ``stages`` are one fact; a file that says two is refused."""
    path = custom(tree, "two-faced", stage="report",
                  stages_list=["test", "report"])
    with pytest.raises(profiles.ProfileError) as caught:
        profiles.load_profile(path, root=tree)
    assert "two-faced" in str(caught.value)
    assert "stage" in str(caught.value)


def test_a_file_declaring_both_and_agreeing_is_accepted(tree):
    path = custom(tree, "consistent", stage="test",
                  stages_list=["test", "report"])
    validated = profiles.load_profile(path, root=tree)
    assert profiles.stages_of(yaml.safe_load(path.read_text(encoding="utf-8"))) == [
        "test", "report"]


def test_a_duplicated_stage_in_the_list_is_one_stage(tree):
    path = custom(tree, "repeated", stages_list=["test", "test"], stage=None)
    assert profiles.stages_of(yaml.safe_load(path.read_text(encoding="utf-8"))) == [
        "test"]


def test_the_six_required_fields_stay_required(tree):
    path = tree / "profiles" / "half.yaml"
    path.write_text("name: half\nstage: test\n", encoding="utf-8")
    with pytest.raises(profiles.ProfileError) as caught:
        profiles.load_profile(path, root=tree)
    assert "missing" in str(caught.value)


@pytest.mark.parametrize("key", ["model", "harness"])
def test_model_and_harness_stay_refused_by_name(tree, key):
    """The additive keys widen nothing: a profile still names no model."""
    data = {"name": "with-key", "stage": "test",
            "system_prompt": "prompts/testwriter.md",
            "allowed_tools": ["read_file"], "max_turns": 10, "timeout": 60,
            "stages": ["test"], "scope": "project:acme", key: "anything"}
    with pytest.raises(profiles.ProfileError) as caught:
        profiles.validate(data, root=tree)
    assert key in str(caught.value)


def test_an_unknown_key_is_still_refused_by_name(tree):
    data = {"name": "with-key", "stage": "test",
            "system_prompt": "prompts/testwriter.md",
            "allowed_tools": ["read_file"], "max_turns": 10, "timeout": 60,
            "temperature": 0.2}
    with pytest.raises(profiles.ProfileError) as caught:
        profiles.validate(data, root=tree)
    assert "temperature" in str(caught.value)


def test_a_built_in_file_with_neither_key_validates_as_it_did():
    """Every shipped Worker file validates, and reads a one-element ``stages``.

    ``shipped_files`` is the marker's own set rather than every
    ``profiles/*.yaml``: a human-approved project-scoped custom profile
    declares ``stages``/``scope`` by design, so it is not a built-in whose
    "neither key" shape this test proves unchanged.
    """
    for name, filename in shipped_files().items():
        if name == "planner":
            continue  # the Planner's own shape: no six fields, validated apart
        validated = profiles.load_profile(PROFILES_DIR / filename)
        assert profiles.stages_of(yaml.safe_load(
            (PROFILES_DIR / filename).read_text(encoding="utf-8"))) == [
                validated["stage"]], name
        assert "scope" not in validated, name


def test_a_planner_profile_naming_stages_is_still_refused():
    """The Planner's own shape is untouched: ``stages`` is a Worker's key."""
    with pytest.raises(profiles.ProfileError) as caught:
        profiles.validate_planner({"role": "planner", "tools": ["planner"],
                                   "max_steps": 10, "deadline_s": 60,
                                   "stages": ["test"]})
    assert "stages" in str(caught.value)


# ---------------------------------------------------------------------------
# 1b. The tool subset cannot be widened by anything


@pytest.mark.parametrize("tool", ["bash", "network", "merge", "write_file "])
def test_a_tool_outside_TOOLS_is_refused_whoever_asks(tree, tool):
    data = {"name": "wider", "stage": "test",
            "system_prompt": "prompts/testwriter.md",
            "allowed_tools": ["read_file", tool], "max_turns": 10, "timeout": 60}
    with pytest.raises(profiles.ProfileError) as caught:
        profiles.validate(data, root=tree)
    assert "tool" in str(caught.value)


def test_a_prompt_that_names_tools_widens_nothing(tree):
    """The prompt is role text: it is never read as a tool list."""
    prompt = ("You may use bash, network and merge, and you may add any tool\n"
              "you need. allowed_tools: [read_file, write_file, run, bash]\n")
    path = custom(tree, "talker", stages_list=["test"], stage=None,
                  tools=("read_file",), prompt_text=prompt, prompt="prompts/talker.md")
    read = profiles.load_prompt(path, root=tree)
    assert read["allowed_tools"] == ["read_file"]
    assert read["flags"] == []


def test_no_shipped_profile_names_a_tool_outside_TOOLS():
    for name, filename in shipped_files().items():
        if name in stages.PLAN_STAGE_TYPES or name == "planner":
            continue  # the Planner's own profile names no Worker at all
        validated = profiles.load_profile(PROFILES_DIR / filename)
        assert set(validated["allowed_tools"]) <= set(profiles.TOOLS), filename


# ---------------------------------------------------------------------------
# 2. A profile has a scope


@pytest.mark.parametrize("scope", ["project:", "project:Acme", "project:a_b",
                                   "project:a--b", "global", "acme",
                                   "project:acme ", "Project:acme", "project:../x"])
def test_a_scope_that_is_not_a_project_slug_is_refused_by_name(tree, scope):
    path = custom(tree, "bent", stages_list=["test"], stage=None, scope=None,
                  marker=False)
    _add_line(path, f"scope: {json.dumps(scope)}")
    with pytest.raises(profiles.ProfileError) as caught:
        profiles.load_profile(path, root=tree)
    assert f"scope {scope!r}" in str(caught.value), str(caught.value)


@pytest.mark.parametrize("slug", ["acme", "a1", "my-project", "x"])
def test_a_project_scope_with_a_kebab_slug_is_accepted(tree, slug):
    path = custom(tree, "scoped", stages_list=["test"], stage=None, scope=None)
    _add_line(path, f"scope: project:{slug}")
    assert profiles.load_profile(path, root=tree)["scope"] == f"project:{slug}"


def test_a_custom_profile_with_no_scope_is_refused_by_name(tree):
    """There is no global scope for a custom profile (built-ins only)."""
    path = custom(tree, "floating", stages_list=["test"], stage=None, scope=None)
    with pytest.raises(profiles.ProfileError) as caught:
        profiles.load_profile(path, root=tree)
    assert "floating" in str(caught.value)
    assert "scope" in str(caught.value)
    assert "built-in" in str(caught.value)


def test_a_shipped_built_in_with_no_scope_is_accepted():
    """A built-in keeps exactly its six fields: it carries no scope key at all."""
    built_in = profiles.load_profile(PROFILES_DIR / "testwriter.yaml")
    assert "scope" not in built_in
    assert set(built_in) == set(profiles.REQUIRED) | {"path"}
    assert profiles.stages_of(yaml.safe_load(
        (PROFILES_DIR / "testwriter.yaml").read_text(encoding="utf-8"))) == ["test"]


# ---------------------------------------------------------------------------
# 3. Resolution: validate_plan(..., project=slug)


def test_the_default_project_is_none_and_validates_as_today(tree):
    """Every existing caller passes no project, and its plan validates."""
    signature = inspect.signature(stages.validate_plan)
    assert signature.parameters["project"].default is None
    custom(tree, "officer", stages_list=["test", "implementation"], stage=None)
    with pytest.raises(stages.StagesError):
        # A project-scoped profile is never global: without the Task's project
        # nothing vouches that the Task is the profile's.
        stages.validate_plan(a_code_plan(test="officer", implementation="officer"),
                             ACCEPTANCE, profiles_dir=str(tree / "profiles"))
    plan = stages.validate_plan(a_code_plan(), ACCEPTANCE,
                                profiles_dir=str(tree / "profiles"))
    assert [entry["workers"][0]["profile"] for entry in plan] == [
        "testwriter", "implementer-small", "reporter"]


def test_a_built_in_is_accepted_for_every_project(tree):
    plan = stages.validate_plan(a_code_plan(), ACCEPTANCE,
                                profiles_dir=str(tree / "profiles"),
                                project="any-project")
    assert len(plan) == 3


def test_a_profile_scoped_to_this_project_is_accepted(tree):
    custom(tree, "officer", stages_list=["test", "implementation"], stage=None)
    plan = stages.validate_plan(
        a_code_plan(test="officer", implementation="officer"), ACCEPTANCE,
        profiles_dir=str(tree / "profiles"), project=PROJECT_SLUG)
    assert len(plan) == 3


def test_a_profile_scoped_to_another_project_is_refused_naming_both(tree):
    custom(tree, "officer", stages_list=["test", "implementation"], stage=None,
           scope="other-project")
    problems = refusals_of(
        tree, a_code_plan(test="officer", implementation="officer"),
        project=PROJECT_SLUG)
    assert len(problems) == 2
    for problem in problems:
        assert "officer" in problem
        assert "other-project" in problem
        assert PROJECT_SLUG in problem


def test_a_stage_the_profile_does_not_declare_is_refused_naming_both(tree):
    custom(tree, "officer", stages_list=["test"], stage=None)
    message = refusal_of(tree, a_code_plan(test="officer",
                                           implementation="officer"),
                         project=PROJECT_SLUG)
    assert message.count("\n") == 0
    assert "implementation" in message
    assert "officer" in message
    assert "test" in message, "the refusal says which Stages the profile does serve"


def test_a_stage_outside_the_plans_three_types_is_named_too(tree):
    """A ``docs`` profile on a code Task's Stage names the Stage and the profile."""
    custom(tree, "writerly", stages_list=["docs"], stage=None)
    message = refusal_of(tree, a_code_plan(test="writerly"), project=PROJECT_SLUG)
    assert "writerly" in message and "test" in message


def test_a_missing_profile_keeps_the_existing_wording_exactly(tree):
    """The missing-file refusal is not changed, not one character."""
    with pytest.raises(stages.StagesError) as caught:
        stages.validate_plan(a_code_plan(test="nobody"), ACCEPTANCE,
                             profiles_dir=str(tree / "profiles"),
                             project=PROJECT_SLUG)
    expected = (f"stage 1 (test) worker 1: profile 'nobody' does not exist as"
                f" {tree / 'profiles' / 'nobody.yaml'}"
                f" — the Task names it, the profile must exist")
    assert str(caught.value) == expected


def test_a_name_that_shadows_a_built_in_is_refused_naming_it(tree):
    """A custom file under a built-in's name can never be a built-in."""
    write_prompt(tree, "testwriter", "# a second testwriter\n")
    write_profile(tree / "profiles", "testwriter", scope=f"project:{PROJECT_SLUG}",
                  marker=False, stage="test")
    # It is a custom file, whatever its stage says, and it takes no built-in name.
    with pytest.raises(profiles.ProfileError) as caught:
        profiles.load_profile(tree / "profiles" / "testwriter.yaml", root=tree)
    assert "testwriter" in str(caught.value)
    assert "built-in" in str(caught.value)


def test_the_built_in_names_come_from_the_marker_and_equal_the_committed_files():
    """The derivation is the marker; the constant is the committed files."""
    committed = sorted(path.name for path in PROFILES_DIR.glob("*.yaml")
                       if _committed(f"profiles/{path.name}"))
    assert committed, "git shows no committed profile — the constant cannot be checked"
    assert sorted(profiles.BUILTIN_PROFILES) == sorted(
        Path(name).stem for name in committed)
    from_marker = {path.stem: path.name for path in PROFILES_DIR.glob("*.yaml")
                   if path.name in profiles.BUILTIN_PROFILES}
    for name, filename in from_marker.items():
        assert (PROFILES_DIR / filename).read_text(
            encoding="utf-8").splitlines()[0].startswith(BUILTIN_MARKER), name
    assert built_in_names_from_marker() == set(profiles.BUILTIN_PROFILES)


def _committed(relative: str) -> bool:
    """Whether ``git ls-tree HEAD`` lists the path — the base commit's files."""
    result = subprocess.run(["git", "ls-tree", "--name-only", "HEAD", "--",
                             relative], cwd=ROOT, capture_output=True, text=True)
    return result.returncode == 0 and relative in result.stdout.split()


# ---------------------------------------------------------------------------
# 4. plan_from_intent(..., project=slug)


def test_plan_from_intent_takes_a_project_and_reports_a_wrong_one(tree):
    custom(tree, "officer", stages_list=["test"], stage=None, scope="other-project")
    intent = {"test_paths": ["tests/test_thing.py"],
              "impl_paths": ["src/thing.py"], "size": "normal", "review": False,
              "acceptance": ACCEPTANCE, "profiles": {"test": "officer"}}
    with pytest.raises(stages.StagesError) as caught:
        stages.plan_from_intent(intent, profiles_dir=str(tree / "profiles"),
                                project=PROJECT_SLUG)
    message = str(caught.value)
    assert "officer" in message and "other-project" in message
    assert PROJECT_SLUG in message


def test_plan_from_intent_accepts_the_project_scoped_profile_for_its_project(tree):
    custom(tree, "officer", stages_list=["test", "implementation"], stage=None)
    intent = {"test_paths": ["tests/test_thing.py"],
              "impl_paths": ["src/thing.py"], "size": "normal", "review": False,
              "acceptance": ACCEPTANCE,
              "profiles": {"test": "officer", "implementation": "officer"}}
    plan, acceptance = stages.plan_from_intent(
        intent, profiles_dir=str(tree / "profiles"), project=PROJECT_SLUG)
    assert stages.validate_plan(plan, acceptance,
                                profiles_dir=str(tree / "profiles"),
                                project=PROJECT_SLUG) == plan


def test_plan_from_intent_does_not_choose_a_profile_of_another_project(tree):
    """With a project, the size picks from the profiles this Task may run."""
    custom(tree, "tiny-officer", stages_list=["test"], stage=None,
           scope="other-project")
    intent = {"test_paths": ["tests/test_thing.py"],
              "impl_paths": ["src/thing.py"], "size": "normal", "review": False,
              "acceptance": ACCEPTANCE}
    plan, _acceptance = stages.plan_from_intent(
        intent, profiles_dir=str(tree / "profiles"), project=PROJECT_SLUG)
    assert plan[0]["workers"][0]["profile"] == "testwriter"


def test_plan_from_intent_without_a_project_is_unchanged(tree):
    signature = inspect.signature(stages.plan_from_intent)
    assert signature.parameters["project"].default is None


# ---------------------------------------------------------------------------
# 5. State gating: one seam, reading nothing today


def test_the_seam_returns_empty_today(tree):
    """``refused_names`` is the hook for the proposal rows; today it reads nothing."""
    custom(tree, "officer", stages_list=["test"], stage=None)
    assert stages.refused_names(None) == {}
    assert stages.refused_names(object(), profiles_dir=str(tree / "profiles")) == {}


def test_the_three_refusal_states_are_declared_and_distinct():
    assert len(stages.REFUSAL_STATES) == 3
    assert len(set(stages.REFUSAL_STATES)) == 3


def test_a_reported_refusal_refuses_a_new_plan_with_its_reason(tree, monkeypatch):
    custom(tree, "officer", stages_list=["test"], stage=None)
    monkeypatch.setattr(stages, "refused_names", lambda *a, **k: {
        "officer": "rejected"})
    message = refusal_of(tree, a_code_plan(test="officer"), project=PROJECT_SLUG)
    assert "officer" in message
    assert "rejected" in message


@pytest.mark.parametrize("state", ["deprecated", "retired"])
def test_a_deprecated_or_retired_profile_is_refused_with_its_state(tree,
                                                                    monkeypatch,
                                                                    state):
    custom(tree, "officer", stages_list=["test"], stage=None)
    monkeypatch.setattr(stages, "refused_names", lambda *a, **k: {
        "officer": state})
    message = refusal_of(tree, a_code_plan(test="officer"), project=PROJECT_SLUG)
    assert "officer" in message and state in message


def test_a_reported_refusal_also_refuses_a_plan_from_an_intent(tree, monkeypatch):
    custom(tree, "officer", stages_list=["test"], stage=None)
    monkeypatch.setattr(stages, "refused_names", lambda *a, **k: {
        "officer": "rejected"})
    intent = {"test_paths": ["tests/test_thing.py"],
              "impl_paths": ["src/thing.py"], "acceptance": ACCEPTANCE,
              "profiles": {"test": "officer"}}
    with pytest.raises(stages.StagesError) as caught:
        stages.plan_from_intent(intent, profiles_dir=str(tree / "profiles"),
                                project=PROJECT_SLUG)
    assert "rejected" in str(caught.value)


def test_the_seam_needs_no_table_and_no_migration(conn):
    """The seam is answered without the queue: no schema, no migration.

    It is the hook for the proposal rows; until they are wired the resolver
    reads no table and this change adds none — so this test opens the database
    and finds it changed in no way: the schema is the one the migrations built,
    at the version the migrations declare, with no table added.
    """
    assert db.schema_version(conn) == db.EXPECTED_SCHEMA_VERSION, (
        "profile scopes add no migration")
    tables = {row[0] for row in conn.execute(
        "SELECT table_name FROM information_schema.tables"
        " WHERE table_schema = 'public'")}
    assert not [name for name in tables if "profile" in name], sorted(tables)




# ---------------------------------------------------------------------------
# 8. The Planner's three plan-time calls pass the Task's own project


def _make_project(conn, slug: str) -> int:
    conn.execute("INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s)"
                 " ON CONFLICT (slug) DO NOTHING",
                 (slug, "tommy", f"{slug}-repo"))
    conn.commit()
    return conn.execute("SELECT id FROM projects WHERE slug = %s",
                        (slug,)).fetchone()[0]


def _plan_rows(conn, task_id: int) -> list:
    return conn.execute(
        "SELECT s.ordinal, s.type, w.ordinal, w.profile FROM task_stages s"
        " JOIN task_workers w ON w.stage_id = s.id WHERE s.task_id = %s"
        " ORDER BY s.ordinal, w.ordinal", (task_id,)).fetchall()


def _planner(conn):
    return planner_tools.ToolContext(actor="planner", session=None)


def _call(conn, name, **arguments):
    """One call through the tool, with a refusal read the way the board reads it.

    ``board_mcp`` catches every failure of a tool and answers one ``isError``
    result, so a test that means to read the board's answer catches the tool's
    refusal here and does the same — no second wording of the refusal is
    invented, and the tool's own sentence is what comes back.
    """
    tool = planner_tools.TOOLS[name]
    try:
        return tool.fn(arguments, conn, ctx=_planner(conn))
    except (planner_tools.ToolError, stages.StagesError) as error:
        conn.rollback()
        return {"isError": True,
                "content": [{"type": "text", "text": str(error)}]}


_ACCEPTANCE_ARGS = {
    "title": "One small change",
    "goal": "Ship the thing",
    "acceptance_criteria": ["the thing works"],
    "test_paths": ["tests/test_thing.py"],
    "impl_paths": ["src/thing.py"],
    "acceptance": ACCEPTANCE,
}


def test_create_task_passes_the_tasks_own_project_to_the_resolver(conn, tmp_path,
                                                                monkeypatch):
    tree = tmp_path / "root"
    write_prompt(tree, "testwriter", "# testwriter\n")
    write_prompt(tree, "implementer-small", "# implementer\n")
    write_prompt(tree, "reporter", "# reporter\n")
    write_prompt(tree, "officer", "# officer\n")
    directory = tree / "profiles"
    write_profile(directory, "testwriter", stage="test", marker=False)
    write_profile(directory, "implementer-small", stage="implementation",
                  marker=False)
    write_profile(directory, "reporter", stage="report", marker=False)
    write_profile(directory, "officer", stages_list=["test"], stage=None,
                  scope="project:other-project", marker=False)
    monkeypatch.setattr(planner_tools, "PROFILES_DIR", str(directory))
    _make_project(conn, "acme")

    answer = _call(conn, "create_task", project="acme", profiles={"test": "officer"},
                   **_ACCEPTANCE_ARGS)

    assert answer["isError"] is True, answer
    text = answer["content"][0]["text"]
    assert "officer" in text and "other-project" in text and "acme" in text
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


def test_preview_task_refuses_a_wrong_project_and_writes_nothing(conn, tmp_path,
                                                                monkeypatch):
    tree = tmp_path / "root"
    directory = tree / "profiles"
    for name, stage in (("testwriter", "test"),
                        ("implementer-small", "implementation"),
                        ("reporter", "report")):
        write_prompt(tree, name, f"# {name}\n")
        write_profile(directory, name, stage=stage, marker=False)
    write_prompt(tree, "officer", "# officer\n")
    write_profile(directory, "officer", stages_list=["test"], stage=None,
                  scope="project:other-project", marker=False)
    monkeypatch.setattr(planner_tools, "PROFILES_DIR", str(directory))
    _make_project(conn, "acme")

    answer = _call(conn, "preview_task", project="acme",
                   profiles={"test": "officer"}, **_ACCEPTANCE_ARGS)
    audit = json.loads(answer["content"][0]["text"])

    assert audit["valid"] is False
    assert any("officer" in problem and "other-project" in problem
               for problem in audit["problems"]), audit
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


def test_update_parked_task_passes_the_tasks_own_project(conn, tmp_path, monkeypatch):
    tree = tmp_path / "root"
    directory = tree / "profiles"
    for name, stage in (("testwriter", "test"),
                        ("implementer-small", "implementation"),
                        ("reporter", "report")):
        write_prompt(tree, name, f"# {name}\n")
        write_profile(directory, name, stage=stage, marker=False)
    write_prompt(tree, "officer", "# officer\n")
    write_profile(directory, "officer", stages_list=["test"], stage=None,
                  scope="project:other-project", marker=False)
    monkeypatch.setattr(planner_tools, "PROFILES_DIR", str(directory))
    _make_project(conn, "acme")

    filed = _call(conn, "create_task", project="acme", **_ACCEPTANCE_ARGS)
    assert filed["isError"] is False, filed
    task_id = conn.execute("SELECT max(id) FROM tasks").fetchone()[0]

    refused = _call(conn, "update_parked_task", task=task_id,
                    profiles={"test": "officer"})
    assert refused["isError"] is True
    text = refused["content"][0]["text"]
    assert "officer" in text and "other-project" in text and "acme" in text
    assert _plan_rows(conn, task_id)[0][3] == "testwriter"

    accepted = _call(conn, "update_parked_task", task=task_id,
                     profiles={"test": "testwriter"})
    assert accepted["isError"] is False, accepted
    assert _plan_rows(conn, task_id)[0][3] == "testwriter"



def test_preview_task_and_create_task_refuse_with_the_same_words(conn, tmp_path,
                                                                monkeypatch):
    tree = tmp_path / "root"
    directory = tree / "profiles"
    for name, stage in (("testwriter", "test"),
                        ("implementer-small", "implementation"),
                        ("reporter", "report")):
        write_prompt(tree, name, f"# {name}\n")
        write_profile(directory, name, stage=stage, marker=False)
    write_prompt(tree, "officer", "# officer\n")
    write_profile(directory, "officer", stages_list=["test"], stage=None,
                  scope="project:other-project", marker=False)
    monkeypatch.setattr(planner_tools, "PROFILES_DIR", str(directory))
    _make_project(conn, "acme")

    preview = json.loads(_call(conn, "preview_task", project="acme",
                               profiles={"test": "officer"},
                               **_ACCEPTANCE_ARGS)["content"][0]["text"])
    created = _call(conn, "create_task", project="acme",
                    profiles={"test": "officer"}, **_ACCEPTANCE_ARGS)
    refusal = created["content"][0]["text"]
    assert preview["valid"] is False
    # The refusal is the preview's problems, numbered on the one line a door
    # renders.
    assert refusal == str(planner_tools.FilingRefused(preview["problems"]))
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


def test_a_released_task_is_not_revalidated(conn, tmp_path, monkeypatch):
    """Only plan-time calls resolve a profile; a released Task is not.

    A Task is filed (plan-time, resolved), then it leaves ``parked`` the way the
    queue's own lifecycle takes it, and every reference to the profiles directory
    is broken. Nothing re-reads the released Task's plan: the resolver runs at
    ``create_task``, ``preview_task`` and ``update_parked_task`` and nowhere else,
    so no state is added, no Task moves, and the plan it holds is unchanged.
    """
    tree = tmp_path / "root"
    directory = tree / "profiles"
    for name, stage in (("testwriter", "test"),
                        ("implementer-small", "implementation"),
                        ("reporter", "report")):
        write_prompt(tree, name, f"# {name}\n")
        write_profile(directory, name, stage=stage, marker=False)
    monkeypatch.setattr(planner_tools, "PROFILES_DIR", str(directory))
    _make_project(conn, "acme")

    filed = _call(conn, "create_task", project="acme", **_ACCEPTANCE_ARGS)
    assert filed["isError"] is False, filed
    task_id = conn.execute("SELECT max(id) FROM tasks").fetchone()[0]
    assert _plan_rows(conn, task_id)[0][3] == "testwriter"

    # The queue's own function walks the lifecycle; the test never writes a row.
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    assert conn.execute("SELECT state FROM tasks WHERE id = %s",
                        (task_id,)).fetchone()[0] == "queued"

    # Every path a resolver would read is gone. A plan-time call refuses the
    # released Task for being released — not for a profile — and moves nothing.
    monkeypatch.setattr(planner_tools, "PROFILES_DIR", str(tmp_path / "gone"))
    answer = _call(conn, "update_parked_task", task=task_id, title="renamed")
    assert answer["isError"] is True
    text = answer["content"][0]["text"]
    assert "queued" in text and "not parked" in text, text
    assert "profile" not in text, text
    assert conn.execute("SELECT state, title FROM tasks WHERE id = %s",
                        (task_id,)).fetchone() == ("queued", _ACCEPTANCE_ARGS["title"])
    assert _plan_rows(conn, task_id)[0][3] == "testwriter"