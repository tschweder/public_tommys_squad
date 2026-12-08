#!/usr/bin/env python3
"""lint.py — the CI's first, cheapest step: does everything parse?

The repository pins no linter (a new dependency is the maintainer's decision),
so this checks what needs none: every Python file compiles, every shell script
passes `sh -n`, and every JSON file loads. The repository's own rules — the
`scripts/check_*.py` — run in the gate, where their imports exist.

Standard library only; it runs in the runner, before any image is built.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
SKIP = {".git", "__pycache__", "forgejo-data", "node_modules"}


def files(suffix: str):
    for path in sorted(ROOT.rglob(f"*{suffix}")):
        if not SKIP & set(path.relative_to(ROOT).parts) and path.is_file():
            yield path


def main() -> int:
    problems = []
    for path in files(".py"):
        try:
            # `compile`, not `py_compile`: nothing is written beside the source.
            compile(path.read_text(encoding="utf-8"), str(path), "exec",
                    dont_inherit=True)
        except (SyntaxError, ValueError, UnicodeDecodeError) as error:
            problems.append(f"{path.relative_to(ROOT)}: {error}")
    for path in files(".sh"):
        ran = subprocess.run(["sh", "-n", str(path)], capture_output=True, text=True)
        if ran.returncode != 0:
            problems.append(f"{path.relative_to(ROOT)}: {ran.stderr.strip()}")
    for path in files(".json"):
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, UnicodeDecodeError) as error:
            problems.append(f"{path.relative_to(ROOT)}: {error}")
    for problem in problems:
        print(f"FAIL  {problem}")
    print(f"lint: {len(problems)} problem(s)" if problems else "lint OK")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
