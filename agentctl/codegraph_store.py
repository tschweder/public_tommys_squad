"""agentctl/codegraph_store.py — the Code-Graph Snapshot: one row per claim.

The graph kept as one stored document is an **idea ported from graphify**
(Apache-2.0) and rewritten here from scratch; none of its code is copied or
installed — credited in ``THIRD_PARTY_NOTICES.md``.

The Scheduler records one snapshot per
claim, from the **same** export the Architecture Snapshot is taken from — the
Scheduler's own ``_tree`` export of the Task's starting commit, never a live
checkout and never a second export — and this module is the one place that
writes and reads the row.

**The status is decided by the caller's own facts, never by the document.**
``agentctl.codegraph.extract`` answers the empty document for a refused tree, for
a tree with no supported source and for a path that is not a directory alike, and
``prescreen``'s reason is no more typed than that — a missing export and an
unreadable export both come back as reasons. So :func:`record` tests the export
itself **before** it calls ``prescreen`` and decides the status in this order:

==============================================  =============
fact                                             status
==============================================  =============
the export does not exist, is not a directory,
or cannot be read                               ``unavailable``
``prescreen`` refuses the tree                   ``refused`` (its reason in ``errors``)
readable, and the extraction yields no element   ``absent``
``extract`` raises                               ``invalid`` (the error in ``errors``)
the extraction yields elements                   ``valid``
==============================================  =============

A ``prescreen`` reason is therefore never on its own the word ``unavailable``,
and ``errors`` is what tells a refusal from an absence.

**What a row stores.** The document is gzip bytes in a ``bytea`` column, never
``jsonb``: this repository's own export was measured on 2026-11-12 at
4,310,549 bytes as sorted compact JSON and 239,822 bytes at gzip level 6 (18x;
37.3 % of the raw bytes are node-id text repeated between elements and
relationships), so a claim costs about 240 KiB instead of 4.3 MiB in every row
and every read. The gzip header carries no time (``mtime=0``), so one document
is one blob on every claim — two claims of one commit store byte-identical
bytes — and the row's ``document_sha256`` therefore means something stable.

**What a claim costs.** The graph is not opt-in, so **a claim exports the
tree unconditionally** — including for a project that never opted into the
architecture model, where the export did not happen before. Measured on this
repository on 2026-11-12: **0.18 s** for the export plus **2.19 s** for the
extraction, serialisation and compression (2.23 s through :func:`record`), and
~240 KiB of row. "There is no row" and "the row says ``unavailable``" are
different facts: an export the Scheduler cannot *produce* is one
``scheduler.snapshot_error`` and no row (``agentctl/carry.py``'s discipline),
while ``unavailable`` is what :func:`record` answers when a caller hands it a
path that does not exist, is not a directory, or cannot be read — an export
clause failure at the claim seam is a different fact, and the two are not
interchangeable.

**Text, and the one thing that cannot go into it.** A path whose bytes are not
valid UTF-8 reaches this module the way Python's filesystem API reports it, with
a lone surrogate (``\\udcXX``), and a ``text`` column cannot hold one. So every
filesystem-derived string a row stores — ``errors`` and ``commit`` — goes
through :func:`storable` (``status`` and ``document_sha256`` are ASCII by
construction and are stored as they are), which escapes the surrogate
into the byte's printable form (``bad\\xff.py``) and keeps the column valid
UTF-8 — a refusal's reason stays readable instead of raising and losing the
row. The document needs no such treatment: it is JSON, ``json.dumps`` escapes
the surrogate into ASCII in :func:`serialise`, and the name survives the round
trip unchanged. Beside it go :data:`GZIP_LEVEL`'s output's uncompressed length
(``document_bytes``) and the sha256 of the uncompressed bytes
(``document_sha256``), so a stored document can be proved to be the one that was
measured, and a small ``summary`` carries the counts with no decompression at
all. A status that is not ``valid`` stores no document and a zeroed summary.

**It decides nothing**. No claim, gate, retry, Task state or
draft status reads this table: ``agentctl/carry.py`` is the one module that
writes a row, and inside it only the recording seam names this module;
``agentctl/planner_tools.py`` and ``planner_panel/routes/docs.py`` read it,
and a read decides nothing either. Both grants say the same
— the builder inserts and reads, the panel and the Planner read, nobody updates
and nobody deletes.

**Reads.** :func:`latest` and :func:`for_task` never select the bytes; they
answer from ``summary``. :func:`document` is the one read of the bytes:
gzip-decompressed, hash-checked against the row's own sha256 and JSON-loaded into
the code graph's document. It takes the caller's connection — it never opens one of its
own.

``COMPONENT = "codegraph.store"`` is registered in ``agentctl/debuglog.py``, and
:func:`record` emits one ``codegraph.snapshot`` event per row with its status and
counts; an emit failure never raises into the caller.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import zlib

from agentctl import codegraph, db, debuglog

COMPONENT = "codegraph.store"

#: The five statuses, exactly as migration ``0051_code_graph.sql``'s CHECK holds
#: them.
STATUSES = ("valid", "invalid", "refused", "absent", "unavailable")

#: The one compression level the measurement pinned (239,822 bytes
#: at gzip level 6 for this repository's own export).
GZIP_LEVEL = 6

#: What ``summary`` carries: the counts the panel and the Planner answer from,
#: so neither of them decompresses the document. A non-``valid`` row carries the
#: same keys, zeroed.
SUMMARY_KEYS = ("elements", "relationships", "imports", "calls", "extracted",
                "inferred", "bytes")

#: The columns every read hands back. Named, never positional: a later change adds
#: its own column, and a ``SELECT`` whose order this module assumed would read it
#: into an old key the day it landed. ``document`` is deliberately absent — the
#: bytes are :func:`document`'s alone.
COLUMNS = ("id", "project_id", "task_id", "epoch", "commit_sha", "status",
           "document_bytes", "document_sha256", "summary", "errors", "created_at")


class Tampered(RuntimeError):
    """The stored bytes are not the document its own row says they are."""


# ---------------------------------------------------------------------------
# Emission (an emit failure never changes an outcome)


def _emit(kind: str, **fields) -> None:
    try:
        debuglog.emit(COMPONENT, kind, **fields)
    except Exception:
        pass  # instrumentation never raises into its caller


# ---------------------------------------------------------------------------
# The status, decided from the caller's own facts


def _unreadable(tree) -> str | None:
    """The export itself, tested **before** the pre-screen runs.

    The first row of the mapping: an export that does not exist, that is not a
    directory, or whose top cannot be listed is ``unavailable`` — the one status
    no ``prescreen`` reason may stand in for. Nothing here recurses: a tree whose
    *contents* cannot be read is the pre-screen's refusal, which has the path and
    the operating system's message for it.
    """
    root = str(tree)
    if not os.path.exists(root):
        return f"{root} does not exist, so there is no export to read"
    if not os.path.isdir(root):
        return f"{root} is not a directory, so its bytes cannot be read"
    try:
        with os.scandir(root) as listing:
            for _entry in listing:
                break
    except OSError as error:
        return f"{root} cannot be read: {error.strerror or error}"
    return None


def examine(tree) -> tuple:
    """``(status, document, errors)`` for one export — the mapping, in order."""
    problem = _unreadable(tree)
    if problem is not None:
        return "unavailable", None, problem
    reason = codegraph.prescreen(tree)
    if reason is not None:
        return "refused", None, reason
    try:
        document = codegraph.extract(tree)
    except Exception as error:
        return "invalid", None, f"{type(error).__name__}: {error}"
    if not isinstance(document, dict) or not document.get("elements"):
        return "absent", None, None
    return "valid", document, None


# ---------------------------------------------------------------------------
# The document and its counts


def zeroed_summary() -> dict:
    """The counts of a row that recorded no document."""
    return {key: 0 for key in SUMMARY_KEYS}


def _summary(document: dict, size: int) -> dict:
    """What one extraction counted — the counts a surface answers from."""
    elements = document.get("elements") or ()
    relationships = [item for item in document.get("relationships") or ()
                     if isinstance(item, dict)]
    return {
        "elements": len(elements),
        "relationships": len(relationships),
        "imports": sum(1 for item in relationships
                       if item.get("relation") == codegraph.IMPORTS),
        "calls": sum(1 for item in relationships
                     if item.get("relation") == codegraph.CALLS),
        "extracted": sum(1 for item in relationships
                         if item.get("confidence") == codegraph.EXTRACTED),
        "inferred": sum(1 for item in relationships
                        if item.get("confidence") == codegraph.INFERRED),
        "bytes": size,
    }


def storable(value) -> str | None:
    """A string a ``text`` column holds, whatever the filesystem reported.

    A path whose bytes are not valid UTF-8 arrives here with a lone surrogate
    (``\\udcXX``), which the queue's UTF-8 ``text`` columns cannot hold: inserted
    unchanged, a refusal's reason raises ``UnicodeEncodeError`` and the claim
    records **nothing** for exactly the hostile tree the pre-screen exists to
    refuse. So a surrogate is escaped on the way in, through
    ``surrogateescape``'s own round trip, and the offending byte appears in the
    row as ``\\xff``: the reason stays readable and the column stays valid UTF-8.

    The document needs none of this — see :func:`serialise`, which keeps the
    bytes ASCII because ``json.dumps`` escapes the surrogate itself.
    """
    if value is None:
        return None
    text = str(value)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        pass
    else:
        return text
    try:
        raw = text.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        return text.encode("utf-8", "backslashreplace").decode("utf-8")
    return raw.decode("utf-8", "backslashreplace")


def serialise(document: dict) -> bytes:
    """The document as the bytes that are stored, hashed and measured.

    Sorted keys and compact separators, so two equal documents are the same
    bytes and the sha256 means something. ``json.dumps`` escapes a path whose
    bytes are not valid UTF-8, so the text these bytes hold is always ASCII.
    """
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")


# ---------------------------------------------------------------------------
# The record


def record(conn, *, project, task, epoch, commit, tree) -> int:
    """Record one Code-Graph Snapshot and return its id. Insert only.

    ``tree`` is the Scheduler's own export of the starting commit. The status is
    :func:`examine`'s, the document is stored as gzip of :func:`serialise`'s
    bytes with its uncompressed length and its sha256 beside it, and a status
    that recorded no document stores NULL in those three columns and a zeroed
    ``summary``. One row per call, keyed by the claim epoch: nothing here ever
    updates or deletes a row, and a second claim writes a second row.
    """
    status, document, errors = examine(tree)
    errors = storable(errors)
    summary = zeroed_summary()
    blob = None
    size = None
    digest = None
    if document is not None:
        raw = serialise(document)
        size = len(raw)
        digest = hashlib.sha256(raw).hexdigest()
        # mtime=0: the gzip header names no time, so one document is one blob on
        # every claim and two claims of a commit store byte-identical bytes.
        blob = gzip.compress(raw, GZIP_LEVEL, mtime=0)
        summary = _summary(document, size)

    row = conn.execute(
        "INSERT INTO code_graph_snapshots (project_id, task_id, epoch, commit_sha,"
        " status, document, document_bytes, document_sha256, summary, errors)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (project, task, epoch, storable(commit), status, blob, size, digest,
         db.jsonb(summary), errors)).fetchone()
    conn.commit()
    snapshot_id = row[0]
    _emit("codegraph.snapshot", project=project, task=task, epoch=epoch,
          commit=commit, snapshot=snapshot_id, status=status, errors=errors,
          **summary)
    return snapshot_id


# ---------------------------------------------------------------------------
# The reads


def _row(row) -> dict | None:
    return None if row is None else dict(zip(COLUMNS, row))


def latest(conn, project_id) -> dict | None:
    """The newest snapshot of one project, or ``None``. The bytes are not read."""
    row = conn.execute(
        f"SELECT {', '.join(COLUMNS)} FROM code_graph_snapshots"
        " WHERE project_id = %s ORDER BY id DESC LIMIT 1", (project_id,)).fetchone()
    conn.commit()
    return _row(row)


def for_task(conn, task_id, epoch) -> dict | None:
    """This Task execution's own snapshot, or ``None``. The bytes are not read."""
    row = conn.execute(
        f"SELECT {', '.join(COLUMNS)} FROM code_graph_snapshots"
        " WHERE task_id = %s AND epoch = %s ORDER BY id DESC LIMIT 1",
        (task_id, epoch)).fetchone()
    conn.commit()
    return _row(row)


