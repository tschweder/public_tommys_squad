-- 0029_human_edit_parked.sql — the human's edit of a parked Task.
--
-- A parked Task a person wanted to fix could not be edited:
-- the human had to cancel it and let the Planner file it
-- again, or release a Task whose paths were wrong. Release, requeue and cancel
-- are the human's through the functions ``0002_guard_and_roles.sql`` wrote;
-- **edit** is the fourth, and it is the one that writes a Task's own fields and
-- its plan.
--
-- **The function is the human's, and the grant is the lock.** One
-- function with a name, ``tomsquad_edit_parked``, executable by the **panel's**
-- role and by no other: ``EXECUTE`` is revoked from ``PUBLIC`` (which holds it
-- on every new function until it is) and granted to ``tomsquad_panel`` alone —
-- the role the panel and the CLI both act under (``0002_guard_and_roles.sql``
-- grants both the three existing human functions). The builder's role and the
-- Planner's keep everything they held and gain nothing.
--
-- **Ownership.** The function is
-- ``SECURITY DEFINER`` and carries **no** ``OWNER TO`` clause: it runs as the
-- migration's own owner, exactly as every function in
-- ``0002_guard_and_roles.sql`` and 0023's two do. ``tomsquad_human`` cannot
-- own it for the reason ``0017_lessons.sql`` and ``0023_planner_own_tasks.sql``
-- record — a ``SECURITY DEFINER`` function owned by a role without the DML it
-- performs raises ``permission denied`` when it runs, and ``tomsquad_human``
-- holds ``UPDATE`` on ``tasks`` but no ``INSERT``/``DELETE`` on its Stages and
-- Workers, which the plan rewrite below needs. The role the function is *for*
-- is expressed where it matters, in the ``EXECUTE`` grant at the foot of this
-- file, and ``PUBLIC`` keeps none.
--
-- **The one rule the function reads from the row, not from the caller.** A Task
-- whose ``state`` is not ``parked`` is refused, and the refusal is re-checked in
-- the ``WHERE`` clause that writes, so a Task released between the read and the
-- write is not changed either. Who *filed* the Task is deliberately not checked:
-- the human edits what the Planner filed and what the intake door filed alike
-- (the panel is where the human's decisions live).
--
-- **The plan is replaced as a whole**, exactly as 0023's
-- ``tomsquad_planner_update_parked`` replaces it: the Stages are deleted (their
-- Workers cascade with them, ``task_workers`` receiving on ``task_stages``) and
-- written again from the ``plan`` argument. The shape is checked here and its
-- **meaning** is checked before the call — the panel's route re-validates
-- through ``stages.plan_from_intent`` and ``stages.validate_plan``, so this
-- function refuses only what no plan could be.
--
-- The parameters carry the contract's own names, and a column sharing a name
-- with one is qualified by the function's name below. That qualification is not
-- decoration: measured, a bare ``SET title = title`` in a plpgsql function with
-- a parameter named ``title`` raises ``column reference "title" is ambiguous``.

CREATE FUNCTION tomsquad_edit_parked(
    task bigint, title text, body text, acceptance text, plan jsonb,
    priority int, actor text
) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    row_state text;
    stage jsonb;
    stage_ordinal int := 0;
    worker jsonb;
    worker_ordinal int;
    stage_id bigint;
BEGIN
    SELECT state INTO row_state FROM tasks WHERE id = task;
    IF row_state IS NULL THEN
        RAISE EXCEPTION 'Task % does not exist', task;
    END IF;
    IF row_state <> 'parked' THEN
        RAISE EXCEPTION 'Task % is % and not parked — only a parked Task may be edited', task, row_state;
    END IF;
    IF jsonb_typeof(plan) <> 'array' OR jsonb_array_length(plan) = 0 THEN
        RAISE EXCEPTION 'the plan must be a non-empty array of stages';
    END IF;

    UPDATE tasks SET
        title = tomsquad_edit_parked.title,
        body = tomsquad_edit_parked.body,
        acceptance = tomsquad_edit_parked.acceptance,
        priority = tomsquad_edit_parked.priority
    WHERE id = tomsquad_edit_parked.task AND state = 'parked';
    IF NOT FOUND THEN
        RETURN false;
    END IF;

    DELETE FROM task_stages WHERE task_id = tomsquad_edit_parked.task;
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

-- The human's edit is the panel's, and nobody else's: revoked from PUBLIC (every
-- new function carries EXECUTE for PUBLIC until it is), granted to the panel's
-- own role. The builder's and the Planner's roles gain nothing, and
-- tests/test_edit_parked.py proves it by connecting as each of them.
REVOKE EXECUTE ON FUNCTION tomsquad_edit_parked(bigint, text, text, text, jsonb, int, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_edit_parked(bigint, text, text, text, jsonb, int, text) TO tomsquad_panel;
