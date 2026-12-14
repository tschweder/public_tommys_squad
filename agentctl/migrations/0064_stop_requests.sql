-- 0064_stop_requests.sql — the human stops a running Task at its next Worker boundary.
--
-- A Task in `claimed` or `building` could not be ended by anyone: `cancel`
-- refuses it, and a pause only holds it at the next Worker boundary, so the
-- human who resumes pays for the next attempt. Now the human files a stop
-- request, bound to the claim epoch the human saw; the Scheduler reads it at
-- the next Worker boundary — never in the middle of a Worker's turn — and ends
-- that Task Execution: the Task is `cancelled`, with no pull request, and the
-- execution's Evidence Package is sealed with who stopped it before which
-- Worker. The attempt that would have run is recorded as an infrastructure
-- outcome, never a model failure.
--
-- Three things here: the table every request is written to, granted or not;
-- the human's function that files one; and the lifecycle edges the builder
-- may take only when such a request exists.

-- 1. The requests ---------------------------------------------------------------
--
-- One row per request the human made, the refused ones included: the table is
-- the audit. `epoch` is the execution the human asked to stop; `state_seen`
-- and `epoch_seen` are the Task as the function found it. A request is
-- `granted` when the Task was claimed or building under that very epoch and no
-- request for it was standing; otherwise `reason` says why it does nothing.
-- The builder writes the three `honoured_*` columns, once, when it ends the
-- execution — and nothing else.

CREATE TABLE stop_requests (
    id bigserial PRIMARY KEY,
    task_id bigint NOT NULL REFERENCES tasks ON DELETE CASCADE,
    epoch bigint NOT NULL,
    requested_by text NOT NULL,
    requested_at timestamptz NOT NULL DEFAULT now(),
    state_seen text NOT NULL,
    epoch_seen bigint NOT NULL,
    granted boolean NOT NULL,
    reason text,
    honoured_at timestamptz,
    honoured_before text,
    honoured_attempt bigint REFERENCES attempts ON DELETE SET NULL,
    CHECK (granted OR reason IS NOT NULL),
    CHECK (granted OR honoured_at IS NULL)
);

-- At most one granted request per Task Execution: asking twice is asking once.
CREATE UNIQUE INDEX stop_requests_one_per_execution
    ON stop_requests (task_id, epoch) WHERE granted;

-- 2. The human's function ---------------------------------------------------------
--
-- The id of the granted request that stands for this execution — the new one,
-- or the one already standing — or NULL when the request does nothing: the
-- Task is not claimed or building, or it is, under another epoch than the one
-- the human asked about. Every call writes its row.

CREATE FUNCTION tomsquad_request_stop(task bigint, asked_epoch bigint, actor text)
RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    found_state text;
    found_epoch bigint;
    standing bigint;
    request bigint;
BEGIN
    SELECT state, claim_epoch INTO found_state, found_epoch
        FROM tasks WHERE id = task FOR UPDATE;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    IF found_state NOT IN ('claimed', 'building') THEN
        INSERT INTO stop_requests (task_id, epoch, requested_by, state_seen,
                                   epoch_seen, granted, reason)
            VALUES (task, asked_epoch, actor, found_state, found_epoch, false,
                    'Task ' || task || ' is ' || found_state);
        RETURN NULL;
    END IF;
    IF found_epoch IS DISTINCT FROM asked_epoch THEN
        INSERT INTO stop_requests (task_id, epoch, requested_by, state_seen,
                                   epoch_seen, granted, reason)
            VALUES (task, asked_epoch, actor, found_state, found_epoch, false,
                    'Task ' || task || ' runs execution e' || found_epoch
                    || ', not e' || asked_epoch);
        RETURN NULL;
    END IF;
    SELECT id INTO standing FROM stop_requests
        WHERE task_id = task AND epoch = asked_epoch AND granted;
    IF standing IS NOT NULL THEN
        INSERT INTO stop_requests (task_id, epoch, requested_by, state_seen,
                                   epoch_seen, granted, reason)
            VALUES (task, asked_epoch, actor, found_state, found_epoch, false,
                    'already requested (request ' || standing || ')');
        RETURN standing;
    END IF;
    INSERT INTO stop_requests (task_id, epoch, requested_by, state_seen,
                               epoch_seen, granted)
        VALUES (task, asked_epoch, actor, found_state, found_epoch, true)
        RETURNING id INTO request;
    RETURN request;
END;
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_request_stop(bigint, bigint, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_request_stop(bigint, bigint, text) TO tomsquad_panel;

-- The panel reads them for the Task view; the builder reads its own execution's
-- and marks the one it honoured. Nobody inserts but the function above, and
-- the Planner and an External Client have no part in it at all.
GRANT SELECT ON stop_requests TO tomsquad_panel, tomsquad_builder;
GRANT UPDATE (honoured_at, honoured_before, honoured_attempt)
    ON stop_requests TO tomsquad_builder;

-- 3. The lifecycle trigger: two builder edges, each behind a granted request -------
--
-- `claimed -> cancelled` and `building -> cancelled` are the builder's, and
-- only for an execution the human asked to stop: a granted request for the
-- Task's current epoch must exist, whoever performs the write. Everything else
-- is 0055's, byte for byte.

CREATE OR REPLACE FUNCTION tomsquad_tasks_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    human_pairs text[] := ARRAY[
        'parked->queued', 'failed->queued', 'parked->cancelled',
        'queued->cancelled', 'failed->cancelled', 'reviewing->cancelled',
        'needs_rebase->queued', 'needs_rebase->cancelled',
        'queued->parked', 'failed->parked', 'needs_rebase->parked'];
    builder_pairs text[] := ARRAY[
        'queued->claimed', 'claimed->building', 'building->reviewing',
        'building->failed', 'claimed->queued', 'building->queued',
        'claimed->failed', 'reviewing->done', 'reviewing->cancelled',
        'reviewing->needs_rebase', 'needs_rebase->reviewing',
        'needs_rebase->done', 'needs_rebase->cancelled'];
    stop_pairs text[] := ARRAY['claimed->cancelled', 'building->cancelled'];
    planner_pairs text[] := ARRAY['parked->cancelled'];
    pair text := OLD.state || '->' || NEW.state;
    is_superuser boolean;
    planner_withdrawal boolean;
    human_stop boolean;
BEGIN
    SELECT rolsuper INTO is_superuser FROM pg_roles WHERE rolname = current_user;
    planner_withdrawal := (
        pair = ANY (planner_pairs)
        AND session_user = 'tomsquad_planner'
        AND COALESCE(current_setting('tomsquad.planner_withdraw', true), '') = 'planner'
        AND OLD.created_by = 'planner');
    -- Nested, so no other role's write ever reads a table it cannot see.
    human_stop := false;
    IF pair = ANY (stop_pairs)
       AND (current_user = 'tomsquad_builder' OR is_superuser) THEN
        human_stop := EXISTS (SELECT 1 FROM stop_requests r
                              WHERE r.task_id = OLD.id AND r.epoch = OLD.claim_epoch
                                AND r.granted);
    END IF;
    IF NEW.state IS DISTINCT FROM OLD.state THEN
        IF NOT (
            (pair = ANY (human_pairs) AND (current_user = 'tomsquad_human' OR is_superuser))
            OR (pair = ANY (builder_pairs) AND (current_user = 'tomsquad_builder' OR is_superuser))
            OR planner_withdrawal
            OR human_stop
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
