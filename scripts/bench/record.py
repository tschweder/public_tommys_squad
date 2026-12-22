"""record.py — one order-driven run as a directory.

Everything a run of an order-driven suite leaves behind lies in one directory,
`bench-results/<run>/` in the checkout the harness runs in:

    run.json            the suite, the arm, the projects and the Owner Policy's hash
    OWNER-POLICY.md     the policy as it stood when the run was created
    actions.jsonl       the Action Log (actions.py)
    money.json          the paid steps, their go and their caps (money.py)
    usage.jsonl         every reading of a provider's usage figure
    orders/             the text each order was given as, `<project>-w<wave>.txt`
    grades/             the hidden checks' result per project and wave:
                        `<project>-w<wave>.json`, and where Solved Orders are
                        counted `<project>-w<wave>.start.json` for a grade made
                        before the order was given
    claude-code/        the result of each Claude Code session, for that arm
    review/             the blind review's blinded trees, key and scores
    chain-review/       the blind review of the Chain: each pass's prompt, its
                        request and its answer as it came, the key and scores
    report.json, report.md

A run may hold a part of its suite's projects: one created for the chain alone
names only the suite's chains under `projects`, and says so (`chain_only`).

The Owner Policy is copied in when the run is created — before anything is
ordered — and its sha256 is kept in `run.json`. A run whose stored copy no
longer has that hash is refused: a policy that changed during a run is not the
policy the run was held to.

The directory is ignored by git (`/bench-results/`); nothing in it is ever
committed.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
RESULTS = ROOT / "bench-results"
POLICY = Path(__file__).resolve().parent / "OWNER-POLICY.md"
POLICY_NAME = "OWNER-POLICY.md"

_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")


class Refused(RuntimeError):
    """The run cannot be created, read or continued; one sentence says why."""


def _stamp(at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


@dataclass
class Run:
    """A run's directory and its `run.json`."""

    directory: Path
    doc: dict

    @property
    def actions(self) -> Path:
        return self.directory / "actions.jsonl"

    @property
    def money(self) -> Path:
        return self.directory / "money.json"

    @property
    def usage(self) -> Path:
        return self.directory / "usage.jsonl"

    @property
    def grades(self) -> Path:
        return self.directory / "grades"

    @property
    def claude_code(self) -> Path:
        return self.directory / "claude-code"

    @property
    def review(self) -> Path:
        return self.directory / "review"

    @property
    def chain_review(self) -> Path:
        return self.directory / "chain-review"

    @property
    def run_id(self) -> str:
        return self.doc["run"]

    @property
    def arm(self) -> dict:
        return self.doc["arm"]

    @property
    def orders(self) -> Path:
        return self.directory / "orders"

    def order_file(self, project: str, wave: int) -> Path:
        """Where the text an order was given as is kept."""
        return self.orders / f"{project}-w{wave}.txt"

    def keep_order(self, project: str, wave: int, text: str) -> None:
        """Store the text an Arm was given for an order, as it was given: the
        report shows from it that every Arm was given the same order."""
        self.orders.mkdir(exist_ok=True)
        self.order_file(project, wave).write_bytes(text.encode("utf-8"))

    def order_given(self, project: str, wave: int) -> str | None:
        try:
            return self.order_file(project, wave).read_bytes().decode("utf-8")
        except OSError:
            return None

    def grade_file(self, project: str, wave: int, *, start: bool = False) -> Path:
        """Where a grade is kept: the wave's own, or — ``start`` — the one
        made before its order was given."""
        return self.grades / f"{project}-w{wave}{'.start' if start else ''}.json"

    def graded(self, project: str, wave: int, *, start: bool = False) -> dict | None:
        """A stored grade, or ``None`` where there is none that can be read."""
        try:
            found = json.loads(self.grade_file(project, wave, start=start)
                               .read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return found if isinstance(found, dict) else None

    def link_tree(self, project: str, wave: int) -> Path:
        """Where the tree a coding agent alone left after one link of a chain
        lies, once it was stored. Its tree goes on changing with the next
        order, so the grader reads a link from here: to hand it to the hidden
        checks of the later links, and to grade it again."""
        return self.claude_code / "links" / f"{project}-w{wave}"

    def project(self, key: str) -> dict:
        """Where a project of the suite lives in this run: slug, owner, repo."""
        found = self.doc["projects"].get(key)
        if found is None:
            raise Refused(f"run {self.run_id} has no project {key!r}; it has"
                          f" {', '.join(sorted(self.doc['projects']))}")
        return found

    def check_policy(self) -> None:
        """Refuse a run whose stored Owner Policy is not the one it began with."""
        stored = self.directory / POLICY_NAME
        try:
            digest = hashlib.sha256(stored.read_bytes()).hexdigest()
        except OSError:
            digest = ""
        if digest != self.doc["policy"]["sha256"]:
            raise Refused(
                f"the Owner Policy stored with run {self.run_id} is not the one"
                f" the run was created with ({stored}): a policy is fixed before"
                f" a run starts and is not changed during it")

    def save(self) -> None:
        (self.directory / "run.json").write_text(
            json.dumps(self.doc, indent=1, ensure_ascii=False) + "\n",
            encoding="utf-8")


def _directory(root: Path, run_id: str) -> Path:
    if not isinstance(run_id, str) or not _RUN_ID.match(run_id):
        raise Refused(f"{run_id!r} is not a run's name: letters, digits, dots,"
                      f" hyphens and underscores")
    return Path(root) / run_id


def create(root: Path, *, run_id: str, suite: str, arm: dict, projects: dict,
           policy: Path = POLICY, clock=time.time, chain_only: bool = False) -> Run:
    """Make the run's directory and store the Owner Policy in it.

    ``projects`` maps each project key of the suite to the slug, the owner and
    the repository it has in this deployment. ``arm`` is the arm's
    configuration as it was given at run time; it is data of the run and is
    never read from this repository. ``chain_only`` says that the run holds
    the suite's chains and nothing else.
    """
    directory = _directory(root, run_id)
    if directory.exists():
        raise Refused(f"{directory} exists: a run is created once; choose"
                      f" another name")
    for key, place in projects.items():
        if not all(isinstance(place.get(field), str) and place[field]
                   for field in ("slug", "owner", "repo")):
            raise Refused(f"project {key}: a slug, an owner and a repo are needed")
    text = Path(policy).read_bytes()
    directory.mkdir(parents=True)
    (directory / POLICY_NAME).write_bytes(text)
    run = Run(directory, {
        "run": run_id, "suite": suite, "arm": dict(arm),
        "created_at": _stamp(clock()),
        "policy": {"file": POLICY_NAME, "sha256": hashlib.sha256(text).hexdigest()},
        "projects": {key: {field: place[field] for field in ("slug", "owner", "repo")}
                     for key, place in sorted(projects.items())},
        "routes": {},
    })
    if chain_only:
        run.doc["chain_only"] = True
    run.save()
    return run


def load(root: Path, run_id: str) -> Run:
    directory = _directory(root, run_id)
    try:
        doc = json.loads((directory / "run.json").read_text(encoding="utf-8"))
    except OSError:
        raise Refused(f"there is no run {run_id} ({directory})") from None
    except ValueError:
        raise Refused(f"{directory / 'run.json'} is not JSON") from None
    return Run(directory, doc)
