"""budget.py — what a role's request costs a model's context window.

A model with a small context window (8k to 32k tokens) is a configuration fact,
not a model failure: the briefing either fits the window the profile's
Endpoint Settings declare, or the Task is refused before a request is sent,
naming the numbers. This module holds the measurements every other place reads:

- ``profile_floor`` is what a role costs before a Task says anything: its
  system prompt, its tool schemas and the fixed part of a Worker's briefing (the
  template and the binding rules). The endpoint probe refuses a window this
  floor and room for an answer do not fit.
- ``request_tokens`` is what one request costs, in the loop's own estimate
  (``agent.history.estimate_tokens``: JSON characters // 4, a deliberate
  over-estimate that needs no tokeniser).
- ``room_for_output`` is what an answer is given when the settings name no
  maximum: ``OUTPUT_RESERVE``.

Pure, apart from reading the committed profiles and prompts.
"""

# debug: exempt — pure measurement
from __future__ import annotations

import json
from pathlib import Path

from . import profiles
from .agent.history import estimate_tokens

#: The tokens an answer is given room for when the Endpoint Settings name no
#: ``max_output``: a Worker's turn is a tool call or a short file, rarely more.
OUTPUT_RESERVE = 2048

PLANNER = "planner"
_PLANNER_PROMPT = profiles.REPO_ROOT / "prompts" / "planner.md"


def tokens(text) -> int:
    """The loop's estimate for one piece of text: characters // 4."""
    return len(text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)) // 4


def request_tokens(messages, tools) -> int:
    """What one request costs its context window, as the loop estimates it."""
    return estimate_tokens(messages, tools)


def room_for_output(endpoint) -> int:
    """The tokens one answer is given: the settings' maximum, or the reserve."""
    named = getattr(endpoint, "max_output", None) if endpoint is not None else None
    return named or OUTPUT_RESERVE


def _skeleton() -> str:
    """The part of every Worker briefing no Task changes: template and rules."""
    from . import briefing  # briefing imports the loop's tools; keep this lazy
    template = briefing.WORKER_BRIEFING_TEMPLATE.read_text(encoding="utf-8")
    return template + "\n".join(briefing.BINDING_RULES)


def _worker_surface(profile) -> tuple[str, list]:
    from . import briefing
    prompt = briefing.prompt_bytes(profile).decode("utf-8", "replace")
    return prompt + _skeleton(), briefing.tool_definitions(profile)


def _planner_surface(profile) -> tuple[str, list]:
    from .tph import tools as planner_tools
    try:
        prompt = _PLANNER_PROMPT.read_text(encoding="utf-8")
    except OSError:
        prompt = ""
    return prompt, planner_tools.definitions(profile.get("tools") or ())


def profile_floor(name: str, *, profile_dir: Path = profiles.PROFILE_DIR) -> int | None:
    """What role ``name`` costs before a Task says anything, or None if unknown.

    The system prompt and the tool schemas the role is offered, plus — for a
    Worker — the briefing's template and binding rules, in the loop's estimate.
    A Task's goal, paths, criteria, repository map and messages come on top.
    """
    try:
        if name == PLANNER:
            text, schemas = _planner_surface(
                profiles.load_planner_profile(Path(profile_dir) / "planner.yaml"))
        else:
            found = profiles.select_by_name(name, Path(profile_dir))
            if not found:
                return None
            text, schemas = _worker_surface(found)
    except (profiles.ProfileError, OSError, ValueError):
        return None
    messages = [{"role": "system", "content": text}]
    return request_tokens(messages, schemas)
