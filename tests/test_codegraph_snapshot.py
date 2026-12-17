"""tests/test_codegraph_snapshot.py — the Code-Graph Snapshot.

One requirement — at claim the Scheduler records one Code-Graph
Snapshot of the starting commit (the commit, a status in ``valid``, ``invalid``,
``refused``, ``absent``, ``unavailable`` and the normalised graph), insert-only
with no UPDATE and no DELETE grant, and it decides no claim, gate, retry, state
or draft status.

**The status is decided by the caller's own facts, never by the document.**
``agentctl.codegraph.extract`` answers ``{"elements": [], "relationships": []}``
for a refused tree, for a tree with no supported source and for a path that is
not a directory, and ``prescreen``'s reason is no more typed than that, so the
caller tests the export itself **before** it calls ``prescreen`` and decides the
status in this order:

===========================================  =============
fact                                          status
===========================================  =============
the export does not exist, or cannot be read  ``unavailable``
``prescreen`` refuses the tree                ``refused`` (its reason in ``errors``)
readable, and the extraction yields no element``absent``
``extract`` raises                            ``invalid`` (the error in ``errors``)
the extraction yields elements                ``valid``
===========================================  =============

A ``prescreen`` reason is never on its own the word ``unavailable``: the one
case at the end of the mapping section drives the four readable-tree fixtures
and shows that only the refusal carries a reason.

**The shape, and why.** Measured on this repository's own ``git archive HEAD``
export in the check container on 2026-11-12: ``prescreen`` →
``None``, ``extract`` → 8,354 elements and 13,344 relationships, the document
**4,310,549 bytes** as sorted compact JSON, **239,822 bytes** at gzip level 6
(**18×**, and 37.3 % of the raw bytes are node-id text repeated between elements
and relationships), extraction 2.19 s. So the column is the **gzip** of the
document in a ``bytea``, never ``jsonb``: a claim costs ~240 KiB on disk
instead of 4.3 MiB in every row and in every read. Beside it go the
uncompressed length (``document_bytes``) and the sha256 of the uncompressed
bytes, so a stored document can be proved to be the one that was measured, and
a small ``summary jsonb`` carries the counts the panel and the Planner answer
from — they never decompress.

**The input is an export, never a live tree.** A working checkout can hold a
symbolic link out of itself — this repository's ``.env`` points into
``tommys_squad.deploy/``, and ``prescreen`` refuses the whole tree for it by
design — so the snapshot is taken from the Scheduler's own ``_tree`` export,
from the **same** export the Architecture Snapshot is taken from, and never
from a second one. ``test_the_claim_takes_one_export_for_both_snapshots``
counts the exports a claim takes and asserts it is one.

**The exact totals are pinned on a committed fixture, not on HEAD.** A commit
moves the repository's own numbers, so ``tests/fixtures/codegraph/`` is a
hand-built tree whose element count, relationship count, document size, gzip
size and sha256 are asserted **exactly and forever**; this repository's own
export is the *range* case beside it — the inequality
(``document_bytes > 2 * octet_length(document)``), a ratio floor and a floor on
the element count, which a collapse to 5,000 elements would still fail. A change
to the fixture's numbers is a change to what the extractor produces, and that is
the human's to record, never an edit here.

**Two facts about the bytes.** ``gzip.compress`` stamps the current time into
the gzip header unless it is told not to, so the store passes ``mtime=0`` and
the same document is the same bytes on every claim — asserted by recording one
tree twice and comparing the blobs. And a lone surrogate — what the filesystem
reports for a name whose bytes are not valid UTF-8 — cannot enter a ``text``
column, so the store escapes it at the boundary: a refusal's reason stays
readable, and the document needs no escaping at all because ``json.dumps``
escapes the surrogate into the ASCII that is stored.

The Scheduler's own path is proved twice: the recording seam is driven with a
``record`` that raises (no row, one event, the Architecture Snapshot unaffected,
no exception into ``carry``), and — in the Docker tier, because it drives
Sandboxes — one whole green Task runs in a throwaway database whose
``code_graph_snapshots`` table has been **dropped**, reaching ``reviewing`` with
its three passing attempts and a non-draft pull request. A source scan proves
the store is imported by exactly three modules — ``agentctl/carry.py``, which
writes it, and the two read-only surfaces, ``agentctl/planner_tools.py`` and
``planner_panel/routes/docs.py`` — that no decision module names it, and which
functions of ``carry.py`` do.
"""

from __future__ import annotations

import ast
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import (  # noqa: E402
    builder, carry, codegraph, codegraph_store, config, db, projects, queue,
)
from agentctl.agent.model import ModelClient  # noqa: E402
from agentctl.testing.fake_model import FakeModel  # noqa: E402
from _support import (  # noqa: E402,F401
    _git,
    events,
    image,
    requires_docker,
)

#: The five statuses, in the order the mapping table gives them.
STATUSES = ("valid", "invalid", "refused", "absent", "unavailable")

#: The counts `summary` carries — what the panel and the Planner answer from.
SUMMARY_KEYS = {"elements", "relationships", "imports", "calls", "extracted",
                "inferred", "bytes"}

#: The committed tree whose numbers are pinned exactly: five source files (a
#: Python entry point with a class, a function and a cross-file call, a package
#: marker, a helper module, and a JavaScript pair with one relative import) and
#: a README.md the extraction must ignore.
FIXTURE = REPO / "tests" / "fixtures" / "codegraph"

#: What that tree extracts to, pinned **forever** — element and relationship
#: counts, the two relations and two confidences, the document's uncompressed
#: and gzip bytes, and the sha256 of the bytes the row hashes. Measured on
#: 2026-11-12 and never re-derived: a change to any of them is the extractor's output
#: changing, which is the human's to record.
FIXTURE_TOTALS = {"elements": 10, "relationships": 3, "imports": 2, "calls": 1,
                  "extracted": 2, "inferred": 1,
                  "document_bytes": 1446, "gzip_bytes": 356,
                  "document_sha256":
                      "8d5c387bc9e4cc567badc8e5cfad47820b0a7cbdd19850090d0e6977236b19d5"}

#: The five source files the fixture names, and the README.md it must not.
FIXTURE_FILES = {"app.py", "lib/__init__.py", "lib/helpers.py",
                 "web/helpers.js", "web/main.js"}

#: This repository's own export on 2026-11-12, for the *range* case only: the
#: exact totals belong to the fixture above, because HEAD moves with every
#: commit. 8,354 elements and 4,310,549 raw bytes / 239,822 gzipped were the
#: measurement; the floor below still fails a collapse.
EXPORT_ELEMENT_FLOOR = 5000

