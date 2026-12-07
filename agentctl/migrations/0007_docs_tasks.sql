-- 0007_docs_tasks.sql — docs Tasks.
--
-- A stale documentation unit is rewritten only when someone asks:
-- by a **docs Task**, whose `docs` Stage may change only the unit files it
-- names and which therefore cannot change code. This file adds the
-- Task kind, the table that records which units a docs Task names, and the two
-- functions that create one — the Planner's and the human's — and nothing
-- else. Neither function creates anything by itself, both leave the Task
-- `parked`, and no other code path in this repository creates a docs Task:
-- only the human releases it.
--
-- A docs Task has no Acceptance Command and no test Stage:
-- `acceptance` is the empty string and its Stages are `docs` and
-- `report`, built here. Nothing in this file writes a file: the units a docs
-- Task names live in this queue as rows, and the unit files themselves live in
-- the Target Project's repository, where only the Scheduler writes their front
-- matter.
--
-- Ownership: the functions are for `tomsquad_intake` and `tomsquad_human`,
-- but owning them would need INSERT on `tasks`,
-- `task_stages`, `task_workers` and `task_doc_units` for those roles, and the
-- roles this file grants are read-only outside the functions; a SECURITY
-- DEFINER function owned by a role without the DML it performs cannot work.
-- The functions therefore run as the migration's own owner, exactly as every
-- function in 0002 does and as those in 0005 do, and the role each one
-- is *for* is expressed where it matters: the EXECUTE grant, at the end.

-- 1. The Task kind ------------------------------------------------------------

-- Every Task that exists is a code Task; a docs Task says so. The default is
-- what keeps every existing row and every existing insert a code Task.
ALTER TABLE tasks ADD COLUMN kind text NOT NULL DEFAULT 'code'
    CHECK (kind IN ('code', 'docs'));

-- The `docs` Stage a docs Task runs: its Workers may change only
-- the one unit file each of them names.
ALTER TABLE task_stages DROP CONSTRAINT task_stages_type_check;
ALTER TABLE task_stages ADD CONSTRAINT task_stages_type_check
    CHECK (type IN ('test', 'implementation', 'report', 'docs'));

-- 2. The units a docs Task names ----------------------------------------------

-- One row per unit: its path inside the Target Project's repository, and the
-- globs the Task declared for it. `covers` NULL is not "no globs": it is the
-- Task saying "keep the globs the unit's own front matter already declares",
-- and a unit with neither is refused by the Scheduler's `docs` gate.
CREATE TABLE task_doc_units (
    task_id bigint NOT NULL REFERENCES tasks ON DELETE CASCADE,
    path text NOT NULL,
    covers text[],
    PRIMARY KEY (task_id, path)
);

