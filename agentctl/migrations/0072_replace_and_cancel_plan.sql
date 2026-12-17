-- 0072_replace_and_cancel_plan.sql — a re-cut names what it replaces, the
-- owner's release carries the replacement out, and a plan is cancelled with
-- one action.
--
-- On 2026-12-16 the owner performed 25 failure actions. Five of them cancelled
-- a Task the Planner had already re-cut, three ended a dependent that had
-- started without its prerequisite (the Planner had unlinked it from a
-- cancelled blocker), and eight ended four waves the owner gave up on, one
-- Task at a time. A re-cut and its tidying are one decision; so is giving up a
-- plan.
--
-- Four things here, in the style of `0060_unlink_blocking.sql`: `SECURITY
-- DEFINER`, no owner clause, `EXECUTE` revoked from `PUBLIC` and granted by
-- name.
--
-- 1. `tasks.replaces`: a Task may name one Task of its own project that it
--    replaces. Several Tasks may name the same one (a Task cut into parts).
--    The Planner's role names it, through `tomsquad_set_task_replaces`, on a
--    parked Task it filed itself — and that is all it can do with it.
-- 2. The name is part of the Specification (`tomsquad_spec`): the owner sees and
--    approves it with the rest, and a name changed after the approval makes
--    the Specification a draft again. A Task that names nothing has the
--    specification, and so the hash, it always had.
-- 3. `tomsquad_replace` carries the replacement out, and only
--    `tomsquad_release` calls it: in the release's own transaction, under the
--    role that released. No role holds `EXECUTE` on it, so it has no door of
--    its own. The release is the human's (AGENTS.md §4), single or inside the
--    go for a plan (`queue.go`), and what it does to the replaced Task is:
--      - `parked`, `queued`, `failed`: cancelled;
--      - `claimed`, `building`: a Stop Request for its current claim epoch,
--        filed by `tomsquad_request_stop` (0064) exactly as
--        `POST /api/tasks/<id>/stop` files one; the Scheduler does the rest;
--      - `cancelled`: nothing more;
--      - `reviewing`, `needs_rebase`, `done`: the release is refused, in a
--        sentence: a pull request the owner may still merge is not cancelled
--        behind his back, and a merged one cannot be replaced. The sentence
--        says what works: once the old pull request is merged the Replacement
--        is cancelled and what is still missing filed as a Task of its own;
--        to go on with the Replacement, the owner cancels the old Task and
--        releases it again.
--    Then every Blocking Relation in which the replaced Task is the blocker
--    moves to every Task that replaces it and is not cancelled — a dependent
--    of a Task cut into parts waits on every part. A relation that would make a
--    Task wait on itself is not created. One that would close a cycle — a
--    part that waits, directly or through other Tasks, on the dependent —
--    refuses the release, naming which Task waits on which: dropping it would
--    let the dependent start without what it waited for. Only a dependent
--    that is itself a Replacement of the same Task goes on without the part
--    that would close the cycle. Until that release
--    nothing changes: the replaced Task keeps its state and its dependents keep
--    waiting on it, so none of them can start in between, and in the release's
--    transaction a dependent goes from waiting on a Task that is not done to
--    waiting on one that is not done either.
-- 4. `tomsquad_cancel_plan` ends every Task one Planner session filed that is
--    not `done`, `cancelled` or waiting with a pull request: `parked`, `queued`
--    and `failed` Tasks are cancelled, `claimed` and `building` ones get a
--    Stop Request for their current epoch, and `reviewing` and `needs_rebase`
--    Tasks are named in the answer and left to the owner. The panel's role (the
--    panel's and the CLI's) may run it; the Planner's may not.
--
-- **Every cancel, Stop Request and moved relation is in the audit.** Each
-- writes one `events` row in the same transaction — component `queue`, kind
-- `human.cancel`, `human.stop` or `blocking.moved`, the Task it concerns as
-- `task_id`, and in the payload what was done, by which action (`by`:
-- `replace` or `cancel_plan`) and the `actor` named. A Stop Request is also its
-- own row of `stop_requests`, as every one is. A refused call raises and writes
-- nothing.

-- 1. The column ----------------------------------------------------------------------