#: The one workspace path the architecture opt-in names, used to prove one export.
WORKSPACE = "docs/architecture/workspace.dsl"

#: The decision modules a snapshot must never reach. A snapshot decides nothing
#:, so none of them names the store at all.
DECISION_MODULES = ("agentctl/gates.py", "agentctl/findings.py",
                    "agentctl/queue.py", "agentctl/lifecycle.py",
                    "agentctl/attempt.py", "agentctl/projector.py",
                    "agentctl/merge.py", "agentctl/release.py",
                    "agentctl/measures.py")


# --- fixtures ------------------------------------------------------------------


def _write(root, rel: str, text: str) -> Path:
    path = Path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _small_tree(tmp_path) -> Path:
    """A tree with support: three Python files, a symbol and a call across them."""
    tree = tmp_path / "small"
    _write(tree, "app.py", "import pkg.body\n\n\ndef run():\n    return pkg.body.helper()\n")
    _write(tree, "pkg/__init__.py", "")
    _write(tree, "pkg/body.py", "def helper():\n    return 1\n")
    return tree


def _silent_tree(tmp_path) -> Path:
    """A readable tree with no supported source: a README and a data file."""
    tree = tmp_path / "silent"
    _write(tree, "README.md", "# nothing to parse\n")
    _write(tree, "data.json", "{}\n")
    return tree


def _hostile_tree(tmp_path) -> Path:
    """A readable tree holding one symbolic link whose **name** is not UTF-8."""
    tree = tmp_path / "hostile"
    _write(tree, "module.py", "x = 1\n")
    target = tmp_path / "outside.txt"
    target.write_text("root:x:0:0:root:/root:/bin/sh\n", encoding="utf-8")
    os.symlink(str(target), os.path.join(os.fsencode(str(tree)), b"bad\xff.py"))
    return tree


def _hostile_source_tree(tmp_path) -> Path:
    """A readable tree holding one *source* file whose name is not UTF-8."""
    tree = tmp_path / "hostile-source"
    tree.mkdir()
    name = os.fsdecode(b"m\xffdule.py")
    (tree / name).write_text("def one():\n    return 1\n", encoding="utf-8")
    return tree


def _linked_tree(tmp_path) -> Path:
    """A readable tree holding one symbolic link out of itself."""
    tree = tmp_path / "linked"
    _write(tree, "module.py", "x = 1\n")
    target = tmp_path / "outside.txt"
    target.write_text("root:x:0:0:root:/root:/bin/sh\n", encoding="utf-8")
    os.symlink(target, tree / "passwd.py")
    return tree


@pytest.fixture(scope="module")
def export(tmp_path_factory):
    """This repository's own export of HEAD, built in a temporary directory.

    ``git archive HEAD`` is the command the measurement used: it applies no
    ``.gitattributes``, it materialises no working-tree link, and it writes
    nothing into the checkout. Every byte of the tree lives under
    ``tmp_path_factory``, never in the repository.
    """
    destination = tmp_path_factory.mktemp("c258-export")
    tree = destination / "tree"
    tree.mkdir()
    commit = subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "HEAD"],
        capture_output=True, check=True, text=True).stdout.strip()
    archive = subprocess.run(
        ["git", "-C", str(REPO), "archive", "HEAD"],
        capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        tar.extractall(tree, filter="data")
    return {"tree": tree, "commit": commit}


def _seed(conn, slug="cg") -> tuple:
    """A project and a parked Task, the two rows a snapshot points at."""
    project_id = conn.execute(
        "INSERT INTO projects (slug, owner, repo) VALUES (%s, 'tommy', %s)"
        " RETURNING id", (slug, f"{slug}-repo")).fetchone()[0]
    task_id = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, 'a task', 'acceptance', 'tommy', 'parked') RETURNING id",
        (project_id,)).fetchone()[0]
    conn.commit()
    return project_id, task_id


def _record(conn, tree, *, project_id, task_id, epoch=7, commit="deadbeef"):
    return codegraph_store.record(conn, project=project_id, task=task_id,
                                  epoch=epoch, commit=commit, tree=tree)


def _stored(conn, snapshot_id) -> dict:
    """The bytes' own facts, read as the owner: length, gzip length and summary."""
    row = conn.execute(
        "SELECT status, document_bytes, document_sha256, octet_length(document),"
        " summary, errors FROM code_graph_snapshots WHERE id = %s",
        (snapshot_id,)).fetchone()
    conn.commit()
    return {"status": row[0], "document_bytes": row[1], "document_sha256": row[2],
            "octet_length": row[3], "summary": row[4], "errors": row[5]}


def _columns(conn, table) -> set:
    return {row[0] for row in conn.execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = 'public' AND table_name = %s", (table,)).fetchall()}


# --- the migration --------------------------------

CONTRACT_COLUMNS = {"id", "project_id", "task_id", "epoch", "commit_sha", "status",
                    "document", "document_bytes", "document_sha256", "summary",
                    "errors", "created_at"}


def test_the_snapshot_table_has_exactly_the_contracted_columns(conn):
    assert _columns(conn, "code_graph_snapshots") == CONTRACT_COLUMNS


def test_the_document_columns_are_nullable_and_the_rest_are_not(conn):
    nullable = {row[0]: row[1] for row in conn.execute(
        "SELECT column_name, is_nullable FROM information_schema.columns"
        " WHERE table_name = 'code_graph_snapshots'")}
    assert {name for name, value in nullable.items() if value == "YES"} == {
        "document", "document_bytes", "document_sha256", "errors"}


def test_the_status_is_exactly_the_five_words(conn):
    project_id, task_id = _seed(conn)
    for status in STATUSES:
        conn.execute(
            "INSERT INTO code_graph_snapshots (project_id, task_id, epoch, commit_sha,"
            " status, summary) VALUES (%s, %s, 1, 'deadbeef', %s, '{}'::jsonb)",
            (project_id, task_id, status))
    conn.commit()
    assert conn.execute(
        "SELECT count(*) FROM code_graph_snapshots").fetchone()[0] == 5
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "INSERT INTO code_graph_snapshots (project_id, task_id, epoch, commit_sha,"
            " status, summary) VALUES (%s, %s, 1, 'deadbeef', 'maybe', '{}'::jsonb)",
            (project_id, task_id))
    conn.rollback()


def test_the_migration_is_the_one_that_raised_the_schema_version():
    """The pins move together: the constant, the database and the snapshot's file.

    The snapshot's own file is in the series under its
    own number and the constant is the newest file's.
    """
    assert db.EXPECTED_SCHEMA_VERSION == 72
    names = [path.name for path in db.migration_files()]
    assert "0051_code_graph.sql" in names
    assert db.EXPECTED_SCHEMA_VERSION == int(names[-1].split("_")[0])


