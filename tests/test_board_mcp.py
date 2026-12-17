"""tests/test_board_mcp.py — the board MCP server.

The Planner reaches the board only through MCP. ``board_mcp``
speaks newline-delimited JSON-RPC 2.0 over stdio, exposes exactly nine
tools — ``create_task``, ``link_blocking``, ``board_status``,
``skill_suggestions``, ``propose_skill``, ``architecture``,
``lessons`` and the exchange's
``board_messages`` and ``send_message`` — and connects
with the Planner's database role, which can create parked Tasks, link them
and file skill proposals, and nothing else. No tool
releases, requeues, cancels or changes a Task's state, none reads Forgejo,
and neither skill tool approves anything, edits an approved skill or writes
a file: the Planner proposes and only the human decides.

Covers ``stages.validate_plan``, ``board_mcp.handle`` against a
connection that ran ``SET ROLE tomsquad_planner`` on ``fresh_db``, and the
real stdio transport in a subprocess with no database configured.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import (board_mcp, config, debuglog, planner_tools, profiles,
                      skills, stages, worker_registry)  # noqa: E402

PROFILES = ROOT / "profiles"

ACCEPTANCE = "python3 -m pytest --junitxml=$TOMSQUAD_JUNIT tests/test_thing.py"

TOOL_NAMES = {"create_task", "preview_task", "create_plan", "update_parked_task",
              "withdraw_parked_task", "link_blocking", "unlink_blocking",
              "board_status", "skill_suggestions", "propose_skill", "propose_worker",
              "propose_setting", "architecture", "code_graph", "lessons",
              "list_projects", "get_task", "project_outline", "read_file",
              "probe_acceptance", "propose_decision", "board_messages",
              "send_message"}

# The reserved-name root the deployed server reads (the read-only
# mount of the Manager Repo's own skills).
MANAGER_SKILLS_MOUNT = "/srv/skills/manager"

BODY = "Run the gate before you push.\n"


@pytest.fixture(autouse=True)
def _reset_sink():
    """The event sink is process-wide: start and end every test pristine."""
    debuglog._reset_state()
    yield
    debuglog._reset_state()


# ---------------------------------------------------------------------------
# Helpers


def a_plan() -> list[dict]:
    """A valid Task plan: test, implementation, report, in order."""
    return [
        {"type": "test", "workers": [
            {"profile": "testwriter", "paths": ["tests/test_thing.py"]}]},
        {"type": "implementation", "workers": [
            {"profile": "implementer-small", "paths": ["src/thing.py"]}]},
        {"type": "report", "workers": [
            {"profile": "reporter", "paths": []}]},
    ]


def an_intent(**overrides) -> dict:
    """A code Task's intent, as ``create_task`` takes it.

    The same Task ``a_plan()`` hand-assembles: one test Worker owning
    ``tests/test_thing.py``, one implementation Worker owning ``src/thing.py`` and
    one Reporter.
    """
    intent = {
        "project": "board-create",
        "title": "Ship the thing",
        "goal": "what the Task must achieve",
        "acceptance_criteria": ["the criterion the change must meet"],
        "test_paths": ["tests/test_thing.py"],
        "impl_paths": ["src/thing.py"],
        "acceptance": ACCEPTANCE,
    }
    intent.update(overrides)
    return intent


def call(factory, tool: str, **args) -> dict:
    """One tools/call, returning the JSON-RPC ``result`` object."""
    response = board_mcp.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": tool, "arguments": args}},
        factory,
    )
    return response["result"]


def text_of(result: dict) -> str:
    return result["content"][0]["text"]


def no_database():
    raise AssertionError("this request must not touch the database")


def planner_factory(conn):
    """A connection factory that re-applies the Planner's role per call.

    ``SET ROLE`` is transactional, so a rollback (which the server performs
    when a tool raises) reverts it; re-installing it before every call keeps
    each tool call exercising the Planner's role rather than the owner's.
    """

    def factory():
        conn.rollback()
        conn.execute("SET ROLE tomsquad_planner")
        conn.commit()
        return conn

    return factory


def as_owner(conn) -> None:
    conn.rollback()
    conn.execute("RESET ROLE")
    conn.commit()


def make_project(conn, slug: str) -> int:
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s) RETURNING id",
        (slug, f"{slug}-repo"),
    ).fetchone()[0]
    conn.commit()
    return project_id


def make_task(conn, project_id: int, title: str, *, state: str = "parked",
              failure_reason: str | None = None, pr_url: str | None = None) -> int:
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state,"
        " failure_reason, pr_url)"
        " VALUES (%s, %s, 'acceptance', 'tommy', %s, %s, %s) RETURNING id",
        (project_id, title, state, failure_reason, pr_url),
    ).fetchone()[0]
    conn.commit()
    return task_id


# Helpers: seeded rows are written as the owner, the tool calls run as the
# Planner's role, and every decision below is the panel role's.


def an_open_suggestion(conn, slug: str, *, signature: str = "alpha:gate_repeat:red:boom",
                       kind: str = "gate_repeat", audience: str = "worker",
                       scope: str = "project", occurrences: int = 1,
                       evidence: dict | None = None) -> int:
    """One open Skill Suggestion, seeded directly so the read tool has one."""
    suggestion = conn.execute(
        "INSERT INTO skill_suggestions (project_id, kind, signature, audience,"
        " scope, evidence, occurrences, state, raised_by)"
        " VALUES ((SELECT id FROM projects WHERE slug = %s), %s, %s, %s, %s,"
        " %s::jsonb, %s, 'open', 'builder') RETURNING id",
        (slug, kind, signature, audience, scope,
         json.dumps(evidence if evidence is not None else {}), occurrences),
    ).fetchone()[0]
    conn.commit()
    return suggestion


def a_pending_proposal(conn, slug: str, name: str, *, audience: str = "worker",
                       body: str = "draft body") -> int:
    """One pending Skill Proposal, written the way the tool writes it."""
    proposal = conn.execute(
        "INSERT INTO skill_proposals (audience, project_id, name, stages, body,"
        " state, proposed_by)"
        " VALUES (%s, (SELECT id FROM projects WHERE slug = %s), %s,"
        " ARRAY['implementation'], %s, 'pending', 'planner') RETURNING id",
        (audience, slug, name, body),
    ).fetchone()[0]
    conn.commit()
    return proposal


def as_role(conn, role: str, sql: str, params: tuple = ()):
    """One statement as ``role``, committed; the owner again on return."""
    conn.execute("SET ROLE " + role)
    row = conn.execute(sql, params).fetchone()
    conn.commit()
    conn.execute("RESET ROLE")
    conn.commit()
    return row


def a_suppressed_signature(conn, slug: str, signature: str) -> None:
    """Reject a proposal that cited ``signature``: it is suppressed until reopened."""
    suggestion = an_open_suggestion(conn, slug, signature=signature)
    proposal = as_role(
        conn, "tomsquad_planner",
        "SELECT tomsquad_propose_skill(%s, 'worker', 'retry-lesson',"
        " ARRAY['implementation'], 'draft', %s, NULL, 'planner')",
        (slug, suggestion))[0]
    as_role(conn, "tomsquad_panel",
            "SELECT tomsquad_reject_skill(%s, 'not useful yet', 'tommy')", (proposal,))


# ---------------------------------------------------------------------------
# Helpers: the profiles the tools advertise

# The names the Planner invented when no tool told it which exist.
INVENTED_PROFILES = ("engineer", "deepseek", "scout")

# The keywords the harness's schema validator accepted, and the annotations it
# tolerated beside them (its `assertSupportedJsonSchema`). That
# harness is deleted; the subset is kept as a compatibility floor for any MCP client of the
# board server, and a keyword outside it would be refused by a
# client that narrow.
SUPPORTED_KEYWORDS = frozenset({"type", "oneOf", "properties", "required",
                                "additionalProperties", "items", "enum", "const"})
ANNOTATION_KEYWORDS = frozenset({"description", "title", "default", "examples"})
ONE_OF_SIBLINGS = ("properties", "required", "additionalProperties", "items",
                   "enum", "const")
SCHEMA_TYPES = ("object", "array", "string", "number", "integer", "boolean", "null")
SCALAR_TYPES = ("string", "number", "integer", "boolean", "null")


def create_task_schema() -> dict:
    """``create_task``'s inputSchema, read from the real ``tools/list`` answer."""
    response = board_mcp.handle(
        {"jsonrpc": "2.0", "id": 5, "method": "tools/list"}, no_database)
    schemas = {tool["name"]: tool["inputSchema"]
               for tool in response["result"]["tools"]}
    return schemas["create_task"]


