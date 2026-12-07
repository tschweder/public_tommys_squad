-- 0002_guard_and_roles.sql — the lifecycle guard and the roles.
-- The transition table becomes a trigger; missing capability is the
-- lock. No passwords here: LOGIN is bootstrap's job.

-- 1. Roles, NOLOGIN, created only if missing ---------------------------------

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tomsquad_builder') THEN
        CREATE ROLE tomsquad_builder NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tomsquad_panel') THEN
        CREATE ROLE tomsquad_panel NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tomsquad_planner') THEN
        CREATE ROLE tomsquad_planner NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tomsquad_human') THEN
        CREATE ROLE tomsquad_human NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tomsquad_intake') THEN
        CREATE ROLE tomsquad_intake NOLOGIN;
    END IF;
END
$$;

-- 2. The tasks guard: the transition table, enforced --------------------------

CREATE FUNCTION tomsquad_tasks_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    human_pairs text[] := ARRAY[
        'parked->queued', 'failed->queued', 'parked->cancelled',
        'queued->cancelled', 'failed->cancelled', 'reviewing->cancelled'];
    builder_pairs text[] := ARRAY[
        'queued->claimed', 'claimed->building', 'building->reviewing',
        'building->failed', 'claimed->queued', 'building->queued',
        'claimed->failed', 'reviewing->done', 'reviewing->cancelled'];
    pair text := OLD.state || '->' || NEW.state;
    is_superuser boolean;
BEGIN
    SELECT rolsuper INTO is_superuser FROM pg_roles WHERE rolname = current_user;
    IF NEW.state IS DISTINCT FROM OLD.state THEN
        IF NOT (
            (pair = ANY (human_pairs) AND (current_user = 'tomsquad_human' OR is_superuser))
            OR (pair = ANY (builder_pairs) AND (current_user = 'tomsquad_builder' OR is_superuser))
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

CREATE TRIGGER tomsquad_tasks_guard_trigger
    BEFORE UPDATE ON tasks
    FOR EACH ROW EXECUTE FUNCTION tomsquad_tasks_guard();

-- 3. Only 'parked' may be inserted, by anyone who is not a superuser ----------

CREATE FUNCTION tomsquad_tasks_insert_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.state <> 'parked'
       AND NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = current_user AND rolsuper) THEN
        RAISE EXCEPTION 'only parked tasks may be inserted (got %)', NEW.state;
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER tomsquad_tasks_insert_guard_trigger
    BEFORE INSERT ON tasks
    FOR EACH ROW EXECUTE FUNCTION tomsquad_tasks_insert_guard();

-- 4. frozen_files are insert-only ---------------------------------------------

CREATE FUNCTION tomsquad_frozen_files_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION 'frozen_files are insert-only';
    END IF;
    -- TG_OP = 'DELETE': only a superuser may remove a frozen hash.
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = current_user AND rolsuper) THEN
        RAISE EXCEPTION 'frozen_files rows cannot be deleted by %', current_user;
    END IF;
    RETURN NULL;
END;
$$;

CREATE TRIGGER tomsquad_frozen_files_guard_trigger
    BEFORE UPDATE OR DELETE ON frozen_files
    FOR EACH ROW EXECUTE FUNCTION tomsquad_frozen_files_guard();

-- 5. The human and intake functions -------------------------------------------

