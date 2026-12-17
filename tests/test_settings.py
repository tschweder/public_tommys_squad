"""tests/test_settings.py — the settings catalog and a project's values.

One catalog declares every setting a project may carry —
its key, its kind, its bounds and its default — and a project file's
``settings:`` block holds only the values that project changed. These cases
prove the three things the rest of the phase stands on:

- **the catalog is closed**: a key it does not declare, a value outside its
  bounds and a malformed block are refused with every problem named, by the
  loader ``bootstrap`` and the panel already read every project file with;
- **resolution has one order**: the catalog's default, then the deployment's
  value, then the project's own — and the answer says which of the three it is;
- **nothing sacred is a setting**: no key of the catalog can switch off the
  path gate, the frozen-file gate, red, green or the report gate, widen a
  Sandbox's seal, or merge.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import projects, settings  # noqa: E402

BASE = "slug: demo\nowner: acme\nrepo: demo\ndefault_branch: main\nconcurrency_limit: 1\n"


def _file(tmp_path: Path, extra: str = "") -> Path:
    path = tmp_path / "demo.yaml"
    path.write_text(BASE + extra, encoding="utf-8")
    return path


# --- the catalog ---------------------------------------------------------------


def test_every_setting_declares_a_key_a_kind_a_default_and_help():
    keys = [entry.key for entry in settings.CATALOG]
    assert len(keys) == len(set(keys)), "a key is declared once"
    for entry in settings.CATALOG:
        assert entry.kind in settings.KINDS, entry.key
        assert entry.help and entry.help[0].isupper() and entry.help.endswith("."), entry.key
        assert entry.group in settings.GROUPS, entry.key
        # A default is itself a valid value of its own setting.
        if entry.default is not None:
            assert settings.check(entry.key, entry.default) == entry.default, entry.key


def test_the_catalog_carries_the_settings_the_engine_reads():
    declared = {entry.key for entry in settings.CATALOG}
    assert {"retries.model", "retries.infrastructure",
            "limits.acceptance_timeout", "limits.task_tokens",
            "sandbox.cpus", "sandbox.memory", "sandbox.pids", "sandbox.tmp_size",
            "stages.test.profile", "stages.implementation.profile",
            "stages.report.profile", "stages.review",
            "roles.*.max_turns", "roles.*.timeout", "roles.*.model",
            "roles.*.instructions",
            "gates.parse", "gates.green.max_new_skips", "gates.checks",
            "gates.matrix.mode", "gates.matrix.assertion", "gates.matrix.stub",
            "gates.criteria.mode", "gates.criteria.pattern",
            "proof.coverage.mode", "proof.coverage.min", "proof.coverage.command",
            "proof.mutation.mode", "proof.mutation.min_score",
            "proof.mutation.max_mutants", "proof.mutation.timeout",
            "proof.mutation.budget", "proof.mutation.command",
            "proof.holdout.mode", "proof.holdout.command",
            "messages.enabled"} <= declared


def test_the_planners_read_cap_is_a_project_setting_of_sixty_by_default():
    """How many files one Planner session may read is the project's to set.

    Twenty reads were the cap of every session, and a weak Planner met it in a
    project of a handful of small files; a larger project has ten or more
    modules, documentation and a model. The default is sixty.
    """
    entry = settings.entry_for("limits.planner_reads")
    assert entry.kind == "int" and entry.default == 60
    assert not entry.nullable
    assert entry.low == 1 and entry.high >= 60
    assert settings.resolve().get("limits.planner_reads") == 60
    assert settings.resolve({"limits.planner_reads": 120}).get(
        "limits.planner_reads") == 120
    with pytest.raises(settings.SettingsError, match="limits.planner_reads"):
        settings.check("limits.planner_reads", 0)


def test_no_setting_can_name_a_sacred_gate_or_the_seal():
    """The sacred gates and the seal are not in the catalog at all."""
    for entry in settings.CATALOG:
        parts = entry.key.split(".")
        if parts[0] == "gates":
            assert not {"paths", "frozen", "red", "report"} & set(parts), entry.key
        for word in ("network", "merge", "release", "seal", "privileged", "tools",
                     "mount", "capabilities"):
            assert word not in parts, entry.key
    # `gates.green.*` tightens green and can never loosen it: its one key adds a
    # condition, and the verdict's own conditions are not settings.
    assert [e.key for e in settings.CATALOG if e.key.startswith("gates.green")] == [
        "gates.green.max_new_skips", "gates.green.repeat"]
    # …and `repeat` at its lowest is the one green run there always was.
    assert settings.entry_for("gates.green.repeat").low == 1
    assert set(settings.SACRED_GATES) == {"paths", "frozen", "red", "green", "report"}


# --- one value -----------------------------------------------------------------


@pytest.mark.parametrize("key, value, stored", [
    ("retries.model", 4, 4),
    ("limits.acceptance_timeout", 1800, 1800),
    ("limits.task_tokens", None, None),
    ("limits.task_tokens", 250000, 250000),
    ("sandbox.cpus", 4, "4"),
    ("sandbox.cpus", "0.5", "0.5"),
    ("sandbox.memory", "4g", "4g"),
    ("sandbox.memory", "768M", "768m"),
    ("stages.test.profile", "testwriter", "testwriter"),
    ("stages.review", True, True),
    ("roles.implementer.max_turns", 80, 80),
    ("roles.api-expert.model", "vendor/some-model", "vendor/some-model"),
    ("roles.testwriter.instructions", "Use pnpm, never npm.", "Use pnpm, never npm."),
    ("gates.parse", False, False),
    ("gates.green.max_new_skips", 0, 0),
    ("gates.green.repeat", 5, 5),
    ("proof.mutation.min_score", 80, 80),
    ("proof.coverage.command", " npx c8 report ", "npx c8 report"),
    ("gates.matrix.mode", "advisory", "advisory"),
    ("gates.matrix.stub", "off", "off"),
    ("gates.matrix.assertion", r"expect\(", r"expect\("),
    ("gates.matrix.assertion", None, None),
])
def test_a_valid_value_is_accepted_and_normalised(key, value, stored):
    assert settings.check(key, value) == stored


@pytest.mark.parametrize("key, value, word", [
    ("retries.model", 0, "between"),
    ("retries.model", 99, "between"),
    ("retries.model", "three", "whole number"),
    ("retries.model", True, "whole number"),
    ("limits.acceptance_timeout", 5, "between"),
    ("sandbox.cpus", "lots", "number of CPUs"),
    ("sandbox.cpus", 0, "between"),
    ("sandbox.memory", "2 gigabytes", "size"),
    ("sandbox.memory", "8m", "between"),
    ("stages.test.profile", "Not A Name", "profile name"),
    ("stages.review", "yes", "true or false"),
    ("roles.implementer.max_turns", 100000, "between"),
    ("roles.implementer.instructions", "x" * 5000, "at most"),
    ("roles.Bad Name.max_turns", 10, "profile name"),
    ("roles.implementer.tools", ["run"], "unknown setting"),
    ("gates.red", False, "unknown setting"),
    ("gates.paths", False, "unknown setting"),
    ("sandbox.network", "bridge", "unknown setting"),
    ("nonsense", 1, "unknown setting"),
    ("gates.green.repeat", 0, "between"),
    ("proof.mutation.min_score", 101, "between"),
    ("proof.coverage.mode", "required", "one of"),
    ("proof.mutation.command", "a\nb", "one-line command"),
    ("gates.matrix.mode", "sometimes", "one of"),
    ("gates.matrix.mode", True, "one of"),
    ("gates.matrix.assertion", "(unclosed", "regular expression"),
    ("gates.matrix.assertion", "", "regular expression"),
])
def test_an_invalid_value_is_refused_by_name(key, value, word):
    with pytest.raises(settings.SettingsError) as refused:
        settings.check(key, value)
    assert key in str(refused.value)
    assert word in str(refused.value)


def test_a_projects_own_gate_is_a_named_command_with_a_stage_and_a_timeout():
    checks = settings.check("gates.checks", [
        {"name": "lint", "stage": "implementation", "command": "ruff check ."},
        {"name": "types", "stage": "implementation", "command": "mypy src", "timeout": 300},
    ])
    assert checks == [
        {"name": "lint", "stage": "implementation", "command": "ruff check .",
         "timeout": settings.CHECK_TIMEOUT_DEFAULT},
        {"name": "types", "stage": "implementation", "command": "mypy src", "timeout": 300},
    ]


@pytest.mark.parametrize("checks, word", [
    ("ruff check .", "list"),
    ([{"name": "lint", "command": "ruff check ."}], "stage"),
    ([{"name": "lint", "stage": "report", "command": "true"}], "stage"),
    ([{"name": "green", "stage": "implementation", "command": "true"}], "the engine's own"),
    ([{"name": "red", "stage": "test", "command": "true"}], "the engine's own"),
    ([{"name": "Lint!", "stage": "test", "command": "true"}], "name"),
    ([{"name": "lint", "stage": "test", "command": ""}], "command"),
    ([{"name": "lint", "stage": "test", "command": "a\nb"}], "one line"),
    ([{"name": "lint", "stage": "test", "command": "true", "timeout": 1}], "between"),
    ([{"name": "lint", "stage": "test", "command": "true", "skip": True}], "unknown key"),
    ([{"name": "a", "stage": "test", "command": "true"},
      {"name": "a", "stage": "test", "command": "false"}], "twice"),
    ([{"name": f"c{i}", "stage": "test", "command": "true"} for i in range(9)], "at most"),
])
def test_a_malformed_project_gate_is_refused(checks, word):
    with pytest.raises(settings.SettingsError) as refused:
        settings.check("gates.checks", checks)
    assert word in str(refused.value)


# --- the block in a project file ----------------------------------------------


def test_a_project_file_without_a_block_resolves_to_the_catalogs_defaults(tmp_path):
    project = projects.load_project(_file(tmp_path))
    assert project["settings"] == {}
    resolved = settings.resolve(project["settings"])
    for entry in settings.CATALOG:
        if "*" in entry.key:
            continue
        assert resolved.get(entry.key) == entry.default, entry.key
        assert resolved.source(entry.key) == settings.SOURCE_DEFAULT
    assert resolved.overrides() == {}


def test_the_loader_reads_a_nested_block_and_keeps_only_what_was_set(tmp_path):
    project = projects.load_project(_file(tmp_path, """
