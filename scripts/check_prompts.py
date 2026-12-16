#!/usr/bin/env python3
"""check_prompts.py — a Worker prompt restates the contract and nothing else.

A prompt is instruction text a Worker reads literally, and it is a hand-written
restatement of the tool contract and the exchange directory, so it can drift
from them. A prompt that names a tool
``agentctl/agent/tools.py``'s ``TOOLS`` does not define, a file the briefing
does not describe, or an exchange path other than the two the Scheduler really
uses makes a Worker obey it, fail the paths gate, and lose its honest note.
The answer to drift is a build that fails, not a promise to be careful.

It reads every ``prompts/*.md`` and fails, one line per problem, naming the
file, the line and the offending name, when

  - a backticked identifier that looks like a tool — ``read_file``,
    ``write_file``, ``edit_file``, ``list_dir``, ``run``, or a token shaped like
    ``verb_file`` / ``verb_dir`` / ``verb_tool`` / ``verb_command`` — is not
    one of ``TOOLS``' names, or a retired spelling of a tool (``bash``,
    ``shell``, "the read tool" and their siblings) appears at all;
  - a ``.tomsquad/`` path is not one of the two the Scheduler reads and
    writes — ``.tomsquad/facts.md`` in, ``.tomsquad/note.md`` out — or a file
    the retired engine used is named (``NOTE.md``, ``BRIEFING.md``,
    ``STAGE-LOGS.md``, ``.report.md``);
  - a quoted briefing section name is not a ``## `` heading a briefing really
    has — one of the template files, or the docs Task's briefing.

A name inside a code span or a quoted example is still checked: the prompt is
instruction text, and a Worker reads it literally.

``prompts/planner.md`` is a different briefing for a different role
and is checked on its own terms instead: every backticked tool name it
carries must be one ``agentctl.planner_tools.definitions("planner")`` lists,
and a Worker-only tool name — ``write_file``, ``edit_file``, ``list_dir``,
``run`` — is a
capability the Planner does not hold.

It resolves the repository root from its own location, so it judges the tree it
lives in and not the caller's working directory. Standard library only, plus
the tree's own ``agentctl.agent.tools`` and ``agentctl.planner_tools`` for the
tool lists it checks against.

Exit code 0 when every prompt's facts are the contract's, 1 otherwise.
"""

# debug: exempt — a gate checker, it reports through its exit status
from __future__ import annotations

import difflib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentctl.agent.tools import TOOLS  # noqa: E402

#: Where the prompts are, and where a briefing's own headings live: every
#: template file, and ``agentctl/carry.py``, whose ``DOCS_BRIEFING`` is the one
#: briefing kept in code rather than in a template — a docs Worker's
#: ``## Unit`` and ``## Covers`` are exactly as real as ``## Rules`` is.
PROMPTS_DIR = Path("prompts")
TEMPLATES_DIR = Path("templates")
DOCS_BRIEFING_SOURCE = Path("agentctl") / "carry.py"

#: The names the tool list really defines, read from ``TOOLS`` itself: a tool
#: renamed there makes this checker judge the prompts against the new name
#: rather than drift away from it.
TOOL_NAMES = tuple(tool["function"]["name"] for tool in TOOLS)

#: A backticked token that looks like a tool even when it is not one: the five
#: real names, or a verb-shaped name ending in the noun the tool acts on.
TOOL_WORDS = frozenset({"read_file", "write_file", "edit_file", "list_dir", "run"})
TOOL_SHAPE = re.compile(r"^[a-z][a-z0-9_]*_(file|dir|tool|command)$")

#: A retired spelling cannot be derived from a live one — nothing in ``TOOLS``
#: says that ``bash`` or "the read tool" used to be how a Worker reached a
#: file — which is why the ones the prompts really carried are written down
#: here and checked for. The first two are whole words, so ``bashful`` is not
#: a finding; the rest are phrases.
RETIRED_TOOL_SPELLINGS = ("bash", "shell", "the read tool", "the write tool",
                          "the edit tool", "the list tool")