def create_task_description() -> str:
    """``create_task``'s description, read from the same ``tools/list`` answer."""
    response = board_mcp.handle(
        {"jsonrpc": "2.0", "id": 5, "method": "tools/list"}, no_database)
    tools = {tool["name"]: tool for tool in response["result"]["tools"]}
    return tools["create_task"]["description"]


def profiles_property() -> dict:
    """``create_task``'s ``profiles`` schema — the profiles that exist."""
    return create_task_schema()["properties"]["profiles"]


def profile_schema_of(stage_type: str) -> dict:
    """One Stage type's ``profile`` schema inside ``profiles``."""
    return profiles_property()["properties"][stage_type]


def schema_enum(node: dict) -> list[str]:
    """A schema node's ``enum``, or an empty list when it declares none."""
    return list(node.get("enum") or [])


def profile_enums() -> dict[str, list[str]]:
    """Every Stage type's allowed profile names, as the schema offers them."""
    return {stage_type: schema_enum(profile_schema_of(stage_type))
            for stage_type in stages.PLAN_STAGE_TYPES}


def walk_schema(node: dict, path: str = "$"):
    """Every schema node under ``node``, with its path, depth-first."""
    yield path, node
    child = node.get("items")
    if isinstance(child, dict):
        yield from walk_schema(child, f"{path}.items")
    for name, sub in (node.get("properties") or {}).items():
        if isinstance(sub, dict):
            yield from walk_schema(sub, f"{path}.properties.{name}")
    for index, branch in enumerate(node.get("oneOf") or []):
        if isinstance(branch, dict):
            yield from walk_schema(branch, f"{path}.oneOf[{index}]")


def example_in(description: str):
    """The worked example a tool description ends with, parsed.

    The description states its example last, as ``Example: <json>``, so a
    Planner reads one value it can copy. The test asserts it is a value the
    validator accepts, which is the only thing that makes it an example.
    """
    marker = "Example: "
    assert marker in description, description
    return json.loads(description.split(marker, 1)[1].strip())


def a_plan_naming(stage_type: str, profile: str) -> list[dict]:
    """A plan naming ``profile`` for ``stage_type``, in a shape the rules allow.

    The report Stage is the single Reporter with at most one cross-check and
    one ``reviewer`` before it, so each of the two is placed where that rule
    allows it and a Reporter is placed everywhere else.
    """
    plan = a_plan()
    for entry in plan:
        if entry["type"] != stage_type:
            continue
        if stage_type != "report":
            entry["workers"] = [{"profile": profile, "paths": ["tests/thing.py"]}]
        elif profile in stages.BEFORE_REPORTER:
            entry["workers"] = [{"profile": profile, "paths": []},
                                {"profile": "reporter", "paths": []}]
        else:
            entry["workers"] = [{"profile": profile, "paths": []}]
    return plan


def validate_plan_accepts(stage_type: str, profile: str) -> bool:
    try:
        stages.validate_plan(a_plan_naming(stage_type, profile), ACCEPTANCE,
                             profiles_dir=PROFILES)
    except stages.StagesError:
        return False
    return True


def profiles_of_each_stage() -> dict[str, list[str]]:
    """The shipped profiles that exist per Stage, by the profile loader's rule.

    This is the ground truth the tools must agree with, and it is deliberately
    a *different* rule from the one the tools derive names with (the shared
    ``profiles.validate`` rather than ``stages.validate_plan``'s per-worker
    check), so the two are cross-checked rather than restated.

    It is the files this repository ships — the ``# audience:`` marker's own
    set — because the project-agnostic ``tools/list`` answer cannot offer a
    human-approved project-scoped custom profile: that profile is offered only
    on a plan that names its project.
    """
    return {stage_type: sorted(profile["name"] for profile in
                               profiles.profiles_for_stage(stage_type, PROFILES)
                               if profiles.has_builtin_marker(profile["path"]))
            for stage_type in stages.PLAN_STAGE_TYPES}


# ---------------------------------------------------------------------------
# validate_plan (the Task plan contract)


def test_a_valid_plan_passes_and_is_normalised():
    plan = a_plan()
    plan[0]["workers"][0]["profile"] = "  testwriter  "
    plan[0]["workers"][0]["paths"] = ["  tests/test_thing.py  "]
    plan[1]["workers"][0]["profile"] = " implementer-small "

    out = stages.validate_plan(plan, f"  {ACCEPTANCE}  ", profiles_dir=PROFILES)

    assert out == a_plan()  # stripped strings, paths as lists, in order
    assert out[0]["workers"][0]["paths"] == ["tests/test_thing.py"]


def _broken_plans():
    """One (label, stages, acceptance) per rule validate_plan must refuse."""
    impl = {"type": "implementation", "workers": [
        {"profile": "implementer-small", "paths": ["src/thing.py"]}]}
    test = {"type": "test", "workers": [
        {"profile": "testwriter", "paths": ["tests/test_thing.py"]}]}
    report = {"type": "report", "workers": [
        {"profile": "reporter", "paths": []}]}

    return [
        ("stages not a list", "not-a-list", ACCEPTANCE),
        ("stages not three", [test, report], ACCEPTANCE),
        ("stages out of order", [impl, test, report], ACCEPTANCE),
        ("stage type unknown", [dict(test, type="lint"), impl, report], ACCEPTANCE),
        ("stage without workers", [dict(test, workers=[]), impl, report], ACCEPTANCE),
        ("stage missing workers", [{"type": "test"}, impl, report], ACCEPTANCE),
        ("test worker without paths",
         [dict(test, workers=[{"profile": "testwriter", "paths": []}]), impl, report],
         ACCEPTANCE),
        ("implementation worker without paths",
         [test, dict(impl, workers=[{"profile": "implementer-small", "paths": []}]), report],
         ACCEPTANCE),
        ("report worker with paths",
         [test, impl, dict(report, workers=[{"profile": "reporter", "paths": ["docs/x.md"]}])],
         ACCEPTANCE),
        # The report Stage is the single Reporter, with at most one
        # reviewer before it.
        ("two Reporters",
         [test, impl, dict(report, workers=[{"profile": "reporter", "paths": []},
                                            {"profile": "reporter", "paths": []}])],
         ACCEPTANCE),
        ("a report stage that ends with a reviewer",
         [test, impl, dict(report, workers=[{"profile": "reviewer", "paths": []}])],
         ACCEPTANCE),
        ("worker without a profile",
         [dict(test, workers=[{"paths": ["tests/test_thing.py"]}]), impl, report], ACCEPTANCE),
        ("path absolute",
         [dict(test, workers=[{"profile": "testwriter", "paths": ["/etc/passwd"]}]), impl, report],
         ACCEPTANCE),
        ("path with ..",
         [dict(test, workers=[{"profile": "testwriter", "paths": ["tests/../etc/passwd"]}]),
          impl, report], ACCEPTANCE),
        ("path under .git/",
         [dict(test, workers=[{"profile": "testwriter", "paths": [".git/config"]}]), impl, report],
         ACCEPTANCE),
        ("path under .tomsquad/",
         [dict(test, workers=[{"profile": "testwriter", "paths": [".tomsquad/note.md"]}]),
          impl, report], ACCEPTANCE),
        ("path under sorry/",
         [dict(test, workers=[{"profile": "testwriter", "paths": ["sorry/reports/1.md"]}]),
          impl, report], ACCEPTANCE),
        ("path owned twice",
         [dict(test, workers=[{"profile": "testwriter", "paths": ["tests/test_thing.py"]},
                              {"profile": "testwriter", "paths": ["tests/test_thing.py"]}]),
          impl, report], ACCEPTANCE),
        ("unknown profile",
         [dict(test, workers=[{"profile": "nobody", "paths": ["tests/test_thing.py"]}]),
          impl, report], ACCEPTANCE),
        ("profile of the wrong stage",
         [dict(test, workers=[{"profile": "implementer-small", "paths": ["tests/test_thing.py"]}]),
          impl, report], ACCEPTANCE),
        ("acceptance empty", a_plan(), "   "),
        ("acceptance without the JUnit path", a_plan(), "python3 -m pytest -q"),
    ]


