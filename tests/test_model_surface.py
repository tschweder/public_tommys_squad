"""The model-facing surface is one tested contract.

Fast tier. Four things are asserted here, and each would fail on a tree that
let the surface drift:

  - the registry is complete: every role's files exist, and there is no
    unknown token on today's tree — that case is green today and is the
    baseline the other three are measured against;
  - a deliberately broken token is caught, with the file, the line and the
    name;
  - a surface over its ceiling fails, and a surface grown past its recorded
    size fails without that size being raised deliberately (a Worker's
    recorded size is its prompt plus the template it is rendered into);
  - every role that receives model text is in the ``SURFACES`` table.
"""

# debug: exempt — a pure test module
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import check_model_surface as surface  # noqa: E402
from agentctl import planner_tools  # noqa: E402


# ---------------------------------------------------------------------------
# The registry is complete

def test_every_role_in_the_table_names_an_existing_file():
    for role, entry in surface.SURFACES.items():
        for rel in entry["files"]:
            assert (ROOT / rel).is_file(), f"{role}: {rel} does not exist"
        if entry["template"]:
            assert (ROOT / entry["template"]).is_file(), (
                f"{role}: {entry['template']} does not exist")


def test_every_worker_stage_has_a_prompt_in_the_table():
    """Each Stage type the profiles carry has a prompt the table names."""
    import yaml

    covered = {rel for entry in surface.SURFACES.values()
               for rel in entry["files"]}
    for path in sorted((ROOT / "profiles").glob("*.yaml")):
        profile = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if "prompt" in profile:
            assert profile["prompt"] in covered, (
                f"{path.name} names the prompt {profile['prompt']}, which the"
                f" SURFACES table does not")


def test_today_tree_has_no_unknown_token():
    """The registry-completeness case: every token resolves and every surface
    sits inside its ceiling and its recorded size, right now, with no filter."""
    found = surface.problems(ROOT)
    assert not found, "\n".join(found)


def test_worker_tools_and_board_tools_both_resolve():
    assert surface.resolve_tool_name("read_file")
    assert surface.resolve_tool_name("create_task")
    assert not surface.resolve_tool_name("definitely_not_a_tool")


def test_the_harness_tools_resolve_in_the_planners_prompt_alone():
    """``reply`` and ``ask_user_question`` are TPH's own tools: the Planner's
    prompt may name them, and a Worker's prompt naming one is caught."""
    assert surface.planner_harness_tool_names() == {
        "reply", "ask_user_question", "read_attachment"}
    text = "End every turn with `reply` or `ask_user_question`.\n"
    assert not surface.surface_problems(text, surface.PLANNER_PROMPT)
    found = surface.surface_problems(text, "prompts/implementer.md")
    assert any("'reply'" in problem for problem in found), found
    assert any("'ask_user_question'" in problem for problem in found), found


# ---------------------------------------------------------------------------
# A deliberately broken token is caught

def test_a_broken_tool_token_is_caught_with_file_line_and_name():
    text = "line one\nUse `read_file` then `write_fiel` to finish.\n"
    found = surface.surface_problems(text, "prompts/broken.md")
    assert any("prompts/broken.md:2" in p and "'write_fiel'" in p
               for p in found), found
    assert not any("'read_file'" in p for p in found), found


def test_a_broken_env_name_is_caught():
    found = surface.env_problems(
        "t.md", "writes to $NOT_A_REAL_VARIABLE\n", frozenset({"TOMSQUAD_JUNIT"}))
    assert found and "NOT_A_REAL_VARIABLE" in found[0], found


def test_a_broken_resource_path_is_caught():
    found = surface.resource_problems(
        "t.md", "see `.tomsquad/retired.md`\n", frozenset({".tomsquad/note.md"}))
    assert found and ".tomsquad/retired.md" in found[0], found


def test_a_broken_enum_value_is_caught():
    found = surface.enum_problems(
        "t.md", "the state is one of `archived`.\n",
        frozenset({"parked", "queued"}), frozenset({"read_file"}))
    assert found and "'archived'" in found[0], found


# ---------------------------------------------------------------------------
# Over budget is caught

