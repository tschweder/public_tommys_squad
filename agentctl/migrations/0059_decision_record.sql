-- 0059_decision_record.sql — the Decision Record.
--
-- A Target Project that opts in keeps one Markdown file in its own repository:
-- its decisions, each with a link to where the decision lives
-- (agentctl/decisions.py). Every agent is given the same text — a Worker in its
-- Task Briefing, read by the Scheduler at the commit the Task starts from; the
-- Planner in its system message, read from the row below.
--
-- 1. `projects.decisions_path` is the opt-in, cached from the project file like
--    every other key (agentctl/projects.py): the record's path in the
--    repository, or NULL for a project that keeps none.
--
-- 2. `decision_records` is what the builder read at a default-branch head: one
--    insert-only row per head of an opted-in project, written in the same pass
--    that renders the Project Outline (agentctl/outline_refresh.py). The Planner
--    holds no repository, so this row is how it reads the file. `body` is the
--    file's text for a valid record and empty otherwise; `facts` is everything
--    the read found beside it — the entries, their links, the broken and the
--    unlinked ones, and the reason of an invalid record.

ALTER TABLE projects ADD COLUMN decisions_path text;

CREATE TABLE decision_records (
    id bigserial PRIMARY KEY,
    project_id bigint NOT NULL REFERENCES projects ON DELETE CASCADE,
    commit_sha text NOT NULL,
    path text NOT NULL,
    status text NOT NULL CHECK (status IN ('valid', 'absent', 'invalid')),
    sha256 text,
    body text NOT NULL DEFAULT '',
    facts jsonb NOT NULL DEFAULT '{}',
    recorded_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX decision_records_latest ON decision_records (project_id, id DESC);

-- The builder records a row per head and reads the latest to know whether a
-- head is already recorded. It may never change or remove one.
GRANT SELECT, INSERT ON decision_records TO tomsquad_builder;
GRANT USAGE ON SEQUENCE decision_records_id_seq TO tomsquad_builder;

-- The panel shows the record and the Planner is briefed with it. Read-only.
GRANT SELECT ON decision_records TO tomsquad_panel, tomsquad_planner;