@pytest.mark.parametrize("label,plan,acceptance", _broken_plans())
def test_each_rule_fails_with_its_own_message(label, plan, acceptance):
    with pytest.raises(stages.StagesError) as caught:
        stages.validate_plan(plan, acceptance, profiles_dir=PROFILES)
    message = str(caught.value)
    assert message.strip(), f"{label}: no message"
    assert "\n" not in message, f"{label}: {message!r} is not one line"


def test_the_refusals_have_distinct_messages():
    messages = set()
    for label, plan, acceptance in _broken_plans():
        with pytest.raises(stages.StagesError) as caught:
            stages.validate_plan(plan, acceptance, profiles_dir=PROFILES)
        messages.add(str(caught.value))
    assert len(messages) == len(_broken_plans()), "two rules share a message"


def test_acceptance_may_use_the_braced_form():
    out = stages.validate_plan(a_plan(), "pytest --junitxml=${TOMSQUAD_JUNIT}", profiles_dir=PROFILES)
    assert len(out) == 3


def test_a_reviewer_may_stand_before_the_reporter():
    """The report Stage holds the single Reporter, optionally preceded by
    one ``reviewer`` Worker; the three-Stage shape is untouched."""
    plan = a_plan()
    plan[2]["workers"] = [{"profile": "reviewer", "paths": []},
                          {"profile": "reporter", "paths": []}]

    out = stages.validate_plan(plan, ACCEPTANCE, profiles_dir=PROFILES)

    assert len(out) == 3
    assert [worker["profile"] for worker in out[2]["workers"]] == [
        "reviewer", "reporter"]
    assert all(worker["paths"] == [] for worker in out[2]["workers"])


# ---------------------------------------------------------------------------
# The protocol (initialize, ping, tools/list) — no database


def test_initialize_echoes_a_known_protocol_version():
    for version in ("2024-11-05", "2025-03-26", "2025-06-18"):
        response = board_mcp.handle(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": version}},
            no_database,
        )
        assert response["result"]["protocolVersion"] == version
        assert response["result"]["serverInfo"]["name"] == "tomsquad-board"


def test_initialize_falls_back_on_an_unknown_protocol_version():
    response = board_mcp.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "1999-01-01"}},
        no_database,
    )
    assert response["result"]["protocolVersion"] == "2025-06-18"


def test_ping_answer_and_notification_silence():
    ping = board_mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "ping"}, no_database)
    assert ping["result"] == {}
    assert board_mcp.handle(
        {"jsonrpc": "2.0", "method": "notifications/initialized"}, no_database
    ) is None


def test_unknown_method_is_32601():
    response = board_mcp.handle({"jsonrpc": "2.0", "id": 3, "method": "resources/list"},
                                no_database)
    assert response["error"]["code"] == -32601


def test_tools_list_names_exactly_the_sixteen_board_tools():
    response = board_mcp.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/list"}, no_database)
    tools = response["result"]["tools"]
    assert {tool["name"] for tool in tools} == TOOL_NAMES
    for tool in tools:
        assert tool["inputSchema"]["type"] == "object"
    schemas = {tool["name"]: tool["inputSchema"] for tool in tools}
    # `kind` picks the Task's shape — a code Task's intent
    # (`goal`, `acceptance_criteria`, `test_paths`, `impl_paths`, `acceptance`)
    # or a docs Task's `body` and `units`. The schema marks what the validation
    # requires of a code Task, the kind a call gets when it names none: the two
    # arguments every Task carries, and the code Task's `goal`.
    assert set(schemas["create_task"]["required"]) == {"project", "title", "goal"}
    assert set(schemas["create_task"]["properties"]) >= {
        "kind", "units", "body", "goal", "acceptance_criteria", "test_paths",
        "impl_paths", "size", "review", "acceptance", "profiles"}
    assert "stages" not in schemas["create_task"]["properties"]
    assert set(schemas["link_blocking"]["required"]) == {"blocked", "blocker"}
    assert schemas["board_status"]["required"] == ["project"]
    # The two skill tools, with their own required arguments.
    assert schemas["skill_suggestions"]["required"] == ["project"]
    assert set(schemas["propose_skill"]["required"]) == {
        "project", "audience", "name", "description", "body"}
    # The read-only architecture tool, whose project is required.
    assert schemas["architecture"]["required"] == ["project"]
    # The read-only lessons tool, whose project is required and whose
    # only other argument is the pass it narrows to.
    assert schemas["lessons"]["required"] == ["project"]
    assert set(schemas["lessons"]["properties"]) == {"project", "pass"}
    # The two reads the Planner was missing. `get_task` takes a Task's id;
    # `list_projects` takes no argument at all, so there is none to get wrong.
    assert schemas["get_task"]["required"] == ["task"]
    assert set(schemas["get_task"]["properties"]) == {"task"}
    assert schemas["list_projects"]["properties"] == {}
    assert not schemas["list_projects"].get("required")


# ---------------------------------------------------------------------------
# The Planner discovers the profiles it may name

# The tools report the Worker profile names: the Planner has no file
# tools, so nothing else can tell it which exist. The enumeration is on
# `create_task`'s `profiles` override, which is where a Task pins them;
# `board_status` reports the same
# names either way.


def test_the_profiles_property_enumerates_exactly_the_profiles_of_each_stage():
    """The schema offers each Stage's own shipped profiles, and nothing else.

    A human-approved project-scoped custom profile is offered only when a plan
    names its project, so this project-agnostic answer's ground truth is the
    shipped set.
    """
    assert set(profile_enums()) == set(stages.PLAN_STAGE_TYPES)

    expected = profiles_of_each_stage()
    for stage_type in stages.PLAN_STAGE_TYPES:
        assert expected[stage_type], f"the repository ships no {stage_type} profile"
        assert sorted(profile_enums()[stage_type]) == expected[stage_type], stage_type


def test_every_enumerated_profile_is_one_the_plan_validator_runs():
    """A name the schema offers is a name `validate_plan` accepts.

    The enumerator applies the validator's own per-worker rule, so the two
    cannot drift: this is the direction that would catch a name the schema
    promises and the Scheduler then refuses.
    """
    for stage_type, names in profile_enums().items():
        for name in names:
            assert validate_plan_accepts(stage_type, name), (stage_type, name)


def test_a_profile_of_another_stage_is_offered_for_no_stage_and_is_refused():
    """The rule is per Stage, which is what a flat enum could not state."""
    enums = profile_enums()
    for name in ("reporter", "reporter-small", "reviewer"):
        assert name not in enums["test"]
        assert name not in enums["implementation"]
    assert "testwriter" not in enums["report"]
    assert "implementer-small" not in enums["test"]
    assert not validate_plan_accepts("test", "reporter")


def test_the_names_the_planner_invented_are_offered_nowhere_and_still_refused():
    """The invented names: in no enum, and refused with the validator's own text."""
    offered = {name for names in profile_enums().values() for name in names}
    for name in INVENTED_PROFILES:
        assert name not in offered
        for stage_type in stages.PLAN_STAGE_TYPES:
            assert not validate_plan_accepts(stage_type, name)


