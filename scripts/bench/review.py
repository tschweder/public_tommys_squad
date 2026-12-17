"""review.py — the blind review: two arms' repositories, read without knowing whose.

After two arms ran a suite, a reviewer that knows nothing of either reads the
repositories they left and scores them by the suite's review prompt. Two
things are done here, and neither asks a model:

- **prepare** copies each project's two repositories into one directory under
  the names `R1` and `R2`, in an order drawn per project from a seed, without
  their git history and without following or copying a link. The key —
  which name is which arm — is written beside that directory, never into it,
  and the reviewer is shown the directory alone. The suite's review prompt is
  copied next to the key.
- **score** reads the reviewer's one JSON object, checks it against the key,
  and sums each arm's points: every numeric criterion from 1 to 5, per
  project.

The reviewer's own session is `claude_code.review_session`: a Claude Code
session of an arm given for the review, with the prompt, on the trees alone,
guarded and counted like any other session of the harness.

Known limit of the blindness, to be written into a report that uses it: test
names that carry a Criterion's id can give a squad's repository away.
"""
from __future__ import annotations

import json
import os
import random
import shutil
import stat
from pathlib import Path

NAMES = ("R1", "R2")
_LEFT_OUT = (".git", "__pycache__", ".pytest_cache", ".tomsquad")


class Refused(RuntimeError):
    """The review cannot be prepared or scored; one sentence says why."""


def _copy(source: Path, dest: Path) -> None:
    """Copy a tree's directories and regular files, and nothing else.

    A repository an arm left is a model's output. A link in it is not followed
    and not copied: followed, it would put a file of this machine before the
    reviewer.
    """
    dest.mkdir(parents=True)
    for folder, dirs, files in os.walk(source, followlinks=False):
        dirs[:] = sorted(name for name in dirs if name not in _LEFT_OUT
                         and not os.path.islink(Path(folder) / name))
        target = dest / Path(folder).relative_to(source)
        target.mkdir(exist_ok=True)
        for name in sorted(files):
            path = Path(folder) / name
            if stat.S_ISREG(os.lstat(path).st_mode):
                shutil.copyfile(path, target / name, follow_symlinks=False)


def prepare(suite, trees: dict, out: Path, *, seed: int) -> dict:
    """Blind two arms' repositories under ``out/trees``; the key.

    ``trees`` maps each arm's label to ``{project key: its repository's
    tree}``.
    """
    arms = sorted(trees)
    if len(arms) != 2:
        raise Refused(f"a blind review compares two arms, got {len(arms)}")
    projects = [project.key for project in suite.projects
                if all(project.key in trees[arm] for arm in arms)]
    if not projects or any(set(trees[arm]) != set(projects) for arm in arms):
        raise Refused("a blind review needs the same projects from the two arms")
    out = Path(out)
    if out.exists():
        raise Refused(f"{out} exists: a review is prepared once")
    draw = random.Random(seed)
    key = {}
    for project in projects:
        order = list(arms)
        draw.shuffle(order)
        key[project] = dict(zip(NAMES, order))
        for name, arm in key[project].items():
            _copy(Path(trees[arm][project]), out / "trees" / project / name)
    (out / "key.json").write_text(json.dumps(key, indent=1) + "\n", encoding="utf-8")
    (out / "prompt.txt").write_bytes(suite.review_prompt.read_bytes())
    return key


def score(answer: dict, key: dict, *, prompt: str) -> dict:
    """Each arm's points from the reviewer's answer, through the key.

    ``prompt`` names the review prompt the reviewer was given: its criteria
    are the scale, and the report names it beside the points.
    """
    if not isinstance(answer, dict):
        raise Refused("the reviewer's answer is one JSON object")
    criteria: list[str] = []
    arms: dict = {}
    projects: dict = {}
    for project, names in key.items():
        given = answer.get(project)
        if not isinstance(given, dict):
            raise Refused(f"the review holds nothing for {project}")
        projects[project] = {}
        for name in NAMES:
            marks = given.get(name)
            if not isinstance(marks, dict):
                raise Refused(f"the review of {project} holds no {name}")
            if not criteria:
                criteria = [criterion for criterion, value in marks.items()
                            if isinstance(value, int) and not isinstance(value, bool)]
            points = 0
            for criterion in criteria:
                value = marks.get(criterion)
                if isinstance(value, bool) or not isinstance(value, int):
                    raise Refused(f"the review of {project}, {name} gives no mark"
                                  f" for {criterion}")
                if not 1 <= value <= 5:
                    raise Refused(f"the review of {project}, {name} marks"
                                  f" {criterion} with {value}: a mark is 1 to 5")
                points += value
            arm = names[name]
            projects[project][arm] = points
            arms[arm] = arms.get(arm, 0) + points
    return {"prompt": prompt, "criteria": criteria,
            "max_points": len(criteria) * 5 * len(key),
            "arms": dict(sorted(arms.items())), "projects": projects}
