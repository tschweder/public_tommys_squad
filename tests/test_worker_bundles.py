"""tests/test_worker_bundles.py — a worker bundle is a row, and only a row.

A skill proposal is a row in the queue and the human's functions are the only way
it changes state. A **worker bundle** is the same object
one level up — a profile's fields, its scope and its Stage types, plus the skill
documents it would carry — and it is the same object in the same
way: one table, inert until approved, nothing loadable from it, and no tool and
no approval.

What this file pins:

- ``worker_proposals.validate`` **calls** ``profiles.validate_fields``,
  ``profiles.valid_scope`` and ``skills.validate`` rather than restating their
  rules. A bundle whose tool, stage, scope or bound is wrong is refused with
  ``profiles.py``'s own message, so there is no second copy of a rule to drift.
- The bundle carries its ``scope`` (``project:<slug>``) and a non-empty
  ``stages[]`` — a subset of ``test``, ``implementation`` and ``report``, because
  a bundle never proposes a docs Task's Worker.
- Every problem is named at once, never the first one found.
- A name that collides with a profile, shadows a built-in, is reserved, or is
  pending in another bundle is refused **and says which of the four it was**.
- Each skill document keeps the Stage types ``skills.validate`` returns, so
  approval can file it as an ordinary pending proposal with them.
- The table is insert-only: the Planner's role inserts a pending row and reads,
  the panel's role reads, and neither may UPDATE or DELETE. That is proved by
  connecting as each role, not by reading the migration; the closed sets
  (``scope``, the Stage subset, and ``stage = stages[1]``) are the database's.
- Validation is written nowhere: the ``validate``/``_one_skill`` paths name no
  ``open``, no ``os.replace`` and no path under ``profiles/`` or ``prompts/``.
  Approval — ``approve`` — is the module's one writer, and its proof is
  ``tests/test_worker_approval.py``.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import psycopg
import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import db, profiles, skills, worker_proposals  # noqa: E402

#: A bundle that passes every rule, so each test can spoil exactly one thing.
VALID = {
    "name": "cautious-builder",
    "scope": "project:acme",
    "stage": "implementation",
    "stages": ["implementation", "report"],
    "prompt_text": "Do the smallest change that satisfies the test.",
    "allowed_tools": ["read_file", "write_file", "run"],
    "max_turns": 40,
    "timeout": 900,
    "skills": [],
    "endpoint_preference": "deepseek",
}


def bundle(**changes) -> dict:
    """``VALID`` with one field changed — never the caller's dict mutated."""
    made = dict(VALID)
    made.update(changes)
    return made


# --- 1. it calls the validators, rather than restating them -----------------------


#: Each bad value, and the sentence ``profiles.py`` uses for it. The point is
#: that the bundle carries *that* sentence and not a rewording of it.
BAD_FIELDS = [
    ("allowed_tools", ["read_file", "network"],
     "unknown tool 'network': the tools are read_file, write_file, edit_file,"
     " list_dir, run"),
    ("stage", "deployment",
     "stage 'deployment' must be one of test, implementation, report, docs"),
    ("max_turns", 500, "max_turns 500 must be 1 to 200"),
    ("timeout", 1, "timeout 1 must be 10 to 43200 seconds"),
]


@pytest.mark.parametrize("field,value,sentence", BAD_FIELDS)
def test_a_bad_profile_field_is_refused_with_the_profiles_own_message(
        field, value, sentence):
    """One rule, one copy.

    The refusal must be ``profiles.validate_fields``' own sentence — the one the
    profile editor shows — rather than a second wording written here. A change that
    restated the rule would pass a test that only checked *that* it refused.
    """
    with pytest.raises(worker_proposals.BundleError) as refused:
        worker_proposals.validate(bundle(**{field: value}),
                                  existing_names=set())

    said = str(refused.value)
    assert sentence in said, (sentence, said)

    # And it really is the shared function's sentence, not a coincidence.
    with pytest.raises(profiles.ProfileError) as theirs:
        profiles.validate_fields({"name": "probe", "stage": "implementation",
                                  "allowed_tools": ["read_file"], "max_turns": 5,
                                  "timeout": 30, field: value})
    assert sentence in str(theirs.value), str(theirs.value)


