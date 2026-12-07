"""tests/test_worker_registry.py — the registry as a projection.

A profile is a file under ``profiles/`` and the queue holds the bundles a human
approved. This file proves the **projection** built from the two:

- every Worker profile in ``profiles/`` has exactly one record, carrying its name,
  its first Stage type, the Stage types it declares, its scope, its prompt's
  sha256 and its tool set — the facts the plan validator and the loader read, and
  nothing re-derived;
- a profile born from an approved bundle names that bundle; a hand-written one
  says ``hand-written``;
- the projection **writes nothing**: the tree is byte-identical before and after
  a read, and a new profile file changes the next read with no second write;
- it **cannot disagree with the loader**: for every record, the name is one
  ``stages.profile_names`` offers exactly when the record reads ``active`` — the
  both-directions assertion ``scripts/check_views.py`` makes for a decision view;
- a **retirement** is read through one seam (``retired_names``)
  and refused **by name with the retirement's reason**, while the file
  stays on disk, readable, and the record says ``retired``;
- there is **no second list of profiles**: the module calls the validator
  ``stages._validate_plan_profile`` rather than restating its rule.

``profiles/planner.yaml`` is excluded, and for the reason ``tests/test_profiles.py``
already gives: TPH is not a Worker position and runs no Stage, so
it names no stage, no prompt and no tool set for this projection to carry.
"""

from __future__ import annotations

import ast
import hashlib
import json
import shutil
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import debuglog, profiles, stages, worker_proposals, worker_registry  # noqa: E402

PROFILES = REPO / "profiles"

#: Every file the projection covers: a Worker profile, never the Planner's own
#: (the exclusion ``tests/test_profiles.py`` states).
WORKER_FILES = sorted(path for path in PROFILES.glob("*.yaml")
                      if path.name != "planner.yaml")

#: One custom profile, scoped to a project, as an approval writes one.
CUSTOM = {
    "name": "night-owl",
    "scope": "project:acme",
    "stage": "implementation",
    "stages": ["implementation"],
    "system_prompt": "prompts/night-owl.md",
    "allowed_tools": ["read_file", "write_file", "run"],
    "max_turns": 40,
    "timeout": 900,
}

#: One bundle that can be approved without a project row and without a skill.
BUNDLE = {
    "name": "cautious-builder",
    "scope": "project:acme",
    "stage": "implementation",
    "stages": ["implementation"],
    "prompt_text": "Do the smallest change that satisfies the test.\n",
    "allowed_tools": ["read_file", "write_file", "run"],
    "max_turns": 40,
    "timeout": 900,
    "skills": [],
    "endpoint_preference": None,
}


@pytest.fixture(autouse=True)
def _clean_sink():
    """A pristine debug sink per test: the projection emits, and nothing else runs."""
    debuglog._reset_state()
    yield
    debuglog._reset_state()


@pytest.fixture
def tree(tmp_path):
    """A throwaway tree with this repository's ``profiles/`` and ``prompts/``.

    Nothing here ever writes to the repository's own files: the projection is
    read against a copy, and a profile added under it is this test's own.
    """
    (tmp_path / "profiles").mkdir()
    (tmp_path / "prompts").mkdir()
    for path in PROFILES.glob("*.yaml"):
        shutil.copy2(path, tmp_path / "profiles" / path.name)
    for path in (REPO / "prompts").glob("*.md"):
        shutil.copy2(path, tmp_path / "prompts" / path.name)
    return tmp_path


def snapshot(directory: Path) -> dict[str, bytes]:
    """Every file under ``directory`` with its bytes: what "wrote nothing" means."""
    return {str(path.relative_to(directory)): path.read_bytes()
            for path in sorted(directory.rglob("*")) if path.is_file()}


def by_name(records) -> dict:
    return {record["name"]: record for record in records}


