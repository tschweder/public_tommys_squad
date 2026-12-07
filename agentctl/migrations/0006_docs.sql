-- 0006_docs.sql — documentation units and stamps.
--
-- A Target Project opts into maintained documentation through its project
-- file: the bootstrap copies `docs_enabled` and
-- `docs_dir` into the `projects` cache, and `doc_units` records each unit's
-- state so the panel can list what is stale and the Scheduler can upsert
-- what it flagged. The stamp itself is computed from a tree, never from Git
-- history (agentctl/pdocs.py) — this table caches the verdict, it is not the
-- verdict.
--
-- Missing capability is the lock, as everywhere else in this schema:
-- the builder, which recomputes and flags stamps, is the only role
-- that may write the rows; the panel and the Planner may only read them. No
-- role may write a unit's front matter — that text lives in the Target
-- Project's own repository and only the Scheduler writes it.

-- 1. The opt-in, on the project cache -----------------------------------------

-- A project that has not opted in keeps the default and gets nothing written
-- into its repository.
ALTER TABLE projects ADD COLUMN docs_enabled boolean NOT NULL DEFAULT false;
ALTER TABLE projects ADD COLUMN docs_dir text NOT NULL DEFAULT 'docs';

-- 2. The units ----------------------------------------------------------------

-- One row per documentation unit of a project: its path inside the project's
-- repository, the status the Scheduler last wrote, the Task that made it
-- stale, and the stamp it recorded. `stamp` is nullable: a unit that has
-- never been stamped is stale, and NULL says so rather than guessing a hash.
CREATE TABLE doc_units (
    project_id bigint NOT NULL REFERENCES projects ON DELETE CASCADE,
    path text NOT NULL,
    status text NOT NULL CHECK (status IN ('fresh', 'stale')),
    stale_since_task bigint REFERENCES tasks,
    stamp text,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (project_id, path)
);

-- 3. Privileges ----------------------------------------------------------------

-- The builder recomputes a unit's stamp from the tree and writes the verdict
-- with one upsert per (project, path) row.
--
-- It holds SELECT beside INSERT and UPDATE: PostgreSQL will not
-- accept either write without SELECT on the table — `INSERT ... ON CONFLICT
-- DO UPDATE` and an `UPDATE ... WHERE project_id = ...` both read the target
-- relation and are refused with `permission denied for table doc_units`
-- (verified against PostgreSQL 17). The panel
-- and the Planner are read-only, and no role may write a unit's front matter,
-- which lives in the Target Project's repository and is written only by the
-- Scheduler.
GRANT SELECT, INSERT, UPDATE ON doc_units TO tomsquad_builder;
GRANT SELECT ON doc_units TO tomsquad_panel, tomsquad_planner;