def test_the_catalog_holds_no_update_or_delete_grant_for_a_service_role(conn):
    """Insert-only is the lock: the grants a service runs under carry no UPDATE.

    The table's **owner** is the migration role and keeps the privileges
    PostgreSQL always keeps for an owner; every service role, and ``PUBLIC``,
    hold only what the migration granted, which is why the holders of UPDATE and
    DELETE are asserted not to include any of them and ``has_table_privilege``
    is asked separately, in ``pg_catalog``'s own words.
    """
    owner = conn.execute(
        "SELECT tableowner FROM pg_tables WHERE schemaname = 'public'"
        " AND tablename = 'code_graph_snapshots'").fetchone()[0]
    grants = {(row[0], row[1]) for row in conn.execute(
        "SELECT grantee, privilege_type FROM information_schema.role_table_grants"
        " WHERE table_name = 'code_graph_snapshots'").fetchall()}
    writers = {role for role, privilege in grants if privilege in ("UPDATE", "DELETE")}
    assert writers <= {owner}, writers
    assert ("tomsquad_builder", "INSERT") in grants
    assert ("tomsquad_builder", "SELECT") in grants
    for role in ("tomsquad_panel", "tomsquad_planner"):
        assert (role, "SELECT") in grants
    for role in ("public", "tomsquad_builder", "tomsquad_panel", "tomsquad_planner",
                 "tomsquad_client", "tomsquad_planner", "tomsquad_intake",
                 "tomsquad_human"):
        for privilege in ("UPDATE", "DELETE", "TRUNCATE"):
            assert not conn.execute(
                "SELECT pg_catalog.has_table_privilege(%s, 'code_graph_snapshots', %s)",
                (role, privilege)).fetchone()[0], f"{role} holds {privilege}"


def test_the_builder_may_insert_and_select_and_never_change_or_remove(conn):
    project_id, task_id = _seed(conn)
    conn.commit()
    conn.execute("SET ROLE tomsquad_builder")
    snapshot_id = _record(conn, _small_tree(Path(tempfile.mkdtemp(prefix="tsq-c258-"))),
                          project_id=project_id, task_id=task_id)
    assert snapshot_id
    assert conn.execute(
        "SELECT count(*) FROM code_graph_snapshots").fetchone()[0] == 1
    conn.commit()

    with pytest.raises(psycopg.Error):
        conn.execute("UPDATE code_graph_snapshots SET errors = 'x'")
    conn.rollback()
    conn.execute("SET ROLE tomsquad_builder")
    with pytest.raises(psycopg.Error):
        conn.execute("DELETE FROM code_graph_snapshots")
    conn.rollback()
    conn.execute("RESET ROLE")
    assert conn.execute(
        "SELECT count(*) FROM code_graph_snapshots").fetchone()[0] == 1


@pytest.mark.parametrize("role", ["tomsquad_panel", "tomsquad_planner"])
def test_the_panel_and_the_planner_may_only_select(conn, role, tmp_path):
    project_id, task_id = _seed(conn)
    _record(conn, _small_tree(tmp_path), project_id=project_id, task_id=task_id)
    conn.commit()

    conn.execute(f"SET ROLE {role}")
    assert conn.execute(
        "SELECT count(*) FROM code_graph_snapshots").fetchone()[0] == 1
    conn.commit()
    for statement in (
        "INSERT INTO code_graph_snapshots (project_id, task_id, epoch, commit_sha,"
        " status, summary) VALUES (1, 1, 1, 'x', 'absent', '{}'::jsonb)",
        "UPDATE code_graph_snapshots SET errors = 'x'",
        "DELETE FROM code_graph_snapshots",
    ):
        with pytest.raises(psycopg.Error):
            conn.execute(statement)
        conn.rollback()
        conn.execute(f"SET ROLE {role}")
    conn.execute("RESET ROLE")
    assert conn.execute(
        "SELECT count(*) FROM code_graph_snapshots").fetchone()[0] == 1


# --- one row per claim, keyed by the claim epoch -------------------------------


def test_each_claim_writes_its_own_row_keyed_by_its_epoch(conn, tmp_path):
    project_id, task_id = _seed(conn)
    tree = _small_tree(tmp_path)

    first = _record(conn, tree, project_id=project_id, task_id=task_id, epoch=7)
    second = _record(conn, tree, project_id=project_id, task_id=task_id, epoch=7)
    third = _record(conn, tree, project_id=project_id, task_id=task_id, epoch=8)

    assert len({first, second, third}) == 3
    rows = conn.execute(
        "SELECT id, task_id, epoch, commit_sha, status FROM code_graph_snapshots"
        " ORDER BY id").fetchall()
    assert [(row[0], row[1], row[2], row[4]) for row in rows] == [
        (first, task_id, 7, "valid"), (second, task_id, 7, "valid"),
        (third, task_id, 8, "valid")]
    assert all(row[3] == "deadbeef" for row in rows)


# --- the status mapping: one case per row of the table ------------------------


def test_a_missing_export_is_unavailable(conn, tmp_path):
    project_id, task_id = _seed(conn)
    missing = tmp_path / "no-such-export"
    snapshot_id = _record(conn, missing, project_id=project_id, task_id=task_id)

    stored = _stored(conn, snapshot_id)
    assert stored["status"] == "unavailable"
    assert str(missing) in stored["errors"]
    assert "does not exist" in stored["errors"]
    assert stored["document_bytes"] is None


def test_an_export_that_is_not_a_directory_is_unavailable(conn, tmp_path):
    """A path the export cannot be read from is `unavailable`, not a refusal.

    ``prescreen`` would refuse it too ("is not a directory"), and that is exactly
    why the caller tests the export itself first: a reason is not a status.
    """
    project_id, task_id = _seed(conn)
    path = tmp_path / "export.tar"
    path.write_text("not a tree\n", encoding="utf-8")
    snapshot_id = _record(conn, path, project_id=project_id, task_id=task_id)

    stored = _stored(conn, snapshot_id)
    assert stored["status"] == "unavailable"
    assert str(path) in stored["errors"]
    assert "not a directory" in stored["errors"]