CREATE FUNCTION tomsquad_release(task bigint, actor text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
    UPDATE tasks SET state = 'queued'
    WHERE id = task AND state = 'parked';
    RETURN FOUND;
END;
$$;

CREATE FUNCTION tomsquad_requeue(task bigint, actor text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
    UPDATE tasks SET state = 'queued', claimed_by = NULL, lease_expires_at = NULL,
        failure_reason = NULL, reclaims = 0
    WHERE id = task AND state = 'failed';
    RETURN FOUND;
END;
$$;

CREATE FUNCTION tomsquad_cancel(task bigint, actor text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
    UPDATE tasks SET state = 'cancelled'
    WHERE id = task AND state IN ('parked', 'queued', 'failed', 'reviewing');
    RETURN FOUND;
END;
$$;

CREATE FUNCTION tomsquad_create_parked_task(
    project_slug text, title text, body text, acceptance text,
    stages jsonb, priority int, actor text
) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    project bigint;
    task bigint;
    stage jsonb;
    stage_ordinal int := 0;
    worker jsonb;
    worker_ordinal int;
    stage_id bigint;
BEGIN
    SELECT id INTO project FROM projects WHERE slug = project_slug;
    IF project IS NULL THEN
        RAISE EXCEPTION 'unknown project %', project_slug;
    END IF;
    IF jsonb_typeof(stages) <> 'array' OR jsonb_array_length(stages) = 0 THEN
        RAISE EXCEPTION 'stages must be a non-empty array';
    END IF;

    INSERT INTO tasks (project_id, title, body, acceptance, priority, state, created_by)
    VALUES (project, title, body, acceptance, priority, 'parked', actor)
    RETURNING id INTO task;

    FOR stage IN SELECT * FROM jsonb_array_elements(stages) LOOP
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
    RETURN task;
END;
$$;

CREATE FUNCTION tomsquad_link_blocking(blocked bigint, blocker bigint, actor text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    blocked_project bigint;
    blocker_project bigint;
BEGIN
    SELECT project_id INTO blocked_project FROM tasks WHERE id = blocked;
    SELECT project_id INTO blocker_project FROM tasks WHERE id = blocker;
    IF blocked_project IS NULL OR blocker_project IS NULL THEN
        RAISE EXCEPTION 'task % or % does not exist', blocked, blocker;
    END IF;
    IF blocked_project <> blocker_project THEN
        RAISE EXCEPTION 'tasks % and % are in different projects', blocked, blocker;
    END IF;

    -- A link that would close a cycle (blocked depends on blocker): refuse.
    IF EXISTS (
        WITH RECURSIVE upstream(id) AS (
            SELECT d.blocker_id FROM task_dependencies d WHERE d.blocked_id = blocker
            UNION
            SELECT d.blocker_id FROM task_dependencies d
            JOIN upstream u ON d.blocked_id = u.id
        )
        SELECT 1 FROM upstream WHERE id = blocked
    ) THEN
        RAISE EXCEPTION 'linking % -> % would create a dependency cycle', blocked, blocker;
    END IF;

    INSERT INTO task_dependencies (blocker_id, blocked_id)
    VALUES (blocker, blocked)
    ON CONFLICT DO NOTHING;
    RETURN true;
END;
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_release(bigint, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION tomsquad_requeue(bigint, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION tomsquad_cancel(bigint, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION tomsquad_create_parked_task(text, text, text, text, jsonb, int, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION tomsquad_link_blocking(bigint, bigint, text) FROM PUBLIC;

-- 6. Grants --------------------------------------------------------------------

-- tomsquad_human: release, requeue, cancel through the guard.
GRANT SELECT, UPDATE ON tasks TO tomsquad_human;

-- tomsquad_intake: parked Tasks with Stages and Workers.
GRANT SELECT ON projects TO tomsquad_intake;
GRANT SELECT, INSERT ON tasks TO tomsquad_intake;
GRANT SELECT, INSERT ON task_stages, task_workers, task_dependencies TO tomsquad_intake;
GRANT USAGE ON SEQUENCE tasks_id_seq, task_stages_id_seq, task_workers_id_seq TO tomsquad_intake;

-- tomsquad_builder: reads everything, writes the build columns and its tables.
GRANT SELECT ON projects, tasks, task_stages, task_workers, task_dependencies,
    attempts, frozen_files, events, projection_state, builder_control, builder_status,
    schema_migrations TO tomsquad_builder;
GRANT SELECT ON workable_tasks TO tomsquad_builder;
GRANT UPDATE (state, claimed_by, claim_epoch, claimed_at, lease_expires_at, reclaims,
    branch, base_sha, head_sha, pr_number, pr_url, failure_reason)
    ON tasks TO tomsquad_builder;
GRANT INSERT, UPDATE ON attempts, projection_state, builder_status TO tomsquad_builder;
GRANT INSERT ON frozen_files, events TO tomsquad_builder;
GRANT USAGE ON SEQUENCE attempts_id_seq, events_id_seq TO tomsquad_builder;

-- tomsquad_panel: reads everything, drives the human functions, controls builders.
GRANT SELECT ON projects, tasks, task_stages, task_workers, task_dependencies,
    attempts, frozen_files, events, projection_state, builder_status, schema_migrations
    TO tomsquad_panel;
GRANT SELECT ON workable_tasks TO tomsquad_panel;
GRANT EXECUTE ON FUNCTION tomsquad_release(bigint, text),
    tomsquad_requeue(bigint, text), tomsquad_cancel(bigint, text) TO tomsquad_panel;
GRANT INSERT, UPDATE ON builder_control TO tomsquad_panel;
GRANT INSERT ON events TO tomsquad_panel;
GRANT USAGE ON SEQUENCE events_id_seq TO tomsquad_panel;

-- tomsquad_planner: reads its inputs, creates parked Tasks and links dependencies.
GRANT SELECT ON projects, tasks, task_stages, task_workers, task_dependencies, attempts
    TO tomsquad_planner;
GRANT SELECT ON workable_tasks TO tomsquad_planner;
GRANT EXECUTE ON FUNCTION tomsquad_create_parked_task(text, text, text, text, jsonb, int, text),
    tomsquad_link_blocking(bigint, bigint, text) TO tomsquad_planner;
GRANT INSERT ON events TO tomsquad_planner;
GRANT USAGE ON SEQUENCE events_id_seq TO tomsquad_planner;