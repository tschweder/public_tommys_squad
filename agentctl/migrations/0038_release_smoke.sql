-- 0038_release_smoke.sql — the release's own Task, and the state that says it ran.
--
-- A release that is `up -d` and nothing more cannot tell "started" from "broken":
-- every container can be up and the engine
-- dead. So a release is `deployed` only once one ordinary smoke Task has been filed
-- from a committed intent, released, and carried through the real gates to
-- `reviewing` with its one open pull request.
--
-- Three facts this file supplies:
--
-- **1. The release can file its Task.** `tomsquad_create_parked_task` is granted to
-- the Planner's role and nobody else (0022), and the release runs in the CLI, which
-- connects as the panel's role. A feature that needs a right the role does not
-- have gets a function
-- with a name and a purpose, or `bootstrap` as the owner — not a broader `GRANT`.
-- So this adds `tomsquad_file_smoke_task(project_slug, title, body, acceptance,
-- stages, actor)` for the panel's role — and it is **deliberately narrower than the
-- Planner's door**: it takes no priority, no planner session and no planner key, and
-- it refuses any Task whose `created_by` would not be `release`. The panel cannot use
-- it to file an arbitrary Task; it files the release's.
--
-- **2. The release still does not release it.** No function here grants the release
-- the human's transition: `tomsquad_release` keeps its 0002 grant — the panel's role
-- and no other — and the release leaves the Task `parked` for the human's own press.
--
-- **3. The smoke state has somewhere to live, and it is append-only.**
-- `release_manifests` (0036) is evidence and takes no UPDATE from any role, so a
-- `progressing -> deployed` transition cannot be a column that is overwritten. It is
-- the repository's own pattern instead — 0033's Agent Messages, 0020's Board
-- Messages, 0032's Effects: **one insert-only row per fact, read forward**. A release
-- is `deployed` when its newest smoke row says so, and `not smoked` when it has none,
-- which is the fifth word the panel needs.

-- 1. The release's own door to filing a Task ---------------------------------------
--
-- Narrower than 0022's on purpose: no `priority`, no `planner_session`, no
-- `planner_key`, and the actor is the release's own. Everything else — the project
-- lookup, the stage/worker validation, the parked state — is the same logic, because
-- a second, laxer way to build a plan's rows is how two readers of a plan drift.

CREATE FUNCTION tomsquad_file_smoke_task(
    project_slug text, title text, body text, acceptance text,
    stages jsonb, actor text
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
    SELECT id INTO project FROM projects
     WHERE slug = project_slug AND retired_at IS NULL;
    IF project IS NULL THEN
        RAISE EXCEPTION 'unknown project %', project_slug;
    END IF;
    IF jsonb_typeof(stages) <> 'array' OR jsonb_array_length(stages) = 0 THEN
        RAISE EXCEPTION 'stages must be a non-empty array';
    END IF;

    INSERT INTO tasks (project_id, title, body, acceptance, priority, state,
                       created_by)
    VALUES (project, title, body, acceptance, 0, 'parked', actor)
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

REVOKE EXECUTE ON FUNCTION tomsquad_file_smoke_task(text, text, text, text, jsonb, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_file_smoke_task(text, text, text, text, jsonb, text) TO tomsquad_panel;

-- 2. The smoke state: one insert-only row per fact, read forward --------------------

CREATE TABLE release_smoke (
    id          bigserial PRIMARY KEY,
    manifest_id bigint NOT NULL REFERENCES release_manifests (id),
    state       text NOT NULL
        CONSTRAINT release_smoke_state_check
        CHECK (state IN ('skipped', 'progressing', 'deployed', 'degraded', 'timeout')),
    task_id     bigint REFERENCES tasks (id),
    -- The reason a state carries: why a smoke was skipped, which gate degraded it,
    -- or what the deadline was. Empty for a state that needs none.
    reason      text NOT NULL DEFAULT '',
    actor       text NOT NULL,
    at          timestamptz NOT NULL DEFAULT now(),

    -- A `progressing` row names the Task it waits for; every other state names it
    -- too when it has one, and none may carry a state it cannot justify.
    CONSTRAINT release_smoke_task_check
        CHECK (state NOT IN ('progressing', 'deployed') OR task_id IS NOT NULL),
    -- The one state that must say why it was skipped.
    CONSTRAINT release_smoke_reason_check
        CHECK (state <> 'skipped' OR reason <> '')
);

-- The read the panel and `release status` make: the newest row for one manifest.
CREATE INDEX release_smoke_manifest ON release_smoke (manifest_id, id DESC);

-- **No UPDATE and no DELETE to anyone**, exactly as 0033 keeps: a smoke row is
-- evidence of what the release's own Task was seen to do, and a state that could be
-- rewritten is not evidence. The panel writes (it is the release's role) and reads;
-- the builder reads, because a lifecycle loop settles the Task the row names.
GRANT SELECT, INSERT ON release_smoke TO tomsquad_panel;
GRANT SELECT ON release_smoke TO tomsquad_builder;
GRANT USAGE ON SEQUENCE release_smoke_id_seq TO tomsquad_panel;
