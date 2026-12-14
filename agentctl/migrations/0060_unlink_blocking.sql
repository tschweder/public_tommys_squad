-- 0060_unlink_blocking.sql — a Blocking Relation can be unlinked.
--
-- A blocked Task is workable only when every blocker is `done`
-- (`workable_tasks`, 0001), and a cancelled Task never becomes `done`. On
-- 2026-12-13 Task 113 waited on Task 111; 111 was cancelled and filed again as
-- 117, the Planner linked 113 to 117, and the old link stayed. 113, 114 and 115
-- stood `queued` for two hours, and the only way out was to cancel and file all
-- three again: neither the Planner nor the panel could remove a link.
--
-- A cancelled blocker does **not** release its dependents by itself: whether
-- the dependent still makes sense without it is a question only a person or
-- the Planner can answer. What this file adds is the one act that answers it —
-- `tomsquad_unlink_blocking` — with the same shape as
-- `tomsquad_link_blocking` (0002): `SECURITY DEFINER`, no owner clause, and
-- `EXECUTE` revoked from `PUBLIC` and granted by name.
--
-- **Who may unlink what.** The function reads the role it runs for, never the
-- `actor` text a caller passes:
--
-- - the panel's role (the human, from the Task view) may unlink any relation;
-- - the Planner's role may unlink a relation only while the blocked Task is not
--   being built — `parked` or `queued`. A Task that is claimed, building, in
--   review or ended was released past its relations, and the Planner does not
--   rewrite what a running Task was released on.
--
-- The role is `session_user` in a deployment, where each service logs in as
-- its own role (`agentctl/bootstrap.py`), and the `role` setting under
-- `SET ROLE`, which is how the tests assume a role; inside a `SECURITY DEFINER`
-- function `current_user` is the owner and cannot answer. A superuser session
-- that assumes no service role is the owner at the console and is recorded as
-- `owner`. No other role holds `EXECUTE`: the builder and the External Client
-- cannot unlink at all.
--
-- **The blocked Task's row is locked** (`FOR UPDATE`) before its state is
-- read, so a claim cannot slip between the Planner's check and the delete.
--
-- **Every unlink is in the audit.** The function writes one `events` row in the
-- same transaction as the delete — component `queue`, kind
-- `blocking.unlinked`, the blocked Task as `task_id`, and the two Tasks, their
-- states, the `actor` named and the role that acted in the payload. A refused
-- call raises and writes nothing.

CREATE FUNCTION tomsquad_unlink_blocking(blocked bigint, blocker bigint, actor text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    acting_role text := current_setting('role', true);
    acted_as text;
    blocked_project bigint;
    blocked_state text;
    blocker_state text;
BEGIN
    IF session_user = 'tomsquad_planner' OR acting_role = 'tomsquad_planner' THEN
        acted_as := 'planner';
    ELSIF session_user = 'tomsquad_panel' OR acting_role = 'tomsquad_panel' THEN
        acted_as := 'panel';
    ELSIF (SELECT rolsuper FROM pg_roles WHERE rolname = session_user)
          AND COALESCE(acting_role, 'none') = 'none' THEN
        acted_as := 'owner';
    ELSE
        RAISE EXCEPTION 'only the panel and the Planner may unlink a Blocking Relation';
    END IF;

    SELECT project_id, state INTO blocked_project, blocked_state
    FROM tasks WHERE id = blocked FOR UPDATE;
    SELECT state INTO blocker_state FROM tasks WHERE id = blocker;
    IF blocked_project IS NULL OR blocker_state IS NULL THEN
        RAISE EXCEPTION 'Task % or % does not exist', blocked, blocker;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM task_dependencies d
                   WHERE d.blocked_id = blocked AND d.blocker_id = blocker) THEN
        RAISE EXCEPTION 'Task % is not blocked by Task %', blocked, blocker;
    END IF;
    IF acted_as = 'planner' AND blocked_state NOT IN ('parked', 'queued') THEN
        RAISE EXCEPTION 'Task % is % — the Planner may unlink a Blocking Relation only while the blocked Task is parked or queued, not once it is being built', blocked, blocked_state;
    END IF;

    DELETE FROM task_dependencies d
    WHERE d.blocked_id = blocked AND d.blocker_id = blocker;

    INSERT INTO events (component, kind, project_id, task_id, payload)
    VALUES ('queue', 'blocking.unlinked', blocked_project, blocked,
            jsonb_build_object('blocked', blocked, 'blocker', blocker,
                               'blocked_state', blocked_state,
                               'blocker_state', blocker_state,
                               'actor', actor, 'role', acted_as));
    RETURN true;
END;
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_unlink_blocking(bigint, bigint, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_unlink_blocking(bigint, bigint, text)
    TO tomsquad_panel, tomsquad_planner;