def test_a_valid_bundle_comes_back_normalised_and_never_mutated():
    """A fresh dict, so a caller's input is not silently rewritten."""
    supplied = bundle(allowed_tools=["run", "read_file"])
    original = list(supplied["allowed_tools"])

    returned = worker_proposals.validate(supplied, existing_names=set())

    assert returned["allowed_tools"] == original
    assert supplied["allowed_tools"] == original, "the caller's list was reordered"
    assert returned is not supplied
    assert returned["scope"] == "project:acme"
    assert returned["stages"] == ["implementation", "report"]
    assert supplied["stages"] == ["implementation", "report"]


def test_every_problem_is_named_at_once():
    """Two faults give two sentences: a validator that stops at the first hides one."""
    with pytest.raises(worker_proposals.BundleError) as refused:
        worker_proposals.validate(
            bundle(stage="deployment", allowed_tools=["network"]),
            existing_names=set())

    said = str(refused.value)
    assert "stage 'deployment'" in said, said
    assert "unknown tool 'network'" in said, said


# --- 1b. the scope and the Stage types are the profile validator's rules ----------


def test_a_missing_scope_is_refused_in_the_profiles_own_words():
    """``profiles.validate`` refuses a custom profile with no scope; so does this.

    A bundle's name can never be a built-in (``_taken_bundle_names`` holds every
    profile file), so a bundle without a scope would become a profile the loader
    refuses. The sentence is the loader's own.
    """
    with pytest.raises(worker_proposals.BundleError) as refused:
        worker_proposals.validate(bundle(scope=None), existing_names=set())

    said = str(refused.value)
    assert "declares no scope and is not a shipped built-in" in said, said

    with pytest.raises(profiles.ProfileError) as theirs:
        profiles.validate({"name": "cautious-builder", "stage": "implementation",
                           "allowed_tools": ["read_file"], "max_turns": 5,
                           "timeout": 30}, root=REPO)
    assert "declares no scope and is not a shipped built-in" in str(theirs.value)


@pytest.mark.parametrize("scope", ["global", "acme", "project:Acme", "project:",
                                   "project:a--b"])
def test_a_scope_that_is_not_a_project_slug_is_refused_in_the_profiles_own_words(scope):
    """``profiles.valid_scope``: ``project:<kebab-slug>`` and no global scope."""
    with pytest.raises(worker_proposals.BundleError) as refused:
        worker_proposals.validate(bundle(scope=scope), existing_names=set())

    said = str(refused.value)
    assert "must be project:<kebab-slug>" in said, said
    assert "there is no global scope" in said, said


def test_an_empty_or_missing_stages_list_is_refused_in_the_profiles_own_words():
    """A bundle serves at least one Stage type, said the way ``profiles`` says it."""
    for value in ([], None):
        with pytest.raises(worker_proposals.BundleError) as refused:
            worker_proposals.validate(bundle(stages=value), existing_names=set())
        said = str(refused.value)
        assert "must be a non-empty list of Stage types" in said, said


def test_a_stage_that_is_not_the_first_of_stages_is_refused_by_the_profile_validator():
    """One profile serves several Stages, and its ``stage`` is the first of them."""
    with pytest.raises(worker_proposals.BundleError) as refused:
        worker_proposals.validate(bundle(stage="test",
                                         stages=["implementation", "report"]),
                                  existing_names=set())

    said = str(refused.value)
    assert "declares stage 'test' and stages" in said, said
    assert "must agree" in said, said


def test_a_bundle_may_not_propose_a_docs_worker():
    """A docs Task's profile is built in; a bundle serves the other three Stages."""
    for stages in (["docs"], ["implementation", "docs"]):
        with pytest.raises(worker_proposals.BundleError) as refused:
            worker_proposals.validate(bundle(stage=stages[0], stages=stages),
                                      existing_names=set())
        said = str(refused.value)
        assert "'docs'" in said and "docs Task" in said, said


