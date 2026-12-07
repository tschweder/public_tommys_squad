-- 0022_planner_key.sql — the duplicate guard, and the session a
-- Planner Task came from.
--
-- Two things a retried Planner call needs and the queue did not hold: which
-- session filed a Task (`planner_session`; the session store arrives later
-- and this column decides nothing before it), and a short key the caller
-- chooses (`planner_key`) whose uniqueness inside one project is what makes a
-- repeat of the same call a question rather than a second Task.
-- This column is the second half of the lock whose first half the
-- `create_task` tool adds.
--
-- **The uniqueness is a partial unique index, not arithmetic in application
-- code.** A null key means "no guard", and any number of Tasks may carry one,
-- so the index covers only the rows where `planner_key IS NOT NULL`: the queue
-- is the lock, and the tool's own lookup is a courtesy that answers
-- with the Task already filed rather than a refusal.
--
-- **`tomsquad_create_parked_task` gains the two as trailing defaulted
-- arguments.** PostgreSQL identifies a function by its argument list, so adding
-- arguments would create a second function rather than replace the first, and a
-- seven-argument call would then be ambiguous between the old signature and
-- the new one's defaults. The old seven-argument signature is therefore dropped
-- and the new one created in its place, so every existing seven-argument
-- caller — the tests', the docs Tasks' and the public-source pass's — resolves to the
-- same function it always did, with the two new arguments defaulted to NULL.
-- The same two statements 0002 made about this function are made again about
-- its new signature, because `PUBLIC` holds `EXECUTE` on every function by
-- default: the Planner's role executes it and `PUBLIC` does not. No other role
-- gains or loses anything, and the two functions the Planner may execute are
-- still these two.

ALTER TABLE tasks ADD COLUMN planner_session text;
ALTER TABLE tasks ADD COLUMN planner_key text;

CREATE UNIQUE INDEX tasks_project_planner_key_key
    ON tasks (project_id, planner_key)
    WHERE planner_key IS NOT NULL;

DROP FUNCTION tomsquad_create_parked_task(text, text, text, text, jsonb, int, text);

CREATE FUNCTION tomsquad_create_parked_task(
    project_slug text, title text, body text, acceptance text,
    stages jsonb, priority int, actor text,
    planner_session text DEFAULT NULL, planner_key text DEFAULT NULL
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

    INSERT INTO tasks (project_id, title, body, acceptance, priority, state,
                       created_by, planner_session, planner_key)
    VALUES (project, title, body, acceptance, priority, 'parked', actor,
            planner_session, planner_key)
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

REVOKE EXECUTE ON FUNCTION tomsquad_create_parked_task(text, text, text, text, jsonb, int, text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_create_parked_task(text, text, text, text, jsonb, int, text, text, text) TO tomsquad_planner;