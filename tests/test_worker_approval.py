"""tests/test_worker_approval.py — one approval, four parts, three outcomes.

A worker bundle is a proposal row. The human's approval is **three
different acts in one click**, and each goes to the function that owns it:

- the **profile** — the six required fields plus the bundle's ``scope`` and its
  ``stages[]`` — and its **prompt** are written atomically inside ``profiles/``
  and ``prompts/``, with the profile editor's own pattern: a temporary file in the same
  directory, flushed, then ``os.replace``. A crash leaves the old file or the new
  one, never a half-written file, and the approval row is not flipped until both
  replaces have succeeded.
- each **skill** in the bundle becomes an **ordinary pending skill proposal**
  through ``tomsquad_human_propose_skill`` — the panel-role door that files one —
  with the bundle's own text and the Stage types it declares. The Skills tab's
  ordinary approval is still what makes it load: after ``approve()`` no skill
  version exists and no briefing carries one.
- the **endpoint preference** is recorded as shown and never written: no file
  under ``profiles/endpoints/`` changes, because an endpoint is a deployment
  value.

What else this file pins:

- A bundle that no longer validates — a missing or global scope, an empty
  ``stages``, a ``stage`` that is not ``stages[0]``, a docs Stage — is refused
  before any file is written.
- A name that appeared between filing and approval, or that shadows a built-in,
  is refused **by name** and the bundle stays pending.
- Only the panel's role may execute ``tomsquad_approve_worker``; connecting as
  the builder's or the Planner's role is refused, proved by connecting as each.
- The profile gains no binding rule: it holds the six required fields plus the
  bundle's scope and stages and nothing else, and the briefing a Task for it
  renders is byte-identical to one for an equivalent hand-written profile.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import psycopg
import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import briefing, carry, debuglog, profiles, worker_proposals  # noqa: E402

ACTOR = "human"
SLUG = "acme"
SCOPE = f"project:{SLUG}"
NAME = "cautious-builder"


def skill_document(name: str, *stages: str, body: str = "Be careful.") -> str:
    """One worker skill document, as the bundle and the skill validator read it."""
    listed = ", ".join(stages)
    return (f"---\nname: {name}\ndescription: a skill\nstages: [{listed}]\n"
            f"---\n\n{body}\n")


#: One bundle that passes every rule, carrying two skills with different Stages.
BUNDLE = {
    "name": NAME,
    "scope": SCOPE,
    "stage": "implementation",
    "stages": ["implementation", "report"],
    "prompt_text": "Do the smallest change that satisfies the test.\n",
    "allowed_tools": ["read_file", "write_file", "run"],
    "max_turns": 40,
    "timeout": 900,
    "skills": [
        {"name": "careful-handling",
         "text": skill_document("careful-handling", "implementation")},
        {"name": "small-diffs", "text": skill_document("small-diffs", "report")},
    ],
    "endpoint_preference": "deepseek",
}


@pytest.fixture(autouse=True)
def _clean_sink(monkeypatch):
    """A pristine debug sink per test: approval emits, and nothing else runs."""
    debuglog._reset_state()
    monkeypatch.delenv("AGENTCTL_DEBUG", raising=False)
    monkeypatch.delenv("AGENTCTL_DEBUG_ROOT", raising=False)
    yield
    debuglog._reset_state()


@pytest.fixture
def root(tmp_path):
    """A throwaway ``profiles/`` and ``prompts/`` tree, with a profile in each.

    Nothing here ever writes to the repository's own ``profiles/`` or
    ``prompts/``. ``steady-worker`` is the profile the tree holds *before* an
    approval, so a crash can be shown to leave it untouched; ``endpoints/`` holds
    one settings file, so "no endpoint is written" has something to compare.
    """
    (tmp_path / "profiles").mkdir()
    (tmp_path / "prompts").mkdir()
    (tmp_path / "profiles" / "endpoints").mkdir()
    (tmp_path / "profiles" / "endpoints" / "steady-worker.yaml").write_text(
        "model: keep-me\n", encoding="utf-8")
    (tmp_path / "prompts" / "steady-worker.md").write_text(
        "Stay steady.\n", encoding="utf-8")
    (tmp_path / "profiles" / "steady-worker.yaml").write_text(
        "name: steady-worker\n"
        "stage: implementation\n"
        "scope: project:acme\n"
        "system_prompt: prompts/steady-worker.md\n"
        "allowed_tools: [read_file]\n"
        "max_turns: 20\n"
        "timeout: 600\n",
        encoding="utf-8")
    return tmp_path


# --- the queue: a project and the pending bundle the human is approving ----------


def insert_project(conn, slug: str = SLUG) -> int:
    """One project row, written as the owner: a fixture, not the act under test."""
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo, protected_paths)"
        " VALUES (%s, 'tommy', %s, '{}') RETURNING id",
        (slug, f"{slug}-repo")).fetchone()[0]
    conn.commit()
    return project_id


def file_bundle(conn, bundle: dict | None = None, *, state: str = "pending") -> int:
    """The row the Planner filed, written as the owner (a fixture).

    An approval reads the row by the bundle's name; the row is the proposal the
    human is deciding, not something ``approve()`` creates.
    """
    bundle = dict(bundle or BUNDLE)
    row = conn.execute(
        "INSERT INTO worker_proposals (name, scope, stage, stages, prompt_text,"
        " allowed_tools, max_turns, timeout, skills, state, created_by)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'planner') RETURNING id",
        (bundle["name"], bundle["scope"], bundle["stage"], bundle["stages"],
         bundle["prompt_text"], bundle["allowed_tools"], bundle["max_turns"],
         bundle["timeout"], json.dumps(bundle["skills"]), state)).fetchone()[0]
    conn.commit()
    return row


@pytest.fixture
def filed(conn):
    """A project and the pending bundle in it, filed as the Planner would have."""
    project_id = insert_project(conn)
    file_bundle(conn)
    return project_id


def state_of(conn, name: str = NAME) -> str:
    return conn.execute("SELECT state FROM worker_proposals WHERE name = %s",
                        (name,)).fetchone()[0]


def snapshot(directory: Path) -> dict[str, bytes]:
    """Every file under ``directory`` with its bytes: what "unchanged" means."""
    return {str(path.relative_to(directory)): path.read_bytes()
            for path in sorted(directory.rglob("*")) if path.is_file()}


# --- 1. the write: atomic, and refused rather than half-done ----------------------


def test_a_failed_replace_leaves_the_old_files_intact(root, conn, filed, monkeypatch):
    """The atomic-write pattern: a temp file in the directory, then ``os.replace``.

    The crash is injected into the first ``os.replace``. The tree the approval
    found is byte for byte the tree it leaves, no half-written file appears, and
    the queue is rolled back: the bundle is still pending and no skill proposal
    was filed.
    """
    profiles_before = snapshot(root / "profiles")
    prompts_before = snapshot(root / "prompts")

    def refuse(source, target):
        raise OSError("the disk is full")

    monkeypatch.setattr(worker_proposals.os, "replace", refuse)

    with pytest.raises(OSError):
        worker_proposals.approve(dict(BUNDLE), conn=conn, root=root, actor=ACTOR)

    assert snapshot(root / "profiles") == profiles_before
    assert snapshot(root / "prompts") == prompts_before
    assert not (root / "profiles" / f"{NAME}.yaml").exists()
    assert not (root / "prompts" / f"{NAME}.md").exists()
    # No temporary file survived the failure.
    assert not [path for path in root.rglob("*") if path.name.endswith(".tmp")]
    # And the queue's half did not land either.
    assert state_of(conn) == "pending"
    assert conn.execute("SELECT count(*) FROM skill_proposals").fetchone()[0] == 0


def test_the_write_goes_through_a_temp_file_then_os_replace(root, conn, filed,
                                                            monkeypatch):
    """The pattern, observed: two replaces, each from the target's own directory."""
    seen = []
    real = worker_proposals.os.replace

    def spy(source, target):
        seen.append((Path(source), Path(target)))
        return real(source, target)

    monkeypatch.setattr(worker_proposals.os, "replace", spy)
    worker_proposals.approve(dict(BUNDLE), conn=conn, root=root, actor=ACTOR)

    targets = {target: source for source, target in seen}
    prompt = root / "prompts" / f"{NAME}.md"
    profile = root / "profiles" / f"{NAME}.yaml"
    assert set(targets) == {prompt, profile}, targets
    for target, source in targets.items():
        assert source.parent == target.parent, (source, target)
        assert source != target
        assert not source.exists(), "the temporary file is gone after the replace"