def write_profile(root: Path, data: dict) -> Path:
    """One profile file and its prompt, written as a fixture — never by the code."""
    path = root / "profiles" / f"{data['name']}.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    prompt = root / data["system_prompt"]
    prompt.parent.mkdir(parents=True, exist_ok=True)
    if not prompt.is_file():
        prompt.write_text("Stay careful.\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 1. One record per Worker profile, with the facts the loader reads


def test_every_worker_profile_file_appears_exactly_once():
    records = worker_registry.registry(REPO, conn=None)
    names = [record["name"] for record in records]

    assert sorted(names) == sorted(path.stem for path in WORKER_FILES)
    assert len(names) == len(set(names))


def test_the_planner_profile_is_not_a_worker_record():
    """TPH runs no Stage, so it has no Stage, prompt or tool set."""
    records = by_name(worker_registry.registry(REPO, conn=None))

    assert "planner" not in records
    assert (PROFILES / "planner.yaml").is_file()  # it exists; it is simply not this


def test_each_record_carries_the_facts_the_loader_reads():
    records = by_name(worker_registry.registry(REPO, conn=None))

    for path in WORKER_FILES:
        loaded = profiles.load_profile(path)
        record = records[path.stem]
        prompt = REPO / loaded["system_prompt"]

        assert record["stage"] == loaded["stage"]
        assert record["stages"] == profiles.stages_of(
            yaml.safe_load(path.read_text(encoding="utf-8")))
        assert record["scope"] == loaded.get("scope")
        assert record["tools"] == list(loaded["allowed_tools"])
        assert record["prompt"] == loaded["system_prompt"]
        assert record["prompt_sha256"] == hashlib.sha256(
            prompt.read_bytes()).hexdigest()
        assert record["status"] == "active"
        assert record["origin"] == "hand-written"
        assert record["bundle"] is None


def test_a_new_profile_file_changes_the_projection_with_no_second_write(tree):
    before = by_name(worker_registry.registry(tree, conn=None))
    assert "night-owl" not in before

    write_profile(tree, dict(CUSTOM))
    with_the_file = snapshot(tree)

    after = by_name(worker_registry.registry(tree, conn=None))
    assert "night-owl" in after
    assert after["night-owl"]["stages"] == ["implementation"]
    assert after["night-owl"]["scope"] == "project:acme"
    # The projection is a read: it wrote nothing, and there is no second store.
    assert snapshot(tree) == with_the_file


def test_the_projection_writes_nothing_and_keeps_no_state():
    source = (REPO / "agentctl" / "worker_registry.py").read_text(encoding="utf-8")

    for writer in ("write_text", "write_bytes", "os.replace", "unlink(",
                   "rmtree", "mkdir("):
        assert writer not in source, writer


# ---------------------------------------------------------------------------
# 2. Provenance: a bundle-born profile names its bundle


def test_a_hand_written_profile_says_hand_written():
    records = by_name(worker_registry.registry(REPO, conn=None))

    for record in records.values():
        assert record["origin"] == "hand-written"
        assert record["bundle"] is None


def insert_bundle(conn, bundle: dict) -> int:
    """The pending row the Planner filed, written as the owner (a fixture)."""
    return conn.execute(
        "INSERT INTO worker_proposals (name, scope, stage, stages, prompt_text,"
        " allowed_tools, max_turns, timeout, skills, state, created_by)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending', 'planner')"
        " RETURNING id",
        (bundle["name"], bundle["scope"], bundle["stage"], bundle["stages"],
         bundle["prompt_text"], bundle["allowed_tools"], bundle["max_turns"],
         bundle["timeout"], json.dumps(bundle["skills"]))).fetchone()[0]


def test_a_bundle_born_profile_names_its_bundle(tree, conn):
    """The approval writes the files; the projection says which bundle did."""
    filed = insert_bundle(conn, BUNDLE)
    conn.commit()
    worker_proposals.approve(dict(BUNDLE), conn=conn, root=tree, actor="human")

    records = by_name(worker_registry.registry(tree, conn=conn))

    born = records[BUNDLE["name"]]
    assert born["origin"] == "bundle"
    assert born["bundle"]["id"] == filed
    assert born["bundle"]["name"] == BUNDLE["name"]
    assert born["appeared"] == born["bundle"]["decided_at"]
    # A hand-written profile in the same tree still says so.
    assert records["testwriter"]["origin"] == "hand-written"


# ---------------------------------------------------------------------------
# 3. Retirement: one seam, the reason on the refusal, the files untouched


def retire(monkeypatch, names: dict[str, str]) -> None:
    """Make the projection report retirements.

    ``retired_names`` is the one seam, so the test replaces the seam —
    exactly the way ``tests/test_profile_scopes.py`` proves ``refused_names``.
    """
    monkeypatch.setattr(worker_registry, "retired_names",
                        lambda conn: dict(names))


def test_retiring_a_profile_refuses_it_by_name_with_its_reason(tree, monkeypatch):
    reason = "it did not earn its place any more"
    retire(monkeypatch, {"testwriter": reason})

    # The refusal is the seam's, and it carries the reason.
    refused = stages.refused_names(object())
    assert "testwriter" in refused
    assert reason in refused["testwriter"]

    # The loader no longer offers the name for its Stage type…
    names = stages.profile_names(tree / "profiles", conn=object())
    assert "testwriter" not in names["test"]
    assert "testwriter-small" in names["test"]

    # …a plan naming it is refused by name, with the reason…
    intent = {"test_paths": ["tests/test_thing.py"],
              "impl_paths": ["src/thing.py"],
              "acceptance": "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests",
              "profiles": {"test": "testwriter"}}
    with pytest.raises(stages.StagesError) as caught:
        stages.plan_from_intent(intent, profiles_dir=str(tree / "profiles"),
                                conn=object())
    assert "testwriter" in str(caught.value)
    assert reason in str(caught.value)

    # …the file stays on disk and stays readable…
    assert (tree / "profiles" / "testwriter.yaml").is_file()
    assert yaml.safe_load((tree / "profiles" / "testwriter.yaml").read_text())

    # …and the projection says `retired`.
    record = by_name(worker_registry.registry(tree, conn=object()))["testwriter"]
    assert record["status"] == "retired"


def test_a_retirement_hides_nothing_else(tree, monkeypatch):
    """The folder stays readable: every other profile is still one `active` record."""
    retire(monkeypatch, {"testwriter": "retired for a reason"})
    records = by_name(worker_registry.registry(tree, conn=object()))

    assert sorted(records) == sorted(path.stem for path in
                                     (tree / "profiles").glob("*.yaml")
                                     if path.name != "planner.yaml")
    assert [name for name, record in records.items()
            if record["status"] == "retired"] == ["testwriter"]


# ---------------------------------------------------------------------------
# 4. The projection cannot disagree with the loader


def test_the_projection_cannot_disagree_with_the_loader(tree):
    """Both directions, as ``scripts/check_views.py`` checks a decision view.

    ``profile_names`` is asked for the project the record is scoped to, because
    that is the call the Planner's own validator makes: a project-scoped
    profile is offered only when the plan names its project.
    """
    write_profile(tree, dict(CUSTOM))
    records = worker_registry.registry(tree, conn=None)

    for record in records:
        assert record["status"] in ("active", "retired")
        project = (record["scope"][len(profiles.SCOPE_PREFIX):]
                   if record["scope"] else None)
        offered = stages.profile_names(tree / "profiles", project=project)
        for stage_type in record["stages"]:
            if stage_type not in stages.PLAN_STAGE_TYPES:
                # A docs-only profile is a Worker profile no Task plan names: a
                # docs Task's Stages are built by its own SQL function.
                continue
            assert (record["name"] in offered[stage_type]) == (
                record["status"] == "active")


def test_a_retired_record_is_absent_from_the_loader_and_the_other_way(tree,
                                                                     monkeypatch):
    """Both directions, with each record asked for its own project.

    ``profile_names`` refuses a project-scoped profile when no project is
    named, so a probe with none would call every human-approved custom profile
    absent while its record is active. The call names the record's scope slug,
    exactly as ``test_the_projection_cannot_disagree_with_the_loader`` does.
    """
    retire(monkeypatch, {"testwriter": "retired for a reason"})
    records = worker_registry.registry(tree, conn=object())

    for record in records:
        project = (record["scope"][len(profiles.SCOPE_PREFIX):]
                   if record["scope"] else None)
        offered = stages.profile_names(tree / "profiles", project=project,
                                       conn=object())
        for stage_type in record["stages"]:
            if stage_type not in stages.PLAN_STAGE_TYPES:
                continue
            listed = record["name"] in offered[stage_type]
            assert listed == (record["status"] == "active")


def test_a_name_that_claims_two_files_is_refused_by_name(tree):
    """A name resolves to exactly one file; two is a refusal, never an order."""
    first = dict(CUSTOM, name="shared-name")
    second = dict(CUSTOM, name="shared-name", stage="test",
                  stages=["test"], system_prompt="prompts/shared-name.md")
    write_profile(tree, first)
    # A second file that declares the same name under a different stem.
    (tree / "profiles" / "other-file.yaml").write_text(
        yaml.safe_dump(second, sort_keys=False), encoding="utf-8")

    with pytest.raises(worker_registry.RegistryError) as caught:
        worker_registry.registry(tree, conn=None)

    assert "shared-name" in str(caught.value)
    assert "shared-name.yaml" in str(caught.value)
    assert "other-file.yaml" in str(caught.value)


# ---------------------------------------------------------------------------
# 5. No second list of profiles


def test_the_projection_calls_the_validator_rather_than_restating_it():
    source = (REPO / "agentctl" / "worker_registry.py").read_text(encoding="utf-8")
    tree = ast.parse(source)

    called = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "stages"
    }
    assert called & {"profile_names", "_validate_plan_profile"}, called

    # …and the rule itself is nowhere restated: no second list of Stage types,
    # no second `stages:`/`stage:` reader, no second profile-name pattern.
    assert "PLAN_STAGE_TYPES" not in source
    assert "def _served_stages" not in source
    assert "def _validate_plan_profile" not in source
    assert "NAME_RE" not in source