def test_the_worked_example_in_each_description_is_one_the_server_accepts():
    """The example the Planner copies must be one the server builds a plan from."""
    properties = create_task_schema()["properties"]

    intent = example_in(create_task_description())
    plan, acceptance = stages.plan_from_intent(intent, profiles_dir=PROFILES)
    assert stages.validate_plan(plan, acceptance, profiles_dir=PROFILES) == plan

    units = example_in(properties["units"]["description"])
    normalised = stages.validate_docs_units(units, docs_dir="docs")
    assert [unit["path"] for unit in normalised] == [unit["path"] for unit in units]


def test_the_profiles_description_names_each_stages_profiles_in_prose():
    """A model reads a description far more reliably than a nested schema.

    The names are the shipped profiles the project-agnostic answer offers; a
    project-scoped custom profile arrives only with a plan naming its project.
    """
    description = profiles_property()["description"]
    for stage_type, names in profiles_of_each_stage().items():
        assert stage_type in description
        for name in names:
            assert name in description, (stage_type, name)


def assert_inside_supported_subset(schema: dict) -> None:
    """Every node of ``schema`` inside the pinned harness's schema subset.

    A keyword outside it is refused when the tool registers, which would break
    the tool in the deployed seam — the one place this suite cannot see. The
    architecture schema is checked with the same walker, so the subset has one
    definition.
    """
    for path, node in walk_schema(schema):
        for key in node:
            assert key in SUPPORTED_KEYWORDS | ANNOTATION_KEYWORDS, f"{path}.{key}"

        has_type = "type" in node
        has_one_of = "oneOf" in node
        assert not (has_type and has_one_of), f"{path} declares both"
        if has_one_of:
            assert len(node["oneOf"]) >= 2, f"{path}.oneOf"
            for key in ONE_OF_SIBLINGS:
                assert key not in node, f"{path}.{key} beside oneOf"
            continue
        if not has_type:
            assert not set(node) & set(ONE_OF_SIBLINGS), f"{path} constrains nothing"
            continue

        assert node["type"] in SCHEMA_TYPES, f"{path}.type"
        for key in ("enum", "const"):
            if key in node:
                assert node["type"] in SCALAR_TYPES, f"{path}.{key} on {node['type']}"
        if "enum" in node:
            assert isinstance(node["enum"], list) and node["enum"], f"{path}.enum"
        if set(node) & {"properties", "required", "additionalProperties"}:
            assert node["type"] == "object", path
        if "items" in node:
            assert node["type"] == "array", path
        for key in node.get("required") or []:
            assert key in (node.get("properties") or {}), f"{path}.required {key}"


def test_the_create_task_schema_stays_inside_the_harness_supported_subset():
    """An MCP client validates arguments against this schema.

    A keyword outside it is refused when the tool registers, which would break
    `create_task` in the deployed seam — the one place this suite cannot see.
    """
    assert_inside_supported_subset(create_task_schema())


def test_a_missing_profiles_directory_leaves_the_schema_usable(tmp_path, monkeypatch):
    """No profiles means no enum, never an empty one — nothing satisfies it.

    A mount that is absent must degrade to a plain string, where `validate_plan`
    refuses with its own message, rather than advertise a schema no argument can
    match. The tools — and the directory they read — live in
    `planner_tools`, so the patch is applied there.
    """
    monkeypatch.setattr(planner_tools, "PROFILES_DIR", str(tmp_path / "absent"))

    assert stages.profile_names(tmp_path / "absent") == {
        stage_type: [] for stage_type in stages.PLAN_STAGE_TYPES}
    for stage_type in stages.PLAN_STAGE_TYPES:
        assert profile_schema_of(stage_type) == {"type": "string"}


def test_board_status_reports_the_profiles_the_schema_enumerates(conn):
    """A Planner that ignores the schema can still read the names.

    Each entry is a record of its own — its name beside the registry's
    provenance — so the names are read out of the entries; the both-directions
    agreement with the schema is the assertion, and it is unchanged.
    """
    make_project(conn, "board-profiles")
    result = call(planner_factory(conn), "board_status", project="board-profiles")

    assert result["isError"] is False, result
    board = json.loads(text_of(result))
    reported = {stage_type: [entry["name"] for entry in entries]
                for stage_type, entries in board["profiles"].items()}
    assert reported == profile_enums()


def test_board_status_reports_each_profiles_status_and_origin(conn):
    """The same statuses the registry reads, so the Planner sees them."""
    make_project(conn, "board-registry")
    result = call(planner_factory(conn), "board_status", project="board-registry")

    assert result["isError"] is False, result
    board = json.loads(text_of(result))
    reported = {entry["name"]: entry for entry in board["registry"]}
    projected = {record["name"]: record
                 for record in worker_registry.registry(ROOT, conn=conn)}

    assert set(reported) == set(projected)
    for name, entry in reported.items():
        assert entry["status"] == projected[name]["status"]
        assert entry["origin"] == projected[name]["origin"]
        assert entry["stage"] == projected[name]["stage"]


def test_board_status_reports_a_retirement_before_a_task_is_filed(conn,
                                                                 monkeypatch):
    """A retired name is absent from the names offered and present as `retired`."""
    reason = "it did not earn its place any more"
    monkeypatch.setattr(worker_registry, "retired_names",
                        lambda conn: {"testwriter": reason})
    make_project(conn, "board-retired")

    board = json.loads(text_of(call(planner_factory(conn), "board_status",
                                    project="board-retired")))
    assert "testwriter" not in [entry["name"]
                                for entry in board["profiles"]["test"]]
    statuses = {entry["name"]: entry["status"] for entry in board["registry"]}
    assert statuses["testwriter"] == "retired"

    # …and filing a Task that names it is refused by name, with the reason.
    result = call(planner_factory(conn), "create_task",
                  **an_intent(project="board-retired",
                              profiles={"test": "testwriter"}))
    assert result["isError"] is True, result
    assert "testwriter" in text_of(result)
    assert reason in text_of(result)


# ---------------------------------------------------------------------------
# Discovery with provenance
#
# The enum answers "may I name this?" and nothing else. A Planner deciding between
# `reviewer` and the `reviewer` a bundle approved last week also needs to know
# where a name came from and whether it may be named at all — so each entry in
# `board_status`'s per-Stage profile list carries the **registry's** own
# provenance beside the name. Provenance informs and grants nothing: the plan
# schema is unchanged, and a retired profile is present in `registry` with its
# state, absent from the names a plan may use.

#: The fields one profile entry carries in ``board_status``'s answer:
#: the name a plan may use, and the projection's own provenance for it.
PROFILE_ENTRY_KEYS = {"name", "status", "origin", "approved_at"}


def test_board_status_reports_each_nameable_profile_with_its_provenance(
        conn, monkeypatch):
    """The names a plan may use, each with the status and origin of its record."""
    monkeypatch.setattr(planner_tools, "PROFILES_DIR", str(PROFILES))
    make_project(conn, "board-provenance")

    board = json.loads(text_of(call(planner_factory(conn), "board_status",
                                    project="board-provenance")))
    expected = stages.profile_names(str(PROFILES))

    assert set(board["profiles"]) == set(stages.PLAN_STAGE_TYPES)
    for stage_type in stages.PLAN_STAGE_TYPES:
        entries = board["profiles"][stage_type]
        # Both directions: the validator's own answer and the
        # schema's enum are the same names, and every one of them is here.
        assert [entry["name"] for entry in entries] == expected[stage_type]
        assert [entry["name"] for entry in entries] == profile_enums()[stage_type]
        for entry in entries:
            assert set(entry) == PROFILE_ENTRY_KEYS, entry
            # A name the validator offers is one a plan may use, so it is
            # active; the retired one is in `registry`, with its state.
            assert entry["status"] == "active", entry
            assert entry["origin"] == "hand-written", entry
            assert entry["approved_at"] is None, entry