def test_the_written_profile_validates_and_holds_the_six_fields_plus_two(root, conn,
                                                                        filed):
    """The bundle was valid when filed; the file it becomes is valid now.

    The profile is the six required fields plus the bundle's
    ``scope`` and ``stages`` — the shape the validator accepts — and nothing
    else. ``profiles.validate`` is the one validator the builder and the editor
    share, so the proof is that it accepts the file as written.
    """
    answer = worker_proposals.approve(dict(BUNDLE), conn=conn, root=root,
                                      actor=ACTOR)

    path = root / "profiles" / f"{NAME}.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert set(data) == set(profiles.REQUIRED) | {"scope", "stages"}, data
    assert data["scope"] == SCOPE
    assert data["stages"] == ["implementation", "report"]
    assert data["system_prompt"] == f"prompts/{NAME}.md"
    assert (root / data["system_prompt"]).read_text(encoding="utf-8") \
        == BUNDLE["prompt_text"]

    validated = profiles.validate(data, root=root)   # raises if it is not a profile
    assert validated["name"] == NAME
    assert validated["scope"] == SCOPE
    assert profiles.load_profile(path, root=root)["stage"] == "implementation"

    assert answer["profile"] == f"profiles/{NAME}.yaml"
    assert answer["prompt"] == f"prompts/{NAME}.md"