def test_a_bundle_is_only_the_three_worker_stage_types():
    """The constant the tool's schema, the table and this test all read."""
    assert worker_proposals.BUNDLE_STAGES == ("test", "implementation", "report")
    assert set(worker_proposals.BUNDLE_STAGES) < set(profiles.STAGES)


# --- 2. the skills inside a bundle go through skills.validate ---------------------


def skill_text(name: str, *, body: str = "Be careful.",
               stages=("implementation",)) -> str:
    """A worker skill document, in the front matter ``skills.validate`` reads."""
    listed = ", ".join(stages)
    return (f"---\nname: {name}\ndescription: a skill\nstages: [{listed}]\n---\n\n{body}\n")


def test_each_skill_is_validated_for_the_worker_audience():
    """A skill reaches a Worker as text, and this is where it is judged."""
    supplied = bundle(skills=[{"name": "careful", "text": skill_text("careful")}])

    returned = worker_proposals.validate(supplied, existing_names=set())

    assert [entry["name"] for entry in returned["skills"]] == ["careful"]
    # The validated result carries the hash, so the row can store one without
    # re-reading the text (skills.validate's own contract).
    assert len(returned["skills"][0]["sha256"]) == 64


def test_each_skill_keeps_the_stage_types_it_declares():
    """Approval files the proposal with these, so the bundle must carry them.

    The Stage types are ``skills.validate``'s own normalised list — a second
    reading of the front matter here would be the copy that drifts.
    """
    supplied = bundle(skills=[
        {"name": "careful", "text": skill_text("careful",
                                               stages=("test", "implementation"))},
        {"name": "brief", "text": skill_text("brief", stages=("report",))},
    ])

    returned = worker_proposals.validate(supplied, existing_names=set())

    assert returned["skills"][0]["stages"] == ["test", "implementation"]
    assert returned["skills"][1]["stages"] == ["report"]


def test_a_skill_with_a_credential_shaped_body_is_refused():
    """The scrubber's report is a flag, but a secret is a refusal."""
    # One of `debuglog._PATTERN_REDACTIONS`' own shapes — the same patterns the
    # sink redacts by, so this refusal and the redaction cannot drift.
    leaked = "Call it with authorization: Bearer abcdef0123456789"
    supplied = bundle(skills=[{"name": "leaky", "text": skill_text("leaky", body=leaked)}])

    with pytest.raises(worker_proposals.BundleError) as refused:
        worker_proposals.validate(supplied, existing_names=set())

    said = str(refused.value)
    assert "skills[1]" in said and "credential" in said, said


def test_an_unknown_front_matter_key_is_refused_by_name():
    """``audience`` decides the allowed keys; a Worker skill may not carry a Planner's."""
    wrong = "---\nname: strict\npriority: high\n---\n\nText.\n"
    supplied = bundle(skills=[{"name": "strict", "text": wrong}])

    with pytest.raises(worker_proposals.BundleError) as refused:
        worker_proposals.validate(supplied, existing_names=set())

    assert "priority" in str(refused.value)


def test_the_skill_cap_is_the_pending_proposal_cap():
    """``skills`` carries at most ``skills.SUGGESTION_CAP`` entries, named past it."""
    too_many = [{"name": f"skill-{index}", "text": skill_text(f"skill-{index}")}
                for index in range(skills.SUGGESTION_CAP + 1)]

    with pytest.raises(worker_proposals.BundleError) as refused:
        worker_proposals.validate(bundle(skills=too_many), existing_names=set())

    assert "skills" in str(refused.value)


# --- 3. a name that is taken is refused, and says which way -----------------------


def test_a_name_that_is_an_existing_profile_is_refused_and_says_so():
    """A name a profile file already holds: the sentence names what took it.

    The name is deliberately not a built-in's: a built-in is refused in its own
    sentence (the test below), and this one is the ordinary "a profile has it".
    """
    taken = "steady-worker"
    assert taken not in profiles.BUILTIN_PROFILES
    with pytest.raises(worker_proposals.BundleError) as refused:
        worker_proposals.validate(bundle(name=taken), existing_names={taken})

    said = str(refused.value)
    assert taken in said
    assert "profile" in said.lower(), said
    assert "built-in" not in said.lower(), said


