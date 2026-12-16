"""tests/test_setting_proposals.py — an agent proposes a setting and the human decides.

No model writes a project file. An agent — the Planner, through
one board tool — files a **Settings Proposal**: one project, one key of the
catalog, a value and a reason. The row is inert; the human approves or rejects
it in the panel, and an approval is the write: ``projects.update_project_file``,
the same function the settings control uses, validated by the same loader.

What these cases prove:

- the Planner's role can file and read, and can **neither decide nor write the
  table directly** — the database refuses, which is how a rule is proved;
- a proposal the catalog would refuse is refused when it is filed, with the
  catalog's own words, and never reaches the review list;
- an approval changes the file and a rejection changes nothing, each exactly
  once, and each records who decided and why;
- a proposal cannot name anything the catalog does not: not a sacred gate, not
  the seal, not a tool.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import psycopg
import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import planner_tools, projects, setting_proposals, settings  # noqa: E402

FILE = ("slug: demo\nowner: acme\nrepo: demo\ndefault_branch: main\n"
        "concurrency_limit: 1\nallow_remote_source: false\n")


@pytest.fixture
def project(conn, tmp_path, monkeypatch):
    """One project in the queue, and its file where every reader looks for it."""
    directory = tmp_path / "projects"
    directory.mkdir()
    (directory / "demo.yaml").write_text(FILE, encoding="utf-8")
    monkeypatch.setattr(projects, "PROJECTS_DIR", directory)
    conn.execute("INSERT INTO projects (slug, owner, repo, default_branch)"
                 " VALUES ('demo', 'acme', 'demo', 'main')")
    conn.commit()
    return directory


def _as(conn, role=None) -> None:
    conn.rollback()
    conn.execute(f"SET ROLE {role}" if role else "RESET ROLE")
    conn.commit()


def _propose(conn, **args) -> dict:
    _as(conn, "tomsquad_planner")
    try:
        return planner_tools.TOOLS["propose_setting"].fn(
            args, conn, ctx=planner_tools.ToolContext("planner", session="s-1"))
    finally:
        _as(conn)


def _text(result) -> str:
    return planner_tools._tool_result_text(result)


# --- filing -------------------------------------------------------------------


def test_the_planner_files_a_pending_proposal_through_its_tool(conn, project):
    answer = _text(_propose(conn, project="demo", key="limits.acceptance_timeout",
                            value=1800, reason="The suite takes 14 minutes."))
    assert "waiting for the human" in answer
    rows = setting_proposals.listing(conn, "demo")
    assert len(rows) == 1
    row = rows[0]
    assert (row["key"], row["value"], row["state"], row["created_by"]) == (
        "limits.acceptance_timeout", 1800, "pending", "planner")
    assert row["current"] == 600 and row["reason"] == "The suite takes 14 minutes."
    assert projects.load_project(project / "demo.yaml")["settings"] == {}, \
        "filing writes no file"


def test_the_tool_is_the_planners_and_not_the_external_clients():
    assert "propose_setting" in planner_tools.TOOL_NAMES
    assert "propose_setting" not in planner_tools.CLIENT_TOOLS
    schema = next(tool for tool in planner_tools.definitions()
                  if tool["name"] == "propose_setting")
    assert "human decides" in schema["description"]
    assert set(schema["inputSchema"]["required"]) == {"project", "key", "reason"}
    assert "state" not in schema["inputSchema"]["properties"]


@pytest.mark.parametrize("args, word", [
    ({"key": "retries.model", "value": 0}, "between"),
    ({"key": "gates.red", "value": False}, "unknown setting"),
    ({"key": "gates.paths", "value": False}, "unknown setting"),
    ({"key": "sandbox.network", "value": "bridge"}, "unknown setting"),
    ({"key": "roles.implementer.allowed_tools", "value": ["run"]}, "unknown setting"),
    ({"key": "slug", "value": "other"}, "not a setting"),
    ({"key": "retries.model", "value": 3, "state": "approved"}, "unknown field"),
    ({"key": "retries.model", "value": 3, "reason": ""}, "reason"),
])
def test_a_proposal_the_catalog_refuses_never_reaches_the_review_list(
        conn, project, args, word):
    call = {"project": "demo", "reason": "because", **args}
    with pytest.raises(planner_tools.ToolError) as refused:
        _propose(conn, **call)
    assert word in str(refused.value)
    assert setting_proposals.listing(conn, "demo") == []


def test_an_unknown_project_is_refused(conn, project):
    with pytest.raises(planner_tools.ToolError) as refused:
        _propose(conn, project="nowhere", key="retries.model", value=3, reason="x")
    assert "nowhere" in str(refused.value)


def test_the_same_pending_proposal_is_not_filed_twice(conn, project):
    for _ in range(2):
        _propose(conn, project="demo", key="retries.model", value=3, reason="flaky")
    assert len(setting_proposals.listing(conn, "demo")) == 1


def test_the_planner_can_neither_write_the_table_nor_decide(conn, project):
    _propose(conn, project="demo", key="retries.model", value=3, reason="flaky")
    proposal = setting_proposals.listing(conn, "demo")[0]["id"]
    for statement, args in (
            ("UPDATE setting_proposals SET state = 'approved' WHERE id = %s", (proposal,)),
            ("DELETE FROM setting_proposals WHERE id = %s", (proposal,)),
            ("INSERT INTO setting_proposals (project_id, key, reason, created_by)"
             " VALUES (1, 'retries.model', 'x', 'planner')", ()),
            ("SELECT tomsquad_decide_setting(%s, 'approved', NULL, 'planner')", (proposal,))):
        for role in ("tomsquad_planner", "tomsquad_builder"):
            _as(conn, role)
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(statement, args)
    _as(conn)
    assert setting_proposals.listing(conn, "demo")[0]["state"] == "pending"


# --- deciding -------------------------------------------------------------------


def test_an_approval_writes_the_file_and_records_the_decision(conn, project):
    _propose(conn, project="demo", key="limits.acceptance_timeout", value=1800,
             reason="The suite takes 14 minutes.")
    proposal = setting_proposals.listing(conn, "demo")[0]["id"]
    _as(conn, "tomsquad_panel")
    result = setting_proposals.approve(conn, proposal, directory=project, actor="human")
    _as(conn)
    assert result["changed"] == ["limits.acceptance_timeout"]
    assert projects.load_project(project / "demo.yaml")["settings"] == {
        "limits.acceptance_timeout": 1800}
    row = setting_proposals.listing(conn, "demo", state=None)[0]
    assert (row["state"], row["decided_by"]) == ("approved", "human")
    assert row["decided_at"]


def test_a_rejection_changes_no_file_and_gives_its_reason(conn, project):
    _propose(conn, project="demo", key="sandbox.memory", value="8g", reason="OOM")
    proposal = setting_proposals.listing(conn, "demo")[0]["id"]
    _as(conn, "tomsquad_panel")
    with pytest.raises(setting_proposals.ProposalError):
        setting_proposals.reject(conn, proposal, reason="  ", actor="human")
    setting_proposals.reject(conn, proposal, reason="The host has 8 GB in total.",
                             actor="human")
    _as(conn)
    assert (project / "demo.yaml").read_text(encoding="utf-8") == FILE
    row = setting_proposals.listing(conn, "demo", state=None)[0]
    assert (row["state"], row["decision_reason"]) == (
        "rejected", "The host has 8 GB in total.")


def test_a_decided_proposal_is_decided_once(conn, project):
    _propose(conn, project="demo", key="retries.model", value=3, reason="flaky")
    proposal = setting_proposals.listing(conn, "demo")[0]["id"]
    _as(conn, "tomsquad_panel")
    setting_proposals.approve(conn, proposal, directory=project, actor="human")
    with pytest.raises(setting_proposals.ProposalError) as again:
        setting_proposals.approve(conn, proposal, directory=project, actor="human")
    assert "already approved" in str(again.value)
    with pytest.raises(setting_proposals.ProposalError):
        setting_proposals.reject(conn, proposal, reason="no", actor="human")
    _as(conn)


def test_an_approval_the_file_refuses_leaves_the_proposal_pending(conn, project):
    """The file is gone by the time the human decides: nothing is half-done."""
    _propose(conn, project="demo", key="retries.model", value=3, reason="flaky")
    proposal = setting_proposals.listing(conn, "demo")[0]["id"]
    (project / "demo.yaml").unlink()
    _as(conn, "tomsquad_panel")
    with pytest.raises(setting_proposals.ProposalError) as refused:
        setting_proposals.approve(conn, proposal, directory=project, actor="human")
    _as(conn)
    assert "no project file" in str(refused.value)
    assert setting_proposals.listing(conn, "demo", state=None)[0]["state"] == "pending"


def test_a_proposal_may_remove_an_override_and_change_a_file_key(conn, project):
    projects.update_project_file(project, "demo", {"retries.model": 5})
    _propose(conn, project="demo", key="retries.model", value=None,
             reason="The flaky test was fixed.")
    _propose(conn, project="demo", key="max_changed_files", value=20,
             reason="Reviews should stay small.")
    _as(conn, "tomsquad_panel")
    for row in setting_proposals.listing(conn, "demo"):
        setting_proposals.approve(conn, row["id"], directory=project, actor="human")
    _as(conn)
    loaded = projects.load_project(project / "demo.yaml")
    assert loaded["settings"] == {} and loaded["max_changed_files"] == 20


def test_the_proposals_a_planner_sees_are_data_not_instructions(conn, project):
    _propose(conn, project="demo", key="retries.model", value=3, reason="flaky")
    assert json.dumps(setting_proposals.listing(conn, "demo"), default=str)


# --- a gate's or a proof's setting is the owner's (D33.2, D33.3) ----------------------


OWNER_ONLY = ("a gate's or a proof's setting is the owner's to change; say in the"
              " conversation what you observed")


def _a_valid_value(entry):
    """A value the catalog accepts for ``entry`` that differs from its default."""
    if entry.kind == "choice":
        return entry.choices[-1]
    if entry.kind == "bool":
        return not entry.default
    if entry.kind == "int":
        return entry.low if entry.default != entry.low else entry.high
    if entry.kind == "pattern":
        return r"assert\w*"
    if entry.kind == "command":
        return "python3 -m pytest -q"
    raise AssertionError(f"no sample value for {entry.key} ({entry.kind})")


GATE_AND_PROOF_KEYS = [entry.key for entry in settings.CATALOG
                       if entry.key.startswith(("gates.", "proof."))
                       and entry.key != "gates.checks"]


@pytest.mark.parametrize("key", GATE_AND_PROOF_KEYS)
def test_every_gate_and_proof_setting_is_refused_to_the_planner(conn, project, key):
    """``gates.matrix.mode`` to advisory, as on 2026-12-16, and every key like it."""
    entry = settings.entry_for(key)
    value = _a_valid_value(entry)
    assert settings.check(key, value) == value  # the catalog itself would take it
    for proposed in (value, None):
        with pytest.raises(planner_tools.ToolError) as refused:
            _propose(conn, project="demo", key=key, value=proposed,
                     reason="The gate refused Task 12 three times.")
        assert OWNER_ONLY in str(refused.value), (key, proposed)
    assert setting_proposals.listing(conn, "demo") == []


LINT = {"name": "lint", "stage": "implementation", "command": "ruff check .",
        "timeout": 300}
TYPES = {"name": "types", "stage": "test", "command": "mypy tests", "timeout": 120}


def test_the_projects_own_gates_are_accepted_when_the_list_only_adds(conn, project):
    projects.update_project_file(project, "demo", {"gates.checks": [LINT]})
    answer = _text(_propose(conn, project="demo", key="gates.checks",
                            value=[LINT, TYPES],
                            reason="Task 7 left a type error the gates did not see."))
    assert "waiting for the human" in answer
    rows = setting_proposals.listing(conn, "demo")
    assert [(row["key"], row["value"]) for row in rows] == [("gates.checks", [LINT, TYPES])]


@pytest.mark.parametrize("proposed", [
    [TYPES],                                  # drops lint
    [{**LINT, "command": "true"}, TYPES],     # replaces lint by a check that passes
    [LINT],                                   # adds nothing
    None,                                     # removes the list
])
def test_the_projects_own_gates_are_refused_when_the_list_drops_one(
        conn, project, proposed):
    projects.update_project_file(project, "demo", {"gates.checks": [LINT]})
    with pytest.raises(planner_tools.ToolError) as refused:
        _propose(conn, project="demo", key="gates.checks", value=proposed,
                 reason="lint is slow")
    assert OWNER_ONLY in str(refused.value)
    assert setting_proposals.listing(conn, "demo") == []


@pytest.fixture
def other_named(conn, project):
    """A project whose file is not named after its slug, with one check in force."""
    (project / "smoke.yaml").write_text(
        "slug: other-name\nowner: acme\nrepo: other\ndefault_branch: main\n"
        "concurrency_limit: 1\nallow_remote_source: false\n", encoding="utf-8")
    conn.execute("INSERT INTO projects (slug, owner, repo, default_branch)"
                 " VALUES ('other-name', 'acme', 'other', 'main')")
    conn.commit()
    projects.update_project_file(project, "other-name", {"gates.checks": [LINT]})
    assert projects.settings_for("other-name")[0].get("gates.checks") == [LINT]
    return "other-name"


@pytest.mark.parametrize("slug", ["other-name", "other-name ", " other-name"])
def test_a_padded_slug_does_not_hide_the_checks_in_force(conn, other_named, slug):
    """The checks in force are read for the very project the proposal is filed for."""
    with pytest.raises(planner_tools.ToolError) as refused:
        _propose(conn, project=slug, key="gates.checks", value=[TYPES],
                 reason="lint is slow")
    assert OWNER_ONLY in str(refused.value)
    assert setting_proposals.listing(conn, other_named) == []

    answer = _text(_propose(conn, project=slug, key="gates.checks", value=[LINT, TYPES],
                            reason="Task 7 left a type error the gates did not see."))
    assert "waiting for the human" in answer
    assert [row["value"] for row in setting_proposals.listing(conn, other_named)] == [
        [LINT, TYPES]]


def test_the_tools_description_no_longer_offers_a_gates_threshold():
    schema = next(tool for tool in planner_tools.definitions()
                  if tool["name"] == "propose_setting")
    assert "a gate's threshold" not in schema["description"]
    assert "gates." in schema["description"] and "proof." in schema["description"]


def test_board_status_lists_the_gate_settings_with_values_marked_not_proposable(
        conn, project):
    """D33.3: the Planner still reads them, so it can reason about a refusal."""
    projects.update_project_file(project, "demo", {"gates.matrix.mode": "advisory"})
    _as(conn, "tomsquad_planner")
    try:
        answer = planner_tools.TOOLS["board_status"].fn(
            {"project": "demo"}, conn, ctx=planner_tools.ToolContext("planner"))
    finally:
        _as(conn)
    fact = json.loads(_text(answer))["settings"]
    assert fact["values"]["gates.matrix.mode"] == "advisory"
    assert fact["values"]["proof.mutation.mode"] == "advisory"
    assert fact["not_proposable"] == [entry.key for entry in settings.CATALOG
                                      if not entry.proposable]
    assert "gates.matrix.mode" in fact["not_proposable"]
    assert "retries.model" not in fact["not_proposable"]
    assert "gates.checks" in fact["not_proposable_note"]