ALTER TABLE tasks ADD COLUMN replaces bigint REFERENCES tasks ON DELETE SET NULL;
ALTER TABLE tasks ADD CONSTRAINT tasks_replaces_other_check
    CHECK (replaces IS NULL OR replaces <> id);
CREATE INDEX tasks_replaces_idx ON tasks (replaces) WHERE replaces IS NOT NULL;

-- 2. The Planner names what a parked Task replaces -------------------------------------
--
-- The role is read as `0060` reads it: `session_user` in a deployment, the
-- `role` setting under `SET ROLE` in the tests, never the `actor` text. The
-- Planner names on a parked Task it filed itself; the Task named must be
-- another Task of the same project that is not done.

CREATE FUNCTION tomsquad_set_task_replaces(p_task bigint, p_replaced bigint,
                                           p_actor text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    acting_role text := current_setting('role', true);
    v_creator text;
    v_state text;
    v_project bigint;
    v_named_project bigint;
    v_named_state text;
BEGIN
    SELECT created_by, state, project_id INTO v_creator, v_state, v_project
    FROM tasks WHERE id = p_task FOR UPDATE;
    IF v_state IS NULL THEN
        RAISE EXCEPTION 'Task % does not exist', p_task;
    END IF;
    IF (session_user = 'tomsquad_planner' OR acting_role = 'tomsquad_planner')
       AND v_creator <> 'planner' THEN
        RAISE EXCEPTION 'Task % was created by % and not by actor planner — the Planner may only name what a parked Task it created itself replaces', p_task, v_creator;
    END IF;
    IF v_state <> 'parked' THEN
        RAISE EXCEPTION 'Task % is % and not parked — only a parked Task may name the Task it replaces', p_task, v_state;
    END IF;
    IF p_replaced IS NOT NULL THEN
        IF p_replaced = p_task THEN
            RAISE EXCEPTION 'Task % cannot replace itself', p_task;
        END IF;
        SELECT project_id, state INTO v_named_project, v_named_state
        FROM tasks WHERE id = p_replaced;
        IF v_named_project IS DISTINCT FROM v_project THEN
            RAISE EXCEPTION 'Task % is not a Task of the project Task % belongs to — a Task replaces one of its own project', p_replaced, p_task;
        END IF;
        IF v_named_state = 'done' THEN
            RAISE EXCEPTION 'Task % is done — its pull request is merged, and a Task that is done cannot be replaced', p_replaced;
        END IF;
    END IF;
    UPDATE tasks SET replaces = p_replaced WHERE id = p_task AND state = 'parked';
    RETURN FOUND;
END;
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_set_task_replaces(bigint, bigint, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_set_task_replaces(bigint, bigint, text)
    TO tomsquad_planner;

-- 3. The Specification names it ----------------------------------------------------------
--
-- 0055's function, with `replaces` added when the Task names one. Same
-- signature, owner and grants; `agentctl/spec.py::of` is the same definition.

CREATE OR REPLACE FUNCTION tomsquad_spec(p_task bigint) RETURNS jsonb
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
        || CASE WHEN t.replaces IS NULL THEN '{}'::jsonb
                ELSE jsonb_build_object('replaces', t.replaces) END
    FROM tasks t WHERE t.id = p_task;
$$;

-- 4. The replacement, carried out ---------------------------------------------------------
--
-- Called by `tomsquad_release` for the Task it has just released, in the same
-- transaction. NULL when the Task replaces nothing; otherwise what was done:
-- `{"task", "replaced", "state", "outcome", "request", "moved"}`, where
-- `outcome` is `cancelled`, `stopped` or `ended` (the replaced Task was
-- cancelled already) and `moved` lists `{"blocked", "to"}` per relation.

CREATE FUNCTION tomsquad_replace(p_task bigint, p_actor text) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_replaced bigint;
    v_project bigint;
    v_state text;
    v_epoch bigint;
    v_request bigint;
    v_outcome text;
    v_dependent bigint;
    v_parts bigint[];
    v_to bigint[];
    v_part bigint;
    v_moved jsonb := '[]'::jsonb;
    v_waits text;
BEGIN
    SELECT replaces INTO v_replaced FROM tasks WHERE id = p_task;
    IF v_replaced IS NULL THEN
        RETURN NULL;
    END IF;
    SELECT state, claim_epoch, project_id INTO v_state, v_epoch, v_project
    FROM tasks WHERE id = v_replaced FOR UPDATE;

    IF v_state IN ('reviewing', 'needs_rebase') THEN
        RAISE EXCEPTION 'Task % replaces Task %, which is % — its pull request may still be merged, and it is not cancelled behind your back. If you merge it, Task % is done and Task % is not needed as it stands: cancel Task %, and ask the Planner to file what is still missing as a Task of its own. To go on with Task % instead, cancel Task % yourself and release Task % again', p_task, v_replaced, v_state, v_replaced, p_task, p_task, p_task, v_replaced, p_task;
    END IF;
    IF v_state = 'done' THEN
        RAISE EXCEPTION 'Task % replaces Task %, which is done — its pull request is merged, so Task % is not needed as it stands: cancel Task %, and ask the Planner to file what is still missing as a Task of its own', p_task, v_replaced, p_task, p_task;
    END IF;

    IF v_state IN ('parked', 'queued', 'failed') THEN
        UPDATE tasks SET state = 'cancelled' WHERE id = v_replaced AND state = v_state;
        v_outcome := 'cancelled';
        INSERT INTO events (component, kind, project_id, task_id, payload)
        VALUES ('queue', 'human.cancel', v_project, v_replaced,
                jsonb_build_object('result', true, 'from', v_state,
                                   'by', 'replace', 'replacement', p_task,
                                   'actor', p_actor));
    ELSIF v_state IN ('claimed', 'building') THEN
        v_request := tomsquad_request_stop(v_replaced, v_epoch, p_actor);
        v_outcome := 'stopped';
        INSERT INTO events (component, kind, project_id, task_id, epoch, payload)
        VALUES ('queue', 'human.stop', v_project, v_replaced, v_epoch,
                jsonb_build_object('result', v_request IS NOT NULL, 'epoch', v_epoch,
                                   'request', v_request, 'state', v_state,
                                   'by', 'replace', 'replacement', p_task,
                                   'actor', p_actor));
    ELSE
        v_outcome := 'ended';
    END IF;

    -- Every Task that replaces it and is not cancelled: the parts a dependent
    -- waits on from now on.
    SELECT COALESCE(array_agg(id ORDER BY id), '{}'::bigint[]) INTO v_parts
    FROM tasks WHERE replaces = v_replaced AND state <> 'cancelled';

    FOR v_dependent IN
        SELECT d.blocked_id FROM task_dependencies d
        WHERE d.blocker_id = v_replaced ORDER BY d.blocked_id
    LOOP
        DELETE FROM task_dependencies
        WHERE blocked_id = v_dependent AND blocker_id = v_replaced;
        v_to := '{}'::bigint[];
        FOREACH v_part IN ARRAY v_parts LOOP
            -- Not onto itself.
            CONTINUE WHEN v_part = v_dependent;
            -- Not where the part already waits on the dependent: that would
            -- close a cycle. A dependent that is itself a Replacement of the
            -- same Task waits on the parts it can; any other dependent would
            -- be left without the relation it waited on, and could start at
            -- once — the release is refused instead, and nothing changes.
            IF EXISTS (
                WITH RECURSIVE upstream(id) AS (
                    SELECT d.blocker_id FROM task_dependencies d
                    WHERE d.blocked_id = v_part
                    UNION
                    SELECT d.blocker_id FROM task_dependencies d
                    JOIN upstream u ON d.blocked_id = u.id
                )
                SELECT 1 FROM upstream WHERE id = v_dependent) THEN
                CONTINUE WHEN v_dependent = ANY (v_parts);
                IF EXISTS (SELECT 1 FROM task_dependencies d
                           WHERE d.blocked_id = v_part AND d.blocker_id = v_dependent) THEN
                    v_waits := 'waits on';
                ELSE
                    v_waits := 'waits, through other Tasks, on';
                END IF;
                RAISE EXCEPTION 'Task % % Task %, and Task % waits on Task %, which Task % replaces: moving that relation to Task % would close a cycle, and dropping it would let Task % start without what it waits for. Unlink the relation that makes Task % wait on Task % while Task % is parked (in its Task view, or the Planner with unlink_blocking), or have the Planner file the Replacement without it; nothing was released', v_part, v_waits, v_dependent, v_dependent, v_replaced, v_part, v_part, v_dependent, v_part, v_dependent, v_part;
            END IF;
            INSERT INTO task_dependencies (blocker_id, blocked_id)
            VALUES (v_part, v_dependent) ON CONFLICT DO NOTHING;
            v_to := v_to || v_part;
        END LOOP;
        INSERT INTO events (component, kind, project_id, task_id, payload)
        VALUES ('queue', 'blocking.moved', v_project, v_dependent,
                jsonb_build_object('blocked', v_dependent, 'from', v_replaced,
                                   'to', to_jsonb(v_to), 'by', 'replace',
                                   'replacement', p_task, 'actor', p_actor));
        v_moved := v_moved || jsonb_build_object('blocked', v_dependent,
                                                 'to', to_jsonb(v_to));
    END LOOP;

    RETURN jsonb_build_object('task', p_task, 'replaced', v_replaced,
                              'state', v_state, 'outcome', v_outcome,
                              'request', v_request, 'moved', v_moved);
END;
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_replace(bigint, text) FROM PUBLIC;

-- 5. The release carries it out --------------------------------------------------------------
--
-- 0055's function with one step more: a granted release of a Task that
-- replaces another calls `tomsquad_replace` before it returns, so the release,
-- the replacement and its audit commit together or not at all. Same
-- signature, owner and grants.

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

        -- The Task it replaces, if it names one: in this transaction, so a
        -- refusal there refuses the release with it.
        PERFORM tomsquad_replace(task, actor);
    END IF;

    RETURN v_released;
END;
$$;

-- 6. Cancelling a plan ---------------------------------------------------------------------

CREATE FUNCTION tomsquad_cancel_plan(p_session text, p_actor text) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_task record;
    v_request bigint;
    v_cancelled jsonb := '[]'::jsonb;
    v_stopped jsonb := '[]'::jsonb;
    v_left jsonb := '[]'::jsonb;
BEGIN
    FOR v_task IN
        SELECT id, state, claim_epoch, project_id FROM tasks
        WHERE planner_session = p_session ORDER BY id FOR UPDATE
    LOOP
        IF v_task.state IN ('parked', 'queued', 'failed') THEN
            UPDATE tasks SET state = 'cancelled'
            WHERE id = v_task.id AND state = v_task.state;
            INSERT INTO events (component, kind, project_id, task_id, payload)
            VALUES ('queue', 'human.cancel', v_task.project_id, v_task.id,
                    jsonb_build_object('result', true, 'from', v_task.state,
                                       'by', 'cancel_plan', 'session', p_session,
                                       'actor', p_actor));
            v_cancelled := v_cancelled || to_jsonb(v_task.id);
        ELSIF v_task.state IN ('claimed', 'building') THEN
            v_request := tomsquad_request_stop(v_task.id, v_task.claim_epoch, p_actor);
            INSERT INTO events (component, kind, project_id, task_id, epoch, payload)
            VALUES ('queue', 'human.stop', v_task.project_id, v_task.id,
                    v_task.claim_epoch,
                    jsonb_build_object('result', v_request IS NOT NULL,
                                       'epoch', v_task.claim_epoch,
                                       'request', v_request, 'state', v_task.state,
                                       'by', 'cancel_plan', 'session', p_session,
                                       'actor', p_actor));
            v_stopped := v_stopped || jsonb_build_object(
                'task', v_task.id, 'epoch', v_task.claim_epoch, 'request', v_request);
        ELSIF v_task.state IN ('reviewing', 'needs_rebase') THEN
            v_left := v_left || jsonb_build_object('task', v_task.id,
                                                   'state', v_task.state);
        END IF;
    END LOOP;
    RETURN jsonb_build_object('cancelled', v_cancelled, 'stopped', v_stopped,
                              'left', v_left);
END;
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_cancel_plan(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_cancel_plan(text, text) TO tomsquad_panel;