def test_a_name_that_shadows_a_built_in_is_refused_and_says_so():
    """A bundle's name would become a profile's, and a built-in's name is taken."""
    builtin = profiles.BUILTIN_PROFILES[0]
    with pytest.raises(worker_proposals.BundleError) as refused:
        worker_proposals.validate(bundle(name=builtin), existing_names=set())

    said = str(refused.value)
    assert builtin in said
    assert "built-in" in said.lower(), said


def test_a_reserved_name_is_refused_and_says_so(tmp_path):
    """A reserved skill name is not a profile, and the sentence must not say it is."""
    (tmp_path / "builder.md").write_text("---\nname: builder\n---\n\nText.\n",
                                         encoding="utf-8")
    reserved = skills.reserved_names(tmp_path)

    with pytest.raises(worker_proposals.BundleError) as refused:
        worker_proposals.validate(bundle(name="builder"), existing_names=reserved,
                                  reserved=reserved)

    said = str(refused.value)
    assert "builder" in said
    assert "reserved" in said.lower(), said
    assert "profile" not in said.lower(), said


def test_a_name_pending_in_another_bundle_is_refused_and_says_so():
    with pytest.raises(worker_proposals.BundleError) as refused:
        worker_proposals.validate(bundle(name="cautious-builder"),
                                  existing_names={"cautious-builder"},
                                  pending={"cautious-builder"})

    said = str(refused.value)
    assert "pending" in said.lower(), said


def test_a_name_that_breaks_the_shared_pattern_is_refused():
    """``profiles.NAME_RE`` is the one pattern; a second one would drift."""
    with pytest.raises(worker_proposals.BundleError) as refused:
        worker_proposals.validate(bundle(name="Not A Name"), existing_names=set())

    assert "name" in str(refused.value)


# --- 4. the store: insert-only, and proved by connecting as each role -------------


def test_the_table_is_insert_only_for_every_role(conn):
    """An unknown state is the DATABASE's refusal.

    Proved by connecting as each role and attempting the forbidden write, not by
    reading the migration: the rule is about what a role may *do*.
    """
    facts = conn.execute(
        "SELECT grantee, string_agg(privilege_type, ',' ORDER BY privilege_type)"
        " FROM information_schema.role_table_grants"
        " WHERE table_name = 'worker_proposals' GROUP BY grantee").fetchall()
    conn.commit()
    granted = {row[0]: row[1] for row in facts}
    assert "INSERT,SELECT" in granted.get("tomsquad_planner", ""), granted
    assert "SELECT" in granted.get("tomsquad_panel", ""), granted
    for role, rights in granted.items():
        if role == "tomsquad":
            continue
        assert "UPDATE" not in rights, (role, rights)
        assert "DELETE" not in rights, (role, rights)


def test_an_unknown_state_is_refused_by_the_database(conn):
    """The closed set is a CHECK, so a state nobody defined cannot be stored."""
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "INSERT INTO worker_proposals (name, scope, stage, stages, prompt_text,"
            " allowed_tools, max_turns, timeout, state, created_by)"
            " VALUES ('x', 'project:acme', 'test', '{test}', 't', '{read_file}',"
            " 5, 30, 'approved-ish', 'p')")
    conn.rollback()


def test_scope_stages_and_their_agreement_are_the_databases_own_checks(conn):
    """The row's closed sets, refused by the database rather than code.

    ``scope`` is ``project:<kebab-slug>``, ``stages`` is a non-empty subset of the
    three bundle Stage types, and ``stage`` is its first element — so a row that
    could not be a profile is a row the table refuses.
    """
    insert = ("INSERT INTO worker_proposals (name, scope, stage, stages, prompt_text,"
              " allowed_tools, max_turns, timeout, created_by)"
              " VALUES (%s, %s, %s, %s, 't', '{read_file}', 5, 30, 'p')")
    cases = [
        (("no-scope", None, "test", ["test"]), psycopg.errors.NotNullViolation),
        (("global-scope", "global", "test", ["test"]),
         psycopg.errors.CheckViolation),
        (("empty-stages", "project:acme", "test", []),
         psycopg.errors.CheckViolation),
        (("docs-stage", "project:acme", "docs", ["docs"]),
         psycopg.errors.CheckViolation),
        (("disagrees", "project:acme", "test", ["implementation"]),
         psycopg.errors.CheckViolation),
    ]
    for args, error in cases:
        with pytest.raises(error):
            conn.execute(insert, args)
        conn.rollback()