def test_a_link_out_of_the_tree_is_refused_with_its_reason(conn, tmp_path):
    project_id, task_id = _seed(conn)
    tree = _linked_tree(tmp_path)
    snapshot_id = _record(conn, tree, project_id=project_id, task_id=task_id)

    stored = _stored(conn, snapshot_id)
    assert stored["status"] == "refused"
    assert "symbolic link" in stored["errors"]
    assert "passwd.py" in stored["errors"]
    assert str(tmp_path / "outside.txt") in stored["errors"]
    assert stored["document_bytes"] is None
    assert stored["summary"] == codegraph_store.zeroed_summary()


def test_a_tree_with_no_supported_source_is_absent(conn, tmp_path):
    project_id, task_id = _seed(conn)
    snapshot_id = _record(conn, _silent_tree(tmp_path),
                          project_id=project_id, task_id=task_id)

    stored = _stored(conn, snapshot_id)
    assert stored["status"] == "absent"
    assert stored["errors"] is None
    assert stored["document_bytes"] is None


def test_an_extraction_that_raises_is_invalid(conn, tmp_path, monkeypatch):
    project_id, task_id = _seed(conn)
    tree = _small_tree(tmp_path)

    def explode(exported):
        raise RuntimeError("the parser fell over")

    monkeypatch.setattr(codegraph, "extract", explode)
    snapshot_id = _record(conn, tree, project_id=project_id, task_id=task_id)

    stored = _stored(conn, snapshot_id)
    assert stored["status"] == "invalid"
    assert "RuntimeError" in stored["errors"]
    assert "the parser fell over" in stored["errors"]
    assert stored["document_bytes"] is None


def test_a_readable_tree_with_elements_is_valid(conn, tmp_path):
    project_id, task_id = _seed(conn)
    tree = _small_tree(tmp_path)
    snapshot_id = _record(conn, tree, project_id=project_id, task_id=task_id)

    stored = _stored(conn, snapshot_id)
    assert stored["status"] == "valid"
    assert stored["errors"] is None
    assert stored["summary"]["elements"] > 0
    assert stored["summary"]["relationships"] > 0


@pytest.mark.parametrize("fixture", ["valid", "silent", "linked", "invalid"])
def test_a_prescreen_reason_is_never_on_its_own_unavailable(conn, tmp_path,
                                                            monkeypatch, fixture):
    """The four readable-tree rows of the mapping, and the word they are not.

    A missing or unreadable export is the only `unavailable`; a reason from
    `prescreen` is a refusal with the reason stored, and a tree that yields no
    element stores **no** reason at all — so `errors` alone tells refused from
    absent, and neither is `unavailable`.
    """
    project_id, task_id = _seed(conn)
    builder_ = {"valid": _small_tree, "silent": _silent_tree,
                "linked": _linked_tree, "invalid": _small_tree}[fixture]
    tree = builder_(tmp_path)
    if fixture == "invalid":
        monkeypatch.setattr(codegraph, "extract",
                            lambda exported: (_ for _ in ()).throw(RuntimeError("x")))
    snapshot_id = _record(conn, tree, project_id=project_id, task_id=task_id)

    stored = _stored(conn, snapshot_id)
    assert stored["status"] != "unavailable"
    if fixture in ("linked", "invalid"):
        assert stored["errors"]
    else:
        assert stored["errors"] is None


def test_a_refusal_naming_a_non_utf8_path_is_still_recorded(conn, tmp_path):
    """The hostile tree the pre-screen exists for must still record its reason (F1).

    A name whose bytes are not valid UTF-8 arrives with a lone surrogate, and a
    ``text`` column cannot hold one: inserted unchanged, the reason raises
    ``UnicodeEncodeError`` and the claim records *nothing* for exactly the tree a
    refusal is meant to make visible. The store escapes the surrogate at the
    boundary, so the row lands, the status is the mapping's ``refused``, the
    reason is readable — the offending byte shown as ``\\xff`` — and there is no
    document to read.
    """
    project_id, task_id = _seed(conn)
    tree = _hostile_tree(tmp_path)
    reason = codegraph.prescreen(tree)
    assert reason is not None and "\udcff" in reason  # the condition under test

    snapshot_id = _record(conn, tree, project_id=project_id, task_id=task_id)
    stored = _stored(conn, snapshot_id)
    assert stored["status"] == "refused"
    assert "symbolic link" in stored["errors"]
    assert "bad" in stored["errors"] and ".py" in stored["errors"]
    assert "\\xff" in stored["errors"]
    assert codegraph_store.document(conn, snapshot_id) is None


def test_a_source_file_named_with_a_non_utf8_path_still_stores_its_document(conn,
                                                                           tmp_path):
    """The other half of F1: the document needs no escaping, and must not get any.

    An in-tree name the pre-screen accepts is an **element**, with the surrogate
    exactly as the filesystem reported it, and ``json.dumps`` escapes it into
    the ASCII that is stored — so the bytes stay valid UTF-8 and the name
    survives the round trip unchanged.
    """
    project_id, task_id = _seed(conn)
    tree = _hostile_source_tree(tmp_path)
    snapshot_id = _record(conn, tree, project_id=project_id, task_id=task_id)
    stored = _stored(conn, snapshot_id)

    assert stored["status"] == "valid"
    assert stored["errors"] is None
    document = codegraph_store.document(conn, snapshot_id)
    assert "m\udcffdule.py" in {element["source_file"]
                                 for element in document["elements"]}
    assert codegraph_store.serialise(document).decode("ascii")


# --- the document round-trips --------------------------------------------------


