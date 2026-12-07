"""agentctl/claims.py — a fact carries a resolvable source; a judgement does not
pretend to.

An Agent Message carries ``claim_kind`` and
``source_ref`` (``agent_messages.append``), nullable and with no
meaning given to either. This module gives them exactly one meaning, and
nothing else:

- ``claim_kind`` is one of **fact**, **judgement**, **proposal**. Anything else
  — an unknown word, a different case, ``None`` read as a claim — is refused
  with a :class:`ClaimError`; it is never quietly treated as anything.
- A **fact** must carry a ``source_ref`` and that pointer must **resolve**. A
  resolvable pointer names one of the three things the queue, a recorded commit
  or the debug sink can offer:

  - ``queue:<task id>`` — a Task row the queue holds (``workable_tasks``, or
    ``tasks`` narrowed to one project when a caller names one);
  - ``git:<sha>:<path>`` — a file that exists **at that commit**, read from the
    repository's own object store and never from a working tree;
  - ``blob:<path under the debug root>`` — a blob the sink wrote, which is
    ``<root>/p<project>/t<task>-e<epoch>/blobs/<kind>-<n>``.

  A pointer that names a missing row, a file that is not at that commit, an
  absent blob, or no form this module knows does not resolve; the fact is
  refused and the reason names the pointer.
- A **judgement** needs no source. A source on one is kept as the reader's
  reference and never makes it a fact.
- ``render`` reads a **stored** row — the dict ``agent_messages.read_forward``
  returns — and says how it reads: ``fact`` only when its pointer resolves
  now, ``unverified`` otherwise, and ``unclassified`` when the row carries no
  ``claim_kind`` at all. It never writes, never raises, and never turns a model's
  word into a fact.

**A claim changes nothing.** No verdict, gate, retry or Task state reads this
module: the gates are mechanical and model-free, and a
gate never reads a model's claim about its own work. ``classify`` and ``render``
are pure readers over what they are given — the database is only SELECTed, the
repository is only read through git's object store, and the debug root is only
listed.

Instrumentation: exempt. Every decision this module makes is its return value —
a kind, a resolved pointer or a refusal — read by its caller in the same turn,
so there is no event worth recording that the caller's own event does not
already carry.

# debug: exempt — exempt from a component of its own, not from reporting: every
# decision it makes is its return value (a kind, a resolved pointer, a
# ClaimError naming the pointer), read by the caller in the same turn, which
# emits it where it matters. It runs ``git cat-file`` to resolve a
# ``git:<sha>:<path>`` pointer, so it is not a pure function; what it lacks is
# an event of its own — the queue row, the commit and the blob it names are
# already recorded by whatever wrote them.
"""

from __future__ import annotations

import dataclasses
import os
import re
import subprocess
from pathlib import Path

#: The closed set of claim kinds, in the order the requirement names them.
KINDS = ("fact", "judgement", "proposal")

#: What ``render`` says when a stored fact's pointer does not resolve.
UNVERIFIED = "unverified"

#: What ``render`` says when a stored row carries no ``claim_kind``: a message
#: nobody classified is unclassified, and never a fact by default.
UNCLASSIFIED = "unclassified"

_QUEUE = re.compile(r"^queue:(?P<id>[1-9][0-9]*)$")
_GIT = re.compile(r"^git:(?P<sha>[0-9a-f]{7,40}):(?P<path>[^:].*)$")
_BLOB = re.compile(r"^blob:(?P<path>.+)$")
_SHA = re.compile(r"^[0-9a-f]{7,40}$")

_GIT_TIMEOUT = 30


class ClaimError(ValueError):
    """A claim the rules refuse: an unknown kind, or a fact with no source."""


@dataclasses.dataclass(frozen=True)
class Resolved:
    """What a ``source_ref`` named and found: ``queue``, ``git`` or ``blob``."""

    kind: str
    target: object
    where: str


@dataclasses.dataclass(frozen=True)
class Claim:
    """One classified claim.

    ``kind`` is the claim's own kind and ``resolved`` what its pointer found
    (``None`` for a judgement with no source). ``is_fact`` is true only for a
    fact whose pointer resolved — there is no other way to be one.
    """

    kind: str | None
    source_ref: str | None
    resolved: Resolved | None

    @property
    def is_fact(self) -> bool:
        return self.kind == "fact" and self.resolved is not None


def _check_kind(kind) -> None:
    """Refuse a ``claim_kind`` that is not one of :data:`KINDS`."""
    if kind not in KINDS:
        raise ClaimError(
            f"`claim_kind` must be one of {', '.join(KINDS)}, got {kind!r}")


def classify(kind, source_ref, *, conn=None, repo=None, debug_root=None,
             project_id=None) -> Claim:
    """Classify one claim, resolving a fact's pointer or refusing the fact.

    ``kind`` is checked against the closed set first. A fact must carry a
    pointer that resolves through :func:`resolve` — ``conn`` for a queue row,
    ``repo`` for a file at a commit, ``debug_root`` for a blob; a reader a
    pointer needs and does not get does not resolve, so the fact is refused
    rather than assumed. ``project_id`` narrows a queue pointer to one
    project's rows. A judgement or a proposal needs no pointer; one it carries
    is resolved when possible and kept either way.
    """
    _check_kind(kind)
    ref = source_ref.strip() if isinstance(source_ref, str) else source_ref
    if ref == "":
        ref = None
    if kind == "fact":
        if ref is None:
            raise ClaimError(
                "a fact needs a `source_ref` that resolves — a queue row, a "
                "file at a recorded commit, or a blob — and none was given")
        return Claim(kind=kind, source_ref=ref,
                     resolved=resolve(ref, conn=conn, repo=repo,
                                      debug_root=debug_root,
                                      project_id=project_id))
    resolved = None
    if isinstance(ref, str):
        try:
            resolved = resolve(ref, conn=conn, repo=repo, debug_root=debug_root,
                               project_id=project_id)
        except ClaimError:
            resolved = None
    return Claim(kind=kind, source_ref=ref, resolved=resolved)


