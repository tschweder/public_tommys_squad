-- 0055_spec_versions.sql — a specification is a draft, then approved, then frozen.
--
-- Until now a Task was released as whatever its rows held at that moment, and
-- nothing recorded what the human had read. A specification now has a step of
-- its own: the Planner or a person drafts it, the owner approves it — which
-- stores the specification whole and its sha256 as one numbered version — and
-- only the version in force is released. A change after the approval makes the
-- Task a draft again, and the next approval is the next version. A Task that
-- left `parked` cannot be changed at all; `tomsquad_revise` brings one that is
-- not running back to `parked`, as a draft.
--
-- The specification is: the title, the body (the goal and the criteria with
-- their ids), the kind and the type, the Acceptance Command, the skills and
-- every Stage's Workers with their paths. `tomsquad_spec` is its one
-- definition here, and `agentctl/spec.py::of` builds the same object from the
-- same rows — the hash is taken there, over its canonical JSON text, and the
-- approval refuses a specification that is not the one the queue holds.

-- 1. The Task type ------------------------------------------------------------
--
-- What a Task must prove depends on what it is: a `feature` is proven by tests
-- written first, a `refactor` by a suite that was green before and is green
-- after, a `protected` Task changes a Protected Path and needs the owner's word
-- for exactly those paths. The rules are the Scheduler's; the queue holds the
-- word, and the word is part of the specification.

ALTER TABLE tasks ADD COLUMN task_type text NOT NULL DEFAULT 'feature'
    CONSTRAINT tasks_task_type_check
    CHECK (task_type IN ('feature', 'refactor', 'protected'));

-- The version in force: the approval a release may be granted for. NULL is a
-- draft — never approved, or revised since.
ALTER TABLE tasks ADD COLUMN spec_version int;

