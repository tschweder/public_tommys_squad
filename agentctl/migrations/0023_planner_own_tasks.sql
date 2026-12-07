-- 0023_planner_own_tasks.sql — the Planner updates and withdraws
-- its own parked Tasks.
--
-- A Task the Planner filed with a wrong path could not be fixed: it filed a
-- second one and the human was left to clean up.
-- Two rights close that hole and nothing else: the Planner's
-- role may **update** and **withdraw** a parked Task it created itself, each
-- through its own function with a name (a right nobody holds is
-- the only lock that cannot be flipped, and the right to change another actor's
-- Task stays absent).
--
-- **No `GRANT` on a table is widened.** The Planner's role keeps the grants it
-- had: it may not `UPDATE` `tasks`, `task_stages` or `task_workers` at all, so a
-- stray statement still cannot move a Task or rewrite a plan. What it gains is
-- two `EXECUTE` grants on functions that carry their own rules.
--
-- **Ownership.** The two functions are
-- `SECURITY DEFINER`, and they are **not** given an `OWNER TO` clause: they run
-- as the migration's own owner, exactly as every function in
-- `0002_guard_and_roles.sql`, 0005, 0011, 0017 and 0018 does. The
-- functions cannot be owned by a NOLOGIN role for the reason `0017_lessons.sql` records: a
-- `SECURITY DEFINER` function owned by a role without the DML it performs cannot
-- run, and the Planner's role holds no `UPDATE` on `tasks` by design. The role
-- the functions are *for* is expressed where it matters — the `EXECUTE` grant at
-- the foot of this file — and `PUBLIC` keeps none (`PUBLIC` holds `EXECUTE` on
-- every new function until it is revoked).
--
-- **The two rules the functions read from the row, not from the caller.** Every
-- call refuses a Task whose `created_by` is not `planner` and a Task whose
-- `state` is not `parked`. Both are re-checked in the `WHERE` clause that writes,
-- so a Task that moves between the read and the write is not changed either —
-- which is what makes the refusal a refusal rather than a race.
--
-- **`withdraw` is the one state change the Planner's role owns.** The lifecycle
-- trigger in `0002_guard_and_roles.sql` admits `parked -> cancelled` for
-- `tomsquad_human` and for a superuser; on 2026-10-21 that table gained one
-- edge, `parked -> cancelled` by actor `planner`, and this file is where it is
-- written. The edge is admitted only when three things hold together: the
-- transaction carries the marker `tomsquad.planner_withdraw` with the value
-- `planner` (set by the withdrawal below and by nothing else), `session_user` is
-- the Planner's own role, and the Task's `created_by` is `planner`. The marker
-- alone would be a hole: `set_config` sets a value any role may set for itself,
-- and the **builder's** role is the one that may write `tasks.state`, so without
-- the session check a builder could forge the marker and cancel a Planner's
-- parked Task. A trigger's `current_user` cannot be the check instead: these
-- functions are `SECURITY DEFINER`, so `current_user` inside them is the owner.
-- The reason and the actor travel with the withdrawal, and `failure_reason` is
-- where the reason is kept — the same column the reconciler writes a `cancelled`
-- reason to, and the one the board shows.

-- 1. The Planner's update, and the plan it rewrites --------------------------
--
-- The plan is replaced as a whole: the Stages are deleted (their Workers go with
-- them, `task_workers` cascading on `task_stages`) and written again from the
-- `plan` argument, exactly as `tomsquad_create_parked_task` writes them. The
-- shape is checked here and the *meaning* is checked before the call — the
-- Planner's tool re-validates through `stages.plan_from_intent` and
-- `stages.validate_plan`, and this function refuses what no plan could be.
--
-- The parameters carry the contract's own names, and the ones a column shares a
-- name with are qualified by the function's name in the statements below. That
-- qualification is not decoration: measured, a bare `SET title = title` in a
-- plpgsql function with a parameter named `title` raises
-- `column reference "title" is ambiguous`.
CREATE FUNCTION tomsquad_planner_update_parked(
    task bigint, title text, body text, acceptance text, plan jsonb,
    priority int, actor text
) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    row_creator text;
    row_state text;
    stage jsonb;
    stage_ordinal int := 0;
    worker jsonb;
    worker_ordinal int;
    stage_id bigint;
