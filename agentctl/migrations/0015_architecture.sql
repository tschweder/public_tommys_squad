-- 0015_architecture.sql — the Architecture Snapshot.
--
-- A Target Project may keep one C4 model in Structurizr DSL, written by its
-- human and read by the system, never written by it. The project
-- opts in through the `architecture` section of its project file,
-- and the bootstrap copies that opt-in into the `projects` cache beside the
-- `docs` columns 0006 added, so the builder, the panel and the Planner cannot
-- disagree about which workspace a project keeps.
--
-- At claim the Scheduler parses that workspace from its own export of the
-- Task's starting commit and records one row here: the commit, the DSL's
-- sha256, a status (valid, invalid, refused, absent or unavailable), the
-- normalised graph and the errors. **A snapshot decides nothing**:
-- no claim, gate, retry, state or draft status reads it, and a failed one is
-- only evidence, exactly as the repository map is. The failing status is
-- `unavailable`, distinct from `absent`: a service that is down
-- is a fact the panel and the Planner must be told rather than a crash.
--
-- Missing capability is the lock: the builder records snapshots;
-- the panel and the Planner only read them. No role may update or delete a
-- row — an insert-only record of what the starting commit held.

-- 1. The opt-in, on the project cache -----------------------------------------

ALTER TABLE projects ADD COLUMN architecture_enabled boolean NOT NULL DEFAULT false;
ALTER TABLE projects ADD COLUMN architecture_path text;

-- 2. The snapshots ------------------------------------------------------------

-- One row per claimed Task execution: the starting commit it was taken from,
-- the workspace text's hash, the status its tree earned and the normalised
-- graph. `dsl_sha256`, `graph` and `errors` are nullable because an absent
-- workspace has no text to hash and a valid one has no errors.
CREATE TABLE architecture_snapshots (
    id bigserial PRIMARY KEY,
    project_id bigint NOT NULL REFERENCES projects ON DELETE CASCADE,
    task_id bigint NOT NULL REFERENCES tasks ON DELETE CASCADE,
    epoch bigint NOT NULL,
    commit_sha text NOT NULL,
    dsl_sha256 text,
    status text NOT NULL CHECK (status IN
        ('valid', 'invalid', 'refused', 'absent', 'unavailable')),
    graph jsonb,
    errors text,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- 3. Privileges ---------------------------------------------------------------

-- The builder records a snapshot with one insert per claim; it reads them back
-- to render a briefing excerpt and a Finding. It may never
-- change or remove a row: the record belongs to the commit it was taken from.
-- PostgreSQL needs USAGE on the sequence too for the INSERT to take an id.
GRANT SELECT, INSERT ON architecture_snapshots TO tomsquad_builder;
GRANT USAGE ON SEQUENCE architecture_snapshots_id_seq TO tomsquad_builder;

-- The panel shows the latest snapshot and the Planner reads one
-- through its board tool. Both are read-only here, as everywhere else.
GRANT SELECT ON architecture_snapshots TO tomsquad_panel, tomsquad_planner;
