"""tests/test_planner_prompt.py — the Planner's own prompt.

``prompts/planner.md`` is the Planner's briefing: a committed prompt beside the
Worker prompts, never the Manager Repo's instructions, never a
coding-agent persona. This file proves its shape and size, that its loop waits
for the human's agreement before it files anything, and that it never drifts
into the Worker vocabulary it must not carry. The second half proves
``scripts/check_prompts.py``'s new gate: it rejects a Worker-only tool and an
invented one, and it passes the real file.

The prompt states only what a tool cannot check, by case: the role, the flow,
one table of which type and which fields each kind of work takes, one worked
example per type, a re-cut, the re-plan turn, and the limits. What the tools of
a group the owner switches on need — research, specialists, settings — the
descriptions of those tools say, and the blocks below prove each rule moved
there rather than went missing: the two research tools, their budget, the two
things that may never leave in a query and the one way a fact reaches a sealed
Worker (a cited **External facts** block in the Task's body); what a Worker
bundle carries and who approves it; and what to do when a gate keeps refusing.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import json  # noqa: E402

from agentctl import planner_tools  # noqa: E402
from agentctl.tph import tools as tph_tools  # noqa: E402
from scripts import check_prompts  # noqa: E402

PLANNER_PROMPT = ROOT / "prompts" / "planner.md"
#: Raised from 12 KiB with the bmd comparison of 2026-12-09 to 13 KiB, and
#: lowered to 8 KiB when the prompt was rewritten by case: what a tool can
#: check, the tool checks and says in its answer, and the rules of the tool
#: groups the owner switches on stand in those tools' descriptions. The model
#: surface ratchet (scripts/check_model_surface.py) still holds the exact size.
MAX_BYTES = 8 * 1024

REQUIRED_SECTIONS = ("Role", "How you work",
                     "What kind of work — which type — which fields",
                     "A good Task", "When to ask", "Helping review", "Limits",
                     "Examples")

#: Case-insensitive; the prompt must carry none of these at all.
FORBIDDEN_PHRASES = ("coding agent", "agents.md", "docker compose", "card")

FAKE_PLANNER_NAMES = frozenset({"create_task", "preview_task", "get_task"})


def prompt_text() -> str:
    return PLANNER_PROMPT.read_text(encoding="utf-8")


# --- 1. the prompt itself ---------------------------------------------------


def test_the_file_exists_and_is_small():
    assert PLANNER_PROMPT.is_file()
    assert PLANNER_PROMPT.stat().st_size < MAX_BYTES, \
        f"{PLANNER_PROMPT} is {PLANNER_PROMPT.stat().st_size} bytes, not under {MAX_BYTES}"


def test_it_has_every_required_section():
    body = prompt_text()
    for section in REQUIRED_SECTIONS:
        assert f"## {section}" in body, f"missing section {section!r}"


def test_how_you_work_waits_for_the_humans_agreement_before_filing():
    body = prompt_text()
    start = body.index("## How you work")
    end = body.index("## What kind of work")
    section = body[start:end]
    lowered = section.lower()

    assert "propose" in lowered
    assert "agreement" in lowered
    assert "create_task" in section
    assert "create_plan" in section

    propose_at = lowered.index("propose")
    agreement_at = lowered.index("agreement")
    assert propose_at < agreement_at < section.index("create_task")
    assert propose_at < agreement_at < section.index("create_plan")


def test_how_you_work_answers_in_the_humans_language():
    """In the bmd comparison of 2026-12-13 (vm/squad/w2-turn1.json) the Planner
    answered an owner writing German in English: "I've read the whole
    contract. Next I'll look at the project, ..." One sentence says which
    language the conversation is in."""
    body = prompt_text()
    section = body[body.index("## How you work"):body.index("## What kind of work")]
    assert "Answer in the language the human writes in." in section


def test_how_you_work_files_a_large_plan_in_parts_from_the_start():
    """The schema holds the limit; the prompt names it and the way."""
    body = prompt_text()
    section = body[body.index("## How you work"):body.index("## What kind of work")]
    assert "`create_plan` takes at most four Tasks" in section
    assert "from the start" in section and "`link_blocking`" in section


def test_what_to_do_when_a_gate_refuses_a_task_again_and_again_is_held_twice():
    """On 2026-12-16 the Planner answered a gate that kept refusing by
    proposing `gates.matrix.mode: advisory`. The tool refuses that; the prompt's
    limits say what to do instead in every session, and the settings tool,
    which a session holds once the owner switches its group on, says it
    again beside which settings exist."""
    body = prompt_text()
    limits = body[body.index("## Limits"):body.index("## Examples")].lower()
    for said in ("refuses a task again and again", "read its reason",
                 "re-cut the task", "ask the owner", "never ask for a weaker gate"):
        assert said in limits, said
    setting = description("propose_setting")
    lowered = setting.lower()
    for said in ("refuses a task again and again", "read its reason",
                 "re-cut the task", "ask the owner", "never ask for a weaker gate",
                 "with the human's agreement", "when the evidence says"):
        assert said in lowered, said
    assert "No setting can switch off the path gate" in setting


def description(name: str) -> str:
    """One tool's description, as the Planner's harness offers it."""
    groups = list(tph_tools.GROUPS)
    for tool in tph_tools.definitions(groups):
        if tool["function"]["name"] == name:
            return tool["function"]["description"]
    raise AssertionError(f"{name} is in no group")


def test_helping_review_says_what_the_planner_may_do_after_the_owners_re_plan():
    """The owner's re-plan hands a failed Task to the Planner: in that turn the
    re-cut may be filed at once as drafts naming what they replace, because a
    draft does nothing before the owner's go, and the Planner still asks when it
    cannot tell what the owner wants."""
    body = prompt_text()
    section = body[body.index("## Helping review"):body.index("## Limits")]
    assert "`replaces`" in section
    assert "re-plan of a failed Task you may file its re-cut at once" in section
    assert "with no yes asked first" in section
    assert "a draft does nothing before the owner's go" in section
    assert "Ask if you cannot tell what they want." in section


def test_a_re_cut_of_another_type_becomes_a_change_only_on_the_owners_answer():
    """After the re-plan the Planner may not make a failed Task of another type
    a `change` on its own: the filing tools refuse it until the owner answered,
    and the prompt says so where it speaks of the re-plan."""
    body = prompt_text()
    section = body[body.index("## Helping review"):body.index("## Limits")]
    assert ("A re-cut keeps the failed Task's type until the owner answers that"
            " the rule is replaced.") in section


def test_the_table_says_that_a_change_quotes_the_owner():
    table = section_of("What kind of work — which type — which fields")
    assert "`## Rule it replaces` in the goal, quoting the owner" in table


def test_it_never_names_the_retired_persona_or_calls_itself_a_card():
    lowered = prompt_text().lower()
    for phrase in FORBIDDEN_PHRASES:
        assert phrase not in lowered, f"carries the forbidden phrase {phrase!r}"


def test_it_names_only_tools_the_planner_profile_holds():
    """The dedicated gate, run against the committed file itself."""
    names = check_prompts.planner_tool_names()
    assert check_prompts.planner_prompt_problems(
        "prompts/planner.md", prompt_text(), names) == []


# --- 2. The research rules, in the research tools' own description ---------


def research_section() -> str:
    """What the Planner reads about research: ``web_search``'s description, the
    research group's own text, offered once the owner switches it on."""
    return description("web_search")


