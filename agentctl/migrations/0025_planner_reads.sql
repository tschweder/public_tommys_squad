-- 0025_planner_reads.sql — the Planner's capped file reads.
--
-- The Project Outline gives the Planner a project's structure and no file body,
-- so its test paths and its Acceptance Command stayed a guess. The human chose
-- capped reads (2026-10-21): one file at a time, at most 16 KiB of text, at most
-- 20 per Planner session.
--
-- The Planner holds no repository, a checkout or a Forgejo token,
-- so a read is a **row**: the Planner inserts the request and waits, and the
-- builder answers it from a clean export of the commit the project's latest
-- Project Outline was rendered at — the same pattern as the endpoint probe.
-- A read decides nothing: no gate, Task state, branch or pull
-- request reads this table, and the row is never an input to a verdict.
--
-- **The grants are the lock.** The Planner may insert a request and read it
-- back, and may never write an answer; the builder may read every row and may
-- update the answer columns — ``state``, ``text``, ``refused`` and
-- ``answered_at`` — and nothing else, so the request itself is immutable to it,
-- and it may not ask for a read. No role may delete a row, because the row is
-- the record of what was asked and what came back.
--
-- ``commit_sha`` is not null: a read is always answered *at a commit*, and a
-- project with no Project Outline yet is refused by the Planner's own tool
-- before a row exists, rather than queued against no commit at all. ``session``
-- is nullable because the MCP door holds no session (``ToolContext.session`` is
-- ``None`` there); its reads share one bucket for the per-session cap.

CREATE TABLE planner_reads (
    id bigserial PRIMARY KEY,
    project_id bigint NOT NULL REFERENCES projects ON DELETE CASCADE,
    session text,
    path text NOT NULL,
    commit_sha text NOT NULL,
    state text NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'answered', 'refused')),
    text text,
    refused text,
    requested_at timestamptz NOT NULL DEFAULT now(),
    answered_at timestamptz
);

-- The Planner asks, and reads its own answer back. It may not write the answer
-- and may not change or remove the request: the request is the record.
GRANT SELECT, INSERT ON planner_reads TO tomsquad_planner;
GRANT USAGE ON SEQUENCE planner_reads_id_seq TO tomsquad_planner;

-- The builder answers: it reads the pending rows, and it updates the answer
-- columns and only those (the claim writes ``state``, which is one of them).
GRANT SELECT ON planner_reads TO tomsquad_builder;
GRANT UPDATE (state, text, refused, answered_at) ON planner_reads TO tomsquad_builder;
