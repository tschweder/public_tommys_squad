#!/usr/bin/env python3
"""check_retired_roles.py — the retired senior/junior configuration stays retired.

The Stage model is the sole execution engine. The senior/junior
hierarchy's configuration — ``config/team.json``, ``config/planner.json``,
``config/ground-rules.json`` and their schemas — with the panel's loader for
them, describes a pipeline that never wrote a file or opened a pull request: a
configuration nothing honours is a second, false description of how work runs.
They are deleted; this checker is what keeps them deleted.

It fails, one line per problem, when

  - any of the seven retired paths still exists;
  - a file under ``agentctl/``, ``planner_panel/``, ``profiles/``, ``prompts/``,
    ``templates/``, ``config/`` or ``scripts/`` — this checker excepted —
    contains the whole word ``senior`` or ``junior``, or the text
    ``team.json``, ``ground-rules`` or ``config_loader`` (case-insensitive);
  - a profile's name contains ``senior`` or ``junior``.

The whole-word rule is why ``seniority`` is not a finding while ``Senior`` is.
It scans those named directories only — never ``tests/``, ``docs/`` or
``.git``. Derived bytecode is skipped: this module
necessarily contains the
literals it forbids, and so does the bytecode compiled from it.

It resolves the repository root from its own location, so it judges the tree it
lives in and not the caller's working directory. Standard library only.

Exit code 0 when nothing refers to the retired pipeline, 1 otherwise.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SELF = Path(__file__).resolve()

# The seven deleted paths, by their repository-relative names.
RETIRED_PATHS = (
    "config/team.json",
    "config/team.json.schema.json",
    "config/planner.json",
    "config/planner.json.schema.json",
    "config/ground-rules.json",
    "config/ground-rules.json.schema.json",
    "planner_panel/config_loader.py",
)

# The directories scanned for surviving references, and nothing else.
SCAN_ROOTS = ("agentctl", "planner_panel", "profiles", "prompts",
              "templates", "config", "scripts")

# Load-bearing, and fixed: the roles the retired hierarchy named. Whole words
# only, so a longer word that merely starts with one of them is no finding.
RETIRED_WORDS = re.compile(r"\b(senior|junior)\b", re.IGNORECASE)

# Load-bearing, and fixed: the settings and the loader of the retired pipeline.
RETIRED_TEXT = ("team.json", "ground-rules", "config_loader")

PROFILE_SUFFIXES = (".yaml", ".yml")
PROFILE_NAME = re.compile(r"^name:[ \t]*(.+?)[ \t]*$", re.MULTILINE)


def scanned_files() -> list[Path]:
    """Every file under the named roots, this checker and bytecode excepted."""
    files: list[Path] = []
    for area in SCAN_ROOTS:
        base = ROOT / area
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            if path.resolve() == SELF:
                continue
            files.append(path)
    return files


def content_problems(rel: str, text: str) -> list[str]:
    """One line per forbidden literal, naming the line that carries it."""
    problems: list[str] = []
    for line_no, line in enumerate(text.splitlines(), 1):
        found = [match.group(0).lower() for match in RETIRED_WORDS.finditer(line)]
        lowered = line.lower()
        found += [needle for needle in RETIRED_TEXT if needle in lowered]
        for needle in dict.fromkeys(found):
            problems.append(f"{rel}:{line_no}: names the retired {needle!r}")
    return problems


def profile_problems() -> list[str]:
    """A profile named after a retired role, in its file name or its name key."""
    problems: list[str] = []
    base = ROOT / "profiles"
    if not base.is_dir():
        return problems
    for path in sorted(base.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in PROFILE_SUFFIXES:
            continue
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(ROOT).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        names = [path.stem]
        names += [match.group(1).strip().strip("\"'") for match in PROFILE_NAME.finditer(text)]
        for name in dict.fromkeys(names):
            for word in ("senior", "junior"):
                if word in name.lower():
                    problems.append(
                        f"{rel}: the profile name {name!r} contains the retired role {word!r}")
    return problems


def main() -> int:
    problems: list[str] = []

    for rel in RETIRED_PATHS:
        if (ROOT / rel).exists():
            problems.append(
                f"{rel}: still exists — the retired senior/junior configuration is deleted")

    for path in scanned_files():
        rel = path.relative_to(ROOT).as_posix()
        problems += content_problems(rel, path.read_text(encoding="utf-8", errors="replace"))

    problems += profile_problems()

    if problems:
        for problem in problems:
            print(f"FAIL  {problem}")
        return 1

    print("retired roles: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