-- The type of a parked Task, set by whoever may write the Task: the panel's
-- role any parked Task, the Planner's role one it created itself.
CREATE FUNCTION tomsquad_set_task_type(p_task bigint, p_type text, p_actor text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_creator text;
    v_state text;
BEGIN
    SELECT created_by, state INTO v_creator, v_state FROM tasks WHERE id = p_task;
    IF v_state IS NULL THEN
        RAISE EXCEPTION 'Task % does not exist', p_task;
    END IF;
    IF v_state <> 'parked' THEN
        RAISE EXCEPTION 'Task % is % and not parked — only a parked Task''s type may be set', p_task, v_state;
    END IF;
    IF session_user = 'tomsquad_planner' AND v_creator <> 'planner' THEN
        RAISE EXCEPTION 'Task % was created by % and not by actor planner — the Planner may only set the type of a parked Task it created itself', p_task, v_creator;
    END IF;
    UPDATE tasks SET task_type = p_type WHERE id = p_task AND state = 'parked';
    RETURN FOUND;
END;
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_set_task_type(bigint, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_set_task_type(bigint, text, text)
    TO tomsquad_planner, tomsquad_panel;

-- 2. The specification, as the queue holds it ------------------------------------

CREATE FUNCTION tomsquad_spec(p_task bigint) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public AS $$
    SELECT jsonb_build_object(
        'task', t.id,
        'title', t.title,
        'body', t.body,
        'kind', t.kind,
        'type', t.task_type,
        'acceptance', t.acceptance,
        'skills', to_jsonb(t.skills),
        'stages', COALESCE((
            SELECT jsonb_agg(jsonb_build_object(
                       'type', s.type,
                       'workers', COALESCE((
                           SELECT jsonb_agg(jsonb_build_object(
                                      'profile', w.profile,
                                      'paths', to_jsonb(w.paths))
                                  ORDER BY w.ordinal)
                           FROM task_workers w WHERE w.stage_id = s.id
                       ), '[]'::jsonb))
                   ORDER BY s.ordinal)
            FROM task_stages s WHERE s.task_id = t.id
        ), '[]'::jsonb))
    FROM tasks t WHERE t.id = p_task;
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_spec(bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_spec(bigint)
    TO tomsquad_panel, tomsquad_planner, tomsquad_builder;

-- 3. The versions -----------------------------------------------------------------
--
-- One row per approval. `spec` is the specification whole, `sha256` the hash
-- of its canonical text as `agentctl/spec.py::digest` takes it, and
-- `protected_paths` the Protected Paths this approval allows the Task to
-- change — empty for every Task that is not of type `protected`.

CREATE TABLE task_specs (
    task_id bigint NOT NULL REFERENCES tasks ON DELETE CASCADE,
    version int NOT NULL CONSTRAINT task_specs_version_check CHECK (version >= 1),
    sha256 text NOT NULL
        CONSTRAINT task_specs_sha256_check CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    spec jsonb NOT NULL,
    approved_by text NOT NULL
        CONSTRAINT task_specs_approved_by_check CHECK (approved_by IN ('panel', 'cli')),
    approved_at timestamptz NOT NULL DEFAULT now(),
    protected_paths text[] NOT NULL DEFAULT '{}',
    PRIMARY KEY (task_id, version)
);

CREATE FUNCTION tomsquad_task_specs_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'task_specs is insert-only (% refused)', TG_OP;
    RETURN NULL;
END;
$$;

CREATE TRIGGER tomsquad_task_specs_guard_trigger
    BEFORE UPDATE OR DELETE ON task_specs
    FOR EACH ROW EXECUTE FUNCTION tomsquad_task_specs_guard();

REVOKE ALL ON task_specs FROM PUBLIC;
GRANT SELECT ON task_specs TO tomsquad_panel, tomsquad_planner, tomsquad_builder;

-- 4. The Planner's open questions -------------------------------------------------
--
-- A question the Planner asked in the session that filed the Task, and that
-- nobody answered: the specification was written without knowing the answer.
-- An archived session is closed, and so are its questions.

CREATE FUNCTION tomsquad_open_questions(p_task bigint) RETURNS text[]
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public AS $$
    SELECT COALESCE(array_agg(COALESCE(item->>'question', '(a question)')
                              ORDER BY q.seq, ordinality), '{}'::text[])
    FROM tasks t
    JOIN planner_sessions ps ON ps.id::text = t.planner_session
    JOIN planner_events q ON q.session = ps.id AND q.kind = 'question'
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(q.payload->'arguments'->'questions') = 'array'
             THEN q.payload->'arguments'->'questions'
             ELSE '[{}]'::jsonb END) WITH ORDINALITY AS asked(item, ordinality)
    WHERE t.id = p_task
      AND ps.archived_at IS NULL
      AND NOT EXISTS (
          SELECT 1 FROM planner_events a
          WHERE a.session = q.session AND a.kind = 'answer'
            AND a.payload->>'id' = q.payload->>'id');
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_open_questions(bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_open_questions(bigint)
    TO tomsquad_panel, tomsquad_planner;

-- 5. The approval -------------------------------------------------------------------
--
-- The owner's, through the panel's role or the CLI's. It is given the
-- specification that was read and its hash, and it refuses one that is no
-- longer what the queue holds, so nobody approves a text that moved under the
-- reading. Approving the version in force again is that version; anything else
-- is the next one.

CREATE FUNCTION tomsquad_approve_spec(
    p_task bigint, p_spec jsonb, p_sha256 text, p_actor text,
    p_protected text[] DEFAULT '{}'
) RETURNS int
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_task tasks%ROWTYPE;
    v_live jsonb;
    v_open text[];
    v_protected text[] := COALESCE(p_protected, '{}'::text[]);
    v_same boolean;
    v_version int;
BEGIN
    SELECT * INTO v_task FROM tasks WHERE id = p_task FOR UPDATE;
    IF v_task.id IS NULL THEN
        RAISE EXCEPTION 'Task % does not exist', p_task;
    END IF;
    IF v_task.state <> 'parked' THEN
        RAISE EXCEPTION 'Task % is % and not parked — only a parked Task''s specification may be approved', p_task, v_task.state;
    END IF;
    v_live := tomsquad_spec(p_task);
    IF v_live IS DISTINCT FROM p_spec THEN
        RAISE EXCEPTION 'the specification of Task % changed while it was being approved — read it again', p_task;
    END IF;
    v_open := tomsquad_open_questions(p_task);
    IF cardinality(v_open) > 0 THEN
        RAISE EXCEPTION 'Task % has % open question(s) of the Planner — answer them first: %', p_task, cardinality(v_open), v_open[1];
    END IF;
    IF v_task.task_type = 'protected' AND cardinality(v_protected) = 0 THEN
        RAISE EXCEPTION 'Task % changes protected paths — its approval must name them', p_task;
    END IF;
    IF v_task.task_type <> 'protected' AND cardinality(v_protected) > 0 THEN
        RAISE EXCEPTION 'Task % is a % Task — only a protected Task''s approval names protected paths', p_task, v_task.task_type;
    END IF;

    IF v_task.spec_version IS NOT NULL THEN
        SELECT s.spec = v_live AND s.protected_paths = v_protected INTO v_same
        FROM task_specs s
        WHERE s.task_id = p_task AND s.version = v_task.spec_version;
        IF v_same THEN
            RETURN v_task.spec_version;
        END IF;
    END IF;

    SELECT COALESCE(max(s.version), 0) + 1 INTO v_version
    FROM task_specs s WHERE s.task_id = p_task;
    INSERT INTO task_specs (task_id, version, sha256, spec, approved_by, protected_paths)
    VALUES (p_task, v_version, p_sha256, v_live, p_actor, v_protected);
    UPDATE tasks SET spec_version = v_version WHERE id = p_task;
    RETURN v_version;
END;
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_approve_spec(bigint, jsonb, text, text, text[])
    FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_approve_spec(bigint, jsonb, text, text, text[])
    TO tomsquad_panel;

-- 6. The lifecycle trigger: a Task may come back to `parked` -----------------------
--
-- 0054's function with three more human edges and nothing else changed: a
-- queued, failed or needs_rebase Task returns to `parked` to be revised. A
-- claimed or building Task does not — its attempts run against the version
-- they started with, and say so.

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
    IF NEW.state = 'queued' AND OLD.state IN ('parked', 'failed', 'needs_rebase') THEN
        NEW.released_at := now();
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION tomsquad_revise(task bigint, actor text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
    UPDATE tasks SET state = 'parked', spec_version = NULL, claimed_by = NULL,
        lease_expires_at = NULL, failure_reason = NULL, reclaims = 0
    WHERE id = task AND state IN ('queued', 'failed', 'needs_rebase');
    RETURN FOUND;
END;
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_revise(bigint, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_revise(bigint, text) TO tomsquad_panel;

-- 7. The release is of an approved version -----------------------------------------
--
-- A Task may now be released more than once — revised, approved again,
-- released again — so the basis row is one per Task *and version*. A row
-- written before this migration carries version 0 and no hash: nothing was
-- approved then. The table stays insert-only.

ALTER TABLE task_releases ADD COLUMN spec_version int NOT NULL DEFAULT 0;
ALTER TABLE task_releases ADD COLUMN spec_sha256 text
    CONSTRAINT task_releases_spec_sha256_check
    CHECK (spec_sha256 IS NULL OR spec_sha256 ~ '^[0-9a-f]{64}$');
ALTER TABLE task_releases DROP CONSTRAINT task_releases_pkey;
ALTER TABLE task_releases ADD PRIMARY KEY (task_id, spec_version);

-- 0050's function, with one more condition on the grant and two more columns
-- on the row: the Task is parked *and* the version in force is the
-- specification the queue holds now. Same signature, owner and grants.
CREATE OR REPLACE FUNCTION tomsquad_release(task bigint, actor text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_released boolean;
    v_plan jsonb;
    v_text text;
    v_sha256 text;
    v_version int;
    v_spec_sha256 text;
BEGIN
    SELECT s.version, s.sha256 INTO v_version, v_spec_sha256
    FROM tasks t
    JOIN task_specs s ON s.task_id = t.id AND s.version = t.spec_version
    WHERE t.id = task AND t.state = 'parked' AND s.spec = tomsquad_spec(t.id)
    FOR UPDATE OF t;
    IF v_version IS NULL THEN
        -- A draft: never approved, or changed or revised since.
        RETURN false;
    END IF;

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

        INSERT INTO task_releases (task_id, actor, released_at, plan_sha256, plan,
                                   spec_version, spec_sha256)
        VALUES (task, actor, now(), v_sha256, v_plan, v_version, v_spec_sha256);
    END IF;

    RETURN v_released;
END;
$$;

-- 8. An attempt names the version it ran against ---------------------------------------

ALTER TABLE attempts ADD COLUMN spec_version int;