WORD_SPELLINGS = frozenset({"bash", "shell"})

#: The only two exchange paths the Scheduler uses (``briefing.py``,
#: ``carry.py``): the facts in, the note out. Any other ``.tomsquad/`` path is
#: a Worker writing where nothing reads. The last character is not a dot, so
#: the period that ends the sentence around a path is not read as part of it.
EXCHANGE_PATHS = (".tomsquad/facts.md", ".tomsquad/note.md",
                  # The holdout Worker's own: the directory its hidden suite is
                  # read from (``carry.HOLDOUT_DIRECTORY``).
                  ".tomsquad/holdout")
EXCHANGE_PATH = re.compile(r"\.tomsquad/[A-Za-z0-9_.-]*[A-Za-z0-9_-]")

#: Files of the retired engine, by the names the old prompts used.
RETIRED_FILES = ("NOTE.md", "BRIEFING.md", "STAGE-LOGS.md", ".report.md")

#: A section name is quoted with straight or curly double quotes. A single
#: quote is not one — it is an apostrophe, and a shell heredoc marker.
QUOTED = (re.compile(r'"([^"\n]{1,60})"'),
          re.compile(r"\u201c([^\u201d\n]{1,60})\u201d"))
#: ...and it reads as a section name when it is one to six capitalised words.
SECTION_SHAPE = re.compile(r"^[A-Z][A-Za-z]*(?:[ -][A-Za-z]+){0,5}$")

#: An inline code span, the fence that opens a block, the heading a briefing
#: template carries, and the tokens a span is split into for a tool name.
CODE_SPAN = re.compile(r"`([^`\n]+)`")
FENCE = "```"
HEADING = re.compile(r"^##[ \t]+(.+?)[ \t]*$", re.MULTILINE)
TOKEN = re.compile(r"[a-z0-9_]+")


def briefing_headings(root: Path) -> tuple[str, ...]:
    """Every ``## `` heading a briefing really has, in source order.

    Every ``templates/*.md``, and ``agentctl/carry.py`` — the one briefing a
    Task receives that is not a template file is the docs Task's, and a prompt
    that names its sections truly must not be told they do not exist.
    """
    found: list[str] = []
    sources = [*sorted((root / TEMPLATES_DIR).glob("*.md")),
               root / DOCS_BRIEFING_SOURCE]
    for path in sources:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for heading in HEADING.findall(text):
            if heading not in found:
                found.append(heading)
    return tuple(found)


def _line_problems(rel: str, line_no: int, line: str,
                   headings: tuple[str, ...]) -> list[str]:
    """Every problem in one line that is not about a backticked tool name."""
    problems: list[str] = []
    lowered = line.lower()

    for spelling in RETIRED_TOOL_SPELLINGS:
        if spelling in WORD_SPELLINGS:
            found = re.search(rf"\b{re.escape(spelling)}\b", lowered) is not None
        else:
            found = spelling in lowered
        if found:
            problems.append(f"{rel}:{line_no}: names the retired tool spelling {spelling!r}")

    for path in dict.fromkeys(EXCHANGE_PATH.findall(line)):
        if path not in EXCHANGE_PATHS:
            problems.append(
                f"{rel}:{line_no}: names the exchange path {path!r}; the Scheduler"
                f" uses {' and '.join(EXCHANGE_PATHS)}")

    for name in RETIRED_FILES:
        if name in line:
            problems.append(f"{rel}:{line_no}: names the retired file {name!r}")

    for pattern in QUOTED:
        for quoted in pattern.findall(line):
            if not SECTION_SHAPE.match(quoted) or quoted in headings:
                continue
            closest = difflib.get_close_matches(quoted, list(headings), n=1)
            problems.append(
                f"{rel}:{line_no}: quotes the briefing section {quoted!r}, which no"
                f" briefing has"
                + (f"; the closest real heading is {closest[0]!r}" if closest else ""))

    return problems