@pytest.mark.parametrize("changes,sentence", [
    ({"scope": "global"}, "must be project:<kebab-slug>"),
    ({"scope": None}, "declares no scope and is not a shipped built-in"),
    ({"stages": []}, "must be a non-empty list of Stage types"),
    ({"stage": "test"}, "declares stage 'test' and stages"),
    ({"stages": ["docs"], "stage": "docs"}, "a docs Task"),
])
def test_a_bundle_that_no_longer_validates_is_refused_before_anything_is_written(
        root, conn, filed, changes, sentence):
    """A bundle that was valid when filed and is not now writes no file at all."""
    before = snapshot(root / "profiles"), snapshot(root / "prompts")

    with pytest.raises(worker_proposals.BundleError) as refused:
        worker_proposals.approve(dict(BUNDLE, **changes), conn=conn, root=root,
                                 actor=ACTOR)

    assert sentence in str(refused.value), str(refused.value)
    assert (snapshot(root / "profiles"), snapshot(root / "prompts")) == before
    assert state_of(conn) == "pending"


# --- 2. the skills wait for their own approval -----------------------------------


def test_each_skill_becomes_an_ordinary_pending_proposal_with_its_stages(root, conn,
                                                                        filed):
    """A bundle's skill is a proposal, and it still needs the human.

    Each row is the proposal ``tomsquad_human_propose_skill`` files — the panel's
    own door — with the bundle's text and the Stage types the document declares.
    Nothing is approved, so no skill version exists and no briefing carries one.
    """
    answer = worker_proposals.approve(dict(BUNDLE), conn=conn, root=root,
                                      actor=ACTOR)

    rows = conn.execute(
        "SELECT name, state, stages, body, proposed_by FROM skill_proposals"
        " ORDER BY name").fetchall()
    assert [(row[0], row[1]) for row in rows] == [
        ("careful-handling", "pending"), ("small-diffs", "pending")]
    assert rows[0][2] == ["implementation"]
    assert rows[1][2] == ["report"]
    assert rows[0][3] == BUNDLE["skills"][0]["text"]
    assert {row[4] for row in rows} == {ACTOR}

    # The Skills tab's ordinary approval is still what makes a skill load.
    assert conn.execute("SELECT count(*) FROM skill_versions").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM skills").fetchone()[0] == 0
    # The loader carries the claim's pins, and nothing is approved here,
    # so there is nothing for a claim to pin and nothing for an attempt to load.
    assert carry._load_skills(conn, [], filed, "implementation", {}) == ()

    assert [entry["name"] for entry in answer["skills"]] == \
        ["careful-handling", "small-diffs"]
    assert [entry["stages"] for entry in answer["skills"]] == \
        [["implementation"], ["report"]]
    assert all(entry["id"] for entry in answer["skills"])


