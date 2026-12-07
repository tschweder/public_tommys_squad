-- 0047_task_skills.sql — the approved skills a Task carries.
--
-- Without this column a Task cannot say which approved skills it needs: the
-- briefing injects **every** active Worker skill for its project and Stage
-- type, so two Tasks of one Stage type receive the same instructions
-- however different they are, and a project's guidance is bounded by the
-- briefing cap rather than by the Task. This migration makes the Task the unit
-- of choice: the Planner names the set when it files the Task, and the name must
-- be one the human approved, for the project or global, in a version that is
-- still active, declaring a Stage type this Task actually runs.
--
-- **The column.** `tasks.skills text[] NOT NULL DEFAULT '{}'` — a Task naming
-- none carries the empty list, and the briefing's loader reads that as the every-skill
-- rule unchanged. The order the Planner gave is the order stored; nothing sorts
-- it here.
--
-- **One function writes it, and it is the Planner's.** The Planner's role holds
-- no INSERT or UPDATE on `tasks`, so the column is written only
-- through a `SECURITY DEFINER` function: `tomsquad_planner_set_task_skills`.
-- It is deliberately a **separate** door from `tomsquad_create_parked_task` and
-- `tomsquad_planner_update_parked`: those keep their signatures byte for byte,
-- so no existing caller, grant or test moves, and a Task is written first and
-- pinned second in the tool's one transaction.
--
-- **The refusal is the function's, not the tool's.** `tomsquad_refuse_task_skills`
-- raises once, naming **every** problem in the Planner's own words — an unknown
-- name, an inactive approval, a Stage type the Task does not run — and
-- `tomsquad_planner_set_task_skills` calls it before writing. A Planner that
-- reaches the database directly instead of through `board_mcp` is refused with
-- the same sentences; the tool repeats the wording, the function is the lock.
--
-- **The cap is not here.** The cap bounds **one briefing** — the pinned
-- set — and not a whole project: the library may hold as many approved skills
-- as the human approves. Nothing in this file counts a project's skills.
--
-- Ownership: the helper functions are `SECURITY DEFINER`, `SET search_path =
-- pg_catalog, public`, and `EXECUTE` is revoked from `PUBLIC`. Only
-- `tomsquad_planner_set_task_skills` is granted, to `tomsquad_planner` alone.
--
-- Numbering: 0046 is the highest applied migration (0039 then 0043-0046 are
-- taken), so this is 0047. `agentctl/db.py`'s `EXPECTED_SCHEMA_VERSION` rises
-- from 46 to 47 with it.

ALTER TABLE tasks ADD COLUMN skills text[] NOT NULL DEFAULT '{}';

-- 1. The refusal: every problem, one message -----------------------------------

-- The three problems, in the words the tool also uses, so
-- a Planner reads one sentence for one mistake whichever door it used. A name
-- that appears both project-scoped and global is eligible if **any** matching
-- row is active, current and stage-matching: eligibility is a fact about the
-- name in this Task's scope, not about one row.
CREATE FUNCTION tomsquad_refuse_task_skills(
    p_project bigint, p_stage_types text[], p_names text[]
) RETURNS void
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_names text[] := COALESCE(p_names, '{}'::text[]);
    v_stages text[] := COALESCE(p_stage_types, '{}'::text[]);
    v_name text;
    v_seen text[] := '{}'::text[];
    v_known boolean;
    v_any_active boolean;
    v_any_stage boolean;
    v_problems text[] := '{}'::text[];
BEGIN
    FOREACH v_name IN ARRAY v_names LOOP
        IF v_name IS NULL OR btrim(v_name) = '' THEN
            v_problems := v_problems
                || format('a skill name must be a non-empty string, got %L', v_name);
            CONTINUE;
        END IF;
        v_name := btrim(v_name);
        IF v_name = ANY (v_seen) THEN
            v_problems := v_problems
                || format('skill %L is named twice', v_name);
            CONTINUE;
        END IF;
        v_seen := v_seen || v_name;

        SELECT count(*) > 0,
               count(*) FILTER (WHERE s.active AND s.current_version >= 1) > 0,
               count(*) FILTER (WHERE s.active AND s.current_version >= 1
                                  AND s.stages && v_stages) > 0
          INTO v_known, v_any_active, v_any_stage
          FROM skills s
         WHERE s.audience = 'worker'
           AND s.name = v_name
           AND (s.project_id IS NULL OR s.project_id = p_project);

        IF NOT v_known THEN
            v_problems := v_problems || format('unknown skill %L', v_name);
        ELSIF NOT v_any_active THEN
            v_problems := v_problems || format('skill %L is inactive', v_name);
        ELSIF NOT v_any_stage THEN
            v_problems := v_problems
                || format('skill %L declares no Stage this Task runs (%s)',
                          v_name, array_to_string(v_stages, ', '));
        END IF;
    END LOOP;

    IF array_length(v_problems, 1) > 0 THEN
        RAISE EXCEPTION '%', array_to_string(v_problems, '; ');
    END IF;
END;
$$;

-- 2. The Planner's own write ---------------------------------------------------

-- The Task must exist, be the Planner's own (created_by 'planner') and still be
-- parked — the same three cases `tomsquad_planner_update_parked` refuses. The
-- Stage types are read from the Task's own rows, so a code Task and a docs Task
-- are judged by the Stages they actually run and nothing is passed in twice.
CREATE FUNCTION tomsquad_planner_set_task_skills(
    task bigint, skill_names text[], actor text
) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    row_creator text;
    row_state text;
    row_project bigint;
    row_stages text[];
    changed boolean;
BEGIN
    SELECT created_by, state, project_id INTO row_creator, row_state, row_project
      FROM tasks WHERE id = task;
    IF row_creator IS NULL THEN
        RAISE EXCEPTION 'Task % does not exist', task;
    END IF;
    IF row_creator <> 'planner' THEN
        RAISE EXCEPTION 'Task % was created by % and not by actor planner — the Planner may only set the skills of a parked Task it created itself', task, row_creator;
    END IF;
    IF row_state <> 'parked' THEN
        RAISE EXCEPTION 'Task % is % and not parked — the Planner may only set the skills of a parked Task it created itself', task, row_state;
    END IF;

    SELECT COALESCE(array_agg(s.type ORDER BY s.ordinal), '{}'::text[])
      INTO row_stages
      FROM task_stages s WHERE s.task_id = task;

    PERFORM tomsquad_refuse_task_skills(row_project, row_stages, skill_names);

    UPDATE tasks SET skills = COALESCE(skill_names, '{}'::text[])
     WHERE id = task AND state = 'parked' AND created_by = 'planner';
    changed := FOUND;
    RETURN changed;
END;
$$;

-- 3. Privileges ----------------------------------------------------------------

REVOKE EXECUTE ON FUNCTION
    tomsquad_refuse_task_skills(bigint, text[], text[]) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION
    tomsquad_planner_set_task_skills(bigint, text[], text) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION
    tomsquad_planner_set_task_skills(bigint, text[], text) TO tomsquad_planner;