def prompt_problems(rel: str, text: str, headings: tuple[str, ...]) -> list[str]:
    """One line per problem in one prompt.

    An inline code span is checked, and so is every line inside a fenced block:
    a Worker reads both literally.
    """
    problems: list[str] = []
    fenced = False
    for line_no, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith(FENCE):
            fenced = not fenced
            continue
        problems += _line_problems(rel, line_no, line, headings)
        spans = [line] if fenced else CODE_SPAN.findall(line)
        for span in spans:
            for token in TOKEN.findall(span):
                if token in TOOL_WORDS or TOOL_SHAPE.match(token):
                    if token not in TOOL_NAMES:
                        problems.append(
                            f"{rel}:{line_no}: names the unknown tool {token!r};"
                            f" TOOLS defines {', '.join(TOOL_NAMES)}")
    return problems


#: The one prompt that is not a Worker's: it is checked against
#: the Planner's own tool list instead of ``agentctl.agent.tools.TOOLS``.
PLANNER_PROMPT_NAME = "planner.md"


def planner_tool_names() -> frozenset[str]:
    """Every tool name the Planner's profile holds.

    Imported here, not at module level: a tree that never ships
    ``prompts/planner.md`` — every case ``tests/test_prompts.py`` builds, for
    the Worker prompts alone — never needs ``agentctl.planner_tools`` or its
    database driver at all.
    """
    from agentctl import planner_tools
    return frozenset(
        tool["name"] for tool in
        planner_tools.definitions("planner", profiles_dir=str(ROOT / "profiles")))


def _planner_tool_shape(names: frozenset[str]) -> re.Pattern:
    """A backticked token shaped like one of the Planner's own tool names.

    Built from the live suffixes rather than a fixed list, so a tool the
    Planner's profile renames or gains is picked up with no edit here.
    """
    suffixes = sorted({name.rsplit("_", 1)[-1] for name in names if "_" in name},
                      key=len, reverse=True)
    pattern = "|".join(re.escape(suffix) for suffix in suffixes) or r"(?!)"
    return re.compile(r"^[a-z][a-z0-9_]*_(?:" + pattern + r")$")


def planner_prompt_problems(rel: str, text: str, names: frozenset[str]) -> list[str]:
    """``prompts/planner.md`` names only tools its own profile holds.

    A Worker-only tool (``write_file``, ``edit_file``, ``list_dir``, ``run``) is a capability
    the Planner does not have, and a name shaped like one of the
    Planner's own tool calls that is not in :func:`planner_tool_names` is an
    invented tool. Checked in every inline code span and every fenced line,
    the way a Worker prompt is checked.
    """
    problems: list[str] = []
    shape = _planner_tool_shape(names)
    fenced = False
    for line_no, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith(FENCE):
            fenced = not fenced
            continue
        spans = [line] if fenced else CODE_SPAN.findall(line)
        for span in spans:
            for token in TOKEN.findall(span):
                if token in TOOL_WORDS and token not in names:
                    problems.append(
                        f"{rel}:{line_no}: names the worker tool {token!r}, which"
                        f" the planner profile does not hold")
                elif shape.match(token) and token not in names:
                    problems.append(
                        f"{rel}:{line_no}: names the unknown tool {token!r}; the"
                        f" planner profile holds {', '.join(sorted(names))}")
    return problems


def main() -> int:
    problems: list[str] = []
    headings = briefing_headings(ROOT)
    names: frozenset[str] | None = None
    for path in sorted((ROOT / PROMPTS_DIR).glob("*.md")):
        rel = path.relative_to(ROOT).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        if path.name == PLANNER_PROMPT_NAME:
            if names is None:
                names = planner_tool_names()
            problems += planner_prompt_problems(rel, text, names)
        else:
            problems += prompt_problems(rel, text, headings)

    if problems:
        for problem in problems:
            print(f"FAIL  {problem}")
        return 1

    print("prompts: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
