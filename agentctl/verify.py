"""agentctl/verify.py — check an Evidence Package without trusting who wrote it.

``python3 -m agentctl.verify <package>`` needs Docker and git and nothing else:
no model, no queue, no panel. It answers **confirmed** or **refuted**, one
point at a time and each with its reason:

1. **The record is whole.** Every entry of the log hashes to what it says and
   names the entry before it; every blob and file is the content its hash
   names; the manifest is the one the chain's last entry recorded; nothing was
   lost while recording; the root is the one the pull request names
   (``--root``); the signature is the owner's (``--public-key``).
2. **The commits are real.** Each commit the manifest names exists — in the
   repository given with ``--repo``, or in the package's own bundle — the test
   commit descends from the base and the implementation commit from the test
   commit, and the change every Worker position recorded is the diff git
   computes between its two commits.
3. **The gates say the same again.** The path and protected gates are judged
   on that recomputed diff, the frozen gate on the files of the commits
   themselves, and the Acceptance Command is run again in the recorded image —
   red on the test commit, green on the implementation commit — in a Sandbox
   sealed exactly as the Scheduler's was. The verdict functions are the
   Scheduler's own (``agentctl/gates.py``), given facts this command gathered
   itself; what the package *says* a gate saw is compared, never believed.

Tests a Mutation Worker appended are held the same way. From the package's own
reports: every appended test passes on the implementation and fails in a run
against a surviving mutant, and the numbers are the ones those runs give. From
git: its commit only appended to the Task's test files. Made again in a
Sandbox: the run with the appended tests, and the run against every mutant the
package says they kill — the mutant is generated again from the commit. The
mutation measurement itself is not made again, here or for any other package:
its numbers, and the mutants the package says were left, are the record's.

What a Model Worker added to the Architecture Model is held too. From git: its
commit changed the model's file and nothing else, and comes after the
implementation commit; the files the Task added before it are read again. From
the package: the normalised graph of the model before and after it — the parse
needs the sealed parser, which this command does not run — each bound by its
sha256 to the text git holds. Made again on those: the second graph holds every
element, path glob and declared relationship of the first unchanged — an
Implied Relationship of the first is not held — and covers every file the Task
added.

A point that could not be checked — no repository, no image, ``--no-rerun`` —
is **not checked**, and a package with one is not confirmed: the command exits
0 only when every point was checked and held, 1 when one was refuted, and 2
when nothing was refuted but something was left unchecked. The one exception
is the signature of a package that carries none and was not asked for one: it
is reported, and it claims nothing that could be left unchecked.

The image is named by its id, never a tag. An image built on one machine does
not exist on another, so a verifier elsewhere loads it first (``docker load``
of the owner's ``docker save``); without it the two runs are *not checked*.
"""

# debug: exempt — a reader's command; it writes no event

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import (architecture, criteria, evidence, gates, interface, junit, matrix,
               pdocs, proofs, redstub, regression, stages)
from .sandbox import Limits
from .workspace import Checkout, CheckoutError

CONFIRMED = "confirmed"
REFUTED = "refuted"
NOT_CHECKED = "not checked"

#: The labels of a Sandbox this command creates, so a sweep can tell them apart.
LABELS = {"tomsquad.role": "verify"}


@dataclass(frozen=True)
class Point:
    """One thing checked: its name, what was found, and why."""

    name: str
    verdict: str
    detail: str = ""
    # A point that was not checked because the package makes no such claim —
    # an unsigned package's signature — and so does not stand between the
    # package and "confirmed".
    optional: bool = False


def _point(name, ok, detail="") -> Point:
    return Point(name, CONFIRMED if ok else REFUTED, detail)


# --- 1. the record is whole -----------------------------------------------------


def chain_points(package, *, root=None, public_key=None) -> list:
    """The points that need the package and nothing else."""
    package = Path(package)
    try:
        log = evidence.entries(package)
    except evidence.EvidenceError as error:
        return [Point("chain", REFUTED, str(error))]
    points = [_chain(log), _blobs(package, log)]

    try:
        manifest = evidence.read_manifest(package)
    except evidence.EvidenceError as error:
        return points + [Point("manifest", REFUTED,
                               f"the package is not sealed: {error}")]
    points.append(_files(package, log, manifest))
    points.append(_manifest(log, manifest))
    lost = manifest.get("lost")
    points.append(_point("complete", lost == 0,
                         "nothing was lost while recording" if lost == 0
                         else f"{lost} entries could not be recorded"))
    points.append(_anchor(log, root))
    points.append(_signature(package, public_key))
    return points


def _chain(log) -> Point:
    previous = evidence.GENESIS
    for number, entry in enumerate(log, start=1):
        if entry.get("seq") != number:
            return Point("chain", REFUTED,
                         f"entry {number} is numbered {entry.get('seq')}")
        if entry.get("hash") != evidence.entry_hash(entry):
            return Point("chain", REFUTED,
                         f"entry {number} ({entry.get('kind')}) does not hash to"
                         " what it says")
        if entry.get("prev") != previous:
            return Point("chain", REFUTED,
                         f"entry {number} ({entry.get('kind')}) does not name the"
                         " entry before it")
        previous = entry["hash"]
    return Point("chain", CONFIRMED, f"{len(log)} entries, each linked to the last")


def _blobs(package, log) -> Point:
    checked = set()
    for entry in log:
        blob = entry.get("blob")
        if not blob:
            continue
        pending = [blob["sha256"]]
        while pending:
            digest = pending.pop()
            if digest in checked:
                continue
            checked.add(digest)
            try:
                data = (package / evidence.BLOBS / digest).read_bytes()
                pending.extend(evidence.blob_parts(package, digest))
            except (OSError, ValueError, KeyError):
                return Point("blobs", REFUTED,
                             f"blob {digest[:12]} of entry {entry['seq']} is missing")
            if evidence.sha256(data) != digest:
                return Point("blobs", REFUTED,
                             f"blob {digest[:12]} of entry {entry['seq']}"
                             " is not the content its name says")
    return Point("blobs", CONFIRMED, f"{len(checked)} blobs match their hashes")


def _files(package, log, manifest) -> Point:
    """Every named file is in the chain, and is the content the chain recorded."""
    recorded = {}
    bundle = None
    for entry in log:
        if entry.get("kind") == "evidence.file":
            recorded[entry["fields"]["path"]] = entry["fields"]["sha256"]
        elif entry.get("kind") == "evidence.bundle":
            bundle = entry["fields"].get("sha256")
    if recorded != (manifest.get("files") or {}):
        return Point("files", REFUTED,
                     "the manifest's file list is not the one the log recorded")
    for path, digest in sorted(recorded.items()):
        try:
            data = (package / evidence.FILES / path).read_bytes()
        except OSError:
            return Point("files", REFUTED, f"{path} is missing")
        if evidence.sha256(data) != digest:
            return Point("files", REFUTED, f"{path} is not the file that was recorded")
    held = package / evidence.BUNDLE
    if bundle is not None or held.exists():
        try:
            same = evidence.sha256(held.read_bytes()) == bundle
        except OSError:
            same = False
        if not same:
            return Point("files", REFUTED,
                         f"{evidence.BUNDLE} is not the bundle that was recorded")
    return Point("files", CONFIRMED, f"{len(recorded)} files match the log")


def _manifest(log, manifest) -> Point:
    chain = manifest.get("chain") or {}
    last = log[-1] if log else {}
    if last.get("kind") != "evidence.manifest":
        return Point("manifest", REFUTED, "the log does not end in the manifest's entry")
    if last["fields"].get("sha256") != evidence.manifest_hash(manifest):
        return Point("manifest", REFUTED,
                     "the manifest is not the one the chain's last entry recorded")
    if chain.get("root") != last.get("hash") or chain.get("entries") != len(log):
        return Point("manifest", REFUTED,
                     "the manifest's root is not the chain's last entry")
    return Point("manifest", CONFIRMED, f"root {chain['root']}")


def _anchor(log, root) -> Point:
    """The root from elsewhere, held against the chain as it is on disk."""
    held = log[-1].get("hash") if log else None
    if not root:
        return Point("anchor", NOT_CHECKED,
                     "no --root given: compare the root with the pull request's")
    return _point("anchor", root == held,
                  "the root is the one given" if root == held
                  else f"the package's root is {held}, not the one given")


def _signature(package, public_key) -> Point:
    present = (package / evidence.SIGNATURE).is_file()
    if public_key is None:
        if present:
            return Point("signature", NOT_CHECKED, "signed, but no --public-key given")
        return Point("signature", NOT_CHECKED, "the package is unsigned",
                     optional=True)
    if not present:
        return Point("signature", REFUTED, "the package carries no signature")
    holds = evidence.signature_holds(package, public_key)
    return _point("signature", holds,
                  "the signature is the given key's" if holds
                  else "the signature is not the given key's over this manifest")


# --- 2. the commits are real -----------------------------------------------------


