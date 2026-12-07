-- 0020_board_messages.sql — the Board Message store and the
-- External Client's own database role.
--
-- A Board Message is one row in the Queue's own database, whose column called
-- `author` says which side wrote it. Both sides read forward from the last id
-- they saw, so **no read receipt exists and therefore no UPDATE is granted to
-- anyone**: the store has an insert and a read and nothing else. There is no
-- read flag and no delivery column, because a column to update would be the
-- thing the missing grant exists to prevent.
--
-- **The client's authority is a capability that does not exist**. The
-- client's role is not the Planner's role and is not a flag on it: it is
-- granted the Agent Board's reads and one INSERT, and creating, linking,
-- releasing, requeueing, cancelling, updating and deleting are **not granted**
-- to it. The role is the second half of the lock and the tool profile
-- is the first.

-- 1. The role, NOLOGIN, created only if missing ------------------------------
--
-- Exactly as 0002 does it for the three service roles: LOGIN is the
-- bootstrap's job, which reads the password from `CLIENT_DB_PASSWORD`.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tomsquad_client') THEN
        CREATE ROLE tomsquad_client NOLOGIN;
    END IF;
END
$$;

-- 2. The table ---------------------------------------------------------------
--
-- `project_id` is nullable on purpose: the exchange is between a client and the
-- Planner, and a message that belongs to no project is a message about the
-- board itself. `author` is constrained to the two sides by name, and `body` is
-- bounded by a named CHECK so the database refuses an over-ceiling row rather
-- than trusting a caller to have measured it. The ceiling is counted in
-- **bytes** (`octet_length`), because the constant that names it is
-- `MAX_BODY_BYTES` — `agentctl/board_messages.py`'s — and the
-- database must not be the only bound.
CREATE TABLE board_messages (
    id bigserial PRIMARY KEY,
    project_id bigint REFERENCES projects ON DELETE CASCADE,
    author text NOT NULL
        CONSTRAINT board_messages_author_check CHECK (author IN ('client', 'planner')),
    body text NOT NULL
        CONSTRAINT board_messages_body_check CHECK (octet_length(body) <= 16384),
    created_at timestamptz NOT NULL DEFAULT now()
);

-- 3. The two sides append and read forward -----------------------------------
--
-- SELECT and INSERT for the client's role and the Planner's, and USAGE on the
-- sequence without which the INSERT cannot take an id. Neither side receives
-- UPDATE or DELETE: a message is evidence of what was said, and the two sides
-- read forward from the last id they saw rather than marking anything read.
GRANT SELECT, INSERT ON board_messages TO tomsquad_client, tomsquad_planner;
GRANT USAGE ON SEQUENCE board_messages_id_seq TO tomsquad_client, tomsquad_planner;

-- 4. The client's SELECT set is the Agent Board's read set, and nothing else --
--
-- The projects, the Tasks with their Stages, Workers and dependencies, the
-- attempts, the Architecture Snapshots, the lessons and the skill queue. Every
-- other table — the debug sink's events, the documentation rows, the replay
-- corpus, the skill proposals, the migration record — is not granted, so it
-- does not exist for an External Client. Where a table's inclusion was
-- arguable it was left out.
GRANT SELECT ON projects, tasks, task_stages, task_workers, task_dependencies,
    attempts, architecture_snapshots, lessons, skills, skill_suggestions
    TO tomsquad_client;

-- 5. No EXECUTE for the client, on anything ----------------------------------
--
-- The client may not create, link, release, requeue, cancel, propose a skill or
-- create a docs Task: every one of those is a function, and a function the
-- client may not execute is an order it cannot give. `PUBLIC` holds EXECUTE on
-- every function by default, and the migration that created each of these
-- revoked it exactly as 0002 does (0002, 0005, 0007, 0008, 0009); restating the
-- revoke here keeps the lock in the file a reader opens to look for it, and
-- leaves no window in which a later re-creation could hand the client a
-- capability. There is deliberately **no** SECURITY DEFINER wrapper anywhere
-- that would make one of these writes possible for it.
REVOKE EXECUTE ON FUNCTION tomsquad_release(bigint, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION tomsquad_requeue(bigint, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION tomsquad_cancel(bigint, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION
    tomsquad_create_parked_task(text, text, text, text, jsonb, int, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION tomsquad_link_blocking(bigint, bigint, text) FROM PUBLIC;

REVOKE EXECUTE ON FUNCTION
    tomsquad_raise_suggestion(text, text, text, text, text, jsonb, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION
    tomsquad_propose_skill(text, text, text, text[], text, bigint, text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION tomsquad_approve_skill(bigint, text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION tomsquad_reject_skill(bigint, text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION tomsquad_retire_skill(bigint, text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION tomsquad_dismiss_suggestion(bigint, text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION tomsquad_reopen(text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION
    tomsquad_human_propose_skill(text, text, text, text[], text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION
    tomsquad_record_verdict(bigint, text, bigint, text, text) FROM PUBLIC;

REVOKE EXECUTE ON FUNCTION
    tomsquad_create_docs_task(text, text, text, jsonb, int, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION
    tomsquad_human_create_docs_task(text, text, text, jsonb, int, text) FROM PUBLIC;
