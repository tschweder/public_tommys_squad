-- 0024_project_outlines.sql — the Project Outline.
--
-- A Target Project's structure at one commit of its default branch, rendered by
-- the builder with no model and read by the Planner. The outline holds no file
-- body: it is paths and sizes, top-level names, the test layout, manifest names,
-- scripts and dependency names, and the HTTP routes fixed line patterns find
-- (agentctl/outline.py).
--
-- The builder renders one row for every new default-branch head and keeps the
-- rows as an insert-only record of what that commit held. The Planner
-- reads the latest one through its own board tool, capped, under the untrusted
-- text header; the panel may read them too. No role may change or remove a row,
-- because the record belongs to the commit it was taken from.

-- 1. The outlines --------------------------------------------------------------

-- `body` is the rendered outline as JSON; `bytes` is the text form's own size,
-- recorded beside it so the panel and the Planner can say how large it is
-- without rendering it again.
CREATE TABLE project_outlines (
    id bigserial PRIMARY KEY,
    project_id bigint NOT NULL REFERENCES projects ON DELETE CASCADE,
    commit_sha text NOT NULL,
    rendered_at timestamptz NOT NULL DEFAULT now(),
    body jsonb NOT NULL,
    bytes int NOT NULL
);

-- 2. Privileges ----------------------------------------------------------------

-- The builder renders and records an outline: one insert per new head, and the
-- reads it needs to decide whether a head is already recorded. It may never
-- change or remove a row. PostgreSQL needs USAGE on the sequence for the insert
-- to take an id.
GRANT SELECT, INSERT ON project_outlines TO tomsquad_builder;
GRANT USAGE ON SEQUENCE project_outlines_id_seq TO tomsquad_builder;

-- The panel shows an outline and the Planner reads it through its board tool.
-- Both are read-only here, as everywhere else in the seam.
GRANT SELECT ON project_outlines TO tomsquad_panel, tomsquad_planner;