class Repository:
    """A scratch repository holding what the package's commits are read from.

    It is a bare repository of this command's own: the commits of ``--repo``
    are fetched into it, then the package's bundle, so a commit the remote no
    longer has — a branch deleted after the merge — is still there to read, and
    nothing is ever written to the repository that was given.
    """

    def __init__(self, directory):
        self.directory = Path(directory)
        self._git("init", "--bare", "--quiet", ".")
        self.checkout = Checkout(self.directory, clone_url="", username="",
                                 token="", branch="")
        self.sources = []

    def _git(self, *args, check=True):
        done = subprocess.run(
            # `safe.directory`: the repository given is read, never written,
            # and is usually another user's — a mount, a clone on the host.
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "safe.directory=*",
             *args],
            cwd=str(self.directory), capture_output=True)
        if check and done.returncode != 0:
            raise CheckoutError(done.stderr.decode("utf-8", "replace").strip())
        return done

    def fetch(self, source, name) -> str:
        """Fetch every ref of ``source``; '' or why it could not be read."""
        done = self._git("fetch", "--quiet", "--no-tags", str(source),
                         f"+refs/*:refs/verify/{name}/*", check=False)
        if done.returncode != 0:
            return done.stderr.decode("utf-8", "replace").strip() or "git fetch failed"
        self.sources.append(name)
        return ""

    def has(self, sha) -> bool:
        return self._git("cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0

    def descends(self, child, ancestor) -> bool:
        return self._git("merge-base", "--is-ancestor", ancestor, child,
                         check=False).returncode == 0

    def reachable(self, sha, name) -> bool:
        """Whether a commit is in the history of any ref of one source."""
        done = self._git("for-each-ref", "--format=%(refname)",
                         f"refs/verify/{name}/", "--contains", sha, check=False)
        return done.returncode == 0 and bool(done.stdout.strip())

    def changes(self, start, head) -> list:
        """``(status, path)`` between two commits, as the Scheduler lists them."""
        done = self._git("diff", "--no-renames", "--name-status", "-z", start, head)
        return [list(pair) for pair in Checkout._name_status(done.stdout)]


def commit_points(package, manifest, repository, *, repo=None) -> list:
    """The commits exist, are in order, and differ as the package says."""
    points = []
    problems = []
    if not any((manifest.get("commits") or {}).get(role)
               for role in ("base", "test", "implementation", "head")):
        # An execution that ended before it had a checkout names no commit.
        return []
    if repo is not None:
        problem = repository.fetch(repo, "repo")
        if problem:
            problems.append(f"--repo: {problem}")
    bundle = Path(package) / evidence.BUNDLE
    if bundle.is_file():
        problem = repository.fetch(bundle, "bundle")
        if problem:
            problems.append(f"bundle: {problem}")
    if not repository.sources:
        return [Point("commits", NOT_CHECKED,
                      "; ".join(problems) or "no --repo and no bundle in the package")]

    commits = manifest.get("commits") or {}
    named = [(role, commits.get(role)) for role in ("base", "test", "implementation",
                                                    "head") if commits.get(role)]
    missing = [f"{role} {sha[:12]}" for role, sha in named if not repository.has(sha)]
    if missing:
        return [Point("commits", REFUTED, "not in the repository: " + ", ".join(missing))]
    order = [sha for _role, sha in named]
    for earlier, later in zip(order, order[1:]):
        if not repository.descends(later, earlier):
            return [Point("commits", REFUTED,
                          f"{later[:12]} does not descend from {earlier[:12]}")]
    where = ""
    if "repo" in repository.sources and commits.get("head"):
        where = (" — the head is in the given repository"
                 if repository.reachable(commits["head"], "repo")
                 else " — the head is only in the package's bundle")
    points.append(Point("commits", CONFIRMED,
                        ", ".join(f"{role} {sha[:12]}" for role, sha in named) + where))

    for position in manifest.get("positions") or []:
        name = f"diff {position['stage']} {position['position']}"
        actual = repository.changes(position["start"], position["head"])
        recorded = [list(pair) for pair in position.get("changes") or []]
        points.append(_point(name, sorted(actual) == sorted(recorded),
                             f"{len(actual)} changed paths, as recorded"
                             if sorted(actual) == sorted(recorded) else
                             f"git says {actual}, the package says {recorded}"))
    return points


# --- 3. the gates say the same again ---------------------------------------------


def static_points(manifest, repository, package=None) -> list:
    """The gates that need the commits and no Sandbox: paths, protected, frozen.

    ``package`` is the package's directory, for the one point that reads a
    stored report beside git: the proof run's test files."""
    points = []
    config = (manifest.get("gates") or {}).get("config") or {}
    # What a protected path may be changed by is the approval's word, read
    # from the approval and never from what the execution said it was given.
    approved = ((manifest.get("spec") or {}).get("approved") or {}).get(
        "protected_paths") or ()
    for position in manifest.get("positions") or []:
        if position["stage"] not in ("test", "implementation", "crosscheck",
                                     "strengthen"):
            continue
        name = f"paths {position['stage']} {position['position']}"
        changes = [tuple(pair) for pair in
                   repository.changes(position["start"], position["head"])]
        protected = (config.get("protected") if position["stage"] == "implementation"
                     else config.get("docs_protected")) or ()
        try:
            gates.check_paths(changes, position.get("paths") or (), protected=protected,
                              permitted=approved
                              if position["stage"] == "implementation" else ())
        except gates.StageFailure as failure:
            points.append(Point(name, REFUTED, str(failure)))
            continue
        points.append(Point(name, CONFIRMED,
                            "every changed path is the Worker's own, none protected"))

    for position in manifest.get("positions") or []:
        if position["stage"] in ("crosscheck", "strengthen") and position.get("changes"):
            points.append(_appended(position, repository))
    points += _model_points(manifest, repository, package)
    points += _docs_points(manifest, repository, package)

    held = (manifest.get("tests") or {}).get("matrix") or {}
    if "changed" in held:
        points.append(_test_changes(repository, held, manifest))
    if held.get("per_case") or (manifest.get("tests") or {}).get("retired"):
        points.append(_retired(repository, held, manifest, package))
    if (manifest.get("tests") or {}).get("proof_run") and package is not None:
        points.append(_proof_files(package, repository, manifest))

    frozen = config.get("frozen") or {}
    commits = manifest.get("commits") or {}
    # A file a Mutation Worker extended after the implementation has two
    # records: the implementation commit holds the earlier one, the head the
    # one the package's configuration names.
    earlier = (((manifest.get("tests") or {}).get("strengthen") or {})
               .get("frozen_before") or {}) if commits.get("strengthen") else {}
    for role in ("implementation", "head"):
        sha = commits.get(role)
        if not sha or not frozen:
            continue
        held_there = {**frozen, **earlier} if role == "implementation" else frozen
        moved = [path for path, digest in sorted(held_there.items())
                 if repository.checkout.file_hash(path, sha) != digest]
        points.append(_point(f"frozen at {role}", not moved,
                             f"{len(frozen)} frozen files hold their hashes"
                             if not moved else "changed or missing: " + ", ".join(moved)))
    if manifest.get("decisions"):
        points.append(_decisions(manifest, repository))
    tests = manifest.get("tests") or {}
    if tests.get("protected") is not None:
        points.append(_protected(manifest, repository, config, approved))
    if tests.get("interface"):
        points.append(_interface(repository, tests["interface"], manifest))
    return points


#: The Model Worker's Stage type, as the Scheduler records its position.
MODEL_KIND = "architecture"


def _model_points(manifest, repository, package=None) -> list:
    """The Model Worker changed the model's file and nothing else, and only
    added to it.

    Made again from git: its position's diff holds the model's file and nothing
    else, rewritten and never removed, and that file is the one the gates
    recorded as protected for every other Worker; the files the Task added
    before it, read from git, are each covered by the model it left; the commit
    it reached the branch in descends from the implementation commit, and the
    head from it. Read from the package: the two normalised graphs — the parse
    of the model before and after, which needs the sealed parser this command
    does not run — each bound to the text git holds by its sha256. Compared
    again: every element, path glob and declared relationship of the first is
    in the second unchanged, an Implied Relationship of the first not held.
    Planned against built is computed again from the
    statement in the Specification the package stores and the same two graphs
    — the model before, and after where the Worker updated it.
    """
    held = manifest.get("model")
    positions = [position for position in manifest.get("positions") or []
                 if position["stage"] == MODEL_KIND]
    if not held:
        return [Point("model", REFUTED, "a Model Worker's position, and no record of"
                                        " what it was given")] if positions else []
    path = held.get("path") or ""
    protected = ((manifest.get("gates") or {}).get("config") or {}).get("protected") or ()
    points = []
    for position in positions:
        name = f"paths {position['stage']} {position['position']}"
        changes = [tuple(pair) for pair in
                   repository.changes(position["start"], position["head"])]
        try:
            gates.check_named(changes, [path])
        except gates.StageFailure as failure:
            points.append(Point(name, REFUTED, str(failure)))
            continue
        removed = [f"{status} {changed}" for status, changed in changes
                   if status != "M"]
        own = path in protected and list(position.get("paths") or ()) == [path]
        points.append(_point(name, own and not removed,
                             f"{len(changes)} changed paths, the model's file"
                             if own and not removed else
                             "removed: " + ", ".join(removed) if removed else
                             f"{path} is not the model the gates protect"))
    commits = manifest.get("commits") or {}
    if "planned" in held:
        points.append(_planned(held, manifest, package))
    if not held.get("updated"):
        changed = [position for position in positions
                   if repository.changes(position["start"], position["head"])]
        points.append(_point("model", not changed and not commits.get("model"),
                             f"the model was not updated: {held.get('problem') or '—'}"
                             if not changed and not commits.get("model") else
                             "the package says the model was not updated, and a"
                             " commit of the Model Worker changed it"))
        return points
    points.append(_model_added(held, positions, commits, repository))
    implementation, model, head = (commits.get("implementation"), commits.get("model"),
                                   commits.get("head"))
    ordered = bool(implementation and model) and repository.has(model) \
        and repository.descends(model, implementation) \
        and (not head or repository.descends(head, model))
    points.append(_point("model commit", ordered,
                         f"{str(model)[:12]} follows the implementation commit"
                         if ordered else
                         f"{str(model)[:12]} does not stand between the implementation"
                         f" commit and the head"))
    return points


#: The three lists of planned against built, as a refusal names them.
PLANNED_WORDS = {"planned_and_built": "planned and built",
                 "built_not_planned": "built but not planned",
                 "planned_not_built": "planned but not built"}


def _planned(held, manifest, package=None) -> Point:
    """Planned against built, made again with no model: the statement of the
    Specification the package stores — none without one — against the model
    before and after the Model Worker, the two graphs the ``model`` point binds
    to git's texts by their sha256 (the model before alone where it was not
    updated)."""
    body = None
    if package is not None:
        try:
            body = _spec(package, manifest).get("body")
        except (OSError, ValueError):
            return Point("planned against built", REFUTED,
                         "the Specification the package stores cannot be read, so"
                         " what the Task planned cannot be read either")
    base = architecture.Graph.from_json((held.get("base") or {}).get("graph"))
    head = (architecture.Graph.from_json((held.get("head") or {}).get("graph"))
            if held.get("updated") else base)
    again = architecture.planned_against_built(stages.intended_of(body), base, head)
    stored = held.get("planned") or {}
    differ = [PLANNED_WORDS[name] for name in architecture.PLANNED_LISTS
              if stored.get(name) != again[name]]
    if differ:
        return Point("planned against built", REFUTED,
                     "the lists the package holds are not the ones the"
                     " Specification's statement and the two graphs give: "
                     + ", ".join(differ) + " differ")
    counts = ", ".join(f"{PLANNED_WORDS[name]} "
                       f"{sum(len(items) for items in again[name].values())}"
                       for name in architecture.PLANNED_LISTS)
    return Point("planned against built", CONFIRMED,
                 f"made again from the Specification and the two graphs: {counts}")


def _text_sha256(data: bytes):
    """The sha256 the Scheduler records of a model's text: of the file read as
    UTF-8 text, line endings as Python reads them; ``None`` when it is not
    UTF-8."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _model_added(held, positions, commits, repository) -> Point:
    """The ``model`` point of an updated model: its texts, its graphs, what it
    covers."""
    path = held["path"]
    position = next((position for position in positions
                     if position["head"] == commits.get("model")), None)
    if position is None:
        return Point("model", REFUTED, "no Model Worker position reached the commit"
                                       " the package names")
    for side, commit in (("base", position["start"]), ("head", position["head"])):
        shown = repository._git("show", f"{commit}:{path}", check=False)
        digest = _text_sha256(shown.stdout) if shown.returncode == 0 else None
        if digest != ((held.get(side) or {}).get("sha256")):
            return Point("model", REFUTED, f"the {side} graph's sha256 is not the one of"
                                           f" {path} at {str(commit)[:12]}")
    base = architecture.Graph.from_json((held.get("base") or {}).get("graph"))
    head = architecture.Graph.from_json((held.get("head") or {}).get("graph"))
    lost = architecture.missing(base, head)
    if lost:
        return Point("model", REFUTED, "the change does not only add: " + "; ".join(lost))
    added = sorted(changed for status, changed in
                   repository.changes(commits.get("base"), position["start"])
                   if status == "A" and changed != path) if commits.get("base") else []
    still = architecture.uncovered(head, added)
    if still:
        return Point("model", REFUTED, "no element covers " + ", ".join(still))
    return Point("model", CONFIRMED, f"only added; {len(added)} added files, each"
                                     f" covered — on the two graphs the package holds,"
                                     f" bound to git's texts by their sha256")


#: The docs Worker's Stage type, as the Scheduler records its position.
DOCS_REFRESH = "docs-refresh"


def _docs_points(manifest, repository, package=None) -> list:
    """The docs Worker changed its unit files and nothing else, after the
    implementation.

    What it was admitted is read again, not taken from the execution's word:
    each unit it was given is either one the approved Specification names as
    new, absent where the Worker started, or a unit of the commit it started
    from whose covered files the Task changed and whose stamp no longer matches
    them there. Its position's diff, read from git, holds only those files,
    each rewritten or written and none removed. The commit its units reached
    the branch in descends from the implementation commit, which stays the one
    the green run was made on, and the head descends from it.
    """
    points = []
    commits = manifest.get("commits") or {}
    for position in manifest.get("positions") or []:
        if position["stage"] != DOCS_REFRESH:
            continue
        name = f"paths {position['stage']} {position['position']}"
        given = list(position.get("paths") or ())
        unearned = _unearned(manifest, repository, package, position, given)
        if unearned:
            points.append(Point(name, REFUTED, "given, though neither stale nor named"
                                               " new: " + ", ".join(unearned)))
            continue
        changes = [tuple(pair) for pair in
                   repository.changes(position["start"], position["head"])]
        removed = [f"{status} {path}" for status, path in changes
                   if status not in ("A", "M")]
        try:
            gates.check_named(changes, given)
        except gates.StageFailure as failure:
            points.append(Point(name, REFUTED, str(failure)))
            continue
        points.append(_point(name, not removed,
                             f"{len(changes)} changed paths, each a unit it was given"
                             if not removed else "removed: " + ", ".join(removed)))
    if commits.get("docs"):
        implementation, docs, head = (commits.get("implementation"), commits["docs"],
                                      commits.get("head"))
        ordered = bool(implementation) and repository.has(docs) \
            and repository.descends(docs, implementation) \
            and (not head or repository.descends(head, docs))
        points.append(_point("docs commit", ordered,
                             f"{docs[:12]} follows the implementation commit"
                             if ordered else
                             f"{docs[:12]} does not stand between the implementation"
                             f" commit and the head"))
    return points


def _unearned(manifest, repository, package, position, given) -> list:
    """The paths the docs Worker was given that nothing entitled it to."""
    named = set()
    if package is not None:
        try:
            body = _spec(package, manifest).get("body")
        except (OSError, ValueError):
            body = None
        named = {unit["path"] for unit in stages.new_units_of(body)}
    base = (manifest.get("commits") or {}).get("base")
    changed = repository.changes(base, position["start"]) if base else []
    unearned = []
    with tempfile.TemporaryDirectory(prefix="tsq-verify-docs-") as tree:
        repository.checkout.export_tree(tree, position["start"])
        for path in given:
            target = Path(tree) / path
            if path in named and not target.exists():
                continue
            try:
                unit = pdocs.load_unit(target.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError):
                unit = None
            if unit is not None and any(
                    gates.matches(changed_path, cover)
                    for _status, changed_path in changed for cover in unit.covers) \
                    and pdocs.stamp(tree, unit.covers) != unit.stamp:
                continue
            unearned.append(path)
    return unearned


def _decisions(manifest, repository) -> Point:
    """The Decision Record the Workers were given is the one the base commit holds.

    The package says where the record is and what it hashed to when the
    Scheduler read it. The repository is asked for the same file at the base
    commit: a record that hashed differently, or one the package calls absent
    and the commit holds, is a briefing that carried something else.
    """
    held = manifest["decisions"]
    base = (manifest.get("commits") or {}).get("base")
    name = "decision record"
    if not base:
        return Point(name, NOT_CHECKED, "the package names no base commit")
    found = repository.checkout.file_hash(held["path"], base)
    if held.get("status") == "absent":
        return _point(name, found is None,
                      f"{held['path']} is not in the base commit, as recorded"
                      if found is None else
                      f"the package says {held['path']} was absent, and the base"
                      f" commit holds it")
    if held.get("status") != "valid":
        return Point(name, NOT_CHECKED,
                     f"{held['path']} was recorded as {held.get('status')}")
    return _point(name, found == held.get("sha256"),
                  f"{held['path']} at the base commit is the record the Workers"
                  f" were given" if found == held.get("sha256") else
                  f"{held['path']} at the base commit is not the record the"
                  f" package holds")


def _text_at(repository, commit, path):
    proc = repository.checkout._run("cat-file", "blob", f"{commit}:{path}", check=False)
    return proc.stdout.decode("utf-8", "replace") if proc.returncode == 0 else None


def _protected(manifest, repository, config, approved) -> Point:
    """Every protected file the Task changed is one its approval names."""
    commits = manifest.get("commits") or {}
    head = commits.get("implementation") or commits.get("head")
    if not (commits.get("base") and head):
        return Point("protected", NOT_CHECKED, "the package names no commits to compare")
    changed = sorted(path for _status, path in
                     repository.changes(commits["base"], head)
                     if any(gates.matches(path, pattern)
                            for pattern in config.get("protected") or ()))
    unnamed = [path for path in changed
               if not any(gates.matches(path, entry) for entry in approved)]
    if unnamed:
        return Point("protected", REFUTED,
                     "changed, and no approval names it: " + ", ".join(unnamed))
    recorded = sorted((manifest["tests"]["protected"] or {}).get("changed") or [])
    if recorded != changed:
        return Point("protected", REFUTED,
                     f"the package lists {recorded}, git shows {changed}")
    return Point("protected", CONFIRMED,
                 f"{len(changed)} protected files changed, each named by the approval"
                 f" ({', '.join(approved) or 'none'})")


def _test_changes(repository, held, manifest) -> Point:
    """Which existing tests the Task changed, read again from git: between the
    base and the test commit, and — changed after their red run — between the
    test and the implementation commit (``matrix.test_changes``)."""
    commits = manifest.get("commits") or {}
    base, test, implementation = (commits.get("base"), commits.get("test"),
                                  commits.get("implementation"))
    if not all(sha and repository.has(sha) for sha in (base, test, implementation)):
        return Point("test changes", NOT_CHECKED, "the commits it compared are not here")

    first = matrix.test_changes(*_python_texts(repository, base, test))
    changed = first["changed"]
    # Tests appended against surviving mutants come after the implementation
    # commit: what changed after the red run is then read up to their commit.
    last = commits.get("strengthen") if held.get("strengthen") else None
    if last and not repository.has(last):
        return Point("test changes", NOT_CHECKED, "the commits it compared are not here")
    altered = matrix.test_changes(
        *_python_texts(repository, test, last or implementation))["changed"]
    if changed != list(held.get("changed") or []) \
            or altered != list(held.get("altered") or []):
        return Point("test changes", REFUTED,
                     f"read again from git, {len(changed)} tests were changed and"
                     f" {len(altered)} after their red run; the package says"
                     f" {len(held.get('changed') or [])} and"
                     f" {len(held.get('altered') or [])}")
    # A package read case by case also says which cases of a changed
    # parametrized test were left as they were: read again, like the rest.
    if held.get("per_case") and first["cases"] != (held.get("cases") or {}):
        return Point("test changes", REFUTED,
                     "read again from git, the cases of changed parametrized tests"
                     " are not the ones the package names")
    return Point("test changes", CONFIRMED,
                 f"{len(changed)} existing tests changed in the test Stage,"
                 f" {len(altered)} after it — as the package says")


def _python_texts(repository, start, head) -> tuple:
    """The Python files changed between two commits, as text on each."""
    files = sorted(path for _status, path in repository.changes(start, head)
                   if path.endswith(".py"))
    return ({path: _text_at(repository, start, path) for path in files},
            {path: _text_at(repository, head, path) for path in files})


def _renews_unread(manifest, package) -> bool:
    """Whether this is the merge queue's package of a Task that was built
    while the matrix read nothing: it renews another package, its stored
    Specification is not of type `change`, and it lists no retired test and
    holds no proof run — and the package it renews says the same. That one is
    read where the merge queue puts it, beside this one, and only when it is
    whole under the root this package names; one that cannot be read so
    proves nothing. The package it renews said nothing of retired tests, and
    this one says the same, whatever the matrix it now holds calls retired:
    the Task is held at a replay to no proof it was not held to when it was
    built."""
    tests = manifest.get("tests") or {}
    renews = manifest.get("previous") or {}
    if not renews or tests.get("retired") or tests.get("proof_run") or package is None:
        return False
    name = renews.get("package")
    if not isinstance(name, str) or not name or Path(name).name != name \
            or name in (".", ".."):
        return False
    try:
        if _spec(package, manifest).get("type") == "change":
            return False
        earlier = Path(package).parent / name
        whole = {point.name: point.verdict
                 for point in chain_points(earlier, root=renews.get("root"))}
        if any(whole.get(point) != CONFIRMED
               for point in ("chain", "blobs", "files", "manifest", "anchor")):
            return False
        before = evidence.read_manifest(earlier)
        said = before.get("tests") or {}
        return (not ((said.get("retired") or {}).get("tests") or said.get("proof_run"))
                and _spec(earlier, before).get("type") != "change")
    except (OSError, ValueError, AttributeError, evidence.EvidenceError):
        return False


def _retired(repository, held, manifest, package=None) -> Point:
    """The tests the Task retired, with the text each had on the base commit:
    the cases the matrix's rows name, and the texts read again from git."""
    name = "retired tests"
    stated = (manifest.get("tests") or {}).get("retired")
    rows = held.get("rows") if held.get("per_case") else None
    if rows is not None:
        # The rows are the stored reports' (the point "matrix"); what they
        # call retired is what the package must list, no more and no less —
        # but for the merge queue's package of a Task built while nothing was
        # read, which lists none as the package it renews listed none.
        listed = [{"test": entry.get("test"), "how": entry.get("how")}
                  for entry in (stated or {}).get("tests") or ()]
        named = matrix.retired(rows)
        if named != listed and _renews_unread(manifest, package):
            return Point(name, CONFIRMED,
                         f"{len(named)} test{'' if len(named) == 1 else 's'} the matrix"
                         f" calls retired {'is' if len(named) == 1 else 'are'} not"
                         f" listed: the package this one renews recorded none, and a"
                         f" Task that is not of type `change` is held at a replay to"
                         f" no proof it was not held to when it was built")
        if named != listed:
            return Point(name, REFUTED,
                         "the retired tests the package lists are not the ones its"
                         " matrix names")
    if not stated:
        return Point(name, CONFIRMED, "the Task retired no existing test")
    commits = manifest.get("commits") or {}
    base, test = commits.get("base"), commits.get("test")
    if (stated.get("base"), stated.get("commit")) != (base, test):
        return Point(name, REFUTED,
                     "the retired tests were not read between the Task's base commit"
                     " and its test commit")
    if not all(sha and repository.has(sha) for sha in (base, test)):
        return Point(name, NOT_CHECKED, "the commits it compared are not here")
    tests = stated.get("tests") or []
    if any(entry.get("definition") != matrix.definition(entry.get("test") or "")
           for entry in tests):
        return Point(name, REFUTED, "a retired test is listed under a definition"
                                    " that is not its own")
    before, after = _python_texts(repository, base, test)
    why = matrix.test_changes(before, after)["why"]
    texts = matrix.definition_texts(before, after,
                                    {entry["definition"] for entry in tests})
    found = {key: {**text, **({"why": why[key]} if key in why else {})}
             for key, text in sorted(texts.items())}
    if found != (stated.get("definitions") or {}):
        return Point(name, REFUTED,
                     "read again from git, the text of the retired tests is not the"
                     " one the package holds")
    return Point(name, CONFIRMED,
                 f"{len(tests)} existing test{'' if len(tests) == 1 else 's'} retired,"
                 f" each with the text it had on the base commit — as git has it")


def _proof_files(package, repository, manifest) -> Point:
    """The base commit's files the proof run put over the green commit, read
    again from git: the files the stored base report names its tests by, and
    the files the test Stage changed that the base commit holds."""
    name = f"{matrix.PROOF_GATE} files"
    tests = manifest.get("tests") or {}
    held, retired = tests["proof_run"], tests.get("retired") or {}
    base, test = held.get("base"), retired.get("commit")
    if not all(sha and repository.has(sha) for sha in (base, test)):
        return Point(name, NOT_CHECKED, "the commits it compared are not here")
    if base != (manifest.get("commits") or {}).get("base"):
        return Point(name, REFUTED, "the proof run's test files are not the Task's"
                                    " base commit's")
    try:
        ran = _stored(package, held.get("base_report"))
    except (OSError, ValueError) as error:
        return Point(name, REFUTED, f"the stored base report cannot be read: {error}")
    paths = {path for _mode, _sha, path in repository.checkout._tree(base)}
    found = matrix.proof_files(ran, paths, [path for _status, path
                                             in repository.changes(base, test)])
    if found != list(held.get("files") or []):
        return Point(name, REFUTED,
                     f"read again from git, the base commit's test files are"
                     f" {found}, and the package says {held.get('files')}")
    return Point(name, CONFIRMED,
                 f"{len(found)} test file{'' if len(found) == 1 else 's'} of the base"
                 f" commit {base[:12]} put over the implementation — as git has them")


def _interface(repository, held, manifest) -> Point:
    """The public interface of the changed files, read again from git."""
    if held.get("command"):
        return Point("interface", NOT_CHECKED,
                     "the project's own interface listing is not run again")
    base, head = held.get("base"), held.get("head")
    if not (base and head and repository.has(base) and repository.has(head)):
        return Point("interface", NOT_CHECKED, "the commits it compared are not here")
    files = sorted(path for _status, path in repository.changes(base, head)
                   if path.endswith(".py"))
    found = interface.compare({path: _text_at(repository, base, path) for path in files},
                              {path: _text_at(repository, head, path) for path in files})
    for key in ("removed", "changed", "added", "unread"):
        if found[key] != (held.get(key) or []):
            return Point("interface", REFUTED,
                         f"read again from git, `{key}` is {found[key]}"
                         f" and the package says {held.get(key)}")
    problems = interface.problems(found)
    if problems and held.get("mode") == "required" and manifest.get("outcome") == "green":
        return Point("interface", REFUTED, f"recorded as green, but: {problems[0]}")
    return Point("interface", CONFIRMED,
                 f"{len(files)} changed files read at {base[:12]} and {head[:12]}:"
                 + (f" {len(problems)} problems, advisory" if problems
                    else " nothing a caller sees moved"))


def _cases(package, run) -> dict | None:
    """The per-test outcomes of a recorded JUnit report, or None without one."""
    if not run or not run.get("file"):
        return None
    try:
        raw = (Path(package) / evidence.FILES / run["file"]).read_bytes()
        return junit.cases(raw)
    except (OSError, ValueError):
        return None


def _image_present(image) -> bool:
    return subprocess.run(["docker", "image", "inspect", image],
                          capture_output=True).returncode == 0


def _rerun(repository, sha, config, image):
    """The Acceptance Command on a clean export of one commit, as the gate runs it."""
    limits = Limits(**config["limits"]) if config.get("limits") else None
    with tempfile.TemporaryDirectory(prefix="tsq-verify-") as tree:
        repository.checkout.export_tree(tree, sha)
        return gates.run_acceptance(tree, config["acceptance"], image=image,
                                    labels=dict(LABELS),
                                    timeout=config.get("acceptance_timeout")
                                    or gates.ACCEPTANCE_TIMEOUT, limits=limits)


def _same_again(package, repository, name, recorded, sha, config, image,
                paths, absent=False, over=None) -> Point:
    """A run the matrix was built from, made again: every test ends the same.

    ``paths`` makes it the stubbed run — the same command under the import
    hook, for the same implementation paths. ``absent`` makes it the base run
    of a package sealed since the base run stands in, empty, for a test file
    the Acceptance Command names and the base commit does not hold. ``over``
    makes it the proof run: these files of the base commit, ``{path: bytes}``,
    are put over the export before the command runs.
    """
    limits = Limits(**config["limits"]) if config.get("limits") else None
    command = config["acceptance"]
    try:
        with tempfile.TemporaryDirectory(prefix="tsq-verify-") as tree:
            repository.checkout.export_tree(tree, sha)
            if over:
                gates.put_over(tree, over)
            if paths:
                redstub.write(tree)
                command = redstub.command(command, paths)
            if absent:
                gates.stand_in_absent(tree, command)
            run = gates.run_acceptance(tree, command, image=image, labels=dict(LABELS),
                                       timeout=config.get("acceptance_timeout")
                                       or gates.ACCEPTANCE_TIMEOUT, limits=limits)
    except Exception as error:  # noqa: BLE001 — a point, never a crash
        return Point(f"{name} run", NOT_CHECKED, f"{type(error).__name__}: {error}")
    again = junit.cases(run.report) if run.report else {}
    before = _cases(package, recorded) or {}
    if again != before:
        differs = sorted(test for test in set(again) | set(before)
                         if again.get(test) != before.get(test))
        return Point(f"{name} run", REFUTED,
                     f"run again on {sha[:12]}, these tests end differently than"
                     f" recorded: {', '.join(differs[:10])}")
    return Point(f"{name} run", CONFIRMED,
                 f"run again on {sha[:12]}: {len(again)} tests end as recorded")


def _appended(position, repository) -> Point:
    """A cross-check, or a Mutation Worker, only appended: every file it
    changed existed before it, and holds at its commit everything it held
    before, first."""
    name = f"append {position['stage']} {position['position']}"
    moved = []
    for status, path in (tuple(pair) for pair in
                         repository.changes(position["start"], position["head"])):
        before = _blob(repository, position["start"], path)
        after = _blob(repository, position["head"], path)
        if status != "M" or before is None or after is None \
                or not after.startswith(before) or after == before:
            moved.append(path)
    return _point(name, not moved,
                  "every changed file holds what it held before, and more after it"
                  if not moved else "not an append: " + ", ".join(moved))


def _blob(repository, commit: str, path: str):
    proc = repository.checkout._run("cat-file", "blob", f"{commit}:{path}",
                                    check=False)
    return proc.stdout if proc.returncode == 0 else None


def rerun_points(package, manifest, repository, *, rerun=True) -> list:
    """Red on the test commit and green on the implementation commit, run again."""
    tests = manifest.get("tests") or {}
    config = (manifest.get("gates") or {}).get("config") or {}
    commits = manifest.get("commits") or {}
    wanted = [(name, commits.get(role)) for name, role in
              (("red", "test"), ("green", "implementation"))
              if tests.get(name) and commits.get(role)]
    if not wanted:
        return []
    image = ((manifest.get("environment") or {}).get("image") or {}).get("id")
    why = ""
    if not rerun:
        why = "--no-rerun"
    elif not image:
        why = "the package names no image id"
    elif not _image_present(image):
        why = f"this Docker daemon does not hold the image {image}"
    if why:
        return [Point(f"{name} run", NOT_CHECKED, why) for name, _sha in wanted]

    points = []
    held = tests.get("matrix") or {}
    extra = [("base", held.get("base"), commits.get("base"), None, config,
              "absent_on_base" in held),
             ("stubbed", held.get("stubbed"), commits.get("test"),
              held.get("stub_paths"), config, False),
             # The cross-check's tests, red on the commit they were appended in.
             ("cross", held.get("cross"), commits.get("crosscheck"), None, config,
              False)]
    suite = tests.get("suite") or {}
    if suite.get("acceptance") and not held.get("base"):
        # The suite a refactor or a protected Task was held to, on the base
        # commit: the Acceptance Command's own run there.
        extra.append(("base", suite.get("base_report"), commits.get("base"), None,
                      config, "absent_on_base" in suite))
    elif suite and not suite.get("acceptance"):
        own = {**config, "acceptance": suite.get("command")}
        extra += [("suite base", suite.get("base_report"), commits.get("base"),
                   None, own, False),
                  ("suite", suite.get("after_report"), commits.get("implementation"),
                   None, own, False)]
    extra += _regression_runs(tests.get("regression"), config)
    for name, recorded, sha, paths, how, absent in extra:
        if recorded and sha:
            points.append(_same_again(package, repository, name, recorded, sha,
                                      how, image, paths, absent))
    points += _proof_again(package, manifest, repository, config, image)
    points += _strengthen_again(package, manifest, repository, config, image)
    red_tests = red_skipped = 0
    for name, sha in wanted:
        recorded = tests[name]
        try:
            run = _rerun(repository, sha, config, image)
        except Exception as error:  # noqa: BLE001 — a point, never a crash
            points.append(Point(f"{name} run", NOT_CHECKED,
                                f"{type(error).__name__}: {error}"))
            continue
        try:
            if name == "red":
                gates.verdict_red(run)
                red_tests, red_skipped = run.junit.tests, run.junit.skipped
            else:
                gates.verdict_green(run, red_tests, red_skipped=red_skipped,
                                    max_new_skips=config.get("max_new_skips"))
        except gates.StageFailure as failure:
            points.append(Point(f"{name} run", REFUTED,
                                f"run again on {sha[:12]}: {failure}"))
            continue
        again = junit.cases(run.report) if run.report else {}
        before = _cases(package, recorded)
        if before is None:
            points.append(Point(f"{name} run", REFUTED,
                                "the recorded JUnit report cannot be read"))
        elif again != before:
            differs = sorted(test for test in set(again) | set(before)
                             if again.get(test) != before.get(test))
            points.append(Point(f"{name} run", REFUTED,
                                f"run again on {sha[:12]}, these tests end differently"
                                f" than recorded: {', '.join(differs[:10])}"))
        else:
            points.append(Point(f"{name} run", CONFIRMED,
                                f"run again on {sha[:12]} in {image[:19]}:"
                                f" {len(again)} tests end as recorded"))
    return points


def _proof_again(package, manifest, repository, config, image) -> list:
    """The proof run, and its stubbed run where one was made, made again: the
    implementation commit exported, the files of the base commit the package
    names read from git and put over it, the Acceptance Command run, and every
    test ending as the stored report says. Only for the run on the
    implementation commit: a refused attempt's commit never reached the
    branch."""
    tests = manifest.get("tests") or {}
    held = tests.get("proof_run") or {}
    commit, base = held.get("commit"), held.get("base")
    if not commit or commit != (manifest.get("commits") or {}).get("implementation") \
            or not repository.has(commit) or not (base and repository.has(base)):
        return []
    over = {path: _blob(repository, base, path) for path in held.get("files") or ()}
    return [_same_again(package, repository, name, recorded, commit, config, image,
                        paths, over=over)
            for name, recorded, paths in (
                ("proof", held.get("report"), None),
                ("stubbed proof", held.get("stubbed"), held.get("stub_paths")))
            # The plain run is made again whether or not the package stores
            # its report: a run that wrote none is compared with no test.
            if recorded or name == "proof"]


def _implementation_lines(manifest, repository) -> dict:
    """The lines the implementation Stage changed, per file, read from git as
    the Scheduler reads them: from the commit its first Worker started on to
    the implementation commit, in the files its Workers' paths name."""
    positions = [position for position in manifest.get("positions") or []
                 if position["stage"] == "implementation"]
    head = (manifest.get("commits") or {}).get("implementation")
    if not positions or not head:
        return {}
    diff = repository.checkout._run("diff", "-U0", "--no-renames",
                                    positions[0]["start"], head, check=False).stdout
    allowed = [path for position in positions for path in position.get("paths") or ()]
    return {path: lines for path, lines in proofs.changed_lines(diff).items()
            if any(gates.matches(path, pattern) for pattern in allowed)}


def _strengthen_again(package, manifest, repository, config, image) -> list:
    """The runs the appended tests are proven by, made again: the Acceptance
    Command on the commit they were appended in, and against every mutant the
    package says they kill — generated again from that commit, put over its
    export, and every test ending as the stored report says."""
    found = (manifest.get("tests") or {}).get("strengthen") or {}
    sha = (manifest.get("commits") or {}).get("strengthen")
    if not found.get("added"):
        return []
    if not sha or not repository.has(sha):
        return [Point("strengthen run", NOT_CHECKED,
                      "the commit the tests were appended in is not here")]
    points = [_same_again(package, repository, "strengthen", found.get("report"), sha,
                          config, image, None)]
    files = {entry.get("file") for entry in found.get("killed") or ()}
    try:
        with tempfile.TemporaryDirectory(prefix="tsq-verify-") as tree:
            repository.checkout.export_tree(tree, sha)
            candidates = proofs.candidates(tree, _implementation_lines(manifest, repository))
            # Each file the killed mutants change, only rewritten from its
            # syntax tree, as the control run had it.
            rewritten = {name: proofs.rewritten(
                (Path(tree) / name).read_text(encoding="utf-8"))
                for name in sorted(files) if name and (Path(tree) / name).is_file()}
    except Exception as error:  # noqa: BLE001 — a point, never a crash
        return points + [Point("mutant runs", NOT_CHECKED,
                               f"{type(error).__name__}: {error}")]
    for number, entry in enumerate(found.get("controls") or (), start=1):
        name = entry.get("file")
        if name not in files or not entry.get("report"):
            continue
        if rewritten.get(name) is None:
            points.append(Point(f"control {number} run", REFUTED,
                                f"{name} cannot be rewritten from its syntax tree at"
                                f" {sha[:12]}"))
            continue
        points.append(_same_again(
            package, repository, f"control {number}", entry.get("report"), sha, config,
            image, None, over={name: rewritten[name].encode("utf-8")}))
    for entry in found.get("killed") or ():
        name = f"mutant {entry.get('number')}"
        mutant = proofs.find_mutant(candidates, entry)
        if mutant is None:
            points.append(Point(f"{name} run", REFUTED,
                                f"{entry.get('file')}:{entry.get('line')}"
                                f" {entry.get('mutation')} is no mutant of the lines the"
                                f" implementation changed"))
            continue
        points.append(_same_again(
            package, repository, name, entry.get("report"), sha, config, image, None,
            over={mutant["file"]: mutant["source"].encode("utf-8")}))
    return points


def _strengthened(package, manifest) -> Point:
    """The tests a Mutation Worker appended, read again from the stored
    reports by the rules its gate read them by: each passes on the
    implementation with everything that was green still green, each fails in
    a stored run against a surviving mutant, and the numbers — the mutants now
    killed, the ones left, the score after — are the ones those runs give."""
    tests = manifest.get("tests") or {}
    found = tests["strengthen"]
    killed = sorted(found.get("killed") or (), key=lambda entry: entry.get("number") or 0)
    left = list(found.get("left") or ())
    try:
        before = _stored(package, tests.get("green"))
        now = _stored(package, found.get("report"))
        for entry in killed:
            if not (entry.get("report") or {}).get("file"):
                return Point("strengthen", REFUTED,
                             f"the package holds no run against"
                             f" {entry.get('file')}:{entry.get('line')}"
                             f" {entry.get('mutation')}, which it says is killed")
        runs = [_stored(package, entry["report"]) for entry in killed]
        controls = {entry.get("file"): (_stored(package, entry["report"])
                                        if entry.get("report") else None)
                    for entry in found.get("controls") or ()}
    except (OSError, ValueError, KeyError) as error:
        return Point("strengthen", REFUTED, f"a stored report cannot be read: {error}")
    pattern = found.get("assertion") or matrix.ASSERTION
    added = matrix.appended(before, now)
    if sorted(added) != list(found.get("added") or ()):
        return Point("strengthen", REFUTED,
                     "the appended tests are not the ones the stored runs show")
    problems = matrix.appended_problems(before, now, added)
    if problems:
        return Point("strengthen", REFUTED, f"recorded as appended, but: {problems[0]}")
    # A test counts against a mutant only where it passed the control run of
    # the mutant's file.
    allowed = matrix.counted(added, [entry.get("file") for entry in killed], controls)
    red = matrix.mutant_red(added, runs, pattern=pattern, counted=allowed)
    unnoticed = sorted(name for name in added if name not in red)
    if unnoticed:
        return Point("strengthen", REFUTED,
                     f"{unnoticed[0]} fails against no surviving mutant: the package"
                     f" holds no run in which it does, after passing the control run"
                     f" of the mutant's file")
    said = [list(entry.get("tests") or ()) for entry in killed]
    read = [matrix.noticing(run, added, pattern=pattern, counted=tests)
            for run, tests in zip(runs, allowed)]
    measured = tests.get("mutation")
    numbers = (said == read and all(read)
               and found.get("after") == proofs.score_after(found.get("before") or {},
                                                            len(killed)))
    if numbers and measured:
        # The measurement the Worker started from is in this package: the
        # score before is its score, and the mutants are its survivors.
        named = [[entry.get(key) for key in proofs.SURVIVOR_KEYS]
                 for entry in sorted(killed + left,
                                     key=lambda entry: entry.get("number") or 0)]
        numbers = (found.get("before") == proofs.score_of(measured)
                   and named == [[survivor.get(key) for key in proofs.SURVIVOR_KEYS]
                                 for survivor in measured.get("survivors") or ()])
    if not numbers:
        return Point("strengthen", REFUTED,
                     "the numbers are not the ones the stored runs give")
    if not measured and not manifest.get("previous"):
        # Only a package the merge queue renewed may name survivors without
        # the measurement that found them: its measurement is in the package
        # it renews.
        return Point("strengthen", REFUTED,
                     "the package holds no mutation measurement for the survivors and"
                     " the score before to come from")
    if not measured:
        renewed = _renewed_survivors(package, manifest, found, killed + left)
        if renewed is not None:
            return renewed
    return Point("strengthen", CONFIRMED,
                 f"{len(added)} appended tests, each passes on the implementation and"
                 f" fails against a surviving mutant; {len(killed)} mutants now"
                 f" killed, {len(left)} left"
                 + ("" if measured else "; the score before and the survivors are the"
                                       " ones of the package this one renews"))


def _renewed_survivors(package, manifest, found, survivors):
    """For a package the merge queue renewed: the score before and the
    survivors are the ones of the package it renews — the one beside it, by
    the name and the root its ``previous`` gives. ``None`` when they are; else
    the point that says why not."""
    previous = manifest.get("previous") or {}
    directory = Path(package).parent / str(previous.get("package") or "")
    if not previous.get("package") or not directory.is_dir():
        return Point("strengthen", NOT_CHECKED,
                     "the package this one renews is not beside it, so the score"
                     " before and the survivors cannot be held to it")
    whole = chain_points(directory, root=previous.get("root"))
    broken = [point.name for point in whole if point.verdict == REFUTED
              and point.name in ("chain", "blobs", "files", "manifest", "anchor")]
    if broken:
        return Point("strengthen", REFUTED,
                     f"the package this one renews is not the one its root names"
                     f" ({', '.join(broken)})")
    try:
        earlier = ((evidence.read_manifest(directory).get("tests") or {})
                   .get("strengthen") or {})
    except evidence.EvidenceError as error:
        return Point("strengthen", NOT_CHECKED, f"the package it renews: {error}")

    def named(entries):
        return [[entry.get(key) for key in ("file", "mutation", "original", "changed")]
                for entry in sorted(entries, key=lambda entry: entry.get("number") or 0)]
    if (found.get("before") != earlier.get("before")
            or named(survivors) != named([*(earlier.get("killed") or ()),
                                          *(earlier.get("left") or ())])):
        return Point("strengthen", REFUTED,
                     "the score before and the survivors are not the ones of the"
                     " package this one renews")
    return None


def record_points(package, manifest) -> list:
    """What the manifest says about its own record, held against the record."""
    points = []
    log = evidence.entries(package)
    said = [[entry["attempt"], entry["fields"].get("gate"), entry["fields"].get("passed")]
            for entry in log if entry.get("kind") == "scheduler.gate"]
    listed = [[gate.get("attempt"), gate.get("gate"), gate.get("passed")]
              for gate in (manifest.get("gates") or {}).get("verdicts") or []]
    points.append(_point("verdicts", said == listed,
                         f"{len(said)} gate verdicts, as the log recorded them"
                         if said == listed else
                         "the manifest's verdicts are not the ones in the log"))
    spec = manifest.get("spec") or {}
    if spec.get("file"):
        try:
            stored = json.loads((Path(package) / evidence.FILES / spec["file"])
                                .read_text(encoding="utf-8"))
            same = evidence.sha256(evidence.canonical(stored)) == spec.get("sha256")
        except (OSError, ValueError):
            same = False
        points.append(_point("spec", same,
                             f"the stored specification hashes to {spec.get('sha256')}"
                             if same else
                             "the stored specification is not the one the manifest hashes"))
    if "approved" in spec:
        # A package written before specifications were approved has no such
        # key and is not asked; one written since must name an approval of
        # exactly the specification it stores.
        approved = spec.get("approved") or {}
        held = bool(approved) and approved.get("sha256") == spec.get("sha256")
        points.append(_point(
            "approval", held,
            f"version {spec.get('version')}, approved by {approved.get('by')}"
            f" at {approved.get('at')}" if held else
            ("the approval on record is of another specification"
             if approved else "no approval of this specification is on record")))
    for name, run in sorted((manifest.get("tests") or {}).items()):
        if not isinstance(run, dict) or not run.get("file"):
            continue
        cases = _cases(package, run)
        summary = run.get("summary") or {}
        counted = None if cases is None else {
            "tests": len(cases),
            "failures": sum(1 for end in cases.values() if end == "failure"),
            "errors": sum(1 for end in cases.values() if end == "error"),
            "skipped": sum(1 for end in cases.values() if end == "skipped")}
        points.append(_point(f"{name} report", counted == summary,
                             f"{run['file']} holds {summary.get('tests')} tests,"
                             f" {summary.get('failures')} failed,"
                             f" {summary.get('errors')} errors"
                             if counted == summary else
                             f"{run['file']} counts {counted}, the manifest says {summary}"))
    held = (manifest.get("tests") or {}).get("matrix")
    if held:
        points.append(_matrix(package, manifest, held))
    elif (manifest.get("tests") or {}).get("repaired"):
        # Which tests a Task repaired is read from its matrix: a package that
        # names some and holds none says what nothing shows.
        points.append(Point("matrix", REFUTED,
                            "the package names repaired tests and holds no matrix"))
    proven = _proof(package, manifest)
    if proven is not None:
        points.append(proven)
    if ((manifest.get("tests") or {}).get("strengthen") or {}).get("added"):
        points.append(_strengthened(package, manifest))
    suite = (manifest.get("tests") or {}).get("suite")
    if suite:
        points.append(_suite(package, manifest, suite))
    traced = (manifest.get("tests") or {}).get("criteria")
    if traced:
        points.append(_criteria(package, manifest, traced))
    held = (manifest.get("tests") or {}).get("regression")
    if held:
        points.append(_regression(package, manifest, held))
    return points


def _criteria(package, manifest, traced) -> Point:
    """The trace, made again from the stored specification and the red report."""
    spec = manifest.get("spec") or {}
    try:
        body = json.loads((Path(package) / evidence.FILES / spec["file"])
                          .read_text(encoding="utf-8")).get("body")
        red, stubbed, base = _criteria_reports(package, manifest, traced)
        tests = matrix.collected(
            _stored(package, red),
            _stored(package, stubbed) if stubbed else None)
        base = _stored(package, base) if base else {}
    except (OSError, ValueError, KeyError) as error:
        return Point("criteria", REFUTED, f"cannot be read: {error}")
    again = criteria.trace(criteria.of_body(body), tests,
                           pattern=traced.get("pattern"), existing=base or ())
    if "reports" not in traced and any(again[key] != traced.get(key) for key in again):
        # A package sealed before the base run's tests were left out of the
        # trace is checked by the rule it was sealed under; one that names its
        # reports was sealed since, under the rule above.
        again = criteria.trace(criteria.of_body(body), tests,
                               pattern=traced.get("pattern"))
    if any(again[key] != traced.get(key) for key in again):
        return Point("criteria", REFUTED,
                     "the trace is not the one the specification and the red"
                     " report give")
    problems = criteria.problems(again)
    if problems and traced.get("mode") == "required" and manifest.get("outcome") == "green":
        return Point("criteria", REFUTED, f"recorded as green, but: {problems[0]}")
    return Point("criteria", CONFIRMED,
                 f"{len(again['criteria'])} criteria, each traced to its tests"
                 + (f"; {len(problems)} problems, advisory" if problems else ""))


def _criteria_reports(package, manifest, traced):
    """The red, stubbed and base report the Scheduler read the trace from.

    A package sealed since the trace names its reports is read by those. One
    sealed before is read by the manifest's red report and the matrix's
    stubbed and base run — and where it holds no matrix, because the attempts
    were refused before one was kept, by the stubbed run of that red report's
    attempt and the base run, each where the package stores one: the
    Scheduler's trace read them whenever they were made.
    """
    named = traced.get("reports")
    if named is not None:
        return named.get("red"), named.get("stubbed"), named.get("base")
    tests = manifest.get("tests") or {}
    red, held = tests.get("red"), tests.get("matrix")
    if held:
        return red, held.get("stubbed"), held.get("base")
    stored = Path(package) / evidence.FILES
    stubbed = (f"junit/attempt-{red['attempt']}-stubbed.xml"
               if red and red.get("attempt") is not None else None)
    return (red,
            {"file": stubbed} if stubbed and (stored / stubbed).is_file() else None,
            {"file": "junit/base.xml"} if (stored / "junit/base.xml").is_file() else None)


def _spec(package, manifest) -> dict:
    """The Specification the package stores, or ``{}``."""
    spec = manifest.get("spec") or {}
    if not spec.get("file"):
        return {}
    return json.loads((Path(package) / evidence.FILES / spec["file"])
                      .read_text(encoding="utf-8"))


def _stored(package, run):
    """``junit.details`` of one stored report; ``{}`` when the run wrote none."""
    if not run or not run.get("file"):
        return {}
    return junit.details((Path(package) / evidence.FILES / run["file"]).read_bytes())


def _matrix(package, manifest, held) -> Point:
    """The matrix, built again from the stored reports and read by its rules."""
    tests = manifest.get("tests") or {}
    try:
        base, red = _stored(package, held.get("base")), _stored(package, tests.get("red"))
        stubbed = _stored(package, held["stubbed"]) if held.get("stubbed") else None
        if held.get("cross"):
            # The tests a cross-check added were red on the cross-check
            # commit: the run there is part of what the matrix is built from.
            red = matrix.with_cross(red, stubbed, _stored(package, held["cross"]),
                                    base)
        # The tests that were there, as the Scheduler read them: the
        # definitions changed (checked against git by the point "test
        # changes") and, by the rule the package names, either the cases
        # left as they were and whether the Task may retire a test, or the
        # removals the stored Specification permits.
        #
        # A package that says `per_case` is read case by case, with no list:
        # an existing test changed or gone is refused unless the stored
        # Specification is of type `change`. One that does not say was sealed
        # while the matrix was read per function, when a Specification's
        # list let a test go and any Task could change one that was red
        # first; it is read by that rule, which no Specification of type
        # `change` was ever judged by. Its rows differ wherever the rule
        # does — a test changed or gone is `retired` in the one and
        # `changed` or `existing` in the other — so a marker dropped or
        # added is refuted by the row comparison below wherever it would
        # change the verdict; the seal keeps it everywhere else.
        spec = _spec(package, manifest)
        per_case = bool(held.get("per_case"))
        retires = spec.get("type") == "change"
        if per_case and "removable" in held:
            return Point("matrix", REFUTED,
                         "a matrix read case by case holds no list of tests it may"
                         " remove")
        if per_case and bool(held.get("retires")) != retires:
            return Point("matrix", REFUTED,
                         "whether the Task may retire an existing test is not what"
                         " the stored Specification's type says")
        if not per_case and retires:
            return Point("matrix", REFUTED,
                         "the stored Specification is of type `change`, and the"
                         " matrix is not read case by case")
        removable = matrix.removable(spec.get("body") or "")
        if "removable" in held and removable != held["removable"]:
            return Point("matrix", REFUTED,
                         "the tests it may remove are not the ones the stored"
                         " Specification names")
        # The rule for a test that failed on the base commit: a package that
        # names the tests it repaired (`tests.repaired`, be they none) was
        # sealed since such a test, kept and passing after the
        # implementation, counts as repaired and is never removed. One that
        # names none was sealed when every existing test had to be green
        # before the Task and a Task of type `change` could remove one that
        # was not; it is read by that rule, and so is a package read per
        # function, which knew no such test. The rows are the same under
        # both, so what keeps the marker is the seal — and where it would
        # change the verdict, the verdict refutes a package that dropped it.
        repairs = "repaired" in tests
        # The red rule the package was sealed under: one that does not say
        # was sealed while only an assertion was red, and its rows say
        # `error` for a crash. It is read by that rule; one that says is read
        # by the rule it names. A marker dropped from a package with a
        # `crashed` cell is refuted by the row comparison below; a package
        # with no `crashed` cell rebuilds the same rows under both rules, and
        # what keeps its marker is the seal: the marker is in the manifest,
        # the chain's last entry holds the manifest's hash, and the root is
        # the one the pull request names.
        green = _stored(package, tests.get("green"))
        appended = held.get("strengthen")
        if appended:
            # Tests appended against surviving mutants: each has its red run
            # against the first mutant it fails on, and the run on the commit
            # they were appended in is the green run of every test.
            now = _stored(package, appended.get("report"))
            added = matrix.appended(green, now)
            controls = {entry.get("file"): (_stored(package, entry["report"])
                                            if entry.get("report") else None)
                        for entry in appended.get("controls") or ()}
            red = matrix.with_appended(red, matrix.mutant_red(
                added, [_stored(package, run) for run in appended.get("mutants") or ()],
                pattern=held.get("assertion") or matrix.ASSERTION,
                counted=matrix.counted(added, appended.get("files") or (), controls)))
            green = now
        rows = matrix.build(
            base, red, green, stubbed=stubbed,
            pattern=held.get("assertion") or matrix.ASSERTION,
            changed=held.get("changed") or (), altered=held.get("altered") or (),
            removable=removable if "removable" in held else (),
            crash_is_red=bool(held.get("crash_is_red")),
            per_case=per_case, cases=held.get("cases"), retires=retires,
            repairs=repairs)
    except (OSError, ValueError, KeyError) as error:
        return Point("matrix", REFUTED, f"a stored report cannot be read: {error}")
    if list(rows) != held.get("rows"):
        return Point("matrix", REFUTED,
                     "the matrix is not the one the stored reports give")
    if repairs and matrix.repaired(rows) != tests.get("repaired"):
        return Point("matrix", REFUTED,
                     "the repaired tests the package names are not the ones its"
                     " matrix gives")
    problems = matrix.red_problems(rows) + matrix.green_problems(rows)
    if problems and held.get("mode") == "required" and manifest.get("outcome") == "green":
        return Point("matrix", REFUTED,
                     f"recorded as green, but: {problems[0]}")
    return Point("matrix", CONFIRMED,
                 f"{len(rows)} tests, each as the stored reports say"
                 + (f"; {len(problems)} problems, advisory" if problems else ""))


def _proof(package, manifest):
    """The proof run's verdict, rebuilt from the stored plain and stubbed
    reports; ``None`` for a package whose Task retired no test and holds no
    proof run.

    How each retired test ended is read again from the reports the package
    stores — the proof run's, the stubbed proof run's where one was made, and
    the base run's for how the test ended before the Task — and must be what
    the package says. A package recorded as green whose retired test did not
    fail there is refuted, and so is one that retired tests and holds no proof
    run at all, or one made on another commit than the implementation's. The
    run is read by the rule it names: since ``repairs``, a test that failed on
    the base commit and was removed is not proven by failing there. A package
    whose proof run names that rule while its test results do not name their
    repaired tests, or the other way round, is refuted.
    """
    name = matrix.PROOF_GATE
    tests = manifest.get("tests") or {}
    held, retired = tests.get("proof_run"), tests.get("retired")
    named = (retired or {}).get("tests") or []
    green = manifest.get("outcome") == "green"
    try:
        changes = _spec(package, manifest).get("type") == "change"
    except (OSError, ValueError):
        changes = False
    if green and changes and (manifest.get("commits") or {}).get("test") \
            and not (tests.get("matrix") or {}).get("per_case"):
        # Which tests a Task of type `change` retired is read from its
        # matrix, whatever the project's setting: a package without one says
        # nothing of them, and so nothing of their proof.
        return Point(name, REFUTED,
                     "the stored Specification is of type `change`, and the package"
                     " holds no matrix that says which tests the Task retired")
    if not held:
        if named and green:
            return Point(name, REFUTED,
                         f"the Task retired {len(named)} existing"
                         f" test{'' if len(named) == 1 else 's'}, and the package"
                         f" holds no proof run of them")
        return None
    if ("repaired" in tests) != bool(held.get("repairs")):
        # The rule for a test that failed on the base commit is named twice
        # and the Scheduler writes both or, before the rule, neither: one
        # without the other would read the matrix by one rule and this run by
        # the other.
        return Point(name, REFUTED,
                     "the test results and the proof run do not name the same rule"
                     " for a test that failed on the base commit: `tests.repaired`"
                     " and the proof run's `repairs` are held together or not at all")
    try:
        plain = _stored(package, held.get("report"))
        stubbed = _stored(package, held["stubbed"]) if held.get("stubbed") else None
        base = _stored(package, held.get("base_report"))
        matrix_base = (tests.get("matrix") or {}).get("base")
        if tests.get("matrix") and held.get("base_report") != matrix_base:
            return Point(name, REFUTED, "the base run it names is not the matrix's")
        entries = matrix.proof_entries(retired, plain, stubbed, base=base,
                                       pattern=held.get("assertion") or matrix.ASSERTION)
        # The rule the run was read by: one that says `repairs` does not
        # retire a test that failed on the base commit on this run alone; one
        # that does not was read before that rule, and is read by it here.
        repairs = bool(held.get("repairs"))
        problems = matrix.proof_problems(entries, plain, stubbed, retired=retired,
                                         repairs=repairs)
        told = matrix.proof_problems(entries, plain, stubbed, retired=retired,
                                     quote=False, repairs=repairs)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        return Point(name, REFUTED,
                     f"the proof run cannot be read: {type(error).__name__}: {error}")
    if entries != held.get("tests") or problems != (held.get("problems") or []) \
            or told != (held.get("told") or []):
        return Point(name, REFUTED,
                     "how the retired tests ended in the proof run is not what the"
                     " stored reports give")
    if green and problems:
        return Point(name, REFUTED, f"recorded as green, but: {problems[0]}")
    if green and held.get("commit") != (manifest.get("commits") or {}).get(
            "implementation"):
        return Point(name, REFUTED,
                     "the proof run was not made on the implementation commit")
    ends = [entry["end"] for entry in entries]
    return Point(name, CONFIRMED,
                 f"{len(entries)} retired test{'' if len(entries) == 1 else 's'} run"
                 f" unchanged on the implementation: {ends.count(matrix.ASSERTED)}"
                 f" failed an assertion, {ends.count(matrix.CRASHED)} crashed"
                 f" ({sum(1 for entry in entries if entry['stubbed'])} read from the"
                 f" stubbed run)"
                 + (f"; {len(problems)} not proven, as the refusal says"
                    if problems else ""))


def _suite(package, manifest, held) -> Point:
    """The suite before and after, read again from the two stored reports."""
    try:
        base = _stored(package, held.get("base_report"))
        after = _stored(package, held.get("after_report"))
    except (OSError, ValueError) as error:
        return Point("suite", REFUTED, f"a stored report cannot be read: {error}")
    problems = matrix.suite_problems(base, after)
    if (problems != (held.get("problems") or [])
            or matrix.suite_summary(base) != held.get("before")
            or matrix.suite_summary(after) != held.get("after")):
        return Point("suite", REFUTED,
                     "the suite's result is not the one the stored reports give")
    if problems and manifest.get("outcome") == "green":
        return Point("suite", REFUTED, f"recorded as green, but: {problems[0]}")
    return Point("suite", CONFIRMED,
                 f"{len(base)} tests before, {len(after)} after, every one that"
                 f" was there still there and green")


def _regression_runs(held, config) -> list:
    """The whole suite's two runs, to be made again — when it is not the
    Acceptance Command, whose own runs are made again anyway."""
    if not held or held.get("problem") or held.get("acceptance"):
        return []
    own = {**config, "acceptance": held.get("command")}
    return [("regression base", held.get("base_report"),
             (held.get("base_report") or {}).get("commit"), None, own, False),
            ("regression", held.get("after_report"),
             (held.get("after_report") or {}).get("commit"), None, own, False)]


def _regression(package, manifest, held) -> Point:
    """The whole suite against the base commit, read again from its two reports."""
    if held.get("problem"):
        return Point("regression", CONFIRMED, f"not run: {held['problem']}")
    try:
        base = _stored(package, held.get("base_report"))
        after = _stored(package, held.get("after_report"))
    except (OSError, ValueError) as error:
        return Point("regression", REFUTED, f"a stored report cannot be read: {error}")
    names = regression.regressions(base, after)
    if (names != (held.get("regressions") or [])
            or regression.summary(base) != held.get("before")
            or regression.summary(after) != held.get("after")):
        return Point("regression", REFUTED,
                     "the regressions are not the ones the stored reports give")
    if names and held.get("mode") == "required" and manifest.get("outcome") == "green":
        return Point("regression", REFUTED,
                     f"recorded as green under required, but {names[0]} passed on"
                     f" the base commit and not now")
    return Point("regression", CONFIRMED,
                 f"{len(base)} tests on the base commit, {len(after)} on the"
                 f" implementation: "
                 + (f"{len(names)} regressions, {held.get('mode')} — "
                    + ", ".join(names[:5]) if names
                    else "every test that passed before passes now"))


# --- the whole check --------------------------------------------------------------


def verify(package, *, repo=None, root=None, public_key=None, rerun=True) -> list:
    """Every point of one package, in the order a reader follows them."""
    package = Path(package)
    points = chain_points(package, root=root, public_key=public_key)
    try:
        manifest = evidence.read_manifest(package)
    except evidence.EvidenceError:
        return points
    if any(point.verdict == REFUTED for point in points
           if point.name in ("chain", "blobs", "files", "manifest")):
        # A record that is not whole says nothing reliable about commits or
        # gates: checking them against it would lend it a credit it lost.
        return points
    points += record_points(package, manifest)
    with tempfile.TemporaryDirectory(prefix="tsq-verify-git-") as scratch:
        repository = Repository(scratch)
        commits = commit_points(package, manifest, repository, repo=repo)
        points += commits
        if commits and commits[0].verdict == CONFIRMED:
            points += static_points(manifest, repository, package)
            points += rerun_points(package, manifest, repository, rerun=rerun)
        elif manifest.get("commits", {}).get("test"):
            points.append(Point("gates", NOT_CHECKED,
                                "the commits could not be read, so no gate was judged"))
    return points


def overall(points) -> str:
    verdicts = {point.verdict for point in points
                if not (point.optional and point.verdict == NOT_CHECKED)}
    if REFUTED in verdicts:
        return REFUTED
    return NOT_CHECKED if NOT_CHECKED in verdicts else CONFIRMED


EXIT = {CONFIRMED: 0, REFUTED: 1, NOT_CHECKED: 2}


def render(package, manifest, points) -> str:
    lines = [f"Evidence package {package}"]
    if manifest:
        identity = manifest.get("package") or {}
        lines.append(f"Task {identity.get('task')} execution {identity.get('epoch')}"
                     f" of {identity.get('project')} — recorded outcome:"
                     f" {manifest.get('outcome')}")
    lines.append("")
    width = max(len(point.name) for point in points)
    for point in points:
        lines.append(f"  {point.verdict.upper():<11}  {point.name:<{width}}  {point.detail}")
    lines.append("")
    result = overall(points)
    if result == CONFIRMED:
        lines.append("CONFIRMED — every point was checked and holds.")
    elif result == REFUTED:
        lines.append("REFUTED — at least one point does not hold.")
    else:
        lines.append("NOT CONFIRMED — nothing was refuted, but not every point"
                     " could be checked.")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m agentctl.verify",
        description="Check an Evidence Package: its record, its commits, its gates.")
    parser.add_argument("package", help="the package's directory")
    parser.add_argument("--repo", help="a git repository (path or URL) holding the"
                                       " Target Project's commits")
    parser.add_argument("--root", help="the root the pull request names")
    parser.add_argument("--public-key", help="the owner's public key (PEM), to"
                                             " check manifest.sig against")
    parser.add_argument("--no-rerun", action="store_true",
                        help="do not run the Acceptance Command again")
    parser.add_argument("--json", action="store_true", help="print the points as JSON")
    args = parser.parse_args(argv)

    points = verify(args.package, repo=args.repo, root=args.root,
                    public_key=args.public_key, rerun=not args.no_rerun)
    try:
        manifest = evidence.read_manifest(args.package)
    except evidence.EvidenceError:
        manifest = None
    if args.json:
        print(json.dumps({"result": overall(points),
                          "points": [vars(point) for point in points]}, indent=2))
    else:
        sys.stdout.write(render(args.package, manifest, points))
    return EXIT[overall(points)]


if __name__ == "__main__":
    raise SystemExit(main())
