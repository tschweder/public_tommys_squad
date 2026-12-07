-- 0035_project_archive.sql — a project whose file is gone leaves the board,
-- and keeps its history.
--
-- A project's removal
-- is an archive, and the answer names the orders the human still gives — stop
-- the loop, then run `bootstrap`. The bootstrap pruned nothing: `sync_projects`
-- copied the discovered files in and never removed a row whose file was gone, so
-- the queue kept a project the files no longer name, and the board, the builder
-- and the Planner went on listing it. The files are the source of truth
-- and the `projects` table their cache: a row whose file is gone is a cache
-- entry with no source, and the press that refreshes the cache retires it.
--
-- **Retired, never deleted.** `tasks.project_id` carries no `ON DELETE`, so a
-- `DELETE FROM projects` is refused by `tasks_project_id_fkey`, and the one
-- route a delete could take — `TRUNCATE projects CASCADE` — would erase the
-- Tasks, the attempts and the events that must stay, and with them
-- the evidence the gates read. So the row keeps its id and its history and
-- gains the moment it was retired.
--
-- **1. One column.** `projects.retired_at` is NULL for every row until the
-- bootstrap retires it, and `sync_projects` clears it when the project's file
-- is written back — a project returns the way it was made, by writing its
-- file again. No table, no index and no trigger: nothing else about the cache moves.
--
-- **2. The two functions that create a docs Task refuse a retired project.**
-- `tomsquad_create_docs_task` (the Planner's role) and
-- `tomsquad_human_create_docs_task` (the panel's role) are the only entry
-- points a role has into `tasks` for a docs unit, and their bodies are the
-- lock. They are re-emitted byte for byte behind one added
-- condition — `p.retired_at IS NULL` — so a retired project is refused by the
-- door a session reaches, exactly as an unknown slug is, instead of parking a
-- Task for a project whose loop no longer exists. `CREATE OR REPLACE` keeps the
-- owner and the EXECUTE grants 0007 gave them, so this file grants nothing:
-- `projects` is read by every service and written by none but the owner through
-- `sync_projects`, and the panel's role keeps no UPDATE
-- on it.
--
-- Numbering: 0034 is the highest applied migration, so this adds 0035.
-- ``agentctl/db.py``'s ``EXPECTED_SCHEMA_VERSION`` rises from 34 to 35 with it.

ALTER TABLE projects ADD COLUMN retired_at timestamptz;

-- 2. The two doors a docs Task is created through ------------------------------

CREATE OR REPLACE FUNCTION tomsquad_create_docs_task(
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
    FROM projects p
    WHERE p.slug = v_project_slug AND p.retired_at IS NULL;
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

CREATE OR REPLACE FUNCTION tomsquad_human_create_docs_task(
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
    FROM projects p
    WHERE p.slug = v_project_slug AND p.retired_at IS NULL;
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