def test_a_bundle_born_profiles_origin_names_its_bundle(conn, monkeypatch):
    """Provenance is the registry's: a bundle-born profile names its bundle."""
    monkeypatch.setattr(planner_tools, "PROFILES_DIR", str(PROFILES))
    make_project(conn, "board-origin")
    approved_at = "2026-11-01T10:00:00+00:00"
    real_registry = worker_registry.registry

    def projected(root, *, conn=None):
        records = real_registry(root, conn=conn)
        for record in records:
            if record["name"] == "testwriter":
                record["origin"] = "bundle"
                record["bundle"] = {"id": 7, "name": "testwriter",
                                    "decided_by": "human",
                                    "decided_at": approved_at}
                record["appeared"] = approved_at
        return records

    monkeypatch.setattr(worker_registry, "registry", projected)

    board = json.loads(text_of(call(planner_factory(conn), "board_status",
                                    project="board-origin")))
    entry = next(entry for entry in board["profiles"]["test"]
                 if entry["name"] == "testwriter")

    assert entry["origin"] == "bundle 7", entry
    assert entry["approved_at"] == approved_at, entry
    # The hand-written profiles in the same answer still say so.
    assert {entry["origin"] for entry in board["profiles"]["test"]
            if entry["name"] != "testwriter"} == {"hand-written"}


def test_board_status_asks_the_registry_and_re_derives_no_provenance(
        conn, monkeypatch):
    """One rule, one place: the registry projects, and planner_tools calls it.

    ``worker_registry.registry`` is replaced with a spy that answers this
    repository's real records: the call itself is the assertion, so a second
    derivation of status or origin from the files would not satisfy this test.
    """
    monkeypatch.setattr(planner_tools, "PROFILES_DIR", str(PROFILES))
    make_project(conn, "board-registry-call")
    real_registry = worker_registry.registry
    seen = []

    def projected(root, *, conn=None):
        seen.append((Path(root).resolve(), conn))
        return real_registry(root, conn=conn)

    monkeypatch.setattr(worker_registry, "registry", projected)

    call(planner_factory(conn), "board_status", project="board-registry-call")

    assert seen, "board_status never asked the registry"
    assert all(Path(root) == ROOT for root, _ in seen), seen
    assert any(connection is not None for _, connection in seen), (
        "board_status did not ask the registry through its own connection")

    # …and the source says the same thing: the function calls the projection.
    source = (ROOT / "agentctl" / "planner_tools.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    calls = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "worker_registry"
    }
    assert "registry" in calls, calls


def test_the_stages_schema_is_the_supported_shape_and_gained_no_provenance_keyword():
    """The provenance fields are in ``board_status``, never in the plan schema.

    The keyword set each node carries is pinned here: a provenance field added
    to ``create_task``'s schema would be a capability a model reads as an
    argument, and no schema changes at all. The enum is the shipped
    profiles' set, the names this project-agnostic answer may offer.
    """
    schema = create_task_schema()
    property_schema = schema["properties"]["profiles"]

    assert set(property_schema) == {"type", "description", "properties"}
    expected = profiles_of_each_stage()
    for stage_type in stages.PLAN_STAGE_TYPES:
        node = property_schema["properties"][stage_type]
        assert node == {"type": "string", "enum": expected[stage_type]}, stage_type

    rendered = json.dumps(schema)
    for field in PROFILE_ENTRY_KEYS - {"name"}:
        assert field not in rendered, field


def test_the_worked_example_is_rendered_from_the_registrys_own_records(
        monkeypatch):
    """The example names profiles the projection reports, not a second list.

    A profile the projection reports as retired is not one the example may pin,
    so the example moves to the next name the validator offers — which is proof
    that it was rendered from the records and not from the files alone.
    """
    monkeypatch.setattr(planner_tools, "PROFILES_DIR", str(PROFILES))
    real_registry = worker_registry.registry

    def projected(root, *, conn=None):
        records = real_registry(root, conn=conn)
        for record in records:
            if record["name"] == "testwriter":
                record["status"] = "retired"
        return records

    monkeypatch.setattr(worker_registry, "registry", projected)

    intent = example_in(create_task_description())
    assert intent["profiles"]["test"] == "testwriter-security", intent
    assert "testwriter" not in intent["profiles"].values()

    records = {record["name"]: record
               for record in worker_registry.registry(ROOT)}
    for stage_type, name in intent["profiles"].items():
        assert records[name]["status"] == "active", (stage_type, name)
        # …and a built-in one, so the example is valid with no project named.
        assert records[name]["scope"] is None, (stage_type, name)
        assert name in profile_enums()[stage_type], (stage_type, name)
    # The example is an example only if the validator accepts it.
    plan, acceptance = stages.plan_from_intent(intent, profiles_dir=str(PROFILES))
    assert stages.validate_plan(plan, acceptance, profiles_dir=str(PROFILES)) == plan


# ---------------------------------------------------------------------------
# create_task — a parked Task, through the Planner's role


def test_create_task_makes_a_parked_task_from_its_intent(conn):
    make_project(conn, "board-create")
    result = call(planner_factory(conn), "create_task",
                  **an_intent(priority=3))

    assert result["isError"] is False, result
    text = text_of(result)
    assert "parked" in text and "release" in text

    as_owner(conn)
    task_id = conn.execute(
        "SELECT id FROM tasks WHERE title = 'Ship the thing'").fetchone()[0]
    assert str(task_id) in text  # the tool names the new Task
    state, created_by, priority, acceptance, body = conn.execute(
        "SELECT state, created_by, priority, acceptance, body FROM tasks"
        " WHERE id = %s", (task_id,),
    ).fetchone()
    assert (state, created_by, priority) == ("parked", "planner", 3)
    assert acceptance == ACCEPTANCE
    assert body == stages.render_body(
        "what the Task must achieve", ["the criterion the change must meet"])

    stages_rows = conn.execute(
        "SELECT ordinal, type FROM task_stages WHERE task_id = %s ORDER BY ordinal",
        (task_id,),
    ).fetchall()
    assert stages_rows == [(1, "test"), (2, "implementation"), (3, "report")]

    workers = conn.execute(
        "SELECT s.ordinal, w.ordinal, w.profile, w.paths FROM task_workers w"
        " JOIN task_stages s ON s.id = w.stage_id"
        " WHERE s.task_id = %s ORDER BY s.ordinal, w.ordinal",
        (task_id,),
    ).fetchall()
    assert workers == [
        (1, 1, "testwriter", ["tests/test_thing.py"]),
        (2, 1, "implementer-small", ["src/thing.py"]),
        (3, 1, "reporter", []),
    ]


def test_create_task_review_adds_the_reviewer_before_the_reporter(conn):
    """The intent's own `review` flag, and nothing the Planner hand-assembled."""
    make_project(conn, "board-review")
    result = call(planner_factory(conn), "create_task", **an_intent(
        project="board-review", review=True, size="small"))

    assert result["isError"] is False, result
    as_owner(conn)
    task_id = conn.execute(
        "SELECT id FROM tasks WHERE title = 'Ship the thing'").fetchone()[0]
    workers = conn.execute(
        "SELECT s.ordinal, w.ordinal, w.profile FROM task_workers w"
        " JOIN task_stages s ON s.id = w.stage_id"
        " WHERE s.task_id = %s ORDER BY s.ordinal, w.ordinal",
        (task_id,),
    ).fetchall()
    assert workers == [
        (1, 1, "testwriter-small"),
        (2, 1, "implementer-small"),
        (3, 1, stages.REVIEWER_PROFILE),
        (3, 2, "reporter-small"),
    ]


def test_create_task_refuses_the_old_stages_argument_before_it_reaches_the_queue(
        conn):
    """The removed form is refused with a pointer, and nothing is created."""
    project_id = make_project(conn, "board-stages")

    result = call(planner_factory(conn), "create_task", project="board-stages",
                  title="nope", body="b", acceptance=ACCEPTANCE, stages=a_plan())

    assert result["isError"] is True
    text = text_of(result)
    assert "stages" in text and "goal" in text and "impl_paths" in text
    as_owner(conn)
    assert conn.execute(
        "SELECT count(*) FROM tasks WHERE project_id = %s", (project_id,)
    ).fetchone()[0] == 0


