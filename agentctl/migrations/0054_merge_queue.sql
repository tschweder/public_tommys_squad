-- 0054_merge_queue.sql — a proof is for one base commit; the merge queue renews it.
--
-- A Task in `reviewing` was proven on the commit its branch started from. The
-- default branch moves on — another Task is merged — and the proof says nothing
-- about the branch as it would merge now. The merge queue puts a reviewing
-- Task's branch onto the current default branch and runs every gate again,
-- with no model: either the pull request is proven on today's default branch,
-- or the Task moves to a state of its own, `needs_rebase`, with the reason.
-- The queue merges nothing. Merging stays the human's.
--
-- Three things change here: the state, the two human functions that may leave
-- it, and the table the requests wait in.

-- 1. The state ---------------------------------------------------------------

ALTER TABLE tasks DROP CONSTRAINT tasks_state_check;
ALTER TABLE tasks ADD CONSTRAINT tasks_state_check CHECK (state IN
    ('parked','queued','claimed','building','reviewing','needs_rebase','done',
     'failed','cancelled'));

-- 2. The lifecycle trigger: the edges of the new state, and nothing else --------
--
-- The builder moves a reviewing Task to `needs_rebase` and back (a later proof
-- that holds), and settles it like a reviewing one when its pull request is
-- merged or closed all the same. The human requeues it — a new execution, from
-- today's default branch — or cancels it. Everything else is 0023's, byte for
-- byte.

CREATE OR REPLACE FUNCTION tomsquad_tasks_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    human_pairs text[] := ARRAY[
        'parked->queued', 'failed->queued', 'parked->cancelled',
        'queued->cancelled', 'failed->cancelled', 'reviewing->cancelled',
        'needs_rebase->queued', 'needs_rebase->cancelled'];
    builder_pairs text[] := ARRAY[
        'queued->claimed', 'claimed->building', 'building->reviewing',
        'building->failed', 'claimed->queued', 'building->queued',
        'claimed->failed', 'reviewing->done', 'reviewing->cancelled',
        'reviewing->needs_rebase', 'needs_rebase->reviewing',
        'needs_rebase->done', 'needs_rebase->cancelled'];
    planner_pairs text[] := ARRAY['parked->cancelled'];
    pair text := OLD.state || '->' || NEW.state;
    is_superuser boolean;
    planner_withdrawal boolean;
BEGIN
    SELECT rolsuper INTO is_superuser FROM pg_roles WHERE rolname = current_user;
    planner_withdrawal := (
        pair = ANY (planner_pairs)
        AND session_user = 'tomsquad_planner'
        AND COALESCE(current_setting('tomsquad.planner_withdraw', true), '') = 'planner'
        AND OLD.created_by = 'planner');
    IF NEW.state IS DISTINCT FROM OLD.state THEN
        IF NOT (
            (pair = ANY (human_pairs) AND (current_user = 'tomsquad_human' OR is_superuser))
            OR (pair = ANY (builder_pairs) AND (current_user = 'tomsquad_builder' OR is_superuser))
            OR planner_withdrawal
        ) THEN
            RAISE EXCEPTION 'transition % -> % not allowed for %', OLD.state, NEW.state, current_user;
        END IF;
    END IF;
    NEW.updated_at := now();
    IF NEW.state = 'queued' AND OLD.state IN ('parked', 'failed', 'needs_rebase') THEN
        NEW.released_at := now();
    END IF;
    RETURN NEW;
END;
$$;

-- 3. The human's two ways out of it ---------------------------------------------

CREATE OR REPLACE FUNCTION tomsquad_requeue(task bigint, actor text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
    UPDATE tasks SET state = 'queued', claimed_by = NULL, lease_expires_at = NULL,
        failure_reason = NULL, reclaims = 0
    WHERE id = task AND state IN ('failed', 'needs_rebase');
    RETURN FOUND;
END;
$$;

CREATE OR REPLACE FUNCTION tomsquad_cancel(task bigint, actor text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
    UPDATE tasks SET state = 'cancelled'
    WHERE id = task AND state IN ('parked', 'queued', 'failed', 'reviewing',
                                  'needs_rebase');
    RETURN FOUND;
END;
$$;

-- 4. The queue --------------------------------------------------------------------
--
-- One row per request to prove a Task on the current default branch. The human
-- files it (through the panel's role); the builder takes the oldest queued one,
-- one at a time, so every proof is made against a default branch no other proof
-- is moving under it. `result` is `proven`, `current` (the branch already
-- starts from today's default branch), `needs_rebase` or `error`.

CREATE TABLE proof_requests (
    id bigserial PRIMARY KEY,
    task_id bigint NOT NULL REFERENCES tasks ON DELETE CASCADE,
    state text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'running', 'done')),
    requested_by text NOT NULL,
    requested_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    result text CHECK (result IN ('proven', 'current', 'needs_rebase', 'error')),
    detail text,
    base_sha text,
    head_sha text,
    package text,
    root text
);

CREATE INDEX proof_requests_open ON proof_requests (id) WHERE state <> 'done';

-- A request is filed for a Task whose pull request is open, and a Task has at
-- most one request waiting or running: asking twice is asking once. The id of
-- the request that now stands for the Task, or NULL when the Task is in no
-- state a proof could be made in.
CREATE FUNCTION tomsquad_request_proof(task bigint, actor text) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    request bigint;
BEGIN
    PERFORM 1 FROM tasks WHERE id = task AND state IN ('reviewing', 'needs_rebase')
        FOR UPDATE;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    SELECT id INTO request FROM proof_requests
        WHERE task_id = task AND state <> 'done' ORDER BY id LIMIT 1;
    IF request IS NOT NULL THEN
        RETURN request;
    END IF;
    INSERT INTO proof_requests (task_id, requested_by) VALUES (task, actor)
        RETURNING id INTO request;
    RETURN request;
END;
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_request_proof(bigint, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_request_proof(bigint, text) TO tomsquad_panel;

GRANT SELECT ON proof_requests TO tomsquad_panel, tomsquad_planner;
GRANT SELECT, UPDATE ON proof_requests TO tomsquad_builder;