TINY = {
    "worker": {"files": ("p.md",), "template": None,
               "ceiling": 100, "recorded": 80},
    "planner": {"files": ("q.md",), "template": None,
                "ceiling": 200, "recorded": 200},
}


def test_a_surface_over_its_ceiling_is_caught():
    found = surface.check_surface({"worker": 101, "planner": 200}, TINY)
    assert found and "exceeds the ceiling 100" in found[0], found


def test_a_surface_under_its_ceiling_and_recorded_size_is_clean():
    assert surface.check_surface({"worker": 80, "planner": 150}, TINY) == []


def test_the_ratchet_catches_growth_past_the_recorded_size():
    found = surface.check_surface({"worker": 90, "planner": 200}, TINY)
    assert found and "recorded size 80" in found[0], found


def test_a_recorded_size_above_its_own_ceiling_is_a_problem():
    table = {"worker": {"files": ("p.md",), "template": None,
                        "ceiling": 100, "recorded": 150}}
    found = surface.check_surface({"worker": 100}, table)
    assert found and "its own ceiling" in found[0], found


def test_shrinking_a_prompt_never_moves_a_ceiling():
    """A smaller surface lowers the recorded size; the ceiling is a number, never
    something the checker measures."""
    ceiling = surface.SURFACES["implementer"]["ceiling"]
    one = {"implementer": surface.SURFACES["implementer"]}
    entry = one["implementer"]
    assert surface.check_surface(
        {"implementer": entry["recorded"] - 100}, one) == []
    assert surface.SURFACES["implementer"]["ceiling"] == ceiling


# ---------------------------------------------------------------------------
# Every measured surface sits inside its ceiling

def test_each_ceiling_is_its_recorded_size_plus_the_headroom():
    """A Worker's recorded size is its prompt + template today; its ceiling is
    the arithmetic of the day it was recorded — prompt + template + headroom —
    so the two differ by the headroom less any growth since."""
    for role, entry in surface.SURFACES.items():
        headroom = entry["ceiling"] - entry["recorded"]
        assert 0 < headroom <= surface.HEADROOM, (role, headroom)


def test_every_measured_surface_is_inside_its_ceiling():
    sizes = surface.measured_sizes(ROOT)
    found = [p for p in surface.check_surface(sizes)
             if "grew past" not in p]
    assert not found, "\n".join(found)


# ---------------------------------------------------------------------------
# The board tools are model-facing text too
#
# Each prompt surface is measured. The tool definitions a model reads are
# the other half of that surface (`agentctl/planner_tools.py`):
# `create_task`'s worked example is rendered from the
# registry's own records, and `board_status`'s description says what its
# provenance fields mean. The budget has the shape every surface has —
# a measured size and a ceiling of that size plus `HEADROOM` — recorded here
# and checked with
# the checker's own `check_surface` so the two budgets mean one thing.