def test_create_task_refuses_an_intent_whose_paths_do_not_make_a_worker(conn):
    project_id = make_project(conn, "board-invalid")

    result = call(planner_factory(conn), "create_task", **an_intent(
        project="board-invalid", test_paths=["tests/test_thing.py"],
        impl_paths=["tests/test_thing.py"]))

    assert result["isError"] is True
    assert "belongs to" in text_of(result)
    as_owner(conn)
    assert conn.execute(
        "SELECT count(*) FROM tasks WHERE project_id = %s", (project_id,)
    ).fetchone()[0] == 0


def test_create_task_refuses_an_acceptance_without_the_junit_path(conn):
    project_id = make_project(conn, "board-acceptance")
    result = call(planner_factory(conn), "create_task", **an_intent(
        project="board-acceptance", acceptance="pytest -q"))
    assert result["isError"] is True
    assert "TOMSQUAD_JUNIT" in text_of(result)
    as_owner(conn)
    assert conn.execute(
        "SELECT count(*) FROM tasks WHERE project_id = %s", (project_id,)
    ).fetchone()[0] == 0


def test_create_task_reports_an_unknown_project_as_a_one_line_error(conn):
    result = call(planner_factory(conn), "create_task",
                  **an_intent(project="no-such-project"))
    assert result["isError"] is True
    assert "\n" not in text_of(result)
    assert "no-such-project" in text_of(result)


# ---------------------------------------------------------------------------
# Instrumentation


def test_the_component_emits_its_events_to_the_events_table(conn, fresh_db):
    debuglog.configure_db(fresh_db)
    project_id = make_project(conn, "board-events")
    factory = planner_factory(conn)

    call(factory, "create_task", **an_intent(project="board-events",
                                             title="emit me"))
    refused = call(factory, "create_task", **an_intent(project="board-events",
                                                       title="bad",
                                                       test_paths=[]))
    assert refused["isError"] is True
    assert debuglog.flush(timeout=5.0) is True

    as_owner(conn)
    rows = conn.execute(
        "SELECT component, kind, project_id, task_id, payload FROM events"
        " WHERE component IN ('board_mcp', 'planner.tools') ORDER BY id"
    ).fetchall()
    # The server records its own traffic; the tool records what it did.
    served = [row for row in rows if row[0] == "board_mcp"]
    kinds = [row[1] for row in served]
    assert kinds.count("mcp.request") == 2
    assert kinds.count("mcp.error") == 1

    tools = [row for row in rows if row[0] == "planner.tools"]
    # What each call did: the Task the first one filed, and the
    # refusal of the second, recorded once by the tool function itself.
    assert [row[1] for row in tools] == ["mcp.task_created",
                                        "planner.tool_refused"]

    created = tools[0]
    assert created[2] == project_id
    task_id = conn.execute(
        "SELECT id FROM tasks WHERE title = 'emit me'").fetchone()[0]
    assert created[3] == task_id

    error = next(row for row in served if row[1] == "mcp.error")
    assert error[4]["tool"] == "create_task"
    assert error[4]["message"]


# ---------------------------------------------------------------------------
# link_blocking


def test_link_blocking_links_and_refuses_a_cycle(conn):
    project_id = make_project(conn, "board-links")
    blocker = make_task(conn, project_id, "the blocker")
    blocked = make_task(conn, project_id, "the blocked")

    factory = planner_factory(conn)
    linked = call(factory, "link_blocking", blocked=blocked, blocker=blocker)
    assert linked["isError"] is False, linked
    assert str(blocked) in text_of(linked) and str(blocker) in text_of(linked)

    cycle = call(factory, "link_blocking", blocked=blocker, blocker=blocked)
    assert cycle["isError"] is True
    assert "cycle" in text_of(cycle)
    assert "\n" not in text_of(cycle)

    as_owner(conn)
    links = conn.execute(
        "SELECT blocker_id, blocked_id FROM task_dependencies").fetchall()
    assert links == [(blocker, blocked)]  # the refused link left nothing behind


def test_link_blocking_refuses_a_missing_task(conn):
    project_id = make_project(conn, "board-links2")
    blocker = make_task(conn, project_id, "the blocker")
    result = call(planner_factory(conn), "link_blocking", blocked=999999, blocker=blocker)
    assert result["isError"] is True
    assert "\n" not in text_of(result)


# ---------------------------------------------------------------------------
# board_status


def test_board_status_reports_counts_and_the_waiting_tasks(conn):
    project_id = make_project(conn, "board-status")
    blocker = make_task(conn, project_id, "the blocker")
    blocked = make_task(conn, project_id, "the blocked")
    failed = make_task(conn, project_id, "the failure", state="failed",
                       failure_reason="the gate refused it")
    reviewing = make_task(conn, project_id, "in review", state="reviewing",
                          pr_url="https://forgejo.example/pr/7")
    conn.execute("INSERT INTO task_dependencies (blocker_id, blocked_id) VALUES (%s, %s)",
                 (blocker, blocked))
    conn.commit()

    result = call(planner_factory(conn), "board_status", project="board-status")
    assert result["isError"] is False, result
    board = json.loads(text_of(result))

    assert board["counts"] == {
        "parked": 2, "queued": 0, "claimed": 0, "building": 0,
        "reviewing": 1, "needs_rebase": 0, "done": 0, "failed": 1, "cancelled": 0,
    }

    by_id = {task["id"]: task for task in board["blocked"]}
    assert blocked in by_id, board["blocked"]
    assert by_id[blocked]["state"] == "parked"
    assert by_id[blocked]["blockers"] == [
        {"id": blocker, "title": "the blocker", "state": "parked"}]

    assert [task["id"] for task in board["parked"]] == [blocker, blocked]
    assert board["failed"] == [
        {"id": failed, "title": "the failure", "failure_reason": "the gate refused it"}]
    assert board["reviewing"] == [
        {"id": reviewing, "title": "in review",
         "pr_url": "https://forgejo.example/pr/7"}]


def test_board_status_refuses_an_unknown_project(conn):
    result = call(planner_factory(conn), "board_status", project="no-such-project")
    assert result["isError"] is True
    assert "\n" not in text_of(result)


# ---------------------------------------------------------------------------
# The Planner's role is the lock: no tool changes a Task's state


def test_the_planners_role_cannot_release_requeue_or_cancel(conn):
    """The three tools are the whole surface; nothing here moves a Task."""
    make_project(conn, "board-parked")
    factory = planner_factory(conn)
    call(factory, "create_task", **an_intent(project="board-parked",
                                             title="stays put"))

    statements = (
        "SELECT tomsquad_release(1, 'planner')",
        "SELECT tomsquad_requeue(1, 'planner')",
        "SELECT tomsquad_cancel(1, 'planner')",
    )
    for statement in statements:
        with pytest.raises(psycopg.Error):
            conn.execute(statement)
        conn.rollback()
        conn.execute("SET ROLE tomsquad_planner")
        conn.commit()
    as_owner(conn)
    assert conn.execute("SELECT state FROM tasks").fetchone()[0] == "parked"

    # And the tool set itself has no such tool.
    response = board_mcp.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/list"}, no_database)
    names = {tool["name"] for tool in response["result"]["tools"]}
    assert names == TOOL_NAMES


# ---------------------------------------------------------------------------
# skill_suggestions and propose_skill