BEGIN
    SELECT created_by, state INTO row_creator, row_state FROM tasks WHERE id = task;
    IF row_creator IS NULL THEN
        RAISE EXCEPTION 'Task % does not exist', task;
    END IF;
    IF row_creator <> 'planner' THEN
        RAISE EXCEPTION 'Task % was created by % and not by actor planner — the Planner may only change a parked Task it created itself', task, row_creator;
    END IF;
    IF row_state <> 'parked' THEN
        RAISE EXCEPTION 'Task % is % and not parked — the Planner may only change a parked Task it created itself', task, row_state;
    END IF;
    IF jsonb_typeof(plan) <> 'array' OR jsonb_array_length(plan) = 0 THEN
        RAISE EXCEPTION 'the plan must be a non-empty array of stages';
    END IF;

    UPDATE tasks SET
        title = tomsquad_planner_update_parked.title,
        body = tomsquad_planner_update_parked.body,
        acceptance = tomsquad_planner_update_parked.acceptance,
        priority = tomsquad_planner_update_parked.priority
    WHERE id = tomsquad_planner_update_parked.task
      AND state = 'parked' AND created_by = 'planner';
    IF NOT FOUND THEN
        RETURN false;
    END IF;

    DELETE FROM task_stages WHERE task_id = tomsquad_planner_update_parked.task;
    FOR stage IN SELECT * FROM jsonb_array_elements(plan) LOOP
        IF NOT (stage ? 'workers') OR jsonb_array_length(stage->'workers') = 0 THEN
            RAISE EXCEPTION 'every stage needs at least one worker';
        END IF;
        stage_ordinal := stage_ordinal + 1;
        INSERT INTO task_stages (task_id, ordinal, type)
        VALUES (task, stage_ordinal, stage->>'type')
        RETURNING id INTO stage_id;
        worker_ordinal := 0;
        FOR worker IN SELECT * FROM jsonb_array_elements(stage->'workers') LOOP
            worker_ordinal := worker_ordinal + 1;
            INSERT INTO task_workers (stage_id, ordinal, profile, paths)
            VALUES (
                stage_id,
                worker_ordinal,
                worker->>'profile',
                COALESCE(
                    (SELECT array_agg(value::text) FROM jsonb_array_elements_text(worker->'paths')),
                    '{}'::text[]
                )
            );
        END LOOP;
    END LOOP;
    RETURN true;
END;
$$;

-- 2. The Planner's withdrawal, and the one edge the trigger admits -----------

CREATE FUNCTION tomsquad_planner_withdraw(task bigint, reason text, actor text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    row_creator text;
    row_state text;
    withdrawn boolean;
BEGIN
    SELECT created_by, state INTO row_creator, row_state FROM tasks WHERE id = task;
    IF row_creator IS NULL THEN
        RAISE EXCEPTION 'Task % does not exist', task;
    END IF;
    IF row_creator <> 'planner' THEN
        RAISE EXCEPTION 'Task % was created by % and not by actor planner — the Planner may only withdraw a parked Task it created itself', task, row_creator;
    END IF;
    IF row_state <> 'parked' THEN
        RAISE EXCEPTION 'Task % is % and not parked — the Planner may only withdraw a parked Task it created itself', task, row_state;
    END IF;

    -- The marker the trigger reads, armed for exactly the one statement below
    -- and disarmed again: `actor` is the value the trigger admits the pair for,
    -- and the tool always passes `planner` (the Planner's own door).
    PERFORM set_config('tomsquad.planner_withdraw', actor, true);
    UPDATE tasks SET state = 'cancelled', failure_reason = reason
    WHERE id = tomsquad_planner_withdraw.task
      AND state = 'parked' AND created_by = 'planner';
    withdrawn := FOUND;
    PERFORM set_config('tomsquad.planner_withdraw', '', true);
    RETURN withdrawn;
END;
$$;

-- 3. The lifecycle trigger: one new edge, and nothing else -------------------
--
-- `tomsquad_tasks_guard` keeps its two lists byte for byte — a human pair for
-- `tomsquad_human`, a builder pair for `tomsquad_builder` — and gains the
-- Planner's one pair behind its own branch. Nothing else about the guard moves:
-- `updated_at`, `released_at` and the refusal message are what 0002 wrote.

CREATE OR REPLACE FUNCTION tomsquad_tasks_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    human_pairs text[] := ARRAY[
        'parked->queued', 'failed->queued', 'parked->cancelled',
        'queued->cancelled', 'failed->cancelled', 'reviewing->cancelled'];
    builder_pairs text[] := ARRAY[
        'queued->claimed', 'claimed->building', 'building->reviewing',
        'building->failed', 'claimed->queued', 'building->queued',
        'claimed->failed', 'reviewing->done', 'reviewing->cancelled'];
    -- The one state change the Planner's role owns, and the actor it is
    -- owned for. The marker is set by `tomsquad_planner_withdraw` and by nothing
    -- else; `session_user` is what makes the pair unforgeable, because the
    -- builder's role may write `tasks.state` and may set any marker for itself.
    -- The marker is read with `COALESCE`: an unset custom setting is NULL, and
    -- `NOT (FALSE OR FALSE OR NULL)` is NULL, which an `IF` lets through — a
    -- guard must answer true or false and never "unknown".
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
    IF NEW.state = 'queued' AND OLD.state IN ('parked', 'failed') THEN
        NEW.released_at := now();
    END IF;
    RETURN NEW;
END;
$$;

-- 4. The two functions are the Planner's role's alone ------------------------

REVOKE EXECUTE ON FUNCTION tomsquad_planner_update_parked(bigint, text, text, text, jsonb, int, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION tomsquad_planner_withdraw(bigint, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_planner_update_parked(bigint, text, text, text, jsonb, int, text) TO tomsquad_planner;
GRANT EXECUTE ON FUNCTION tomsquad_planner_withdraw(bigint, text, text) TO tomsquad_planner;