# --- 3. the endpoint is shown, never written -------------------------------------


def test_the_endpoint_preference_is_recorded_as_shown_and_written_nowhere(root, conn,
                                                                         filed):
    """An endpoint is a deployment value. No file and no setting changes."""
    endpoints_before = snapshot(root / "profiles" / "endpoints")

    answer = worker_proposals.approve(dict(BUNDLE), conn=conn, root=root,
                                      actor=ACTOR)

    assert snapshot(root / "profiles" / "endpoints") == endpoints_before
    assert answer["endpoint"] == "deepseek"
    # The approval record names the part and its outcome, and the preference the
    # human was shown — recorded, and written nowhere.
    approval = conn.execute(
        "SELECT approval FROM worker_proposals WHERE name = %s",
        (NAME,)).fetchone()[0]
    assert approval["endpoint"]["outcome"] == "shown, not written"
    assert approval["endpoint"]["preference"] == "deepseek"
    assert approval["profile"]["outcome"] == "written"
    assert approval["prompt"]["outcome"] == "written"
    assert [entry["outcome"] for entry in approval["skills"]] == \
        ["pending", "pending"]


# --- 4. a name that appeared since filing ----------------------------------------


def test_a_name_that_appeared_since_filing_is_refused_and_the_bundle_stays_pending(
        root, conn, filed):
    """Boundaries: a collision is refused by name and writes nothing.

    The profile that appears is a *hand-written* one with the bundle's future
    name; approving over it would silently rewrite what the human wrote.
    """
    (root / "prompts" / "appeared.md").write_text("A human wrote this.\n",
                                                 encoding="utf-8")
    appeared = root / "profiles" / f"{NAME}.yaml"
    appeared.write_text(
        "name: cautious-builder\n"
        "stage: implementation\n"
        "scope: project:acme\n"
        "system_prompt: prompts/appeared.md\n"
        "allowed_tools: [read_file]\n"
        "max_turns: 20\n"
        "timeout: 600\n",
        encoding="utf-8")
    before = snapshot(root / "profiles")

    with pytest.raises(worker_proposals.BundleError) as refused:
        worker_proposals.approve(dict(BUNDLE), conn=conn, root=root, actor=ACTOR)

    said = str(refused.value)
    assert NAME in said, said
    assert "profile" in said.lower(), said
    assert snapshot(root / "profiles") == before
    assert state_of(conn) == "pending"
    assert conn.execute("SELECT count(*) FROM skill_proposals").fetchone()[0] == 0


