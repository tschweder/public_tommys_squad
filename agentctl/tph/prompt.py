"""agentctl/tph/prompt.py — the Planner's system message.

TPH's loop is briefed by ``prompts/planner.md`` — the Planner's own prompt,
never the Manager Repo's ``AGENTS.md``, never a coding-agent
persona — followed by the approved Planner skills the loop read from the
queue, each under its own name, verbatim and in name order (the same
convention ``agentctl/briefing.py``'s ``_skills_section`` renders for a
Worker's skills): a skill is text below the prompt and
nothing else, so it grants no tool and changes no rule the prompt states.

This module reads the one file it is given and nothing else — never a second
instruction file, never a model, never the network — so "never AGENTS.md" is
a property of its signature and not a rule it has to remember.
"""

from __future__ import annotations

from pathlib import Path

from .. import debuglog

COMPONENT = "tph.prompt"


def system_message(prompt_path, skills=()) -> str:
    """The Planner's whole system message: the prompt, then each skill.

    ``prompt_path`` is read as UTF-8 text and returned unchanged when
    ``skills`` is empty, so a session with no approved skill is briefed byte
    for byte by ``prompts/planner.md`` alone. ``skills`` is ``(name, version,
    body)`` triples — the shape ``agentctl/carry.py``'s own Worker skill
    query reads — rendered after the prompt, each under a
    heading naming it, in name order, its body verbatim: this function never
    edits, truncates or interprets a skill's text.
    """
    text = Path(prompt_path).read_text(encoding="utf-8")
    if not skills:
        rendered = text
    else:
        sections = [text.rstrip("\n")]
        for name, version, body in sorted(skills, key=lambda skill: skill[0]):
            sections.append(f"## {name} (version {version})\n\n{body.rstrip()}\n")
        rendered = "\n\n".join(sections)
    debuglog.emit(COMPONENT, "prompt.rendered", prompt_path=str(prompt_path),
                  skills=[name for name, _version, _body in skills],
                  bytes=len(rendered.encode("utf-8")))
    return rendered
