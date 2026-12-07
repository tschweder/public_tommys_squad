"""tests/test_public_source_authoring.py — authoring the pass's Task.

The Planner authors the pass's
Task from a prompt the human gives it, and the pass pins what the Task may not
improvise — the Acceptance Command, the base commit, the profiles and the plan
shape — recording the prompt and the Task the Planner filed **verbatim**, so a
red case can be attributed to the builder rather than to a command that could
never pass.

The prompt is proven as data: the issue's own text is quoted byte-for-byte and
rendered as a stranger's text, never as an instruction, and no credential and no
path outside the case reaches it. The record is proven against the queue: the
Task it stores is the Planner's own row (``created_by = 'planner'``), and a Task
somebody else filed is not mistaken for it.

Everything here is offline and costs nothing: the prompt is built from the case
and the record is read from the throwaway database ``conn`` gives every test.
The pass itself never reaches a model, a Forgejo issue or the Planner's API — and it
never releases a Task or runs a Stage, which the last section asserts on the
module's own syntax tree.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl import cases, config, debuglog, public_source, stages  # noqa: E402
from _support import events  # noqa: E402,F401

CASES = ROOT / "config" / "cases"

#: The manifest the repository ships as its worked example. It is
#: loaded, never re-typed: the prompt must carry the issue's committed text
#: byte-for-byte.
CASE_SLUG = "example-case"

#: The plan the Planner is expected to file, as the queue stores it: three
#: Stages, the profiles the manifest names, and every path distinct.
PLAN_JSON = json.dumps([
    {"type": "test", "workers": [
        {"profile": "testwriter", "paths": ["tests/test_utils.py"]}]},
    {"type": "implementation", "workers": [
        {"profile": "implementer-small", "paths": ["src/click/utils.py"]}]},
    {"type": "report", "workers": [
        {"profile": "reporter", "paths": []}]},
])

TITLE = "Handle empty bytes in echo"
BODY = "The Task as the Planner wrote it.\n"


# --- helpers ------------------------------------------------------------------


def a_case() -> dict:
    return cases.load_case(CASES / "_example.yaml")


def seed_project(conn, case: dict, *, slug: str = CASE_SLUG) -> None:
    owner, _, repo = case["repo"].partition("/")
    conn.execute("INSERT INTO projects (slug, owner, repo) VALUES (%s, %s, %s)",
                 (slug, owner, repo))
    conn.commit()


def file_task(conn, case: dict, *, slug: str = CASE_SLUG, actor: str = "planner",
              state: str = "parked") -> int:
    """One Task as the queue's own function files it, with ``actor``'s name.

    ``tomsquad_create_parked_task`` is the function the Planner's board tool
    calls; a test that wrote the row itself would prove nothing about
    ``created_by``, so this calls the real one and varies only the actor.
    """
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task(%s, %s, %s, %s, %s::jsonb, 0, %s)",
        (slug, TITLE, BODY, case["test_command"], PLAN_JSON, actor)).fetchone()[0]
    if state != "parked":
        conn.execute("UPDATE tasks SET state = %s WHERE id = %s", (state, task_id))
    conn.commit()
    return task_id


@pytest.fixture
def evidence(tmp_path, monkeypatch):
    """The pass's evidence directory, moved under the test's tmp_path."""
    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.delenv("TMPDIR", raising=False)
    directory = public_source.evidence_dir(a_case())
    assert tmp_path in directory.parents, (
        f"the pass's evidence must live under the temp root, not the repository: "
        f"{directory}")
    return directory


# --- the pins -----------------------------------------------------------------


def test_pins_are_the_acceptance_command_the_base_commit_profiles_and_shape():
    case = a_case()
    pinned = public_source.pins(case)

    assert pinned["acceptance"] == case["test_command"]
    assert "$TOMSQUAD_JUNIT" in pinned["acceptance"]
    assert pinned["base_commit"] == case["base_commit"]
    assert pinned["profiles"] == case["profiles"]
    assert list(pinned["stages"]) == list(stages.PLAN_STAGE_TYPES)
    assert pinned["test_paths"] == case["test_paths"]


def test_the_pinned_shape_is_one_stages_validate_plan_accepts():
    """The shape the pass pins is the shape the Planner's tool validates.

    A plan built from the pins — three Stages, the manifest's profiles, a path
    each for test and implementation and none for report — is accepted by the
    validator, so the pins cannot promise a Task the board would refuse.
    """
    pinned = public_source.pins(a_case())
    plan = [
        {"type": "test", "workers": [
            {"profile": pinned["profiles"]["test"],
             "paths": list(pinned["test_paths"])}]},
        {"type": "implementation", "workers": [
            {"profile": pinned["profiles"]["implementation"],
             "paths": ["src/click/utils.py"]}]},
        {"type": "report", "workers": [
            {"profile": pinned["profiles"]["report"], "paths": []}]},
    ]

    out = stages.validate_plan(plan, pinned["acceptance"], profiles_dir=ROOT / "profiles")

    assert [entry["type"] for entry in out] == list(stages.PLAN_STAGE_TYPES)
    assert out[0]["workers"][0]["profile"] == pinned["profiles"]["test"]


# --- the prompt ---------------------------------------------------------------


def test_the_prompt_carries_the_issue_text_byte_for_byte():
    case = a_case()
    issue = (ROOT / case["issue"]).read_text(encoding="utf-8")

    prompt = public_source.planner_prompt(case, CASE_SLUG)

    assert issue in prompt, "the issue's own text must appear unchanged"
    assert prompt.count(issue) == 1, "the issue text is quoted once, not reflowed"


def test_the_prompt_carries_every_pin_and_the_fixed_acceptance_instruction():
    case = a_case()
    pinned = public_source.pins(case)

    prompt = public_source.planner_prompt(case, CASE_SLUG)

    assert CASE_SLUG in prompt, "the project slug is named"
    assert pinned["acceptance"] in prompt
    assert pinned["base_commit"] in prompt
    # The pins are given in the new vocabulary — the argument names
    # `create_task` takes — so the prompt and the tool cannot disagree.
    for argument in ("acceptance", "profiles", "test_paths"):
        assert argument in prompt, argument
    for stage, profile in pinned["profiles"].items():
        assert stage in prompt, f"the {stage} Stage is named"
        assert profile in prompt, f"the {stage} Stage's profile is named"
    for path in pinned["test_paths"]:
        assert path in prompt
    lowered = prompt.lower()
    assert "fixed" in lowered and "unchanged" in lowered, (
        "the prompt must say the Acceptance Command is fixed and used as given")


def test_the_prompt_no_longer_describes_the_plan_shape():
    """The intent's own arguments replaced the hand-assembled plan."""
    case = a_case()

    prompt = public_source.planner_prompt(case, CASE_SLUG)

    begin = prompt.index(public_source.ISSUE_BEGIN)
    end = prompt.index(public_source.ISSUE_END)
    template = prompt[:begin] + prompt[end + len(public_source.ISSUE_END):]
    assert "stage" not in template.lower(), template


