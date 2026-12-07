-- 0051_code_graph.sql — the Code-Graph Snapshot.
--
-- A Target Project's code graph is computed in the builder
-- from its own export of a commit, with the standard library, and it is a
-- **fact beside** the human's architecture model rather than a replacement for
-- it. At claim the Scheduler extracts that graph from the same export the
-- Architecture Snapshot is taken from and records one row here: the commit, a
-- status, the document's gzip and the counts. **A snapshot decides nothing**:
-- no claim, gate, retry, state or draft status reads it,
-- and a status that is not
-- `valid` is evidence the panel and the briefing show rather than a failure
-- that stops anything.
--
-- The five statuses are the tree's, not a model's, and `agentctl/codegraph.py`
-- cannot tell them apart on its own: a refused tree, a tree with no supported
-- source and a path that is not a directory all extract to the empty document.
-- So the caller (`agentctl/codegraph_store.py`) tests the export itself before
-- it calls the pre-screen, and this CHECK is the second lock on that closed set.
--
-- **The document is gzip bytes, never jsonb.** Measured on this repository's own
-- `git archive HEAD` export on 2026-11-12: 8,354 elements and 13,344
-- relationships, 4,310,549 bytes as sorted compact JSON, and 239,822 bytes at
-- gzip level 6 — 18x, because 37.3 % of the raw bytes are node-id text repeated
-- between elements and relationships. A claim therefore costs about 240 KiB on
-- disk instead of 4.3 MiB in the row and in every read. `document_bytes` is the
-- **uncompressed** length and `document_sha256` the hash of the uncompressed
-- bytes, so a stored document can be proved to be the one that was measured; a
-- consumer that wants the graph decompresses it once, and the small `summary`
-- carries the counts the panel and the Planner answer from without
-- decompressing at all. A row whose status is not `valid` has no document: the
-- three document columns are NULL and `summary` is zeroed.
--
-- Missing capability is the lock: the builder records a snapshot with
-- one insert per claim; the panel shows the latest one and the Planner reads
-- one through its board tool, and both only read. No role may update or delete
-- a row — this is an insert-only record of what the starting commit held, the
-- grant shape `0015_architecture.sql` already gave its own snapshot.

CREATE TABLE code_graph_snapshots (
    id bigserial PRIMARY KEY,
    project_id bigint NOT NULL REFERENCES projects ON DELETE CASCADE,
    task_id bigint NOT NULL REFERENCES tasks ON DELETE CASCADE,
    epoch bigint NOT NULL,
    commit_sha text NOT NULL,
    status text NOT NULL CHECK (status IN
        ('valid', 'invalid', 'refused', 'absent', 'unavailable')),
    -- The gzip (level 6) of the graph document, and no row but a `valid` one has
    -- one. The length is the uncompressed one; the hash is of the uncompressed
    -- bytes.
    document bytea,
    document_bytes integer,
    document_sha256 text,
    -- What an extraction counted, so the panel and the Planner never decompress:
    -- elements, relationships, imports, calls, extracted, inferred and bytes. A
    -- status that extracted nothing carries the same keys, zeroed.
    summary jsonb NOT NULL,
    errors text,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Privileges. The builder records a snapshot and reads one back for the
-- briefing; the panel and the Planner only read. Nobody updates or deletes: the
-- record belongs to the commit it was taken from. PostgreSQL needs USAGE on the
-- sequence too for the INSERT to take an id. PUBLIC holds nothing at all, so
-- "no UPDATE and no DELETE" is true of every role that is not the table's own
-- owner.
REVOKE ALL ON code_graph_snapshots FROM PUBLIC;
GRANT SELECT, INSERT ON code_graph_snapshots TO tomsquad_builder;
GRANT USAGE ON SEQUENCE code_graph_snapshots_id_seq TO tomsquad_builder;
GRANT SELECT ON code_graph_snapshots TO tomsquad_panel, tomsquad_planner;
