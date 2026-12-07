-- 0050_task_releases.sql — the release basis record.
--
-- A released Task's basis could not be found from the audit trail. The plan
-- survives — `task_stages` and `task_workers` hold it, and `tomsquad_edit_parked`
-- refuses a Task that is not `parked` — but `tomsquad_release(task, actor)`
-- (0002:102) accepted `actor` and never referenced it, `tasks` has `released_at`
-- but no `released_by`, and `tasks.released_at` means "last entry into `queued`",
-- not "the release": a Task released at 21:15:01 and requeued at 21:20:52 reads
-- 21:20:52 afterwards. The only actor trace was `agentctl/queue.py`'s
-- `human.release` event, whose kind alone cannot tell a granted release from a
-- refused one. Requirement and decision ids were never recorded at all: no
-- column and no write path accepts one.
--
-- This file is the narrow basis row, and it **records the release and grants
-- nothing**: the surface the function was called from (`panel`
-- or `cli`), the time of that release, the sha256 of the ordered plan and a
-- snapshot of it, plus the two id columns that stay empty until some write path
-- supplies one. It is a queue fact, not a second board, and it is not
-- `release_manifests` (0036), which is the deployment release and names no
-- `task_id`.
--
-- **One row per Task.** `task_id` is the primary key: a Task never returns to
-- `parked`, so exactly one release is ever granted and the row is that release.
-- A second call finds no parked Task, writes no row and returns false.
--
-- **Insert-only in two locks.** A `BEFORE UPDATE OR DELETE` trigger raises — the
-- shape 0002's `frozen_files` guard already uses — and no service role holds
-- INSERT, UPDATE, DELETE or TRUNCATE: PUBLIC is revoked, the panel's role holds
-- SELECT (it reads the Task a basis belongs to) and nothing else, and the only
-- writer is `tomsquad_release` running as the migration owner.
--
-- **The function is replaced, not given a new door.** `CREATE OR REPLACE
-- FUNCTION tomsquad_release(task bigint, actor text) RETURNS boolean` keeps the
-- signature, the owner, `SECURITY DEFINER`, the `pg_catalog, public` search path
-- and the EXECUTE grants the panel's and the CLI's roles already hold, so the
-- panel's refusal answer, the CLI's exit code and `_human`'s `result` are
-- unchanged. It writes the row only when its own `UPDATE ... WHERE state =
-- 'parked'` found the Task, so a refused release writes nothing, and it gains no
-- parameter, so no caller can supply a requirement or a decision id.
--
-- **The digest and the snapshot are the plan the queue holds.** `plan` is the
-- ordered array `[{"type": ..., "workers": [...]}, ...]` (Stages and their
-- Workers in their own ordinal order) and `plan_sha256` is the sha256 (hex) of
-- that order's canonical text — each Stage as `<type>:<worker>,<worker>`, its
-- Workers in their own ordinal order, the Stages joined by `;` — computed by
-- pg17's built-in `sha256()` with no pgcrypto and no new dependency, so a reader
-- recomputes the digest from `task_stages` and `task_workers` without trusting
-- the function that wrote it. A Task with no Stages records `[]` and the digest
-- of the empty string, so the shipped release cases keep their meaning.
--
-- **The `released_at` rule is not touched.** 0002:53 and its copy at 0023:217
-- keep `tasks.released_at` meaning "last entry into `queued`"; this file adds
-- the immutable release time instead of redefining it.
--
-- Numbering: 0049 is the highest applied migration, so this is 0050.
-- `agentctl/db.py`'s `EXPECTED_SCHEMA_VERSION` rises from 49 to 50 with it.

-- 1. The basis row --------------------------------------------------------------