#: ``planner_tools.definitions()``'s answer in bytes, as measured. Each
#: increase was raised deliberately, which is what the ratchet asks for.
#: Growth past it fails until this number is raised the same way.
#: 36,591 → 37,665: every `impl_paths` names the Protected Paths, so a Planner
#: does not plan an entry the filing refuses. → 37,873: `board_status` says what
#: its `open` list is for, or the Planner has no reason to read it. → 38,218:
#: the three filing tools say an `impl_paths` overlap with an unmerged Task is a
#: warning, so the Planner reads the answer for one and blocks on the Task.
#: → 38,395: `create_task` says each criterion gets an id a test's name must
#: carry, which is the one thing the criteria gate will ask of the test Worker.
#: → 39,470: the filing tools take a Task's `type` (feature, refactor,
#: protected), which decides its plan and what it must prove. → 39,746:
#: `read_file` takes an `offset` and says a long file comes in pieces and that
#: a project's own protected paths are readable — a Planner that sees a
#: contract's head and tail only cannot plan against it. → 40,701: the filing
#: tools take `crosscheck`, the one way a Task asks for a cross-check of its
#: implementation. → 40,750: `list_projects` names a project's Decision
#: Record, the one file its decisions are entered in. → 41,745: the new
#: `unlink_blocking` tool, and `board_status` naming its `stalled` list, so a
#: Planner sees a Task waiting on a cancelled one and can release it.
#: → 41,839: `create_plan` says it takes at most four Tasks (its schema's
#: `maxItems`), and `read_file` that every piece names the whole file's size.
#: → 43,630: the new `propose_decision` tool, whose description lists every
#: refusal so the Planner does not file an entry the builder turns away.
#: → 43,654: `propose_worker` names `edit_file` among the five Sandbox tools a
#: proposed profile may carry, the vocabulary every profile is validated against.
#: → 44,054: the filing tools take the fourth `type`, `change` — a feature that
#: replaces a rule and may change or remove existing tests — and say that a
#: feature leaves existing tests as they are.
#: → 44,080: `unlink_blocking` says a queued Task is refused and what to do
#: instead, `propose_setting` that a `gates.` or `proof.` key is the owner's
#: (but `gates.checks` may add), and `board_status` names its
#: `not_proposable` list — a Planner not told proposes what the tool refuses.
#: → 44,504: the two changes above together, the fourth type beside the guard rails.
#: → 45,212: the four filing tools mark `goal` required beside the fields they
#: already did and begin each required field's description with the sentence
#: its absence is refused in, `read_file` says the session's reads are the
#: project's setting and every answer names those left, and `link_blocking`
#: says the Planner may unlink only while the blocked Task is parked. Half of
#: a weak Planner's filing calls were refused for a field the schema did not
#: mark required, one problem at a time. → 47,156: the filing tools begin the
#: description of every field the validation requires in some case — `goal`,
#: `impl_paths`, `acceptance` for a code Task, `test_paths` for a feature,
#: `body` and `units` for a docs Task — with the sentence its refusal uses and
#: the case it holds in, and `required` keeps only what every call needs.
#: → 47,580: the harness repairs above beside the fourth type and the guard rails.
#: → 47,924: the three filing tools and `preview_task` take `replaces`, the id
#: of the Task a re-cut replaces, which the owner's release then ends — the
#: argument a refusal for a queued Task's unlink points the Planner at.
#: → 47,928: its description says "when you re-cut a Task" rather than calling
#: the new Task a re-cut, as the glossary's Replacement entry has it.
#: → 48,328: Replacement and cancel-plan beside the harness repairs, the guard rails
#: and the fourth type.
#: → 49,628: the three filing tools and `preview_task` take `new_doc_units`,
#: the new Documentation Units a code Task's docs Worker writes, by path and
#: the globs each covers.
#: → 52,624: the three filing tools and `preview_task` take
#: `intended_architecture`, the elements and relationships a code Task is meant
#: to add to the project's Architecture Model, which the owner approves with it.
#: → 40,059: each argument of `create_task` is described once — `preview_task`
#: and a plan's entries take the same arguments undescribed but for
#: `impl_paths` and the required ones, and `update_parked_task` describes only
#: its own rules — and the descriptions no longer repeat what a refusal or an
#: answer says; the research, specialist and settings rules moved from the
#: Planner's prompt into the descriptions of the tools of their groups.
#: → 39,713: `update_parked_task` no longer lists the profiles or the rules a
#: rebuilt plan is validated by, which `create_task` and the refusals say.
#: → 39,746: the description of `type` says that a `change` Task's section
#: `## Rule it replaces` quotes the owner word for word, which the filing tools
#: now check against what the owner said or wrote; the refusal says the rest.
BOARD_TOOLS_RECORDED = 39746

BOARD_TOOLS = {"ceiling": BOARD_TOOLS_RECORDED + surface.HEADROOM,
               "recorded": BOARD_TOOLS_RECORDED}


def board_tools_size() -> int:
    """The bytes of the tool definitions a model is served."""
    return len(json.dumps(planner_tools.definitions(),
                          sort_keys=True).encode("utf-8"))


def test_the_board_tools_stay_inside_their_recorded_budget():
    """The board tools ratchet like every other model-facing surface."""
    found = surface.check_surface({"planner.tools": board_tools_size()},
                                  {"planner.tools": BOARD_TOOLS})
    assert not found, "\n".join(found)