def resolve(ref, *, conn=None, repo=None, debug_root=None, project_id=None) -> Resolved:
    """What ``ref`` names, when it names something that exists; else ``ClaimError``."""
    if not isinstance(ref, str) or not ref:
        raise ClaimError(f"a source pointer is a non-empty string, got {ref!r}")
    queue_match = _QUEUE.match(ref)
    if queue_match:
        return _resolve_queue(ref, int(queue_match.group("id")), conn=conn,
                              project_id=project_id)
    git_match = _GIT.match(ref)
    if git_match:
        return _resolve_git(ref, git_match.group("sha"), git_match.group("path"),
                            repo=repo)
    blob_match = _BLOB.match(ref)
    if blob_match:
        return _resolve_blob(ref, blob_match.group("path"), root=debug_root)
    raise ClaimError(
        f"`{ref}` is not a source pointer this system can resolve — a fact "
        f"names `queue:<task id>`, `git:<sha>:<path>` or `blob:<path>`")


def _resolve_queue(ref, task_id: int, *, conn, project_id) -> Resolved:
    if conn is None:
        raise ClaimError(f"`{ref}` names a queue row and no queue was given")
    try:
        if project_id is None:
            row = conn.execute(
                "SELECT id FROM workable_tasks WHERE id = %s",
                (task_id,)).fetchone()
        else:
            row = conn.execute(
                "SELECT id FROM workable_tasks WHERE id = %s AND project_id = %s",
                (task_id, project_id)).fetchone()
    except Exception as error:  # a connection that cannot answer is no resolution
        raise ClaimError(f"`{ref}` could not be read from the queue: {error}") from None
    if row is None:
        raise ClaimError(
            f"`{ref}` names no row the queue holds workable"
            + (f" in project {project_id}" if project_id is not None else ""))
    return Resolved(kind="queue", target=task_id, where=ref)


def _resolve_git(ref, sha: str, path: str, *, repo) -> Resolved:
    if repo is None:
        raise ClaimError(f"`{ref}` names a file at a commit and no repository was given")
    if not _SHA.match(sha):
        raise ClaimError(f"`{ref}` does not name a commit")
    if _escapes(path):
        raise ClaimError(f"`{ref}` names a path outside the repository")
    if not Path(repo).is_dir():
        raise ClaimError(f"`{ref}` could not be resolved: no repository at {repo}")
    try:
        found = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "-e", f"{sha}:{path}"],
            capture_output=True, timeout=_GIT_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        raise ClaimError(f"`{ref}` could not be resolved: git failed: {error}") from None
    if found.returncode != 0:
        raise ClaimError(
            f"`{ref}` names nothing at that commit — no file `{path}` exists at {sha}")
    return Resolved(kind="git", target=f"{sha}:{path}", where=ref)


def _resolve_blob(ref, relative: str, *, root) -> Resolved:
    if root is None:
        raise ClaimError(f"`{ref}` names a blob and no debug root was given")
    if os.path.isabs(relative) or _escapes(relative):
        raise ClaimError(f"`{ref}` names a path outside the debug root")
    base = Path(root).resolve()
    candidate = (base / relative).resolve()
    if not candidate.is_relative_to(base):
        raise ClaimError(f"`{ref}` names a path outside the debug root")
    if not candidate.is_file():
        raise ClaimError(f"`{ref}` names no blob that exists")
    return Resolved(kind="blob", target=candidate.relative_to(base).as_posix(),
                    where=ref)


def _escapes(path: str) -> bool:
    """A pointer is a name inside its root: no ``..`` and no absolute path."""
    return path.startswith("/") or any(part == ".." for part in path.split("/"))


def render(row: dict, *, conn=None, repo=None, debug_root=None,
           project_id=None) -> str:
    """How a stored Agent Message row reads: ``fact``, ``unverified``, ….

    ``row`` is the dict ``agent_messages.read_forward`` returns. The result is
    ``fact`` only when the row's kind is a fact **and** its pointer resolves
    now; an unknown word or a pointer that no longer resolves is
    ``unverified``; a row with no ``claim_kind`` is ``unclassified``. Nothing
    is written and nothing raises — a renderer that failed on bad data would be
    a way for bad data to matter.
    """
    kind = row.get("claim_kind") if isinstance(row, dict) else None
    ref = row.get("source_ref") if isinstance(row, dict) else None
    if kind is None:
        return UNCLASSIFIED
    if kind not in KINDS:
        return UNVERIFIED
    if kind != "fact":
        return kind
    try:
        resolve(ref, conn=conn, repo=repo, debug_root=debug_root,
                project_id=project_id)
    except ClaimError:
        return UNVERIFIED
    except Exception:  # noqa: BLE001 - render never raises
        return UNVERIFIED
    return "fact"