settings:
  retries:
    model: 4
  sandbox:
    memory: 4g
  roles:
    implementer:
      max_turns: 90
      instructions: Use pnpm, never npm.
  gates:
    checks:
      - name: lint
        stage: implementation
        command: ruff check .
"""))
    assert project["settings"] == {
        "retries.model": 4,
        "sandbox.memory": "4g",
        "roles.implementer.max_turns": 90,
        "roles.implementer.instructions": "Use pnpm, never npm.",
        "gates.checks": [{"name": "lint", "stage": "implementation",
                          "command": "ruff check .",
                          "timeout": settings.CHECK_TIMEOUT_DEFAULT}],
    }
    assert "settings" in projects.PROJECT_KEYS


def test_the_loader_names_every_problem_of_a_bad_block_at_once(tmp_path):
    with pytest.raises(projects.ProjectFileError) as refused:
        projects.load_project(_file(tmp_path, """
settings:
  retries:
    model: 0
  sandbox:
    network: bridge
  gates:
    red: false
"""))
    text = str(refused.value)
    assert "retries.model" in text and "sandbox.network" in text and "gates.red" in text


def test_a_block_that_is_not_a_mapping_is_refused(tmp_path):
    with pytest.raises(projects.ProjectFileError) as refused:
        projects.load_project(_file(tmp_path, "settings: fast\n"))
    assert "settings" in str(refused.value)


# --- resolution ----------------------------------------------------------------


def test_the_order_is_default_then_deployment_then_project():
    deployment = {"retries.model": 5, "retries.infrastructure": 2}
    resolved = settings.resolve({"retries.model": 3}, deployment=deployment)
    assert (resolved.get("retries.model"), resolved.source("retries.model")) == (
        3, settings.SOURCE_PROJECT)
    assert (resolved.get("retries.infrastructure"),
            resolved.source("retries.infrastructure")) == (2, settings.SOURCE_DEPLOYMENT)
    assert (resolved.get("limits.acceptance_timeout"),
            resolved.source("limits.acceptance_timeout")) == (600, settings.SOURCE_DEFAULT)
    assert resolved.overrides() == {"retries.model": 3}


def test_a_deployment_value_outside_the_catalog_is_refused():
    with pytest.raises(settings.SettingsError):
        settings.resolve({}, deployment={"retries.model": 0})
    with pytest.raises(settings.SettingsError):
        settings.resolve({}, deployment={"nonsense": 1})


def test_a_role_is_its_profile_with_the_projects_overrides_on_top():
    profile = {"name": "implementer", "max_turns": 40, "timeout": 3600,
               "allowed_tools": ["read_file"], "system_prompt": "prompts/implementer.md"}
    resolved = settings.resolve({"roles.implementer.max_turns": 90,
                                 "roles.implementer.instructions": "Use pnpm."})
    effective = resolved.profile(profile)
    assert effective["max_turns"] == 90
    assert effective["timeout"] == 3600
    assert effective["allowed_tools"] == ["read_file"], "a role setting adds no tool"
    assert profile["max_turns"] == 40, "the profile it was given is not changed"
    assert resolved.role("implementer") == {"max_turns": 90, "instructions": "Use pnpm."}
    assert resolved.role("testwriter") == {}
    assert resolved.profile({"name": "testwriter", "max_turns": 30, "timeout": 600}) == {
        "name": "testwriter", "max_turns": 30, "timeout": 600}


def test_the_sandbox_limits_and_the_checks_of_a_stage_are_read_in_one_place():
    resolved = settings.resolve({
        "sandbox.cpus": "4", "sandbox.memory": "4g",
        "gates.checks": [
            {"name": "lint", "stage": "implementation", "command": "ruff check .",
             "timeout": 120},
            {"name": "collect", "stage": "test", "command": "pytest --collect-only",
             "timeout": 120}]})
    assert resolved.sandbox() == {"cpus": "4", "memory": "4g", "pids": 512,
                                  "tmp_size": "512m"}
    assert [check["name"] for check in resolved.checks("implementation")] == ["lint"]
    assert [check["name"] for check in resolved.checks("test")] == ["collect"]
    assert resolved.checks("report") == []


# --- changing one value, the way the panel and an approval do -------------------


def test_setting_a_value_returns_a_new_block_and_none_removes_the_override():
    block = {"retries.model": 3}
    changed = settings.with_value(block, "sandbox.memory", "4G")
    assert changed == {"retries.model": 3, "sandbox.memory": "4g"}
    assert block == {"retries.model": 3}
    assert settings.with_value(changed, "retries.model", None) == {"sandbox.memory": "4g"}
    with pytest.raises(settings.SettingsError):
        settings.with_value(block, "retries.model", 0)


def test_a_block_round_trips_through_its_nested_form():
    block = {"retries.model": 3, "roles.api-expert.max_turns": 50,
             "gates.green.max_new_skips": 0, "stages.test.profile": "testwriter"}
    nested = settings.nested(block)
    assert nested == {"retries": {"model": 3},
                      "roles": {"api-expert": {"max_turns": 50}},
                      "gates": {"green": {"max_new_skips": 0}},
                      "stages": {"test": {"profile": "testwriter"}}}
    assert settings.validate(nested) == block


def test_the_description_lists_every_setting_with_its_value_and_its_source():
    resolved = settings.resolve({"retries.model": 3, "roles.implementer.max_turns": 90},
                                deployment={"retries.infrastructure": 2})
    rows = {row["key"]: row for row in resolved.describe(roles=("implementer", "testwriter"))}
    assert rows["retries.model"]["value"] == 3
    assert rows["retries.model"]["source"] == settings.SOURCE_PROJECT
    assert rows["retries.model"]["default"] == 2
    assert rows["retries.infrastructure"]["source"] == settings.SOURCE_DEPLOYMENT
    assert rows["roles.implementer.max_turns"]["value"] == 90
    assert rows["roles.testwriter.max_turns"]["value"] is None
    assert rows["roles.testwriter.max_turns"]["source"] == settings.SOURCE_PROFILE
    for row in rows.values():
        assert set(row) == {"key", "group", "kind", "help", "value", "default",
                            "source", "low", "high", "nullable", "proposable",
                            "choices"}


# --- what an agent may propose ----------------------------------------------------


def test_every_gate_and_proof_setting_is_not_proposable_and_every_other_is():
    """A gate's or a proof's setting is the owner's: ``Setting.proposable`` says so."""
    owner_only = [entry.key for entry in settings.CATALOG
                  if entry.key.startswith(("gates.", "proof."))]
    assert "gates.matrix.mode" in owner_only and "proof.mutation.mode" in owner_only
    for entry in settings.CATALOG:
        assert entry.proposable is (entry.key not in owner_only), entry.key


