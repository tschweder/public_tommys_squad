"""tests/test_planner_prompt.py — the Planner's own prompt.

``prompts/planner.md`` is the Planner's briefing: a committed prompt beside the
Worker prompts, never the Manager Repo's instructions, never a
coding-agent persona. This file proves its shape and size, that its loop waits
for the human's agreement before it files anything, and that it never drifts
into the Worker vocabulary it must not carry. The second half proves
``scripts/check_prompts.py``'s new gate: it rejects a Worker-only tool and an
invented one, and it passes the real file.

The prompt carries a Research section, and the last block proves its method: the two
tools it may reach by name, the budget, the two things that may never
leave in a query, and the one way a fact reaches a sealed Worker — a cited
**External facts** block in the Task's body. *Whether* the Planner may reach
the web is decided elsewhere; *what* it researches is this prompt's own guidance.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import check_prompts  # noqa: E402

PLANNER_PROMPT = ROOT / "prompts" / "planner.md"
#: Raised from 12 KiB with the bmd comparison of 2026-12-09: reading a long file
#: in pieces, filing a larger plan in parts and carrying how the requester
#: accepts the work are each a thing the Planner got wrong for want of being
#: told. The model surface ratchet (scripts/check_model_surface.py) still holds
#: the exact size.
MAX_BYTES = 13 * 1024

REQUIRED_SECTIONS = ("Role", "How you work", "A good Task", "Specialists",
                     "Research", "When to ask", "Helping review", "Limits",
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
    end = body.index("## A good Task")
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
    section = body[body.index("## How you work"):body.index("## A good Task")]
    assert "Answer in the language the human writes in." in section


def test_how_you_work_files_a_large_plan_in_parts_from_the_start():
    """The schema holds the limit; the prompt names it and the way."""
    body = prompt_text()
    section = body[body.index("## How you work"):body.index("## A good Task")]
    assert "`create_plan` takes at most four Tasks" in section
    assert "from the start" in section and "`link_blocking`" in section


def test_settings_says_what_to_do_when_a_gate_refuses_a_task_again_and_again():
    """On 2026-12-16 the Planner answered a gate that kept refusing by
    proposing `gates.matrix.mode: advisory`. The tool now refuses that; the
    prompt says what to do instead, and never to ask for a weaker gate."""
    body = prompt_text()
    section = body[body.index("## Settings"):body.index("## Research")]
    lowered = section.lower()
    assert "refuses a task again and again" in lowered
    assert "read its reason" in lowered
    assert "re-cut the task" in lowered and "ask the owner" in lowered
    assert "never ask for a weaker gate" in lowered
    assert "No setting switches off a gate the engine runs" in section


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


def test_it_never_names_the_retired_persona_or_calls_itself_a_card():
    lowered = prompt_text().lower()
    for phrase in FORBIDDEN_PHRASES:
        assert phrase not in lowered, f"carries the forbidden phrase {phrase!r}"


def test_it_names_only_tools_the_planner_profile_holds():
    """The dedicated gate, run against the committed file itself."""
    names = check_prompts.planner_tool_names()
    assert check_prompts.planner_prompt_problems(
        "prompts/planner.md", prompt_text(), names) == []


# --- 2. The Research section -------------------------------------------------


def research_section() -> str:
    """The prompt's ``## Research`` section, up to the next ``## `` heading."""
    body = prompt_text()
    start = body.index("## Research")
    rest = body[start + len("## Research"):]
    end = rest.find("\n## ")
    return rest if end == -1 else rest[:end]


def test_the_research_section_names_the_two_tools_and_no_other_reach():
    """``web_search`` and ``web_read`` are the whole channel."""
    section = research_section()
    assert "`web_search`" in section
    assert "`web_read`" in section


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


def test_the_research_section_never_puts_target_project_code_or_a_secret_in_a_query():
    """The mechanical screen is the other half; this is the guidance."""
    section = research_section()
    lowered = section.lower()
    assert "never put target project code or a secret in a query" in lowered
    assert "query" in lowered and "secret" in lowered
    assert "visible to the search engines" in lowered or "leaves this deployment" in lowered


def test_the_research_section_says_a_fact_reaches_a_worker_as_a_cited_block():
    """A Worker is sealed: the fact arrives as text with its URL."""
    section = research_section()
    lowered = section.lower()
    assert "external facts" in lowered
    assert "worker has no network" in lowered
    assert "url" in lowered
    start = lowered.index("how a fact reaches a worker")
    assert "external facts" in lowered[start:]
    assert "url" in lowered[start:]


# --- 3. The Specialists section ---------------------------------------------


def specialists_section() -> str:
    """The prompt's ``## Specialists`` section, up to the next ``## `` heading."""
    body = prompt_text()
    start = body.index("## Specialists")
    rest = body[start + len("## Specialists"):]
    end = rest.find("\n## ")
    return rest if end == -1 else rest[:end]


def test_the_specialists_section_names_the_tool_and_the_profiles_it_may_not_duplicate():
    """``propose_worker`` is the door and ``board_status`` is the list."""
    section = specialists_section()
    assert "`propose_worker`" in section
    assert "`board_status`" in section
    assert "never duplicate" in section.lower()


def test_the_specialists_section_says_the_human_approves_and_what_the_bundle_carries():
    """The approval flow and the endpoint rule, stated as guidance and not restated."""
    section = specialists_section()
    lowered = section.lower()
    assert "only a human writes" in lowered, "the file-owner fact is not stated"
    assert "proposal" in lowered
    assert "human approves" in lowered
    assert "team" in lowered and "several bundles" in lowered
    assert "no binding rules" in lowered
    assert "no endpoint" in lowered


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