def test_the_research_section_names_the_two_tools_and_no_other_reach():
    """``web_search`` and ``web_read`` are the whole channel."""
    section = research_section()
    assert "`web_read`" in section and "only reach" in section
    assert "web_search" in description("web_read")


def test_the_research_section_states_the_budget():
    """A few calls per question, and the session's own hard limits, in numbers."""
    lowered = research_section().lower()
    assert "budget" in lowered, "the section states no budget"
    assert "three" in lowered, "the per-question allowance is not stated in numbers"
    assert "twelve" in lowered and "fifteen" in lowered, \
        "the session's own search and read limits are not stated"


def test_the_research_section_says_when_to_research_and_when_not_to():
    section = research_section().lower()
    assert "when to research" in section
    assert "when not to" in section
    assert "primary source" in section, "no primary-sources-first rule"
    assert "second" in section, "no second-source rule for a fact that reaches a Task"
    assert "disagree" in section


def test_the_research_section_never_puts_target_project_code_or_a_secret_in_a_query():
    """The mechanical screen is the other half; this is the guidance."""
    lowered = research_section().lower()
    assert "never put target project code or a secret in a query" in lowered
    assert "visible to the search engines" in lowered
    assert "a question for the human" in lowered


def test_the_research_section_says_a_fact_reaches_a_worker_as_a_cited_block():
    """A Worker is sealed: the fact arrives as text with its URL."""
    lowered = research_section().lower()
    start = lowered.index("how a fact reaches a worker")
    assert "worker has no network" in lowered[start:]
    assert "external facts" in lowered[start:]
    assert "url" in lowered[start:]


def test_the_prompt_leaves_research_to_the_tools_of_its_group():
    body = prompt_text()
    assert "web_search" not in body and "## Research" not in body


# --- 3. The specialists' rules, in `propose_worker`'s own description --------


def test_the_specialists_section_names_the_tool_and_the_profiles_it_may_not_duplicate():
    """``board_status`` is the list, and a bundle never duplicates a profile."""
    section = description("propose_worker")
    assert "`board_status`" in section
    assert "never duplicate" in section.lower()