def test_a_new_gate_setting_cannot_be_declared_proposable():
    """The rule is the key's prefix, not each entry remembering to say so."""
    entry = settings.Setting("gates.future.mode", "choice", "required", "A future gate.",
                             proposable=True, choices=("required", "off"))
    assert entry.proposable is False
    assert settings.Setting("proof.future.min", "int", None, "A future proof.",
                            low=0, high=100, nullable=True).proposable is False


def test_the_description_marks_a_gate_setting_as_not_proposable():
    rows = {row["key"]: row for row in settings.resolve().describe()}
    assert rows["gates.matrix.mode"]["proposable"] is False
    assert rows["proof.coverage.mode"]["proposable"] is False
    assert rows["retries.model"]["proposable"] is True


OWNER_ONLY = ("a gate's or a proof's setting is the owner's to change; say in the"
              " conversation what you observed")


@pytest.mark.parametrize("key", [entry.key for entry in settings.CATALOG
                                 if entry.key.startswith(("gates.", "proof."))
                                 and entry.key != "gates.checks"])
def test_a_proposal_of_any_gate_or_proof_setting_is_refused(key):
    entry = settings.entry_for(key)
    for value in (entry.default, None):
        refusal = settings.proposal_refusal(key, value)
        assert refusal is not None and OWNER_ONLY in refusal, (key, value)