def test_the_document_round_trips_to_the_extraction_it_was_taken_from(conn, tmp_path):
    project_id, task_id = _seed(conn)
    tree = _small_tree(tmp_path)
    snapshot_id = _record(conn, tree, project_id=project_id, task_id=task_id)

    stored = _stored(conn, snapshot_id)
    raw = json.dumps(codegraph.extract(tree), sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    assert stored["document_bytes"] == len(raw)
    assert stored["document_sha256"] == hashlib.sha256(raw).hexdigest()
    assert codegraph_store.document(conn, snapshot_id) == codegraph.extract(tree)


def test_the_counts_are_the_document_tally(conn, tmp_path):
    project_id, task_id = _seed(conn)
    document = codegraph.extract(_small_tree(tmp_path))
    snapshot_id = _record(conn, _small_tree(tmp_path),
                          project_id=project_id, task_id=task_id)

    summary = _stored(conn, snapshot_id)["summary"]
    assert set(summary) == SUMMARY_KEYS
    assert summary["elements"] == len(document["elements"])
    assert summary["relationships"] == len(document["relationships"])
    assert summary["imports"] == sum(1 for item in document["relationships"]
                                     if item["relation"] == codegraph.IMPORTS)
    assert summary["calls"] == sum(1 for item in document["relationships"]
                                   if item["relation"] == codegraph.CALLS)
    assert summary["extracted"] == sum(1 for item in document["relationships"]
                                       if item["confidence"] == codegraph.EXTRACTED)
    assert summary["inferred"] == sum(1 for item in document["relationships"]
                                      if item["confidence"] == codegraph.INFERRED)


# --- the bytes are genuinely compressed ---------------------------------------


def test_the_bytes_are_genuinely_compressed_on_a_real_export(conn, export):
    """The inequality, on this repository's own export of HEAD.

    The exact totals are the fixture's, below, because HEAD moves with every
    commit; what this case asserts is durable — the stored column is less than
    half the document, the ratio is at least ten, the document read back is the
    one the row hashed, and a collapse of the extraction is caught by the floor.
    """
    project_id, task_id = _seed(conn)
    started = time.monotonic()
    snapshot_id = _record(conn, export["tree"], project_id=project_id,
                          task_id=task_id, commit=export["commit"])
    elapsed = time.monotonic() - started
    stored = _stored(conn, snapshot_id)

    assert stored["status"] == "valid"
    assert stored["document_bytes"] > 2 * stored["octet_length"]
    assert stored["octet_length"] < stored["document_bytes"] // 10
    assert stored["summary"]["bytes"] == stored["document_bytes"]
    assert stored["summary"]["elements"] > EXPORT_ELEMENT_FLOOR
    assert stored["document_bytes"] / stored["octet_length"] >= 10

    # the document read back is the one the row hashed: re-serialising it gives
    # the stored length and the stored sha256, without a second extraction.
    document = codegraph_store.document(conn, snapshot_id)
    raw = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
    assert len(raw) == stored["document_bytes"]
    assert hashlib.sha256(raw).hexdigest() == stored["document_sha256"]
    assert stored["summary"]["elements"] == len(document["elements"])
    assert stored["summary"]["relationships"] == len(document["relationships"])
    assert elapsed < 60


def test_the_committed_fixture_extracts_exactly_the_pinned_totals(conn):
    """The fixture's numbers, asserted exactly and forever (F3).

    ``tests/fixtures/codegraph/`` does not move when this repository commits, so
    every number the row records for it is a fact the test owns: the element and
    relationship counts and their two relations and two confidences, the
    document's uncompressed length, its gzip length and its sha256.
    """
    project_id, task_id = _seed(conn)
    assert codegraph.prescreen(FIXTURE) is None
    snapshot_id = _record(conn, FIXTURE, project_id=project_id, task_id=task_id)
    stored = _stored(conn, snapshot_id)

    assert stored["status"] == "valid"
    assert stored["errors"] is None
    expected = {key: FIXTURE_TOTALS[key] for key in SUMMARY_KEYS
                if key in FIXTURE_TOTALS}
    expected["bytes"] = FIXTURE_TOTALS["document_bytes"]
    assert stored["summary"] == expected
    assert stored["document_bytes"] == FIXTURE_TOTALS["document_bytes"]
    assert stored["octet_length"] == FIXTURE_TOTALS["gzip_bytes"]
    assert stored["document_sha256"] == FIXTURE_TOTALS["document_sha256"]

    # and the shape behind the numbers: five source files, one README.md that is
    # not one, one import per language and the call's own line.
    document = codegraph_store.document(conn, snapshot_id)
    assert document == codegraph.extract(FIXTURE)
    assert {element["source_file"] for element in document["elements"]} == FIXTURE_FILES
    assert [(item["via_file"], item["via_location"], item["relation"],
             item["confidence"]) for item in document["relationships"]] == [
        ("app.py", 3, "imports", "EXTRACTED"),
        ("app.py", 10, "calls", "INFERRED"),
        ("web/main.js", 1, "imports", "EXTRACTED")]


def test_recording_the_same_tree_twice_stores_the_same_bytes(conn):
    """The bytes are reproducible: no clock in the gzip header (F2).

    ``gzip.compress`` writes the current time into the header unless it is told
    not to, which would make two claims of one commit store two different blobs
    for one document. The two rows here must be byte-for-byte identical.
    """
    project_id, task_id = _seed(conn)
    first = _record(conn, FIXTURE, project_id=project_id, task_id=task_id, epoch=7)
    second = _record(conn, FIXTURE, project_id=project_id, task_id=task_id, epoch=8)
    blobs = [bytes(row[0]) for row in conn.execute(
        "SELECT document FROM code_graph_snapshots WHERE id IN (%s, %s) ORDER BY id",
        (first, second)).fetchall()]
    conn.commit()

    assert len(blobs) == 2 and blobs[0] == blobs[1]
    assert len(blobs[0]) == FIXTURE_TOTALS["gzip_bytes"]
    # the header's MTIME field is zero, so the blob names no time at all
    assert blobs[0][4:8] == b"\x00\x00\x00\x00"


def test_a_tampered_document_is_detectable_through_its_sha256(conn):
    """The committed fixture's own bytes, changed under their own row (F3)."""
    project_id, task_id = _seed(conn)
    snapshot_id = _record(conn, FIXTURE, project_id=project_id, task_id=task_id)
    stored = _stored(conn, snapshot_id)
    assert codegraph_store.document(conn, snapshot_id) is not None

    # A valid gzip of bytes of the **same length**: the recorded size still
    # agrees, so nothing but the sha256 can tell the document was changed.
    blob = conn.execute("SELECT document FROM code_graph_snapshots WHERE id = %s",
                        (snapshot_id,)).fetchone()[0]
    conn.commit()
    import gzip
    plain = bytearray(gzip.decompress(bytes(blob)))
    plain[10] ^= 0x20
    conn.execute("UPDATE code_graph_snapshots SET document = %s WHERE id = %s",
                 (gzip.compress(bytes(plain), 6), snapshot_id))
    conn.commit()

    with pytest.raises(codegraph_store.Tampered) as excinfo:
        codegraph_store.document(conn, snapshot_id)
    assert stored["document_sha256"] in str(excinfo.value)
    assert str(len(plain)) not in str(excinfo.value)

    # And bytes of another length are the size's own refusal, named as one.
    conn.execute("UPDATE code_graph_snapshots SET document = %s WHERE id = %s",
                 (gzip.compress(b"{}", 6), snapshot_id))
    conn.commit()
    with pytest.raises(codegraph_store.Tampered) as excinfo:
        codegraph_store.document(conn, snapshot_id)
    assert "does not" in str(excinfo.value) or "not the" in str(excinfo.value)


# --- the reads a surface uses --------------------------------------------------


def test_latest_is_the_newest_row_per_project(conn, tmp_path):
    first_project, first_task = _seed(conn, "one")
    second_project, second_task = _seed(conn, "two")
    third_project, _third_task = _seed(conn, "three")
    tree = _small_tree(tmp_path)

    older = _record(conn, tree, project_id=first_project, task_id=first_task, epoch=7)
    newer = _record(conn, tree, project_id=first_project, task_id=first_task, epoch=8)
    other = _record(conn, tree, project_id=second_project, task_id=second_task, epoch=7)

    assert codegraph_store.latest(conn, first_project)["id"] == newer
    assert codegraph_store.latest(conn, first_project)["epoch"] == 8
    assert codegraph_store.latest(conn, second_project)["id"] == other
    assert codegraph_store.latest(conn, third_project) is None
    # the read never carries the bytes: the panel and the Planner answer from
    # `summary`, and a decompression is `document`'s alone.
    assert "document" not in codegraph_store.latest(conn, first_project)
    assert older < newer


def test_for_task_is_scoped_by_task_and_epoch(conn, tmp_path):
    project_id, first_task = _seed(conn, "scope")
    second_task = conn.execute(
        "INSERT INTO tasks (project_id, title, acceptance, created_by, state)"
        " VALUES (%s, 'another', 'acceptance', 'tommy', 'parked') RETURNING id",
        (project_id,)).fetchone()[0]
    conn.commit()
    tree = _small_tree(tmp_path)

    seven = _record(conn, tree, project_id=project_id, task_id=first_task, epoch=7)
    eight = _record(conn, tree, project_id=project_id, task_id=first_task, epoch=8)
    other = _record(conn, tree, project_id=project_id, task_id=second_task, epoch=7)

    assert codegraph_store.for_task(conn, first_task, 7)["id"] == seven
    assert codegraph_store.for_task(conn, first_task, 8)["id"] == eight
    assert codegraph_store.for_task(conn, second_task, 7)["id"] == other
    assert codegraph_store.for_task(conn, first_task, 9) is None
    assert codegraph_store.for_task(conn, second_task, 8) is None
    assert "document" not in codegraph_store.for_task(conn, first_task, 7)


def test_a_non_valid_row_stores_no_document_and_a_zeroed_summary(conn, tmp_path):
    project_id, task_id = _seed(conn)
    snapshot_id = _record(conn, tmp_path / "gone", project_id=project_id,
                          task_id=task_id)
    row = conn.execute(
        "SELECT document, document_bytes, document_sha256, summary, errors"
        " FROM code_graph_snapshots WHERE id = %s", (snapshot_id,)).fetchone()
    conn.commit()
    assert row[0] is None and row[1] is None and row[2] is None
    assert row[3] == codegraph_store.zeroed_summary()
    assert row[4]
    # no bytes to read is not an error: the read answers None, and a row that
    # does not exist is the only thing that raises
    assert codegraph_store.document(conn, snapshot_id) is None
    with pytest.raises(LookupError):
        codegraph_store.document(conn, 10 ** 9)


# --- instrumentation ---------------------------------------------------


def test_a_snapshot_is_emitted_with_its_status_and_counts(conn, tmp_path, events):
    project_id, task_id = _seed(conn)
    snapshot_id = _record(conn, _small_tree(tmp_path), project_id=project_id,
                          task_id=task_id)

    emitted = [(component, fields) for component, kind, fields in events
               if kind == "codegraph.snapshot"]
    assert len(emitted) == 1
    component, fields = emitted[0]
    assert component == "codegraph.store"
    assert fields["status"] == "valid"
    assert fields["task"] == task_id
    assert fields["epoch"] == 7
    assert fields["snapshot"] == snapshot_id
    assert fields["elements"] > 0
    assert fields["bytes"] > 0


def test_an_emit_failure_never_raises_into_the_recorder(conn, tmp_path, monkeypatch):
    project_id, task_id = _seed(conn)

    def explode(*args, **kwargs):
        raise RuntimeError("the sink is broken")

    monkeypatch.setattr(codegraph_store.debuglog, "emit", explode)
    snapshot_id = _record(conn, _small_tree(tmp_path), project_id=project_id,
                          task_id=task_id)
    assert conn.execute("SELECT count(*) FROM code_graph_snapshots"
                        " WHERE id = %s", (snapshot_id,)).fetchone()[0] == 1


# --- the claim-side call (carry.py) -------------------------------------------


class _Checkout:
    """A checkout whose export is a directory the test hands it, counting calls."""

    def __init__(self, source):
        self.source = Path(source)
        self.exports = 0

    def export_tree(self, destination, ref="HEAD"):
        self.exports += 1
        shutil.copytree(self.source, destination, dirs_exist_ok=True)
        return destination


def _facts(conn, project_id, task_id, *, epoch=7, base="deadbeef"):
    return carry._Facts(
        task={"id": task_id}, project=SimpleNamespace(id=project_id), plan={},
        correlation={"project": project_id, "task": task_id, "epoch": epoch},
        connection=conn, database="db", base=base)


def _opt_in(conn, project_id, path=WORKSPACE):
    conn.execute("UPDATE projects SET architecture_enabled = true, architecture_path = %s"
                 " WHERE id = %s", (path, project_id))
    conn.commit()


def test_the_claim_takes_one_export_for_both_snapshots(conn, tmp_path):
    """The Architecture Snapshot and the Code-Graph Snapshot come from the same export, never a second."""
    project_id, task_id = _seed(conn)
    _opt_in(conn, project_id)
    checkout = _Checkout(_small_tree(tmp_path))

    facts = _facts(conn, project_id, task_id)
    carry._claim_snapshots(conn, facts, checkout)

    assert checkout.exports == 1
    assert facts.snapshot is not None and facts.snapshot["status"] == "absent"
    assert facts.codegraph and facts.codegraph["id"]
    assert conn.execute("SELECT count(*) FROM code_graph_snapshots").fetchone()[0] == 1


def test_the_claim_records_the_code_graph_without_an_architecture_opt_in(conn, tmp_path):
    project_id, task_id = _seed(conn)
    checkout = _Checkout(_small_tree(tmp_path))
    facts = _facts(conn, project_id, task_id)

    carry._claim_snapshots(conn, facts, checkout)

    assert facts.snapshot is None
    assert conn.execute("SELECT status FROM code_graph_snapshots").fetchone()[0] == "valid"


def test_a_raising_record_writes_no_row_and_emits_one_event(conn, tmp_path, monkeypatch,
                                                           events):
    project_id, task_id = _seed(conn)
    _opt_in(conn, project_id)
    checkout = _Checkout(_small_tree(tmp_path))
    facts = _facts(conn, project_id, task_id)

    def explode(*args, **kwargs):
        raise RuntimeError("the store is broken")

    monkeypatch.setattr(carry.codegraph_store, "record", explode)
    carry._claim_snapshots(conn, facts, checkout)  # never raises

    assert facts.codegraph is None
    assert conn.execute("SELECT count(*) FROM code_graph_snapshots").fetchone()[0] == 0
    emitted = [fields for _component, kind, fields in events
               if kind == "scheduler.snapshot_error"]
    assert len(emitted) == 1
    assert "the store is broken" in emitted[0]["error"]
    # the other snapshot is untouched by this one's failure
    assert facts.snapshot is not None
    assert conn.execute("SELECT count(*) FROM architecture_snapshots").fetchone()[0] == 1


# --- it decides nothing --------------------------------------


def _modules(root: Path) -> list:
    found = []
    for package in ("agentctl", "planner_panel"):
        for path in sorted((root / package).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            found.append(path)
    return found


def _module_name(path: Path, root: Path) -> str:
    parts = path.relative_to(root).with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _imported(node, module: str) -> set:
    """Every dotted name one import statement names, relative forms resolved."""
    package = module.rsplit(".", 1)[0] if module else ""
    found = set()
    if isinstance(node, ast.Import):
        found.update(alias.name for alias in node.names)
    elif isinstance(node, ast.ImportFrom):
        if node.level:
            parts = package.split(".") if package else []
            kept = len(parts) - (node.level - 1)
            parts = parts[:max(kept, 0)]
            base = ".".join([*parts, node.module] if node.module else parts)
        else:
            base = node.module or ""
        if base:
            found.add(base)
        for alias in node.names:
            found.add(f"{base}.{alias.name}" if base else alias.name)
    return found


def _importers(root: Path) -> dict:
    """Every module that imports ``agentctl.codegraph_store``, directly or from it."""
    found = {}
    for path in _modules(root):
        module = _module_name(path, root)
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"),
                         filename=str(path))
        for node in ast.walk(tree):
            if "agentctl.codegraph_store" in _imported(node, module):
                found[module] = path
    return found


def test_only_the_scheduler_imports_the_store():
    """The store is written by the Scheduler and read by a surface — nothing else.

    There are three surfaces, and all only read:
    the Planner's ``code_graph`` tool (``latest`` and ``document``), the
    Filing Hints of the Planner's filing tools (``agentctl/planner_hints.py``,
    the same two reads, for the test files that import or call the modules a
    Task changes) and the panel's ``GET /api/projects/<slug>/codegraph``
    (``latest``). None is a decision path — ``DECISION_MODULES`` below still
    names none of them.
    """
    found = _importers(REPO)
    assert set(found) == {"agentctl.carry", "agentctl.planner_hints",
                          "agentctl.planner_tools",
                          "planner_panel.routes.docs"}, sorted(found)


@pytest.mark.parametrize("relative", DECISION_MODULES)
def test_no_decision_path_names_the_store(relative):
    assert "codegraph_store" not in (REPO / relative).read_text(encoding="utf-8")


def test_only_the_recording_seam_of_the_scheduler_names_the_store():
    """Inside ``carry.py``, the store is reached by the claim seam and by nothing else.

    Every function of the Scheduler that decides something — a gate, a verdict, a
    retry, a state, a draft — is a different function, and none of them names it.
    """
    path = REPO / "agentctl" / "carry.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    holders = set()
    for node in ast.walk(tree):
        for child in ast.walk(node):
            if isinstance(child, ast.Name) and child.id == "codegraph_store":
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    holders.add(node.name)
                elif isinstance(node, ast.Module):
                    holders.add("<module>")
                break
    # "<module>" is the import line itself; `_codegraph_snapshot` records and
    # returns, and `_codegraph_document` is the one read of this execution's own
    # valid row: it returns the document to `_code_neighbourhood`,
    # which renders the briefing's text, and to
    # `_codegraph_findings`, which renders advisory
    # Findings. Every gate, verdict, retry, state and draft function is a
    # different function.
    assert holders == {"<module>", "_codegraph_snapshot",
                       "_codegraph_document"}, sorted(holders)


# --- the Scheduler's own path, in a database that has no table (Docker tier) ---

OWNER = "tommy"
REPO_NAME = "cg-demo"
DEFAULT_BRANCH = "main"
ACCEPTANCE = "python3 -m pytest -q -p no:cacheprovider --junitxml=$TOMSQUAD_JUNIT tests"
TEST_PATH = "tests/test_add.py"
TEST_SOURCE = ("def test_add():\n"
               "    import add\n"
               "    assert add.add(1, 2) == 3\n")
IMPL_PATH = "add.py"
IMPL_SOURCE = "def add(a, b):\n    return a + b\n"
NOTE = "Added add() and the test that covers it.\n"
STAGES = [
    {"type": "test", "workers": [{"profile": "testwriter", "paths": ["tests/"]}]},
    {"type": "implementation",
     "workers": [{"profile": "implementer-small", "paths": [IMPL_PATH]}]},
    {"type": "report", "workers": [{"profile": "reporter", "paths": []}]},
]


def _database_dsn(fresh_db: str, name: str) -> str:
    head, _slash, _db = fresh_db.rpartition("/")
    return f"{head}/{name}"


@pytest.fixture
def without_the_table(fresh_db):
    """A throwaway database of this test's own: migrated, then the table dropped."""
    owner = psycopg.connect(fresh_db, autocommit=True)
    name = f"tomsquad_codegraph_{uuid.uuid4().hex[:8]}"
    try:
        owner.execute(f'CREATE DATABASE "{name}"')
    finally:
        owner.close()
    try:
        connection = psycopg.connect(_database_dsn(fresh_db, name))
        try:
            db.migrate(connection)
            connection.commit()
            assert connection.execute(
                "SELECT to_regclass('public.code_graph_snapshots')"
            ).fetchone()[0] is not None
            connection.execute("DROP TABLE code_graph_snapshots")
            connection.commit()
        finally:
            connection.close()
        yield _database_dsn(fresh_db, name)
    finally:
        drop = psycopg.connect(fresh_db, autocommit=True)
        try:
            drop.execute(f'DROP DATABASE IF EXISTS "{name}"')
        finally:
            drop.close()


@pytest.fixture
def forge_root(tmp_path):
    """``<root>/<owner>/<repo>.git``, seeded with a README."""
    root = tmp_path / "forge"
    remote = root / OWNER / f"{REPO_NAME}.git"
    remote.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "--bare", "-b", DEFAULT_BRANCH, str(remote)],
                   capture_output=True, check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(remote), str(seed)],
                   capture_output=True, check=True)
    (seed / "README.md").write_text("hello\n", encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("-c", "user.email=seed@localhost", "-c", "user.name=seed",
         "commit", "-m", "seed", cwd=seed)
    _git("push", "origin", DEFAULT_BRANCH, cwd=seed)
    return root


class FakeForgejo:
    """An in-memory ``ForgejoClient``; the point is the pull request it opens."""

    def __init__(self):
        self.pulls = []
        self.created = []

    def find_open_pull(self, owner, repo, head):
        return None

    def create_pull(self, owner, repo, *, base, head, title, body):
        number = len(self.pulls) + 1
        pull = {"number": number, "state": "open", "title": title, "body": body,
                "head": {"ref": head}, "base": {"ref": base},
                "html_url": f"http://forge.test/{owner}/{repo}/pulls/{number}"}
        self.pulls.append(pull)
        self.created.append(pull)
        return pull

    def edit_pull(self, owner, repo, number, **fields):
        return self.pulls[number - 1]

    def get_pull(self, owner, repo, number):
        return self.pulls[number - 1]


def _responder(files):
    """A scripted Worker: write ``files[stage]``, then stop."""

    def respond(request):
        messages = request.get("messages") or []
        stage = _stage_of(messages)
        used = sum(1 for message in messages if message.get("role") == "tool")
        if used > 0:
            return {"content": "done"}
        writes = files.get(stage) or []
        if not writes:
            return {"content": "nothing to do"}
        return {"tool_calls": [{"name": "write_file",
                                "arguments": {"path": path, "content": content}}
                               for path, content in writes]}
    return respond


def _stage_of(messages):
    for message in messages:
        if message.get("role") != "user":
            continue
        text = message.get("content") or ""
        if "Your tests must fail now" in text:
            return "test"
        if "Make the tests pass without changing them" in text:
            return "implementation"
        if ".tomsquad/facts.md" in text:
            return "report"
    return None


@pytest.fixture
def model_server():
    servers = []

    def start(files):
        fake = FakeModel(_responder(files))
        url = fake.start()
        servers.append(fake)
        return fake, url

    yield start
    for fake in servers:
        fake.stop()


def _make_project(conn, slug="demo") -> int:
    projects.sync_projects(conn, [{
        "slug": slug, "owner": OWNER, "repo": REPO_NAME,
        "default_branch": DEFAULT_BRANCH, "concurrency_limit": 1,
        "worker_image": None, "protected_paths": [],
        "docs": {"enabled": False, "directory": "docs"},
        "architecture": {"enabled": False, "path": None},
    }])
    return conn.execute("SELECT id FROM projects WHERE slug = %s", (slug,)).fetchone()[0]


def _project_row(conn, project_id):
    row = conn.execute(
        "SELECT id, slug, owner, repo, default_branch, concurrency_limit,"
        " worker_image, protected_paths FROM projects WHERE id = %s",
        (project_id,)).fetchone()
    return builder.Project(id=row[0], slug=row[1], owner=row[2], repo=row[3],
                           default_branch=row[4], concurrency_limit=row[5],
                           worker_image=row[6], protected_paths=tuple(row[7] or ()))


def _task(conn, slug="demo") -> int:
    task_id = conn.execute(
        "SELECT tomsquad_create_parked_task(%s, 'add a function', 'a goal', %s,"
        " %s::jsonb, 0, 'planner')",
        (slug, ACCEPTANCE, json.dumps(STAGES))).fetchone()[0]
    queue.approve(conn, task_id, "panel")
    conn.execute("SELECT tomsquad_release(%s, 'panel')", (task_id,))
    conn.commit()
    return task_id


def _deps(forge_root, tmp_path, model_url, forge):
    return carry.Deps(
        engine=config.EngineSettings(),
        forge=forge,
        model=ModelClient(config.ModelSettings(
            base_url=model_url, model_id="fake-model", api_key=None)),
        model_id="fake-model",
        git_user="tomsquad-bot",
        git_token="bot-token",
        forge_url=str(forge_root),
        root=tmp_path / "checkouts",
        paused=lambda project_id: False,
        clock=time.monotonic,
    )


@requires_docker
def test_the_scheduler_reaches_reviewing_without_the_table(
        without_the_table, forge_root, tmp_path, image, model_server, events):
    """Advisory only, proved by taking the table away from a real green Task.

    A database of this test's own is migrated and then has
    ``code_graph_snapshots`` **dropped**. The Scheduler claims a Task and drives
    it through its three Stages to ``reviewing``, its pull request open and not a
    draft — the same path ``tests/test_carry.py`` asserts — while the snapshot's
    own failure is one ``scheduler.snapshot_error`` event and no row. If anything
    that decides a claim, a gate, a retry, a state or a draft read the snapshot,
    this run could not reach the same place.
    """
    conn = psycopg.connect(without_the_table)
    try:
        project_id = _make_project(conn)
        project = _project_row(conn, project_id)
        task_id = _task(conn)
        _, model_url = model_server({
            "test": [(TEST_PATH, TEST_SOURCE)],
            "implementation": [(IMPL_PATH, IMPL_SOURCE)],
            "report": [(".tomsquad/note.md", NOTE)],
        })
        forge = FakeForgejo()
        deps = _deps(forge_root, tmp_path, model_url, forge)
        assert conn.execute(
            "SELECT to_regclass('public.code_graph_snapshots')").fetchone()[0] is None

        claim = queue.claim(conn, project_id, "tester-1", 300, 1)
        assert carry.carry(conn, claim, project, deps) == "reviewing"

        row = conn.execute(
            "SELECT state, pr_number FROM tasks WHERE id = %s", (task_id,)).fetchone()
        assert row[0] == "reviewing"
        assert row[1] == 1
        assert len(forge.created) == 1
        assert not forge.created[0]["title"].startswith("WIP: ")
        assert NOTE.strip() in forge.created[0]["body"]
        attempts = conn.execute(
            "SELECT count(*) FROM attempts WHERE task_id = %s AND epoch = %s",
            (task_id, claim.epoch)).fetchone()[0]
        assert attempts == 3
        # the snapshot's own failure is a fact about a fact: one event for the
        # claim, naming the table it could not write, and no row to read
        failures = [fields for _component, kind, fields in events
                    if kind == "scheduler.snapshot_error"]
        assert len(failures) == 1, failures
        assert "UndefinedTable" in failures[0]["error"]
        assert failures[0]["task"] == task_id
    finally:
        conn.close()