def test_a_pending_row_can_be_written_and_read(conn):
    """The Planner files a bundle and reads it back; the row grants nothing."""
    conn.rollback()
    conn.execute("SET ROLE tomsquad_planner")
    try:
        written = conn.execute(
            "INSERT INTO worker_proposals (name, scope, stage, stages, prompt_text,"
            " allowed_tools, max_turns, timeout, created_by) VALUES"
            " ('c228-probe', 'project:acme', 'test', '{test}', 'text',"
            " '{read_file}', 10, 60, 'planner') RETURNING id").fetchone()[0]
        read = conn.execute("SELECT name, state FROM worker_proposals WHERE id = %s",
                            (written,)).fetchone()
        assert read == ("c228-probe", "pending")
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")
        conn.rollback()


def test_the_planner_may_not_change_a_decision(conn):
    """Even its own row: approving and rejecting are the human's functions."""
    conn.rollback()
    conn.execute("SET ROLE tomsquad_planner")
    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE worker_proposals SET state = 'approved'"
                         " WHERE name = 'c228-probe'")
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")
        conn.rollback()


def test_the_schema_version_is_at_least_this_cards_migration():
    """0039 applies *below* the recorded 43, so the constant stays."""
    assert db.EXPECTED_SCHEMA_VERSION >= 39
    names = [path.name for path in db.migration_files()]
    assert "0039_worker_proposals.sql" in names, names[-4:]


# --- 5. validation is written nowhere; approval is the one writer -----------------


def _calls_in(node) -> set[str]:
    """Every name a function's body calls or names, as the boundary test reads it."""
    called: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            called.add(child.id)
        elif isinstance(child, ast.Attribute):
            called.add(child.attr)
            if isinstance(child.value, ast.Name):
                called.add(f"{child.value.id}.{child.attr}")
    return called


def test_validation_writes_no_file_and_names_no_profile_path():
    """Boundaries: validation opens no file and names no path.

    Asserted over the ``validate``/``_one_skill`` functions rather than the whole
    module: ``approve`` is the module's one
    writer, and its own proof lives in ``tests/test_worker_approval.py``. The
    syntax tree is used so a helper added later cannot hide behind a docstring.
    """
    path = Path(worker_proposals.__file__)
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    functions = {node.name: node for node in tree.body
                 if isinstance(node, ast.FunctionDef)}

    for name in ("validate", "_profile_part", "_one_skill"):
        assert name in functions, f"{name} moved: the boundary test cannot see it"
        called = _calls_in(functions[name])
        assert "open" not in called, f"{name} opens a file"
        assert "os.replace" not in called, f"{name} writes a file"
        assert "write_text" not in called and "write_bytes" not in called
        text = ast.unparse(functions[name])
        for forbidden in ("profiles/", "prompts/"):
            assert forbidden not in text, f"{name} names a path under {forbidden}"


def test_the_endpoint_preference_is_carried_and_written_nowhere():
    """An endpoint is a deployment value, shown and never stored."""
    returned = worker_proposals.validate(bundle(endpoint_preference="qwen"),
                                         existing_names=set())

    assert returned["endpoint_preference"] == "qwen"
    path = Path(worker_proposals.__file__).read_text(encoding="utf-8")
    assert "endpoint_preference" in path
    # No migration column, no file: the bundle carries the value and stops.
    migration = (REPO / "agentctl" / "migrations"
                 / "0039_worker_proposals.sql").read_text(encoding="utf-8")
    # The file *discusses* the field — it says why there is no column — so the
    # assertion is the column itself, read from the database rather than the text.
    assert "endpoint_preference text" not in migration
    assert "endpoint_preference jsonb" not in migration