def test_a_proposal_of_any_other_setting_is_not_refused_here():
    assert settings.proposal_refusal("retries.model", 3) is None
    assert settings.proposal_refusal("roles.implementer.instructions", "be brief") is None
    # An unknown key is the catalog's to refuse, in its own words.
    assert settings.proposal_refusal("gates.red", False) is None


LINT = {"name": "lint", "stage": "implementation", "command": "ruff check .",
        "timeout": 300}
TYPES = {"name": "types", "stage": "implementation", "command": "mypy .",
         "timeout": 300}


def test_the_projects_own_gates_may_be_proposed_when_the_list_only_adds():
    assert settings.proposal_refusal("gates.checks", [LINT], in_force=[]) is None
    assert settings.proposal_refusal("gates.checks", [LINT, TYPES], in_force=[LINT]) is None
    # Order is not a drop; the timeout's default is filled in before comparing.
    short = {key: value for key, value in TYPES.items() if key != "timeout"}
    assert settings.proposal_refusal("gates.checks", [short, LINT], in_force=[LINT]) is None


@pytest.mark.parametrize("proposed", [
    [TYPES],                                        # drops lint
    [{**LINT, "command": "true"}, TYPES],           # changes lint's command
    [{**LINT, "timeout": 10}, TYPES],               # changes lint's time bound
    [{**LINT, "stage": "test"}, TYPES],             # moves lint to another Stage
    [LINT],                                         # adds nothing
    [],                                             # drops every check
    None,                                           # removes the project's own list
])
def test_the_projects_own_gates_are_refused_when_the_list_drops_or_changes_one(proposed):
    refusal = settings.proposal_refusal("gates.checks", proposed, in_force=[LINT])
    assert refusal is not None and OWNER_ONLY in refusal
    assert "gates.checks" in refusal