CREATE TABLE task_releases (
    -- One row per Task: a Task never returns to `parked`, so it is released once.
    task_id bigint PRIMARY KEY REFERENCES tasks ON DELETE CASCADE,

    -- The surface the function was called from: the panel or the CLI.
    -- Nothing else is a surface, and the CHECK refuses it where it is written.
    actor text NOT NULL
        CONSTRAINT task_releases_actor_check
        CHECK (actor IN ('panel', 'cli')),

    -- The immutable time of the release itself. `tasks.released_at` keeps its
    -- 0002 meaning ("last entry into queued") and moves with a requeue; this
    -- row's time does not.
    released_at timestamptz NOT NULL,

    -- The digest of `plan`'s own text, lowercase hex, exactly one shape.
    plan_sha256 text NOT NULL
        CONSTRAINT task_releases_plan_sha256_check
        CHECK (plan_sha256 ~ '^[0-9a-f]{64}$'),

    -- The ordered plan snapshot: [{"type": ..., "workers": [...]}, ...].
    plan jsonb NOT NULL,

    -- Empty arrays, never NULL: no write path supplies a requirement or a
    -- decision id today, and this row invents no producer for one.
    requirement_ids text[] NOT NULL DEFAULT '{}',
    decision_ids text[] NOT NULL DEFAULT '{}'
);

-- 2. Insert-only: no role, not even the owner, rewrites a release -------------

CREATE FUNCTION tomsquad_task_releases_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'task_releases is insert-only (% refused)', TG_OP;
    RETURN NULL;
END;
$$;

CREATE TRIGGER tomsquad_task_releases_guard_trigger
    BEFORE UPDATE OR DELETE ON task_releases
    FOR EACH ROW EXECUTE FUNCTION tomsquad_task_releases_guard();

-- 3. The grants: the panel reads the basis, and nobody holds a write -----------

REVOKE ALL ON task_releases FROM PUBLIC;
GRANT SELECT ON task_releases TO tomsquad_panel;

-- 4. The release function records the basis it granted -------------------------
--
-- Same signature, same owner, same SECURITY DEFINER and search path as 0002's
-- definition: replacing it keeps the EXECUTE grants the panel's and the CLI's
-- roles hold, and creates no new authority.

CREATE OR REPLACE FUNCTION tomsquad_release(task bigint, actor text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_released boolean;
    v_plan jsonb;
    v_text text;
    v_sha256 text;
BEGIN
    UPDATE tasks SET state = 'queued'
    WHERE id = task AND state = 'parked';
    v_released := FOUND;

    -- A refused release writes nothing: the row exists only for a release this
    -- call granted, and a failure here rolls the grant back with it.
    IF v_released THEN
        SELECT jsonb_agg(
                   jsonb_build_object(
                       'type', s.type,
                       'workers', COALESCE((
                           SELECT jsonb_agg(w.profile ORDER BY w.ordinal)
                           FROM task_workers w
                           WHERE w.stage_id = s.id
                       ), '[]'::jsonb)
                   ) ORDER BY s.ordinal)
        INTO v_plan
        FROM task_stages s
        WHERE s.task_id = task;

        v_plan := COALESCE(v_plan, '[]'::jsonb);

        -- The canonical text the card states: `<type>:<worker>,<worker>` for
        -- each Stage in ordinal order, joined by `;`; a Task with no Stages is
        -- the empty string, whose digest (e3b0c442…) is the same every time.
        SELECT COALESCE(string_agg(
                   s.type || ':' || COALESCE((
                       SELECT string_agg(w.profile, ',' ORDER BY w.ordinal)
                       FROM task_workers w
                       WHERE w.stage_id = s.id
                   ), ''),
                   ';' ORDER BY s.ordinal), '')
        INTO v_text
        FROM task_stages s
        WHERE s.task_id = task;

        v_sha256 := encode(sha256(convert_to(v_text, 'UTF8')), 'hex');

        INSERT INTO task_releases (task_id, actor, released_at, plan_sha256, plan)
        VALUES (task, actor, now(), v_sha256, v_plan);
    END IF;

    RETURN v_released;
END;
$$;