def document(conn, snapshot_id) -> dict | None:
    """The stored document, decompressed and hash-checked — the one read of the bytes.

    The code graph's document (``{"elements": [...], "relationships": [...]}``), read from
    the row named and from nowhere else: the row's own ``document_sha256`` and
    ``document_bytes`` must agree with the decompressed bytes, and a row that
    disagrees raises :class:`Tampered`. A row that recorded no document
    (every status but ``valid``) answers ``None``: there is nothing to read, and
    that is one of the five statuses rather than an error. A row that does not
    exist is the caller's own mistake and raises :class:`LookupError`.
    """
    row = conn.execute(
        "SELECT document, document_bytes, document_sha256"
        " FROM code_graph_snapshots WHERE id = %s", (snapshot_id,)).fetchone()
    conn.commit()
    if row is None:
        raise LookupError(f"no code-graph snapshot {snapshot_id}")
    blob, size, digest = row
    if blob is None:
        return None
    raw = bytes(blob)
    try:
        plain = gzip.decompress(raw)
    except (OSError, EOFError, zlib.error) as error:
        raise Tampered(
            f"code-graph snapshot {snapshot_id} does not decompress: {error}") from error
    if len(plain) != size:
        raise Tampered(
            f"code-graph snapshot {snapshot_id} holds {len(plain)} bytes, not the"
            f" {size} it recorded")
    found = hashlib.sha256(plain).hexdigest()
    if found != digest:
        raise Tampered(
            f"code-graph snapshot {snapshot_id} hashes to {found}, not the"
            f" {digest} it recorded")
    return json.loads(plain)