def test_the_prompt_renders_the_issue_text_as_data_not_an_instruction():
    case = a_case()

    prompt = public_source.planner_prompt(case, CASE_SLUG)

    begin = prompt.index(public_source.ISSUE_BEGIN)
    end = prompt.index(public_source.ISSUE_END)
    assert begin < end, "the issue is quoted between its own markers"
    before, quoted, after = (prompt[:begin], prompt[begin:end],
                             prompt[end + len(public_source.ISSUE_END):])
    assert "stranger" in (before + after).lower(), (
        "the prompt must say whose text it is")
    assert "data" in (before + after).lower() or "not" in (before + after).lower()


def test_the_prompt_carries_no_credential_and_no_path_outside_the_case(
        monkeypatch):
    monkeypatch.setenv("PUBLIC_SOURCE_TEST_API_KEY", "sk-do-not-leak-me-123456")
    case = a_case()

    prompt = public_source.planner_prompt(case, CASE_SLUG)

    for secret in config.secret_values():
        assert secret not in prompt, "a configured secret reached the prompt"
    assert "sk-do-not-leak-me-123456" not in prompt

    begin = prompt.index(public_source.ISSUE_BEGIN)
    end = prompt.index(public_source.ISSUE_END)
    template = prompt[:begin] + prompt[end + len(public_source.ISSUE_END):]
    assert ".." not in template, "the template names no path that escapes the case"
    assert not re.search(r"[A-Za-z]:[\\/]", template), "no absolute Windows path"
    assert not re.search(r"(?<![\w./-])/[\w./-]+", template), (
        f"the template names no absolute path: {template!r}")


# --- the record ---------------------------------------------------------------