def test_the_specialists_section_says_the_human_approves_and_what_the_bundle_carries():
    """The approval flow and the endpoint rule, stated as guidance and not restated."""
    lowered = description("propose_worker").lower()
    assert "only a human writes" in lowered, "the file-owner fact is not stated"
    assert "proposal" in lowered
    assert "the human decides" in lowered
    assert "team" in lowered and "several bundles" in lowered
    assert "no binding rules" in lowered
    assert "no endpoint" in lowered
    assert "once the human agrees" in lowered
    assert "its own approval" in lowered


# --- the prompt by case --------------------------------------------------------


def section_of(heading: str) -> str:
    body = prompt_text()
    rest = body[body.index(f"## {heading}") + len(heading) + 3:]
    end = rest.find("\n## ")
    return rest if end == -1 else rest[:end]


def test_the_flow_ends_every_turn_with_reply_or_a_question():
    section = section_of("How you work")
    for step in ("**Look.**", "**Propose**", "**Preview**", "**File**",
                 "**End every turn**"):
        assert step in section, step
    assert section.index("**Propose**") < section.index("**Preview**") \
        < section.index("**File**") < section.index("**End every turn**")


def test_one_table_says_which_type_and_which_fields_each_kind_of_work_takes():
    table = section_of("What kind of work — which type — which fields")
    for value in ('`type: "feature"`', '`type: "change"`', '`type: "refactor"`',
                  '`type: "protected"`', '`kind: "docs"`', "`## Rule it replaces`"):
        assert value in table, value


def test_the_prompt_has_one_example_per_type_a_re_cut_and_the_re_plan_turn():
    examples = section_of("Examples")
    for label, value in (("A feature:", None), ("A change", '"type": "change"'),
                         ("A refactor:", '"type": "refactor"'),
                         ("A protected Task:", '"type": "protected"'),
                         ("A Docs Task:", '"kind": "docs"'),
                         ("A re-cut that names what it replaces:", '"replaces": 41'),
                         ("The re-plan turn:", "`replaces`")):
        assert examples.count(label) == 1, label
        if value:
            assert value in examples, value


def _examples() -> list[dict]:
    """Every whole Task the examples show, as JSON: the inline ones and the
    fenced one. The re-cut is a fragment (it ends in "…") and says so."""
    import re
    examples = section_of("Examples")
    found = [json.loads(match) for match in re.findall(r"`(\{.*?\})`", examples)
             if "…" not in match]
    found += [json.loads(block) for block in
              re.findall(r"```json\n(.*?)\n```", examples, re.S)]
    return found


def test_each_example_holds_every_field_its_type_requires_or_says_it_is_left_out():
    """A Planner copies an example as it stands: a field the filing tools
    require that an example lacks is refused, unless the sentence before the
    examples names it as one they leave out."""
    examples = section_of("Examples")
    lead = examples.strip().splitlines()[0]
    shown = _examples()
    assert len(shown) == 5, shown
    for example in shown:
        kind = example.get("kind") or "code"
        task_type = example.get("type") or "feature"
        missing = planner_tools._missing(
            example, ("project", *planner_tools.INTENT_REQUIRED),
            kind=kind, task_type=task_type)
        for name in missing:
            assert f"`{name}`" in lead, (example.get("title"), name, lead)


def test_the_change_example_replaces_a_rule_only_where_the_owner_said_so():
    examples = section_of("Examples")
    change = examples[examples.index("A change"):examples.index("A refactor:")]
    assert "only where the owner said the rule is replaced; otherwise ask" in change
    assert "## Rule it replaces" in change
    for said in ("As it is:", "As it shall be:", "Where the owner said so:"):
        assert said in change, said
    assert "a Task would replace a rule the owner did not say is replaced" \
        in section_of("When to ask")


# --- 4. scripts/check_prompts.py's planner gate -----------------------------


def test_check_prompts_rejects_a_worker_only_tool():
    problems = check_prompts.planner_prompt_problems(
        "prompts/planner.md", "Use `write_file` to file a Task.\n",
        FAKE_PLANNER_NAMES)
    assert any("write_file" in problem for problem in problems), problems


def test_check_prompts_rejects_run():
    problems = check_prompts.planner_prompt_problems(
        "prompts/planner.md", "Then `run` the command.\n", FAKE_PLANNER_NAMES)
    assert any("run" in problem for problem in problems), problems


def test_check_prompts_rejects_an_invented_tool():
    problems = check_prompts.planner_prompt_problems(
        "prompts/planner.md", "Call `delete_task` to remove it.\n",
        FAKE_PLANNER_NAMES)
    assert any("delete_task" in problem for problem in problems), problems


def test_check_prompts_accepts_a_real_planner_tool():
    problems = check_prompts.planner_prompt_problems(
        "prompts/planner.md", "Call `get_task` to read it.\n", FAKE_PLANNER_NAMES)
    assert problems == []


def test_check_prompts_passes_on_the_whole_tree():
    assert check_prompts.main() == 0
