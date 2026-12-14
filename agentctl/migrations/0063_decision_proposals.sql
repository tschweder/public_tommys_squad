-- 0063_decision_proposals.sql — the Planner proposes a Decision Record entry.
--
-- An entry got into a project's Decision Record only by the human's own commit
-- or by a `protected` Task, and a `protected` Task needs a green suite on the
-- base commit — so a project without tests took every entry by hand. In the bmd
-- comparison of 2026-12-13 the Planner wrote its proposed entries out in the
-- conversation and the human committed them himself.
--
-- A proposal is a **row the builder answers**, the pattern of the Planner's
-- reads (0025): the Planner inserts one entry — its heading, its text and the
-- path it links — and the builder appends it to the record on a branch of its
-- own, pushes that branch and opens a pull request with the Bot Account. No
-- Worker and no model touch it, and nothing here merges: the human accepts the
-- entry by merging the pull request in the forge, or declines it by closing it.
--
-- **The grants are the lock.** The Planner may insert the request columns and
-- read its rows back; it may never write an answer, so it can neither mark a
-- proposal opened nor name a pull request. The builder reads every row and
-- updates the answer columns and nothing else, so the entry itself is immutable
-- to it. The panel reads. No role deletes a row: it is the record of what was
-- proposed and what came of it.

CREATE TABLE decision_proposals (
    id bigserial PRIMARY KEY,
    project_id bigint NOT NULL REFERENCES projects ON DELETE CASCADE,
    session text,
    -- The record the proposal is for, and the commit its links were checked
    -- against when it was filed (the latest recorded default-branch head).
    path text NOT NULL,
    commit_sha text NOT NULL,
    title text NOT NULL,
    body text NOT NULL,
    link text NOT NULL,
    -- The entry exactly as the builder appends it.
    entry text NOT NULL,
    state text NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'opened', 'refused')),
    branch text,
    base_commit text,
    pr_number integer,
    pr_url text,
    refused text,
    requested_at timestamptz NOT NULL DEFAULT now(),
    answered_at timestamptz,
    CONSTRAINT decision_proposals_opened_names_its_pull
        CHECK (state <> 'opened' OR (pr_number IS NOT NULL AND branch IS NOT NULL)),
    CONSTRAINT decision_proposals_refused_says_why
        CHECK (state <> 'refused' OR refused IS NOT NULL)
);

CREATE INDEX decision_proposals_by_project ON decision_proposals (project_id, id DESC);

-- The Planner proposes, and reads its own answer back. It may not write the
-- answer and may not change or remove the request.
GRANT SELECT ON decision_proposals TO tomsquad_planner;
GRANT INSERT (project_id, session, path, commit_sha, title, body, link, entry)
    ON decision_proposals TO tomsquad_planner;
GRANT USAGE ON SEQUENCE decision_proposals_id_seq TO tomsquad_planner;

-- The builder answers: it reads the pending rows and writes the answer columns
-- and only those (the claim writes `state`, which is one of them).
GRANT SELECT ON decision_proposals TO tomsquad_builder;
GRANT UPDATE (state, branch, base_commit, pr_number, pr_url, refused, answered_at)
    ON decision_proposals TO tomsquad_builder;

-- The panel shows them beside the record. Read-only.
GRANT SELECT ON decision_proposals TO tomsquad_panel;