def test_a_name_that_shadows_a_built_in_is_refused_and_the_bundle_stays_pending(
        root, conn):
    """A bundle never takes a shipped profile's name; the row is evidence."""
    builtin = profiles.BUILTIN_PROFILES[0]
    bundle = dict(BUNDLE, name=builtin)
    file_bundle(conn, bundle)

    with pytest.raises(worker_proposals.BundleError) as refused:
        worker_proposals.approve(bundle, conn=conn, root=root, actor=ACTOR)

    said = str(refused.value)
    assert builtin in said and "built-in" in said.lower(), said
    assert state_of(conn, builtin) == "pending"
    assert not (root / "profiles" / f"{builtin}.yaml").exists()


# --- 5. only the panel's role may execute the approval function ------------------


def test_only_the_panels_role_may_execute_the_approval_function(conn):
    """The rule is proved by connecting as each forbidden role.

    The function is the human's, so the panel's role executes it and the
    builder's and the Planner's are refused by the database — not by reading the
    migration, and not by connecting as the owner.
    """
    filed_id = file_bundle(conn)
    parts = json.dumps({"profile": {"outcome": "written"}})

    for role in ("tomsquad_builder", "tomsquad_planner"):
        conn.rollback()
        conn.execute(f"SET ROLE {role}")
        try:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(
                    "SELECT tomsquad_approve_worker(%s, %s::jsonb, %s)",
                    (filed_id, parts, ACTOR))
        finally:
            conn.rollback()
            conn.execute("RESET ROLE")
            conn.rollback()

    conn.execute("SET ROLE tomsquad_panel")
    try:
        returned = conn.execute(
            "SELECT tomsquad_approve_worker(%s, %s::jsonb, %s)",
            (filed_id, parts, ACTOR)).fetchone()[0]
        assert returned is True
        decided = conn.execute(
            "SELECT state, decided_by, approval FROM worker_proposals"
            " WHERE id = %s", (filed_id,)).fetchone()
        assert decided[0] == "approved"
        assert decided[1] == ACTOR
        assert decided[2]["profile"]["outcome"] == "written"
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")
        conn.rollback()


# --- 6. no binding rule: the profile is a profile, and the briefing is the same ---


PLAN = {
    "acceptance": "python3 -m pytest -q --junitxml=$TOMSQUAD_JUNIT tests",
    "stages": [{"id": 1, "ordinal": 1, "type": "implementation", "workers": [
        {"id": 11, "ordinal": 1, "profile": NAME, "paths": ["src/thing.py"]}]}],
}
TASK = {"id": 7, "title": "Add the thing", "body": "Implement add().\n"}


def test_the_profile_gains_no_binding_rules_and_its_briefing_is_byte_identical(
        root, conn, filed):
    """The generated worker view is binding; this profile adds none.

    The written file carries the six required fields, its scope and its stages —
    no rule text, no extra key — and the briefing a Task for it renders is byte
    for byte the one an equivalent hand-written profile produces.
    """
    worker_proposals.approve(dict(BUNDLE), conn=conn, root=root, actor=ACTOR)

    path = root / "profiles" / f"{NAME}.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert set(data) == set(profiles.REQUIRED) | {"scope", "stages"}
    for key in profiles.REQUIRED:
        assert data[key] is not None, key

    # The prompt is read from disk by `briefing.prompt_bytes`; an absolute path
    # is what a tmp tree needs, and both profiles use the same prompt's bytes.
    written = dict(profiles.validate(data, root=root),
                   system_prompt=str(root / "prompts" / f"{NAME}.md"))
    hand_written = dict(written, name="a-hand-written-profile")

    stage = PLAN["stages"][0]
    worker = stage["workers"][0]
    from_written = briefing.worker_briefing(
        TASK, PLAN, stage, worker, profile=written)
    from_hand = briefing.worker_briefing(
        TASK, PLAN, stage, worker, profile=hand_written)

    assert from_written == from_hand
    # ... and the bundle's own name and scope are the only difference: no binding
    # rule was written into the profile's text.
    assert "binding" not in path.read_text(encoding="utf-8").lower()