-- 3. Creating one (the Planner's role) ----------------------------------------

-- The Planner's function: a parked docs Task of one `docs` Stage — one
-- `docwriter` Worker per unit, each naming exactly that unit — and one
-- `report` Stage. Everything it inserts is checked here, because this function
-- is the lock: the Planner's role holds no INSERT on any of these tables.
CREATE FUNCTION tomsquad_create_docs_task(
    project_slug text, title text, body text, units jsonb, priority int,
    actor text
) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_project_slug text := project_slug;
    v_title text := title;
    v_body text := body;
    v_units jsonb := units;
    v_priority int := COALESCE(priority, 0);
    v_actor text := actor;
    v_project bigint;
    v_docs_enabled boolean;
    v_docs_dir text;
    v_prefix text;
    v_task bigint;
    v_docs_stage bigint;
    v_report_stage bigint;
    v_unit jsonb;
    v_path text;
    v_covers text[];
    v_seen text[] := '{}'::text[];
    v_ordinal int := 0;
BEGIN
    IF v_title IS NULL OR btrim(v_title) = '' THEN
        RAISE EXCEPTION 'a docs Task needs a title';
    END IF;
    IF v_units IS NULL OR jsonb_typeof(v_units) <> 'array'
       OR jsonb_array_length(v_units) = 0 THEN
        RAISE EXCEPTION 'a docs Task names a non-empty array of units';
    END IF;

    SELECT p.id, p.docs_enabled, p.docs_dir
    INTO v_project, v_docs_enabled, v_docs_dir
    FROM projects p WHERE p.slug = v_project_slug;
    IF v_project IS NULL THEN
        RAISE EXCEPTION 'unknown project %', v_project_slug;
    END IF;
    IF NOT v_docs_enabled THEN
        RAISE EXCEPTION 'project % has not opted into documentation', v_project_slug;
    END IF;
    v_docs_dir := COALESCE(NULLIF(btrim(v_docs_dir), ''), 'docs');
    v_docs_dir := rtrim(v_docs_dir, '/');
    v_prefix := v_docs_dir || '/';

    INSERT INTO tasks (project_id, title, body, acceptance, priority, state,
                       created_by, kind)
    VALUES (v_project, v_title, COALESCE(v_body, ''), '', v_priority, 'parked',
            v_actor, 'docs')
    RETURNING id INTO v_task;

    INSERT INTO task_stages (task_id, ordinal, type)
    VALUES (v_task, 1, 'docs')
    RETURNING id INTO v_docs_stage;

    FOR v_unit IN SELECT * FROM jsonb_array_elements(v_units) LOOP
        IF jsonb_typeof(v_unit) <> 'object' THEN
            RAISE EXCEPTION 'every unit is a mapping with a path';
        END IF;
        v_path := v_unit->>'path';
        IF v_path IS NULL OR btrim(v_path) = '' THEN
            RAISE EXCEPTION 'every unit names a path';
        END IF;
        v_path := btrim(v_path);

        -- The unit is a Markdown file under the project's docs directory, and
        -- not a changelog fragment: those live in docs_dir/changes/ and are
        -- the Scheduler's own.
        IF v_path LIKE '%..%' THEN
            RAISE EXCEPTION 'the unit % may not contain ''..''', v_path;
        END IF;
        IF v_path !~ '\.md$' THEN
            RAISE EXCEPTION 'the unit % is not a Markdown file', v_path;
        END IF;
        IF left(v_path, length(v_prefix)) <> v_prefix THEN
            RAISE EXCEPTION 'the unit % is not under %', v_path, v_docs_dir;
        END IF;
        IF left(v_path, length(v_prefix) + 8) = v_prefix || 'changes/' THEN
            RAISE EXCEPTION 'the unit % is a changelog fragment', v_path;
        END IF;
        IF v_path = ANY (v_seen) THEN
            RAISE EXCEPTION 'the unit % is named twice', v_path;
        END IF;
        v_seen := v_seen || v_path;

        -- `covers` absent (or null) keeps the unit's own front matter; a
        -- declared one is a non-empty list of relative globs.
        IF v_unit ? 'covers' AND jsonb_typeof(v_unit->'covers') <> 'null' THEN
            IF jsonb_typeof(v_unit->'covers') <> 'array'
               OR jsonb_array_length(v_unit->'covers') = 0 THEN
                RAISE EXCEPTION
                    'the unit % covers a non-empty array of globs, or nothing',
                    v_path;
            END IF;
            IF EXISTS (
                SELECT 1 FROM jsonb_array_elements_text(v_unit->'covers') AS t(cover)
                WHERE btrim(t.cover) = ''
                   OR t.cover LIKE '/%'
                   OR t.cover LIKE '%..%'
            ) THEN
                RAISE EXCEPTION 'the unit % has a cover that is not a relative glob',
                    v_path;
            END IF;
            SELECT array_agg(btrim(t.cover)) INTO v_covers
            FROM jsonb_array_elements_text(v_unit->'covers') AS t(cover);
        ELSE
            v_covers := NULL;
        END IF;

        v_ordinal := v_ordinal + 1;
        INSERT INTO task_workers (stage_id, ordinal, profile, paths)
        VALUES (v_docs_stage, v_ordinal, 'docwriter', ARRAY[v_path]);
        INSERT INTO task_doc_units (task_id, path, covers)
        VALUES (v_task, v_path, v_covers);
    END LOOP;

    INSERT INTO task_stages (task_id, ordinal, type)
    VALUES (v_task, 2, 'report')
    RETURNING id INTO v_report_stage;
    INSERT INTO task_workers (stage_id, ordinal, profile, paths)
    VALUES (v_report_stage, 1, 'reporter', '{}'::text[]);

    RETURN v_task;
END;
$$;

-- 4. Creating one (the panel's role) ------------------------------------------

-- The human's function: the same signature and the same body as the Planner's,
-- so a docs Task the panel's Refresh action asks for is the Task the Planner
-- would have created. The two are deliberately independent: each is the one
-- entry point its own role may execute, and each is the lock for its caller.
CREATE FUNCTION tomsquad_human_create_docs_task(
    project_slug text, title text, body text, units jsonb, priority int,
    actor text
) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_project_slug text := project_slug;
    v_title text := title;
    v_body text := body;
    v_units jsonb := units;
    v_priority int := COALESCE(priority, 0);
    v_actor text := actor;
    v_project bigint;
    v_docs_enabled boolean;
    v_docs_dir text;
    v_prefix text;
    v_task bigint;
    v_docs_stage bigint;
    v_report_stage bigint;
    v_unit jsonb;
    v_path text;
    v_covers text[];
    v_seen text[] := '{}'::text[];
    v_ordinal int := 0;
BEGIN
    IF v_title IS NULL OR btrim(v_title) = '' THEN
        RAISE EXCEPTION 'a docs Task needs a title';
    END IF;
    IF v_units IS NULL OR jsonb_typeof(v_units) <> 'array'
       OR jsonb_array_length(v_units) = 0 THEN
        RAISE EXCEPTION 'a docs Task names a non-empty array of units';
    END IF;

    SELECT p.id, p.docs_enabled, p.docs_dir
    INTO v_project, v_docs_enabled, v_docs_dir
    FROM projects p WHERE p.slug = v_project_slug;
    IF v_project IS NULL THEN
        RAISE EXCEPTION 'unknown project %', v_project_slug;
    END IF;
    IF NOT v_docs_enabled THEN
        RAISE EXCEPTION 'project % has not opted into documentation', v_project_slug;
    END IF;
    v_docs_dir := COALESCE(NULLIF(btrim(v_docs_dir), ''), 'docs');
    v_docs_dir := rtrim(v_docs_dir, '/');
    v_prefix := v_docs_dir || '/';

    INSERT INTO tasks (project_id, title, body, acceptance, priority, state,
                       created_by, kind)
    VALUES (v_project, v_title, COALESCE(v_body, ''), '', v_priority, 'parked',
            v_actor, 'docs')
    RETURNING id INTO v_task;

    INSERT INTO task_stages (task_id, ordinal, type)
    VALUES (v_task, 1, 'docs')
    RETURNING id INTO v_docs_stage;

    FOR v_unit IN SELECT * FROM jsonb_array_elements(v_units) LOOP
        IF jsonb_typeof(v_unit) <> 'object' THEN
            RAISE EXCEPTION 'every unit is a mapping with a path';
        END IF;
        v_path := v_unit->>'path';
        IF v_path IS NULL OR btrim(v_path) = '' THEN
            RAISE EXCEPTION 'every unit names a path';
        END IF;
        v_path := btrim(v_path);

        IF v_path LIKE '%..%' THEN
            RAISE EXCEPTION 'the unit % may not contain ''..''', v_path;
        END IF;
        IF v_path !~ '\.md$' THEN
            RAISE EXCEPTION 'the unit % is not a Markdown file', v_path;
        END IF;
        IF left(v_path, length(v_prefix)) <> v_prefix THEN
            RAISE EXCEPTION 'the unit % is not under %', v_path, v_docs_dir;
        END IF;
        IF left(v_path, length(v_prefix) + 8) = v_prefix || 'changes/' THEN
            RAISE EXCEPTION 'the unit % is a changelog fragment', v_path;
        END IF;
        IF v_path = ANY (v_seen) THEN
            RAISE EXCEPTION 'the unit % is named twice', v_path;
        END IF;
        v_seen := v_seen || v_path;

        IF v_unit ? 'covers' AND jsonb_typeof(v_unit->'covers') <> 'null' THEN
            IF jsonb_typeof(v_unit->'covers') <> 'array'
               OR jsonb_array_length(v_unit->'covers') = 0 THEN
                RAISE EXCEPTION
                    'the unit % covers a non-empty array of globs, or nothing',
                    v_path;
            END IF;
            IF EXISTS (
                SELECT 1 FROM jsonb_array_elements_text(v_unit->'covers') AS t(cover)
                WHERE btrim(t.cover) = ''
                   OR t.cover LIKE '/%'
                   OR t.cover LIKE '%..%'
            ) THEN
                RAISE EXCEPTION 'the unit % has a cover that is not a relative glob',
                    v_path;
            END IF;
            SELECT array_agg(btrim(t.cover)) INTO v_covers
            FROM jsonb_array_elements_text(v_unit->'covers') AS t(cover);
        ELSE
            v_covers := NULL;
        END IF;

        v_ordinal := v_ordinal + 1;
        INSERT INTO task_workers (stage_id, ordinal, profile, paths)
        VALUES (v_docs_stage, v_ordinal, 'docwriter', ARRAY[v_path]);
        INSERT INTO task_doc_units (task_id, path, covers)
        VALUES (v_task, v_path, v_covers);
    END LOOP;

    INSERT INTO task_stages (task_id, ordinal, type)
    VALUES (v_task, 2, 'report')
    RETURNING id INTO v_report_stage;
    INSERT INTO task_workers (stage_id, ordinal, profile, paths)
    VALUES (v_report_stage, 1, 'reporter', '{}'::text[]);

    RETURN v_task;
END;
$$;

-- 5. Privileges ----------------------------------------------------------------

-- Missing capability is the lock: the Planner's role may create a
-- docs Task and the panel's role may ask for one, and no role may write these
-- tables directly. Neither may release it — `tomsquad_release` is the panel's
-- and the human's, and it is not granted to the Planner.
REVOKE EXECUTE ON FUNCTION
    tomsquad_create_docs_task(text, text, text, jsonb, int, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION
    tomsquad_human_create_docs_task(text, text, text, jsonb, int, text) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION
    tomsquad_create_docs_task(text, text, text, jsonb, int, text)
    TO tomsquad_planner;
GRANT EXECUTE ON FUNCTION
    tomsquad_human_create_docs_task(text, text, text, jsonb, int, text)
    TO tomsquad_panel;

-- The Scheduler reads the units a docs Task names, to know what each `docs`
-- Worker may change and which globs its front matter will carry. Nothing else
-- reads the table, and only the two functions above write it.
GRANT SELECT ON task_doc_units TO tomsquad_builder;