def test_author_records_the_prompt_and_the_planners_own_task_verbatim(
        conn, events, evidence):
    case = a_case()
    seed_project(conn, case)
    task_id = file_task(conn, case)
    prompt = public_source.planner_prompt(case, CASE_SLUG)

    record = public_source.author(conn, case, prompt=prompt)

    stored = record["task"]
    assert stored["id"] == task_id
    assert stored["created_by"] == "planner", (
        "the recorded Task must be the Planner's own row, not the pass's")
    assert stored["state"] == "parked", "the Planner files it parked and cannot release it"
    assert stored["title"] == TITLE
    assert stored["body"] == BODY
    assert stored["acceptance"] == case["test_command"]
    assert [entry["type"] for entry in stored["stages"]] == list(stages.PLAN_STAGE_TYPES)
    assert [entry["workers"][0]["profile"] for entry in stored["stages"]] == [
        case["profiles"][stage] for stage in stages.PLAN_STAGE_TYPES]

    # The prompt and the Task's own row are recorded on disk, verbatim.
    assert Path(record["prompt_path"]).read_text(encoding="utf-8") == prompt
    written = json.loads(Path(record["task_path"]).read_text(encoding="utf-8"))
    assert written == stored

    kinds = [kind for component, kind, _ in events if component == "public.source"]
    assert "public.source.prompt" in kinds
    assert "public.source.task" in kinds


def test_author_refuses_a_case_whose_repository_is_no_project(conn, evidence):
    case = a_case()

    with pytest.raises(public_source.PublicSourceRefused) as caught:
        public_source.author(conn, case, prompt="a prompt")

    assert case["repo"] in str(caught.value)
    assert "\n" not in str(caught.value)


# --- the wait -----------------------------------------------------------------


def test_wait_for_task_names_what_it_waited_for_when_it_expires(conn):
    case = a_case()
    seed_project(conn, case)

    with pytest.raises(public_source.PublicSourceRefused) as caught:
        public_source.wait_for_task(conn, case, timeout=0)

    message = str(caught.value)
    assert CASE_SLUG in message, "the project it waited on is named"
    assert "planner" in message.lower(), "the actor it waited for is named"
    assert "parked" in message, "the state it waited for is named"
    assert "\n" not in message, "a refusal is one sentence, never a traceback"


def test_wait_for_task_does_not_mistake_a_task_somebody_else_filed(conn):
    case = a_case()
    seed_project(conn, case)
    file_task(conn, case, actor="builder")

    with pytest.raises(public_source.PublicSourceRefused) as caught:
        public_source.wait_for_task(conn, case, timeout=0)

    assert "planner" in str(caught.value).lower()


# --- the line the pass may not cross ------------------------------------------


MODULES = ("agentctl/public_source.py", "scripts/run_public_source.py")
HUMAN_FUNCTIONS = ("release", "requeue", "cancel")
ENGINE_NAMES = ("carry", "run_stage", "execute_task", "run_worker")


def _tree(relative: str) -> ast.AST:
    return ast.parse((ROOT / relative).read_text(encoding="utf-8"), filename=relative)


def test_the_pass_never_releases_a_task_and_imports_no_human_function():
    for relative in MODULES:
        tree = _tree(relative)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in HUMAN_FUNCTIONS:
                pytest.fail(f"{relative}: calls {node.attr!r} — the pass never "
                            f"releases, requeues or cancels a Task")
            if isinstance(node, ast.ImportFrom):
                names = {alias.name for alias in node.names}
                assert not (names & set(HUMAN_FUNCTIONS)), (
                    f"{relative}: imports a human function: {names}")
            if isinstance(node, ast.Import):
                assert all(alias.name != "agentctl.carry" for alias in node.names), relative


def test_the_pass_defines_no_engine_entry_point_and_imports_no_engine():
    """No carry, no run_worker, no second engine anywhere in the pass.

    The pass has a grading Sandbox of its own (``grade``, proven in
    ``tests/test_public_source_grading.py``), which is the point of the grader
    and not an engine entry point: this test keeps the line — the
    pass runs no Stage — and does not forbid the grader's Sandbox.
    """
    for relative in MODULES:
        tree = _tree(relative)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                assert node.name not in ENGINE_NAMES, (
                    f"{relative}: defines {node.name}() — the pass runs no Stage")
            if isinstance(node, ast.ImportFrom) and node.module:
                assert node.module not in ("agentctl.carry", "agentctl.agent",
                                           "agentctl.agent.loop"), (
                    f"{relative}: imports {node.module} — the pass runs no Stage")


def test_the_module_declares_its_registered_component():
    assert public_source.COMPONENT == "public.source"
    assert debuglog.COMPONENTS["public.source"]