def test_skill_suggestions_shows_open_suggestions_and_every_rejection(conn):
    """The Planner reads the evidence and cannot propose the same thing twice."""
    make_project(conn, "alpha")
    suggestion = an_open_suggestion(conn, "alpha", evidence={
        "attempts": 4, "tasks": 2, "gate": "red", "detail": "boom",
        "excerpts": [{"attempt": 9, "task": 3, "label": "untrusted model text",
                      "text": "the gate said boom"},
                     {"attempt": 11, "task": 4, "label": "untrusted model text",
                      "text": "boom again"}]})
    a_suppressed_signature(conn, "alpha", "alpha:retry_lesson:green:flake")

    result = call(planner_factory(conn), "skill_suggestions", project="alpha")
    assert result["isError"] is False, result
    payload = json.loads(text_of(result))

    assert payload["project"] == "alpha"
    shown = {row["id"]: row for row in payload["suggestions"]}
    assert suggestion in shown, payload["suggestions"]
    assert shown[suggestion]["kind"] == "gate_repeat"
    assert shown[suggestion]["signature"] == "alpha:gate_repeat:red:boom"
    assert shown[suggestion]["occurrences"] == 1
    evidence = shown[suggestion]["evidence"]
    assert [excerpt["label"] for excerpt in evidence["excerpts"]] == [
        "untrusted model text", "untrusted model text"]
    assert evidence["excerpts"][0]["text"] == "the gate said boom"
    assert evidence["attempts"] == 4 and evidence["tasks"] == 2

    # Every suppression carries the rejection's own reason: the signature the
    # rejected proposal cited, and the name it was proposed under.
    assert payload["suppressions"] == [
        {"key": "alpha:retry_lesson:green:flake", "reason": "not useful yet",
         "by": "tommy"},
        {"key": "name:project:retry-lesson", "reason": "not useful yet",
         "by": "tommy"},
    ]
    assert payload["rejections"][0]["name"] == "retry-lesson"
    assert payload["rejections"][0]["reason"] == "not useful yet"
    assert payload["proposals"] == []

    # ... and a rejected proposal is visible with its reason, too.
    as_owner(conn)
    pending = a_pending_proposal(conn, "alpha", "other-skill")
    as_role(conn, "tomsquad_panel",
            "SELECT tomsquad_reject_skill(%s, 'not this one', 'tommy')", (pending,))

    again = json.loads(
        text_of(call(planner_factory(conn), "skill_suggestions", project="alpha")))
    rejected = {row["id"]: row for row in again["rejections"]}
    assert rejected[pending]["state"] == "rejected"
    assert rejected[pending]["reason"] == "not this one"
    assert rejected[pending]["decided_by"] == "tommy"
    assert "name:project:other-skill" in {row["key"] for row in again["suppressions"]}


def test_skill_suggestions_reads_the_global_scope_too_and_refuses_an_unknown_project(conn):
    make_project(conn, "alpha")
    global_id = conn.execute(
        "INSERT INTO skill_suggestions (project_id, kind, signature, audience,"
        " scope, state, raised_by)"
        " VALUES (NULL, 'planner', 'global:planner:x', 'planner', 'global',"
        " 'open', 'planner') RETURNING id").fetchone()[0]
    conn.commit()

    payload = json.loads(
        text_of(call(planner_factory(conn), "skill_suggestions", project="alpha")))
    assert [row["id"] for row in payload["suggestions"]] == [global_id]
    assert payload["suggestions"][0]["scope"] == "global"

    refused = call(planner_factory(conn), "skill_suggestions", project="no-such-project")
    assert refused["isError"] is True
    assert "no-such-project" in text_of(refused)
    assert "\n" not in text_of(refused)


def test_propose_skill_files_a_pending_proposal_from_a_suggestion(conn):
    """The Planner proposes; the row waits for the human and nothing else moves."""
    make_project(conn, "alpha")
    suggestion = an_open_suggestion(conn, "alpha")

    result = call(planner_factory(conn), "propose_skill", project="alpha",
                  audience="worker", name="retry-lesson",
                  description="Run the gate before pushing.",
                  stages=["implementation"], body=BODY, suggestion=suggestion)

    assert result["isError"] is False, result
    text = text_of(result)
    assert "retry-lesson" in text and "human" in text and "panel" in text

    as_owner(conn)
    proposal = conn.execute(
        "SELECT id, audience, name, stages, body, state, proposed_by,"
        " suggestion_id FROM skill_proposals").fetchone()
    assert str(proposal[0]) in text  # the tool names the proposal it filed
    assert proposal[1:4] == ("worker", "retry-lesson", ["implementation"])
    assert proposal[5:8] == ("pending", "planner", suggestion)
    # The stored body is the composed document, so the guidance
    # text inside it is the body the tool was given.
    assert skills.parse(proposal[4])[1] == BODY
    # The cited suggestion moved to `proposed`; it gained no second row.
    assert conn.execute("SELECT state FROM skill_suggestions WHERE id = %s",
                        (suggestion,)).fetchone()[0] == "proposed"
    assert conn.execute("SELECT count(*) FROM skill_suggestions").fetchone()[0] == 1
    # Nothing was approved and nothing was versioned.
    assert conn.execute("SELECT count(*) FROM skills").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM skill_versions").fetchone()[0] == 0


def test_propose_skill_files_an_observation_as_an_untrusted_suggestion(conn):
    """No suggestion cited: the Planner's own observation becomes one."""
    make_project(conn, "alpha")
    observation = {"task": 12, "attempt": 34,
                   "note": "The same red gate twice in a row."}

    result = call(planner_factory(conn), "propose_skill", project="alpha",
                  audience="worker", name="retry-lesson", description="d",
                  stages=["test"], body=BODY, observation=observation)
    assert result["isError"] is False, result

    as_owner(conn)
    kind, signature, state, evidence, audience, scope = conn.execute(
        "SELECT s.kind, s.signature, s.state, s.evidence, s.audience, s.scope"
        " FROM skill_proposals p JOIN skill_suggestions s ON s.id = p.suggestion_id"
        " WHERE p.name = 'retry-lesson'").fetchone()
    assert (kind, signature, state, audience, scope) == (
        "planner", "alpha:planner:retry-lesson", "proposed", "worker", "project")
    assert evidence["label"] == "untrusted model text"
    assert "The same red gate twice in a row." in evidence["observation"]
    assert "12" in evidence["observation"] and "34" in evidence["observation"]


def test_propose_skill_files_a_global_planner_skill(conn):
    make_project(conn, "alpha")

    result = call(planner_factory(conn), "propose_skill", project="global",
                  audience="planner", name="plan-first", description="Plan first.",
                  when_to_use="When a session starts.", body="Write it down.\n",
                  observation="observed in a planning session")
    assert result["isError"] is False, result
    assert "global" in text_of(result)

    as_owner(conn)
    audience, project_id, stages, body = conn.execute(
        "SELECT audience, project_id, stages, body FROM skill_proposals").fetchone()
    assert (audience, project_id, stages) == ("planner", None, [])
    # The stored body is the composed document, so the guidance
    # text is what the tool was given and the front matter names the skill.
    front, stored_body = skills.parse(body)
    assert stored_body == "Write it down.\n"
    assert front["name"] == "plan-first"


def test_propose_skill_renders_the_front_matter_the_audience_allows(conn):
    """The composed text is what the validator reads and a reader reloads.

    A colon in a description must not turn into a front matter key, and the
    proposal stores that whole composed document: the panel re-validates the
    stored text and the Planner loads the front matter, so a stored body alone would
    be a document with no name, no description and no stages.
    """
    make_project(conn, "alpha")
    description = "Run the gate: before you push."

    worker = call(planner_factory(conn), "propose_skill", project="alpha",
                  audience="worker", name="retry-lesson", description=description,
                  stages=["test", "implementation"], body=BODY,
                  observation="seen twice")
    assert worker["isError"] is False, worker
    planner = call(planner_factory(conn), "propose_skill", project="global",
                   audience="planner", name="plan-first", description=description,
                   when_to_use="When a session starts: always.", body=BODY,
                   observation="seen in a session")
    assert planner["isError"] is False, planner

    as_owner(conn)
    worker_name, worker_body = conn.execute(
        "SELECT name, body FROM skill_proposals WHERE name = 'retry-lesson'").fetchone()

    front, body = skills.parse(worker_body)
    assert front == {"name": "retry-lesson", "description": description,
                     "stages": ["test", "implementation"]}
    assert body == BODY
    assert list(front) == ["name", "description", "stages"]

    # The check the panel makes before it enables Approve:
    # `skills.validate` over the stored document must not raise and must name
    # the skill the proposal names. A body without its front matter raises
    # "name is required in the front matter" — the defect this guards.
    stored = skills.validate(
        worker_body, audience="worker",
        reserved=skills.reserved_names(planner_tools.SKILLS_MANAGER_ROOT),
        existing=set(), secrets=config.secret_values())
    assert stored["name"] == worker_name

    _planner_name, planner_body = conn.execute(
        "SELECT name, body FROM skill_proposals WHERE name = 'plan-first'").fetchone()
    front, _body = skills.parse(planner_body)
    assert front == {"name": "plan-first", "description": description,
                     "whenToUse": "When a session starts: always."}
    assert list(front) == ["name", "description", "whenToUse"]


def test_propose_skill_validates_the_composed_text(conn):
    """A refusal comes from the composed document, with the rule it broke."""
    make_project(conn, "alpha")
    factory = planner_factory(conn)

    no_stages = call(factory, "propose_skill", project="alpha", audience="worker",
                     name="retry-lesson", description="d", body=BODY,
                     observation="seen twice")
    assert no_stages["isError"] is True
    assert "stages" in text_of(no_stages)

    bad_stage = call(factory, "propose_skill", project="alpha", audience="worker",
                     name="retry-lesson", description="d", stages=["deployment"],
                     body=BODY, observation="seen twice")
    assert bad_stage["isError"] is True
    assert "deployment" in text_of(bad_stage)

    bad_name = call(factory, "propose_skill", project="alpha", audience="worker",
                    name="Not_Kebab", description="d", stages=["test"], body=BODY,
                    observation="seen twice")
    assert bad_name["isError"] is True
    assert "kebab" in text_of(bad_name)

    as_owner(conn)
    assert conn.execute("SELECT count(*) FROM skill_proposals").fetchone()[0] == 0


def test_propose_skill_refuses_without_a_suggestion_or_an_observation(conn):
    project_id = make_project(conn, "alpha")

    result = call(planner_factory(conn), "propose_skill", project="alpha",
                  audience="worker", name="retry-lesson", description="d",
                  stages=["test"], body=BODY)

    assert result["isError"] is True, result
    assert "observation" in text_of(result)
    assert "\n" not in text_of(result)
    as_owner(conn)
    assert conn.execute("SELECT count(*) FROM skill_proposals").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM skill_suggestions WHERE project_id = %s",
                        (project_id,)).fetchone()[0] == 0


def test_propose_skill_refuses_a_suppressed_signature_and_the_pending_cap(conn):
    make_project(conn, "alpha")
    factory = planner_factory(conn)
    a_suppressed_signature(conn, "alpha", "alpha:gate_repeat:red:boom")
    suppressed_id = conn.execute(
        "SELECT id FROM skill_suggestions WHERE signature = 'alpha:gate_repeat:red:boom'"
    ).fetchone()[0]

    suppressed = call(factory, "propose_skill", project="alpha", audience="worker",
                      name="retry-lesson", description="d", stages=["test"],
                      body=BODY, suggestion=suppressed_id)
    assert suppressed["isError"] is True, suppressed
    assert "suppress" in text_of(suppressed)

    # ... and a twenty-first pending proposal, on another name, is over the cap.
    for number in range(20):
        filed = call(factory, "propose_skill", project="alpha", audience="worker",
                     name=f"skill-{number}", description="d", stages=["test"],
                     body=BODY, observation=f"observation {number}")
        assert filed["isError"] is False, filed
    over = call(factory, "propose_skill", project="alpha", audience="worker",
                name="skill-20", description="d", stages=["test"], body=BODY,
                observation="one too many")
    assert over["isError"] is True, over
    assert "twenty pending proposals" in text_of(over)

    as_owner(conn)
    assert conn.execute("SELECT count(*) FROM skill_proposals WHERE state = 'pending'"
                        ).fetchone()[0] == 20


def test_the_planner_role_cannot_decide_through_the_skill_tools(conn):
    """No tool approves: the role itself cannot, however the tools are called."""
    make_project(conn, "alpha")
    factory = planner_factory(conn)
    call(factory, "propose_skill", project="alpha", audience="worker",
         name="retry-lesson", description="d", stages=["test"], body=BODY,
         observation="the planner saw this")

    as_owner(conn)
    proposal = conn.execute("SELECT id FROM skill_proposals").fetchone()[0]

    def refused(statement: str, params: tuple = ()) -> None:
        conn.execute("SET ROLE tomsquad_planner")
        conn.commit()
        with pytest.raises(psycopg.Error):
            conn.execute(statement, params)
        conn.rollback()

    refused("SELECT tomsquad_approve_skill(%s, NULL, 'planner')", (proposal,))
    refused("SELECT tomsquad_reject_skill(%s, 'no', 'planner')", (proposal,))
    refused("SELECT tomsquad_retire_skill(1, 'no', 'planner')")
    refused("SELECT tomsquad_dismiss_suggestion(1, 'no', 'planner')")
    refused("SELECT tomsquad_reopen('anything', 'planner')")
    refused("INSERT INTO skill_proposals (audience, name, body)"
            " VALUES ('worker', 'x', 'y')")

    as_owner(conn)
    assert conn.execute("SELECT state FROM skill_proposals WHERE id = %s",
                        (proposal,)).fetchone()[0] == "pending"
    assert conn.execute("SELECT count(*) FROM skills").fetchone()[0] == 0


def test_the_skill_tools_emit_their_events(conn, fresh_db):
    debuglog.configure_db(fresh_db)
    project_id = make_project(conn, "alpha")
    factory = planner_factory(conn)

    marked = call(factory, "propose_skill", project="alpha", audience="worker",
                  name="retry-lesson", description="d", stages=["test"], body=BODY,
                  observation="the planner saw this")
    assert marked["isError"] is False, marked
    assert debuglog.flush(timeout=5.0) is True

    as_owner(conn)
    filed = conn.execute("SELECT id FROM skill_proposals").fetchone()[0]
    # A global proposal belongs to no project, so its event carries none.
    global_scope = call(factory, "propose_skill", project="global",
                        audience="planner", name="plan-first", description="d",
                        when_to_use="When a session starts.", body=BODY,
                        observation="the planner saw this")
    assert global_scope["isError"] is False, global_scope
    assert debuglog.flush(timeout=5.0) is True

    as_owner(conn)
    rows = conn.execute(
        "SELECT kind, project_id, payload FROM events"
        " WHERE component = 'planner.tools' ORDER BY id").fetchall()
    proposed = [row for row in rows if row[0] == "mcp.skill_proposed"]
    assert [row[1] for row in proposed] == [project_id, None]
    assert [row[2]["proposal"] for row in proposed] == [filed, filed + 1]


# ---------------------------------------------------------------------------
# The real stdio transport — no database configured


def test_subprocess_answers_initialize_and_tools_list_without_a_database():
    env = {
        name: value for name, value in os.environ.items()
        if not name.startswith(("POSTGRES", "PLANNER", "DATABASE", "PG"))
    }
    env["PYTHONPATH"] = str(ROOT)
    stdin = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05"}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
    ]) + "\n"

    proc = subprocess.run(
        [sys.executable, "-m", "agentctl.board_mcp"],
        input=stdin, capture_output=True, text=True, cwd=ROOT, env=env, timeout=60)

    assert proc.returncode == 0, proc.stderr
    answers = {line["id"]: line for line in
               (json.loads(raw) for raw in proc.stdout.splitlines() if raw.strip())}
    assert set(answers) == {1, 2}
    assert answers[1]["result"]["serverInfo"]["name"] == "tomsquad-board"
    assert {tool["name"] for tool in answers[2]["result"]["tools"]} == TOOL_NAMES